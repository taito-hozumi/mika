import sqlite3
from contextlib import closing
from dataclasses import replace

import pytest
from legacy_db import create_v1_database

from mika import db, embeddings, ingest, search
from mika.config import Asr, Search, Vad, load_config
from mika.embeddings import pack_fp16, text_hash
from mika.search import TranscriptSearch
from mika.transcription import ChunkResult, Segment, TranscriptionWorker

QUERY = "青いノート"
LEXICAL = "青いノートを閉じる"
SEMANTIC = "紺色の手帳を開く"
BOTH = "青いノートを開く"


def test_list_sessions_time_ties_bounded_ids_and_empty_sessions(tmp_path):
    path = tmp_path / "store"
    with db.open_db(path) as conn, conn:
        old = db.create_session(conn, 1)
        full = db.create_session(conn, 10)
        empty = db.create_session(conn, 10)
        ids = [
            db.add_recording(conn, full, f"{i}.wav", 10 + i, 100 if i == 0 else 1, "mic")
            for i in range(21)
        ]
        db.end_session(conn, full, 111)
    before = path.read_bytes()
    with TranscriptSearch(path, "") as reader:
        page = reader.list_sessions(10, 10, limit=1)
        assert page.sessions == [search.SessionSummary(empty, 10, None, 0, None, [], False)]
        assert page.truncated and page.next_cursor == search.Cursor(1)
        last = reader.list_sessions(10, 10, limit=1, cursor=page.next_cursor)
        assert last.sessions == [search.SessionSummary(full, 10, 111, 21, 110, ids[:0:-1], True)]
        assert not last.truncated and last.next_cursor is None
        assert reader.list_sessions(until=1).sessions[0].session_id == old
        assert reader.list_sessions(since=11) == search.SessionPage([])
        assert reader.list_sessions(cursor=search.Cursor(100)) == search.SessionPage([])
        for args in (
            dict(since=float("nan")),
            dict(since=10**400),
            dict(until=float("inf")),
            dict(limit=True),
            dict(limit=0),
            dict(limit=51),
            dict(cursor=search.Cursor(text_offset=1)),
            dict(cursor=search.Cursor(True)),
            dict(cursor=-1),
        ):
            with pytest.raises(ValueError):
                reader.list_sessions(**args)
    assert path.read_bytes() == before


class FixedEmbedder:
    def __init__(self, model):
        self.model = model

    def embed(self, text):
        if self.model == "v1" and text in (QUERY, SEMANTIC, BOTH):
            return (1, 0)
        if self.model == "v2" and text == QUERY:
            return (-1, 0)
        return (0, 1)


@pytest.fixture
def indexed_store(tmp_path):
    model_path = tmp_path / "fake-asr"
    model_path.mkdir()
    config = replace(load_config(), asr=Asr(model_path=str(model_path)), vad=Vad(enabled=False))
    with db.open_db(config.db_path) as conn, conn:
        session = db.create_session(conn, 100)
        late = db.add_recording(conn, session, "mic.wav", 102, 30, "mic")
        early = db.add_recording(conn, session, "system.wav", 100, 30, "system")
        for recording, texts in ((late, [LEXICAL, BOTH]), (early, [SEMANTIC, SEMANTIC])):
            chunk = db.add_chunk(conn, recording, 0, 30)
            for i, text in enumerate(texts):
                db.add_segment(conn, chunk, 5 + i, 6 + i, text)
            assert db.update_chunk_state(conn, chunk, "pending", "processing")
            assert db.update_chunk_state(conn, chunk, "processing", "done")

    def run_writer(model, load_embedder=FixedEmbedder):
        def unexpected_load(_):
            pytest.fail("indexing existing transcripts reached ASR")

        worker = TranscriptionWorker(
            replace(config, search=Search(embedding_model=model)),
            load_asr=unexpected_load,
            load_embedder=load_embedder,
        )
        assert worker.run_once() is None

    run_writer("v1")
    return config.db_path, run_writer, late, early


def test_index_refresh_allows_concurrent_write(indexed_store):
    path, run_writer, _, _ = indexed_store
    with db.open_db(path) as conn, conn:
        conn.execute("DELETE FROM segment_embeddings")
    errors = []
    inserted = []

    class WritingEmbedder(FixedEmbedder):
        def embed(self, text):
            if not inserted:
                try:
                    with closing(sqlite3.connect(path, timeout=0.1)) as other, other:
                        inserted.append(db.create_session(other, 200))
                except sqlite3.OperationalError as exc:
                    errors.append(str(exc))
                    raise
            return super().embed(text)

    run_writer("v1", WritingEmbedder)
    assert errors == []
    with db.open_db(path, read_only=True) as conn:
        sessions = conn.execute("SELECT id FROM sessions WHERE started_at=200")
        assert [row[0] for row in sessions] == inserted
        assert len(inserted) == 1
        assert conn.execute("SELECT COUNT(*) FROM segment_embeddings").fetchone()[0] == 4


def test_index_refresh_skips_segments_deleted_or_edited_during_inference(indexed_store):
    path, run_writer, _, _ = indexed_store
    with db.open_db(path) as conn, conn:
        conn.execute("DELETE FROM segment_embeddings")

    class EditingEmbedder(FixedEmbedder):
        def embed(self, text):
            if text == BOTH:
                with closing(sqlite3.connect(path, timeout=0.1)) as other, other:
                    other.execute("PRAGMA foreign_keys = ON")
                    other.execute("DELETE FROM segments WHERE id=1")
                    other.execute("UPDATE segments SET text='更新した本文' WHERE id=2")
            return super().embed(text)

    run_writer("v1", EditingEmbedder)
    with db.open_db(path, read_only=True) as conn:
        rows = conn.execute("SELECT segment_id FROM segment_embeddings ORDER BY segment_id")
        assert [row[0] for row in rows] == [3, 4]

    run_writer("v1")
    with db.open_db(path, read_only=True) as conn:
        rows = conn.execute(
            "SELECT segment_id, text_hash FROM segment_embeddings ORDER BY segment_id"
        )
        assert [tuple(row) for row in rows] == [
            (2, text_hash("更新した本文")),
            (3, text_hash(SEMANTIC)),
            (4, text_hash(SEMANTIC)),
        ]


def test_vector_candidate_cap_preserves_boundary_ties_across_pages(indexed_store, monkeypatch):
    path, _, _, _ = indexed_store
    monkeypatch.setattr(search, "VECTOR_CANDIDATES", 2)
    with db.open_db(path) as conn, conn:
        conn.execute("UPDATE segment_embeddings SET vector=?", (pack_fp16((0.6, 0.8)),))
        conn.execute(
            "UPDATE segment_embeddings SET vector=? WHERE segment_id=1",
            (pack_fp16((1.0, 0.0)),),
        )

    class QueryEmbedder:
        def embed(self, _):
            return (1, 0)

    transcripts = TranscriptSearch(path, "v1", lambda _: QueryEmbedder())
    all_hits = transcripts.search_recordings("unmatched query")
    assert [hit.segment_id for hit in all_hits.segments] == [1, 3]
    first = transcripts.search_recordings("unmatched query", limit=1)
    assert [hit.segment_id for hit in first.segments] == [1]
    assert first.next_cursor is not None
    last = transcripts.search_recordings("unmatched query", limit=1, cursor=first.next_cursor)
    assert [hit.segment_id for hit in last.segments] == [3]
    assert not last.truncated


@pytest.mark.parametrize("recording_id", [2**63, -(2**63) - 1])
def test_out_of_range_recording_id_returns_no_segments(indexed_store, recording_id):
    path, _, _, _ = indexed_store
    with db.open_db(path, read_only=True) as conn:
        assert db.recording_segments(conn, recording_id) == []
    transcripts = TranscriptSearch(path, "v1")
    assert transcripts.read_transcript(recording_id) == search.Page([])
    assert transcripts.get_context(recording_id, 0) == search.Page([])


def test_hybrid_japanese_search_and_stable_ties(indexed_store):
    path, _, late, early = indexed_store
    search = TranscriptSearch(path, "v1", FixedEmbedder)
    for _ in range(3):
        hits = search.search_recordings(QUERY).segments
        assert [
            (x.segment_id, x.recording_id, x.track, x.start_seconds, x.end_seconds, x.text)
            for x in hits
        ] == [
            (2, late, "mic", 6, 7, BOTH),
            (3, early, "system", 5, 6, SEMANTIC),
            (4, early, "system", 6, 7, SEMANTIC),
            (1, late, "mic", 5, 6, LEXICAL),
        ]
    fts = TranscriptSearch(path, "v1")
    # 2-char Japanese BM25 ranks the shorter higher-density segment (id=2) above id=1.
    assert [x.segment_id for x in fts.search_recordings("青い").segments] == [2, 1]


def test_index_invalidates_changed_deleted_and_different_model_rows(indexed_store):
    path, run_writer, _, _ = indexed_store

    def ids(model):
        search = TranscriptSearch(path, model, FixedEmbedder)
        return [x.segment_id for x in search.search_recordings(QUERY).segments]

    with db.open_db(path) as conn, conn:
        conn.execute("UPDATE segments SET text='会議は明日' WHERE id=2")
        conn.execute("DELETE FROM segments WHERE id=3")
        assert [
            row[0]
            for row in conn.execute("SELECT segment_id FROM segment_embeddings ORDER BY segment_id")
        ] == [1, 4]
    assert ids("v1") == [4, 1]
    assert ids("v2") == [1]

    # Explicit verify_hashes repair catches stale rows left by out-of-band tampering.
    with db.open_db(path) as conn, conn:
        conn.execute("UPDATE segment_embeddings SET text_hash='wrong' WHERE segment_id=4")
    with db.open_db(path) as conn:
        embeddings.refresh_index(conn, "v1", FixedEmbedder("v1"), verify_hashes=True)
        assert conn.execute(
            "SELECT text_hash FROM segment_embeddings WHERE segment_id=4"
        ).fetchone()[0] == text_hash(SEMANTIC)

    run_writer("v1")
    assert ids("v1") == [4, 1]
    run_writer("v2")
    assert ids("v2") == [1]
    assert ids("v1") == [1]
    with db.open_db(path, read_only=True) as conn:
        actual = [
            tuple(row)
            for row in conn.execute(
                "SELECT segment_id, model, text_hash FROM segment_embeddings ORDER BY segment_id"
            )
        ]
    assert actual == [
        (1, "v2", text_hash(LEXICAL)),
        (2, "v2", text_hash("会議は明日")),
        (4, "v2", text_hash(SEMANTIC)),
    ]


def test_initialization_and_encoding_failures_fall_back_to_fts(indexed_store):
    path, *_ = indexed_store

    def fail(_):
        raise RuntimeError("synthetic adapter failure")

    class InvalidEmbedder:
        def embed(self, _):
            return (float("nan"), 1)

    for loader in (fail, lambda _: InvalidEmbedder()):
        hits = TranscriptSearch(path, "v1", loader).search_recordings(QUERY).segments
        assert [hit.segment_id for hit in hits] == [2, 1]


def test_worker_indexes_new_transcript_and_keeps_fts_on_embedding_failure(
    tmp_path, write_wav, caplog
):
    calls = []

    class Recognizer:
        def transcribe(self, pcm, sample_rate):
            return [Segment(0, 0.5, LEXICAL), Segment(0.5, 1, SEMANTIC)]

    class FailingEmbedder(FixedEmbedder):
        def embed(self, text):
            calls.append(text)
            if text == LEXICAL:
                raise RuntimeError(text)
            return super().embed(text)

    model_path = tmp_path / "fake-asr"
    model_path.mkdir()
    config = replace(
        load_config(),
        asr=Asr(model_path=str(model_path)),
        vad=Vad(enabled=False),
        search=Search(embedding_model="v1"),
    )
    session = ingest.start(config, 100)
    name = f"{session}/mic.wav"
    write_wav(config.audio_dir / name, 16_000)
    recording = ingest.add(config, session, "mic", 100, name)

    failing = TranscriptionWorker(
        config, load_asr=lambda _: Recognizer(), load_embedder=FailingEmbedder
    )
    assert failing.run_once() == ChunkResult(1)
    with db.open_db(config.db_path, read_only=True) as conn:
        rows = conn.execute(
            """SELECT s.text FROM segment_embeddings e JOIN segments s ON s.id=e.segment_id"""
        )
        assert [row[0] for row in rows] == [SEMANTIC]
    assert "Could not embed segment" in caplog.text
    assert LEXICAL not in caplog.text
    assert calls == [LEXICAL, SEMANTIC]
    assert failing.run_once() is None
    assert calls == [LEXICAL, SEMANTIC]
    fts = TranscriptSearch(config.db_path, "v1")
    assert [hit.text for hit in fts.search_recordings(QUERY).segments] == [LEXICAL]
    search = TranscriptSearch(config.db_path, "v1", FixedEmbedder)
    assert [hit.text for hit in search.search_recordings(QUERY).segments] == [LEXICAL, SEMANTIC]

    working = TranscriptionWorker(
        config, load_asr=lambda _: Recognizer(), load_embedder=FixedEmbedder
    )
    assert working.run_once() is None
    assert {(hit.recording_id, hit.text) for hit in search.search_recordings(QUERY).segments} == {
        (recording, SEMANTIC),
        (recording, LEXICAL),
    }

    failing.config = replace(config, search=Search(embedding_model="v2"))
    assert failing.run_once() is None
    assert calls == [LEXICAL, SEMANTIC, LEXICAL, SEMANTIC]
    revised = "更新した本文"
    with db.open_db(config.db_path) as conn, conn:
        conn.execute("UPDATE segments SET text=? WHERE text=?", (revised, LEXICAL))
    assert failing.run_once() is None
    assert calls == [LEXICAL, SEMANTIC, LEXICAL, SEMANTIC, revised]
    with db.open_db(config.db_path, read_only=True) as conn:
        rows = conn.execute("SELECT model, text_hash FROM segment_embeddings ORDER BY segment_id")
        assert [tuple(row) for row in rows] == [
            ("v2", text_hash(revised)),
            ("v2", text_hash(SEMANTIC)),
        ]


def test_v1_migration_preserves_recording_segment_and_fts(tmp_path):
    path, recording_id, segment_id = create_v1_database(tmp_path)
    with db.open_db(path, create=False) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION
        (hit,) = db.search_segments(conn, QUERY)
        assert (hit["recording_id"], hit["id"], hit["text"]) == (
            recording_id,
            segment_id,
            "移行前の青いノート",
        )
        assert db.get_recording(conn, recording_id)["deleted_at"] == 200
        assert conn.execute("SELECT COUNT(*) FROM segment_embeddings").fetchone()[0] == 0


def test_v1_migration_rolls_back_ddl_and_version_on_failure(tmp_path, monkeypatch):
    path, recording_id, segment_id = create_v1_database(tmp_path)
    with monkeypatch.context() as patch:
        patch.setattr(db, "_MIGRATE_V1_TO_V2", (*db._MIGRATE_V1_TO_V2, "INVALID SQL"))
        with pytest.raises(sqlite3.OperationalError, match="syntax error"):
            with db.open_db(path, create=False):
                pytest.fail("migration unexpectedly succeeded")
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        assert not conn.execute(
            "SELECT name FROM sqlite_master WHERE name LIKE 'segment_embeddings%'"
        ).fetchall()
        assert conn.execute("SELECT id, text FROM segments").fetchall() == [
            (segment_id, "移行前の青いノート")
        ]
        assert conn.execute("SELECT id, deleted_at FROM recordings").fetchall() == [
            (recording_id, 200)
        ]


def test_lazy_embedder_not_loaded_until_search(indexed_store):
    path, _, late, _ = indexed_store
    loads = []

    def track_load(model):
        loads.append(model)
        return FixedEmbedder(model)

    transcripts = TranscriptSearch(path, "v1", track_load)
    assert loads == []
    assert transcripts.read_transcript(late).segments
    assert transcripts.get_context(late, 5).segments
    assert loads == []
    assert transcripts.search_recordings(QUERY).segments
    assert loads == ["v1"]
    assert transcripts.search_recordings(QUERY).segments
    assert loads == ["v1"]


def test_query_length_is_capped_before_embedding_for_single_and_batch_search(indexed_store):
    path, _, _, _ = indexed_store
    seen = []

    class Embedder:
        def embed_queries(self, texts):
            seen.extend(texts)
            return [(1.0, 0.0)] * len(texts)

        def embed_query(self, text):
            return self.embed_queries([text])[0]

    query = "青" * db.QUERY_MAX_CHARS
    with TranscriptSearch(path, "v1", lambda _: Embedder()) as transcripts:
        page = transcripts.search_recordings(query + "いノート")
        assert page.segments
        assert transcripts.search_many([query + "い手帳"]) == [page]
    assert seen == [query, query]


def test_japanese_2gram_multiterm_bm25_and_case_insensitive_ascii(tmp_path):
    path = tmp_path / "bm25.sqlite3"
    with db.open_db(path) as conn, conn:
        session = db.create_session(conn, 1000)
        rec = db.add_recording(conn, session, "1/mic.wav", 1000, 60, "mic")
        chunk = db.add_chunk(conn, rec, 0, 60)
        s1 = db.add_segment(conn, chunk, 0, 5, "来期の予算とAI設計を議論した")
        s2 = db.add_segment(conn, chunk, 10, 15, "来期の予定だけ確認した")
        s3 = db.add_segment(conn, chunk, 20, 25, "予算の見直しが必要")

    transcripts = TranscriptSearch(path, "v1")
    # Multi-term Japanese query (previously returned 0 hits under phrase quoting).
    hits = [h.segment_id for h in transcripts.search_recordings("来期 予算").segments]
    assert hits[0] == s1
    assert set(hits) == {s1, s2, s3}
    # 2-char case-insensitive ASCII search.
    assert [h.segment_id for h in transcripts.search_recordings("ai").segments] == [s1]
    # 2-char Japanese noun search.
    assert set(h.segment_id for h in transcripts.search_recordings("設計").segments) == {s1}


def test_time_filters_temporal_dedupe_and_dual_track_context(tmp_path):
    path = tmp_path / "session.sqlite3"
    with db.open_db(path) as conn, conn:
        session = db.create_session(conn, 1000)
        mic = db.add_recording(conn, session, "1/mic.wav", 1000, 120, "mic")
        sys_rec = db.add_recording(conn, session, "1/system.wav", 1000, 120, "system")
        c_mic = db.add_chunk(conn, mic, 0, 120)
        c_sys = db.add_chunk(conn, sys_rec, 0, 120)
        s_mic_1 = db.add_segment(conn, c_mic, 10, 12, "予算の提案です")
        s_mic_2 = db.add_segment(conn, c_mic, 15, 17, "予算の提案を続けます")
        s_mic_3 = db.add_segment(conn, c_mic, 80, 82, "予算の最終合意です")
        s_sys_1 = db.add_segment(conn, c_sys, 12, 14, "その提案に賛成します")

    transcripts = TranscriptSearch(path, "v1")
    # Temporal dedupe collapses s_mic_1 and s_mic_2 (5s apart) while keeping s_mic_3 (80s).
    deduped = transcripts.search_recordings("予算", dedupe_seconds=15.0).segments
    assert len(deduped) == 2
    assert s_mic_3 in {h.segment_id for h in deduped}
    assert len({h.segment_id for h in deduped} & {s_mic_1, s_mic_2}) == 1
    assert all(h.session_id == session and h.recorded_at == 1000 for h in deduped)

    # Time range filter (since / until against absolute_start).
    late_only = transcripts.search_recordings("予算", since=1050.0, until=1100.0).segments
    assert [h.segment_id for h in late_only] == [s_mic_3]

    # Single-track context (default) vs dual-track merged session context.
    single = transcripts.get_context(mic, 12, before_seconds=5, after_seconds=5).segments
    assert [h.segment_id for h in single] == [s_mic_1, s_mic_2]
    merged = transcripts.get_context(
        mic, 12, before_seconds=5, after_seconds=5, all_tracks=True
    ).segments
    assert [h.segment_id for h in merged] == [s_mic_1, s_sys_1, s_mic_2]
    assert [h.track for h in merged] == ["mic", "system", "mic"]


def test_accelerate_and_python_fp16_vector_search_match_at_256_dims(tmp_path, monkeypatch):
    import random

    rng = random.Random(7)
    dim = 256
    path = tmp_path / "vec256.sqlite3"
    vectors = []
    for _ in range(120):
        vec = [rng.gauss(0, 1) for _ in range(dim)]
        vectors.append(embeddings.unit_vector(vec))
    query_vec = embeddings.unit_vector([rng.gauss(0, 1) for _ in range(dim)])

    with db.open_db(path) as conn, conn:
        session = db.create_session(conn, 500)
        rec = db.add_recording(conn, session, "1/mic.wav", 500, 120, "mic")
        chunk = db.add_chunk(conn, rec, 0, 120)
        for idx, vec in enumerate(vectors):
            seg_id = db.add_segment(conn, chunk, idx, idx + 0.5, f"発話{idx}")
            conn.execute(
                "INSERT INTO segment_embeddings(segment_id, model, text_hash, vector) "
                "VALUES (?, 'ruri-v3-30m', ?, ?)",
                (seg_id, text_hash(f"発話{idx}"), pack_fp16(vec)),
            )

    with db.open_db(path, read_only=True) as conn:
        accel_hits = search._vector_matches(conn, "ruri-v3-30m", query_vec)
        monkeypatch.setattr(search, "_get_accelerate", lambda: None)
        py_hits = search._vector_matches(conn, "ruri-v3-30m", query_vec)

    assert len(accel_hits) == len(py_hits) > 0
    assert [h[0] for h in accel_hits[:20]] == [h[0] for h in py_hits[:20]]


def test_embedder_prefixes_batching_and_contextual_window(tmp_path):
    path = tmp_path / "ctx.sqlite3"
    seen_docs = []
    seen_queries = []
    batch_calls = []

    class PrefixBatchEmbedder:
        def embed(self, text):
            raise AssertionError("embed() should not be called when specialized methods exist")

        def embed_document(self, text):
            seen_docs.append(text)
            if "壊れた行" in text:
                raise RuntimeError("bad row")
            return (1.0, 0.0) if "予算" in text else (0.0, 1.0)

        def embed_documents(self, texts):
            batch_calls.append(list(texts))
            if any("壊れた行" in t for t in texts):
                raise RuntimeError("batch failure triggers per-item isolation")
            return [self.embed_document(t) for t in texts]

        def embed_query(self, text):
            seen_queries.append(text)
            return (1.0, 0.0)

    with db.open_db(path) as conn, conn:
        session = db.create_session(conn, 100)
        rec = db.add_recording(conn, session, "1/mic.wav", 100, 60, "mic")
        chunk = db.add_chunk(conn, rec, 0, 60)
        s1 = db.add_segment(conn, chunk, 0, 2, "来期の予算を話します")
        s2 = db.add_segment(conn, chunk, 4, 6, "それで進めます")
        s3 = db.add_segment(conn, chunk, 40, 42, "壊れた行")

    embedder = PrefixBatchEmbedder()
    with db.open_db(path) as conn:
        failures = embeddings.refresh_index(
            conn, "ruri-v3-30m", embedder, context_window_seconds=15.0
        )
    assert len(batch_calls) == 1
    assert len(failures) == 1 and next(iter(failures))[0] == s3
    # s2 ("それで進めます") received s1 ("来期の予算を話します") as +-15s context!
    assert any("来期の予算を話します" in doc and "それで進めます" in doc for doc in seen_docs)

    transcripts = TranscriptSearch(path, "ruri-v3-30m", lambda _: embedder)
    hits = [h.segment_id for h in transcripts.search_recordings("質問").segments]
    assert seen_queries == ["質問"]
    assert {s1, s2} <= set(hits)


def test_refresh_index_over_32_segments_handles_concurrent_writer_without_snapshot_busy(tmp_path):
    """Regression for SQLITE_BUSY_SNAPSHOT when >32 unindexed rows span multiple batches."""
    path = tmp_path / "bulk.sqlite3"
    with db.open_db(path) as conn, conn:
        session = db.create_session(conn, 100)
        rec = db.add_recording(conn, session, "1/mic.wav", 100, 120, "mic")
        chunk = db.add_chunk(conn, rec, 0, 120)
        for idx in range(45):
            db.add_segment(conn, chunk, idx, idx + 0.5, f"大量セグメント{idx}")

    concurrent_writes = []

    class ConcurrentEmbedder:
        def embed_documents(self, texts):
            # Commit from another connection mid-inference on EVERY batch!
            with closing(sqlite3.connect(path, timeout=1.0)) as other, other:
                concurrent_writes.append(db.create_session(other, 200 + len(concurrent_writes)))
            return [(1.0, 0.0) for _ in texts]

        def embed(self, text):
            return (1.0, 0.0)

    with db.open_db(path) as conn:
        failures = embeddings.refresh_index(conn, "v1", ConcurrentEmbedder())
    assert failures == set()
    assert len(concurrent_writes) == 2
    with db.open_db(path, read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM segment_embeddings").fetchone()[0] == 45


def test_bm25_edge_cases_stopwords_iteration_marks_delimiters_and_single_kanji(tmp_path):
    path = tmp_path / "jp_edges.sqlite3"
    with db.open_db(path) as conn, conn:
        session = db.create_session(conn, 1000)
        rec = db.add_recording(conn, session, "1/mic.wav", 1000, 60, "mic")
        chunk = db.add_chunk(conn, rec, 0, 60)
        s_budget = db.add_segment(conn, chunk, 0, 5, "来期の予算を見直す")
        s_iter = db.add_segment(conn, chunk, 10, 15, "多くの人々が様々な課題を日々議論した")
        s_dot = db.add_segment(conn, chunk, 20, 25, "AI・設計の東京と大阪の拠点")
        s_cat = db.add_segment(conn, chunk, 30, 35, "黒い猫がいた")

    ts = TranscriptSearch(path, "v1")
    # Content word + stopword must still match via OR fallback.
    assert [h.segment_id for h in ts.search_recordings("予算 です").segments] == [s_budget]
    assert [h.segment_id for h in ts.search_recordings("予算 は").segments] == [s_budget]
    # Iteration mark 々 (U+3005).
    for q in ("人々", "様々", "日々"):
        assert [h.segment_id for h in ts.search_recordings(q).segments] == [s_iter]
    # Middle dot ・ and punctuation delimiters (、 /).
    assert [h.segment_id for h in ts.search_recordings("AI 設計").segments] == [s_dot]
    assert [h.segment_id for h in ts.search_recordings("AI・設計").segments] == [s_dot]
    assert [h.segment_id for h in ts.search_recordings("東京/大阪").segments] == [s_dot]
    assert [h.segment_id for h in ts.search_recordings("来期、予算").segments] == [s_budget]
    # Single-character Japanese noun fallback.
    assert [h.segment_id for h in ts.search_recordings("猫").segments] == [s_cat]


def test_legacy_corrupt_and_nonfinite_vectors_and_inverted_time_window(tmp_path):
    import struct

    path, _, seg1 = create_v1_database(tmp_path)
    with closing(sqlite3.connect(path)) as conn, conn:
        for stmt in db._MIGRATE_V1_TO_V2:
            conn.execute(stmt)
        for stmt in db._MIGRATE_V2_TO_V3:
            conn.execute(stmt)
        conn.execute("PRAGMA user_version = 3")
        s2 = db.add_segment(conn, 1, 3, 4, "オーバーフロー行")
        s3 = db.add_segment(conn, 1, 4, 5, "無限大行")
        s4 = db.add_segment(conn, 1, 5, 6, "壊れたJSON行")
        conn.execute("INSERT INTO segment_embeddings VALUES (?, 'v1', 'h', '[1, 0]')", (seg1,))
        conn.execute("INSERT INTO segment_embeddings VALUES (?, 'v1', 'h', '[100000, 0]')", (s2,))
        conn.execute("INSERT INTO segment_embeddings VALUES (?, 'v1', 'h', '[Infinity, 0]')", (s3,))
        conn.execute("INSERT INTO segment_embeddings VALUES (?, 'v1', 'h', '{bad')", (s4,))

    # Migration must succeed by dropping unconvertible rows instead of bricking the DB.
    with db.open_db(path) as conn, conn:
        remaining = [
            row[0] for row in conn.execute("SELECT segment_id FROM segment_embeddings ORDER BY 1")
        ]
        assert remaining == [seg1]
        # Manually inject a raw +Inf FP16 blob (8 dims -> hits Accelerate path too).
        inf_blob = struct.pack("<8e", float("inf"), 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        good_blob = pack_fp16((1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0))
        conn.execute("UPDATE segment_embeddings SET vector=? WHERE segment_id=?", (good_blob, seg1))
        conn.execute("INSERT INTO segment_embeddings VALUES (?, 'v1', 'h', ?)", (s3, inf_blob))

    loads = []

    class Vec8Embedder:
        def embed_query(self, _):
            return (1.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)

    def track_load(model):
        loads.append(model)
        return Vec8Embedder()

    ts = TranscriptSearch(path, "v1", track_load)
    # Inverted since > until returns empty immediately WITHOUT loading the embedder.
    assert ts.search_recordings("青い", since=500.0, until=100.0) == search.Page([])
    assert loads == []

    # +Inf blob must NEVER hijack rank 1!
    hits = [h.segment_id for h in ts.search_recordings("無関係クエリ").segments]
    assert hits == [seg1]


def test_all_tracks_context_does_not_clamp_earlier_staggered_track(tmp_path):
    path = tmp_path / "staggered.sqlite3"
    with db.open_db(path) as conn, conn:
        session = db.create_session(conn, 100)
        sys_rec = db.add_recording(conn, session, "1/system.wav", 100, 30, "system")
        mic_rec = db.add_recording(conn, session, "1/mic.wav", 102, 30, "mic")
        c_sys = db.add_chunk(conn, sys_rec, 0, 30)
        c_mic = db.add_chunk(conn, mic_rec, 0, 30)
        s_sys = db.add_segment(conn, c_sys, 0.5, 1.5, "相手の最初の発言")
        s_mic = db.add_segment(conn, c_mic, 0.5, 1.5, "自分の返答")

    ts = TranscriptSearch(path, "v1")
    merged = ts.get_context(
        mic_rec, 1.0, before_seconds=5.0, after_seconds=5.0, all_tracks=True
    ).segments
    assert [h.segment_id for h in merged] == [s_sys, s_mic]


def test_bm25_single_cjk_runs_alnum_suffixes_coexistence_and_multiterm_ranking(tmp_path):
    path = tmp_path / "single_cjk.sqlite3"
    with db.open_db(path) as conn, conn:
        session = db.create_session(conn, 1000)
        rec = db.add_recording(conn, session, "1/mic.wav", 1000, 120, "mic")
        chunk = db.add_chunk(conn, rec, 0, 120)
        s_jan = db.add_segment(conn, chunk, 0, 2, "来年の1月にリリースします")
        s_nov = db.add_segment(conn, chunk, 2, 3, "11月の予算を確定する")
        s_other_date = db.add_segment(conn, chunk, 3, 5, "1日の3月予定は別件です")
        s_plan_a = db.add_segment(conn, chunk, 6, 8, "A案で進めます")
        s_qa_plan = db.add_segment(conn, chunk, 8, 9, "QA案と案10を確認する")
        s_plan_1 = db.add_segment(conn, chunk, 8.5, 9, "案1を採用する")
        s_first = db.add_segment(conn, chunk, 9, 11, "第1回の定例会議です")
        s_cat_punct = db.add_segment(conn, chunk, 12, 14, "えっ、猫？")
        s_cat_body = db.add_segment(conn, chunk, 15, 17, "黒い猫が部屋の隅にいた")
        s_black_dog = db.add_segment(conn, chunk, 18, 20, "黒い犬")
        s_cat_dog = db.add_segment(conn, chunk, 21, 23, "黒い猫と白い犬がいた")
        s_tokyo_weather = db.add_segment(conn, chunk, 24, 26, "東京の天気")
        s_tokyo_station = db.add_segment(conn, chunk, 27, 29, "東京駅で待ち合わせよう")

    ts = TranscriptSearch(path, "v1")
    # 1. Alphanumeric + 1-char CJK suffixes respect ASCII word boundaries (no 11月/QA案/案10).
    assert [h.segment_id for h in ts.search_recordings("1月").segments] == [s_jan]
    assert s_nov not in [h.segment_id for h in ts.search_recordings("1月").segments]
    assert s_other_date not in [h.segment_id for h in ts.search_recordings("1月").segments]
    assert [h.segment_id for h in ts.search_recordings("A案").segments] == [s_plan_a]
    assert s_qa_plan not in [h.segment_id for h in ts.search_recordings("A案").segments]
    assert [h.segment_id for h in ts.search_recordings("案1").segments] == [s_plan_1]
    assert [h.segment_id for h in ts.search_recordings("第1回").segments] == [s_first]
    # "11月の予算" must NOT be promoted to an AND hit for "1月 予算".
    jan_budget = [h.segment_id for h in ts.search_recordings("1月 予算").segments]
    assert set(jan_budget) == {s_jan, s_nov}
    with db.open_db(path, read_only=True) as conn:
        scores = dict((seg, score) for seg, _, score in db.ranked_segment_matches(conn, "1月 予算"))
        # Both are partial OR hits (scores >= 900), neither promoted to AND (<= 0).
        assert scores[s_nov] > 500.0 and scores[s_jan] > 500.0

    # 2. Single-char CJK query must return BOTH standalone-punctuated and in-word hits,
    # while respecting limit.
    cat_hits = [h.segment_id for h in ts.search_recordings("猫").segments]
    assert {s_cat_punct, s_cat_body, s_cat_dog} == set(cat_hits)
    with db.open_db(path, read_only=True) as conn:
        assert len(db.ranked_segment_matches(conn, "猫", limit=2)) == 2

    # 3. Multi-term queries with 1-char CJK must match AND hits and rank them ABOVE partial OR!
    assert [h.segment_id for h in ts.search_recordings("猫 犬").segments][0] == s_cat_dog
    black_cat = [h.segment_id for h in ts.search_recordings("黒い 猫").segments]
    assert set(black_cat[:2]) == {s_cat_body, s_cat_dog}
    assert black_cat.index(s_black_dog) >= 2
    tokyo_station = [h.segment_id for h in ts.search_recordings("東京 駅").segments]
    assert tokyo_station[0] == s_tokyo_station
    assert tokyo_station.index(s_tokyo_weather) > 0
