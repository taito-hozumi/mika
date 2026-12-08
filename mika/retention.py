"""Expire completed source recordings while preserving their metadata.

Both passes judge a session directory the same way (audio.lock_session_dir): they lock its
lock file without waiting and read the marker under that lock, and keep the lock until they
are done with the directory. A directory locked by anyone else (a recording, its helper,
another cleanup) is left for a later pass.
"""

import os
import re
import sqlite3
import stat
from pathlib import Path

from mika import db
from mika.audio import (
    ABSENT,
    FOREIGN,
    OWNED,
    PARTIAL_NAME,
    RECORDING_LOCK,
    has_unknown_marker,
    lock_session_dir,
    open_directory,
    recording_path,
    session_marker,
    write_marker,
)

_EXPIRED_QUERY = """SELECT r.id, r.path, r.session_id, s.started_at AS session_started_at
FROM recordings r JOIN sessions s ON s.id=r.session_id
WHERE r.deleted_at IS NULL AND s.ended_at IS NOT NULL
    AND r.started_at + r.duration_seconds + ? <= ?
    AND NOT EXISTS (
        SELECT 1 FROM chunks c WHERE c.recording_id=r.id AND c.state!='done'
    )
    AND (r.duration_seconds=0 OR EXISTS (
        SELECT 1 FROM chunks c WHERE c.recording_id=r.id
    ))"""


def _remove_audio(
    audio_dir: Path, session_id: int, raw_path: str, identity: tuple[int, float, str | None]
) -> bool:
    """Report whether a recording's audio is gone now (removed, missing, or not Mika's file).

    The session directory decides first. Locked by someone (BUSY), or a lock file that proves
    nothing (UNKNOWN: empty, damaged, not a regular file): leave the file and the row as they
    are, and try again later. Its lock file names another session or store (FOREIGN): the
    file at this path is not this recording's audio, so it is left in place and the audio
    counts as gone. Owned by this session, or without any lock file (ABSENT: a session driven
    through python -m mika.ingest): remove the registered file, and nothing else, while
    holding the lock.
    """
    try:
        path = recording_path(session_id, raw_path)
        # The data directory itself may sit behind a symlink (for example
        # /var -> /private/var or a store moved to another volume), so start
        # from its real path. From audio/ downward, every component is opened
        # without following symlinks. A missing data or audio directory is a
        # failure, not a removed recording.
        data_dir = audio_dir.parent.resolve(strict=True)
        with open_directory(data_dir, (audio_dir.name,)) as audio:
            try:
                with (
                    open_directory(Path(path.parts[0]), (), dir_fd=audio) as session_dir,
                    lock_session_dir(session_dir, identity) as owner,
                ):
                    if owner == FOREIGN:
                        return True
                    if owner not in (OWNED, ABSENT):
                        return False
                    # Hold the verified parent open through unlink so a replacement
                    # symlink cannot redirect the operation to its target.
                    with open_directory(
                        Path(path.parts[1]) if len(path.parts) > 2 else Path("."),
                        path.parts[2:-1],
                        dir_fd=session_dir,
                    ) as parent:
                        info = os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                        if not stat.S_ISREG(info.st_mode):
                            return False
                        os.unlink(path.name, dir_fd=parent)
            except FileNotFoundError:
                return True
    except (OSError, ValueError):
        # Leave the timestamp unset for unsafe paths or failed deletions.
        return False
    return True


def _retention_seconds(retention_days: int) -> float | None:
    if retention_days <= 0:
        return None
    try:
        return float(retention_days * 86_400)
    except OverflowError:
        return None


def expire_audio(conn: sqlite3.Connection, audio_dir: Path, retention_days: int, now: float) -> int:
    """Delete the audio of recordings past retention; return how many were expired."""
    retention_seconds = _retention_seconds(retention_days)
    if retention_seconds is None:
        return 0
    # Skip acquiring a SQLite write lock when nothing is eligible for expiration.
    if conn.execute(_EXPIRED_QUERY + " LIMIT 1", (retention_seconds, now)).fetchone() is None:
        return 0
    store = db.store_id(conn)
    removed = 0
    with conn:
        # Serialize eligibility checks and updates with other database writers.
        conn.execute("BEGIN IMMEDIATE")
        expired = conn.execute(_EXPIRED_QUERY, (retention_seconds, now)).fetchall()
        for row in expired:
            identity = (row["session_id"], row["session_started_at"], store)
            if _remove_audio(audio_dir, row["session_id"], row["path"], identity):
                # A rollback leaves the row eligible for the next pass.
                conn.execute("UPDATE recordings SET deleted_at=? WHERE id=?", (now, row["id"]))
                removed += 1
    return removed


# Closed sessions past retention whose recordings are all expired: what is left in their
# directory is leftovers (unfinished .partial files of an interrupted recording, the lock file).
_SWEEP_QUERY = """SELECT s.id, s.started_at
FROM sessions s
WHERE s.ended_at IS NOT NULL AND s.ended_at + ? <= ?
    AND NOT EXISTS (
        SELECT 1 FROM recordings r WHERE r.session_id=s.id AND r.deleted_at IS NULL
    )"""
# Finder metadata; it does not keep an otherwise empty directory alive.
_FINDER_FILE = ".DS_Store"


def _leftover(name: str) -> bool:
    return name in (RECORDING_LOCK, _FINDER_FILE) or PARTIAL_NAME.match(name) is not None


def sweep_session_dirs(
    conn: sqlite3.Connection, audio_dir: Path, retention_days: int, now: float
) -> int:
    """Remove leftovers and empty audio/<id>/ directories of expired sessions.

    Only a directory this session owns is cleaned: its lock file names this session of this
    store (audio.session_marker) and nobody else holds it (audio.lock_session_dir). The lock
    is held from that check until the directory is gone, so a recording that uses the
    directory (one started from another database, say) is never touched. A directory without
    a valid marker is left alone, whatever this database recorded in it. Only the recorder's
    unfinished files (.<track>-<ms>-<seq>.wav.partial), the lock file and .DS_Store are
    removed, and only when nothing else remains: a WAV file Mika never registered (say, from
    before a database restore) keeps the whole directory. Like expire_audio, nothing below
    the data directory is followed through a symlink. Returns how many directories were
    removed.
    """
    retention_seconds = _retention_seconds(retention_days)
    if retention_seconds is None:
        return 0
    sessions = conn.execute(_SWEEP_QUERY, (retention_seconds, now)).fetchall()
    if not sessions:
        return 0
    store = db.store_id(conn)
    removed = 0
    try:
        data_dir = audio_dir.parent.resolve(strict=True)
        with open_directory(data_dir, (audio_dir.name,)) as audio:
            for session_id, started_at in sessions:
                if _sweep_one(audio, str(session_id), (session_id, started_at, store)):
                    removed += 1
    except OSError:
        pass
    return removed


def _sweep_one(audio: int, name: str, identity: tuple[int, float, str | None]) -> bool:
    """Remove one owned session directory: its leftovers, then its lock file, then itself.

    Every entry is checked before anything is removed, and the lock file goes last: a pass
    that fails halfway (an I/O error, say) leaves the marker in place, so the next pass still
    recognizes the directory as this session's and finishes the job. If only the directory
    itself cannot be removed (a file appeared meanwhile, say), the marker is written back.
    """
    try:
        with (
            open_directory(Path(name), (), dir_fd=audio) as directory,
            lock_session_dir(directory, identity) as owner,
        ):
            if owner != OWNED:
                return False
            entries = [entry.name for entry in os.scandir(directory)]
            if not all(_leftover(entry) for entry in entries):
                return False
            for entry in entries:
                info = os.stat(entry, dir_fd=directory, follow_symlinks=False)
                if not stat.S_ISREG(info.st_mode):
                    return False
            for entry in sorted(entries, key=lambda entry: entry == RECORDING_LOCK):
                os.unlink(entry, dir_fd=directory)
            # Still holding the lock (its file is unlinked, the descriptor stays valid).
            try:
                os.rmdir(name, dir_fd=audio)
            except OSError:
                _restore_marker(directory, identity)
                raise
    except OSError:
        # Gone already, replaced by a link, or not empty (ENOTEMPTY): leave it.
        return False
    return True


def _restore_marker(directory: int, identity: tuple[int, float, str | None]) -> None:
    """Put the session's lock file back, so a later pass still recognizes the directory."""
    try:
        fd = os.open(
            RECORDING_LOCK,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW,
            0o600,
            dir_fd=directory,
        )
    except OSError:
        return  # another lock file took the name: that one decides
    try:
        write_marker(fd, session_marker(*identity))
    except (OSError, ValueError):
        pass
    finally:
        os.close(fd)


_SESSION_DIR = re.compile(r"[0-9]+", re.ASCII)


def unknown_session_dirs(audio_dir: Path) -> list[Path]:
    """Session directories whose lock file proves nothing (audio.UNKNOWN), sorted by ID.

    Neither recovery nor cleanup touches them, so their audio stays after the retention
    period; mika doctor lists them. Nothing is locked or changed here.
    """
    found: list[tuple[int, Path]] = []
    try:
        data_dir = audio_dir.parent.resolve(strict=True)
        with open_directory(data_dir, (audio_dir.name,)) as audio:
            for entry in os.scandir(audio):
                if not _SESSION_DIR.fullmatch(entry.name):
                    continue
                try:
                    with open_directory(Path(entry.name), (), dir_fd=audio) as directory:
                        if has_unknown_marker(directory):
                            found.append((int(entry.name), audio_dir / entry.name))
                except OSError:
                    continue
    except OSError:
        pass
    return [path for _, path in sorted(found)]
