import multiprocessing
from dataclasses import replace

import pytest

from mika import db, ingest
from mika.config import Asr, Vad, load_config
from mika.transcription import ChunkResult, Segment, TranscriptionWorker


class FakeAsr:
    def __init__(self, segments=None):
        self.calls = []
        self.segments = segments

    def transcribe(self, pcm, sample_rate):
        self.calls.append((pcm, sample_rate))
        if isinstance(self.segments, Exception):
            raise self.segments
        if self.segments is not None:
            return iter(self.segments)
        return iter([Segment(0, len(pcm) / (2 * sample_rate), "青いノート")])


class FakeVad:
    def __init__(self, speech):
        self.calls = []
        self.speech = speech

    def has_speech(self, pcm, sample_rate, threshold):
        self.calls.append((pcm, sample_rate, threshold))
        return self.speech


class BlockingAsr:
    def __init__(self, entered, release):
        self.entered = entered
        self.release = release

    def transcribe(self, pcm, sample_rate):
        self.entered.set()
        if not self.release.wait(timeout=30):
            raise TimeoutError("test did not release ASR")
        return [Segment(0, len(pcm) / (2 * sample_rate), "青いノート")]


def run_blocked_worker(config, entered, release):
    worker = TranscriptionWorker(config, load_asr=lambda _: BlockingAsr(entered, release))
    worker.run_once()


def assert_worker_locked(config):
    def unexpected_load(_):
        pytest.fail("competing worker reached ASR")

    assert TranscriptionWorker(config, load_asr=unexpected_load).run_once() is None


@pytest.fixture
def config(tmp_path):
    asr_path = tmp_path / "local-asr"
    asr_path.mkdir()
    return replace(load_config(), asr=Asr(model_path=str(asr_path)), vad=Vad(enabled=False))


@pytest.fixture
def enqueue(config, write_wav):
    session_id = ingest.start(config, 100)

    def add(frames=16_000, *, name="mic.wav", sample=None):
        name = f"{session_id}/{name}"
        write_wav(config.audio_dir / name, frames, sample=sample)
        return ingest.add(config, session_id, "mic", 100, name)

    return add


def states(config):
    with db.open_db(config.db_path, read_only=True) as conn:
        return [row[0] for row in conn.execute("SELECT state FROM chunks ORDER BY id")]


def search(config, text="青いノート"):
    with db.open_db(config.db_path, read_only=True) as conn:
        return [
            (row["chunk_id"], row["recording_id"], row["start_seconds"], row["end_seconds"])
            for row in sorted(db.search_segments(conn, text), key=lambda row: row["id"])
        ]


def test_vad_silence_finishes_without_loading_asr_and_vad_off_passes_pcm(
    config,
    enqueue,
    tmp_path,
):
    enqueue()
    asr = FakeAsr()
    vad = FakeVad(speech=False)
    model_path = tmp_path / "local-vad"
    model_path.touch()
    asr_loads, vad_loads = [], []

    def load_asr(path):
        asr_loads.append(path)
        return asr

    def load_vad(path):
        vad_loads.append(path)
        return vad

    worker = TranscriptionWorker(
        replace(config, vad=Vad(enabled=True, threshold=0.7)),
        load_asr=load_asr,
        load_vad=load_vad,
        vad_model_path=model_path,
    )
    assert vad_loads == asr_loads == []
    assert worker.run_once() == ChunkResult(1)
    assert states(config) == ["done"]
    assert not search(config)
    assert asr_loads == asr.calls == []
    assert vad_loads == [model_path.resolve()]
    assert vad.calls == [(bytes(32_000), 16_000, 0.7)]

    enqueue(name="second.wav")
    assert TranscriptionWorker(config, load_asr=load_asr).run_once() == ChunkResult(2)
    assert states(config) == ["done", "done"]
    assert asr.calls == [(bytes(32_000), 16_000)]
    assert search(config) == [(2, 2, 0, 1)]


def test_asr_receives_only_chunk_pcm_and_fts_uses_recording_seconds(config, write_wav):
    session = ingest.start(config, 100)
    path = f"{session}/mic.wav"
    wav_path = write_wav(config.audio_dir / path, 31 * 16_000, sample=b"\x01\x00")
    # Distinct samples make the second chunk's frame offset observable.
    with wav_path.open("r+b") as wav:
        wav.seek(-32_000, 2)
        wav.write(b"\x02\x00" * 16_000)
    recording = ingest.add(config, session, "mic", 100, path)
    asr = FakeAsr([Segment(0.125, 0.75, "青いノート")])
    worker = TranscriptionWorker(config, load_asr=lambda _: asr)
    assert worker.run_once() == ChunkResult(1)
    assert worker.run_once() == ChunkResult(2)
    assert worker.run_once() is None
    assert asr.calls == [(b"\x01\x00" * 480_000, 16_000), (b"\x02\x00" * 16_000, 16_000)]
    assert states(config) == ["done", "done"]
    assert search(config, "ノート") == [(1, recording, 0.125, 0.75), (2, recording, 30.125, 30.75)]


@pytest.mark.parametrize(
    "segment",
    [
        Segment(-0.1, 0.5, "青いノート"),
        Segment(0.1, 1.1, "青いノート"),
        Segment(0.5, 0.5, "青いノート"),
        Segment(float("nan"), 0.5, "青いノート"),
        Segment(0.5, float("inf"), "青いノート"),
    ],
)
def test_rejects_invalid_asr_timestamps_without_saving_any_segments(config, enqueue, segment):
    enqueue()
    asr = FakeAsr([Segment(0, 0.1, "青いノート"), segment])
    result = TranscriptionWorker(config, load_asr=lambda _: asr).run_once()
    assert result.chunk_id == 1
    assert "timestamps must be finite and inside the chunk" in result.error
    assert states(config) == ["failed"]
    assert search(config) == []
    with db.open_db(config.db_path, read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0] == 0


def test_completion_failure_rolls_back_transcript_and_index(config, enqueue):
    enqueue()
    with db.open_db(config.db_path) as conn, conn:
        conn.execute("""
            CREATE TRIGGER reject_done BEFORE UPDATE OF state ON chunks
            WHEN new.state='done' AND EXISTS (SELECT 1 FROM segments WHERE chunk_id=new.id)
            BEGIN SELECT RAISE(ABORT, 'simulated completion failure'); END
        """)
    worker = TranscriptionWorker(config, load_asr=lambda _: FakeAsr())
    assert worker.run_once() == ChunkResult(1, "simulated completion failure")
    assert states(config) == ["failed"]
    assert search(config) == []
    with db.open_db(config.db_path, read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM segments").fetchone()[0] == 0


def test_missing_chunk_audio_still_fails_chunk(config, enqueue):
    enqueue()
    (config.audio_dir / "1/mic.wav").unlink()

    def unexpected_load(_):
        pytest.fail("loader called for missing chunk audio")

    result = TranscriptionWorker(config, load_asr=unexpected_load).run_once()
    assert result.chunk_id == 1
    assert result.error
    assert states(config) == ["failed"]
    assert search(config) == []


def test_failed_asr_only_runs_again_after_explicit_retry(config, enqueue):
    enqueue()
    asr = FakeAsr(RuntimeError("simulated ASR failure"))
    worker = TranscriptionWorker(config, load_asr=lambda _: asr)
    assert worker.run_once() == ChunkResult(1, "simulated ASR failure")
    assert states(config) == ["failed"]
    assert worker.run_once() is None
    assert len(asr.calls) == 1
    assert worker.retry(1)
    assert not worker.retry(1)
    assert states(config) == ["pending"]
    asr.segments = None
    assert worker.run_once() == ChunkResult(1)
    assert len(asr.calls) == 2
    assert states(config) == ["done"]
    assert not worker.retry(1)
    assert search(config) == [(1, 1, 0, 1)]


def test_process_exclusion_allows_ingest_and_recovers_interrupted_chunk(config, enqueue):
    enqueue(31 * 16_000)
    worker = TranscriptionWorker(config, load_asr=lambda _: FakeAsr())
    assert worker.run_once() == ChunkResult(1)
    assert search(config) == [(1, 1, 0, 30)]
    context = multiprocessing.get_context("spawn")
    entered, release = context.Event(), context.Event()
    active = context.Process(target=run_blocked_worker, args=(config, entered, release))
    competitor = context.Process(target=assert_worker_locked, args=(config,))
    active.start()
    try:
        assert entered.wait(timeout=10)
        assert states(config) == ["done", "processing"]
        competitor.start()
        competitor.join(timeout=10)
        assert competitor.exitcode == 0
        assert states(config) == ["done", "processing"]
        assert enqueue(name="concurrent.wav") == 2
        assert active.is_alive()
        assert states(config) == ["done", "processing", "pending"]
    finally:
        for child in (competitor, active):
            if child.pid is not None:
                if child.is_alive():
                    child.terminate()
                child.join(timeout=5)
                if child.is_alive():
                    child.kill()
                    child.join(timeout=5)
                child.close()

    assert worker.run_once() == ChunkResult(2)
    assert worker.run_once() == ChunkResult(3)
    assert worker.run_once() is None
    assert states(config) == ["done", "done", "done"]
    assert search(config) == [(1, 1, 0, 30), (2, 1, 30, 31), (3, 2, 0, 1)]


@pytest.mark.parametrize(("residency", "load_count"), [("resident", 1), ("release_when_idle", 2)])
def test_model_residency_uses_idle_time(config, enqueue, tmp_path, residency, load_count):
    config = replace(
        config,
        asr=replace(config.asr, residency=residency, idle_release_seconds=10),
        vad=Vad(enabled=True),
    )
    model_path = tmp_path / "local-vad"
    model_path.touch()
    enqueue(61 * 16_000)
    asr_loads, vad_loads = [], []

    def load_asr(path):
        asr_loads.append(path)
        return FakeAsr()

    def load_vad(path):
        vad_loads.append(path)
        return FakeVad(speech=True)

    now = 0
    worker = TranscriptionWorker(
        config,
        load_asr=load_asr,
        load_vad=load_vad,
        vad_model_path=model_path,
        clock=lambda: now,
    )
    assert asr_loads == vad_loads == []
    assert worker.run_once() == ChunkResult(1)
    now = 9
    assert worker.run_once() == ChunkResult(2)
    assert len(asr_loads) == len(vad_loads) == 1
    now = 19
    assert worker.run_once() == ChunkResult(3)
    assert len(asr_loads) == len(vad_loads) == load_count


@pytest.mark.parametrize("missing_model", ["asr", "vad"])
def test_missing_local_model_fails_without_calling_loader(config, enqueue, tmp_path, missing_model):
    enqueue()
    enqueue(name="second.wav")
    model_path = tmp_path / "missing"
    if missing_model == "asr":
        config = replace(config, asr=Asr(model_path=str(model_path)))
    else:
        config = replace(config, vad=Vad(enabled=True))

    def unexpected_load(_):
        pytest.fail("loader received a missing local model path")

    worker = TranscriptionWorker(
        config,
        load_asr=unexpected_load,
        load_vad=unexpected_load,
        vad_model_path=model_path,
    )
    for _ in range(3):
        with pytest.raises(ValueError, match="local model path does not exist") as error:
            worker.run_once()
        assert str(model_path) in str(error.value)
        assert states(config) == ["pending", "pending"]

    model_path.touch()
    configured = TranscriptionWorker(
        config,
        load_asr=lambda _: FakeAsr(),
        load_vad=lambda _: FakeVad(True),
        vad_model_path=model_path,
    )
    assert configured.run_once() == ChunkResult(1)
    assert states(config) == ["done", "pending"]


@pytest.mark.parametrize("missing", ["loader", "path", "both"])
def test_incomplete_vad_config_leaves_queue_pending(config, enqueue, tmp_path, missing):
    enqueue()
    enqueue(name="second.wav")
    config = replace(config, vad=Vad(enabled=True))
    model_path = tmp_path / "local-vad"
    model_path.touch()

    def unexpected_load(_):
        pytest.fail("loader called with incomplete VAD configuration")

    worker = TranscriptionWorker(
        config,
        load_asr=unexpected_load,
        load_vad=unexpected_load if missing == "path" else None,
        vad_model_path=model_path if missing == "loader" else None,
    )
    missing_option = "local VAD model path" if missing == "path" else "VAD loader"
    for _ in range(3):
        with pytest.raises(ValueError, match=f"VAD is enabled but no {missing_option}"):
            worker.run_once()
        assert states(config) == ["pending", "pending"]

    configured = TranscriptionWorker(
        config,
        load_asr=lambda _: FakeAsr(),
        load_vad=lambda _: FakeVad(True),
        vad_model_path=model_path,
    )
    assert configured.run_once() == ChunkResult(1)
    assert states(config) == ["done", "pending"]


@pytest.mark.parametrize("failing_loader", ["asr", "vad"])
def test_loader_exception_requeues_claimed_chunk(config, enqueue, tmp_path, failing_loader):
    enqueue()
    enqueue(name="second.wav")
    model_path = tmp_path / "local-vad"
    model_path.touch()
    load_error = RuntimeError("simulated model loader failure")

    def fail_loading(_):
        assert states(config) == ["processing", "pending"]
        raise load_error

    worker = TranscriptionWorker(
        replace(config, vad=Vad(enabled=True)),
        load_asr=fail_loading if failing_loader == "asr" else lambda _: FakeAsr(),
        load_vad=fail_loading if failing_loader == "vad" else lambda _: FakeVad(True),
        vad_model_path=model_path,
    )
    with pytest.raises(RuntimeError, match="simulated model loader failure") as error:
        worker.run_once()
    assert error.value is load_error
    assert states(config) == ["pending", "pending"]
    assert search(config) == []


def test_worker_skips_chunks_of_deleted_recordings(config, enqueue):
    deleted = enqueue()
    with db.open_db(config.db_path) as conn, conn:
        conn.execute("UPDATE recordings SET deleted_at=200 WHERE id=?", (deleted,))
    asr = FakeAsr()
    loads = []

    def load_asr(path):
        loads.append(path)
        return asr

    worker = TranscriptionWorker(config, load_asr=load_asr)
    assert worker.run_once() is None
    assert loads == asr.calls == []
    assert states(config) == ["pending"]

    enqueue(name="active.wav")
    assert worker.run_once() == ChunkResult(2)
    assert len(loads) == len(asr.calls) == 1
    assert states(config) == ["pending", "done"]


@pytest.mark.parametrize("directory_exists", [False, True])
def test_worker_does_not_create_missing_db_or_lock(config, directory_exists):
    if directory_exists:
        config.data_dir.mkdir()

    def unexpected_load(_):
        pytest.fail("loader called without a database")

    worker = TranscriptionWorker(config, load_asr=unexpected_load)
    for run in (worker.run_once, lambda: worker.retry(1)):
        with pytest.raises(FileNotFoundError, match="run setup or ingest first") as error:
            run()
        assert str(config.db_path) in str(error.value)
        assert config.data_dir.exists() == directory_exists
        assert not config.db_path.exists()
        assert list(config.data_dir.glob("*.worker.lock")) == []


def test_release_when_idle_releases_embedder_without_reloading_on_empty_polls(
    config, enqueue, tmp_path
):
    config = replace(
        config,
        asr=replace(config.asr, residency="release_when_idle", idle_release_seconds=10),
    )
    enqueue()
    loads = []
    releases = []

    class TrackingEmbedder:
        def embed(self, text):
            return (1.0, 0.0)

        def release(self):
            releases.append(True)

    def load_embedder(model):
        loads.append(model)
        return TrackingEmbedder()

    now = 0
    worker = TranscriptionWorker(
        config,
        load_asr=lambda _: FakeAsr(),
        load_embedder=load_embedder,
        clock=lambda: now,
    )
    assert worker.run_once() == ChunkResult(1)
    assert len(loads) == 1
    assert releases == []

    # After idle timeout, empty run_once must release embedder and NOT reload it!
    now = 15
    assert worker.run_once() is None
    assert len(releases) == 1
    assert len(loads) == 1
    # Repeated empty polls remain idle without reloading.
    now = 30
    assert worker.run_once() is None
    assert len(loads) == 1

    # When new work arrives, embedder loads again and releases again after idle.
    enqueue(name="second.wav")
    assert worker.run_once() == ChunkResult(2)
    assert len(loads) == 2
    now = 45
    assert worker.run_once() is None
    assert len(releases) == 2


def test_empty_run_once_acquires_no_sqlite_write_lock(config, enqueue):
    import sqlite3
    from contextlib import closing

    enqueue()
    worker = TranscriptionWorker(
        config,
        load_asr=lambda _: FakeAsr(),
        load_embedder=lambda _: type("E", (), {"embed": lambda self, _: (1.0, 0.0)})(),
    )
    assert worker.run_once() == ChunkResult(1)

    # Hold a write lock on another connection: an idle run_once must still finish immediately
    # without touching a write transaction.
    with closing(sqlite3.connect(config.db_path, isolation_level=None)) as locker:
        locker.execute("BEGIN IMMEDIATE")
        try:
            assert worker.run_once() is None
        finally:
            locker.execute("ROLLBACK")


def test_release_if_idle_isolates_adapter_close_errors(config, enqueue):
    config = replace(
        config,
        asr=replace(config.asr, residency="release_when_idle", idle_release_seconds=10),
    )
    enqueue()
    embedder_released = []

    class FailingCloseAsr(FakeAsr):
        def release(self):
            raise RuntimeError("cleanup boom")

    class GoodEmbedder:
        def embed(self, _):
            return (1.0, 0.0)

        def release(self):
            embedder_released.append(True)

    now = 0
    worker = TranscriptionWorker(
        config,
        load_asr=lambda _: FailingCloseAsr(),
        load_embedder=lambda _: GoodEmbedder(),
        clock=lambda: now,
    )
    assert worker.run_once() == ChunkResult(1)
    now = 20
    # Must not raise, must still release embedder, and must leave worker usable!
    assert worker.run_once() is None
    assert embedder_released == [True]
    assert worker._asr is None and worker._embedder is None and worker._last_activity is None


def test_silent_chunks_do_not_keep_the_asr_model_loaded(config, enqueue, tmp_path):
    """VAD-only chunks keep VAD busy, but the large ASR model is released on its own clock."""
    config = replace(
        config,
        asr=replace(config.asr, residency="release_when_idle", idle_release_seconds=10),
        vad=Vad(enabled=True),
    )
    model_path = tmp_path / "local-vad"
    model_path.touch()
    vad = FakeVad(speech=True)
    released = []

    class ReleasableAsr(FakeAsr):
        def close(self):
            released.append(self)

    loads = []

    def load_asr(_):
        loads.append(ReleasableAsr())
        return loads[-1]

    now = 0
    worker = TranscriptionWorker(
        config,
        load_asr=load_asr,
        load_vad=lambda _: vad,
        vad_model_path=model_path,
        clock=lambda: now,
    )
    enqueue()
    assert worker.run_once() == ChunkResult(1)
    assert len(loads) == 1
    vad.speech = False
    for step, name in enumerate(("a.wav", "b.wav", "c.wav"), start=1):
        now = 6 * step
        enqueue(name=name)
        assert worker.run_once() is not None
    # The ASR model went unused for 12 s and was released, while VAD stayed loaded.
    assert released == loads
    assert worker._asr is None and worker._vad is vad
    vad.speech = True
    enqueue(name="d.wav")
    assert worker.run_once() is not None
    assert len(loads) == 2
