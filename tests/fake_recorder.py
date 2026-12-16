"""A stand-in for the Swift mika-recorder that follows its stdout and file contract.

It never opens audio devices. FAKE_RECORDER_* environment variables choose its behavior:
MODE (normal, warning, crash, no_stopped, wrong_track, early_exit, ready_after_eof: ready only
once stdin is closed), SEGMENTS (full files per track before waiting), FINAL_FRAMES (frames of
the last file of each track on stop; 0 writes none), LOG (file receiving the argv as JSON), READY
(file created once the full files are written), CHECK (JSON printed by the check command), PID
(file receiving its process ID), STARTUP_DELAY (seconds before it installs its signal handlers,
so an early SIGTERM kills it) and VERSION (the version in its ready event and --version output).
"""

import json
import os
import select
import signal
import sys
import time
import wave
from pathlib import Path

RATE = 16_000


def emit(event):
    try:
        sys.stdout.write(json.dumps(event) + "\n")
        sys.stdout.flush()
    except BrokenPipeError:
        # The parent is gone (killed): keep finalizing files, as the Swift helper does.
        pass


def options(args):
    values = {}
    for index in range(0, len(args), 2):
        values[args[index]] = args[index + 1]
    return values


def main():
    args = sys.argv[1:]
    if args == ["--version"]:
        print(f"mika-recorder {os.environ.get('FAKE_RECORDER_VERSION', '0.3.0')}")
        return 0
    if args[:1] == ["check"]:
        default = {
            "event": "check",
            "macos": "15.1",
            "supported": True,
            "mic": "authorized",
            "system": "unknown",
        }
        print(os.environ.get("FAKE_RECORDER_CHECK") or json.dumps(default))
        return 0
    assert args[:1] == ["record"], args
    if log := os.environ.get("FAKE_RECORDER_LOG"):
        Path(log).write_text(json.dumps(args))
    suspended = "--mic-suspended" in args
    opts = options([arg for arg in args[1:] if arg != "--mic-suspended"])
    out_dir = Path(opts["--out-dir"])
    assert out_dir.is_absolute() and out_dir.is_dir(), out_dir
    rotate = int(opts.get("--rotate-seconds", "60"))
    duration = float(opts["--duration"]) if "--duration" in opts else None
    tracks = {"mic": ["mic"], "system": ["system"], "both": ["mic", "system"]}[opts["--source"]]
    mode = os.environ.get("FAKE_RECORDER_MODE", "normal")
    stop = False
    if pid_file := os.environ.get("FAKE_RECORDER_PID"):
        Path(pid_file).write_text(str(os.getpid()))
    time.sleep(float(os.environ.get("FAKE_RECORDER_STARTUP_DELAY", "0")))

    def on_signal(_signum, _frame):
        nonlocal stop
        stop = True

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    start_ms = int(time.time() * 1000)
    sequence = dict.fromkeys(tracks, 0)
    offset = dict.fromkeys(tracks, 0)

    def finalize(track, frames, *, announce=True):
        sequence[track] += 1
        started_ms = start_ms + offset[track] * 1000 // RATE
        offset[track] += frames
        name = f"{track}-{started_ms}-{sequence[track]:06d}.wav"
        partial = out_dir / f".{name}.partial"
        with wave.open(str(partial), "wb") as wav:
            wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
            wav.writeframes(b"\x10\x00" * frames)
        os.link(partial, out_dir / name)
        partial.unlink()
        if announce:
            emit(
                {
                    "event": "segment",
                    "track": ("system" if track == "mic" else "mic")
                    if mode == "wrong_track"
                    else track,
                    "path": name,
                    "started_at": started_ms / 1000,
                    "frames": frames,
                    "sample_rate": RATE,
                }
            )

    if mode == "early_exit":
        # Rejects its arguments before capture starts, as the helper does for an option that
        # is out of range.
        print("mika-recorder: --duration must be a positive number of seconds", file=sys.stderr)
        return 1
    if mode == "ready_after_eof":
        # Capture starts only after the parent has closed stdin: a stop that came first.
        while os.read(sys.stdin.fileno(), 1):
            pass
    version = os.environ.get("FAKE_RECORDER_VERSION", "0.3.0")
    emit({"event": "ready", "version": version, "tracks": tracks, "synthetic": False})
    if suspended or mode == "control":
        emit(
            dict(
                event="mic_state",
                v=1,
                state="suspended" if suspended else "active",
                request_id=None,
            )
        )
    for _ in range(int(os.environ.get("FAKE_RECORDER_SEGMENTS", "1"))):
        for track in tracks:
            finalize(track, rotate * RATE)
    if mode == "warning":
        emit({"event": "warning", "track": tracks[-1], "code": "silent", "message": "all silent"})
    if mode == "crash":
        finalize(tracks[0], RATE // 4, announce=False)
        emit({"event": "error", "message": "capture device disappeared"})
        return 3
    if ready := os.environ.get("FAKE_RECORDER_READY"):
        Path(ready).touch()
    deadline = None if duration is None else time.monotonic() + duration
    while not stop and (deadline is None or time.monotonic() < deadline):
        readable, _, _ = select.select([sys.stdin], [], [], 0.05)
        if readable:
            line = sys.stdin.buffer.readline()
            if not line:
                break
            command = json.loads(line)
            assert command["v"] == 1 and command["cmd"] == "suspend_mic"
            emit(dict(event="mic_state", v=1, state="suspended", request_id=command["request_id"]))
    final_frames = int(os.environ.get("FAKE_RECORDER_FINAL_FRAMES", str(RATE // 2)))
    for track in tracks:
        if final_frames:
            finalize(track, final_frames)
    if mode != "no_stopped":
        emit({"event": "stopped"})
    return 0


if __name__ == "__main__":
    status = main()
    # Like the Swift helper, which blocks stop signals: a SIGTERM that arrives while the
    # interpreter shuts down (and restores the default handlers) must not kill it.
    signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGINT, signal.SIGTERM})
    raise SystemExit(status)
