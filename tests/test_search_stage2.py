import logging
from dataclasses import replace

import pytest

from mika import agent_logs, db, embeddings, ingest, search
from mika.config import AgentLogs, Asr, Vad, load_config
from mika.embeddings import pack_fp16, text_hash
from mika.search import Cursor, TranscriptSearch
from mika.transcription import ChunkResult, Segment, TranscriptionWorker

MODEL = "v1"


def _store(path, segments, *, vectors=None, session_start=1000.0):
    """segments: list of (recording key, start, end, text); returns {text: segment id}."""
    ids = {}
    with db.open_db(path) as conn, conn:
        session = db.create_session(conn, session_start)
        recordings = {}
        chunks = {}
        for key, start, end, text in segments:
            if key not in recordings:
                recordings[key] = db.add_recording(
                    conn, session, f"{key}.wav", session_start, 600, "mic"
                )
                chunks[key] = db.add_chunk(conn, recordings[key], 0, 600)
            ids[text] = db.add_segment(conn, chunks[key], start, end, text)
        for text, vector in (vectors or {}).items():
            conn.execute(
                "INSERT INTO segment_embeddings VALUES (?, ?, ?, ?)",
                (ids[text], MODEL, text_hash(text), pack_fp16(vector)),
            )
    return ids, recordings


class QueryEmbedder:
    def __init__(self, vector=(1.0, 0.0)):
        self.vector = vector

    def embed_query(self, _):
        return self.vector


class FakeReranker:
    def __init__(self, logits):
        self.logits = logits
        self.calls = []

    def score(self, query, documents):
        self.calls.append((query, list(documents)))
        return (self.logits.get(document, -5.0) for document in documents)


def _ids(page):
    return [hit.segment_id for hit in page.segments]


def test_match_vocabulary_without_reranker(tmp_path):
    path = tmp_path / "s.sqlite3"
    ids, _ = _store(
        path,
        [("a", 0, 1, "青いノートの話"), ("a", 10, 11, "紺色の手帳"), ("a", 20, 21, "天気")],
        vectors={"青いノートの話": (0.6, 0.8), "紺色の手帳": (1.0, 0.0), "天気": (0.0, 1.0)},
    )
    with TranscriptSearch(path, MODEL, lambda _: QueryEmbedder()) as transcripts:
        page = transcripts.search_recordings("青いノート")
        assert {hit.segment_id: hit.match for hit in page.segments} == {
            ids["青いノートの話"]: "strong",
            ids["紺色の手帳"]: "weak",
        }
        assert page.no_match is False
        vector_only = transcripts.search_recordings("存在しない語")
        assert _ids(vector_only) == [ids["紺色の手帳"], ids["青いノートの話"]]
        assert {hit.match for hit in vector_only.segments} == {"weak"}
        assert vector_only.no_match is True
    with TranscriptSearch(path, MODEL) as fts_only:
        empty = fts_only.search_recordings("存在しない語")
        assert empty == search.Page([]) and empty.no_match is False
    # Pages from read_transcript carry no search vocabulary.
    with TranscriptSearch(path, MODEL) as transcripts:
        read = transcripts.read_transcript(1)
        assert all(hit.match is None for hit in read.segments) and read.no_match is False


def test_reranker_tiers_pool_and_negative_logits_never_hide_the_strong_hit(tmp_path):
    path = tmp_path / "s.sqlite3"
    texts = {
        "lex": "青いノートを閉じる",
        "pos": "紺色の手帳を開く",
        "neg_close": "ほぼ同じ意味の別の話",
        "neg_far": "関係ない雑談",
        "beyond": "青いノートの続きをかなり長く話したあとの雑談の最後",
    }
    ids, _ = _store(
        path,
        [("a", i * 10, i * 10 + 1, text) for i, text in enumerate(texts.values())],
        vectors={
            texts["pos"]: (1.0, 0.0),
            texts["neg_close"]: (0.99, 0.141),
            texts["neg_far"]: (0.9, 0.436),
        },
    )
    lex, pos, neg_close, neg_far, beyond = (ids[texts[key]] for key in texts)
    # Stage 1 (RRF): rank-1 hits of FTS (lex) and vectors (pos), then the rank-2 hits.
    conn = _reader(path)
    stage1 = search._fuse(
        db.ranked_segment_matches(conn, "青いノート"),
        search._vector_matches(conn, MODEL, (1.0, 0.0)),
    )
    conn.close()
    assert stage1 == [lex, pos, neg_close, beyond, neg_far]

    reranker = FakeReranker(
        {texts["lex"]: -3.0, texts["pos"]: 2.5, texts["neg_close"]: -0.5, texts["neg_far"]: -0.1}
    )
    loads = []

    def load_reranker(model):
        loads.append(model)
        return reranker

    def make(pool):
        return TranscriptSearch(
            path,
            MODEL,
            lambda _: QueryEmbedder(),
            load_reranker=load_reranker,
            reranker_model="synthetic-reranker",
            rerank_candidates=pool,
        )

    with make(5) as transcripts:
        assert loads == []
        full = transcripts.search_recordings("青いノート", limit=10)
        assert loads == ["synthetic-reranker"]
        # Tier 1 (lexical or logit > 0) by logit desc (beyond: -5 < lex: -3), then tier 2.
        assert _ids(full) == [pos, lex, beyond, neg_far, neg_close]
        assert [hit.match for hit in full.segments] == ["strong"] * 3 + ["weak"] * 2
        assert full.no_match is False
        query, documents = reranker.calls[0]
        assert query == "青いノート"
        assert documents == [texts[key] for key in ("lex", "pos", "neg_close", "beyond", "neg_far")]

        # A negative-logit weak candidate never pushes the only strong hit off a 1-item page.
        reranker.logits[texts["pos"]] = -1.0
        reranker.logits[texts["neg_close"]] = -0.01
        top = transcripts.search_recordings("青いノート", limit=1)
        assert top.segments[0].match == "strong" and top.no_match is False

        # Pagination walks the same final list.
        walked, cursor = [], Cursor()
        while True:
            page = transcripts.search_recordings("青いノート", limit=2, cursor=cursor)
            walked += _ids(page)
            if page.next_cursor is None:
                break
            cursor = page.next_cursor
        assert walked == _ids(transcripts.search_recordings("青いノート", limit=10))

    # Hits beyond the pool keep stage-1 order and are strong only when lexical.
    reranker.logits[texts["pos"]] = 2.5
    reranker.logits[texts["neg_close"]] = -0.5
    with make(3) as transcripts:
        page = transcripts.search_recordings("青いノート", limit=10)
        assert _ids(page) == [pos, lex, neg_close, beyond, neg_far]
        assert [hit.match for hit in page.segments] == [
            "strong",
            "strong",
            "weak",
            "strong",
            "weak",
        ]
        assert len(reranker.calls[-1][1]) == 3


def _reader(path):
    import sqlite3

    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def test_reranker_text_cap_and_no_match_with_reranker(tmp_path):
    path = tmp_path / "s.sqlite3"
    long_text = "長" * 3000
    ids, _ = _store(path, [("a", 0, 1, long_text)], vectors={long_text: (1.0, 0.0)})
    reranker = FakeReranker({})
    with TranscriptSearch(
        path,
        MODEL,
        lambda _: QueryEmbedder(),
        load_reranker=lambda _: reranker,
        reranker_model="r",
    ) as transcripts:
        page = transcripts.search_recordings("無関係")
        assert _ids(page) == [ids[long_text]]
        assert page.segments[0].match == "weak" and page.no_match is True
        assert len(reranker.calls[0][1][0]) == search.RERANK_TEXT_MAX
        reranker.logits[long_text[: search.RERANK_TEXT_MAX]] = 0.3
        page = transcripts.search_recordings("無関係")
        assert page.segments[0].match == "strong" and page.no_match is False


@pytest.mark.parametrize("failure", ["load", "score", "length", "nan"])
def test_reranker_failures_fall_back_to_stage1(tmp_path, caplog, failure):
    path = tmp_path / "s.sqlite3"
    ids, _ = _store(
        path,
        [("a", 0, 1, "青いノート"), ("a", 5, 6, "紺色の手帳")],
        vectors={"紺色の手帳": (1.0, 0.0), "青いノート": (0.0, 1.0)},
    )

    class Broken:
        def score(self, query, documents):
            if failure == "score":
                raise RuntimeError("synthetic")
            if failure == "length":
                return [1.0]
            return [float("nan")] * len(documents)

    def load(_):
        if failure == "load":
            raise RuntimeError("synthetic")
        return Broken()

    with TranscriptSearch(path, MODEL, lambda _: QueryEmbedder()) as plain:
        expected = plain.search_recordings("青いノート")
    with (
        caplog.at_level(logging.WARNING),
        TranscriptSearch(
            path, MODEL, lambda _: QueryEmbedder(), load_reranker=load, reranker_model="r"
        ) as transcripts,
    ):
        page = transcripts.search_recordings("青いノート")
    if failure == "nan":
        # Non-finite logits count as "no evidence": lexical hits stay strong and first.
        assert _ids(page)[0] == ids["青いノート"]
        assert [hit.match for hit in page.segments] == ["strong", "weak"]
    else:
        assert page == expected
        assert "reranker" in caplog.text or "rerank" in caplog.text


def test_reranker_settings_are_validated(tmp_path):
    path = tmp_path / "s.sqlite3"
    _store(path, [("a", 0, 1, "本文")])
    with pytest.raises(ValueError, match="reranker_model"):
        TranscriptSearch(path, MODEL, load_reranker=lambda _: FakeReranker({}))
    with pytest.raises(ValueError, match="reranker_model"):
        TranscriptSearch(path, MODEL, load_reranker=lambda _: FakeReranker({}), reranker_model=" ")
    for bad in (0, -1, search.RERANK_MAX + 1, True, 2.0):
        with pytest.raises(ValueError, match="rerank_candidates"):
            TranscriptSearch(path, MODEL, rerank_candidates=bad)


def test_overlapping_duplicate_windows_keep_the_strong_hit(tmp_path):
    path = tmp_path / "s.sqlite3"
    ids, _ = _store(
        path,
        [
            ("a", 0, 10, "紺色の手帳を開く場面"),  # weak, ranked first by the vector
            ("a", 2, 12, "青いノートを開く場面"),  # strong, overlaps 8/10 with the weak one
            ("a", 3, 11, "青いノートを開く場面の再認識"),  # strong, overlaps the strong one
            ("b", 0, 10, "青いノートの別録音"),  # another recording: never a duplicate
            ("a", 9, 20, "青いノートで締める"),  # strong, overlaps 3/10: kept
        ],
        vectors={"紺色の手帳を開く場面": (1.0, 0.0)},
    )
    with TranscriptSearch(path, MODEL, lambda _: QueryEmbedder()) as transcripts:
        page = transcripts.search_recordings("青いノート")
    order = _ids(page)
    assert ids["紺色の手帳を開く場面"] not in order
    assert ids["青いノートの別録音"] in order and ids["青いノートで締める"] in order
    kept = {ids["青いノートを開く場面"], ids["青いノートを開く場面の再認識"]} & set(order)
    assert len(kept) == 1
    assert all(hit.match == "strong" for hit in page.segments)

    # A weak pool item never removes a strong lexical hit that sits beyond the pool.
    reranked = search._rerank([10, 20], {20}, {10: -1.0}, 1)
    assert reranked == ([10, 20], {20})

    class Row(dict):
        pass

    rows = {
        10: Row(recording_id=1, start_seconds=0.0, end_seconds=10.0),
        20: Row(recording_id=1, start_seconds=1.0, end_seconds=9.0),
    }
    assert search._drop_overlapping([10, 20], {20}, rows) == [20]
    assert search._drop_overlapping([10, 20], {10, 20}, rows) == [10]
    assert search._drop_overlapping([10, 20], set(), rows) == [10]


def test_search_many_batches_embeddings_in_one_pass_and_matches_single_searches(tmp_path):
    path = tmp_path / "s.sqlite3"
    ids, recordings = _store(
        path,
        [
            ("a", 0, 1, "API設計の議論"),
            ("a", 5, 6, "v2対応の予定"),
            ("b", 0, 1, "紺色の手帳"),
            ("b", 30, 31, "青いノート"),
        ],
        vectors={"紺色の手帳": (1.0, 0.0), "青いノート": (0.6, 0.8), "API設計の議論": (0.0, 1.0)},
    )
    batches, singles = [], []

    class Batch:
        def embed_queries(self, texts):
            batches.append(list(texts))
            return [(1.0, 0.0) if "ノート" in text else (0.0, 1.0) for text in texts]

        def embed_query(self, text):
            singles.append(text)
            return (1.0, 0.0) if "ノート" in text else (0.0, 1.0)

    with TranscriptSearch(path, MODEL, lambda _: Batch()) as transcripts:
        queries = (q for q in ["青いノート", "  ", "API設計"])
        pages = transcripts.search_many(queries, limit=5)
        assert batches == [["青いノート", "API設計"]] and singles == []
        assert pages[1] == search.Page([])
        assert pages[0] == transcripts.search_recordings("青いノート", limit=5)
        assert pages[2] == transcripts.search_recordings("API設計", limit=5)
        assert singles == ["青いノート", "API設計"]

        scoped = transcripts.search_many(
            ["青いノート", "API設計"], recording_id=recordings["b"], limit=5
        )
        assert {hit.recording_id for page in scoped for hit in page.segments} == {recordings["b"]}
        assert transcripts.search_many(["青いノート"], session_id=999) == [search.Page([])]

        for bad in ([], ["a"] * 6, "青いノート", ["ok", 3]):
            with pytest.raises(ValueError):
                transcripts.search_many(bad)
        for scope in ({"session_id": True}, {"recording_id": 2**63}, {"session_id": "1"}):
            with pytest.raises(ValueError):
                transcripts.search_many(["青いノート"], **scope)
            with pytest.raises(ValueError):
                transcripts.search_recordings("青いノート", **scope)


def test_scope_filters_apply_to_fts_vector_scan_and_snapshot(tmp_path):
    from mika import vector_snapshot

    path = tmp_path / "s.sqlite3"
    with db.open_db(path) as conn, conn:
        first = db.create_session(conn, 1000)
        second = db.create_session(conn, 2000)
        rec_a = db.add_recording(conn, first, "a.wav", 1000, 60, "mic")
        rec_b = db.add_recording(conn, first, "b.wav", 1000, 60, "system")
        rec_c = db.add_recording(conn, second, "c.wav", 2000, 60, "mic")
        made = {}
        for recording in (rec_a, rec_b, rec_c):
            chunk = db.add_chunk(conn, recording, 0, 60)
            for offset, text in ((1, "予算の話"), (20, "まったく別の話題")):
                segment = db.add_segment(conn, chunk, offset, offset + 1, text)
                made[(recording, offset)] = segment
                conn.execute(
                    "INSERT INTO segment_embeddings VALUES (?, ?, 'h', ?)",
                    (segment, MODEL, pack_fp16((1.0, 0.0) if offset == 20 else (0.0, 1.0))),
                )

    def recordings_of(page):
        return {hit.recording_id for hit in page.segments}

    with TranscriptSearch(path, MODEL, lambda _: QueryEmbedder()) as transcripts:
        for build in (False, True):
            if build:
                with db.open_db(path, create=False) as conn:
                    vector_snapshot.build_snapshot(conn, tmp_path, MODEL)
            assert recordings_of(transcripts.search_recordings("予算")) == {rec_a, rec_b, rec_c}
            assert recordings_of(transcripts.search_recordings("予算", session_id=first)) == {
                rec_a,
                rec_b,
            }
            only_b = transcripts.search_recordings("予算", recording_id=rec_b)
            assert recordings_of(only_b) == {rec_b} and len(only_b.segments) == 2
            both = transcripts.search_recordings("予算", session_id=second, recording_id=rec_b)
            assert both == search.Page([])
            timed = transcripts.search_recordings(
                "予算", session_id=second, since=2010.0, until=2030.0
            )
            assert _ids(timed) == [made[(rec_c, 20)]]
            assert (transcripts._snapshot is not None) is build


def test_one_shot_iterators_are_materialized_once():
    assert embeddings.unit_vector(x for x in (3.0, 4.0)) == (0.6, 0.8)
    assert embeddings.pack_fp16(x for x in (1.0, 0.0)) == pack_fp16((1.0, 0.0))

    class Batch:
        def embed_documents(self, texts):
            return [(1.0, 0.0) for _ in texts]

        def embed(self, text):
            return (0.0, 1.0)

    assert embeddings.encode_documents(Batch(), (t for t in ["a", "b"])) == [
        (1.0, 0.0),
        (1.0, 0.0),
    ]
    assert embeddings.encode_documents(Batch(), iter([])) == []
    assert embeddings.encode_queries(Batch(), (t for t in ["a", "b"])) == [
        (0.0, 1.0),
        (0.0, 1.0),
    ]
    assert search._fuse((x for x in [(1, 0.0, -1.0), (2, 0.0, -0.5)]), iter([(2, 0.0, 1.0)])) == [
        2,
        1,
    ]


def test_blank_agent_conversation_id_matches_nothing(tmp_path):
    config = load_config()
    with db.open_db(config.db_path) as conn, conn:
        for conversation in ("", " ", "real"):
            conn.execute(
                """INSERT INTO agent_messages(source, conversation_id, message_id, timestamp,
                role, text) VALUES ('codex', ?, ?, '2026-01-01T00:00:00Z', 'user', 'synthetic')""",
                (conversation, "m" + conversation),
            )
    logs = agent_logs.AgentLogSearch(
        config.db_path, AgentLogs(enabled=True, codex=True, codex_paths=())
    )
    assert logs.read("codex", "").messages == []
    assert logs.read("codex", "   ").messages == []
    assert [m.conversation_id for m in logs.read("codex", "real").messages] == ["real"]


@pytest.mark.parametrize(
    "query,text",
    [
        ("API設計", "新しいAPI設計の方針"),
        ("v2対応", "V2対応版を出す"),
        ("Python3.12で", "Python3.12で動かす"),
        ("gpt系", "GPT系のモデルを試す"),
        ("ＡＰＩ設計", "API設計を見直す"),
    ],
)
def test_japanese_ascii_mixed_identifiers_are_found_lexically(tmp_path, query, text):
    path = tmp_path / "mixed.sqlite3"
    ids, _ = _store(path, [("a", 0, 1, text), ("a", 5, 6, "関係のない話題"), ("a", 9, 10, "設計")])
    with TranscriptSearch(path, MODEL) as transcripts:
        page = transcripts.search_recordings(query)
    assert _ids(page)[0] == ids[text]
    assert page.segments[0].match == "strong"


def test_unindexed_rows_are_found_and_synced_while_chunks_keep_arriving(tmp_path, write_wav):
    model_path = tmp_path / "asr"
    model_path.mkdir()
    config = replace(load_config(), asr=Asr(model_path=str(model_path)), vad=Vad(enabled=False))
    session = ingest.start(config, 100)
    for name in ("one.wav", "two.wav"):
        write_wav(config.audio_dir / f"{session}/{name}", 16_000)
        ingest.add(config, session, "mic", 100, f"{session}/{name}")
    with db.open_db(config.db_path) as conn, conn:
        recording = db.add_recording(conn, session, "raw.wav", 100, 10, "system")
        chunk = db.add_chunk(conn, recording, 0, 10)
        # Written by raw SQL, so it has no BM25 tokens yet.
        conn.execute(
            "INSERT INTO segments(chunk_id, start_seconds, end_seconds, text) VALUES (?, 1, 2, ?)",
            (chunk, "外部で書いた議事メモ"),
        )
        assert db.update_chunk_state(conn, chunk, "pending", "processing")
        assert db.update_chunk_state(conn, chunk, "processing", "done")
    with TranscriptSearch(config.db_path, MODEL) as transcripts:
        # Zero FTS hits still reach the unindexed fallback.
        assert [hit.text for hit in transcripts.search_recordings("議事メモ").segments] == [
            "外部で書いた議事メモ"
        ]

    class Asr_:
        def transcribe(self, pcm, sample_rate):
            return [Segment(0, 0.5, "通常の本文")]

    worker = TranscriptionWorker(config, load_asr=lambda _: Asr_())
    assert worker.run_once() == ChunkResult(1)
    with db.open_db(config.db_path, read_only=True) as conn:
        assert (
            conn.execute(
                """SELECT COUNT(*) FROM segments s
                LEFT JOIN segment_bm25 b ON b.segment_id = s.id WHERE b.segment_id IS NULL"""
            ).fetchone()[0]
            == 0
        )
        assert [row[0] for row in db.ranked_segment_matches(conn, "議事 メモ")]


def test_temporal_dedupe_runs_after_tiering_and_keeps_the_strong_hit(tmp_path):
    path = tmp_path / "s.sqlite3"
    # The vector-only hit is stored first, so it wins the stage-1 tie (same start, lower id).
    ids, _ = _store(
        path,
        [("a", 12, 13, "紺色の手帳を開く"), ("a", 10, 11, "青いノートを閉じる")],
        vectors={"紺色の手帳を開く": (1.0, 0.0)},
    )
    weak, strong = ids["紺色の手帳を開く"], ids["青いノートを閉じる"]
    with TranscriptSearch(path, MODEL, lambda _: QueryEmbedder()) as transcripts:
        assert _ids(transcripts.search_recordings("青いノート")) == [weak, strong]
        page = transcripts.search_recordings("青いノート", dedupe_seconds=5.0)
        assert _ids(page) == [strong]
        assert page.segments[0].match == "strong" and page.no_match is False


def test_embedder_load_is_published_only_once_settled_and_not_after_close(tmp_path):
    import threading

    path = tmp_path / "s.sqlite3"
    _store(path, [("a", 0, 1, "本文")], vectors={"本文": (1.0, 0.0)})
    entered, release = threading.Event(), threading.Event()
    loads = []
    model = QueryEmbedder()

    def slow_load(name):
        loads.append(name)
        entered.set()
        assert release.wait(5)
        return model

    transcripts = TranscriptSearch(path, MODEL, slow_load)
    seen = []
    first = threading.Thread(target=lambda: seen.append(transcripts.embedder))
    first.start()
    assert entered.wait(5)
    second = threading.Thread(target=lambda: seen.append(transcripts.embedder))
    second.start()
    second.join(0.2)
    # The concurrent caller waits for the load instead of running without the model.
    assert seen == []
    release.set()
    first.join(5)
    second.join(5)
    assert seen == [model, model] and loads == [MODEL]
    transcripts.close()
    assert transcripts.embedder is None

    unused = TranscriptSearch(
        path,
        MODEL,
        lambda _: pytest.fail("loaded after close"),
        load_reranker=slow_load,
        reranker_model="r",
    )
    unused.close()
    assert unused.embedder is None and unused.reranker is None


def test_adapters_that_fail_to_load_during_inference_are_disabled_once(tmp_path, caplog):
    path = tmp_path / "s.sqlite3"
    ids, _ = _store(
        path,
        [("a", 0, 1, "青いノート"), ("a", 5, 6, "紺色の手帳")],
        vectors={"紺色の手帳": (1.0, 0.0), "青いノート": (0.0, 1.0)},
    )
    calls = {"embed": 0, "score": 0}
    closed = []

    def unavailable():
        try:
            raise ImportError("synthetic missing runtime")
        except ImportError as exc:
            raise RuntimeError("the local model runtime is unavailable") from exc

    class LazyEmbedder:
        def embed_query(self, _):
            calls["embed"] += 1
            unavailable()

        def close(self):
            closed.append("embedder")

    class LazyReranker:
        def score(self, query, documents):
            calls["score"] += 1
            unavailable()

        def close(self):
            closed.append("reranker")

    with caplog.at_level(logging.WARNING):
        with TranscriptSearch(
            path,
            MODEL,
            lambda _: LazyEmbedder(),
            load_reranker=lambda _: LazyReranker(),
            reranker_model="r",
        ) as transcripts:
            first = transcripts.search_recordings("青いノート")
            assert _ids(first) == [ids["青いノート"]]
            assert calls == {"embed": 1, "score": 1}
            assert caplog.text.count("could not load") == 2
            for _ in range(3):
                assert transcripts.search_recordings("青いノート") == first
            assert calls == {"embed": 1, "score": 1}
            assert caplog.text.count("could not load") == 2
    assert sorted(closed) == ["embedder", "reranker"]

    # Errors about one query or one batch are not load failures; the adapter stays on.
    class Picky(QueryEmbedder):
        def embed_query(self, text):
            calls["embed"] += 1
            if text == "壊す":
                raise ValueError("synthetic bad query")
            return self.vector

    calls["embed"] = 0
    with TranscriptSearch(path, MODEL, lambda _: Picky()) as transcripts:
        transcripts.search_recordings("壊す")
        assert _ids(transcripts.search_recordings("青いノート"))[1:] == [ids["紺色の手帳"]]
        assert calls["embed"] == 2


def _embedding_rows(path):
    with db.open_db(path, read_only=True) as conn:
        return conn.execute(
            "SELECT segment_id, model FROM segment_embeddings ORDER BY segment_id"
        ).fetchall()


def _many_segments(path, count=70):
    with db.open_db(path) as conn, conn:
        session = db.create_session(conn, 100)
        rec = db.add_recording(conn, session, "mic.wav", 100, 600, "mic")
        chunk = db.add_chunk(conn, rec, 0, 600)
        return [db.add_segment(conn, chunk, i, i + 0.5, f"発言{i}") for i in range(count)]


class _Fixed:
    def embed(self, text):
        return (1.0, 0.0)


def test_broken_new_model_keeps_the_existing_index_and_raises_the_root_cause(tmp_path):
    path = tmp_path / "s.sqlite3"
    segments = _many_segments(path)
    with db.open_db(path) as conn:
        assert embeddings.refresh_index(conn, "old", _Fixed()) == set()
    before = _embedding_rows(path)
    assert len(before) == len(segments)
    attempts = []

    class Broken:
        def embed(self, text):
            attempts.append(text)
            raise OSError("model.onnx is missing")

    with db.open_db(path) as conn:
        with pytest.raises(embeddings.EmbeddingError, match="OSError: model.onnx is missing"):
            embeddings.refresh_index(conn, "new", Broken())
    # Only the first batch was tried, and the old vectors are still there.
    assert len(attempts) <= 32
    assert _embedding_rows(path) == before
    with db.open_db(path, read_only=True) as conn:
        assert embeddings.has_pending_embeddings(conn, "new")


def test_model_switch_never_leaves_vectors_of_two_models(tmp_path):
    path = tmp_path / "s.sqlite3"
    segments = _many_segments(path)
    with db.open_db(path) as conn:
        assert embeddings.refresh_index(conn, "old", _Fixed()) == set()
    batches = []

    class Switching:
        def embed_documents(self, texts):
            batches.append(len(texts))
            rows = _embedding_rows(path)
            if len(batches) == 1:
                # Nothing is deleted before the new model has encoded its first batch.
                assert {row["model"] for row in rows} == {"old"}
            elif len(batches) == 2:
                # The first write replaced every vector of the old model.
                assert {row["model"] for row in rows} == {"new"}
                # A concurrent indexer of the old model writes one row meanwhile.
                with db.open_db(path) as other, other:
                    other.execute(
                        "UPDATE segment_embeddings SET model = 'old' WHERE segment_id = ?",
                        (segments[0],),
                    )
            return [(0.0, 1.0) for _ in texts]

        def embed(self, text):
            return (0.0, 1.0)

    with db.open_db(path) as conn:
        embeddings.refresh_index(conn, "new", Switching())
    rows = _embedding_rows(path)
    assert {row["model"] for row in rows} == {"new"}
    with db.open_db(path) as conn:
        assert embeddings.has_pending_embeddings(conn, "new")
        assert embeddings.refresh_index(conn, "new", Switching()) == set()
        assert not embeddings.has_pending_embeddings(conn, "new")
    assert len(_embedding_rows(path)) == len(segments)


def test_one_bad_text_in_a_batch_is_still_isolated(tmp_path):
    path = tmp_path / "s.sqlite3"
    segments = _many_segments(path, count=5)

    class OneBad:
        def embed(self, text):
            if text == "発言2":
                raise ValueError("synthetic bad text")
            return (1.0, 0.0)

    class AllBadDifferently:
        def embed(self, text):
            raise ValueError(f"cannot encode {text}")

    with db.open_db(path) as conn:
        failures = embeddings.refresh_index(conn, "m", OneBad())
        assert [key[0] for key in failures] == [segments[2]]
        conn.execute("DELETE FROM segment_embeddings")
        conn.commit()
        assert len(embeddings.refresh_index(conn, "m", AllBadDifferently())) == 5


def test_context_window_re_embeds_rows_whose_neighbours_change(tmp_path):
    path = tmp_path / "s.sqlite3"
    window = 15.0
    with db.open_db(path) as conn, conn:
        session = db.create_session(conn, 100)
        rec = db.add_recording(conn, session, "mic.wav", 100, 600, "mic")
        chunk = db.add_chunk(conn, rec, 0, 600)
        first = db.add_segment(conn, chunk, 0, 1, "最初の発言")
        neighbour = db.add_segment(conn, chunk, 5, 6, "隣の発言")
        db.add_segment(conn, chunk, 300, 301, "離れた発言")

    def stored_hashes(conn):
        return dict(conn.execute("SELECT segment_id, text_hash FROM segment_embeddings"))

    def expected_hashes(conn):
        return {
            row["id"]: embeddings.text_hash(
                embeddings.contextual_text(
                    conn,
                    row["id"],
                    row["recording_id"],
                    row["start_seconds"],
                    row["text"],
                    window,
                )
            )
            for row in conn.execute("SELECT * FROM segments")
        }

    with db.open_db(path) as conn:
        embeddings.refresh_index(conn, "m", _Fixed(), context_window_seconds=window)
        assert stored_hashes(conn) == expected_hashes(conn)
        assert not embeddings.has_pending_embeddings(conn, "m", context_window_seconds=window)
        # Removing a neighbour leaves no missing row, but changes the first row's context.
        with conn:
            conn.execute("DELETE FROM segments WHERE id = ?", (neighbour,))
        assert embeddings.has_pending_embeddings(conn, "m", context_window_seconds=window)
        embeddings.refresh_index(conn, "m", _Fixed(), context_window_seconds=window)
        assert stored_hashes(conn) == expected_hashes(conn)
        # Adding a neighbour re-embeds the existing row too, not only the new one.
        with conn:
            db.add_segment(conn, chunk, 3, 4, "新しい隣")
        old = stored_hashes(conn)[first]
        embeddings.refresh_index(conn, "m", _Fixed(), context_window_seconds=window)
        assert stored_hashes(conn) == expected_hashes(conn)
        assert stored_hashes(conn)[first] != old
        assert not embeddings.has_pending_embeddings(conn, "m", context_window_seconds=window)


def test_streamed_context_matches_the_per_row_lookup(tmp_path):
    import random

    path = tmp_path / "s.sqlite3"
    rng = random.Random(3)
    with db.open_db(path) as conn, conn:
        session = db.create_session(conn, 100)
        chunks = [
            db.add_chunk(conn, db.add_recording(conn, session, f"{i}.wav", 100, 600, "mic"), 0, 600)
            for i in range(3)
        ]
        for index in range(200):
            start = float(rng.choice([rng.uniform(0, 500), 10.0, 10.0 + 15.0]))
            db.add_segment(conn, rng.choice(chunks), start, start + 1, "語" * rng.randint(1, 300))
        conn.execute("UPDATE segments SET recording_id = NULL WHERE id % 17 = 0")
    with db.open_db(path, read_only=True) as conn:
        for window in (0.0, 15.0, 1e9):
            streamed = {
                row["id"]: source for row, source in embeddings._contextual_rows(conn, window)
            }
            expected = {
                row["id"]: embeddings.contextual_text(
                    conn, row["id"], row["recording_id"], row["start_seconds"], row["text"], window
                )
                for row in conn.execute("SELECT * FROM segments")
            }
            assert streamed == expected


def test_no_match_covers_the_whole_result_and_an_empty_page_is_false(tmp_path):
    path = tmp_path / "s.sqlite3"
    ids, _ = _store(
        path,
        [("a", 0, 1, "青いノートの話"), ("a", 10, 11, "紺色の手帳"), ("a", 20, 21, "天気")],
        vectors={"青いノートの話": (0.6, 0.8), "紺色の手帳": (1.0, 0.0), "天気": (0.0, 1.0)},
    )
    with TranscriptSearch(path, MODEL, lambda _: QueryEmbedder()) as transcripts:
        first = transcripts.search_recordings("青いノート", limit=1)
        assert _ids(first) == [ids["青いノートの話"]] and first.no_match is False
        # Page 2 holds only weak hits, but the search has a strong one on page 1.
        second = transcripts.search_recordings("青いノート", limit=1, cursor=first.next_cursor)
        assert [hit.match for hit in second.segments] == ["weak"]
        assert second.no_match is False
        weak = transcripts.search_recordings("存在しない語", limit=1)
        assert weak.segments and weak.no_match is True
        # A cursor past the end yields an empty page, which never claims "no match".
        past = transcripts.search_recordings("存在しない語", cursor=Cursor(50))
        assert past == search.Page([]) and past.no_match is False


def test_a_model_that_cannot_load_is_tried_once_per_search_instance(tmp_path, caplog):
    path = tmp_path / "s.sqlite3"
    ids, _ = _store(
        path,
        [("a", 0, 1, "青いノート"), ("a", 5, 6, "紺色の手帳")],
        vectors={"紺色の手帳": (1.0, 0.0), "青いノート": (0.0, 1.0)},
    )
    attempts = {"embed": 0, "rerank": 0}

    def load(kind):
        # Adapters load lazily on first use; this model's files are missing.
        attempts[kind] += 1
        raise embeddings.ModelLoadError("synthetic: model file is missing")

    class LazyEmbedder:
        def embed_queries(self, texts):
            load("embed")

        def embed_query(self, text):
            load("embed")

    class LazyReranker:
        def score(self, query, documents):
            load("rerank")

    with caplog.at_level(logging.WARNING):
        with TranscriptSearch(
            path,
            MODEL,
            lambda _: LazyEmbedder(),
            load_reranker=lambda _: LazyReranker(),
            reranker_model="r",
        ) as transcripts:
            pages = transcripts.search_many(["青いノート", "紺色", "手帳"])
            assert _ids(pages[0]) == [ids["青いノート"]]
            assert attempts == {"embed": 1, "rerank": 1}
            for _ in range(3):
                transcripts.search_many(["青いノート", "紺色"])
                transcripts.search_recordings("青いノート")
            assert attempts == {"embed": 1, "rerank": 1}
    assert caplog.text.count("could not load") == 2


def test_a_batch_that_cannot_load_is_not_retried_per_text(tmp_path):
    batches = []

    class BatchBroken:
        def embed_documents(self, texts):
            batches.append(len(texts))
            raise embeddings.ModelLoadError("synthetic: model file is missing")

        def embed(self, text):
            pytest.fail("a model that cannot load was retried per text")

    assert embeddings.encode_documents(BatchBroken(), ["a", "b", "c"]) == [None] * 3
    path = tmp_path / "s.sqlite3"
    _many_segments(path, count=40)
    with db.open_db(path) as conn:
        with pytest.raises(embeddings.EmbeddingError, match="ModelLoadError"):
            embeddings.refresh_index(conn, "m", BatchBroken())
    assert batches == [3, 32]
    assert _embedding_rows(path) == []


def test_a_load_failure_on_a_one_text_batch_stops_and_keeps_vectors(tmp_path):
    path = tmp_path / "s.sqlite3"
    _many_segments(path, count=1)
    with db.open_db(path) as conn:
        assert embeddings.refresh_index(conn, "old", _Fixed()) == set()
    before = _embedding_rows(path)

    class Broken:
        def embed(self, text):
            raise embeddings.ModelLoadError("synthetic: tokenizer.json is missing")

    with db.open_db(path) as conn:
        with pytest.raises(embeddings.EmbeddingError, match="tokenizer.json is missing"):
            embeddings.refresh_index(conn, "new", Broken())
    assert _embedding_rows(path) == before


def test_input_errors_on_the_whole_first_batch_do_not_stop_later_batches(tmp_path):
    path = tmp_path / "s.sqlite3"
    segments = _many_segments(path, count=40)

    class FirstRowsTooLong:
        def embed(self, text):
            if int(text.removeprefix("発言")) < 32:
                raise ValueError("synthetic: input is too long")
            return (1.0, 0.0)

    with db.open_db(path) as conn:
        failures = embeddings.refresh_index(conn, "m", FirstRowsTooLong())
    assert sorted(key[0] for key in failures) == segments[:32]
    assert [row["segment_id"] for row in _embedding_rows(path)] == segments[32:]
