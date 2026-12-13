"""Run the local transcription worker over the queue of recorded chunks."""

import enum
import os
import signal
import sqlite3
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from pathlib import Path

from mika import db
from mika.asr_backend import ASR_SYNC_COMMAND
from mika.config import Config
from mika.embeddings import EmbeddingLoader
from mika.transcription import TranscriptionWorker

POLL_SECONDS = 2.0
STOP_SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
# How long a finite run keeps trying to write the final vector snapshot while another Mika
# process holds the database's worker lock.
SNAPSHOT_RETRY_SECONDS = 5.0
# How long a finite run waits for the holder of the service lock to release it, when that
# holder is closing (past its last look at the queue) or its state cannot be read, so it can
# take over what that holder may leave.
TAKEOVER_SECONDS = 10.0
TAKEOVER_POLL_SECONDS = 0.1


class AsrSetupError(Exception):
    """Local transcription is not configured or its optional packages are missing."""


def setup_guidance(config: Config, reason: str) -> str:
    vad = (
        '  [vad]\n  model_path = "/path/to/silero_vad.onnx"   # or: enabled = false\n'
        if config.vad.enabled
        else ""
    )
    return (
        f"transcription is not set up: {reason}.\n"
        "To transcribe locally:\n"
        f"  1. Install the asr extra: {ASR_SYNC_COMMAND}\n"
        "     (add --extra search if you also use the local search models)\n"
        "  2. Download Qwen3-ASR-1.7B-8bit (MLX) and the Silero VAD ONNX file yourself; "
        "Mika never downloads models during transcription. For guided setup run 'mika init'.\n"
        f"  3. Set the local paths in {config.config_path}:\n"
        '  [asr]\n  model_path = "/path/to/Qwen3-ASR-1.7B-8bit"\n'
        f"{vad}"
        "Then run 'mika doctor' to check the setup."
    )


def build_worker(
    config: Config,
    *,
    load_embedder: EmbeddingLoader | None = None,
    embedding_model: str | None = None,
) -> TranscriptionWorker:
    """Check the local models and packages, then return a worker that loads them lazily."""
    from mika.asr_backend import (
        ASR_MODULES,
        VAD_MODULES,
        asr_loader,
        check_asr_model_dir,
        check_vad_model,
        missing_modules,
        vad_loader,
    )

    modules = ASR_MODULES + (VAD_MODULES if config.vad.enabled else ())
    if missing := missing_modules(modules):
        reason = f"the asr extra is missing ({', '.join(missing)})"
        raise AsrSetupError(setup_guidance(config, reason))
    if not config.asr.model_path:
        raise AsrSetupError(setup_guidance(config, "asr.model_path is not set"))
    try:
        check_asr_model_dir(config.asr.model_path)
    except ValueError as exc:
        raise AsrSetupError(
            setup_guidance(config, f"asr.model_path: {exc}: {config.asr.model_path}")
        ) from None
    vad_path = None
    if config.vad.enabled:
        if not config.vad.model_path:
            raise AsrSetupError(
                setup_guidance(config, "VAD is enabled but vad.model_path is not set")
            )
        try:
            vad_path = check_vad_model(config.vad.model_path)
        except ValueError as exc:
            raise AsrSetupError(
                setup_guidance(config, f"vad.model_path: {exc}: {config.vad.model_path}")
            ) from None
    return TranscriptionWorker(
        config,
        load_asr=asr_loader(config.asr.language),
        load_vad=vad_loader if config.vad.enabled else None,
        vad_model_path=vad_path,
        load_embedder=load_embedder,
        embedding_model=embedding_model,
    )


def plural(count: int, word: str) -> str:
    """'1 chunk', '2 chunks': a count with its noun."""
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def has_pending_work(config: Config) -> bool:
    """Whether chunks wait for a worker (the same rows the worker would claim)."""
    with db.open_db(config.db_path, read_only=True) as conn:
        return db.has_queued_chunks(conn)


def pending_chunks(config: Config) -> int:
    """Chunks a worker would still process. Opens the store as a writer, so it migrates first."""
    with db.open_db(config.db_path, create=False) as conn:
        return db.queued_chunk_count(conn)


def requeue_failed(config: Config) -> int:
    """Put every failed chunk of a recording whose audio is kept back into the queue."""
    with db.open_db(config.db_path, create=False) as conn, conn:
        return conn.execute(
            """UPDATE chunks SET state='pending' WHERE state='failed' AND recording_id IN (
                SELECT id FROM recordings WHERE deleted_at IS NULL)"""
        ).rowcount


class ServiceHold:
    """Whether this process holds the service lock, so a stop request can say so at once.

    A worker asked to stop finishes at most the chunk in progress and does not look at the
    queue again. close_now() marks the lock closing (db.SERVICE_CLOSING) right away while the
    lock is held here, so a finite run (mika record, mika worker --once) waits for this
    worker and takes over instead of leaving its chunks to it. Safe to call from a signal
    handler (the lock is reentrant) and from another thread. Whoever stops the worker sets
    stop first and then calls close_now().

    The lock is taken as closing (db.service_lock(state=SERVICE_CLOSING)), and holding()
    says running only once close_now() can reach it; a stop that came first is marked closing
    on the way in. So no stop request is ever hidden behind a running mark.
    """

    def __init__(self, path: Path, stop: threading.Event | None = None) -> None:
        self.path = path
        self.stop = stop
        self._mutex = threading.RLock()
        self._held = False

    @contextmanager
    def holding(self) -> Iterator[None]:
        """Mark the body as running while the caller holds the service lock."""
        with self._mutex:
            self._held = True
            db.set_service_state(self.path, db.SERVICE_RUNNING)
            # A stop set before this point is marked here; one set after finds _held set.
            if self.stop is not None and self.stop.is_set():
                db.set_service_state(self.path, db.SERVICE_CLOSING)
        try:
            yield
        finally:
            with self._mutex:
                self._held = False

    def close_now(self) -> None:
        with self._mutex:
            if self._held:
                db.set_service_state(self.path, db.SERVICE_CLOSING)


@dataclass
class QueueSummary:
    done: int = 0
    failed: int = 0
    error: str | None = None


def _describe(exc: BaseException) -> str:
    message = str(exc) or type(exc).__name__
    cause = exc.__cause__
    if cause is not None and str(cause) and str(cause) not in message:
        message += f" ({cause})"
    return message


def process_queue(
    worker: TranscriptionWorker,
    config: Config,
    *,
    stop: threading.Event,
    until_empty: Callable[[], bool],
    poll_seconds: float = POLL_SECONDS,
    report: Callable[[str], None] | None = None,
    guard: Callable[[], str | None] | None = None,
) -> QueueSummary:
    """Transcribe chunks until stop is set, or the queue is empty while until_empty() is true.

    guard runs before each chunk; a message from it stops the loop and is returned as the
    error (mika record uses it to stop once the database is not the one it started with).

    Failed chunks keep the worker's state transitions (failed, retried explicitly). A model or
    setup error stops the loop and is returned; the claimed chunk goes back to pending. Only a
    busy or locked database is retried; any other SQLite error (a missing table, a full disk)
    is returned too. When the queue runs empty with until_empty(), the vector snapshot is
    brought up to date, and the queue is checked once more before returning: chunks queued
    meanwhile (by a recording that left them to this worker) are processed too.

    The caller holds the service lock. Before its last look at the queue, and on every other
    way out, this marks the lock as closing (db.SERVICE_CLOSING), so a finite run that finds
    the lock taken waits for it and takes over instead of leaving its chunks behind. Whoever
    sets stop marks the lock closing too (ServiceHold.close_now); the lock is only marked
    running again while stop is unset.
    """
    if report is None:

        def report(message: str) -> None:
            _say(f"mika: {message}", error=True)

    summary = QueueSummary()
    busy_reported = False

    def mark_running() -> None:
        db.set_service_state(config.db_path, db.SERVICE_RUNNING)
        # A stop requested meanwhile (its closing mark may have come first) wins.
        if stop.is_set():
            db.set_service_state(config.db_path, db.SERVICE_CLOSING)

    try:
        while not stop.is_set():
            try:
                if guard is not None and (problem := guard()) is not None:
                    summary.error = problem
                    return summary
                result = worker.run_once()
                drained = result is None and until_empty() and not has_pending_work(config)
                if drained:
                    _publish_snapshot(worker, report, stop)
                    db.set_service_state(config.db_path, db.SERVICE_CLOSING)
                    if has_pending_work(config):
                        mark_running()
                        drained = False
                        continue
            except sqlite3.Error as exc:
                if not db.is_transient_error(exc):
                    summary.error = f"database error: {_describe(exc)}"
                    return summary
                if not busy_reported:
                    report(f"database busy ({exc}); retrying")
                    busy_reported = True
                mark_running()
                stop.wait(poll_seconds)
                continue
            except Exception as exc:
                summary.error = _describe(exc)
                return summary
            busy_reported = False
            if result is not None:
                if result.error is None:
                    summary.done += 1
                else:
                    summary.failed += 1
                    report(f"chunk {result.chunk_id} failed: {result.error}")
                continue
            if drained:
                break
            stop.wait(poll_seconds)
        return summary
    finally:
        db.set_service_state(config.db_path, db.SERVICE_CLOSING)


def _publish_snapshot(
    worker: TranscriptionWorker, report: Callable[[str], None], stop: threading.Event
) -> None:
    """Write the vector snapshot that the per-chunk rate limit held back (never fatal).

    Another Mika process may hold the worker lock for a moment; retry for a few seconds, then
    say that the snapshot was left as it was.
    """
    deadline = time.monotonic() + SNAPSHOT_RETRY_SECONDS
    while True:
        try:
            if worker.publish_snapshot():
                return
        except Exception as exc:
            report(f"could not update the vector snapshot ({_describe(exc)}); search still works")
            return
        if time.monotonic() >= deadline or stop.wait(0.25):
            report(
                "did not update the vector snapshot: another Mika process is using the "
                "database. Search reads the vectors from SQLite until the next update."
            )
            return


def holder_is_running(path: Path) -> bool:
    """Whether the holder of the service lock says it will look at the queue again.

    Only a state read as running counts. Closing (past its last look) and a state that cannot
    be read alike mean the holder may leave queued chunks behind.
    """
    return db.service_state(path) == db.SERVICE_RUNNING


class LockWait(enum.Enum):
    """How hold_service_lock ended; true only when the lock is held."""

    ACQUIRED = "acquired"
    STOPPED = "stopped"  # a stop was requested first
    DELEGATED = "delegated"  # the holder said it is running (it looks at the queue again)
    EXPIRED = "expired"  # the holder was closing or unreadable and kept the lock too long

    def __bool__(self) -> bool:
        return self is LockWait.ACQUIRED


@contextmanager
def hold_service_lock(
    path: Path,
    *,
    wait: bool,
    stop: threading.Event,
    on_wait: Callable[[], None] = lambda: None,
    poll_seconds: float = POLL_SECONDS,
    hold: ServiceHold | None = None,
) -> Iterator[LockWait]:
    """Yield LockWait.ACQUIRED while holding the long-running worker lock, else why not.

    With wait, retry until the other worker stops or stop is set. Without it, give up at once
    when the other worker says it is running (DELEGATED); otherwise (it is closing, or its
    state cannot be read) wait up to TAKEOVER_SECONDS for it to release the lock (EXPIRED
    when it does not). A stop already requested wins over taking the lock (STOPPED). With
    hold, the lock is taken as closing and hold says running once a stop can reach it.
    """
    notified = False
    takeover_deadline: float | None = None
    state = db.SERVICE_RUNNING if hold is None else db.SERVICE_CLOSING
    while True:
        if stop.is_set():
            yield LockWait.STOPPED
            return
        with db.service_lock(path, state=state) as acquired:
            if acquired:
                with hold.holding() if hold is not None else nullcontext():
                    yield LockWait.ACQUIRED
                return
        if not wait:
            if takeover_deadline is None:
                takeover_deadline = time.monotonic() + TAKEOVER_SECONDS
            if holder_is_running(path):
                yield LockWait.DELEGATED
                return
            if time.monotonic() >= takeover_deadline:
                yield LockWait.EXPIRED
                return
            if stop.wait(TAKEOVER_POLL_SECONDS):
                yield LockWait.STOPPED
                return
            continue
        if not notified:
            on_wait()
            notified = True
        if stop.wait(poll_seconds):
            yield LockWait.STOPPED
            return


@contextmanager
def handle_signals(on_signal: Callable[[int, int], None]) -> Iterator[None]:
    """Route SIGINT, SIGTERM and SIGHUP to on_signal(signum, count) while active.

    A first SIGHUP (the terminal closing) is handled like SIGTERM. Only SIGINT and SIGTERM
    move on to the next stage: shells such as zsh send SIGHUP twice when a terminal closes,
    so a SIGHUP after the first signal is ignored. A SIGHUP that was ignored when Mika
    started (nohup, some CI and background launchers) stays ignored. Main thread only.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    count = 0

    def handler(signum, _frame):
        nonlocal count
        if signum == signal.SIGHUP and count:
            return
        count += 1
        on_signal(signum, count)

    previous = {}
    try:
        for sig in STOP_SIGNALS:
            if sig == signal.SIGHUP and signal.getsignal(sig) == signal.SIG_IGN:
                continue
            previous[sig] = signal.signal(sig, handler)
        yield
    finally:
        for sig, old in previous.items():
            signal.signal(sig, old)


@contextmanager
def notice_signals(callback: Callable[[], None]) -> Iterator[None]:
    """Call callback on a helper thread as soon as a handled stop signal arrives.

    Python runs signal handlers on the main thread between bytecodes only, so a model call
    running there delays them until it returns. The C-level handler still writes the signal
    number to the wakeup file descriptor at once; a helper thread reads it and calls callback
    (it must be thread-safe and idempotent). Main thread only; use inside handle_signals.
    """
    if threading.current_thread() is not threading.main_thread():
        yield
        return
    read_fd, write_fd = os.pipe()
    os.set_blocking(write_fd, False)
    try:
        previous = signal.set_wakeup_fd(write_fd, warn_on_full_buffer=False)
    except ValueError:
        os.close(read_fd)
        os.close(write_fd)
        yield
        return
    stop_numbers = {int(sig) for sig in STOP_SIGNALS}

    def watch() -> None:
        while True:
            try:
                data = os.read(read_fd, 64)
            except OSError:
                return
            if not data:
                return
            if stop_numbers.intersection(data):
                callback()

    watcher = threading.Thread(target=watch, name="mika-signal-watch", daemon=True)
    watcher.start()
    try:
        yield
    finally:
        signal.set_wakeup_fd(previous)
        os.close(write_fd)
        watcher.join(5)
        os.close(read_fd)


def waiting_chunks(count: int | str) -> str:
    """'1 chunk is still waiting', '3 chunks are still waiting' ('some chunks' when unknown)."""
    if count == 1:
        return "1 chunk is still waiting"
    return f"{count} chunks are still waiting"


def _left_in_queue(config: Config) -> int | str:
    """Chunks still queued, or 'some' when the queue cannot be read."""
    try:
        return pending_chunks(config)
    except (OSError, sqlite3.Error):
        return "some"


def _say(message: str, *, error: bool = False) -> None:
    """Print, ignoring a closed terminal (after SIGHUP writes can fail with EIO)."""
    try:
        print(message, file=sys.stderr if error else sys.stdout, flush=True)
    except (OSError, ValueError):
        pass


def run(
    config: Config,
    worker: TranscriptionWorker,
    *,
    once: bool,
    retry_failed: bool = False,
    poll_seconds: float = POLL_SECONDS,
) -> int:
    """mika worker: transcribe until stopped, or with once, until the queue is empty.

    With retry_failed, failed chunks go back to the queue first. The first signal stops the
    worker after the chunk in progress and marks the service lock closing at once, so a
    recording that finishes meanwhile does not leave its chunks to this worker. A second
    signal interrupts the worker; it runs on this thread, so a running model call finishes
    before the interrupt takes effect and the locks are released after it.
    """
    stop = threading.Event()
    hold = ServiceHold(config.db_path, stop)

    def stopping() -> None:
        stop.set()
        hold.close_now()

    def on_signal(_signum: int, count: int) -> None:
        if count == 1:
            _say("Stopping after the current chunk...", error=True)
            stopping()
        else:
            raise KeyboardInterrupt

    def waiting() -> None:
        _say(
            "Another Mika worker is already running; waiting for it to stop. Press Ctrl+C to quit."
        )

    if retry_failed:
        # Safe while another worker runs: that worker then picks the chunks up again.
        _say(f"Requeued {plural(requeue_failed(config), 'failed chunk')}.")
    with handle_signals(on_signal), notice_signals(stopping):
        with hold_service_lock(
            config.db_path,
            wait=not once,
            stop=stop,
            on_wait=waiting,
            poll_seconds=poll_seconds,
            hold=hold,
        ) as outcome:
            if outcome is LockWait.EXPIRED:
                left = _left_in_queue(config)
                if left == 0:
                    _say("Another Mika worker holds the transcription lock; no chunks are waiting.")
                    return 0
                _say(
                    "mika: another Mika worker holds the transcription lock and did not "
                    "release it in time (it is stopping, or its state cannot be read); "
                    f"{waiting_chunks(left)} in the queue. "
                    "Run 'mika worker' again to transcribe the rest.",
                    error=True,
                )
                return 1
            if outcome is LockWait.DELEGATED:
                _say("Another Mika worker is already running and will process the queue.")
                return 0
            if outcome is not LockWait.ACQUIRED:
                return 0
            if once:
                _say(f"Transcribing {plural(pending_chunks(config), 'pending chunk')}.")
            else:
                _say("Mika worker is running. Press Ctrl+C to stop.")
            summary = process_queue(
                worker,
                config,
                stop=stop,
                until_empty=lambda: once,
                poll_seconds=poll_seconds,
                report=lambda message: _say(f"mika: {message}", error=True),
            )
    _say(f"Transcribed {plural(summary.done, 'chunk')}; {summary.failed} failed.")
    if stop.is_set() and summary.error is None:
        try:
            left = pending_chunks(config)
        except (OSError, sqlite3.Error):
            left = 0
        if left:
            _say(f"{waiting_chunks(left)}; run 'mika worker' to transcribe the rest.")
    if summary.failed:
        _say(
            f"mika: {plural(summary.failed, 'chunk')} failed; run 'mika worker --retry-failed' "
            "to try them again.",
            error=True,
        )
    if summary.error is not None:
        _say(f"mika: transcription stopped: {summary.error}", error=True)
        return 1
    return 1 if once and summary.failed else 0
