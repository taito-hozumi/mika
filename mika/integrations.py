"""Render copyable MCP commands and an opt-in, inert Mika.app suggestion."""

import json
import os
import shlex
import stat
import sys
import sysconfig
from pathlib import Path

from mika.config import _ENV_FIELDS, Config, _path
from mika.init_config import Snapshot, reject_links
from mika.storage import mkdir_private

CLIENTS = ("claude-code", "codex", "claude-desktop")
WARNING = (
    "MCP clients can send returned text off this Mac. Check for an existing mika entry "
    "before adding one. Claude Code: run in the target project. Codex: user configuration. "
    "Desktop: merge only the mika entry into mcpServers, then restart."
)


def cli_path() -> Path | None:
    script = Path(sysconfig.get_path("scripts")) / "mika"
    if script.is_absolute() and script.is_file() and os.access(script, os.X_OK):
        try:
            if script.samefile(sys.argv[0]):
                return script
        except OSError:
            pass
    return None


def _paths(config: Config) -> dict:
    return {"MIKA_CONFIG": str(config.config_path), "MIKA_DATA_DIR": str(config.data_dir)}


def mcp(config: Config, client: str):
    script = cli_path()
    command = [str(script)] if script else [os.path.abspath(sys.executable), "-m", "mika"]
    command.append("mcp")
    env = {}
    if any(
        os.getenv(k)
        for k in ("MIKA_HOME", "MIKA_CONFIG", "MIKA_DATA_DIR", "XDG_CONFIG_HOME", "XDG_DATA_HOME")
    ):
        env.update(_paths(config))
    for name, keys in _ENV_FIELDS.items():
        if name in os.environ and keys[0] == "search":
            env[name] = str(getattr(config.search, keys[1]))
    if client == "claude-desktop":
        server = {"command": command[0], "args": command[1:]}
        if env:
            server["env"] = env
        return {"mcpServers": {"mika": server}}
    options = [item for key, val in env.items() for item in ("--env", f"{key}={val}")]
    if client == "claude-code":
        prefix = [
            "claude",
            "mcp",
            "add",
            "--scope",
            "local",
            *options,
            "--transport",
            "stdio",
            "mika",
        ]
    else:
        prefix = ["codex", "mcp", "add", "mika", *options]
    return shlex.join([*prefix, "--", *command])


def app_hint(
    config: Config, *, script: Path | None = None, view_only: bool = False
) -> tuple[Snapshot, bytes]:
    script = script or cli_path()
    if not script:
        raise ValueError(
            "Run init via this environment's mika executable to suggest it to Mika.app"
        )
    if not script.is_absolute() or not script.is_file() or not os.access(script, os.X_OK):
        raise ValueError("Expected an absolute path to an executable CLI")
    env = _paths(config)
    if home := os.getenv("MIKA_HOME"):
        env["MIKA_HOME"] = str(_path(home, Path.home()).absolute())
    if os.getenv("MIKA_RECORDER"):
        env["MIKA_RECORDER"] = config.record.helper_path
    path = Path.home() / "Library/Application Support/Mika/cli.json"
    reject_links(path)
    if path.resolve() in (config.config_path.resolve(), config.db_path.resolve(), script.resolve()):
        raise ValueError("Mika.app suggestion conflicts with storage")
    data = {"cli": str(script), "environment": env}
    if view_only:
        data["view_only"] = True
    return Snapshot.read(path), (json.dumps(data, ensure_ascii=False) + "\n").encode()


def write_hint(source: Snapshot, content: bytes):
    reject_links(source.path)
    mkdir_private(source.path.parent)
    info = source.path.parent.lstat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        raise ValueError("Mika.app suggestion directory must be owned by you with mode 0700")
    if source.content is not None and stat.S_IMODE(source.path.lstat().st_mode) != 0o600:
        raise ValueError("Existing cli.json must have mode 0600")
    source.publish(content, backup=False)
