import errno
import json
import math
import os
import sqlite3
from dataclasses import replace

import pytest

from mika import db, ingest
from mika.config import Asr, Vad, load_config
from mika.retention import expire_audio, sweep_session_dirs, unknown_session_dirs
from mika.transcription import TranscriptionWorker

_START = 100
_DURATION = 2
_EXPIRY = _START + _DURATION + 86_400


@pytest.fixture
def config(tmp_path):
    model = tmp_path / "fake-model"
    model.touch()
    return replace(
        load_config(),
        asr=Asr(model_path=str(model)),
        vad=Vad(enabled=False),
        audio_retention_days=1,
    )


@pytest.fixture
def recording(config, write_wav):
    return _done_recording(config, write_wav)


def _done_recording(config, write_wav):
    session = ingest.start(config, _START)
    relative = f"{session}/nested/mic.wav"
    source = write_wav(config.audio_dir / relative, _DURATION * 16_000)
    recording_id = ingest.add(config, session, "mic", _START, relative)
    with db.open_db(config.db_path) as conn, conn:
        chunk = conn.execute(
            "SELECT id FROM chunks WHERE recording_id=?", (recording_id,)
        ).fetchone()
        assert db.update_chunk_state(conn, chunk["id"], "pending", "processing")
        db.add_segment(conn, chunk["id"], 0, 1, "青いノートの文字起こし")
        assert db.update_chunk_state(conn, chunk["id"], "processing", "done")
    return session, recording_id, source


def deleted_at(config, recording_id):
    with db.open_db(config.db_path, read_only=True) as conn:
        return db.get_recording(conn, recording_id)["deleted_at"]


def unexpected_model_load(_):
    pytest.fail("retention runs without model inference")


def test_worker_expires_at_wav_end_plus_retention_and_preserves_search(config, recording):
    session, recording_id, source = recording
    ingest.end(config, session, _START + 50)
    now = math.nextafter(_EXPIRY, -math.inf)
    worker = TranscriptionWorker(config, load_asr=unexpected_model_load, wall_clock=lambda: now)
    assert worker.run_once() is None
    assert source.is_file()
    assert deleted_at(config, recording_id) is None

    now = _EXPIRY
    assert worker.run_once() is None
    assert not source.exists()
    now += 1
    assert worker.run_once() is None
    with db.open_db(config.db_path, read_only=True) as conn:
        row = db.get_recording(conn, recording_id)
        assert row["deleted_at"] == _EXPIRY
        assert row["path"] == source.relative_to(config.audio_dir).as_posix()
        (hit,) = db.search_segments(conn, "青いノート")
        assert (hit["recording_id"], hit["text"]) == (recording_id, "青いノートの文字起こし")


@pytest.mark.parametrize("state", ["pending", "processing", "failed"])
@pytest.mark.parametrize("missing", [False, True])
def test_unfinished_chunk_blocks_deletion_and_missing_file_recovery(
    config, recording, state, missing
):
    session, recording_id, source = recording
    ingest.end(config, session, _START + _DURATION)
    if missing:
        source.unlink()
    with db.open_db(config.db_path) as conn:
        with conn:
            chunk = db.add_chunk(conn, recording_id, 1, 2)
            if state != "pending":
                assert db.update_chunk_state(conn, chunk, "pending", "processing")
            if state == "failed":
                assert db.update_chunk_state(conn, chunk, "processing", "failed")
        expire_audio(conn, config.audio_dir, 1, _EXPIRY)
    assert deleted_at(config, recording_id) is None
    assert source.exists() != missing


@pytest.mark.parametrize("closed", [False, True])
def test_zero_retention_and_open_sessions_are_skipped(config, recording, closed):
    session, recording_id, source = recording
    if closed:
        ingest.end(config, session, _START + _DURATION)
    with db.open_db(config.db_path) as conn:
        expire_audio(conn, config.audio_dir, 0 if closed else 1, _EXPIRY)
    assert source.is_file()
    assert deleted_at(config, recording_id) is None


@pytest.mark.parametrize(
    "unsafe_path",
    [
        "absolute",
        "traversal",
        "other-session",
        "file-link",
        "dangling-link",
        "nested-link",
        "audio-link",
        "session-link",
        "directory",
    ],
)
def test_unsafe_paths_are_neither_deleted_nor_marked(
    config, recording, tmp_path, write_wav, unsafe_path
):
    session, recording_id, source = recording
    ingest.end(config, session, _START + _DURATION)
    outside = write_wav(tmp_path / "outside" / "mic.wav", 16_000)
    relative = source.relative_to(config.audio_dir).as_posix()
    audio_dir = config.audio_dir
    if unsafe_path == "absolute":
        relative = str(outside)
    elif unsafe_path == "traversal":
        relative = f"{session}/../../outside/mic.wav"
    elif unsafe_path == "other-session":
        relative = "99/mic.wav"
        outside = write_wav(audio_dir / relative, 16_000)
    elif unsafe_path in ("file-link", "dangling-link"):
        source.unlink()
        target = outside if unsafe_path == "file-link" else outside.with_name("missing.wav")
        source.symlink_to(target)
    elif unsafe_path == "nested-link":
        source.unlink()
        source.parent.rmdir()
        source.parent.symlink_to(outside.parent, target_is_directory=True)
    elif unsafe_path == "session-link":
        session_dir = audio_dir / str(session)
        moved = tmp_path / "moved-session"
        session_dir.rename(moved)
        session_dir.symlink_to(moved, target_is_directory=True)
        outside = moved / source.relative_to(session_dir)
    elif unsafe_path == "audio-link":
        redirected = tmp_path / "other-audio"
        config.audio_dir.rename(redirected)
        config.audio_dir.symlink_to(redirected, target_is_directory=True)
        outside = redirected / relative
    else:
        source.unlink()
        source.mkdir()

    before = outside.read_bytes()
    with db.open_db(config.db_path) as conn:
        with conn:
            conn.execute("UPDATE recordings SET path=? WHERE id=?", (relative, recording_id))
        expire_audio(conn, audio_dir, 1, _EXPIRY)
    assert outside.read_bytes() == before
    assert deleted_at(config, recording_id) is None
    if unsafe_path == "dangling-link":
        assert source.is_symlink()


@pytest.mark.parametrize("nested_link", [False, True])
@pytest.mark.parametrize("link", ["data-dir", "ancestor"])
def test_data_dir_behind_symlink_keeps_expiring_but_refuses_links_below(
    config, tmp_path, monkeypatch, write_wav, link, nested_link
):
    real = tmp_path / "real-store"
    real.mkdir()
    if link == "data-dir":
        data_dir = tmp_path / "data-link"
        data_dir.symlink_to(real, target_is_directory=True)
    else:
        (tmp_path / "volume-link").symlink_to(real, target_is_directory=True)
        data_dir = tmp_path / "volume-link" / "mika"
    monkeypatch.setenv("MIKA_DATA_DIR", str(data_dir))
    linked = replace(load_config(), asr=config.asr, vad=config.vad, audio_retention_days=1)
    assert linked.data_dir == data_dir
    session, recording_id, source = _done_recording(linked, write_wav)
    ingest.end(linked, session, _START + _DURATION)
    target = source
    if nested_link:
        target = write_wav(tmp_path / "outside" / source.name, 16_000)
        source.unlink()
        source.parent.rmdir()
        source.parent.symlink_to(target.parent, target_is_directory=True)
    worker = TranscriptionWorker(linked, load_asr=unexpected_model_load, wall_clock=lambda: _EXPIRY)
    assert worker.run_once() is None
    if nested_link:
        assert target.is_file()
        assert deleted_at(linked, recording_id) is None
    else:
        assert not source.exists()
        assert deleted_at(linked, recording_id) == _EXPIRY


@pytest.mark.parametrize("missing_root", ["audio", "data-target"])
def test_missing_audio_root_leaves_recordings_unmarked(
    config, tmp_path, monkeypatch, write_wav, missing_root
):
    real = tmp_path / "real-store"
    real.mkdir()
    data_dir = tmp_path / "data-link"
    data_dir.symlink_to(real, target_is_directory=True)
    monkeypatch.setenv("MIKA_DATA_DIR", str(data_dir))
    linked = replace(load_config(), asr=config.asr, vad=config.vad, audio_retention_days=1)
    session, recording_id, source = _done_recording(linked, write_wav)
    ingest.end(linked, session, _START + _DURATION)
    relative = source.relative_to(linked.audio_dir)
    with db.open_db(linked.db_path) as conn:
        if missing_root == "audio":
            moved = real / "audio.bak"
            (real / "audio").rename(moved)
        else:
            moved = tmp_path / "moved-store"
            real.rename(moved)
            moved = moved / "audio"
        expire_audio(conn, linked.audio_dir, 1, _EXPIRY)
        row = db.get_recording(conn, recording_id)
    assert (moved / relative).is_file()
    assert row["deleted_at"] is None


def test_retries_after_unlink_and_db_rollback(config, recording):
    session, recording_id, source = recording
    ingest.end(config, session, _START + _DURATION)
    with db.open_db(config.db_path) as conn, conn:
        conn.execute(
            """CREATE TRIGGER interrupt_retention BEFORE UPDATE OF deleted_at ON recordings
            BEGIN SELECT RAISE(ABORT, 'simulated interruption'); END"""
        )
    now = _EXPIRY
    worker = TranscriptionWorker(config, load_asr=unexpected_model_load, wall_clock=lambda: now)
    with pytest.raises(sqlite3.IntegrityError, match="simulated interruption"):
        worker.run_once()
    assert not source.exists()
    assert deleted_at(config, recording_id) is None

    with db.open_db(config.db_path) as conn, conn:
        conn.execute("DROP TRIGGER interrupt_retention")
    now += 1
    assert worker.run_once() is None
    assert deleted_at(config, recording_id) == now


def test_parent_replaced_during_unlink_cannot_redirect_deletion(
    config, recording, tmp_path, write_wav, monkeypatch
):
    session, recording_id, source = recording
    ingest.end(config, session, _START + _DURATION)
    outside = write_wav(tmp_path / "outside" / source.name, 16_000)
    moved = source.parent.with_name("moved")
    unlink = os.unlink

    def replace_parent(name, *, dir_fd=None):
        if name == source.name and dir_fd is not None:
            source.parent.rename(moved)
            source.parent.symlink_to(outside.parent, target_is_directory=True)
        unlink(name, dir_fd=dir_fd)

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", replace_parent)
        with db.open_db(config.db_path) as conn:
            expire_audio(conn, config.audio_dir, 1, _EXPIRY)
    assert outside.is_file()
    assert not (moved / source.name).exists()
    assert deleted_at(config, recording_id) == _EXPIRY


def test_closed_zero_frame_wav_has_no_work_left(config, write_wav):
    session = ingest.start(config, _START)
    relative = f"{session}/empty.wav"
    source = write_wav(config.audio_dir / relative, 0)
    recording_id = ingest.add(config, session, "mic", _START, relative)
    ingest.end(config, session, _START)
    with db.open_db(config.db_path) as conn:
        expire_audio(conn, config.audio_dir, 1, _START + 86_400)
    assert not source.exists()
    assert deleted_at(config, recording_id) == _START + 86_400


def _flat_recording(config, write_wav, name="mic-100000-000001.wav"):
    session = ingest.start(config, _START)
    source = write_wav(config.audio_dir / str(session) / name, _DURATION * 16_000)
    recording_id = ingest.add(config, session, "mic", _START, f"{session}/{name}")
    with db.open_db(config.db_path) as conn, conn:
        conn.execute("UPDATE chunks SET state='done' WHERE recording_id=?", (recording_id,))
    ingest.end(config, session, _START + _DURATION)
    return session, source


@pytest.mark.parametrize(
    ("foreign_wav", "marker"), [(False, "own"), (True, "own"), (False, "empty"), (False, "none")]
)
def test_expired_sessions_lose_partial_files_and_empty_directories(
    config, write_wav, foreign_wav, marker
):
    from mika.audio import session_marker

    session, source = _flat_recording(config, write_wav)
    directory = source.parent
    partial = directory / ".mic-100000-000002.wav.partial"
    partial.write_bytes(b"RIFF unfinished")
    if marker == "own":
        with db.open_db(config.db_path) as conn:
            store = db.store_id(conn)
        (directory / ".mika-recording.lock").write_bytes(session_marker(session, _START, store))
    elif marker == "empty":
        # A lock file without a valid marker proves nothing: the file stays, and so does the
        # row (see test_a_lock_file_that_proves_nothing_keeps_the_audio_and_the_row).
        (directory / ".mika-recording.lock").write_bytes(b"")
    if foreign_wav:
        # Not registered in this database (say, from before a restore): keep everything.
        write_wav(directory / "mic-1-000001.wav", 160)
    now = math.nextafter(_EXPIRY, -math.inf)
    worker = TranscriptionWorker(config, load_asr=unexpected_model_load, wall_clock=lambda: now)
    assert worker.run_once() is None
    assert partial.exists() and source.exists()

    now = _EXPIRY
    assert worker.run_once() is None
    assert source.exists() == (marker == "empty")
    if foreign_wav or marker != "own":
        assert partial.exists() and directory.is_dir()
    else:
        assert not directory.exists()
    assert config.audio_dir.is_dir()


def test_session_sweep_never_follows_links_or_touches_open_sessions(config, write_wav, tmp_path):
    from mika.retention import sweep_session_dirs

    session, source = _flat_recording(config, write_wav)
    with db.open_db(config.db_path) as conn, conn:
        conn.execute("UPDATE recordings SET deleted_at=1")
    source.unlink()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / ".x.partial").write_bytes(b"")
    source.parent.rmdir()
    source.parent.symlink_to(outside)
    open_session = ingest.start(config, _START)
    open_dir = config.audio_dir / str(open_session)
    open_dir.mkdir()
    (open_dir / ".mic-1-000001.wav.partial").write_bytes(b"")
    with db.open_db(config.db_path) as conn:
        assert sweep_session_dirs(conn, config.audio_dir, 1, _EXPIRY + 10) == 0
    assert (outside / ".x.partial").exists() and source.parent.is_symlink()
    assert (open_dir / ".mic-1-000001.wav.partial").exists()


def _closed_empty_session(config, started_at=_START):
    session = ingest.start(config, started_at)
    ingest.end(config, session, started_at)
    return session


def test_sweep_leaves_a_directory_the_session_never_owned(config):
    """mika record leaves an existing audio/<id>/ alone and closes that session empty; the
    retention pass must not remove the other directory's files later."""
    with db.open_db(config.db_path):
        pass
    foreign = config.audio_dir / "1"
    foreign.mkdir(parents=True)
    (foreign / ".notes.partial").write_bytes(b"not Mika's")
    (foreign / ".mic-1-000001.wav.partial").write_bytes(b"")
    (foreign / ".mika-recording.lock").write_bytes(b"")
    session = _closed_empty_session(config)
    assert session == 1
    with db.open_db(config.db_path) as conn:
        assert sweep_session_dirs(conn, config.audio_dir, 1, _EXPIRY + 8 * 86_400) == 0
    assert sorted(path.name for path in foreign.iterdir()) == [
        ".mic-1-000001.wav.partial",
        ".mika-recording.lock",
        ".notes.partial",
    ]


def _owned_directory(config, session):
    from mika.audio import session_marker

    directory = config.audio_dir / str(session)
    directory.mkdir(parents=True)
    with db.open_db(config.db_path) as conn:
        store = db.store_id(conn)
    (directory / ".mika-recording.lock").write_bytes(session_marker(session, _START, store))
    return directory


@pytest.mark.parametrize("finder", [False, True])
def test_sweep_removes_an_owned_directory_without_recordings(config, finder):
    session = _closed_empty_session(config)
    directory = _owned_directory(config, session)
    (directory / ".mic-100000-000001.wav.partial").write_bytes(b"RIFF unfinished")
    if finder:
        (directory / ".DS_Store").write_bytes(b"\0")
    with db.open_db(config.db_path) as conn:
        assert sweep_session_dirs(conn, config.audio_dir, 1, _EXPIRY - 3) == 0
        assert sweep_session_dirs(conn, config.audio_dir, 1, _EXPIRY) == 1
    assert not directory.exists()


@pytest.mark.parametrize(
    "name", [".notes.partial", ".mic-1.wav.partial", "mic-1-000001.wav", ".other.lock"]
)
def test_sweep_removes_only_recorder_leftovers(config, name):
    session = _closed_empty_session(config)
    directory = _owned_directory(config, session)
    (directory / name).write_bytes(b"x")
    with db.open_db(config.db_path) as conn:
        assert sweep_session_dirs(conn, config.audio_dir, 1, _EXPIRY) == 0
    assert (directory / name).exists() and (directory / ".mika-recording.lock").exists()


def test_sweep_skips_a_marker_of_another_session_or_store(config):
    from mika.audio import session_marker

    session = _closed_empty_session(config)
    directory = config.audio_dir / str(session)
    directory.mkdir(parents=True)
    for marker in (
        session_marker(session, _START + 1, None),
        session_marker(session + 1, _START, None),
        session_marker(session, _START, "another-store"),
    ):
        (directory / ".mika-recording.lock").write_bytes(marker)
        with db.open_db(config.db_path) as conn:
            assert sweep_session_dirs(conn, config.audio_dir, 1, _EXPIRY) == 0
        assert directory.is_dir()


def _expired_session_without_audio(config, write_wav):
    """Session 1 of this store: closed, past retention, its audio expired long ago."""
    session, source = _flat_recording(config, write_wav)
    with db.open_db(config.db_path) as conn, conn:
        conn.execute("UPDATE recordings SET deleted_at=1")
    source.unlink()
    return session, source.parent


def _hold(path):
    import fcntl

    fd = os.open(path, os.O_RDWR)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


@pytest.mark.parametrize("store", ["own", "another"])
def test_sweep_never_touches_a_directory_a_recording_holds(config, write_wav, store):
    from mika.audio import session_marker

    session, directory = _expired_session_without_audio(config, write_wav)
    with db.open_db(config.db_path) as conn:
        own_store = db.store_id(conn)
    lock = directory / ".mika-recording.lock"
    marker_store = own_store if store == "own" else "another-store"
    lock.write_bytes(session_marker(session, _START, marker_store))
    partial = directory / ".mic-5000000-000001.wav.partial"
    partial.write_bytes(b"RIFF still recording")
    fd = _hold(lock)  # a recording (or its helper) holds the session's lock
    try:
        with db.open_db(config.db_path) as conn:
            assert sweep_session_dirs(conn, config.audio_dir, 1, _EXPIRY + 10) == 0
        assert partial.exists() and lock.exists()
    finally:
        os.close(fd)
    with db.open_db(config.db_path) as conn:
        removed = sweep_session_dirs(conn, config.audio_dir, 1, _EXPIRY + 10)
    # Unlocked, only a marker naming this session of this store lets the sweep in.
    assert removed == (1 if store == "own" else 0)
    assert directory.exists() == (store != "own")


def test_restored_database_never_sweeps_a_recording_of_another_store(config, write_wav):
    """Restore a database with an expired session 1 while another store records session 1
    into the same audio/1/: the recording keeps its unfinished file and can finish it."""
    import shutil

    from mika import recorder

    _expired_session_without_audio(config, write_wav)
    (config.audio_dir / "1").rmdir()
    restored = config.db_path.with_name("restored.db")
    shutil.copyfile(config.db_path, restored)
    for path in config.db_path.parent.glob(config.db_path.name + "*"):
        path.unlink()
    with db.open_db(config.db_path):
        pass  # another store
    session_id, lock, _, _ = recorder._create_session(config)
    assert session_id == 1
    directory = config.audio_dir / "1"
    partial = directory / ".mic-5000000-000001.wav.partial"
    write_wav(partial, 16_000)
    shutil.copyfile(restored, config.db_path)  # the restore, while it records
    try:
        worker = TranscriptionWorker(
            config, load_asr=unexpected_model_load, wall_clock=lambda: _EXPIRY + 10
        )
        assert worker.run_once() is None
        assert partial.exists()
        # The helper finalizes its file as usual.
        os.rename(partial, directory / "mic-5000000-000001.wav")
    finally:
        os.close(lock)
    assert worker.run_once() is None
    assert (directory / "mic-5000000-000001.wav").exists()
    assert (directory / ".mika-recording.lock").exists()


def test_expiry_judges_the_session_directory_first(config, write_wav):
    from mika.audio import session_marker

    session, source = _flat_recording(config, write_wav)
    lock = source.parent / ".mika-recording.lock"
    with db.open_db(config.db_path) as conn:
        store = db.store_id(conn)
    lock.write_bytes(session_marker(session, _START, store))
    fd = _hold(lock)
    try:
        with db.open_db(config.db_path) as conn:
            assert expire_audio(conn, config.audio_dir, 1, _EXPIRY) == 0
        assert source.exists()
    finally:
        os.close(fd)
    # A lock file naming another store: the file at this path is not this recording's
    # audio. It is left in place, and the recording's audio counts as gone.
    lock.write_bytes(session_marker(session, _START, "another-store"))
    with db.open_db(config.db_path) as conn:
        assert expire_audio(conn, config.audio_dir, 1, _EXPIRY) == 1
    assert source.exists()
    with db.open_db(config.db_path, read_only=True) as conn:
        assert conn.execute("SELECT deleted_at FROM recordings").fetchone()[0] == _EXPIRY


@pytest.mark.parametrize(
    "lock", ["damaged", "empty", "directory", "symlink", "no_store_key", "no_session_key"]
)
def test_a_lock_file_that_proves_nothing_keeps_the_audio_and_the_row(
    config, write_wav, tmp_path, lock
):
    """A restored database with an expired recording, while another store's WAV sits at the
    same path next to a lock file nobody can read as a marker: nothing is removed or marked."""
    from mika.audio import session_marker

    session, source = _flat_recording(config, write_wav)
    path = source.parent / ".mika-recording.lock"
    if lock == "damaged":
        path.write_bytes(b'{"session_id": 1, "start')
    elif lock == "empty":
        path.write_bytes(b"")
    elif lock == "directory":
        path.mkdir()
    elif lock in ("no_store_key", "no_session_key"):
        # Valid JSON, but a key every marker has is missing: not a marker of another store.
        marker = {"session_id": session, "started_at": _START, "store_id": None}
        del marker["store_id" if lock == "no_store_key" else "session_id"]
        path.write_text(json.dumps(marker))
    else:
        with db.open_db(config.db_path) as conn:
            store = db.store_id(conn)
        target = tmp_path / "marker"
        target.write_bytes(session_marker(session, _START, store))
        path.symlink_to(target)
    with db.open_db(config.db_path) as conn:
        assert expire_audio(conn, config.audio_dir, 1, _EXPIRY + 10) == 0
        assert sweep_session_dirs(conn, config.audio_dir, 1, _EXPIRY + 10) == 0
    assert source.exists()
    assert rows_deleted_at(config) == [None]
    assert unknown_session_dirs(config.audio_dir) == [config.audio_dir / str(session)]
    # Only a directory without any lock file is one an older ingest made: its file expires.
    if lock == "directory":
        path.rmdir()
    else:
        path.unlink()
    with db.open_db(config.db_path) as conn:
        assert expire_audio(conn, config.audio_dir, 1, _EXPIRY + 10) == 1
    assert not source.exists()
    assert rows_deleted_at(config) == [_EXPIRY + 10]


def rows_deleted_at(config):
    with db.open_db(config.db_path, read_only=True) as conn:
        return [row[0] for row in conn.execute("SELECT deleted_at FROM recordings")]


@pytest.mark.parametrize("change", ["removed", "replaced"])
def test_a_lock_file_removed_while_it_is_locked_proves_nothing(
    config, write_wav, monkeypatch, change
):
    """The lock file is unlinked (or a new one takes its name) between opening and locking
    it, as a cleanup that held it could do: the lock guards nothing, so nothing is touched."""
    import fcntl

    from mika import audio

    session, source = _flat_recording(config, write_wav)
    path = source.parent / ".mika-recording.lock"
    with db.open_db(config.db_path) as conn:
        store = db.store_id(conn)
    marker = audio.session_marker(session, _START, store)
    path.write_bytes(marker)
    real_flock = fcntl.flock
    changed = []

    def flock(fd, operation):
        if not changed:
            changed.append(True)
            path.unlink()
            if change == "replaced":
                path.write_bytes(marker)
        return real_flock(fd, operation)

    monkeypatch.setattr(audio.fcntl, "flock", flock)
    with db.open_db(config.db_path) as conn:
        assert expire_audio(conn, config.audio_dir, 1, _EXPIRY) == 0
    assert changed and source.exists()
    assert rows_deleted_at(config) == [None]


def test_a_sweep_that_fails_halfway_keeps_the_marker_and_finishes_later(config, monkeypatch):
    session = _closed_empty_session(config)
    directory = _owned_directory(config, session)
    partial = directory / ".mic-100000-000001.wav.partial"
    partial.write_bytes(b"RIFF unfinished")
    (directory / ".DS_Store").write_bytes(b"\0")
    real_unlink = os.unlink
    failed = []

    def unlink(name, *, dir_fd=None):
        if str(name).endswith(".partial") and not failed:
            failed.append(name)
            raise OSError(errno.EIO, "Input/output error")
        return real_unlink(name, dir_fd=dir_fd)

    monkeypatch.setattr(os, "unlink", unlink)
    with db.open_db(config.db_path) as conn:
        assert sweep_session_dirs(conn, config.audio_dir, 1, _EXPIRY) == 0
    assert failed
    # The lock file goes last: the marker still says whose directory this is.
    assert (directory / ".mika-recording.lock").exists() and partial.exists()
    with db.open_db(config.db_path) as conn:
        assert sweep_session_dirs(conn, config.audio_dir, 1, _EXPIRY) == 1
    assert not directory.exists()


def test_a_sweep_checks_every_entry_before_removing_any(config):
    session = _closed_empty_session(config)
    directory = _owned_directory(config, session)
    partial = directory / ".mic-100000-000001.wav.partial"
    partial.write_bytes(b"RIFF unfinished")
    (directory / ".DS_Store").mkdir()  # a leftover's name, but not a file
    with db.open_db(config.db_path) as conn:
        assert sweep_session_dirs(conn, config.audio_dir, 1, _EXPIRY) == 0
    assert partial.exists() and (directory / ".mika-recording.lock").exists()


def test_a_directory_that_cannot_be_removed_gets_its_marker_back(config, monkeypatch):
    """Everything inside is gone, but rmdir fails (a file appeared meanwhile, say): the lock
    file is written back, so the next pass still knows the directory is this session's."""
    from mika import audio

    session = _closed_empty_session(config)
    directory = _owned_directory(config, session)
    (directory / ".mic-100000-000001.wav.partial").write_bytes(b"RIFF unfinished")
    marker = (directory / ".mika-recording.lock").read_bytes()
    real_rmdir = os.rmdir
    failed = []

    def rmdir(name, *, dir_fd=None):
        if not failed:
            failed.append(name)
            raise OSError(errno.EIO, "Input/output error")
        return real_rmdir(name, dir_fd=dir_fd)

    monkeypatch.setattr(os, "rmdir", rmdir)
    with db.open_db(config.db_path) as conn:
        assert sweep_session_dirs(conn, config.audio_dir, 1, _EXPIRY) == 0
    assert failed
    assert sorted(path.name for path in directory.iterdir()) == [".mika-recording.lock"]
    restored = (directory / ".mika-recording.lock").read_bytes()
    assert audio.parse_marker(restored) == audio.parse_marker(marker)
    with db.open_db(config.db_path) as conn:
        assert sweep_session_dirs(conn, config.audio_dir, 1, _EXPIRY) == 1
    assert not directory.exists()


def test_unknown_session_dirs_lists_only_unprovable_lock_files(config):
    owned = _owned_directory(config, _closed_empty_session(config))
    absent = config.audio_dir / "2"
    absent.mkdir()
    (config.audio_dir / "10").mkdir()
    (config.audio_dir / "10" / ".mika-recording.lock").write_bytes(b"")
    (config.audio_dir / "3").mkdir()
    (config.audio_dir / "3" / ".mika-recording.lock").write_bytes(b"not json")
    (config.audio_dir / "notes").mkdir()
    (config.audio_dir / "notes" / ".mika-recording.lock").write_bytes(b"")
    assert owned.is_dir()
    assert unknown_session_dirs(config.audio_dir) == [
        config.audio_dir / "3",
        config.audio_dir / "10",
    ]
    assert unknown_session_dirs(config.audio_dir.parent / "missing" / "audio") == []


def test_a_marker_with_an_unrepresentable_start_time_is_invalid():
    """A damaged marker whose start time no float can hold proves nothing, instead of raising."""
    from mika import audio

    data = json.dumps({"session_id": 1, "started_at": 10**400, "store_id": None}).encode()
    assert audio.parse_marker(data) is None
