"""Offline ONNX adapters for local embedding and reranking models."""

import hashlib
import math
import os
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from functools import partial
from pathlib import Path
from typing import Protocol, TypeVar

from mika.embeddings import EmbeddingLoader, ModelLoadError, RerankerLoader, unit_vector

ONNX_INTRA_OP_THREADS = 2
ONNX_INTER_OP_THREADS = 1
ONNX_BATCH_SIZE = 4

# uv sync removes the extras it is not given, so the command lists every extra Mika uses.
SEARCH_INSTALL_HINT = (
    "install the search extra (for example: "
    "uv sync --locked --extra setup --extra mcp --extra search; "
    "add --extra asr if you also transcribe locally)"
)
_INPUT_NAMES = {"input_ids", "attention_mask", "token_type_ids"}

_TextInput = str | tuple[str, str]
_Encoding = tuple[list[int], list[int]] | tuple[list[int], list[int], list[int]]
_Feed = dict[str, list[list[int]]]
_Result = TypeVar("_Result")


class OnnxUnavailableError(ModelLoadError):
    """The optional local ONNX dependencies are unavailable."""


class _Input(Protocol):
    @property
    def name(self) -> str: ...


class _Session(Protocol):
    def get_inputs(self) -> Sequence[_Input]: ...

    def run(self, output_names: list[str] | None, feed: _Feed) -> Sequence: ...


class _Tokenizer(Protocol):
    def encode_batch(self, texts: list[_TextInput]) -> list[_Encoding]: ...


def resolve_model_dir(path: str | Path) -> tuple[Path, Path]:
    """Return the model and tokenizer files in a local directory."""
    directory = Path(path)
    try:
        if not directory.exists():
            raise ValueError(
                "model directory does not exist (Mika loads local directories only, "
                "not remote model IDs)"
            )
        if not directory.is_dir():
            raise ValueError("the local ONNX model path must be a directory")
        for model in (directory / "model.onnx", directory / "onnx" / "model.onnx"):
            if model.is_file():
                break
        else:
            raise ValueError("the local model directory must contain model.onnx or onnx/model.onnx")
        tokenizer = directory / "tokenizer.json"
        if not tokenizer.is_file():
            raise ValueError("the local model directory must contain tokenizer.json")
    except OSError:
        raise ValueError("could not inspect the local ONNX model directory") from None
    return model, tokenizer


def model_fingerprint(model_dir: str | Path) -> str:
    """Fingerprint the model, tokenizer and possible external weights beside the model."""
    return _fingerprint(*resolve_model_dir(model_dir))


def _fingerprint_candidate(path: Path, root: Path, model: Path, tokenizer: Path) -> bool:
    """Whether a file under the model's directory may hold weights the model reads.

    ONNX external data can use any file name or subdirectory, so everything is included
    except the model and tokenizer themselves (hashed first), other ONNX graphs, hidden
    files and directories (for example .git or .DS_Store), and README or LICENSE files.
    """
    relative = path.relative_to(root)
    name = path.name.lower()
    return (
        path not in (model, tokenizer)
        and not any(part.startswith(".") for part in relative.parts)
        and path.suffix.lower() != ".onnx"
        and not name.startswith(("readme", "license"))
        and path.is_file()
    )


def _model_tree(root: Path) -> Iterator[Path]:
    """Every file under root, following directory symlinks as ONNX Runtime does.

    A directory reached through a link is listed under the link's name even when its
    target is also listed elsewhere, so retargeting a link changes the fingerprint.
    Only a directory that is its own ancestor (a link cycle) is skipped.
    """

    def walk(directory: Path, ancestors: frozenset[str]) -> Iterator[Path]:
        real = os.path.realpath(directory)
        if real in ancestors:
            return
        ancestors = ancestors | {real}
        with os.scandir(directory) as entries:
            children = sorted(entries, key=lambda entry: entry.name)
        for entry in children:
            path = Path(directory, entry.name)
            if entry.is_dir(follow_symlinks=True):
                yield from walk(path, ancestors)
            elif entry.is_file(follow_symlinks=True):
                yield path

    yield from walk(root, frozenset())


def _fingerprint(model: Path, tokenizer: Path) -> str:
    root = model.parent
    weights = sorted(
        (
            path
            for path in _model_tree(root)
            if _fingerprint_candidate(path, root, model, tokenizer)
        ),
        key=lambda path: path.relative_to(root).as_posix(),
    )
    digest = hashlib.sha256()
    for path in (model, tokenizer, *weights):
        contents = hashlib.sha256()
        with path.open("rb") as source:
            while block := source.read(1024 * 1024):
                contents.update(block)
        label = path.name if path in (model, tokenizer) else path.relative_to(root).as_posix()
        digest.update(os.fsencode(label) + b"\0" + contents.digest())
    return digest.hexdigest()[:16]


def effective_embedding_model(search, *, fingerprint: str | None = None) -> str:
    """Return the key stored with vectors: the model name, plus a fingerprint of the local
    model files when a model path is configured. Every writer and reader must use it."""
    if not search.embedding_model_path:
        return search.embedding_model
    if fingerprint is None:
        fingerprint = model_fingerprint(search.embedding_model_path)
    return f"{search.embedding_model}@{fingerprint}"


def make_session_options():
    """Configure ONNX Runtime for bounded CPU inference."""
    try:
        import onnxruntime
    except ImportError as exc:
        raise OnnxUnavailableError(SEARCH_INSTALL_HINT) from exc

    options = onnxruntime.SessionOptions()
    options.intra_op_num_threads = ONNX_INTRA_OP_THREADS
    options.inter_op_num_threads = ONNX_INTER_OP_THREADS
    options.enable_cpu_mem_arena = False
    return options


def _make_session(path: Path, *, pool_tokens: bool = False) -> _Session:
    try:
        import numpy
        import onnxruntime
    except ImportError as exc:
        raise OnnxUnavailableError(SEARCH_INSTALL_HINT) from exc

    session = onnxruntime.InferenceSession(
        str(path), sess_options=make_session_options(), providers=["CPUExecutionProvider"]
    )

    class Session:
        def get_inputs(self):
            return session.get_inputs()

        def run(self, output_names: list[str] | None, feed: _Feed) -> list:
            arrays = {name: numpy.asarray(rows, dtype=numpy.int64) for name, rows in feed.items()}
            if output_names is None:
                output_names = [session.get_outputs()[0].name]
            outputs = session.run(output_names, arrays)
            mask = arrays.get("attention_mask")
            if pool_tokens and outputs and mask is not None and getattr(outputs[0], "ndim", 0) == 3:
                # Pool token states here so large hidden-state tensors never become Python lists.
                if outputs[0].dtype.kind == "b":
                    raise ValueError("embedding output must have rank 2 or 3 with numeric values")
                hidden = numpy.asarray(outputs[0], dtype=numpy.float64)
                if hidden.shape[:2] != mask.shape:
                    raise ValueError("embedding token output does not match the attention mask")
                weights = mask[..., None]
                totals = weights.sum(axis=1)
                if (totals <= 0).any():
                    raise ValueError("embedding attention mask must select at least one token")
                hidden = numpy.where(weights != 0, hidden, 0.0)
                outputs = [(hidden * weights).sum(axis=1) / totals, *outputs[1:]]
            return [output.tolist() for output in outputs]

    return Session()


def _make_tokenizer(path: Path, max_length: int) -> _Tokenizer:
    try:
        from tokenizers import Tokenizer
    except ImportError as exc:
        raise OnnxUnavailableError(SEARCH_INSTALL_HINT) from exc

    tokenizer = Tokenizer.from_file(str(path))
    padding = tokenizer.padding
    tokenizer.no_padding()
    tokenizer.enable_truncation(max_length=max_length)

    class LocalTokenizer:
        pad_id = (
            padding["pad_id"]
            if padding
            else next(
                (
                    token_id
                    for token_id in map(tokenizer.token_to_id, ("[PAD]", "<pad>"))
                    if token_id is not None
                ),
                0,
            )
        )

        def encode_batch(self, texts: list[_TextInput]) -> list[_Encoding]:
            return [
                (encoding.ids, encoding.attention_mask, encoding.type_ids)
                for encoding in tokenizer.encode_batch(texts)
            ]

    return LocalTokenizer()


class _OnnxModel:
    def __init__(
        self,
        model_dir: str | Path,
        *,
        fingerprint: str | None = None,
        max_length: int = 512,
        batch_size: int = ONNX_BATCH_SIZE,
        idle_release_seconds: float = 0.0,
        session_factory: Callable[[Path], _Session] | None = None,
        tokenizer_factory: Callable[[Path, int], _Tokenizer] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        if max_length < 1 or batch_size < 1:
            raise ValueError("max_length and batch_size must be positive")
        if not math.isfinite(idle_release_seconds) or idle_release_seconds < 0:
            raise ValueError("idle_release_seconds must be finite and nonnegative")
        self._model_dir = model_dir
        self._fingerprint = fingerprint
        self._max_length = max_length
        self._batch_size = batch_size
        self._idle_release_seconds = idle_release_seconds
        self._session_factory = session_factory if session_factory is not None else _make_session
        self._tokenizer_factory = (
            tokenizer_factory if tokenizer_factory is not None else _make_tokenizer
        )
        self._clock = clock
        self._lock = threading.Lock()
        self._loaded: tuple[_Session, _Tokenizer, set[str]] | None = None
        self._closed = False
        self._timer: threading.Timer | None = None

    def _load(self) -> tuple[_Session, _Tokenizer, set[str]]:
        if self._loaded is not None:
            return self._loaded
        try:
            model_path, tokenizer_path = resolve_model_dir(self._model_dir)
            if self._fingerprint is not None and self._fingerprint != _fingerprint(
                model_path, tokenizer_path
            ):
                raise ModelLoadError(
                    "the local model files changed; restart Mika or run mika index"
                )
            session = self._session_factory(model_path)
            inputs = session.get_inputs()
            names = {item.name for item in inputs}
            unknown = {
                item.name
                for item in inputs
                if item.name not in _INPUT_NAMES
                and not getattr(item, "type", "").startswith("optional(")
            }
            if unknown:
                raise ValueError(f"unsupported required ONNX inputs: {', '.join(sorted(unknown))}")
            tokenizer = self._tokenizer_factory(tokenizer_path, self._max_length)
        except ModelLoadError:
            raise
        except Exception as exc:
            reason = next(iter(str(exc).splitlines()), "")[:200] or type(exc).__name__
            raise ModelLoadError(f"could not load the local ONNX model: {reason}") from exc
        self._loaded = session, tokenizer, names
        return self._loaded

    def _release(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        self._loaded = None

    def release(self) -> None:
        """Drop the loaded resources while allowing future inference."""
        with self._lock:
            self._release()

    def close(self) -> None:
        """Release resources and permanently close this adapter."""
        with self._lock:
            self._closed = True
            self._release()

    def _schedule_release(self, deadline: float) -> None:
        if self._timer is not None:
            self._timer.cancel()

        def expire() -> None:
            with self._lock:
                if self._timer is not timer:
                    return
                if self._clock() >= deadline:
                    self._release()
                else:
                    self._schedule_release(deadline)

        timer = threading.Timer(max(0.0, deadline - self._clock()), expire)
        timer.daemon = True
        self._timer = timer
        timer.start()

    def _infer(
        self,
        texts: Iterable[_TextInput],
        decode: Callable[[Sequence, list[list[int]]], list[_Result]],
    ) -> list[_Result]:
        inputs = list(texts)
        with self._lock:
            if self._closed:
                raise RuntimeError("the ONNX model is closed")
            if not inputs:
                return []
            session, tokenizer, names = self._load()
            try:
                return self._run_batches(session, tokenizer, names, inputs, decode)
            finally:
                if self._idle_release_seconds:
                    self._schedule_release(self._clock() + self._idle_release_seconds)

    def _run_batches(
        self,
        session: _Session,
        tokenizer: _Tokenizer,
        names: set[str],
        inputs: list[_TextInput],
        decode: Callable[[Sequence, list[list[int]]], list[_Result]],
    ) -> list[_Result]:
        encodings = tokenizer.encode_batch(inputs)
        if len(encodings) != len(inputs):
            raise ValueError("tokenizer returned an unexpected number of encodings")
        encoded = []
        for encoding in encodings:
            ids, mask = encoding[:2]
            type_ids = encoding[2] if len(encoding) == 3 else [0] * len(ids)
            if not ids or len(ids) != len(mask) or len(ids) != len(type_ids):
                raise ValueError("tokenizer returned invalid IDs, attention mask, or type IDs")
            encoded.append(
                (ids[: self._max_length], mask[: self._max_length], type_ids[: self._max_length])
            )

        order = sorted(range(len(encoded)), key=lambda index: len(encoded[index][0]))
        results: dict[int, _Result] = {}
        pad_id = getattr(tokenizer, "pad_id", 0)
        for start in range(0, len(order), self._batch_size):
            indices = order[start : start + self._batch_size]
            width = len(encoded[indices[-1]][0])
            ids_batch, masks, types_batch = [], [], []
            for index in indices:
                ids, mask, type_ids = encoded[index]
                padding = width - len(ids)
                ids_batch.append(ids + [pad_id] * padding)
                masks.append(mask + [0] * padding)
                types_batch.append(type_ids + [0] * padding)
            feed = {
                "input_ids": ids_batch,
                "attention_mask": masks,
                "token_type_ids": types_batch,
            }
            outputs = session.run(
                None, {name: rows for name, rows in feed.items() if name in names}
            )
            if (
                not outputs
                or not isinstance(outputs[0], (list, tuple))
                or len(outputs[0]) != len(indices)
            ):
                raise ValueError("ONNX output must contain one row per input")
            results.update(zip(indices, decode(outputs[0], masks), strict=True))
        return [results[index] for index in range(len(inputs))]


def _decode_embeddings(output: Sequence, masks: list[list[int]]) -> list[list[float]]:
    vectors = []
    for row, mask in zip(output, masks, strict=True):
        if not isinstance(row, (list, tuple)) or not row:
            raise ValueError("embedding output must have rank 2 or 3")
        if isinstance(row[0], (list, tuple)):
            if len(row) != len(mask):
                raise ValueError("embedding token output does not match the attention mask")
            total_weight = sum(mask)
            if total_weight <= 0:
                raise ValueError("embedding attention mask must select at least one token")
            if any(not isinstance(token, (list, tuple)) for token in row):
                raise ValueError("embedding output must have rank 2 or 3")
            row = [
                sum(
                    _embedding_value(value) * weight
                    for value, weight in zip(column, mask, strict=True)
                    if weight
                )
                / total_weight
                for column in zip(*row, strict=True)
            ]
        vectors.append(list(unit_vector([_embedding_value(value) for value in row])))
    return vectors


def _embedding_value(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError("embedding output must have rank 2 or 3 with numeric values")
    return float(value)


def _decode_logits(output: Sequence, _masks: list[list[int]]) -> list[float]:
    scores = []
    for row in output:
        if isinstance(row, (list, tuple)):
            if len(row) != 1:
                raise ValueError("reranker output must have shape [batch] or [batch, 1]")
            row = row[0]
        if isinstance(row, bool) or not isinstance(row, (int, float)):
            raise ValueError("reranker output must have shape [batch] or [batch, 1]")
        score = float(row)
        if not math.isfinite(score):
            raise ValueError("reranker logits must be finite")
        scores.append(score)
    return scores


class OnnxEmbedder(_OnnxModel):
    """A local bi-encoder with role-specific prefixes and normalized embeddings."""

    def __init__(
        self,
        model_dir: str | Path,
        *,
        fingerprint: str | None = None,
        query_prefix: str = "検索クエリ: ",
        document_prefix: str = "検索文書: ",
        max_length: int = 512,
        batch_size: int = ONNX_BATCH_SIZE,
        idle_release_seconds: float = 0.0,
        session_factory: Callable[[Path], _Session] | None = None,
        tokenizer_factory: Callable[[Path, int], _Tokenizer] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        super().__init__(
            model_dir,
            fingerprint=fingerprint,
            max_length=max_length,
            batch_size=batch_size,
            idle_release_seconds=idle_release_seconds,
            session_factory=(
                session_factory
                if session_factory is not None
                else partial(_make_session, pool_tokens=True)
            ),
            tokenizer_factory=tokenizer_factory,
            clock=clock,
        )
        self._query_prefix = query_prefix
        self._document_prefix = document_prefix

    def embed(self, text: str) -> list[float]:
        return self.embed_document(text)

    def embed_query(self, text: str) -> list[float]:
        return self.embed_queries([text])[0]

    def embed_queries(self, texts: Iterable[str]) -> list[list[float]]:
        return self._infer((self._query_prefix + text for text in texts), _decode_embeddings)

    def embed_document(self, text: str) -> list[float]:
        return self.embed_documents([text])[0]

    def embed_documents(self, texts: Iterable[str]) -> list[list[float]]:
        return self._infer((self._document_prefix + text for text in texts), _decode_embeddings)


class OnnxReranker(_OnnxModel):
    """A local cross-encoder returning one raw logit per query-document pair."""

    def score(self, query: str, documents: Iterable[str]) -> list[float]:
        return self._infer(((query, document) for document in documents), _decode_logits)


def onnx_embedding_loader(
    model_dir: str | Path, *, idle_release_seconds: float = 0.0, fingerprint: str | None = None
) -> EmbeddingLoader:
    directory = Path(model_dir).absolute()
    if fingerprint is None:
        fingerprint = model_fingerprint(directory)

    def load(_model: str) -> OnnxEmbedder:
        return OnnxEmbedder(
            directory, fingerprint=fingerprint, idle_release_seconds=idle_release_seconds
        )

    return load


def onnx_reranker_loader(
    model_dir: str | Path, *, idle_release_seconds: float = 0.0
) -> RerankerLoader:
    directory = Path(model_dir).absolute()
    fingerprint = model_fingerprint(directory)

    def load(_model: str) -> OnnxReranker:
        return OnnxReranker(
            directory, fingerprint=fingerprint, idle_release_seconds=idle_release_seconds
        )

    return load
