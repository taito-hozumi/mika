"""Read finalized 16 kHz mono signed 16-bit PCM WAV files."""

import os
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
