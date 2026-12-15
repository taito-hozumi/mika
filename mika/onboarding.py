"""Plan without side effects, collect individual approvals, then apply locally."""

import argparse
import io
import json
import os
import platform
import shlex
import shutil
import sqlite3
import subprocess
import sys
from contextlib import closing, redirect_stdout
from dataclasses import asdict
from pathlib import Path

from mika import asr_backend, integrations, model_fetch, recorder
from mika.config import (
    _ENV_FIELDS,
    Config,
    _looks_like_path,
    config_paths,
    load_config,
    parse_config,
)
from mika.init_config import Snapshot, candidate, updated, value
from mika.model_catalog import CATALOG
from mika.onnx_backend import resolve_model_dir

PROFILES = ("speech", "record", "storage")
RECORDER = Path(__file__).resolve().parents[1] / "recorder"
SYNC = "uv sync --locked --extra setup --extra mcp --extra asr --extra search"


class UsageError(ValueError):
    pass


def arguments(parser: argparse.ArgumentParser):
    parser.allow_abbrev = False
    parser.add_argument("--profile", choices=PROFILES)
    for flag, description in (
        ("plan", "inspect prerequisites and changes without writing, building or fetching"),
        ("non-interactive", "require explicit --apply and one --accept per download"),
        ("apply", "allow configuration, DB migration and recovery of interrupted sessions"),
        ("offline", "forbid model downloads"),
        ("disable-vad", "transcribe all audio without voice detection"),
        ("write-cli", "suggest this CLI to Mika.app (does not enable it)"),
        ("write-cli-only", "write only the Mika.app suggestion, without setup or recovery"),
        ("view-only", "suggest monitoring only (with --write-cli-only)"),
        ("json", "emit one JSON result"),
    ):
        parser.add_argument("--" + flag, action="store_true", help=description)
    for flag, metavar, description in (
        ("fetch", "ID[,ID...]", "request downloads: " + ", ".join(CATALOG)),
        ("accept", "ID@DIGEST", "approve this exact catalog entry"),
        ("local", "ID=/PATH", "use a local model (origin unverified)"),
        ("replace", "SECTION.KEY", "approve replacing an existing setting"),
    ):
        parser.add_argument(
            "--" + flag, action="append", default=[], metavar=metavar, help=description
        )
    parser.add_argument("--config-sha256", help="pin existing TOML bytes from --plan")
    parser.add_argument("--cli-path", type=Path, help="absolute CLI path for --write-cli-only")
    parser.add_argument("--helper", help="absolute path to an installed recording helper")
    parser.add_argument("--build-recorder", metavar="/PATH", help="build this checkout's recorder")
    parser.add_argument(
        "--print-mcp", choices=integrations.CLIENTS, help="print only, never register"
    )


def _ask(prompt: str) -> str:
    print(prompt, end=" ", file=sys.stderr, flush=True)
    try:
        return input().strip()
    except EOFError:
        raise UsageError("Cancelled at end of input") from None


def _yes(prompt: str) -> bool:
    return _ask(prompt + " [y/N]").lower() in {"yes", "y"}


def _prompt(args, config, fetch, local):
    args.profile = args.profile or _ask("Profile [speech] / record / storage?") or "speech"
    if args.profile not in PROFILES:
        raise UsageError("Unknown profile")
    if args.profile != "storage" and not (args.helper or args.build_recorder):
        try:
            helper = recorder.find_helper(config)
        except recorder.RecorderError as exc:
            print(exc, file=sys.stderr)
            helper = None
        if helper and not config.record.helper_path and helper != recorder._checkout_helper():
            if _yes(f"Save the helper found on PATH for Mika.app? {helper.absolute()}"):
                args.helper = str(helper.absolute())
        if not helper:
            if (RECORDER / "Package.swift").is_file() and _yes(
                f"Build the local helper with swift build -c release --package-path {RECORDER}?"
            ):
                args.build_recorder = str(RECORDER)
            else:
                args.helper = _ask("Installed helper absolute path (empty to skip):") or None
    if args.profile == "speech" and not config.record.transcribe:
        args.replace = [key for key in args.replace if key != "record.transcribe"]
        if _yes("Enable transcription (record.transcribe) for speech?"):
            args.replace.append("record.transcribe")
    for name, model in CATALOG.items():
        if name in fetch or name in local or value(config, model.key):
            continue
        if name in ("asr", "vad") and args.profile != "speech":
            continue
        if name == "vad" and (args.disable_vad or not config.vad.enabled):
            continue
        if name in ("embedding", "reranker") and args.profile == "storage":
            continue
        optional = "Optional " if name in ("embedding", "reranker") else ""
        choice = "absolute path" if args.offline else "fetch / absolute path"
        reply = _ask(f"{optional}{model.label}: {choice} / [skip]?")
        if reply == "fetch" and not args.offline:
            fetch.append(name)
        elif reply not in ("", "skip"):
            local[name] = reply
        elif name == "vad":
            args.disable_vad = _yes("Disable VAD and transcribe every chunk (higher load)?")
    if not args.write_cli and integrations.cli_path():
        args.write_cli = _yes("Suggest this CLI and storage paths in Mika.app settings?")


def _inputs(args):
    if args.plan and args.apply:
        raise UsageError("Choose --plan or --apply")
    if args.offline and args.fetch:
        raise UsageError("--offline forbids --fetch")
    if args.helper is not None and args.build_recorder is not None:
        raise UsageError("Choose --helper or --build-recorder")
    fetch = [name for group in args.fetch for name in group.split(",")]
    local = {}
    for item in args.local:
        name, sep, path = item.partition("=")
        if not sep or name in local:
            raise UsageError("Expected one --local ID=/path per model")
        local[name] = path
    if len(fetch) != len(set(fetch)) or set(local).intersection(fetch):
        raise UsageError("Choose one source per model")
    if (set(local) | set(fetch)) - CATALOG.keys():
        raise UsageError("Unknown model ID. Choose " + ", ".join(CATALOG))
    return fetch, local


def _absolute(raw: str) -> str:
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts:
        raise UsageError("Use an absolute local path without '..'")
    return str(path)


def _check_model(name, path):
    if not path:
        raise ValueError(f"{name} missing. Use --local {name}=/path or --fetch {name}")
    check = {"asr": asr_backend.check_asr_model_dir, "vad": asr_backend.check_vad_model}
    check.get(name, resolve_model_dir)(path)


def _inspect(args, config: Config, fetch, local, result):
    from mika.cli import _missing_search_modules

    problems = result["blockers"]
    data = config.data_dir
    parent = next(p for p in (data, *data.parents) if p.exists())
    free = shutil.disk_usage(parent).free
    config_parent = next(p for p in config.config_path.parents if p.exists())
    for folder in (parent, config_parent):
        if not folder.is_dir() or not os.access(folder, os.W_OK | os.X_OK):
            problems.append(f"Directory unavailable: {folder}")
    if problem := recorder.audio_dir_problem(config):
        problems.append(problem)
    if config.db_path.is_symlink() or config.db_path == config.config_path:
        problems.append("Unsafe or conflicting DB path")
    result.update(
        system=platform.system(),
        cpu=platform.machine(),
        macos=platform.mac_ver()[0],
        free_bytes=free,
        sqlite=sqlite3.sqlite_version,
    )
    try:
        with closing(sqlite3.connect(":memory:")) as probe:
            probe.execute("CREATE VIRTUAL TABLE probe USING fts5(text, tokenize='trigram')")
    except sqlite3.Error as exc:
        problems.append(f"SQLite FTS5 trigram unavailable: {exc}")
    required = set(local) | set(fetch)
    if args.profile == "speech":
        required.add("asr")
        if config.vad.enabled:
            required.add("vad")
        if not config.record.transcribe:
            problems.append(
                "record.transcribe is false. Use --replace record.transcribe "
                "and --config-sha256 to enable it"
            )
    for name in sorted(required - set(fetch)):
        try:
            _check_model(name, value(config, CATALOG[name].key))
        except ValueError as exc:
            problems.append(f"{name}: {exc}")
    missing = {
        "asr": asr_backend.missing_modules(asr_backend.ASR_MODULES),
        "vad": asr_backend.missing_modules(asr_backend.VAD_MODULES),
        "search": _missing_search_modules(),
        "setup": asr_backend.missing_modules(["tomlkit"]),
        "mcp": asr_backend.missing_modules(["mcp"]),
    }
    result["missing_modules"] = missing
    for key, ids in (("asr", {"asr"}), ("vad", {"vad"}), ("search", {"embedding", "reranker"})):
        if required & ids and missing[key]:
            problems.append(f"Missing {', '.join(missing[key])}. Run {SYNC}")
    if args.profile != "storage" or args.helper or args.build_recorder:
        if reason := recorder.platform_problem():
            problems.append(reason)
        if args.build_recorder:
            result["build"] = ["swift", "build", "-c", "release", "--package-path", str(RECORDER)]
            if not shutil.which("swift"):
                problems.append("Install Swift before building the helper")
        else:
            try:
                helper = recorder.find_helper(config)
            except recorder.RecorderError as exc:
                problems.append(str(exc))
            else:
                if helper:
                    result["helper"] = str(helper.absolute())
                else:
                    problems.append(
                        "Use --helper /path/to/mika-recorder or build in a checkout: "
                        f"swift build -c release --package-path {shlex.quote(str(RECORDER))}"
                    )


def _plan(args, source, config, fetch, local, result):
    raw = source.raw()
    changes = {}
    downloads = []
    models = []
    result.update(
        profile=args.profile,
        config=str(source.path),
        config_sha256=source.digest,
        data_dir=str(config.data_dir),
        models=models,
        blockers=[],
        overrides=[name for name in _ENV_FIELDS if name in os.environ],
        local_unverified=local.copy(),
    )
    if args.disable_vad:
        if "vad" in local or "vad" in fetch:
            raise UsageError("--disable-vad conflicts with a VAD model request")
        changes["vad.enabled"] = False
    if args.profile == "record" and (source.content is None or "record.transcribe" in args.replace):
        changes["record.transcribe"] = False
    if args.profile == "speech" and "record.transcribe" in args.replace:
        changes["record.transcribe"] = True
    if args.helper is not None:
        changes["record.helper_path"] = _absolute(args.helper)
    if args.build_recorder is not None:
        path = Path(_absolute(args.build_recorder))
        if path not in (RECORDER, RECORDER.parent) or not (RECORDER / "Package.swift").is_file():
            raise UsageError("--build-recorder requires this installation's source checkout")
        changes["record.helper_path"] = str(RECORDER / ".build/release" / recorder.HELPER_NAME)
    for name, path in local.items():
        changes[CATALOG[name].key] = _absolute(path)
    for name in fetch:
        model = CATALOG[name]
        cached = model_fetch.cached(model, config.data_dir)
        if not cached:
            downloads.append(model)
        dest = str(model.path(config.data_dir))
        models.append(
            dict(
                **asdict(model),
                size=model.size,
                destination=dest,
                accept=model.consent,
                cached=cached,
            )
        )
        changes[model.key] = dest
        if name in ("embedding", "reranker"):
            changes[model.key.removesuffix("_path")] = model.label
    changes = {k: v for k, v in changes.items() if value(config, k) != v}
    result["changes"] = changes
    replaced = []
    for key in changes:
        section, field = key.split(".")
        old = raw.get(section, {}).get(field, "")
        if old != "" or (
            key == "asr.model_path" and _looks_like_path(raw.get("asr", {}).get("model", ""))
        ):
            replaced.append(key)
    result["replace_required"] = replaced
    result["previous"] = {key: value(config, key) for key in changes}
    proposed = parse_config(updated(raw, changes), os.environ)
    for name, model in CATALOG.items():
        if name not in fetch and (path := value(proposed, model.key)):
            result["local_unverified"][name] = path
    for key, new in changes.items():
        if value(proposed, key) != new:
            result["blockers"].append(f"Environment override prevents changing {key}")
    _inspect(args, proposed, fetch, local, result)
    result["download_bytes"] = sum(model.size for model in downloads)
    if result["download_bytes"] > result["free_bytes"]:
        result["blockers"].append("Insufficient disk space for downloads")
    if changes and source.content is not None and result["missing_modules"]["setup"]:
        result["blockers"].append("Existing TOML edits require --extra setup")
    if downloads:
        result["privacy"] = "Hosts see your IP and requested files. No recordings are sent."
    return proposed, downloads


def _check_accepts(args, result):
    accepted = set(args.accept)
    if len(accepted) != len(args.accept) or accepted - {m["accept"] for m in result["models"]}:
        raise UsageError("Invalid, stale, duplicate or extra --accept")
    return accepted


def _authorize(args, source, result, downloads, interactive):
    if args.config_sha256 is not None and args.config_sha256 != source.digest:
        raise UsageError("Stale --config-sha256. Re-run --plan")
    if not interactive and (
        set(args.replace) != set(result["replace_required"])
        or (args.replace and not args.config_sha256)
    ):
        raise UsageError(
            "Existing values require exact --replace keys and --config-sha256 from --plan"
        )
    accepted = _check_accepts(args, result)
    if not interactive and not args.apply:
        raise UsageError("Use --apply to perform changes or --plan to inspect")
    if interactive and result["blockers"]:
        raise ValueError("Resolve prerequisites before applying")
    for model in downloads:
        if model.consent not in accepted:
            if not interactive or not _yes(
                f"Reviewed source and license for {model.label}? Fetch {model.consent}?"
            ):
                raise UsageError(f"Missing approval: --accept {model.consent}")
    if result["blockers"]:
        raise ValueError("Resolve prerequisites before applying")
    if interactive:
        if not _yes("Apply the displayed configuration and selected local changes?"):
            raise UsageError("Configuration declined")
        if not _yes("Initialize or migrate storage and recover interrupted recordings?"):
            raise UsageError("Storage changes declined")


def _summary(result):
    lines = [f"Mika init · {result['stage']}"]
    if "profile" in result:
        lines += [
            f"Profile: {result['profile']}",
            f"Config: {result['config']}",
            f"Data: {result['data_dir']}",
        ]
    if result["stage"] != "complete":
        if "system" in result:
            lines.append(
                f"{result['system']} {result['macos']} {result['cpu']} · "
                f"SQLite {result['sqlite']} · {result['free_bytes']:,} bytes free"
            )
        if result.get("config_sha256"):
            lines.append(f"--config-sha256 {result['config_sha256']}")
        if result.get("helper"):
            lines.append(f"Helper: {result['helper']}")
        if result.get("build"):
            lines.append(shlex.join(result["build"]))
        if result.get("privacy"):
            lines.append(f"{result['download_bytes']:,} bytes to fetch. {result['privacy']}")
        for model in result.get("models", []):
            lines.append(f"{model['label']} · {model['size']:,} bytes · {model['memory']}")
            lines.append(model["license"])
            sources = dict.fromkeys(f["url"].removesuffix(f["name"]) for f in model["files"])
            lines.extend(f"  {source}" for source in sources)
            lines.append("  Verified cache" if model["cached"] else f"  --accept {model['accept']}")
            lines.append(f"  → {model['destination']}")
        for name, path in result.get("local_unverified", {}).items():
            lines.append(f"{name}: {path} (local, origin unverified)")
        if result.get("overrides"):
            lines.append("Environment overrides: " + ", ".join(result["overrides"]))
        for key, new in result.get("changes", {}).items():
            lines.append(f"{key}: {result['previous'][key]!r} → {new!r}")
        lines.extend(
            f"Overwrite: {key} (non-interactive: --replace {key})"
            for key in result.get("replace_required", [])
        )
        lines.extend(f"Blocked: {msg}" for msg in result.get("blockers", []))
    if result.get("cli_json"):
        lines.append(f"Mika.app suggestion: {result['cli_json']}")
        if result.get("app_unsupported_overrides"):
            lines.append("App ignores: " + ", ".join(result["app_unsupported_overrides"]))
    if result.get("backup"):
        lines.append(f"Original: {result['backup']}")
    lines.extend(result.get("doctor", []))
    lines.extend(result.get("next", []))
    if "mcp" in result:
        command = result["mcp"]
        lines.append(
            command if isinstance(command, str) else json.dumps(command, ensure_ascii=False)
        )
    if "error" in result:
        lines += [result["error"], result["retry"]]
    return "\n".join(lines)


def _run(args, result):
    from mika import cli

    if args.write_cli_only:
        if any(
            v not in (False, None, [])
            for k, v in vars(args).items()
            if k not in ("command", "write_cli_only", "cli_path", "view_only", "json")
        ):
            raise UsageError("--write-cli-only is a standalone operation")
        result["stage"] = "Mika.app suggestion"
        hint = integrations.app_hint(load_config(), script=args.cli_path, view_only=args.view_only)
        integrations.write_hint(*hint)
        result.update(stage="complete", cli_json=str(hint[0].path))
        return result
    if args.cli_path or args.view_only:
        raise UsageError("--cli-path and --view-only require --write-cli-only")
    if args.print_mcp:
        if any(
            v not in (False, None, [])
            for k, v in vars(args).items()
            if k not in ("command", "print_mcp", "json")
        ):
            raise UsageError("--print-mcp is a standalone operation")
        print(integrations.WARNING, file=sys.stderr)
        return integrations.mcp(load_config(), args.print_mcp)
    interactive = not args.plan and not args.non_interactive
    if interactive and not sys.stdin.isatty():
        raise UsageError("Use --non-interactive or --plan outside a terminal")
    fetch, local = _inputs(args)
    source = Snapshot.read(config_paths(os.environ)[0])
    config = parse_config(source.raw(), os.environ)
    if interactive:
        _prompt(args, config, fetch, local)
    args.profile = args.profile or "speech"
    proposed, downloads = _plan(args, source, config, fetch, local, result)
    hint = integrations.app_hint(proposed) if args.write_cli else None
    if hint:
        result["cli_json"] = str(hint[0].path)
        result["app_unsupported_overrides"] = [
            n for n in result["overrides"] if n != "MIKA_RECORDER"
        ]
    if args.plan:
        _check_accepts(args, result)
        return result
    if interactive:
        print(_summary(result), file=sys.stderr)
    result["stage"] = "approval"
    _authorize(args, source, result, downloads, interactive)
    result["stage"] = "prepare"
    content = candidate(source, result["changes"])
    source.check()
    if args.build_recorder:
        result["stage"] = "build"
        subprocess.run(result["build"], check=True, stdout=sys.stderr, stdin=subprocess.DEVNULL)
        recorder.find_helper(proposed)
    for model in downloads:
        result["stage"] = f"fetch {model.id}"
        print(f"Fetching {model.label} ({model.size} bytes)", file=sys.stderr)
        model_fetch.install(model, config.data_dir, approved=model.consent)
    result["stage"] = "configuration"
    backup = source.publish(content)
    result["backup"] = str(backup) if backup else None
    if load_config() != proposed:
        raise ValueError("Configuration changed after publication")
    result["stage"] = "configuration saved, DB incomplete"
    result["retry"] = "mika setup"
    cli.initialize_storage(proposed)
    result.pop("retry")
    if hint:
        result["stage"] = "Mika.app suggestion"
        integrations.write_hint(*hint)
    result["stage"] = "checks"
    report = io.StringIO()
    with redirect_stdout(report):
        result["doctor_exit"] = cli.doctor(probe_helper=args.profile != "storage")
    result["doctor"] = report.getvalue().splitlines()
    if args.profile == "speech":
        result["next"] = [
            "mika record --source mic --rotate-seconds 10",
            "Press Ctrl+C once and wait, then run mika tail",
            "If empty, check mika status and mika worker --once",
        ]
    elif args.profile == "record":
        result["next"] = ["mika record --no-transcribe"]
    else:
        result["next"] = ["mika status"]
    if {"embedding", "reranker"} & (set(fetch) | set(local)):
        result["next"].append("mika index")
    if args.profile != "storage" and result["doctor_exit"]:
        result["retry"] = "Check mika doctor before recording"
        raise ValueError("Configuration saved. Local checks failed")
    if interactive:
        client = _ask_optional_mcp()
        if client:
            print(integrations.WARNING, file=sys.stderr)
            result["mcp"] = integrations.mcp(proposed, client)
    result["stage"] = "complete"
    return result


def _ask_optional_mcp():
    try:
        answer = _ask("Print MCP instructions? claude-code / codex / claude-desktop / [skip]")
    except UsageError:
        return None
    return answer if answer in integrations.CLIENTS else None


def run(args) -> int:
    result = {"stage": "plan"}
    code = 0
    try:
        output = _run(args, result)
    except (
        ValueError,
        OSError,
        sqlite3.Error,
        subprocess.SubprocessError,
        recorder.RecorderError,
        KeyboardInterrupt,
    ) as exc:
        code = (
            130 if isinstance(exc, KeyboardInterrupt) else 2 if isinstance(exc, UsageError) else 1
        )
        result["error"] = str(exc) or "Interrupted"
        result.setdefault("retry", "Review mika init --plan and retry")
        output = result
    if output is result and not args.json:
        print(_summary(result), file=sys.stderr if code else sys.stdout)
    elif isinstance(output, str) and not args.json:
        print(output)
    else:
        print(
            json.dumps(output, ensure_ascii=False, indent=None if args.json else 2),
            file=sys.stderr if code and not args.json else sys.stdout,
        )
    return code
