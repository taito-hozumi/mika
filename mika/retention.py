"""Expire completed source recordings while preserving their metadata."""

import os
import sqlite3
import stat
from pathlib import Path

from mika.audio import open_directory, recording_path

_EXPIRED_QUERY = """SELECT r.id, r.path, r.session_id
FROM recordings r JOIN sessions s ON s.id=r.session_id
WHERE r.deleted_at IS NULL AND s.ended_at IS NOT NULL
    AND r.started_at + r.duration_seconds + ? <= ?
    AND NOT EXISTS (
        SELECT 1 FROM chunks c WHERE c.recording_id=r.id AND c.state!='done'
    )
    AND (r.duration_seconds=0 OR EXISTS (
        SELECT 1 FROM chunks c WHERE c.recording_id=r.id
    ))"""


def _remove_audio(audio_dir: Path, session_id: int, raw_path: str) -> bool:
    """Report whether a validated recording was removed or was already missing."""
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
                # Hold the verified parent open through unlink so a replacement
                # symlink cannot redirect the operation to its target.
                with open_directory(Path(path.parts[0]), path.parts[1:-1], dir_fd=audio) as parent:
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


def expire_audio(
    conn: sqlite3.Connection, audio_dir: Path, retention_days: int, now: float
) -> None:
    if retention_days <= 0:
        return
    try:
        retention_seconds = float(retention_days * 86_400)
    except OverflowError:
        return
    # Skip acquiring a SQLite write lock when nothing is eligible for expiration.
    if conn.execute(_EXPIRED_QUERY + " LIMIT 1", (retention_seconds, now)).fetchone() is None:
        return
    with conn:
        # Serialize eligibility checks and updates with other database writers.
        conn.execute("BEGIN IMMEDIATE")
        expired = conn.execute(_EXPIRED_QUERY, (retention_seconds, now)).fetchall()
        for row in expired:
            if _remove_audio(audio_dir, row["session_id"], row["path"]):
                # A rollback leaves the row eligible for the next pass.
                conn.execute("UPDATE recordings SET deleted_at=? WHERE id=?", (now, row["id"]))
