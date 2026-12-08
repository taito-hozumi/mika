import hashlib
import logging
import os
import random
import shutil
import sqlite3
import stat
import struct
from contextlib import closing
from dataclasses import replace

import pytest

from mika import db, search, vector_snapshot
from mika.config import Asr, Search, Vad, load_config
from mika.embeddings import pack_fp16, text_hash, unit_vector
from mika.search import TranscriptSearch
from mika.transcription import TranscriptionWorker
from mika.vector_snapshot import Snapshot, SnapshotError

MODEL = "synthetic-model"


def _random_store(path, *, dim, count, seed, ties=True):
    """Synthetic store: two sessions, three recordings, random vectors and shared ties."""
    rng = random.Random(seed)
    with db.open_db(path) as conn, conn:
        sessions = [db.create_session(conn, 1000), db.create_session(conn, 5000)]
        recordings = [
            db.add_recording(conn, sessions[0], "1/mic.wav", 1000, 4000, "mic"),
            db.add_recording(conn, sessions[0], "1/system.wav", 1000, 4000, "system"),
            db.add_recording(conn, sessions[1], "2/mic.wav", 5000, 4000, "mic"),
        ]
        chunks = [db.add_chunk(conn, recording, 0, 4000) for recording in recordings]
        shared = pack_fp16(unit_vector([rng.gauss(0, 1) for _ in range(dim)]))
        for index in range(count):
            chunk = rng.choice(chunks)
            start = rng.uniform(0, 3990)
            segment = db.add_segment(conn, chunk, start, start + 1, f"発話{index}")
            blob = (
                shared
                if ties and index % 37 == 0
                else pack_fp16(unit_vector([rng.gauss(0, 1) for _ in range(dim)]))
            )
            conn.execute(
                "INSERT INTO segment_embeddings VALUES (?, ?, ?, ?)",
                (segment, MODEL, text_hash(f"発話{index}"), blob),
            )
    queries = [unit_vector([rng.gauss(0, 1) for _ in range(dim)]) for _ in range(4)]
    queries.append(tuple(value for value in struct.unpack(f"<{dim}e", shared)))
    return sessions, recordings, queries


def _build(path):
    with db.open_db(path, create=False) as conn:
        return vector_snapshot.build_snapshot(conn, path.parent, MODEL)


SCOPES = [
    {},
    {"since": 1500.0},
    {"until": 3000.0},
    {"since": 2000.0, "until": 6000.0},
    {"since": 9999.0},
    {"session_id": 2},
    {"recording_id": 2},
    {"recording_id": 3, "since": 5500.0, "until": 8000.0},
    {"session_id": 1, "recording_id": 3},
    {"since": 1000.0 + 3990.0, "until": 1000.0 + 3990.0},
]


@pytest.mark.parametrize("dim,use_accelerate", [(256, True), (64, True), (8, True), (64, False)])
def test_snapshot_and_sqlite_scan_return_identical_matches(
    tmp_path, monkeypatch, dim, use_accelerate
):
    path = tmp_path / "store.sqlite3"
    _, _, queries = _random_store(path, dim=dim, count=2600, seed=dim)
    if not use_accelerate:
        monkeypatch.setattr(search, "_get_accelerate", lambda: None)
    monkeypatch.setattr(search, "VECTOR_CANDIDATES", 40)
    assert _build(path) == vector_snapshot.snapshot_path(tmp_path, MODEL)
    snapshot = Snapshot(tmp_path, MODEL)
    try:
        with db.open_db(path, read_only=True) as conn:
            conn.execute("BEGIN")
            assert snapshot.matches(db.read_index_state(conn))
            for scope in SCOPES:
                sql = search._vector_matches_many(conn, MODEL, queries, **scope)
                mapped = search._vector_matches_many(
                    conn, MODEL, queries, snapshot=snapshot, **scope
                )
                assert mapped == sql, scope
                # One query at a time gives the same lists as the batched pass.
                assert [search._vector_matches(conn, MODEL, q, **scope) for q in queries] == sql
                if not scope:
                    assert all(len(found) == 40 for found in sql)
                    # The tied vector shares one score; ties order by (started_at, segment_id).
                    tied = [m for m in sql[-1] if m[2] == sql[-1][0][2]]
                    assert len(tied) > 1 and tied == sorted(tied, key=lambda m: (m[1], m[0]))
    finally:
        snapshot.close()


def test_snapshot_rows_sorted_with_null_starts_first_and_filters_match_sql(tmp_path):
    path = tmp_path / "store.sqlite3"
    _random_store(path, dim=16, count=300, seed=3, ties=False)
    with db.open_db(path, create=False) as conn, conn:
        conn.execute("UPDATE segments SET absolute_start = NULL WHERE id IN (5, 9, 200)")
        # A segment without a recording is invisible to the scan and the snapshot alike.
        conn.execute("UPDATE segments SET recording_id = NULL WHERE id = 7")
    _build(path)
    snapshot = Snapshot(tmp_path, MODEL)
    try:
        assert snapshot.count == 299 and snapshot.null_count == 3
        assert sorted(snapshot.ids[:3]) == [5, 9, 200]
        starts = list(snapshot.starts[3:])
        assert starts == sorted(starts)
        assert snapshot.slice_range(None, None) == (0, 299)
        assert snapshot.slice_range(None, 10**9) == (3, 299)
        assert snapshot.slice_range(10**9, None) == (299, 299)
        query = unit_vector([1.0] * 16)
        with db.open_db(path, read_only=True) as conn:
            conn.execute("BEGIN")
            for scope in SCOPES:
                assert search._vector_matches_many(
                    conn, MODEL, [query], snapshot=snapshot, **scope
                ) == search._vector_matches_many(conn, MODEL, [query], **scope), scope
    finally:
        snapshot.close()


def test_transcript_search_uses_fresh_snapshot_and_falls_back_when_stale(tmp_path):
    path = tmp_path / "store.sqlite3"
    _, _, queries = _random_store(path, dim=32, count=400, seed=5)
    query = queries[0]

    class Embedder:
        def embed_query(self, _):
            return query

    with TranscriptSearch(path, MODEL, lambda _: Embedder()) as transcripts:
        expected = transcripts.search_recordings("無関係", limit=50)
        assert transcripts._snapshot is None
        _build(path)
        assert transcripts.search_recordings("無関係", limit=50) == expected
        mapped = transcripts._snapshot
        assert mapped is not None and mapped.count == 400

        # Any embedding change bumps the generation: the stale mapping is dropped.
        with db.open_db(path, create=False) as conn, conn:
            conn.execute(
                "DELETE FROM segment_embeddings WHERE segment_id = ?",
                (expected.segments[0].segment_id,),
            )
        changed = transcripts.search_recordings("無関係", limit=50)
        assert transcripts._snapshot is None
        assert changed.segments[0].segment_id != expected.segments[0].segment_id
        # The old file is not retried until the writer publishes a new one.
        assert transcripts.search_recordings("無関係", limit=50) == changed
        assert transcripts._snapshot is None
        _build(path)
        assert transcripts.search_recordings("無関係", limit=50) == changed
        assert transcripts._snapshot is not None

        # A dropped generation trigger means the snapshot cannot be trusted.
        with db.open_db(path, create=False) as conn, conn:
            conn.execute("DROP TRIGGER index_state_recording_delete")
        assert transcripts.search_recordings("無関係", limit=50) == changed
        assert transcripts._snapshot is None
    transcripts.close()


def test_store_swap_and_model_switch_disable_the_snapshot(tmp_path):
    path = tmp_path / "store.sqlite3"
    _, _, queries = _random_store(path, dim=16, count=100, seed=9)
    _build(path)
    snapshot_file = vector_snapshot.snapshot_path(tmp_path, MODEL)

    other_dir = tmp_path / "other"
    other_dir.mkdir()
    other = other_dir / "store.sqlite3"
    _random_store(other, dim=16, count=100, seed=9)
    # Same rows and generation, but a different store identity.
    shutil.copy(other, path)
    for suffix in ("-wal", "-shm"):
        (tmp_path / ("store.sqlite3" + suffix)).unlink(missing_ok=True)
    with db.open_db(path, read_only=True) as conn:
        state = db.read_index_state(conn)
    assert vector_snapshot.read_header(tmp_path, MODEL)[1] == state[1]
    assert vector_snapshot.read_header(tmp_path, MODEL) != state

    class Embedder:
        def embed_query(self, _):
            return queries[0]

    with TranscriptSearch(path, MODEL, lambda _: Embedder()) as transcripts:
        transcripts.search_recordings("無関係")
        assert transcripts._snapshot is None

    # A file written for one model is never read for another.
    renamed = vector_snapshot.snapshot_path(tmp_path, "other-model")
    os.replace(snapshot_file, renamed)
    with pytest.raises(SnapshotError, match="different model"):
        Snapshot(tmp_path, "other-model")


def _resign(raw):
    """Recompute the payload digest so only the semantic checks can reject the file."""
    fields = list(vector_snapshot._HEADER.unpack_from(raw))
    fields[-1] = hashlib.sha256(raw[vector_snapshot.HEADER_SIZE :]).digest()
    raw[: vector_snapshot._HEADER.size] = vector_snapshot._HEADER.pack(*fields)


def _rewrite(path, mutate, *, resign=True):
    """Apply mutate(raw, snapshot) to the file bytes, optionally re-signing the payload."""
    raw = bytearray(path.read_bytes())
    snapshot = Snapshot(path.parent.parent, MODEL)
    try:
        mutate(raw, snapshot)
    finally:
        snapshot.close()
    if resign:
        _resign(raw)
    path.write_bytes(bytes(raw))


def _flip_first_vector_value(path, value, *, resign=True):
    def mutate(raw, snapshot):
        offset = len(raw) - len(snapshot.matrix)
        raw[offset : offset + 2] = struct.pack("<e", value)

    _rewrite(path, mutate, resign=resign)


def test_corrupt_truncated_or_unsafe_snapshot_falls_back(tmp_path, caplog):
    path = tmp_path / "store.sqlite3"
    _, _, queries = _random_store(path, dim=16, count=120, seed=11)
    snapshot_file = _build(path)
    assert stat.S_IMODE(snapshot_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(snapshot_file.parent.stat().st_mode) == 0o700

    class Embedder:
        def embed_query(self, _):
            return queries[1]

    with TranscriptSearch(path, MODEL) as plain:
        expected = [hit.segment_id for hit in plain.search_recordings("x").segments]
    with TranscriptSearch(path, MODEL, lambda _: Embedder()) as reference:
        expected = reference.search_recordings("無関係", limit=50)

    _flip_first_vector_value(snapshot_file, float("inf"))
    with pytest.raises(SnapshotError, match="non-finite"):
        Snapshot(tmp_path, MODEL)
    with (
        caplog.at_level(logging.WARNING),
        TranscriptSearch(path, MODEL, lambda _: Embedder()) as transcripts,
    ):
        assert transcripts.search_recordings("無関係", limit=50) == expected
        assert transcripts._snapshot is None
        assert "Vector snapshot disabled" in caplog.text
        caplog.clear()
        # The rejected file is remembered instead of being re-scanned on every search.
        assert transcripts.search_recordings("無関係", limit=50) == expected
        assert "Vector snapshot disabled" not in caplog.text

    _build(path)
    with open(snapshot_file, "r+b") as handle:
        handle.truncate(snapshot_file.stat().st_size - 2)
    with pytest.raises(SnapshotError, match="size"):
        Snapshot(tmp_path, MODEL)

    # A snapshot truncated in place after mapping is detected before use.
    _build(path)
    with TranscriptSearch(path, MODEL, lambda _: Embedder()) as transcripts:
        assert transcripts.search_recordings("無関係", limit=50) == expected
        assert transcripts._snapshot is not None
        with open(snapshot_file, "r+b") as handle:
            handle.truncate(10)
        assert not transcripts._snapshot.intact()
        assert transcripts.search_recordings("無関係", limit=50) == expected
        assert transcripts._snapshot is None

    # Symlinked files and directories are refused by readers and writers.
    snapshot_file.unlink()
    target = tmp_path / "elsewhere.bin"
    target.write_bytes(b"")
    snapshot_file.symlink_to(target)
    with pytest.raises(SnapshotError):
        Snapshot(tmp_path, MODEL)
    with pytest.raises(SnapshotError, match="non-regular"):
        _build(path)
    assert target.read_bytes() == b""

    index_dir = snapshot_file.parent
    shutil.rmtree(index_dir)
    real = tmp_path / "real-index"
    real.mkdir()
    index_dir.symlink_to(real, target_is_directory=True)
    with pytest.raises(SnapshotError, match="symlinked"):
        _build(path)
    with pytest.raises(SnapshotError, match="symlinked"):
        Snapshot(tmp_path, MODEL)
    assert list(real.iterdir()) == []
    with TranscriptSearch(path, MODEL, lambda _: Embedder()) as transcripts:
        assert transcripts.search_recordings("無関係", limit=50) == expected


def test_builder_skips_nonfinite_and_odd_dimension_rows_and_refuses_legacy_json(tmp_path):
    path = tmp_path / "store.sqlite3"
    _random_store(path, dim=8, count=20, seed=13, ties=False)
    with db.open_db(path, create=False) as conn, conn:
        conn.execute(
            "UPDATE segment_embeddings SET vector = ? WHERE segment_id = 1",
            (struct.pack("<8e", float("nan"), *([0.0] * 7)),),
        )
        conn.execute(
            "UPDATE segment_embeddings SET vector = ? WHERE segment_id = 2",
            (pack_fp16((1.0, 0.0, 0.0, 0.0)),),
        )
    _build(path)
    snapshot = Snapshot(tmp_path, MODEL)
    try:
        assert snapshot.dim == 8 and snapshot.count == 18
        assert {1, 2}.isdisjoint(snapshot.ids)
    finally:
        snapshot.close()

    with db.open_db(path, create=False) as conn, conn:
        conn.execute("UPDATE segment_embeddings SET vector = '[1, 0]' WHERE segment_id = 3")
    with db.open_db(path, create=False) as conn:
        assert vector_snapshot.build_snapshot(conn, tmp_path, MODEL) is None


def test_out_of_range_rows_fail_closed(tmp_path, caplog):
    path = tmp_path / "store.sqlite3"
    _random_store(path, dim=8, count=10, seed=17, ties=False)
    _build(path)
    snapshot = Snapshot(tmp_path, MODEL)
    try:
        resolve = search._snapshot_resolver(
            snapshot, unit_vector([1.0] * 8), struct.Struct("<8e").unpack
        )
        with caplog.at_level(logging.WARNING):
            for index in (-1, -10, snapshot.count, 2**63, True):
                assert resolve(index) is None
        assert "out-of-range" in caplog.text
        assert resolve(snapshot.count - 1)[2] == snapshot.ids[snapshot.count - 1]
        with pytest.raises(IndexError):
            snapshot.row(-1)
        with pytest.raises(IndexError):
            snapshot.row(snapshot.count)

        collector = search._Collector(unit_vector([1.0] * 8), 3, resolve)
        assert collector.offer(0.5, 0.6, -1)
        assert collector.offer(0.4, 0.5, 0)
        found = collector.finish()
        expected = [snapshot.ids[0]] if resolve(0)[0] > 0 else []
        assert [segment_id for segment_id, _, _ in found] == expected
    finally:
        snapshot.close()
    snapshot.close()


def test_close_is_idempotent_and_unmaps(tmp_path):
    path = tmp_path / "store.sqlite3"
    _, _, queries = _random_store(path, dim=8, count=30, seed=19)
    _build(path)
    closed = []

    class Embedder:
        def embed_query(self, _):
            return queries[0]

        def close(self):
            closed.append(True)

    transcripts = TranscriptSearch(path, MODEL, lambda _: Embedder())
    assert transcripts.search_recordings("無関係").segments
    snapshot = transcripts._snapshot
    assert snapshot is not None
    transcripts.close()
    transcripts.close()
    assert closed == [True]
    assert transcripts._snapshot is None and snapshot._mmap is None
    with pytest.raises(ValueError):
        snapshot.matrix.tobytes()


@pytest.fixture
def worker_store(tmp_path):
    model_path = tmp_path / "fake-asr"
    model_path.mkdir()
    config = replace(
        load_config(),
        asr=Asr(model_path=str(model_path)),
        vad=Vad(enabled=False),
        search=Search(embedding_model=MODEL),
    )
    with db.open_db(config.db_path) as conn, conn:
        session = db.create_session(conn, 100)
        recording = db.add_recording(conn, session, "mic.wav", 100, 60, "mic")
        chunk = db.add_chunk(conn, recording, 0, 60)
        for second in range(5):
            db.add_segment(conn, chunk, second, second + 1, f"本文{second}")
        assert db.update_chunk_state(conn, chunk, "pending", "processing")
        assert db.update_chunk_state(conn, chunk, "processing", "done")
    return config, chunk


class _Embedder:
    def embed(self, text):
        return (1.0, float(len(text)))


def test_worker_publishes_snapshot_after_indexing_with_rate_limit(worker_store):
    config, chunk = worker_store
    now = [0.0]
    worker = TranscriptionWorker(
        config,
        load_asr=lambda _: pytest.fail("no audio is queued"),
        load_embedder=lambda _: _Embedder(),
        clock=lambda: now[0],
    )
    data_dir = config.db_path.resolve().parent
    assert worker.run_once() is None
    with db.open_db(config.db_path, read_only=True) as conn:
        state = db.read_index_state(conn)
    assert vector_snapshot.read_header(data_dir, MODEL) == state
    snapshot_file = vector_snapshot.snapshot_path(data_dir, MODEL)
    first = snapshot_file.stat().st_ino

    # Nothing changed: no rebuild even after the interval.
    now[0] = 100.0
    assert worker.run_once() is None
    assert snapshot_file.stat().st_ino == first

    def add_and_run(at, text):
        with db.open_db(config.db_path) as conn, conn:
            db.add_segment(conn, chunk, 30 + at % 20, 31 + at % 20, text)
        now[0] = at
        assert worker.run_once() is None
        with db.open_db(config.db_path, read_only=True) as conn:
            return db.read_index_state(conn)

    second = add_and_run(100.0, "追加の本文")
    assert second != state
    assert vector_snapshot.read_header(data_dir, MODEL) == second
    # Within 30 s of the last build the snapshot is not rewritten for each change.
    third = add_and_run(110.0, "さらに追加")
    assert third != second
    assert vector_snapshot.read_header(data_dir, MODEL) == second
    now[0] = 131.0
    assert worker.run_once() is None
    assert vector_snapshot.read_header(data_dir, MODEL) == third


def test_worker_does_not_publish_while_embeddings_are_pending(worker_store):
    config, _ = worker_store

    class Failing:
        def embed(self, text):
            # A different error per text: these texts fail, not the model.
            raise RuntimeError(f"synthetic failure for {text}")

    worker = TranscriptionWorker(
        config, load_asr=lambda _: pytest.fail("no audio"), load_embedder=lambda _: Failing()
    )
    assert worker.run_once() is None
    data_dir = config.db_path.resolve().parent
    # Only known failures remain, which counts as complete for this worker.
    with db.open_db(config.db_path, read_only=True) as conn:
        assert vector_snapshot.read_header(data_dir, MODEL) == db.read_index_state(conn)

    plain = TranscriptionWorker(config, load_asr=lambda _: pytest.fail("no audio"))
    vector_snapshot.snapshot_path(data_dir, MODEL).unlink()
    assert plain.run_once() is None
    assert not vector_snapshot.snapshot_path(data_dir, MODEL).exists()


def test_rebuild_helper_and_concurrent_builders(tmp_path):
    path = tmp_path / "store.sqlite3"
    _random_store(path, dim=8, count=50, seed=23)
    assert vector_snapshot.rebuild(path, MODEL) == vector_snapshot.snapshot_path(tmp_path, MODEL)
    with closing(sqlite3.connect(path)) as one, closing(sqlite3.connect(path)) as two:
        one.row_factory = two.row_factory = sqlite3.Row
        vector_snapshot.build_snapshot(one, tmp_path, MODEL)
        vector_snapshot.build_snapshot(two, tmp_path, MODEL)
    assert [p.name for p in (tmp_path / "index").iterdir()] == [
        vector_snapshot.snapshot_name(MODEL)
    ]
    with db.open_db(path, read_only=True) as conn:
        assert vector_snapshot.read_header(tmp_path, MODEL) == db.read_index_state(conn)


class _QueryEmbedder:
    def __init__(self, vector):
        self.vector = vector

    def embed_query(self, _):
        return self.vector


def _state(path):
    with db.open_db(path, read_only=True) as conn:
        return db.read_index_state(conn)


def test_snapshot_hits_are_rechecked_in_sql_and_a_disagreeing_snapshot_is_dropped(tmp_path, caplog):
    path = tmp_path / "store.sqlite3"
    sessions, recordings, queries = _random_store(path, dim=16, count=300, seed=29)
    _build(path)
    original = _state(path)
    # Diverge the rows, then put the old state back, as a copied store that reached the same
    # state would: the snapshot header still matches but its rows do not.
    with db.open_db(path, create=False) as conn, conn:
        conn.execute(
            "UPDATE recordings SET session_id = ? WHERE id = ?", (sessions[1], recordings[0])
        )
        conn.execute(
            "UPDATE index_state SET embedding_generation = ?, generation_token = ?",
            original[1:3],
        )
    assert _state(path) == original
    loader = lambda _: _QueryEmbedder(queries[0])  # noqa: E731
    with caplog.at_level(logging.WARNING), TranscriptSearch(path, MODEL, loader) as transcripts:
        page = transcripts.search_recordings("無関係", limit=50, session_id=sessions[0])
        assert page.segments
        assert {hit.session_id for hit in page.segments} == {sessions[0]}
        assert {hit.recording_id for hit in page.segments} == {recordings[1]}
        assert "disagrees with the database" in caplog.text
        assert transcripts._snapshot is None
        caplog.clear()
        assert transcripts.search_recordings("無関係", limit=50, session_id=sessions[0]) == page
        assert "disagrees" not in caplog.text
    vector_snapshot.snapshot_path(tmp_path, MODEL).unlink()
    with TranscriptSearch(path, MODEL, loader) as reference:
        assert reference.search_recordings("無関係", limit=50, session_id=sessions[0]) == page


def test_final_fetch_reapplies_the_scope_to_vector_candidates(tmp_path):
    path = tmp_path / "store.sqlite3"
    sessions, recordings, queries = _random_store(path, dim=8, count=50, seed=31)
    with db.open_db(path, read_only=True) as conn:
        everything = search._vector_matches(conn, MODEL, queries[0])
        conn.execute("BEGIN")
        with TranscriptSearch(path, MODEL) as transcripts:
            # Candidates from outside the scope (as a bad snapshot could return) are dropped.
            page = transcripts._rank(
                conn,
                "無関係",
                everything,
                50,
                search.Cursor(),
                since=None,
                until=None,
                dedupe_seconds=0.0,
                session_id=sessions[1],
                recording_id=None,
            )
    assert page.segments and {hit.session_id for hit in page.segments} == {sessions[1]}


def _column_offset(snapshot, index):
    return vector_snapshot._layout(snapshot.count, snapshot.dim)[0][index]


@pytest.mark.parametrize(
    "column,row,value,message",
    [
        (1, "last", 1.0, "sorted"),
        (1, "first_numeric", float("inf"), "finite"),
        (1, "first_numeric", float("nan"), "finite"),
        (1, 0, 5.0, "NULL starts"),
        (4, 3, float("inf"), "recording starts"),
        (0, 2, -1, "nonnegative"),
        (2, 2, -7, "nonnegative"),
        (3, 2, -7, "nonnegative"),
    ],
)
def test_signed_but_inconsistent_snapshot_columns_are_rejected(
    tmp_path, column, row, value, message
):
    path = tmp_path / "store.sqlite3"
    _random_store(path, dim=8, count=40, seed=37, ties=False)
    with db.open_db(path, create=False) as conn, conn:
        conn.execute("UPDATE segments SET absolute_start = NULL WHERE id IN (3, 4)")
    snapshot_file = _build(path)

    def mutate(raw, snapshot):
        index = {"last": snapshot.count - 1, "first_numeric": snapshot.null_count}.get(row, row)
        offset = _column_offset(snapshot, column) + 8 * index
        fmt = "<d" if column in (1, 4) else "<q"
        raw[offset : offset + 8] = struct.pack(fmt, value)

    _rewrite(snapshot_file, mutate)
    with pytest.raises(SnapshotError, match=message):
        Snapshot(tmp_path, MODEL)


def test_unsigned_payload_changes_and_in_place_rewrites_are_detected(tmp_path):
    path = tmp_path / "store.sqlite3"
    _random_store(path, dim=8, count=40, seed=41, ties=False)
    snapshot_file = _build(path)
    original = snapshot_file.read_bytes()
    _flip_first_vector_value(snapshot_file, 0.25, resign=False)
    with pytest.raises(SnapshotError, match="digest"):
        Snapshot(tmp_path, MODEL)

    snapshot_file.write_bytes(original)
    snapshot = Snapshot(tmp_path, MODEL)
    try:
        assert snapshot.intact()
        # Same inode and size, new content and modification time.
        info = snapshot_file.stat()
        with open(snapshot_file, "r+b") as handle:
            handle.seek(len(original) - 2)
            handle.write(struct.pack("<e", 0.5))
        os.utime(snapshot_file, ns=(info.st_atime_ns, info.st_mtime_ns + 10**9))
        assert snapshot_file.stat().st_size == snapshot.size
        assert not snapshot.intact()
    finally:
        snapshot.close()


def test_header_carries_token_and_schema_version(tmp_path):
    path = tmp_path / "store.sqlite3"
    _random_store(path, dim=8, count=10, seed=43, ties=False)
    _build(path)
    state = _state(path)
    assert len(state) == 4 and vector_snapshot.read_header(tmp_path, MODEL) == state
    snapshot = Snapshot(tmp_path, MODEL, expected=state)
    try:
        assert (snapshot.token, snapshot.schema_version) == state[2:]
    finally:
        snapshot.close()
    with db.open_db(path, create=False) as conn, conn:
        conn.execute("CREATE INDEX unrelated_idx ON sessions(started_at)")
    assert _state(path)[:3] == state[:3]
    with pytest.raises(vector_snapshot.StaleSnapshot):
        Snapshot(tmp_path, MODEL, expected=_state(path))


def test_rejection_of_a_newer_file_by_an_older_read_is_retried_at_the_new_state(tmp_path):
    path = tmp_path / "store.sqlite3"
    _, _, queries = _random_store(path, dim=8, count=30, seed=47, ties=False)
    with db.open_db(path, read_only=True) as old:
        old.execute("BEGIN")
        old_state = db.read_index_state(old)
        # A writer changes the store and publishes while the old read is still open.
        with db.open_db(path, create=False) as conn, conn:
            conn.execute("DELETE FROM segment_embeddings WHERE segment_id = 1")
        _build(path)
        with TranscriptSearch(path, MODEL, lambda _: _QueryEmbedder(queries[0])) as transcripts:
            with transcripts._lock:
                assert transcripts._usable_snapshot(old) == (None, old_state)
            with db.open_db(path, read_only=True) as new, transcripts._lock:
                new.execute("BEGIN")
                snapshot, state = transcripts._usable_snapshot(new)
                assert snapshot is not None and state != old_state


def test_collector_and_fusion_never_order_by_non_finite_starts():
    hits = {1: (0.5, float("nan"), 1), 2: (0.5, 3.0, 2), 3: (0.5, "text", 3)}
    collector = search._Collector((1.0,), 3, hits.get)
    for segment_id in (1, 3, 2):
        assert collector.offer(0.5, 0.5, segment_id)
    found = collector.finish()
    assert [segment_id for segment_id, _, _ in found] == [2, 1, 3]
    assert all(started == float("inf") for _, started, _ in found[1:])
    # A valid FTS start is kept when the vector hit carries a bad one.
    assert search._fuse(
        [(1, 10.0, -1.0), (2, 5.0, -1.0)], [(1, 10.0, -0.5), (2, float("inf"), -0.5)]
    ) == [2, 1]
    assert search._fuse([(1, 10.0, -1.0)], [(2, "bad", -1.0)]) == [1, 2]


def test_corrupt_vector_rows_are_skipped_not_fatal(tmp_path, monkeypatch):
    import math

    path = tmp_path / "store.sqlite3"
    _, _, queries = _random_store(path, dim=8, count=40, seed=53, ties=False)
    query = queries[0]
    with db.open_db(path, read_only=True) as conn:
        expected = search._vector_matches(conn, MODEL, query)
    with db.open_db(path, create=False) as conn, conn:
        # +Inf and -Inf in one FP16 row: math.fsum (Python 3.11) raises ValueError.
        conn.execute(
            "UPDATE segment_embeddings SET vector = ? WHERE segment_id = 1",
            (struct.pack("<8e", float("inf"), float("-inf"), *([0.0] * 6)),),
        )
        # A legacy JSON vector with an integer too large for a float.
        conn.execute(
            "UPDATE segment_embeddings SET vector = ? WHERE segment_id = 2",
            ("[" + "9" * 400 + ", 0, 0, 0, 0, 0, 0, 0]",),
        )
    expected = [hit for hit in expected if hit[0] not in (1, 2)]
    monkeypatch.delattr(math, "sumprod", raising=False)
    for accelerate in (True, False):
        if not accelerate:
            monkeypatch.setattr(search, "_get_accelerate", lambda: None)
        with db.open_db(path, read_only=True) as conn:
            found = search._vector_matches(conn, MODEL, query)
        assert [hit[0] for hit in found] == [hit[0] for hit in expected][: len(found)]
        assert {1, 2}.isdisjoint(hit[0] for hit in found)
    with TranscriptSearch(path, MODEL, lambda _: _QueryEmbedder(query)) as transcripts:
        assert transcripts.search_recordings("無関係", limit=5).segments


def test_collector_bounds_work_and_memory_when_every_row_ties():
    import time

    calls = []

    def resolve(ref):
        calls.append(ref)
        return 0.5, 100.0 + ref % 7, ref

    collector = search._Collector((1.0,), 40, resolve)
    began = time.perf_counter()
    for ref in range(30_000, 0, -1):
        collector.offer(0.5 - 1e-6, 0.5 + 1e-6, ref)
        assert len(collector._pending) + len(collector._best) <= 2 * 40 + 2 * search._VECTOR_CHUNK
    found = collector.finish()
    assert time.perf_counter() - began < 5.0
    expected = sorted(range(1, 30_001), key=lambda ref: (100.0 + ref % 7, ref))[:40]
    assert [segment_id for segment_id, _, _ in found] == expected


@pytest.mark.parametrize("use_accelerate", [True, False])
def test_tie_heavy_store_gives_identical_results_on_every_path(
    tmp_path, monkeypatch, use_accelerate
):
    import time

    path = tmp_path / "store.sqlite3"
    rng = random.Random(59)
    dim = 32
    shared = pack_fp16(unit_vector([rng.gauss(0, 1) for _ in range(dim)]))
    with db.open_db(path) as conn, conn:
        session = db.create_session(conn, 1000)
        chunks = [
            db.add_chunk(
                conn, db.add_recording(conn, session, f"{i}.wav", 1000 + i, 4000, "mic"), 0, 4000
            )
            for i in range(3)
        ]
        for index in range(20_000):
            start = rng.uniform(0, 3990)
            segment = db.add_segment(conn, chunks[index % 3], start, start + 1, f"同じ{index}")
            conn.execute(
                "INSERT INTO segment_embeddings VALUES (?, ?, 'h', ?)", (segment, MODEL, shared)
            )
    query = struct.unpack(f"<{dim}e", shared)
    if not use_accelerate:
        monkeypatch.setattr(search, "_get_accelerate", lambda: None)
    _build(path)
    snapshot = Snapshot(tmp_path, MODEL)
    try:
        with db.open_db(path, read_only=True) as conn:
            began = time.perf_counter()
            sql = search._vector_matches_many(conn, MODEL, [query])
            mapped = search._vector_matches_many(conn, MODEL, [query], snapshot=snapshot)
            # Bounded work: each identical vector is scored once and the kept set stays at k.
            assert time.perf_counter() - began < 1.5
        assert mapped == sql and len(sql[0]) == search.VECTOR_CANDIDATES
        assert [hit[1:] for hit in sql[0]] == sorted(hit[1:] for hit in sql[0])
        assert sql[0] == sorted(sql[0], key=lambda hit: (hit[1], hit[0]))
    finally:
        snapshot.close()


def test_snapshot_path_that_is_a_directory_or_fifo_is_ignored(worker_store):
    import threading

    config, _ = worker_store
    data_dir = config.db_path.resolve().parent
    target = vector_snapshot.snapshot_path(data_dir, MODEL)
    target.parent.mkdir(mode=0o700)
    target.mkdir()
    assert vector_snapshot.read_header(data_dir, MODEL) is None
    worker = TranscriptionWorker(
        config, load_asr=lambda _: pytest.fail("no audio"), load_embedder=lambda _: _Embedder()
    )
    assert worker.run_once() is None
    with TranscriptSearch(config.db_path, MODEL, lambda _: _QueryEmbedder((1.0, 0.0))) as t:
        assert t.search_recordings("本文").segments
    target.rmdir()
    os.mkfifo(target, 0o600)
    result = []
    thread = threading.Thread(
        target=lambda: result.append(vector_snapshot.read_header(data_dir, MODEL)), daemon=True
    )
    thread.start()
    thread.join(5)
    assert result == [None]
    with pytest.raises(SnapshotError, match="regular"):
        Snapshot(data_dir, MODEL)
    os.chmod(target.parent, 0o700)
    target.unlink()
    _ = worker.run_once()


def test_build_streams_rows_in_bounded_memory(tmp_path, monkeypatch):
    import tracemalloc

    path = tmp_path / "store.sqlite3"
    dim, count = 64, 12_000
    rng = random.Random(61)
    with db.open_db(path) as conn, conn:
        session = db.create_session(conn, 1000)
        chunk = db.add_chunk(
            conn, db.add_recording(conn, session, "a.wav", 1000, 9000, "mic"), 0, 9000
        )
        for index in range(count):
            start = rng.uniform(0, 8990)
            segment = db.add_segment(conn, chunk, start, start + 1, f"行{index}")
            conn.execute(
                "INSERT INTO segment_embeddings VALUES (?, ?, 'h', ?)",
                (segment, MODEL, struct.pack(f"<{dim}e", *([0.125] * dim))),
            )
    monkeypatch.setattr(vector_snapshot, "_ROW_BLOCK", 256, raising=False)
    monkeypatch.setattr(vector_snapshot, "_BYTE_BLOCK", 1 << 16, raising=False)
    matrix_bytes = 2 * dim * count
    tracemalloc.start()
    try:
        _build(path)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < matrix_bytes / 2
    snapshot = Snapshot(tmp_path, MODEL)
    try:
        assert snapshot.count == count
        query = unit_vector([1.0] * dim)
        with db.open_db(path, read_only=True) as conn:
            assert search._vector_matches_many(
                conn, MODEL, [query], snapshot=snapshot
            ) == search._vector_matches_many(conn, MODEL, [query])
    finally:
        snapshot.close()


def test_worker_survives_a_model_that_fails_on_every_text(worker_store, caplog):
    config, _ = worker_store
    with db.open_db(config.db_path) as conn, conn:
        conn.execute(
            "INSERT INTO segment_embeddings SELECT id, 'previous-model', 'h', x'003c003c' "
            "FROM segments"
        )
    calls = []

    class Unloadable:
        def embed(self, text):
            calls.append(text)
            raise OSError("synthetic: model file is missing")

    worker = TranscriptionWorker(
        config, load_asr=lambda _: pytest.fail("no audio"), load_embedder=lambda _: Unloadable()
    )
    with caplog.at_level(logging.WARNING):
        assert worker.run_once() is None
        assert worker.run_once() is None
    assert caplog.text.count("Local embeddings failed") == 1
    # A load failure stops the pass at the first text instead of trying every segment,
    # and the worker does not retry the same model key on later passes.
    assert len(calls) == 1
    with db.open_db(config.db_path, read_only=True) as conn:
        models = {row[0] for row in conn.execute("SELECT model FROM segment_embeddings")}
    assert models == {"previous-model"}
    data_dir = config.db_path.resolve().parent
    assert vector_snapshot.read_header(data_dir, MODEL) is None


def test_snapshot_build_never_sorts_vector_blobs_in_a_temp_btree(tmp_path):
    path = tmp_path / "store.sqlite3"
    _random_store(path, dim=8, count=20, seed=5, ties=False)
    statements = []
    with db.open_db(path, create=False) as conn:
        conn.set_trace_callback(statements.append)
        assert vector_snapshot.build_snapshot(conn, tmp_path, MODEL) is not None
        conn.set_trace_callback(None)
        reads = [sql for sql in statements if sql.lstrip().upper().startswith("SELECT")]
        vector_reads = [sql for sql in reads if "vector" in sql.split("FROM")[0]]
        assert vector_reads
        for sql in vector_reads:
            plan = [row[3] for row in conn.execute("EXPLAIN QUERY PLAN " + sql)]
            assert not any("TEMP B-TREE" in step for step in plan), (sql, plan)
        rows = list(vector_snapshot._rows(conn, MODEL, 8))
    keys = [(row[1], row[0]) for row in rows]
    assert keys == sorted(keys) and len(keys) == 20


def test_intact_detects_an_unlinked_or_atomically_replaced_snapshot(tmp_path):
    path = tmp_path / "store.sqlite3"
    _random_store(path, dim=8, count=40, seed=43, ties=False)
    snapshot_file = _build(path)
    original = snapshot_file.read_bytes()
    info = snapshot_file.stat()
    snapshot = Snapshot(tmp_path, MODEL)
    try:
        assert snapshot.intact()
        # Same bytes, size and modification time, but another file at the path.
        replacement = snapshot_file.with_name("replacement.tmp")
        replacement.write_bytes(original)
        os.utime(replacement, ns=(info.st_atime_ns, info.st_mtime_ns))
        os.replace(replacement, snapshot_file)
        assert not snapshot.intact()
    finally:
        snapshot.close()
    snapshot = Snapshot(tmp_path, MODEL)
    try:
        assert snapshot.intact()
        snapshot_file.unlink()
        assert not snapshot.intact()
    finally:
        snapshot.close()


class _CountingEmbedder(_Embedder):
    def __init__(self, calls):
        self.calls = calls

    def embed(self, text):
        self.calls.append(text)
        return super().embed(text)


def test_worker_cli_and_reader_share_the_fingerprinted_model_key(worker_store, tmp_path):
    from mika.embeddings import refresh_index
    from mika.onnx_backend import effective_embedding_model

    config, _ = worker_store
    model_dir = tmp_path / "embedding-model"
    model_dir.mkdir()
    (model_dir / "model.onnx").write_bytes(b"synthetic model bytes")
    (model_dir / "tokenizer.json").write_text("{}")
    config = replace(config, search=replace(config.search, embedding_model_path=str(model_dir)))
    # The key mika index and mika mcp use.
    key = effective_embedding_model(config.search)
    assert key.startswith(f"{MODEL}@") and key != MODEL
    with db.open_db(config.db_path, create=False) as conn:
        assert refresh_index(conn, key, _Embedder()) == set()
    calls = []
    worker = TranscriptionWorker(
        config,
        load_asr=lambda _: pytest.fail("no audio"),
        load_embedder=lambda _: _CountingEmbedder(calls),
    )
    assert worker.run_once() is None
    # Nothing was re-embedded or deleted, and the snapshot carries the same key.
    assert calls == []
    with db.open_db(config.db_path, read_only=True) as conn:
        models = [row[0] for row in conn.execute("SELECT model FROM segment_embeddings")]
    assert models == [key] * 5
    assert worker.embedding_key() == key
    data_dir = config.db_path.resolve().parent
    assert vector_snapshot.read_header(data_dir, key) is not None
    with TranscriptSearch(config.db_path, key, lambda _: _QueryEmbedder((1.0, 3.0))) as transcripts:
        assert transcripts.search_recordings("存在しない語").segments
        assert transcripts._snapshot is not None
    # An explicit key wins over the configured one.
    explicit = TranscriptionWorker(config, load_asr=lambda _: None, embedding_model="explicit")
    assert explicit.embedding_key() == "explicit"


def test_changing_the_context_window_re_embeds_every_vector(worker_store):
    from mika.embeddings import has_pending_embeddings

    config, _ = worker_store

    def run(window):
        calls = []
        worker = TranscriptionWorker(
            config,
            load_asr=lambda _: pytest.fail("no audio"),
            load_embedder=lambda _: _CountingEmbedder(calls),
            context_window_seconds=window,
        )
        assert worker.run_once() is None
        with db.open_db(config.db_path, read_only=True) as conn:
            rows = conn.execute(
                """SELECT e.model, e.text_hash, s.text FROM segment_embeddings e
                JOIN segments s ON s.id = e.segment_id ORDER BY s.id"""
            ).fetchall()
        return worker, calls, rows

    def settled(worker, window):
        with db.open_db(config.db_path, read_only=True) as conn:
            return not has_pending_embeddings(
                conn, worker.embedding_key(), context_window_seconds=window
            )

    contextual, calls, rows = run(10.0)
    assert len(calls) == 5
    assert all(row["text_hash"] != text_hash(row["text"]) for row in rows)
    # Turning the context off replaces every contextual vector with a plain one.
    plain, calls, rows = run(0.0)
    assert len(calls) == 5
    assert [(row["model"], row["text_hash"]) for row in rows] == [
        (MODEL, text_hash(row["text"])) for row in rows
    ]
    assert plain.embedding_key() == MODEL and settled(plain, 0.0)
    assert contextual.embedding_key() == f"{MODEL}#ctx=10"
    worker, calls, rows = run(10.0)
    assert len(calls) == 5 and {row["model"] for row in rows} == {f"{MODEL}#ctx=10"}


def test_worker_does_not_retry_a_loader_that_fails(worker_store):
    config, _ = worker_store
    attempts = []

    def failing_loader(model):
        attempts.append(model)
        raise OSError("synthetic: model directory is missing")

    worker = TranscriptionWorker(
        config, load_asr=lambda _: pytest.fail("no audio"), load_embedder=failing_loader
    )
    for _ in range(3):
        assert worker.run_once() is None
    assert len(attempts) == 1
