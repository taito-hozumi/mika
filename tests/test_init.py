import hashlib
import json
import os
import shlex
import socket
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from mika import asr_backend, cli, integrations, model_fetch, recorder
from mika.config import load_config
from mika.init_config import Snapshot, locked_directory
from mika.model_catalog import CATALOG

APPLY = ["--non-interactive", "--apply"]
STORAGE = [*APPLY, "--profile", "storage"]


def forbidden(*args, **kwargs):
    pytest.fail("unexpected network or subprocess")


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(model_fetch, "build_opener", forbidden)


def run(capsys, *args, code=0):
    assert cli.main(["init", *args, "--json"]) == code
    out = capsys.readouterr().out
    assert len(out.splitlines()) == 1
    return json.loads(out)


def tty(monkeypatch, replies):
    tokens = iter(replies)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)

    def answer():
        try:
            return next(tokens)
        except StopIteration:
            raise EOFError from None

    monkeypatch.setattr("builtins.input", answer)


def test_plan_and_consent(capsys, tmp_path):
    before = list(tmp_path.rglob("*"))
    plan = run(capsys, "--plan", "--fetch", "asr,vad")
    assert [m["accept"] for m in plan["models"]] == [CATALOG[k].consent for k in ("asr", "vad")]
    assert plan["download_bytes"] == 2470060606
    for args in (
        [],
        ["--non-interactive"],
        [*APPLY, "--fetch", "vad", "--offline"],
        [*APPLY, "--accept", CATALOG["asr"].consent],
        [*APPLY, "--fetch", "asr", "--accept", "asr@stale"],
        [*APPLY, "--fetch", "asr,vad", "--accept", CATALOG["asr"].consent],
        [*APPLY, "--fetch", "unknown"],
        ["--plan", "--apply"],
    ):
        run(capsys, *args, code=2)
    assert list(tmp_path.rglob("*")) == before


@pytest.mark.parametrize("answer", ["", "no", "yeah", None])
def test_interactive_no_download(monkeypatch, capsys, answer):
    monkeypatch.setattr(asr_backend, "missing_modules", lambda names: [])
    tty(monkeypatch, [] if answer is None else [answer])
    result = run(capsys, "--profile", "storage", "--fetch", "vad", code=2)
    assert result["stage"] == "approval"
    assert not load_config().config_path.exists()


def test_interactive_storage_and_repeat(monkeypatch, capsys):
    tty(monkeypatch, ["storage", "y", "n"])
    run(capsys, code=2)
    assert not load_config().config_path.exists()
    tty(monkeypatch, ["storage", "y", "y", ""])
    run(capsys)
    config = load_config()
    path = config.config_path
    assert config.db_path.is_file() and config.audio_dir.is_dir()
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    for folder in (path.parent, config.data_dir, config.audio_dir):
        assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    original = Snapshot.read(path)
    run(capsys, *STORAGE, "--offline")
    assert Snapshot.read(path) == original
    assert not (Path.home() / "Library").exists()


def test_edit_preserves_comments_and_requires_exact_consent(monkeypatch, capsys, tmp_path):
    pytest.importorskip("tomlkit")
    monkeypatch.setattr(asr_backend, "missing_modules", lambda names: [])
    p = load_config().config_path
    p.parent.mkdir()
    old = b'# header\n[asr]\nmodel = "./old"\n\n[vad]\nmodel_path = "old" # keep\nenabled = true\n'
    p.write_bytes(old)
    new = tmp_path / "音 声's.onnx"
    new.write_bytes(b"fake")
    local = ["--local", f"vad={new}"]
    plan = run(capsys, "--plan", "--profile", "storage", *local)
    assert plan["config_sha256"] == hashlib.sha256(old).hexdigest()
    assert plan["replace_required"] == ["vad.model_path"]
    run(capsys, *STORAGE, *local, code=2)
    replace = ["--replace", "vad.model_path", "--config-sha256", plan["config_sha256"]]
    run(capsys, *STORAGE, *local, *replace[:-1], "bad", code=2)
    assert p.read_bytes() == old
    result = run(capsys, *STORAGE, *local, *replace)
    backup = Path(result["backup"])
    assert backup.read_bytes() == old and stat.S_IMODE(backup.stat().st_mode) == 0o600
    assert p.read_bytes() == old.replace(
        b'"old"', json.dumps(str(new), ensure_ascii=False).encode()
    )
    assert load_config().asr.model_path == str(p.parent / "old")


def test_no_setup_extra_and_bad_toml(monkeypatch, capsys):
    monkeypatch.setitem(sys.modules, "tomlkit", None)
    run(capsys, *STORAGE)
    p = load_config().config_path
    original = Snapshot.read(p)
    plan = run(capsys, "--plan", "--profile", "storage", "--disable-vad")
    assert "setup" in str(plan["blockers"])
    run(
        capsys,
        *STORAGE,
        "--disable-vad",
        "--replace",
        "vad.enabled",
        "--config-sha256",
        original.digest,
        code=1,
    )
    assert Snapshot.read(p) == original
    p.write_bytes(b"[invalid")
    run(capsys, *STORAGE, code=1)
    assert p.read_bytes() == b"[invalid"


def test_link_lock_and_concurrent_changes(capsys, tmp_path):
    p = load_config().config_path
    p.parent.mkdir()
    victim = tmp_path / "victim"
    victim.write_bytes(b"")
    p.symlink_to(victim)
    run(capsys, *STORAGE, code=1)
    assert victim.read_bytes() == b""
    p.unlink()
    p.write_bytes(b"original")
    initial = Snapshot.read(p)
    with locked_directory(p.parent), pytest.raises(BlockingIOError):
        initial.publish(b"new")
    p.write_bytes(b"external")
    with pytest.raises(ValueError, match="changed"):
        initial.publish(b"new")
    assert p.read_bytes() == b"external"
    initial = Snapshot.read(p)
    victim.write_bytes(p.read_bytes())
    victim.replace(p)
    with pytest.raises(ValueError, match="changed"):
        initial.publish(b"new")


def test_storage_failure_is_explicit(monkeypatch, capsys):
    def fail(config):
        raise sqlite3.Error("fixture")

    monkeypatch.setattr(cli, "initialize_storage", fail)
    result = run(capsys, *STORAGE, code=1)
    assert result["retry"] == "mika setup" and "DB incomplete" in result["stage"]
    assert load_config().config_path.exists()


def test_local_speech_and_helper(monkeypatch, capsys, tmp_path):
    directory = tmp_path / "model"
    directory.mkdir()
    for name in (*asr_backend.ASR_REQUIRED_FILES, "model.safetensors"):
        (directory / name).write_bytes(b"fake")
    helper = tmp_path / "helper"
    helper.touch(mode=0o700)
    monkeypatch.setattr(recorder, "platform_problem", lambda: None)
    monkeypatch.setattr(asr_backend, "missing_modules", lambda names: [])
    monkeypatch.setattr(cli, "_doctor_recording", lambda *_: None)
    args = [*APPLY, "--local", f"asr={directory}", "--disable-vad", "--helper", str(helper)]
    monkeypatch.setenv("MIKA_VAD_ENABLED", "true")
    assert "override" in str(run(capsys, *args, code=1)["blockers"])
    monkeypatch.delenv("MIKA_VAD_ENABLED")
    result = run(capsys, *args)
    assert result["local_unverified"] == {"asr": str(directory)}
    config = load_config()
    assert config.asr.model_path == str(directory) and not config.vad.enabled
    assert config.record.helper_path == str(helper)


def test_record_without_models(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(recorder, "platform_problem", lambda: None)
    monkeypatch.setattr(cli, "_doctor_recording", lambda *_: None)
    helper = tmp_path / "helper"
    args = [*APPLY, "--profile", "record", "--helper", str(helper)]
    run(capsys, *args, code=1)
    helper.touch(mode=0o700)
    run(capsys, *args)
    assert not load_config().record.transcribe


def test_mcp_and_cli_suggestion(monkeypatch, tmp_path, capsys):
    folder = tmp_path / "テ ス ト's"
    folder.mkdir()
    script = folder / "mika"
    script.touch(mode=0o700)
    monkeypatch.setattr(integrations.sysconfig, "get_path", lambda _: str(folder))
    monkeypatch.setattr(sys, "argv", [str(script)])
    monkeypatch.setenv("MIKA_CONFIG", str(folder / "custom.toml"))
    monkeypatch.setenv("MIKA_RECORDER", str(folder / "helper"))
    monkeypatch.setenv("DO_NOT_EXPORT", "sentinel")
    for name in integrations.CLIENTS:
        assert cli.main(["init", "--print-mcp", name]) == 0
        output = capsys.readouterr().out
        assert "sentinel" not in output
        if name == "claude-desktop":
            server = json.loads(output)["mcpServers"]["mika"]
            assert server["command"] == str(script) and server["args"] == ["mcp"]
            assert server["env"]["MIKA_CONFIG"] == os.environ["MIKA_CONFIG"]
        else:
            argv = shlex.split(output)
            assert argv[-3:] == ["--", str(script), "mcp"]
            assert f"MIKA_CONFIG={os.environ['MIKA_CONFIG']}" in argv
            assert f"MIKA_DATA_DIR={os.environ['MIKA_DATA_DIR']}" in argv
    run(capsys, "--print-mcp", "codex", "--apply", code=2)
    assert not load_config().config_path.exists()
    result = run(capsys, *STORAGE, "--write-cli")
    hint = Path(result["cli_json"])
    assert stat.S_IMODE(hint.stat().st_mode) == 0o600
    assert stat.S_IMODE(hint.parent.stat().st_mode) == 0o700
    assert json.loads(hint.read_text()) == {
        "cli": str(script),
        "environment": {
            k: os.environ[k] for k in ("MIKA_HOME", "MIKA_DATA_DIR", "MIKA_CONFIG", "MIKA_RECORDER")
        },
    }
    monkeypatch.setattr(sys, "argv", ["other"])
    fallback = run(capsys, "--print-mcp", "claude-desktop")["mcpServers"]["mika"]
    assert fallback["command"] == sys.executable and fallback["args"] == ["-m", "mika", "mcp"]


def test_write_cli_only_never_opens_storage_or_runs_setup(tmp_path, capsys, monkeypatch):
    script = tmp_path / "example cli"
    script.touch(mode=0o700)
    config = load_config()
    monkeypatch.setattr(sqlite3, "connect", forbidden)
    monkeypatch.setattr(cli, "initialize_storage", forbidden)
    monkeypatch.setattr(recorder, "recover_sessions", forbidden)
    args = ["--write-cli-only", "--cli-path", str(script), "--view-only"]
    for extra in (["--apply"], ["--plan"], ["--write-cli"], ["--print-mcp", "codex"]):
        run(capsys, *args, *extra, code=2)
    run(capsys, "--view-only", code=2)
    run(capsys, "--write-cli-only", "--cli-path", "relative", code=1)
    assert not Path.home().exists()
    hint = Path(run(capsys, *args)["cli_json"])
    assert hint == Path.home() / "Library/Application Support/Mika/cli.json"
    assert json.loads(hint.read_bytes()) == dict(
        cli=str(script),
        view_only=True,
        environment={k: os.environ[k] for k in ("MIKA_HOME", "MIKA_CONFIG", "MIKA_DATA_DIR")},
    )
    assert not config.config_path.exists() and not config.data_dir.exists()
    config.config_path.parent.mkdir()
    config.config_path.write_bytes(b"audio_retention_days = 10\n")
    config.data_dir.mkdir()
    config.db_path.write_bytes(b"untouched")
    run(capsys, *args)
    assert config.config_path.read_bytes() == b"audio_retention_days = 10\n"
    assert config.db_path.read_bytes() == b"untouched"
    hint.unlink()
    hint.symlink_to(config.config_path)
    run(capsys, *args, code=1)
    assert hint.is_symlink() and config.config_path.read_bytes() == b"audio_retention_days = 10\n"


def test_offline_normal_commands(monkeypatch):
    from mika import mcp_server

    monkeypatch.setattr(mcp_server, "run_stdio", lambda *a, **k: 0)
    constants = SimpleNamespace(HF_HUB_OFFLINE=False, HF_HUB_DISABLE_TELEMETRY=False)
    monkeypatch.setitem(sys.modules, "huggingface_hub.constants", constants)
    flags = ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE", "HF_HUB_DISABLE_TELEMETRY")
    for cmd in ("setup", "doctor", "record", "worker", "index", "mcp"):
        constants.HF_HUB_OFFLINE = False
        for key in flags:
            monkeypatch.setenv(key, "0")
        cli.main([cmd])
        assert all(os.environ[key] == "1" for key in flags)
        assert constants.HF_HUB_OFFLINE and constants.HF_HUB_DISABLE_TELEMETRY


def test_invalid_json_args_and_unapproved_build(capsys, tmp_path):
    result = run(capsys, "--plan", "--profile", "unknown", code=2)
    assert result["stage"] == "arguments"
    run(capsys, *APPLY, "--profile", "record", "--build-recorder", str(tmp_path), code=2)
    assert not load_config().config_path.exists()


def test_build_requires_specific_approval(monkeypatch, capsys, tmp_path):
    from mika import onboarding

    package = tmp_path / "checkout" / "recorder"
    package.mkdir(parents=True)
    (package / "Package.swift").touch()
    monkeypatch.setattr(onboarding, "RECORDER", package)
    monkeypatch.setattr(recorder, "platform_problem", lambda: None)
    monkeypatch.setattr(cli, "_doctor_recording", lambda *_: None)
    monkeypatch.setattr(onboarding.shutil, "which", lambda _: "/usr/bin/swift")
    args = ["--profile", "record", "--build-recorder", str(package)]
    plan = run(capsys, "--plan", *args)
    assert plan["build"] == ["swift", "build", "-c", "release", "--package-path", str(package)]

    def build(command, **opts):
        assert command == plan["build"] and opts["check"] and not opts.get("shell")
        helper = package / ".build/release/mika-recorder"
        helper.parent.mkdir(parents=True)
        helper.touch(mode=0o700)

    monkeypatch.setattr(subprocess, "run", build)
    run(capsys, *APPLY, *args)
    assert load_config().record.helper_path == str(package / ".build/release/mika-recorder")


@pytest.fixture
def interactive_helper(monkeypatch, tmp_path):
    pytest.importorskip("tomlkit")
    monkeypatch.setattr(recorder, "platform_problem", lambda: None)
    monkeypatch.setattr(asr_backend, "missing_modules", lambda names: [])
    monkeypatch.setattr(cli, "_doctor_recording", lambda *_: None)
    monkeypatch.setattr(integrations, "cli_path", lambda: None)
    helper = tmp_path / "helper"
    helper.touch(mode=0o700)
    return helper


def test_interactive_speech_replaces_only_after_confirmation(
    monkeypatch, capsys, interactive_helper
):
    run(capsys, *APPLY, "--profile", "record", "--helper", str(interactive_helper))
    original = Snapshot.read(load_config().config_path)
    monkeypatch.setattr(asr_backend, "check_asr_model_dir", lambda path: None)
    args = ["--profile", "speech", "--local", "asr=/fixture"]
    # Enable transcription, skip VAD and disable it, skip both search models.
    replies = ["y", "", "y", "", ""]
    tty(monkeypatch, [*replies, "n"])
    result = run(capsys, *args, code=2)
    assert result["error"] == "Configuration declined"
    assert Snapshot.read(original.path) == original
    tty(monkeypatch, [*replies, "y", "y", ""])
    result = run(capsys, *args)
    assert set(result["replace_required"]) == {"record.transcribe", "vad.enabled"}
    assert load_config().record.transcribe and not load_config().vad.enabled
    assert Path(result["backup"]).read_bytes() == original.content


def test_declined_transcription_blocks_before_fetch(monkeypatch, capsys, interactive_helper):
    run(capsys, *APPLY, "--profile", "record", "--helper", str(interactive_helper))
    tty(monkeypatch, ["n", "", ""])
    assert cli.main(["init", "--profile", "speech", "--fetch", "asr,vad"]) == 1
    err = capsys.readouterr().err
    assert "record.transcribe is false" in err
    assert "Reviewed source and license" not in err
    assert not load_config().record.transcribe


def test_interactive_repair_missing_helper(monkeypatch, capsys, interactive_helper):
    run(capsys, *APPLY, "--profile", "record", "--helper", str(interactive_helper))
    new = interactive_helper.rename(interactive_helper.with_name("new"))
    tty(monkeypatch, ["n", str(new), "", "", "y", "y", ""])
    assert cli.main(["init", "--profile", "record"]) == 0
    err = capsys.readouterr().err
    assert "record.helper_path: not an executable file" in err
    assert f"record.helper_path: '{interactive_helper}' → '{new}'" in err
    assert load_config().record.helper_path == str(new)


@pytest.mark.parametrize("name", ["MIKA_ASR_MODEL_PATH", "MIKA_ASR_MODEL"])
def test_env_model_is_not_an_existing_file_value(monkeypatch, capsys, name):
    monkeypatch.setenv(name, "/env/model")
    result = run(capsys, *STORAGE, "--local", "asr=/new", code=1)
    assert result["replace_required"] == []
    assert "Environment override prevents changing asr.model_path" in result["blockers"]
    assert not load_config().config_path.exists()


def test_legacy_file_model_still_requires_replacement(capsys):
    path = load_config().config_path
    path.parent.mkdir()
    path.write_text('[asr]\nmodel = "./old"\n')
    result = run(capsys, *STORAGE, "--local", "asr=/new", code=2)
    assert result["replace_required"] == ["asr.model_path"]


@pytest.mark.parametrize("flag", ["--helper", "--build-recorder", "--config-sha256"])
def test_print_mcp_rejects_empty_options(capsys, flag):
    result = run(capsys, "--print-mcp", "codex", flag, "", code=2)
    assert "standalone" in result["error"]
