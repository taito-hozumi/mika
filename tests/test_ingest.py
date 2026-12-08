import json
import struct
import subprocess
import sys

import pytest

from mika import db
from mika.config import load_config


def ingest(*args):
    return subprocess.run(
        [sys.executable, "-m", "mika.ingest", *map(str, args)],
        capture_output=True,
        text=True,
        timeout=10,
    )


def output(result):
    assert result.returncode == 0, result.stderr
    assert result.stderr == ""
    return json.loads(result.stdout)


def add(session, path, *, track="mic", started_at="101"):
    return ingest(
        "add",
        "--session-id",
        session,
        "--track",
        track,
        "--started-at",
        started_at,
        "--path",
        path,
    )


def end(session, ended_at="150"):
    return ingest("end", "--session-id", session, "--ended-at", ended_at)


def snapshot(config):
    with db.open_db(config.db_path, read_only=True) as conn:
        return {
            table: [tuple(row) for row in conn.execute(f"SELECT * FROM {table} ORDER BY id")]
            for table in ("sessions", "recordings", "chunks", "segments")
        }


def assert_failed(result, reason):
    assert result.returncode != 0
    assert result.stdout == ""
    assert reason in result.stderr


def test_ingest_help_uses_module_invocation():
    result = ingest("--help")
    assert result.returncode == 0
    assert result.stdout.startswith("usage: python -m mika.ingest ")
    assert result.stderr == ""


def test_ingest_subprocess_and_replays(write_wav):
    config = load_config()
    first = output(ingest("start", "--started-at", "100"))
    assert first == {"session_id": 1}
    assert output(ingest("start", "--started-at", "100")) == {"session_id": 2}

    duration = 30 + 17 / 16_000
    write_wav(config.audio_dir / "1/mic.wav", 30 * 16_000 + 17)
    write_wav(config.audio_dir / "1/system.wav", 0)
    assert output(add(1, "1/mic.wav")) == {"recording_id": 1}
    assert output(add(1, "1/system.wav", track="system")) == {"recording_id": 2}
    assert output(end(1)) == first

    expected = {
        "sessions": [(1, 100, 150), (2, 100, None)],
        "recordings": [
            (1, 1, "1/mic.wav", 101, duration, "mic", None),
            (2, 1, "1/system.wav", 101, 0, "system", None),
        ],
        "chunks": [(1, 1, 0, 30, "pending"), (2, 1, 30, duration, "pending")],
        "segments": [],
    }
    assert snapshot(config) == expected
    assert output(add(1, "1/mic.wav")) == {"recording_id": 1}
    assert output(end(1)) == first
    assert snapshot(config) == expected

    write_wav(config.audio_dir / "1/late.wav", 1)
    for result, reason in [
        (add(1, "1/mic.wav", track="system"), "metadata conflict"),
        (add(1, "1/mic.wav", started_at="102"), "metadata conflict"),
        (end(1, "151"), "different time"),
        (add(1, "1/late.wav"), "closed"),
        (end(99), "unknown session"),
    ]:
        assert_failed(result, reason)
        assert snapshot(config) == expected
    write_wav(config.audio_dir / "1/mic.wav", 1)
    assert_failed(add(1, "1/mic.wav"), "metadata conflict")
    assert snapshot(config) == expected


@pytest.mark.parametrize("session_id", [2**63, -(2**63) - 1])
def test_ingest_reports_out_of_range_session_id_as_unknown(session_id, write_wav):
    config = load_config()
    output(ingest("start", "--started-at", 100))
    path = f"{session_id}/mic.wav"
    write_wav(config.audio_dir / path, 1)
    assert_failed(
        ingest(
            "add", f"--session-id={session_id}", "--track=mic", "--started-at=101", f"--path={path}"
        ),
        f"unknown session ID {session_id}",
    )
    assert_failed(end(session_id), f"unknown session ID {session_id}")


@pytest.mark.parametrize("timestamp", ["nan", "inf", "-inf", "1e309"])
def test_nonfinite_timestamps_leave_database_unchanged(write_wav, timestamp):
    config = load_config()
    # The equals syntax also passes a leading minus through argparse.
    assert_failed(ingest("start", f"--started-at={timestamp}"), "finite")
    assert not config.db_path.exists()
    output(ingest("start", "--started-at", 100))
    write_wav(config.audio_dir / "1/mic.wav", 1)
    before = snapshot(config)
    assert_failed(
        ingest(
            "add", "--session-id=1", "--track=mic", f"--started-at={timestamp}", "--path=1/mic.wav"
        ),
        "finite",
    )
    assert_failed(ingest("end", "--session-id=1", f"--ended-at={timestamp}"), "finite")
    assert snapshot(config) == before


def test_rejects_files_outside_session_and_symlinks(write_wav):
    config = load_config()
    output(ingest("start", "--started-at", 100))
    output(ingest("start", "--started-at", 100))
    other = write_wav(config.audio_dir / "2/other.wav", 1)
    outside = write_wav(config.data_dir / "outside/test.wav", 1)
    own = write_wav(config.audio_dir / "1/nested/real.wav", 1)
    (own.parent / "alias.wav").symlink_to(own)
    (own.parent.parent / "link-dir").symlink_to(outside.parent, target_is_directory=True)
    (own.parent.parent / "alias.wav").symlink_to(other)
    before = snapshot(config)
    for path, reason in [
        ("2/other.wav", "inside audio/1/"),
        (outside, "relative to audio"),
        ("1/../../outside/test.wav", "without '..'"),
        ("1/alias.wav", "without symlinks"),
        ("1/nested/alias.wav", "without symlinks"),
        ("1/link-dir/test.wav", "without symlinks"),
        ("1/nested", "regular file"),
    ]:
        assert_failed(add(1, path), reason)
        assert snapshot(config) == before

    # A symlink at the audio root also must not bypass the directory checks.
    moved = config.data_dir / "old-audio"
    config.audio_dir.rename(moved)
    config.audio_dir.symlink_to(moved, target_is_directory=True)
    assert_failed(add(1, "1/nested/real.wav"), "without symlinks")
    assert snapshot(config) == before


def test_wav_validation_rejects_truncated_partial_and_unsupported_pcm(write_wav):
    config = load_config()
    output(ingest("start", "--started-at", 100))
    path = write_wav(config.audio_dir / "1/file.wav", 4)
    valid = path.read_bytes()
    odd_pcm = bytearray(valid)
    struct.pack_into("<I", odd_pcm, 40, 7)  # One byte of the payload is now RIFF padding.
    before = snapshot(config)
    for contents, reason in [(valid[:-1], "truncated"), (odd_pcm, "frame boundary")]:
        path.write_bytes(contents)
        assert_failed(add(1, "1/file.wav"), reason)
        assert snapshot(config) == before
    for parameters in ({"rate": 8000}, {"channels": 2}, {"width": 1}, {"width": 3}):
        write_wav(path, 4, **parameters)
        assert_failed(add(1, "1/file.wav"), "16 kHz mono signed 16-bit PCM")
        assert snapshot(config) == before


def test_accepts_extensible_pcm_and_padded_metadata(write_wav):
    config = load_config()
    output(ingest("start", "--started-at", 100))
    path = write_wav(config.audio_dir / "1/file.wav", 1)
    fmt = struct.pack("<HHIIHHHHI", 0xFFFE, 1, 16_000, 32_000, 2, 16, 22, 16, 4)
    fmt += bytes.fromhex("01000000 0000 1000 8000 00aa00389b71")
    chunks = b"WAVEJUNK" + struct.pack("<I", 1) + b"x\0"
    chunks += b"fmt " + struct.pack("<I", len(fmt)) + fmt + path.read_bytes()[36:]
    path.write_bytes(b"RIFF" + struct.pack("<I", len(chunks)) + chunks)
    assert output(add(1, "1/file.wav")) == {"recording_id": 1}
    assert snapshot(config)["chunks"] == [(1, 1, 0, 1 / 16_000, "pending")]


def test_unreadable_wav_is_a_temporary_error_not_an_invalid_file(write_wav):
    from mika import ingest as module

    config = load_config()
    output(ingest("start", "--started-at", 100))
    path = write_wav(config.audio_dir / "1/mic.wav", 16)
    before = snapshot(config)
    path.chmod(0)
    try:
        with pytest.raises(module.RecordingReadError) as raised:
            module.add(config, 1, "mic", 101, "1/mic.wav")
        assert not isinstance(raised.value, ValueError)
        # The command keeps its contract: exit status 1 and a reason on stderr.
        assert_failed(add(1, "1/mic.wav"), "cannot read the WAV file now")
        assert snapshot(config) == before
    finally:
        path.chmod(0o600)
    assert output(add(1, "1/mic.wav")) == {"recording_id": 1}


def _session_with_a_wav(write_wav):
    from mika import ingest as ingest_module

    config = load_config()
    session = ingest_module.start(config, 100)
    write_wav(config.audio_dir / f"{session}/mic.wav", 1_600)
    with db.open_db(config.db_path) as conn:
        store = db.store_id(conn)
    return config, session, store


@pytest.mark.parametrize("differs", ["store", "start", "missing"])
def test_writes_with_an_expectation_check_it_in_their_transaction(write_wav, differs):
    from mika import ingest as ingest_module

    config, session, store = _session_with_a_wav(write_wav)
    expect = (store, 100.0)
    if differs == "store":
        expect = ("another-store", 100.0)
    elif differs == "start":
        expect = (store, 100.5)
    else:
        with db.open_db(config.db_path) as conn, conn:
            conn.execute("DELETE FROM sessions")
    before = snapshot(config)
    with pytest.raises(ingest_module.SessionMismatchError):
        ingest_module.add(config, session, "mic", 100, f"{session}/mic.wav", expect=expect)
    with pytest.raises(ingest_module.SessionMismatchError):
        ingest_module.end(config, session, 101, expect=expect)
    with pytest.raises(ingest_module.SessionMismatchError):
        ingest_module.discard_empty(config, session, expect=expect)
    assert snapshot(config) == before


def test_matching_expectation_writes_as_before(write_wav):
    from mika import ingest as ingest_module

    config, session, store = _session_with_a_wav(write_wav)
    expect = (store, 100.0)
    ingest_module.add(config, session, "mic", 100, f"{session}/mic.wav", expect=expect)
    assert ingest_module.end(config, session, 101, expect=expect) == session


def test_cli_checks_the_session_only_when_asked(write_wav):
    config, session, store = _session_with_a_wav(write_wav)
    check = ["--store-id", "another-store", "--session-started-at", "100"]
    assert_failed(
        ingest(*add_args(session, f"{session}/mic.wav"), *check), "was replaced or restored"
    )
    assert_failed(ingest("end", "--session-id", session, "--ended-at", "150", *check), "replaced")
    half = ingest(*add_args(session, f"{session}/mic.wav"), "--store-id", store)
    assert half.returncode == 2 and "go together" in half.stderr
    matching = ["--store-id", store, "--session-started-at", "100"]
    assert output(ingest(*add_args(session, f"{session}/mic.wav"), *matching)) == {
        "recording_id": 1
    }
    assert output(end(session)) == {"session_id": session}


def add_args(session, path):
    return ["add", "--session-id", session, "--track", "mic", "--started-at", "101", "--path", path]
