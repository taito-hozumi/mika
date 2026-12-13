"""SQLite storage for recording and transcript metadata."""

import errno
import fcntl
import json
import math
import os
import re
import sqlite3
import stat
import struct
import time
import unicodedata
from collections.abc import Callable, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from mika.storage import mkdir_private

SCHEMA_VERSION = 6
ChunkState = Literal["pending", "processing", "done", "failed"]
FTS_CANDIDATES = 250
QUERY_MAX_CHARS = 1000
QUERY_MAX_TERMS = 64

# Match Japanese letters (including iteration marks like 々/ゞ/ヾ) while excluding
# characters that SQLite's unicode61 treats as separators (e.g. ・, ゠, combining marks).
_TOKEN_RUN = re.compile(
    r"[\u3005-\u3007\u303b\u3041-\u3096\u309d-\u309f\u30a1-\u30fa\u30fc-\u30ff"
    r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]+|[a-z0-9]+"
)
_QUERY_SPLIT = re.compile(
    r"[^\u3005-\u3007\u303b\u3041-\u3096\u309d-\u309f\u30a1-\u30fa\u30fc-\u30ff"
    r"\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaffa-z0-9]+"
)
_HIRAGANA_STOPWORDS = frozenset(
    {
        "の",
        "は",
        "が",
        "を",
        "に",
        "で",
        "と",
        "も",
        "や",
        "へ",
        "か",
        "ね",
        "よ",
        "な",
        "さ",
        "て",
        "た",
        "だ",
        "し",
        "す",
        "る",
        "い",
        "う",
        "ん",
        "から",
        "まで",
        "より",
        "など",
        "ので",
        "のに",
        "けど",
        "でも",
        "した",
        "して",
        "する",
        "いる",
        "ある",
        "なる",
        "れる",
        "られ",
        "です",
        "ます",
        "ない",
        "こと",
        "もの",
        "それ",
        "これ",
        "あれ",
    }
)


def tokenize_bm25(text: str) -> str:
    """Split Japanese runs into overlapping 2-grams and keep ASCII/alnum words."""
    normalized = unicodedata.normalize("NFKC", text).lower()
    tokens: list[str] = []
    for match in _TOKEN_RUN.finditer(normalized):
        run = match.group(0)
        if run[0].isascii():
            tokens.append(run)
        elif len(run) == 1:
            tokens.append(run)
        else:
            for index in range(len(run) - 1):
                tokens.append(run[index : index + 2])
    return " ".join(tokens)


_SCHEMA_V1 = (
    """CREATE TABLE sessions (
        id INTEGER PRIMARY KEY,
        started_at REAL NOT NULL,
        ended_at REAL CHECK (ended_at >= started_at)
    )""",
    """CREATE TABLE recordings (
        id INTEGER PRIMARY KEY,
        session_id INTEGER NOT NULL REFERENCES sessions(id),
        path TEXT NOT NULL UNIQUE,
        started_at REAL NOT NULL,
        duration_seconds REAL NOT NULL CHECK (duration_seconds >= 0),
        track TEXT NOT NULL CHECK (track IN ('mic', 'system')),
        deleted_at REAL
    )""",
    """CREATE TABLE chunks (
        id INTEGER PRIMARY KEY,
        recording_id INTEGER NOT NULL REFERENCES recordings(id),
        start_seconds REAL NOT NULL CHECK (start_seconds >= 0),
        end_seconds REAL NOT NULL CHECK (end_seconds > start_seconds),
        state TEXT NOT NULL DEFAULT 'pending'
            CHECK (state IN ('pending', 'processing', 'done', 'failed')),
        UNIQUE (recording_id, start_seconds, end_seconds)
    )""",
    "CREATE INDEX chunks_state_idx ON chunks(state, id)",
    """CREATE TABLE segments (
        id INTEGER PRIMARY KEY,
        chunk_id INTEGER NOT NULL REFERENCES chunks(id),
        start_seconds REAL NOT NULL CHECK (start_seconds >= 0),
        end_seconds REAL NOT NULL CHECK (end_seconds > start_seconds),
        text TEXT NOT NULL CHECK (length(text) > 0)
    )""",
    "CREATE INDEX segments_chunk_idx ON segments(chunk_id, start_seconds)",
    # Japanese runs of text have no spaces. Trigram indexes literal substrings
    # of three or more characters without relying on word boundaries.
    """CREATE VIRTUAL TABLE segments_fts USING fts5(
        text, content='segments', content_rowid='id', tokenize='trigram'
    )""",
    """CREATE TRIGGER segments_insert AFTER INSERT ON segments BEGIN
        INSERT INTO segments_fts(rowid, text) VALUES (new.id, new.text);
    END""",
    """CREATE TRIGGER segments_delete AFTER DELETE ON segments BEGIN
        INSERT INTO segments_fts(segments_fts, rowid, text)
        VALUES ('delete', old.id, old.text);
    END""",
    """CREATE TRIGGER segments_update AFTER UPDATE ON segments BEGIN
        INSERT INTO segments_fts(segments_fts, rowid, text)
        VALUES ('delete', old.id, old.text);
        INSERT INTO segments_fts(rowid, text) VALUES (new.id, new.text);
    END""",
)
_MIGRATE_V1_TO_V2 = (
    """CREATE TABLE segment_embeddings (
        segment_id INTEGER PRIMARY KEY REFERENCES segments(id) ON DELETE CASCADE,
        model TEXT NOT NULL,
        text_hash TEXT NOT NULL,
        vector TEXT NOT NULL
    )""",
    """CREATE TRIGGER segment_embeddings_update AFTER UPDATE OF id, text ON segments
    WHEN old.id != new.id OR old.text != new.text BEGIN
        DELETE FROM segment_embeddings WHERE segment_id=old.id;
    END""",
    """CREATE TRIGGER segment_embeddings_delete AFTER DELETE ON segments BEGIN
        DELETE FROM segment_embeddings WHERE segment_id=old.id;
    END""",
)
_MIGRATE_V2_TO_V3 = (
    """CREATE TABLE agent_messages (
        id INTEGER PRIMARY KEY,
        source TEXT NOT NULL CHECK (source IN ('claude_code', 'codex')),
        conversation_id TEXT NOT NULL,
        message_id TEXT NOT NULL,
        timestamp TEXT NOT NULL,
        role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
        text TEXT NOT NULL,
        UNIQUE (source, conversation_id, message_id)
    )""",
    """CREATE INDEX agent_messages_session_idx
        ON agent_messages(source, conversation_id, timestamp, id)""",
    """CREATE VIRTUAL TABLE agent_messages_fts USING fts5(
        text, content='agent_messages', content_rowid='id', tokenize='trigram'
    )""",
    """CREATE TRIGGER agent_messages_insert AFTER INSERT ON agent_messages BEGIN
        INSERT INTO agent_messages_fts(rowid, text) VALUES (new.id, new.text);
    END""",
    """CREATE TABLE agent_log_positions (
        source TEXT NOT NULL,
        path_key TEXT NOT NULL,
        file_id TEXT NOT NULL,
        byte_offset INTEGER NOT NULL,
        checkpoint TEXT NOT NULL,
        conversation_id TEXT,
        PRIMARY KEY (source, path_key)
    )""",
)
# Current definitions of the BM25 sync triggers. The v4 -> v5 migration drops and recreates
# them, because stores written by the first v4 release lacked some of them.
_BM25_TRIGGERS = (
    (
        "segment_bm25_insert",
        """CREATE TRIGGER segment_bm25_insert AFTER INSERT ON segment_bm25 BEGIN
        INSERT INTO segments_bm25_fts(rowid, tokens) VALUES (new.segment_id, new.tokens);
    END""",
    ),
    (
        "segment_bm25_delete",
        """CREATE TRIGGER segment_bm25_delete AFTER DELETE ON segment_bm25 BEGIN
        INSERT INTO segments_bm25_fts(segments_bm25_fts, rowid, tokens)
        VALUES ('delete', old.segment_id, old.tokens);
    END""",
    ),
    (
        "segment_bm25_update",
        """CREATE TRIGGER segment_bm25_update AFTER UPDATE ON segment_bm25 BEGIN
        INSERT INTO segments_bm25_fts(segments_bm25_fts, rowid, tokens)
        VALUES ('delete', old.segment_id, old.tokens);
        INSERT INTO segments_bm25_fts(rowid, tokens) VALUES (new.segment_id, new.tokens);
    END""",
    ),
    (
        "segment_bm25_invalidate_update",
        """CREATE TRIGGER segment_bm25_invalidate_update AFTER UPDATE OF id, text ON segments
    WHEN old.id != new.id OR old.text != new.text BEGIN
        DELETE FROM segment_bm25 WHERE segment_id = old.id;
    END""",
    ),
    (
        "segment_bm25_invalidate_delete",
        """CREATE TRIGGER segment_bm25_invalidate_delete AFTER DELETE ON segments BEGIN
        DELETE FROM segment_bm25 WHERE segment_id = old.id;
    END""",
    ),
)
_MIGRATE_V3_TO_V4 = (
    "CREATE INDEX IF NOT EXISTS sessions_open_idx ON sessions(id) WHERE ended_at IS NULL",
    "CREATE INDEX IF NOT EXISTS chunks_unfinished_idx ON chunks(state, id) WHERE state != 'done'",
    "CREATE INDEX IF NOT EXISTS recordings_started_idx ON recordings(started_at DESC, id DESC)",
    """CREATE INDEX IF NOT EXISTS recordings_undeleted_idx
        ON recordings(started_at, id) WHERE deleted_at IS NULL""",
    "ALTER TABLE segments ADD COLUMN recording_id INTEGER",
    "ALTER TABLE segments ADD COLUMN absolute_start REAL",
    """UPDATE segments SET
        recording_id = (SELECT c.recording_id FROM chunks c WHERE c.id = segments.chunk_id),
        absolute_start = (
            SELECT r.started_at + segments.start_seconds
            FROM chunks c JOIN recordings r ON r.id = c.recording_id
            WHERE c.id = segments.chunk_id
        )""",
    """CREATE TRIGGER segments_meta_insert AFTER INSERT ON segments
    WHEN new.recording_id IS NULL OR new.absolute_start IS NULL BEGIN
        UPDATE segments SET
            recording_id = (SELECT c.recording_id FROM chunks c WHERE c.id = new.chunk_id),
            absolute_start = (
                SELECT r.started_at + new.start_seconds
                FROM chunks c JOIN recordings r ON r.id = c.recording_id
                WHERE c.id = new.chunk_id
            )
        WHERE id = new.id;
    END""",
    """CREATE TRIGGER segments_meta_update AFTER UPDATE OF chunk_id, start_seconds ON segments
    WHEN old.chunk_id != new.chunk_id OR old.start_seconds != new.start_seconds BEGIN
        UPDATE segments SET
            recording_id = (SELECT c.recording_id FROM chunks c WHERE c.id = new.chunk_id),
            absolute_start = (
                SELECT r.started_at + new.start_seconds
                FROM chunks c JOIN recordings r ON r.id = c.recording_id
                WHERE c.id = new.chunk_id
            )
        WHERE id = new.id;
    END""",
    "CREATE INDEX IF NOT EXISTS segments_abs_start_idx ON segments(absolute_start DESC, id DESC)",
    """CREATE INDEX IF NOT EXISTS segments_recording_start_idx
        ON segments(recording_id, start_seconds, id)""",
    """CREATE TABLE segment_bm25 (
        segment_id INTEGER PRIMARY KEY REFERENCES segments(id) ON DELETE CASCADE,
        tokens TEXT NOT NULL
    )""",
    """CREATE VIRTUAL TABLE segments_bm25_fts USING fts5(
        tokens, content='segment_bm25', content_rowid='segment_id', tokenize='unicode61'
    )""",
    *(ddl for _, ddl in _BM25_TRIGGERS),
    """CREATE TRIGGER agent_messages_delete AFTER DELETE ON agent_messages BEGIN
        INSERT INTO agent_messages_fts(agent_messages_fts, rowid, text)
        VALUES ('delete', old.id, old.text);
    END""",
    """CREATE TRIGGER agent_messages_update AFTER UPDATE ON agent_messages BEGIN
        INSERT INTO agent_messages_fts(agent_messages_fts, rowid, text)
        VALUES ('delete', old.id, old.text);
        INSERT INTO agent_messages_fts(rowid, text) VALUES (new.id, new.text);
    END""",
    "INSERT INTO agent_messages_fts(agent_messages_fts) VALUES ('rebuild')",
)
# Generation triggers bump index_state.embedding_generation and draw a fresh random
# generation_token whenever a change could alter the content of a vector snapshot (rows,
# vectors, model, or the per-row metadata the snapshot stores for filtering and tie-breaking).
# The token tells apart copies of one store whose histories diverged after the copy. Inserts
# bump too, because INSERT OR REPLACE deletes rows without firing delete triggers unless
# recursive_triggers is on. Readers trust a snapshot only while every trigger listed here exists
# on its table and the schema (PRAGMA schema_version) is unchanged.
GENERATION_TRIGGERS = (
    ("index_state_embedding_insert", "segment_embeddings"),
    ("index_state_embedding_update", "segment_embeddings"),
    ("index_state_embedding_delete", "segment_embeddings"),
    ("index_state_segment_insert", "segments"),
    ("index_state_segment_update", "segments"),
    ("index_state_segment_delete", "segments"),
    ("index_state_recording_insert", "recordings"),
    ("index_state_recording_update", "recordings"),
    ("index_state_recording_delete", "recordings"),
)
_BUMP_GENERATION = """UPDATE index_state SET embedding_generation = embedding_generation + 1,
            generation_token = lower(hex(randomblob(8))) WHERE id = 1;"""
_CHUNK_SEGMENT_META = """UPDATE segments SET
            recording_id = new.recording_id,
            absolute_start = (SELECT r.started_at FROM recordings r WHERE r.id = new.recording_id)
                + start_seconds
        WHERE chunk_id = new.id"""
# v5 triggers, created by name so the migration can drop and recreate them idempotently.
_V5_TRIGGERS = (
    # The v4 metadata trigger updates recording_id/absolute_start inside AFTER INSERT. The v1
    # FTS update trigger fired on that update and deleted a row not yet in segments_fts,
    # corrupting the index for raw SQL inserts. Only text or id changes touch the FTS row.
    (
        "segments_update",
        """CREATE TRIGGER segments_update AFTER UPDATE OF id, text ON segments BEGIN
        INSERT INTO segments_fts(segments_fts, rowid, text)
        VALUES ('delete', old.id, old.text);
        INSERT INTO segments_fts(rowid, text) VALUES (new.id, new.text);
    END""",
    ),
    # Segments copy recording_id and absolute_start from their chunk and recording. Keep the
    # copies current when a chunk moves to another recording or a recording's start changes.
    (
        "segments_chunk_meta_insert",
        f"""CREATE TRIGGER segments_chunk_meta_insert AFTER INSERT ON chunks BEGIN
        {_CHUNK_SEGMENT_META};
    END""",
    ),
    (
        "segments_chunk_meta_update",
        f"""CREATE TRIGGER segments_chunk_meta_update AFTER UPDATE OF recording_id ON chunks
    WHEN old.recording_id IS NOT new.recording_id BEGIN
        {_CHUNK_SEGMENT_META};
    END""",
    ),
    (
        "segments_recording_meta_update",
        """CREATE TRIGGER segments_recording_meta_update AFTER UPDATE OF id, started_at
    ON recordings WHEN old.id IS NOT new.id OR old.started_at IS NOT new.started_at BEGIN
        UPDATE segments SET recording_id = new.id, absolute_start = new.started_at + start_seconds
        WHERE recording_id = old.id;
    END""",
    ),
    (
        "index_state_embedding_insert",
        f"""CREATE TRIGGER index_state_embedding_insert AFTER INSERT ON segment_embeddings BEGIN
        {_BUMP_GENERATION}
    END""",
    ),
    (
        "index_state_embedding_update",
        f"""CREATE TRIGGER index_state_embedding_update AFTER UPDATE ON segment_embeddings BEGIN
        {_BUMP_GENERATION}
    END""",
    ),
    (
        "index_state_embedding_delete",
        f"""CREATE TRIGGER index_state_embedding_delete AFTER DELETE ON segment_embeddings BEGIN
        {_BUMP_GENERATION}
    END""",
    ),
    (
        "index_state_segment_insert",
        f"""CREATE TRIGGER index_state_segment_insert AFTER INSERT ON segments BEGIN
        {_BUMP_GENERATION}
    END""",
    ),
    (
        "index_state_segment_update",
        f"""CREATE TRIGGER index_state_segment_update AFTER UPDATE OF id, recording_id,
        absolute_start ON segments WHEN old.id IS NOT new.id
        OR old.recording_id IS NOT new.recording_id
        OR old.absolute_start IS NOT new.absolute_start BEGIN
        {_BUMP_GENERATION}
    END""",
    ),
    (
        "index_state_segment_delete",
        f"""CREATE TRIGGER index_state_segment_delete AFTER DELETE ON segments BEGIN
        {_BUMP_GENERATION}
    END""",
    ),
    (
        "index_state_recording_insert",
        f"""CREATE TRIGGER index_state_recording_insert AFTER INSERT ON recordings BEGIN
        UPDATE segments SET absolute_start = new.started_at + start_seconds
        WHERE recording_id = new.id
            AND absolute_start IS NOT new.started_at + start_seconds;
        {_BUMP_GENERATION}
    END""",
    ),
    (
        "index_state_recording_update",
        f"""CREATE TRIGGER index_state_recording_update AFTER UPDATE OF id, session_id, started_at
    ON recordings WHEN old.id IS NOT new.id OR old.session_id IS NOT new.session_id
        OR old.started_at IS NOT new.started_at BEGIN
        {_BUMP_GENERATION}
    END""",
    ),
    (
        "index_state_recording_delete",
        f"""CREATE TRIGGER index_state_recording_delete AFTER DELETE ON recordings BEGIN
        {_BUMP_GENERATION}
    END""",
    ),
)
_INDEX_STATE_TABLE = """CREATE TABLE IF NOT EXISTS index_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        store_id TEXT NOT NULL,
        embedding_generation INTEGER NOT NULL,
        generation_token TEXT NOT NULL
    )"""
_V5_INDEXES = (
    # Lets the indexer find rows of other models without scanning every vector.
    "CREATE INDEX IF NOT EXISTS segment_embeddings_model_idx ON segment_embeddings(model)",
)
# Recompute the copies of chunk and recording data that every segment carries. v4 kept them
# current only when a segment itself changed, not when its chunk moved to another recording or
# its recording's start changed.
_RECOMPUTE_SEGMENT_META = """UPDATE segments SET
        recording_id = (SELECT c.recording_id FROM chunks c WHERE c.id = segments.chunk_id),
        absolute_start = (
            SELECT r.started_at + segments.start_seconds
            FROM chunks c JOIN recordings r ON r.id = c.recording_id
            WHERE c.id = segments.chunk_id
        )
    WHERE recording_id IS NOT (SELECT c.recording_id FROM chunks c WHERE c.id = segments.chunk_id)
        OR absolute_start IS NOT (
            SELECT r.started_at + segments.start_seconds
            FROM chunks c JOIN recordings r ON r.id = c.recording_id
            WHERE c.id = segments.chunk_id
        )"""
_TRANSITIONS = {
    "pending": {"processing"},
    "processing": {"pending", "done", "failed"},
    "failed": {"pending"},
    "done": set(),
}


def _migrate_v3_to_v4_data(conn: sqlite3.Connection) -> None:
    """Populate BM25 tokens and convert legacy JSON embeddings to compact FP16 BLOBs."""
    rows = conn.execute("SELECT id, text FROM segments").fetchall()
    if rows:
        conn.executemany(
            """INSERT INTO segment_bm25(segment_id, tokens) VALUES (?, ?)
            ON CONFLICT(segment_id) DO UPDATE SET tokens = excluded.tokens""",
            [(row["id"], tokenize_bm25(row["text"])) for row in rows],
        )
    legacy = conn.execute(
        "SELECT segment_id, vector FROM segment_embeddings WHERE typeof(vector) = 'text'"
    ).fetchall()
    for row in legacy:
        try:
            values = json.loads(row["vector"])
            if not isinstance(values, list) or not values:
                raise ValueError("empty or non-list vector")
            floats = []
            for value in values:
                if isinstance(value, bool) or not isinstance(value, (int, float)):
                    raise TypeError("non-numeric vector element")
                item = float(value)
                if not math.isfinite(item):
                    raise ValueError("non-finite vector element")
                floats.append(item)
            blob = struct.pack(f"<{len(floats)}e", *floats)
        except (ValueError, TypeError, OverflowError):
            conn.execute("DELETE FROM segment_embeddings WHERE segment_id=?", (row["segment_id"],))
            continue
        conn.execute(
            "UPDATE segment_embeddings SET vector=? WHERE segment_id=?",
            (blob, row["segment_id"]),
        )


_MIGRATE_V5_TO_V6 = (
    """CREATE TABLE context_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        epoch INTEGER NOT NULL CHECK (epoch >= 0)
    )""",
    "INSERT INTO context_state VALUES (1, 0)",
    """CREATE TABLE screen_context (
        id INTEGER PRIMARY KEY,
        session_id INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
        first_seen REAL NOT NULL,
        last_seen REAL NOT NULL CHECK (last_seen BETWEEN first_seen AND first_seen + 300),
        payload TEXT NOT NULL CHECK (length(CAST(payload AS BLOB)) BETWEEN 2 AND 16384),
        UNIQUE (session_id, first_seen)
    )""",
    "CREATE INDEX screen_context_expiry ON screen_context(first_seen)",
)


def _v5_incomplete(conn: sqlite3.Connection) -> bool:
    """True for a store marked v5 by an unreleased intermediate build that lacks v5 parts.

    Read-only and cheap: a writer opening a complete store takes no write lock.
    """
    row = conn.execute(
        """SELECT
            (SELECT count(*) FROM pragma_table_info('index_state')
             WHERE name = 'generation_token'),
            (SELECT count(*) FROM sqlite_master WHERE type = 'index'
             AND name = 'segment_embeddings_model_idx')"""
    ).fetchone()
    return tuple(row) != (1, 1)


def _complete_v5(conn: sqlite3.Connection, *, repair: bool = False) -> None:
    """Bring a v4 store, or a partial v5 store, to the complete v5 schema. Idempotent.

    Runs inside the caller's write transaction. Every v5 trigger is dropped first, so the
    metadata recompute and the BM25 rewrite below fire none of them, then recreated.
    """
    for name, _ in _V5_TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    columns = {row[1] for row in conn.execute("PRAGMA table_info(index_state)")}
    if columns and "generation_token" not in columns:
        # An intermediate v5 build created index_state without the token column.
        conn.execute("ALTER TABLE index_state ADD COLUMN generation_token TEXT NOT NULL DEFAULT ''")
        conn.execute("UPDATE index_state SET generation_token = lower(hex(randomblob(8)))")
    conn.execute(_INDEX_STATE_TABLE)
    conn.execute(
        "INSERT OR IGNORE INTO index_state(id, store_id, embedding_generation, generation_token) "
        "VALUES (1, lower(hex(randomblob(16))), 0, lower(hex(randomblob(8))))"
    )
    conn.execute(_RECOMPUTE_SEGMENT_META)
    for statement in _V5_INDEXES:
        conn.execute(statement)
    _migrate_v4_to_v5_data(conn)
    for _, ddl in _V5_TRIGGERS:
        conn.execute(ddl)
    if repair:
        # Snapshots of the partial store must never be trusted again.
        conn.execute(
            """UPDATE index_state SET embedding_generation = embedding_generation + 1,
            generation_token = lower(hex(randomblob(8))) WHERE id = 1"""
        )


def _migrate_v4_to_v5_data(conn: sqlite3.Connection) -> None:
    """Recreate the BM25 triggers and tokens with the current definitions, then rebuild FTS.

    Stores written by the first v4 release used an older tokenizer (for example 佐々木 was
    stored as "佐 木"), lacked the segment delete trigger, and replaced rows without firing
    delete triggers. The triggers are dropped while the tokens are rewritten so no FTS
    'delete' runs against stale entries, and every external-content index is rebuilt.
    """
    for name, _ in _BM25_TRIGGERS:
        conn.execute(f"DROP TRIGGER IF EXISTS {name}")
    conn.execute("DELETE FROM segment_bm25 WHERE segment_id NOT IN (SELECT id FROM segments)")
    rows = conn.execute("SELECT id, text FROM segments").fetchall()
    if rows:
        conn.executemany(
            """INSERT INTO segment_bm25(segment_id, tokens) VALUES (?, ?)
            ON CONFLICT(segment_id) DO UPDATE SET tokens = excluded.tokens""",
            [(row["id"], tokenize_bm25(row["text"])) for row in rows],
        )
    for _, ddl in _BM25_TRIGGERS:
        conn.execute(ddl)
    for table in ("segments_bm25_fts", "segments_fts", "agent_messages_fts"):
        conn.execute(f"INSERT INTO {table}({table}) VALUES ('rebuild')")


def _require_worker_db(path: Path) -> None:
    if not path.exists():
        raise FileNotFoundError(f"database does not exist: {path}; run setup or ingest first")


@contextmanager
def worker_lock(path: Path):
    """Hold a nonblocking lock on a persistent sidecar shared by workers for this DB.

    The DB path is resolved first, so a symlink to the DB and its target share one lock.
    """
    with _sidecar_lock(path, ".worker.lock") as (acquired, _fd):
        yield acquired


# What the holder of the service lock does next, written into the lock file (padded to one
# size, so a reader never sees half of it). RUNNING: it looks at the queue again before it
# releases the lock, so whatever is queued now is processed. CLOSING: it has taken its last
# look and is about to release the lock, so a finite run should wait for it and take over.
SERVICE_RUNNING = "running"
SERVICE_CLOSING = "closing"
_SERVICE_STATE_BYTES = 16


@contextmanager
def service_lock(path: Path, *, state: str = SERVICE_RUNNING):
    """Hold a nonblocking lock marking a long-running transcription worker for this DB.

    A worker loop (mika worker, or the transcription thread of mika record) holds it for its
    whole run, while each chunk still takes worker_lock. Others use it to tell whether
    someone is already draining the queue, and service_state() to tell whether that holder
    still looks at the queue. Acquiring it writes state (SERVICE_RUNNING by default); a worker
    acquires it as SERVICE_CLOSING and says it runs only once a stop request can reach it
    (worker.ServiceHold).
    """
    with _sidecar_lock(path, ".service.lock") as (acquired, fd):
        if acquired:
            _write_state(fd, state)
        yield acquired


def set_service_state(path: Path, state: str) -> None:
    """Record what the holder of the service lock does next (the caller holds the lock)."""
    try:
        fd = os.open(_sidecar_path(path, ".service.lock"), os.O_WRONLY | os.O_NOFOLLOW)
    except OSError:
        return
    try:
        _write_state(fd, state)
    finally:
        os.close(fd)


def service_state(path: Path) -> str:
    """The state the current holder of the service lock recorded ('' when unknown)."""
    try:
        fd = os.open(
            _sidecar_path(path, ".service.lock"), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        )
    except OSError:
        return ""
    try:
        return os.pread(fd, _SERVICE_STATE_BYTES, 0).decode("ascii", "replace").strip()
    except OSError:
        return ""
    finally:
        os.close(fd)


def _write_state(fd: int, state: str) -> None:
    try:
        os.pwrite(fd, state.encode("ascii").ljust(_SERVICE_STATE_BYTES), 0)
    except OSError:
        pass


def _sidecar_path(path: Path, suffix: str) -> Path:
    path = Path(path).resolve()
    return path.with_name(path.name + suffix)


@contextmanager
def _sidecar_lock(path: Path, suffix: str):
    _require_worker_db(path)
    lock_path = _sidecar_path(path, suffix)
    flags = os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
    fd = os.open(lock_path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "worker lock path must be a regular file", str(lock_path))
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False, fd
        else:
            yield True, fd
    finally:
        os.close(fd)


class MigrationWALSetupError(sqlite3.OperationalError):
    """The schema migration committed, but WAL setup still needs to be retried."""

    def __init__(self):
        super().__init__(
            "Schema migration completed. SQLite WAL setup failed. Retry the command to enable WAL."
        )


@contextmanager
def open_db(
    path: Path,
    *,
    read_only: bool = False,
    create: bool = True,
    busy_timeout: float | None = None,
):
    """Open the store; busy_timeout (seconds) overrides how long a locked database is awaited."""
    conn = _connect_db(path, read_only=read_only, create=create)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        timeout_ms = 5000 if busy_timeout is None else max(0, int(busy_timeout * 1000))
        conn.execute(f"PRAGMA busy_timeout = {timeout_ms}")
        conn.execute("PRAGMA cache_size = -4096")
        conn.execute("PRAGMA mmap_size = 0")
        conn.execute("PRAGMA temp_store = MEMORY")
        if read_only:
            _check_version(conn)
        else:
            deadline = time.monotonic() + _OPEN_RETRY_SECONDS
            # Reading user_version takes no write lock, so opening a current store never
            # blocks other writers. Only an outdated or new store enters the migration.
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            migrate = version != SCHEMA_VERSION or _v5_incomplete(conn)
            if migrate:
                _retry_transient(lambda: _migrate(conn), deadline)
            try:
                if conn.execute("PRAGMA journal_mode").fetchone()[0] != "wal":
                    _enable_wal(conn, deadline)
            except sqlite3.Error as exc:
                if not migrate:
                    raise
                raise MigrationWALSetupError() from exc
            conn.execute("PRAGMA synchronous = NORMAL")
            conn.execute("PRAGMA journal_size_limit = 4194304")
        yield conn
    finally:
        conn.close()


def _connect_db(path: Path, *, read_only: bool, create: bool) -> sqlite3.Connection:
    mode = "ro" if read_only else "rw"
    target = path.absolute().as_uri() + f"?mode={mode}"
    if read_only:
        return sqlite3.connect(target, uri=True)
    if create:
        _create_private(path)
    else:
        _require_worker_db(path)
    try:
        return sqlite3.connect(target, uri=True)
    except sqlite3.OperationalError:
        if not create:
            _require_worker_db(path)
        elif not path.exists() and not path.is_symlink():
            # The private file may have been removed between creation and SQLite open.
            _create_private(path)
            return sqlite3.connect(target, uri=True)
        raise


_OPEN_RETRY_SECONDS = 5.0
_TRANSIENT_CODES = frozenset({sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED})


def is_transient_error(exc: BaseException) -> bool:
    """Whether exc is SQLITE_BUSY or SQLITE_LOCKED (another connection holds a lock)."""
    code = getattr(exc, "sqlite_errorcode", None)
    return isinstance(code, int) and (code & 0xFF) in _TRANSIENT_CODES


def _retry_transient(operation, deadline: float):
    """Retry operation on SQLITE_BUSY/SQLITE_LOCKED until deadline; re-raise anything else."""
    delay = 0.005
    while True:
        try:
            return operation()
        except sqlite3.OperationalError as exc:
            if not is_transient_error(exc) or time.monotonic() >= deadline:
                raise
        time.sleep(delay)
        delay = min(delay * 2, 0.1)


def _migrate(conn: sqlite3.Connection) -> None:
    # Serialize initialization so two writers can open a new store safely. The version is
    # read again inside the write transaction because another writer may have migrated.
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version == SCHEMA_VERSION:
            if _v5_incomplete(conn):
                _complete_v5(conn, repair=True)
            return
        if not 0 <= version < SCHEMA_VERSION:
            _check_version(conn)
        if version == 5 and _v5_incomplete(conn):
            _complete_v5(conn, repair=True)
        steps = (
            (_SCHEMA_V1, None),
            (_MIGRATE_V1_TO_V2, None),
            (_MIGRATE_V2_TO_V3, None),
            (_MIGRATE_V3_TO_V4, _migrate_v3_to_v4_data),
            ((), _complete_v5),
            (_MIGRATE_V5_TO_V6, None),
        )
        for statements, hook in steps[version:]:
            for statement in statements:
                conn.execute(statement)
            if hook is not None:
                hook(conn)
        conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _create_private(path: Path) -> None:
    """Create a missing data directory and database readable only by the owner.

    Existing directories and files keep their permissions.
    SQLite creates the WAL and shared-memory files with the database's mode.
    """
    mkdir_private(path.parent)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)


def _check_version(conn: sqlite3.Connection) -> None:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version != SCHEMA_VERSION:
        hint = "; open with a current Mika writer (for example, mika setup) to migrate"
        raise sqlite3.OperationalError(
            f"unsupported schema version {version} (expected {SCHEMA_VERSION})"
            + (hint if 0 <= version < SCHEMA_VERSION else "")
        )


def _enable_wal(conn: sqlite3.Connection, deadline: float | None = None) -> None:
    # SQLite can return SQLITE_BUSY immediately when changing journal modes.
    if deadline is None:
        deadline = time.monotonic() + _OPEN_RETRY_SECONDS
    journal = _retry_transient(
        lambda: conn.execute("PRAGMA journal_mode = WAL").fetchone()[0], deadline
    )
    if journal != "wal":
        raise sqlite3.OperationalError("could not enable SQLite WAL")


IndexState = tuple[str, int, str, int]


def read_index_state(conn: sqlite3.Connection) -> IndexState | None:
    """Return (store_id, generation, generation_token, schema_version) of a trusted store.

    One cheap query; call it inside the read transaction that the snapshot is used with.
    None means vector snapshots of this store cannot be trusted (missing state row or column,
    or a dropped/recreated trigger), so readers must use the SQLite scan. schema_version
    changes with any DDL, so dropping and restoring a trigger invalidates older snapshots.
    """
    names = [name for name, _ in GENERATION_TRIGGERS]
    placeholders = ", ".join("?" for _ in names)
    try:
        state = conn.execute(
            f"""SELECT store_id, embedding_generation, generation_token,
                (SELECT schema_version FROM pragma_schema_version) AS schema_version,
                (SELECT json_group_array(json_array(name, tbl_name)) FROM sqlite_master
                 WHERE type = 'trigger' AND name IN ({placeholders})) AS triggers
            FROM index_state WHERE id = 1""",
            names,
        ).fetchone()
    except sqlite3.OperationalError:
        return None
    if state is None:
        return None
    store_id, generation, token, schema_version, triggers = tuple(state)
    try:
        found = {tuple(item) for item in json.loads(triggers)}
    except (TypeError, ValueError):
        return None
    if found != set(GENERATION_TRIGGERS):
        return None
    if not isinstance(store_id, str) or not store_id or not isinstance(generation, int):
        return None
    if not isinstance(token, str) or not token or not isinstance(schema_version, int):
        return None
    return store_id, generation, token, schema_version


# Chunks a transcription worker still has to process: pending chunks of recordings whose audio
# is kept, plus chunks left in processing by an interrupted worker. Alias c is chunks, r is
# recordings (joined on r.id = c.recording_id).
QUEUED_CHUNK_CONDITION = "c.state = 'processing' OR (c.state = 'pending' AND r.deleted_at IS NULL)"


def queued_chunk_count(conn: sqlite3.Connection) -> int:
    return conn.execute(
        f"""SELECT COUNT(*) FROM chunks c JOIN recordings r ON r.id = c.recording_id
        WHERE {QUEUED_CHUNK_CONDITION}"""
    ).fetchone()[0]


def has_queued_chunks(conn: sqlite3.Connection) -> bool:
    return (
        conn.execute(
            f"""SELECT 1 FROM chunks c JOIN recordings r ON r.id = c.recording_id
            WHERE {QUEUED_CHUNK_CONDITION} LIMIT 1"""
        ).fetchone()
        is not None
    )


def store_id(conn: sqlite3.Connection) -> str | None:
    """The random ID of this store (kept across backups and restores of the same file)."""
    try:
        row = conn.execute("SELECT store_id FROM index_state WHERE id = 1").fetchone()
    except sqlite3.OperationalError:
        return None
    return row[0] if row is not None and isinstance(row[0], str) else None


# Callers group related writes with 'with conn:' and commit or roll back together.
def create_session(conn: sqlite3.Connection, started_at: float) -> int:
    return conn.execute("INSERT INTO sessions(started_at) VALUES (?)", (started_at,)).lastrowid


def delete_empty_session(conn: sqlite3.Connection, session_id: int) -> bool:
    """Delete a closed session that never got a recording; return whether it was deleted."""
    return (
        conn.execute(
            """DELETE FROM sessions WHERE id=? AND ended_at IS NOT NULL
            AND NOT EXISTS (SELECT 1 FROM recordings WHERE session_id=?)""",
            (session_id, session_id),
        ).rowcount
        == 1
    )


def end_session(conn: sqlite3.Connection, session_id: int, ended_at: float) -> bool:
    return (
        conn.execute(
            "UPDATE sessions SET ended_at=? WHERE id=? AND (ended_at IS NULL OR ended_at=?)",
            (ended_at, session_id, ended_at),
        ).rowcount
        == 1
    )


def add_recording(
    conn: sqlite3.Connection,
    session_id: int,
    path: str,
    started_at: float,
    duration_seconds: float,
    track: Literal["mic", "system"],
) -> int:
    return conn.execute(
        """INSERT INTO recordings(session_id, path, started_at, duration_seconds, track)
        VALUES (?, ?, ?, ?, ?)""",
        (session_id, path, started_at, duration_seconds, track),
    ).lastrowid


def add_chunk(
    conn: sqlite3.Connection, recording_id: int, start_seconds: float, end_seconds: float
) -> int:
    return conn.execute(
        "INSERT INTO chunks(recording_id, start_seconds, end_seconds) VALUES (?, ?, ?)",
        (recording_id, start_seconds, end_seconds),
    ).lastrowid


def update_chunk_state(
    conn: sqlite3.Connection, chunk_id: int, expected: ChunkState, state: ChunkState
) -> bool:
    if state not in _TRANSITIONS.get(expected, ()):
        raise ValueError(f"invalid chunk transition: {expected} -> {state}")
    return (
        conn.execute(
            "UPDATE chunks SET state=? WHERE id=? AND state=?", (state, chunk_id, expected)
        ).rowcount
        == 1
    )


def add_segment(
    conn: sqlite3.Connection, chunk_id: int, start_seconds: float, end_seconds: float, text: str
) -> int:
    has_v4 = (
        conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='segment_bm25'"
        ).fetchone()
        is not None
    )
    if not has_v4:
        return conn.execute(
            """INSERT INTO segments(chunk_id, start_seconds, end_seconds, text)
            VALUES (?, ?, ?, ?)""",
            (chunk_id, start_seconds, end_seconds, text),
        ).lastrowid
    meta = conn.execute(
        """SELECT c.recording_id, r.started_at
        FROM chunks c JOIN recordings r ON r.id = c.recording_id WHERE c.id = ?""",
        (chunk_id,),
    ).fetchone()
    recording_id = meta[0] if meta is not None else None
    absolute_start = meta[1] + start_seconds if meta is not None else None
    segment_id = conn.execute(
        """INSERT INTO segments(
            chunk_id, start_seconds, end_seconds, text, recording_id, absolute_start
        ) VALUES (?, ?, ?, ?, ?, ?)""",
        (chunk_id, start_seconds, end_seconds, text, recording_id, absolute_start),
    ).lastrowid
    conn.execute(
        """INSERT INTO segment_bm25(segment_id, tokens) VALUES (?, ?)
        ON CONFLICT(segment_id) DO UPDATE SET tokens = excluded.tokens""",
        (segment_id, tokenize_bm25(text)),
    )
    return segment_id


def sync_bm25_index(conn: sqlite3.Connection) -> int:
    """Backfill BM25 tokens for segments inserted or updated outside add_segment."""
    missing = conn.execute(
        """SELECT s.id, s.text FROM segments s
        LEFT JOIN segment_bm25 b ON b.segment_id = s.id
        WHERE b.segment_id IS NULL"""
    ).fetchall()
    if not missing:
        return 0
    conn.executemany(
        """INSERT INTO segment_bm25(segment_id, tokens) VALUES (?, ?)
        ON CONFLICT(segment_id) DO UPDATE SET tokens = excluded.tokens""",
        [(row["id"], tokenize_bm25(row["text"])) for row in missing],
    )
    return len(missing)


def order_time(value: object) -> float:
    """A total-order sort key for a recording start: finite numbers as-is, anything else last.

    started_at is REAL NOT NULL, but SQLite still accepts Inf or text in it; neither may
    reach a sort (NaN breaks ordering, text raises TypeError).
    """
    if isinstance(value, int | float) and not isinstance(value, bool):
        number = float(value)
        if math.isfinite(number):
            return number
    return math.inf


def clip_query(query: str) -> str:
    return query[:QUERY_MAX_CHARS].strip()


def literal_match(query: str, fts_table: str) -> tuple[str, str, str, str]:
    if len(query) < 3:
        return "", "instr(s.text, ?) > 0", "0.0", query
    phrase = '"' + query.replace('"', '""') + '"'
    return f"JOIN {fts_table} ON {fts_table}.rowid=s.id", f"{fts_table} MATCH ?", "rank", phrase


def search_segments(conn: sqlite3.Connection, query: str, limit: int = 20) -> list[sqlite3.Row]:
    """Find literal substrings and return recording identifiers with the text."""
    if limit < 1 or not (query := clip_query(query)) or "\x00" in query:
        # SQLite FTS5 rejects NUL inside a phrase; no transcript text contains one.
        return []
    join, predicate, score, parameter = literal_match(query, "segments_fts")
    return conn.execute(
        f"""SELECT s.*, c.recording_id FROM segments s JOIN chunks c ON c.id=s.chunk_id
        {join} WHERE {predicate} ORDER BY {score} ASC, s.id DESC LIMIT ?""",
        (parameter, limit),
    ).fetchall()


def _bm25_phrase(term: str) -> str | None:
    tokenized = tokenize_bm25(term)
    if not tokenized:
        return None
    return '"' + tokenized.replace('"', '""') + '"'


def check_scope_id(name: str, value: int | None) -> None:
    """Accept None or a SQLite INTEGER; reject bool and out-of-range values explicitly."""
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if not -(2**63) <= value < 2**63:
        raise ValueError(f"{name} must be a SQLite integer")


def _scope_filters(
    since: float | None,
    until: float | None,
    session_id: int | None = None,
    recording_id: int | None = None,
) -> tuple[list[str], list[object]]:
    """SQL predicates on segments s JOIN recordings r for time range and scope."""
    clauses: list[str] = []
    params: list[object] = []
    if since is not None:
        if not math.isfinite(since):
            raise ValueError("since must be finite")
        clauses.append("s.absolute_start >= ?")
        params.append(since)
    if until is not None:
        if not math.isfinite(until):
            raise ValueError("until must be finite")
        clauses.append("s.absolute_start <= ?")
        params.append(until)
    check_scope_id("recording_id", recording_id)
    check_scope_id("session_id", session_id)
    if recording_id is not None:
        clauses.append("s.recording_id = ?")
        params.append(recording_id)
    if session_id is not None:
        clauses.append("r.session_id = ?")
        params.append(session_id)
    return clauses, params


def _time_filters(since: float | None, until: float | None) -> tuple[list[str], list[object]]:
    return _scope_filters(since, until)


def _compile_term_matcher(term: str) -> re.Pattern[str]:
    """Match term with ASCII alphanumeric word boundaries on ASCII edges."""
    prefix = r"(?<![a-z0-9])" if (term and term[0].isascii() and term[0].isalnum()) else ""
    suffix = r"(?![a-z0-9])" if (term and term[-1].isascii() and term[-1].isalnum()) else ""
    return re.compile(f"{prefix}{re.escape(term)}{suffix}")


def _guaranteed_fts_phrases(terms: list[str]) -> list[str]:
    """Return FTS phrases guaranteed to exist in segments_bm25_fts for matching rows."""
    phrases: list[str] = []
    for term in terms:
        for match in _TOKEN_RUN.finditer(term):
            run = match.group(0)
            if run[0].isascii() or len(run) >= 2:
                phrase = _bm25_phrase(run)
                if phrase is not None:
                    phrases.append(phrase)
    return phrases


def _fallback_unindexed_matches(
    conn: sqlite3.Connection,
    terms: list[str],
    since: float | None,
    until: float | None,
    seen: set[int],
    limit: int,
    *,
    session_id: int | None = None,
    recording_id: int | None = None,
    match_all: bool = True,
    base_score: float = 0.0,
) -> list[tuple[int, float, float]]:
    """Catch any segments updated via raw SQL outside add_segment (normally 0 rows)."""
    if limit < 1 or not terms:
        return []
    has_missing = conn.execute(
        """SELECT 1 FROM segments s LEFT JOIN segment_bm25 b ON b.segment_id = s.id
        WHERE b.segment_id IS NULL LIMIT 1"""
    ).fetchone()
    if has_missing is None:
        return []
    clauses, params = _scope_filters(since, until, session_id, recording_id)
    where = " AND ".join(["b.segment_id IS NULL", *clauses])
    rows = conn.execute(
        f"""SELECT s.id, r.started_at, s.text FROM segments s
        LEFT JOIN segment_bm25 b ON b.segment_id = s.id
        JOIN recordings r ON r.id = s.recording_id
        WHERE {where} ORDER BY r.started_at, s.id""",
        params,
    )
    matchers = [
        _compile_term_matcher(unicodedata.normalize("NFKC", term).lower()) for term in terms
    ]
    combine = all if match_all else any
    hits: list[tuple[int, float, float]] = []
    for row in rows:
        if row["id"] in seen:
            continue
        haystack = unicodedata.normalize("NFKC", row["text"]).lower()
        if combine(matcher.search(haystack) is not None for matcher in matchers):
            hits.append((row["id"], row["started_at"], base_score))
            seen.add(row["id"])
            if len(hits) >= limit:
                break
    return hits


def _has_single_cjk_run(term: str) -> bool:
    """Return True if term contains a 1-char Japanese run that 2-gram FTS can miss."""
    return any(
        not match.group(0)[0].isascii() and len(match.group(0)) == 1
        for match in _TOKEN_RUN.finditer(term)
    )


def _substring_term_matches(
    conn: sqlite3.Connection,
    terms: list[str],
    *,
    match_all: bool,
    since: float | None,
    until: float | None,
    seen: set[int],
    limit: int,
    base_score: float = 0.0,
    prefilter_expr: str | None = None,
    session_id: int | None = None,
    recording_id: int | None = None,
) -> list[tuple[int, float, float]]:
    """Substring matcher with ASCII word boundaries for 1-char CJK runs or symbols."""
    if limit < 1 or not terms:
        return []
    clauses, params = _scope_filters(since, until, session_id, recording_id)
    if prefilter_expr is not None:
        rows = conn.execute(
            f"""SELECT s.id, r.started_at, s.text, bm25(segments_bm25_fts) AS score
            FROM segments_bm25_fts
            JOIN segments s ON s.id = segments_bm25_fts.rowid
            JOIN recordings r ON r.id = s.recording_id
            WHERE segments_bm25_fts MATCH ?{(" AND " + " AND ".join(clauses)) if clauses else ""}
            ORDER BY score ASC, r.started_at ASC, s.id ASC""",
            (prefilter_expr, *params),
        )
    else:
        where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
        rows = conn.execute(
            f"""SELECT s.id, r.started_at, s.text, 0.0 AS score FROM segments s
            JOIN recordings r ON r.id = s.recording_id
            {where} ORDER BY r.started_at ASC, s.id ASC""",
            params,
        )
    matchers = [_compile_term_matcher(term) for term in terms]
    hits: list[tuple[int, float, float]] = []
    for row in rows:
        if row["id"] in seen:
            continue
        haystack = unicodedata.normalize("NFKC", row["text"]).lower()
        matched = (
            all(matcher.search(haystack) is not None for matcher in matchers)
            if match_all
            else any(matcher.search(haystack) is not None for matcher in matchers)
        )
        if matched:
            hits.append((row["id"], row["started_at"], base_score + float(row["score"])))
            seen.add(row["id"])
            if len(hits) >= limit:
                break
    return hits


def _hit_order(hit: tuple[int, float, float]) -> tuple[float, float, int]:
    segment_id, started_at, score = hit
    return score, order_time(started_at), segment_id


def ranked_segment_matches(
    conn: sqlite3.Connection,
    query: str,
    *,
    limit: int = FTS_CANDIDATES,
    since: float | None = None,
    until: float | None = None,
    session_id: int | None = None,
    recording_id: int | None = None,
) -> list[tuple[int, float, float]]:
    """Japanese 2-gram + alphanumeric word BM25 with multi-term AND -> OR fallback.

    session_id and recording_id narrow the search (AND with since/until) in SQL. Each phase is
    ordered by (score, started_at, segment_id); every OR hit ranks after every AND hit.
    """
    # Validate before the early returns so invalid scopes never degrade to "unscoped".
    _scope_filters(since, until, session_id, recording_id)
    if limit < 1:
        return []
    stripped = clip_query(query)
    if not stripped or "\x00" in stripped:
        return []
    normalized = unicodedata.normalize("NFKC", stripped).lower()
    terms = list(dict.fromkeys(part for part in _QUERY_SPLIT.split(normalized) if part))
    terms = terms[:QUERY_MAX_TERMS]
    term_phrases = [(term, phrase) for term in terms if (phrase := _bm25_phrase(term)) is not None]
    if not term_phrases:
        return _substring_term_matches(
            conn,
            [normalized],
            match_all=True,
            since=since,
            until=until,
            seen=set(),
            limit=limit,
            session_id=session_id,
            recording_id=recording_id,
        )

    time_clauses, time_params = _scope_filters(since, until, session_id, recording_id)
    extra_where = (" AND " + " AND ".join(time_clauses)) if time_clauses else ""
    scope = {
        "since": since,
        "until": until,
        "session_id": session_id,
        "recording_id": recording_id,
    }

    def run_fts(match_expr: str, row_limit: int) -> list[sqlite3.Row]:
        return conn.execute(
            f"""SELECT s.id, r.started_at, bm25(segments_bm25_fts) AS score
            FROM segments_bm25_fts
            JOIN segments s ON s.id = segments_bm25_fts.rowid
            JOIN recordings r ON r.id = s.recording_id
            WHERE segments_bm25_fts MATCH ?{extra_where}
            ORDER BY score ASC, r.started_at ASC, s.id ASC
            LIMIT ?""",
            (match_expr, *time_params, row_limit),
        ).fetchall()

    # AND phase: every retrieval path gathers up to `limit` candidates on its own, so one path
    # filling the cap first cannot hide a better hit of another; then merge, order and cap.
    and_expr = " AND ".join(phrase for _, phrase in term_phrases)
    candidates = [
        (row["id"], row["started_at"], float(row["score"])) for row in run_fts(and_expr, limit)
    ]
    seen = {segment_id for segment_id, _, _ in candidates}
    candidates.extend(
        _fallback_unindexed_matches(
            conn,
            terms,
            since,
            until,
            seen,
            limit,
            match_all=True,
            session_id=session_id,
            recording_id=recording_id,
        )
    )
    # A term with a 1-char CJK run (e.g. "猫", "1月", "A案", "第1回", "東京 駅") can match
    # inside a longer CJK run, where 2-gram indexing emits no 1-char token.
    if any(_has_single_cjk_run(term) for term, _ in term_phrases):
        prefilter_phrases = _guaranteed_fts_phrases(terms)
        candidates.extend(
            _substring_term_matches(
                conn,
                terms,
                match_all=True,
                seen=seen,
                limit=limit,
                base_score=0.0,
                prefilter_expr=" AND ".join(prefilter_phrases) if prefilter_phrases else None,
                **scope,
            )
        )
    results = sorted(candidates, key=_hit_order)[:limit]

    if len(term_phrases) > 1 and len(results) < limit:
        or_items = [
            (term, phrase) for term, phrase in term_phrases if term not in _HIRAGANA_STOPWORDS
        ]
        if or_items:
            # Offset OR scores strictly above AND scores so AND hits always outrank OR hits.
            score_offset = max((score for _, _, score in results), default=0.0) + 1000.0
            results.extend(
                _or_phase(
                    conn,
                    or_items,
                    run_fts,
                    {segment_id for segment_id, _, _ in results},
                    limit - len(results),
                    score_offset,
                    scope,
                )
            )
    return results


def _or_phase(
    conn: sqlite3.Connection,
    or_items: list[tuple[str, str]],
    run_fts: Callable[[str, int], list[sqlite3.Row]],
    exclude: set[int],
    budget: int,
    score_offset: float,
    scope: dict,
) -> list[tuple[int, float, float]]:
    """OR candidates with a guaranteed share of the budget for every term.

    One OR query ranks rows that match several terms first. Each term also gets its own
    candidate query (a substring scan for a term with a 1-char CJK run, which the OR query
    cannot see inside a longer run), so a term matching many rows cannot crowd out another.
    """
    best: dict[int, tuple[int, float, float]] = {}

    def offer(hits: Iterable[tuple[int, float, float]]) -> None:
        for hit in hits:
            current = best.get(hit[0])
            if current is None or _hit_order(hit) < _hit_order(current):
                best[hit[0]] = hit

    def fts_hits(match_expr: str) -> list[tuple[int, float, float]]:
        hits = []
        for row in run_fts(match_expr, budget + len(exclude)):
            if row["id"] not in exclude:
                hits.append((row["id"], row["started_at"], score_offset + float(row["score"])))
                if len(hits) >= budget:
                    break
        return hits

    combined = sorted(fts_hits(" OR ".join(phrase for _, phrase in or_items)), key=_hit_order)
    offer(combined)
    terms = [term for term, _ in or_items]
    offer(
        _fallback_unindexed_matches(
            conn,
            terms,
            scope["since"],
            scope["until"],
            set(exclude),
            budget,
            match_all=False,
            base_score=score_offset,
            session_id=scope["session_id"],
            recording_id=scope["recording_id"],
        )
    )
    per_term: list[list[tuple[int, float, float]]] = []
    for term, phrase in or_items:
        if _has_single_cjk_run(term):
            prefilter = " AND ".join(_guaranteed_fts_phrases([term])) or None
            hits = _substring_term_matches(
                conn,
                [term],
                match_all=True,
                seen=set(exclude),
                limit=budget,
                base_score=score_offset,
                prefilter_expr=prefilter,
                **scope,
            )
        else:
            hits = fts_hits(phrase)
        offer(hits)
        per_term.append(sorted(hits, key=_hit_order))

    # The OR query ranks rows matching several terms first; keep its top half so per-term
    # shares can never push a multi-term match out, then give every term its own share.
    chosen: set[int] = {segment_id for segment_id, _, _ in combined[: budget // 2]}
    share = max(1, (budget - len(chosen)) // len(per_term))
    for hits in per_term:
        taken = 0
        for segment_id, _, _ in hits:
            if taken >= share or len(chosen) >= budget:
                break
            if segment_id not in chosen:
                chosen.add(segment_id)
                taken += 1
    for hit in sorted(best.values(), key=_hit_order):
        if len(chosen) >= budget:
            break
        chosen.add(hit[0])
    return sorted((best[segment_id] for segment_id in chosen), key=_hit_order)[:budget]


@dataclass(frozen=True)
class Status:
    active_sessions: int
    pending_chunks: int
    processing_chunks: int
    failed_chunks: int
    recent_segments: tuple[sqlite3.Row, ...]


def get_status(conn: sqlite3.Connection, recent_limit: int = 5) -> Status:
    counts = conn.execute(
        """SELECT
        (SELECT COUNT(*) FROM sessions WHERE ended_at IS NULL) AS active,
        (SELECT COUNT(*) FROM chunks WHERE state='pending') AS pending,
        (SELECT COUNT(*) FROM chunks WHERE state='processing') AS processing,
        (SELECT COUNT(*) FROM chunks WHERE state='failed') AS failed"""
    ).fetchone()
    return Status(*counts, tuple(recent_segments(conn, recent_limit)))


def recent_segments(conn: sqlite3.Connection, limit: int = 5) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT s.* FROM segments s
        ORDER BY s.absolute_start DESC, s.id DESC LIMIT ?""",
        (max(0, limit),),
    ).fetchall()


def list_recordings(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM recordings ORDER BY started_at DESC, id DESC").fetchall()


def get_recording(conn: sqlite3.Connection, recording_id: int) -> sqlite3.Row | None:
    if not -(2**63) <= recording_id < 2**63:
        return None
    return conn.execute("SELECT * FROM recordings WHERE id=?", (recording_id,)).fetchone()


def recording_segments(conn: sqlite3.Connection, recording_id: int) -> list[sqlite3.Row]:
    if not -(2**63) <= recording_id < 2**63:
        return []
    return conn.execute(
        """SELECT s.* FROM segments s
        WHERE s.recording_id=? ORDER BY s.start_seconds, s.id""",
        (recording_id,),
    ).fetchall()
