import wave

import pytest

from mika import recorder


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    for key, suffix in {
        "HOME": "home",
        "XDG_CONFIG_HOME": "xdg-config",
        "XDG_DATA_HOME": "xdg-data",
        "MIKA_HOME": "mika",
        "MIKA_CONFIG": "config/custom.toml",
        "MIKA_DATA_DIR": "data",
    }.items():
        monkeypatch.setenv(key, str(tmp_path / suffix))
    for key in (
        "MIKA_ASR_MODEL",
        "MIKA_ASR_MODEL_PATH",
        "MIKA_ASR_LANGUAGE",
        "MIKA_ASR_RESIDENCY",
        "MIKA_ASR_IDLE_RELEASE_SECONDS",
        "MIKA_VAD_ENABLED",
        "MIKA_VAD_MODEL_PATH",
        "MIKA_RECORDER",
        "MIKA_VIEW_ONLY",
        "MIKA_AUDIO_RETENTION_DAYS",
        "MIKA_EMBEDDING_MODEL",
        "MIKA_EMBEDDING_MODEL_PATH",
        "MIKA_RERANKER_MODEL_PATH",
        "MIKA_AGENT_LOGS_ENABLED",
    ):
        monkeypatch.delenv(key, raising=False)
    # Never pick up a mika-recorder installed on this machine or built in this checkout.
    monkeypatch.setattr(recorder, "_path_helper", lambda: None)
    monkeypatch.setattr(recorder, "_checkout_helper", lambda: None)


@pytest.fixture
def write_wav():
    def write(path, frames, *, rate=16_000, channels=1, width=2, sample=None):
        path.parent.mkdir(parents=True, exist_ok=True)
        if sample is None:
            sample = bytes(width * channels)
        with wave.open(str(path), "wb") as wav:
            wav.setparams((channels, width, rate, 0, "NONE", "not compressed"))
            wav.writeframes(sample * frames)
        return path

    return write
