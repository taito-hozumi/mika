import json
import os
import sqlite3
import sys
from datetime import datetime
from stat import S_IMODE

import pytest

from mika import cli, db, ingest, onnx_backend, vector_snapshot
from mika.config import Config, ConfigError, load_config
from mika.embeddings import EmbeddingError


def test_version(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])
    assert exc.value.code == 0
    assert capsys.readouterr().out == "mika 0.3.0\n"


def test_no_arguments_prints_the_same_help_as_help_flag(capsys):
    assert cli.main([]) == 0
    no_args = capsys.readouterr()
    with pytest.raises(SystemExit) as exc:
        cli.main(["--help"])
    assert exc.value.code == 0
    assert capsys.readouterr() == no_args
    assert no_args.out.startswith("usage: mika ")
    assert no_args.err == ""


def test_show_help_explains_command_and_recording_id(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["show", "--help"])
    assert exc.value.code == 0
    output = capsys.readouterr().out
    assert "show a recording and its transcript" in output
    assert "recording ID from 'mika list'" in output


@pytest.mark.parametrize(
    ("command", "message"),
    [
        ("tail", "No transcripts yet."),
        ("list", "No recordings yet."),
    ],
)
def test_empty_db_prints_message(command, message, capsys):
    with db.open_db(load_config().db_path):
        pass
    assert cli.main([command]) == 0
    assert capsys.readouterr().out == f"{message}\n"


@pytest.mark.parametrize("enabled", ["false", "true"])
def test_import_without_enabled_files_prints_configuration_hint(enabled, capsys):
    config = load_config()
    config.config_path.parent.mkdir()
    config.config_path.write_text(
        f'[agent_logs]\nenabled = {enabled}\nclaude_code = true\ncodex_paths = ["inactive.jsonl"]\n'
    )
    assert cli.main(["import-agent-logs"]) == 0
    assert capsys.readouterr().out == (
        "Nothing to import: set agent_logs.enabled and list files in config.toml.\n"
    )
    assert not config.db_path.exists()


def test_status_missing_creates_nothing(tmp_path, capsys):
    assert cli.main(["status"]) == 0
    assert capsys.readouterr().out.endswith("Not set up. Run 'mika setup' first.\n")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("old,new", [(0, 30), (30, 14), (7, 10), (10, 0)])
def test_set_retention_preserves_private_toml_and_checks_confirmation(old, new, capsys):
    path = load_config().config_path
    path.parent.mkdir()
    content = (
        "# audio_retention_days = 42\r\n"
        f'  "audio_retention_days"  =  {old}  # 保持\r\n'
        '[record]\r\nsource = "both"\r\n# keep this too'
    ).encode()
    path.write_bytes(content)
    path.chmod(0o600)
    command = ["set-retention", str(new), "--expected-days", str(old)]
    if new and (not old or new < old):
        assert cli.main(command) == 1
        assert "--confirm-shortening" in capsys.readouterr().err
        assert path.read_bytes() == content
        command.append("--confirm-shortening")
    assert cli.main(command) == 0
    assert path.read_bytes() == content.replace(f"  {old}  #".encode(), f"  {new}  #".encode())
    assert S_IMODE(path.stat().st_mode) == 0o600
    assert list(path.parent.iterdir()) == [path]
    assert cli.main(["status", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["audio_retention_days"] == new
    assert not load_config().data_dir.exists()


def test_retention_default_and_missing_key(monkeypatch):
    path = load_config().config_path
    command = ["set-retention", "14", "--expected-days", "7"]
    assert cli.main(command) == 0
    assert path.read_text() == "audio_retention_days = 14\n"
    assert S_IMODE(path.stat().st_mode) == 0o600
    path.write_text("# keep\n[asr]\nlanguage = 'ja'\n")
    monkeypatch.setenv("MIKA_ASR_LANGUAGE", "en")
    assert cli.main(command) == 0
    assert path.read_text() == "audio_retention_days = 14\n# keep\n[asr]\nlanguage = 'ja'\n"


def test_set_retention_refuses_stale_invalid_or_unsafe_edits(monkeypatch):
    path = load_config().config_path
    path.parent.mkdir()
    original = b"audio_retention_days = 30\n"
    path.write_bytes(original)
    command = ["set-retention", "14", "--expected-days", "30", "--confirm-shortening"]
    assert cli.main(["set-retention", "14", "--expected-days", "7"]) == 1
    assert cli.main(["set-retention", "-1", *command[2:]]) == 1
    for key, value in [("MIKA_VIEW_ONLY", "on"), ("MIKA_AUDIO_RETENTION_DAYS", "30")]:
        monkeypatch.setenv(key, value)
        assert cli.main(command) == 1
        monkeypatch.delenv(key)
    assert path.read_bytes() == original
    target = path.rename(path.with_name("other.toml"))
    path.symlink_to(target)
    assert cli.main(command) == 1
    assert target.read_bytes() == original and path.is_symlink()
    path.unlink()
    for invalid in [
        b"invalid",
        original + b'[asr]\nlanguage="""ja\naudio_retention_days = 30\n"""',
    ]:
        path.write_bytes(invalid)
        assert cli.main(command) == 1
        assert path.read_bytes() == invalid


def test_status_existing_db(capsys):
    with db.open_db(load_config().db_path) as conn, conn:
        session = db.create_session(conn, 10)
        recording = db.add_recording(conn, session, "mic.wav", 10, 2, "mic")
        chunk = db.add_chunk(conn, recording, 0, 2)
        db.add_segment(conn, chunk, 0, 1, "テストの文字起こし")
    assert cli.main(["status"]) == 0
    output = capsys.readouterr().out
    assert "Active recording sessions: 1" in output
    assert "Pending chunks: 1" in output
    assert "テストの文字起こし" in output


@pytest.fixture
def supported_platform(monkeypatch):
    monkeypatch.setattr(cli.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(cli.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(cli.platform, "mac_ver", lambda: ("15.1", ("", "", ""), "arm64"))


@pytest.mark.parametrize("kind", ["private", "shared", "symlink"])
def test_doctor_run_directory(supported_platform, capsys, tmp_path, kind):
    run = load_config().data_dir / "run"
    run.parent.mkdir()
    if kind == "symlink":
        run.symlink_to(tmp_path / "missing")
    else:
        run.mkdir(mode=0o700)
        if kind == "shared":
            run.chmod(0o750)
    assert cli.main(["doctor"]) == (0 if kind == "private" else 1)
    assert ("NG   Run directory" in capsys.readouterr().out) == (kind != "private")


def test_doctor_ok(supported_platform, capsys):
    cfg = load_config()
    cfg.config_path.parent.mkdir()
    cfg.config_path.touch()
    cfg.data_dir.mkdir()
    assert cli.main(["doctor"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len([line for line in lines if line.startswith("OK")]) == 9
    assert not [line for line in lines if line.startswith("NG")]
    # Transcription and recording are not set up yet: warnings, not failures.
    assert [line.split(";")[0] for line in lines if line.startswith("WARN")] == [
        "WARN ASR model: not configured",
        "WARN VAD model: not configured",
        "WARN Recording helper not found",
    ]


@pytest.mark.parametrize("count", [1, 2])
def test_doctor_warns_about_audio_directories_it_can_never_clean(supported_platform, capsys, count):
    cfg = load_config()
    for session in range(1, count + 1):
        directory = cfg.audio_dir / str(session)
        directory.mkdir(parents=True)
        (directory / ".mika-recording.lock").write_bytes(b"{damaged")
    (cfg.audio_dir / "7").mkdir()  # no lock file: not reported
    assert cli.main(["doctor"]) == 0
    (line,) = [line for line in capsys.readouterr().out.splitlines() if "lock file" in line]
    noun = "directory has" if count == 1 else "directories have"
    assert line.startswith(f"WARN {count} audio {noun} a lock file Mika cannot read")
    assert line.endswith(f"(for example {cfg.audio_dir / '1'})")


def test_doctor_missing_is_warning(supported_platform, tmp_path, capsys):
    assert cli.main(["doctor"]) == 0
    output = capsys.readouterr().out
    assert "WARN Config missing (using defaults; run 'mika setup' to create it)" in output
    assert "Data directory missing (creatable)" in output
    assert "doctor only checks" not in output
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("parent", [False, True])
def test_broken_data_dir_symlink_is_reported(
    supported_platform, monkeypatch, tmp_path, capsys, parent
):
    link = tmp_path / "external"
    link.symlink_to(tmp_path / "unmounted/store")
    monkeypatch.setenv("MIKA_DATA_DIR", str(link / "data" if parent else link))
    assert cli.main(["doctor"]) == 1
    assert f"NG   Data directory has a broken symbolic link ({link})" in capsys.readouterr().out
    assert cli.main(["setup"]) == 1
    assert "broken symbolic link" in capsys.readouterr().err
    assert not (tmp_path / "unmounted").exists()


def test_doctor_ng(monkeypatch, capsys):
    monkeypatch.setattr(cli.platform, "system", lambda: "Linux")
    monkeypatch.setattr(cli.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(sys, "version_info", (3, 10, 0))
    monkeypatch.setattr(cli.platform, "python_version", lambda: "3.10.0")
    load_config().data_dir.touch()
    assert cli.main(["doctor"]) == 1
    output = capsys.readouterr().out
    assert output.count("NG") == 4
    assert "uv" not in output


def test_doctor_reports_missing_fts5(supported_platform, monkeypatch, capsys):
    real_connect = sqlite3.connect

    class NoFts5:
        def __init__(self, conn):
            self.conn = conn

        def close(self):
            self.conn.close()

        def execute(self, sql, *args):
            if "fts5" in sql:
                raise sqlite3.OperationalError("no such module: fts5")
            return self.conn.execute(sql, *args)

    monkeypatch.setattr(cli.sqlite3, "connect", lambda *a, **k: NoFts5(real_connect(*a, **k)))
    assert cli.main(["doctor"]) == 1
    assert "NG   SQLite FTS5 trigram unavailable" in capsys.readouterr().out


def test_doctor_invalid_config(supported_platform, capsys):
    path = load_config().config_path
    path.parent.mkdir()
    path.write_text("typo = false")
    assert cli.main(["doctor"]) == 1
    assert "NG   Config: unknown setting: typo" in capsys.readouterr().out


def test_setup_initializes_default_home_and_preserves_edits(tmp_path, monkeypatch):
    for key in ("MIKA_HOME", "MIKA_CONFIG", "MIKA_DATA_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME"):
        monkeypatch.delenv(key)
    monkeypatch.setenv("MIKA_AUDIO_RETENTION_DAYS", "2")
    home = tmp_path / "home"
    home.mkdir()
    old_umask = os.umask(0)
    try:
        assert cli.main(["setup"]) == 0
    finally:
        os.umask(old_umask)
    monkeypatch.delenv("MIKA_AUDIO_RETENTION_DAYS")
    config = load_config()
    assert config == Config(home / ".config/mika/config.toml", home / ".local/share/mika")
    assert "t3code" not in config.config_path.read_text()
    assert S_IMODE(config.config_path.stat().st_mode) == 0o600
    assert S_IMODE(config.db_path.stat().st_mode) == 0o600
    assert config.audio_dir.is_dir()
    for directory in (path for path in home.rglob("*") if path.is_dir()):
        assert S_IMODE(directory.stat().st_mode) == 0o700
    with db.open_db(config.db_path, read_only=True) as conn:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    with db.open_db(config.db_path) as conn, conn:
        session = db.create_session(conn, 100)
    config.config_path.write_text("audio_retention_days = 42\n")
    mtime = config.config_path.stat().st_mtime_ns
    source = config.audio_dir / "keep.wav"
    source.write_bytes(b"synthetic audio")
    assert cli.main(["setup"]) == 0
    assert load_config().audio_retention_days == 42
    assert config.config_path.stat().st_mtime_ns == mtime
    assert source.read_bytes() == b"synthetic audio"
    with db.open_db(config.db_path, read_only=True) as conn:
        assert tuple(conn.execute("SELECT id, started_at FROM sessions").fetchone()) == (
            session,
            100,
        )


def test_setup_leaves_unrelated_files_and_existing_modes_unchanged():
    config = load_config()
    parents = (config.config_path.parent, config.data_dir, config.audio_dir)
    for parent in parents:
        parent.mkdir()
        parent.chmod(0o755)
    files = [config.config_path.parent / "other-tool.env", config.data_dir / "README"]
    for path in files:
        path.write_text("keep this file\n")
        path.chmod(0o644)
    mtimes = [path.stat().st_mtime_ns for path in files]
    assert cli.main(["setup"]) == 0
    for path, mtime in zip(files, mtimes, strict=True):
        assert path.read_text() == "keep this file\n"
        assert path.stat().st_mtime_ns == mtime
        assert S_IMODE(path.stat().st_mode) == 0o644
    assert all(S_IMODE(path.stat().st_mode) == 0o755 for path in parents)


@pytest.mark.parametrize("recording_id", [2**63, -(2**63) - 1])
def test_show_reports_out_of_range_recording_id_as_unknown(recording_id, capsys):
    with db.open_db(load_config().db_path):
        pass
    assert cli.main(["show", str(recording_id)]) == 1
    assert capsys.readouterr().err == f"mika: unknown recording ID {recording_id}\n"


@pytest.mark.parametrize("command", [("tail",), ("list",), ("show", "21"), ("index",)])
def test_read_commands_leave_missing_store_uncreated(tmp_path, capsys, command):
    if command[0] in ("show", "index"):
        assert cli.main(command) == 1
        err = capsys.readouterr().err
        assert err == "Not set up. Run 'mika setup' first.\n"
        assert "unknown recording ID" not in err
    else:
        assert cli.main(command) == 0
        assert capsys.readouterr().out.endswith("Not set up. Run 'mika setup' first.\n")
    assert not list(tmp_path.iterdir())


def test_tail_list_and_show_use_saved_recordings(capsys, write_wav):
    config = load_config()
    with db.open_db(config.db_path) as conn, conn:
        session = db.create_session(conn, 100)
        newer = db.add_recording(conn, session, f"{session}/recent.wav", 200, 10, "mic")
        older_path = f"{session}/older.wav"
        older = db.add_recording(conn, session, older_path, 100, 10, "system")
        chunk = db.add_chunk(conn, newer, 0, 10)
        db.add_segment(conn, chunk, 1, 2, "recent transcript")
        chunk = db.add_chunk(conn, older, 0, 10)
        for offset in reversed(range(6)):
            db.add_segment(conn, chunk, offset, offset + 1, f"older transcript {offset}")
    source = write_wav(config.audio_dir / older_path, 16_000)

    assert cli.main(["tail"]) == 0
    tail = capsys.readouterr().out.splitlines()
    assert len(tail) == 5
    assert tail[0].endswith("recent transcript")
    assert tail[-1].endswith("older transcript 2")
    assert cli.main(["list"]) == 0
    rows = capsys.readouterr().out.splitlines()
    assert rows[0].startswith(f"Recording {newer} |")
    assert rows[1].startswith(f"Recording {older} |")
    for row, timestamp in zip(rows, (200, 100), strict=True):
        started = datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M")
        assert f"| started {started} |" in row
    assert cli.main(["show", str(older)]) == 0
    result = capsys.readouterr().out
    assert result.splitlines()[0] == rows[1]
    assert "Audio: present" in result
    assert [line.split()[-1] for line in result.splitlines()[2:]] == list("012345")
    assert "recent transcript" not in result
    source.unlink()
    assert cli.main(["show", str(older)]) == 0
    assert "Audio: missing" in capsys.readouterr().out
    with db.open_db(config.db_path) as conn, conn:
        conn.execute("UPDATE recordings SET deleted_at=300 WHERE id=?", (older,))
    assert cli.main(["show", str(older)]) == 0
    result = capsys.readouterr().out
    assert "Audio: deleted" in result
    assert "older transcript 0" in result
    for unknown in (newer + older + 1, 2**63):
        assert cli.main(["show", str(unknown)]) == 1
        assert "unknown recording ID" in capsys.readouterr().err


def _model_dir(path):
    path.mkdir(parents=True)
    (path / "model.onnx").write_bytes(b"")
    (path / "tokenizer.json").write_text("{}")
    return path


def test_search_loaders_off_without_model_paths():
    config = load_config()
    assert cli._mcp_search_loaders(config.search) == (None, None, config.search.embedding_model)


def test_doctor_reports_files_without_loading_the_model(
    supported_platform, monkeypatch, capsys, tmp_path
):
    directory = _model_dir(tmp_path / "model")
    monkeypatch.setenv("MIKA_EMBEDDING_MODEL_PATH", str(directory))
    monkeypatch.setattr(cli, "_missing_search_modules", lambda: [])

    def unexpected_load(*args, **kwargs):
        pytest.fail("doctor tried to load or hash model files")

    for name in ("_make_session", "_make_tokenizer", "model_fingerprint"):
        monkeypatch.setattr(onnx_backend, name, unexpected_load)
    assert cli.main(["doctor"]) == 0
    output = capsys.readouterr().out
    assert "OK   Embedding model files present:" in output
    assert "doctor only checks that the files exist; run 'mika index' to load the model" in output


def test_search_loaders_require_the_search_extra(monkeypatch, tmp_path):
    monkeypatch.setenv("MIKA_EMBEDDING_MODEL_PATH", str(_model_dir(tmp_path / "ruri")))
    monkeypatch.setattr(cli, "_missing_search_modules", lambda: ["onnxruntime"])
    with pytest.raises(
        ConfigError, match="uv sync --locked --extra setup --extra mcp --extra search"
    ):
        cli._embedding_loader(load_config().search)


@pytest.mark.parametrize("broken", ["embedding", "reranker"])
def test_mcp_loaders_keep_working_stage(monkeypatch, tmp_path, capsys, broken):
    good = "reranker" if broken == "embedding" else "embedding"
    monkeypatch.setenv(f"MIKA_{good.upper()}_MODEL_PATH", str(_model_dir(tmp_path / good)))
    monkeypatch.setenv(f"MIKA_{broken.upper()}_MODEL_PATH", str(tmp_path / "missing"))
    monkeypatch.setattr(cli, "_missing_search_modules", lambda: [])

    load_embedder, load_reranker, model = cli._mcp_search_loaders(load_config().search)
    assert (load_embedder is None) == (broken == "embedding")
    assert (load_reranker is None) == (broken == "reranker")
    assert ("@" in model) == (broken != "embedding")
    captured = capsys.readouterr()
    assert captured.out == ""
    (warning,) = captured.err.splitlines()
    assert "warning" in warning
    assert f"search.{broken}_model_path: model directory does not exist" in warning


def test_doctor_reports_missing_model_as_ng(supported_platform, monkeypatch, capsys, tmp_path):
    monkeypatch.setenv("MIKA_EMBEDDING_MODEL_PATH", str(tmp_path / "missing"))
    monkeypatch.setattr(cli, "_missing_search_modules", lambda: [])
    assert cli.main(["doctor"]) == 1
    output = capsys.readouterr().out
    assert "NG   Embedding model: model directory does not exist" in output
    assert "doctor only checks" not in output


def test_search_loaders_build_local_adapters_lazily(monkeypatch, tmp_path):
    monkeypatch.setenv("MIKA_EMBEDDING_MODEL_PATH", str(_model_dir(tmp_path / "ruri")))
    monkeypatch.setenv("MIKA_RERANKER_MODEL_PATH", str(_model_dir(tmp_path / "rerank")))
    monkeypatch.setattr(cli, "_missing_search_modules", lambda: [])
    load_embedder, load_reranker, model = cli._mcp_search_loaders(load_config().search)
    # Constructing adapters must not import or load any model runtime.
    assert isinstance(load_embedder(model), onnx_backend.OnnxEmbedder)
    assert isinstance(load_reranker("japanese-reranker-xsmall-v2"), onnx_backend.OnnxReranker)


def test_mcp_command_passes_configured_search(monkeypatch):
    calls = {}
    sentinel = (object(), object(), "model@fingerprint")
    monkeypatch.setattr(cli, "_mcp_search_loaders", lambda search: sentinel)

    def fake_run_stdio(path, **kwargs):
        calls.update(kwargs, path=path)
        return 0

    from mika import mcp_server

    monkeypatch.setattr(mcp_server, "run_stdio", fake_run_stdio)
    assert cli.main(["mcp"]) == 0
    assert "MIKA_EMBEDDING_MODEL" not in os.environ
    assert calls == {
        "path": None,
        "load_embedder": sentinel[0],
        "load_reranker": sentinel[1],
        "reranker_model": "japanese-reranker-xsmall-v2",
        "rerank_candidates": 30,
        "embedding_model": sentinel[2],
    }


def test_index_requires_a_model_path(capsys):
    with db.open_db(load_config().db_path):
        pass
    assert cli.main(["index"]) == 1
    assert "embedding_model_path" in capsys.readouterr().err


@pytest.fixture
def index_db():
    config = load_config()
    with db.open_db(config.db_path) as conn, conn:
        session = db.create_session(conn, 10)
        recording = db.add_recording(conn, session, "mic.wav", 10, 2, "mic")
        chunk = db.add_chunk(conn, recording, 0, 2)
        db.add_segment(conn, chunk, 0, 1, "合成の本文です")
        db.add_segment(conn, chunk, 1, 2, "別の合成文です")
    return config


@pytest.mark.parametrize("failed", [False, True])
def test_index_embeds_segments_and_writes_the_snapshot(index_db, monkeypatch, capsys, failed):
    config = index_db

    class Embedder:
        closed = False

        def embed(self, text):
            with db.worker_lock(config.db_path) as acquired:
                assert not acquired
            if failed and text == "別の合成文です":
                raise ValueError("synthetic failure")
            return (1.0, 0.0, 0.0, 0.0)

        def close(self):
            Embedder.closed = True

    build_snapshot = vector_snapshot.build_snapshot

    def check_snapshot_lock(*args):
        with db.worker_lock(config.db_path) as acquired:
            assert not acquired
        return build_snapshot(*args)

    monkeypatch.setattr(vector_snapshot, "build_snapshot", check_snapshot_lock)
    model = config.search.embedding_model
    monkeypatch.setattr(cli, "_embedding_loader", lambda _: (lambda _: Embedder(), model))
    assert cli.main(["index"]) == int(failed)
    out = capsys.readouterr().out
    assert f"Segments that could not be embedded: {int(failed)}" in out
    assert "Vector snapshot: written" in out
    assert Embedder.closed
    data_dir = vector_snapshot.data_dir_for(config.db_path)
    assert vector_snapshot.read_header(data_dir, model) is not None
    with db.worker_lock(config.db_path) as acquired:
        assert acquired


def test_index_exits_when_worker_holds_lock(index_db, monkeypatch, capsys):
    def unexpected_load(_config):
        pytest.fail("index must acquire its lock before preparing models")

    monkeypatch.setattr(cli, "_embedding_loader", unexpected_load)
    with db.worker_lock(index_db.db_path) as acquired:
        assert acquired
        assert cli.main(["index"]) == 1
    assert (
        "another Mika worker or index run is using the database; try again later"
        in capsys.readouterr().err
    )


@pytest.mark.parametrize("make_lock_path", [os.mkfifo, os.mkdir], ids=["fifo", "directory"])
def test_index_rejects_nonregular_worker_lock(index_db, capsys, make_lock_path):
    path = index_db.db_path
    make_lock_path(path.with_name(path.name + ".worker.lock"))
    assert cli.main(["index"]) == 1
    error = capsys.readouterr().err
    assert error.startswith("mika: ")
    assert "worker lock" in error or ".worker.lock" in error
    assert "Traceback" not in error


def test_index_probe_failure_preserves_existing_vectors_and_snapshot(index_db, monkeypatch, capsys):
    config = index_db
    old_model = "original"
    data_dir = vector_snapshot.data_dir_for(config.db_path)

    class Embedder:
        def embed(self, text):
            return [1.0, 0.0]

    monkeypatch.setattr(cli, "_embedding_loader", lambda _: (lambda _: Embedder(), old_model))
    assert cli.main(["index"]) == 0
    capsys.readouterr()
    original_snapshot = vector_snapshot.snapshot_path(data_dir, old_model).read_bytes()
    with db.open_db(config.db_path, read_only=True) as conn:
        original_rows = conn.execute(
            "SELECT * FROM segment_embeddings ORDER BY segment_id"
        ).fetchall()

    class BrokenEmbedder:
        closed = False

        def embed(self, text):
            assert text == "probe"
            raise RuntimeError("invalid synthetic ONNX model")

        def close(self):
            BrokenEmbedder.closed = True

    monkeypatch.setattr(
        cli, "_embedding_loader", lambda _: (lambda _: BrokenEmbedder(), "replacement")
    )
    assert cli.main(["index"]) == 1
    assert capsys.readouterr().err == (
        "mika: embedding model warm-up failed (RuntimeError: invalid synthetic ONNX model)\n"
    )
    assert BrokenEmbedder.closed
    assert vector_snapshot.snapshot_path(data_dir, old_model).read_bytes() == original_snapshot
    assert not vector_snapshot.snapshot_path(data_dir, "replacement").exists()
    with db.open_db(config.db_path, read_only=True) as conn:
        assert (
            conn.execute("SELECT * FROM segment_embeddings ORDER BY segment_id").fetchall()
            == original_rows
        )


@pytest.mark.parametrize(
    ("module", "operation", "error"),
    [
        (vector_snapshot, "build_snapshot", vector_snapshot.SnapshotError),
        (cli, "refresh_index", EmbeddingError),
    ],
)
def test_index_reports_errors_without_traceback(
    index_db, monkeypatch, capsys, module, operation, error
):
    def fail(*args):
        raise error("synthetic error")

    embedder = type("Embedder", (), {"embed": lambda self, text: [1.0]})()
    monkeypatch.setattr(cli, "_embedding_loader", lambda _: (lambda _: embedder, "model"))
    monkeypatch.setattr(module, operation, fail)
    assert cli.main(["index"]) == 1
    assert capsys.readouterr().err == "mika: synthetic error\n"


def test_index_ignores_unusable_reranker_path(index_db, monkeypatch, capsys, tmp_path):
    directory = _model_dir(tmp_path / "embedding")
    monkeypatch.setenv("MIKA_EMBEDDING_MODEL_PATH", str(directory))
    monkeypatch.setenv("MIKA_RERANKER_MODEL_PATH", str(tmp_path / "missing"))
    monkeypatch.setattr(cli, "_missing_search_modules", lambda: [])

    class Embedder:
        def __init__(self, path, **kwargs):
            assert path == directory

        def embed(self, text):
            return [1.0, 0.0]

    monkeypatch.setattr(onnx_backend, "OnnxEmbedder", Embedder)
    assert cli.main(["index"]) == 0
    output = capsys.readouterr()
    assert "Vector snapshot: written" in output.out
    assert output.err == ""


def test_index_and_mcp_share_key_and_reindex_when_model_changes(
    index_db, monkeypatch, capsys, tmp_path
):
    from mcp.server.mcpserver import MCPServer

    from mika import mcp_server

    directory = _model_dir(tmp_path / "model")
    monkeypatch.setenv("MIKA_EMBEDDING_MODEL_PATH", str(directory))
    monkeypatch.setenv("MIKA_EMBEDDING_MODEL", "same-name")
    monkeypatch.setattr(cli, "_missing_search_modules", lambda: [])

    class Embedder:
        def __init__(self, path, **kwargs):
            assert kwargs["fingerprint"] == onnx_backend.model_fingerprint(path)
            self.vector = (
                [1.0, 0.0] if (path / "model.onnx_data").read_bytes() == b"first" else [0.0, 1.0]
            )

        def embed(self, text):
            return self.vector

    monkeypatch.setattr(onnx_backend, "OnnxEmbedder", Embedder)
    mcp_keys = []
    transcript_search = mcp_server.TranscriptSearch

    def capture_search_model(path, model, *args, **kwargs):
        mcp_keys.append(model)
        return transcript_search(path, model, *args, **kwargs)

    monkeypatch.setattr(mcp_server, "TranscriptSearch", capture_search_model)
    monkeypatch.setattr(MCPServer, "run", lambda self, transport: None)
    data_dir = vector_snapshot.data_dir_for(index_db.db_path)
    for contents in (b"first", b"second"):
        (directory / "model.onnx_data").write_bytes(contents)
        assert cli.main(["index"]) == 0
        assert cli.main(["mcp"]) == 0
        key = f"same-name@{onnx_backend.model_fingerprint(directory)}"
        assert mcp_keys[-1] == key
        assert capsys.readouterr().out.startswith(f"Embedding model: {key}\n")
        assert load_config().search.embedding_model == "same-name"
        assert vector_snapshot.read_header(data_dir, key) is not None
        with db.open_db(index_db.db_path, read_only=True) as conn:
            assert [
                row["model"] for row in conn.execute("SELECT model FROM segment_embeddings")
            ] == [
                key,
                key,
            ]
    assert mcp_keys[0] != mcp_keys[1]


@pytest.fixture
def fake_recorder_helper(tmp_path, monkeypatch):
    from pathlib import Path

    source = Path(__file__).with_name("fake_recorder.py").read_text(encoding="utf-8")
    helper = tmp_path / "bin" / "mika-recorder"
    helper.parent.mkdir()
    helper.write_text(f"#!{sys.executable}\n{source}")
    helper.chmod(0o755)
    monkeypatch.setenv("MIKA_RECORDER", str(helper))
    return helper


def _transcription_models(tmp_path, monkeypatch):
    from mika.asr_backend import ASR_REQUIRED_FILES

    model = tmp_path / "qwen"
    model.mkdir()
    for name in ASR_REQUIRED_FILES:
        (model / name).write_text("{}")
    (model / "model.safetensors").write_bytes(b"")
    vad = tmp_path / "silero.onnx"
    vad.write_bytes(b"onnx")
    monkeypatch.setenv("MIKA_ASR_MODEL_PATH", str(model))
    monkeypatch.setenv("MIKA_VAD_MODEL_PATH", str(vad))
    monkeypatch.setenv("MIKA_ASR_LANGUAGE", "Japanese")
    return model, vad


def test_doctor_checks_transcription_and_recording(
    supported_platform, fake_recorder_helper, tmp_path, monkeypatch, capsys
):
    from mika import asr_backend

    model, vad = _transcription_models(tmp_path, monkeypatch)
    monkeypatch.setattr(asr_backend, "missing_modules", lambda names: [])
    assert cli.main(["doctor"]) == 0
    output = capsys.readouterr().out
    assert (
        f"OK   ASR model files present: Qwen3-ASR-1.7B-8bit at {model} (language: Japanese;"
        in output
    )
    assert f"OK   VAD model file present: {vad}" in output
    assert "OK   macOS 14.2 or later for recording (15.1)" in output
    assert f"OK   Recording helper: {fake_recorder_helper} (mika-recorder 0.3.0)" in output
    assert "OK   Microphone permission: authorized" in output
    assert "OK   System audio permission: checked when recording starts" in output


def test_doctor_reports_transcription_and_recording_problems(
    supported_platform, fake_recorder_helper, tmp_path, monkeypatch, capsys
):
    from mika import asr_backend

    _transcription_models(tmp_path, monkeypatch)
    monkeypatch.setattr(asr_backend, "missing_modules", lambda names: ["mlx_qwen3_asr"])
    monkeypatch.setattr(cli.platform, "mac_ver", lambda: ("14.1", ("", "", ""), "arm64"))
    monkeypatch.setenv(
        "FAKE_RECORDER_CHECK",
        '{"event":"check","supported":true,"mic":"denied","system":"denied"}',
    )
    assert cli.main(["doctor"]) == 1
    output = capsys.readouterr().out
    assert (
        "NG   asr extra missing (mlx_qwen3_asr); "
        "uv sync --locked --extra setup --extra mcp --extra asr" in output
    )
    assert "NG   macOS 14.2 or later for recording (14.1)" in output
    assert "NG   Microphone permission: denied" in output
    assert "WARN System audio permission: denied" in output


def test_doctor_warns_about_a_helper_of_another_version(
    supported_platform, fake_recorder_helper, tmp_path, monkeypatch, capsys
):
    _transcription_models(tmp_path, monkeypatch)
    monkeypatch.setenv("FAKE_RECORDER_VERSION", "0.0.9")
    cli.main(["doctor"])
    output = capsys.readouterr().out
    assert (
        f"WARN Recording helper {fake_recorder_helper} reports 'mika-recorder 0.0.9', but this "
        "Mika expects 'mika-recorder 0.3.0'; rebuild it with: swift build -c release "
        "--package-path recorder"
    ) in output
    assert "OK   Recording helper:" not in output


@pytest.mark.parametrize(
    ("setting", "message"),
    [
        ("asr", "NG   ASR model: model file config.json is missing"),
        ("vad", "NG   VAD model: VAD model file does not exist"),
        ("helper", "NG   Recording helper: MIKA_RECORDER: not an executable file"),
        ("unsupported", "NG   Recording unsupported: needs macOS 14.2"),
    ],
)
def test_doctor_reports_unusable_paths(
    supported_platform, fake_recorder_helper, tmp_path, monkeypatch, capsys, setting, message
):
    model, vad = _transcription_models(tmp_path, monkeypatch)
    if setting == "asr":
        (model / "config.json").unlink()
    elif setting == "vad":
        vad.unlink()
    elif setting == "helper":
        fake_recorder_helper.chmod(0o644)
    else:
        monkeypatch.setenv(
            "FAKE_RECORDER_CHECK",
            '{"event":"check","supported":false,"reason":"needs macOS 14.2"}',
        )
    assert cli.main(["doctor"]) == 1
    assert message in capsys.readouterr().out


def snapshot(capsys, *args):
    assert cli.main(["status", "--json", *args]) == 0
    output = capsys.readouterr()
    assert output.out.count("\n") == 1 and not output.err
    return json.loads(output.out)


def test_json_missing_and_empty(capsys, tmp_path):
    missing = snapshot(capsys)
    assert missing["setup"] == "missing" and missing["schema_version"] == 1
    assert missing["recording"]["state"] == "unknown"
    assert missing["external_active_sessions"] == 0 and not missing["local_recording_allowed"]
    assert missing["last_audio_at"] is None
    assert missing["devices"] is None and not missing["recent_segments"]
    assert not list(tmp_path.iterdir())
    with db.open_db(load_config().db_path):
        pass
    ready = snapshot(capsys)
    assert ready["setup"] == "ready" and ready["recording"]["is_recording"] is False
    assert not ready["warnings"] and ready["transcribe"]
    assert ready["local_recording_allowed"] and ready["last_audio_at"] is None
    assert ready["audio_retention_days"] == load_config().audio_retention_days
    assert ready["config_dir"] == str(load_config().config_path.parent)


def test_json_snapshot_order_counts_and_no_recovery(capsys):
    config = load_config()
    with db.open_db(config.db_path) as conn, conn:
        session = db.create_session(conn, 12)
        recording = db.add_recording(conn, session, "mic.wav", 12, 30, "mic")
        for i, state in enumerate(("pending", "processing", "failed")):
            chunk = db.add_chunk(conn, recording, i, i + 1)
            conn.execute("UPDATE chunks SET state=? WHERE id=?", (state, chunk))
        for index in range(7):
            db.add_segment(conn, chunk, 2, 3, f"合成\nhello {index}")
    result = snapshot(capsys)
    assert result["active_sessions"] == 1
    assert result["recording"]["state"] == "external" and not result["warnings"]
    assert result["external_active_sessions"] == 1 and result["local_recording_allowed"]
    assert result["last_audio_at"] == 42
    assert result["pending_chunks"] == result["processing_chunks"] == result["failed_chunks"] == 1
    assert result["recent_segments"] == [
        dict(id=i + 1, recording_id=recording, absolute_start=14, text=f"合成\nhello {i}")
        for i in range(6, 1, -1)
    ]
    assert result == snapshot(capsys, "--recent", "5")
    hidden = snapshot(capsys, "--recent", "0")
    assert hidden["recent_segments"] == [] and "hello" not in str(hidden)
    assert hidden["active_sessions"] == 1 and not (config.data_dir / "run").exists()


def test_external_sessions_and_unverified_publications(capsys, monkeypatch):
    monkeypatch.setenv("MIKA_AUDIO_RETENTION_DAYS", "10")
    config = load_config()
    first = ingest.start(config, 10)
    second = ingest.start(config, 20)
    with db.open_db(config.db_path) as conn, conn:
        db.add_recording(conn, first, "first.wav", 10, 30.5, "mic")
        db.add_recording(conn, second, "second.wav", 20, 1, "system")
    status = snapshot(capsys)
    assert status["recording"] == dict(
        state="external",
        source="external",
        is_recording=True,
        session_id=None,
        ready_at=None,
        mic_suspended=False,
        yield_reason=None,
    )
    assert status["external_active_sessions"] == 2 and status["local_recording_allowed"]
    assert status["last_audio_at"] == 40.5 and status["audio_retention_days"] == 10
    run = config.data_dir / "run"
    run.mkdir(mode=0o700)
    path = run / f"{first}.state"
    path.write_bytes(b"invalid")
    for remaining in (1, 0):
        status = snapshot(capsys)
        assert status["recording"]["state"] == "unknown"
        assert status["warnings"][0]["code"] == "session_unverified"
        assert status["external_active_sessions"] == remaining
        assert not status["local_recording_allowed"]
        if remaining:
            ingest.end(config, second, 21)
    path.unlink()
    path.symlink_to("missing")
    assert snapshot(capsys)["recording"]["state"] == "unknown"
    ingest.end(config, first, 41)
    assert snapshot(capsys)["local_recording_allowed"]


@pytest.mark.parametrize(
    "args",
    [
        "status --devices",
        "status --recent 0",
        "status --json --recent 6",
        "status --json --recent -1",
        "status --json --mic-device X",
        "record --source system --mic-device X",
    ],
)
def test_invalid_menu_flags(args, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(args.split())
    assert exc.value.code == 2 and not capsys.readouterr().out


@pytest.mark.parametrize("failure", ["config", "version", "corrupt", "infinite"])
def test_json_errors_are_not_partial(failure, capsys):
    config = load_config()
    with db.open_db(config.db_path) as conn, conn:
        if failure == "version":
            conn.execute("PRAGMA user_version=1000")
        if failure == "infinite":
            session = db.create_session(conn, 12)
            recording = db.add_recording(conn, session, "mic.wav", 12, 30, "mic")
            chunk = db.add_chunk(conn, recording, 0, 1)
            db.add_segment(conn, chunk, 0, 1, "synthetic-secret")
            conn.execute("UPDATE segments SET absolute_start=?", (float("inf"),))
    if failure == "corrupt":
        config.db_path.write_bytes(b"corrupt")
    if failure == "config":
        config.config_path.parent.mkdir()
        config.config_path.write_text("[")
    assert cli.main(["status", "--json"]) == 1
    output = capsys.readouterr()
    assert not output.out and output.err and "synthetic-secret" not in output.err


@pytest.mark.parametrize("reply", ["devices", "timeout", "old", "bad", "none"])
def test_devices_json_only(capsys, monkeypatch, tmp_path, reply):
    path = tmp_path / "fake"
    path.touch(mode=0o700)
    monkeypatch.setenv("MIKA_RECORDER", str(path))
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        assert kwargs["timeout"] == 2
        if reply == "timeout":
            raise cli.subprocess.TimeoutExpired(command, 2)
        if reply == "old":
            raise cli.subprocess.CalledProcessError(1, command)
        mic = dict(uid="a b", name="Test", transport="bltn", reason="default", message="OK")
        event = dict(event="devices", inputs=[], mic=mic if reply == "devices" else None)
        data = b"{" if reply == "bad" else json.dumps(event).encode()
        return cli.subprocess.CompletedProcess(command, 0, stdout=data)

    monkeypatch.setattr(cli.subprocess, "run", run)
    assert snapshot(capsys)["devices"] is None and not calls
    result = snapshot(capsys, "--devices", "--mic-device", "a b")
    assert calls == [[str(path), "devices", "--mic-device", "a b"]]
    if reply == "devices":
        assert result["devices"]["mic"]["uid"] == "a b"
        assert not result["warnings"]
    elif reply == "none":
        assert result["warnings"][0]["code"] == "no_mic"
    else:
        assert result["devices"] is None and result["warnings"][0]["code"] == "devices_unavailable"
