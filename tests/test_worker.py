import ctypes
import os
import signal
import sqlite3
import threading
import time

import pytest

from mika import asr_backend, cli, db, ingest, vector_snapshot, worker
from mika.config import load_config
from mika.transcription import Segment, TranscriptionWorker

TEXT = "青いノート"


class FakeAsr:
    def __init__(self, fail_on=()):
        self.calls = 0
        self.fail_on = fail_on

    def transcribe(self, pcm, sample_rate):
        self.calls += 1
        if self.calls in self.fail_on:
            raise RuntimeError("synthetic ASR failure")
        return [Segment(0, len(pcm) / (2 * sample_rate), TEXT)]


@pytest.fixture
def asr_model(tmp_path, monkeypatch):
    model = tmp_path / "asr-model"
    model.mkdir()
    monkeypatch.setenv("MIKA_ASR_MODEL_PATH", str(model))
    monkeypatch.setenv("MIKA_VAD_ENABLED", "false")
    return model


@pytest.fixture
def fake_worker(asr_model, monkeypatch):
    asr = FakeAsr()
    built = []

    def build(config, **kwargs):
        built.append(kwargs)
        return TranscriptionWorker(config, load_asr=lambda _: asr, **kwargs)

    monkeypatch.setattr(worker, "build_worker", build)
    asr.built = built
    return asr


@pytest.fixture
def enqueue(write_wav):
    def add(count=1, seconds=1):
        config = load_config()
        session_id = ingest.start(config, 100)
        for index in range(count):
            name = f"{session_id}/mic-{index}.wav"
            write_wav(config.audio_dir / name, seconds * 16_000)
            ingest.add(config, session_id, "mic", 100 + index, name)
        return session_id

    return add


def states():
    with db.open_db(load_config().db_path, read_only=True) as conn:
        return dict(conn.execute("SELECT state, COUNT(*) FROM chunks GROUP BY state"))


def test_once_transcribes_the_queue_then_exits(fake_worker, enqueue, capsys):
    enqueue(2)
    assert cli.main(["worker", "--once"]) == 0
    assert states() == {"done": 2}
    out = capsys.readouterr().out
    assert "Transcribing 2 pending chunks." in out
    assert "Transcribed 2 chunks; 0 failed." in out
    assert cli.main(["tail"]) == 0
    assert capsys.readouterr().out.count(TEXT) == 2


def test_once_reports_failed_chunks(fake_worker, enqueue, capsys):
    fake_worker.fail_on = (1,)
    enqueue(2)
    assert cli.main(["worker", "--once"]) == 1
    assert states() == {"failed": 1, "done": 1}
    captured = capsys.readouterr()
    assert "failed: synthetic ASR failure" in captured.err
    assert "Transcribed 1 chunk; 1 failed." in captured.out


def test_once_leaves_the_queue_to_a_running_worker(fake_worker, enqueue, capsys):
    enqueue()
    with db.service_lock(load_config().db_path) as acquired:
        assert acquired
        assert cli.main(["worker", "--once"]) == 0
    assert "Another Mika worker is already running" in capsys.readouterr().out
    assert fake_worker.calls == 0
    assert states() == {"pending": 1}


def test_once_waits_for_a_chunk_lock_held_by_index(fake_worker, enqueue):
    enqueue()
    path = load_config().db_path
    held, release = threading.Event(), threading.Event()

    def hold():
        with db.worker_lock(path) as acquired:
            assert acquired
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(5)
    threading.Timer(0.3, release.set).start()
    config = load_config()
    transcriber = worker.build_worker(config)
    assert worker.run(config, transcriber, once=True, poll_seconds=0.05) == 0
    holder.join(5)
    assert states() == {"done": 1}


def test_resident_worker_stops_on_signal(fake_worker, enqueue, capsys):
    enqueue()

    def stop_when_done():
        deadline = time.monotonic() + 10
        while states() != {"done": 1} and time.monotonic() < deadline:
            time.sleep(0.02)
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=stop_when_done, daemon=True).start()
    config = load_config()
    before = signal.getsignal(signal.SIGTERM)
    assert worker.run(config, worker.build_worker(config), once=False, poll_seconds=0.05) == 0
    captured = capsys.readouterr()
    assert "Mika worker is running" in captured.out
    assert "Stopping after the current chunk" in captured.err
    assert signal.getsignal(signal.SIGTERM) is before


def test_resident_worker_waits_for_another_worker(fake_worker, enqueue, capsys):
    enqueue()
    config = load_config()
    path = config.db_path
    held, release = threading.Event(), threading.Event()

    def hold():
        with db.service_lock(path) as acquired:
            assert acquired
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(5)

    def later():
        time.sleep(0.3)
        assert states() == {"pending": 1}
        release.set()
        deadline = time.monotonic() + 10
        while states() != {"done": 1} and time.monotonic() < deadline:
            time.sleep(0.02)
        os.kill(os.getpid(), signal.SIGINT)

    threading.Thread(target=later, daemon=True).start()
    assert worker.run(config, worker.build_worker(config), once=False, poll_seconds=0.05) == 0
    holder.join(5)
    assert "waiting for it to stop" in capsys.readouterr().out


def test_model_load_error_stops_the_worker_and_requeues(asr_model, enqueue, monkeypatch, capsys):
    def build(config, **_):
        def load(_path):
            raise asr_backend.AsrUnavailableError("synthetic load failure")

        return TranscriptionWorker(config, load_asr=load)

    monkeypatch.setattr(worker, "build_worker", build)
    enqueue()
    assert cli.main(["worker"]) == 1
    assert "transcription stopped: synthetic load failure" in capsys.readouterr().err
    assert states() == {"pending": 1}


def test_worker_embeds_new_segments_and_writes_the_snapshot(
    fake_worker, enqueue, monkeypatch, capsys
):
    class Embedder:
        def embed(self, text):
            return (1.0, 0.0)

    monkeypatch.setattr(cli, "_embedding_loader", lambda _search: (lambda _: Embedder(), "fake"))
    enqueue()
    assert cli.main(["worker", "--once"]) == 0
    assert fake_worker.built == [
        {"load_embedder": fake_worker.built[0]["load_embedder"], "embedding_model": "fake"}
    ]
    config = load_config()
    with db.open_db(config.db_path, read_only=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM segment_embeddings").fetchone()[0] == 1
    assert vector_snapshot.read_header(vector_snapshot.data_dir_for(config.db_path), "fake")


def test_worker_requires_setup(capsys):
    assert cli.main(["worker", "--once"]) == 1
    assert "Not set up" in capsys.readouterr().err


def test_worker_explains_missing_asr_setup(enqueue, capsys, monkeypatch):
    enqueue()
    monkeypatch.setattr(asr_backend, "missing_modules", lambda names: [])
    assert cli.main(["worker", "--once"]) == 1
    err = capsys.readouterr().err
    assert "asr.model_path is not set" in err
    assert 'model_path = "/path/to/Qwen3-ASR-1.7B-8bit"' in err
    assert "Mika never downloads models" in err
    assert states() == {"pending": 1}


def _valid_asr_dir(path):
    path.mkdir()
    for name in asr_backend.ASR_REQUIRED_FILES:
        (path / name).write_text("{}")
    (path / "model.safetensors").write_bytes(b"")
    return path


def test_build_worker_checks_extra_models_and_vad(tmp_path, monkeypatch):
    monkeypatch.setattr(asr_backend, "missing_modules", lambda names: ["mlx_qwen3_asr"])
    with pytest.raises(worker.AsrSetupError, match="asr extra is missing .mlx_qwen3_asr."):
        worker.build_worker(load_config())
    monkeypatch.setattr(asr_backend, "missing_modules", lambda names: [])
    monkeypatch.setenv("MIKA_ASR_MODEL_PATH", str(tmp_path / "org/model"))
    with pytest.raises(worker.AsrSetupError, match="never remote model IDs"):
        worker.build_worker(load_config())
    model = _valid_asr_dir(tmp_path / "asr")
    monkeypatch.setenv("MIKA_ASR_MODEL_PATH", str(model))
    with pytest.raises(worker.AsrSetupError, match="vad.model_path is not set"):
        worker.build_worker(load_config())
    monkeypatch.setenv("MIKA_VAD_MODEL_PATH", str(tmp_path / "missing.onnx"))
    with pytest.raises(worker.AsrSetupError, match="VAD model file does not exist"):
        worker.build_worker(load_config())
    vad = tmp_path / "silero.onnx"
    vad.write_bytes(b"onnx")
    monkeypatch.setenv("MIKA_VAD_MODEL_PATH", str(vad))
    built = worker.build_worker(load_config())
    assert isinstance(built, TranscriptionWorker)
    assert built._vad_model_path == vad.resolve()
    monkeypatch.setenv("MIKA_VAD_ENABLED", "false")
    assert worker.build_worker(load_config())._vad_model_path is None


def test_retry_failed_requeues_failed_chunks(fake_worker, enqueue, capsys):
    fake_worker.fail_on = (1, 2)
    enqueue(2)
    assert cli.main(["worker", "--once"]) == 1
    assert states() == {"failed": 2}
    assert "run 'mika worker --retry-failed'" in capsys.readouterr().err
    # Without the flag, failed chunks stay failed.
    assert cli.main(["worker", "--once"]) == 0
    assert states() == {"failed": 2}
    assert cli.main(["worker", "--once", "--retry-failed"]) == 0
    assert states() == {"done": 2}
    out = capsys.readouterr().out
    assert "Requeued 2 failed chunks." in out
    assert "Transcribed 2 chunks; 0 failed." in out


def test_retry_failed_skips_recordings_whose_audio_expired(fake_worker, enqueue):
    fake_worker.fail_on = (1,)
    enqueue()
    assert cli.main(["worker", "--once"]) == 1
    with db.open_db(load_config().db_path) as conn, conn:
        conn.execute("UPDATE recordings SET deleted_at=1")
    assert worker.requeue_failed(load_config()) == 0
    assert states() == {"failed": 1}


class _RaisingWorker:
    def __init__(self, errors):
        self.errors = list(errors)
        self.calls = 0

    def run_once(self):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return None

    def publish_snapshot(self):
        pass


def _sqlite_error(message, code):
    exc = sqlite3.OperationalError(message)
    exc.sqlite_errorcode = code
    return exc


def test_only_busy_or_locked_database_errors_are_retried(enqueue):
    enqueue()
    config = load_config()
    reports = []
    for error in (
        _sqlite_error("no such table: chunks", sqlite3.SQLITE_ERROR),
        _sqlite_error("database or disk is full", sqlite3.SQLITE_FULL),
        sqlite3.DatabaseError("file is not a database"),
    ):
        failing = _RaisingWorker([error])
        summary = worker.process_queue(
            failing,
            config,
            stop=threading.Event(),
            until_empty=lambda: True,
            poll_seconds=0.01,
            report=reports.append,
        )
        assert failing.calls == 1
        assert summary.error == f"database error: {error}"


def test_busy_database_is_retried_until_stopped(enqueue):
    enqueue()
    stop = threading.Event()
    busy = _RaisingWorker([_sqlite_error("database is locked", sqlite3.SQLITE_BUSY)] * 1000)
    threading.Timer(0.3, stop.set).start()
    reports = []
    summary = worker.process_queue(
        busy,
        load_config(),
        stop=stop,
        until_empty=lambda: True,
        poll_seconds=0.01,
        report=reports.append,
    )
    assert summary.error is None and busy.calls > 3
    assert reports == ["database busy (database is locked); retrying"]


def test_worker_once_migrates_an_old_store_first(fake_worker, tmp_path, capsys):
    from legacy_db import create_v4_database

    path, *_ = create_v4_database(tmp_path)
    config = load_config()
    config.db_path.parent.mkdir(parents=True)
    os.replace(path, config.db_path)
    config = load_config()
    transcriber = worker.build_worker(config)
    # The pending count opened the store read-only and failed on the version check before.
    assert worker.run(config, transcriber, once=True, poll_seconds=0.01) == 0
    assert "Transcribing 0 pending chunks." in capsys.readouterr().out
    with db.open_db(config.db_path, read_only=True) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == db.SCHEMA_VERSION


def test_finite_runs_leave_an_up_to_date_vector_snapshot(fake_worker, enqueue, monkeypatch):
    class Embedder:
        def embed(self, text):
            return (1.0, float(len(text)))

    monkeypatch.setattr(cli, "_embedding_loader", lambda _search: (lambda _: Embedder(), "fake"))
    enqueue(3)
    assert cli.main(["worker", "--once"]) == 0
    config = load_config()
    with db.open_db(config.db_path, read_only=True) as conn:
        state = db.read_index_state(conn)
        assert conn.execute("SELECT COUNT(*) FROM segment_embeddings").fetchone()[0] == 3
    header = vector_snapshot.read_header(vector_snapshot.data_dir_for(config.db_path), "fake")
    assert header == state


@pytest.fixture
def sighup_default(monkeypatch):
    """Deliver SIGHUP normally, even when pytest itself was started with it ignored (nohup)."""
    previous = signal.signal(signal.SIGHUP, signal.SIG_DFL)
    yield
    signal.signal(signal.SIGHUP, previous)


def test_sighup_stops_the_worker_like_sigterm(
    fake_worker, enqueue, capsys, sighup_default, monkeypatch
):
    enqueue()
    real_say = worker._say

    def say(message, **kwargs):
        real_say(message, **kwargs)
        if message.startswith("Stopping after the current chunk"):
            # zsh sends SIGHUP twice when the terminal closes; the second must not interrupt.
            # Sent from the first one's handling, so the worker's handlers are still in place.
            os.kill(os.getpid(), signal.SIGHUP)

    def hang_up_when_done():
        deadline = time.monotonic() + 10
        while states() != {"done": 1} and time.monotonic() < deadline:
            time.sleep(0.02)
        os.kill(os.getpid(), signal.SIGHUP)

    monkeypatch.setattr(worker, "_say", say)
    threading.Thread(target=hang_up_when_done, daemon=True).start()
    config = load_config()
    assert worker.run(config, worker.build_worker(config), once=False, poll_seconds=0.05) == 0
    assert "Stopping after the current chunk" in capsys.readouterr().err
    assert signal.getsignal(signal.SIGHUP) is signal.SIG_DFL


def test_only_sigint_and_sigterm_move_to_the_next_stage(sighup_default):
    calls = []
    with worker.handle_signals(lambda signum, count: calls.append((signum, count))):
        for signum in (signal.SIGHUP, signal.SIGHUP, signal.SIGINT, signal.SIGHUP, signal.SIGTERM):
            os.kill(os.getpid(), signum)
            time.sleep(0.01)
    assert calls == [(signal.SIGHUP, 1), (signal.SIGINT, 2), (signal.SIGTERM, 3)]
    assert signal.getsignal(signal.SIGHUP) is signal.SIG_DFL


def test_an_ignored_sighup_stays_ignored(monkeypatch):
    """nohup mika worker & keeps running after the terminal closes."""
    previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
    try:
        calls = []
        with worker.handle_signals(lambda signum, count: calls.append(signum)):
            assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
            os.kill(os.getpid(), signal.SIGHUP)
            time.sleep(0.01)
            assert signal.getsignal(signal.SIGINT) is not signal.default_int_handler
        assert calls == []
        assert signal.getsignal(signal.SIGHUP) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGHUP, previous)


def test_once_processes_chunks_queued_while_it_writes_the_snapshot(
    fake_worker, enqueue, monkeypatch
):
    """A recording that left its chunks to this worker after its last look is not stranded."""
    enqueue()
    real_publish = TranscriptionWorker.publish_snapshot
    queued = []

    def publish(self):
        if not queued:
            queued.append(enqueue())
        return real_publish(self)

    monkeypatch.setattr(TranscriptionWorker, "publish_snapshot", publish)
    config = load_config()
    assert worker.run(config, worker.build_worker(config), once=True, poll_seconds=0.01) == 0
    assert states() == {"done": 2}
    assert db.service_state(config.db_path) == db.SERVICE_CLOSING


def test_once_takes_over_from_a_worker_that_is_closing(fake_worker, enqueue, capsys):
    enqueue()
    config = load_config()
    held, release = threading.Event(), threading.Event()

    def hold():
        with db.service_lock(config.db_path) as acquired:
            assert acquired
            assert db.service_state(config.db_path) == db.SERVICE_RUNNING
            db.set_service_state(config.db_path, db.SERVICE_CLOSING)
            held.set()
            release.wait(10)

    holder = threading.Thread(target=hold)
    holder.start()
    held.wait(5)
    threading.Timer(0.3, release.set).start()
    assert worker.run(config, worker.build_worker(config), once=True, poll_seconds=0.01) == 0
    holder.join(5)
    assert states() == {"done": 1}
    assert "already running" not in capsys.readouterr().out


def test_once_reports_a_snapshot_it_could_not_write(fake_worker, enqueue, monkeypatch, capsys):
    class Embedder:
        def embed(self, text):
            return (1.0, float(len(text)))

    monkeypatch.setattr(cli, "_embedding_loader", lambda _search: (lambda _: Embedder(), "fake"))
    monkeypatch.setattr(worker, "SNAPSHOT_RETRY_SECONDS", 0.3)
    monkeypatch.setattr(TranscriptionWorker, "publish_snapshot", lambda self: False)
    enqueue()
    assert cli.main(["worker", "--once"]) == 0
    assert states() == {"done": 1}
    assert "did not update the vector snapshot" in capsys.readouterr().err


def test_worker_recovers_an_interrupted_recording_first(fake_worker, write_wav, capsys):
    from mika import recorder

    config = load_config()
    with db.open_db(config.db_path):
        pass
    config.audio_dir.mkdir()
    session_id, fd, _, _ = recorder._create_session(config)
    started_ms = int(time.time() * 1000) + 500
    write_wav(config.audio_dir / str(session_id) / f"mic-{started_ms}-000001.wav", 16_000)
    os.close(fd)  # the recording process died
    assert cli.main(["worker", "--once"]) == 0
    assert states() == {"done": 1}
    with db.open_db(config.db_path, read_only=True) as conn:
        (ended_at,) = conn.execute("SELECT ended_at FROM sessions").fetchone()
    assert ended_at == pytest.approx(started_ms / 1000 + 1)
    assert f"recovered session {session_id}" in capsys.readouterr().err


def test_stop_signal_marks_the_lock_closing_while_a_model_call_runs(
    asr_model, enqueue, monkeypatch, capsys, tmp_path
):
    """Python runs signal handlers only between bytecodes; the closing mark must not wait for
    a model call that keeps the main thread in C code."""
    enqueue(count=2)
    config = load_config()
    release = tmp_path / "release"
    said = []
    real_say = worker._say

    def say(message, **kwargs):
        said.append(message)
        real_say(message, **kwargs)

    class CBlockingAsr:
        def transcribe(self, pcm, sample_rate):
            # system() waits for the shell in C. The shell sends SIGTERM while this thread
            # is inside that call, then waits until the test lets it finish.
            script = f'kill -TERM {os.getpid()}; while [ ! -e "{release}" ]; do sleep 0.01; done'
            assert ctypes.CDLL(None).system(script.encode()) == 0
            return [Segment(0, len(pcm) / (2 * sample_rate), TEXT)]

    def build(config, **kwargs):
        return TranscriptionWorker(config, load_asr=lambda _: CBlockingAsr(), **kwargs)

    monkeypatch.setattr(worker, "build_worker", build)
    monkeypatch.setattr(worker, "_say", say)
    seen = []

    def watch():
        try:
            deadline = time.monotonic() + 10
            while db.service_state(config.db_path) != db.SERVICE_CLOSING:
                if time.monotonic() >= deadline:
                    return
                time.sleep(0.01)
            with db.service_lock(config.db_path) as acquired:
                # Marked closing while the call still runs: the lock is held, and the Python
                # handler (which says "Stopping") has not run yet.
                seen.append((acquired, any(m.startswith("Stopping") for m in said)))
        finally:
            release.touch()

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    try:
        assert worker.run(config, worker.build_worker(config), once=True, poll_seconds=0.01) == 0
    finally:
        release.touch()
        thread.join(20)
    assert seen == [(False, False)]
    assert states() == {"done": 1, "pending": 1}
    captured = capsys.readouterr()
    assert "1 chunk is still waiting; run 'mika worker'" in captured.out


def test_once_does_not_leave_its_chunks_to_a_worker_that_is_stopping(
    fake_worker, enqueue, monkeypatch, capsys
):
    enqueue()
    config = load_config()
    monkeypatch.setattr(worker, "TAKEOVER_SECONDS", 0.2)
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
        assert worker.run(config, worker.build_worker(config), once=True, poll_seconds=0.01) == 1
    finally:
        release.set()
        holder.join(5)
    assert states() == {"pending": 1}
    err = capsys.readouterr().err
    assert "another Mika worker holds the transcription lock and did not release it in time" in err
    assert "1 chunk is still waiting in the queue" in err


def test_once_waits_for_a_holder_whose_state_cannot_be_read(
    fake_worker, enqueue, monkeypatch, capsys
):
    enqueue()
    config = load_config()
    monkeypatch.setattr(worker, "TAKEOVER_SECONDS", 0.2)
    monkeypatch.setattr(db, "service_state", lambda _path: "")  # the read fails
    held, release = threading.Event(), threading.Event()

    def hold():
        with db.service_lock(config.db_path) as acquired:
            assert acquired
            held.set()
            release.wait(20)

    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(5)
    try:
        assert worker.run(config, worker.build_worker(config), once=True, poll_seconds=0.01) == 1
    finally:
        release.set()
        holder.join(5)
    assert states() == {"pending": 1}
    assert "its state cannot be read" in capsys.readouterr().err
    # Released in time: the finite run takes over and transcribes.
    monkeypatch.setattr(worker, "TAKEOVER_SECONDS", 10.0)
    held.clear()
    release.clear()
    holder = threading.Thread(target=hold)
    holder.start()
    assert held.wait(5)
    threading.Timer(0.2, release.set).start()
    try:
        assert worker.run(config, worker.build_worker(config), once=True, poll_seconds=0.01) == 0
    finally:
        release.set()
        holder.join(5)
    assert states() == {"done": 1}


def test_a_stop_before_holding_marks_the_lock_closing(tmp_path):
    """The stop lands after service_lock() wrote running but before holding(): close_now()
    finds nothing held, so holding() writes closing on its way in."""
    config = load_config()
    with db.open_db(config.db_path):
        pass
    stop = threading.Event()
    hold = worker.ServiceHold(config.db_path, stop)
    with db.service_lock(config.db_path) as acquired:
        assert acquired
        assert db.service_state(config.db_path) == db.SERVICE_RUNNING
        stop.set()
        hold.close_now()  # nothing held yet: no effect
        assert db.service_state(config.db_path) == db.SERVICE_RUNNING
        with hold.holding():
            assert db.service_state(config.db_path) == db.SERVICE_CLOSING


def test_a_stopped_run_never_takes_the_service_lock(monkeypatch):
    config = load_config()
    with db.open_db(config.db_path):
        pass
    stop = threading.Event()
    stop.set()
    taken = []
    real_lock = db.service_lock

    def service_lock(path):
        taken.append(path)
        return real_lock(path)

    monkeypatch.setattr(db, "service_lock", service_lock)
    for wait in (False, True):
        with worker.hold_service_lock(config.db_path, wait=wait, stop=stop) as acquired:
            assert not acquired
    assert taken == []


def test_running_is_said_only_once_a_stop_can_reach_the_worker(
    fake_worker, enqueue, monkeypatch, capsys
):
    """A SIGTERM right after the lock is taken: until holding() is in place the lock reads
    closing, so a finite run never leaves its chunks to this worker (which then stops)."""
    enqueue()
    config = load_config()
    seen = []
    real_holding = worker.ServiceHold.holding

    def holding(self):
        seen.append(worker.holder_is_running(config.db_path))
        self.stop.set()  # the signal lands here
        self.close_now()
        return real_holding(self)

    monkeypatch.setattr(worker.ServiceHold, "holding", holding)
    assert worker.run(config, worker.build_worker(config), once=True, poll_seconds=0.01) == 0
    assert seen == [False]
    assert db.service_state(config.db_path) == db.SERVICE_CLOSING
    assert states() == {"pending": 1}


def test_holding_says_running_unless_stopped():
    config = load_config()
    with db.open_db(config.db_path):
        pass
    stop = threading.Event()
    hold = worker.ServiceHold(config.db_path, stop)
    with db.service_lock(config.db_path, state=db.SERVICE_CLOSING) as acquired:
        assert acquired
        assert db.service_state(config.db_path) == db.SERVICE_CLOSING
        with hold.holding():
            assert db.service_state(config.db_path) == db.SERVICE_RUNNING
            stop.set()
            hold.close_now()
            assert db.service_state(config.db_path) == db.SERVICE_CLOSING


def test_once_succeeds_when_a_stuck_holder_left_nothing_queued(fake_worker, monkeypatch, capsys):
    config = load_config()
    with db.open_db(config.db_path):
        pass
    monkeypatch.setattr(worker, "TAKEOVER_SECONDS", 0.2)
    with db.service_lock(config.db_path) as acquired:
        assert acquired
        db.set_service_state(config.db_path, db.SERVICE_CLOSING)
        assert worker.run(config, worker.build_worker(config), once=True) == 0
    captured = capsys.readouterr()
    assert "no chunks are waiting" in captured.out
    assert "did not release it in time" not in captured.err


@pytest.mark.parametrize("running", [True, False])
def test_once_acts_on_what_the_lock_wait_decided(
    fake_worker, enqueue, monkeypatch, capsys, running
):
    """The holder's state flips right after the wait decided: the run must act on that
    decision, not read the state again (which turned a delegation into an unwaited failure,
    or an expired wait into a delegation)."""
    from contextlib import contextmanager

    enqueue()
    config = load_config()
    monkeypatch.setattr(worker, "TAKEOVER_SECONDS", 0.2)
    decided = threading.Event()
    real_hold = worker.hold_service_lock

    @contextmanager
    def hold_service_lock(*args, **kwargs):
        with real_hold(*args, **kwargs) as outcome:
            decided.set()
            yield outcome

    monkeypatch.setattr(worker, "hold_service_lock", hold_service_lock)
    monkeypatch.setattr(worker, "holder_is_running", lambda _path: running != decided.is_set())
    with db.service_lock(config.db_path) as acquired:
        assert acquired
        code = worker.run(config, worker.build_worker(config), once=True, poll_seconds=0.01)
    captured = capsys.readouterr()
    if running:
        assert code == 0
        assert "already running and will process the queue" in captured.out
        assert "did not release it in time" not in captured.err
    else:
        assert code == 1
        assert "did not release it in time" in captured.err
        assert "1 chunk is still waiting in the queue" in captured.err
        assert "already running" not in captured.out
    assert states() == {"pending": 1}
