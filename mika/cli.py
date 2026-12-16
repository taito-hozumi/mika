"""Command-line entry points."""

import argparse
import json
import math
import os
import platform
import sqlite3
import stat
import subprocess
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

from mika import __version__, context, db, vector_snapshot
from mika.audio import open_recording, recording_path
from mika.config import Config, ConfigError, Search, create_default_config, load_config
from mika.embeddings import (
    EmbeddingError,
    EmbeddingLoader,
    RerankerLoader,
    encode_document,
    refresh_index,
)
from mika.onnx_backend import SEARCH_INSTALL_HINT
from mika.storage import broken_link, mkdir_private

_NOT_SET_UP = "Not set up. Run 'mika setup' first."
_SEARCH_MODULES = ("numpy", "onnxruntime", "tokenizers")


def _missing_search_modules() -> list[str]:
    import importlib.util

    return [name for name in _SEARCH_MODULES if importlib.util.find_spec(name) is None]


def _require_search_extra() -> None:
    missing = _missing_search_modules()
    if missing:
        raise ConfigError(
            "the search extra is missing "
            f"({', '.join(missing)}). To enable it, {SEARCH_INSTALL_HINT}"
        )


def _embedding_loader(search: Search) -> tuple[EmbeddingLoader | None, str]:
    from mika.onnx_backend import (
        effective_embedding_model,
        model_fingerprint,
        onnx_embedding_loader,
    )

    path = search.embedding_model_path
    if not path:
        return None, search.embedding_model
    try:
        _require_search_extra()
        fingerprint = model_fingerprint(path)
        loader = onnx_embedding_loader(
            path, idle_release_seconds=search.idle_release_seconds, fingerprint=fingerprint
        )
    except (ValueError, OSError) as exc:
        raise ConfigError(f"search.embedding_model_path: {exc}") from None
    return loader, effective_embedding_model(search, fingerprint=fingerprint)


def _reranker_loader(search: Search) -> RerankerLoader | None:
    from mika.onnx_backend import onnx_reranker_loader

    path = search.reranker_model_path
    if not path:
        return None
    try:
        _require_search_extra()
        return onnx_reranker_loader(path, idle_release_seconds=search.idle_release_seconds)
    except (ValueError, OSError) as exc:
        raise ConfigError(f"search.reranker_model_path: {exc}") from None


def _mcp_search_loaders(
    search: Search,
) -> tuple[EmbeddingLoader | None, RerankerLoader | None, str]:
    def warn(stage: str, exc: ConfigError) -> None:
        reason = " ".join(str(exc).splitlines())
        print(f"mika: warning: {stage} disabled ({reason})", file=sys.stderr)

    try:
        load_embedder, model = _embedding_loader(search)
    except ConfigError as exc:
        warn("embedding", exc)
        load_embedder, model = None, search.embedding_model
    try:
        load_reranker = _reranker_loader(search)
    except ConfigError as exc:
        warn("reranking", exc)
        load_reranker = None
    return load_embedder, load_reranker, model


def _build_worker(config: Config):
    """A transcription worker for the configured local models, embedding new segments too."""
    from mika import worker

    try:
        load_embedder, model = _embedding_loader(config.search)
    except ConfigError as exc:
        reason = " ".join(str(exc).splitlines())
        print(f"mika: warning: embedding disabled ({reason})", file=sys.stderr)
        load_embedder, model = None, None
    return worker.build_worker(config, load_embedder=load_embedder, embedding_model=model)


def _recover_interrupted_sessions(config: Config) -> None:
    """Close sessions an interrupted mika record left open (see recorder.recover_sessions)."""
    from mika import recorder

    if recorder.audio_dir_problem(config) is not None:
        return
    try:
        recorder.recover_sessions(config)
    except (OSError, sqlite3.Error) as exc:
        print(f"mika: could not check for interrupted sessions: {exc}", file=sys.stderr)


def run_worker(once: bool, retry_failed: bool = False) -> int:
    from mika import worker

    config = load_config()
    if not config.db_path.exists():
        print(_NOT_SET_UP, file=sys.stderr)
        return 1
    _recover_interrupted_sessions(config)
    try:
        transcription = _build_worker(config)
    except worker.AsrSetupError as exc:
        print(f"mika: {exc}", file=sys.stderr)
        return 1
    return worker.run(config, transcription, once=once, retry_failed=retry_failed)


def _positive_float(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a number of seconds") from None
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("expected a positive number of seconds")
    return value


def _duration(raw: str) -> float:
    """--duration of mika record: what the helper accepts (recorder/PROTOCOL.md)."""
    from mika.recorder import MAX_DURATION_SECONDS

    value = _positive_float(raw)
    if value >= MAX_DURATION_SECONDS:
        raise argparse.ArgumentTypeError(f"expected fewer than {MAX_DURATION_SECONDS:.0f} seconds")
    return value


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("expected a whole number of seconds") from None
    if not 1 <= value <= 86_400:
        raise argparse.ArgumentTypeError("expected an integer from 1 to 86400")
    return value


def record(args: argparse.Namespace) -> int:
    from mika import recorder

    config = load_config()
    source = args.source or ("both" if args.system else config.record.source)
    if args.mic_suspended and source != "both":
        print("mika record: --mic-suspended requires --source both", file=sys.stderr)
        return 2
    if source == "system" and args.mic_device is not None:
        print("mika record: --mic-device requires mic or both", file=sys.stderr)
        return 2
    if problem := recorder.platform_problem():
        print(f"mika: {problem}.", file=sys.stderr)
        return 1
    try:
        helper = recorder.find_helper(config, args.helper)
    except recorder.RecorderError as exc:
        print(f"mika: {exc}", file=sys.stderr)
        return 1
    if helper is None:
        print(f"mika: {recorder.helper_missing_message()}", file=sys.stderr)
        return 1
    if args.managed:
        # Do not create a store in an unconfigured Finder environment.
        with db.open_db(config.db_path, read_only=True):
            pass
    options = recorder.RecordOptions(
        source=source,
        rotate_seconds=args.rotate_seconds or config.record.rotate_seconds,
        transcribe=config.record.transcribe if args.transcribe is None else args.transcribe,
        duration=args.duration,
        synthetic=args.synthetic,
        managed=args.managed,
        mic_suspended=args.mic_suspended,
        mic_device=args.mic_device,
    )
    return recorder.record(config, helper, options, build_worker=_build_worker)


def initialize_storage(config: Config) -> None:
    mkdir_private(config.audio_dir)
    with db.open_db(config.db_path) as conn:
        context.expire_context(conn, config.context.retention_days)
    _recover_interrupted_sessions(config)


def setup() -> int:
    config = load_config()
    create_default_config(config.config_path)
    initialize_storage(config)
    print(f"Config: {config.config_path}")
    print(f"DB:     {config.db_path}")
    print(f"Audio:  {config.audio_dir}")
    return 0


def _print_segments(rows: list[sqlite3.Row] | tuple[sqlite3.Row, ...]) -> None:
    for row in rows:
        print(f"  [{row['recording_id']} +{row['start_seconds']:g}s] {row['text']}")


def tail() -> int:
    config = load_config()
    if not config.db_path.exists():
        print(_NOT_SET_UP)
        return 0
    with db.open_db(config.db_path, read_only=True) as conn:
        rows = db.recent_segments(conn)
    if rows:
        _print_segments(rows)
    else:
        print("No transcripts yet.")
    return 0


def _recording_summary(row: sqlite3.Row) -> str:
    try:
        started = datetime.fromtimestamp(row["started_at"]).strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, OverflowError, OSError):
        started = "unknown"
    return (
        f"Recording {row['id']} | session {row['session_id']} | {row['track']} | "
        f"started {started} | {row['duration_seconds']:g}s"
    )


def list_recordings() -> int:
    config = load_config()
    if not config.db_path.exists():
        print(_NOT_SET_UP)
        return 0
    with db.open_db(config.db_path, read_only=True) as conn:
        rows = db.list_recordings(conn)
    if not rows:
        print("No recordings yet.")
    for row in rows:
        print(_recording_summary(row))
    return 0


def show(recording_id: int) -> int:
    config = load_config()
    if not config.db_path.exists():
        print(_NOT_SET_UP, file=sys.stderr)
        return 1
    with db.open_db(config.db_path, read_only=True) as conn:
        row = db.get_recording(conn, recording_id)
        if row is None:
            print(f"mika: unknown recording ID {recording_id}", file=sys.stderr)
            return 1
        audio = "deleted"
        if row["deleted_at"] is None:
            try:
                path = recording_path(row["session_id"], row["path"])
                with open_recording(config.audio_dir, path):
                    audio = "present"
            except (OSError, ValueError):
                audio = "missing"
        print(_recording_summary(row))
        print(f"Audio: {audio}")
        _print_segments(db.recording_segments(conn, row["id"]))
    return 0


def index() -> int:
    """Embed transcript segments with the local model and publish the vector snapshot."""
    config = load_config()
    if not config.db_path.exists():
        print(_NOT_SET_UP, file=sys.stderr)
        return 1
    try:
        with db.worker_lock(config.db_path) as acquired:
            if not acquired:
                print(
                    "mika: another Mika worker or index run is using the database; try again later",
                    file=sys.stderr,
                )
                return 1
            return _index_locked(config)
    except ValueError as exc:
        print(f"mika: {exc}", file=sys.stderr)
        return 1


def _index_locked(config: Config) -> int:
    load_embedder, model = _embedding_loader(config.search)
    if load_embedder is None:
        print(
            "mika: set search.embedding_model_path to a local ONNX model directory first",
            file=sys.stderr,
        )
        return 1
    embedder = None
    try:
        try:
            embedder = load_embedder(model)
            encode_document(embedder, "probe")
        except Exception as exc:
            while exc.__cause__ is not None:
                exc = exc.__cause__
            print(
                f"mika: embedding model warm-up failed ({type(exc).__name__}: {exc})",
                file=sys.stderr,
            )
            return 1
        with db.open_db(config.db_path, create=False) as conn:
            failures = refresh_index(conn, model, embedder)
            snapshot = vector_snapshot.build_snapshot(
                conn, vector_snapshot.data_dir_for(config.db_path), model
            )
    finally:
        close = getattr(embedder, "close", None)
        if callable(close):
            close()
    print(f"Embedding model: {model}")
    print(f"Segments that could not be embedded: {len(failures)}")
    print(f"Vector snapshot: {'written' if snapshot is not None else 'not written'}")
    return 1 if failures else 0


def _status_json(args: argparse.Namespace) -> int:
    from mika import recorder

    config = load_config()
    warnings = []
    recording = dict(
        state="unknown",
        is_recording=None,
        source=None,
        session_id=None,
        ready_at=None,
        mic_suspended=False,
        yield_reason=None,
    )
    counts = db.Status(0, 0, 0, 0, ())
    external = recoverable = 0
    last_audio_at = None
    try:
        config.db_path.stat()
    except FileNotFoundError:
        if broken_link(config.db_path):
            raise OSError("broken database path") from None
        setup_state = "missing"
    else:
        setup_state = "ready"
        with db.open_db(config.db_path, read_only=True) as conn:
            conn.execute("BEGIN")
            counts = db.get_status(conn, 5 if args.recent is None else args.recent)
            last_audio_at = conn.execute(
                "SELECT MAX(started_at + duration_seconds) FROM recordings"
            ).fetchone()[0]
            live, external, recoverable = recorder.recording_status(config, conn)
            warnings.extend(live.pop("warnings", []))
            recording.update(live)
        if recording["state"] == "unknown":
            warnings.append(
                dict(
                    code="session_unverified",
                    track=None,
                    message="Open session unverified. Run mika doctor.",
                )
            )

    devices = None
    if args.devices:
        try:
            helper = recorder.find_helper(config)
        except recorder.RecorderError:
            helper = None
        if helper:
            devices = recorder.probe_devices(helper, args.mic_device)
        if not devices:
            warnings.append(
                dict(
                    code="devices_unavailable",
                    track=None,
                    message="Cannot list microphones. Check the recorder build.",
                )
            )
        elif not devices["mic"]:
            warnings.append(dict(code="no_mic", track="mic", message="No microphone available."))

    keys = ("id", "recording_id", "absolute_start", "text")
    result = dict(
        schema_version=1,
        setup=setup_state,
        config_dir=str(config.config_path.parent),
        transcribe=config.record.transcribe,
        recording=recording,
        active_sessions=counts.active_sessions - recoverable,
        recoverable_sessions=recoverable,
        external_active_sessions=external,
        local_recording_allowed=(
            setup_state == "ready"
            and recording["state"] in ("idle", "external")
            and recorder.writable_recording_paths(config)
        ),
        last_audio_at=last_audio_at,
        audio_retention_days=config.audio_retention_days,
        pending_chunks=counts.pending_chunks,
        processing_chunks=counts.processing_chunks,
        failed_chunks=counts.failed_chunks,
        recent_segments=[{key: row[key] for key in keys} for row in counts.recent_segments],
        devices=devices,
        warnings=warnings,
    )
    try:
        line = json.dumps(result, ensure_ascii=False, allow_nan=False)
        sys.stdout.buffer.write((line + "\n").encode("utf-8"))
    except (ValueError, TypeError):
        print("mika: invalid status data", file=sys.stderr)
        return 1
    return 0


def _context_status(config: Config) -> str:
    helper = "available" if context.find_helper(config) else "missing"
    count = 0
    if config.db_path.exists():
        with db.open_db(config.db_path, read_only=True) as conn:
            count = conn.execute("SELECT count(*) FROM screen_context").fetchone()[0]
    allowed = context.title_apps(config.context)
    level = "Lv.1 (app names only)"
    if allowed:
        if context.regex is None:
            level = "Lv.1 (install the context extra for titles)"
        else:
            level = f"Lv.2 configured ({len(allowed)} allowed for titles)"
    if config.context.mcp_enabled:
        level += ", MCP enabled"
        if config.context.mcp_titles and allowed and context.regex is not None:
            level += " (titles on request)"
    return f"Screen context: enabled, helper {helper}, {count} saved intervals, {level}"


def _context_command(args) -> int:
    config = load_config()
    try:
        if args.action == "clear":
            print(
                "Clearing stops screen context for all current recordings until restart.",
                file=sys.stderr,
            )
            with db.open_db(config.db_path, create=False) as conn:
                count = context.clear_context(conn, all=args.all, session_id=args.session)
            print(f"Cleared {count} screen context intervals.")
            return 0
        with db.open_db(config.db_path, read_only=True) as conn:
            items = context.read_context(
                conn,
                session_id=args.session,
                recording_id=args.recording,
                seconds=args.seconds,
                radius=args.radius,
                retention_days=config.context.retention_days,
                settings=config.context,
            )
    except (ValueError, OverflowError) as exc:
        print(f"mika context: {exc}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(items, ensure_ascii=False))
    else:

        def label(app):
            return f"{app['name']} ({app['title']})" if "title" in app else app["name"]

        for item in items:
            screens = [
                f"#{screen['d']} " + ", ".join(label(app) for app in screen["apps"])
                for screen in item["screens"]
            ]
            if item["truncated"]:
                screens.append("…")
            print(
                f"{item['first_seen']:.3f}–{item['last_seen']:.3f} "
                f"layout {item['layout']} front {label(item['front'])} | " + " | ".join(screens)
            )
        if not items:
            print("No screen context in range.")
    return 0


def status() -> int:
    config = load_config()
    print(f"Config: {config.config_path}")
    print(f"Data:   {config.data_dir}")
    print(f"DB:     {config.db_path}")
    if config.context.enabled:
        print(_context_status(config))
    if not config.db_path.exists():
        print(_NOT_SET_UP)
        return 0
    with db.open_db(config.db_path, read_only=True) as conn:
        counts = db.get_status(conn)
    print(f"Active recording sessions: {counts.active_sessions}")
    print(f"Pending chunks: {counts.pending_chunks}")
    print(f"Processing chunks: {counts.processing_chunks}")
    print(f"Failed chunks: {counts.failed_chunks}")
    _print_segments(counts.recent_segments)
    return 0


def doctor(*, probe_helper: bool = True) -> int:
    failed = False

    def report(level: str, message: str) -> None:
        nonlocal failed
        print(f"{level:4} {message}")
        failed |= level == "NG"

    system = platform.system()
    machine = platform.machine()
    report("OK" if system == "Darwin" else "NG", f"macOS ({system})")
    report("OK" if machine == "arm64" else "NG", f"Apple Silicon ({machine})")
    report("OK" if sys.version_info >= (3, 11) else "NG", f"Python {platform.python_version()}")
    try:
        with closing(sqlite3.connect(":memory:")) as probe:
            probe.execute("CREATE VIRTUAL TABLE probe USING fts5(text, tokenize='trigram')")
        report("OK", f"SQLite FTS5 trigram ({sqlite3.sqlite_version})")
    except sqlite3.Error as exc:
        report("NG", f"SQLite FTS5 trigram unavailable ({sqlite3.sqlite_version}): {exc}")
    try:
        config = load_config()
    except ConfigError as exc:
        report("NG", f"Config: {exc}")
        return 1
    if config.config_path.exists():
        report("OK", f"Config readable: {config.config_path}")
    else:
        report(
            "WARN",
            f"Config missing (using defaults; run 'mika setup' to create it): {config.config_path}",
        )
    search = config.search
    missing = _missing_search_modules()
    for label, path in (
        ("Embedding model", search.embedding_model_path),
        ("Reranker model", search.reranker_model_path),
    ):
        if not path:
            report("OK", f"{label}: off (no local model path)")
            continue
        try:
            from mika.onnx_backend import resolve_model_dir

            resolve_model_dir(path)
        except ValueError as exc:
            report("NG", f"{label}: {exc}: {path}")
        else:
            note = "doctor only checks that the files exist"
            if label == "Embedding model":
                note += "; run 'mika index' to load the model"
            report("OK", f"{label} files present: {path} ({note}).")
    if (search.embedding_model_path or search.reranker_model_path) and missing:
        report("NG", f"search extra missing ({', '.join(missing)})")
    if config.context.enabled:
        try:
            report("OK" if context.find_helper(config) else "WARN", _context_status(config))
        except (OSError, sqlite3.Error):
            report("WARN", "Screen context: enabled, storage unavailable")
    _doctor_transcription(config, report)
    if system == "Darwin" and probe_helper:
        _doctor_recording(config, report)
    if config.data_dir.is_dir():
        writable = os.access(config.data_dir, os.W_OK | os.X_OK)
        report(
            "OK" if writable else "NG",
            f"Data directory {'writable' if writable else 'not writable'}: {config.data_dir}",
        )
        from mika.recorder import audio_dir_problem
        from mika.retention import unknown_session_dirs

        run = config.data_dir / "run"
        try:
            info = run.lstat()
        except FileNotFoundError:
            pass  # Created on the first managed recording.
        except OSError as exc:
            report("NG", f"Run directory: {exc}")
        else:
            if not stat.S_ISDIR(info.st_mode):
                report("NG", f"Run directory must be a directory, not a symlink or file: {run}")
            elif info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
                report("NG", f"Run directory must be owned by you with permissions 0700: {run}")

        if problem := audio_dir_problem(config):
            report("NG", f"Audio directory: {problem}")
        elif unknown := unknown_session_dirs(config.audio_dir):
            count = len(unknown)
            report(
                "WARN",
                f"{count} audio {'directory has' if count == 1 else 'directories have'} a lock "
                "file Mika cannot read as its own (empty, damaged or not a regular file), so "
                "the audio there is kept past the retention period; check it and remove it "
                "yourself "
                f"(for example {unknown[0]})",
            )
    elif (link := broken_link(config.data_dir)) is not None:
        report("NG", f"Data directory has a broken symbolic link ({link}): {config.data_dir}")
    elif config.data_dir.exists():
        report("NG", f"Data path is not a directory: {config.data_dir}")
    else:
        parent = next((path for path in config.data_dir.parents if path.exists()), None)
        can_create = parent is not None and parent.is_dir() and os.access(parent, os.W_OK | os.X_OK)
        report(
            "WARN" if can_create else "NG",
            f"Data directory missing ({'creatable' if can_create else 'not creatable'}): "
            f"{config.data_dir}",
        )
    return int(failed)


def _doctor_transcription(config: Config, report) -> None:
    from mika.asr_backend import (
        ASR_MODULES,
        ASR_SYNC_COMMAND,
        VAD_MODULES,
        check_asr_model_dir,
        check_vad_model,
        missing_modules,
    )

    # uv sync removes the extras it is not given, so the hint names every extra Mika uses.
    install = f"{ASR_SYNC_COMMAND} (add --extra search if you use it)"
    asr, vad = config.asr, config.vad
    asr_missing = missing_modules(ASR_MODULES)
    if not asr.model_path:
        report(
            "WARN",
            "ASR model: not configured; set asr.model_path to a local Qwen3-ASR MLX "
            "directory to transcribe recordings",
        )
    else:
        try:
            check_asr_model_dir(asr.model_path)
        except ValueError as exc:
            report("NG", f"ASR model: {exc}: {asr.model_path}")
        else:
            language = asr.language or "automatic detection"
            report(
                "OK",
                f"ASR model files present: {asr.model} at {asr.model_path} (language: "
                f"{language}; doctor only checks that the files exist).",
            )
    if asr_missing and asr.model_path:
        report("NG", f"asr extra missing ({', '.join(asr_missing)}); {install}")
    if not vad.enabled:
        report("OK", "VAD: off")
        return
    if not vad.model_path:
        report(
            "WARN",
            "VAD model: not configured; set vad.model_path to a Silero VAD ONNX file "
            "(or vad.enabled = false) before running 'mika worker'",
        )
        return
    try:
        check_vad_model(vad.model_path)
    except ValueError as exc:
        report("NG", f"VAD model: {exc}: {vad.model_path}")
    else:
        report("OK", f"VAD model file present: {vad.model_path}")
    vad_missing = [name for name in missing_modules(VAD_MODULES) if name not in asr_missing]
    if vad_missing:
        report("NG", f"onnxruntime for VAD missing ({', '.join(vad_missing)}); {install}")


def _run_helper_probe(helper: Path, *args: str) -> str:
    result = subprocess.run(
        [str(helper), *args],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.strip().splitlines()[-1:] or [f"exit status {result.returncode}"]
        raise RuntimeError(detail[0])
    return result.stdout


def _doctor_recording(config: Config, report) -> None:
    from mika import recorder

    version = platform.mac_ver()[0] or "unknown"
    supported = (recorder.macos_version() or ()) >= recorder.MIN_MACOS
    report("OK" if supported else "NG", f"macOS 14.2 or later for recording ({version})")
    try:
        helper = recorder.find_helper(config)
    except recorder.RecorderError as exc:
        report("NG", f"Recording helper: {exc}")
        return
    if helper is None:
        report(
            "WARN",
            f"Recording helper not found; build it with: {recorder.BUILD_HINT} "
            "(or set record.helper_path)",
        )
        return
    try:
        helper_version = _run_helper_probe(helper, "--version").strip()
        check_output = _run_helper_probe(helper, "check", "--source", "both")
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
        report("NG", f"Recording helper {helper} failed: {exc}")
        return
    check = None
    for line in reversed(check_output.splitlines()):
        try:
            candidate = json.loads(line)
        except ValueError:
            continue
        if isinstance(candidate, dict) and candidate.get("event") == "check":
            check = candidate
            break
    if check is None:
        report("NG", f"Recording helper {helper} returned no check result")
        return
    expected = f"{recorder.HELPER_NAME} {recorder.HELPER_VERSION}"
    if helper_version == expected:
        report("OK", f"Recording helper: {helper} ({helper_version})")
    else:
        report(
            "WARN",
            f"Recording helper {helper} reports {helper_version!r}, but this Mika expects "
            f"{expected!r}; rebuild it with: {recorder.BUILD_HINT}",
        )
    if not check.get("supported"):
        report("NG", f"Recording unsupported: {check.get('reason') or 'unknown reason'}")
        return
    used = {"mic": ("mic",), "system": ("system",), "both": ("mic", "system")}[config.record.source]
    labels = {"mic": "Microphone", "system": "System audio"}
    for track in ("mic", "system"):
        state = check.get(track)
        label = labels[track]
        if state == "authorized":
            report("OK", f"{label} permission: authorized")
        elif state == "unknown":
            report("OK", f"{label} permission: checked when recording starts")
        elif state == "not_determined":
            report("WARN", f"{label} permission: not asked yet; macOS asks on the first recording")
        else:
            report(
                "NG" if track in used else "WARN",
                f"{label} permission: {state}; allow it in System Settings > Privacy & Security",
            )


def main(argv: list[str] | None = None) -> int:
    from mika import asr_backend, onboarding

    asr_backend._block_hub_downloads()
    parser = argparse.ArgumentParser(prog="mika", description="Local voice memory")
    parser.add_argument("--version", action="version", version=f"mika {__version__}")
    commands = parser.add_subparsers(dest="command")
    help_text = {
        "init": "plan or configure local voice memory",
        "setup": "initialize local configuration and storage",
        "tail": "show recent transcript segments",
        "list": "list recordings",
        "show": "show a recording and its transcript",
        "context": "show or clear local screen context",
        "status": "show storage paths and recording status",
        "set-retention": "set audio retention in days (0 disables automatic deletion)",
        "doctor": "check the local environment",
        "import-agent-logs": "import configured local AI conversation logs",
        "index": "embed transcripts with the local model and write the vector snapshot",
        "mcp": "serve local search over stdio MCP",
        "worker": "transcribe queued audio with the local speech recognition model",
        "record": "record audio with mika-recorder and transcribe it locally",
    }
    subparsers = {
        name: commands.add_parser(name, help=description, description=description)
        for name, description in help_text.items()
    }
    onboarding.arguments(subparsers["init"])
    actions = subparsers["context"].add_subparsers(dest="action", required=True)
    view = actions.add_parser("show", help="show local app observations")
    scope = view.add_mutually_exclusive_group(required=True)
    scope.add_argument("--session", type=int)
    scope.add_argument("--recording", type=int)
    view.add_argument("--seconds", type=float, help="offset from recording start")
    view.add_argument("--radius", type=float, help="seconds each side (0–60, default 30)")
    view.add_argument("--json", action="store_true")
    clear = actions.add_parser(
        "clear", help="delete history and stop collection until next recording"
    )
    target = clear.add_mutually_exclusive_group(required=True)
    target.add_argument("--session", type=int)
    target.add_argument("--all", action="store_true")
    subparsers["show"].add_argument("recording_id", type=int, help="recording ID from 'mika list'")
    subparsers["mcp"].add_argument(
        "--db", type=Path, help="transcript database (defaults to the configured database)"
    )
    subparsers["worker"].add_argument(
        "--once", action="store_true", help="process the queued chunks, then exit"
    )
    subparsers["worker"].add_argument(
        "--retry-failed",
        action="store_true",
        help="put failed chunks back into the queue first, so they are transcribed again",
    )
    query = subparsers["status"]
    query.add_argument("--json", action="store_true", help="emit one versioned JSON snapshot")
    query.add_argument("--recent", type=int, choices=range(6))
    query.add_argument("--devices", action="store_true", help="also query microphone candidates")
    retention = subparsers["set-retention"]
    retention.add_argument("days", type=int)
    retention.add_argument("--expected-days", type=int, required=True, help="current retention")
    retention.add_argument(
        "--confirm-shortening", action="store_true", help="allow earlier deletion of old audio"
    )
    rec = subparsers["record"]
    for command in (query, rec):
        command.add_argument("--mic-device", metavar="UID", help="preferred microphone UID")
    rec.add_argument("--managed", action="store_true", help="JSONL control, stop on stdin EOF")
    rec.add_argument("--mic-suspended", action="store_true", help="start both with the mic closed")
    rec.add_argument(
        "--source",
        choices=("mic", "system", "both"),
        help="audio to record (default: record.source, initially mic)",
    )
    rec.add_argument("--system", action="store_true", help="record the microphone and system audio")
    rec.add_argument(
        "--rotate-seconds",
        type=_positive_int,
        help="finish a WAV file every N seconds (default: record.rotate_seconds, initially 60)",
    )
    rec.add_argument("--duration", type=_duration, help="stop after this many seconds")
    rec.add_argument("--helper", help="path to the mika-recorder executable")
    transcribe = rec.add_mutually_exclusive_group()
    transcribe.add_argument(
        "--transcribe",
        dest="transcribe",
        action="store_true",
        default=None,
        help="transcribe while recording (default: record.transcribe, initially on)",
    )
    transcribe.add_argument(
        "--no-transcribe",
        dest="transcribe",
        action="store_false",
        default=None,
        help="only record; transcribe later with 'mika worker'",
    )
    rec.add_argument(
        "--synthetic",
        choices=("sine", "silence"),
        help="test mode: generate a synthetic signal instead of opening audio devices",
    )
    arguments = sys.argv[1:] if argv is None else argv
    try:
        args = parser.parse_args(arguments)
    except SystemExit as exc:
        if exc.code == 2 and arguments[:1] == ["init"] and "--json" in arguments:
            print(
                json.dumps(
                    {
                        "stage": "arguments",
                        "error": "Invalid init arguments",
                        "retry": "mika init --help",
                    }
                )
            )
            return 2
        raise
    if args.command == "init":
        return onboarding.run(args)
    if args.command in ("record", "status") and args.mic_device is not None:
        if not args.mic_device.strip():
            subparsers[args.command].error("--mic-device requires a nonempty UID")
        if args.command == "record" and args.source == "system":
            rec.error("--mic-device requires mic or both")
    if args.command == "status":
        if args.mic_device and not args.devices:
            query.error("--mic-device requires --devices")
        if (args.recent is not None or args.devices) and not args.json:
            query.error("--recent and --devices require --json")
    if args.command == "record" and args.system and args.source not in (None, "both"):
        subparsers["record"].error("--system records both sources; drop --source or use both")
    if args.command is None:
        parser.print_help()
        return 0
    try:
        if args.command == "status" and args.json:
            return _status_json(args)
        if args.command == "set-retention":
            from mika import init_config, recorder

            if recorder.view_only():
                raise ConfigError("Cannot change retention in view-only mode")
            try:
                init_config.set_retention(
                    args.days, args.expected_days, confirm_shortening=args.confirm_shortening
                )
            except ValueError as exc:
                raise ConfigError(str(exc)) from exc
            return 0
        if args.command == "context":
            return _context_command(args)
        if args.command == "show":
            return show(args.recording_id)
        if args.command == "worker":
            return run_worker(args.once, args.retry_failed)
        if args.command == "record":
            return record(args)
        if args.command == "mcp":
            from mika.mcp_server import run_stdio

            config = load_config()
            load_embedder, load_reranker, model = _mcp_search_loaders(config.search)
            return run_stdio(
                args.db,
                load_embedder=load_embedder,
                load_reranker=load_reranker,
                reranker_model=config.search.reranker_model,
                rerank_candidates=config.search.rerank_candidates,
                embedding_model=model,
            )
        if args.command == "import-agent-logs":
            from mika.agent_logs import import_agent_logs

            config = load_config()
            settings = config.agent_logs
            if not any(
                getattr(settings, f"{source}_paths") for source in settings.enabled_sources()
            ):
                print("Nothing to import: set agent_logs.enabled and list files in config.toml.")
                return 0
            count = import_agent_logs(config.db_path, settings)
            print(f"Imported {count} agent messages.")
            return 0
        return {
            "setup": setup,
            "index": index,
            "tail": tail,
            "list": list_recordings,
            "status": status,
            "doctor": doctor,
        }[args.command]()
    except (
        ConfigError,
        EmbeddingError,
        vector_snapshot.SnapshotError,
        OSError,
        sqlite3.Error,
    ) as exc:
        print(f"mika: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        try:
            print("mika: interrupted", file=sys.stderr)
        except (OSError, ValueError):
            pass  # the terminal is gone
        return 130
