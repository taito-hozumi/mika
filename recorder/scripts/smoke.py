#!/usr/bin/env python3
"""Run from any directory after building the release helper."""

import fcntl
import json
import os
import re
import select
import signal
import struct
import subprocess
import tempfile
import time
from pathlib import Path

BINARY = Path(__file__).resolve().parents[1] / ".build/release/mika-recorder"
TRACKS = ["mic", "system"]
READY = {"event": "ready", "version": "0.3.0", "tracks": TRACKS, "synthetic": True}
STOPPED = {"event": "stopped"}
ACTIVE = {"event": "mic_state", "v": 1, "state": "active", "request_id": None}


def start(directory, *options, stdin=subprocess.PIPE, waveform="sine", pass_fds=()):
    return subprocess.Popen(
        [
            str(BINARY),
            "record",
            "--source",
            "both",
            "--out-dir",
            str(directory),
            "--rotate-seconds",
            "2",
            "--synthetic",
            waveform,
            *options,
        ],
        stdin=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        pass_fds=pass_fds,
    )


def read_ready(process, *, timeout=5):
    assert select.select([process.stdout], [], [], timeout)[0], "stdout did not flush ready"
    assert json.loads(process.stdout.readline()) == READY
    assert json.loads(process.stdout.readline()) == ACTIVE


def wait_for_exit(process, timeout):
    try:
        process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        raise


def collect(process, *, timeout=15, expected_status=0):
    wait_for_exit(process, timeout)
    stdout = process.stdout.read()
    stderr = process.stderr.read()
    assert process.returncode == expected_status, (process.returncode, stdout, stderr)
    if expected_status == 0:
        assert not stderr, stderr
    return [json.loads(line) for line in stdout.splitlines()]


def validate_wav(path, frames, *, silent=False):
    data = path.read_bytes()
    header = struct.unpack("<4sI4s4sIHHIIHH4sI", data[:44])
    assert header == (
        b"RIFF",
        36 + frames * 2,
        b"WAVE",
        b"fmt ",
        16,
        1,
        1,
        16000,
        32000,
        2,
        16,
        b"data",
        frames * 2,
    ), header
    assert len(data) == 44 + frames * 2
    assert any(data[44:]) != silent


def validate(directory, events, *, expected=None, silent=False, allow_empty=False):
    assert events[:2] == [READY, ACTIVE]
    assert events[-1] == STOPPED
    segments = {track: [] for track in TRACKS}
    paths = set()
    warnings = []
    for event in events[2:-1]:
        if event["event"] == "warning":
            assert set(event) == {"event", "track", "code", "message"}
            assert (event["track"], event["code"]) == ("system", "silent")
            assert event["message"]
            warnings.append(event)
            continue
        assert event["event"] == "segment", event
        assert set(event) == {"event", "track", "path", "started_at", "frames", "sample_rate"}
        track = event["track"]
        frames = event["frames"]
        assert isinstance(frames, int) and 0 < frames <= 32000
        match = re.fullmatch(rf"{track}-(\d+)-(\d{{6}})\.wav", event["path"])
        assert match and int(match[2]) == len(segments[track]) + 1, event
        assert event["sample_rate"] == 16000
        assert event["started_at"] == int(match[1]) / 1000
        if segments[track]:
            last = segments[track][-1]
            assert abs(event["started_at"] - last["started_at"] - last["frames"] / 16000) < 0.001
        segments[track].append(event)

        path = directory / event["path"]
        paths.add(path)
        validate_wav(path, frames, silent=silent)

    assert set(directory.iterdir()) == paths, list(directory.iterdir())
    assert len(warnings) == int(silent), warnings
    for track, track_segments in segments.items():
        frames = [segment["frames"] for segment in track_segments]
        if expected is not None:
            assert frames == expected, (track, frames)
        elif frames or not allow_empty:
            assert len(frames) == 1 and 0 < frames[0] < 32000, (track, frames)
    return {track: [segment["frames"] for segment in group] for track, group in segments.items()}


def wait_for_partials(directory, process):
    deadline = time.monotonic() + 1
    while len(list(directory.glob(".*.wav.partial"))) < 2:
        assert process.poll() is None and time.monotonic() < deadline, "missing partial files"
        time.sleep(0.01)


def test_closed_pipe_during_rotation(directory):
    directory.mkdir()
    lock_path = directory / ".mika-recording.lock"
    duration = 2.25
    with lock_path.open("xb") as owner:
        fcntl.flock(owner, fcntl.LOCK_EX)
        process = start(directory, "--duration", str(duration), pass_fds=(owner.fileno(),))
    with process, lock_path.open("rb") as contender:
        read_ready(process)
        wait_for_partials(directory, process)
        # Accumulate due audio across the rotation so EPIPE happens before the
        # final samples are handed to the writers. Keep stdin open to isolate EPIPE.
        os.kill(process.pid, signal.SIGSTOP)
        try:
            _, status = os.waitpid(process.pid, os.WUNTRACED)
            assert os.WIFSTOPPED(status), status
            process.stdout.close()
            try:
                fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                raise AssertionError("the helper released the inherited session lock")
            time.sleep(duration)
        finally:
            if process.returncode is None:
                os.kill(process.pid, signal.SIGCONT)
        wait_for_exit(process, 5)
        assert process.returncode == 1
        assert b"stdout pipe closed" in process.stderr.read()
        fcntl.flock(contender, fcntl.LOCK_EX | fcntl.LOCK_NB)

    lock_path.unlink()
    paths = set(directory.iterdir())
    for track in TRACKS:
        for sequence, frames in enumerate((32000, 4000), 1):
            (path,) = directory.glob(f"{track}-*-{sequence:06}.wav")
            validate_wav(path, frames)
            paths.remove(path)
    assert not paths, paths
    print("closed pipe during rotation: both tracks finalized 36000 frames and released the lock")


def check_suspension(root):
    for initial in (False, True):
        directory = root / ("start-suspended" if initial else "suspend")
        directory.mkdir()
        options = ["--mic-suspended"] if initial else []
        with start(directory, *options, "--duration", "4") as process:
            assert json.loads(process.stdout.readline()) == READY
            state = "suspended" if initial else "active"
            assert json.loads(process.stdout.readline()) == {**ACTIVE, "state": state}
            wait_for_partials(directory, process)
            time.sleep(0.15)
            process.stdin.write(b'{"cmd":"suspend_mic","v":1,"request_id":"a"}\n')
            process.stdin.flush()
            assert json.loads(process.stdout.readline()) == {
                **ACTIVE,
                "state": "suspended",
                "request_id": "a",
            }
            time.sleep(0.2)
            process.stdin.write(b'{"cmd":"stop"}\n')
            process.stdin.flush()
            events = collect(process, timeout=3)
        assert events[-1] == STOPPED
        mic, system = events[:-1]
        assert mic["track"] == "mic" and system["track"] == "system"
        assert mic["started_at"] == system["started_at"]
        assert mic["frames"] == system["frames"] and mic["frames"] > 3200
        for item in (mic, system):
            is_mic = item is mic
            path = directory / item["path"]
            validate_wav(path, item["frames"], silent=initial and is_mic)
            assert any(path.read_bytes()[-3200:]) != is_mic
        print(f"{directory.name}: aligned silent mic and live system audio", flush=True)


def main(root):
    check_suspension(root)
    for label, duration, waveform, expected in [
        ("rotation", "5", "sine", [32000, 32000, 16000]),
        ("silence", "10.1", "silence", [32000] * 5 + [1600]),
    ]:
        directory = root / label
        directory.mkdir()
        with start(directory, "--duration", duration, waveform=waveform) as process:
            events = collect(process)
        result = validate(directory, events, expected=expected, silent=waveform == "silence")
        print(f"{label}: {result}", flush=True)

    for stop in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, None):
        label = stop.name if stop else "stdin EOF"
        directory = root / label
        directory.mkdir()
        with start(directory) as process:
            read_ready(process)
            wait_for_partials(directory, process)
            if stop is None:
                process.stdin.close()
            else:
                os.kill(process.pid, stop)
            result = validate(directory, [READY, ACTIVE, *collect(process, timeout=5)])
        print(f"{label}: {result}; stopped with exit code 0", flush=True)

    for stop in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP, None):
        label = stop.name if stop else "stdin EOF"
        directory = root / f"early {label}"
        directory.mkdir()
        with start(directory) as process:
            time.sleep(0.03)
            if stop is None:
                process.stdin.close()
            else:
                os.kill(process.pid, stop)
            result = validate(directory, collect(process, timeout=5), allow_empty=True)
        print(f"early {label}: {result}; stopped with exit code 0", flush=True)

    # A child inherits the mask across exec. Queue each signal before it can
    # install the waiter to exercise the startup handoff without a timing race.
    for stop in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        directory = root / f"pending {stop.name}"
        directory.mkdir()
        old_mask = signal.pthread_sigmask(signal.SIG_BLOCK, {stop})
        try:
            process = start(directory)
        finally:
            signal.pthread_sigmask(signal.SIG_SETMASK, old_mask)
        with process:
            os.kill(process.pid, stop)
            validate(directory, collect(process, timeout=5), allow_empty=True)
        print(f"pending {stop.name}: stopped with exit code 0", flush=True)

    directory = root / "empty"
    directory.mkdir()
    with start(directory, stdin=subprocess.DEVNULL) as process:
        assert collect(process, timeout=5) == [READY, ACTIVE, STOPPED]
    assert not list(directory.iterdir())
    print("immediate EOF: no files finalized", flush=True)

    directory = root / "symlink-target"
    directory.mkdir()
    link = root / "symlink"
    link.symlink_to(directory, target_is_directory=True)
    for spelling in (str(link), f"{link}/", f"{link}/."):
        with start(spelling) as process:
            events = collect(process, timeout=5, expected_status=1)
        assert [event["event"] for event in events] == ["error"], events
        assert "symbolic link" in events[0]["message"], events
    assert not list(directory.iterdir())
    print("out-dir symlinks: rejected without writing to the target", flush=True)

    directory = root / "collision"
    directory.mkdir()
    with start(directory, "--duration", "2") as process:
        read_ready(process)
        wait_for_partials(directory, process)
        partial = next(directory.glob(".mic-*.wav.partial"))
        destination = directory / partial.name.removeprefix(".").removesuffix(".partial")
        with destination.open("xb") as file:
            file.write(b"preserve this file")
        events = collect(process, timeout=5, expected_status=1)
    assert [event["event"] for event in events] == ["segment", "error"], events
    assert events[0]["track"] == "system"
    assert destination.read_bytes() == b"preserve this file"
    assert partial.read_bytes()[:4] == b"RIFF"
    print("collision: existing WAV preserved, other track finalized, error emitted", flush=True)

    directory = root / "parent-closed-pipe"
    directory.mkdir()
    with start(directory) as process:
        read_ready(process)
        wait_for_partials(directory, process)
        process.stdout.close()
        process.stdin.close()
        wait_for_exit(process, 5)
        assert process.returncode == 1
        assert b"stdout pipe closed" in process.stderr.read()
    paths = sorted(directory.iterdir())
    assert len(paths) == 2 and all(path.suffix == ".wav" for path in paths), paths
    print("parent closed the pipe: both WAVs finalized and stderr identifies stdout", flush=True)

    test_closed_pipe_during_rotation(root / "closed-pipe-during-rotation")


if __name__ == "__main__":
    # A launcher such as nohup may leave SIGHUP ignored across exec. A blocked
    # signal with an ignored disposition need not become pending.
    signal.signal(signal.SIGHUP, signal.SIG_DFL)
    for stop in (signal.SIGINT, signal.SIGTERM):
        if signal.getsignal(stop) == signal.SIG_IGN:
            signal.signal(stop, signal.SIG_DFL)
    parent = os.environ.get("TMPDIR") or tempfile.gettempdir()
    with tempfile.TemporaryDirectory(prefix="mika-recorder-smoke-", dir=parent) as temp_dir:
        root = Path(temp_dir).resolve()
        home = root / "home"
        home.mkdir()
        os.environ["HOME"] = str(home)
        os.environ["CFFIXED_USER_HOME"] = str(home)
        main(root)
