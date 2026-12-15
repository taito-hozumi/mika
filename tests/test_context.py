import io
import json
import os
import sqlite3
import sys
import threading
import time
import tomllib
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from legacy_db import create_v4_database

from mika import cli, context, db, ingest, init_config, recorder, retention
from mika.config import ConfigError, Context, default_toml, load_config, parse_config


def test_config_and_init(monkeypatch):
    monkeypatch.setenv("MIKA_CONTEXT_ENABLED", "true")
    monkeypatch.setenv("MIKA_CONTEXT_MCP_ENABLED", "true")
    monkeypatch.setenv("MIKA_CONTEXT_MCP_TITLES", "true")
    config = load_config()
    assert not config.context.enabled
    assert parse_config({"context": {"mcp_titles": True, "mcp_enabled": True}}, {}).context == (
        Context(mcp_titles=True, mcp_enabled=True)
    )
    assert tomllib.loads(default_toml(config))["context"] == dict(
        enabled=False,
        retention_days=0,
        exclude_bundle_ids=[],
        helper_path="",
        titles_enabled=False,
        mcp_enabled=False,
        mcp_titles=False,
        title_allow_bundle_ids=[],
        exclude_title_patterns=[],
    )
    path = config.config_path
    path.parent.mkdir(parents=True)
    path.write_text(
        '[context]\nenabled=true\nhelper_path="bin/test"\nexclude_bundle_ids=["Org.Example"]\n'
    )
    assert load_config().context == Context(
        True, ("org.example",), 0, str(path.parent / "bin/test")
    )
    source = init_config.Snapshot.read(path)
    assert init_config.candidate(source, {}) == source.content
    pytest.importorskip("tomlkit")
    updated = init_config.candidate(source, {"record.transcribe": False})
    assert tomllib.loads(updated.decode())["context"] == source.raw()["context"]


@pytest.mark.parametrize(
    "bad",
    [
        dict(enabled=1),
        dict(retention_days=True),
        dict(retention_days=-1),
        dict(retention_days=3651),
        dict(exclude_bundle_ids=["x"] * 33),
        dict(exclude_bundle_ids=[" bad"]),
        dict(exclude_bundle_ids=[1]),
        dict(helper_path=" "),
        dict(titles_enabled=1),
        dict(title_allow_bundle_ids=["org.app"] * 33),
        dict(title_allow_bundle_ids=["bad id"]),
        dict(title_allow_bundle_ids=[1]),
        dict(exclude_title_patterns="foo"),
        dict(exclude_title_patterns=["x"] * 33),
        dict(exclude_title_patterns=["a" * 129]),
        dict(exclude_title_patterns=["ok", "["]),
        dict(exclude_title_patterns=["  "]),
        dict(exclude_title_patterns=[False]),
        dict(mcp_titles=1),
        dict(mcp_enabled="true"),
    ],
)
def test_invalid_config(bad):
    with pytest.raises(ConfigError):
        parse_config({"context": bad}, {})


@pytest.mark.parametrize("partial", [False, True])
def test_v5_atomic_upgrade(tmp_path, monkeypatch, partial):
    path, _, _ = create_v4_database(tmp_path)
    with closing(sqlite3.connect(path)) as conn, conn:
        conn.row_factory = sqlite3.Row
        db._complete_v5(conn)
        if partial:
            conn.execute("DROP INDEX segment_embeddings_model_idx")
        state = db.read_index_state(conn)
        conn.execute("PRAGMA user_version=5")
    with pytest.raises(sqlite3.OperationalError, match="migrate"), db.open_db(path, read_only=True):
        pass
    with monkeypatch.context() as m:
        m.setattr(db, "_MIGRATE_V5_TO_V6", (*db._MIGRATE_V5_TO_V6, "BAD SQL"))
        with pytest.raises(sqlite3.OperationalError), db.open_db(path):
            pass
    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
        assert db.read_index_state(conn) == state
        assert db._v5_incomplete(conn) == partial
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='context_state'").fetchone()

    def upgrade(_):
        with db.open_db(path) as conn:
            assert conn.execute("PRAGMA user_version").fetchone()[0] == 6
            assert conn.execute("SELECT epoch FROM context_state").fetchone()[0] == 0
            return db.read_index_state(conn)

    with ThreadPoolExecutor(2) as pool:
        left, right = pool.map(upgrade, range(2))
    assert left == right
    if partial:
        assert left[0] == state[0] and left[1] == state[1] + 1 and left[2] != state[2]
    else:
        assert left[:3] == state[:3]  # DDL advances SQLite schema_version.
        assert left[3] > state[3]


APP = {"id": "org.Editor", "name": "エディタ"}


def event(**changes):
    obj = dict(v=1, run="test", seq=1, at=100, layout=1, front=APP, screens=[dict(d=1, apps=[APP])])
    obj.update(changes)
    return json.dumps(obj).encode() + b"\n"


@pytest.mark.parametrize(
    "line",
    [
        b"\xff\n",
        b"{}" * 9000 + b"\n",
        event()[:-1],
        event() + event(),
        event().replace(b'"v": 1', b'"v": 0, "v": 1'),
        event(v=True),
        event(v=2),
        event(run="unknown"),
        event(seq=-1),
        event(seq=1.0),
        event(layout=False),
        event(at=float("nan")),
        event(at=103),
        event(at=99),
        event(at=True),
        event(session_id=1),
        event(front=dict(APP, title="hidden")),
        event(front=dict(APP, name="a\nb")),
        event(front=dict(APP, name="あ" * 43)),
        event(front=dict(APP, id="com.1Password.1Password.agent")),
        event(front=dict(APP, id="org.Secret")),
        event(screens=[]),
        event(screens=[{}] * 5),
        event(screens=[dict(d=True, apps=[])]),
        event(screens=[dict(d=1, apps=[APP, APP])]),
        event(screens=[dict(d=1, apps=[dict(APP, title="hidden")])]),
        event(truncated=1),
    ],
)
def test_invalid_wire(line):
    with pytest.raises(ValueError):
        context.decode_line(line, "test", 100, 100, ("org.secret",))


def sample(seq=1, at=100, **kw):
    return context.decode_line(event(seq=seq, at=at, **kw), "test", 100, at)


def new_session(conn):
    with conn:
        sid = db.create_session(conn, 100)
    return context.Session(db.store_id(conn), sid, 100, 0)


def ranges(conn):
    return [
        tuple(row)
        for row in conn.execute("SELECT first_seen,last_seen FROM screen_context ORDER BY id")
    ]


def test_merge_and_gaps(tmp_path):
    with db.open_db(tmp_path / "test.db") as conn:
        session = new_session(conn)
        original = db.read_index_state(conn)
        writer = context.Intervals(session)
        for i in range(12):
            assert writer.add(conn, sample(i + 1, 100 + i * 30), i * 30)
        assert ranges(conn) == [(100, 400), (430, 430)]
        assert writer.add(conn, sample(13, 465), 365)
        assert writer.add(conn, sample(14, 501), 401)
        assert writer.add(conn, sample(16, 502), 402)
        assert writer.add(conn, sample(17, 503), 409)
        assert writer.add(conn, sample(18, 499), 410)
        assert writer.add(conn, sample(19, 500, layout=2), 411)
        assert not writer.add(conn, sample(19, 501), 412)
        assert writer.add(conn, sample(20, 504, layout=2), 415)
        assert not writer.add(conn, sample(21, 504, layout=2), 416)
        assert ranges(conn) == [
            (100, 400),
            (430, 465),
            (501, 501),
            (502, 502),
            (503, 503),
            (499, 499),
            (500, 500),
            (504, 504),
        ]
        assert db.read_index_state(conn) == original
        assert json.loads(sample().payload).keys() == {
            "v",
            "front",
            "screens",
            "layout",
            "truncated",
        }


def test_clear_race_and_cascade(tmp_path):
    path = tmp_path / "store"
    with db.open_db(path) as conn, db.open_db(path) as other:
        session, second = new_session(conn), new_session(conn)
        writer = context.Intervals(session)
        assert writer.add(conn, sample(), 0)
        assert context.Intervals(second).add(conn, sample(), 0)
        for bad in [
            replace(session, store_id="other"),
            replace(session, started_at=99),
            replace(session, session_id=777),
        ]:
            with pytest.raises(context.StaleSession):
                context.Intervals(bad).add(conn, sample(2, 101), 1)
        with other:
            other.execute("""CREATE TRIGGER fail BEFORE DELETE ON screen_context
                              BEGIN SELECT RAISE(ABORT, 'failed'); END""")
        with pytest.raises(sqlite3.IntegrityError):
            context.clear_context(other, all=True)
        assert writer.add(conn, sample(2, 101), 1)
        other.execute("DROP TRIGGER fail")
        assert context.clear_context(other, session_id=session.session_id) == 1
        with pytest.raises(context.StaleSession):
            writer.add(conn, sample(3, 102), 2)
        assert ranges(conn) == [(100, 100)]
        with conn:
            conn.execute("DELETE FROM sessions WHERE id=?", (second.session_id,))
        assert not ranges(conn)


def test_retention_and_cli(capsys, write_wav):
    config = load_config()
    sid = ingest.start(config, 100)
    wav = write_wav(config.audio_dir / f"{sid}/test.wav", 16000 * 10)
    rid = ingest.add(config, sid, "mic", 100, f"{sid}/test.wav")
    with db.open_db(config.db_path) as conn:
        writer = context.Intervals(context.Session(db.store_id(conn), sid, 100, 0))
        for i, at in enumerate([100, 101, 109, 112], 1):
            writer.add(conn, sample(i, at, layout=1 if i < 3 else i), at)
        with conn:
            chunk = conn.execute("SELECT id FROM chunks").fetchone()[0]
            db.add_segment(conn, chunk, 0, 1, "speech")
            conn.execute("UPDATE chunks SET state='done'")
    ingest.end(config, sid, 120)
    with db.open_db(config.db_path) as conn:
        assert ranges(conn) == [(100, 101), (109, 109)]
        with pytest.raises(context.StaleSession):
            writer.add(conn, sample(5, 113), 113)
        assert retention.expire_audio(conn, config.audio_dir, 7, 700000) == 1
        assert not wav.exists()
        assert context.expire_context(conn, 0, now=700000) == 0
        assert ranges(conn) == [(100, 101), (109, 109)]
    args = ["context", "show", "--recording", str(rid), "--seconds"]
    assert cli.main([*args, "0.5", "--radius", "0", "--json"]) == 0
    assert [item["first_seen"] for item in json.loads(capsys.readouterr().out)] == [100]
    assert cli.main([*args, "nan"]) == 1
    assert cli.main([*args, "11"]) == 1
    assert cli.main([*args, "1", "--radius", "61"]) == 1
    assert cli.main(["context", "show", "--session", str(sid)]) == 0
    assert "エディタ" in capsys.readouterr().out
    with db.open_db(config.db_path) as conn:
        assert context.expire_context(conn, 1, now=86499) == 0
        assert context.expire_context(conn, 1, now=86500) == 1
        assert ranges(conn) == [(109, 109)]
    assert cli.main(["context", "clear", "--session", str(sid)]) == 0
    assert cli.main(["context", "clear", "--all"]) == 0
    with db.open_db(config.db_path) as conn:
        assert not ranges(conn)
        assert conn.execute("SELECT count(*) FROM recordings").fetchone()[0] == 1
        assert conn.execute("SELECT text FROM segments").fetchone()[0] == "speech"


def test_empty_recovery():
    config = load_config()
    config.audio_dir.mkdir(parents=True)
    sid, fd, start, store = recorder._create_session(config)
    with db.open_db(config.db_path) as conn:
        context.Intervals(context.Session(store, sid, start, 0)).add(
            conn, context.Sample(1, start, sample().payload), 0
        )
    os.close(fd)
    assert recorder.recover_sessions(config) == 1
    with db.open_db(config.db_path) as conn:
        assert ranges(conn) == []


def test_bounded_reader_and_busy_db(tmp_path):
    capture = context.Capture(load_config(), lambda _: None)
    capture._read(io.BytesIO(b"x" * 20000 + b"\n" + event() * 10))
    assert capture.pending.qsize() == 8
    assert capture.pending.get()[2]
    path = tmp_path / "db"
    with db.open_db(path, busy_timeout=0.05) as conn, db.open_db(path) as other:
        writer = context.Intervals(new_session(conn))
        writer.add(conn, sample(), 0)
        other.execute("BEGIN IMMEDIATE")
        with pytest.raises(sqlite3.OperationalError):
            writer.add(conn, sample(2, 101), 1)
        other.rollback()
        writer.add(conn, sample(3, 102), 2)
        assert ranges(conn) == [(100, 100), (102, 102)]


@pytest.mark.parametrize("attached", [True, False])
def test_periodic_busy_rechecks_and_breaks_interval(monkeypatch, attached):
    capture = context.Capture(load_config(), pytest.fail)
    path = capture.db_path
    with db.open_db(path) as conn:
        session = new_session(conn)
        capture.session = replace(session, database=(path, path.stat())) if attached else session
        now = 0.0
        monkeypatch.setattr(context, "time", SimpleNamespace(monotonic=lambda: now))
        checks = []
        check = capture._check

        def busy_once():
            checks.append(now)
            if len(checks) == 1:
                exc = sqlite3.OperationalError("database is locked")
                exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
                raise exc
            check()

        def samples():
            nonlocal now
            now = 0.2 if attached else 5.0
            yield event(run=capture.run), 0, False, 100
            now += 0.2
            yield event(run=capture.run, seq=2, at=101), 1, False, 101
            capture.stop()
            yield None, 0, False, 0

        monkeypatch.setattr(capture, "_check", busy_once)
        monkeypatch.setattr(capture, "_send", Mock())
        monkeypatch.setattr(capture.pending, "get", Mock(side_effect=samples()))
        capture._consume(None)
        assert checks == ([0.2, 0.4] if attached else [5.0, 5.2])
        assert ranges(conn) == [(100, 100), (101, 101)]


@pytest.mark.parametrize(
    "mode", ["off", "synthetic", "reported_synthetic", "missing", "broken", "crash", "hang", "ok"]
)
def test_independent_helper(tmp_path, monkeypatch, capsys, mode):
    config = load_config()
    audio = tmp_path / "fake-audio"
    audio.write_text(
        f"#!{sys.executable}\n" + Path(__file__).with_name("fake_recorder.py").read_text()
    )
    if mode == "reported_synthetic":
        audio.write_text(audio.read_text().replace('"synthetic": False', '"synthetic": True'))
    audio.chmod(0o700)
    helper = tmp_path / "fake-context"
    marker = tmp_path / "started"
    if mode != "missing":
        helper.write_text(
            f"""#!{sys.executable}
import json, os, sys, time
from pathlib import Path
settings=json.loads(sys.stdin.readline())
Path({str(marker)!r}).write_text(str(os.getpid()))
if {mode!r}=="ok":
    assert settings["titles_enabled"]
    assert settings["title_allow_bundle_ids"] == ["org.editor"]
    assert settings["exclude_title_patterns"] == ["Hidden"]
if {mode!r}=="crash":
    print("untrusted stderr",file=sys.stderr)
    raise SystemExit(4)
if {mode!r}=="hang":
    time.sleep(20)
print("untrusted stdout",flush=True)
obj=json.loads({event()!r})
obj.update(run=settings['run'],at=time.time())
if {mode!r}=="ok":
    obj["front"]["title"]="token=DummyConfidential"
    print(json.dumps(obj),flush=True)
    obj["front"]["title"]="Document"
print(json.dumps(obj),flush=True)
for line in sys.stdin:
    if line.strip()=="stop": break
"""
            if mode != "broken"
            else "invalid executable"
        )
        helper.chmod(0o700)
    config = replace(
        config,
        context=Context(
            enabled=mode != "off",
            helper_path=str(helper),
            titles_enabled=mode == "ok",
            title_allow_bundle_ids=("org.editor",),
            exclude_title_patterns=("Hidden",),
        ),
    )
    options = recorder.RecordOptions(
        duration=0.4,
        rotate_seconds=1,
        transcribe=False,
        synthetic="sine" if mode == "synthetic" else None,
    )
    calls = []
    original = context.subprocess.Popen

    def launch(args, *pos, **kwargs):
        if str(args[0]) == str(helper):
            calls.append(args)
        return original(args, *pos, **kwargs)

    monkeypatch.setattr(context.subprocess, "Popen", launch)
    started = time.monotonic()
    assert recorder.record(config, audio, options, build_worker=None) == 0
    elapsed = time.monotonic() - started
    assert len(calls) == int(mode not in ("off", "synthetic", "reported_synthetic", "missing"))
    assert marker.exists() == (mode in ("ok", "hang", "crash"))
    if mode == "hang":
        pid = int(marker.read_text())
        assert elapsed < 1.3
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.02)
        else:
            pytest.fail("context process survived shutdown")
    with db.open_db(config.db_path, read_only=True) as conn:
        assert conn.execute("SELECT count(*) FROM recordings").fetchone()[0] == 2
        assert conn.execute("SELECT ended_at FROM sessions").fetchone()[0] is not None
        assert len(ranges(conn)) == int(mode == "ok")
        if mode == "ok":
            payload = conn.execute("SELECT payload FROM screen_context").fetchone()[0]
            assert "DummyConfidential" not in payload
            assert json.loads(payload)["front"]["title"] == "Document"
    output = capsys.readouterr()
    assert "DummyConfidential" not in output.out + output.err
    assert "untrusted" not in output.out + output.err
    if mode in ("crash", "missing", "broken"):
        assert "screen context" in output.err


def test_helper_not_from_path_or_probed(tmp_path, monkeypatch, capsys):
    path = tmp_path / "mika-context"
    path.write_text("#!/bin/sh\nexit 1")
    path.chmod(0o700)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setattr(context, "__file__", str(tmp_path / "mika/context.py"))
    config = load_config()
    assert context.find_helper(config) is None
    config.config_path.parent.mkdir(parents=True)
    config.config_path.write_text('[context]\nenabled=true\nhelper_path="../mika-context"\n')
    assert cli.main(["setup"]) == 0
    assert cli.main(["status"]) == 0
    cli.doctor(probe_helper=False)
    output = capsys.readouterr().out
    assert output.count("Screen context: enabled, helper available, 0") == 2
    assert output.count("Lv.1") == 2


def test_stopped_while_waiting_for_db(tmp_path):
    with db.open_db(tmp_path / "store") as conn:
        writer = context.Intervals(new_session(conn))
        stop = threading.Event()

        def observe(statement):
            if "INSERT INTO screen_context" in statement:
                stop.set()

        conn.set_trace_callback(observe)
        with pytest.raises(context.StaleSession):
            writer.add(conn, sample(), 0, stop)
        assert not ranges(conn)


def test_recording_offsets_span_adjacent_audio_but_never_another_session(tmp_path):
    with db.open_db(tmp_path / "store") as conn:
        a, b = new_session(conn), new_session(conn)
        with conn:
            rid = db.add_recording(conn, a.session_id, "first.wav", 100, 10, "mic")
            db.add_recording(conn, a.session_id, "second.wav", 110, 10, "mic")
        for session in (a, b):
            context.Intervals(session).add(conn, sample(at=111), 0)
        assert context.read_context(conn, recording_id=rid) == []
        items = context.read_context(conn, recording_id=rid, seconds=9, radius=2)
        assert [item["session_id"] for item in items] == [a.session_id]


def test_explicit_retention_applies_even_when_collection_is_off():
    config = load_config()
    with db.open_db(config.db_path) as conn:
        session = new_session(conn)
        context.Intervals(session).add(conn, sample(), 0)
    cli.initialize_storage(config)
    with db.open_db(config.db_path) as conn:
        assert ranges(conn) == [(100, 100)]
    cli.initialize_storage(replace(config, context=Context(retention_days=1)))
    with db.open_db(config.db_path) as conn:
        assert not ranges(conn)


def test_clear_before_ready_does_not_rebind_to_new_epoch(monkeypatch):
    config = load_config()
    config.audio_dir.mkdir(parents=True)
    capture = context.Capture(config, lambda _: None)
    sid, fd, _, _ = recorder._create_session(config, capture)
    try:
        with db.open_db(config.db_path) as conn:
            context.clear_context(conn, session_id=sid)
        monkeypatch.setattr(context, "find_helper", lambda _: Path("/unused"))
        monkeypatch.setattr(context.subprocess, "Popen", lambda *a, **kw: pytest.fail("started"))
        capture._run()
        assert capture.closed.is_set()
    finally:
        os.close(fd)


TITLES = Context(enabled=True, titles_enabled=True, title_allow_bundle_ids=("org.editor",))


def test_title_config_and_environment():
    env = {"MIKA_CONTEXT_TITLES_ENABLED": "true", "MIKA_TITLE_ALLOW_BUNDLE_IDS": "org.Editor"}
    assert parse_config({}, env).context == Context()
    raw = dict(
        titles_enabled=True,
        title_allow_bundle_ids=["Org.Editor"] * 32,
        exclude_title_patterns=["例" * 128] * 32,
    )
    settings = parse_config({"context": raw}, {}).context
    assert settings.title_allow_bundle_ids == ("org.editor",) * 32
    assert settings.exclude_title_patterns == ("例" * 128,) * 32
    assert settings.titles_enabled


def titled(title, settings=TITLES, **changes):
    app = dict(APP, title=title, **changes)
    return context.decode_line(
        event(front=app, screens=[dict(d=1, apps=[app])]), "test", 100, 100, settings=settings
    )


@pytest.mark.parametrize(
    "title",
    [
        42,
        None,
        "",
        " ",
        " a",
        "a  b",
        "a\nb",
        "a\u2066b",
        "a\u202eb",
        "a\u200bb",
        "a\ud800",
        "e\u0301" * 121,
        "🇯🇵" * 65,
        "a" * 121,
        "IncOgNiTo",
        "Private Browsing",
        "InPrivate",
        "シークレット",
        "プライベート",
        "https://example.invalid",
        "demo@example.invalid",
        "ｓｋ－Dummy",
        "ghp_Dummy",
        "gho_Dummy",
        "github_pat_Dummy",
        "xoxb-Dummy",
        "xoxp-Dummy",
        "AIzaDummy",
        "AKIADummy",
        "Bearer Dummy",
        "-----BEGIN OPENSSH PRIVATE KEY-----",
        "password =Dummy",
        "token=Dummy",
        "secret=Dummy",
        "ＴＯＫＥＮ＝Dummy",
    ],
)
def test_title_rejection_is_generic(title):
    with pytest.raises(ValueError, match="^invalid title$"):
        titled(title)


def test_title_permission_and_limits(monkeypatch):
    for title in ["e\u0301" * 120, "🇯🇵" * 64, "あ" * 120]:
        assert json.loads(titled(title).payload)["front"]["title"] == title
    for settings in [
        replace(TITLES, titles_enabled=False),
        replace(TITLES, title_allow_bundle_ids=()),
        replace(TITLES, title_allow_bundle_ids=("org.editor.helper",)),
        replace(TITLES, exclude_bundle_ids=("org.editor",)),
        replace(TITLES, exclude_title_patterns=(r"^Draft\d+$",)),
    ]:
        with pytest.raises(ValueError):
            titled("Ｄｒａｆｔ１", settings)
    with pytest.raises(ValueError):
        titled("Draft", name="SecurityAgent")
    monkeypatch.setattr(context, "regex", None)
    with pytest.raises(ValueError):
        titled("Draft")


def test_browser_override_and_helper_names():
    for root in context._BROWSERS:
        for suffix in ("", ".helper", "-helper"):
            key = root + suffix
            settings = replace(TITLES, title_allow_bundle_ids=(key,))
            with pytest.raises(ValueError):
                titled("Test", settings, id=key.upper())
            context.decode_line(event(front=dict(APP, id=key)), "test", 100, 100, settings=settings)
    titled(
        "Draft",
        replace(TITLES, title_allow_bundle_ids=("com.google.chromebook",)),
        id="com.google.chromebook",
    )


def test_history_rechecks_policy_and_cli(capsys):
    config = load_config()
    config.config_path.parent.mkdir(parents=True)
    config.config_path.write_text(
        "[context]\nenabled=true\ntitles_enabled=true\n"
        'title_allow_bundle_ids=["org.Editor", "com.apple.Safari"]\n'
    )
    with db.open_db(config.db_path) as conn:
        session = new_session(conn)
        sample = titled("Draft")
        assert context.Intervals(session).add(conn, sample, 0)
        sid = session.session_id
        for settings in [
            Context(),
            replace(TITLES, titles_enabled=False),
            replace(TITLES, title_allow_bundle_ids=()),
            replace(TITLES, exclude_title_patterns=("Dra.t",)),
        ]:
            items = context.read_context(conn, session_id=sid, settings=settings)
            assert items[0]["front"] == APP
            assert items[0]["screens"][0]["apps"] == [APP]
        excluded = replace(TITLES, exclude_bundle_ids=("org.editor",))
        assert context.read_context(conn, session_id=sid, settings=excluded) == []
        assert conn.execute("SELECT payload FROM screen_context").fetchone()[0] == sample.payload
    args = ["context", "show", "--session", str(sid)]
    assert cli.main(args) == 0
    assert capsys.readouterr().out.count("エディタ (Draft)") == 2
    assert cli.main([*args, "--json"]) == 0
    assert json.loads(capsys.readouterr().out)[0]["front"]["title"] == "Draft"
    assert cli.main(["status"]) == 0
    cli.doctor(probe_helper=False)
    assert capsys.readouterr().out.count("Lv.2 configured (1 allowed for titles)") == 2
    with config.config_path.open("a") as out:
        out.write('exclude_title_patterns=["Draft"]\n')
    for flags in ([], ["--json"]):
        assert cli.main([*args, *flags]) == 0
        output = capsys.readouterr()
        assert "Draft" not in output.out + output.err
        assert "title" not in output.out
    config.config_path.write_text("[context]\nenabled=true\n")
    assert cli.main(["status"]) == 0
    assert "Lv.1" in capsys.readouterr().out


def test_history_rejects_unsafe_legacy_titles(tmp_path):
    with db.open_db(tmp_path / "store") as conn:
        session = new_session(conn)
        data = json.loads(titled("Draft").payload)
        data["front"]["id"] = "com.apple.Passwords"
        data["screens"][0]["apps"] = [
            dict(APP, id="com.apple.Safari", title="Draft"),
            dict(APP, title="secret=Dummy"),
        ]
        settings = replace(
            TITLES, title_allow_bundle_ids=("com.apple.passwords", "com.apple.safari", "org.editor")
        )
        context.Intervals(session).add(conn, context.Sample(1, 100, json.dumps(data)), 0)
        items = context.read_context(conn, session_id=session.session_id, settings=settings)
        assert items == []
        data["front"] = APP
        conn.execute("UPDATE screen_context SET payload=?", (json.dumps(data),))
        items = context.read_context(conn, session_id=session.session_id, settings=settings)
        assert len(items[0]["screens"][0]["apps"]) == 2
        assert "title" not in json.dumps(items)


def test_screen_titles_checked_independently():
    apps = [dict(APP, title="Draft", id=key) for key in ("org.a", "org.b", "org.c")]
    settings = replace(TITLES, title_allow_bundle_ids=("org.a", "org.b", "org.c"))
    for screen_apps in (apps, [dict(APP, title="Draft")], [dict(apps[0], title="token=Dummy")]):
        line = event(screens=[dict(d=1, apps=screen_apps)])
        with pytest.raises(ValueError):
            context.decode_line(line, "test", 100, 100, settings=settings)
    context.decode_line(
        event(screens=[dict(d=1, apps=apps[:2])]), "test", 100, 100, settings=settings
    )


def test_large_settings_survive_short_pipe_writes(monkeypatch):
    capture = context.Capture(load_config(), lambda _: None)
    payload = (
        json.dumps(
            {
                "run": capture.run,
                "title_allow_bundle_ids": ["a" * 255] * 32,
                "exclude_bundle_ids": ["b" * 255] * 32,
                "exclude_title_patterns": ["例" * 128] * 32,
                "titles_enabled": True,
            },
            ensure_ascii=False,
        ).encode()
        + b"\n"
    )
    assert context.MAX_LINE < len(payload) <= 49152
    received = bytearray()

    def write(fd, data):
        received.extend(data[:4096])
        return min(4096, len(data))

    with monkeypatch.context() as m:
        m.setattr(context.os, "write", write)
        capture._send(SimpleNamespace(stdin=SimpleNamespace(fileno=lambda: 1)), payload)
    assert received == payload


MCP = replace(TITLES, mcp_enabled=True, mcp_titles=True)


def test_attach_requires_matching_open_session_and_generation(monkeypatch):
    config = replace(load_config(), context=TITLES)
    sid = ingest.start(config, 100)
    with db.open_db(config.db_path) as conn:
        store = db.store_id(conn)
        context.clear_context(conn, all=True)
    monkeypatch.setattr(context.Capture, "start", lambda _: pytest.fail("invalid attachment"))
    args = dict(
        db_path=config.db_path,
        store_id=store,
        session_id=sid,
        expected_started_at=100,
        config=config,
    )
    for change in (
        dict(store_id="other"),
        dict(session_id=999),
        dict(expected_started_at=99),
        dict(expected_clear_generation=0),
    ):
        with pytest.raises(context.StaleSession):
            context.attach_session_capture(**(args | change))
    for change in (
        dict(config=load_config()),
        dict(session_id=True),
        dict(expected_started_at=float("nan")),
        dict(expected_clear_generation=True),
        dict(store_id=""),
    ):
        with pytest.raises(ValueError):
            context.attach_session_capture(**(args | change))
    ingest.end(config, sid, 110)
    with pytest.raises(context.StaleSession):
        context.attach_session_capture(**args)


@pytest.mark.parametrize("action", ["end", "clear", "replace", "stop"])
def test_attach_names_only_and_stops_even_without_more_samples(tmp_path, action):
    helper = tmp_path / "observer"
    stopped = tmp_path / "stopped"
    helper.write_text(f"""#!{sys.executable}
import json, sys, time
from pathlib import Path
settings = json.loads(sys.stdin.readline())
assert not settings["titles_enabled"] and not settings["title_allow_bundle_ids"]
data = json.loads({event()!r})
data.update(run=settings["run"], at=time.time())
data["front"]["title"] = "Not allowed"
print(json.dumps(data), flush=True)
del data["front"]["title"]
data.update(seq=2, at=time.time())
print(json.dumps(data), flush=True)
for line in sys.stdin:
    if line.strip() == "stop":
        Path({str(stopped)!r}).touch()
        break
""")
    helper.chmod(0o700)
    config = replace(load_config(), context=replace(TITLES, helper_path=str(helper)))
    start = time.time() - 5
    sid = ingest.start(config, start)
    with db.open_db(config.db_path) as conn:
        store = db.store_id(conn)
    with context.attach_session_capture(
        config.db_path,
        store,
        sid,
        expected_started_at=start,
        config=config,
        expected_clear_generation=0,
    ) as capture:
        deadline = time.monotonic() + 3
        with db.open_db(config.db_path, read_only=True) as conn:
            while not ranges(conn) and time.monotonic() < deadline:
                time.sleep(0.01)
            rows = conn.execute("SELECT session_id, payload FROM screen_context").fetchall()
            assert len(rows) == 1 and rows[0][0] == sid and "title" not in rows[0][1]
        if action == "clear":
            with db.open_db(config.db_path) as conn:
                context.clear_context(conn, all=True)
        elif action == "end":
            ingest.end(config, sid, time.time())
        elif action == "replace":
            # The replacement has the same store ID, session and epoch.
            other = tmp_path / "backup"
            with (
                db.open_db(config.db_path, read_only=True) as conn,
                closing(sqlite3.connect(other)) as copy,
            ):
                conn.backup(copy)
            other.replace(config.db_path)
        else:
            capture.stop()
        assert capture.closed.wait(1.5)
    assert stopped.exists()
    with db.open_db(config.db_path, read_only=True) as conn:
        assert len(ranges(conn)) == int(action in ("replace", "stop"))


def test_public_context_reloads_permissions_and_pins_store():
    config = load_config()
    config.config_path.parent.mkdir(parents=True)
    settings = (
        "[context]\nenabled=true\nmcp_enabled=true\ntitles_enabled=true\n"
        'title_allow_bundle_ids=["org.editor"]\nmcp_titles=true\n'
    )
    config.config_path.write_text(settings)
    config = load_config()
    with db.open_db(config.db_path) as conn, conn:
        session = new_session(conn)
        sid = session.session_id
        rid = db.add_recording(conn, sid, "test.wav", 100, 10, "mic")
        data = json.loads(event())
        data["screens"][0]["apps"][0]["title"] = "Demo"
        for index in range(4):
            conn.execute(
                "INSERT INTO screen_context(session_id,first_seen,last_seen,payload) "
                "VALUES(?,?,?,?)",
                (sid, 100 + index, 100 + index, json.dumps(data)),
            )

    def read(store=session.store_id, **kwargs):
        return context.read_screen_context(config.db_path, store, config, rid, 1, **kwargs)

    assert read()["items"] == []
    ingest.end(config, sid, 110)
    before = config.db_path.read_bytes()
    page = read()
    assert len(page["items"]) == 3 and page["truncated"] and "Demo" not in str(page)
    assert len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode()) <= 2048
    assert len(read(radius=0)["items"]) == 1
    assert "Demo" in str(read(include_titles=True))
    restricted = replace(config, context=replace(config.context, mcp_titles=False))
    no_titles = context.read_screen_context(
        config.db_path, session.store_id, restricted, rid, 1, include_titles=True
    )
    assert "Demo" not in str(no_titles)
    with pytest.raises(context.StaleSession):
        read("other")
    with pytest.raises(ValueError):
        read(radius=61)
    config.config_path.write_text(settings.replace("mcp_titles=true", "mcp_titles=false"))
    assert "Demo" not in str(read(include_titles=True))
    for key in ("enabled", "mcp_enabled"):
        config.config_path.write_text(settings.replace(f"\n{key}=true", f"\n{key}=false"))
        with pytest.raises(ValueError):
            read()
    config.config_path.unlink()
    with pytest.raises(ValueError):
        read()
    assert config.db_path.read_bytes() == before


@pytest.fixture
def screen_store(tmp_path):
    with db.open_db(tmp_path / "store") as conn:
        sid = db.create_session(conn, 100)
        rid = db.add_recording(conn, sid, "first.wav", 100, 10, "mic")
        db.add_recording(conn, sid, "second.wav", 110, 10, "mic")
        db.end_session(conn, sid, 120)

        def add(first, last, *screens, session=sid, front=APP):
            payload = dict(
                v=1,
                layout=1,
                front=front,
                screens=[dict(d=i, apps=apps) for i, apps in enumerate(screens, 1)],
            )
            conn.execute(
                """INSERT INTO screen_context(session_id, first_seen, last_seen, payload)
                   VALUES(?,?,?,?)""",
                (session, first, last, json.dumps(payload)),
            )

        def read(settings=MCP, **changes):
            args = dict(recording_id=rid, seconds=9) | changes
            return context.mcp_screen_context(
                conn, replace(load_config(), context=settings), **args
            )

        yield conn, add, read


def test_mcp_screen_limits_and_time(screen_store, monkeypatch):
    conn, add, read = screen_store
    for key, invalid in {
        "recording_id": [True, 0, -1, 1.0, 999, 2**63],
        "seconds": [-1, 11, float("nan"), float("inf"), False, "9"],
        "radius": [-1, 61, float("nan"), float("inf"), True, "1"],
        "include_titles": [1, "true", None],
    }.items():
        for value in invalid:
            with pytest.raises(ValueError):
                read(**{key: value})
    for settings in (replace(MCP, enabled=False), replace(MCP, mcp_enabled=False)):
        with pytest.raises(ValueError):
            read(settings)
    other = db.create_session(conn, 100)
    add(109, 109, [APP], session=other)
    db.end_session(conn, other, 120)
    add(100, 107, [APP])
    add(108, 108, [APP])
    add(110, 110, [APP])
    add(111, 112, [APP])
    assert read(radius=0) == dict(
        recording_id=1, seconds=9, radius=0, apps={}, items=[], truncated=False
    )
    assert [i["dt"] for i in read(radius=1)["items"]] == [[-1, -1], [1, 1]]
    result = read(seconds=10, radius=60)
    assert [i["dt"] for i in result["items"]] == [[0, 0], [1, 2], [-2, -2]]
    assert result["truncated"]
    monkeypatch.setattr(context.time, "time", lambda: 86400 + 110)
    assert [i["dt"] for i in read(replace(MCP, retention_days=1))["items"]] == [[2, 3]]
    assert len(read()["items"]) == 3
    conn.execute("UPDATE sessions SET ended_at=NULL")
    assert read()["items"] == [] and read()["apps"] == {} and not read()["truncated"]


def test_mcp_screen_title_policy(screen_store, monkeypatch):
    _, add, read = screen_store
    add(
        105,
        110,
        [dict(APP, title="Draft"), dict(APP, id="com.apple.Safari", title="Browser")],
        [dict(APP, title="secret=Dummy")],
    )
    settings = replace(MCP, title_allow_bundle_ids=("org.editor", "com.apple.safari"))
    assert "title" not in json.dumps(read(settings))
    result = json.dumps(read(settings, include_titles=True))
    assert "Draft" in result and "Browser" not in result and "Dummy" not in result
    for changes in (
        dict(titles_enabled=False),
        dict(mcp_titles=False),
        dict(title_allow_bundle_ids=()),
        dict(exclude_title_patterns=("Dra.t",)),
    ):
        assert "title" not in json.dumps(read(replace(settings, **changes), include_titles=True))
    excluded = read(replace(settings, exclude_bundle_ids=("org.editor",)), include_titles=True)
    assert excluded["items"] == [] and excluded["apps"] == {} and not excluded["truncated"]
    monkeypatch.setattr(context, "regex", None)
    assert "title" not in json.dumps(read(settings, include_titles=True))


def test_mcp_screen_priorities_and_graphemes(screen_store):
    _, add, read = screen_store
    cluster = "e\u0301"
    reader = dict(name="Reader", id="org.reader", title="Reader title")
    add(109, 109, [reader, dict(APP, id="org.extra"), dict(APP, title=cluster * 49)])
    add(110, 110, [dict(APP, title="Far")])
    settings = replace(MCP, title_allow_bundle_ids=("org.editor", "org.reader"))
    result = read(settings, include_titles=True)
    assert result["truncated"] and len(result["apps"]) == 2
    assert result["items"][0]["screens"][0]["apps"] == [
        dict(app="a", title=cluster * 48),
        dict(app="b", title="Reader title"),
    ]
    assert "Far" not in json.dumps(result)
    # Match only the shortened form.
    blocked = replace(settings, exclude_title_patterns=("^" + cluster * 48 + "$",))
    assert "title" not in read(blocked, include_titles=True)["items"][0]["screens"][0]["apps"][0]


def test_mcp_screen_front_across_displays(screen_store):
    _, add, read = screen_store
    reader = dict(id="org.reader", name="Reader", title="Reader")
    add(109, 109, [reader], [dict(reader, title="Second")], [dict(APP, title="Front")])
    settings = replace(MCP, title_allow_bundle_ids=("org.editor", "org.reader"))
    result = read(settings, include_titles=True)
    assert result["truncated"]
    screens = result["items"][0]["screens"]
    assert [s["apps"][0].get("title") for s in screens] == ["Reader", None, "Front"]


@pytest.mark.parametrize("width, remaining", [(40, 3), (95, 2), (245, 1)])
def test_mcp_screen_byte_budget(screen_store, width, remaining):
    _, add, read = screen_store
    apps = [dict(APP, title="あ" * 48), dict(APP, id="org.reader", title="い" * 48)]
    apps += [dict(name="名" * 42, id=f"org.{i}." + "x" * width) for i in range(6)]
    for at in (108, 109, 110):
        add(at, at, apps[:2], apps[2:4], apps[4:6], apps[6:])
    result = read(
        replace(MCP, title_allow_bundle_ids=("org.editor", "org.reader")), include_titles=True
    )
    encoded = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode()
    assert len(encoded) <= 2048 and result["truncated"]
    items = result["items"]
    assert [i["dt"] for i in items] == [[0, 0], [-1, -1], [1, 1]][:remaining]
    refs = [a for item in items for screen in item["screens"] for a in screen["apps"]]
    assert set(result["apps"]) == {a["app"] for a in refs}
    assert items[0]["front"] == "a"
    if remaining == 1:
        assert len(refs) < 8
    else:
        assert len(refs) == 8 * remaining
    assert not any("title" in a for a in refs)


def test_history_filters_before_limits(screen_store):
    conn, add, read = screen_store
    hidden = dict(id="org.hidden", name="Hidden")
    private = dict(id="org.other", name="Bitwarden Desktop")
    visible = dict(id="org.notes", name="Notes")
    settings = replace(MCP, exclude_bundle_ids=("org.hidden",))
    for at, front in enumerate([hidden, private, hidden, private], 108):
        add(at, at, [APP], front=front)
    for at in (104, 105, 106):
        add(at, at, [hidden, private, visible, APP])
    items = context.read_context(conn, session_id=1, settings=settings)
    assert [i["screens"][0]["apps"] for i in items] == [[visible, APP]] * 3
    result = read(settings)
    assert [i["dt"] for i in result["items"]] == [[-3, -3], [-4, -4], [-5, -5]]
    assert result["apps"] == {"a": [APP["name"], APP["id"]], "b": ["Notes", "org.notes"]}
    assert not result["truncated"]
    add(103, 103, [APP])
    assert read(settings)["truncated"]


def test_mcp_app_keys_and_display_limit(screen_store):
    _, add, read = screen_store
    for i in range(3):
        apps = [dict(id=f"x{i}{j}", name="X") for j in range(11)]
        add(107 + i, 107 + i, *(apps[j : j + 2] for j in range(1, 11, 2)), front=apps[0])
    result = read()
    assert result["truncated"]
    assert all(len(item["screens"]) == 4 for item in result["items"])
    assert len(result["apps"]) == 27 and result["apps"]["a0"] == ["X", "x08"]


def test_wire_private_apps_and_surrogates():
    for name in (
        "SecurityAgent",
        "1Password 8",
        "Bitwarden",
        "Keychain Access",
        "Passwords",
        "Mika",
    ):
        with pytest.raises(ValueError, match="excluded app"):
            sample(front=dict(APP, name=name))
    for suffix in (".helper", "-helper"):
        with pytest.raises(ValueError, match="excluded app"):
            sample(front=dict(APP, id="com.apple.Passwords" + suffix))
    with pytest.raises(ValueError, match="invalid app name"):
        sample(front=dict(APP, name="bad\ud800"))


def test_scalar_title_contract():
    settings = replace(TITLES, exclude_title_patterns=(r"Confidential\sProject",))
    for title in (
        "Be\u200barer\tSecretToken",
        "Confiden\u200btial\nProject",
        "Bearer SecretToken",
        "Confidential Project",
        "a  \u0301b",
    ):
        with pytest.raises(ValueError, match="invalid title"):
            titled(title, settings)
    assert json.loads(titled("a \u0301b").payload)["front"]["title"] == "a \u0301b"


def test_end_clips_audio_edges_and_preserves_existing_start():
    config = load_config()
    sid = ingest.start(config, 100)
    with db.open_db(config.db_path) as conn, conn:
        db.add_recording(conn, sid, "first.wav", 101, 60, "mic")
        db.add_recording(conn, sid, "second.wav", 162, 60, "mic")
        conn.executemany(
            "INSERT INTO screen_context(session_id,first_seen,last_seen,payload) VALUES(?,?,?,?)",
            [
                (sid, first, last, "{}")
                for first, last in [
                    (100, 100.5),
                    (100.9, 161.003),
                    (161.1, 161.9),
                    (161.5, 180),
                    (162, 170),
                    (171, 222.004),
                    (225, 226),
                ]
            ],
        )
    ingest.end(config, sid, 226)
    with db.open_db(config.db_path) as conn:
        assert ranges(conn) == [(101, 161), (162, 170), (171, 222)]


def test_recovery_clips_partial_tail(write_wav):
    config = load_config()
    config.audio_dir.mkdir(parents=True)
    sid, fd, start, _ = recorder._create_session(config)
    try:
        directory = config.audio_dir / str(sid)
        ms = int(start * 1000) + 1
        write_wav(directory / f"mic-{ms}-000001.wav", 16000)
        (directory / f".mic-{ms + 1000}-000002.wav.partial").touch()
        with db.open_db(config.db_path) as conn, conn:
            conn.execute(
                "INSERT INTO screen_context(session_id,first_seen,last_seen,payload) "
                "VALUES(?,?,?,?)",
                (sid, start + 0.1, start + 2, "{}"),
            )
    finally:
        os.close(fd)
    assert recorder.recover_sessions(config) == 1
    with db.open_db(config.db_path) as conn:
        assert ranges(conn) == [(start + 0.1, ms / 1000 + 1)]


def test_queue_time_is_not_sample_age(monkeypatch):
    capture = context.Capture(load_config(), lambda _: None)
    with db.open_db(capture.config.db_path) as conn:
        capture.session = new_session(conn)
    monkeypatch.setattr(context.time, "time", lambda: 100)
    capture._read(io.BytesIO(event(run=capture.run)))
    capture.closed.clear()
    capture.warn = pytest.fail
    monkeypatch.setattr(context.time, "time", lambda: 110)

    def add(self, conn, sample, tick, closed):
        assert sample.at == 100
        closed.set()

    monkeypatch.setattr(context.Intervals, "add", add)
    capture._consume(None)


def test_close_error_still_reaps_helper(monkeypatch):
    capture = context.Capture(load_config(), pytest.fail)
    with db.open_db(capture.config.db_path) as conn:
        capture.session = new_session(conn)
    process = Mock()
    process.stdin.close.side_effect = BrokenPipeError
    hooks = Mock()
    monkeypatch.setattr(context, "find_helper", lambda _: "helper")
    monkeypatch.setattr(context.subprocess, "Popen", Mock(return_value=process))
    monkeypatch.setattr(context, "atexit", hooks)
    monkeypatch.setattr(os, "set_blocking", Mock())
    monkeypatch.setattr(threading.Thread, "start", Mock())
    monkeypatch.setattr(capture, "_send", Mock())
    monkeypatch.setattr(capture, "_consume", Mock())
    capture._run()
    process.stdin.close.assert_called_once()
    process.wait.assert_called_once()
    hooks.unregister.assert_called_once_with(hooks.register.call_args.args[0])


def test_end_without_valid_audio_ignores_other_sessions():
    config = load_config()
    sid = ingest.start(config, 100)
    other = ingest.start(config, 100)
    with db.open_db(config.db_path) as conn, conn:
        db.add_recording(conn, sid, "empty.wav", 150, 0, "mic")
        db.add_recording(conn, other, "other.wav", 100, 300, "mic")
        conn.executemany(
            """INSERT INTO screen_context(session_id, first_seen, last_seen, payload)
               VALUES(?,100,400,'{}')""",
            [(sid,), (other,)],
        )
    ingest.end(config, sid, 400)
    with db.open_db(config.db_path) as conn:
        assert [r[0] for r in conn.execute("SELECT session_id FROM screen_context")] == [other]
