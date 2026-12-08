"""Load settings without creating files or directories."""

import json
import math
import os
import tomllib
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from mika.storage import broken_link, mkdir_private


class ConfigError(ValueError):
    """An invalid or unreadable configuration."""


@dataclass(frozen=True)
class Asr:
    model: str = "Qwen3-ASR-1.7B-8bit"
    residency: Literal["resident", "release_when_idle"] = "resident"
    idle_release_seconds: int = 60


@dataclass(frozen=True)
class Vad:
    enabled: bool = True
    threshold: float = 0.5


@dataclass(frozen=True)
class Search:
    # Model names key stored vectors; the paths point to local ONNX model directories.
    # An empty path keeps that stage off. Mika never downloads models.
    embedding_model: str = "ruri-v3-30m"
    embedding_model_path: str = ""
    reranker_model: str = "japanese-reranker-xsmall-v2"
    reranker_model_path: str = ""
    rerank_candidates: int = 30
    idle_release_seconds: int = 300


@dataclass(frozen=True)
class AgentLogs:
    enabled: bool = False
    claude_code: bool = False
    codex: bool = False
    claude_code_paths: tuple[str, ...] = ()
    codex_paths: tuple[str, ...] = ()

    def enabled_sources(self) -> tuple[Literal["claude_code", "codex"], ...]:
        if not self.enabled:
            return ()
        sources = []
        if self.claude_code:
            sources.append("claude_code")
        if self.codex:
            sources.append("codex")
        return tuple(sources)


@dataclass(frozen=True)
class DualMac:
    enabled: bool = False
    peer_name: str = ""


@dataclass(frozen=True)
class Config:
    config_path: Path
    data_dir: Path
    audio_retention_days: int = 7
    asr: Asr = field(default_factory=Asr)
    vad: Vad = field(default_factory=Vad)
    search: Search = field(default_factory=Search)
    agent_logs: AgentLogs = field(default_factory=AgentLogs)
    dual_mac: DualMac = field(default_factory=DualMac)

    @property
    def db_path(self) -> Path:
        return self.data_dir / "mika.sqlite3"

    @property
    def audio_dir(self) -> Path:
        return self.data_dir / "audio"


_SECTIONS = {
    "asr": Asr,
    "vad": Vad,
    "search": Search,
    "agent_logs": AgentLogs,
    "dual_mac": DualMac,
}
_ENV_FIELDS = {
    "MIKA_ASR_MODEL": ("asr", "model"),
    "MIKA_ASR_RESIDENCY": ("asr", "residency"),
    "MIKA_ASR_IDLE_RELEASE_SECONDS": ("asr", "idle_release_seconds"),
    "MIKA_VAD_ENABLED": ("vad", "enabled"),
    "MIKA_AUDIO_RETENTION_DAYS": ("audio_retention_days",),
    "MIKA_EMBEDDING_MODEL": ("search", "embedding_model"),
    "MIKA_EMBEDDING_MODEL_PATH": ("search", "embedding_model_path"),
    "MIKA_RERANKER_MODEL_PATH": ("search", "reranker_model_path"),
    "MIKA_AGENT_LOGS_ENABLED": ("agent_logs", "enabled"),
}


def _value(name, value, default):
    expected = type(default)
    if expected is tuple:
        if not isinstance(value, list) or not all(
            isinstance(item, str) and item.strip() and "\x00" not in item for item in value
        ):
            raise ConfigError(f"{name}: expected an array of non-empty file paths")
        return tuple(value)
    numeric_threshold = expected is float and type(value) in (int, float)
    if type(value) is not expected and not numeric_threshold:
        raise ConfigError(f"{name}: expected {expected.__name__}")
    if name == "asr.residency" and value not in ("resident", "release_when_idle"):
        raise ConfigError(f"{name}: expected resident or release_when_idle")
    if name in ("asr.model", "search.embedding_model", "search.reranker_model") and (
        not value.strip()
    ):
        raise ConfigError(f"{name}: expected a non-empty model name")
    if name in ("search.embedding_model_path", "search.reranker_model_path") and (
        "\x00" in value or (value and not value.strip())
    ):
        raise ConfigError(f"{name}: expected a local directory path or an empty string")
    if name == "search.rerank_candidates" and not 1 <= value <= 200:
        raise ConfigError(f"{name}: expected an integer from 1 to 200")
    if expected is int and value < 0:
        raise ConfigError(f"{name}: expected a non-negative integer")
    if expected is float:
        if not 0 <= value <= 1 or not math.isfinite(value):
            raise ConfigError(f"{name}: expected a number between 0 and 1")
        return float(value)
    return value


def _env_value(raw, default):
    if type(default) is str:
        return raw
    if type(default) is bool:
        if raw.lower() in ("true", "false"):
            return raw.lower() == "true"
        raise ConfigError("expected true or false")
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError("expected an integer") from exc


def _path(raw: str, home: Path) -> Path:
    if raw == "~":
        return home
    if raw.startswith("~/"):
        return home / raw[2:]
    return Path(raw)


def load_config(environ: Mapping[str, str] | None = None) -> Config:
    env = os.environ if environ is None else environ
    home = Path(env["HOME"]) if env.get("HOME") else Path.home()
    xdg_config = _path(env.get("XDG_CONFIG_HOME") or str(home / ".config"), home)
    xdg_data = _path(env.get("XDG_DATA_HOME") or str(home / ".local/share"), home)
    base = _path(env["MIKA_HOME"], home) if env.get("MIKA_HOME") else None
    config_path = base / "config.toml" if base is not None else xdg_config / "mika/config.toml"
    data_dir = base / "data" if base is not None else xdg_data / "mika"
    config_path = _path(env.get("MIKA_CONFIG") or str(config_path), home).absolute()
    data_dir = _path(env.get("MIKA_DATA_DIR") or str(data_dir), home).absolute()
    try:
        with config_path.open("rb") as source:
            raw = tomllib.load(source)
    except FileNotFoundError as exc:
        if (link := broken_link(config_path)) is not None:
            raise ConfigError(f"{config_path}: broken symbolic link: {link}") from exc
        raw = {}
    except (OSError, ValueError) as exc:
        raise ConfigError(f"{config_path}: {exc}") from exc

    defaults = Config(config_path, data_dir)
    values = {"audio_retention_days": defaults.audio_retention_days}
    for section, schema in _SECTIONS.items():
        values[section] = {item.name: item.default for item in fields(schema)}

    for key, item in raw.items():
        if key not in values:
            raise ConfigError(f"unknown setting: {key}")
        if key in _SECTIONS:
            if not isinstance(item, dict):
                raise ConfigError(f"{key}: expected a table")
            for setting, value in item.items():
                name = f"{key}.{setting}"
                if setting not in values[key]:
                    raise ConfigError(f"unknown setting: {name}")
                values[key][setting] = _value(name, value, values[key][setting])
        else:
            values[key] = _value(key, item, values[key])

    for name, keys in _ENV_FIELDS.items():
        if name not in env:
            continue
        target = values if len(keys) == 1 else values[keys[0]]
        key = keys[-1]
        default = target[key]
        try:
            target[key] = _value(".".join(keys), _env_value(env[name], default), default)
        except ConfigError as exc:
            raise ConfigError(f"{name}: {exc}") from exc

    logs = values["agent_logs"]
    for key in ("claude_code_paths", "codex_paths"):
        logs[key] = tuple(str(config_path.parent / _path(item, home)) for item in logs[key])
    search = values["search"]
    for key in ("embedding_model_path", "reranker_model_path"):
        if search[key]:
            path = _path(search[key], home)
            if f"MIKA_{key.upper()}" in env:
                path = path.absolute()
            else:
                path = config_path.parent / path
            search[key] = str(path)

    return Config(
        config_path=config_path,
        data_dir=data_dir,
        audio_retention_days=values["audio_retention_days"],
        **{section: schema(**values[section]) for section, schema in _SECTIONS.items()},
    )


def create_default_config(path: Path) -> None:
    """Publish a complete default TOML file if no configuration is present."""
    if path.exists():
        return
    defaults = Config(path, path.parent)
    lines = [f"audio_retention_days = {defaults.audio_retention_days}"]
    for section in _SECTIONS:
        lines.extend(("", f"[{section}]"))
        for key, value in asdict(getattr(defaults, section)).items():
            lines.append(f"{key} = {json.dumps(value, ensure_ascii=False)}")
    mkdir_private(path.parent)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent) as temp:
        os.fchmod(temp.fileno(), 0o600)
        temp.write("\n".join(lines) + "\n")
        temp.flush()
        try:
            os.link(temp.name, path)
        except FileExistsError:
            path.stat()
