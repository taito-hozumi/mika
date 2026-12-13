"""Process one queued audio chunk at a time with caller-provided model loaders."""

import gc
import logging
import math
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TypeVar

from mika import context, db, vector_snapshot
from mika.audio import SAMPLE_RATE, inspect_wave, open_recording, recording_path
from mika.config import Config
from mika.embeddings import (
    Embedder,
    EmbeddingError,
    EmbeddingKey,
    EmbeddingLoader,
    has_pending_embeddings,
    load_embedding,
    refresh_index,
    stored_model_key,
)
from mika.retention import expire_audio, sweep_session_dirs

logger = logging.getLogger(__name__)
# Rebuild the read-only vector snapshot at most this often, so it is not rewritten per chunk.
SNAPSHOT_MIN_INTERVAL_SECONDS = 30.0
# Look for leftover session directories past retention at most this often (and right after
# audio expires), so idle polls do not scan the audio directory.
SWEEP_INTERVAL_SECONDS = 3600.0


@dataclass(frozen=True)
class Segment:
    """Transcript and its start and end, in seconds relative to the input chunk."""

    start_seconds: float
    end_seconds: float
    text: str


class Recognizer(Protocol):
    def transcribe(self, pcm: bytes, sample_rate: int) -> Iterable[Segment]: ...


class VoiceActivityDetector(Protocol):
    def has_speech(self, pcm: bytes, sample_rate: int, threshold: float) -> bool: ...


@dataclass(frozen=True)
class ChunkResult:
    chunk_id: int
    error: str | None = None


def _local_model(raw_path: str | Path) -> Path:
    path = Path(raw_path).expanduser()
    if not (path.is_file() or path.is_dir()):
        raise ValueError(f"local model path does not exist or is not a file or directory: {path}")
    return path.resolve(strict=True)


def _close_adapter(adapter: object | None) -> None:
    if adapter is None:
        return
    for name in ("release", "close"):
        hook = getattr(adapter, name, None)
        if callable(hook):
            try:
                hook()
            except Exception:
                logger.warning("Failed to close model adapter cleanly.")
            return


class _ModelLoadError(Exception):
    def __init__(self, error: Exception) -> None:
        super().__init__()
        self.error = error


_Model = TypeVar("_Model")


def _load_model(loader: Callable[[Path], _Model], path: Path) -> _Model:
    try:
        return loader(path)
    except Exception as exc:
        raise _ModelLoadError(exc) from exc


def _claim_chunk(conn: sqlite3.Connection) -> sqlite3.Row | None:
    # Avoid acquiring a SQLite write lock during empty idle polls.
    if not db.has_queued_chunks(conn):
        return None
    with conn:
        # The caller holds the worker lock. Processing rows can only be leftovers.
        conn.execute("UPDATE chunks SET state='pending' WHERE state='processing'")
        chunk = conn.execute(
            """SELECT c.id, c.start_seconds, c.end_seconds, r.path, r.session_id
            FROM chunks c JOIN recordings r ON r.id=c.recording_id
            WHERE c.state='pending' AND r.deleted_at IS NULL ORDER BY c.id LIMIT 1"""
        ).fetchone()
        if chunk is not None and not db.update_chunk_state(
            conn, chunk["id"], "pending", "processing"
        ):
            raise RuntimeError("could not claim pending chunk")
        return chunk


def _recording_segments(
    relative_segments: Iterable[Segment], offset: float, end: float, duration: float
) -> Iterator[Segment]:
    for segment in relative_segments:
        start_seconds, end_seconds = segment.start_seconds, segment.end_seconds
        if not (
            math.isfinite(start_seconds)
            and math.isfinite(end_seconds)
            and 0 <= start_seconds < end_seconds <= duration
        ):
            raise ValueError("ASR segment timestamps must be finite and inside the chunk")
        if not isinstance(segment.text, str) or not segment.text:
            raise ValueError("ASR segment text must be a nonempty string")
        yield Segment(offset + start_seconds, min(offset + end_seconds, end), segment.text)


class TranscriptionWorker:
    """A caller-driven worker using 16-bit little-endian mono PCM for both adapters.

    Loaders receive existing local paths. VAD uses a path supplied by the caller
    when enabled. Call run_once periodically to process chunks and expire audio.
    The optional embedding loader receives the embedding model key: embedding_model when
    given, else the fingerprinted key that mika index and mika mcp use
    (onnx_backend.effective_embedding_model). Vectors and snapshots are stored under that key,
    plus the context window when it is positive (embeddings.stored_model_key); readers must
    search with the same stored key (see embedding_key()).
    Use the worker instance from a single thread.
    """

    def __init__(
        self,
        config: Config,
        *,
        load_asr: Callable[[Path], Recognizer],
        load_vad: Callable[[Path], VoiceActivityDetector] | None = None,
        vad_model_path: Path | None = None,
        load_embedder: EmbeddingLoader | None = None,
        embedding_model: str | None = None,
        context_window_seconds: float = 0.0,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self._load_asr = load_asr
        self._load_vad = load_vad
        self._vad_model_path = vad_model_path
        self._load_embedder = load_embedder
        self._configured_embedding_model = embedding_model
        self._embedding_keys: tuple[object, str, str] | None = None
        self._context_window_seconds = context_window_seconds
        self._embedder: Embedder | None = None
        self._embedding_model: str | None = None
        self._failed_embeddings: set[EmbeddingKey] = set()
        self._failed_model_key: str | None = None
        self._clock = clock
        self._wall_clock = wall_clock
        self._asr: Recognizer | None = None
        self._vad: VoiceActivityDetector | None = None
        self._last_activity: float | None = None
        # The ASR model is by far the largest (about 3.4 GB), so it has its own idle clock:
        # chunks that VAD finds silent keep VAD busy but never touch the ASR model.
        self._asr_used_at: float | None = None
        self._snapshot_built_at: float | None = None
        self._snapshot_key: tuple | None = None
        self._embedding_error: str | None = None
        self._swept_at: float | None = None

    def release_if_idle(self) -> None:
        """With release_when_idle, release loaded models once they sat unused long enough.

        The ASR model is released on its own idle time; VAD and the embedder when nothing
        has been used for that long.
        """
        if self.config.asr.residency != "release_when_idle":
            return
        now, idle = self._clock(), self.config.asr.idle_release_seconds
        released: list[object] = []
        if self._asr is not None and (self._asr_used_at is None or now - self._asr_used_at >= idle):
            released.append(self._asr)
            self._asr = None
            self._asr_used_at = None
        if self._last_activity is not None and now - self._last_activity >= idle:
            released.extend((self._asr, self._vad, self._embedder))
            self._asr = None
            self._vad = None
            self._embedder = None
            self._last_activity = None
            self._asr_used_at = None
        if not released:
            return
        for adapter in released:
            _close_adapter(adapter)
        # Drop the closed adapters before collecting, so their memory can actually go.
        del released
        gc.collect()

    def publish_snapshot(self) -> bool:
        """Bring the vector snapshot up to date now, ignoring the rebuild interval.

        Finite runs (mika worker --once, the end of mika record) call this when the queue
        is empty, so the snapshot they leave behind matches the database. Returns False when
        another process held the worker lock, so nothing was done (the caller may retry).
        """
        if self._load_embedder is None:
            return True
        path = self.config.db_path.resolve()
        with db.worker_lock(path) as acquired:
            if not acquired:
                return False
            with db.open_db(path, create=False) as conn:
                self._snapshot_built_at = None
                self._refresh_index(conn)
        return True

    def retry(self, chunk_id: int) -> bool:
        """Requeue one failed chunk for the next worker run."""
        with db.open_db(self.config.db_path, create=False) as conn, conn:
            return db.update_chunk_state(conn, chunk_id, "failed", "pending")

    def run_once(self) -> ChunkResult | None:
        """Return the processed chunk's result, or None if the queue is empty or locked."""
        self.release_if_idle()
        path = self.config.db_path.resolve()
        with db.worker_lock(path) as acquired:
            if not acquired:
                return None
            with db.open_db(path, create=False) as conn:
                now = self._wall_clock()
                expired = expire_audio(
                    conn, self.config.audio_dir, self.config.audio_retention_days, now
                )
                self._sweep_if_due(conn, now, force=expired > 0)
                if not self.config.asr.model_path:
                    raise ValueError("set asr.model_path to a local speech recognition model")
                asr_path = _local_model(self.config.asr.model_path)
                vad_path = None
                if self.config.vad.enabled:
                    if self._load_vad is None:
                        raise ValueError("VAD is enabled but no VAD loader was provided")
                    if self._vad_model_path is None:
                        raise ValueError("VAD is enabled but no local VAD model path was provided")
                    vad_path = _local_model(self._vad_model_path)
                # Backfill BM25 rows for segments written outside add_segment on every pass,
                # not only when the queue is empty, so a busy queue cannot starve it.
                self._sync_bm25_if_needed(conn)
                chunk = _claim_chunk(conn)
                if chunk is None:
                    self._refresh_index(conn)
                    return None
                chunk_id = chunk["id"]
                try:
                    segments = self._transcribe(chunk, asr_path, vad_path)
                    with conn:
                        for segment in segments:
                            db.add_segment(
                                conn,
                                chunk_id,
                                segment.start_seconds,
                                segment.end_seconds,
                                segment.text,
                            )
                        if not db.update_chunk_state(conn, chunk_id, "processing", "done"):
                            raise RuntimeError("chunk is no longer processing")
                except _ModelLoadError as exc:
                    with conn:
                        db.update_chunk_state(conn, chunk_id, "processing", "pending")
                    load_error = exc.error
                except Exception as exc:
                    with conn:
                        db.update_chunk_state(conn, chunk_id, "processing", "failed")
                    return ChunkResult(chunk_id, str(exc) or type(exc).__name__)
                else:
                    self._refresh_index(conn)
                    return ChunkResult(chunk_id)
                finally:
                    if self._asr is not None or self._vad is not None or self._embedder is not None:
                        self._last_activity = self._clock()
                raise load_error

    def _sweep_if_due(self, conn: sqlite3.Connection, now: float, *, force: bool) -> None:
        clock = self._clock()
        if (
            not force
            and self._swept_at is not None
            and clock - self._swept_at < SWEEP_INTERVAL_SECONDS
        ):
            return
        self._swept_at = clock
        context.expire_context(conn, self.config.context.retention_days, now)
        sweep_session_dirs(conn, self.config.audio_dir, self.config.audio_retention_days, now)

    def _sync_bm25_if_needed(self, conn: sqlite3.Connection) -> None:
        missing = conn.execute(
            """SELECT 1 FROM segments s LEFT JOIN segment_bm25 b ON b.segment_id = s.id
            WHERE b.segment_id IS NULL LIMIT 1"""
        ).fetchone()
        if missing is not None:
            with conn:
                conn.execute("BEGIN IMMEDIATE")
                db.sync_bm25_index(conn)

    def _model_keys(self) -> tuple[str, str]:
        """Return (model key given to the loader, key stored with vectors).

        The fingerprint hashes the local model files, so it is computed once per search config.
        """
        search = self.config.search
        if self._embedding_keys is None or self._embedding_keys[0] != search:
            model = self._configured_embedding_model
            if model is None:
                from mika.onnx_backend import effective_embedding_model

                model = effective_embedding_model(search)
            self._embedding_keys = (
                search,
                model,
                stored_model_key(model, self._context_window_seconds),
            )
        return self._embedding_keys[1], self._embedding_keys[2]

    def embedding_key(self) -> str:
        """The key this worker stores vectors and snapshots under; readers search with it."""
        return self._model_keys()[1]

    def _refresh_index(self, conn: sqlite3.Connection) -> None:
        if self._load_embedder is None:
            return
        try:
            load_key, model = self._model_keys()
        except (OSError, ValueError) as exc:
            message = f"the embedding model key is unavailable ({exc})"
            if message != self._embedding_error:
                logger.warning("Local embeddings are off: %s. FTS remains available.", message)
            self._embedding_error = message
            return
        if model == self._failed_model_key:
            # The model failed to load or run for this key; it stays off until restart.
            return
        if not has_pending_embeddings(
            conn,
            model,
            self._failed_embeddings,
            context_window_seconds=self._context_window_seconds,
        ):
            self._maybe_build_snapshot(conn, model)
            return
        if self._embedder is None or self._embedding_model != load_key:
            old_embedder = self._embedder
            self._embedder = None
            _close_adapter(old_embedder)
            self._embedder = load_embedding(self._load_embedder, load_key)
            self._embedding_model = load_key
            if self._embedder is None:
                # load_embedding already logged the failure; do not retry this key every pass.
                self._failed_model_key = model
                return
        if self._embedder is not None:
            try:
                self._failed_embeddings = refresh_index(
                    conn,
                    model,
                    self._embedder,
                    self._failed_embeddings,
                    context_window_seconds=self._context_window_seconds,
                )
            except EmbeddingError as exc:
                # The model itself failed; the existing index stays and FTS keeps working.
                if str(exc) != self._embedding_error:
                    logger.warning("Local embeddings failed (%s). FTS remains available.", exc)
                self._embedding_error = str(exc)
                self._failed_model_key = model
                old_embedder, self._embedder = self._embedder, None
                _close_adapter(old_embedder)
                self._last_activity = self._clock()
                return
            self._embedding_error = None
            self._last_activity = self._clock()
            if not has_pending_embeddings(
                conn,
                model,
                self._failed_embeddings,
                context_window_seconds=self._context_window_seconds,
            ):
                self._maybe_build_snapshot(conn, model)

    def _maybe_build_snapshot(self, conn: sqlite3.Connection, model: str) -> None:
        """Publish a vector snapshot once embeddings are complete and changed (rate-limited).

        The snapshot only speeds up readers; no error here ever stops transcription.
        """
        try:
            self._build_snapshot_if_due(conn, model)
        except Exception as exc:
            logger.warning("Could not write the vector snapshot (%s).", type(exc).__name__)

    def _build_snapshot_if_due(self, conn: sqlite3.Connection, model: str) -> None:
        now = self._clock()
        if (
            self._snapshot_built_at is not None
            and now - self._snapshot_built_at < SNAPSHOT_MIN_INTERVAL_SECONDS
        ):
            return
        state = db.read_index_state(conn)
        if state is None:
            return
        key = (*state, model)
        if key == self._snapshot_key:
            return
        data_dir = vector_snapshot.data_dir_for(self.config.db_path)
        if vector_snapshot.read_header(data_dir, model) == state:
            self._snapshot_key = key
            return
        self._snapshot_built_at = now
        vector_snapshot.build_snapshot(conn, data_dir, model)
        # Record the state read before the build: if a concurrent change raced the build,
        # the next pass sees a newer generation and rebuilds after the interval.
        self._snapshot_key = key

    def _transcribe(
        self, chunk: sqlite3.Row, asr_path: Path, vad_path: Path | None
    ) -> list[Segment]:
        path = recording_path(chunk["session_id"], chunk["path"])
        offset, end = chunk["start_seconds"], chunk["end_seconds"]
        start_frame = round(offset * SAMPLE_RATE)
        end_frame = round(end * SAMPLE_RATE)
        with open_recording(self.config.audio_dir, path) as source:
            pcm = inspect_wave(source).read_frames(source, start_frame, end_frame)
        if vad_path is not None:
            if self._vad is None:
                assert self._load_vad is not None
                self._vad = _load_model(self._load_vad, vad_path)
            if not self._vad.has_speech(pcm, SAMPLE_RATE, self.config.vad.threshold):
                return []
        if self._asr is None:
            self._asr = _load_model(self._load_asr, asr_path)
        self._asr_used_at = self._clock()
        try:
            duration = (end_frame - start_frame) / SAMPLE_RATE
            relative_segments = self._asr.transcribe(pcm, SAMPLE_RATE)
            return list(_recording_segments(relative_segments, offset, end, duration))
        finally:
            self._asr_used_at = self._clock()
