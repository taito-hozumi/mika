"""Command-line entry points."""

import argparse
import os
import platform
import sqlite3
import sys
from contextlib import closing
from datetime import datetime
from pathlib import Path

from mika import __version__, db, vector_snapshot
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


def setup() -> int:
    config = load_config()
    create_default_config(config.config_path)
    mkdir_private(config.audio_dir)
    with db.open_db(config.db_path):
        pass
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


def status() -> int:
    config = load_config()
    print(f"Config: {config.config_path}")
    print(f"Data:   {config.data_dir}")
    print(f"DB:     {config.db_path}")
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


def doctor() -> int:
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
    if config.data_dir.is_dir():
        writable = os.access(config.data_dir, os.W_OK | os.X_OK)
        report(
            "OK" if writable else "NG",
            f"Data directory {'writable' if writable else 'not writable'}: {config.data_dir}",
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="mika", description="Local voice memory")
    parser.add_argument("--version", action="version", version=f"mika {__version__}")
    commands = parser.add_subparsers(dest="command")
    help_text = {
        "setup": "initialize local configuration and storage",
        "tail": "show recent transcript segments",
        "list": "list recordings",
        "show": "show a recording and its transcript",
        "status": "show storage paths and recording status",
        "doctor": "check the local environment",
        "import-agent-logs": "import configured local AI conversation logs",
        "index": "embed transcripts with the local model and write the vector snapshot",
        "mcp": "serve local search over stdio MCP",
    }
    subparsers = {
        name: commands.add_parser(name, help=description, description=description)
        for name, description in help_text.items()
    }
    subparsers["show"].add_argument("recording_id", type=int, help="recording ID from 'mika list'")
    subparsers["mcp"].add_argument(
        "--db", type=Path, help="transcript database (defaults to the configured database)"
    )
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 0
    try:
        if args.command == "show":
            return show(args.recording_id)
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
