"""Offline adapters for local speech recognition (Qwen3-ASR on MLX) and Silero VAD (ONNX).

Both read pre-downloaded local files only. Nothing here downloads a model or opens a
network connection; the model files are checked before the optional packages are imported.
"""

import gc
import importlib.util
import json
import math
import os
import sys
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path

from mika.embeddings import ModelLoadError
from mika.storage import broken_link
from mika.transcription import Segment

# uv sync removes the extras it is not given, so the command lists every extra Mika uses.
ASR_SYNC_COMMAND = "uv sync --locked --extra setup --extra mcp --extra asr"
ASR_INSTALL_HINT = (
    f"install the asr extra (for example: {ASR_SYNC_COMMAND}; "
    "add --extra search if you also use the local search models)"
)
ASR_MODULES = ("mlx_qwen3_asr", "numpy")
VAD_MODULES = ("numpy", "onnxruntime")
ASR_REQUIRED_FILES = ("config.json", "vocab.json", "merges.txt", "tokenizer_config.json")
_WEIGHTS = "model.safetensors"
_WEIGHTS_INDEX = "model.safetensors.index.json"
SAMPLE_RATE = 16_000
# mlx-qwen3-asr 0.4.4 needs more than 200 samples for its STFT padding and at least two STFT
# frames for its log-mel features; shorter audio raises ValueError. Below 25 ms there is no
# speech to recognize, so such audio is skipped instead.
MIN_ASR_SAMPLES = 400

# Silero VAD at 16 kHz: 512-sample windows with the previous 64 samples as context.
VAD_WINDOW = 512
VAD_CONTEXT = 64
_VAD_INPUTS = {"input", "state", "sr"}
_VAD_OUTPUTS = ("output", "stateN")


class AsrUnavailableError(ModelLoadError):
    """The optional local speech recognition dependencies are unavailable."""


def missing_modules(names: Iterable[str]) -> list[str]:
    return [name for name in dict.fromkeys(names) if importlib.util.find_spec(name) is None]


def _missing_file(path: Path, what: str) -> ValueError:
    if (link := broken_link(path)) is not None:
        return ValueError(f"{what} is a broken symbolic link: {link}")
    return ValueError(f"{what} is missing")


def check_asr_model_dir(path: str | Path) -> Path:
    """Return the resolved local model directory, or raise ValueError explaining what is missing.

    Mika passes only this checked absolute directory to mlx-qwen3-asr, whose loader would
    otherwise treat a missing directory or file as a Hugging Face repository to download.
    """
    directory = Path(path).expanduser()
    try:
        if not directory.exists():
            if (link := broken_link(directory)) is not None:
                raise ValueError(f"model directory is a broken symbolic link: {link}")
            raise ValueError(
                "model directory does not exist (Mika loads pre-downloaded local directories "
                "only, never remote model IDs such as org/model)"
            )
        if not directory.is_dir():
            raise ValueError("the local ASR model path must be a directory")
        missing = [name for name in ASR_REQUIRED_FILES if not (directory / name).is_file()]
        if missing:
            raise _missing_file(directory / missing[0], f"model file {missing[0]}")
        resolved = directory.resolve(strict=True)
        _check_weights(resolved)
        return resolved
    except OSError:
        raise ValueError("could not inspect the local ASR model directory") from None


def _check_weights(directory: Path) -> None:
    """Check that the weights mlx-qwen3-asr will load are exactly the model's weights.

    mlx-qwen3-asr 0.4.4 loads every *.safetensors entry directly in the directory
    (sorted(model_path.glob("*.safetensors"))), whatever model.safetensors or the index lists.
    A leftover file would silently mix other weights in, and a broken link only fails at
    load time, so both are errors here.
    """
    found = sorted(path.name for path in directory.glob("*.safetensors"))
    if (directory / _WEIGHTS).is_file() or (directory / _WEIGHTS).is_symlink():
        expected = {_WEIGHTS}
    elif (index := directory / _WEIGHTS_INDEX).is_file():
        expected = _index_shards(index)
    else:
        raise _missing_file(directory / _WEIGHTS, f"model weights {_WEIGHTS}")
    for name in sorted(expected):
        if not (directory / name).is_file():
            raise _missing_file(directory / name, f"model weights {name}")
    if extra := [name for name in found if name not in expected]:
        source = _WEIGHTS if expected == {_WEIGHTS} else _WEIGHTS_INDEX
        raise ValueError(
            f"unexpected weights file {extra[0]} (mlx-qwen3-asr loads every *.safetensors "
            f"file in the directory, but {source} does not list it; move it out)"
        )
    for name in found:
        if not (directory / name).is_file():
            raise _missing_file(directory / name, f"model weights {name}")


def _index_shards(index: Path) -> set[str]:
    try:
        weight_map = json.loads(index.read_text(encoding="utf-8"))["weight_map"]
        shards = set(weight_map.values())
    except (KeyError, TypeError, AttributeError, ValueError):
        raise ValueError(f"{_WEIGHTS_INDEX} is not a valid safetensors index") from None
    if not shards or not all(
        isinstance(shard, str) and shard.endswith(".safetensors") and Path(shard).name == shard
        for shard in shards
    ):
        raise ValueError(f"{_WEIGHTS_INDEX} must list safetensors files in the model directory")
    return shards


def check_vad_model(path: str | Path) -> Path:
    """Return the resolved local Silero VAD ONNX file, or raise ValueError."""
    model = Path(path).expanduser()
    try:
        if not model.exists():
            if (link := broken_link(model)) is not None:
                raise ValueError(f"VAD model is a broken symbolic link: {link}")
            raise ValueError("VAD model file does not exist (Mika loads local files only)")
        if not model.is_file():
            raise ValueError("the VAD model path must be an ONNX file")
        return model.resolve(strict=True)
    except OSError:
        raise ValueError("could not inspect the local VAD model file") from None


def _block_hub_downloads() -> None:
    """Defense in depth: keep Hugging Face libraries offline if anything imports them.

    The variables are forced (an inherited HF_HUB_OFFLINE=0 must not re-enable downloads),
    and huggingface_hub reads them once at import, so an already imported copy is updated too.
    """
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    constants = sys.modules.get("huggingface_hub.constants")
    if constants is not None and hasattr(constants, "HF_HUB_OFFLINE"):
        constants.HF_HUB_OFFLINE = True
    if constants is not None and hasattr(constants, "HF_HUB_DISABLE_TELEMETRY"):
        constants.HF_HUB_DISABLE_TELEMETRY = True


def _import_numpy():
    try:
        import numpy
    except ImportError as exc:
        raise AsrUnavailableError(ASR_INSTALL_HINT) from exc
    return numpy


def segments_from_result(result: object, duration: float) -> Iterator[Segment]:
    """Turn an mlx-qwen3-asr result into segments inside [0, duration] seconds."""
    items = []
    for chunk in getattr(result, "chunks", None) or ():
        text = str(chunk.get("text") or "").strip()
        if text:
            items.append((chunk.get("start", 0.0), chunk.get("end", duration), text))
    if not items:
        text = str(getattr(result, "text", "") or "").strip()
        if text:
            items.append((0.0, duration, text))
    for start, end, text in items:
        try:
            start, end = float(start), float(end)
        except (TypeError, ValueError):
            start, end = 0.0, duration
        if not (math.isfinite(start) and math.isfinite(end)):
            start, end = 0.0, duration
        start = min(max(start, 0.0), duration)
        end = min(max(end, 0.0), duration)
        if end <= start:
            start, end = 0.0, duration
        yield Segment(start, end, text)


class QwenRecognizer:
    """Qwen3-ASR through mlx-qwen3-asr's Session, loaded from a checked local directory."""

    def __init__(self, model_dir: str | Path, *, language: str = "") -> None:
        directory = check_asr_model_dir(model_dir)
        _block_hub_downloads()
        numpy = _import_numpy()
        try:
            from mlx_qwen3_asr import Session
        except ImportError as exc:
            raise AsrUnavailableError(ASR_INSTALL_HINT) from exc
        self._numpy = numpy
        self._language = language or None
        self._session = Session(str(directory))

    def transcribe(self, pcm: bytes, sample_rate: int) -> list[Segment]:
        if sample_rate != SAMPLE_RATE:
            raise ValueError(f"expected {SAMPLE_RATE} Hz audio")
        if self._session is None:
            raise RuntimeError("the ASR model was released")
        numpy = self._numpy
        audio = numpy.frombuffer(pcm, dtype="<i2").astype(numpy.float32) / 32768.0
        duration = len(audio) / sample_rate
        if len(audio) < MIN_ASR_SAMPLES:
            return []
        result = self._session.transcribe(
            audio, language=self._language, return_chunks=True, return_timestamps=False
        )
        return list(segments_from_result(result, duration))

    def close(self) -> None:
        # Drop the last reference and collect it first: MLX frees a buffer only once no
        # array refers to it, and clear_cache then returns the freed Metal memory.
        self._session = None
        gc.collect()
        try:
            import mlx.core as mx

            mx.clear_cache()
        except Exception:
            pass


def asr_loader(language: str = "") -> Callable[[Path], QwenRecognizer]:
    def load(path: Path) -> QwenRecognizer:
        return QwenRecognizer(path, language=language)

    return load


class SileroVad:
    """Silero VAD run directly with ONNX Runtime on the CPU, one thread."""

    def __init__(self, model_path: str | Path) -> None:
        path = check_vad_model(model_path)
        numpy = _import_numpy()
        try:
            import onnxruntime
        except ImportError as exc:
            raise AsrUnavailableError(ASR_INSTALL_HINT) from exc
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = 1
        options.inter_op_num_threads = 1
        options.enable_cpu_mem_arena = False
        session = onnxruntime.InferenceSession(
            str(path), sess_options=options, providers=["CPUExecutionProvider"]
        )
        inputs = {item.name for item in session.get_inputs()}
        outputs = {item.name for item in session.get_outputs()}
        if not _VAD_INPUTS <= inputs or not set(_VAD_OUTPUTS) <= outputs:
            raise ValueError(
                "unexpected VAD model: expected Silero VAD inputs input, state and sr "
                "and outputs output and stateN"
            )
        self._numpy = numpy
        self._session = session

    def speech_probabilities(self, pcm: bytes, sample_rate: int) -> Iterator[float]:
        if sample_rate != SAMPLE_RATE:
            raise ValueError(f"expected {SAMPLE_RATE} Hz audio")
        if self._session is None:
            raise RuntimeError("the VAD model was released")
        numpy = self._numpy
        audio = numpy.frombuffer(pcm, dtype="<i2").astype(numpy.float32) / 32768.0
        state = numpy.zeros((2, 1, 128), dtype=numpy.float32)
        context = numpy.zeros((1, VAD_CONTEXT), dtype=numpy.float32)
        rate = numpy.array(SAMPLE_RATE, dtype=numpy.int64)
        for start in range(0, len(audio), VAD_WINDOW):
            window = audio[start : start + VAD_WINDOW]
            if len(window) < VAD_WINDOW:
                window = numpy.pad(window, (0, VAD_WINDOW - len(window)))
            frame = numpy.concatenate((context, window[None, :]), axis=1)
            probability, state = self._session.run(
                list(_VAD_OUTPUTS), {"input": frame, "state": state, "sr": rate}
            )
            context = frame[:, -VAD_CONTEXT:]
            value = float(numpy.asarray(probability).reshape(-1)[0])
            if not math.isfinite(value):
                # NaN would compare as silence and finish the chunk with no transcript.
                raise ValueError("VAD speech probability must be finite")
            yield value

    def has_speech(self, pcm: bytes, sample_rate: int, threshold: float) -> bool:
        return any(
            probability >= threshold for probability in self.speech_probabilities(pcm, sample_rate)
        )

    def close(self) -> None:
        self._session = None


def vad_loader(path: Path) -> SileroVad:
    return SileroVad(path)
