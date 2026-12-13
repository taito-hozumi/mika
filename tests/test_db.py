import os
import sqlite3
import stat
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from mika import db


@pytest.fixture
def recording(tmp_path):
    path = tmp_path / "data with spaces" / "mika?#.sqlite3"
    with db.open_db(path) as conn:
        with conn:
            session = db.create_session(conn, 1000)
            recording_id = db.add_recording(conn, session, "example.wav", 1001, 10, "mic")
            chunk = db.add_chunk(conn, recording_id, 0, 5)
        yield conn, session, recording_id, chunk


def test_schema_and_read_only(tmp_path):
    path = tmp_path / "data" / "mika.sqlite3"
    with pytest.raises(sqlite3.OperationalError), db.open_db(path, read_only=True):
        pass
    assert not path.parent.exists()
    with db.open_db(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master")}
        assert {"sessions", "recordings", "chunks", "segments", "segments_fts"} <= names
    with db.open_db(path, read_only=True) as conn, pytest.raises(sqlite3.OperationalError):
        db.create_session(conn, 0)


def test_new_store_is_private_and_existing_modes_are_kept(tmp_path):
    old_umask = os.umask(0o022)
    try:
        path = tmp_path / "new" / "mika.sqlite3"
        with db.open_db(path) as conn:
            with conn:
                db.create_session(conn, 1)
            # The WAL files exist only while a connection is open.
            assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
            for name in ("mika.sqlite3", "mika.sqlite3-wal", "mika.sqlite3-shm"):
                assert stat.S_IMODE((path.parent / name).stat().st_mode) == 0o600

        shared = tmp_path / "shared"
        shared.mkdir(mode=0o755)
        shared.chmod(0o755)
        unrelated = shared / "README"
        unrelated.write_text("keep")
        unrelated.chmod(0o644)
        with db.open_db(shared / "mika.sqlite3"):
            pass
        assert stat.S_IMODE(shared.stat().st_mode) == 0o755
        assert stat.S_IMODE(unrelated.stat().st_mode) == 0o644
        assert unrelated.read_text() == "keep"
    finally:
        os.umask(old_umask)


def test_open_db_preserves_existing_file_mode(tmp_path):
    path = tmp_path / "mika.sqlite3"
    with db.open_db(path):
        pass
    path.chmod(0o640)

    with db.open_db(path):
        pass
    assert stat.S_IMODE(path.stat().st_mode) == 0o640

    with db.open_db(path, read_only=True):
        pass
    assert stat.S_IMODE(path.stat().st_mode) == 0o640


def test_open_db_recreates_a_removed_file_privately_before_sqlite_open(tmp_path, monkeypatch):
    path = tmp_path / "mika.sqlite3"
    connect = sqlite3.connect
    modes = []

    def remove_after_create(target, *, uri):
        modes.append(target.partition("?")[2])
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        if len(modes) == 1:
            path.unlink()
        return connect(target, uri=uri)

    monkeypatch.setattr(db.sqlite3, "connect", remove_after_create)
    with db.open_db(path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
    assert modes == ["mode=rw", "mode=rw"]
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_refuses_unknown_schema(tmp_path):
    path = tmp_path / "future.sqlite3"
    with db.open_db(path) as conn:
        conn.execute("PRAGMA user_version = 99")
    for readonly in (True, False):
        with (
            pytest.raises(sqlite3.OperationalError, match="schema version 99"),
            db.open_db(path, read_only=readonly),
        ):
            pass


def test_concurrent_initialization(tmp_path):
    def inspect(path, barrier):
        barrier.wait(timeout=5)
        with db.open_db(path) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"

    with ThreadPoolExecutor(max_workers=4) as executor:
        for attempt in range(5):
            path = tmp_path / str(attempt) / "mika.sqlite3"
            barrier = Barrier(4)
            futures = [executor.submit(inspect, path, barrier) for _ in range(4)]
            for future in futures:
                future.result(timeout=15)


def test_state_transitions_and_status(recording):
    conn, session, recording_id, chunk = recording
    assert db.get_status(conn) == db.Status(1, 1, 0, 0, ())
    with conn:
        assert db.update_chunk_state(conn, chunk, "pending", "processing")
        assert not db.update_chunk_state(conn, chunk, "pending", "processing")
        assert db.get_status(conn).processing_chunks == 1
        assert db.update_chunk_state(conn, chunk, "processing", "pending")
        assert db.get_status(conn).pending_chunks == 1
        assert db.update_chunk_state(conn, chunk, "pending", "processing")
        assert db.update_chunk_state(conn, chunk, "processing", "failed")
        assert db.get_status(conn).failed_chunks == 1
        assert db.update_chunk_state(conn, chunk, "failed", "pending")
        assert db.update_chunk_state(conn, chunk, "pending", "processing")
        db.add_segment(conn, chunk, 2, 3, "後")
        db.add_segment(conn, chunk, 0, 1, "先")
        assert db.update_chunk_state(conn, chunk, "processing", "done")
        assert db.end_session(conn, session, 1011)
        assert db.end_session(conn, session, 1011)
        assert not db.end_session(conn, session, 1012)
    with pytest.raises(ValueError, match="invalid chunk transition"):
        db.update_chunk_state(conn, chunk, "done", "pending")
    counts = db.get_status(conn, recent_limit=1)
    assert counts == db.Status(0, 0, 0, 0, counts.recent_segments)
    assert [(r["recording_id"], r["text"]) for r in counts.recent_segments] == [
        (recording_id, "後")
    ]


def test_fts_substring_and_trigger_sync(recording):
    conn, _, recording_id, chunk = recording
    with conn:
        segment = db.add_segment(conn, chunk, 0, 1, '青いノートに "合言葉" を書く')
        for query in ["ノートに", "青い", '"合言葉"']:
            assert [r["recording_id"] for r in db.search_segments(conn, query)] == [recording_id]
        assert not db.search_segments(conn, "青い OR 裏口")
        conn.execute("UPDATE segments SET text = ? WHERE id = ?", ("別の合言葉です", segment))
        assert not db.search_segments(conn, "ノートに")
        assert len(db.search_segments(conn, "合言葉")) == 1
        conn.execute("DELETE FROM segments WHERE id = ?", (segment,))
        assert not db.search_segments(conn, "合言葉")


def test_write_rolls_back_state_and_fts_together(recording):
    conn, _, _, chunk = recording
    with pytest.raises(RuntimeError), conn:
        db.update_chunk_state(conn, chunk, "pending", "processing")
        db.add_segment(conn, chunk, 0, 1, "仮の本文")
        raise RuntimeError
    assert db.get_status(conn).pending_chunks == 1
    assert not db.search_segments(conn, "仮の本文")


def test_v4_pragmas_and_query_plans_avoid_temp_btree(recording):
    conn, _, recording_id, chunk = recording
    with conn:
        db.add_segment(conn, chunk, 0, 1, "設計の議論")
    assert conn.execute("PRAGMA cache_size").fetchone()[0] == -4096
    assert conn.execute("PRAGMA journal_size_limit").fetchone()[0] == 4_194_304
    assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000

    recent_plan = " ".join(
        row[3]
        for row in conn.execute(
            "EXPLAIN QUERY PLAN SELECT s.* FROM segments s "
            "ORDER BY s.absolute_start DESC, s.id DESC LIMIT 5"
        )
    )
    assert "TEMP B-TREE" not in recent_plan
    assert "segments_abs_start_idx" in recent_plan

    rec_plan = " ".join(
        row[3]
        for row in conn.execute(
            "EXPLAIN QUERY PLAN SELECT s.* FROM segments s "
            "WHERE s.recording_id=? ORDER BY s.start_seconds, s.id",
            (recording_id,),
        )
    )
    assert "TEMP B-TREE" not in rec_plan
    assert "segments_recording_start_idx" in rec_plan

    pending_plan = " ".join(
        row[3]
        for row in conn.execute(
            "EXPLAIN QUERY PLAN SELECT COUNT(*) FROM chunks WHERE state='pending'"
        )
    )
    assert "chunks_unfinished_idx" in pending_plan or "chunks_state_idx" in pending_plan


def test_segment_bm25_delete_trigger_and_upsert_keep_fts_consistent(tmp_path):
    import sqlite3
    from contextlib import closing

    path = tmp_path / "bm25_sync.sqlite3"
    with db.open_db(path) as conn, conn:
        session = db.create_session(conn, 100)
        rec = db.add_recording(conn, session, "1/mic.wav", 100, 10, "mic")
        chunk = db.add_chunk(conn, rec, 0, 10)
        seg_id = db.add_segment(conn, chunk, 0, 2, "古い設計案です")

    # Even with raw sqlite3 (foreign_keys OFF by default), DELETE must purge segment_bm25 & FTS!
    with closing(sqlite3.connect(path)) as raw, raw:
        raw.execute("DELETE FROM segments WHERE id=?", (seg_id,))
    with db.open_db(path) as conn, conn:
        assert conn.execute("SELECT COUNT(*) FROM segment_bm25").fetchone()[0] == 0
        assert db.ranked_segment_matches(conn, "設計案") == []
        # Upsert over an existing row must replace old tokens cleanly without ghost entries.
        new_id = db.add_segment(conn, chunk, 2, 4, "最初の語句")
        conn.execute(
            """INSERT INTO segment_bm25(segment_id, tokens) VALUES (?, ?)
            ON CONFLICT(segment_id) DO UPDATE SET tokens = excluded.tokens""",
            (new_id, db.tokenize_bm25("別の語句")),
        )
        assert db.ranked_segment_matches(conn, "最初") == []
        assert [r[0] for r in db.ranked_segment_matches(conn, "別の語句")] == [new_id]
        conn.execute("INSERT INTO segments_bm25_fts(segments_bm25_fts) VALUES ('integrity-check')")


def test_open_db_applies_memory_bounding_pragmas(tmp_path) -> None:
    db_path = tmp_path / "mika.sqlite3"
    with db.open_db(db_path) as conn:
        assert conn.execute("PRAGMA cache_size").fetchone()[0] == -4096
        assert conn.execute("PRAGMA mmap_size").fetchone()[0] == 0
        assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2
    with db.open_db(db_path, read_only=True) as conn:
        assert conn.execute("PRAGMA cache_size").fetchone()[0] == -4096
        assert conn.execute("PRAGMA mmap_size").fetchone()[0] == 0
        assert conn.execute("PRAGMA temp_store").fetchone()[0] == 2


def _generation(conn):
    return conn.execute("SELECT embedding_generation FROM index_state").fetchone()[0]


def test_v4_migration_adds_index_state_and_keeps_rows_fts_deleted_at_and_embeddings(tmp_path):
    from legacy_db import create_v4_database

    path, recording_id, segment_id = create_v4_database(tmp_path)
    # Readers never migrate and explain how to.
    with (
        pytest.raises(sqlite3.OperationalError, match="schema version 4.*migrate"),
        db.open_db(path, read_only=True),
    ):
        pass
    with db.open_db(path, create=False) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION == 6
        (hit,) = db.search_segments(conn, "青いノート")
        assert (hit["id"], hit["recording_id"], hit["text"]) == (
            segment_id,
            recording_id,
            "移行前の青いノート",
        )
        assert [row[0] for row in db.ranked_segment_matches(conn, "青い ノート")] == [segment_id]
        assert db.get_recording(conn, recording_id)["deleted_at"] == 200
        assert conn.execute("SELECT segment_id, model, vector FROM segment_embeddings").fetchall()[
            0
        ][:] == (segment_id, "v1", b"\x00\x3c\x00\x00")
        state = db.read_index_state(conn)
        store_id, generation, token, _ = state
        assert len(store_id) == 32 and int(store_id, 16) >= 0 and generation == 0
        assert len(token) == 16 and int(token, 16) >= 0
        triggers = {
            tuple(row)
            for row in conn.execute("SELECT name, tbl_name FROM sqlite_master WHERE type='trigger'")
        }
        assert set(db.GENERATION_TRIGGERS) <= triggers
    # A second writer open is a no-op and keeps the store identity.
    with db.open_db(path, create=False) as conn:
        assert db.read_index_state(conn) == state


def test_v1_legacy_migration_reaches_v6_with_index_state(tmp_path):
    from legacy_db import create_v1_database

    path, recording_id, segment_id = create_v1_database(tmp_path)
    with db.open_db(path, create=False) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
        assert db.read_index_state(conn) is not None
        assert [row[0] for row in db.ranked_segment_matches(conn, "青いノート")] == [segment_id]
        assert db.get_recording(conn, recording_id)["deleted_at"] == 200


def test_new_stores_get_distinct_store_ids(tmp_path):
    ids = set()
    for name in ("a", "b"):
        with db.open_db(tmp_path / name / "mika.sqlite3") as conn:
            ids.add(db.read_index_state(conn)[0])
    assert len(ids) == 2


def test_generation_triggers_track_snapshot_relevant_changes_only(recording):
    conn, session, recording_id, chunk = recording
    with conn:
        segment = db.add_segment(conn, chunk, 0, 1, "設計の議論")
        other_session = db.create_session(conn, 2000)
    start = _generation(conn)

    def bumped(statement, params=()):
        before = _generation(conn)
        with conn:
            conn.execute(statement, params)
        return _generation(conn) > before

    assert bumped("INSERT INTO segment_embeddings VALUES (?, 'm', 'h', x'003c')", (segment,))
    assert _generation(conn) == start + 1
    assert bumped("UPDATE segment_embeddings SET vector = x'0040' WHERE segment_id = ?", (segment,))
    assert bumped("UPDATE segment_embeddings SET model = 'm2' WHERE segment_id = ?", (segment,))
    assert bumped("UPDATE segments SET absolute_start = 5000 WHERE id = ?", (segment,))
    assert bumped("UPDATE recordings SET started_at = 1002 WHERE id = ?", (recording_id,))
    assert bumped(
        "UPDATE recordings SET session_id = ? WHERE id = ?", (other_session, recording_id)
    )
    # Text edits drop the embedding through the existing invalidation trigger.
    assert bumped("UPDATE segments SET text = '別の本文' WHERE id = ?", (segment,))
    assert bumped("INSERT INTO segment_embeddings VALUES (?, 'm', 'h', x'003c')", (segment,))
    assert bumped("DELETE FROM segments WHERE id = ?", (segment,))
    # Deleting a segment bumps on its own, without relying on the embedding cascade.
    with conn:
        bare = db.add_segment(conn, chunk, 2, 3, "埋め込みのない本文")
    assert bumped("DELETE FROM segments WHERE id = ?", (bare,))
    # Changes a snapshot does not store leave the generation alone.
    assert not bumped("UPDATE recordings SET deleted_at = 1 WHERE id = ?", (recording_id,))
    assert not bumped("UPDATE chunks SET state = 'processing' WHERE id = ?", (chunk,))
    assert not bumped("UPDATE recordings SET started_at = started_at WHERE id = ?", (recording_id,))


def test_missing_generation_trigger_makes_index_state_untrusted(recording):
    conn, *_ = recording
    assert db.read_index_state(conn) is not None
    with conn:
        conn.execute("DROP TRIGGER index_state_segment_update")
    assert db.read_index_state(conn) is None
    with conn:
        # Same name on another table is not the trigger readers rely on.
        conn.execute(
            """CREATE TRIGGER index_state_segment_update AFTER UPDATE ON chunks BEGIN
            SELECT 1; END"""
        )
    assert db.read_index_state(conn) is None


def test_writer_open_of_current_store_takes_no_write_lock(tmp_path):
    import time
    from contextlib import closing

    path = tmp_path / "mika.sqlite3"
    with db.open_db(path):
        pass
    with closing(sqlite3.connect(path, isolation_level=None)) as locker:
        locker.execute("BEGIN IMMEDIATE")
        try:
            started = time.monotonic()
            with db.open_db(path, create=False) as conn:
                assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
            assert time.monotonic() - started < 1.0
        finally:
            locker.execute("ROLLBACK")


def test_migration_waits_for_a_brief_write_lock(tmp_path):
    import threading
    import time
    from contextlib import closing

    from legacy_db import create_v4_database

    path, _, segment_id = create_v4_database(tmp_path)
    locked = threading.Event()

    def hold():
        with closing(sqlite3.connect(path, isolation_level=None)) as locker:
            locker.execute("BEGIN IMMEDIATE")
            locked.set()
            time.sleep(0.3)
            locker.execute("ROLLBACK")

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert locked.wait(5)
        with db.open_db(path, create=False) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
            assert conn.execute("SELECT id FROM segments").fetchall()[0][0] == segment_id
    finally:
        thread.join()


def test_migration_retries_transient_busy_and_reraises_other_errors(tmp_path, monkeypatch):
    from contextlib import closing

    from legacy_db import create_v4_database

    path, _, _ = create_v4_database(tmp_path)
    calls = []
    migrate = db._migrate

    def flaky(conn, code):
        calls.append(code)
        if len(calls) == 1:
            error = sqlite3.OperationalError("database is locked")
            error.sqlite_errorcode = code
            raise error
        return migrate(conn)

    # Extended codes such as SQLITE_BUSY_SNAPSHOT (517) count by their primary code.
    for code in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, 517):
        calls.clear()
        monkeypatch.setattr(db, "_migrate", lambda conn, code=code: flaky(conn, code))
        with db.open_db(path, create=False):
            pass
        assert calls == [code, code]
        with closing(sqlite3.connect(path)) as raw, raw:
            raw.execute("PRAGMA user_version = 4")
            raw.execute("DROP TABLE screen_context")
            raw.execute("DROP TABLE context_state")
            raw.execute("DROP TABLE index_state")
            for name, _ in db.GENERATION_TRIGGERS:
                raw.execute(f"DROP TRIGGER {name}")

    def broken(conn):
        error = sqlite3.OperationalError("disk I/O error")
        error.sqlite_errorcode = sqlite3.SQLITE_IOERR
        calls.append("io")
        raise error

    calls.clear()
    monkeypatch.setattr(db, "_migrate", broken)
    with pytest.raises(sqlite3.OperationalError, match="disk I/O"), db.open_db(path, create=False):
        pass
    assert calls == ["io"]


def test_wal_switch_retries_while_a_reader_blocks_it(tmp_path):
    import threading
    import time
    from contextlib import closing

    path = tmp_path / "rollback.sqlite3"
    with db.open_db(path):
        pass
    with closing(sqlite3.connect(path, isolation_level=None)) as raw:
        assert raw.execute("PRAGMA journal_mode = DELETE").fetchone()[0] == "delete"
    reading = threading.Event()

    def read_briefly():
        with closing(sqlite3.connect(path, isolation_level=None)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT COUNT(*) FROM sessions").fetchone()
            reading.set()
            time.sleep(0.3)
            reader.execute("COMMIT")

    thread = threading.Thread(target=read_briefly)
    thread.start()
    try:
        assert reading.wait(5)
        with db.open_db(path, create=False) as conn:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        thread.join()


def test_wal_setup_failure_reports_that_migration_committed(tmp_path, monkeypatch):
    from legacy_db import create_v4_database

    path, _, segment = create_v4_database(tmp_path)

    def fail(*_):
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(db, "_enable_wal", fail)
        with (
            pytest.raises(sqlite3.OperationalError, match="migration completed.*WAL.*Retry"),
            db.open_db(path),
        ):
            pytest.fail("writer opened without WAL")
    with db.open_db(path, read_only=True) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        assert conn.execute("SELECT id FROM segments").fetchone()[0] == segment
    with db.open_db(path) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


@pytest.mark.parametrize(
    "scope", [{"session_id": True}, {"recording_id": 2**63}, {"session_id": -(2**63) - 1}]
)
def test_ranked_matches_reject_invalid_scope_ids(recording, scope):
    conn, *_ = recording
    with pytest.raises(ValueError, match="integer"):
        db.ranked_segment_matches(conn, "設計", **scope)
    with pytest.raises(ValueError, match="integer"):
        db.ranked_segment_matches(conn, "", **scope)


def test_raw_segment_insert_fills_metadata_without_corrupting_fts(recording):
    conn, _, recording_id, chunk = recording
    with conn:
        conn.execute(
            "INSERT INTO segments(chunk_id, start_seconds, end_seconds, text) VALUES (?, 1, 2, ?)",
            (chunk, "外部で書いた議事メモ"),
        )
    row = conn.execute("SELECT id, recording_id, absolute_start FROM segments").fetchone()
    assert (row["recording_id"], row["absolute_start"]) == (recording_id, 1002)
    conn.execute("INSERT INTO segments_fts(segments_fts) VALUES ('integrity-check')")
    assert [hit["id"] for hit in db.search_segments(conn, "議事メモ")] == [row["id"]]
    with conn:
        conn.execute("UPDATE segments SET text = '書き換えた本文' WHERE id = ?", (row["id"],))
        conn.execute("UPDATE segments SET start_seconds = 1.5 WHERE id = ?", (row["id"],))
    conn.execute("INSERT INTO segments_fts(segments_fts) VALUES ('integrity-check')")
    assert db.search_segments(conn, "議事メモ") == []
    assert [hit["id"] for hit in db.search_segments(conn, "書き換えた")] == [row["id"]]
    assert (
        conn.execute("SELECT absolute_start FROM segments WHERE id = ?", (row["id"],)).fetchone()[0]
        == 1002.5
    )


def _state(path):
    with db.open_db(path, read_only=True) as conn:
        return db.read_index_state(conn)


def test_forked_copies_with_equal_generations_get_distinct_tokens(recording, tmp_path):
    import shutil
    from contextlib import closing

    conn, _, recording_id, chunk = recording
    with conn:
        segment = db.add_segment(conn, chunk, 0, 1, "分岐前の本文")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    path = tmp_path / "data with spaces" / "mika?#.sqlite3"
    fork = tmp_path / "fork.sqlite3"
    shutil.copy(path, fork)
    for target in (path, fork):
        with closing(sqlite3.connect(target)) as raw, raw:
            raw.execute("INSERT INTO segment_embeddings VALUES (?, 'm', 'h', x'003c')", (segment,))
    original, forked = _state(path), _state(fork)
    # Same store id and the same number of changes, but different histories.
    assert original[:2] == forked[:2]
    assert original[2] != forked[2]
    assert original != forked


def test_dropping_and_restoring_a_trigger_changes_the_state(recording):
    conn, _, _, chunk = recording
    with conn:
        segment = db.add_segment(conn, chunk, 0, 1, "本文")
        conn.execute("INSERT INTO segment_embeddings VALUES (?, 'm', 'h', x'003c')", (segment,))
    before = db.read_index_state(conn)
    ddl = conn.execute(
        "SELECT sql FROM sqlite_master WHERE name = 'index_state_embedding_update'"
    ).fetchone()[0]
    with conn:
        conn.execute("DROP TRIGGER index_state_embedding_update")
        conn.execute(
            "UPDATE segment_embeddings SET vector = x'0040' WHERE segment_id = ?", (segment,)
        )
        conn.execute(ddl)
    after = db.read_index_state(conn)
    # Generation and token did not move, but the schema did.
    assert after is not None and after[:3] == before[:3]
    assert after[3] != before[3] and after != before


def test_insert_or_replace_bumps_the_generation_with_default_connection_settings(
    recording, tmp_path
):
    from contextlib import closing

    conn, session, recording_id, chunk = recording
    with conn:
        db.add_segment(conn, chunk, 0, 1, "本文")
        other_session = db.create_session(conn, 5000)
    path = tmp_path / "data with spaces" / "mika?#.sqlite3"
    with closing(sqlite3.connect(path)) as raw, raw:
        assert raw.execute("PRAGMA recursive_triggers").fetchone()[0] == 0
        before = raw.execute("SELECT embedding_generation FROM index_state").fetchone()[0]
        # REPLACE deletes the old row without firing delete triggers.
        raw.execute(
            """INSERT OR REPLACE INTO recordings(id, session_id, path, started_at,
                duration_seconds, track) VALUES (?, ?, 'example.wav', 1001, 10, 'mic')""",
            (recording_id, other_session),
        )
        after = raw.execute("SELECT embedding_generation FROM index_state").fetchone()[0]
        assert after > before
        before = after
        raw.execute(
            """INSERT OR REPLACE INTO segments(id, chunk_id, start_seconds, end_seconds, text)
            SELECT id, chunk_id, start_seconds + 1, end_seconds + 1, text FROM segments"""
        )
        assert raw.execute("SELECT embedding_generation FROM index_state").fetchone()[0] > before


def test_recording_start_and_chunk_moves_keep_segment_metadata_current(recording):
    conn, session, recording_id, chunk = recording
    with conn:
        segment = db.add_segment(conn, chunk, 2, 3, "本文")
        other = db.add_recording(conn, session, "other.wav", 3000, 10, "system")
    row = conn.execute("SELECT recording_id, absolute_start FROM segments").fetchone()
    assert tuple(row) == (recording_id, 1003)

    def changed(statement, params):
        before = _generation(conn)
        with conn:
            conn.execute(statement, params)
        row = conn.execute(
            "SELECT recording_id, absolute_start FROM segments WHERE id = ?", (segment,)
        ).fetchone()
        return tuple(row), _generation(conn) > before

    assert changed("UPDATE recordings SET started_at = 1500 WHERE id = ?", (recording_id,)) == (
        (recording_id, 1502),
        True,
    )
    assert changed("UPDATE chunks SET recording_id = ? WHERE id = ?", (other, chunk)) == (
        (other, 3002),
        True,
    )
    # A replaced recording row with a new start recomputes its segments too.
    assert changed(
        """INSERT OR REPLACE INTO recordings(id, session_id, path, started_at,
            duration_seconds, track) VALUES (?, ?, 'other.wav', 4000, 10, 'system')""",
        (other, session),
    ) == ((other, 4002), True)


# The BM25 part of the first v4 release: an older token pattern (no iteration marks), INSERT
# OR REPLACE writes and no trigger removing tokens of deleted segments.
_EARLY_V4_BM25 = (
    "ALTER TABLE segments ADD COLUMN recording_id INTEGER",
    "ALTER TABLE segments ADD COLUMN absolute_start REAL",
    """UPDATE segments SET
        recording_id = (SELECT c.recording_id FROM chunks c WHERE c.id = segments.chunk_id),
        absolute_start = (
            SELECT r.started_at + segments.start_seconds
            FROM chunks c JOIN recordings r ON r.id = c.recording_id
            WHERE c.id = segments.chunk_id
        )""",
    """CREATE TABLE segment_bm25 (
        segment_id INTEGER PRIMARY KEY REFERENCES segments(id) ON DELETE CASCADE,
        tokens TEXT NOT NULL
    )""",
    """CREATE VIRTUAL TABLE segments_bm25_fts USING fts5(
        tokens, content='segment_bm25', content_rowid='segment_id', tokenize='unicode61'
    )""",
    """CREATE TRIGGER segment_bm25_insert AFTER INSERT ON segment_bm25 BEGIN
        INSERT INTO segments_bm25_fts(rowid, tokens) VALUES (new.segment_id, new.tokens);
    END""",
    """CREATE TRIGGER segment_bm25_update AFTER UPDATE ON segment_bm25 BEGIN
        INSERT INTO segments_bm25_fts(segments_bm25_fts, rowid, tokens)
        VALUES ('delete', old.segment_id, old.tokens);
        INSERT INTO segments_bm25_fts(rowid, tokens) VALUES (new.segment_id, new.tokens);
    END""",
    """CREATE TRIGGER segment_bm25_invalidate_update AFTER UPDATE OF id, text ON segments
    WHEN old.id != new.id OR old.text != new.text BEGIN
        DELETE FROM segment_bm25 WHERE segment_id = old.id;
    END""",
)


def test_early_v4_store_gets_current_bm25_tokens_and_triggers(tmp_path):
    from contextlib import closing

    path = tmp_path / "early-v4.sqlite3"
    with closing(sqlite3.connect(path)) as raw, raw:
        for statement in (*db._SCHEMA_V1, *db._MIGRATE_V1_TO_V2, *db._MIGRATE_V2_TO_V3):
            raw.execute(statement)
        raw.execute("INSERT INTO sessions VALUES (1, 100, NULL)")
        raw.execute("INSERT INTO recordings VALUES (1, 1, 'a.wav', 100, 60, 'mic', NULL)")
        raw.execute("INSERT INTO chunks VALUES (1, 1, 0, 60, 'done')")
        raw.execute("INSERT INTO segments VALUES (1, 1, 1, 2, '佐々木さんの議事録')")
        raw.execute("INSERT INTO segments VALUES (2, 1, 3, 4, '消える予定の発言')")
        for statement in _EARLY_V4_BM25:
            raw.execute(statement)
        # Tokens of the early tokenizer, written with REPLACE as that release did.
        raw.execute(
            "INSERT OR REPLACE INTO segment_bm25 VALUES (1, '佐 木 さん んの の議 議事 事録')"
        )
        raw.execute(
            "INSERT OR REPLACE INTO segment_bm25 VALUES (1, '佐 木 さん んの の議 議事 事録')"
        )
        raw.execute(
            "INSERT OR REPLACE INTO segment_bm25 VALUES (2, '消え える 予定 定の の発 発言')"
        )
        raw.execute("PRAGMA user_version = 4")
    with db.open_db(path, create=False) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
        assert conn.execute("SELECT tokens FROM segment_bm25 WHERE segment_id = 1").fetchone()[
            0
        ] == db.tokenize_bm25("佐々木さんの議事録")
        assert [hit[0] for hit in db.ranked_segment_matches(conn, "佐々木")] == [1]
        triggers = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")
        }
        assert {name for name, _ in db._BM25_TRIGGERS} <= triggers
        with conn:
            conn.execute("DELETE FROM segments WHERE id = 2")
        assert conn.execute("SELECT COUNT(*) FROM segment_bm25").fetchone()[0] == 1
        assert db.ranked_segment_matches(conn, "予定") == []
        for table in ("segments_bm25_fts", "segments_fts"):
            conn.execute(f"INSERT INTO {table}({table}, rank) VALUES ('integrity-check', 1)")


def test_queries_with_nul_bytes_return_no_results(recording):
    conn, _, _, chunk = recording
    with conn:
        db.add_segment(conn, chunk, 0, 1, "設計の議論をしました")
    for query in ("設計\x00", "\x00", "設計の\x00議論", "ab\x00"):
        assert db.search_segments(conn, query) == []
        assert db.ranked_segment_matches(conn, query) == []


def test_ranked_query_caps_distinct_normalized_terms(recording):
    conn, _, _, chunk = recording
    terms = [f"t{i}" for i in range(db.QUERY_MAX_TERMS)]
    at_cap = " ".join(terms)
    repeats = "T0 " * db.QUERY_MAX_TERMS
    with conn:
        kept = db.add_segment(conn, chunk, 0, 1, at_cap)
        db.add_segment(conn, chunk, 1, 2, "aftercap")
    expected = db.ranked_segment_matches(conn, at_cap)
    assert [hit[0] for hit in expected] == [kept]
    assert db.ranked_segment_matches(conn, repeats + at_cap + " aftercap") == expected


def test_db_search_clips_query_at_character_limit(recording):
    conn, _, _, chunk = recording
    query = "青" * (db.QUERY_MAX_CHARS - 1) + "空"
    with conn:
        segment = db.add_segment(conn, chunk, 0, 1, query)
        db.add_segment(conn, chunk, 1, 2, "aftercap")
    assert [row["id"] for row in db.search_segments(conn, query + " aftercap")] == [segment]
    assert [hit[0] for hit in db.ranked_segment_matches(conn, query + " aftercap")] == [segment]


def test_or_phase_finds_unindexed_rows_and_keeps_single_cjk_terms(recording):
    conn, _, recording_id, chunk = recording
    with conn:
        pets = [db.add_segment(conn, chunk, i, i + 1, f"ペット の 話 {i}") for i in range(5)]
        cat = db.add_segment(conn, chunk, 9, 10, "黒猫がいました")
        # Written outside add_segment: no BM25 row yet.
        conn.execute(
            "INSERT INTO segments(chunk_id, start_seconds, end_seconds, text) VALUES (?, 7, 8, ?)",
            (chunk, "予算の相談"),
        )
    raw_id = conn.execute("SELECT id FROM segments WHERE text = '予算の相談'").fetchone()[0]
    # AND finds nothing; the OR phase must still see the unsynced row.
    assert [hit[0] for hit in db.ranked_segment_matches(conn, "設計 予算")] == [raw_id]
    # The 1-char term is not starved by the other term filling the OR budget.
    found = [hit[0] for hit in db.ranked_segment_matches(conn, "猫 ペット", limit=3)]
    assert cat in found and len(found) == 3 and set(found) <= {cat, *pets}
    # Scope filters apply to the OR fallbacks as well.
    assert db.ranked_segment_matches(conn, "設計 予算", recording_id=recording_id + 1) == []
    assert db.ranked_segment_matches(conn, "猫 ペット", since=10**6) == []


def test_and_phase_results_are_ordered_by_score_time_and_id(recording):
    conn, _, _, chunk = recording
    with conn:
        long_text = "東京 駅 " + " ".join(f"話題{i}番" for i in range(60))
        db.add_segment(conn, chunk, 0, 1, long_text)
        db.add_segment(conn, chunk, 2, 3, "東京駅")
        db.add_segment(conn, chunk, 4, 5, "東京駅で待ち合わせ")
        db.add_segment(conn, chunk, 6, 7, "東京 駅")
        # Not yet in the BM25 index: found by the fallback with the weakest score.
        conn.execute(
            "INSERT INTO segments(chunk_id, start_seconds, end_seconds, text) VALUES (?, 8, 9, ?)",
            (chunk, "東京 駅 生"),
        )
    hits = db.ranked_segment_matches(conn, "東京 駅")
    # FTS, unindexed and 1-char substring hits are merged, not concatenated.
    assert len(hits) == 5
    assert hits == sorted(hits, key=lambda hit: (hit[2], hit[1], hit[0]))


def _segment_meta(conn):
    return [
        tuple(row)
        for row in conn.execute("SELECT id, recording_id, absolute_start FROM segments ORDER BY id")
    ]


def test_v4_migration_recomputes_segment_metadata_that_v4_left_stale(tmp_path):
    from legacy_db import create_v4_database

    path, recording_id, segment_id = create_v4_database(tmp_path)
    with sqlite3.connect(path) as raw:
        session = raw.execute("SELECT session_id FROM recordings").fetchone()[0]
        other = raw.execute(
            """INSERT INTO recordings(session_id, path, started_at, duration_seconds, track)
            VALUES (?, 'other.wav', 3000, 10, 'system')""",
            (session,),
        ).lastrowid
        chunk = raw.execute("INSERT INTO chunks VALUES (NULL, ?, 0, 5, 'done')", (other,)).lastrowid
        moved = raw.execute(
            "INSERT INTO segments(chunk_id, start_seconds, end_seconds, text) "
            "VALUES (?, 4, 5, '移動する発言')",
            (chunk,),
        ).lastrowid
        # v4 had no triggers for these: the segments keep the old copies.
        raw.execute("UPDATE chunks SET recording_id = ? WHERE id = ?", (recording_id, chunk))
        raw.execute("UPDATE recordings SET started_at = 500 WHERE id = ?", (recording_id,))
        assert raw.execute(
            "SELECT recording_id, absolute_start FROM segments WHERE id = ?", (moved,)
        ).fetchone() == (other, 3004)
        assert raw.execute(
            "SELECT absolute_start FROM segments WHERE id = ?", (segment_id,)
        ).fetchone() == (102,)
    with db.open_db(path, create=False) as conn:
        assert _segment_meta(conn) == [(segment_id, recording_id, 502), (moved, recording_id, 504)]
        assert [hit[0] for hit in db.ranked_segment_matches(conn, "発言", since=503)] == [moved]


# The schema of the unreleased intermediate v5 build, on top of v4: index_state without a
# generation token, fewer generation triggers, no model index and the early BM25 triggers.
_INTERMEDIATE_V5 = (
    "DROP TRIGGER segments_update",
    """CREATE TRIGGER segments_update AFTER UPDATE OF id, text ON segments BEGIN
        INSERT INTO segments_fts(segments_fts, rowid, text)
        VALUES ('delete', old.id, old.text);
        INSERT INTO segments_fts(rowid, text) VALUES (new.id, new.text);
    END""",
    """CREATE TABLE index_state (
        id INTEGER PRIMARY KEY CHECK (id = 1),
        store_id TEXT NOT NULL,
        embedding_generation INTEGER NOT NULL
    )""",
    "INSERT INTO index_state(id, store_id, embedding_generation) "
    "VALUES (1, lower(hex(randomblob(16))), 0)",
    """CREATE TRIGGER index_state_embedding_insert AFTER INSERT ON segment_embeddings BEGIN
        UPDATE index_state SET embedding_generation = embedding_generation + 1 WHERE id = 1;
    END""",
    """CREATE TRIGGER index_state_embedding_update AFTER UPDATE ON segment_embeddings BEGIN
        UPDATE index_state SET embedding_generation = embedding_generation + 1 WHERE id = 1;
    END""",
    """CREATE TRIGGER index_state_embedding_delete AFTER DELETE ON segment_embeddings BEGIN
        UPDATE index_state SET embedding_generation = embedding_generation + 1 WHERE id = 1;
    END""",
    """CREATE TRIGGER index_state_segment_update AFTER UPDATE OF id, recording_id, absolute_start
    ON segments WHEN old.id IS NOT new.id OR old.recording_id IS NOT new.recording_id
        OR old.absolute_start IS NOT new.absolute_start BEGIN
        UPDATE index_state SET embedding_generation = embedding_generation + 1 WHERE id = 1;
    END""",
    """CREATE TRIGGER index_state_recording_update AFTER UPDATE OF id, session_id, started_at
    ON recordings WHEN old.id IS NOT new.id OR old.session_id IS NOT new.session_id
        OR old.started_at IS NOT new.started_at BEGIN
        UPDATE index_state SET embedding_generation = embedding_generation + 1 WHERE id = 1;
    END""",
    """CREATE TRIGGER index_state_recording_delete AFTER DELETE ON recordings BEGIN
        UPDATE index_state SET embedding_generation = embedding_generation + 1 WHERE id = 1;
    END""",
)


def test_intermediate_v5_store_is_completed_on_writer_open(tmp_path):
    from contextlib import closing

    path = tmp_path / "intermediate-v5.sqlite3"
    with closing(sqlite3.connect(path)) as raw, raw:
        for statement in (*db._SCHEMA_V1, *db._MIGRATE_V1_TO_V2, *db._MIGRATE_V2_TO_V3):
            raw.execute(statement)
        raw.execute("INSERT INTO sessions VALUES (1, 100, NULL)")
        raw.execute("INSERT INTO recordings VALUES (1, 1, 'a.wav', 100, 60, 'mic', NULL)")
        raw.execute("INSERT INTO recordings VALUES (2, 1, 'b.wav', 200, 60, 'system', NULL)")
        raw.execute("INSERT INTO chunks VALUES (1, 1, 0, 60, 'done')")
        raw.execute("INSERT INTO chunks VALUES (2, 2, 0, 30, 'done')")
        raw.execute("INSERT INTO segments VALUES (1, 1, 1, 2, '佐々木さんの議事録')")
        raw.execute("INSERT INTO segments VALUES (2, 2, 3, 4, '移動する発言')")
        for statement in _EARLY_V4_BM25:
            raw.execute(statement)
        raw.execute("INSERT INTO segment_bm25 VALUES (1, '佐 木 さん んの の議 議事 事録')")
        raw.execute("INSERT INTO segment_bm25 VALUES (2, '移動 動す する る発 発言')")
        for statement in _INTERMEDIATE_V5:
            raw.execute(statement)
        raw.execute("INSERT INTO segment_embeddings VALUES (1, 'm', 'h', x'003c')")
        # The intermediate build did not follow chunk moves or recording start changes.
        raw.execute("UPDATE chunks SET recording_id = 1 WHERE id = 2")
        raw.execute("UPDATE recordings SET started_at = 150 WHERE id = 1")
        raw.execute("PRAGMA user_version = 5")
    with pytest.raises(sqlite3.OperationalError, match="schema version 5.*migrate"):
        with db.open_db(path, read_only=True):
            pass
    with closing(sqlite3.connect(path)) as raw:
        assert db.read_index_state(raw) is None
    with db.open_db(path, create=False) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
        state = db.read_index_state(conn)
        assert state is not None and len(state[2]) == 16
        names = {
            tuple(row)
            for row in conn.execute("SELECT name, tbl_name FROM sqlite_master WHERE type='trigger'")
        }
        assert set(db.GENERATION_TRIGGERS) <= names
        assert {(name, "segment_bm25") for name in ("segment_bm25_delete",)} <= names
        assert conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'segment_embeddings_model_idx'"
        ).fetchone()
        assert _segment_meta(conn) == [(1, 1, 151), (2, 1, 153)]
        assert conn.execute("SELECT tokens FROM segment_bm25 WHERE segment_id = 1").fetchone()[
            0
        ] == db.tokenize_bm25("佐々木さんの議事録")
        assert [hit[0] for hit in db.ranked_segment_matches(conn, "佐々木")] == [1]
        for table in ("segments_bm25_fts", "segments_fts"):
            conn.execute(f"INSERT INTO {table}({table}, rank) VALUES ('integrity-check', 1)")
        assert conn.execute("SELECT model FROM segment_embeddings").fetchall()[0][0] == "m"
        # Triggers of the completed schema keep the copies current from now on.
        with conn:
            conn.execute("UPDATE recordings SET started_at = 1000 WHERE id = 1")
        assert _segment_meta(conn) == [(1, 1, 1001), (2, 1, 1003)]
    # The store is complete: the next writer open changes nothing.
    with db.open_db(path, create=False) as conn:
        assert not db._v5_incomplete(conn)
        before = db.read_index_state(conn)
    with db.open_db(path, create=False) as conn:
        assert db.read_index_state(conn) == before


def test_worker_lock_is_shared_through_a_symlinked_db_path(tmp_path):
    real = tmp_path / "data" / "mika.sqlite3"
    with db.open_db(real):
        pass
    alias = tmp_path / "alias.sqlite3"
    alias.symlink_to(real)
    with db.worker_lock(alias) as first:
        assert first is True
        with db.worker_lock(real) as second:
            assert second is False
    assert not (tmp_path / "alias.sqlite3.worker.lock").exists()


def test_worker_lock_refuses_a_non_regular_lock_path_with_oserror(tmp_path):
    path = tmp_path / "mika.sqlite3"
    with db.open_db(path):
        pass
    os.mkfifo(path.with_name(path.name + ".worker.lock"))
    with pytest.raises(OSError, match="regular file"), db.worker_lock(path):
        pass


def test_and_phase_keeps_the_best_substring_hit_when_fts_fills_the_cap(recording):
    conn, _, _, chunk = recording
    filler = "東京 駅 " + " ".join(f"話題{j}番" for j in range(20))
    with conn:
        for i in range(db.FTS_CANDIDATES + 10):
            db.add_segment(conn, chunk, 0, 1, filler)
        for i in range(2000):
            db.add_segment(conn, chunk, 2, 3, f"別の話題{i}")
        # Found only by the 1-char CJK substring path: "駅" is inside the run "東京駅".
        short = db.add_segment(conn, chunk, 4, 5, "東京駅")
    hits = db.ranked_segment_matches(conn, "東京 駅")
    assert len(hits) == db.FTS_CANDIDATES
    assert hits[0][0] == short
    assert hits == sorted(hits, key=lambda hit: (hit[2], hit[1], hit[0]))


def test_or_phase_gives_every_single_cjk_term_its_own_budget(recording):
    conn, _, _, chunk = recording
    with conn:
        cats = [db.add_segment(conn, chunk, 0, 1, f"黒猫{i}") for i in range(db.FTS_CANDIDATES + 1)]
        dogs = [db.add_segment(conn, chunk, 2, 3, f"子犬{i}") for i in range(3)]
    found = [hit[0] for hit in db.ranked_segment_matches(conn, "猫 犬")]
    assert len(found) == db.FTS_CANDIDATES
    assert set(dogs) <= set(found) and set(found) <= {*cats, *dogs}


def test_or_phase_keeps_rows_that_match_several_terms(tmp_path):
    """Per-term shares must not push the best multi-term OR match out of the candidates."""
    path = tmp_path / "or.sqlite3"
    terms = ["予算", "設計", "日程", "担当", "納期"]
    with db.open_db(path) as conn, conn:
        session = db.create_session(conn, 0)
        recording = db.add_recording(conn, session, "mic.wav", 0, 100000, "mic")
        seconds = 0
        texts = [f"{term}の話{index}" for term in terms for index in range(50)]
        texts.append("予算と設計と日程と担当を決めた")
        texts.extend(f"無関係な発言{index}" for index in range(400))
        for text in texts:
            chunk = db.add_chunk(conn, recording, seconds, seconds + 1)
            db.add_segment(conn, chunk, seconds, seconds + 1, text)
            seconds += 1
    with db.open_db(path, read_only=True) as conn:
        hits = db.ranked_segment_matches(conn, " ".join(terms))
        rows = {row["id"]: row["text"] for row in conn.execute("SELECT id, text FROM segments")}
    ranked = [rows[segment_id] for segment_id, _, _ in hits]
    assert ranked[0] == "予算と設計と日程と担当を決めた"
    for term in terms:
        assert any(text.startswith(term) for text in ranked)
