"""Read finalized 16 kHz mono signed 16-bit PCM WAV files."""

import errno
import fcntl
import json
import math
import os
import re
import stat
import struct
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

SAMPLE_RATE = 16_000
FRAME_BYTES = 2
_PCM_SUBFORMAT = bytes.fromhex("01000000 0000 1000 8000 00aa00389b71")
_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
# mika record holds this file locked in audio/<session-id>/ while it records the session (the
# helper inherits the lock, so it stays held until the helper exits too). The file names the
# session it was made for (see session_marker), which proves that Mika created the directory.
# Whatever recovers or cleans up a session directory first takes this lock itself (see
# lock_session_dir) and keeps it until it is done.
RECORDING_LOCK = ".mika-recording.lock"
# Finalized and unfinished files of the recorder protocol (recorder/PROTOCOL.md).
SEGMENT_NAME = re.compile(r"^(mic|system)-(\d{1,16})-(\d{6})\.wav$")
PARTIAL_NAME = re.compile(r"^\.(mic|system)-\d{1,16}-\d{6}\.wav\.partial$")
# The marker content is padded to this size and written with one pwrite, so a reader never
# sees half of an update.
_MARKER_BYTES = 512

# What lock_session_dir found in a session directory.
OWNED = "owned"  # the lock file names this session of this store, and the caller now holds it
FOREIGN = "foreign"  # a readable marker that names another session or store
ABSENT = "absent"  # no lock file at all (say, a session driven through python -m mika.ingest)
# A lock file that proves nothing: empty or damaged, or not a regular file (a directory, a
# symbolic link). Nobody can tell whose directory it is, so nothing in it is touched.
UNKNOWN = "unknown"
BUSY = "busy"  # locked by a recording, its helper or another cleanup, or unreadable for now


def session_marker(session_id: int, started_at: float, store_id: str | None) -> bytes:
    """The identity mika record writes into its lock file: the session, its start and store."""
    data = json.dumps(
        {"session_id": session_id, "started_at": started_at, "store_id": store_id},
        sort_keys=True,
    ).encode()
    if len(data) >= _MARKER_BYTES:
        raise ValueError("session marker is too long")
    return data.ljust(_MARKER_BYTES, b" ")


def write_marker(fd: int, marker: bytes) -> None:
    """Write the marker and flush it to disk, so it survives a power loss once written."""
    if os.pwrite(fd, marker, 0) != len(marker):
        raise OSError("short write to the session marker")
    os.fsync(fd)


_MARKER_KEYS = frozenset({"session_id", "started_at", "store_id"})


def parse_marker(data: bytes) -> dict | None:
    """The identity in marker bytes, or None when they hold no valid marker.

    Every key session_marker writes must be there (store_id may be null): a marker that lacks
    one proves nothing, so it never counts as naming another session.
    """
    try:
        value = json.loads(data.decode())
    except ValueError:
        return None
    if not isinstance(value, dict) or not _MARKER_KEYS <= value.keys():
        return None
    session_id, started_at = value.get("session_id"), value.get("started_at")
    if type(session_id) is not int:
        return None
    if type(started_at) not in (int, float):
        return None
    try:
        started_at = float(started_at)
    except OverflowError:  # an integer too large for a float
        return None
    if not math.isfinite(started_at):
        return None
    store_id = value.get("store_id")
    if store_id is not None and not isinstance(store_id, str):
        return None
    return {"session_id": session_id, "started_at": started_at, "store_id": store_id}


def read_marker(fd: int) -> bytes:
    """The raw marker bytes; an OSError (an I/O error, say) is left to the caller."""
    return os.pread(fd, _MARKER_BYTES, 0)


def marker_matches(
    marker: dict | None, session_id: int, started_at: float, store_id: str | None
) -> bool:
    """Whether a marker was written for exactly this session of this store."""
    return marker is not None and (
        marker["session_id"] == session_id
        and marker["started_at"] == started_at
        and marker["store_id"] == store_id
    )


@contextmanager
def lock_session_dir(directory: int, identity: tuple[int, float, str | None]) -> Iterator[str]:
    """Judge who owns an audio/<id>/ directory; yield OWNED, FOREIGN, ABSENT, UNKNOWN or BUSY.

    This is the one ownership test for recovery and cleanup. The lock file is locked
    exclusively without waiting, and only then read: OWNED means its marker names exactly
    this session (ID, start time, store) and the caller holds the lock until the body
    returns, so no recording can start or resume in the directory meanwhile. A lock held by
    anyone else, a lock file that was replaced or removed while it was being locked, or a
    marker that cannot be read right now, is BUSY: try again later. A lock file that is not a
    regular file, or holds no valid marker, is UNKNOWN: it proves nothing either way. Only
    ABSENT means there is no lock file at all.
    """
    try:
        fd = os.open(RECORDING_LOCK, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        yield ABSENT
        return
    except OSError as exc:
        # ELOOP: a symbolic link; EISDIR and friends: not a file Mika wrote.
        yield UNKNOWN if exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO) else BUSY
        return
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            yield UNKNOWN
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            yield BUSY
            return
        # A cleanup that held the lock may have removed the file meanwhile (or a new one took
        # its name): this lock then guards nothing.
        if not _still_named(fd, directory):
            yield BUSY
            return
        try:
            data = read_marker(fd)
        except OSError:
            yield BUSY
            return
        marker = parse_marker(data)
        if marker is None:
            yield UNKNOWN
        elif marker_matches(marker, *identity):
            yield OWNED
        else:
            yield FOREIGN
    finally:
        os.close(fd)


def has_unknown_marker(directory: int) -> bool:
    """Whether the directory's lock file proves nothing (UNKNOWN), read without locking it.

    For reports only (mika doctor): such a directory is neither recovered nor cleaned up, so
    its audio stays after the retention period. A marker is written whole with one pwrite
    before its file reaches a session directory, so reading it unlocked is safe.
    """
    try:
        fd = os.open(RECORDING_LOCK, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    except FileNotFoundError:
        return False
    except OSError as exc:
        return exc.errno in (errno.ELOOP, errno.EISDIR, errno.ENXIO)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return True
        try:
            return parse_marker(read_marker(fd)) is None
        except OSError:
            return False
    finally:
        os.close(fd)


def _still_named(fd: int, directory: int) -> bool:
    """Whether RECORDING_LOCK in directory is still the file open as fd."""
    try:
        info = os.stat(RECORDING_LOCK, dir_fd=directory, follow_symlinks=False)
    except OSError:
        return False
    opened = os.fstat(fd)
    return (info.st_dev, info.st_ino) == (opened.st_dev, opened.st_ino)


def recording_path(session_id: int, raw_path: str) -> Path:
    path = Path(raw_path)
    if path.is_absolute() or ".." in path.parts:
        raise ValueError("expected a path relative to audio without '..'")
    if len(path.parts) < 2 or path.parts[0] != str(session_id):
        raise ValueError(f"path must be inside audio/{session_id}/")
    return path


@contextmanager
def open_directory(
    root: Path, components: tuple[str, ...], *, dir_fd: int | None = None
) -> Iterator[int]:
    """Walk directory components without following symlinks."""
    directory = os.open(root, _DIRECTORY_FLAGS, dir_fd=dir_fd)
    try:
        for component in components:
            child = os.open(component, _DIRECTORY_FLAGS, dir_fd=directory)
            os.close(directory)
            directory = child
        yield directory
    finally:
        os.close(directory)


@contextmanager
def open_recording(audio_dir: Path, path: Path) -> Iterator[BinaryIO]:
    """Open a validated audio-relative path without following symlinks below data_dir."""
    with open_directory(audio_dir, path.parts[:-1]) as directory:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        fd = os.open(path.name, flags, dir_fd=directory)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("recording path must point to a regular file")
            with open(fd, "rb", closefd=False) as source:
                yield source
        finally:
            os.close(fd)


@dataclass(frozen=True)
class WaveData:
    offset: int
    frames: int

    def read_frames(self, source: BinaryIO, start: int, end: int) -> bytes:
        if not 0 <= start < end <= self.frames:
            raise ValueError("chunk is outside WAV frames")
        source.seek(self.offset + start * FRAME_BYTES)
        return _read_exact(source, (end - start) * FRAME_BYTES)


def _read_exact(source: BinaryIO, size: int) -> bytes:
    data = source.read(size)
    if len(data) != size:
        raise ValueError("truncated WAV")
    return data


def _validate_format(source: BinaryIO, size: int) -> None:
    if size < 16:
        raise ValueError("invalid WAV format chunk")
    format_tag, channels, rate, byte_rate, alignment, bits = struct.unpack(
        "<HHIIHH", _read_exact(source, 16)
    )
    pcm = format_tag == 1
    if format_tag == 0xFFFE and size >= 40:
        extension_size, valid_bits, _, subformat = struct.unpack("<HHI16s", _read_exact(source, 24))
        pcm = 22 <= extension_size <= size - 18 and valid_bits == 16 and subformat == _PCM_SUBFORMAT
    if not pcm or (channels, rate, byte_rate, alignment, bits) != (
        1,
        SAMPLE_RATE,
        SAMPLE_RATE * FRAME_BYTES,
        FRAME_BYTES,
        16,
    ):
        raise ValueError("WAV must be 16 kHz mono signed 16-bit PCM")


def inspect_wave(source: BinaryIO) -> WaveData:
    signature, size, form = struct.unpack("<4sI4s", _read_exact(source, 12))
    if signature != b"RIFF" or form != b"WAVE" or size < 4:
        raise ValueError("expected a RIFF WAV file")
    riff_end = size + 8
    if riff_end > os.fstat(source.fileno()).st_size:
        raise ValueError("truncated WAV")

    found_format = False
    data = None
    while source.tell() < riff_end:
        if riff_end - source.tell() < 8:
            raise ValueError("truncated WAV chunk header")
        name, size = struct.unpack("<4sI", _read_exact(source, 8))
        offset = source.tell()
        next_chunk = offset + size + size % 2
        if next_chunk > riff_end:
            raise ValueError("truncated WAV chunk")
        if name == b"fmt ":
            if found_format:
                raise ValueError("duplicate WAV format chunk")
            _validate_format(source, size)
            found_format = True
        elif name == b"data":
            if not found_format or data is not None:
                raise ValueError("unexpected WAV data chunk")
            if size % FRAME_BYTES:
                raise ValueError("WAV PCM data must end on a frame boundary")
            data = WaveData(offset, size // FRAME_BYTES)
        source.seek(next_chunk)
    if data is None:
        raise ValueError("missing WAV data chunk")
    return data
