"""Register finalized recordings with the local transcription queue."""

import argparse
import errno
import json
import math
import sqlite3
import sys
from collections.abc import Collection
from typing import Literal

from mika import db
from mika.audio import SAMPLE_RATE, inspect_wave, open_recording, recording_path
from mika.config import Config, load_config

_CHUNK_FRAMES = 30 * SAMPLE_RATE
# Opening failures that say the path itself is not acceptable (a symbolic link, a missing
# file, a directory component that is not a directory). Any other OSError (permissions,
# too many open files, an I/O error) may pass, so the file is retried later.
_PATH_ERRORS = frozenset(
    code
    for code in (
        errno.ELOOP,
        errno.ENOTDIR,
        errno.ENOENT,
        errno.EISDIR,
        getattr(errno, "EFTYPE", None),
    )
    if code is not None
)


class RecordingReadError(OSError):
    """A WAV file could not be read right now (permissions, file limits, I/O); retry later."""


class SessionMismatchError(ValueError):
    """The database no longer holds the session the caller started (say, it was replaced)."""


class UnregisteredRecordingsError(ValueError):
    """Files the caller registered are not in the database (say, an older copy was restored)."""


# What a caller knows about the session it started: the store ID and the session's start
# time. Checked inside each write transaction, so a database replaced meanwhile (a restore,
# another store at the same path) never receives that session's files or end.
Expected = tuple[str | None, float]


def _check_expected(conn: sqlite3.Connection, session_id: int, expect: Expected | None) -> None:
    if expect is None:
        return
    store, started_at = expect
    found = db.store_id(conn)
    if found != store:
        raise SessionMismatchError(
            f"the database is not the one session {session_id} was started in "
            f"(store {found!r}, expected {store!r}); it was replaced or restored"
        )
    row = conn.execute("SELECT started_at FROM sessions WHERE id=?", (session_id,)).fetchone()
    if row is None or row["started_at"] != started_at:
        raise SessionMismatchError(
            f"session {session_id} in the database is not the session that was started "
            "(it is missing or has another start time); the database was replaced or restored"
        )


def _timestamp(seconds: float) -> float:
    if not math.isfinite(seconds):
        raise ValueError("timestamp must be finite")
    return seconds


def _require_db(config: Config, session_id: int) -> None:
    if not -(2**63) <= session_id < 2**63 or not config.db_path.is_file():
        raise ValueError(f"unknown session ID {session_id}")


def start(config: Config, started_at: float) -> int:
    _timestamp(started_at)
    with db.open_db(config.db_path) as conn, conn:
        return db.create_session(conn, started_at)


def add(
    config: Config,
    session_id: int,
    track: Literal["mic", "system"],
    started_at: float,
    raw_path: str,
    *,
    expect: Expected | None = None,
    busy_timeout: float | None = None,
) -> int:
    """Register a finalized WAV file; with expect, only into the session the caller started.

    busy_timeout (seconds) overrides how long a locked database is awaited.
    """
    _timestamp(started_at)
    _require_db(config, session_id)
    path = recording_path(session_id, raw_path)
    try:
        with open_recording(config.audio_dir, path) as source:
            frames = inspect_wave(source).frames
    except OSError as exc:
        if exc.errno in _PATH_ERRORS:
            raise ValueError(f"cannot open WAV as a regular file without symlinks: {exc}") from exc
        raise RecordingReadError(
            exc.errno, f"cannot read the WAV file now ({exc.strerror or exc}); try again later"
        ) from exc
    duration = frames / SAMPLE_RATE

    with db.open_db(config.db_path, busy_timeout=busy_timeout) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _check_expected(conn, session_id, expect)
        existing = conn.execute(
            """SELECT id, session_id, started_at, duration_seconds, track
            FROM recordings WHERE path=?""",
            (path.as_posix(),),
        ).fetchone()
        if existing is not None:
            if tuple(existing)[1:] != (session_id, started_at, duration, track):
                raise ValueError(f"recording metadata conflict for {path}")
            return existing["id"]

        session = conn.execute("SELECT ended_at FROM sessions WHERE id=?", (session_id,)).fetchone()
        if session is None:
            raise ValueError(f"unknown session ID {session_id}")
        if session["ended_at"] is not None:
            raise ValueError(f"session {session_id} is closed")
        recording_id = db.add_recording(
            conn, session_id, path.as_posix(), started_at, duration, track
        )
        for start_frame in range(0, frames, _CHUNK_FRAMES):
            end_frame = min(start_frame + _CHUNK_FRAMES, frames)
            db.add_chunk(conn, recording_id, start_frame / SAMPLE_RATE, end_frame / SAMPLE_RATE)
        return recording_id


def end(
    config: Config,
    session_id: int,
    ended_at: float,
    *,
    expect: Expected | None = None,
    registered: Collection[str] = (),
    busy_timeout: float | None = None,
) -> int:
    """Close a session; with registered, only if every one of those paths is a recording of it.

    The paths are checked in the same transaction as the end, so a database restored from an
    older copy just before (one that lacks some of the session's files) is not closed.
    """
    _timestamp(ended_at)
    _require_db(config, session_id)
    with db.open_db(config.db_path, busy_timeout=busy_timeout) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _check_expected(conn, session_id, expect)
        if registered:
            found = {
                row[0]
                for row in conn.execute(
                    "SELECT path FROM recordings WHERE session_id=?", (session_id,)
                )
            }
            if missing := sorted(set(registered) - found):
                files = "1 file" if len(missing) == 1 else f"{len(missing)} files"
                raise UnregisteredRecordingsError(
                    f"the database does not list {files} of session {session_id} registered "
                    f"before (first: {missing[0]}); was it restored from an older copy?"
                )
        if not db.end_session(conn, session_id, ended_at):
            session = conn.execute("SELECT id FROM sessions WHERE id=?", (session_id,)).fetchone()
            if session is None:
                raise ValueError(f"unknown session ID {session_id}")
            raise ValueError(f"session {session_id} already ended at a different time")
        # Only finalized audio counts, including when recovery discards a partial WAV.
        conn.execute(
            """DELETE FROM screen_context WHERE session_id=? AND NOT EXISTS (
                SELECT 1 FROM recordings r WHERE r.session_id=screen_context.session_id
                AND r.duration_seconds>0
                AND screen_context.first_seen <= r.started_at+r.duration_seconds
                AND screen_context.last_seen >= r.started_at
            )""",
            (session_id,),
        )
        bounds = conn.execute(
            """SELECT s.id, max(s.first_seen, min(r.started_at)) AS first,
                      min(s.last_seen, max(r.started_at+r.duration_seconds)) AS last
               FROM screen_context s JOIN recordings r ON r.session_id=s.session_id
               WHERE s.session_id=? AND r.duration_seconds>0
                 AND s.first_seen <= r.started_at+r.duration_seconds
                 AND s.last_seen >= r.started_at
               GROUP BY s.id HAVING first != s.first_seen OR last != s.last_seen""",
            (session_id,),
        ).fetchall()
        for row_id, first, last in bounds:
            # Preserve an existing observation at the same start when clipping a gap.
            updated = conn.execute(
                "UPDATE OR IGNORE screen_context SET first_seen=?, last_seen=? WHERE id=?",
                (first, last, row_id),
            )
            if not updated.rowcount:
                conn.execute("DELETE FROM screen_context WHERE id=?", (row_id,))
        return session_id


def discard_empty(config: Config, session_id: int, *, expect: Expected | None = None) -> bool:
    """Delete a closed session that never got a recording (say, the recorder never started).

    Returns whether the session was deleted; a session with recordings is kept.
    """
    _require_db(config, session_id)
    with db.open_db(config.db_path) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
        _check_expected(conn, session_id, expect)
        return db.delete_empty_session(conn, session_id)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m mika.ingest", description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    start_parser = commands.add_parser("start")
    start_parser.add_argument("--started-at", type=float, required=True)
    add_parser = commands.add_parser("add")
    add_parser.add_argument("--session-id", type=int, required=True)
    add_parser.add_argument("--track", choices=("mic", "system"), required=True)
    add_parser.add_argument("--started-at", type=float, required=True)
    add_parser.add_argument("--path", required=True)
    end_parser = commands.add_parser("end")
    end_parser.add_argument("--session-id", type=int, required=True)
    end_parser.add_argument("--ended-at", type=float, required=True)
    for command in (add_parser, end_parser):
        # Optional: refuse to write unless the database is still the one the session was
        # started in (both are given together).
        command.add_argument("--store-id", help="the store ID the session was started in")
        command.add_argument(
            "--session-started-at", type=float, help="the start time the session was given"
        )
    args = parser.parse_args(argv)
    expect: Expected | None = None
    if args.command in ("add", "end"):
        if (args.store_id is None) != (args.session_started_at is None):
            parser.error("--store-id and --session-started-at go together")
        if args.store_id is not None:
            expect = (args.store_id, args.session_started_at)

    try:
        config = load_config()
        if args.command == "start":
            result = {"session_id": start(config, args.started_at)}
        elif args.command == "add":
            recording_id = add(
                config, args.session_id, args.track, args.started_at, args.path, expect=expect
            )
            result = {"recording_id": recording_id}
        else:
            result = {"session_id": end(config, args.session_id, args.ended_at, expect=expect)}
    except (OSError, OverflowError, ValueError, sqlite3.Error) as exc:
        print(f"mika.ingest: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
