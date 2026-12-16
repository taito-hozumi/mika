"""Device-independent recording controls. Only the recorder thread changes policy."""

import json
import os
import signal
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime

MAX_LINE = 4096
CHECK_TIMEOUT = 3.0


def _reason(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    # Bound the private live record and keep it encodable as UTF-8.
    return " ".join(value.encode("utf-8", "replace").decode().split())[:160] or None


@dataclass(frozen=True)
class Command:
    cmd: str
    request_id: str | None
    reason: str | None
    manual: bool = True


class Commands:
    def __init__(self):
        self.line = bytearray()
        self.overflow = False

    def feed(self, chunk: bytes):
        for byte in chunk:
            if byte != 10:
                if len(self.line) == MAX_LINE:
                    self.overflow = True
                else:
                    self.line.append(byte)
                continue
            line, overflow = self.line, self.overflow
            self.line, self.overflow = bytearray(), False
            if overflow:
                continue
            try:
                item = json.loads(line.decode())
            except (ValueError, RecursionError):
                continue
            if not isinstance(item, dict):
                continue
            version = item.get("v", 1)
            if type(version) is not int or version != 1:
                continue
            cmd, request = item.get("cmd"), item.get("request_id")
            if cmd not in ("stop", "suspend_mic", "override_yield"):
                continue
            if request is not None and (
                not isinstance(request, str)
                or len(request.encode("utf-8", "replace")) > 128
                or not request.isprintable()
            ):
                continue
            yield Command(cmd, request, _reason(item.get("reason")))


@dataclass(frozen=True)
class Decision:
    give_way: bool
    reason: str | None = None


class YieldCheck:
    """One bounded subprocess. Poll from the event loop without blocking audio or EOF."""

    def __init__(self, argv: list[str]):
        self.deadline = time.monotonic() + CHECK_TIMEOUT
        self.process = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        self.output = bytearray()

    def close(self):
        if self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            self.process.wait()
        self.process.stdout.close()

    def poll(self) -> tuple[bool, Decision | None]:
        pipe = self.process.stdout
        try:
            if time.monotonic() >= self.deadline:
                return True, None
            code = self.process.poll()
            os.set_blocking(pipe.fileno(), False)
            chunk = os.read(pipe.fileno(), MAX_LINE + 1)
            self.output.extend(chunk)
            if len(self.output) > MAX_LINE:
                return True, None
            if code is None:
                return False, None
            if code != 0:
                return True, None
            item = json.loads(self.output.decode())
            if not isinstance(item, dict) or type(item.get("yield")) is not bool:
                return True, None
            if item.get("reason") is not None and not isinstance(item["reason"], str):
                return True, None
            return True, Decision(item["yield"], _reason(item.get("reason")))
        except BlockingIOError:
            return False, None
        except (ValueError, OSError, RecursionError):
            return True, None


@dataclass
class YieldPolicy:
    confirmations: int
    suspended: bool = False
    reason: str | None = None
    override: bool = False
    clear_count: int = 0
    manual: bool = False
    retry_at: float = 0.0
    retry_delay: int = 120

    def suspended_by(self, command: Command):
        # A late acknowledgement of an automatic request cannot undo a manual hold.
        self.manual = self.manual or command.manual
        # A new suspension of an active input ends the previous failure streak.
        if not self.suspended:
            self.retry_at = 0.0
            self.retry_delay = 120
        self.confirm(True, command.reason)

    def unavailable(self):
        self.confirm(True, "mic_unavailable")
        self.retry_at = time.monotonic() + self.retry_delay
        self.retry_delay = min(600, self.retry_delay * 2)

    def confirm(self, suspended: bool, reason: str | None = None):
        self.suspended = suspended
        self.reason = reason if suspended else None
        self.clear_count = 0

    def decide(self, answer: Decision | None) -> str | None:
        # An error breaks a run of clear answers. Silence is never consent to
        # either giving up an active input or resuming a suspended one.
        if answer is None or answer.give_way or not self.suspended:
            self.clear_count = 0
        if answer is None:
            return None
        if answer.give_way:
            if not self.override and not self.suspended:
                return "suspend_mic"
        else:
            self.override = False
            if self.suspended and not self.manual and time.monotonic() >= self.retry_at:
                self.clear_count += 1
                if self.clear_count >= self.confirmations:
                    self.clear_count = 0
                    return "resume"
        return None


class DailySplit:
    """One crossing per local calendar boundary, including clock jumps and DST."""

    def __init__(self, hour: int | None):
        self.hour = hour
        self.last = self._period(datetime.now())

    def _period(self, now: datetime) -> int:
        return now.toordinal() - int(now.hour < (self.hour or 0))

    def due(self, now: datetime) -> bool:
        if self.hour is None or self._period(now) <= self.last:
            return False
        self.last = self._period(now)
        return True
