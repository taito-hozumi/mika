"""Local app observations. Only the recorder assigns store and session identities."""

import atexit
import json
import math
import os
import queue
import re
import secrets
import sqlite3
import subprocess
import threading
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path

from mika import db
from mika.config import Config

MAX_LINE = 16 * 1024
_BUNDLE = re.compile(r"[A-Za-z0-9_.-]{1,255}")
_PRIVATE = (
    "com.1password.1password",
    "com.agilebits.onepassword7",
    "com.agilebits.onepassword7-helper",
    "com.agilebits.onepassword4-helper",
    "com.1password.1password-launcher",
    "com.agilebits.onepassword-osx",
    "com.agilebits.onepassword4",
    "com.bitwarden.desktop",
    "com.apple.keychainaccess",
    "com.apple.passwords",
    "com.apple.passwordsapp",
    "com.apple.securityagent",
    "com.apple.coreauthui",
    "com.apple.localauthentication",
    "com.apple.authorizationhost",
    "com.apple.loginwindow",
    "com.apple.screensaver.engine",
)


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


def _app(app, excluded):
    if not isinstance(app, dict) or app.keys() != {"id", "name"}:
        raise ValueError("invalid app")
    bundle, name = app["id"], app["name"]
    if not isinstance(bundle, str) or not _BUNDLE.fullmatch(bundle):
        raise ValueError("invalid bundle ID")
    key = bundle.lower()
    if key in excluded or any(key == root or key.startswith(root + ".") for root in _PRIVATE):
        raise ValueError("excluded app")
    if (
        not isinstance(name, str)
        or not name.strip()
        or len(name.encode()) > 128
        or any(unicodedata.category(c) in ("Cc", "Cf", "Zp", "Zl") for c in name)
    ):
        raise ValueError("invalid app name")
    return key


@dataclass(frozen=True)
class Sample:
    seq: int
    at: float
    payload: str


def decode_line(line: bytes, run: str, started_at: float, now: float, excluded=()) -> Sample:
    if len(line) > MAX_LINE or not line.endswith(b"\n") or b"\n" in line[:-1]:
        raise ValueError("invalid framing")
    obj = json.loads(line.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(obj, dict):
        raise ValueError("expected object")
    obj.setdefault("truncated", False)
    if obj.keys() != {"v", "run", "seq", "at", "layout", "front", "screens", "truncated"}:
        raise ValueError("invalid fields")
    for key in ("v", "seq", "layout"):
        if type(obj[key]) is not int or not 1 <= obj[key] < 2**63:
            raise ValueError("invalid counter")
    if obj["v"] != 1 or obj.pop("run") != run:
        raise ValueError("wrong version or run")
    seq, at = obj.pop("seq"), obj.pop("at")
    if (
        type(at) not in (int, float)
        or not started_at <= at <= now + 2
        or at < now - 2
        or not math.isfinite(at)
    ):
        raise ValueError("invalid timestamp")
    _app(obj["front"], excluded)
    screens = obj["screens"]
    if (
        not isinstance(screens, list)
        or not 1 <= len(screens) <= 4
        or type(obj["truncated"]) is not bool
        or (obj["truncated"] and len(screens) != 4)
    ):
        raise ValueError("invalid screen count")
    for index, screen in enumerate(screens, 1):
        if (
            not isinstance(screen, dict)
            or screen.keys() != {"d", "apps"}
            or type(screen["d"]) is not int
            or screen["d"] != index
        ):
            raise ValueError("invalid screen")
        apps = screen["apps"]
        if not isinstance(apps, list) or len(apps) > 3:
            raise ValueError("invalid app count")
        if len({_app(app, excluded) for app in apps}) != len(apps):
            raise ValueError("duplicate app")
    payload = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if len(payload.encode()) > MAX_LINE:
        raise ValueError("oversize payload")
    return Sample(seq, float(at), payload)


class StaleSession(Exception):
    """The session ended, the database changed or history was cleared."""


@dataclass(frozen=True)
class Session:
    store_id: str
    session_id: int
    started_at: float
    epoch: int

    def check(self, conn):
        if (
            not self.store_id
            or not conn.execute(
                """SELECT 1 FROM sessions s, index_state i, context_state c
               WHERE s.id=? AND s.started_at=? AND s.ended_at IS NULL
                 AND i.id=1 AND i.store_id=? AND c.id=1 AND c.epoch=?""",
                (self.session_id, self.started_at, self.store_id, self.epoch),
            ).fetchone()
        ):
            raise StaleSession


class Intervals:
    def __init__(self, session: Session):
        self.session = session
        self.seq = 0
        self.previous: Sample | None = None

    def gap(self):
        self.previous = None

    def add(self, conn, sample: Sample, monotonic: float, stopped=None) -> bool:
        previous = self.previous
        self.gap()  # Also break the interval on any database error.
        if sample.seq <= self.seq or sample.at < self.session.started_at:
            return False
        self.seq = sample.seq
        sid = self.session.session_id
        first = sample.at
        with conn:
            conn.execute("BEGIN IMMEDIATE")
            self.session.check(conn)
            if stopped and stopped.is_set():
                raise StaleSession
            if previous and sample.at == previous.at:
                return False
            if (
                previous
                and sample.seq == previous.seq + 1
                and previous.payload == sample.payload
                and 0 < sample.at - previous.at <= 35
                and sample.at - self.first <= 300
                and abs(sample.at - previous.at - (monotonic - self.tick)) <= 2
            ):
                updated = conn.execute(
                    """UPDATE screen_context SET last_seen=?
                       WHERE session_id=? AND first_seen=? AND last_seen=? AND payload=?""",
                    (sample.at, sid, self.first, previous.at, sample.payload),
                )
                if updated.rowcount:
                    first = self.first
            if first == sample.at:
                inserted = conn.execute(
                    """INSERT INTO screen_context(session_id, first_seen, last_seen, payload)
                       VALUES (?, ?, ?, ?) ON CONFLICT(session_id, first_seen) DO NOTHING""",
                    (sid, first, first, sample.payload),
                )
                if not inserted.rowcount:
                    return False
            if stopped and stopped.is_set():
                raise StaleSession
        self.first, self.previous, self.tick = first, sample, monotonic
        return True


def clear_context(conn, *, all=False, session_id=None) -> int:
    if type(all) is not bool or all == (session_id is not None):
        raise ValueError("select exactly one of --all or --session")
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if (
            not all
            and not conn.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone()
        ):
            raise ValueError("unknown session")
        conn.execute("UPDATE context_state SET epoch=epoch+1 WHERE id=1")
        if all:
            return conn.execute("DELETE FROM screen_context").rowcount
        return conn.execute("DELETE FROM screen_context WHERE session_id=?", (session_id,)).rowcount


def expire_context(conn, retention_days: int, now: float | None = None) -> int:
    if type(retention_days) is not int or not 0 <= retention_days <= 3650:
        raise ValueError("invalid context retention")
    if not retention_days:
        return 0
    cutoff = (time.time() if now is None else now) - retention_days * 86400
    if not math.isfinite(cutoff):
        raise ValueError("invalid retention cutoff")
    if not conn.execute(
        "SELECT 1 FROM screen_context WHERE first_seen<=? LIMIT 1", (cutoff,)
    ).fetchone():
        return 0
    with conn:
        return conn.execute("DELETE FROM screen_context WHERE first_seen<=?", (cutoff,)).rowcount


def read_context(
    conn, *, session_id=None, recording_id=None, seconds=None, radius=None, retention_days=0
):
    if (session_id is None) == (recording_id is None):
        raise ValueError("select a session or recording")
    if seconds is None and radius is not None:
        raise ValueError("--radius requires --seconds")
    low, high = -math.inf, math.inf
    if recording_id is not None:
        row = conn.execute(
            "SELECT session_id, started_at, duration_seconds FROM recordings WHERE id=?",
            (recording_id,),
        ).fetchone()
        if row is None:
            raise ValueError("unknown recording")
        session_id, start, duration = row
        if seconds is None:
            low, high = start, start + duration
        else:
            radius = 30 if radius is None else radius
            if not 0 <= seconds <= duration or not 0 <= radius <= 60:
                raise ValueError("seconds must be in the recording and radius in 0..60")
            low, high = start + seconds - radius, start + seconds + radius
    elif seconds is not None:
        raise ValueError("--seconds requires --recording")
    elif not conn.execute("SELECT 1 FROM sessions WHERE id=?", (session_id,)).fetchone():
        raise ValueError("unknown session")
    cutoff = time.time() - retention_days * 86400 if retention_days else -math.inf
    rows = conn.execute(
        """SELECT first_seen, last_seen, payload FROM screen_context
           WHERE session_id=? AND first_seen>? AND first_seen BETWEEN ? AND ?
             AND last_seen>=? ORDER BY first_seen""",
        (session_id, cutoff, low - 300, high, low),
    )
    return [
        dict(session_id=session_id, first_seen=first, last_seen=last, **json.loads(payload))
        for first, last, payload in rows
    ]


def find_helper(config: Config) -> Path | None:
    if config.context.helper_path:
        path = Path(config.context.helper_path).absolute()
    else:
        package = Path(__file__).resolve().parents[1] / "context"
        if not (package / "Package.swift").is_file():
            return None
        path = package / ".build/release/mika-context"
    return path if path.is_file() and os.access(path, os.X_OK) else None


def _reap(process):
    if process.poll() is None:
        process.kill()
    process.wait()


class Capture:
    """One optional recorder companion. The audio path never reads, writes or joins its pipes."""

    def __init__(self, config: Config, warn):
        self.config = config
        self.warn = warn
        self.run = secrets.token_hex(16)
        self.session: Session | None = None
        self.closed = threading.Event()
        self.deadline = math.inf
        self.pending = queue.Queue(maxsize=8)

    def bind(self, conn, store, session_id, started_at):
        # Called inside the session creation transaction, before ready/clear can race.
        row = conn.execute("SELECT epoch FROM context_state WHERE id=1").fetchone()
        if row and store:
            self.session = Session(store, session_id, started_at, row[0])

    def start(self):
        if self.closed.is_set():
            return
        try:
            threading.Thread(target=self._run, name="mika-context", daemon=True).start()
        except RuntimeError:
            self.warn("screen context unavailable (supervisor)")

    def stop(self):
        self.deadline = min(self.deadline, time.monotonic() + 1)
        self.closed.set()

    def _read(self, stream):
        gap = False
        try:
            with stream:
                while not self.closed.is_set():
                    line = stream.readline(MAX_LINE + 1)
                    if not line:
                        break
                    if len(line) > MAX_LINE:
                        gap = True
                        while line and not line.endswith(b"\n") and not self.closed.is_set():
                            line = stream.readline(MAX_LINE + 1)
                        continue
                    try:
                        self.pending.put_nowait((line, time.monotonic(), gap))
                        gap = False
                    except queue.Full:
                        gap = True
        except OSError:
            pass
        if not self.closed.is_set():
            self.stop()
            self.warn("screen context stopped (helper exited)")

    def _run(self):
        try:
            path = find_helper(self.config)
            if path is None:
                self.warn("screen context missing: swift build -c release --package-path context")
                return
            if self.session is None:
                raise StaleSession
            self._check()
            if self.closed.is_set():
                return
            process = subprocess.Popen(
                [str(path)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )

            # A short CLI command can exit before the daemon finishes its grace period.
            def cleanup():
                _reap(process)

            atexit.register(cleanup)
            try:
                os.set_blocking(process.stdin.fileno(), False)
                threading.Thread(
                    target=self._read,
                    args=(process.stdout,),
                    name="mika-context-reader",
                    daemon=True,
                ).start()
                if not self.closed.is_set():
                    settings = dict(
                        run=self.run, exclude_bundle_ids=self.config.context.exclude_bundle_ids
                    )
                    self._send(process, json.dumps(settings).encode() + b"\n")
                    self._consume(process)
            except (OSError, sqlite3.Error, RuntimeError, StaleSession):
                if not self.closed.is_set():
                    self.warn("screen context stopped (helper or session)")
            finally:
                self.stop()
                try:
                    self._send(process, b"stop\n")
                except OSError:
                    pass
                process.stdin.close()
                try:
                    process.wait(timeout=max(0, self.deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    _reap(process)
                atexit.unregister(cleanup)
        except (OSError, sqlite3.Error, RuntimeError, StaleSession):
            if not self.closed.is_set():
                self.warn("screen context unavailable (helper or session)")
        finally:
            self.stop()

    @staticmethod
    def _send(process, line):
        if os.write(process.stdin.fileno(), line) != len(line):
            raise OSError("context pipe unavailable")

    def _connect(self):
        # Never create/migrate a replacement database. Reopen to detect file replacement.
        conn = sqlite3.connect(self.config.db_path.as_uri() + "?mode=rw", uri=True, timeout=0.05)
        conn.execute("PRAGMA foreign_keys=ON")
        return conn

    def _check(self):
        conn = self._connect()
        try:
            self.session.check(conn)
        finally:
            conn.close()

    def _consume(self, process):
        intervals = Intervals(self.session)
        heartbeat = time.monotonic() + 5
        warned = False
        while not self.closed.is_set():
            if time.monotonic() >= heartbeat:
                self._check()
                self._send(process, b"ping\n")
                heartbeat = time.monotonic() + 5
            try:
                line, tick, gap = self.pending.get(timeout=0.05)
            except queue.Empty:
                continue
            if self.closed.is_set():
                return
            if gap:
                intervals.gap()
            try:
                sample = decode_line(
                    line,
                    self.run,
                    self.session.started_at,
                    time.time(),
                    self.config.context.exclude_bundle_ids,
                )
                conn = self._connect()
                try:
                    intervals.add(conn, sample, tick, self.closed)
                finally:
                    conn.close()
            except (ValueError, RecursionError, sqlite3.OperationalError) as exc:
                if isinstance(exc, sqlite3.Error) and not db.is_transient_error(exc):
                    raise
                intervals.gap()
                if not warned:
                    self.warn("screen context sample dropped (invalid data or database busy)")
                    warned = True
