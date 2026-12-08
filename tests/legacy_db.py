"""Create a synthetic transcript using the original database schema."""

from contextlib import closing
from sqlite3 import Row, connect

from mika import db


def create_v1_database(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    with closing(connect(path)) as conn, conn:
        for statement in db._SCHEMA_V1:
            conn.execute(statement)
        conn.execute("PRAGMA user_version = 1")
        session = db.create_session(conn, 100)
        recording = db.add_recording(conn, session, "legacy.wav", 100, 10, "mic")
        chunk = db.add_chunk(conn, recording, 0, 10)
        segment = db.add_segment(conn, chunk, 2, 3, "移行前の青いノート")
        conn.execute("UPDATE recordings SET deleted_at=200 WHERE id=?", (recording,))
    return path, recording, segment


def create_v4_database(tmp_path):
    """Create a v4 store (the schema before index_state) with a segment and an embedding."""
    path = tmp_path / "v4.sqlite3"
    with closing(connect(path)) as conn, conn:
        conn.row_factory = Row
        for statements in (
            db._SCHEMA_V1,
            db._MIGRATE_V1_TO_V2,
            db._MIGRATE_V2_TO_V3,
            db._MIGRATE_V3_TO_V4,
        ):
            for statement in statements:
                conn.execute(statement)
        db._migrate_v3_to_v4_data(conn)
        conn.execute("PRAGMA user_version = 4")
        session = db.create_session(conn, 100)
        recording = db.add_recording(conn, session, "v4.wav", 100, 10, "mic")
        chunk = db.add_chunk(conn, recording, 0, 10)
        segment = db.add_segment(conn, chunk, 2, 3, "移行前の青いノート")
        conn.execute(
            "INSERT INTO segment_embeddings VALUES (?, 'v1', 'h', ?)",
            (segment, b"\x00\x3c\x00\x00"),
        )
        conn.execute("UPDATE recordings SET deleted_at=200 WHERE id=?", (recording,))
    return path, recording, segment
