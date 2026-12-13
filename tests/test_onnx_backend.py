import builtins
import os
import subprocess
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import MagicMock

import pytest

from mika import onnx_backend as backend
from mika.embeddings import ModelLoadError, is_load_error

EXTRAS = {"numpy", "onnxruntime", "tokenizers"}


class FakeTokenizer:
    pad_id = 99

    def __init__(self):
        self.calls = []

    def encode_batch(self, texts):
        self.calls.append(texts)
        encodings = []
        for text in texts:
            document = text[1] if isinstance(text, tuple) else text.split(": ")[-1]
            token_ids = [ord(document[0]) - ord("a") + 1] * len(document)
            encodings.append((token_ids, [1] * len(token_ids)))
        return encodings


class FakeSession:
    def __init__(self, output, names=("input_ids", "attention_mask")):
        self.output = output
        self.names = names
        self.feeds = []

    def get_inputs(self):
        return [SimpleNamespace(name=name) for name in self.names]

    def get_outputs(self):
        return [SimpleNamespace(name="output")]

    def run(self, output_names, feed):
        self.feeds.append(feed)
        return [self.output(feed)]


class FakeFactories:
    def __init__(self, output, **session_options):
        self.output = output
        self.session_options = session_options
        self.sessions = []
        self.tokenizers = []

    def session(self, path):
        assert path.is_file()
        session = FakeSession(self.output, **self.session_options)
        self.sessions.append(session)
        return session

    def tokenizer(self, path, max_length):
        assert path.is_file()
        tokenizer = FakeTokenizer()
        self.tokenizers.append(tokenizer)
        return tokenizer

    def make(self, model_type, model_dir, **kwargs):
        return model_type(
            model_dir, session_factory=self.session, tokenizer_factory=self.tokenizer, **kwargs
        )


def token_vectors(feed):
    return [[3, row[0] * 4] for row in feed["input_ids"]]


@pytest.fixture
def model_dir(tmp_path):
    (tmp_path / "model.onnx").touch()
    (tmp_path / "tokenizer.json").touch()
    return tmp_path


@pytest.fixture
def block_extras(monkeypatch):
    def block(names=EXTRAS):
        original_import = builtins.__import__

        def import_without_extras(name, *args, **kwargs):
            if name.split(".")[0] in names:
                raise ImportError(name)
            return original_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", import_without_extras)

    return block


def test_import_without_extras(tmp_path):
    script = """
import sys

class BlockExtras:
    def find_spec(self, fullname, path=None, target=None):
        if fullname.split(".")[0] in {"numpy", "onnxruntime", "tokenizers"}:
            raise AssertionError("backend imported an optional dependency: " + fullname)

sys.meta_path.insert(0, BlockExtras())
import mika.onnx_backend
"""
    subprocess.run([sys.executable, "-c", script], cwd=tmp_path, check=True)


def test_resolve_model_dir(model_dir):
    model, tokenizer = backend.resolve_model_dir(os.fspath(model_dir))
    assert model == model_dir / "model.onnx"
    assert tokenizer == model_dir / "tokenizer.json"


def test_resolve_nested_model_dir(model_dir):
    nested = model_dir / "onnx"
    nested.mkdir()
    (model_dir / "model.onnx").rename(nested / "model.onnx")
    assert backend.resolve_model_dir(model_dir) == (
        nested / "model.onnx",
        model_dir / "tokenizer.json",
    )


def test_model_fingerprint_hashes_nested_model_and_tokenizer(model_dir):
    model = b"x" * (1024 * 1024) + b"last block"
    nested = model_dir / "onnx"
    nested.mkdir()
    (model_dir / "model.onnx").unlink()
    (nested / "model.onnx").write_bytes(model)
    original = backend.model_fingerprint(model_dir)
    (nested / "model.onnx").write_bytes(model[:-1] + b"!")
    changed_model = backend.model_fingerprint(model_dir)
    assert changed_model != original
    (model_dir / "tokenizer.json").write_bytes(b"new tokenizer")
    assert backend.model_fingerprint(model_dir) != changed_model


def test_model_fingerprint_tracks_only_relevant_files_beside_model(model_dir):
    nested = model_dir / "onnx"
    nested.mkdir()
    (model_dir / "model.onnx").rename(nested / "model.onnx")
    weights = nested / "model.onnx_data"
    weights.write_bytes(b"initial")
    original = backend.model_fingerprint(model_dir)
    for name in ("README.md", "LICENSE-MIT", ".gitattributes", ".DS_Store", "another.onnx"):
        (nested / name).write_bytes(b"first revision")
    (nested / "README.md").write_bytes(b"second revision")
    (nested / ".git").mkdir()
    (nested / ".git" / "index").write_bytes(b"repository metadata")
    (model_dir / "other.data").write_bytes(b"outside the model directory")
    assert backend.model_fingerprint(model_dir) == original

    weights.write_bytes(b"updated")
    changed = backend.model_fingerprint(model_dir)
    assert changed != original
    weights.rename(nested / "weights.data")
    assert backend.model_fingerprint(model_dir) != changed


@pytest.mark.parametrize("relative", ["weights/tensor.bin", "weights.txt"])
def test_model_fingerprint_covers_external_data_in_any_file_name(model_dir, relative):
    path = model_dir / relative
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(b"first weights")
    original = backend.model_fingerprint(model_dir)
    path.write_bytes(b"other weights")
    assert backend.model_fingerprint(model_dir) != original


@pytest.mark.parametrize("filename", ["model.onnx", "tokenizer.json"])
def test_resolve_rejects_missing_file(model_dir, filename):
    (model_dir / filename).unlink()
    with pytest.raises(ValueError, match=filename.replace(".", r"\.")):
        backend.resolve_model_dir(model_dir)


def test_resolve_rejects_file_path(model_dir):
    with pytest.raises(ValueError, match="must be a directory"):
        backend.resolve_model_dir(model_dir / "model.onnx")


@pytest.mark.parametrize("path", ["cl-nagoya/ruri-v3-30m", "~/model"])
def test_resolve_rejects_nonlocal_directory(tmp_path, monkeypatch, path):
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="model directory does not exist") as exc:
        backend.resolve_model_dir(path)
    assert str(exc.value) == (
        "model directory does not exist (Mika loads local directories only, not remote model IDs)"
    )
    assert path not in str(exc.value)


def test_embedder_prefixes_and_lazy_load(model_dir, block_extras):
    block_extras()
    fake = FakeFactories(token_vectors)
    embedder = fake.make(backend.OnnxEmbedder, model_dir)
    assert fake.sessions == fake.tokenizers == []
    assert embedder.embed_query("a") == pytest.approx([0.6, 0.8])
    assert embedder.embed("a") == pytest.approx([0.6, 0.8])
    assert embedder.embed_document("a") == pytest.approx([0.6, 0.8])
    assert len(fake.sessions) == 1
    assert fake.tokenizers[0].calls == [
        ["検索クエリ: a"],
        ["検索文書: a"],
        ["検索文書: a"],
    ]


def test_embedder_batches_truncate_pad_and_restore_order(model_dir):
    fake = FakeFactories(token_vectors, names=("input_ids", "attention_mask", "token_type_ids"))
    embedder = fake.make(backend.OnnxEmbedder, model_dir, max_length=7, query_prefix="query: ")
    texts = ["aaaaaa", "b", "ccccc", "ddd", "eeeeeeee", "ff"]
    vectors = embedder.embed_queries(text for text in texts)

    assert fake.tokenizers[0].calls == [[f"query: {text}" for text in texts]]
    first, second = fake.sessions[0].feeds
    assert first == {
        "input_ids": [
            [2, 99, 99, 99, 99],
            [6, 6, 99, 99, 99],
            [4, 4, 4, 99, 99],
            [3, 3, 3, 3, 3],
        ],
        "attention_mask": [
            [1, 0, 0, 0, 0],
            [1, 1, 0, 0, 0],
            [1, 1, 1, 0, 0],
            [1, 1, 1, 1, 1],
        ],
        "token_type_ids": [[0] * 5] * 4,
    }
    assert second["input_ids"] == [[1] * 6 + [99], [5] * 7]
    assert second["attention_mask"] == [[1] * 6 + [0], [1] * 7]
    assert second["token_type_ids"] == [[0] * 7] * 2
    assert [v[1] / v[0] for v in vectors] == pytest.approx(
        [4 * token_id / 3 for token_id in range(1, 7)]
    )


def test_embedder_mean_pools_with_attention_mask(model_dir):
    fake = FakeFactories(lambda _: [[[3, 4], [float("nan"), 999]], [[1, 0], [1, 2]]])
    embedder = fake.make(backend.OnnxEmbedder, model_dir)
    a, b = embedder.embed_documents(iter(["a", "bb"]))
    assert a == pytest.approx([0.6, 0.8])
    assert b == pytest.approx([2**-0.5, 2**-0.5])
    assert set(fake.sessions[0].feeds[0]) == {"input_ids", "attention_mask"}


def test_undeclared_inputs_are_omitted(model_dir):
    fake = FakeFactories(token_vectors, names=("input_ids",))
    fake.make(backend.OnnxEmbedder, model_dir).embed("a")
    assert fake.sessions[0].feeds == [{"input_ids": [[1]]}]


def test_unknown_required_input_is_rejected(model_dir):
    fake = FakeFactories(token_vectors, names=("input_ids", "position_ids"))
    with pytest.raises(ModelLoadError, match="unsupported required ONNX inputs: position_ids"):
        fake.make(backend.OnnxEmbedder, model_dir).embed("a")
    assert fake.sessions[0].feeds == []


def test_unknown_optional_input_is_omitted(model_dir):
    session = FakeSession(token_vectors)
    session.get_inputs = lambda: [
        SimpleNamespace(name="input_ids"),
        SimpleNamespace(name="optional_input", type="optional(tensor(int64))"),
    ]
    embedder = backend.OnnxEmbedder(
        model_dir, session_factory=lambda _: session, tokenizer_factory=lambda *_: FakeTokenizer()
    )
    embedder.embed("a")
    assert session.feeds == [{"input_ids": [[1]]}]


@pytest.mark.parametrize("vector", [[float("nan"), 1], [float("inf"), 1], [0, 0]])
def test_bad_vector_raises_for_single_and_batch(model_dir, vector):
    fake = FakeFactories(
        lambda feed: [vector if row[0] == 1 else [1, 1] for row in feed["input_ids"]]
    )
    embedder = fake.make(backend.OnnxEmbedder, model_dir)
    with pytest.raises(ValueError, match="finite, nonzero"):
        embedder.embed_documents(["bb", "a"])
    with pytest.raises(ValueError, match="finite, nonzero"):
        embedder.embed("a")


@pytest.mark.parametrize("output", [[1], [[[[1]]]], [[[1], [2]]], [[True]], [[[False, 1]]]])
def test_embedding_rejects_malformed_outputs(model_dir, output):
    fake = FakeFactories(lambda _: output)
    with pytest.raises(ValueError, match="rank 2 or 3|attention mask"):
        fake.make(backend.OnnxEmbedder, model_dir).embed("a")


@pytest.mark.parametrize("column", [False, True])
def test_reranker_pair_batches_preserve_raw_logits_and_order(model_dir, column, block_extras):
    block_extras()

    def logits(feed):
        values = [row[0] - 4 for row in feed["input_ids"]]
        return [[value] for value in values] if column else values

    fake = FakeFactories(logits)
    reranker = fake.make(backend.OnnxReranker, model_dir)
    assert reranker.score("q", iter([])) == []
    assert fake.sessions == fake.tokenizers == []
    docs = ["aaaaa", "b", "cccc", "ddd", "eeeeee"]
    assert reranker.score("q", iter(docs)) == [-3.0, -2.0, -1.0, 0.0, 1.0]
    assert fake.tokenizers[0].calls == [[("q", doc) for doc in docs]]
    first, second = fake.sessions[0].feeds
    assert first["attention_mask"] == [
        [1, 0, 0, 0, 0],
        [1, 1, 1, 0, 0],
        [1, 1, 1, 1, 0],
        [1, 1, 1, 1, 1],
    ]
    assert second["attention_mask"] == [[1] * 6]


@pytest.mark.parametrize(
    ("output", "error"),
    [
        ([float("nan")], "finite"),
        ([[float("inf")]], "finite"),
        ([[1, 2]], "shape"),
        ([[[1]]], "shape"),
        ([True], "shape"),
        ([[False]], "shape"),
        ([1, 2], "one row per input"),
    ],
)
def test_reranker_rejects_bad_logits(model_dir, output, error):
    fake = FakeFactories(lambda _: output)
    with pytest.raises(ValueError, match=error):
        fake.make(backend.OnnxReranker, model_dir).score("q", ["a"])


def test_release_and_close_for_both_models(model_dir):
    embeddings = FakeFactories(token_vectors)
    logits = FakeFactories(lambda _: [1])
    embedder = embeddings.make(backend.OnnxEmbedder, model_dir)
    reranker = logits.make(backend.OnnxReranker, model_dir)

    for model, infer, fake in (
        (embedder, lambda: embedder.embed("a"), embeddings),
        (reranker, lambda: reranker.score("q", ["a"]), logits),
    ):
        infer()
        model.release()
        infer()
        assert len(fake.sessions) == len(fake.tokenizers) == 2
        model.close()
        model.release()
        with pytest.raises(RuntimeError, match="closed"):
            infer()
        assert len(fake.sessions) == 2
    with pytest.raises(RuntimeError, match="closed"):
        reranker.score("q", [])


def test_idle_release_is_independent_and_replaces_stale_timer(model_dir, monkeypatch):
    timers = []

    class FakeTimer:
        def __init__(self, interval, callback):
            self.interval = interval
            self.callback = callback
            self.cancelled = False
            self.daemon = False

        def start(self):
            assert self.daemon
            timers.append(self)

        def cancel(self):
            self.cancelled = True

    monkeypatch.setattr(backend.threading, "Timer", FakeTimer)
    now = 0.0
    settings = {"idle_release_seconds": 5.0, "clock": lambda: now}
    embeddings = FakeFactories(token_vectors)
    logits = FakeFactories(lambda _: [1])
    embedder = embeddings.make(backend.OnnxEmbedder, model_dir, **settings)
    reranker = logits.make(backend.OnnxReranker, model_dir, **settings)

    embedder.embed("a")
    reranker.score("q", ["a"])
    first_embedding_timer, reranker_timer = timers
    now = 3.0
    embedder.embed("a")
    second_embedding_timer = timers[-1]
    assert first_embedding_timer.cancelled
    second_embedding_timer.callback()
    assert timers[-1].interval == 5.0
    assert second_embedding_timer.cancelled
    now = 5.0
    first_embedding_timer.callback()
    reranker_timer.callback()
    embedder.embed("a")
    reranker.score("q", ["a"])
    assert len(embeddings.sessions) == 1
    assert len(logits.sessions) == 2
    now = 10.0
    timers[-2].callback()
    embedder.embed("a")
    assert len(embeddings.sessions) == 2
    embedder.close()
    reranker.close()
    assert timers[-1].cancelled
    assert timers[-2].cancelled


def test_real_session_uses_only_cpu_and_converts_to_int64(model_dir, monkeypatch):
    ort = ModuleType("onnxruntime")
    ort.SessionOptions = SimpleNamespace
    numpy_stub = ModuleType("numpy")
    numpy_stub.int64 = object()
    numpy_stub.asarray = lambda rows, *, dtype: (rows, dtype)
    captured = []

    def run(names, feed):
        assert names == ["embedding"]
        assert feed == {"input_ids": ([[1]], numpy_stub.int64)}
        return [SimpleNamespace(tolist=lambda: [[3, 4]])]

    def inference_session(path, *, sess_options, providers):
        captured.append((path, vars(sess_options), providers))
        return SimpleNamespace(
            get_inputs=lambda: [SimpleNamespace(name="input_ids")],
            get_outputs=lambda: [
                SimpleNamespace(name="embedding"),
                SimpleNamespace(name="unused_auxiliary_output"),
            ],
            run=run,
        )

    ort.InferenceSession = inference_session
    fake = FakeFactories(token_vectors)
    embedder = backend.OnnxEmbedder(model_dir, tokenizer_factory=fake.tokenizer)
    with monkeypatch.context() as mocks:
        mocks.setitem(sys.modules, "onnxruntime", ort)
        mocks.setitem(sys.modules, "numpy", numpy_stub)
        vector = embedder.embed("a")
    assert vector == pytest.approx([0.6, 0.8])
    assert captured == [
        (
            str(model_dir / "model.onnx"),
            {"intra_op_num_threads": 2, "inter_op_num_threads": 1, "enable_cpu_mem_arena": False},
            ["CPUExecutionProvider"],
        )
    ]


def test_real_session_masks_nonfinite_padding_before_pooling(model_dir, monkeypatch):
    mask = MagicMock(shape=(2, 2))
    weights = mask.__getitem__.return_value
    totals = weights.sum.return_value
    totals.__le__.return_value = SimpleNamespace(any=lambda: False)
    hidden = SimpleNamespace(
        ndim=3,
        shape=(2, 2, 2),
        dtype=SimpleNamespace(kind="f"),
        rows=[[[3, 4], [float("nan"), float("inf")]], [[1, 0], [1, 2]]],
    )
    numpy_stub = ModuleType("numpy")
    numpy_stub.int64 = object()
    numpy_stub.float64 = object()
    attention = [[1, 0], [1, 1]]

    def asarray(rows, *, dtype):
        if dtype is numpy_stub.float64:
            assert rows is hidden
            return hidden
        return mask if rows == attention else rows

    numpy_stub.asarray = asarray
    weights.__ne__.side_effect = lambda value: [
        [weight != value for weight in row] for row in attention
    ]

    def where(condition, states, fill):
        assert states is hidden
        assert fill == 0.0
        masked = [
            [token if keep else [fill, fill] for keep, token in zip(row_mask, row, strict=True)]
            for row_mask, row in zip(condition, states.rows, strict=True)
        ]
        result = MagicMock()
        token_sum = result.__mul__.return_value.sum.return_value

        def divide(denominator):
            assert denominator is totals
            return SimpleNamespace(
                tolist=lambda: [
                    [sum(column) / sum(row_mask) for column in zip(*row, strict=True)]
                    for row, row_mask in zip(masked, attention, strict=True)
                ]
            )

        token_sum.__truediv__.side_effect = divide
        return result

    numpy_stub.where = where
    ort = ModuleType("onnxruntime")
    ort.SessionOptions = SimpleNamespace
    names = ("input_ids", "attention_mask")
    ort.InferenceSession = lambda *_args, **_kwargs: FakeSession(lambda _: hidden, names)
    embedder = backend.OnnxEmbedder(model_dir, tokenizer_factory=lambda *_: FakeTokenizer())
    with monkeypatch.context() as mocks:
        mocks.setitem(sys.modules, "numpy", numpy_stub)
        mocks.setitem(sys.modules, "onnxruntime", ort)
        first, second = embedder.embed_documents(["a", "bb"])
    mask.__getitem__.assert_called_once_with((Ellipsis, None))
    weights.__ne__.assert_called_once_with(0)
    weights.sum.assert_called_once_with(axis=1)
    assert first == pytest.approx([0.6, 0.8])
    assert second == pytest.approx([2**-0.5, 2**-0.5])


def test_real_reranker_rejects_token_states(model_dir, monkeypatch):
    numpy_stub = ModuleType("numpy")
    numpy_stub.int64 = object()
    numpy_stub.asarray = lambda rows, *, dtype: rows
    ort = ModuleType("onnxruntime")
    ort.SessionOptions = SimpleNamespace
    output = SimpleNamespace(ndim=3, tolist=lambda: [[[1.0]]])
    ort.InferenceSession = lambda *_args, **_kwargs: FakeSession(lambda _: output)
    monkeypatch.setitem(sys.modules, "numpy", numpy_stub)
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    reranker = backend.OnnxReranker(model_dir, tokenizer_factory=lambda *_: FakeTokenizer())
    with pytest.raises(ValueError, match="shape"):
        reranker.score("q", ["a"])


def test_real_tokenizer_loads_local_file_and_disables_its_own_padding(model_dir, monkeypatch):
    tokenizers_stub = ModuleType("tokenizers")
    calls = []

    class Tokenizer:
        padding = {"pad_id": 7}

        @classmethod
        def from_file(cls, path):
            calls.append(path)
            return cls()

        def no_padding(self):
            calls.append("no padding")

        def enable_truncation(self, *, max_length):
            calls.append(max_length)

        def encode_batch(self, pairs):
            assert pairs == [("q", "a"), ("q", "bb")]
            return [
                SimpleNamespace(ids=[1, 2], attention_mask=[1, 1], type_ids=[0, 1]),
                SimpleNamespace(
                    ids=[1, 3, 3, 3], attention_mask=[1, 1, 1, 1], type_ids=[0, 1, 1, 1]
                ),
            ]

    tokenizers_stub.Tokenizer = Tokenizer
    monkeypatch.setitem(sys.modules, "tokenizers", tokenizers_stub)
    fake = FakeFactories(lambda _: [1, 2], names=("input_ids", "attention_mask", "token_type_ids"))
    reranker = backend.OnnxReranker(model_dir, max_length=3, session_factory=fake.session)
    assert reranker.score("q", ["a", "bb"]) == [1.0, 2.0]
    assert calls == [str(model_dir / "tokenizer.json"), "no padding", 3]
    assert fake.sessions[0].feeds[0] == {
        "input_ids": [[1, 2, 7], [1, 3, 3]],
        "attention_mask": [[1, 1, 0], [1, 1, 1]],
        "token_type_ids": [[0, 1, 0], [0, 1, 1]],
    }


@pytest.mark.parametrize("dependency", sorted(EXTRAS))
def test_missing_dependency_gives_install_hint(model_dir, block_extras, monkeypatch, dependency):
    fake = FakeFactories(token_vectors)
    monkeypatch.setitem(sys.modules, "numpy", ModuleType("numpy"))
    monkeypatch.setitem(sys.modules, "onnxruntime", ModuleType("onnxruntime"))
    factories = {
        "session_factory": fake.session,
        "tokenizer_factory": fake.tokenizer,
    }
    del factories["tokenizer_factory" if dependency == "tokenizers" else "session_factory"]
    block_extras({dependency})
    with pytest.raises(
        backend.OnnxUnavailableError,
        match="uv sync --locked --extra setup --extra mcp --extra search",
    ) as error:
        backend.OnnxEmbedder(model_dir, **factories).embed("a")
    assert is_load_error(error.value)


def test_session_load_failure_is_classified_and_attempted_once_per_batch(model_dir):
    error = Exception("InvalidProtobuf")
    factory = MagicMock(side_effect=error)
    embedder = backend.OnnxEmbedder(model_dir, session_factory=factory)
    for attempts in (1, 2):
        with pytest.raises(
            ModelLoadError, match="could not load the local ONNX model: InvalidProtobuf"
        ) as failure:
            embedder.embed_documents(["a", "b", "c", "d", "e"])
        assert failure.value.__cause__ is error
        assert is_load_error(failure.value)
        assert factory.call_count == attempts


def test_tokenizer_load_failure_is_classified(model_dir):
    fake = FakeFactories(token_vectors)
    error = Exception("bad tokenizer")
    embedder = backend.OnnxEmbedder(
        model_dir, session_factory=fake.session, tokenizer_factory=MagicMock(side_effect=error)
    )
    with pytest.raises(ModelLoadError, match="could not load.*bad tokenizer") as failure:
        embedder.embed("a")
    assert failure.value.__cause__ is error


def test_model_resolution_failure_is_classified(model_dir):
    embedder = backend.OnnxEmbedder(model_dir)
    (model_dir / "tokenizer.json").unlink()
    with pytest.raises(ModelLoadError, match="could not load.*must contain tokenizer.json") as err:
        embedder.embed("a")
    assert isinstance(err.value.__cause__, ValueError)


@pytest.mark.parametrize(
    ("make_loader", "infer"),
    [
        (backend.onnx_embedding_loader, lambda adapter: adapter.embed("a")),
        (backend.onnx_reranker_loader, lambda adapter: adapter.score("query", ["a"])),
    ],
)
def test_loader_fingerprint_is_checked_when_reloading(model_dir, monkeypatch, make_loader, infer):
    weights = model_dir / "model.onnx_data"
    weights.write_bytes(b"original")
    fake = FakeFactories(lambda feed: [[1.0] for _ in feed["input_ids"]])
    monkeypatch.setattr(backend, "_make_session", lambda path, **_: fake.session(path))
    monkeypatch.setattr(backend, "_make_tokenizer", fake.tokenizer)
    adapter = make_loader(model_dir)("model")
    infer(adapter)
    adapter.release()
    infer(adapter)
    assert len(fake.sessions) == 2
    adapter.release()
    weights.write_bytes(b"changed")
    with pytest.raises(ModelLoadError, match="local model files changed; restart Mika"):
        infer(adapter)
    assert len(fake.sessions) == 2


@pytest.mark.parametrize(
    ("make_loader", "model_type"),
    [
        (backend.onnx_embedding_loader, backend.OnnxEmbedder),
        (backend.onnx_reranker_loader, backend.OnnxReranker),
    ],
)
def test_loader_validates_eagerly_and_builds_lazy_model(
    model_dir, block_extras, make_loader, model_type
):
    block_extras()
    with pytest.raises(ValueError, match="model directory does not exist"):
        make_loader(model_dir / "missing")
    load = make_loader(model_dir, idle_release_seconds=5.0)
    assert isinstance(load("configured model key"), model_type)


def test_model_fingerprint_follows_directory_symlinks(model_dir):
    for version, contents in (("version1", b"first weights"), ("version2", b"other weights")):
        (model_dir / version).mkdir()
        (model_dir / version / "tensor.bin").write_bytes(contents)
    link = model_dir / "weights"
    link.symlink_to("version1", target_is_directory=True)
    first = backend.model_fingerprint(model_dir)
    link.unlink()
    link.symlink_to("version2", target_is_directory=True)
    assert backend.model_fingerprint(model_dir) != first


def test_model_fingerprint_survives_symlink_cycles(model_dir):
    (model_dir / "loop").symlink_to(".", target_is_directory=True)
    assert len(backend.model_fingerprint(model_dir)) == 16
