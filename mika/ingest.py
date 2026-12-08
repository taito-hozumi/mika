"""Register finalized recordings with the local transcription queue."""

import argparse
import json
import math
import sqlite3
import sys
from typing import Literal

from mika import db
from mika.audio import SAMPLE_RATE, inspect_wave, open_recording, recording_path
from mika.config import Config, load_config

_CHUNK_FRAMES = 30 * SAMPLE_RATE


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
) -> int:
    _timestamp(started_at)
    _require_db(config, session_id)
    path = recording_path(session_id, raw_path)
    try:
        with open_recording(config.audio_dir, path) as source:
            frames = inspect_wave(source).frames
    except OSError as exc:
        raise ValueError(f"cannot open WAV as a regular file without symlinks: {exc}") from exc
    duration = frames / SAMPLE_RATE

    with db.open_db(config.db_path) as conn, conn:
        conn.execute("BEGIN IMMEDIATE")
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


def end(config: Config, session_id: int, ended_at: float) -> int:
    _timestamp(ended_at)
    _require_db(config, session_id)
    with db.open_db(config.db_path) as conn, conn:
        if not db.end_session(conn, session_id, ended_at):
            session = conn.execute("SELECT id FROM sessions WHERE id=?", (session_id,)).fetchone()
            if session is None:
                raise ValueError(f"unknown session ID {session_id}")
            raise ValueError(f"session {session_id} already ended at a different time")
        return session_id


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
    args = parser.parse_args(argv)

    try:
        config = load_config()
        if args.command == "start":
            result = {"session_id": start(config, args.started_at)}
        elif args.command == "add":
            recording_id = add(config, args.session_id, args.track, args.started_at, args.path)
            result = {"recording_id": recording_id}
        else:
            result = {"session_id": end(config, args.session_id, args.ended_at)}
    except (OSError, OverflowError, ValueError, sqlite3.Error) as exc:
        print(f"mika.ingest: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
