"""Local app observations bound to one recording session and store."""

import atexit
import json
import math
import os
import queue
import re
import secrets
import select
import sqlite3
import subprocess
import threading
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from mika import db
from mika.config import Config, Context, load_config

try:
    import regex  # Extended grapheme clusters and bounded matching of user-supplied patterns.
except ImportError:
    regex = None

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
    "com.apple.dock",
    "com.apple.controlcenter",
    "com.apple.systemuiserver",
    "com.apple.notificationcenterui",
    "com.apple.windowmanager",
    "io.github.taito-hozumi.mika.menu",
)
# Keep in sync with TitlePolicy in MikaContextCore.
_BROWSERS = (
    "com.apple.safari",
    "com.apple.safaritechnologypreview",
    "com.apple.safariviewservice",
    "com.apple.webkit",
    "com.google.chrome",
    "com.google.chromefortesting",
    "org.chromium.chromium",
    "company.thebrowser.dia",
    "company.thebrowser.browser",
    "company.thebrowser.arc",
    "org.mozilla.firefox",
    "org.mozilla.firefoxdeveloperedition",
    "org.mozilla.nightly",
    "org.mozilla.plugincontainer",
    "org.mozilla.firefoxbeta",
    "com.microsoft.edgemac",
    "com.microsoft.edge",
    "com.brave.browser",
    "com.operasoftware.opera",
    "com.operasoftware.operagx",
    "com.operasoftware.operanext",
    "com.operasoftware.operadeveloper",
    "com.vivaldi.vivaldi",
    "com.kagi.kagimacos",
    "com.kagi.orion",
    "com.duckduckgo.macos.browser",
    "org.torproject.torbrowser",
    "app.zen-browser.zen",
)
_FORBIDDEN = re.compile(
    r"incognito|private\s*(?:browsing|window|mode|tab)|inprivate|シークレット|プライベート"
    r"|://|[^\s@]@[^\s@.]+\.[^\s@]|sk-|gh[pousr]_|github_pat_|xox[bpars]-|AIza|AKIA"
    r"|Bearer\s|-----BEGIN [^-\r\n]*PRIVATE KEY-----"
    r"|(?:password|passwd|token|secret|api[_-]?key)\s*[:=]",
    re.IGNORECASE,
)


def _excluded(key: str, excluded) -> bool:
    return key in excluded or any(
        key == root or key.startswith((root + ".", root + "-")) for root in _PRIVATE
    )


def _excluded_app(app, settings: Context, excluded=()) -> bool:
    key = app["id"].lower()
    if _excluded(key, settings.exclude_bundle_ids) or key in excluded:
        return True
    name = app["name"].lower()
    return name in (
        "securityagent",
        "coreauthui",
        "authorizationhost",
        "loginwindow",
        "screensaverengine",
        "screensaver",
        "mika",
    ) or any(
        name == x or name.startswith(x + " ")
        for x in ("1password", "bitwarden", "keychain access", "passwords")
    )


def title_apps(settings: Context) -> set[str]:
    if not settings.titles_enabled:
        return set()
    return {
        key
        for key in map(str.lower, settings.title_allow_bundle_ids)
        if not _excluded(key, settings.exclude_bundle_ids)
        and not any(key == root or key.startswith((root + ".", root + "-")) for root in _BROWSERS)
    }


def _valid_title(app, settings: Context) -> bool:
    title = app["title"]
    if (
        regex is None
        or app["id"].lower() not in title_apps(settings)
        or not isinstance(title, str)
        or not title
        or any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zp", "Zl") for c in title)
        or len(title.encode()) > 512
        or title != " ".join(title.split())
        or len(regex.findall(r"\X", title)) > 120
    ):
        return False
    normalized = " ".join(unicodedata.normalize("NFKC", title).split())
    try:
        for text in (title, normalized):
            if _FORBIDDEN.search(text) or any(
                regex.search(pattern, text, timeout=0.01)
                for pattern in settings.exclude_title_patterns
            ):
                return False
    except (regex.error, TimeoutError, OverflowError, RecursionError):
        return False
    return True


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate field")
    return result


def _app(app, excluded, settings):
    if not isinstance(app, dict) or app.keys() not in ({"id", "name"}, {"id", "name", "title"}):
        raise ValueError("invalid app")
    bundle, name = app["id"], app["name"]
    if not isinstance(bundle, str) or not _BUNDLE.fullmatch(bundle):
        raise ValueError("invalid bundle ID")
    key = bundle.lower()
    if (
        not isinstance(name, str)
        or not name.strip()
        or any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Zp", "Zl") for c in name)
        or len(name.encode()) > 128
    ):
        raise ValueError("invalid app name")
    if _excluded_app(app, settings, excluded):
        raise ValueError("excluded app")
    if "title" in app and not _valid_title(app, settings):
        raise ValueError("invalid title")
    return key


@dataclass(frozen=True)
class Sample:
    seq: int
    at: float
    payload: str


def decode_line(
    line: bytes,
    run: str,
    started_at: float,
    now: float,
    excluded=(),
    *,
    settings: Context = Context(),
) -> Sample:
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
    _app(obj["front"], excluded, settings)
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
        if len({_app(app, excluded, settings) for app in apps}) != len(apps):
            raise ValueError("duplicate app")
        if sum("title" in app for app in apps) > 2:
            raise ValueError("too many titles")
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
    database: tuple[Path, os.stat_result] | None = None

    def check_file(self):
        if self.database:
            path, original = self.database
            if not os.path.samestat(original, path.stat()):
                raise StaleSession

    def check(self, conn):
        self.check_file()
        matches = conn.execute(
            """SELECT 1 FROM sessions s, index_state i, context_state c
               WHERE s.id=? AND s.started_at=? AND s.ended_at IS NULL
                 AND i.id=1 AND i.store_id=? AND c.id=1 AND c.epoch=?""",
            (self.session_id, self.started_at, self.store_id, self.epoch),
        ).fetchmany(2)
        if not self.store_id or len(matches) != 1:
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
            self.session.check_file()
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
    conn,
    *,
    session_id=None,
    recording_id=None,
    seconds=None,
    radius=None,
    retention_days=0,
    settings: Context = Context(),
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
    items = []
    for first, last, payload in rows:
        item = json.loads(payload, object_pairs_hook=_unique)
        if _excluded_app(item["front"], settings):
            continue
        apps = [item["front"]]
        for screen in item["screens"]:
            screen["apps"] = [app for app in screen["apps"] if not _excluded_app(app, settings)]
            apps.extend(screen["apps"])
        for app in apps:
            if "title" in app and not _valid_title(app, settings):
                del app["title"]
        items.append(dict(session_id=session_id, first_seen=first, last_seen=last, **item))
    return items


def read_screen_context(
    db_path: Path,
    store_id: str,
    config: Config,
    recording_id: int,
    seconds: float,
    radius: float = 30,
    include_titles: bool = False,
) -> dict:
    """Read a bounded MCP-safe view. Reload the original TOML even for a cached Config."""
    requested = config.context
    if not (requested.enabled and requested.mcp_enabled):
        raise ValueError("screen context is disabled for MCP")
    with db.open_db(db_path, read_only=True) as conn:
        conn.execute("BEGIN")
        if not isinstance(store_id, str) or not store_id or db.store_id(conn) != store_id:
            raise StaleSession("screen context store changed")
        current = load_config({"MIKA_CONFIG": str(config.config_path)}).context
        # Neither a cached caller nor a later TOML edit may broaden the other's permissions.
        if requested != current:
            days = (requested.retention_days, current.retention_days)
            current = replace(
                current,
                retention_days=min(filter(None, days), default=0),
                exclude_bundle_ids=current.exclude_bundle_ids + requested.exclude_bundle_ids,
                mcp_titles=current.mcp_titles and requested.mcp_titles,
                title_allow_bundle_ids=tuple(title_apps(current) & title_apps(requested)),
                exclude_title_patterns=current.exclude_title_patterns
                + requested.exclude_title_patterns,
            )
        return mcp_screen_context(
            conn,
            replace(config, context=current),
            recording_id=recording_id,
            seconds=seconds,
            radius=radius,
            include_titles=include_titles,
        )


def mcp_screen_context(
    conn, config: Config, *, recording_id: int, seconds: float, radius=30, include_titles=False
) -> dict:
    settings = config.context
    if not (settings.enabled and settings.mcp_enabled):
        raise ValueError("screen context is disabled for MCP")
    if type(recording_id) is not int or not 0 < recording_id < 2**63:
        raise ValueError("recording_id must be a positive integer in SQLite range")
    if type(include_titles) is not bool:
        raise ValueError("include_titles must be a boolean")
    if type(radius) not in (int, float) or not 0 <= radius <= 60:
        raise ValueError("radius must be in 0..60")
    recording = conn.execute(
        """SELECT r.session_id, r.started_at, r.duration_seconds, s.ended_at
           FROM recordings r JOIN sessions s ON s.id=r.session_id WHERE r.id=?""",
        (recording_id,),
    ).fetchone()
    if recording is None:
        raise ValueError("unknown recording")
    session_id, start, duration, ended = recording
    if (
        type(seconds) not in (int, float)
        or not 0 <= seconds <= duration
        or not math.isfinite(seconds)
    ):
        raise ValueError("seconds must be finite and within the recording")
    result = dict(
        recording_id=recording_id,
        seconds=seconds,
        radius=radius,
        apps={},
        items=[],
        truncated=False,
    )
    if ended is None:
        return result

    t = start + seconds
    days = settings.retention_days
    cutoff = time.time() - days * 86400 if days else -math.inf
    # The fourth visible row detects overflow. Stored intervals span at most 300 seconds.
    rows = conn.execute(
        """SELECT first_seen, last_seen, payload FROM screen_context
           WHERE session_id=? AND first_seen>? AND first_seen BETWEEN ? AND ? AND last_seen>=?
           ORDER BY max(first_seen-?, ?-last_seen, 0), first_seen""",
        (session_id, cutoff, t - radius - 300, t + radius, t - radius, t, t),
    )
    keys = {}

    def app_key(app):
        identity = (app["name"], app["id"])
        if identity not in keys:
            # At most 3 intervals x (1 front + 4 screens x 2 apps) = 27 keys.
            key = chr(ord("a") + len(keys)) if len(keys) < 26 else f"a{len(keys) - 26}"
            keys[identity] = key
            result["apps"][key] = list(identity)
        return keys[identity]

    titled = []
    for first, last, payload in rows:
        data = json.loads(payload, object_pairs_hook=_unique)
        if _excluded_app(data["front"], settings):
            continue
        if len(result["items"]) == 3:
            result["truncated"] = True
            break
        front = app_key(data["front"])
        screens = []
        result["items"].append(
            dict(dt=[first - t, last - t], layout=data["layout"], front=front, screens=screens)
        )
        result["truncated"] |= data.get("truncated", False) or len(data["screens"]) > 4
        candidates = []
        for screen in data["screens"][:4]:
            apps = [app for app in screen["apps"] if not _excluded_app(app, settings)]
            if len(apps) > 2:
                result["truncated"] = True
                apps = sorted(apps, key=lambda a: a["id"].lower() != data["front"]["id"].lower())
            entries = []
            screens.append(dict(d=screen["d"], apps=entries))
            for app in apps[:2]:
                entry = dict(app=app_key(app))
                entries.append(entry)
                if (
                    include_titles
                    and settings.mcp_titles
                    and "title" in app
                    and _valid_title(app, settings)
                ):
                    candidates.append((entry, app))

        for entry, app in sorted(candidates, key=lambda pair: pair[0]["app"] != front):
            if len(titled) == 2:
                result["truncated"] = True
                break
            title = app["title"]
            clusters = regex.findall(r"\X", title)
            if len(clusters) > 48:
                result["truncated"] = True
                title = "".join(clusters[:48]).rstrip()
                if not _valid_title(dict(app, title=title), settings):
                    continue
            entry["title"] = title
            titled.append(entry)

    _fit_screen_context(result, titled)
    return result


def _fit_screen_context(result, titled):
    items = result["items"]
    while len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()) > 2048:
        result["truncated"] = True
        if titled:
            del titled.pop()["title"]
            continue
        if len(items) > 1:
            items.pop()
        else:
            # Keep front references even when the front app is last on a display.
            screens = items[0]["screens"]
            for screen in reversed(screens):
                apps = screen["apps"]
                if not apps:
                    screens.remove(screen)
                    break
                if apps[-1]["app"] != items[0]["front"]:
                    apps.pop()
                    break
                if len(apps) > 1:
                    apps.pop(0)
                    break
            else:
                raise ValueError("screen context exceeds size limit")
        used = {item["front"] for item in items}
        used.update(app["app"] for item in items for s in item["screens"] for app in s["apps"])
        result["apps"] = {key: value for key, value in result["apps"].items() if key in used}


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

    def __init__(self, config: Config, warn, *, db_path: Path | None = None):
        self.config = config
        self.db_path = db_path or config.db_path
        self._thread: threading.Thread | None = None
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
        if self.closed.is_set() or self._thread is not None:
            return
        try:
            self._thread = threading.Thread(target=self._run, name="mika-context", daemon=True)
            self._thread.start()
        except RuntimeError:
            self._thread = None
            self.stop()
            self.warn("screen context unavailable (supervisor)")

    def stop(self):
        self.deadline = min(self.deadline, time.monotonic() + 1)
        self.closed.set()

    def close(self):
        """Stop and wait for the helper to exit. The audio recorder uses nonblocking stop()."""
        self.stop()
        if self._thread and self._thread is not threading.current_thread():
            self._thread.join()

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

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
                        self.pending.put_nowait((line, time.monotonic(), gap, time.time()))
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
                    self._check()
                    context = self.config.context
                    settings = dict(
                        run=self.run,
                        exclude_bundle_ids=context.exclude_bundle_ids,
                        titles_enabled=context.titles_enabled and regex is not None,
                        title_allow_bundle_ids=context.title_allow_bundle_ids,
                        exclude_title_patterns=context.exclude_title_patterns,
                    )
                    self._send(process, json.dumps(settings, ensure_ascii=False).encode() + b"\n")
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
                try:
                    process.stdin.close()
                except OSError:
                    pass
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

    def _send(self, process, line):
        # Maximal settings can span multiple nonblocking pipe writes.
        fd = process.stdin.fileno()
        deadline = min(self.deadline, time.monotonic() + 1)
        while line:
            if self.closed.is_set() and line != b"stop\n":
                raise OSError("context stopped")
            if time.monotonic() >= deadline:
                raise OSError("context pipe unavailable")
            try:
                line = line[os.write(fd, line) :]
            except BlockingIOError:
                if self.closed.is_set():
                    raise
                select.select([], [fd], [], 0.05)

    def _connect(self, *, read_only=False):
        # Never create/migrate a replacement database. Reopen to detect file replacement.
        self.session.check_file()
        mode = "ro" if read_only else "rw"
        conn = sqlite3.connect(self.db_path.as_uri() + f"?mode={mode}", uri=True, timeout=0.05)
        conn.execute("PRAGMA query_only=ON" if read_only else "PRAGMA foreign_keys=ON")
        return conn

    def _check(self):
        conn = self._connect(read_only=True)
        try:
            self.session.check(conn)
        finally:
            conn.close()

    def _consume(self, process):
        intervals = Intervals(self.session)
        heartbeat = time.monotonic() + 5
        # An external owner can end or clear the session even while the helper is silent.
        check_at = time.monotonic() + 0.2 if self.session.database else heartbeat
        warned = False
        while not self.closed.is_set():
            if time.monotonic() >= check_at:
                try:
                    self._check()
                except sqlite3.OperationalError as exc:
                    if not db.is_transient_error(exc):
                        raise
                    intervals.gap()
                    check_at = time.monotonic() + 0.2
                else:
                    now = time.monotonic()
                    if now >= heartbeat:
                        self._send(process, b"ping\n")
                        heartbeat = now + 5
                    check_at = min(now + 0.2, heartbeat) if self.session.database else heartbeat
            try:
                line, tick, gap, received_at = self.pending.get(timeout=0.05)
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
                    now=received_at,
                    settings=self.config.context,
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


def attach_session_capture(
    db_path: Path,
    store_id: str,
    session_id: int,
    *,
    expected_started_at: float,
    config: Config,
    expected_clear_generation: int | None = None,
    warn: Callable[[str], None] | None = None,
) -> Capture:
    """Start app-name-only collection on an existing open session. Use with or close().

    Pin the current clear generation at attachment, or supply a previously observed one
    to reject a clear that happened before attachment. Never create or recover a session.
    """
    if not config.context.enabled:
        raise ValueError("screen context is disabled")
    if (
        not isinstance(store_id, str)
        or not store_id
        or type(session_id) is not int
        or not 0 < session_id < 2**63
        or type(expected_started_at) not in (int, float)
        or not math.isfinite(expected_started_at)
        or (
            expected_clear_generation is not None
            and (
                type(expected_clear_generation) is not int
                or not 0 <= expected_clear_generation < 2**63
            )
        )
    ):
        raise ValueError("invalid session identity or clear generation")
    path = db_path.absolute()
    original = path.stat()
    with db.open_db(path, read_only=True) as conn:
        conn.execute("BEGIN")
        row = conn.execute("SELECT epoch FROM context_state WHERE id=1").fetchone()
        if not row or type(row[0]) is not int or row[0] < 0:
            raise StaleSession
        if expected_clear_generation is not None and row[0] != expected_clear_generation:
            raise StaleSession
        session = Session(store_id, session_id, expected_started_at, row[0], (path, original))
        session.check(conn)
    settings = replace(
        config.context, titles_enabled=False, title_allow_bundle_ids=(), exclude_title_patterns=()
    )
    capture = Capture(replace(config, context=settings), warn or (lambda _: None), db_path=path)
    capture.session = session
    capture.start()
    return capture
