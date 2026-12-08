import math
import os
import sqlite3
from dataclasses import replace

import pytest

from mika import db, ingest
from mika.config import Asr, Vad, load_config
from mika.retention import expire_audio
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
        asr=Asr(model=str(model)),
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
