import pytest

from mika.config import ConfigError, load_config


def test_defaults_without_creating_directories(tmp_path):
    cfg = load_config({"HOME": str(tmp_path / "home")})
    assert cfg.config_path == tmp_path / "home/.config/mika/config.toml"
    assert cfg.data_dir == tmp_path / "home/.local/share/mika"
    assert cfg.db_path == cfg.data_dir / "mika.sqlite3"
    assert cfg.audio_dir == cfg.data_dir / "audio"
    assert cfg.asr.model == "Qwen3-ASR-1.7B-8bit"
    assert cfg.asr.residency == "resident"
    assert cfg.asr.idle_release_seconds == 60
    assert cfg.vad.enabled and cfg.vad.threshold == 0.5
    assert cfg.audio_retention_days == 7
    assert cfg.search.embedding_model == "ruri-v3-30m"
    assert not cfg.dual_mac.enabled
    assert not (cfg.agent_logs.enabled or cfg.agent_logs.claude_code or cfg.agent_logs.codex)
    assert not list(tmp_path.iterdir())


def test_path_precedence(tmp_path):
    env = {
        "HOME": str(tmp_path / "home"),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "XDG_DATA_HOME": str(tmp_path / "share"),
    }
    cfg = load_config(env)
    assert cfg.config_path == tmp_path / "config/mika/config.toml"
    assert cfg.data_dir == tmp_path / "share/mika"
    env["MIKA_HOME"] = "~/test"
    cfg = load_config(env)
    assert cfg.config_path == tmp_path / "home/test/config.toml"
    assert cfg.data_dir == tmp_path / "home/test/data"
    cfg = load_config({**env, "MIKA_CONFIG": "~/special.toml", "MIKA_DATA_DIR": "~/special"})
    assert cfg.config_path == tmp_path / "home/special.toml"
    assert cfg.data_dir == tmp_path / "home/special"
    assert not list(tmp_path.iterdir())


def test_toml_then_environment(tmp_path, monkeypatch):
    path = load_config().config_path
    path.parent.mkdir()
    path.write_text(
        """audio_retention_days = 14
[asr]
residency = "release_when_idle"
idle_release_seconds = 45
[vad]
enabled = false
threshold = 1
[search]
embedding_model = "test"
[agent_logs]
enabled = true
codex = true
[dual_mac]
enabled = true
peer_name = "other-mac"
"""
    )
    cfg = load_config()
    assert cfg.audio_retention_days == 14
    assert cfg.asr.residency == "release_when_idle" and cfg.asr.idle_release_seconds == 45
    assert cfg.vad.threshold == 1.0 and not cfg.vad.enabled
    assert cfg.search.embedding_model == "test"
    assert cfg.agent_logs.enabled and cfg.agent_logs.codex
    assert cfg.dual_mac.enabled and cfg.dual_mac.peer_name == "other-mac"
    monkeypatch.setenv("MIKA_AUDIO_RETENTION_DAYS", "0")
    monkeypatch.setenv("MIKA_ASR_RESIDENCY", "resident")
    monkeypatch.setenv("MIKA_VAD_ENABLED", "true")
    cfg = load_config()
    assert cfg.audio_retention_days == 0
    assert cfg.asr.residency == "resident" and cfg.asr.idle_release_seconds == 45
    assert cfg.vad.enabled
    assert not (tmp_path / "data").exists()


@pytest.mark.parametrize(
    ("toml", "error"),
    [
        ("typo = 1", "unknown setting: typo"),
        ("[asr]\nmode = 'resident'", "unknown setting: asr.mode"),
        ("asr = []", "expected a table"),
        ("[agent_logs]\nt3code = true", "unknown setting: agent_logs.t3code"),
        ("[agent_logs]\nt3code = false", "unknown setting: agent_logs.t3code"),
        ("[asr]\nresidency = 'unknown'", "asr.residency"),
        ("audio_retention_days = -1", "non-negative integer"),
        ("audio_retention_days = true", "expected int"),
        ("[vad]\nenabled = 1", "expected bool"),
        ("[vad]\nthreshold = nan", "between 0 and 1"),
        ("[broken", r"custom.toml"),
    ],
)
def test_bad_toml(toml, error):
    path = load_config().config_path
    path.parent.mkdir()
    path.write_text(toml)
    with pytest.raises(ConfigError, match=error):
        load_config()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("MIKA_VAD_ENABLED", "1"),
        ("MIKA_AUDIO_RETENTION_DAYS", "never"),
        ("MIKA_ASR_RESIDENCY", "unknown"),
        ("MIKA_ASR_MODEL", ""),
    ],
)
def test_invalid_environment_override(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ConfigError, match=key) as exc:
        load_config()
    assert str(exc.value).count(key) == 1


def test_search_model_paths_resolve_against_the_config_directory(tmp_path):
    path = load_config().config_path
    path.parent.mkdir()
    path.write_text(
        '[search]\nembedding_model_path = "models/ruri"\n'
        'reranker_model_path = "~/models/reranker"\nrerank_candidates = 12\n'
    )
    search = load_config().search
    assert search.embedding_model_path == str(path.parent / "models/ruri")
    assert search.reranker_model_path == str(tmp_path / "home/models/reranker")
    assert search.rerank_candidates == 12
    assert search.idle_release_seconds == 300


def test_search_model_paths_default_off():
    search = load_config().search
    assert (search.embedding_model_path, search.reranker_model_path) == ("", "")


@pytest.mark.parametrize(
    ("toml", "error"),
    [
        ("[search]\nrerank_candidates = 0", "from 1 to 200"),
        ("[search]\nrerank_candidates = 201", "from 1 to 200"),
        ("[search]\nrerank_candidates = true", "expected int"),
        ('[search]\nreranker_model = " "', "non-empty model name"),
        ('[search]\nembedding_model_path = "  "', "local directory path"),
        ("[search]\nidle_release_seconds = -1", "non-negative"),
    ],
)
def test_bad_search_settings(toml, error):
    path = load_config().config_path
    path.parent.mkdir()
    path.write_text(toml)
    with pytest.raises(ConfigError, match=error):
        load_config()


@pytest.mark.parametrize("source", ["relative", "home", "absolute"])
def test_search_model_path_environment(monkeypatch, tmp_path, source):
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    base, prefix = {
        "relative": (cwd, ""),
        "home": (tmp_path / "home", "~/"),
        "absolute": (tmp_path, f"{tmp_path}/"),
    }[source]
    path = load_config().config_path
    path.parent.mkdir()
    path.write_text(
        '[search]\nembedding_model_path = "configured/ruri"\n'
        'reranker_model_path = "configured/rerank"\n'
    )
    monkeypatch.setenv("MIKA_EMBEDDING_MODEL_PATH", f"{prefix}ruri")
    monkeypatch.setenv("MIKA_RERANKER_MODEL_PATH", f"{prefix}rerank")
    search = load_config().search
    assert search.embedding_model_path == str(base / "ruri")
    assert search.reranker_model_path == str(base / "rerank")


@pytest.mark.parametrize("parent", [False, True])
def test_broken_config_symlink_is_an_error(monkeypatch, tmp_path, parent):
    link = tmp_path / "external"
    link.symlink_to(tmp_path / "unmounted/config")
    monkeypatch.setenv("MIKA_CONFIG", str(link / "config.toml" if parent else link))
    with pytest.raises(ConfigError, match="broken symbolic link"):
        load_config()
    assert not (tmp_path / "unmounted").exists()
