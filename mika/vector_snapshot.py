"""Read-only, memory-mapped FP16 vector snapshots that readers validate against the DB.

The writer builds one file per embedding model next to the database:

    <data_dir>/index/vectors-<sha256(model)[:16]>.bin

Layout (little-endian; every section starts on a 64-byte boundary):

    header   HEADER_SIZE bytes (see _HEADER)
    ids      int64[count]    segment_id
    starts   float64[count]  segments.absolute_start (NULL stored as -inf, sorted first)
    recs     int64[count]    segments.recording_id
    sessions int64[count]    recordings.session_id
    recorded float64[count]  recordings.started_at (tie-break key of the SQLite scan)
    matrix   float16[count * dim], row-major

Rows are sorted by (absolute_start, segment_id) so time ranges map to one contiguous slice.
The header carries the DB index state it was built from (store_id, embedding_generation,
generation_token and PRAGMA schema_version) and the SHA-256 of everything after the header.
Readers use a snapshot only while that state still matches the database, and verify the
digest and the column invariants once per mapping, in fixed-size blocks.
"""

import bisect
import hashlib
import logging
import math
import mmap
import operator
import os
import sqlite3
import stat
import struct
import sys
from array import array
from collections import Counter
from collections.abc import Iterator
from itertools import islice
from pathlib import Path

from mika import db

logger = logging.getLogger(__name__)

MAGIC = b"MIKAVEC1"
FORMAT_VERSION = 2
HEADER_SIZE = 256
_ALIGN = 64
# magic, version, header size, store id (ascii hex, padded), sha256(model), generation,
# generation token (ascii hex, padded), schema_version, dim, reserved, count, null count,
# six section offsets and the file size (recomputed and checked on load), sha256(payload).
_HEADER = struct.Struct("<8sII32s32sq16sqIIQQ6QQ32s")
assert _HEADER.size <= HEADER_SIZE
INDEX_DIR = "index"
# Exponent bits of the high byte of an IEEE half: all ones means Inf or NaN.
_FINITE_HIGH_BYTES = bytes(b for b in range(256) if b & 0x7C != 0x7C)
# Rows written or validated per step, and bytes hashed or scanned per step. Both bound the
# memory a build or a load needs, whatever the store size.
_ROW_BLOCK = 8192
_BYTE_BLOCK = 1 << 20


class SnapshotError(Exception):
    """A snapshot file is missing, unsafe, inconsistent or corrupt."""


class StaleSnapshot(SnapshotError):
    """A well-formed snapshot built from another store, generation or schema."""


def model_digest(model: str) -> bytes:
    return hashlib.sha256(model.encode("utf-8")).digest()


def snapshot_name(model: str) -> str:
    return f"vectors-{model_digest(model).hex()[:16]}.bin"


def data_dir_for(db_path: Path) -> Path:
    return Path(db_path).resolve().parent


def snapshot_path(data_dir: Path, model: str) -> Path:
    return Path(data_dir) / INDEX_DIR / snapshot_name(model)


def _align(value: int) -> int:
    return (value + _ALIGN - 1) // _ALIGN * _ALIGN


def _layout(count: int, dim: int) -> tuple[list[int], int]:
    """Return the offsets of the five metadata columns and the matrix, and the file size."""
    offsets = []
    position = HEADER_SIZE
    for _ in range(5):
        offsets.append(position)
        position = _align(position + 8 * count)
    offsets.append(position)
    return offsets, position + 2 * dim * count


def has_nonfinite_fp16(data: bytes | bytearray | memoryview) -> bool:
    """True when any little-endian FP16 value in data is Inf or NaN (C speed, bounded copies)."""
    view = memoryview(data).cast("B")
    try:
        for start in range(0, len(view), _BYTE_BLOCK):
            with view[start : start + _BYTE_BLOCK] as block:
                if bytes(block[1::2]).translate(None, _FINITE_HIGH_BYTES):
                    return True
        return False
    finally:
        view.release()


def _open_index_dir(data_dir: Path, *, create: bool) -> int:
    index_dir = Path(data_dir) / INDEX_DIR
    if create:
        try:
            os.mkdir(index_dir, 0o700)
        except FileExistsError:
            pass
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(index_dir, flags)
    except OSError as exc:
        if os.path.islink(index_dir):
            raise SnapshotError("refusing a symlinked snapshot directory") from exc
        raise
    try:
        info = os.fstat(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
            raise SnapshotError("snapshot directory must be a directory owned by this user")
        if create and stat.S_IMODE(info.st_mode) != 0o700:
            os.fchmod(fd, 0o700)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _open_snapshot_file(data_dir: Path, model: str) -> tuple[int, os.stat_result]:
    """Open the snapshot without following links or blocking, and check it before any read.

    O_NONBLOCK keeps a FIFO from blocking the open; the fstat checks then refuse anything
    but a regular file owned by this user and not writable by others.
    """
    dir_fd = _open_index_dir(data_dir, create=False)
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        try:
            fd = os.open(snapshot_name(model), flags, dir_fd=dir_fd)
        except FileNotFoundError:
            raise
        except OSError as exc:
            raise SnapshotError("could not open snapshot safely") from exc
    finally:
        os.close(dir_fd)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise SnapshotError("snapshot must be a regular file owned by this user")
        if stat.S_IMODE(info.st_mode) & 0o022:
            raise SnapshotError("snapshot must not be writable by other users")
    except BaseException:
        os.close(fd)
        raise
    return fd, info


class _Unrepresentable(Exception):
    """The store has rows a snapshot cannot hold; readers keep using the SQLite scan."""


# CROSS JOIN keeps segments as the outer loop, so SQLite walks segments_abs_start_idx
# (absolute_start DESC, id DESC) backwards and fetches each vector by primary key. Rows arrive
# already in snapshot order: no temporary B-tree ever holds (and sorts) the vector BLOBs, so
# SQLite memory stays flat whatever the store size.
_ROWS_QUERY = """SELECT e.segment_id, s.absolute_start, s.recording_id, r.session_id,
    r.started_at, e.vector
FROM segments s
CROSS JOIN segment_embeddings e ON e.segment_id = s.id
JOIN recordings r ON r.id = s.recording_id
WHERE e.model = ?
ORDER BY s.absolute_start ASC, s.id ASC"""


def _is_id(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value < 2**63


def _is_finite(value: object) -> bool:
    return (
        isinstance(value, int | float)
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _rows(
    conn: sqlite3.Connection, model: str, dim: int
) -> Iterator[tuple[int, float, int, int, float, bytes]]:
    """Stream the rows a snapshot stores, skipping vectors the scan would never score."""
    row_bytes = 2 * dim
    cursor = conn.execute(_ROWS_QUERY, (model,))
    position = 0
    while batch := cursor.fetchmany(_ROW_BLOCK):
        for segment_id, start, recording_id, session_id, recorded_at, blob in batch:
            if dim == 0 or not isinstance(blob, bytes) or len(blob) != row_bytes:
                continue
            if has_nonfinite_fp16(blob):
                continue
            if not (_is_id(segment_id) and _is_id(recording_id) and _is_id(session_id)):
                raise _Unrepresentable("negative or non-integer ids")
            if not _is_finite(recorded_at):
                raise _Unrepresentable("non-finite recording start")
            if start is None:
                if position:
                    # NULL sorts first; any other value before it is not a number.
                    raise _Unrepresentable("non-numeric segment start")
                yield segment_id, -math.inf, recording_id, session_id, float(recorded_at), blob
                continue
            if not _is_finite(start):
                raise _Unrepresentable("non-finite segment start")
            position += 1
            yield segment_id, float(start), recording_id, session_id, float(recorded_at), blob


def _common_dim(conn: sqlite3.Connection, model: str) -> int:
    """The most common FP16 dimension of model's vectors (ties: the smallest), 0 if none.

    Sizes are counted while streaming: a GROUP BY on length(vector) makes SQLite copy every
    BLOB into a temporary B-tree, so its memory would grow with the store.
    """
    sizes: Counter[int] = Counter()
    cursor = conn.execute("SELECT length(vector) FROM segment_embeddings WHERE model = ?", (model,))
    while batch := cursor.fetchmany(_ROW_BLOCK):
        sizes.update(size for (size,) in batch if size and size % 2 == 0)
    if not sizes:
        return 0
    size = min(sizes, key=lambda item: (-sizes[item], item))
    return size // 2


def _pwrite_all(fd: int, data: bytes | memoryview, offset: int) -> None:
    view = memoryview(data)
    while view:
        written = os.pwrite(fd, view, offset)
        view = view[written:]
        offset += written


def _payload_digest(fd: int, size: int) -> bytes:
    digest = hashlib.sha256()
    offset = HEADER_SIZE
    while offset < size:
        block = os.pread(fd, min(_BYTE_BLOCK, size - offset), offset)
        if not block:
            raise SnapshotError("snapshot file ended early while hashing")
        digest.update(block)
        offset += len(block)
    return digest.digest()


def _write_payload(
    fd: int, conn: sqlite3.Connection, model: str, dim: int, count: int, offsets: list[int]
) -> None:
    """Write metadata columns and the matrix in fixed-size row blocks at their offsets.

    The buffers are allocated once per build and reused for every block: growing fresh
    buffers per block lets the allocator keep freed blocks resident, so RSS would grow with
    the store even though the live data stays bounded.
    """
    row_bytes = 2 * dim
    formats = ("q", "d", "q", "q", "d")
    columns = [array(fmt, bytes(8 * _ROW_BLOCK)) for fmt in formats]
    matrix = bytearray(row_bytes * _ROW_BLOCK)
    written = filled = 0

    def flush() -> None:
        nonlocal written, filled
        if written + filled > count:
            raise SnapshotError("store changed while the snapshot was written")
        for column, offset in zip(columns, offsets, strict=False):
            with memoryview(column) as view:
                _pwrite_all(fd, view[:filled].cast("B"), offset + 8 * written)
        with memoryview(matrix) as view:
            _pwrite_all(fd, view[: row_bytes * filled], offsets[5] + row_bytes * written)
        written += filled
        filled = 0

    for row in _rows(conn, model, dim):
        for column, value in zip(columns, row, strict=False):
            column[filled] = value
        matrix[row_bytes * filled : row_bytes * (filled + 1)] = row[5]
        filled += 1
        if filled == _ROW_BLOCK:
            flush()
    if filled:
        flush()
    if written != count:
        raise SnapshotError("store changed while the snapshot was written")


def build_snapshot(conn: sqlite3.Connection, data_dir: Path, model: str) -> Path | None:
    """Write a consistent snapshot for model and atomically replace the old file.

    Everything is read in one read transaction and streamed to a temporary file in fixed-size
    blocks, so memory use does not grow with the store. Returns the path, or None when the
    store cannot be represented (missing triggers, legacy vectors, non-finite or non-numeric
    metadata). Concurrent builders are safe: each file is complete and consistent, and the
    last os.replace wins.
    """
    if sys.byteorder != "little":
        return None
    if conn.in_transaction:
        raise RuntimeError("build_snapshot needs a connection without an open transaction")
    conn.execute("BEGIN")
    try:
        state = db.read_index_state(conn)
        if state is None:
            return None
        legacy = conn.execute(
            """SELECT 1 FROM segment_embeddings
            WHERE model = ? AND typeof(vector) != 'blob' LIMIT 1""",
            (model,),
        ).fetchone()
        if legacy is not None:
            # The SQLite scan scores legacy JSON vectors at full precision; an FP16 copy
            # could rank differently, so leave such stores to the scan.
            logger.warning("Vector snapshot skipped: legacy JSON vectors are present.")
            return None
        dim = _common_dim(conn, model)
        # First pass validates and counts, so the layout is known before anything is written.
        count = null_count = 0
        try:
            for row in _rows(conn, model, dim):
                count += 1
                null_count += row[1] == -math.inf
        except _Unrepresentable as exc:
            logger.warning("Vector snapshot skipped: %s.", exc)
            return None
        if count == 0:
            dim = 0
        return _publish(conn, Path(data_dir), model, state, dim, count, null_count)
    finally:
        conn.rollback()


def _publish(
    conn: sqlite3.Connection,
    data_dir: Path,
    model: str,
    state: db.IndexState,
    dim: int,
    count: int,
    null_count: int,
) -> Path:
    store_id, generation, token, schema_version = state
    offsets, size = _layout(count, dim)
    dir_fd = _open_index_dir(data_dir, create=True)
    try:
        name = snapshot_name(model)
        temp = f".{name}.{os.getpid()}.{os.urandom(6).hex()}.tmp"
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        fd = os.open(temp, flags, 0o600, dir_fd=dir_fd)
        try:
            try:
                os.fchmod(fd, 0o600)
                os.ftruncate(fd, size)
                _write_payload(fd, conn, model, dim, count, offsets)
                header = _HEADER.pack(
                    MAGIC,
                    FORMAT_VERSION,
                    HEADER_SIZE,
                    store_id.encode("ascii").ljust(32, b"\0")[:32],
                    model_digest(model),
                    generation,
                    token.encode("ascii").ljust(16, b"\0")[:16],
                    schema_version,
                    dim,
                    0,
                    count,
                    null_count,
                    *offsets,
                    size,
                    _payload_digest(fd, size),
                )
                _pwrite_all(fd, header.ljust(HEADER_SIZE, b"\0"), 0)
                os.fsync(fd)
            finally:
                os.close(fd)
            try:
                existing = os.lstat(name, dir_fd=dir_fd)
            except FileNotFoundError:
                existing = None
            if existing is not None and not stat.S_ISREG(existing.st_mode):
                raise SnapshotError("refusing to replace a non-regular snapshot path")
            os.replace(temp, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            try:
                os.unlink(temp, dir_fd=dir_fd)
            except FileNotFoundError:
                pass
            raise
        try:
            os.fsync(dir_fd)
        except OSError:
            pass
    finally:
        os.close(dir_fd)
    return snapshot_path(data_dir, model)


def rebuild(db_path: Path, model: str) -> Path | None:
    """Rebuild the snapshot for model from an existing database (for CLI use)."""
    with db.open_db(Path(db_path), create=False) as conn:
        return build_snapshot(conn, data_dir_for(db_path), model)


def read_header(data_dir: Path, model: str) -> db.IndexState | None:
    """Return the index state of a valid-looking snapshot header, without mapping.

    Any problem with the path (missing, a directory, a FIFO, a symlink, unreadable) is None.
    """
    try:
        fd, info = _open_snapshot_file(data_dir, model)
    except (OSError, SnapshotError):
        return None
    try:
        fields = _parse_header(os.pread(fd, HEADER_SIZE, 0), info, model)
        return fields["state"]
    except (OSError, SnapshotError):
        return None
    finally:
        os.close(fd)


def _parse_header(raw: bytes, info: os.stat_result, model: str) -> dict:
    if len(raw) < HEADER_SIZE:
        raise SnapshotError("snapshot header is truncated")
    (
        magic,
        version,
        header_size,
        store_raw,
        digest,
        generation,
        token_raw,
        schema_version,
        dim,
        _reserved,
        count,
        null_count,
        *offsets,
        size,
        payload_digest,
    ) = _HEADER.unpack_from(raw)
    if magic != MAGIC or version != FORMAT_VERSION or header_size != HEADER_SIZE:
        raise SnapshotError("unsupported snapshot format")
    if digest != model_digest(model):
        raise SnapshotError("snapshot belongs to a different model")
    if count > 2**40 or dim > 2**16 or null_count > count or (count and dim == 0):
        raise SnapshotError("snapshot dimensions are implausible")
    expected_offsets, expected_size = _layout(count, dim)
    if list(offsets) != expected_offsets or size != expected_size or info.st_size != size:
        raise SnapshotError("snapshot size does not match its header")
    try:
        store_id = store_raw.rstrip(b"\0").decode("ascii")
        token = token_raw.rstrip(b"\0").decode("ascii")
    except UnicodeDecodeError as exc:
        raise SnapshotError("snapshot store id is invalid") from exc
    return {
        "state": (store_id, generation, token, schema_version),
        "dim": dim,
        "count": count,
        "null_count": null_count,
        "offsets": expected_offsets,
        "size": size,
        "payload_digest": payload_digest,
    }


def _blocks(view: memoryview, start: int, stop: int) -> Iterator[list]:
    for begin in range(start, stop, _ROW_BLOCK):
        yield view[begin : min(stop, begin + _ROW_BLOCK)].tolist()


def file_identity(info: os.stat_result) -> tuple[int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


class Snapshot:
    """A validated read-only mapping. Callers must hold their own lock across use/close."""

    def __init__(self, data_dir: Path, model: str, expected: db.IndexState | None = None) -> None:
        if sys.byteorder != "little":
            raise SnapshotError("snapshots require a little-endian host")
        self.model = model
        self.path = snapshot_path(data_dir, model)
        self._mmap: mmap.mmap | None = None
        self._views: list[memoryview] = []
        self._fd: int | None = None
        self._fd, info = _open_snapshot_file(data_dir, model)
        try:
            fields = _parse_header(os.pread(self._fd, HEADER_SIZE, 0), info, model)
            self.identity = file_identity(info)
            self.state: db.IndexState = fields["state"]
            self.store_id, self.generation, self.token, self.schema_version = self.state
            self.dim: int = fields["dim"]
            self.count: int = fields["count"]
            self.null_count: int = fields["null_count"]
            self.size: int = fields["size"]
            if expected is not None and not self.matches(expected):
                # Checked before mapping and scanning, which cost time on large stores.
                raise StaleSnapshot("snapshot was built from another store, generation or schema")
            offsets = fields["offsets"]
            self._mmap = mmap.mmap(self._fd, self.size, access=mmap.ACCESS_READ)
            whole = memoryview(self._mmap)
            self._views.append(whole)
            count = self.count

            def column(index: int, fmt: str) -> memoryview:
                view = whole[offsets[index] : offsets[index] + 8 * count].cast(fmt)
                self._views.append(view)
                return view

            self.ids = column(0, "q")
            self.starts = column(1, "d")
            self.recording_ids = column(2, "q")
            self.session_ids = column(3, "q")
            self.recorded_at = column(4, "d")
            self.matrix = whole[offsets[5] : offsets[5] + 2 * self.dim * count]
            self._views.append(self.matrix)
            self.row_bytes = 2 * self.dim
            self._validate(whole, fields["payload_digest"])
        except BaseException:
            self.close()
            raise

    def _validate(self, whole: memoryview, expected_digest: bytes) -> None:
        """Check the payload digest and column invariants in fixed-size blocks, once."""
        digest = hashlib.sha256()
        for start in range(HEADER_SIZE, self.size, _BYTE_BLOCK):
            with whole[start : min(self.size, start + _BYTE_BLOCK)] as block:
                digest.update(block)
        if digest.digest() != expected_digest:
            raise SnapshotError("snapshot payload does not match its digest")
        if has_nonfinite_fp16(self.matrix):
            raise SnapshotError("snapshot contains non-finite vector values")
        for values in _blocks(self.starts, 0, self.null_count):
            if any(value != -math.inf for value in values):
                raise SnapshotError("snapshot NULL starts are not first")
        previous = -math.inf
        for values in _blocks(self.starts, self.null_count, self.count):
            if not all(map(math.isfinite, values)):
                raise SnapshotError("snapshot starts are not finite")
            if values[0] < previous or not all(map(operator.le, values, islice(values, 1, None))):
                raise SnapshotError("snapshot starts are not sorted")
            previous = values[-1]
        for values in _blocks(self.recorded_at, 0, self.count):
            if not all(map(math.isfinite, values)):
                raise SnapshotError("snapshot recording starts are not finite")
        for view in (self.ids, self.recording_ids, self.session_ids):
            for values in _blocks(view, 0, self.count):
                if min(values) < 0:
                    raise SnapshotError("snapshot ids must be nonnegative")

    def matches(self, state: db.IndexState | None) -> bool:
        return state is not None and self.state == tuple(state)

    def intact(self) -> bool:
        """Cheap per-search check that the mapped file is still the one at the snapshot path.

        Detects truncation or an in-place rewrite (fstat of the open file), and an unlinked or
        replaced file (lstat of the path must be the same regular file).
        """
        if self._mmap is None or self._fd is None:
            return False
        try:
            info = os.fstat(self._fd)
            current = os.lstat(self.path)
        except OSError:
            return False
        if file_identity(info) != self.identity:
            return False
        return stat.S_ISREG(current.st_mode) and (current.st_dev, current.st_ino) == (
            info.st_dev,
            info.st_ino,
        )

    def slice_range(self, since: float | None, until: float | None) -> tuple[int, int]:
        """Half-open row range with since <= absolute_start <= until (NULL starts excluded)."""
        lo, hi = 0, self.count
        if since is not None or until is not None:
            lo = self.null_count
        if since is not None:
            lo = max(lo, bisect.bisect_left(self.starts, since, lo, hi))
        if until is not None:
            hi = bisect.bisect_right(self.starts, until, lo, hi)
        return lo, max(lo, hi)

    def row(self, index: int) -> memoryview:
        if not 0 <= index < self.count:
            raise IndexError("snapshot row out of range")
        start = index * self.row_bytes
        return self.matrix[start : start + self.row_bytes]

    def close(self) -> None:
        for view in reversed(self._views):
            view.release()
        self._views = []
        if self._mmap is not None:
            self._mmap.close()
            self._mmap = None
        fd = getattr(self, "_fd", None)
        if fd is not None:
            self._fd = None
            os.close(fd)
