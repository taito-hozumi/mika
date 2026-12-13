import os
import socket
import sys
import types
import wave
from pathlib import Path

import pytest

from mika import asr_backend
from mika.transcription import Segment


def make_model_dir(path, *, weights=True):
    path.mkdir(parents=True)
    for name in asr_backend.ASR_REQUIRED_FILES:
        (path / name).write_text("{}")
    if weights:
        (path / "model.safetensors").write_bytes(b"")
    return path


@pytest.fixture
def no_network(monkeypatch):
    attempts = []

    def deny(self, *args, **kwargs):
        attempts.append(args)
        raise OSError("network access is blocked in this test")

    monkeypatch.setattr(socket.socket, "connect", deny)
    monkeypatch.setattr(socket.socket, "connect_ex", deny)
    monkeypatch.setattr(socket, "create_connection", lambda *a, **k: deny(None, *a))
    return attempts


@pytest.fixture
def fake_mlx(monkeypatch):
    """A stand-in for mlx_qwen3_asr that records how Mika calls it."""
    module = types.ModuleType("mlx_qwen3_asr")
    module.sessions = []

    class Session:
        def __init__(self, model):
            self.model = model
            self.calls = []
            self.chunks = None
            module.sessions.append(self)

        def transcribe(self, audio, **kwargs):
            self.calls.append((audio, kwargs))
            seconds = len(audio) / 16_000
            chunks = self.chunks or [{"text": " 合成の本文 ", "start": 0.0, "end": seconds}]
            return types.SimpleNamespace(text="合成の本文", chunks=chunks)

    module.Session = Session
    monkeypatch.setitem(sys.modules, "mlx_qwen3_asr", module)
    for key in ("HF_HUB_OFFLINE", "TRANSFORMERS_OFFLINE"):
        monkeypatch.delenv(key, raising=False)
    return module


@pytest.mark.parametrize(
    ("layout", "message"),
    [
        ("missing", "never remote model IDs such as org/model"),
        ("file", "must be a directory"),
        ("no_vocab", "model file vocab.json is missing"),
        ("no_weights", "model weights model.safetensors is missing"),
        ("broken_shard", "model weights model-00002-of-00002.safetensors is a broken symbolic"),
        ("bad_index", "not a valid safetensors index"),
        ("broken_dir", "model directory is a broken symbolic link"),
    ],
)
def test_asr_model_dir_rejects_incomplete_layouts(tmp_path, layout, message):
    path = tmp_path / "org" / "model"
    if layout == "file":
        path.parent.mkdir()
        path.write_text("")
    elif layout == "no_vocab":
        make_model_dir(path)
        (path / "vocab.json").unlink()
    elif layout == "no_weights":
        make_model_dir(path, weights=False)
    elif layout in ("broken_shard", "bad_index"):
        make_model_dir(path, weights=False)
        if layout == "bad_index":
            (path / "model.safetensors.index.json").write_text("[]")
        else:
            (path / "model.safetensors.index.json").write_text(
                '{"weight_map": {"a": "model-00001-of-00002.safetensors",'
                ' "b": "model-00002-of-00002.safetensors"}}'
            )
            (path / "model-00001-of-00002.safetensors").write_bytes(b"")
            (path / "model-00002-of-00002.safetensors").symlink_to(tmp_path / "gone")
    elif layout == "broken_dir":
        path.parent.mkdir()
        path.symlink_to(tmp_path / "unmounted")
    with pytest.raises(ValueError, match=message):
        asr_backend.check_asr_model_dir(path)


@pytest.mark.parametrize(
    ("layout", "message"),
    [
        ("stale_single", "unexpected weights file previous.safetensors"),
        ("broken_extra", "unexpected weights file extra.safetensors"),
        ("stale_shard", "unexpected weights file model-old.safetensors"),
        ("single_and_shards", "unexpected weights file model-1.safetensors"),
        ("weights_dir", "model weights model.safetensors is missing"),
    ],
)
def test_asr_model_dir_requires_exactly_the_weights_the_loader_reads(tmp_path, layout, message):
    """mlx-qwen3-asr 0.4.4 loads every *.safetensors file in the directory."""
    path = make_model_dir(tmp_path / "model", weights=layout not in ("stale_shard", "weights_dir"))
    if layout == "stale_single":
        (path / "previous.safetensors").write_bytes(b"")
    elif layout == "broken_extra":
        (path / "extra.safetensors").symlink_to(tmp_path / "gone")
    elif layout in ("stale_shard", "single_and_shards"):
        (path / "model.safetensors.index.json").write_text(
            '{"weight_map": {"layer": "model-1.safetensors"}}'
        )
        (path / "model-1.safetensors").write_bytes(b"")
        if layout == "stale_shard":
            (path / "model-old.safetensors").write_bytes(b"")
    elif layout == "weights_dir":
        (path / "model.safetensors").mkdir()
    with pytest.raises(ValueError, match=message):
        asr_backend.check_asr_model_dir(path)


def test_asr_model_dir_accepts_linked_files_and_sharded_weights(tmp_path):
    blobs = tmp_path / "blobs"
    blobs.mkdir()
    snapshot = tmp_path / "snapshot"
    snapshot.mkdir()
    for name in (*asr_backend.ASR_REQUIRED_FILES, "model-1.safetensors"):
        (blobs / name).write_text("{}")
        (snapshot / name).symlink_to(blobs / name)
    (snapshot / "model.safetensors.index.json").write_text(
        '{"weight_map": {"layer": "model-1.safetensors"}}'
    )
    link = tmp_path / "current"
    link.symlink_to(snapshot)
    assert asr_backend.check_asr_model_dir(link) == snapshot.resolve()


@pytest.mark.parametrize(
    ("layout", "message"),
    [
        ("missing", "VAD model file does not exist"),
        ("directory", "must be an ONNX file"),
        ("broken", "broken symbolic link"),
    ],
)
def test_vad_model_must_be_a_local_file(tmp_path, layout, message):
    path = tmp_path / "silero.onnx"
    if layout == "directory":
        path.mkdir()
    elif layout == "broken":
        path.symlink_to(tmp_path / "gone.onnx")
    with pytest.raises(ValueError, match=message):
        asr_backend.check_vad_model(path)


def test_incomplete_model_never_reaches_the_asr_package(tmp_path, fake_mlx, no_network):
    path = make_model_dir(tmp_path / "model", weights=False)
    with pytest.raises(ValueError, match="model.safetensors is missing"):
        asr_backend.asr_loader()(path)
    with pytest.raises(ValueError, match="never remote model IDs"):
        asr_backend.QwenRecognizer("mlx-community/Qwen3-ASR-1.7B-8bit")
    assert fake_mlx.sessions == []
    assert no_network == []


def test_recognizer_loads_offline_and_converts_pcm(tmp_path, fake_mlx, no_network):
    numpy = pytest.importorskip("numpy")
    model = make_model_dir(tmp_path / "model")
    link = tmp_path / "linked-model"
    link.symlink_to(model)
    recognizer = asr_backend.asr_loader("Japanese")(link)
    assert os.environ["HF_HUB_OFFLINE"] == "1" and os.environ["TRANSFORMERS_OFFLINE"] == "1"
    (session,) = fake_mlx.sessions
    assert session.model == str(model.resolve())
    pcm = numpy.array([0, 16384, -32768, 32767] * 4000, dtype="<i2").tobytes()
    assert recognizer.transcribe(pcm, 16_000) == [Segment(0.0, 1.0, "合成の本文")]
    audio, kwargs = session.calls[0]
    assert audio.dtype == numpy.float32 and audio.shape == (16_000,)
    assert audio[:4].tolist() == [0.0, 0.5, -1.0, 32767 / 32768]
    assert kwargs == {"language": "Japanese", "return_chunks": True, "return_timestamps": False}
    recognizer.close()
    with pytest.raises(RuntimeError, match="released"):
        recognizer.transcribe(pcm, 16_000)
    assert no_network == []


@pytest.mark.parametrize("inherited", ["true", "0", "false"])
def test_recognizer_auto_language_and_forced_offline_setting(
    tmp_path, fake_mlx, monkeypatch, no_network, inherited
):
    pytest.importorskip("numpy")
    monkeypatch.setenv("HF_HUB_OFFLINE", inherited)
    monkeypatch.setenv("TRANSFORMERS_OFFLINE", inherited)
    recognizer = asr_backend.QwenRecognizer(make_model_dir(tmp_path / "model"))
    # An inherited HF_HUB_OFFLINE=0 must not turn downloads back on.
    assert os.environ["HF_HUB_OFFLINE"] == "1" and os.environ["TRANSFORMERS_OFFLINE"] == "1"
    assert recognizer.transcribe(b"", 16_000) == []
    recognizer.transcribe(b"\0\0" * asr_backend.MIN_ASR_SAMPLES, 16_000)
    assert fake_mlx.sessions[0].calls[0][1]["language"] is None
    with pytest.raises(ValueError, match="16000 Hz"):
        recognizer.transcribe(b"\0\0", 8_000)


def test_already_imported_hub_constants_are_switched_offline(
    tmp_path, fake_mlx, monkeypatch, no_network
):
    """huggingface_hub reads HF_HUB_OFFLINE once at import, so its constant is updated too."""
    pytest.importorskip("numpy")
    package = types.ModuleType("huggingface_hub")
    constants = types.ModuleType("huggingface_hub.constants")
    constants.HF_HUB_OFFLINE = False
    package.constants = constants
    monkeypatch.setitem(sys.modules, "huggingface_hub", package)
    monkeypatch.setitem(sys.modules, "huggingface_hub.constants", constants)
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    asr_backend.QwenRecognizer(make_model_dir(tmp_path / "model"))
    assert constants.HF_HUB_OFFLINE is True


def test_real_hub_constants_follow_the_offline_switch(tmp_path, fake_mlx, monkeypatch, no_network):
    pytest.importorskip("numpy")
    hub_constants = pytest.importorskip("huggingface_hub.constants")
    monkeypatch.setattr(hub_constants, "HF_HUB_OFFLINE", False)
    monkeypatch.setenv("HF_HUB_OFFLINE", "0")
    asr_backend.QwenRecognizer(make_model_dir(tmp_path / "model"))
    assert hub_constants.HF_HUB_OFFLINE is True
    assert hub_constants.is_offline_mode()


def test_audio_shorter_than_25_ms_is_not_sent_to_the_model(tmp_path, fake_mlx, no_network):
    pytest.importorskip("numpy")
    recognizer = asr_backend.QwenRecognizer(make_model_dir(tmp_path / "model"))
    for samples in (1, 80, 200, asr_backend.MIN_ASR_SAMPLES - 1):
        assert recognizer.transcribe(b"\1\0" * samples, 16_000) == []
    assert fake_mlx.sessions[0].calls == []
    assert recognizer.transcribe(b"\1\0" * asr_backend.MIN_ASR_SAMPLES, 16_000)
    assert len(fake_mlx.sessions[0].calls) == 1


def test_real_feature_extraction_rejects_what_the_recognizer_skips():
    """mlx-qwen3-asr itself raises for very short audio; Mika returns no segments instead."""
    numpy = pytest.importorskip("numpy")
    pytest.importorskip("mlx_qwen3_asr")
    import mlx.core as mx
    from mlx_qwen3_asr.audio import log_mel_spectrogram

    for samples in (80, 200):
        with pytest.raises(ValueError, match="too short"):
            log_mel_spectrogram(mx.array(numpy.zeros(samples, dtype=numpy.float32)))
    features = log_mel_spectrogram(
        mx.array(numpy.zeros(asr_backend.MIN_ASR_SAMPLES, dtype=numpy.float32))
    )
    assert features.shape[1] >= 1

    class FeatureSession:
        """Runs the package's real feature extraction, as Session.transcribe does first."""

        def transcribe(self, audio, **_):
            log_mel_spectrogram(mx.array(audio))
            return types.SimpleNamespace(text="", chunks=[])

    recognizer = object.__new__(asr_backend.QwenRecognizer)
    recognizer._numpy = numpy
    recognizer._language = None
    recognizer._session = FeatureSession()
    # 80 samples is the second chunk of a 30.005-second recording.
    assert recognizer.transcribe(b"\1\0" * 80, 16_000) == []
    assert recognizer.transcribe(b"\1\0" * asr_backend.MIN_ASR_SAMPLES, 16_000) == []


def test_missing_asr_package_names_the_install_command(tmp_path, monkeypatch):
    pytest.importorskip("numpy")
    monkeypatch.setitem(sys.modules, "mlx_qwen3_asr", None)
    with pytest.raises(
        asr_backend.AsrUnavailableError,
        match="uv sync --locked --extra setup --extra mcp --extra asr",
    ):
        asr_backend.QwenRecognizer(make_model_dir(tmp_path / "model"))


@pytest.mark.parametrize(
    ("chunks", "text", "expected"),
    [
        ([], "", []),
        ([{"text": "  ", "start": 0, "end": 1}], "", []),
        ([], " 全体 ", [Segment(0.0, 30.0, "全体")]),
        (
            [
                {"text": "前半", "start": 0.0, "end": 12.5},
                {"text": "後半", "start": 12.5, "end": 31},
            ],
            "前半後半",
            [Segment(0.0, 12.5, "前半"), Segment(12.5, 30.0, "後半")],
        ),
        ([{"text": "外", "start": 30.0, "end": 31.0}], "外", [Segment(0.0, 30.0, "外")]),
        ([{"text": "壊れ", "start": "x", "end": float("nan")}], "", [Segment(0.0, 30.0, "壊れ")]),
    ],
)
def test_segments_stay_inside_the_chunk(chunks, text, expected):
    result = types.SimpleNamespace(text=text, chunks=chunks)
    assert list(asr_backend.segments_from_result(result, 30.0)) == expected


@pytest.fixture
def fake_onnxruntime(monkeypatch):
    numpy = pytest.importorskip("numpy")
    module = types.ModuleType("onnxruntime")
    module.runs = []

    class SessionOptions:
        pass

    class Item:
        def __init__(self, name):
            self.name = name

    class InferenceSession:
        def __init__(self, path, sess_options, providers):
            module.created = (path, sess_options, providers)
            self.inputs = ["input", "state", "sr"]

        def get_inputs(self):
            return [Item(name) for name in self.inputs]

        def get_outputs(self):
            return [Item("output"), Item("stateN")]

        def run(self, outputs, feed):
            module.runs.append({name: numpy.array(value) for name, value in feed.items()})
            assert outputs == ["output", "stateN"]
            level = float(numpy.abs(feed["input"][0, 64:]).max())
            return numpy.array([[level]], dtype=numpy.float32), feed["state"] + 1

    module.SessionOptions = SessionOptions
    module.InferenceSession = InferenceSession
    monkeypatch.setitem(sys.modules, "onnxruntime", module)
    return module


def test_silero_vad_feeds_windows_with_context_and_state(tmp_path, fake_onnxruntime):
    numpy = pytest.importorskip("numpy")
    model = tmp_path / "silero.onnx"
    model.write_bytes(b"onnx")
    vad = asr_backend.vad_loader(model)
    path, options, providers = fake_onnxruntime.created
    assert path == str(model.resolve()) and providers == ["CPUExecutionProvider"]
    assert (options.intra_op_num_threads, options.inter_op_num_threads) == (1, 1)
    samples = numpy.zeros(1200, dtype="<i2")
    samples[700] = 16384
    probabilities = list(vad.speech_probabilities(samples.tobytes(), 16_000))
    assert probabilities == [0.0, 0.5, 0.0]
    runs = fake_onnxruntime.runs
    assert [run["input"].shape for run in runs] == [(1, 576)] * 3
    assert runs[0]["input"].dtype == numpy.float32
    assert runs[0]["state"].shape == (2, 1, 128) and not runs[0]["state"].any()
    assert (runs[2]["state"] == 2).all()
    assert runs[0]["sr"].dtype == numpy.int64 and runs[0]["sr"].shape == ()
    assert int(runs[0]["sr"]) == 16_000
    # Each window starts with the last 64 samples of the previous frame.
    assert numpy.array_equal(runs[1]["input"][0, :64], runs[0]["input"][0, -64:])
    assert numpy.array_equal(runs[2]["input"][0, :64], runs[1]["input"][0, -64:])
    assert vad.has_speech(samples.tobytes(), 16_000, 0.5)
    assert not vad.has_speech(samples.tobytes(), 16_000, 0.6)
    assert not vad.has_speech(b"", 16_000, 0.0)


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_silero_vad_rejects_non_finite_probabilities(
    tmp_path, fake_onnxruntime, monkeypatch, value
):
    """NaN would compare as silence and finish every chunk with an empty transcript."""
    numpy = pytest.importorskip("numpy")
    model = tmp_path / "silero.onnx"
    model.write_bytes(b"onnx")
    monkeypatch.setattr(
        fake_onnxruntime.InferenceSession,
        "run",
        lambda self, outputs, feed: (numpy.array([[value]], dtype=numpy.float32), feed["state"]),
    )
    vad = asr_backend.SileroVad(model)
    with pytest.raises(ValueError, match="must be finite"):
        vad.has_speech(b"\0\0" * 1024, 16_000, 0.5)


def test_silero_vad_rejects_other_models(tmp_path, fake_onnxruntime, monkeypatch):
    model = tmp_path / "other.onnx"
    model.write_bytes(b"onnx")
    original = fake_onnxruntime.InferenceSession.__init__

    def other_inputs(self, *args, **kwargs):
        original(self, *args, **kwargs)
        self.inputs = ["input_ids"]

    monkeypatch.setattr(fake_onnxruntime.InferenceSession, "__init__", other_inputs)
    with pytest.raises(ValueError, match="unexpected VAD model"):
        asr_backend.SileroVad(model)


REAL_ASR = os.environ.get("MIKA_TEST_ASR_MODEL_PATH")
REAL_VAD = os.environ.get("MIKA_TEST_VAD_MODEL_PATH")
REAL_WAV = os.environ.get("MIKA_TEST_SPEECH_WAV")


def _speech_pcm():
    with wave.open(REAL_WAV, "rb") as source:
        assert (source.getframerate(), source.getnchannels(), source.getsampwidth()) == (
            16_000,
            1,
            2,
        )
        return source.readframes(source.getnframes())


@pytest.mark.skipif(
    not (REAL_ASR and REAL_VAD and REAL_WAV),
    reason="set MIKA_TEST_ASR_MODEL_PATH, MIKA_TEST_VAD_MODEL_PATH and MIKA_TEST_SPEECH_WAV",
)
def test_real_models_offline(no_network):
    """Opt-in check with local models and a 16 kHz mono speech WAV of your own."""
    pcm = _speech_pcm()
    vad = asr_backend.SileroVad(Path(REAL_VAD))
    assert vad.has_speech(pcm, 16_000, 0.5)
    assert not vad.has_speech(b"\0\0" * 16_000, 16_000, 0.5)
    recognizer = asr_backend.QwenRecognizer(Path(REAL_ASR))
    segments = recognizer.transcribe(pcm, 16_000)
    recognizer.close()
    assert segments and all(segment.text for segment in segments)
    assert no_network == []
