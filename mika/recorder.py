"""Record with the mika-recorder helper and register each finished WAV file.

The Swift helper captures audio and writes finalized 16 kHz mono WAV files into
audio/<session-id>/, announcing each on stdout as JSON Lines. This module owns the
session (mika.ingest start/add/end) and, by default, transcribes while recording.

While a session records, mika record holds audio/<session-id>/.mika-recording.lock locked,
and the helper inherits that lock. The file names the session (audio.session_marker). If
the process dies (SIGKILL, a crash, a power loss), the lock is released once the helper has
finalized its last file and exited, and the session stays open; recover_sessions()
registers its finalized files and closes it later. Recovery and cleanup only act on a
directory whose lock file names that session and whose lock they took themselves
(audio.lock_session_dir), and they hold that lock until they are done.
"""

import fcntl
import hashlib
import json
import math
import os
import platform
import queue
import re
import secrets
import select
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from contextlib import ExitStack, contextmanager, redirect_stdout
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, TypeVar

from mika import __version__, context, db, ingest
from mika.audio import (
    BUSY,
    OWNED,
    RECORDING_LOCK,
    SEGMENT_NAME,
    lock_session_dir,
    open_directory,
    parse_marker,
    read_marker,
    session_marker,
    write_marker,
)
from mika.config import Config
from mika.storage import mkdir_private
from mika.transcription import TranscriptionWorker
from mika.worker import (
    TAKEOVER_POLL_SECONDS,
    TAKEOVER_SECONDS,
    AsrSetupError,
    QueueSummary,
    ServiceHold,
    handle_signals,
    has_pending_work,
    holder_is_running,
    pending_chunks,
    plural,
    process_queue,
    waiting_chunks,
)

HELPER_NAME = "mika-recorder"
# The helper version this Python side speaks the protocol with (recorder/PROTOCOL.md).
HELPER_VERSION = __version__
BUILD_HINT = "swift build -c release --package-path recorder"
MIN_MACOS = (14, 2)
STOP_TIMEOUT_SECONDS = 30.0
TRANSCRIBE_POLL_SECONDS = 1.0
# How long to keep retrying a busy or locked database before closing a session.
DB_RETRY_SECONDS = 30.0
# Once that budget is spent, each file still gets one attempt that waits this long for a
# locked database (a helper that took the whole budget to stop must not cost every file).
LATE_BUSY_TIMEOUT_SECONDS = 0.2
# New sessions whose audio/<id>/ already exists (say, after restoring an older database) are
# closed empty and replaced, at most this many times.
MAX_SESSION_ATTEMPTS = 20
SAMPLE_RATE = 16_000
# The longest --duration the helper accepts (recorder/PROTOCOL.md): its frame count must fit
# in a signed 64-bit integer.
MAX_DURATION_SECONDS = float((2**63 - 1) // SAMPLE_RATE)
# Exit statuses of mika record (also documented in the README).
EXIT_OK = 0
EXIT_RECORDING_PROBLEM = 1
EXIT_TRANSCRIPTION_PROBLEM = 3
_SEGMENT_NAME = SEGMENT_NAME
_TEMP_LOCK = re.compile(r"^\.recording-\d+-[0-9a-f]{8}\.lock$")

Source = Literal["mic", "system", "both"]
_Result = TypeVar("_Result")


class RecorderError(Exception):
    """The recording helper or the audio directory cannot be used."""


def macos_version() -> tuple[int, ...] | None:
    release = platform.mac_ver()[0]
    try:
        return tuple(int(part) for part in release.split("."))
    except ValueError:
        return None


def platform_problem() -> str | None:
    """Why this machine cannot record, or None on Apple Silicon with macOS 14.2 or later."""
    system, machine = platform.system(), platform.machine()
    if system != "Darwin" or machine != "arm64":
        return f"recording needs an Apple Silicon Mac (this is {system} {machine})"
    version = macos_version()
    if version is None or version < MIN_MACOS:
        found = platform.mac_ver()[0] or "unknown"
        return f"recording needs macOS 14.2 or later (this is macOS {found})"
    return None


def audio_dir_problem(config: Config) -> str | None:
    """Why audio/ cannot hold recordings, or None.

    Mika opens everything below the data directory without following symbolic links, so a
    linked audio/ would make every registration fail; it is refused before recording starts.
    """
    audio = config.audio_dir
    if audio.is_symlink():
        return (
            f"{audio} is a symbolic link; Mika does not follow links below the data directory. "
            "Move the directory back, or point MIKA_DATA_DIR (or MIKA_HOME) at the real location"
        )
    if audio.exists() and not audio.is_dir():
        return f"{audio} is not a directory"
    return None


def _checkout_helper() -> Path | None:
    """The helper built in a source checkout, if the mika package sits next to recorder/."""
    root = Path(__file__).resolve().parent.parent
    if not (root / "recorder").is_dir():
        return None
    return root / "recorder" / ".build" / "release" / HELPER_NAME


def _path_helper() -> Path | None:
    found = shutil.which(HELPER_NAME)
    return Path(found) if found else None


def _executable(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def find_helper(config: Config, explicit: str | None = None) -> Path | None:
    """Find the helper: --helper, MIKA_RECORDER or record.helper_path, the checkout, then PATH.

    The checkout's build comes before PATH: when Mika runs from a source checkout, that build
    matches this Python code, while an older mika-recorder on PATH would hide it.
    An explicitly named helper that is not an executable file is an error, not a fallback.
    """
    if explicit:
        named, origin = Path(explicit).expanduser().absolute(), "--helper"
    elif config.record.helper_path:
        named = Path(config.record.helper_path)
        origin = "MIKA_RECORDER" if "MIKA_RECORDER" in os.environ else "record.helper_path"
    else:
        named = None
    if named is not None:
        if not _executable(named):
            raise RecorderError(f"{origin}: not an executable file: {named}")
        return named
    for candidate in (_checkout_helper(), _path_helper()):
        if candidate is not None and _executable(candidate):
            return candidate
    return None


def helper_missing_message() -> str:
    return (
        f"the recording helper {HELPER_NAME} was not found. Build it from the source "
        f"checkout with:\n  {BUILD_HINT}\n"
        "or point --helper, MIKA_RECORDER or record.helper_path at the built executable."
    )


@dataclass(frozen=True)
class RecordOptions:
    source: Source = "mic"
    rotate_seconds: int = 60
    transcribe: bool = True
    duration: float | None = None
    synthetic: str | None = None
    managed: bool = False
    mic_device: str | None = None


def _device_valid(device: dict, *, candidate: bool) -> bool:
    if not isinstance(device, dict) or not all(
        isinstance(device.get(key), str) and device[key] for key in ("uid", "name")
    ):
        return False
    if not isinstance(device["transport"], str | None):
        return False
    if candidate:
        return all(isinstance(device[key], str) for key in ("reason", "message"))
    channels = device["input_channels"]
    return (
        (channels is None or (type(channels) is int and channels > 0))
        and isinstance(device["default"], bool)
        and isinstance(device["usable"], bool)
        and isinstance(device.get("unusable_reason"), str | None)
    )


def probe_devices(helper: Path, uid: str | None) -> dict | None:
    """Ask this exact helper to select the input. Older builds cannot answer."""
    command = [str(helper), "devices"]
    if uid is not None:
        command += ["--mic-device", uid]
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            check=True,
            timeout=2,
        )
        data = json.loads(result.stdout.decode("utf-8"))
        if not isinstance(data, dict) or data.get("event") != "devices":
            return None
        inputs, mic = data["inputs"], data["mic"]
        if not isinstance(inputs, list) or not all(
            _device_valid(d, candidate=False) for d in inputs
        ):
            return None
        if mic is not None and not _device_valid(mic, candidate=True):
            return None
        if not isinstance(data.get("message"), str | None):
            return None
        devices = dict(inputs=inputs, mic=mic, message=data.get("message"))
        json.dumps(devices, ensure_ascii=False, allow_nan=False).encode("utf-8")
        return devices
    except (OSError, ValueError, KeyError, RecursionError, subprocess.SubprocessError):
        return None


def helper_command(helper: Path, out_dir: Path, options: RecordOptions) -> list[str]:
    command = [
        str(helper),
        "record",
        "--source",
        options.source,
        "--out-dir",
        str(out_dir),
        "--rotate-seconds",
        str(options.rotate_seconds),
    ]
    if options.mic_device is not None:
        command += ["--mic-device", options.mic_device]
    if options.synthetic:
        command += ["--synthetic", options.synthetic]
    if options.duration is not None:
        # repr() keeps every digit; the helper parses it as a Double.
        command += ["--duration", repr(float(options.duration))]
    return command


def _say(message: str, *, error: bool) -> None:
    # After SIGHUP (the terminal closed) writes can fail; recording must still finish.
    try:
        print(message, file=sys.stderr if error else sys.stdout, flush=True)
    except (OSError, ValueError):
        pass


def _info(message: str) -> None:
    _say(message, error=False)


def _warn(message: str) -> None:
    _say(f"mika: {message}", error=True)


_RETRY_PAUSE_SECONDS = 0.25


def _retry_db(operation: Callable[[], _Result], deadline: float | None = None) -> _Result:
    """Run operation, retrying SQLITE_BUSY/SQLITE_LOCKED until the monotonic deadline.

    No new attempt starts once the deadline has passed (an attempt itself may wait for the
    database's busy timeout).
    """
    while True:
        try:
            return operation()
        except sqlite3.Error as exc:
            if (
                not db.is_transient_error(exc)
                or deadline is None
                or time.monotonic() + _RETRY_PAUSE_SECONDS >= deadline
            ):
                raise
            time.sleep(_RETRY_PAUSE_SECONDS)
            # Read the clock again after the pause: a pause that overran the deadline (a busy
            # machine) starts no attempt with the full busy timeout.
            if time.monotonic() >= deadline:
                raise


def _db_attempt(operation: Callable[[float | None], _Result], deadline: float | None) -> _Result:
    """Run operation(busy_timeout) for a session's file or read, within the stop budget.

    Without a deadline (still recording): one attempt with the usual busy timeout. Before the
    deadline: busy or locked is retried until it (_retry_db). Once it has passed: a single
    attempt that waits only LATE_BUSY_TIMEOUT_SECONDS, so a database that is free still takes
    every file, and one that stays busy leaves them to the later recovery.
    """
    if deadline is not None and time.monotonic() >= deadline:
        return operation(LATE_BUSY_TIMEOUT_SECONDS)
    return _retry_db(lambda: operation(None), deadline)


def _describe(exc: BaseException) -> str:
    return str(exc) or type(exc).__name__


def _audio_files(count: int) -> str:
    """'1 audio file', '3 audio files', or 'some audio files' when none is counted."""
    return plural(count, "audio file") if count else "some audio files"


class _Transcriber:
    """Drain the queue on one background thread while recording (the worker is single-threaded).

    The thread holds the service lock for as long as it transcribes, so the lock is never
    released while a model call is still running. While another worker holds the lock, the
    thread checks again every poll and takes over once that worker stops. After the
    recording ends (finished), one last check decides: take the rest, or leave it to the
    worker, but only one whose state reads running (it looks at the queue again). A worker
    that is closing (past its last look at the queue, or asked to stop), or whose state cannot
    be read, may leave the rest behind, so the thread waits for it to release the lock (up to
    TAKEOVER_SECONDS) and takes over; if it does not in time, the rest stays queued
    (left_behind). A stop request marks the lock closing at once while this thread holds it,
    so other runs do not leave their chunks to it. decided is set once the thread holds the
    lock, leaves the rest to the other worker, or ends.

    With store (the store ID the recording started in), each chunk first checks that the
    database still has it; a database replaced or restored from another store meanwhile stops
    transcription (replaced), so nothing is expired or written there.
    """

    def __init__(
        self, config: Config, worker: TranscriptionWorker, store: str | None = None
    ) -> None:
        self.config = config
        self.worker = worker
        self.store = store
        self.replaced = False
        self.abort = threading.Event()
        self.finished = threading.Event()
        self.wake = threading.Event()
        self.decided = threading.Event()
        self.hold = ServiceHold(config.db_path, self.abort)
        self.summary: QueueSummary | None = None
        self.error: str | None = None
        # The rest was left to another worker that is still running.
        self.deferred = False
        # The other worker was closing and did not stop in time: the rest stays queued.
        self.left_behind = False
        self.transcribing = False
        self.thread = threading.Thread(target=self._run, name="mika-transcribe", daemon=True)

    def finish(self) -> None:
        self.finished.set()
        self.wake.set()

    def stop(self) -> None:
        self.abort.set()
        # Holding the service lock, the thread finishes at most the chunk in progress: say so
        # now, not only once the model call returns.
        self.hold.close_now()
        self.wake.set()

    def _run(self) -> None:
        try:
            self._loop()
        except BaseException as exc:
            self.error = _describe(exc)
            _warn(f"transcription stopped: {self.error}")
        finally:
            self.decided.set()

    def _same_store(self) -> str | None:
        """None while the database is the store the recording started in, else why it stops."""
        with db.open_db(self.config.db_path, read_only=True) as conn:
            found = db.store_id(conn)
        if found == self.store:
            return None
        self.replaced = True
        return (
            f"the database at {self.config.db_path} is not the one this recording started in "
            f"(store {found!r}, expected {self.store!r}); it was replaced or restored, so "
            "nothing more is transcribed there"
        )

    def _loop(self) -> None:
        waiting = False
        takeover_deadline: float | None = None
        while not self.abort.is_set():
            # Read finished before trying the lock: when it is set, every file is registered,
            # so a worker found holding the lock afterwards still sees all of them, unless it
            # is closing (it has taken its last look at the queue).
            finished = self.finished.is_set()
            # Taken as closing: running is said only once a stop request can reach it.
            with db.service_lock(self.config.db_path, state=db.SERVICE_CLOSING) as acquired:
                if acquired:
                    with self.hold.holding():
                        self.transcribing = True
                        self.decided.set()
                        if waiting:
                            _info("The other Mika worker stopped; transcribing here.")
                        self.summary = process_queue(
                            self.worker,
                            self.config,
                            stop=self.abort,
                            until_empty=self.finished.is_set,
                            poll_seconds=TRANSCRIBE_POLL_SECONDS,
                            report=_warn,
                            guard=self._same_store if self.store is not None else None,
                        )
                    if self.replaced:
                        self.error = self.summary.error
                        _warn(f"transcription stopped: {self.error}")
                    elif self.summary.error is not None:
                        self.error = self.summary.error
                        _warn(
                            f"transcription stopped: {self.summary.error}. Recording continues; "
                            "fix the problem and run 'mika worker' to transcribe the saved audio."
                        )
                    return
            if finished:
                if takeover_deadline is None:
                    takeover_deadline = time.monotonic() + TAKEOVER_SECONDS
                if holder_is_running(self.config.db_path):
                    self.deferred = True
                    return
                if time.monotonic() < takeover_deadline:
                    self.wake.wait(TAKEOVER_POLL_SECONDS)
                    self.wake.clear()
                    continue
                self.left_behind = True
                return
            if not waiting:
                _info("Another Mika worker is running; it will transcribe this recording.")
                waiting = True
            self.wake.wait(TRANSCRIBE_POLL_SECONDS)
            self.wake.clear()


# Outcomes of _Session.register.
_REGISTERED = "registered"
_REJECTED = "rejected"  # never registrable (not a valid WAV, conflicting metadata)
_UNREADABLE = "unreadable"  # this file cannot be read right now; others may still go in
_DB_UNAVAILABLE = "db_unavailable"  # the database is busy or failing; every file would wait


@dataclass
class _Session:
    config: Config
    session_id: int
    out_dir: Path
    started_at: float = 0.0
    registered: set[str] = field(default_factory=set)
    # Files that could not be registered yet (a busy database, say): name -> (track, start).
    unregistered: dict[str, tuple[str, float]] = field(default_factory=dict)
    # Files that can never be registered (not a valid WAV, conflicting metadata).
    rejected: set[str] = field(default_factory=set)
    added: int = 0
    failed: bool = False
    helper_error: bool = False
    stopped: bool = False
    # The store ID and start time this session was created with; every write checks them in
    # its transaction (ingest.Expected), so a database replaced meanwhile gets nothing.
    expect: ingest.Expected | None = None
    # Why the database no longer holds this session; nothing is written to it after that.
    mismatch: str | None = None
    # Set once a stop is requested: the end of the database budget for the files still to
    # register (DB_RETRY_SECONDS from the request). Files announced after that are queued.
    stop_deadline: float | None = None
    # The finalized files the last pass found in out_dir and saw registered: closing the
    # session checks that the database still lists every one (ingest.end(registered=...)).
    finalized: set[str] = field(default_factory=set)
    # Leave an unlocked publication as evidence when the database session stays open.
    keep_state: bool = False

    def begin_stop(self) -> None:
        if self.stop_deadline is None:
            self.stop_deadline = time.monotonic() + DB_RETRY_SECONDS

    def _mismatched(self, exc: ingest.SessionMismatchError) -> None:
        self.failed = True
        if self.mismatch is None:
            self.mismatch = str(exc)
            stopping = " The recording stops." if self.stop_deadline is None else ""
            _warn(
                f"{exc}. Mika registers nothing more for session {self.session_id} there and "
                f"does not close it.{stopping} Its audio files stay as they are in "
                f"{self.out_dir}; to add one to a database by hand, use "
                "'python -m mika.ingest add'."
            )

    def register(self, track: str, started_at: float, name: str) -> str:
        """Register one file; after a stop request, within the stop budget (_db_attempt)."""
        if name in self.registered:
            self.unregistered.pop(name, None)
            return _REGISTERED
        if name in self.rejected:
            return _REJECTED
        if self.mismatch is not None:
            self.unregistered[name] = (track, started_at)
            return _DB_UNAVAILABLE
        try:
            recording_id = _db_attempt(
                lambda busy_timeout: ingest.add(
                    self.config,
                    self.session_id,
                    track,
                    started_at,
                    f"{self.session_id}/{name}",
                    expect=self.expect,
                    busy_timeout=busy_timeout,
                ),
                # Read for each file: a stop requested meanwhile applies to the next one.
                self.stop_deadline,
            )
        except ingest.SessionMismatchError as exc:
            self.unregistered[name] = (track, started_at)
            self._mismatched(exc)
            return _DB_UNAVAILABLE
        except (ValueError, OverflowError) as exc:
            self.unregistered.pop(name, None)
            self.rejected.add(name)
            self.failed = True
            _warn(f"could not register {name}: {exc}")
            return _REJECTED
        except (OSError, sqlite3.Error) as exc:
            if name not in self.unregistered:
                _warn(f"could not register {name} yet ({exc}); retrying before the session closes")
            self.unregistered[name] = (track, started_at)
            # A file that cannot be read says nothing about the others; any other error comes
            # from the database, which every file needs.
            return _UNREADABLE if isinstance(exc, ingest.RecordingReadError) else _DB_UNAVAILABLE
        self.unregistered.pop(name, None)
        self.registered.add(name)
        self.added += 1
        _info(f"Saved {name} (recording {recording_id})")
        return _REGISTERED

    def _register_held_back(self) -> bool:
        """Retry the files held back so far, oldest first; return False if the database failed.

        A file that cannot be read right now is skipped and the rest still go in. A database
        that stays busy ends the round: every other file would wait just as long. After a stop
        request, each file is tried within the stop budget, and once that has passed, once
        more with a short wait (_db_attempt).
        """
        for name, (track, started_at) in sorted(self.unregistered.items()):
            if self.register(track, started_at, name) == _DB_UNAVAILABLE:
                return False
        return True

    def handle(self, line: str) -> dict | None:
        """Handle one JSON line from the helper; return the event if it is valid."""
        try:
            event = json.loads(line)
        except ValueError:
            _warn(f"recorder: ignoring a line that is not JSON: {line.strip()[:200]}")
            return None
        if not isinstance(event, dict):
            _warn("recorder: ignoring an event that is not a JSON object")
            return None
        kind = event.get("event")
        if kind == "ready":
            tracks = event.get("tracks")
            listed = ", ".join(map(str, tracks)) if isinstance(tracks, list) else "audio"
            version = event.get("version")
            if version != HELPER_VERSION:
                _warn(
                    f"the recorder reports version {version!r}, but this Mika expects "
                    f"{HELPER_VERSION}; rebuild it with: {BUILD_HINT}"
                )
            if self.stop_deadline is None:  # not when a stop came first
                _info(f"Recording {listed} (session {self.session_id}). Press Ctrl+C to stop.")
        elif kind == "segment":
            self._segment(event)
        elif kind == "warning":
            track = event.get("track")
            where = f" ({track})" if track else ""
            _warn(f"recorder warning{where}: {event.get('message') or event.get('code')}")
        elif kind == "error":
            self.helper_error = True
            _warn(f"recorder error: {event.get('message')}")
        elif kind == "stopped":
            self.stopped = True
        else:
            _warn(f"recorder: ignoring unknown event {kind!r}")
            return None
        return event

    def _segment(self, event: dict) -> None:
        track, name, started_at = event.get("track"), event.get("path"), event.get("started_at")
        match = _SEGMENT_NAME.match(name) if isinstance(name, str) else None
        if (
            track not in ("mic", "system")
            or match is None
            or match.group(1) != track
            or type(started_at) not in (int, float)
            or not math.isfinite(started_at)
        ):
            self.failed = True
            _warn(f"recorder: invalid segment event: {json.dumps(event)[:200]}")
            return
        # After a stop request, files only join the final pass, which shares one budget
        # (stop_deadline): no event starts a database wait of its own any more.
        if self.stop_deadline is not None:
            if name not in self.registered and name not in self.rejected:
                self.unregistered.setdefault(name, (track, float(started_at)))
            return
        # Retry the files held back earlier, then register this one. While the database
        # still fails, this file would wait just as long: queue it instead.
        if not self._register_held_back():
            if name not in self.registered and name not in self.rejected:
                self.unregistered.setdefault(name, (track, float(started_at)))
            return
        self.register(track, float(started_at), name)

    def _known_names(self, busy_timeout: float | None = None) -> set[str]:
        prefix = f"{self.session_id}/"
        with db.open_db(self.config.db_path, read_only=True, busy_timeout=busy_timeout) as conn:
            rows = conn.execute(
                "SELECT path FROM recordings WHERE session_id=?", (self.session_id,)
            ).fetchall()
        return {row[0][len(prefix) :] for row in rows if row[0].startswith(prefix)}

    def collect_unannounced(self) -> set[str] | None:
        """Queue every finalized file in out_dir that the database does not list.

        The database decides, not what this process registered: a database restored from an
        older copy meanwhile may lack files registered earlier, and the helper may have
        written files it never announced (say, on a crash). A file whose registration failed
        is retried. Returns the finalized names found, or None when the directory or the
        database could not be read (the session then stays open, so nothing in it is lost).
        """
        if self.mismatch is not None:
            return None
        try:
            names = sorted(entry.name for entry in os.scandir(self.out_dir) if entry.is_file())
        except OSError as exc:
            _warn(f"could not list {self.out_dir}: {exc}")
            return None
        try:
            known = _db_attempt(self._known_names, self.stop_deadline)
        except (OSError, sqlite3.Error) as exc:
            _warn(f"could not read the registered files of session {self.session_id}: {exc}")
            return None
        forgotten, self.registered = self.registered - known, known
        finalized = set()
        for name in names:
            match = _SEGMENT_NAME.match(name)
            if match is None:
                continue
            finalized.add(name)
            if name in self.registered or name in self.rejected or name in self.unregistered:
                continue
            if name in forgotten:
                _warn(f"registering {name} again: the database no longer lists it")
            else:
                _warn(f"registering {name}, which the recorder did not announce")
            self.unregistered[name] = (match.group(1), int(match.group(2)) / 1000)
        return finalized

    def register_remaining(self) -> bool:
        """Register every finalized file left; return whether none is left unregistered.

        A file that cannot be read right now (permissions, too many open files, an I/O
        error) stays unregistered while the others are registered; so do the files a
        database that stays busy (for DB_RETRY_SECONDS in all, counted from the stop request
        when there was one, then once more briefly per file) holds back. The session then
        stays open and the next recovery tries again.
        """
        self.begin_stop()
        listed = self.collect_unannounced()
        self._register_held_back()
        if listed is None or self.unregistered:
            return False
        self.finalized = listed - self.rejected
        return True

    def close(self, ended_at: float) -> bool:
        if self.mismatch is not None:
            return False
        prefix = f"{self.session_id}/"
        try:
            _retry_db(
                lambda: ingest.end(
                    self.config,
                    self.session_id,
                    ended_at,
                    expect=self.expect,
                    registered=[prefix + name for name in sorted(self.finalized)],
                ),
                time.monotonic() + DB_RETRY_SECONDS,
            )
        except ingest.SessionMismatchError as exc:
            self._mismatched(exc)
            return False
        except ingest.UnregisteredRecordingsError as exc:
            # Restored between the last check and the end: the next recovery registers them.
            self.failed = True
            _warn(
                f"could not close session {self.session_id}: {exc} The session stays open; "
                "the next 'mika record', 'mika worker' or 'mika setup' registers its files "
                "and closes it."
            )
            return False
        except (OSError, OverflowError, ValueError, sqlite3.Error) as exc:
            self.failed = True
            _warn(
                f"could not close session {self.session_id}: {exc}. The next 'mika record' "
                "or 'mika worker' closes it."
            )
            return False
        return True


def _data_root(config: Config) -> Path:
    # The data directory itself may sit behind a symlink (/var -> /private/var, another
    # volume); from audio/ downward nothing is followed.
    return config.data_dir.resolve(strict=True)


def _insert_session(
    config: Config,
    lock: int,
    started_at: float,
    capture: context.Capture | None = None,
    managed: bool = False,
) -> tuple[int, str | None]:
    """Insert the session row, writing its marker into the locked file before the row commits.

    The marker (session ID, start time, store ID) is flushed to disk inside the transaction,
    so every committed session row created here has a marker that names it. If the process
    dies before the commit, the row is rolled back and the marker names a session that does
    not exist (or, after the ID is used again, one with another start time).
    """
    with db.open_db(config.db_path) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        # Another recorder may have started since the menu's last status probe.
        if (
            managed
            and conn.execute("SELECT 1 FROM sessions WHERE ended_at IS NULL LIMIT 1").fetchone()
        ):
            raise RecorderError("a recording session is already open")
        store = db.store_id(conn)
        session_id = db.create_session(conn, started_at)
        if capture:
            try:
                capture.bind(conn, store, session_id, started_at)
            except sqlite3.Error:
                capture.stop()
                _warn("screen context unavailable (session)")
        write_marker(lock, session_marker(session_id, started_at, store))
    return session_id, store


def _create_locked(name: str, audio: int) -> int:
    """Create name in audio/ exclusively, already locked (O_EXLOCK where available)."""
    flags = os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW
    exlock = getattr(os, "O_EXLOCK", 0)
    if exlock:
        # Created and locked in one step, so recover_sessions() never finds it unlocked.
        return os.open(name, flags | exlock | os.O_NONBLOCK, 0o600, dir_fd=audio)
    fd = os.open(name, flags, 0o600, dir_fd=audio)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise
    return fd


def _same_file(fd: int, name: str, directory: int) -> bool:
    """Whether name in directory is still the file open as fd (not moved or replaced)."""
    try:
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
    except FileNotFoundError:
        return False
    opened = os.fstat(fd)
    return (info.st_dev, info.st_ino) == (opened.st_dev, opened.st_ino)


def _create_session(
    config: Config, capture: context.Capture | None = None, *, managed: bool = False
) -> tuple[int, int, float, str | None]:
    """Open a session with a newly created audio/<id>/; return (id, held lock fd, start, store).

    The lock is taken on a temporary file in audio/ (.recording-<pid>-<random>.lock), which
    gets the session's marker before the session row commits (_insert_session), and is then
    moved into the new directory, so the session's lock file is locked from the moment it
    exists. Each step is flushed to disk before the next. A directory that already exists is
    never reused: its files belong to something this database does not know. If the process
    dies before the move, recover_sessions() finds the temporary file unlocked and closes
    the session it names.
    """
    root = _data_root(config)
    with open_directory(root, (config.audio_dir.name,)) as audio:
        for _ in range(MAX_SESSION_ATTEMPTS):
            temp = f".recording-{os.getpid()}-{secrets.token_hex(4)}.lock"
            fd = _create_locked(temp, audio)
            # Left open by an unexpected error: keep the temporary file, so that recovery
            # closes the session it names.
            kept = left_open = False
            try:
                # Recovery finds an interrupted start by this file: make its name durable
                # before a session row can exist.
                os.fsync(audio)
                started_at = time.time()
                session_id, store = _retry_db(
                    lambda started_at=started_at: _insert_session(
                        config, fd, started_at, capture, managed
                    ),
                    time.monotonic() + DB_RETRY_SECONDS,
                )
                left_open = True
                name = str(session_id)
                try:
                    os.mkdir(name, 0o700, dir_fd=audio)
                except FileExistsError:
                    _warn(
                        f"{config.audio_dir / name} already exists (perhaps from before a "
                        "database restore); it is left untouched and a new session is used"
                    )
                    left_open = not _close_empty(config, session_id, started_at, store)
                    continue
                except OSError:
                    left_open = not _close_empty(config, session_id, started_at, store)
                    raise
                try:
                    with open_directory(Path(name), (), dir_fd=audio) as directory:
                        os.fchmod(directory, 0o700)
                        os.rename(
                            temp, f"{name}/{RECORDING_LOCK}", src_dir_fd=audio, dst_dir_fd=audio
                        )
                        os.fsync(directory)
                    os.fsync(audio)
                except OSError:
                    left_open = not _close_empty(config, session_id, started_at, store)
                    try:
                        # Just created by this process; empty unless the move succeeded.
                        os.rmdir(name, dir_fd=audio)
                    except OSError:
                        pass
                    raise
                kept = True
                return session_id, fd, started_at, store
            finally:
                if not kept:
                    if not left_open and _same_file(fd, temp, audio):
                        try:
                            os.unlink(temp, dir_fd=audio)
                        except OSError:
                            pass
                    os.close(fd)
    raise RecorderError(
        f"the next {MAX_SESSION_ATTEMPTS} session directories already exist in "
        f"{config.audio_dir}; move the directories this database does not know elsewhere"
    )


def _close_empty(config: Config, session_id: int, started_at: float, store: str | None) -> bool:
    try:
        _retry_db(
            lambda: ingest.end(config, session_id, started_at, expect=(store, started_at)),
            time.monotonic() + DB_RETRY_SECONDS,
        )
    except (OSError, ValueError, sqlite3.Error) as exc:
        _warn(f"could not close the empty session {session_id}: {exc}")
        return False
    return True


def _discard_unused(session: "_Session", lock: int) -> bool:
    """Remove a closed session that never recorded: its directory, then its row.

    Used when the recorder never got ready. The directory goes only if it holds nothing but
    this session's lock file (the one still held as lock). Each step leaves a consistent
    state if the process dies after it: a closed session with its directory, or a closed
    empty session.
    """
    config, name = session.config, str(session.session_id)
    try:
        with open_directory(_data_root(config), (config.audio_dir.name,)) as audio:
            with open_directory(Path(name), (), dir_fd=audio) as directory:
                entries = {entry.name for entry in os.scandir(directory)}
                if not entries <= {RECORDING_LOCK}:
                    return False
                if entries:
                    if not _same_file(lock, RECORDING_LOCK, directory):
                        return False
                    os.unlink(RECORDING_LOCK, dir_fd=directory)
            os.rmdir(name, dir_fd=audio)
        return _retry_db(
            lambda: ingest.discard_empty(config, session.session_id, expect=session.expect),
            time.monotonic() + DB_RETRY_SECONDS,
        )
    except ingest.SessionMismatchError as exc:
        # Replaced after the session closed: a recording problem, like any other mismatch.
        session.failed = True
        session.mismatch = str(exc)
        _warn(f"could not remove the unused session {session.session_id}: {exc}")
        return False
    except (OSError, ValueError, sqlite3.Error) as exc:
        _warn(f"could not remove the unused session {session.session_id}: {exc}")
        return False


def recover_sessions(config: Config) -> int:
    """Finish sessions an interrupted mika record left open; return how many were closed.

    A session qualifies when audio/<id>/.mika-recording.lock names this session of this
    store (session ID, start time and store ID; see audio.session_marker) and this process
    can lock it (audio.lock_session_dir): neither mika record nor the helper it started,
    which inherits the lock and finalizes its last file before it exits, holds it. The lock
    is kept until the session is closed. Its finalized WAV files that are not registered yet
    are registered, and the session is closed at the end of its last file. A lock file that
    names another session (left by an older database, say), or that holds no readable
    marker, is never used, and sessions without the lock file (for example ones driven
    through python -m mika.ingest) and .partial files are left alone: the helper writes
    their header only when it finalizes them, so they are never registered (the retention
    pass removes them with the session's directory). A session whose start was interrupted
    before its lock file moved into its directory is closed empty
    (_recover_unfinished_starts).
    """
    if not config.db_path.exists():
        return 0
    with db.open_db(config.db_path, create=False) as conn:
        open_sessions = conn.execute(
            "SELECT id, started_at FROM sessions WHERE ended_at IS NULL ORDER BY id"
        ).fetchall()
        store = db.store_id(conn)
    recovered = 0
    try:
        with open_directory(_data_root(config), (config.audio_dir.name,)) as audio:
            _recover_unfinished_starts(config, audio, store)
            for row in open_sessions:
                if _recover_session(config, audio, row["id"], row["started_at"], store):
                    recovered += 1
    except FileNotFoundError:
        pass
    return recovered


def _recover_unfinished_starts(config: Config, audio: int, store: str | None) -> None:
    """Close sessions whose start died before its lock file moved into their directory."""
    names = sorted(entry.name for entry in os.scandir(audio) if _TEMP_LOCK.match(entry.name))
    for name in names:
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=audio)
        except OSError:
            continue
        try:
            _recover_unfinished_start(config, audio, store, name, fd)
        except (OSError, sqlite3.Error) as exc:
            # Keep the file: the next run tries again.
            _warn(f"could not check the interrupted session start {name}: {exc}")
        finally:
            os.close(fd)


def _recover_unfinished_start(
    config: Config, audio: int, store: str | None, name: str, fd: int
) -> None:
    """Judge one temporary lock file of _create_session, holding its lock throughout.

    Taking the lock proves its start is over. The file must still be at this name: a start
    that moved it into audio/<id>/ handed the session to _recover_session. An empty file
    comes from a start that died before it wrote the marker, so before its session row could
    commit; it is removed. A marker of this store names the row its start created, if it
    committed; that session is closed empty (_close_unstarted). Anything else (another
    store's marker, unknown content) is left alone, and so is a file that cannot be read
    right now.
    """
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return  # that recording is still starting, or recording
    if not _same_file(fd, name, audio):
        return
    data = read_marker(fd)
    marker = parse_marker(data)
    if marker is None:
        if not data.strip():
            os.unlink(name, dir_fd=audio)
        return
    if marker["store_id"] != store:
        return
    if _close_unstarted(config, audio, name, marker):
        os.unlink(name, dir_fd=audio)


def _close_unstarted(config: Config, audio: int, name: str, marker: dict) -> bool:
    """Close the session an interrupted start created; return whether its file can go.

    The marker names one row by ID and start time. Nothing is closed unless that row is open
    without recordings, no other live start claims the same session (only an identical start
    time after a rolled-back insert could), and audio/<id>/ holds no lock file of a start
    that got further. A directory is never removed here: one this start may have created
    cannot be told from one that already existed, so an empty audio/<id>/ can stay behind.
    """
    session_id, started_at = marker["session_id"], marker["started_at"]
    with db.open_db(config.db_path, create=False) as conn:
        row = conn.execute(
            """SELECT started_at, ended_at,
                EXISTS (SELECT 1 FROM recordings r WHERE r.session_id = s.id) AS recorded
            FROM sessions s WHERE id=?""",
            (session_id,),
        ).fetchone()
    if row is None or row["started_at"] != started_at or row["ended_at"] is not None:
        return True  # the insert rolled back, or the session is closed: nothing to close
    if row["recorded"]:
        return True  # registered through other means; not this start's to close
    # Look at the other temporary files before the directory: a live start that moves its
    # file in between is then seen in one of the two places.
    if _claimed_by_live_start(audio, name, marker):
        return False
    try:
        with (
            open_directory(Path(str(session_id)), (), dir_fd=audio) as directory,
            lock_session_dir(directory, (session_id, started_at, marker["store_id"])) as owner,
        ):
            if owner == BUSY:
                return False  # in use: decide later
            if owner == OWNED:
                return True  # a start got as far as its directory: _recover_session's job
    except FileNotFoundError:
        pass
    if not _close_empty(config, session_id, started_at, marker["store_id"]):
        return False
    _warn(f"closed session {session_id}, which an interrupted 'mika record' opened but never used")
    return True


def _claimed_by_live_start(audio: int, name: str, marker: dict) -> bool:
    """Whether another temporary lock file with the same marker is still held."""
    for entry in os.scandir(audio):
        if entry.name == name or not _TEMP_LOCK.match(entry.name):
            continue
        try:
            fd = os.open(entry.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=audio)
        except OSError:
            continue
        try:
            if parse_marker(read_marker(fd)) != marker:
                continue
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except OSError:
                return True
        except OSError:
            return True  # cannot tell: assume it is alive
        finally:
            os.close(fd)
    return False


def _recover_session(
    config: Config, audio: int, session_id: int, started_at: float, store: str | None
) -> bool:
    name = str(session_id)
    try:
        with (
            open_directory(Path(name), (), dir_fd=audio) as directory,
            lock_session_dir(directory, (session_id, started_at, store)) as owner,
        ):
            if owner != OWNED:
                # Still recording (or the helper still finalizes), or a directory this
                # session did not create.
                return False
            with db.open_db(config.db_path, read_only=True) as conn:
                row = conn.execute(
                    "SELECT ended_at FROM sessions WHERE id=?", (session_id,)
                ).fetchone()
            if row is None or row["ended_at"] is not None:
                return False  # another process recovered it meanwhile
            session = _Session(
                config,
                session_id,
                config.audio_dir / name,
                started_at,
                expect=(store, started_at),
            )
            if not session.register_remaining():
                if session.mismatch is None:
                    _warn(
                        f"session {session_id} was left open by an interrupted recording, and "
                        f"{_audio_files(len(session.unregistered))} of it cannot be "
                        "registered yet; the next 'mika record', 'mika worker' or 'mika setup' "
                        "tries again"
                    )
                return False
            added = session.added
            if not session.close(_recovered_end(config, session_id, started_at)):
                return False
            partials = sum(1 for entry in os.scandir(directory) if entry.name.endswith(".partial"))
    except FileNotFoundError:
        return False
    except (OSError, sqlite3.Error) as exc:
        _warn(f"could not recover session {session_id}: {exc}")
        return False
    note = ""
    if partials:
        note = (
            f" {plural(partials, 'unfinished .partial file')} "
            f"{'stays' if partials == 1 else 'stay'} in "
            f"{config.audio_dir / name} until the retention period ends."
        )
    _warn(
        f"recovered session {session_id}, left open by an interrupted recording: registered "
        f"{added} more {'audio file' if added == 1 else 'audio files'} and closed it.{note}"
    )
    return True


def _recovered_end(config: Config, session_id: int, started_at: float) -> float:
    with db.open_db(config.db_path, read_only=True) as conn:
        (end,) = conn.execute(
            "SELECT MAX(started_at + duration_seconds) FROM recordings WHERE session_id=?",
            (session_id,),
        ).fetchone()
    return started_at if end is None else max(started_at, end)


# Status locks only this advisory record, never the audio or worker locks.
_LIVE_SIZE = 8192


@contextmanager
def _run_dir(config: Config, *, create: bool):
    root = _data_root(config)
    if create:
        try:
            (root / "run").mkdir(mode=0o700)
        except FileExistsError:
            pass
    with open_directory(root, ("run",)) as directory:
        info = os.fstat(directory)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise PermissionError("run/ is not private")
        yield directory


def _warning(event: dict) -> dict:
    # Do not persist raw diagnostics, which may contain paths and device names.
    code = event.get("code")
    if not isinstance(code, str) or not re.fullmatch("[a-z][a-z0-9_]{0,63}", code):
        code = "recorder_warning"
    track = event.get("track")
    messages = {
        "mic_fallback": "The recorder switched to another microphone.",
        "silent": "The recording may be silent.",
    }
    return dict(
        code=code,
        track=track if track in ("mic", "system") else None,
        message=messages.get(code, "Recorder warning: " + code),
    )


class _Live:
    """One writer, one inode, held only for the capture and registration lifetime."""

    def __init__(self, session: _Session, source: Source, stack: ExitStack):
        directory = stack.enter_context(_run_dir(session.config, create=True))
        name = f"{session.session_id}.state"
        try:
            self.fd = _create_locked(name, directory)
        except FileExistsError:
            # A restored database can reuse the ID of a crashed writer.
            stale = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            try:
                info = os.fstat(stale)
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
                    raise
                fcntl.flock(stale, fcntl.LOCK_EX | fcntl.LOCK_NB)
                if not _same_file(stale, name, directory):
                    raise
                os.unlink(name, dir_fd=directory)
            finally:
                os.close(stale)
            self.fd = _create_locked(name, directory)
        stack.callback(os.close, self.fd)

        def remove():
            if session.keep_state:
                return
            try:
                if _same_file(self.fd, name, directory):
                    os.unlink(name, dir_fd=directory)
            except OSError:
                _warn("could not remove recording state")

        stack.callback(remove)
        self.generation = 0
        self.data = dict(
            store_id=session.expect[0],
            session_id=session.session_id,
            started_at=session.started_at,
            source=source,
            state="starting",
            ready_at=None,
            warnings=[],
        )
        self.write()

    def write(self):
        self.generation += 1
        generation = self.generation.to_bytes(8)
        body = json.dumps(self.data, allow_nan=False).encode().ljust(_LIVE_SIZE - 48)
        record = generation + body + hashlib.sha256(body).digest() + generation
        if len(record) != _LIVE_SIZE or os.pwrite(self.fd, record, 0) != len(record):
            raise OSError("incomplete recording state")


def _read_locked(directory: int, name: str) -> dict | None:
    fd = os.open(name, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=directory)
    try:
        info = os.fstat(fd)
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_nlink != 1
            or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o600
            or info.st_size != _LIVE_SIZE
        ):
            return None
        record = os.pread(fd, _LIVE_SIZE, 0)
        body = record[8:-40]
        if (
            len(record) != _LIVE_SIZE
            or record[:8] != record[-8:]
            or hashlib.sha256(body).digest() != record[-40:-8]
            or record != os.pread(fd, _LIVE_SIZE, 0)
            or not _same_file(fd, name, directory)
        ):
            return None
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return json.loads(body)
        return None  # Crash remnant, no writer.
    finally:
        os.close(fd)


def read_live(config: Config, store: str | None, session_id: int, started_at: float) -> dict | None:
    """Only infer external ownership if both publication and local marker are absent."""
    if not store:
        return None
    try:
        with _run_dir(config, create=False) as directory:
            data = _read_locked(directory, f"{session_id}.state")
        if not isinstance(data, dict):
            return None
        if (data["store_id"], data["session_id"], data["started_at"]) != (
            store,
            session_id,
            started_at,
        ):
            return None
        state, ready, source = data["state"], data["ready_at"], data["source"]
        if state not in ("starting", "recording", "stopping") or source not in (
            "mic",
            "both",
            "system",
        ):
            return None
        if ready is not None and (type(ready) not in (int, float) or not math.isfinite(ready)):
            return None
        if (state == "recording" and ready is None) or (state == "starting" and ready is not None):
            return None
        warnings = data["warnings"]
        if (
            not isinstance(warnings, list)
            or len(warnings) > 8
            or not all(isinstance(w, dict) and _warning(w) == w for w in warnings)
        ):
            return None
        return dict(
            state=state,
            source=source,
            session_id=session_id,
            ready_at=ready,
            is_recording=True if state == "recording" else None,
            warnings=warnings,
        )
    except FileNotFoundError:
        try:
            parts = (config.audio_dir.name, str(session_id))
            with open_directory(_data_root(config), parts) as directory:
                os.lstat(RECORDING_LOCK, dir_fd=directory)
        except FileNotFoundError:
            pass
        except OSError:
            return None
        else:
            return None  # Local writer, possibly gone before publication or recovery.
        return dict(
            state="external",
            source="external",
            is_recording=True,
            session_id=None,
            ready_at=None,
            warnings=[],
        )
    except (OSError, KeyError, ValueError, OverflowError, RecursionError):
        return None


class _Control:
    """Stop requests from signals, and the helper process they apply to.

    Signals (SIGINT, SIGTERM and SIGHUP alike): the first stops the recording; the next stops
    waiting for transcription after the chunk in progress; later ones only say that Mika is
    waiting for that chunk. Mika never exits while a model call is still running, so the
    worker lock is never released under it.
    """

    def __init__(self) -> None:
        self.stop_requested = threading.Event()
        self.capture: context.Capture | None = None
        self.recording_over = threading.Event()
        self.process: subprocess.Popen[str] | None = None
        self.ready = False
        # The helper got ready before any stop request: the recording really started.
        self.started = False
        self.terminated = False
        self.killer: threading.Timer | None = None
        self.transcriber: _Transcriber | None = None
        self.session: _Session | None = None
        self.publication = ExitStack()
        self.live: _Live | None = None
        self.events = None

    @contextmanager
    def watch_parent(self, managed: bool):
        if not managed:
            yield
            return
        self.events = sys.stdout
        fd = sys.stdin.fileno()
        poll = select.poll()
        poll.register(fd, select.POLLIN)

        def disconnected(timeout):
            try:
                return bool(poll.poll(timeout)) and not os.read(fd, 4096)
            except OSError:
                return True

        def watch():
            while not self.recording_over.is_set() and not self.stop_requested.is_set():
                if disconnected(100):
                    if not self.recording_over.is_set() and not self.stop_requested.is_set():
                        os.kill(os.getpid(), signal.SIGINT)
                    break

        # Keep all normal progress (including the worker thread) off the event stream.
        with redirect_stdout(sys.stderr):
            if disconnected(0):
                self.request_stop()
            watcher = threading.Thread(target=watch, name="mika-parent")
            watcher.start()
            try:
                yield
            finally:
                self.recording_over.set()
                watcher.join()  # never signal after handle_signals restores the old handlers

    def emit(self, event: str, **fields):
        if self.events is not None:
            try:
                line = json.dumps(dict(v=1, event=event, **fields)) + "\n"
                os.write(self.events.fileno(), line.encode())
            except (OSError, ValueError):
                # The owner may have died. stdin EOF still drives normal finalization.
                pass

    def publish(self, state: str | None = None, *, ready_at=None, warning=None):
        if not self.live:
            return
        data = self.live.data
        if state and state == data["state"]:
            return
        if state:
            data["state"] = state
        if ready_at is not None:
            data["ready_at"] = ready_at
        if warning:
            others = [
                w
                for w in data["warnings"]
                if (w["code"], w["track"]) != (warning["code"], warning["track"])
            ]
            data["warnings"] = others[-7:] + [warning]
        try:
            self.live.write()
            if warning:
                self.emit("warning", **warning)
        except (OSError, ValueError):
            _warn("could not update recording state")
            self.live = None
            self.publication.close()
            if self.events is not None:
                self.session.failed = True
                self.request_stop()

    def request_stop(self) -> None:
        """Stop the recording: fix the registration budget, then stop the helper."""
        self.stop_requested.set()
        if self.capture:
            self.capture.stop()
        if self.session is not None:
            self.session.begin_stop()
        self.stop_helper()

    def on_signal(self, _signum: int, _count: int) -> None:
        if not self.stop_requested.is_set():
            _say("\nStopping the recording...", error=True)
            self.request_stop()
        elif self.transcriber is not None and not self.transcriber.abort.is_set():
            self.transcriber.stop()
            _say(
                "Not waiting for transcription; run 'mika worker' later to finish it.",
                error=True,
            )
        elif self.transcriber is not None and self.transcriber.thread.is_alive():
            _say(
                "Waiting for the chunk in progress to finish; Mika exits right after it.",
                error=True,
            )
        elif not self.recording_over.is_set():
            _say("Still stopping the recording; the recorder finalizes its last files.", error=True)

    def on_ready(self, transcriber: "_Transcriber | None") -> None:
        """The helper captures audio: start transcribing alongside, or stop it if asked to.

        A stop requested before ready wins: the helper is stopped and nothing starts on the
        transcription queue. A repeated ready event changes nothing.
        """
        self.ready = True
        if self.stop_requested.is_set():
            self.stop_helper()
            return
        self.started = True
        if transcriber is not None and self.transcriber is None:
            self.transcriber = transcriber
            transcriber.thread.start()

    def stop_helper(self) -> None:
        """Close stdin (EOF stops the helper too), SIGTERM it once it is ready, arm the killer.

        Before the ready event the helper may not have installed its signal handlers yet, so
        a SIGTERM would kill it before it finalizes anything; EOF and the killer cover that.
        """
        process = self.process
        if process is None or process.poll() is not None:
            return
        if process.stdin is not None:
            try:
                process.stdin.close()
            except OSError:
                pass
        if self.ready and not self.terminated:
            self.terminated = True
            try:
                process.send_signal(signal.SIGTERM)
            except OSError:
                pass
        if self.killer is None:
            self.killer = threading.Timer(STOP_TIMEOUT_SECONDS, self._kill)
            self.killer.daemon = True
            self.killer.start()

    def _kill(self) -> None:
        process = self.process
        if process is not None and process.poll() is None:
            _warn("the recorder did not stop in time; killing it")
            process.kill()

    def shutdown(self) -> None:
        """Make sure the helper is gone and the killer timer is cancelled."""
        process = self.process
        try:
            if process is not None and process.poll() is None:
                self.stop_helper()
                try:
                    process.wait(STOP_TIMEOUT_SECONDS)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        finally:
            if self.killer is not None:
                self.killer.cancel()
            if process is not None and process.stdin is not None:
                try:
                    process.stdin.close()
                except OSError:
                    pass


def record(
    config: Config,
    helper: Path,
    options: RecordOptions,
    *,
    build_worker: Callable[[Config], TranscriptionWorker],
) -> int:
    """Run one recording session; returns the process exit code.

    0: the audio is saved and registered and transcription had no problem (or is off, not set
    up, or left to a worker that is still running). 1: a recording problem (the helper failed,
    a file could not be registered or the session could not be closed). 3: the audio is saved,
    but transcription failed for some chunks, stopped on an error, was left in the queue
    because the worker holding the transcription lock was stopping and did not finish in time,
    or never started because the recording was stopped before the helper was ready.

    A recording that never started (stopped before the helper was ready, or the helper ended
    before it was ready) does not start on the transcription queue, and its session is
    removed again unless the helper still finalized a file. Such a file stays queued for
    mika worker: with transcription on, that is reported and the exit status is 3.
    """
    if problem := audio_dir_problem(config):
        _warn(f"{problem}.")
        return EXIT_RECORDING_PROBLEM
    control = _Control()
    with handle_signals(control.on_signal), control.watch_parent(options.managed):
        mkdir_private(config.audio_dir)
        try:
            recover_sessions(config)
        except (OSError, sqlite3.Error) as exc:
            _warn(f"could not check for interrupted sessions: {exc}")
        if control.stop_requested.is_set():
            _info("Stopped before the recording started.")
            return EXIT_OK
        try:
            if config.context.enabled and options.synthetic is None:
                control.capture = context.Capture(config, _warn)
            if options.managed or control.capture:
                session_id, lock, started_at, store = _create_session(
                    config, control.capture, managed=options.managed
                )
            else:
                session_id, lock, started_at, store = _create_session(config)
        except (RecorderError, OSError, sqlite3.Error) as exc:
            _warn(f"could not start a recording session: {exc}")
            return EXIT_RECORDING_PROBLEM
        session = _Session(
            config,
            session_id,
            config.audio_dir / str(session_id),
            started_at,
            expect=(store, started_at),
        )
        control.session = session
        if control.stop_requested.is_set():
            session.begin_stop()
        transcriber: _Transcriber | None = None
        completed = False
        try:
            try:
                control.live = _Live(session, options.source, control.publication)
            except (OSError, ValueError):
                control.publication.close()
                _warn("could not publish recording state in private run/ directory")
                if options.managed:
                    return EXIT_RECORDING_PROBLEM
            control.emit("starting", session_id=session_id, source=options.source)
            # Checked now, so setup problems show before recording; the thread starts with
            # the recording (on the helper's ready event), so a recording that never starts
            # does not start on the queue either.
            transcriber = _prepare_transcriber(config, options, build_worker, store)
            if not control.stop_requested.is_set():
                _run_helper(helper, session.out_dir, options, session, control, lock, transcriber)
            completed = True
        finally:
            # A session whose recording never started holds nothing unless the helper still
            # finalized a file: remove it again.
            control.publish("stopping")
            with control.publication:
                discarded = _close_session(session, lock, discard_unused=not control.started)
            if discarded and control.stop_requested.is_set():
                _info("Stopped before the recording started.")
            if not completed and transcriber is not None and transcriber.thread.is_alive():
                # An error is on its way out: stop after the chunk in progress, but never
                # leave a model call running behind the released lock.
                transcriber.stop()
                transcriber.finish()
                transcriber.thread.join()
        # From here on, Ctrl+C stops waiting for transcription.
        control.recording_over.set()
        control.stop_requested.set()
        transcription_problem = False
        if control.transcriber is not None:
            control.transcriber.finish()
            transcription_problem = _wait_for_transcription(config, control.transcriber)
        elif transcriber is not None and session.registered and session.mismatch is None:
            # Stopped before the helper was ready: this recording's files were registered but
            # never transcribed here (the queue was left alone on purpose).
            transcription_problem = _report_untranscribed(session)
    if session.failed or session.helper_error:
        return EXIT_RECORDING_PROBLEM
    return EXIT_TRANSCRIPTION_PROBLEM if transcription_problem else EXIT_OK


def _close_session(session: _Session, lock: int, *, discard_unused: bool = False) -> bool:
    """Register what is left and close the session, then release its lock.

    The lock file stays in the directory: it names the session, which lets the retention
    pass recognize the directory as Mika's. An open session keeps it too, which tells
    recover_sessions() to finish the session later. With discard_unused, a session that got
    no file is removed again; returns whether it was.
    """
    closed = discarded = False
    try:
        if session.register_remaining():
            # The wall clock may have stepped back while recording (an NTP correction).
            closed = session.close(max(session.started_at, time.time()))
        elif session.mismatch is None:
            session.failed = True
            count = len(session.unregistered)
            _warn(
                f"{_audio_files(count)} of session {session.session_id} could not be "
                "registered yet; the session stays open, and the next 'mika record', "
                f"'mika worker' or 'mika setup' registers {'it' if count == 1 else 'them'} "
                "and closes it"
            )
        if closed and discard_unused and not session.registered and not session.rejected:
            discarded = _discard_unused(session, lock)
    finally:
        session.keep_state = not closed
        os.close(lock)
    if closed and not discarded:
        _info(
            f"Session {session.session_id} closed with "
            f"{plural(len(session.registered), 'audio file')}."
        )
    return discarded


def _prepare_transcriber(
    config: Config,
    options: RecordOptions,
    build_worker: Callable[[Config], TranscriptionWorker],
    store: str | None = None,
) -> _Transcriber | None:
    """Check the transcription setup and return a transcriber that is not started yet."""
    if not options.transcribe:
        return None
    try:
        worker = build_worker(config)
    except AsrSetupError as exc:
        _warn(f"{exc}\nRecording continues; the audio is saved and can be transcribed later.")
        return None
    return _Transcriber(config, worker, store)


def _report_untranscribed(session: _Session) -> bool:
    """Say how many chunks of this session wait for mika worker; return whether any do."""
    try:
        with db.open_db(session.config.db_path, read_only=True) as conn:
            (left,) = conn.execute(
                f"""SELECT COUNT(*) FROM chunks c JOIN recordings r ON r.id = c.recording_id
                WHERE r.session_id = ? AND ({db.QUEUED_CHUNK_CONDITION})""",
                (session.session_id,),
            ).fetchone()
    except (OSError, sqlite3.Error):
        left = "some"
    if not left:
        return False
    _warn(
        "transcription did not start, because the stop came before the recorder was ready. "
        f"{waiting_chunks(left)}; run 'mika worker' to transcribe the rest."
    )
    return True


def _expire_context(session: _Session) -> None:
    try:
        with db.open_db(session.config.db_path, create=False, busy_timeout=0.05) as conn:
            if db.store_id(conn) == session.expect[0]:
                context.expire_context(conn, session.config.context.retention_days)
    except (OSError, sqlite3.Error):
        _warn("could not expire screen context")


def _run_helper(
    helper: Path,
    out_dir: Path,
    options: RecordOptions,
    session: _Session,
    control: _Control,
    lock: int,
    transcriber: "_Transcriber | None",
) -> None:
    """Record until the helper exits. Whatever happens, the helper is stopped on the way out.

    The helper inherits the session's lock: if this process dies, the session stays locked
    until the helper has finalized its last file and exited, so recover_sessions() never
    closes the session under it. The transcriber starts once the helper is ready.
    """
    try:
        process = subprocess.Popen(
            helper_command(helper, out_dir, options),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
            pass_fds=(lock,),
        )
    except OSError as exc:
        _warn(f"could not start the recorder {helper}: {exc}")
        session.helper_error = True
        return
    control.process = process
    try:
        if control.stop_requested.is_set():
            control.stop_helper()
        # Read on a helper thread: the main thread then wakes up regularly, so a signal
        # delivered to another thread still runs its Python handler promptly.
        lines: queue.Queue[str | None] = queue.Queue()
        reader = threading.Thread(
            target=_pump,
            args=(process, lines, control.capture),
            name="mika-recorder-stdout",
            daemon=True,
        )
        reader.start()
        expected = ["mic", "system"] if options.source == "both" else [options.source]
        maintenance = 0.0
        while True:
            if session.config.context.retention_days and time.monotonic() >= maintenance:
                maintenance = time.monotonic() + 3600
                try:
                    threading.Thread(target=_expire_context, args=(session,), daemon=True).start()
                except RuntimeError:
                    _warn("could not start screen context maintenance")
            if control.stop_requested.is_set():
                control.publish("stopping")
            try:
                line = lines.get(timeout=0.2)
            except queue.Empty:
                continue
            if line is None:
                break
            event = session.handle(line) if line.strip() else None
            if not event:
                continue
            kind = event["event"]
            if kind == "ready" and not control.ready:
                tracks = event.get("tracks")
                matches = isinstance(tracks, list) and sorted(map(str, tracks)) == expected
                if not matches:
                    _warn("recorder tracks did not match the requested source")
                    if options.managed:
                        session.helper_error = True
                        control.request_stop()
                    else:
                        control.publication.close()
                        control.live = None
                control.on_ready(transcriber)
                if control.started and matches and not (session.stopped or session.helper_error):
                    if (
                        control.capture
                        and event.get("synthetic") is False
                        and not control.stop_requested.is_set()
                        and process.poll() is None
                    ):
                        control.capture.start()
                    ready_at = time.time()
                    control.publish("recording", ready_at=ready_at)
                    control.emit(
                        "ready",
                        session_id=session.session_id,
                        source=options.source,
                        ready_at=ready_at,
                    )
            elif kind == "warning":
                warning = _warning(event)
                control.publish(warning=warning)
                if options.managed and options.mic_device and warning["code"] == "mic_fallback":
                    control.request_stop()
            elif kind in ("error", "stopped"):
                if control.capture:
                    control.capture.stop()
                control.publish("stopping")
                if options.managed and kind == "error":
                    control.request_stop()
            if session.mismatch is not None and not control.stop_requested.is_set():
                # The database is not this session's any more (already said): stop recording.
                control.request_stop()
        control.publish("stopping")
        if options.managed and not session.stopped and process.poll() is None:
            control.request_stop()
        returncode = process.wait()
        if returncode != 0:
            session.helper_error = True
            _warn(f"the recorder exited with status {returncode}")
        elif not session.stopped:
            session.helper_error = True
            _warn("the recorder ended without reporting that it stopped")
    finally:
        if control.capture:
            control.capture.stop()
        control.shutdown()
        if options.managed:
            control.recording_over.set()
        control.emit("capture_ended", session_id=session.session_id)


def _pump(
    process: subprocess.Popen[str],
    lines: "queue.Queue[str | None]",
    capture: context.Capture | None,
) -> None:
    assert process.stdout is not None
    try:
        for line in process.stdout:
            lines.put(line)
    finally:
        if capture:
            capture.stop()
        lines.put(None)


def _wait_for_transcription(config: Config, transcriber: _Transcriber) -> bool:
    """Wait for the transcription thread and report; return whether it had a problem."""
    announced = False
    # Announce only once the thread holds the lock and still runs: not when it stopped on an
    # error during the recording, or leaves the rest to another worker.
    while not transcriber.decided.wait(0.2):
        pass
    try:
        if (
            transcriber.transcribing
            and transcriber.thread.is_alive()
            and not transcriber.abort.is_set()
            and has_pending_work(config)
        ):
            _info(
                f"Transcribing the remaining audio ({plural(pending_chunks(config), 'chunk')}). "
                "Press Ctrl+C to stop waiting."
            )
            announced = True
    except (OSError, sqlite3.Error):
        pass
    while transcriber.thread.is_alive():
        transcriber.thread.join(0.2)
    if transcriber.deferred:
        _info("Another Mika worker is running; it will transcribe the rest of this recording.")
        return False
    if transcriber.left_behind:
        try:
            left: int | str = pending_chunks(config)
        except (OSError, sqlite3.Error):
            left = "some"
        if left == 0:
            return False  # nothing was left behind after all
        _warn(
            "the Mika worker holding the transcription lock did not release it in time (it is "
            f"stopping, or its state cannot be read). {waiting_chunks(left)} in the queue; "
            "run 'mika worker' to transcribe the rest."
        )
        return True
    summary = transcriber.summary
    problem = transcriber.error is not None
    if summary is not None and summary.failed:
        problem = True
        _warn(
            f"{plural(summary.failed, 'chunk')} failed to transcribe; run "
            "'mika worker --retry-failed' to try them again."
        )
    if transcriber.replaced:
        return True  # the queue there belongs to another store: nothing to point at
    if transcriber.abort.is_set() or problem:
        try:
            left = pending_chunks(config)
        except (OSError, sqlite3.Error):
            left = None
        if left:
            _info(f"{waiting_chunks(left)}; run 'mika worker' to transcribe the rest.")
    elif announced:
        _info("Transcription finished.")
    return problem
