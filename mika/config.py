"""Load settings without creating files or directories."""

import json
import math
import os
import re
import tomllib
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from mika.storage import broken_link, mkdir_private


class ConfigError(ValueError):
    """An invalid or unreadable configuration."""


@dataclass(frozen=True)
class Asr:
    # model is only a label (mika doctor shows it); model_path selects the pre-downloaded
    # local MLX model directory. An empty path leaves transcription off.
    model: str = "Qwen3-ASR-1.7B-8bit"
    model_path: str = ""
    # Empty means automatic language detection; otherwise a name such as "Japanese".
    language: str = ""
    residency: Literal["resident", "release_when_idle"] = "resident"
    idle_release_seconds: int = 60


@dataclass(frozen=True)
class Vad:
    enabled: bool = True
    threshold: float = 0.5
    # A local Silero VAD ONNX file. Required while VAD is enabled.
    model_path: str = ""


@dataclass(frozen=True)
class Record:
    source: Literal["mic", "system", "both"] = "mic"
    rotate_seconds: int = 60
    # Empty looks for the checkout's recorder build, then mika-recorder on PATH
    # (MIKA_RECORDER, when set, overrides this value).
    helper_path: str = ""
    transcribe: bool = True
    exclude_media_apps: bool = True
    exclude_bundle_ids: list[str] = field(default_factory=list)
    exclude_bundle_prefixes: list[str] = field(default_factory=list)
    yield_check_command: list[str] = field(default_factory=list)
    yield_poll_seconds: int = 30
    yield_resume_confirmations: int = 3
    daily_split_hour: int | None = None


@dataclass(frozen=True)
class Search:
    # Model names key stored vectors; the paths point to local ONNX model directories.
    # An empty path keeps that stage off.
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
class Context:
    enabled: bool = False
    exclude_bundle_ids: tuple[str, ...] = ()
    retention_days: int = 0
    helper_path: str = ""
    titles_enabled: bool = False
    title_allow_bundle_ids: tuple[str, ...] = ()
    exclude_title_patterns: tuple[str, ...] = ()
    mcp_enabled: bool = False
    mcp_titles: bool = False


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
    record: Record = field(default_factory=Record)
    search: Search = field(default_factory=Search)
    agent_logs: AgentLogs = field(default_factory=AgentLogs)
    context: Context = field(default_factory=Context)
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
    "record": Record,
    "search": Search,
    "agent_logs": AgentLogs,
    "context": Context,
    "dual_mac": DualMac,
}
_ENV_FIELDS = {
    "MIKA_ASR_MODEL": ("asr", "model"),
    "MIKA_ASR_MODEL_PATH": ("asr", "model_path"),
    "MIKA_ASR_LANGUAGE": ("asr", "language"),
    "MIKA_ASR_RESIDENCY": ("asr", "residency"),
    "MIKA_ASR_IDLE_RELEASE_SECONDS": ("asr", "idle_release_seconds"),
    "MIKA_VAD_ENABLED": ("vad", "enabled"),
    "MIKA_VAD_MODEL_PATH": ("vad", "model_path"),
    "MIKA_RECORDER": ("record", "helper_path"),
    "MIKA_AUDIO_RETENTION_DAYS": ("audio_retention_days",),
    "MIKA_EMBEDDING_MODEL": ("search", "embedding_model"),
    "MIKA_EMBEDDING_MODEL_PATH": ("search", "embedding_model_path"),
    "MIKA_RERANKER_MODEL_PATH": ("search", "reranker_model_path"),
    "MIKA_AGENT_LOGS_ENABLED": ("agent_logs", "enabled"),
}


def _value(name, value, default):
    expected = type(default)
    if name == "record.daily_split_hour":
        if type(value) is not int or not 0 <= value <= 23:
            raise ConfigError(f"{name}: expected an integer from 0 to 23")
        return value
    if name in ("record.yield_poll_seconds", "record.yield_resume_confirmations"):
        if type(value) is not int or value < 1:
            raise ConfigError(f"{name}: expected a positive integer")
        return value
    if name == "record.yield_check_command":
        if not isinstance(value, list) or not all(
            isinstance(arg, str) and arg.strip() and "\x00" not in arg for arg in value
        ):
            raise ConfigError(f"{name}: expected an array of non-empty command arguments")
        return list(value)
    if name == "context.exclude_title_patterns":
        if (
            not isinstance(value, list)
            or len(value) > 32
            or not all(
                isinstance(item, str) and item.strip() and len(item) <= 128 for item in value
            )
        ):
            raise ConfigError(f"{name}: expected up to 32 patterns of 1 to 128 characters")
        try:
            for pattern in value:
                re.compile(pattern)
        except (re.error, OverflowError, RecursionError):
            raise ConfigError(f"{name}: invalid regular expression") from None
        return tuple(value)
    if name in (
        "context.exclude_bundle_ids",
        "context.title_allow_bundle_ids",
        "record.exclude_bundle_ids",
        "record.exclude_bundle_prefixes",
    ):
        if (
            not isinstance(value, list)
            or len(value) > 32
            or not all(
                isinstance(item, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,255}", item)
                for item in value
            )
        ):
            raise ConfigError(f"{name}: expected up to 32 bundle identifiers")
        if name.startswith("record."):
            return list(value)
        return tuple(item.lower() for item in value)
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
    if name in _PATH_SETTINGS and ("\x00" in value or (value and not value.strip())):
        kind = (
            "file"
            if name in ("vad.model_path", "record.helper_path", "context.helper_path")
            else "directory"
        )
        raise ConfigError(f"{name}: expected a local {kind} path or an empty string")
    if name == "asr.language" and ("\x00" in value or value != value.strip()):
        raise ConfigError(f"{name}: expected a language name such as Japanese, or empty for auto")
    if name == "record.source" and value not in ("mic", "system", "both"):
        raise ConfigError(f"{name}: expected mic, system or both")
    if name == "record.rotate_seconds" and not 1 <= value <= 86_400:
        raise ConfigError(f"{name}: expected an integer from 1 to 86400")
    if name == "search.rerank_candidates" and not 1 <= value <= 200:
        raise ConfigError(f"{name}: expected an integer from 1 to 200")
    if name == "context.retention_days" and not 0 <= value <= 3650:
        raise ConfigError(f"{name}: expected an integer from 0 to 3650")
    if expected is int and value < 0:
        raise ConfigError(f"{name}: expected a non-negative integer")
    if expected is float:
        if not 0 <= value <= 1 or not math.isfinite(value):
            raise ConfigError(f"{name}: expected a number between 0 and 1")
        return float(value)
    return value


# Local file or directory settings, resolved against the config file's directory
# (or the current directory when given through the environment).
_PATH_SETTINGS = {
    "asr.model_path": "MIKA_ASR_MODEL_PATH",
    "vad.model_path": "MIKA_VAD_MODEL_PATH",
    "record.helper_path": "MIKA_RECORDER",
    "context.helper_path": None,
    "search.embedding_model_path": "MIKA_EMBEDDING_MODEL_PATH",
    "search.reranker_model_path": "MIKA_RERANKER_MODEL_PATH",
}


def _looks_like_path(value: str) -> bool:
    return value.startswith(("/", "~", "./", "../"))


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


def _convert_legacy_asr_model(asr: dict) -> bool:
    """Move a path-like asr.model into an empty asr.model_path; return whether it moved."""
    if asr["model_path"] or not _looks_like_path(asr["model"]):
        return False
    asr["model_path"] = asr["model"]
    asr["model"] = Path(asr["model"].rstrip("/")).name or Asr.model
    return True


def config_paths(env: Mapping[str, str]) -> tuple[Path, Path]:
    home = Path(env["HOME"]) if env.get("HOME") else Path.home()
    xdg_config = _path(env.get("XDG_CONFIG_HOME") or str(home / ".config"), home)
    xdg_data = _path(env.get("XDG_DATA_HOME") or str(home / ".local/share"), home)
    base = _path(env["MIKA_HOME"], home) if env.get("MIKA_HOME") else None
    config_path = base / "config.toml" if base is not None else xdg_config / "mika/config.toml"
    data_dir = base / "data" if base is not None else xdg_data / "mika"
    config_path = _path(env.get("MIKA_CONFIG") or str(config_path), home).absolute()
    data_dir = _path(env.get("MIKA_DATA_DIR") or str(data_dir), home).absolute()
    return config_path, data_dir


def load_config(environ: Mapping[str, str] | None = None) -> Config:
    env = os.environ if environ is None else environ
    config_path, _ = config_paths(env)
    try:
        with config_path.open("rb") as source:
            raw = tomllib.load(source)
    except FileNotFoundError as exc:
        if (link := broken_link(config_path)) is not None:
            raise ConfigError(f"{config_path}: broken symbolic link: {link}") from exc
        raw = {}
    except (OSError, ValueError) as exc:
        raise ConfigError(f"{config_path}: {exc}") from exc

    return parse_config(raw, env)


def parse_config(raw: dict, env: Mapping[str, str]) -> Config:
    config_path, data_dir = config_paths(env)
    home = Path(env["HOME"]) if env.get("HOME") else Path.home()
    defaults = Config(config_path, data_dir)
    values = {"audio_retention_days": defaults.audio_retention_days}
    for section in _SECTIONS:
        values[section] = asdict(getattr(defaults, section))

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
    # Before 0.1.0, asr.model held the local model path. Convert it while the value still
    # comes from the file, so environment variables override the converted path as usual.
    _convert_legacy_asr_model(values["asr"])

    # Where each path setting came from: relative paths from the file resolve against the
    # config file's directory, those from the environment against the current directory.
    from_env: set[str] = set()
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
        from_env.add(".".join(keys))
    asr = values["asr"]
    if "MIKA_ASR_MODEL" in env and "MIKA_ASR_MODEL_PATH" not in env:
        if _looks_like_path(asr["model"]):
            # A legacy MIKA_ASR_MODEL=/path/to/model selects the model directory and, being
            # an environment variable, overrides a model_path from the file.
            asr["model_path"] = ""
            _convert_legacy_asr_model(asr)
            from_env.add("asr.model_path")

    logs = values["agent_logs"]
    for key in ("claude_code_paths", "codex_paths"):
        logs[key] = tuple(str(config_path.parent / _path(item, home)) for item in logs[key])
    for name in _PATH_SETTINGS:
        section, key = name.split(".")
        if values[section][key]:
            path = _path(values[section][key], home)
            if name in from_env:
                path = path.absolute()
            else:
                path = config_path.parent / path
            values[section][key] = str(path)

    return Config(
        config_path=config_path,
        data_dir=data_dir,
        audio_retention_days=values["audio_retention_days"],
        **{section: schema(**values[section]) for section, schema in _SECTIONS.items()},
    )


_DEFAULT_COMMENTS = {
    "record.exclude_media_apps": "Exclude dedicated music and video apps from system audio.",
    "record.yield_check_command": "Optional local argv returning JSON with a boolean yield field.",
    "record.daily_split_hour": "Optional local hour (0-23) to restart long recordings.",
    "context.mcp_enabled": "Expose app data to MCP clients, which may send them off-device.",
    "context.mcp_titles": "Allow explicit MCP requests for permitted window titles.",
    "context.enabled": "During recording, save front and visible app names and IDs locally.",
    "context.titles_enabled": "Window titles need the context extra and Accessibility permission.",
    "context.title_allow_bundle_ids": "Empty list or known browsers keep names only.",
    "context.exclude_title_patterns": "Discard matching titles. Use up to 32 regular expressions.",
    "context.retention_days": "0 keeps history indefinitely. Delete with mika context clear.",
    "context.helper_path": "Empty uses checkout: swift build -c release --package-path context.",
    "asr.model": "A label shown by 'mika doctor'. It does not choose the model; model_path does.",
    "asr.model_path": "A local Qwen3-ASR MLX directory. Empty leaves transcription off.",
    "vad.model_path": "A local Silero VAD ONNX file, required while VAD is enabled.",
}


def default_toml(defaults: Config) -> str:
    lines = [f"audio_retention_days = {defaults.audio_retention_days}"]
    for section in _SECTIONS:
        lines.extend(("", f"[{section}]"))
        for key, value in asdict(getattr(defaults, section)).items():
            if comment := _DEFAULT_COMMENTS.get(f"{section}.{key}"):
                lines.append(f"# {comment}")
            if value is None:
                lines.append(f"# {key} = 0")
            else:
                lines.append(f"{key} = {json.dumps(value, ensure_ascii=False)}")
    return "\n".join(lines) + "\n"


def create_default_config(path: Path) -> None:
    """Publish a complete default TOML file if no configuration is present."""
    if path.exists():
        return
    mkdir_private(path.parent)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent) as temp:
        os.fchmod(temp.fileno(), 0o600)
        temp.write(default_toml(Config(path, path.parent)))
        temp.flush()
        try:
            os.link(temp.name, path)
        except FileExistsError:
            path.stat()
