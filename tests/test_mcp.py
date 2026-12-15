import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing

import anyio
import pytest
from legacy_db import create_v1_database
from mcp import ClientSession
from mcp.client import stdio
from mcp.client.stdio import StdioServerParameters, stdio_client

from mika import db, ingest
from mika.config import load_config
from mika.retention import expire_audio

COMMAND = ["-m", "mika", "mcp", "--db"]
QUERY = "青いノート"
LONG_TEXT = QUERY + "記" * 1800
OVERSIZE_TEXT = "長文" * 1200


def test_stdio_search_read_context_pagination_and_shutdown(write_wav, tmp_path, monkeypatch):
    config = load_config()
    session_id = ingest.start(config, 100)
    name = f"{session_id}/mic.wav"
    source = write_wav(config.audio_dir / name, 390 * 16_000)
    recording = ingest.add(config, session_id, "mic", 100, name)
    ingest.end(config, session_id, 500)
    with db.open_db(config.db_path) as conn:
        with conn:
            for chunk in conn.execute(
                "SELECT id, start_seconds, end_seconds FROM chunks WHERE recording_id=?",
                (recording,),
            ).fetchall():
                assert db.update_chunk_state(conn, chunk["id"], "pending", "processing")
                assert db.update_chunk_state(conn, chunk["id"], "processing", "done")
                for second in range(int(chunk["start_seconds"]), int(chunk["end_seconds"])):
                    if second < 25:
                        db.add_segment(conn, chunk["id"], second, second + 0.5, LONG_TEXT)
                    if second in (100, 305, 380):
                        db.add_segment(conn, chunk["id"], second, second + 0.5, "離れた時刻")

            other = db.add_recording(conn, session_id, "other.wav", 100, 250, "system")
            chunk = db.add_chunk(conn, other, 0, 250)
            for second in range(205):
                db.add_segment(conn, chunk, second, second + 0.5, "短い本文")
            db.add_segment(conn, chunk, 205, 206, OVERSIZE_TEXT)
        expire_audio(conn, config.audio_dir, 1, 500 + 86_400)
        assert db.get_recording(conn, recording)["deleted_at"] is not None
    assert not source.exists()
    before_db = config.db_path.read_bytes()

    wire = []
    parse_line = stdio._parse_line

    def record_line(line):
        message = parse_line(line)
        wire.append((json.loads(line), message))
        return message

    processes = []
    create_process = stdio._create_platform_compatible_process

    async def record_process(*args, **kwargs):
        process = await create_process(*args, **kwargs)
        processes.append(process)
        return process

    notifications = []
    send_notification = ClientSession.send_notification

    async def record_notification(client, notification, **kwargs):
        notifications.append(notification.model_dump(by_alias=True)["method"])
        await send_notification(client, notification, **kwargs)

    monkeypatch.setattr(stdio, "_parse_line", record_line)
    monkeypatch.setattr(stdio, "_create_platform_compatible_process", record_process)
    monkeypatch.setattr(ClientSession, "send_notification", record_notification)

    async def exercise(errlog):
        # Explicit database selection is exercised with a different configured data directory.
        params = StdioServerParameters(
            command=sys.executable,
            args=[*COMMAND, str(config.db_path)],
            env={"MIKA_DATA_DIR": str(tmp_path / "unused")},
        )
        with anyio.fail_after(20):
            async with stdio_client(params, errlog=errlog) as (read, write):
                async with ClientSession(read, write) as client:
                    info = await client.initialize()
                    assert info.server_info.name == "mika"
                    assert notifications == ["notifications/initialized"]
                    tools = await client.list_tools()
                    assert {tool.name for tool in tools.tools} == {
                        "list_sessions",
                        "search_recordings",
                        "read_transcript",
                        "get_context",
                    }

                    async def call(name, **arguments):
                        result = await client.call_tool(name, arguments)
                        assert not result.is_error, result
                        assert result.content == []
                        page = result.structured_content
                        assert len(page["segments"]) <= 200
                        assert all(len(item["text"]) <= 2000 for item in page["segments"])
                        assert sum(len(item["text"]) for item in page["segments"]) <= 40_000
                        assert page["truncated"] == (page["next_cursor"] is not None)
                        return page

                    found = await call("search_recordings", query=QUERY)
                    assert len(found["segments"]) == 10
                    assert found["truncated"]
                    first = found["segments"][0]
                    assert (first["recording_id"], first["track"], first["text"]) == (
                        recording,
                        "mic",
                        LONG_TEXT,
                    )
                    assert (first["start_seconds"], first["end_seconds"]) == (0, 0.5)

                    capped = await call("search_recordings", query="短い本文", limit=100)
                    assert len(capped["segments"]) == 50
                    assert capped["truncated"]
                    more = await call(
                        "search_recordings",
                        query="短い本文",
                        limit=100,
                        cursor=capped["next_cursor"],
                    )
                    assert len(more["segments"]) == 50
                    assert more["segments"][0]["start_seconds"] == 50

                    page = await call("read_transcript", recording_id=other)
                    assert len(page["segments"]) == 200
                    assert page["truncated"]
                    tail = await call(
                        "read_transcript", recording_id=other, cursor=page["next_cursor"]
                    )
                    assert [s["start_seconds"] for s in tail["segments"]] == list(range(200, 206))
                    assert tail["segments"][-1]["text"] == OVERSIZE_TEXT[:2000]
                    assert tail["truncated"]
                    end = await call(
                        "read_transcript", recording_id=other, cursor=tail["next_cursor"]
                    )
                    assert end["segments"][0]["text_offset"] == 2000
                    assert end["segments"][0]["text"] == OVERSIZE_TEXT[2000:]
                    assert not end["truncated"]

                    for name, args in (
                        ("read_transcript", {"recording_id": recording}),
                        ("get_context", {"recording_id": recording, "seconds": 20}),
                        ("search_recordings", {"query": QUERY, "limit": 50}),
                    ):
                        page = await call(name, **args)
                        assert page["truncated"]
                        assert sum(len(s["text"]) for s in page["segments"]) == 40_000
                        continued = await call(name, **args, cursor=page["next_cursor"])
                        last = page["segments"][-1]
                        resumed = continued["segments"][0]
                        assert last["segment_id"] == resumed["segment_id"]
                        assert last["text"] + resumed["text"] == LONG_TEXT
                        assert not continued["truncated"]
                        assert {
                            s["recording_id"] for s in page["segments"] + continued["segments"]
                        } == {recording}
                        if name == "get_context":
                            assert all(s["start_seconds"] < 25 for s in continued["segments"])

                    window = await call(
                        "get_context",
                        recording_id=recording,
                        seconds=20,
                        before_seconds=999,
                        after_seconds=999,
                    )
                    after = await call(
                        "get_context",
                        recording_id=recording,
                        seconds=20,
                        before_seconds=999,
                        after_seconds=999,
                        cursor=window["next_cursor"],
                    )
                    assert [s["start_seconds"] for s in after["segments"][-2:]] == [100, 305]

                    empty = {"segments": [], "truncated": False, "next_cursor": None}
                    for unknown in (2**63, -(2**63) - 1):
                        assert await call("read_transcript", recording_id=unknown) == empty
                        assert await call("get_context", recording_id=unknown, seconds=0) == empty

                    # Verify time filters, dedupe_seconds, and dual-track session context over MCP.
                    deduped = await call("search_recordings", query=QUERY, dedupe_seconds=30.0)
                    assert len(deduped["segments"]) == 1
                    assert deduped["segments"][0]["session_id"] == session_id
                    assert deduped["segments"][0]["recorded_at"] == 100
                    filtered = await call(
                        "search_recordings", query="離れた時刻", since=400.0, until=500.0
                    )
                    assert [s["start_seconds"] for s in filtered["segments"]] == [305, 380]
                    merged_ctx = await call(
                        "get_context",
                        recording_id=recording,
                        seconds=100,
                        before_seconds=2,
                        after_seconds=2,
                        all_tracks=True,
                    )
                    assert {s["track"] for s in merged_ctx["segments"]} == {"mic", "system"}

    with (tmp_path / "server.stderr").open("w+") as errlog:
        anyio.run(exercise, errlog)
        errlog.seek(0)
        assert errlog.read() == ""
    (process,) = processes
    assert process.returncode == 0
    assert len(wire) == 23
    for line, parsed in wire:
        assert not isinstance(parsed, Exception)
        assert line["jsonrpc"] == "2.0"
        assert "id" in line and "result" in line
    assert len({line["id"] for line, _ in wire}) == len(wire)
    assert config.db_path.read_bytes() == before_db
    assert not (tmp_path / "unused").exists()


def test_stdio_refuses_v1_without_migrating(tmp_path):
    path, _, _ = create_v1_database(tmp_path)
    original = path.read_bytes()
    run = subprocess.run(
        [sys.executable, *COMMAND, str(path)],
        input="",
        capture_output=True,
        text=True,
        timeout=10,
        env=os.environ,
    )
    assert run.returncode == 1
    assert run.stdout == ""
    assert "schema version 1" in run.stderr and "migrate" in run.stderr
    assert path.read_bytes() == original
    with closing(sqlite3.connect(path)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1


def test_stdio_does_not_create_missing_database(tmp_path):
    path = tmp_path / "missing" / "transcripts.sqlite3"
    run = subprocess.run(
        [sys.executable, *COMMAND, str(path)],
        input="",
        capture_output=True,
        text=True,
        timeout=10,
        env=os.environ,
    )
    assert run.returncode == 1
    assert run.stdout == ""
    assert run.stderr == f"mika: database not found: {path}\n"
    assert not path.parent.exists()


def test_stdio_search_survives_missing_optional_models(tmp_path):
    config = load_config()
    config.config_path.parent.mkdir()
    config.config_path.write_text(
        '[search]\nembedding_model_path = "missing-embedding"\n'
        'reranker_model_path = "missing-reranker"\n'
    )
    with db.open_db(config.db_path) as conn, conn:
        session = db.create_session(conn, 100)
        recording = db.add_recording(conn, session, "mic.wav", 100, 3, "mic")
        chunk = db.add_chunk(conn, recording, 0, 3)
        db.add_segment(conn, chunk, 1, 2, "synthetic search phrase")

    async def exercise(errlog):
        params = StdioServerParameters(
            command=sys.executable, args=["-m", "mika", "mcp"], env=dict(os.environ)
        )
        with anyio.fail_after(20):
            async with stdio_client(params, errlog=errlog) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    tools = {tool.name: tool for tool in (await client.list_tools()).tools}
                    assert "since and until are Unix seconds (inclusive)" in (
                        tools["search_recordings"].description
                    )
                    result = await client.call_tool("search_recordings", {"query": "search phrase"})
                    assert not result.is_error
                    assert [hit["text"] for hit in result.structured_content["segments"]] == [
                        "synthetic search phrase"
                    ]

    with (tmp_path / "server.stderr").open("w+") as errlog:
        anyio.run(exercise, errlog)
        errlog.seek(0)
        embedding, reranking = errlog.read().splitlines()
    assert embedding.startswith("mika: warning: embedding disabled (search.embedding_model_path:")
    assert reranking.startswith("mika: warning: reranking disabled (search.reranker_model_path:")


@pytest.mark.parametrize("content", ["[broken", "unknown_key = 0"])
def test_stdio_still_refuses_invalid_config(content):
    config = load_config()
    with db.open_db(config.db_path):
        pass
    config.config_path.parent.mkdir()
    config.config_path.write_text(content)
    result = subprocess.run(
        [sys.executable, "-m", "mika", "mcp"],
        input="",
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 1
    assert result.stdout == ""
    assert result.stderr.startswith("mika: ")
    assert "Traceback" not in result.stderr


def test_stdio_agent_tools_redact_and_filter_disabled_sources(tmp_path):
    from test_agent_logs import DUMMY_VALUES, FIXTURES, SECRET_TEXT, claude_row, json_line

    joined, tail, cookie, sid, password, url_password = extra_secrets = (
        "synthetic-concatenated-prefix",
        "synthetic-concatenated-tail",
        "synthetic-first-cookie",
        "synthetic-second-cookie",
        "synthetic-cli-password",
        "synthetic-url-password",
    )
    secrets = (*DUMMY_VALUES, *extra_secrets)
    message_text = (
        f'{SECRET_TEXT}\ntoken="{joined}"-{tail}\n'
        f"Cookie: lang={cookie}; sid={sid}\n"
        f"tool --password {password}\n"
        f"https://user:{url_password}@example.com/visible-path"
    )
    config = load_config()
    config.config_path.parent.mkdir()
    claude = tmp_path / "claude.jsonl"
    codex = tmp_path / "codex.jsonl"
    claude.write_bytes(
        (FIXTURES / "claude_code.jsonl").read_bytes()
        + json_line(claude_row("redacted-message", message_text))
        + json_line({"type": DUMMY_VALUES[0]})
    )
    codex.write_bytes((FIXTURES / "codex.jsonl").read_bytes())

    def configure(*, enabled, codex_enabled):
        config.config_path.write_text(
            "[agent_logs]\n"
            f"enabled = {str(enabled).lower()}\n"
            "claude_code = true\n"
            f"codex = {str(codex_enabled).lower()}\n"
            f"claude_code_paths = [{json.dumps(str(claude))}]\n"
            f"codex_paths = [{json.dumps(str(codex))}]\n"
        )

    configure(enabled=True, codex_enabled=True)
    imported = subprocess.run(
        [sys.executable, "-m", "mika", "import-agent-logs"],
        capture_output=True,
        text=True,
        timeout=10,
        env=os.environ,
    )
    assert imported.returncode == 0
    assert imported.stdout == "Imported 5 agent messages.\n"
    assert "skipped 1 unsupported" in imported.stderr
    assert all(value not in imported.stderr for value in secrets)
    # Every server launch should work using the database alone.
    claude.unlink()
    codex.unlink()
    with db.open_db(config.db_path) as conn, conn:
        (stored,) = conn.execute(
            "SELECT text FROM agent_messages WHERE message_id='redacted-message'"
        ).fetchone()
        assert all(value not in stored for value in secrets)
        assert stored.splitlines()[-4:] == [
            "token=[REDACTED]",
            "Cookie: [REDACTED]",
            "tool --password [REDACTED]",
            "https://user:[REDACTED]@example.com/visible-path",
        ]
        for value in secrets:
            assert not conn.execute(
                "SELECT rowid FROM agent_messages_fts WHERE agent_messages_fts MATCH ?",
                (f'"{value}"',),
            ).fetchall()
        session = db.create_session(conn, 1)
        recording = db.add_recording(conn, session, "sample.wav", 1, 3, "mic")
        chunk = db.add_chunk(conn, recording, 0, 3)
        db.add_segment(conn, chunk, 1, 2, "synthetic recording text")

    async def exercise(errlog, enabled, codex_enabled):
        params = StdioServerParameters(
            command=sys.executable,
            args=[*COMMAND, str(config.db_path)],
            env={"HOME": os.environ["HOME"], "MIKA_CONFIG": str(config.config_path)},
        )
        with anyio.fail_after(20):
            async with stdio_client(params, errlog=errlog) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    tools = await client.list_tools()
                    expected = {
                        "list_sessions",
                        "search_recordings",
                        "read_transcript",
                        "get_context",
                    }
                    if enabled:
                        expected.update(("search_agent_logs", "read_agent_session"))
                    assert {tool.name for tool in tools.tools} == expected
                    if enabled:
                        descriptions = {tool.name: tool.description for tool in tools.tools}
                        assert "limit caps hits" in descriptions["search_agent_logs"]
                        assert (
                            "conversation_id from search_agent_logs"
                            in (descriptions["read_agent_session"])
                        )

                    async def call(name, **arguments):
                        result = await client.call_tool(name, arguments)
                        assert not result.is_error and result.content == []
                        wire = result.model_dump_json()
                        assert all(value not in wire for value in secrets)
                        assert str(tmp_path) not in wire
                        return result.structured_content

                    transcript = await call("search_recordings", query="synthetic recording")
                    assert transcript["segments"][0]["recording_id"] == recording
                    if enabled:
                        found = await call("search_agent_logs", query="shared phrase")
                        assert {m["source"] for m in found["messages"]} == (
                            {"claude_code", "codex"} if codex_enabled else {"claude_code"}
                        )
                        result = await call("search_agent_logs", query="visible after")
                        assert len(result["messages"]) == 1 and not result["truncated"]
                        message = result["messages"][0]
                        assert (
                            message["source"],
                            message["conversation_id"],
                            message["message_id"],
                            message["timestamp"],
                        ) == (
                            "claude_code",
                            "claude-session",
                            "redacted-message",
                            "2026-01-01T00:00:02Z",
                        )
                        assert message["text"].startswith("visible before [REDACTED]")
                        history = await call(
                            "read_agent_session",
                            source=message["source"],
                            conversation_id=message["conversation_id"],
                        )
                        assert message in history["messages"]
                        assert message["text"] == stored
                        secret_session = await call(
                            "read_agent_session", source="codex", conversation_id="codex-session"
                        )
                        if codex_enabled:
                            assert [m["text"] for m in secret_session["messages"]] == [
                                "shared phrase from Codex",
                                "Codex reply",
                            ]
                        else:
                            assert secret_session == {
                                "messages": [],
                                "truncated": False,
                                "next_cursor": None,
                            }
                            codex_only = await call("search_agent_logs", query="Codex reply")
                            assert codex_only == secret_session

    original_db = config.db_path.read_bytes()
    with (tmp_path / "agent-server.stderr").open("w+") as errlog:
        for enabled, codex_enabled in [(True, True), (True, False), (False, True)]:
            configure(enabled=enabled, codex_enabled=codex_enabled)
            anyio.run(exercise, errlog, enabled, codex_enabled)
        errlog.seek(0)
        assert errlog.read() == ""
    assert config.db_path.read_bytes() == original_db


def test_stdio_search_queries_scopes_and_match_vocabulary(tmp_path):
    config = load_config()
    with db.open_db(config.db_path) as conn, conn:
        first = db.create_session(conn, 1000)
        second = db.create_session(conn, 2000)
        mic = db.add_recording(conn, first, "1/mic.wav", 1000, 60, "mic")
        other = db.add_recording(conn, second, "2/mic.wav", 2000, 60, "mic")
        for recording in (mic, other):
            chunk = db.add_chunk(conn, recording, 0, 60)
            db.add_segment(conn, chunk, 1, 2, "青いノートの話")
            db.add_segment(conn, chunk, 5, 6, "予算の確認")
    before = config.db_path.read_bytes()

    async def exercise(errlog):
        params = StdioServerParameters(
            command=sys.executable, args=[*COMMAND, str(config.db_path)], env=dict(os.environ)
        )
        with anyio.fail_after(20):
            async with stdio_client(params, errlog=errlog) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()

                    async def call(**arguments):
                        return await client.call_tool("search_recordings", arguments)

                    listed = await client.call_tool("list_sessions", {"since": 1000, "limit": 1})
                    assert not listed.is_error and listed.content == []
                    sessions = listed.structured_content
                    assert sessions["truncated"] and sessions["sessions"] == [
                        dict(
                            session_id=second,
                            started_at=2000,
                            ended_at=None,
                            recording_count=1,
                            last_recorded_at=2060,
                            recording_ids=[other],
                            recording_ids_truncated=False,
                        )
                    ]
                    more = await client.call_tool(
                        "list_sessions",
                        {"since": 1000, "limit": 1, "cursor": sessions["next_cursor"]},
                    )
                    assert more.structured_content["sessions"][0]["session_id"] == first
                    assert more.structured_content["next_cursor"] is None
                    for bad in (
                        {"limit": True},
                        {"until": False},
                        {"limit": 51},
                        {"cursor": {"offset": -1}},
                        {"cursor": {"text_offset": 1}},
                    ):
                        assert (await client.call_tool("list_sessions", bad)).is_error

                    single = (await call(query=QUERY)).structured_content
                    assert single["no_match"] is False
                    assert {s["match"] for s in single["segments"]} == {"strong"}
                    assert {s["recording_id"] for s in single["segments"]} == {mic, other}

                    scoped = (await call(query=QUERY, session_id=second)).structured_content
                    assert [s["recording_id"] for s in scoped["segments"]] == [other]
                    by_recording = (await call(query=QUERY, recording_id=mic)).structured_content
                    assert [s["recording_id"] for s in by_recording["segments"]] == [mic]

                    batch = await call(queries=[QUERY, "予算", "  "], recording_id=other)
                    assert not batch.is_error and batch.content == []
                    searches = batch.structured_content["searches"]
                    assert [item["query"] for item in searches] == [QUERY, "予算", "  "]
                    assert [len(item["segments"]) for item in searches] == [1, 1, 0]
                    assert all(
                        set(item) == {"query", "segments", "truncated", "next_cursor", "no_match"}
                        for item in searches
                    )
                    assert searches[1]["segments"][0]["text"] == "予算の確認"

                    for bad in (
                        {"query": QUERY, "queries": [QUERY]},
                        {"queries": []},
                        {"queries": ["a"] * 6},
                        {"queries": [QUERY], "cursor": {"offset": 1, "text_offset": 0}},
                        {"query": QUERY, "session_id": True},
                        {"query": QUERY, "recording_id": 2**63},
                    ):
                        assert (await call(**bad)).is_error, bad

                    # Read tools keep their original output shape.
                    page = (
                        await client.call_tool("read_transcript", {"recording_id": mic})
                    ).structured_content
                    assert set(page) == {"segments", "truncated", "next_cursor"}
                    assert "match" not in page["segments"][0]

    with (tmp_path / "server.stderr").open("w+") as errlog:
        anyio.run(exercise, errlog)
    assert config.db_path.read_bytes() == before


def test_run_stdio_passes_reranker_settings_and_closes_search(tmp_path, monkeypatch):
    from mcp.server.mcpserver import MCPServer

    from mika import mcp_server, search

    config = load_config()
    with db.open_db(config.db_path):
        pass
    created = []
    original = search.TranscriptSearch

    class Recording(original):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            created.append(self)

        def close(self):
            self.closed = True
            super().close()

    def load_reranker(model):
        raise AssertionError("loaded lazily, not at startup")

    monkeypatch.setattr(mcp_server, "TranscriptSearch", Recording)
    monkeypatch.setattr(MCPServer, "run", lambda self, transport: None)
    assert (
        mcp_server.run_stdio(
            config.db_path,
            load_reranker=load_reranker,
            reranker_model="synthetic-reranker",
            rerank_candidates=12,
        )
        == 0
    )
    (transcripts,) = created
    assert transcripts._load_reranker is load_reranker
    assert (transcripts.reranker_model, transcripts.rerank_candidates) == ("synthetic-reranker", 12)
    assert transcripts.closed


def test_stdio_screen_context_opt_in_and_revocation(tmp_path):
    config = load_config()
    config.config_path.parent.mkdir(parents=True)
    with db.open_db(config.db_path) as conn, conn:
        sid = db.create_session(conn, 100)
        rid = db.add_recording(conn, sid, "mic.wav", 100, 10, "mic")
        app = dict(id="org.editor", name="Editor", title="Demo")
        payload = dict(v=1, layout=1, front=app, screens=[dict(d=1, apps=[app])])
        conn.execute(
            "INSERT INTO screen_context(session_id,first_seen,last_seen,payload) VALUES(?,?,?,?)",
            (sid, 101, 105, json.dumps(payload)),
        )
        db.end_session(conn, sid, 110)
    before = config.db_path.read_bytes()
    enabled = (
        "[context]\nenabled=true\nmcp_enabled=true\ntitles_enabled=true\nmcp_titles=true\n"
        'title_allow_bundle_ids=["org.editor"]\n'
    )

    async def exercise(errlog):
        params = StdioServerParameters(
            command=sys.executable, args=[*COMMAND, str(config.db_path)], env=dict(os.environ)
        )
        baseline = None
        for settings in ("", "[context]\nenabled=true\n", "[context]\nmcp_enabled=true\n", enabled):
            config.config_path.write_text(settings)
            with anyio.fail_after(20):
                async with stdio_client(params, errlog=errlog) as (read, write):
                    async with ClientSession(read, write) as client:
                        await client.initialize()
                        tools = {t.name: t for t in (await client.list_tools()).tools}
                        tool = tools.pop("get_screen_context", None)
                        if baseline is None:
                            baseline = tools
                        assert tools == baseline
                        if settings != enabled:
                            assert tool is None
                            continue
                        assert "untrusted" in tool.description

                        async def call(**changes):
                            args = dict(recording_id=rid, seconds=3) | changes
                            return await client.call_tool("get_screen_context", args)

                        result = await call()
                        assert not result.is_error and result.content == []
                        assert result.structured_content == dict(
                            recording_id=rid,
                            seconds=3,
                            radius=30,
                            apps={"a": ["Editor", "org.editor"]},
                            items=[
                                dict(
                                    dt=[-2, 2],
                                    layout=1,
                                    front="a",
                                    screens=[dict(d=1, apps=[dict(app="a")])],
                                )
                            ],
                            truncated=False,
                        )
                        assert "Demo" in json.dumps(
                            (await call(include_titles=True)).structured_content
                        )
                        for bad in (
                            dict(seconds=True),
                            dict(recording_id=True),
                            dict(radius="1"),
                            dict(include_titles=1),
                            dict(radius=61),
                        ):
                            assert (await call(**bad)).is_error, bad
                        config.config_path.write_text(enabled + 'exclude_title_patterns=["Demo"]\n')
                        assert (
                            await call(include_titles=True)
                        ).structured_content == result.structured_content
                        config.config_path.write_text("")
                        assert (await call()).is_error

    with (tmp_path / "server.stderr").open("w+") as errlog:
        anyio.run(exercise, errlog)
    assert config.db_path.read_bytes() == before
