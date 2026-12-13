"""Reviewed, fixed inputs. Never discover versions, sizes or hashes at runtime.

SHA-256 over file contents. For the three large weights use the pinned HF
revision's Git LFS sha256 (not its Git blob ID, Xet hash or HTTP ETag).
"""

import hashlib
import json
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    size: int
    sha256: str


@dataclass(frozen=True)
class Model:
    id: str
    label: str
    key: str
    license: str
    memory: str
    files: tuple[Asset, ...]

    @property
    def digest(self) -> str:
        encoded = json.dumps(asdict(self), sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode()).hexdigest()

    @property
    def consent(self) -> str:
        return f"{self.id}@{self.digest}"

    def directory(self, data: Path) -> Path:
        return data / "models" / self.id / self.digest

    def path(self, data: Path) -> Path:
        root = self.directory(data)
        return root / self.files[0].name if self.id == "vad" else root

    @property
    def size(self) -> int:
        return sum(file.size for file in self.files)


_APACHE = "Apache-2.0 https://www.apache.org/licenses/LICENSE-2.0"
_HF = "https://huggingface.co/"
_ASR = _HF + "mlx-community/Qwen3-ASR-1.7B-8bit/resolve/a8379a2e2f9e313c9292cdf1af4055ab56d50d55/"
_VAD = "snakers4/silero-vad"
_TAG = "63d4a2a7bfce8cd9bb39ed8fa0afcb5236d73e01"
_RURI = _HF + "onnx-community/ruri-v3-30m-ONNX/resolve/1b41a27f31213fc55a9c4653c067770e39406408/"
_TOKEN = _HF + "cl-nagoya/ruri-v3-30m/resolve/24899e5de370b56d179604a007c0d727bf144504/"
_RANK = (
    _HF + "hotchpotch/japanese-reranker-xsmall-v2/resolve/de99fd2f16c7b5df1df1bcc1d9ad2c16d88ce93a/"
)
_SEARCH_MEMORY = "~0.9 GB for MCP with both search stages"


def _tokenizer(base: str) -> Asset:
    return Asset(
        "tokenizer.json",
        base + "tokenizer.json",
        6724873,
        "0a94ac9a0a02c067bdef25b72ae9f4ee33f48f552e55988d444f6d25eeb1d062",
    )


def _asr(name: str, size: int, sha: str) -> Asset:
    return Asset(name, _ASR + name, size, sha)


CATALOG = {
    "asr": Model(
        "asr",
        "Qwen3-ASR-1.7B-8bit MLX",
        "asr.model_path",
        _APACHE,
        "~3.4 GB loaded",
        (
            _asr(
                "chat_template.json",
                1161,
                "75a8cfca24f00de72d796fbfed6858fc9614ef3dabd8696684cc3bc03a9c58ff",
            ),
            _asr(
                "config.json",
                7188,
                "1b76b3b6c655fc54595da025f7a96474ad9fa86363303fbdd61a7d8483ccfaf7",
            ),
            _asr(
                "generation_config.json",
                142,
                "1da527824d81e07118facff437e03f2e24a23311e3bdeb2368973fe77e5f275c",
            ),
            _asr(
                "merges.txt",
                1671853,
                "8831e4f1a044471340f7c0a83d7bd71306a5b867e95fd870f74d0c5308a904d5",
            ),
            _asr(
                "model.safetensors",
                2463307541,
                "bf304b009cc7eca79283056f787b44c952d24ac22cec787b39732bba3c23c13c",
            ),
            _asr(
                "model.safetensors.index.json",
                78968,
                "0a5d0ec11188602242ff81a9969883d0fdeb98cd5d85cd1413089d897c201af5",
            ),
            _asr(
                "preprocessor_config.json",
                330,
                "45e120a4eda2c20c5d7f2ea9354e63536bf35e27aa573fb7cdf78017b378770d",
            ),
            _asr(
                "tokenizer_config.json",
                12487,
                "4942d005604266809309cabc9f4e9cb89ce855d59b14681fdc0e1cc62ea26c4c",
            ),
            _asr(
                "vocab.json",
                2776833,
                "ca10d7e9fb3ed18575dd1e277a2579c16d108e32f27439684afa0e10b1440910",
            ),
        ),
    ),
    "vad": Model(
        "vad",
        "Silero VAD v6.3 ONNX",
        "vad.model_path",
        f"MIT https://github.com/{_VAD}/blob/{_TAG}/LICENSE",
        "Not measured separately (ONNX Runtime)",
        (
            Asset(
                "silero_vad.onnx",
                f"https://raw.githubusercontent.com/{_VAD}/{_TAG}/src/silero_vad/data/silero_vad.onnx",
                2204103,
                "f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31",
            ),
        ),
    ),
    "embedding": Model(
        "embedding",
        "ruri-v3-30m",
        "search.embedding_model_path",
        _APACHE,
        _SEARCH_MEMORY,
        (
            Asset(
                "onnx/model.onnx",
                _RURI + "onnx/model.onnx",
                147020821,
                "5ffd75c4d39c2d783efc46f45c1b5c9b0e19699e2b2b60396ae45dbd7d8ef869",
            ),
            _tokenizer(_TOKEN),
        ),
    ),
    "reranker": Model(
        "reranker",
        "japanese-reranker-xsmall-v2",
        "search.reranker_model_path",
        "MIT https://opensource.org/license/mit",
        _SEARCH_MEMORY,
        (
            Asset(
                "onnx/model.onnx",
                _RANK + "onnx/model.onnx",
                147250318,
                "4d668ba88cd62107b6d8c0365313ac4d76030873a0ed99dcbfd5c1636f26ada8",
            ),
            _tokenizer(_RANK),
        ),
    ),
}
