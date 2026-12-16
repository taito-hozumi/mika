"""Read a consistent configuration snapshot, prepare edits, then publish under a lock."""

import fcntl
import hashlib
import os
import re
import stat
import tempfile
import tomllib
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path

from mika.config import Config, config_paths, default_toml, parse_config
from mika.storage import mkdir_private


def reject_links(path: Path) -> None:
    # macOS system aliases are common in absolute temporary paths.
    for part in (*reversed(path.parents), path):
        if part.name == ".." or (part.is_symlink() and str(part) not in ("/tmp", "/var", "/etc")):
            raise ValueError(f"Unsafe link or parent traversal: {part}")


@contextmanager
def locked_directory(path: Path):
    reject_links(path)
    mkdir_private(path)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Snapshot:
    path: Path
    content: bytes | None
    identity: tuple[int, int] | None

    @property
    def digest(self) -> str | None:
        return hashlib.sha256(self.content).hexdigest() if self.content is not None else None

    @classmethod
    def read(cls, path: Path) -> "Snapshot":
        reject_links(path)
        try:
            info = path.lstat()
        except FileNotFoundError:
            return cls(path, None, None)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError(f"Expected a single regular file owned by you: {path}")
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
            if not os.path.samestat(info, os.fstat(f.fileno())):
                raise ValueError(f"File changed while reading: {path}")
            return cls(path, f.read(), (info.st_dev, info.st_ino))

    def check(self) -> None:
        if self != Snapshot.read(self.path):
            raise ValueError(f"File changed since planning: {self.path}. Run init --plan again.")

    def raw(self) -> dict:
        try:
            return tomllib.loads((self.content or b"").decode())
        except ValueError as exc:
            raise ValueError(f"{self.path}: {exc}") from exc

    def publish(self, content: bytes, *, backup: bool = True) -> Path | None:
        path = self.path
        with locked_directory(path.parent):
            self.check()
            if self.content == content:
                return None
            original = None
            if backup and self.content is not None:
                original = _write(path, self.content, ".bak")
            temp = _write(path, content, ".tmp")
            try:
                self.check()
                if self.content is None:
                    os.link(temp, path)
                else:
                    os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)
            return original


def _write(path: Path, content: bytes, suffix: str) -> Path:
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=f".{path.name}.", suffix=suffix, delete=False
    ) as f:
        name = Path(f.name)
        try:
            os.fchmod(f.fileno(), 0o600)
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            name.unlink(missing_ok=True)
            raise
    return name


def set_retention(days: int, expected_days: int, *, confirm_shortening: bool) -> None:
    """Change just the top-level integer. Validate the whole edit before replacing the file."""
    if "MIKA_AUDIO_RETENTION_DAYS" in os.environ:
        raise ValueError("Retention is overridden by MIKA_AUDIO_RETENTION_DAYS")
    path, _ = config_paths(os.environ)
    source = Snapshot.read(path)
    raw = source.raw()
    current = parse_config(raw, os.environ).audio_retention_days
    if current != expected_days:
        raise ValueError("Retention changed. Check status again before saving.")
    if current == days:
        return
    if days > 0 and (current == 0 or days < current) and not confirm_shortening:
        raise ValueError("Shortening retention requires --confirm-shortening")
    expected = {**raw, "audio_retention_days": days}
    parse_config(expected, os.environ)
    content = source.content or b""
    if "audio_retention_days" in raw:
        # Match only a standalone integer assignment. Reject ambiguous matches (e.g.
        # another assignment inside a multiline string) instead of reformatting TOML.
        content, count = re.subn(
            rb"""(?m)^([ \t]*["']?audio_retention_days["']?[ \t]*=[ \t]*)[^\s#]+""",
            lambda m: m[1] + str(days).encode(),
            content,
        )
        if count != 1:
            raise ValueError("Cannot safely edit audio_retention_days")
    else:
        content = f"audio_retention_days = {days}\n".encode() + content
    if tomllib.loads(content.decode()) != expected:
        raise ValueError("Unexpected TOML changes")
    source.publish(content, backup=False)


def value(config: Config, name: str):
    section, key = name.split(".")
    return getattr(getattr(config, section), key)


def updated(raw: dict, changes: dict) -> dict:
    result = deepcopy(raw)
    for name, new in changes.items():
        section, key = name.split(".")
        result.setdefault(section, {})[key] = new
    return result


def candidate(source: Snapshot, changes: dict) -> bytes:
    raw = source.raw()
    expected = updated(raw, changes)
    if source.content is None:
        # Never persist unrelated environment overrides as defaults.
        text = default_toml(parse_config(expected, {"MIKA_CONFIG": str(source.path)}))
    elif not changes:
        return source.content
    else:
        try:
            import tomlkit
        except ImportError:
            raise ValueError(
                "Existing TOML edits require the setup extra (--extra setup)"
            ) from None
        try:
            document = tomlkit.parse(source.content.decode())
            for name, new in changes.items():
                section, key = name.split(".")
                if section not in document:
                    document[section] = tomlkit.table()
                document[section][key] = new
            text = tomlkit.dumps(document)
        except (ValueError, TypeError, tomlkit.exceptions.TOMLKitError) as exc:
            raise ValueError("Cannot safely edit existing TOML") from exc
    parsed = tomllib.loads(text)
    if source.content is not None and parsed != expected:
        raise ValueError("Unexpected TOML changes")
    if parse_config(parsed, os.environ) != parse_config(expected, os.environ):
        raise ValueError("Unexpected effective configuration")
    return text.encode()
