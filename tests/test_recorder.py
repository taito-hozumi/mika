import errno
import fcntl
import json
import os
import signal
import sqlite3
import stat
import subprocess
import sys
import threading
import time
from contextlib import nullcontext
from pathlib import Path

import pytest

from mika import audio, cli, db, ingest, recorder, worker
from mika.config import load_config
from mika.search import TranscriptSearch
from mika.transcription import Segment, TranscriptionWorker

ROOT = Path(__file__).resolve().parents[1]
FAKE_SOURCE = Path(__file__).with_name("fake_recorder.py")
TEXT = "青いノートは準備できました"
# The original lookup; the autouse fixture in conftest.py disables it during tests.
CHECKOUT_HELPER = recorder._checkout_helper


class FakeAsr:
    calls = 0

    def transcribe(self, pcm, sample_rate):
        FakeAsr.calls += 1
        return [Segment(0, len(pcm) / (2 * sample_rate), TEXT)]


@pytest.fixture
def helper(tmp_path, monkeypatch):
    path = tmp_path / "bin" / "mika-recorder"
    path.parent.mkdir()
    path.write_text(f"#!{sys.executable}\n" + FAKE_SOURCE.read_text(encoding="utf-8"))
    path.chmod(0o755)
    monkeypatch.setenv("FAKE_RECORDER_LOG", str(tmp_path / "argv.json"))
    monkeypatch.setenv("FAKE_RECORDER_READY", str(tmp_path / "ready"))
    monkeypatch.setattr(recorder, "platform_problem", lambda: None)
    return path


@pytest.fixture
def fake_asr(tmp_path, monkeypatch):
    model = tmp_path / "asr-model"
    model.mkdir()
    monkeypatch.setenv("MIKA_ASR_MODEL_PATH", str(model))
    monkeypatch.setenv("MIKA_VAD_ENABLED", "false")
    FakeAsr.calls = 0

    def build(config, **_):
        return TranscriptionWorker(config, load_asr=lambda _: FakeAsr())

    monkeypatch.setattr(worker, "build_worker", build)


def rows(sql, *params):
    with db.open_db(load_config().db_path, read_only=True) as conn:
        return [tuple(row) for row in conn.execute(sql, params)]


def recordings():
    return rows("SELECT track, path, duration_seconds FROM recordings ORDER BY track, path")


def signal_when_ready(tmp_path, *signals, between=None):
    def send():
        ready = tmp_path / "ready"
        deadline = time.monotonic() + 20
        while not ready.exists() and time.monotonic() < deadline:
            time.sleep(0.02)
        for index, signum in enumerate(signals):
            if index and between is not None:
                between()
            os.kill(os.getpid(), signum)

    thread = threading.Thread(target=send, daemon=True)
    thread.start()
    return thread


def test_rotation_registers_each_file_and_closes_the_session(helper, tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_RECORDER_SEGMENTS", "2")
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.2"]
    assert cli.main([*args, "--no-transcribe"]) == 0
    config = load_config()
    ((session_id, ended_at),) = rows("SELECT id, ended_at FROM sessions")
    assert ended_at is not None
    out_dir = config.audio_dir / str(session_id)
    assert stat.S_IMODE(out_dir.stat().st_mode) == 0o700
    assert json.loads((tmp_path / "argv.json").read_text()) == [
        "record",
        "--source",
        "mic",
        "--out-dir",
        str(out_dir),
        "--rotate-seconds",
        "1",
        "--duration",
        "0.2",
    ]
    saved = recordings()
    assert [(track, duration) for track, _, duration in saved] == [
        ("mic", 1.0),
        ("mic", 1.0),
        ("mic", 0.5),
    ]
    assert all(path.startswith(f"{session_id}/mic-") for _, path, _ in saved)
    assert not [name for name in os.listdir(out_dir) if name.endswith(".partial")]
    assert rows("SELECT COUNT(*) FROM chunks WHERE state='pending'") == [(3,)]
    output = capsys.readouterr().out
    assert f"Session {session_id} closed with 3 audio files." in output


def test_system_flag_records_both_tracks_with_config_defaults(helper, tmp_path, monkeypatch):
    config = load_config()
    config.config_path.parent.mkdir(parents=True)
    config.config_path.write_text("[record]\nrotate_seconds = 2\ntranscribe = false\n")
    assert cli.main(["record", "--helper", str(helper), "--system", "--duration", "0.1"]) == 0
    argv = json.loads((tmp_path / "argv.json").read_text())
    assert argv[argv.index("--source") + 1] == "both"
    assert argv[argv.index("--rotate-seconds") + 1] == "2"
    assert [(track, duration) for track, _, duration in recordings()] == [
        ("mic", 2.0),
        ("mic", 0.5),
        ("system", 2.0),
        ("system", 0.5),
    ]


def test_system_flag_conflicts_with_another_source(helper, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["record", "--helper", str(helper), "--system", "--source", "mic"])
    assert exc.value.code == 2
    assert "--system records both sources" in capsys.readouterr().err


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_signal_stops_the_helper_and_registers_the_last_file(helper, tmp_path, signum, capsys):
    sender = signal_when_ready(tmp_path, signum)
    assert cli.main(["record", "--helper", str(helper), "--rotate-seconds", "1"]) == 0
    sender.join(5)
    assert [(track, duration) for track, _, duration in recordings()] == [
        ("mic", 1.0),
        ("mic", 0.5),
    ]
    assert rows("SELECT ended_at IS NOT NULL FROM sessions") == [(1,)]
    assert "Stopping the recording" in capsys.readouterr().err
    assert signal.getsignal(signal.SIGINT) is signal.default_int_handler


def test_helper_crash_keeps_finished_files_and_closes_the_session(helper, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_RECORDER_MODE", "crash")
    assert cli.main(["record", "--helper", str(helper), "--rotate-seconds", "1"]) == 1
    assert [(track, duration) for track, _, duration in recordings()] == [
        ("mic", 1.0),
        ("mic", 0.25),
    ]
    assert rows("SELECT ended_at IS NOT NULL FROM sessions") == [(1,)]
    err = capsys.readouterr().err
    assert "recorder error: capture device disappeared" in err
    assert "which the recorder did not announce" in err
    assert "exited with status 3" in err


@pytest.mark.parametrize(
    ("mode", "code", "message"),
    [
        ("warning", 0, "recorder warning (mic): all silent"),
        ("no_stopped", 1, "ended without reporting that it stopped"),
    ],
)
def test_helper_warnings_and_missing_stop(helper, monkeypatch, capsys, mode, code, message):
    monkeypatch.setenv("FAKE_RECORDER_MODE", mode)
    args = ["record", "--helper", str(helper), "--duration", "0.1", "--no-transcribe"]
    assert cli.main(args) == code
    assert message in capsys.readouterr().err
    assert rows("SELECT ended_at IS NOT NULL FROM sessions") == [(1,)]


def test_record_transcribes_while_recording_and_drains_before_exit(helper, fake_asr, capsys):
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.2"]
    assert cli.main(args) == 0
    assert rows("SELECT state, COUNT(*) FROM chunks GROUP BY state") == [("done", 2)]
    assert FakeAsr.calls == 2
    capsys.readouterr()
    assert cli.main(["tail"]) == 0
    assert TEXT in capsys.readouterr().out
    with TranscriptSearch(load_config().db_path, "unused") as search:
        page = search.search_recordings("青いノート")
    assert [segment.text for segment in page.segments] == [TEXT, TEXT]


def test_second_signal_stops_waiting_for_transcription(helper, tmp_path, monkeypatch, capsys):
    model = tmp_path / "asr-model"
    model.mkdir()
    monkeypatch.setenv("MIKA_ASR_MODEL_PATH", str(model))
    monkeypatch.setenv("MIKA_VAD_ENABLED", "false")
    monkeypatch.setenv("FAKE_RECORDER_SEGMENTS", "3")
    entered, release = threading.Event(), threading.Event()

    class BlockingAsr:
        def transcribe(self, pcm, sample_rate):
            entered.set()
            assert release.wait(20)
            return [Segment(0, len(pcm) / (2 * sample_rate), TEXT)]

    monkeypatch.setattr(
        worker,
        "build_worker",
        lambda config, **_: TranscriptionWorker(config, load_asr=lambda _: BlockingAsr()),
    )

    def after_first_signal():
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if rows("SELECT ended_at IS NOT NULL FROM sessions") == [(1,)] and entered.is_set():
                break
            time.sleep(0.02)
        threading.Timer(0.3, release.set).start()

    sender = signal_when_ready(tmp_path, signal.SIGINT, signal.SIGINT, between=after_first_signal)
    assert cli.main(["record", "--helper", str(helper), "--rotate-seconds", "1"]) == 0
    sender.join(5)
    states = dict(rows("SELECT state, COUNT(*) FROM chunks GROUP BY state"))
    assert states == {"done": 1, "pending": 3}
    out = capsys.readouterr().out
    assert "3 chunks are still waiting; run 'mika worker' to transcribe the rest." in out


def test_record_leaves_transcription_to_a_running_worker(helper, fake_asr, capsys):
    config = load_config()
    with db.open_db(config.db_path):
        pass
    with db.service_lock(config.db_path) as acquired:
        assert acquired
        args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
        assert cli.main(args) == 0
    assert "Another Mika worker is running; it will transcribe this recording." in (
        capsys.readouterr().out
    )
    assert FakeAsr.calls == 0
    assert rows("SELECT state, COUNT(*) FROM chunks GROUP BY state") == [("pending", 2)]


def test_record_without_asr_setup_still_saves_audio(helper, capsys):
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
    assert cli.main(args) == 0
    err = capsys.readouterr().err
    assert "transcription is not set up" in err
    assert "uv sync --locked --extra setup --extra mcp --extra asr" in err
    assert "model_path" in err
    assert "Recording continues" in err
    assert rows("SELECT state, COUNT(*) FROM chunks GROUP BY state") == [("pending", 2)]


def test_find_helper_order(tmp_path, monkeypatch):
    def executable(name):
        path = tmp_path / name / "mika-recorder"
        path.parent.mkdir()
        path.write_text("#!/bin/sh\n")
        path.chmod(0o755)
        return path

    explicit, env, configured, on_path, checkout = map(
        executable, ("explicit", "env", "configured", "path", "checkout")
    )
    monkeypatch.setattr(recorder, "_path_helper", lambda: on_path)
    monkeypatch.setattr(recorder, "_checkout_helper", lambda: checkout)
    # The checkout's build matches this Python code, so an older helper on PATH cannot hide it.
    assert recorder.find_helper(load_config()) == checkout
    checkout.unlink()
    assert recorder.find_helper(load_config()) == on_path
    monkeypatch.setattr(recorder, "_path_helper", lambda: None)
    assert recorder.find_helper(load_config()) is None
    config_path = load_config().config_path
    config_path.parent.mkdir(parents=True)
    config_path.write_text(f'[record]\nhelper_path = "{configured}"\n')
    assert recorder.find_helper(load_config()) == configured
    monkeypatch.setenv("MIKA_RECORDER", str(env))
    assert recorder.find_helper(load_config()) == env
    assert recorder.find_helper(load_config(), str(explicit)) == explicit
    explicit.chmod(0o644)
    with pytest.raises(recorder.RecorderError, match="--helper: not an executable file"):
        recorder.find_helper(load_config(), str(explicit))
    monkeypatch.setenv("MIKA_RECORDER", str(tmp_path / "missing"))
    with pytest.raises(recorder.RecorderError, match="MIKA_RECORDER"):
        recorder.find_helper(load_config())


def test_checkout_helper_only_next_to_the_package(tmp_path, monkeypatch):
    expected = ROOT / "recorder/.build/release/mika-recorder"
    assert CHECKOUT_HELPER() == (expected if (ROOT / "recorder").is_dir() else None)
    installed = tmp_path / "site-packages" / "mika" / "recorder.py"
    monkeypatch.setattr(recorder, "__file__", str(installed))
    assert CHECKOUT_HELPER() is None


def test_record_without_helper_explains_how_to_build(monkeypatch, capsys):
    monkeypatch.setattr(recorder, "platform_problem", lambda: None)
    assert cli.main(["record"]) == 1
    assert "swift build -c release --package-path recorder" in capsys.readouterr().err
    assert not load_config().db_path.exists()


@pytest.mark.parametrize(
    ("system", "machine", "version", "message"),
    [
        ("Linux", "x86_64", "", "needs an Apple Silicon Mac"),
        ("Darwin", "arm64", "14.1.2", "needs macOS 14.2 or later (this is macOS 14.1.2)"),
    ],
)
def test_record_requires_supported_mac(monkeypatch, capsys, system, machine, version, message):
    monkeypatch.setattr(recorder.platform, "system", lambda: system)
    monkeypatch.setattr(recorder.platform, "machine", lambda: machine)
    monkeypatch.setattr(recorder.platform, "mac_ver", lambda: (version, ("", "", ""), ""))
    assert cli.main(["record"]) == 1
    assert message in capsys.readouterr().err


def _wait_for(path, timeout=20):
    deadline = time.monotonic() + timeout
    while not path.exists():
        assert time.monotonic() < deadline, f"{path} did not appear"
        time.sleep(0.02)


def _subprocess_env(tmp_path, **extra):
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("MIKA_", "FAKE_RECORDER_"))
    }
    env.update(
        HOME=str(tmp_path / "home"),
        MIKA_HOME=str(tmp_path / "mika"),
        MIKA_CONFIG=str(tmp_path / "config/custom.toml"),
        MIKA_DATA_DIR=str(tmp_path / "data"),
        FAKE_RECORDER_READY=str(tmp_path / "ready"),
        PYTHONPATH=os.pathsep.join(filter(None, [extra.pop("PYTHONPATH", ""), str(ROOT)])),
        **extra,
    )
    return env


def test_an_ignored_sighup_keeps_recording(helper, tmp_path):
    """Under nohup, closing the terminal does not stop mika record; SIGTERM still does."""
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        process = subprocess.Popen(
            [sys.executable, "-m", "mika", "record", "--helper", str(helper), "--no-transcribe"],
            env=_subprocess_env(tmp_path),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    finally:
        signal.signal(signal.SIGHUP, previous)
    try:
        _wait_for(tmp_path / "ready")
        process.send_signal(signal.SIGHUP)
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(1)
        process.send_signal(signal.SIGTERM)
        out, err = process.communicate(timeout=20)
    finally:
        if process.poll() is None:
            process.kill()
    assert process.returncode == 0, err
    assert "closed with 2 audio files" in out


@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM, signal.SIGHUP])
def test_cli_process_stops_cleanly_on_signal(helper, tmp_path, signum):
    # Launch with SIGHUP at its default even when the tests run under nohup: a SIGHUP that
    # is ignored at start stays ignored (see test_an_ignored_sighup_keeps_recording).
    previous = signal.signal(signal.SIGHUP, signal.SIG_DFL)
    try:
        process = subprocess.Popen(
            [sys.executable, "-m", "mika", "record", "--helper", str(helper), "--no-transcribe"],
            env=_subprocess_env(tmp_path),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
    finally:
        signal.signal(signal.SIGHUP, previous)
    try:
        _wait_for(tmp_path / "ready")
        process.send_signal(signum)
        out, err = process.communicate(timeout=20)
    finally:
        if process.poll() is None:
            process.kill()
    assert process.returncode == 0, err
    assert "closed with 2 audio files" in out
    assert [(track, duration) for track, _, duration in recordings()] == [
        ("mic", 60.0),
        ("mic", 0.5),
    ]


FAKE_MLX = """
import os
import types

LOADED = []


class Session:
    def __init__(self, model):
        assert os.path.isabs(model) and os.path.isfile(os.path.join(model, "config.json"))
        assert os.environ["HF_HUB_OFFLINE"] == "1"

    def transcribe(self, audio, *, language=None, return_chunks=False, return_timestamps=False):
        assert str(audio.dtype) == "float32" and return_chunks and not return_timestamps
        seconds = len(audio) / 16000
        chunk = {"text": "合成の文字起こし", "start": 0.0, "end": seconds}
        return types.SimpleNamespace(text=chunk["text"], chunks=[chunk])
"""


def test_cli_process_transcribes_with_the_asr_adapter(helper, tmp_path):
    pytest.importorskip("numpy")
    modules = tmp_path / "modules"
    (modules / "mlx_qwen3_asr").mkdir(parents=True)
    (modules / "mlx_qwen3_asr" / "__init__.py").write_text(FAKE_MLX)
    model = tmp_path / "Qwen3-ASR"
    model.mkdir()
    for name in ("config.json", "vocab.json", "merges.txt", "tokenizer_config.json"):
        (model / name).write_text("{}")
    (model / "model.safetensors").write_bytes(b"")
    env = _subprocess_env(
        tmp_path,
        PYTHONPATH=str(modules),
        MIKA_ASR_MODEL_PATH=str(model),
        MIKA_VAD_ENABLED="false",
    )
    env.pop("HF_HUB_OFFLINE", None)
    command = [sys.executable, "-m", "mika", "record", "--helper", str(helper)]
    result = subprocess.run(
        [*command, "--rotate-seconds", "1", "--duration", "0.1"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    tail = subprocess.run(
        [sys.executable, "-m", "mika", "tail"], env=env, capture_output=True, text=True, timeout=30
    )
    assert tail.stdout.count("合成の文字起こし") == 2


@pytest.mark.skipif(
    not (ROOT / "recorder/.build/release/mika-recorder").is_file(),
    reason="the Swift recorder is not built",
)
def test_real_helper_synthetic_recording(monkeypatch, capsys):
    real = ROOT / "recorder/.build/release/mika-recorder"
    if recorder.platform_problem() is not None:
        pytest.skip("recording is unsupported on this machine")
    args = ["record", "--helper", str(real), "--synthetic", "sine", "--rotate-seconds", "1"]
    assert cli.main([*args, "--duration", "2", "--no-transcribe"]) == 0, capsys.readouterr()
    saved = recordings()
    assert saved and {track for track, _, _ in saved} == {"mic"}
    assert sum(duration for _, _, duration in saved) == pytest.approx(2, abs=0.5)
    assert rows("SELECT ended_at IS NOT NULL FROM sessions") == [(1,)]


def busy_error():
    exc = sqlite3.OperationalError("database is locked")
    exc.sqlite_errorcode = sqlite3.SQLITE_BUSY
    return exc


def lock_file(session_id):
    return load_config().audio_dir / str(session_id) / ".mika-recording.lock"


def assert_released(session_id):
    """The session's lock file stays as its marker, but nobody holds it any more."""
    fd = os.open(lock_file(session_id), os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        marker = audio.parse_marker(audio.read_marker(fd))
    finally:
        os.close(fd)
    assert marker is not None and marker["session_id"] == session_id


def test_busy_database_is_retried_before_the_session_closes(helper, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_RECORDER_SEGMENTS", "2")
    real_add = ingest.add
    calls = []

    def flaky_add(*args, **kwargs):
        calls.append(args)
        if len(calls) in (1, 2):
            raise busy_error()
        return real_add(*args, **kwargs)

    monkeypatch.setattr(ingest, "add", flaky_add)
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
    assert cli.main([*args, "--no-transcribe"]) == 0
    assert [(track, duration) for track, _, duration in recordings()] == [
        ("mic", 1.0),
        ("mic", 1.0),
        ("mic", 0.5),
    ]
    assert rows("SELECT ended_at IS NOT NULL FROM sessions") == [(1,)]
    assert_released(1)
    captured = capsys.readouterr()
    assert "retrying before the session closes" in captured.err
    assert "Session 1 closed with 3 audio files." in captured.out


def test_files_left_unregistered_keep_the_session_open_for_recovery(helper, monkeypatch, capsys):
    monkeypatch.setattr(recorder, "DB_RETRY_SECONDS", 0.3)
    real_add = ingest.add
    locked = threading.Event()
    locked.set()

    def add(*args, **kwargs):
        if locked.is_set() and args[3] > 0 and args[4].endswith("000002.wav"):
            raise busy_error()
        return real_add(*args, **kwargs)

    monkeypatch.setattr(ingest, "add", add)
    monkeypatch.setenv("FAKE_RECORDER_SEGMENTS", "1")
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
    assert cli.main([*args, "--no-transcribe"]) == 1
    assert rows("SELECT ended_at FROM sessions") == [(None,)]
    assert lock_file(1).exists()
    assert [duration for _, _, duration in recordings()] == [1.0]
    err = capsys.readouterr().err
    assert "the session stays open" in err
    assert (load_config().data_dir / "run" / "1.state").is_file()
    assert cli.main(["status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["recording"]["state"] == "idle" and status["local_recording_allowed"]
    assert status["recoverable_sessions"] == 1 and status["active_sessions"] == 0
    # The next run registers the file once the database is free and closes the session at the
    # end of its last file.
    locked.clear()
    assert cli.main(["setup"]) == 0
    assert [duration for _, _, duration in recordings()] == [1.0, 0.5]
    ((ended_at, last_end),) = rows(
        """SELECT s.ended_at, MAX(r.started_at + r.duration_seconds)
        FROM sessions s JOIN recordings r ON r.session_id = s.id"""
    )
    assert ended_at == pytest.approx(last_end)
    assert_released(1)
    assert "recovered session 1" in capsys.readouterr().err


@pytest.mark.parametrize("external", [False, True])
@pytest.mark.parametrize("torn_state", [False, True])
def test_status_allows_managed_recovery_without_mutating_store(
    managed, tmp_path, capsys, external, torn_state
):
    config = _new_store()
    if external:
        ingest.start(config, 10)
    sid, lock, _, _ = recorder._create_session(config)
    if torn_state:
        run = config.data_dir / "run"
        run.mkdir(mode=0o700)
        (run / f"{sid}.state").touch(mode=0o600)
    try:
        assert cli.main(["status", "--json"]) == 0
        held = json.loads(capsys.readouterr().out)
        assert held["recording"]["state"] == "unknown" and not held["local_recording_allowed"]
        assert held["warnings"][0]["code"] == "session_unverified"
    finally:
        os.close(lock)  # Writer died before publishing run/<id>.state.
    assert cli.main(["status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["recording"]["state"] == ("external" if external else "idle")
    assert status["active_sessions"] == status["external_active_sessions"] == int(external)
    assert status["recoverable_sessions"] == 1 and status["local_recording_allowed"]
    assert rows("SELECT ended_at FROM sessions WHERE id=?", sid) == [(None,)]
    assert_released(sid)
    # If recovery fails, the insertion check must still refuse a second local session.
    with pytest.raises(recorder.RecorderError, match="already open") as error:
        recorder._create_session(config, managed=True)
    assert "unverified" not in str(error.value)
    with subprocess.Popen(
        [*managed, "--duration", "0.1"],
        env=_subprocess_env(tmp_path),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        assert child.wait(timeout=8) == 0, child.stderr.read()
        assert b'"ready"' in child.stdout.read()
    assert rows("SELECT ended_at IS NOT NULL FROM sessions WHERE id=?", sid) == [(1,)]
    assert rows("SELECT count(*) FROM sessions WHERE ended_at IS NULL") == [(int(external),)]


@pytest.mark.parametrize("damage", ["foreign", "symlink", "hardlink", "broken"])
def test_status_never_allows_unverified_recovery(tmp_path, capsys, damage):
    config = _new_store()
    sid, lock, start, _ = recorder._create_session(config)
    os.close(lock)
    path = lock_file(sid)
    if damage == "foreign":
        path.write_bytes(audio.session_marker(sid, start, "other"))
    elif damage == "symlink":
        path.symlink_to(path.rename(tmp_path / "saved"))
    elif damage == "hardlink":
        os.link(path, tmp_path / "saved")
    else:
        path.write_bytes(b"bad")
    assert cli.main(["status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["recording"]["state"] == "unknown" and not status["local_recording_allowed"]
    assert (
        status["recoverable_sessions"] == 0
        and status["warnings"][0]["code"] == "session_unverified"
    )


def test_recovery_skips_live_and_foreign_sessions(tmp_path):
    config = load_config()
    with db.open_db(config.db_path):
        pass
    config.audio_dir.mkdir()
    foreign = ingest.start(config, 50)  # driven through python -m mika.ingest
    live, fd, _, _ = recorder._create_session(config)
    try:
        assert recorder.recover_sessions(config) == 0
        assert rows("SELECT id FROM sessions WHERE ended_at IS NULL ORDER BY id") == [
            (foreign,),
            (live,),
        ]
    finally:
        os.close(fd)  # the recording process died without closing its session
    assert recorder.recover_sessions(config) == 1
    assert rows("SELECT id FROM sessions WHERE ended_at IS NULL") == [(foreign,)]
    assert_released(live)
    assert not [path for path in config.audio_dir.iterdir() if path.name.startswith(".")]


def test_killed_recording_is_recovered_by_the_next_command(helper, tmp_path):
    pid_file = tmp_path / "helper.pid"
    command = [sys.executable, "-m", "mika", "record", "--helper", str(helper)]
    process = subprocess.Popen(
        [*command, "--rotate-seconds", "1", "--no-transcribe"],
        env=_subprocess_env(tmp_path, FAKE_RECORDER_PID=str(pid_file)),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        _wait_for(tmp_path / "ready")
        process.kill()
        process.wait(10)
    finally:
        if process.poll() is None:
            process.kill()
    helper_pid = int(pid_file.read_text())
    deadline = time.monotonic() + 20
    while True:
        try:
            os.kill(helper_pid, 0)
        except ProcessLookupError:
            break
        assert time.monotonic() < deadline, "the helper did not stop after its parent died"
        time.sleep(0.05)
    # The helper saw stdin close and finalized its last file, but nobody registered it.
    assert rows("SELECT ended_at FROM sessions") == [(None,)]
    assert len(list((load_config().audio_dir / "1").glob("mic-*.wav"))) == 2
    assert cli.main(["setup"]) == 0
    assert [(track, duration) for track, _, duration in recordings()] == [
        ("mic", 1.0),
        ("mic", 0.5),
    ]
    ((ended_at,),) = rows("SELECT ended_at FROM sessions")
    ((last_end,),) = rows("SELECT MAX(started_at + duration_seconds) FROM recordings")
    assert ended_at == pytest.approx(last_end)


def test_exception_while_recording_still_stops_the_helper_and_closes(helper, monkeypatch, tmp_path):
    pid_file = tmp_path / "helper.pid"
    monkeypatch.setenv("FAKE_RECORDER_PID", str(pid_file))
    real_handle = recorder._Session.handle

    def handle(self, line):
        if '"segment"' in line:
            raise RuntimeError("synthetic bug")
        return real_handle(self, line)

    monkeypatch.setattr(recorder._Session, "handle", handle)
    with pytest.raises(RuntimeError, match="synthetic bug"):
        cli.main(["record", "--helper", str(helper), "--rotate-seconds", "1", "--no-transcribe"])
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid_file.read_text()), 0)
    assert [duration for _, _, duration in recordings()] == [1.0, 0.5]
    assert rows("SELECT ended_at IS NOT NULL FROM sessions") == [(1,)]
    assert_released(1)


def test_existing_session_directory_is_never_reused(helper, write_wav, capsys):
    config = load_config()
    with db.open_db(config.db_path):
        pass
    old = write_wav(config.audio_dir / "1" / "mic-1000-000001.wav", 16_000)
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
    assert cli.main([*args, "--no-transcribe"]) == 0
    assert rows("SELECT id, ended_at = started_at FROM sessions ORDER BY id") == [(1, 1), (2, 0)]
    assert all(path.startswith("2/") for _, path, _ in recordings())
    assert sorted(path.name for path in old.parent.iterdir()) == [old.name]
    assert "already exists" in capsys.readouterr().err


def test_linked_audio_directory_is_refused_before_recording(helper, tmp_path, capsys):
    config = load_config()
    config.data_dir.mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    config.audio_dir.symlink_to(tmp_path / "elsewhere")
    args = ["record", "--helper", str(helper), "--duration", "0.1", "--no-transcribe"]
    assert cli.main(args) == 1
    assert "is a symbolic link" in capsys.readouterr().err
    assert not config.db_path.exists() or rows("SELECT COUNT(*) FROM sessions") == [(0,)]
    assert not (tmp_path / "argv.json").exists()
    cli.main(["doctor"])
    assert "NG   Audio directory:" in capsys.readouterr().out


@pytest.mark.parametrize("stage", ["popen", "worker", "mkdir"])
def test_errors_before_recording_never_leave_an_open_session(
    helper, fake_asr, monkeypatch, capsys, stage
):
    if stage == "popen":

        def popen(*args, **kwargs):
            raise OSError("synthetic exec failure")

        monkeypatch.setattr(recorder.subprocess, "Popen", popen)
    elif stage == "worker":

        def build(config, **_):
            raise RuntimeError("synthetic worker failure")

        monkeypatch.setattr(worker, "build_worker", build)
    else:
        real_mkdir = os.mkdir

        def mkdir(path, *args, **kwargs):
            if "dir_fd" in kwargs:
                raise PermissionError("synthetic mkdir failure")
            return real_mkdir(path, *args, **kwargs)

        monkeypatch.setattr(recorder.os, "mkdir", mkdir)
    args = ["record", "--helper", str(helper), "--duration", "0.1"]
    if stage == "worker":
        with pytest.raises(RuntimeError, match="synthetic worker failure"):
            cli.main(args)
    else:
        assert cli.main(args) == 1
    assert rows("SELECT COUNT(*) FROM sessions WHERE ended_at IS NULL") == [(0,)]
    assert not [path for path in load_config().audio_dir.rglob(".*lock")]


def test_stop_right_after_start_lets_the_helper_finalize(helper, monkeypatch, capsys):
    """A stop request before the helper is ready closes stdin and waits for ready to SIGTERM."""
    monkeypatch.setenv("FAKE_RECORDER_SEGMENTS", "0")
    monkeypatch.setenv("FAKE_RECORDER_STARTUP_DELAY", "0.5")
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        os.kill(os.getpid(), signal.SIGINT)
        return process

    monkeypatch.setattr(recorder.subprocess, "Popen", popen)
    assert cli.main(["record", "--helper", str(helper), "--no-transcribe"]) == 0
    captured = capsys.readouterr()
    assert "exited with status" not in captured.err
    assert "Session 1 closed with 1 audio file." in captured.out
    assert [duration for _, _, duration in recordings()] == [0.5]


def test_recording_takes_over_when_the_other_worker_stops(helper, fake_asr, tmp_path, capsys):
    config = load_config()
    with db.open_db(config.db_path):
        pass
    held, release = threading.Event(), threading.Event()

    def hold():
        with db.service_lock(config.db_path) as acquired:
            assert acquired
            held.set()
            release.wait(20)

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(5)

    def release_later():
        _wait_for(tmp_path / "ready")
        time.sleep(0.3)
        release.set()

    threading.Thread(target=release_later, daemon=True).start()
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "1.5"]
    assert cli.main(args) == 0
    holder.join(5)
    out = capsys.readouterr().out
    assert "Another Mika worker is running; it will transcribe this recording." in out
    assert "transcribing here" in out
    assert rows("SELECT state, COUNT(*) FROM chunks GROUP BY state") == [("done", 2)]


def test_record_leaves_the_rest_to_a_worker_that_is_still_running(helper, fake_asr, capsys):
    config = load_config()
    with db.open_db(config.db_path):
        pass
    with db.service_lock(config.db_path) as acquired:
        assert acquired
        args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
        assert cli.main(args) == 0
    assert "it will transcribe the rest of this recording" in capsys.readouterr().out


def test_failed_transcription_sets_exit_status_3(helper, fake_asr, monkeypatch, capsys):
    def fail(self, pcm, sample_rate):
        raise RuntimeError("synthetic ASR failure")

    monkeypatch.setattr(FakeAsr, "transcribe", fail)
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
    assert cli.main(args) == recorder.EXIT_TRANSCRIPTION_PROBLEM == 3
    captured = capsys.readouterr()
    assert "2 chunks failed to transcribe; run 'mika worker --retry-failed'" in captured.err
    assert "Transcription finished." not in captured.out
    assert "Session 1 closed with 2 audio files." in captured.out
    assert rows("SELECT state, COUNT(*) FROM chunks GROUP BY state") == [("failed", 2)]


def test_crashed_transcription_thread_is_not_reported_as_finished(
    helper, fake_asr, monkeypatch, capsys
):
    def crash(*args, **kwargs):
        raise sqlite3.OperationalError("no such table: chunks")

    monkeypatch.setattr(recorder, "process_queue", crash)
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
    assert cli.main(args) == 3
    captured = capsys.readouterr()
    assert "transcription stopped: no such table: chunks" in captured.err
    assert "Transcription finished." not in captured.out


def test_third_signal_waits_for_the_chunk_in_progress(helper, tmp_path, monkeypatch, capsys):
    model = tmp_path / "asr-model"
    model.mkdir()
    monkeypatch.setenv("MIKA_ASR_MODEL_PATH", str(model))
    monkeypatch.setenv("MIKA_VAD_ENABLED", "false")
    monkeypatch.setenv("FAKE_RECORDER_SEGMENTS", "2")
    entered, release = threading.Event(), threading.Event()
    lock_free_at_third = []

    class BlockingAsr:
        def transcribe(self, pcm, sample_rate):
            entered.set()
            assert release.wait(20)
            return [Segment(0, len(pcm) / (2 * sample_rate), TEXT)]

    monkeypatch.setattr(
        worker,
        "build_worker",
        lambda config, **_: TranscriptionWorker(config, load_asr=lambda _: BlockingAsr()),
    )

    def send():
        _wait_for(tmp_path / "ready")
        os.kill(os.getpid(), signal.SIGINT)
        deadline = time.monotonic() + 20
        while not (
            rows("SELECT ended_at IS NOT NULL FROM sessions") == [(1,)] and entered.is_set()
        ):
            assert time.monotonic() < deadline
            time.sleep(0.02)
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(0.2)
        os.kill(os.getpid(), signal.SIGINT)
        time.sleep(0.3)
        with db.service_lock(load_config().db_path) as acquired:
            lock_free_at_third.append(acquired)
        release.set()

    sender = threading.Thread(target=send, daemon=True)
    sender.start()
    assert cli.main(["record", "--helper", str(helper), "--rotate-seconds", "1"]) == 0
    sender.join(5)
    assert lock_free_at_third == [False]
    assert "Waiting for the chunk in progress to finish" in capsys.readouterr().err
    states = dict(rows("SELECT state, COUNT(*) FROM chunks GROUP BY state"))
    assert states == {"done": 1, "pending": 2}


def test_transcribe_flag_overrides_the_config(helper, fake_asr, capsys):
    config = load_config()
    config.config_path.parent.mkdir(parents=True)
    config.config_path.write_text("[record]\ntranscribe = false\n")
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
    assert cli.main([*args, "--transcribe"]) == 0
    assert FakeAsr.calls == 2
    with pytest.raises(SystemExit) as exc:
        cli.main([*args, "--transcribe", "--no-transcribe"])
    assert exc.value.code == 2


def test_helper_version_and_segment_tracks_are_checked(helper, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_RECORDER_VERSION", "0.0.9")
    args = ["record", "--helper", str(helper), "--duration", "0.1", "--no-transcribe"]
    assert cli.main(args) == 0
    assert "reports version '0.0.9', but this Mika expects 0.3.0" in capsys.readouterr().err
    monkeypatch.delenv("FAKE_RECORDER_VERSION")
    monkeypatch.setenv("FAKE_RECORDER_MODE", "wrong_track")
    assert cli.main(args) == 1
    assert "invalid segment event" in capsys.readouterr().err
    # The files still get registered, with the track their names carry.
    assert {track for track, path, _ in recordings() if path.startswith("2/")} == {"mic"}


@pytest.mark.skipif(
    not (ROOT / "recorder/.build/release/mika-recorder").is_file(),
    reason="the Swift recorder is not built",
)
def test_real_helper_both_tracks_stop_transcribe_and_search(fake_asr, monkeypatch, capsys):
    """The built Swift helper end to end: SIGINT, the last partial files, ingest end, search."""
    real = ROOT / "recorder/.build/release/mika-recorder"
    if recorder.platform_problem() is not None:
        pytest.skip("recording is unsupported on this machine")
    config = load_config()

    def stop_after_first_files():
        deadline = time.monotonic() + 30
        while len(list(config.audio_dir.glob("*/*.wav"))) < 2:
            assert time.monotonic() < deadline, "the helper wrote no files"
            time.sleep(0.05)
        time.sleep(0.4)
        os.kill(os.getpid(), signal.SIGINT)

    threading.Thread(target=stop_after_first_files, daemon=True).start()
    args = ["record", "--helper", str(real), "--synthetic", "sine", "--source", "both"]
    assert cli.main([*args, "--rotate-seconds", "1"]) == 0, capsys.readouterr()
    saved = recordings()
    assert {track for track, _, _ in saved} == {"mic", "system"}
    for track in ("mic", "system"):
        durations = [duration for name, _, duration in saved if name == track]
        assert durations[:-1] == [1.0] * (len(durations) - 1)
        assert 0 < durations[-1] < 1.0, "the last, shorter file was not finalized"
    assert rows("SELECT ended_at IS NOT NULL FROM sessions") == [(1,)]
    assert not list(config.audio_dir.glob("1/.*.partial"))
    assert dict(rows("SELECT state, COUNT(*) FROM chunks GROUP BY state")) == {"done": len(saved)}
    with TranscriptSearch(config.db_path, "unused") as search:
        page = search.search_recordings("青いノート")
    assert page.segments and all(segment.text == TEXT for segment in page.segments)


def _helper_gone(pid, timeout=20):
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        assert time.monotonic() < deadline, "the helper did not stop"
        time.sleep(0.05)


def test_recovery_waits_for_the_helper_of_a_killed_recording(helper, tmp_path):
    """The helper inherits the session lock, so recovery never closes the session under it."""
    pid_file = tmp_path / "helper.pid"
    command = [sys.executable, "-m", "mika", "record", "--helper", str(helper)]
    process = subprocess.Popen(
        [*command, "--rotate-seconds", "1", "--no-transcribe"],
        env=_subprocess_env(tmp_path, FAKE_RECORDER_PID=str(pid_file)),
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    helper_pid = None
    try:
        _wait_for(tmp_path / "ready")
        helper_pid = int(pid_file.read_text())
        os.kill(helper_pid, signal.SIGSTOP)  # it has not finalized its last file yet
        # The parent registers the announced first file on its own; wait for it, so the
        # kill below never races that registration.
        deadline = time.monotonic() + 20
        while [duration for _, _, duration in recordings()] != [1.0]:
            assert time.monotonic() < deadline, "the first file was never registered"
            time.sleep(0.02)
        process.kill()
        process.wait(10)
        assert cli.main(["setup"]) == 0
        # Still locked by the stopped helper: left open, nothing closed under it.
        assert rows("SELECT ended_at FROM sessions") == [(None,)]
        assert [duration for _, _, duration in recordings()] == [1.0]
        assert len(list((load_config().audio_dir / "1").glob("mic-*.wav"))) == 1
        os.kill(helper_pid, signal.SIGCONT)
        _helper_gone(helper_pid)
    finally:
        if process.poll() is None:
            process.kill()
        if helper_pid is not None:
            try:
                os.kill(helper_pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
    assert cli.main(["setup"]) == 0
    assert [(track, duration) for track, _, duration in recordings()] == [
        ("mic", 1.0),
        ("mic", 0.5),
    ]
    ((ended_at,),) = rows("SELECT ended_at FROM sessions")
    ((last_end,),) = rows("SELECT MAX(started_at + duration_seconds) FROM recordings")
    assert ended_at == pytest.approx(last_end)


def test_recovery_ignores_a_directory_the_new_session_does_not_own(
    helper, monkeypatch, write_wav, capsys
):
    """A new session's row is visible before its directory exists; an old audio/<id>/ with an
    unlocked lock file from another database must not be recovered into it."""
    config = load_config()
    with db.open_db(config.db_path):
        pass
    old = write_wav(config.audio_dir / "1" / "mic-1000-000001.wav", 16_000)
    marker = old.parent / ".mika-recording.lock"
    marker.write_bytes(audio.session_marker(1, 1.0, "another-store"))
    real_mkdir = os.mkdir
    recovered = []

    def mkdir(path, *args, **kwargs):
        if "dir_fd" in kwargs and not recovered:
            # Another process runs 'mika setup' right after the INSERT.
            recovered.append(recorder.recover_sessions(load_config()))
        return real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(recorder.os, "mkdir", mkdir)
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
    assert cli.main([*args, "--no-transcribe"]) == 0
    assert recovered == [0]
    assert all(path.startswith("2/") for _, path, _ in recordings())
    assert sorted(path.name for path in old.parent.iterdir()) == [marker.name, old.name]
    assert "already exists" in capsys.readouterr().err


START_AND_DIE = """
import os, sys
from mika import recorder
from mika.config import load_config
stage = sys.argv[1]
real_insert, real_write, real_mkdir = (
    recorder._insert_session, recorder.write_marker, recorder.os.mkdir
)
def insert(*args):
    if stage == "marker":
        os._exit(9)  # the temporary file is still empty
    session_id = real_insert(*args)
    if stage == "row":
        os._exit(9)  # committed, before the directory exists
    return session_id
def write_marker(*args):
    real_write(*args)
    if stage == "commit":
        os._exit(9)  # the marker is written, the row not committed yet
def mkdir(*args, **kwargs):
    real_mkdir(*args, **kwargs)
    if stage == "mkdir" and "dir_fd" in kwargs:
        os._exit(9)  # the directory exists, the lock file has not moved in
recorder._insert_session = insert
recorder.write_marker = write_marker
recorder.os.mkdir = mkdir
recorder._create_session(load_config())
"""


@pytest.mark.parametrize("stage", ["marker", "commit", "row", "mkdir"])
def test_a_start_killed_before_the_directory_is_ready_is_closed_empty(tmp_path, stage, capsys):
    config = load_config()
    with db.open_db(config.db_path):
        pass
    config.audio_dir.mkdir()
    result = subprocess.run(
        [sys.executable, "-c", START_AND_DIE, stage], env=_subprocess_env(tmp_path), check=False
    )
    assert result.returncode == 9
    committed = stage in ("row", "mkdir")
    assert rows("SELECT ended_at FROM sessions") == ([(None,)] if committed else [])
    (temp,) = [path for path in config.audio_dir.iterdir() if path.name.startswith(".recording-")]
    assert (config.audio_dir / "1").is_dir() == (stage == "mkdir")
    assert cli.main(["setup"]) == 0
    assert rows("SELECT ended_at = started_at FROM sessions") == ([(1,)] if committed else [])
    assert not temp.exists()
    # A directory the start may have created cannot be told from one that existed before,
    # so it stays (empty).
    expected = ["1"] if stage == "mkdir" else []
    assert sorted(path.name for path in config.audio_dir.iterdir()) == expected
    assert ("opened but never used" in capsys.readouterr().err) == committed


def test_temporary_lock_is_locked_from_creation(monkeypatch):
    """recover_sessions() running between creating the temporary lock and using it skips it."""
    config = load_config()
    with db.open_db(config.db_path):
        pass
    config.audio_dir.mkdir()
    real_insert = recorder._insert_session
    recovered = []

    def insert(*args):
        recovered.append(recorder.recover_sessions(config))  # the file is still empty
        session_id = real_insert(*args)
        recovered.append(recorder.recover_sessions(config))  # it names the open session
        return session_id

    monkeypatch.setattr(recorder, "_insert_session", insert)
    session_id, fd, _, _ = recorder._create_session(config)
    os.close(fd)
    assert recovered == [0, 0]
    assert lock_file(session_id).exists()
    assert rows("SELECT ended_at FROM sessions") == [(None,)]


def test_failed_move_of_the_lock_leaves_no_directory(monkeypatch, capsys):
    config = load_config()
    with db.open_db(config.db_path):
        pass
    config.audio_dir.mkdir()

    def rename(*args, **kwargs):
        raise PermissionError("synthetic rename failure")

    monkeypatch.setattr(recorder.os, "rename", rename)
    with pytest.raises(PermissionError):
        recorder._create_session(config)
    assert rows("SELECT ended_at = started_at FROM sessions") == [(1,)]
    assert list(config.audio_dir.iterdir()) == []


def test_unreadable_audio_keeps_the_session_open_for_recovery(write_wav, capsys):
    config = load_config()
    with db.open_db(config.db_path):
        pass
    config.audio_dir.mkdir()
    session_id, fd, _, _ = recorder._create_session(config)
    started_ms = int(time.time() * 1000) + 500
    wav = write_wav(config.audio_dir / str(session_id) / f"mic-{started_ms}-000001.wav", 16_000)
    os.close(fd)  # the recording process died
    wav.chmod(0)
    try:
        assert recorder.recover_sessions(config) == 0
        assert rows("SELECT ended_at FROM sessions") == [(None,)]
        assert recordings() == []
        assert "cannot be registered yet" in capsys.readouterr().err
    finally:
        wav.chmod(0o600)
    assert recorder.recover_sessions(config) == 1
    assert [duration for _, _, duration in recordings()] == [1.0]
    assert rows("SELECT ended_at IS NOT NULL FROM sessions") == [(1,)]


def test_unlistable_directory_keeps_the_session_open(write_wav, monkeypatch):
    config = load_config()
    with db.open_db(config.db_path):
        pass
    config.audio_dir.mkdir()
    session_id, fd, started_at, _ = recorder._create_session(config)
    os.close(fd)
    session = recorder._Session(config, session_id, config.audio_dir / str(session_id), started_at)
    real_scandir = os.scandir

    def scandir(path=None):
        if path == session.out_dir:
            raise OSError(24, "Too many open files")
        return real_scandir(path)

    monkeypatch.setattr(recorder.os, "scandir", scandir)
    assert not session.register_remaining()


def test_recorder_that_cannot_start_leaves_no_session(helper, monkeypatch, capsys):
    helper.write_text("#!/nonexistent/interpreter\n")
    args = ["record", "--helper", str(helper), "--duration", "0.1", "--no-transcribe"]
    assert cli.main(args) == 1
    assert "could not start the recorder" in capsys.readouterr().err
    assert rows("SELECT COUNT(*) FROM sessions") == [(0,)]
    assert list(load_config().audio_dir.iterdir()) == []
    # The freed session ID is used again without a directory conflict.
    monkeypatch.setattr(recorder.subprocess, "Popen", subprocess.Popen)
    helper.write_text(f"#!{sys.executable}\n" + FAKE_SOURCE.read_text(encoding="utf-8"))
    assert cli.main([*args[:-1], "--rotate-seconds", "1", "--no-transcribe"]) == 0
    assert rows("SELECT id, ended_at IS NOT NULL FROM sessions") == [(1, 1)]


def test_clock_stepping_back_still_closes_the_session(monkeypatch):
    config = load_config()
    with db.open_db(config.db_path):
        pass
    config.audio_dir.mkdir()
    session_id, fd, started_at, _ = recorder._create_session(config)
    session = recorder._Session(config, session_id, config.audio_dir / str(session_id), started_at)
    monkeypatch.setattr(recorder.time, "time", lambda: started_at - 60)
    recorder._close_session(session, fd)
    assert rows("SELECT ended_at FROM sessions") == [(started_at,)]


def test_a_busy_database_is_tried_once_per_new_file(helper, monkeypatch):
    """While the oldest unregistered file still fails, later ones are queued, not tried."""
    monkeypatch.setenv("FAKE_RECORDER_SEGMENTS", "4")
    monkeypatch.setattr(recorder, "DB_RETRY_SECONDS", 0.3)
    real_add = ingest.add
    calls = []
    busy = threading.Event()
    busy.set()

    def add(*args, **kwargs):
        calls.append(args[4])
        if busy.is_set():
            raise busy_error()
        return real_add(*args, **kwargs)

    real_remaining = recorder._Session.register_remaining
    during_recording = []

    def register_remaining(self):
        during_recording.extend(calls)
        busy.clear()
        return real_remaining(self)

    monkeypatch.setattr(ingest, "add", add)
    monkeypatch.setattr(recorder._Session, "register_remaining", register_remaining)
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
    assert cli.main([*args, "--no-transcribe"]) == 0
    # Five segments, but each event tried only the oldest file.
    assert len(during_recording) == 5
    assert {path.rsplit("-", 1)[1] for path in during_recording} == {"000001.wav"}
    assert len(recordings()) == 5


def test_recording_takes_over_from_a_worker_that_is_closing(helper, fake_asr, tmp_path, capsys):
    """A worker past its last look at the queue still holds the lock: wait, then take over."""
    config = load_config()
    with db.open_db(config.db_path):
        pass
    held, release = threading.Event(), threading.Event()

    def hold():
        with db.service_lock(config.db_path) as acquired:
            assert acquired
            db.set_service_state(config.db_path, db.SERVICE_CLOSING)
            held.set()
            release.wait(20)

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(5)
    real_finish = recorder._Transcriber.finish

    def finish(self):
        real_finish(self)
        threading.Timer(0.5, release.set).start()

    monkeypatch_finish = pytest.MonkeyPatch()
    monkeypatch_finish.setattr(recorder._Transcriber, "finish", finish)
    try:
        args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
        assert cli.main(args) == 0
    finally:
        monkeypatch_finish.undo()
        release.set()
        holder.join(5)
    out = capsys.readouterr().out
    assert "it will transcribe the rest" not in out
    assert rows("SELECT state, COUNT(*) FROM chunks GROUP BY state") == [("done", 2)]


def test_no_transcribing_notice_when_the_rest_is_left_to_another_worker(helper, fake_asr, capsys):
    config = load_config()
    with db.open_db(config.db_path):
        pass
    with db.service_lock(config.db_path) as acquired:
        assert acquired
        args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
        assert cli.main(args) == 0
    out = capsys.readouterr().out
    assert "it will transcribe the rest of this recording" in out
    assert "Transcribing the remaining audio" not in out


def test_no_transcribing_notice_after_the_model_failed_to_load(
    helper, fake_asr, monkeypatch, capsys
):
    """The model fails during the recording, and the recording stops only after the
    transcription thread has ended: no announcement of the remaining audio."""

    def build(config, **_):
        def load(_path):
            raise RuntimeError("synthetic model load failure")

        return TranscriptionWorker(config, load_asr=load)

    monkeypatch.setattr(worker, "build_worker", build)
    monkeypatch.setattr(recorder, "TRANSCRIBE_POLL_SECONDS", 0.01)
    real_run = recorder._Transcriber._run

    def run(self):
        real_run(self)

        def stop_once_ended():
            self.thread.join()
            os.kill(os.getpid(), signal.SIGINT)

        threading.Thread(target=stop_once_ended, daemon=True).start()

    monkeypatch.setattr(recorder._Transcriber, "_run", run)
    monkeypatch.setenv("FAKE_RECORDER_SEGMENTS", "2")
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1"]
    assert cli.main(args) == recorder.EXIT_TRANSCRIPTION_PROBLEM
    captured = capsys.readouterr()
    assert "synthetic model load failure" in captured.err
    assert "Transcribing the remaining audio" not in captured.out
    assert "chunks are still waiting" in captured.out


def _new_store():
    config = load_config()
    with db.open_db(config.db_path):
        pass
    config.audio_dir.mkdir(exist_ok=True)
    return config


def _store_id(config):
    with db.open_db(config.db_path) as conn:
        return db.store_id(conn)


def test_a_start_moved_into_its_directory_is_left_to_session_recovery(monkeypatch, write_wav):
    """setup opens the temporary lock file, the start moves it into audio/<id>/ and dies, the
    helper finalizes a file: setup must not close that session empty."""
    config = _new_store()
    real_rename = os.rename
    opened = []

    def rename(src, dst, **kwargs):
        # 'mika setup' opens the temporary file right before the move.
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        opened.append((src, os.open(src, flags, dir_fd=kwargs["src_dir_fd"])))
        return real_rename(src, dst, **kwargs)

    monkeypatch.setattr(recorder.os, "rename", rename)
    session_id, lock, _, _ = recorder._create_session(config)
    monkeypatch.setattr(recorder.os, "rename", real_rename)
    started_ms = int(time.time() * 1000) + 500
    write_wav(config.audio_dir / str(session_id) / f"mic-{started_ms}-000001.wav", 3_953)
    os.close(lock)  # mika record was killed; the helper finalized its file and exited
    ((name, fd),) = opened
    try:
        with recorder.open_directory(config.audio_dir, ()) as directory:
            recorder._recover_unfinished_start(config, directory, _store_id(config), name, fd)
    finally:
        os.close(fd)
    assert rows("SELECT ended_at FROM sessions") == [(None,)]
    assert recorder.recover_sessions(config) == 1
    assert [duration for _, _, duration in recordings()] == [3_953 / 16_000]
    assert rows("SELECT ended_at IS NOT NULL FROM sessions") == [(1,)]


def test_an_interrupted_start_closes_only_its_own_session(tmp_path, monkeypatch, write_wav):
    """Two starts with the same start time: recovering the interrupted second one must not
    close the first, which still records and has a file to register."""
    config = _new_store()
    started_at = time.time()
    monkeypatch.setattr(recorder.time, "time", lambda: started_at)
    first, lock, _, _ = recorder._create_session(config)
    session = recorder._Session(config, first, config.audio_dir / str(first), started_at)
    write_wav(session.out_dir / f"mic-{int(started_at * 1000)}-000001.wav", 16_000)
    # Reproduce two legacy starts directly. New recorders refuse the second one.
    second = ingest.start(config, started_at)
    temp = config.audio_dir / ".recording-99-12345678.lock"
    temp.write_bytes(audio.session_marker(second, started_at, _store_id(config)))
    assert rows("SELECT id, started_at, ended_at FROM sessions ORDER BY id") == [
        (1, started_at, None),
        (2, started_at, None),
    ]
    assert cli.main(["setup"]) == 0
    assert rows("SELECT id, ended_at IS NOT NULL FROM sessions ORDER BY id") == [(1, 0), (2, 1)]
    recorder._close_session(session, lock)
    assert not session.failed
    assert [duration for _, _, duration in recordings()] == [1.0]
    assert rows("SELECT id, ended_at IS NOT NULL FROM sessions ORDER BY id") == [(1, 1), (2, 1)]


def _die_while_starting(tmp_path, stage):
    result = subprocess.run(
        [sys.executable, "-c", START_AND_DIE, stage], env=_subprocess_env(tmp_path), check=False
    )
    assert result.returncode == 9


def test_an_unreadable_temporary_lock_file_is_kept_for_the_next_run(tmp_path, monkeypatch, capsys):
    config = _new_store()
    _die_while_starting(tmp_path, "row")
    (temp,) = config.audio_dir.glob(".recording-*.lock")
    real_read = recorder.read_marker
    failures = [OSError(errno.EIO, "Input/output error")]

    def read_marker(fd):
        if failures:
            raise failures.pop()
        return real_read(fd)

    monkeypatch.setattr(recorder, "read_marker", read_marker)
    recorder.recover_sessions(config)
    assert temp.exists()
    assert rows("SELECT ended_at FROM sessions") == [(None,)]
    assert "could not check the interrupted session start" in capsys.readouterr().err
    recorder.recover_sessions(config)
    assert not temp.exists()
    assert rows("SELECT ended_at = started_at FROM sessions") == [(1,)]


def test_an_existing_empty_directory_survives_an_interrupted_start(tmp_path):
    config = _new_store()
    existing = config.audio_dir / "1"
    existing.mkdir()
    _die_while_starting(tmp_path, "row")
    assert cli.main(["setup"]) == 0
    assert rows("SELECT ended_at = started_at FROM sessions") == [(1,)]
    assert existing.is_dir()
    assert sorted(path.name for path in config.audio_dir.iterdir()) == ["1"]


def test_an_unreadable_file_does_not_hold_back_the_files_after_it(helper, monkeypatch, capsys):
    monkeypatch.setenv("FAKE_RECORDER_SEGMENTS", "3")
    real_add = ingest.add
    unreadable = threading.Event()
    unreadable.set()

    def add(config, session_id, track, started_at, path, **kwargs):
        if unreadable.is_set() and path.endswith("-000001.wav"):
            raise ingest.RecordingReadError(errno.EIO, "cannot read the WAV file now")
        return real_add(config, session_id, track, started_at, path, **kwargs)

    before_closing = []
    real_remaining = recorder._Session.register_remaining

    def register_remaining(self):
        before_closing.extend(sorted(name[-10:] for name in self.registered))
        return real_remaining(self)

    monkeypatch.setattr(ingest, "add", add)
    monkeypatch.setattr(recorder._Session, "register_remaining", register_remaining)
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
    assert cli.main([*args, "--no-transcribe"]) == 1
    # Registered while recording, though the first file could not be read.
    assert before_closing == ["000002.wav", "000003.wav", "000004.wav"]
    assert rows("SELECT ended_at FROM sessions") == [(None,)]
    unreadable.clear()
    assert cli.main(["setup"]) == 0
    assert [duration for _, _, duration in recordings()] == [1.0, 1.0, 1.0, 0.5]
    assert rows("SELECT ended_at IS NOT NULL FROM sessions") == [(1,)]


def test_no_database_wait_starts_once_the_deadline_has_passed(monkeypatch, write_wav):
    config = _new_store()
    session_id, lock, started_at, _ = recorder._create_session(config)
    session = recorder._Session(config, session_id, config.audio_dir / str(session_id), started_at)
    for sequence in (1, 2, 3):
        write_wav(session.out_dir / f"mic-{int(started_at * 1000)}-00000{sequence}.wav", 1_600)
    monkeypatch.setattr(recorder, "DB_RETRY_SECONDS", 0.5)
    calls = []

    def add(*args, **kwargs):
        calls.append(args[4])
        raise busy_error()

    monkeypatch.setattr(ingest, "add", add)
    try:
        assert not session.register_remaining()
    finally:
        os.close(lock)
    # The database stayed busy for the whole budget: the other files were not tried.
    assert {path.rsplit("-", 1)[1] for path in calls} == {"000001.wav"}
    assert len(session.unregistered) == 3


def test_helper_that_ends_before_it_is_ready_leaves_no_session(
    helper, fake_asr, monkeypatch, write_wav, capsys
):
    config = _new_store()
    earlier = ingest.start(config, 100)
    write_wav(config.audio_dir / str(earlier) / "mic.wav", 16_000)
    ingest.add(config, earlier, "mic", 100, f"{earlier}/mic.wav")
    ingest.end(config, earlier, 101)
    monkeypatch.setenv("FAKE_RECORDER_MODE", "early_exit")
    assert cli.main(["record", "--helper", str(helper), "--duration", "0.1"]) == 1
    assert rows("SELECT id FROM sessions") == [(earlier,)]
    assert sorted(path.name for path in config.audio_dir.iterdir()) == [str(earlier)]
    # Nothing was recorded, so the queue is left to mika worker.
    assert FakeAsr.calls == 0
    assert "the recorder exited with status 1" in capsys.readouterr().err


def test_stop_before_the_recording_starts_leaves_the_queue_alone(
    helper, fake_asr, monkeypatch, write_wav, capsys
):
    config = _new_store()
    earlier = ingest.start(config, 100)
    write_wav(config.audio_dir / str(earlier) / "mic.wav", 16_000)
    ingest.add(config, earlier, "mic", 100, f"{earlier}/mic.wav")
    real_create = recorder._create_session

    def create(config):
        created = real_create(config)
        os.kill(os.getpid(), signal.SIGINT)  # Ctrl+C before the recorder starts
        return created

    monkeypatch.setattr(recorder, "_create_session", create)
    assert cli.main(["record", "--helper", str(helper), "--duration", "5"]) == 0
    assert "Stopped before the recording started." in capsys.readouterr().out
    assert FakeAsr.calls == 0
    assert rows("SELECT state FROM chunks") == [("pending",)]
    assert rows("SELECT id FROM sessions") == [(earlier,)]
    assert not (load_config().audio_dir / str(earlier + 1)).exists()


@pytest.mark.parametrize("value", ["1e20", "576460752303423", "inf", "nan", "0", "-1"])
def test_duration_outside_the_helper_range_is_refused(helper, value, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["record", "--helper", str(helper), "--duration", value])
    assert exc.value.code == 2
    assert not load_config().db_path.exists()


def test_duration_keeps_every_digit_up_to_the_limit():
    assert cli._duration("576460752303422.5") == 576460752303422.5
    command = recorder.helper_command(
        Path("/helper"), Path("/out"), recorder.RecordOptions(duration=123456789.125)
    )
    assert command[-2:] == ["--duration", "123456789.125"]


def test_markers_reach_the_disk_before_the_session_is_used(monkeypatch):
    config = _new_store()
    synced = []
    real_fsync = os.fsync

    def fsync(fd):
        synced.append(os.fstat(fd).st_ino)
        real_fsync(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    session_id, lock, _, _ = recorder._create_session(config)
    try:
        audio_dir, session_dir = config.audio_dir.stat(), (config.audio_dir / "1").stat()
        marker = os.fstat(lock).st_ino
        # The temporary file's name, its marker, then the move: each flushed in turn.
        assert synced == [audio_dir.st_ino, marker, session_dir.st_ino, audio_dir.st_ino]
    finally:
        os.close(lock)


@pytest.mark.parametrize("content", [b"", b"{not json", b" " * 512])
def test_a_damaged_marker_is_never_recovered(write_wav, content):
    config = _new_store()
    session_id, lock, started_at, _ = recorder._create_session(config)
    wav = write_wav(
        config.audio_dir / str(session_id) / f"mic-{int(started_at * 1000)}-000001.wav", 1_600
    )
    lock_file(session_id).write_bytes(content)  # say, lost in a power failure
    os.close(lock)
    assert recorder.recover_sessions(config) == 0
    assert rows("SELECT ended_at FROM sessions") == [(None,)]
    assert recordings() == []
    assert wav.exists()


def test_record_reports_chunks_a_stopping_worker_leaves_behind(
    helper, fake_asr, monkeypatch, capsys
):
    config = _new_store()
    monkeypatch.setattr(recorder, "TAKEOVER_SECONDS", 0.3)
    held, release = threading.Event(), threading.Event()

    def hold():
        with db.service_lock(config.db_path) as acquired:
            assert acquired
            db.set_service_state(config.db_path, db.SERVICE_CLOSING)
            held.set()
            release.wait(20)

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(5)
    try:
        args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
        assert cli.main(args) == recorder.EXIT_TRANSCRIPTION_PROBLEM
    finally:
        release.set()
        holder.join(5)
    captured = capsys.readouterr()
    assert "it will transcribe the rest" not in captured.out
    assert "2 chunks are still waiting in the queue; run 'mika worker'" in captured.err
    assert rows("SELECT state, COUNT(*) FROM chunks GROUP BY state") == [("pending", 2)]


def test_record_takes_over_from_a_worker_asked_to_stop_mid_chunk(
    helper, fake_asr, monkeypatch, write_wav, capsys
):
    """A worker that got its stop signal during a model call says closing at once, so the
    recording waits for it instead of leaving the rest to it."""
    config = _new_store()
    earlier = ingest.start(config, 100)
    write_wav(config.audio_dir / str(earlier) / "mic.wav", 16_000)
    ingest.add(config, earlier, "mic", 100, f"{earlier}/mic.wav")
    entered, release = threading.Event(), threading.Event()

    class BlockingAsr:
        def transcribe(self, pcm, sample_rate):
            entered.set()
            assert release.wait(20)
            return [Segment(0, len(pcm) / (2 * sample_rate), TEXT)]

    other = TranscriptionWorker(config, load_asr=lambda _: BlockingAsr())
    stop = threading.Event()
    hold = worker.ServiceHold(config.db_path)

    def run_other():
        with db.service_lock(config.db_path) as acquired:
            assert acquired
            with hold.holding():
                worker.process_queue(
                    other, config, stop=stop, until_empty=lambda: False, report=lambda _: None
                )

    thread = threading.Thread(target=run_other)
    thread.start()
    try:
        assert entered.wait(20)
        stop.set()  # what the other worker's signal handling does
        hold.close_now()
        assert db.service_state(config.db_path) == db.SERVICE_CLOSING
        real_finish = recorder._Transcriber.finish

        def finish(self):
            real_finish(self)
            release.set()  # the other worker's chunk ends after the recording does

        monkeypatch.setattr(recorder._Transcriber, "finish", finish)
        args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
        assert cli.main(args) == 0
    finally:
        release.set()
        thread.join(20)
    assert "it will transcribe the rest" not in capsys.readouterr().out
    assert rows("SELECT state, COUNT(*) FROM chunks GROUP BY state") == [("done", 3)]


def _earlier_session_with_a_queued_chunk(config, write_wav):
    earlier = ingest.start(config, 100)
    write_wav(config.audio_dir / str(earlier) / "mic.wav", 16_000)
    ingest.add(config, earlier, "mic", 100, f"{earlier}/mic.wav")
    ingest.end(config, earlier, 101)
    return earlier


def _stop_right_after_popen(monkeypatch):
    real_popen = subprocess.Popen

    def popen(*args, **kwargs):
        process = real_popen(*args, **kwargs)
        os.kill(os.getpid(), signal.SIGINT)  # Ctrl+C before the recorder is ready
        return process

    monkeypatch.setattr(recorder.subprocess, "Popen", popen)


def test_a_stop_before_ready_discards_the_session_and_leaves_the_queue(
    helper, fake_asr, monkeypatch, write_wav, capsys
):
    """The helper gets ready only after the stop closed its stdin, and captured nothing."""
    config = _new_store()
    earlier = _earlier_session_with_a_queued_chunk(config, write_wav)
    monkeypatch.setenv("FAKE_RECORDER_MODE", "ready_after_eof")
    monkeypatch.setenv("FAKE_RECORDER_SEGMENTS", "0")
    monkeypatch.setenv("FAKE_RECORDER_FINAL_FRAMES", "0")
    _stop_right_after_popen(monkeypatch)
    assert cli.main(["record", "--helper", str(helper)]) == 0
    out = capsys.readouterr().out
    assert "Stopped before the recording started." in out
    assert "closed with" not in out and "Press Ctrl+C to stop" not in out
    assert FakeAsr.calls == 0
    assert rows("SELECT state FROM chunks") == [("pending",)]
    assert rows("SELECT id FROM sessions") == [(earlier,)]
    assert not (config.audio_dir / str(earlier + 1)).exists()


def test_a_stop_before_ready_keeps_a_file_the_helper_still_finalized(
    helper, fake_asr, monkeypatch, write_wav, capsys
):
    config = _new_store()
    earlier = _earlier_session_with_a_queued_chunk(config, write_wav)
    monkeypatch.setenv("FAKE_RECORDER_MODE", "ready_after_eof")
    monkeypatch.setenv("FAKE_RECORDER_SEGMENTS", "0")
    _stop_right_after_popen(monkeypatch)
    # Transcription is on but never started: this recording's chunk waits, so the exit
    # status says so (3) and names what is left.
    assert cli.main(["record", "--helper", str(helper)]) == recorder.EXIT_TRANSCRIPTION_PROBLEM
    captured = capsys.readouterr()
    assert f"Session {earlier + 1} closed with 1 audio file." in captured.out
    assert "Stopped before the recording started." not in captured.out
    assert "1 chunk is still waiting; run 'mika worker' to transcribe the rest." in captured.err
    # The transcription thread never started: the queue is left to mika worker.
    assert FakeAsr.calls == 0
    assert rows("SELECT state FROM chunks") == [("pending",), ("pending",)]


def test_no_full_attempt_starts_after_a_pause_that_overran_the_deadline(monkeypatch):
    """The retry pause itself ran past the deadline (a busy machine): no further attempt
    with the full busy timeout starts; the file is left for the later recovery."""
    now = [0.0]
    monkeypatch.setattr(recorder.time, "monotonic", lambda: now[0])

    def sleep(seconds):
        now[0] = 0.375  # woke up after the 0.3 s deadline

    monkeypatch.setattr(recorder.time, "sleep", sleep)
    timeouts = []

    def operation(busy_timeout):
        timeouts.append(busy_timeout)
        raise sqlite3.OperationalError("database is locked")

    with pytest.raises(sqlite3.OperationalError):
        recorder._db_attempt(operation, 0.3)
    assert timeouts == [None]


def test_a_pending_file_the_database_lists_is_no_longer_pending():
    session = recorder._Session.__new__(recorder._Session)
    session.registered = {"mic-1-000001.wav"}
    session.unregistered = {"mic-1-000001.wav": ("mic", 1.0)}
    session.rejected = set()
    assert session.register("mic", 1.0, "mic-1-000001.wav") == recorder._REGISTERED
    assert session.unregistered == {}


def test_a_stop_before_ready_without_transcription_still_exits_0(
    helper, monkeypatch, write_wav, capsys
):
    config = _new_store()
    _earlier_session_with_a_queued_chunk(config, write_wav)
    monkeypatch.setenv("FAKE_RECORDER_MODE", "ready_after_eof")
    monkeypatch.setenv("FAKE_RECORDER_SEGMENTS", "0")
    _stop_right_after_popen(monkeypatch)
    assert cli.main(["record", "--helper", str(helper), "--no-transcribe"]) == 0
    assert "still waiting" not in capsys.readouterr().err


def test_a_repeated_ready_event_starts_transcription_once(fake_asr):
    config = _new_store()
    transcriber = recorder._Transcriber(config, worker.build_worker(config))
    control = recorder._Control()
    control.on_ready(transcriber)
    transcriber.finish()
    transcriber.thread.join(20)
    assert not transcriber.thread.is_alive()
    control.on_ready(transcriber)  # a second ready after the thread ended
    assert control.transcriber is transcriber and control.started


def _another_store_with_an_open_session(tmp_path, started_at=5.0):
    path = tmp_path / "other-store.db"
    with db.open_db(path) as conn, conn:
        assert db.create_session(conn, started_at) == 1
    return path


def _replace_database(config, source):
    import shutil

    for path in config.db_path.parent.glob(config.db_path.name + "-*"):
        path.unlink()
    shutil.copyfile(source, config.db_path)


def test_a_database_replaced_while_recording_gets_nothing(helper, tmp_path, monkeypatch, capsys):
    """After ready, the database at the same path becomes another store with an open session
    1: nothing is registered into it or closed there, the files stay, and record fails."""
    config = _new_store()
    other = _another_store_with_an_open_session(tmp_path)
    real_on_ready = recorder._Control.on_ready

    def on_ready(self, transcriber):
        real_on_ready(self, transcriber)
        _replace_database(config, other)

    monkeypatch.setattr(recorder._Control, "on_ready", on_ready)
    monkeypatch.setenv("FAKE_RECORDER_SEGMENTS", "2")
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--no-transcribe"]
    # No --duration: the recording stops because the database is not its own any more.
    assert cli.main(args) == recorder.EXIT_RECORDING_PROBLEM
    assert rows("SELECT id, started_at, ended_at FROM sessions") == [(1, 5.0, None)]
    assert recordings() == []
    assert len(list((config.audio_dir / "1").glob("mic-*.wav"))) == 3
    err = capsys.readouterr().err
    # Said once, on one line: why, that the recording stops, where the files are, and how to
    # add them by hand.
    (line,) = [line for line in err.splitlines() if "replaced or restored" in line]
    assert "The recording stops." in line
    assert f"stay as they are in {config.audio_dir / '1'}" in line
    assert "python -m mika.ingest add" in line
    assert "stopping the recording" not in err


def test_a_database_replaced_before_the_end_is_not_closed(helper, tmp_path, monkeypatch, capsys):
    """The swap lands between the last registration and the end: ingest end refuses it."""
    config = _new_store()
    other = _another_store_with_an_open_session(tmp_path)
    real_close = recorder._Session.close

    def close(self, ended_at):
        _replace_database(config, other)
        return real_close(self, ended_at)

    monkeypatch.setattr(recorder._Session, "close", close)
    args = ["record", "--helper", str(helper), "--duration", "0.1", "--no-transcribe"]
    assert cli.main(args) == recorder.EXIT_RECORDING_PROBLEM
    assert rows("SELECT id, started_at, ended_at FROM sessions") == [(1, 5.0, None)]
    assert "it was replaced or restored" in capsys.readouterr().err


def test_files_announced_after_the_stop_share_the_final_budget(helper, monkeypatch):
    """A database that stays locked: once a stop is requested, segment events only queue
    their files, and every attempt ends before the budget fixed at the stop request."""
    monkeypatch.setenv("FAKE_RECORDER_SEGMENTS", "3")
    monkeypatch.setattr(recorder, "DB_RETRY_SECONDS", 0.5)
    real_on_ready = recorder._Control.on_ready
    sessions = []

    def on_ready(self, transcriber):
        real_on_ready(self, transcriber)
        sessions.append(self.session)
        self.request_stop()  # the stop arrives before the helper announces any file

    final = threading.Event()
    real_remaining = recorder._Session.register_remaining

    def register_remaining(self):
        final.set()
        return real_remaining(self)

    attempts = []

    def add(*args, **kwargs):
        attempts.append((final.is_set(), time.monotonic()))
        raise busy_error()

    monkeypatch.setattr(recorder._Control, "on_ready", on_ready)
    monkeypatch.setattr(recorder._Session, "register_remaining", register_remaining)
    monkeypatch.setattr(ingest, "add", add)
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--no-transcribe"]
    assert cli.main(args) == recorder.EXIT_RECORDING_PROBLEM
    (session,) = sessions
    assert attempts and all(in_final for in_final, _ in attempts)
    assert max(at for _, at in attempts) <= session.stop_deadline
    assert len(session.unregistered) == 4
    assert rows("SELECT ended_at FROM sessions") == [(None,)]


def _hold_service_lock(config, state):
    held, release = threading.Event(), threading.Event()

    def hold():
        with db.service_lock(config.db_path) as acquired:
            assert acquired
            db.set_service_state(config.db_path, state)
            held.set()
            release.wait(20)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(5)
    return holder, release


def test_record_takes_over_from_a_worker_whose_state_cannot_be_read(
    helper, fake_asr, monkeypatch, capsys
):
    config = _new_store()
    holder, release = _hold_service_lock(config, db.SERVICE_RUNNING)
    monkeypatch.setattr(db, "service_state", lambda _path: "")  # the read fails
    real_finish = recorder._Transcriber.finish

    def finish(self):
        real_finish(self)
        threading.Timer(0.3, release.set).start()

    monkeypatch.setattr(recorder._Transcriber, "finish", finish)
    try:
        args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
        assert cli.main(args) == 0
    finally:
        release.set()
        holder.join(5)
    assert "it will transcribe the rest" not in capsys.readouterr().out
    assert rows("SELECT state, COUNT(*) FROM chunks GROUP BY state") == [("done", 2)]


def test_record_reports_chunks_when_the_holder_state_cannot_be_read(
    helper, fake_asr, monkeypatch, capsys
):
    config = _new_store()
    monkeypatch.setattr(recorder, "TAKEOVER_SECONDS", 0.3)
    holder, release = _hold_service_lock(config, db.SERVICE_RUNNING)
    monkeypatch.setattr(db, "service_state", lambda _path: "")
    try:
        args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
        assert cli.main(args) == recorder.EXIT_TRANSCRIPTION_PROBLEM
    finally:
        release.set()
        holder.join(5)
    captured = capsys.readouterr()
    assert "it will transcribe the rest" not in captured.out
    assert "its state cannot be read" in captured.err
    assert "2 chunks are still waiting in the queue" in captured.err
    assert rows("SELECT state, COUNT(*) FROM chunks GROUP BY state") == [("pending", 2)]


def _backup(config, target):
    """A consistent copy of the store, as a backup tool would take it (closed, no WAL left)."""
    from contextlib import closing

    with (
        closing(sqlite3.connect(config.db_path)) as source,
        closing(sqlite3.connect(target)) as copy,
    ):
        source.backup(copy)
    return target


def test_a_backup_restored_just_before_the_end_gets_every_file_again(
    helper, tmp_path, monkeypatch, capsys
):
    """A copy of the same store taken after the first file is put back before the final pass:
    the database decides what is registered, so the other files go in again before closing."""
    config = _new_store()
    backup = tmp_path / "backup.db"
    real_register = recorder._Session.register

    def register(self, track, started_at, name):
        result = real_register(self, track, started_at, name)
        if result == recorder._REGISTERED and not backup.exists():
            _backup(config, backup)
        return result

    real_remaining = recorder._Session.register_remaining

    def register_remaining(self):
        _replace_database(config, backup)
        return real_remaining(self)

    monkeypatch.setattr(recorder._Session, "register", register)
    monkeypatch.setattr(recorder._Session, "register_remaining", register_remaining)
    monkeypatch.setenv("FAKE_RECORDER_SEGMENTS", "2")
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
    assert cli.main([*args, "--no-transcribe"]) == 0
    assert [duration for _, _, duration in recordings()] == [1.0, 1.0, 0.5]
    assert rows("SELECT ended_at IS NOT NULL FROM sessions") == [(1,)]
    captured = capsys.readouterr()
    assert "the database no longer lists it" in captured.err
    assert "Session 1 closed with 3 audio files." in captured.out


def test_the_end_refuses_a_database_that_lost_registered_files(write_wav, capsys):
    """Restored between the last check and the end: ingest end sees the missing file in its
    own transaction, and the session stays open for the next recovery."""
    config = _new_store()
    session_id, lock, started_at, store = recorder._create_session(config)
    session = recorder._Session(
        config,
        session_id,
        config.audio_dir / str(session_id),
        started_at,
        expect=(store, started_at),
    )
    name = f"mic-{int(started_at * 1000)}-000001.wav"
    write_wav(session.out_dir / name, 1_600)
    try:
        assert session.register_remaining()
        assert session.finalized == {name}
        with db.open_db(config.db_path) as conn, conn:
            conn.execute("DELETE FROM chunks")
            conn.execute("DELETE FROM recordings")  # the older copy is back
        assert not session.close(started_at + 1)
    finally:
        os.close(lock)
    assert session.failed
    assert rows("SELECT ended_at FROM sessions") == [(None,)]
    assert "The session stays open" in capsys.readouterr().err
    with pytest.raises(ingest.UnregisteredRecordingsError):
        ingest.end(config, session_id, started_at + 1, registered=[f"{session_id}/{name}"])
    assert recorder.recover_sessions(config) == 1
    assert [path for _, path, _ in recordings()] == [f"{session_id}/{name}"]


def test_transcription_stops_once_the_database_is_another_store(
    helper, fake_asr, tmp_path, monkeypatch, write_wav, capsys
):
    """The database is replaced before the transcription thread starts: the other store's
    queued chunk is neither transcribed nor touched, and the recording fails."""
    config = _new_store()
    other = _another_store_with_an_open_session(tmp_path)
    write_wav(config.audio_dir / "2" / "mic.wav", 16_000)
    with db.open_db(other) as conn, conn:
        conn.execute("INSERT INTO sessions(id, started_at, ended_at) VALUES (2, 1, 2)")
        recording_id = db.add_recording(conn, 2, "2/mic.wav", 1, 1.0, "mic")
        db.add_chunk(conn, recording_id, 0, 1)
    real_on_ready = recorder._Control.on_ready

    def on_ready(self, transcriber):
        _replace_database(config, other)
        real_on_ready(self, transcriber)

    monkeypatch.setattr(recorder._Control, "on_ready", on_ready)
    args = ["record", "--helper", str(helper), "--rotate-seconds", "1", "--duration", "0.1"]
    assert cli.main(args) == recorder.EXIT_RECORDING_PROBLEM
    assert FakeAsr.calls == 0
    assert rows("SELECT state FROM chunks") == [("pending",)]
    err = capsys.readouterr().err
    assert "nothing more is transcribed there" in err


def test_the_transcription_thread_checks_the_store_before_each_chunk(fake_asr, write_wav):
    config = _new_store()
    earlier = _earlier_session_with_a_queued_chunk(config, write_wav)
    assert earlier
    transcriber = recorder._Transcriber(config, worker.build_worker(config), "another-store")
    transcriber.thread.start()
    transcriber.finish()
    transcriber.thread.join(20)
    assert transcriber.replaced and "replaced or restored" in transcriber.error
    assert FakeAsr.calls == 0
    assert rows("SELECT state FROM chunks") == [("pending",)]
    assert recorder._wait_for_transcription(config, transcriber) is True


def test_record_succeeds_when_a_stuck_holder_left_nothing_queued(fake_asr, capsys):
    config = _new_store()
    holder, release = _hold_service_lock(config, db.SERVICE_RUNNING)
    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(recorder, "TAKEOVER_SECONDS", 0.3)
            patch.setattr(db, "service_state", lambda _path: "")
            transcriber = recorder._Transcriber(config, worker.build_worker(config))
            transcriber.thread.start()
            transcriber.finish()
            transcriber.thread.join(20)
            assert transcriber.left_behind
            assert recorder._wait_for_transcription(config, transcriber) is False
    finally:
        release.set()
        holder.join(5)
    assert "did not release it in time" not in capsys.readouterr().err


def test_a_database_replaced_before_an_unused_session_is_removed_fails(
    helper, fake_asr, tmp_path, monkeypatch, capsys
):
    config = _new_store()
    other = _another_store_with_an_open_session(tmp_path)
    real_discard = ingest.discard_empty

    def discard_empty(*args, **kwargs):
        _replace_database(config, other)
        return real_discard(*args, **kwargs)

    monkeypatch.setattr(ingest, "discard_empty", discard_empty)
    monkeypatch.setenv("FAKE_RECORDER_MODE", "ready_after_eof")
    monkeypatch.setenv("FAKE_RECORDER_SEGMENTS", "0")
    monkeypatch.setenv("FAKE_RECORDER_FINAL_FRAMES", "0")
    _stop_right_after_popen(monkeypatch)
    assert cli.main(["record", "--helper", str(helper)]) == recorder.EXIT_RECORDING_PROBLEM
    assert "replaced or restored" in capsys.readouterr().err
    assert rows("SELECT id, ended_at FROM sessions") == [(1, None)]


def _session_with_files(config, write_wav, count):
    session_id, lock, started_at, store = recorder._create_session(config)
    session = recorder._Session(
        config,
        session_id,
        config.audio_dir / str(session_id),
        started_at,
        expect=(store, started_at),
    )
    for sequence in range(1, count + 1):
        write_wav(session.out_dir / f"mic-{int(started_at * 1000)}-{sequence:06d}.wav", 1_600)
    return session, lock


def _spy_add(monkeypatch, busy=lambda: False, on_call=lambda: None):
    real_add = ingest.add
    calls = []

    def add(*args, **kwargs):
        calls.append((args[4].rsplit("-", 1)[1], kwargs.get("busy_timeout")))
        on_call()
        if busy():
            raise busy_error()
        return real_add(*args, **kwargs)

    monkeypatch.setattr(ingest, "add", add)
    return calls


def test_a_spent_budget_still_tries_every_file_once_briefly(monkeypatch, write_wav):
    """The helper took the whole budget to stop (it was killed): a free database still gets
    every file, each in one short attempt."""
    config = _new_store()
    session, lock = _session_with_files(config, write_wav, 3)
    calls = _spy_add(monkeypatch)
    session.stop_deadline = time.monotonic() - 1
    try:
        assert session.register_remaining()
        assert session.close(session.started_at + 1)
    finally:
        os.close(lock)
    short = recorder.LATE_BUSY_TIMEOUT_SECONDS
    assert calls == [("000001.wav", short), ("000002.wav", short), ("000003.wav", short)]
    assert rows("SELECT ended_at IS NOT NULL FROM sessions") == [(1,)]


def test_a_spent_budget_with_a_busy_database_leaves_the_session_open(
    monkeypatch, write_wav, capsys
):
    config = _new_store()
    session, lock = _session_with_files(config, write_wav, 1)
    calls = _spy_add(monkeypatch, busy=lambda: True)
    session.stop_deadline = time.monotonic() - 1
    try:
        assert not recorder._close_session(session, lock)
    finally:
        lock = None
    assert calls == [("000001.wav", recorder.LATE_BUSY_TIMEOUT_SECONDS)]
    assert rows("SELECT ended_at FROM sessions") == [(None,)]
    assert "the next 'mika record', 'mika worker' or 'mika setup' registers it and" in (
        capsys.readouterr().err
    )


def test_a_stop_during_a_registration_round_applies_to_the_next_file(monkeypatch, write_wav):
    """A stop (with its budget already spent) lands while a segment event retries the files
    held back: the next file gets only the short attempt."""
    config = _new_store()
    session, lock = _session_with_files(config, write_wav, 3)
    for name in sorted(path.name for path in session.out_dir.glob("mic-*.wav")):
        session.unregistered[name] = ("mic", int(name.split("-")[1]) / 1000)

    def stop_now():
        if session.stop_deadline is None:
            session.stop_deadline = time.monotonic() - 1

    calls = _spy_add(monkeypatch, on_call=stop_now)
    try:
        assert session._register_held_back()
    finally:
        os.close(lock)
    short = recorder.LATE_BUSY_TIMEOUT_SECONDS
    assert calls == [("000001.wav", None), ("000002.wav", short), ("000003.wav", short)]


@pytest.fixture
def managed(helper):
    with db.open_db(load_config().db_path):
        pass
    probe = """
    if args[:1] == ["devices"]:
        uid = args[-1] if len(args) == 3 else "auto"
        mic = dict(uid=uid, name="Fake", transport="bltn", reason="default", message="Fake")
        emit(dict(event="devices", inputs=[], mic=mic))
        return 0
"""
    helper.write_text(
        helper.read_text().replace("    args = sys.argv[1:]", "    args = sys.argv[1:]\n" + probe)
    )
    return [
        sys.executable,
        "-m",
        "mika",
        "record",
        "--managed",
        "--helper",
        str(helper),
        "--no-transcribe",
    ]


@pytest.mark.parametrize("source", ["mic", "both"])
def test_managed_parent_eof_tail_and_live_status(managed, source, tmp_path, capsys):
    args = managed + ["--source", source, "--duration", "8"]
    if source == "both":
        args += ["--mic-device=-test uid"]
    env = _subprocess_env(
        tmp_path,
        FAKE_RECORDER_MODE="warning",
        FAKE_RECORDER_LOG=str(tmp_path / "args"),
        FAKE_RECORDER_SEGMENTS="0",
    )
    with subprocess.Popen(
        args, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as child:
        try:
            _wait_for(tmp_path / "ready")
            events = [json.loads(child.stdout.readline()) for _ in range(3)]
            assert [e["event"] for e in events] == ["starting", "ready", "warning"]
            assert all(e["v"] == 1 for e in events)
            assert events[1]["source"] == source and events[2]["code"] == "silent"
            assert cli.main(["status", "--json"]) == 0
            state = json.loads(capsys.readouterr().out)["recording"]
            assert state == dict(
                state="recording",
                is_recording=True,
                source=source,
                ready_at=events[1]["ready_at"],
                mic_suspended=False,
                yield_reason=None,
                session_id=events[0]["session_id"],
            )
            argv = json.loads((tmp_path / "args").read_text())
            if source == "both":
                assert argv[argv.index("--mic-device") + 1] == "-test uid"
            else:
                assert "--mic-device" not in argv
        finally:
            out, err = child.communicate(timeout=8)
        assert child.returncode == 0, err
        assert json.loads(out) == dict(v=1, event="capture_ended", session_id=state["session_id"])
    assert [(t, d) for t, _, d in recordings()] == (
        [("mic", 0.5)] if source == "mic" else [("mic", 0.5), ("system", 0.5)]
    )
    assert not list((load_config().data_dir / "run").iterdir())


def test_managed_crashed_owner_does_not_leave_helper(managed, tmp_path):
    # A separate process owns both ends visible to the UI. Killing it also breaks stdout.
    owner = """
import subprocess, sys, time
from pathlib import Path
child = subprocess.Popen(sys.argv[1:],stdin=subprocess.PIPE,stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE)
child.stdout.readline()
child.stdout.readline()
Path('capturing').touch()
time.sleep(60)
"""
    pid = tmp_path / "pid"
    env = _subprocess_env(tmp_path, FAKE_RECORDER_PID=str(pid), FAKE_RECORDER_SEGMENTS="0")
    with subprocess.Popen([sys.executable, "-c", owner, *managed], env=env, cwd=tmp_path) as parent:
        try:
            _wait_for(tmp_path / "capturing")
        finally:
            parent.kill()
            parent.wait()
    deadline = time.monotonic() + 10
    while rows("SELECT id FROM sessions WHERE ended_at IS NULL"):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)
    assert [d for _, _, d in recordings()] == [0.5]


@pytest.mark.parametrize("mode,code", [("ready_after_eof", 0), ("crash", 1)])
def test_managed_cancel_or_failure(managed, tmp_path, mode, code):
    env = _subprocess_env(
        tmp_path,
        FAKE_RECORDER_MODE=mode,
        FAKE_RECORDER_SEGMENTS="0",
        FAKE_RECORDER_PID=str(tmp_path / "pid"),
    )
    with subprocess.Popen(
        managed, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as child:
        _wait_for(tmp_path / "pid")
        out, err = child.communicate(timeout=8)
    assert child.returncode == code, err
    events = [json.loads(line)["event"] for line in out.splitlines()]
    assert events[0] == "starting" and events[-1] == "capture_ended"
    if code == 0:
        assert "ready" not in events
    assert len(recordings()) == 1 and not rows("SELECT id FROM sessions WHERE ended_at IS NULL")


@pytest.mark.parametrize("kind", ["stale", "locked", "symlink", "fifo"])
def test_managed_reclaims_only_stale_state(managed, tmp_path, kind):
    run = load_config().data_dir / "run"
    run.mkdir(mode=0o700)
    state = run / "1.state"
    target = tmp_path / "target"
    target.write_text("untouched")
    if kind == "symlink":
        state.symlink_to(target)
    elif kind == "fifo":
        os.mkfifo(state)
    else:
        state.write_text("stale")
    original = state.lstat()
    with state.open() if kind == "locked" else nullcontext() as lock:
        if kind == "locked":
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with subprocess.Popen(
            [*managed, "--duration", "0.1"],
            env=_subprocess_env(tmp_path),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        ) as child:
            code = child.wait(timeout=8)
            if kind == "stale":
                assert code == 0, child.stderr.read()
                events = [json.loads(line) for line in child.stdout]
                assert events[0]["session_id"] == 1 and events[1]["event"] == "ready"
                assert not state.exists()
            else:
                assert code == 1 and b"could not publish" in child.stderr.read()
                assert not child.stdout.read()
                assert os.path.samestat(original, state.lstat())
                assert target.read_text() == "untouched"
                assert not rows("SELECT id FROM sessions")


def test_managed_private_run_required_normal_cli_still_saves(managed, tmp_path, helper):
    outside = tmp_path / "outside"
    outside.mkdir()
    (load_config().data_dir / "run").symlink_to(outside)
    with subprocess.Popen(
        [*managed, "--duration", "0.1"],
        env=_subprocess_env(tmp_path, FAKE_RECORDER_LOG=str(tmp_path / "argv.json")),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        assert child.wait(timeout=8) == 1
        assert b"could not publish" in child.stderr.read()
        assert not child.stdout.read()
    assert not rows("SELECT id FROM sessions")
    assert not (tmp_path / "argv.json").exists()
    assert (
        cli.main(["record", "--helper", str(helper), "--duration", "0.1", "--no-transcribe"]) == 0
    )
    assert recordings() and not list(outside.iterdir())


def test_managed_session_coexists_with_external_writer(managed, tmp_path):
    sid = ingest.start(load_config(), 10)
    with subprocess.Popen(
        [*managed, "--duration", "0.1"],
        env=_subprocess_env(tmp_path),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        assert child.wait(timeout=8) == 0, child.stderr.read()
        assert b'"ready"' in child.stdout.read()
    assert rows("SELECT id FROM sessions WHERE ended_at IS NULL") == [(sid,)]
    assert len(recordings()) == 2


def test_live_requires_matching_locked_intact_inode(managed, capsys):
    config = load_config()
    with db.open_db(config.db_path) as conn, conn:
        store = db.store_id(conn)
        session_id = db.create_session(conn, 10)
    session = recorder._Session(config, session_id, config.audio_dir, 10, expect=(store, 10))

    def read():
        return recorder.read_live(config, store, session_id, 10)

    with recorder.ExitStack() as stack:
        live = recorder._Live(session, "mic", stack)
        path = next((config.data_dir / "run").iterdir())
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        assert read()["state"] == "starting"
        assert recorder.read_live(config, "other", session_id, 10) is None
        assert recorder.read_live(config, store, session_id, 11) is None
        live.data.update(state="stopping")
        live.write()
        assert read()["state"] == "stopping"
        with db.open_db(config.db_path) as conn, conn:
            other = db.create_session(conn, 11)
        assert cli.main(["status", "--json"]) == 0
        result = json.loads(capsys.readouterr().out)
        assert result["active_sessions"] == 2 and result["recording"]["state"] == "stopping"
        assert result["external_active_sessions"] == 1 and not result["local_recording_allowed"]
        second = recorder._Session(config, other, config.audio_dir, 11, expect=(store, 11))
        with recorder.ExitStack() as second_stack:
            recorder._Live(second, "mic", second_stack)
            assert cli.main(["status", "--json"]) == 0
            result = json.loads(capsys.readouterr().out)
            assert result["recording"]["state"] == "unknown"
            assert result["external_active_sessions"] == 0 and not result["local_recording_allowed"]
        ingest.end(config, other, 12)
        record = path.read_bytes()
        os.pwrite(live.fd, b"bad", 0)
        assert read() is None
        path.unlink()
        path.write_bytes(record)
        path.chmod(0o600)
        assert read() is None
    assert path.read_bytes() == record and read() is None
    assert cli.main(["status", "--json"]) == 0
    stale = json.loads(capsys.readouterr().out)
    assert stale["recording"]["state"] == "unknown"
    assert stale["warnings"][0]["code"] == "session_unverified"
    assert not stale["local_recording_allowed"] and stale["external_active_sessions"] == 0


def test_managed_early_stop_with_tail_left_for_worker(managed, tmp_path):
    command = [
        sys.executable,
        "-c",
        """
import sys
from mika import cli, recorder
from mika.transcription import TranscriptionWorker
cli._build_worker = lambda config: TranscriptionWorker(config, load_asr=lambda _: None)
recorder.platform_problem = lambda: None
sys.exit(cli.main(sys.argv[1:]))
""",
        *managed[3:-1],
        "--transcribe",
    ]
    env = _subprocess_env(
        tmp_path,
        FAKE_RECORDER_MODE="ready_after_eof",
        FAKE_RECORDER_PID=str(tmp_path / "pid"),
        FAKE_RECORDER_SEGMENTS="0",
    )
    with subprocess.Popen(
        command, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as child:
        _wait_for(tmp_path / "pid")
        out, err = child.communicate(timeout=8)
    assert child.returncode == 3, err
    assert [json.loads(line)["event"] for line in out.splitlines()] == ["starting", "capture_ended"]
    assert rows("SELECT state FROM chunks") == [("pending",)]


@pytest.mark.parametrize("mode", ["old", "missing", "different"])
def test_managed_refuses_unverified_microphone(helper, monkeypatch, mode):
    with db.open_db(load_config().db_path):
        pass
    if mode != "old":
        mic = None if mode == "missing" else {"uid": "B"}
        monkeypatch.setattr(recorder, "probe_devices", lambda *args: {"mic": mic})
    assert cli.main(["record", "--managed", "--helper", str(helper), "--mic-device", "A"]) == 1
    assert not rows("SELECT id FROM sessions")


@pytest.mark.parametrize("mismatch", [False, True])
def test_managed_duplicate_or_wrong_ready(managed, helper, tmp_path, mismatch):
    ready = 'emit({"event": "ready", "version": version, "tracks": tracks, "synthetic": False})'
    repeated = ready + "\n    " + ready
    if mismatch:
        repeated = repeated.replace('"tracks": tracks', '"tracks": ["system"]')
    helper.write_text(helper.read_text().replace(ready, repeated))
    with subprocess.Popen(
        [*managed, "--duration", "0.2"],
        env=_subprocess_env(tmp_path),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        child.wait(timeout=8)
        out = child.stdout.read()
    assert child.returncode == int(mismatch)
    events = [json.loads(line)["event"] for line in out.splitlines()]
    assert events.count("ready") == (0 if mismatch else 1)
    assert events[-1] == "capture_ended"


def test_init_record_tail_and_mcp_share_recording_ids(helper, fake_asr, monkeypatch, capsys):
    import anyio
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from mika import asr_backend

    model = Path(load_config().asr.model_path)
    for name in (*asr_backend.ASR_REQUIRED_FILES, "model.safetensors"):
        (model / name).touch()
    monkeypatch.delenv("MIKA_ASR_MODEL_PATH")
    monkeypatch.delenv("MIKA_VAD_ENABLED")
    monkeypatch.setattr(asr_backend, "missing_modules", lambda names: [])
    assert (
        cli.main(
            [
                "init",
                "--non-interactive",
                "--profile",
                "speech",
                "--offline",
                "--helper",
                str(helper),
                "--local",
                f"asr={model}",
                "--disable-vad",
                "--apply",
            ]
        )
        == 0
    )
    assert cli.main(["record", "--rotate-seconds", "1", "--duration", "0.2"]) == 0
    capsys.readouterr()
    assert cli.main(["tail"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 2 and all(TEXT in line for line in lines)
    ids = {int(line.split("[")[1].split()[0]) for line in lines}
    assert cli.main(["init", "--print-mcp", "claude-desktop"]) == 0
    server = json.loads(capsys.readouterr().out)["mcpServers"]["mika"]
    server["env"]["HOME"] = os.environ["HOME"]

    async def query():
        with anyio.fail_after(20):
            async with stdio_client(StdioServerParameters(**server), errlog=sys.__stderr__) as (
                read,
                write,
            ):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    result = await client.call_tool("search_recordings", {"query": "青いノート"})
                    assert not result.is_error
                    matches = result.structured_content["segments"]
                    assert {item["recording_id"] for item in matches} == ids

    anyio.run(query)


def test_exclusion_arguments_are_scoped_and_never_exclude_chrome_by_default(tmp_path):
    from mika.config import Record

    both = recorder.RecordOptions(source="both")
    argv = recorder.helper_command(Path("helper"), tmp_path, both)
    assert {
        "com.apple.Music",
        "com.amazon.music",
        "com.amazon.aiv.AIVApp",
        "com.spotify.client",
    } <= set(argv)
    assert not any("chrome" in arg.lower() for arg in argv)
    assert "--exclude-bundle-prefix" not in argv
    custom = Record(
        exclude_media_apps=False,
        exclude_bundle_ids=["org.example.Player"],
        exclude_bundle_prefixes=["org.example.helper."],
    )
    argv = recorder.helper_command(Path("helper"), tmp_path, both, custom)
    assert "com.apple.Music" not in argv
    assert argv[-4:] == [
        "--exclude-bundle-id",
        "org.example.Player",
        "--exclude-bundle-prefix",
        "org.example.helper.",
    ]
    assert "--exclude-bundle-id" not in recorder.helper_command(
        Path("helper"), tmp_path, recorder.RecordOptions(), custom
    )


def test_broken_or_unrecovered_local_lock_blocks_both_entrypoints(helper, capsys):
    config = _new_store()
    external = ingest.start(config, 10)
    local, lock, _, _ = recorder._create_session(config)
    try:
        with pytest.raises(recorder.RecorderError, match="already open"):
            recorder._create_session(config, managed=True)
    finally:
        os.close(lock)
    lock_file(local).write_bytes(b"broken")
    for managed in (False, True):
        with pytest.raises(recorder.RecorderError, match="already open"):
            recorder._create_session(config, managed=managed)
    assert cli.main(["status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["recording"]["state"] == "unknown"
    assert not status["local_recording_allowed"] and status["external_active_sessions"] == 1
    assert (
        cli.main(["record", "--no-transcribe", "--helper", str(helper), "--duration", "0.1"]) == 1
    )
    assert rows("SELECT id FROM sessions ORDER BY id") == [(external,), (local,)]


def test_start_in_progress_is_never_external(tmp_path, capsys):
    config = _new_store()
    _die_while_starting(tmp_path, "row")
    assert cli.main(["status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["external_active_sessions"] == 0 and not status["local_recording_allowed"]
    assert status["recording"]["state"] == "unknown"
    with pytest.raises(recorder.RecorderError, match="already open"):
        recorder._create_session(config, managed=True)


def test_view_only_blocks_even_with_just_external_sessions(helper, monkeypatch, capsys):
    config = _new_store()
    ingest.start(config, 10)
    monkeypatch.setenv("MIKA_VIEW_ONLY", " YES ")
    assert cli.main(["status", "--json"]) == 0
    status = json.loads(capsys.readouterr().out)
    assert status["recording"]["state"] == "external" and not status["local_recording_allowed"]
    assert (
        cli.main(["record", "--no-transcribe", "--helper", str(helper), "--duration", "0.1"]) == 1
    )
    assert rows("SELECT id FROM sessions") == [(1,)]


@pytest.mark.parametrize("mode", ["flag", "stdin", "already_suspended"])
def test_manual_suspension_survives_clear_checks_until_override(mode, monkeypatch):
    from types import SimpleNamespace

    from mika.config import Record

    control = recorder._Control(Record(yield_check_command=["unused"]))
    options = recorder.RecordOptions(source="both", mic_suspended=mode == "flag", synthetic="sine")
    helper = Path("unused")
    monkeypatch.setattr(control, "mic_event", lambda *args: None)
    monkeypatch.setattr(control, "check_yield", lambda: recorder.Decision(False))
    splits = []
    monkeypatch.setattr(control, "split", splits.append)
    if mode == "flag":
        assert control.initial_mic(helper, options)
    else:
        if mode == "already_suspended":
            control.policy.confirm(True, "other")
        with open(os.devnull, "w") as stream:
            control.process = SimpleNamespace(stdin=stream)
            control.commands.put(recorder.Command("suspend_mic", "manual", "busy"))
            control.tick(helper, options)
            if mode == "stdin":
                control.acknowledge(dict(state="suspended", request_id="manual"))
    if mode == "stdin":
        control.late_ack = recorder.Command("suspend_mic", "auto", "busy", manual=False)
        control.acknowledge(dict(state="suspended", request_id="auto"))
    control.reset_capture()  # daily split
    control.acknowledge(dict(state="suspended"))
    for _ in range(6):
        control.next_check = 0
        control.tick(helper, options)
    assert control.policy.suspended and not splits
    control.commands.put(recorder.Command("override_yield", None, None))
    control.tick(helper, options)
    assert splits == ["resume"] and not control.policy.manual


@pytest.mark.parametrize("failure", ["open", "mic_unavailable"])
def test_resume_fallback_backs_off_across_sessions(helper, monkeypatch, failure):
    from mika.config import Record

    config = _new_store()
    control = recorder._Control(Record(yield_check_command=["unused"]))
    control.policy.confirm(True, "busy")
    options = recorder.RecordOptions(source="both", transcribe=False)
    monkeypatch.setattr(recorder, "_mic_available", lambda *_: True)
    monkeypatch.setattr(control, "check_yield", lambda: recorder.Decision(False))
    now = 1000.0
    monkeypatch.setattr(time, "monotonic", lambda: now)
    delays = iter([120, 240, 480, 600, 600])
    failures = 0

    def run(path, out_dir, current, session, control, lock, transcriber):
        nonlocal now, failures
        if not current.mic_suspended:
            assert control.resuming
            failures += 1
            if failure == "open":
                session.helper_error = True
            else:
                control.split("mic_unavailable")
            return
        control.on_ready(None)
        control.acknowledge(dict(state="suspended"))
        if failures:
            delay = next(delays)
            assert control.policy.reason == "mic_unavailable"
            assert control.policy.retry_at == now + delay
            for _ in range(3):
                now += 30
                control.tick(path, current)
                assert control.restart is None
            if failures == 5:
                control.commands.put(recorder.Command("override_yield", None, None))
                control.tick(path, current)
                assert control.restart == "resume"
                control.request_stop()
                return
            now = control.policy.retry_at
        for expected in [None, None, "resume"]:
            control.tick(path, current)
            assert control.restart == expected

    monkeypatch.setattr(recorder, "_run_helper", run)
    assert recorder._record_sessions(config, helper, options, control, worker.build_worker) == 0
    assert failures == 5


@pytest.mark.parametrize("reason", ["null", '"ok"', "42"])
def test_yield_check_nullable_reason(reason):
    output = json.dumps({"yield": False, "reason": json.loads(reason)})
    script = f"print({output!r})"
    check = recorder.YieldCheck([sys.executable, "-c", script])
    try:
        check.process.wait(timeout=2)
        expected = None if reason == "42" else recorder.Decision(False, json.loads(reason))
        assert check.poll() == (True, expected)
    finally:
        check.close()


def test_resume_requires_consecutive_successes_and_respects_override():
    policy = recorder.YieldPolicy(3)
    clear, busy = recorder.Decision(False), recorder.Decision(True)
    assert policy.decide(None) is None and not policy.suspended
    assert policy.decide(busy) == "suspend_mic"
    policy.confirm(True, "busy")
    for interruption in [None, busy]:
        assert [policy.decide(item) for item in (clear, clear, interruption)] == [None] * 3
        assert policy.suspended and policy.reason == "busy"
    assert [policy.decide(clear) for _ in range(3)] == [None, None, "resume"]
    policy.confirm(False)
    policy.override = True
    for answer in (busy, None, busy, clear):
        assert policy.decide(answer) is None
    assert policy.decide(busy) == "suspend_mic"


@pytest.mark.parametrize(
    "script",
    [
        "print('{\"yield\":1}')",
        'print("invalid")',
        'print("x" * 5000)',
        "print('{\"yield\":true}');exit(2)",
        "import time; time.sleep(10)",
    ],
)
def test_failed_checks_do_not_change_mic_or_confirm_resume(script, monkeypatch):
    from mika import record_control
    from mika.config import Record

    monkeypatch.setattr(record_control, "CHECK_TIMEOUT", 0.4)
    control = recorder._Control(Record(yield_check_command=[sys.executable, "-c", script]))
    control.policy.clear_count = 2
    start = time.monotonic()
    try:
        while True:
            assert control.check_yield() is None
            if not control.check:
                break
            time.sleep(0.01)
        assert time.monotonic() - start < 3
        assert not control.policy.suspended and control.policy.clear_count == 0
    finally:
        control.cancel_check()


@pytest.mark.parametrize("change", ["0", "30", "invalid", "moved"])
def test_daily_retention_reloads_settings_before_deleting(change, monkeypatch, capsys, tmp_path):
    config = _new_store()
    config.config_path.parent.mkdir(parents=True)
    config.config_path.write_text("audio_retention_days = 10")
    config = load_config()
    session = recorder._Session(config, 1, config.audio_dir, expect=(_store_id(config), 0))
    if change == "moved":
        monkeypatch.setenv("MIKA_DATA_DIR", str(tmp_path / "other"))
    else:
        config.config_path.write_text(f"audio_retention_days = {change}")
    calls = []
    for name in ("expire_audio", "sweep_session_dirs"):
        monkeypatch.setattr(
            recorder.retention,
            name,
            lambda conn, path, days, now, name=name: calls.append((name, path, days)),
        )
    recorder._daily_retention(session)
    if change == "30":
        assert calls == [
            (name, config.audio_dir, 30) for name in ("expire_audio", "sweep_session_dirs")
        ]
    else:
        assert not calls
    if change in ("invalid", "moved"):
        assert "skipping daily audio retention" in capsys.readouterr().err


def test_daily_rollover_restarts_capture_and_runs_retention_once(helper, monkeypatch):
    from datetime import datetime, timedelta

    config = _new_store()
    config.config_path.parent.mkdir(parents=True)
    config.config_path.write_text("audio_retention_days = 10\n[record]\ndaily_split_hour = 3\n")
    now = datetime.now()
    split = recorder.DailySplit(3)
    assert not split.due(now)
    assert split.due(now + timedelta(days=1))
    assert not split.due(now) and not split.due(now + timedelta(days=1))
    assert not recorder.DailySplit(None).due(now + timedelta(days=2))
    seen = []
    original = recorder.retention.expire_audio

    def expire(conn, audio_dir, days, when):
        seen.append(
            (
                days,
                conn.execute("SELECT count(*) FROM sessions WHERE ended_at IS NOT NULL").fetchone()[
                    0
                ],
            )
        )
        return original(conn, audio_dir, days, when)

    class Clock:
        @staticmethod
        def now():
            return now + timedelta(days=1)

    monkeypatch.setattr(recorder, "datetime", Clock)
    monkeypatch.setattr(recorder.retention, "expire_audio", expire)
    args = [
        "record",
        "--helper",
        str(helper),
        "--duration",
        "1.5",
        "--no-transcribe",
        "--source",
        "both",
        "--mic-suspended",
    ]
    assert cli.main(args) == 0
    assert seen == [(10, 1)]
    assert rows("SELECT ended_at IS NOT NULL FROM sessions") == [(1,), (1,)]
    assert rows("SELECT count(DISTINCT session_id) FROM recordings") == [(2,)]
    assert rows("PRAGMA user_version") == [(6,)]


def _event(child, kind, **expected):
    line = child.stdout.readline()
    assert line, child.stderr.read() if child.poll() is not None else "event stream closed"
    event = json.loads(line)
    assert event["event"] == kind and event["v"] == 1, event
    assert expected.items() <= event.items(), event
    return event


def test_managed_control_with_mixed_ownership_and_second_writer(managed, tmp_path, capsys):
    config = load_config()
    external = ingest.start(config, 10)
    args = [*managed, "--source", "both", "--duration", "8"]
    env = _subprocess_env(tmp_path, FAKE_RECORDER_MODE="control", FAKE_RECORDER_SEGMENTS="0")
    with subprocess.Popen(
        args, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as child:
        try:
            first = _event(child, "starting")["session_id"]
            _event(child, "ready")
            _event(child, "mic_state", state="active")
            assert cli.main(["status", "--json"]) == 0
            status = json.loads(capsys.readouterr().out)
            assert status["recording"]["state"] == "recording"
            assert status["active_sessions"] == 2 and status["external_active_sessions"] == 1
            assert not status["local_recording_allowed"]
            for extra in ([], ["--managed"]):
                rival = subprocess.run(
                    [*managed[:4], *extra, *managed[5:], "--duration", "0.1"],
                    env=env,
                    capture_output=True,
                    timeout=4,
                )
                assert rival.returncode == 1 and b"already open" in rival.stderr
            child.stdin.write(b'{"v":2,"cmd":"stop"}\n{"v":1,"cmd":"suspend_')
            child.stdin.flush()
            child.stdin.write(b'mic","request_id":"a","reason":"busy"}\n')
            child.stdin.flush()
            _event(child, "mic_state", request_id="a", state="suspended", yield_reason="busy")
            assert cli.main(["status", "--json"]) == 0
            state = json.loads(capsys.readouterr().out)["recording"]
            assert state["mic_suspended"] and state["yield_reason"] == "busy"
            child.stdin.write(b'{"cmd":"override_yield","request_id":"b"}\n')
            child.stdin.flush()
            _event(child, "capture_ended", session_id=first, restarting=True)
            second = _event(child, "starting")["session_id"]
            assert first != second
            _event(child, "ready", session_id=second)
            _event(child, "mic_state", request_id="b", state="active", yield_reason=None)
            child.stdin.write(b'{"cmd":"stop"}\n')
            child.stdin.flush()
            _event(child, "capture_ended", session_id=second)
            child.wait(timeout=5)
        finally:
            _, err = child.communicate(timeout=6)
    assert child.returncode == 0, err
    assert rows("SELECT id FROM sessions WHERE ended_at IS NULL") == [(external,)]
    assert rows("SELECT DISTINCT session_id FROM recordings ORDER BY session_id") == [
        (first,),
        (second,),
    ]


def test_managed_yield_hook_starts_suspended_then_restarts_after_three_checks(managed, tmp_path):
    path = load_config().config_path
    path.parent.mkdir(parents=True)
    counter = tmp_path / "count"
    script = (
        f"from pathlib import Path; import json; p=Path({str(counter)!r}); "
        "n=int(p.read_text())+1 if p.exists() else 1; p.write_text(str(n)); "
        "print(json.dumps({'yield':n==1, 'reason':'busy'}))"
    )
    command = json.dumps([sys.executable, "-c", script])
    path.write_text(f"[record]\nyield_check_command={command}\nyield_poll_seconds=1\n")
    env = _subprocess_env(tmp_path, FAKE_RECORDER_MODE="control", FAKE_RECORDER_SEGMENTS="0")
    with subprocess.Popen(
        [*managed, "--source", "both", "--duration", "10"],
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        try:
            _event(child, "starting")
            _event(child, "ready")
            _event(child, "mic_state", state="suspended", yield_reason="busy")
            _event(child, "capture_ended", restarting=True)
            assert counter.read_text() == "4"
            _event(child, "starting")
            _event(child, "ready")
            _event(child, "mic_state", state="active")
        finally:
            _, err = child.communicate(timeout=6)
    assert child.returncode == 0, err
    assert rows("SELECT ended_at IS NOT NULL FROM sessions") == [(1,), (1,)]


@pytest.mark.parametrize("when", ["probe", "open"])
def test_override_keeps_system_when_microphone_unavailable(managed, helper, tmp_path, capsys, when):
    if when == "probe":
        helper.write_text(helper.read_text().replace("inputs=[], mic=mic", "inputs=[], mic=None"))
    else:
        helper.write_text(
            helper.read_text().replace(
                '    if mode == "early_exit":',
                """    if not suspended:
        emit(dict(v=1, event="mic_state", state="failed", request_id=None))
        emit(dict(event="error", message="mic unavailable"))
        return 1
    if mode == "early_exit":""",
            )
        )
    env = _subprocess_env(tmp_path, FAKE_RECORDER_SEGMENTS="0")
    args = [*managed, "--source", "both", "--mic-suspended", "--duration", "8"]
    with subprocess.Popen(
        args, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as child:
        try:
            first = _event(child, "starting")["session_id"]
            _event(child, "ready")
            _event(child, "mic_state", state="suspended")
            child.stdin.write(b'{"cmd":"override_yield","request_id":"resume"}\n')
            child.stdin.flush()
            if when == "open":
                _event(child, "capture_ended", restarting=True)
                _event(child, "starting")
            _event(child, "mic_state", state="failed", request_id="resume")
            if when == "probe":
                _event(child, "warning", code="mic_unavailable")
            else:
                _event(child, "capture_ended", restarting=True)
                _event(child, "starting")
                _event(child, "ready")
                _event(child, "mic_state", state="suspended", yield_reason="mic_unavailable")
            assert cli.main(["status", "--json"]) == 0
            state = json.loads(capsys.readouterr().out)["recording"]
            assert state["state"] == "recording" and state["mic_suspended"]
            assert (state["session_id"] == first) == (when == "probe")
        finally:
            _, err = child.communicate(timeout=6)
    assert child.returncode == 0, err
    assert not rows("SELECT id FROM sessions WHERE ended_at IS NULL")
    assert any(track == "system" for track, _, _ in recordings())


@pytest.mark.skipif(
    not (ROOT / "recorder/.build/release/mika-recorder").is_file(),
    reason="the Swift recorder is not built",
)
def test_managed_real_helper_synthetic_auto_yield_and_manual_override(tmp_path, capsys):
    import wave

    config = _new_store()
    config.config_path.parent.mkdir(parents=True, exist_ok=True)
    marker = tmp_path / "should-yield"
    script = (
        f"import json,pathlib; print(json.dumps({{'yield':pathlib.Path({str(marker)!r}).exists(),"
        "'reason':'playing'}))"
    )
    command = json.dumps([sys.executable, "-c", script])
    config.config_path.write_text(
        f"[record]\nyield_check_command={command}\nyield_poll_seconds=1\n"
    )
    args = [
        sys.executable,
        "-m",
        "mika",
        "record",
        "--source",
        "both",
        "--synthetic",
        "sine",
        "--managed",
        "--duration",
        "9",
        "--no-transcribe",
        "--helper",
        str(ROOT / "recorder/.build/release/mika-recorder"),
    ]
    with subprocess.Popen(
        args,
        env=_subprocess_env(tmp_path),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    ) as child:
        try:
            first = _event(child, "starting")["session_id"]
            _event(child, "ready")
            _event(child, "mic_state", state="active")
            marker.touch()
            _event(child, "mic_state", state="suspended", yield_reason="playing")
            time.sleep(0.25)
            child.stdin.write(b'{"cmd":"override_yield","request_id":"take"}\n')
            child.stdin.flush()
            _event(child, "capture_ended", restarting=True)
            second = _event(child, "starting")["session_id"]
            _event(child, "ready")
            _event(child, "mic_state", state="active", request_id="take")
            time.sleep(1.6)
            assert cli.main(["status", "--json"]) == 0
            state = json.loads(capsys.readouterr().out)["recording"]
            assert state["session_id"] == second and not state["mic_suspended"]
        finally:
            _, err = child.communicate(timeout=6)
    assert child.returncode == 0, err
    assert first != second
    for sid in (first, second):
        tracks = {}
        for track in ("mic", "system"):
            (file,) = (config.audio_dir / str(sid)).glob(f"{track}-*.wav")
            with wave.open(str(file), "rb") as wav:
                assert (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) == (16000, 1, 2)
                tracks[track] = wav.readframes(wav.getnframes())
        assert len(tracks["mic"]) == len(tracks["system"])
        assert any(tracks["mic"][:3200]) and any(tracks["system"][-3200:])
        assert any(tracks["mic"][-3200:]) == (sid == second)
