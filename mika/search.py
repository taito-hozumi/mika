"""Read-only transcript search and bounded pages with recording provenance."""

import ctypes
import logging
import math
import os
import sqlite3
import struct
import sys
import threading
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, replace
from heapq import heappush, heapreplace
from itertools import islice
from pathlib import Path
from typing import TypeVar

from mika import db
from mika.embeddings import (
    Embedder,
    EmbeddingLoader,
    Reranker,
    RerankerLoader,
    encode_queries_detailed,
    is_load_error,
    load_embedding,
    unpack_vector,
)
from mika.vector_snapshot import (
    Snapshot,
    StaleSnapshot,
    data_dir_for,
    file_identity,
    snapshot_path,
)

logger = logging.getLogger(__name__)
SEARCH_DEFAULT = 10
SEARCH_MAX = 50
SESSION_RECORDINGS_MAX = 20
QUERIES_MAX = 5
VECTOR_CANDIDATES = 100
RERANK_DEFAULT = 30
RERANK_MAX = 200
RERANK_TEXT_MAX = 2_000
CONTEXT_DEFAULT = 60
CONTEXT_MAX = 300
SEGMENT_MAX = 200
TEXT_MAX = 2_000
PAGE_TEXT_MAX = 40_000
# Two hits in one recording are duplicate windows when they overlap by more than this share
# of the shorter one.
OVERLAP_DUPLICATE_RATIO = 0.5
_VECTOR_CHUNK = 2048
_ACCELERATE_MIN_DIM = 8
_KV_IMAGE_DO_NOT_TILE = 16
_F32_UNIT = 2.0**-24
# Exact similarities memoized per query and vector bytes; identical vectors (heavy ties) are
# scored once.
_EXACT_CACHE_MAX = 65_536
T = TypeVar("T")

_SEGMENT_FROM = "FROM segments s JOIN recordings r ON r.id=s.recording_id"
_SEGMENTS = f"""SELECT s.id, s.recording_id, r.session_id, r.started_at AS recorded_at,
r.track, s.start_seconds, s.end_seconds, s.text {_SEGMENT_FROM}"""


class _VImageBuffer(ctypes.Structure):
    _fields_ = [
        ("data", ctypes.c_void_p),
        ("height", ctypes.c_ulong),
        ("width", ctypes.c_ulong),
        ("rowBytes", ctypes.c_size_t),
    ]


class _AccelerateBackend:
    """Zero-dependency macOS Accelerate (vImage FP16->FP32 + cblas_sgemv) coarse scorer.

    sgemv rounds differently depending on the number and position of rows, so its FP32
    scores are only used as a prefilter with a proven error bound. Final scores are always
    recomputed exactly in float64 (see _Collector), which keeps results identical across the
    SQLite scan, the snapshot and the pure-Python path.
    """

    def __init__(self) -> None:
        lib = ctypes.CDLL("/System/Library/Frameworks/Accelerate.framework/Accelerate")
        self._sgemv = lib.cblas_sgemv
        self._sgemv.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_float,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_int,
            ctypes.c_float,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        self._sgemv.restype = None
        self._conv16f = lib.vImageConvert_Planar16FtoPlanarF
        self._conv16f.argtypes = [
            ctypes.POINTER(_VImageBuffer),
            ctypes.POINTER(_VImageBuffer),
            ctypes.c_uint32,
        ]
        self._conv16f.restype = ctypes.c_long
        self._maxmgv = lib.vDSP_maxmgv
        self._maxmgv.argtypes = [
            ctypes.c_void_p,
            ctypes.c_long,
            ctypes.POINTER(ctypes.c_float),
            ctypes.c_ulong,
        ]
        self._maxmgv.restype = None

    def scorer(self, dim: int, queries: Sequence[tuple[float, ...]]) -> "_BlockScorer":
        return _BlockScorer(self, dim, queries)


class _BlockScorer:
    """Reusable buffers to score blocks of up to _VECTOR_CHUNK FP16 rows against queries."""

    def __init__(
        self, backend: _AccelerateBackend, dim: int, queries: Sequence[tuple[float, ...]]
    ) -> None:
        self.backend = backend
        self.dim = dim
        self.row_bytes = 2 * dim
        self.f16 = bytearray(_VECTOR_CHUNK * self.row_bytes)
        self._src = (ctypes.c_ubyte * len(self.f16)).from_buffer(self.f16)
        self._f32 = (ctypes.c_float * (_VECTOR_CHUNK * dim))()
        self._y = (ctypes.c_float * _VECTOR_CHUNK)()
        self._queries = [(ctypes.c_float * dim)(*query) for query in queries]
        self._l1 = [math.fsum(abs(value) for value in query) for query in queries]

    def score(self, count: int) -> list[tuple[list[float], float] | None]:
        """Score the first count rows of self.f16; per query (scores, error bound) or None.

        None means the block holds non-finite values and needs exact scoring per row.
        """
        dim = self.dim
        src = _VImageBuffer(ctypes.addressof(self._src), count, dim, self.row_bytes)
        dst = _VImageBuffer(ctypes.addressof(self._f32), count, dim, dim * 4)
        err = self.backend._conv16f(ctypes.byref(src), ctypes.byref(dst), _KV_IMAGE_DO_NOT_TILE)
        if err != 0:
            raise RuntimeError(f"vImageConvert_Planar16FtoPlanarF failed with code {err}")
        magnitude = ctypes.c_float()
        self.backend._maxmgv(self._f32, 1, ctypes.byref(magnitude), count * dim)
        results: list[tuple[list[float], float] | None] = []
        for query, l1 in zip(self._queries, self._l1, strict=True):
            # CblasRowMajor=101, CblasNoTrans=111
            self.backend._sgemv(
                101, 111, count, dim, 1.0, self._f32, dim, query, 1, 0.0, self._y, 1
            )
            scores = self._y[:count]
            if not (math.isfinite(magnitude.value) and math.isfinite(sum(scores))):
                results.append(None)
                continue
            # |fl32(x.q) - x.q| <= (gamma_d + 2u) * sum|x_i q_i| <= (gamma_d + 2u) * max|x| * |q|_1.
            # Use twice that, plus an absolute term for subnormal flushes.
            bound = 2.0 * (dim + 2) * _F32_UNIT * magnitude.value * l1 + dim * 2.0**-125
            results.append((scores, bound))
        return results


_ACCELERATE: _AccelerateBackend | None = None
_ACCELERATE_CHECKED = False
_ACCELERATE_LOCK = threading.Lock()


def _get_accelerate() -> _AccelerateBackend | None:
    global _ACCELERATE, _ACCELERATE_CHECKED
    if not _ACCELERATE_CHECKED:
        with _ACCELERATE_LOCK:
            if not _ACCELERATE_CHECKED:
                if sys.platform == "darwin":
                    try:
                        _ACCELERATE = _AccelerateBackend()
                    except (OSError, AttributeError):
                        _ACCELERATE = None
                _ACCELERATE_CHECKED = True
    return _ACCELERATE


def _dot_python(a: Sequence[float] | tuple[float, ...], b: tuple[float, ...]) -> float:
    sumprod = getattr(math, "sumprod", None)
    if sumprod is not None:
        return sumprod(a, b)
    return math.fsum(x * y for x, y in zip(a, b, strict=True))


Match = tuple[int, float, float]  # (segment_id, recording started_at, -similarity)
Resolve = Callable[[object], tuple[float, float, int] | None]


class _Collector:
    """Exact top-k by (-similarity, started_at, segment_id) from bounded coarse scores.

    Each offered row carries lower <= exact <= upper. Two thresholds prune rows: the k-th
    largest lower bound offered, and the k-th best exact similarity found so far. Neither
    exceeds the k-th best exact similarity overall, so a row whose upper bound is below them
    cannot be in the exact top-k. Kept rows are rescored exactly in blocks, best upper bound
    first, into a heap bounded to k by the exact deterministic order; memory and work stay
    bounded even when every row ties.
    """

    def __init__(self, query: tuple[float, ...], limit: int, resolve: Resolve) -> None:
        self.query = query
        self.limit = limit
        self._resolve = resolve
        self._lower: list[float] = []
        self._pending: list[tuple[float, object]] = []
        # Worst kept first: (similarity, -started_at, -segment_id).
        self._best: list[tuple[float, float, int]] = []
        self._flush_size = 2 * limit + _VECTOR_CHUNK

    def threshold(self) -> float:
        threshold = self._lower[0] if len(self._lower) >= self.limit else -math.inf
        if len(self._best) >= self.limit and self._best[0][0] > threshold:
            threshold = self._best[0][0]
        return threshold

    def offer(self, lower: float, upper: float, ref: object) -> bool:
        """Keep ref if it may reach the top-k; False means no smaller score can either."""
        if not upper > 0 or upper < self.threshold():
            return False
        if len(self._lower) < self.limit:
            heappush(self._lower, lower)
        elif lower > self._lower[0]:
            heapreplace(self._lower, lower)
        self._pending.append((upper, ref))
        if len(self._pending) >= self._flush_size:
            self._flush()
        return True

    def _flush(self) -> None:
        pending, self._pending = self._pending, []
        pending.sort(key=lambda item: item[0], reverse=True)
        best = self._best
        for upper, ref in pending:
            if upper < self.threshold():
                break
            item = self._resolve(ref)
            if item is None:
                continue
            sim, started, segment_id = item
            if not (isinstance(sim, float) and math.isfinite(sim) and sim > 0):
                continue
            key = (sim, -db.order_time(started), -segment_id)
            if len(best) < self.limit:
                heappush(best, key)
            elif key > best[0]:
                heapreplace(best, key)

    def finish(self) -> list[Match]:
        self._flush()
        return [
            (-negative_id, -negative_started, -sim)
            for sim, negative_started, negative_id in sorted(self._best, reverse=True)
        ]


def _offer_block(
    collectors: list[_Collector],
    scored: list[tuple[list[float], float] | None],
    count: int,
    ref: Callable[[int], object],
    exact: Callable[[int, tuple[float, ...]], float | None],
) -> None:
    for collector, result in zip(collectors, scored, strict=True):
        if result is None:
            for index in range(count):
                sim = exact(index, collector.query)
                if sim is not None and math.isfinite(sim):
                    collector.offer(sim, sim, ref(index))
            continue
        scores, bound = result
        threshold = collector.threshold()
        if threshold > -math.inf:
            cut = threshold - bound
            order = [index for index, score in enumerate(scores) if score >= cut]
        else:
            order = range(count)
        for index in sorted(order, key=scores.__getitem__, reverse=True):
            score = scores[index]
            if not collector.offer(score - bound, score + bound, ref(index)):
                break


@dataclass(frozen=True)
class Cursor:
    offset: int = 0
    text_offset: int = 0

    def __post_init__(self) -> None:
        if not (0 <= self.offset < 2**63 and 0 <= self.text_offset < 2**63):
            raise ValueError("cursor offsets must be nonnegative SQLite integers")


@dataclass(frozen=True)
class SessionSummary:
    session_id: int
    started_at: float
    ended_at: float | None
    recording_count: int
    last_recorded_at: float | None
    recording_ids: list[int]
    recording_ids_truncated: bool


@dataclass(frozen=True)
class SessionPage:
    sessions: list[SessionSummary]
    truncated: bool = False
    next_cursor: Cursor | None = None


@dataclass(frozen=True)
class Excerpt:
    segment_id: int
    recording_id: int
    track: str
    start_seconds: float
    end_seconds: float
    text: str
    text_offset: int
    session_id: int = 0
    recorded_at: float = 0.0
    # Search results only: "strong" (lexical hit, or reranker logit > 0) or "weak".
    match: str | None = None


@dataclass(frozen=True)
class Page:
    segments: list[Excerpt]
    truncated: bool = False
    next_cursor: Cursor | None = None
    # Search results only. Describes the whole ranked result, not only this page: True when
    # the search has results but none of them is a strong match, so page 2 of a search with a
    # strong hit on page 1 is False. An empty page (no results, or a cursor past the end) is
    # always False.
    no_match: bool = False


def paginate(
    rows: Iterable[sqlite3.Row],
    cursor: Cursor,
    limit: int,
    excerpt: Callable[[sqlite3.Row, str, int], T],
) -> tuple[list[T], Cursor | None]:
    items = []
    remaining = PAGE_TEXT_MAX
    for offset, row in enumerate(rows, cursor.offset):
        start = cursor.text_offset if offset == cursor.offset else 0
        if len(items) == limit or remaining == 0:
            return items, Cursor(offset, start)
        text = row["text"][start : start + min(TEXT_MAX, remaining)]
        if not text:
            continue
        items.append(excerpt(row, text, start))
        remaining -= len(text)
        if start + len(text) < len(row["text"]):
            return items, Cursor(offset, start + len(text))
    return items, None


def _excerpt(row: sqlite3.Row, text: str, start: int) -> Excerpt:
    return Excerpt(
        row["id"],
        row["recording_id"],
        row["track"],
        row["start_seconds"],
        row["end_seconds"],
        text,
        start,
        row["session_id"],
        row["recorded_at"],
    )


def _page(rows: Iterable[sqlite3.Row], cursor: Cursor, limit: int) -> Page:
    segments, next_cursor = paginate(rows, cursor, limit, _excerpt)
    return Page(segments, next_cursor is not None, next_cursor)


def _exact_fp16(unpack: Callable, blob: object, query: tuple[float, ...]) -> float | None:
    """Exact float64 similarity of one stored FP16 vector, or None when it cannot be scored."""
    try:
        sim = _dot_python(unpack(blob), query)
    except (ValueError, OverflowError, TypeError, struct.error):
        # A corrupt row (for example +Inf and -Inf, which math.fsum rejects) is skipped.
        return None
    return sim if math.isfinite(sim) else None


def _memoized_exact(unpack: Callable, query: tuple[float, ...]) -> Callable[[bytes], float | None]:
    cache: dict[bytes, float | None] = {}

    def exact(blob: bytes) -> float | None:
        try:
            return cache[blob]
        except KeyError:
            pass
        sim = _exact_fp16(unpack, blob, query)
        if len(cache) < _EXACT_CACHE_MAX:
            cache[blob] = sim
        return sim

    return exact


def _legacy_vector(raw: object, dim: int) -> tuple[float, ...] | None:
    try:
        vector = unpack_vector(raw)
    except (ValueError, TypeError, OverflowError, RecursionError):
        return None
    return vector if len(vector) == dim else None


def _scan_sql(
    conn: sqlite3.Connection,
    model: str,
    queries: list[tuple[float, ...]],
    clauses: list[str],
    params: list[object],
) -> list[list[Match]]:
    """Score queries of one dimension in a single pass over the SQLite embedding rows."""
    dim = len(queries[0])
    row_bytes = dim * 2
    unpack = struct.Struct(f"<{dim}e").unpack
    where = " AND ".join(["e.model = ?", *clauses])
    cursor = conn.execute(
        f"""SELECT e.segment_id, r.started_at, e.vector FROM segment_embeddings e
        JOIN segments s ON s.id = e.segment_id
        JOIN recordings r ON r.id = s.recording_id
        WHERE {where}""",
        [model, *params],
    )

    def resolver(query: tuple[float, ...]) -> Resolve:
        exact = _memoized_exact(unpack, query)

        def resolve(ref: object) -> tuple[float, float, int] | None:
            segment_id, started_at, vector, sim = ref
            if sim is None:
                sim = exact(vector)
                if sim is None:
                    return None
            return sim, started_at, segment_id

        return resolve

    collectors = [_Collector(query, VECTOR_CANDIDATES, resolver(query)) for query in queries]
    accel = _get_accelerate() if dim >= _ACCELERATE_MIN_DIM else None
    scorer = accel.scorer(dim, queries) if accel is not None else None
    while True:
        batch = cursor.fetchmany(_VECTOR_CHUNK)
        if not batch:
            break
        block: list[tuple[int, float, bytes]] = []
        for row in batch:
            raw = row["vector"]
            if isinstance(raw, (bytes, bytearray, memoryview)):
                if len(raw) == row_bytes:
                    block.append((row["segment_id"], row["started_at"], bytes(raw)))
                continue
            vector = _legacy_vector(raw, dim)
            if vector is None:
                continue
            for collector in collectors:
                try:
                    sim = _dot_python(vector, collector.query)
                except (ValueError, OverflowError):
                    break
                if math.isfinite(sim):
                    ref = (row["segment_id"], row["started_at"], None, sim)
                    collector.offer(sim, sim, ref)
        if not block:
            continue

        def ref(index: int) -> object:
            segment_id, started_at, blob = block[index]
            return (segment_id, started_at, blob, None)

        def exact(index: int, query: tuple[float, ...]) -> float | None:
            return _exact_fp16(unpack, block[index][2], query)

        if scorer is not None:
            for index, (_, _, blob) in enumerate(block):
                scorer.f16[index * row_bytes : (index + 1) * row_bytes] = blob
            _offer_block(collectors, scorer.score(len(block)), len(block), ref, exact)
        else:
            _offer_block(collectors, [None] * len(collectors), len(block), ref, exact)
    return [collector.finish() for collector in collectors]


def _scan_snapshot(
    snapshot: Snapshot,
    queries: list[tuple[float, ...]],
    since: float | None,
    until: float | None,
    session_id: int | None,
    recording_id: int | None,
) -> list[list[Match]]:
    """Score queries over the contiguous time slice of a validated snapshot."""
    dim = snapshot.dim
    row_bytes = snapshot.row_bytes
    unpack = struct.Struct(f"<{dim}e").unpack
    lo, hi = snapshot.slice_range(since, until)
    collectors = [
        _Collector(query, VECTOR_CANDIDATES, _snapshot_resolver(snapshot, query, unpack))
        for query in queries
    ]

    accel = _get_accelerate() if dim >= _ACCELERATE_MIN_DIM else None
    scorer = accel.scorer(dim, queries) if accel is not None else None
    recs = snapshot.recording_ids
    sessions = snapshot.session_ids
    scoped = session_id is not None or recording_id is not None
    for block_start in range(lo, hi, _VECTOR_CHUNK):
        block_end = min(hi, block_start + _VECTOR_CHUNK)
        if scoped:
            rows = [
                index
                for index in range(block_start, block_end)
                if (recording_id is None or recs[index] == recording_id)
                and (session_id is None or sessions[index] == session_id)
            ]
            if not rows:
                continue
        else:
            rows = range(block_start, block_end)

        def ref(position: int, rows=rows) -> object:
            return rows[position]

        def exact(position: int, query: tuple[float, ...], rows=rows) -> float | None:
            return _exact_fp16(unpack, snapshot.row(rows[position]), query)

        if scorer is not None:
            if isinstance(rows, range):
                size = (block_end - block_start) * row_bytes
                scorer.f16[:size] = snapshot.matrix[block_start * row_bytes : block_end * row_bytes]
            else:
                for position, index in enumerate(rows):
                    scorer.f16[position * row_bytes : (position + 1) * row_bytes] = snapshot.row(
                        index
                    )
            scored = scorer.score(len(rows))
        else:
            scored = [None] * len(collectors)
        _offer_block(collectors, scored, len(rows), ref, exact)
    return [collector.finish() for collector in collectors]


def _snapshot_resolver(snapshot: Snapshot, query: tuple[float, ...], unpack: Callable) -> Resolve:
    """Map a candidate row index back to (exact similarity, started_at, segment_id)."""
    count = snapshot.count
    exact = _memoized_exact(unpack, query)

    def resolve(index: object) -> tuple[float, float, int] | None:
        if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < count:
            # Fail closed: a negative (e.g. -1 sentinel) or out-of-range row never wraps.
            logger.warning("Ignoring an out-of-range vector snapshot row.")
            return None
        sim = exact(bytes(snapshot.row(index)))
        if sim is None:
            return None
        return sim, snapshot.recorded_at[index], snapshot.ids[index]

    return resolve


def _verify_vector_hits(
    conn: sqlite3.Connection,
    model: str,
    queries: list[tuple[float, ...]],
    found: list[list[Match]],
    clauses: list[str],
    params: list[object],
) -> bool:
    """True when every hit exists in this read transaction, in scope, with the same score.

    Guards against a snapshot whose header matches but whose rows do not (for example a
    copied database that reached the same state): each hit's row is fetched with the scope
    filters reapplied in SQL and rescored from the stored vector.
    """
    ids = sorted({segment_id for hits in found for segment_id, _, _ in hits})
    if not ids:
        return True
    placeholders = ", ".join("?" for _ in ids)
    where = " AND ".join(["e.model = ?", f"s.id IN ({placeholders})", *clauses])
    rows = {
        row[0]: (row[1], row[2])
        for row in conn.execute(
            f"""SELECT s.id, r.started_at, e.vector FROM segment_embeddings e
            JOIN segments s ON s.id = e.segment_id
            JOIN recordings r ON r.id = s.recording_id
            WHERE {where}""",
            [model, *ids, *params],
        )
    }
    for query, hits in zip(queries, found, strict=True):
        unpack = struct.Struct(f"<{len(query)}e").unpack
        for segment_id, started, score in hits:
            row = rows.get(segment_id)
            if row is None or db.order_time(row[0]) != started:
                return False
            blob = row[1]
            if not isinstance(blob, bytes) or len(blob) != 2 * len(query):
                return False
            sim = _exact_fp16(unpack, blob, query)
            if sim is None or -sim != score:
                return False
    return True


def _vector_matches(
    conn: sqlite3.Connection,
    model: str,
    query: tuple[float, ...],
    *,
    since: float | None = None,
    until: float | None = None,
    session_id: int | None = None,
    recording_id: int | None = None,
) -> list[Match]:
    """Exact top VECTOR_CANDIDATES by cosine similarity using the SQLite scan."""
    return _vector_matches_many(
        conn,
        model,
        [query],
        since=since,
        until=until,
        session_id=session_id,
        recording_id=recording_id,
    )[0]


def _vector_matches_many(
    conn: sqlite3.Connection,
    model: str,
    queries: list[tuple[float, ...]],
    *,
    since: float | None = None,
    until: float | None = None,
    session_id: int | None = None,
    recording_id: int | None = None,
    snapshot: Snapshot | None = None,
) -> list[list[Match]]:
    """Score all queries in one pass, over the snapshot when one matches their dimension."""
    if VECTOR_CANDIDATES < 1 or not queries:
        return [[] for _ in queries]
    clauses, params = db._scope_filters(since, until, session_id, recording_id)
    results: list[list[Match]] = [[] for _ in queries]
    groups: dict[int, list[int]] = defaultdict(list)
    for position, query in enumerate(queries):
        groups[len(query)].append(position)
    for dim, positions in groups.items():
        group = [queries[position] for position in positions]
        if snapshot is not None and snapshot.dim == dim:
            matches = _scan_snapshot(snapshot, group, since, until, session_id, recording_id)
        else:
            matches = _scan_sql(conn, model, group, clauses, params)
        for position, found in zip(positions, matches, strict=True):
            results[position] = found
    return results


def _fuse(*sources: Iterable[tuple[int, float, float] | sqlite3.Row]) -> list[int]:
    # Reciprocal rank fusion. Equal scores within a source share a rank.
    scores: dict[int, float] = defaultdict(float)
    started_at: dict[int, float] = {}
    for source in sources:
        previous = None
        rank = 1
        for position, (segment_id, started, score) in enumerate(source, 1):
            if score != previous:
                rank = position
                previous = score
            scores[segment_id] += 1 / (60 + rank)
            # Keep the first valid start; a non-finite one never overwrites it or sorts.
            started = db.order_time(started)
            if started_at.get(segment_id, math.inf) == math.inf:
                started_at[segment_id] = started
    return sorted(
        scores, key=lambda segment_id: (-scores[segment_id], started_at[segment_id], segment_id)
    )


def _dedupe_temporal(
    ordered_ids: list[int],
    strong: set[int],
    rows: dict[int, sqlite3.Row],
    window_seconds: float,
) -> list[int]:
    """Keep the highest-ranked hit within +-window_seconds per recording, strong hits first.

    Runs after stage 2 like _drop_overlapping, so a weak hit can never remove a strong one.
    """
    if window_seconds <= 0 or len(ordered_ids) <= 1:
        return ordered_ids
    kept: set[int] = set()
    accepted_times: dict[int, list[float]] = defaultdict(list)
    for pass_strong in (True, False):
        for segment_id in ordered_ids:
            if (segment_id in strong) != pass_strong:
                continue
            row = rows.get(segment_id)
            if row is None:
                continue
            start_seconds = row["start_seconds"]
            accepted = accepted_times[row["recording_id"]]
            if any(abs(start_seconds - prev) <= window_seconds for prev in accepted):
                continue
            accepted.append(start_seconds)
            kept.add(segment_id)
    return [segment_id for segment_id in ordered_ids if segment_id in kept]


def _rerank(
    ordered_ids: list[int],
    lexical: set[int],
    logits: dict[int, float] | None,
    pool_size: int,
) -> tuple[list[int], set[int]]:
    """Stage-2 ordering and the strong set.

    Without logits the stage-1 order stays and strong means lexical. With logits the first
    pool_size stage-1 hits are split into tier 1 (lexical or logit > 0) and tier 2, each
    ordered by logit desc, stage-1 rank, segment_id. Hits beyond the pool follow in stage-1
    order and are strong only when lexical.
    """
    if logits is None:
        return list(ordered_ids), {item for item in ordered_ids if item in lexical}
    pool = ordered_ids[:pool_size]
    rank = {segment_id: position for position, segment_id in enumerate(ordered_ids)}
    strong = {
        segment_id
        for segment_id in pool
        if segment_id in lexical or logits.get(segment_id, -math.inf) > 0.0
    }
    pool = sorted(
        pool,
        key=lambda segment_id: (
            0 if segment_id in strong else 1,
            -logits.get(segment_id, -math.inf),
            rank[segment_id],
            segment_id,
        ),
    )
    rest = ordered_ids[pool_size:]
    strong.update(segment_id for segment_id in rest if segment_id in lexical)
    return pool + rest, strong


def _drop_overlapping(
    ordered_ids: list[int], strong: set[int], rows: dict[int, sqlite3.Row]
) -> list[int]:
    """Drop the later-ranked of two hits in one recording that overlap by more than half.

    Strong hits are placed first so a weak hit can never remove a strong one.
    """
    kept: set[int] = set()
    accepted: dict[int, list[tuple[float, float]]] = defaultdict(list)
    for pass_strong in (True, False):
        for segment_id in ordered_ids:
            if (segment_id in strong) != pass_strong:
                continue
            row = rows.get(segment_id)
            if row is None:
                continue
            start, end = row["start_seconds"], row["end_seconds"]
            duplicate = False
            for other_start, other_end in accepted[row["recording_id"]]:
                overlap = min(end, other_end) - max(start, other_start)
                shorter = min(end - start, other_end - other_start)
                if shorter > 0 and overlap / shorter > OVERLAP_DUPLICATE_RATIO:
                    duplicate = True
                    break
            if duplicate:
                continue
            accepted[row["recording_id"]].append((start, end))
            kept.add(segment_id)
    return [segment_id for segment_id in ordered_ids if segment_id in kept]


def _check_search_args(
    limit: int,
    dedupe_seconds: float,
    since: float | None,
    until: float | None,
    session_id: int | None,
    recording_id: int | None,
) -> None:
    if limit < 1:
        raise ValueError("limit must be positive")
    if not (math.isfinite(dedupe_seconds) and dedupe_seconds >= 0):
        raise ValueError("dedupe_seconds must be finite and nonnegative")
    if since is not None and not math.isfinite(since):
        raise ValueError("since must be finite")
    if until is not None and not math.isfinite(until):
        raise ValueError("until must be finite")
    db.check_scope_id("session_id", session_id)
    db.check_scope_id("recording_id", recording_id)


class TranscriptSearch:
    def __init__(
        self,
        path: Path,
        model: str,
        load_embedder: EmbeddingLoader | None = None,
        *,
        load_reranker: RerankerLoader | None = None,
        reranker_model: str = "",
        rerank_candidates: int = RERANK_DEFAULT,
    ) -> None:
        if (
            isinstance(rerank_candidates, bool)
            or not isinstance(rerank_candidates, int)
            or not 1 <= rerank_candidates <= RERANK_MAX
        ):
            raise ValueError(f"rerank_candidates must be an integer from 1 to {RERANK_MAX}")
        if load_reranker is not None and not reranker_model.strip():
            raise ValueError("reranker_model must be set when a reranker loader is given")
        self.path = path
        self.model = model
        self.reranker_model = reranker_model
        self.rerank_candidates = rerank_candidates
        self._load_embedder = load_embedder
        self._embedder: Embedder | None = None
        self._embedder_loaded = False
        self._load_reranker = load_reranker
        self._reranker: Reranker | None = None
        self._reranker_loaded = False
        # Adapters disabled after a load-type failure; closed with the instance.
        self._disabled: list[object] = []
        self._adapter_lock = threading.Lock()
        self._data_dir = data_dir_for(path)
        self._lock = threading.Lock()
        self._snapshot: Snapshot | None = None
        self._rejected_snapshot: tuple | None = None
        self._closed = False

    @property
    def embedder(self) -> Embedder | None:
        # Concurrent callers wait for one load; the result is published once it is settled.
        with self._adapter_lock:
            if self._closed:
                return None
            if not self._embedder_loaded:
                if self._load_embedder is not None:
                    self._embedder = load_embedding(self._load_embedder, self.model)
                self._embedder_loaded = True
            return self._embedder

    @property
    def reranker(self) -> Reranker | None:
        with self._adapter_lock:
            if self._closed:
                return None
            if not self._reranker_loaded:
                if self._load_reranker is not None:
                    try:
                        self._reranker = self._load_reranker(self.reranker_model)
                    except Exception:
                        logger.warning(
                            "Could not initialize the local reranker. Using stage-1 order."
                        )
                        self._reranker = None
                self._reranker_loaded = True
            return self._reranker

    def _disable(self, adapter: object) -> None:
        """Stop using an adapter whose model could not load, instead of retrying per query."""
        with self._adapter_lock:
            if adapter is None or adapter in self._disabled:
                return
            if adapter is self._embedder:
                self._embedder = None
                kind = "embedding model"
            elif adapter is self._reranker:
                self._reranker = None
                kind = "reranker"
            else:
                return
            self._disabled.append(adapter)
        logger.warning("The local %s could not load. It stays off until Mika restarts.", kind)

    def close(self) -> None:
        """Unmap the vector snapshot and close loaded adapters. Safe to call repeatedly."""
        with self._adapter_lock:
            self._closed = True
            adapters = (self._reranker, self._embedder, *self._disabled)
            self._reranker = None
            self._embedder = None
            self._disabled = []
        with self._lock:
            # Searches check _closed under this lock, so none maps the snapshot again.
            self._drop_snapshot()
        for adapter in adapters:
            hook = getattr(adapter, "close", None)
            if callable(hook):
                try:
                    hook()
                except Exception:
                    logger.warning("Failed to close a search adapter cleanly.")

    def __enter__(self) -> "TranscriptSearch":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def _drop_snapshot(self) -> None:
        snapshot, self._snapshot = self._snapshot, None
        if snapshot is not None:
            snapshot.close()

    def _usable_snapshot(
        self, conn: sqlite3.Connection
    ) -> tuple[Snapshot | None, db.IndexState | None]:
        """Return a snapshot matching this read transaction (or None) and the state read.

        The caller holds self._lock. Rejections are remembered per (file, DB state), so a
        file rejected by an older read transaction is tried again once the state changes.
        """
        if self._closed:
            return None, None
        state = db.read_index_state(conn)
        snapshot = self._snapshot
        if snapshot is not None:
            if snapshot.matches(state) and snapshot.intact():
                return snapshot, state
            self._drop_snapshot()
        if state is None:
            return None, None
        try:
            info = os.lstat(snapshot_path(self._data_dir, self.model))
        except OSError:
            return None, state
        key = (file_identity(info), state)
        if key == self._rejected_snapshot:
            return None, state
        try:
            snapshot = Snapshot(self._data_dir, self.model, expected=state)
        except FileNotFoundError:
            return None, state
        except StaleSnapshot:
            # Older or foreign state: wait for the writer to publish a new file.
            self._rejected_snapshot = key
            return None, state
        except Exception as exc:
            logger.warning("Vector snapshot disabled (%s). Using the SQLite scan.", exc)
            self._rejected_snapshot = key
            return None, state
        self._snapshot = snapshot
        return snapshot, state

    def _vector_stage(
        self,
        conn: sqlite3.Connection,
        queries: list[tuple[float, ...]],
        *,
        since: float | None,
        until: float | None,
        session_id: int | None,
        recording_id: int | None,
    ) -> list[list[Match]]:
        scope = {
            "since": since,
            "until": until,
            "session_id": session_id,
            "recording_id": recording_id,
        }
        with self._lock:
            snapshot, state = self._usable_snapshot(conn)
            found = _vector_matches_many(conn, self.model, queries, snapshot=snapshot, **scope)
            if snapshot is None:
                return found
            mapped = [
                position for position, query in enumerate(queries) if len(query) == snapshot.dim
            ]
            clauses, params = db._scope_filters(since, until, session_id, recording_id)
            if _verify_vector_hits(
                conn,
                self.model,
                [queries[position] for position in mapped],
                [found[position] for position in mapped],
                clauses,
                params,
            ):
                return found
            logger.warning("Vector snapshot disagrees with the database. Using the SQLite scan.")
            self._rejected_snapshot = (snapshot.identity, state)
            self._drop_snapshot()
            return _vector_matches_many(conn, self.model, queries, **scope)

    def list_sessions(
        self,
        since: float | None = None,
        until: float | None = None,
        limit: int = SEARCH_DEFAULT,
        cursor: Cursor | None = None,
    ) -> SessionPage:
        """List sessions newest first by inclusive Unix start time, even without transcripts."""
        if type(limit) is not int or not 1 <= limit <= SEARCH_MAX:
            raise ValueError(f"limit must be an integer from 1 to {SEARCH_MAX}")
        for value in (since, until):
            if value is not None and (
                type(value) not in (int, float)
                or not -sys.float_info.max <= value <= sys.float_info.max
            ):
                raise ValueError("since and until must be finite Unix timestamps")
        since = float(since) if since is not None else None
        until = float(until) if until is not None else None
        if cursor is None:
            cursor = Cursor()
        if (
            not isinstance(cursor, Cursor)
            or type(cursor.offset) is not int
            or type(cursor.text_offset) is not int
            or cursor.text_offset
        ):
            raise ValueError("expected a session cursor without a text offset")
        with db.open_db(self.path, read_only=True) as conn:
            conn.execute("BEGIN")
            rows = conn.execute(
                """SELECT id, started_at, ended_at FROM sessions
                   WHERE (? IS NULL OR started_at >= ?) AND (? IS NULL OR started_at <= ?)
                   ORDER BY started_at DESC, id DESC LIMIT ? OFFSET ?""",
                (since, since, until, until, limit + 1, cursor.offset),
            ).fetchall()
            if not rows:
                return SessionPage([])
            next_cursor = Cursor(cursor.offset + limit) if len(rows) > limit else None
            rows = rows[:limit]
            # Rank just this page's recordings in one pass, keeping the full aggregates.
            placeholders = ",".join("?" for _ in rows)
            recordings = conn.execute(
                f"""WITH ranked AS (
                    SELECT session_id, id,
                        count(*) OVER (PARTITION BY session_id) AS total,
                        max(started_at + duration_seconds) OVER (PARTITION BY session_id) AS last,
                        row_number() OVER (
                            PARTITION BY session_id ORDER BY started_at DESC, id DESC
                        ) AS pos
                    FROM recordings WHERE session_id IN ({placeholders})
                )
                SELECT session_id, id, total, last FROM ranked
                WHERE pos <= ? ORDER BY session_id, pos""",
                (*[row["id"] for row in rows], SESSION_RECORDINGS_MAX),
            )
            ids = defaultdict(list)
            totals = {}
            for sid, rid, count, last in recordings:
                ids[sid].append(rid)
                totals[sid] = count, last
            sessions = []
            for sid, start, end in rows:
                count, last = totals.get(sid, (0, None))
                sessions.append(
                    SessionSummary(sid, start, end, count, last, ids[sid], count > len(ids[sid]))
                )
            return SessionPage(sessions, next_cursor is not None, next_cursor)

    def search_recordings(
        self,
        query: str,
        limit: int = SEARCH_DEFAULT,
        cursor: Cursor = Cursor(),
        *,
        since: float | None = None,
        until: float | None = None,
        dedupe_seconds: float = 0.0,
        session_id: int | None = None,
        recording_id: int | None = None,
    ) -> Page:
        return self._search(
            [query],
            limit,
            cursor,
            since=since,
            until=until,
            dedupe_seconds=dedupe_seconds,
            session_id=session_id,
            recording_id=recording_id,
        )[0]

    def search_many(
        self,
        queries: Iterable[str],
        limit: int = SEARCH_DEFAULT,
        *,
        since: float | None = None,
        until: float | None = None,
        dedupe_seconds: float = 0.0,
        session_id: int | None = None,
        recording_id: int | None = None,
    ) -> list[Page]:
        """Run 1-5 searches in one read transaction; pages follow the input order.

        A blank (empty or whitespace-only) query yields an empty page, as in search_recordings.
        """
        if isinstance(queries, str):
            raise ValueError("queries must be a list of strings, not a string")
        items = list(islice(queries, QUERIES_MAX + 1))
        if not 1 <= len(items) <= QUERIES_MAX:
            raise ValueError(f"queries must contain 1 to {QUERIES_MAX} items")
        if not all(isinstance(item, str) for item in items):
            raise ValueError("every query must be a string")
        return self._search(
            items,
            limit,
            Cursor(),
            since=since,
            until=until,
            dedupe_seconds=dedupe_seconds,
            session_id=session_id,
            recording_id=recording_id,
        )

    def _search(
        self,
        queries: list[str],
        limit: int,
        cursor: Cursor,
        *,
        since: float | None,
        until: float | None,
        dedupe_seconds: float,
        session_id: int | None,
        recording_id: int | None,
    ) -> list[Page]:
        _check_search_args(limit, dedupe_seconds, since, until, session_id, recording_id)
        limit = min(limit, SEARCH_MAX)
        stripped = [db.clip_query(query) for query in queries]
        pages = [Page([]) for _ in stripped]
        active = [position for position, query in enumerate(stripped) if query]
        with db.open_db(self.path, read_only=True) as conn:
            conn.execute("BEGIN")
            if not active or (since is not None and until is not None and since > until):
                return pages
            vectors: dict[int, list[Match]] = {}
            embedder = self.embedder
            if embedder is not None:
                encoded = encode_queries_detailed(
                    embedder, [stripped[position] for position in active]
                )
                usable = []
                failed = [vector for vector in encoded if isinstance(vector, BaseException)]
                if failed:
                    logger.warning("Could not embed the search query. Using FTS.")
                    if any(is_load_error(vector) for vector in failed):
                        self._disable(embedder)
                for position, vector in zip(active, encoded, strict=True):
                    if not isinstance(vector, BaseException):
                        usable.append((position, vector))
                if usable:
                    found = self._vector_stage(
                        conn,
                        [vector for _, vector in usable],
                        since=since,
                        until=until,
                        session_id=session_id,
                        recording_id=recording_id,
                    )
                    vectors = {position: hits for (position, _), hits in zip(usable, found)}
            for position in active:
                pages[position] = self._rank(
                    conn,
                    stripped[position],
                    vectors.get(position, []),
                    limit,
                    cursor,
                    since=since,
                    until=until,
                    dedupe_seconds=dedupe_seconds,
                    session_id=session_id,
                    recording_id=recording_id,
                )
        return pages

    def _rank(
        self,
        conn: sqlite3.Connection,
        query: str,
        vectors: list[Match],
        limit: int,
        cursor: Cursor,
        *,
        since: float | None,
        until: float | None,
        dedupe_seconds: float,
        session_id: int | None,
        recording_id: int | None,
    ) -> Page:
        fts_hits = db.ranked_segment_matches(
            conn,
            query,
            since=since,
            until=until,
            session_id=session_id,
            recording_id=recording_id,
        )
        lexical = {segment_id for segment_id, _, _ in fts_hits}
        ids = _fuse(fts_hits, vectors)
        if not ids:
            return Page([])
        # Reapply the scope in SQL: candidates must never widen what the caller asked for.
        clauses, params = db._scope_filters(since, until, session_id, recording_id)
        placeholders = ", ".join("?" for _ in ids)
        where = " AND ".join([f"s.id IN ({placeholders})", *clauses])
        rows = {
            row["id"]: row
            for row in conn.execute(
                f"SELECT s.id, s.recording_id, s.start_seconds, s.end_seconds"
                f" {_SEGMENT_FROM} WHERE {where}",
                [*ids, *params],
            )
        }
        ids = [segment_id for segment_id in ids if segment_id in rows]
        logits = self._logits(conn, query, ids[: self.rerank_candidates])
        ids, strong = _rerank(ids, lexical, logits, self.rerank_candidates)
        ids = _drop_overlapping(ids, strong, rows)
        ids = _dedupe_temporal(ids, strong, rows, dedupe_seconds)
        no_match = bool(ids) and not any(segment_id in strong for segment_id in ids)
        window = ids[cursor.offset : cursor.offset + limit + 1]
        if not window:
            return Page([])
        placeholders = ", ".join("?" for _ in window)
        page_rows = {
            row["id"]: row
            for row in conn.execute(f"{_SEGMENTS} WHERE s.id IN ({placeholders})", window)
        }

        def excerpt(row: sqlite3.Row, text: str, start: int) -> Excerpt:
            label = "strong" if row["id"] in strong else "weak"
            return replace(_excerpt(row, text, start), match=label)

        segments, next_cursor = paginate(
            (page_rows[segment_id] for segment_id in window), cursor, limit, excerpt
        )
        return Page(segments, next_cursor is not None, next_cursor, no_match and bool(segments))

    def _logits(
        self, conn: sqlite3.Connection, query: str, pool: list[int]
    ) -> dict[int, float] | None:
        if self._load_reranker is None or not pool:
            return None
        reranker = self.reranker
        if reranker is None:
            return None
        placeholders = ", ".join("?" for _ in pool)
        prefixes = {
            row["id"]: row["text"][:RERANK_TEXT_MAX]
            for row in conn.execute(
                f"SELECT id, text FROM segments WHERE id IN ({placeholders})", pool
            )
        }
        documents = [prefixes[segment_id] for segment_id in pool]
        try:
            raw = list(reranker.score(query, documents))
            if len(raw) != len(documents):
                raise ValueError("reranker returned a different number of scores")
            scores = [float(value) for value in raw]
        except Exception as exc:
            logger.warning("Could not rerank the search results. Using stage-1 order.")
            if is_load_error(exc):
                self._disable(reranker)
            return None
        return {
            segment_id: score if math.isfinite(score) else -math.inf
            for segment_id, score in zip(pool, scores, strict=True)
        }

    def read_transcript(self, recording_id: int, cursor: Cursor = Cursor()) -> Page:
        return self._read(recording_id, cursor)

    def get_context(
        self,
        recording_id: int,
        seconds: float,
        before_seconds: float = CONTEXT_DEFAULT,
        after_seconds: float = CONTEXT_DEFAULT,
        cursor: Cursor = Cursor(),
        *,
        all_tracks: bool = False,
    ) -> Page:
        if not all(
            math.isfinite(value) and value >= 0
            for value in (seconds, before_seconds, after_seconds)
        ):
            raise ValueError("seconds and context windows must be finite and nonnegative")
        lower = seconds - min(before_seconds, CONTEXT_MAX)
        upper = seconds + min(after_seconds, CONTEXT_MAX)
        if not all_tracks:
            lower = max(0.0, lower)
        return self._read(
            recording_id,
            cursor,
            (lower, upper),
            all_tracks=all_tracks,
        )

    def _read(
        self,
        recording_id: int,
        cursor: Cursor,
        window: tuple[float, float] | None = None,
        *,
        all_tracks: bool = False,
    ) -> Page:
        with db.open_db(self.path, read_only=True) as conn:
            if not -(2**63) <= recording_id < 2**63:
                return Page([])
            if all_tracks and window is not None:
                anchor = db.get_recording(conn, recording_id)
                if anchor is None:
                    return Page([])
                abs_start = anchor["started_at"] + window[0]
                abs_end = anchor["started_at"] + window[1]
                rows = conn.execute(
                    f"""{_SEGMENTS}
                    WHERE r.session_id = ?
                        AND (r.started_at + s.end_seconds) >= ?
                        AND s.absolute_start <= ?
                    ORDER BY s.absolute_start, s.id
                    LIMIT ? OFFSET ?""",
                    (anchor["session_id"], abs_start, abs_end, SEGMENT_MAX + 1, cursor.offset),
                )
                return _page(rows, cursor, SEGMENT_MAX)
            predicate = "s.recording_id=?"
            params: tuple[object, ...] = (recording_id,)
            if window is not None:
                predicate += " AND s.end_seconds >= ? AND s.start_seconds <= ?"
                params += window
            rows = conn.execute(
                f"""{_SEGMENTS} WHERE {predicate} ORDER BY s.start_seconds, s.id
                LIMIT ? OFFSET ?""",
                (*params, SEGMENT_MAX + 1, cursor.offset),
            )
            return _page(rows, cursor, SEGMENT_MAX)
