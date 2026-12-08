"""Local embedding interface and SQLite FP16 BLOB index maintenance for writers."""

import hashlib
import json
import logging
import math
import sqlite3
import struct
from collections.abc import Callable, Iterable, Iterator, Sequence
from typing import Protocol

logger = logging.getLogger(__name__)


class Embedder(Protocol):
    """Local text embedder.

    Adapters may also provide embed_query(text), embed_document(text),
    embed_documents(texts), embed_queries(texts), release() and close().
    release() drops loaded model state so the next call loads it again; close() is final.
    """

    def embed(self, text: str) -> Sequence[float]: ...


class Reranker(Protocol):
    """Local cross-encoder that returns one raw logit per document, in input order.

    A logit below 0.0 means the model judges the pair as more likely irrelevant.
    Adapters may also provide release() and close() with the same meaning as Embedder.
    """

    def score(self, query: str, documents: Sequence[str]) -> Sequence[float]: ...


EmbeddingLoader = Callable[[str], Embedder]
RerankerLoader = Callable[[str], Reranker]
EmbeddingKey = tuple[int, str, str]
_WRITE_BATCH_SIZE = 32
_CONTEXT_MAX_CHARS = 250


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def unit_vector(values: Iterable[float]) -> tuple[float, ...]:
    values = tuple(values)  # one-shot iterators must not be consumed by hypot() first
    norm = math.hypot(*values)
    if not math.isfinite(norm) or norm == 0:
        raise ValueError("embedding must have a finite, nonzero norm")
    return tuple(value / norm for value in values)


def pack_fp16(values: Iterable[float]) -> bytes:
    """Serialize a normalized float vector into compact little-endian FP16 bytes."""
    values = tuple(values)
    if not values:
        raise ValueError("embedding must be non-empty")
    return struct.pack(f"<{len(values)}e", *values)


def unpack_vector(raw: bytes | bytearray | memoryview | str) -> tuple[float, ...]:
    """Decode an FP16 BLOB (or legacy JSON string) into a tuple of floats."""
    if isinstance(raw, (bytes, bytearray, memoryview)):
        if len(raw) == 0 or len(raw) % 2 != 0:
            raise ValueError("FP16 embedding blob must have a positive even byte length")
        return struct.unpack(f"<{len(raw) // 2}e", raw)
    values = json.loads(raw)
    if not isinstance(values, list) or not values:
        raise ValueError("JSON embedding must be a non-empty list")
    # float() of a huge JSON integer raises OverflowError; callers skip such rows.
    return tuple(float(value) for value in values)


class EmbeddingError(Exception):
    pass


class ModelLoadError(RuntimeError):
    """The model itself cannot be loaded or run, independent of any input text.

    Adapters raise it (or chain it) from model, tokenizer or runtime initialization so
    callers stop instead of retrying every text, and keep existing vectors.
    """


# Failures that mean the model itself cannot run (missing runtime, files or memory), as
# opposed to one text the model rejects.
_LOAD_ERRORS = (ModelLoadError, ImportError, OSError, MemoryError)


def _causes(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def is_load_error(exc: BaseException) -> bool:
    """True when exc, or an exception it was raised from, means the model cannot load."""
    return any(isinstance(item, _LOAD_ERRORS) for item in _causes(exc))


def root_cause(exc: BaseException) -> BaseException:
    *_, last = _causes(exc)
    return last


def encode(embedder: Embedder, text: str) -> tuple[float, ...]:
    try:
        return unit_vector(tuple(embedder.embed(text)))
    except Exception as exc:
        raise EmbeddingError("could not encode text") from exc


def encode_query(embedder: Embedder, text: str) -> tuple[float, ...]:
    """Encode a search query, using embed_query() when the adapter distinguishes prefixes."""
    method = getattr(embedder, "embed_query", None)
    try:
        raw = method(text) if callable(method) else embedder.embed(text)
        return unit_vector(tuple(raw))
    except Exception as exc:
        raise EmbeddingError("could not encode query") from exc


def encode_document(embedder: Embedder, text: str) -> tuple[float, ...]:
    """Encode a transcript document, using embed_document() when provided."""
    method = getattr(embedder, "embed_document", None)
    try:
        raw = method(text) if callable(method) else embedder.embed(text)
        return unit_vector(tuple(raw))
    except Exception as exc:
        raise EmbeddingError("could not encode document") from exc


Encoded = tuple[float, ...] | EmbeddingError


def _encode_many(
    embedder: Embedder,
    texts: Iterable[str],
    batch_name: str,
    encode_one: Callable[[Embedder, str], tuple[float, ...]],
) -> list[Encoded]:
    """Encode texts in one batch call when supported, else per item with isolated failures.

    A model that cannot load (is_load_error) fails every text with that one error: it is not
    retried per item, so callers see the model failure once.
    """
    texts = list(texts)  # iterated more than once below; materialize one-shot iterators
    if not texts:
        return []
    batch_method = getattr(embedder, batch_name, None)
    if callable(batch_method) and len(texts) > 1:
        try:
            raw_batch = list(batch_method(texts))
            if len(raw_batch) == len(texts):
                return [unit_vector(tuple(item)) for item in raw_batch]
        except Exception as exc:
            if is_load_error(exc):
                error = EmbeddingError("the embedding model could not load")
                error.__cause__ = exc
                return [error] * len(texts)
            # Fall back to per-item encoding so one bad item does not drop the batch.
    results: list[Encoded] = []
    for text in texts:
        try:
            results.append(encode_one(embedder, text))
        except EmbeddingError as exc:
            if is_load_error(exc):
                return results + [exc] * (len(texts) - len(results))
            results.append(exc)
    return results


def encode_queries_detailed(embedder: Embedder, texts: Iterable[str]) -> list[Encoded]:
    """Like encode_queries, but a failed query yields its EmbeddingError instead of None."""
    return _encode_many(embedder, texts, "embed_queries", encode_query)


def encode_queries(embedder: Embedder, texts: Iterable[str]) -> list[tuple[float, ...] | None]:
    """Encode several queries, in one embed_queries() call when the adapter provides it.

    Failures are isolated per query (None), like encode_documents.
    """
    return [
        None if isinstance(item, EmbeddingError) else item
        for item in encode_queries_detailed(embedder, texts)
    ]


def encode_documents(embedder: Embedder, texts: Iterable[str]) -> list[tuple[float, ...] | None]:
    """Batch-encode documents when supported, isolating failures per item."""
    return [
        None if isinstance(item, EmbeddingError) else item
        for item in _encode_many(embedder, texts, "embed_documents", encode_document)
    ]


def load_embedding(loader: EmbeddingLoader, model: str) -> Embedder | None:
    try:
        return loader(model)
    except Exception:
        logger.warning("Could not initialize local embeddings. FTS remains available.")
        return None


def _join_context(text: str, prev_text: str | None, next_text: str | None, max_chars: int) -> str:
    parts = [text]
    budget = max(0, max_chars - len(text))
    if prev_text is not None and budget > 1:
        snippet = prev_text[-(budget // 2 or budget) :]
        parts.insert(0, snippet)
        budget -= len(snippet) + 1
    if next_text is not None and budget > 1:
        snippet = next_text[:budget]
        parts.append(snippet)
    return "\n".join(parts)


def _uses_context(window_seconds: float) -> bool:
    return math.isfinite(window_seconds) and window_seconds > 0


def stored_model_key(model: str, context_window_seconds: float = 0.0) -> str:
    """The model key stored with vectors: contextual vectors carry their window.

    Vectors embedded with neighbouring text differ from plain ones, so a changed window is a
    different key: the indexer then replaces every vector, as on a model switch. Readers must
    search with the key the writer used.
    """
    if not _uses_context(context_window_seconds):
        return model
    return f"{model}#ctx={context_window_seconds:g}"


def contextual_text(
    conn: sqlite3.Connection,
    segment_id: int,
    recording_id: int | None,
    start_seconds: float,
    text: str,
    window_seconds: float,
    max_chars: int = _CONTEXT_MAX_CHARS,
) -> str:
    """Attach +-1 adjacent segment within window_seconds from the same recording."""
    if not _uses_context(window_seconds) or recording_id is None:
        return text
    prev_row = conn.execute(
        """SELECT text FROM segments
        WHERE recording_id = ? AND start_seconds >= ?
            AND (start_seconds < ? OR (start_seconds = ? AND id < ?))
        ORDER BY start_seconds DESC, id DESC LIMIT 1""",
        (recording_id, start_seconds - window_seconds, start_seconds, start_seconds, segment_id),
    ).fetchone()
    next_row = conn.execute(
        """SELECT text FROM segments
        WHERE recording_id = ? AND start_seconds <= ?
            AND (start_seconds > ? OR (start_seconds = ? AND id > ?))
        ORDER BY start_seconds ASC, id ASC LIMIT 1""",
        (recording_id, start_seconds + window_seconds, start_seconds, start_seconds, segment_id),
    ).fetchone()
    return _join_context(
        text,
        prev_row["text"] if prev_row is not None else None,
        next_row["text"] if next_row is not None else None,
        max_chars,
    )


def _contextual_rows(
    conn: sqlite3.Connection, window_seconds: float
) -> Iterator[tuple[sqlite3.Row, str]]:
    """Yield every segment with its stored embedding and its source text, in one pass.

    Rows come in (recording_id, start_seconds, id) order, so the neighbours contextual_text
    looks up are the adjacent rows; the source text is identical to contextual_text's.
    """
    cursor = conn.execute(
        """SELECT s.id, s.recording_id, s.start_seconds, s.text, e.text_hash, e.model
        FROM segments s LEFT JOIN segment_embeddings e ON e.segment_id = s.id
        ORDER BY s.recording_id, s.start_seconds, s.id"""
    )
    use_context = _uses_context(window_seconds)

    def source(prev: sqlite3.Row | None, row: sqlite3.Row, following: sqlite3.Row | None) -> str:
        recording_id = row["recording_id"]
        if not use_context or recording_id is None:
            return row["text"]
        start = row["start_seconds"]
        before = (
            prev["text"]
            if prev is not None
            and prev["recording_id"] == recording_id
            and prev["start_seconds"] >= start - window_seconds
            else None
        )
        after = (
            following["text"]
            if following is not None
            and following["recording_id"] == recording_id
            and following["start_seconds"] <= start + window_seconds
            else None
        )
        return _join_context(row["text"], before, after, _CONTEXT_MAX_CHARS)

    prev: sqlite3.Row | None = None
    current: sqlite3.Row | None = None
    for row in cursor:
        if current is not None:
            yield current, source(prev, current, row)
        prev, current = current, row
    if current is not None:
        yield current, source(prev, current, None)


_OTHER_MODELS = "SELECT 1 FROM segment_embeddings WHERE model < ? OR model > ? LIMIT 1"


def has_pending_embeddings(
    conn: sqlite3.Connection,
    model: str,
    failed: set[EmbeddingKey] | None = None,
    *,
    context_window_seconds: float = 0.0,
) -> bool:
    """Cheap read-only check for whether any embedding work exists.

    With a context window, a vector also depends on its neighbours, so every stored source
    hash is checked (one ordered pass) to notice added, edited or removed neighbours.
    """
    if conn.execute(_OTHER_MODELS, (model, model)).fetchone() is not None:
        return True
    if _uses_context(context_window_seconds):
        for row, source in _contextual_rows(conn, context_window_seconds):
            digest = text_hash(source)
            if row["text_hash"] == digest and row["model"] == model:
                continue
            if failed and (row["id"], digest, model) in failed:
                continue
            return True
        return False
    if not failed:
        missing = conn.execute(
            """SELECT 1 FROM segments s
            LEFT JOIN segment_embeddings e ON e.segment_id = s.id
            WHERE e.segment_id IS NULL LIMIT 1"""
        ).fetchone()
        return missing is not None
    cursor = conn.execute(
        """SELECT s.id, s.text FROM segments s
        LEFT JOIN segment_embeddings e ON e.segment_id = s.id
        WHERE e.segment_id IS NULL ORDER BY s.id"""
    )
    for row in cursor:
        if (row["id"], text_hash(row["text"]), model) not in failed:
            return True
    return False


_ROW_COLUMNS = "s.id, s.recording_id, s.start_seconds, s.text, e.text_hash, e.model"


def _pending_batches(
    conn: sqlite3.Connection, model: str, window_seconds: float, verify_hashes: bool
) -> Iterator[list[sqlite3.Row]]:
    """Yield rows that may need a vector, at most _WRITE_BATCH_SIZE at a time.

    Every query completes before the caller runs inference, so concurrent writers never
    trigger SQLITE_BUSY_SNAPSHOT when _write_embeddings acquires BEGIN IMMEDIATE.
    """
    if verify_hashes or _uses_context(window_seconds):
        pending = [
            row["id"]
            for row, source in _contextual_rows(conn, window_seconds)
            if not (row["text_hash"] == text_hash(source) and row["model"] == model)
        ]
        for start in range(0, len(pending), _WRITE_BATCH_SIZE):
            ids = pending[start : start + _WRITE_BATCH_SIZE]
            placeholders = ", ".join("?" for _ in ids)
            yield conn.execute(
                f"""SELECT {_ROW_COLUMNS} FROM segments s
                LEFT JOIN segment_embeddings e ON e.segment_id = s.id
                WHERE s.id IN ({placeholders}) ORDER BY s.id""",
                ids,
            ).fetchall()
        return
    last_id = -1
    while True:
        batch = conn.execute(
            f"""SELECT {_ROW_COLUMNS} FROM segments s
            LEFT JOIN segment_embeddings e ON e.segment_id = s.id
            WHERE (e.segment_id IS NULL OR e.model < ? OR e.model > ?) AND s.id > ?
            ORDER BY s.id LIMIT ?""",
            (model, model, last_id, _WRITE_BATCH_SIZE),
        ).fetchall()
        if not batch:
            return
        last_id = batch[-1]["id"]
        yield batch


def _raise_if_model_failed(results: list[Encoded]) -> None:
    """Raise when the model itself could not load; failures of single texts are returned."""
    for item in results:
        if isinstance(item, EmbeddingError) and is_load_error(item):
            cause = root_cause(item)
            raise EmbeddingError(
                f"the embedding model could not load: {type(cause).__name__}: {cause}"
            ) from cause


def refresh_index(
    conn: sqlite3.Connection,
    model: str,
    embedder: Embedder,
    failed: set[EmbeddingKey] | None = None,
    *,
    context_window_seconds: float = 0.0,
    verify_hashes: bool = False,
) -> set[EmbeddingKey]:
    """Backfill FP16 vectors incrementally and return current failures for the next refresh.

    Vectors of other models are replaced, never dropped up front: they are deleted in the same
    transaction as each write of the new model, so a model that cannot encode anything leaves
    the existing index intact. Raises EmbeddingError, chained from the root cause, as soon as
    the model itself cannot load (is_load_error), instead of trying every segment; texts that
    fail for any other reason are returned as failures and later batches still run.
    """
    failures: set[EmbeddingKey] = set()
    for batch in _pending_batches(conn, model, context_window_seconds, verify_hashes):
        pending_items: list[tuple[int, str, str, str]] = []
        for row in batch:
            source = contextual_text(
                conn,
                row["id"],
                row["recording_id"],
                row["start_seconds"],
                row["text"],
                context_window_seconds,
            )
            digest = text_hash(source)
            if digest == row["text_hash"] and model == row["model"]:
                continue
            key = (row["id"], digest, model)
            if failed is not None and key in failed:
                failures.add(key)
                continue
            pending_items.append((row["id"], digest, row["text"], source))

        if not pending_items:
            continue

        results = _encode_many(
            embedder, [item[3] for item in pending_items], "embed_documents", encode_document
        )
        _raise_if_model_failed(results)
        updates: list[tuple[int, str, str, str, bytes]] = []
        for (segment_id, digest, raw_text, _), vector in zip(pending_items, results, strict=True):
            if isinstance(vector, EmbeddingError):
                logger.warning("Could not embed segment %s.", segment_id)
                failures.add((segment_id, digest, model))
                continue
            updates.append((segment_id, digest, model, raw_text, pack_fp16(vector)))
        if updates:
            _write_embeddings(conn, model, updates)
    if not failures and conn.execute(_OTHER_MODELS, (model, model)).fetchone() is not None:
        # Every segment has a current vector; drop leftovers of other models.
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                "DELETE FROM segment_embeddings WHERE model < ? OR model > ?", (model, model)
            )
    return failures


def _write_embeddings(
    conn: sqlite3.Connection, model: str, updates: list[tuple[int, str, str, str, bytes]]
) -> None:
    ids = [item[0] for item in updates]
    placeholders = ", ".join("?" for _ in ids)
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        current = {
            row["id"]: row["text"]
            for row in conn.execute(
                f"SELECT id, text FROM segments WHERE id IN ({placeholders})", ids
            )
        }
        to_insert = [
            (segment_id, row_model, digest, blob)
            for segment_id, digest, row_model, raw_text, blob in updates
            if current.get(segment_id) == raw_text
        ]
        if to_insert:
            # Same transaction as the write: the store never holds vectors of two models
            # after a successful batch, even with a concurrent indexer of another model.
            conn.execute(
                "DELETE FROM segment_embeddings WHERE model < ? OR model > ?", (model, model)
            )
            conn.executemany(
                """INSERT INTO segment_embeddings(segment_id, model, text_hash, vector)
                VALUES (?, ?, ?, ?) ON CONFLICT(segment_id) DO UPDATE SET
                model=excluded.model, text_hash=excluded.text_hash, vector=excluded.vector""",
                to_insert,
            )
