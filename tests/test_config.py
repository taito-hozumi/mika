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


def test_transcription_and_recording_defaults():
    cfg = load_config()
    assert (cfg.asr.model_path, cfg.asr.language, cfg.vad.model_path) == ("", "", "")
    assert cfg.record.source == "mic" and cfg.record.rotate_seconds == 60
    assert cfg.record.helper_path == "" and cfg.record.transcribe


def test_transcription_and_recording_paths_resolve_like_search_paths(monkeypatch, tmp_path):
    path = load_config().config_path
    path.parent.mkdir()
    path.write_text(
        '[asr]\nmodel_path = "models/qwen"\nlanguage = "Japanese"\n'
        '[vad]\nmodel_path = "~/models/silero.onnx"\n'
        '[record]\nsource = "both"\nrotate_seconds = 30\nhelper_path = "bin/mika-recorder"\n'
        "transcribe = false\n"
    )
    cfg = load_config()
    assert cfg.asr.model == "Qwen3-ASR-1.7B-8bit"
    assert cfg.asr.model_path == str(path.parent / "models/qwen")
    assert cfg.asr.language == "Japanese"
    assert cfg.vad.model_path == str(tmp_path / "home/models/silero.onnx")
    assert cfg.record.helper_path == str(path.parent / "bin/mika-recorder")
    assert (cfg.record.source, cfg.record.rotate_seconds, cfg.record.transcribe) == (
        "both",
        30,
        False,
    )
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("MIKA_ASR_MODEL_PATH", "qwen")
    monkeypatch.setenv("MIKA_VAD_MODEL_PATH", "silero.onnx")
    monkeypatch.setenv("MIKA_RECORDER", "recorder")
    monkeypatch.setenv("MIKA_ASR_LANGUAGE", "")
    cfg = load_config()
    assert cfg.asr.model_path == str(cwd / "qwen")
    assert cfg.vad.model_path == str(cwd / "silero.onnx")
    assert cfg.record.helper_path == str(cwd / "recorder")
    assert cfg.asr.language == ""


@pytest.mark.parametrize("value", ["/models/Qwen3-ASR-1.7B-8bit", "~/models/Qwen3-ASR-1.7B-8bit/"])
def test_legacy_asr_model_path_moves_to_model_path(tmp_path, value):
    path = load_config().config_path
    path.parent.mkdir()
    path.write_text(f'[asr]\nmodel = "{value}"\n')
    asr = load_config().asr
    assert asr.model == "Qwen3-ASR-1.7B-8bit"
    expected = value.replace("~", str(tmp_path / "home"), 1).rstrip("/")
    assert asr.model_path.rstrip("/") == expected


def test_asr_model_name_alone_is_not_a_path():
    path = load_config().config_path
    path.parent.mkdir()
    path.write_text('[asr]\nmodel = "mlx-community/Qwen3-ASR-1.7B-8bit"\n')
    asr = load_config().asr
    assert (asr.model, asr.model_path) == ("mlx-community/Qwen3-ASR-1.7B-8bit", "")


@pytest.mark.parametrize(
    ("toml", "error"),
    [
        ('[record]\nsource = "speaker"', "mic, system or both"),
        ("[record]\nrotate_seconds = 0", "from 1 to 86400"),
        ("[record]\ntranscribe = 1", "expected bool"),
        ('[asr]\nlanguage = " Japanese"', "language name"),
        ('[vad]\nmodel_path = " "', "local file path"),
        ('[record]\nhelper_path = "\\u0000"', "local file path"),
    ],
)
def test_bad_transcription_and_recording_settings(toml, error):
    path = load_config().config_path
    path.parent.mkdir()
    path.write_text(toml)
    with pytest.raises(ConfigError, match=error):
        load_config()


def test_legacy_relative_model_path_resolves_against_the_config_and_env_can_clear_it(
    tmp_path, monkeypatch
):
    path = load_config().config_path
    path.parent.mkdir()
    path.write_text('[asr]\nmodel = "./models/Qwen3-ASR-1.7B-8bit"\n')
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    asr = load_config().asr
    assert asr.model == "Qwen3-ASR-1.7B-8bit"
    assert asr.model_path == str(path.parent / "models/Qwen3-ASR-1.7B-8bit")
    monkeypatch.setenv("MIKA_ASR_MODEL_PATH", "")
    assert load_config().asr.model_path == ""
    monkeypatch.setenv("MIKA_ASR_MODEL_PATH", "other")
    assert load_config().asr.model_path == str(cwd / "other")


def test_legacy_model_path_from_the_environment(tmp_path, monkeypatch):
    path = load_config().config_path
    path.parent.mkdir()
    path.write_text('[asr]\nmodel_path = "from-file"\n')
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    monkeypatch.setenv("MIKA_ASR_MODEL", "./from-env")
    asr = load_config().asr
    assert (asr.model, asr.model_path) == ("from-env", str(cwd / "from-env"))
    monkeypatch.setenv("MIKA_ASR_MODEL", "label")
    asr = load_config().asr
    assert (asr.model, asr.model_path) == ("label", str(path.parent / "from-file"))


def test_default_config_explains_that_asr_model_is_a_label(tmp_path):
    from mika.config import create_default_config

    path = tmp_path / "config.toml"
    create_default_config(path)
    text = path.read_text()
    assert (
        "# A label shown by 'mika doctor'. It does not choose the model; model_path does." in text
    )
    assert load_config({"HOME": str(tmp_path), "MIKA_CONFIG": str(path)}).asr.model_path == ""


def test_record_control_defaults_and_roundtrip():
    import tomllib

    from mika.config import default_toml

    config = load_config()
    settings = config.record
    assert settings.exclude_media_apps and settings.exclude_bundle_ids == []
    assert settings.exclude_bundle_prefixes == [] and settings.yield_check_command == []
    assert (settings.yield_poll_seconds, settings.yield_resume_confirmations) == (30, 3)
    assert settings.daily_split_hour is None
    assert "daily_split_hour" not in tomllib.loads(default_toml(config))["record"]
    config.config_path.parent.mkdir(parents=True)
    config.config_path.write_text(
        '[record]\nexclude_media_apps = false\nexclude_bundle_ids = ["example.Music"]\n'
        'exclude_bundle_prefixes = ["example.helper."]\nyield_check_command = ["check", "-q"]\n'
        "yield_poll_seconds = 1\nyield_resume_confirmations = 2\ndaily_split_hour = 0\n"
    )
    settings = load_config().record
    assert not settings.exclude_media_apps and settings.exclude_bundle_ids == ["example.Music"]
    assert settings.exclude_bundle_prefixes == ["example.helper."]
    assert settings.yield_check_command == ["check", "-q"]
    assert (settings.yield_poll_seconds, settings.yield_resume_confirmations) == (1, 2)
    assert settings.daily_split_hour == 0


@pytest.mark.parametrize(
    "bad",
    [
        "exclude_media_apps = 0",
        'exclude_bundle_ids = [" "]',
        'exclude_bundle_prefixes = [""]',
        'yield_check_command = "check"',
        'yield_check_command = ["check", false]',
        'yield_check_command = [""]',
        "yield_poll_seconds = 0",
        "yield_resume_confirmations = -1",
        "daily_split_hour = 24",
        "daily_split_hour = -1",
        "daily_split_hour = true",
    ],
)
def test_invalid_record_control_settings(bad):
    path = load_config().config_path
    path.parent.mkdir(parents=True)
    path.write_text("[record]\n" + bad)
    with pytest.raises(ConfigError):
        load_config()
