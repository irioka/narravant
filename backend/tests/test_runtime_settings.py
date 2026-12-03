"""Runtime configuration and public error envelope contract tests."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
import yaml
from fastapi import Request
from fastapi.exceptions import RequestValidationError

from narravant.api.errors import ApiError, ApiErrorCode
from narravant.main import app

BACKEND_ROOT = Path(__file__).resolve().parents[1]
REQUIRED_ENVIRONMENT = {
    "SQLITE_DB_PATH": "runtime/test.sqlite3",
    "GEMINI_API_KEY": "test-gemini-key",
    "LOG_LEVEL": "INFO",
}


def _set_required_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in REQUIRED_ENVIRONMENT.items():
        monkeypatch.setenv(name, value)


def _gemini_setting(config, path):
    *parents, key = path.split(".")
    entry = config["gemini"]
    for component in parents:
        entry = entry[component]
    return entry, key


@pytest.mark.parametrize(
    "missing_name",
    [
        "GEMINI_API_KEY",
        "LOG_LEVEL",
    ],
)
def test_settings_reject_required_environment_values(monkeypatch: pytest.MonkeyPatch, missing_name: str) -> None:
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    monkeypatch.delenv(missing_name)

    with pytest.raises(SettingsError, match=missing_name):
        Settings.load(BACKEND_ROOT)


def test_settings_resolves_relative_runtime_paths_from_repository_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from narravant.core.settings import Settings

    _set_required_environment(monkeypatch)

    settings = Settings.load(BACKEND_ROOT)

    repository_root = BACKEND_ROOT.parent
    assert settings.sqlite_db_path == repository_root / "runtime/test.sqlite3"
    monkeypatch.delenv("SQLITE_DB_PATH")
    assert Settings.load(BACKEND_ROOT).sqlite_db_path == repository_root / "runtime/library/narravant.sqlite3"


def test_source_trait_settings_reach_analyzer(monkeypatch):
    from narravant.core.settings import Settings
    from narravant.services.vertex_analysis import VertexDocumentAnalyzer

    _set_required_environment(monkeypatch)
    settings = Settings.load(BACKEND_ROOT)
    analyzer = VertexDocumentAnalyzer(settings)
    assert analyzer.source_voice_traits_max_attempts == 3
    assert analyzer.source_voice_traits_max_output_tokens == 4096
    assert analyzer._request_config({}, max_output_tokens=4096)["max_output_tokens"] >= 4096


def test_operation_and_shared_limits_reach_the_runtime(monkeypatch, tmp_path):
    from narravant.api.dependencies import get_narrative_adaptation_service
    from narravant.core.settings import Settings
    from narravant.services.vertex_analysis import VertexDocumentAnalyzer

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    gemini = config["gemini"]
    gemini["operation_settings"]["plan_scenes"].update(max_attempts=4, max_output_tokens=32000)
    gemini["operation_settings"]["read_text_window"]["window_max_characters"] = 18000
    gemini["operation_settings"]["write_scene"]["max_output_tokens"] = 19000
    gemini["shared_limits"]["scene_generation"] = {"max_attempts": 5, "max_output_tokens": 17000}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    settings = Settings.load(tmp_path)
    analyzer = VertexDocumentAnalyzer(settings)
    assert analyzer.planning_max_attempts == 4
    assert analyzer.planning_max_output_tokens == 32000
    assert settings.gemini_text_reader_source_unit_max_characters == 18000
    adapter = get_narrative_adaptation_service(settings, analyzer)
    assert adapter.config.scene_regeneration_max_attempts == 5
    assert analyzer._request_config(None, 17000, operation="write_scene")["max_output_tokens"] == 19000
    assert analyzer._request_config(None, 17000, operation="revise_scene")["max_output_tokens"] == 17000


def test_planning_attempt_setting_rejects_zero(monkeypatch, tmp_path):
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["gemini"]["operation_settings"]["plan_scenes"]["max_attempts"] = 0
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(SettingsError, match="gemini.operation_settings.plan_scenes.max_attempts"):
        Settings.load(tmp_path)


@pytest.mark.parametrize(
    "threshold", ["OFF", "BLOCK_NONE", "BLOCK_ONLY_HIGH", "BLOCK_MEDIUM_AND_ABOVE", "BLOCK_LOW_AND_ABOVE"]
)
def test_shared_safety_threshold_reaches_generation_and_tts(monkeypatch, tmp_path, threshold):
    from narravant.core.settings import Settings
    from narravant.services.tts import create_tts_client
    from narravant.services.vertex_analysis import VertexDocumentAnalyzer

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["gemini"]["safety_threshold"] = threshold
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    settings = Settings.load(tmp_path)
    assert settings.gemini_safety_threshold == threshold
    analyzer = VertexDocumentAnalyzer(settings)
    for operation_tokens in (settings.gemini_reader_max_output_tokens,
                             settings.gemini_planning_max_output_tokens,
                             settings.gemini_scene_writing_max_output_tokens):
        safety = analyzer._request_config(None, max_output_tokens=operation_tokens)["safety_settings"]
        assert len(safety) == 4
        assert {item["threshold"] for item in safety} == {threshold}
    assert create_tts_client(settings)._safety_threshold == threshold


@pytest.mark.parametrize("value", [None, "", "INVALID", False, [], {"threshold": "BLOCK_NONE"}])
def test_settings_rejects_invalid_shared_safety_threshold(monkeypatch, tmp_path, value):
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    if value is None:
        config["gemini"].pop("safety_threshold", None)
    else:
        config["gemini"]["safety_threshold"] = value
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(SettingsError, match="safety_threshold"):
        Settings.load(tmp_path)


def test_settings_loads_gemini_models_defaults_and_overrides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from narravant.core.settings import Settings

    _set_required_environment(monkeypatch)
    settings = Settings.load(BACKEND_ROOT)
    assert settings.gemini_api_key == "test-gemini-key"
    assert settings.gemini_model == "gemini-3.8-flash"
    assert settings.gemini_tts_model == "gemini-3.8-flash-tts"

    # Environment variables must no longer override models defined in config.yaml.
    monkeypatch.setenv("GEMINI_MODEL", "ignored-env-model")
    monkeypatch.setenv("GEMINI_TTS_MODEL", "ignored-env-tts-model")
    ignored_env_settings = Settings.load(BACKEND_ROOT)
    assert ignored_env_settings.gemini_model == "gemini-3.8-flash"
    assert ignored_env_settings.gemini_tts_model == "gemini-3.8-flash-tts"

    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["gemini"]["model"] = "custom-model"
    config["gemini"]["tts_model"] = "custom-tts-model"
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    custom_settings = Settings.load(tmp_path)
    assert custom_settings.gemini_model == "custom-model"
    assert custom_settings.gemini_tts_model == "custom-tts-model"


def test_settings_loads_supported_gemini_generation_parameters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gemini 3.8へ渡す有効な生成・timeout設定をconfig.yamlから読み込む。"""
    from narravant.core.settings import Settings

    _set_required_environment(monkeypatch)

    settings = Settings.load(BACKEND_ROOT)

    assert settings.gemini_connection_timeout_seconds == 300
    assert settings.gemini_chunk_timeout_seconds == 60
    assert settings.gemini_processing_timeout_seconds == 1800
    assert settings.gemini_max_output_tokens == 65536
    assert settings.gemini_max_main_characters == 6
    assert settings.gemini_generation_max_attempts == 2
    assert settings.gemini_voice_design_max_attempts == 2
    assert settings.gemini_retry_backoff_seconds == 3
    assert settings.playback_tts_max_attempts == 2
    assert settings.playback_scene_pause_duration_ms == 3000
    assert settings.playback_speaker_change_pause_duration_ms == 1000
    assert settings.playback_narrator_sentence_pause_duration_ms == 1000
    assert settings.emotion_arc_max_points == 36
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    assert settings.gemini_thinking_level == config["gemini"]["thinking_level"]


def test_settings_ignores_removed_inter_utterance_pause_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from narravant.core.settings import Settings

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["playback"].pop("inter_utterance_pause_duration_ms", None)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    settings = Settings.load(tmp_path)

    assert settings.playback_scene_pause_duration_ms == 3000
    assert not hasattr(settings, "playback_inter_utterance_pause_duration_ms")


@pytest.mark.parametrize(
    ("model", "minimum_tokens", "connection", "chunk", "http_ms"),
    [
        ("gemini-3.8-flash", 1, 300, 60, 1800000),
        ("gemini-4-argon", 32768, 1200, 1200, 1200000),
        ("gemini-4-hydrogen", 32768, 1200, 1200, 1200000),
        ("gemini-4-carbon", 32768, 1200, 1200, 1200000),
    ],
)
def test_model_settings_reach_generation_and_http_client(
    monkeypatch, tmp_path, model, minimum_tokens, connection, chunk, http_ms
) -> None:
    from google import genai

    from narravant.core.settings import Settings
    from narravant.services.vertex_analysis import VertexDocumentAnalyzer

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["gemini"]["model"] = model
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    captured = {}
    monkeypatch.setattr(genai, "Client", lambda **kwargs: captured.update(kwargs))
    settings = Settings.load(tmp_path)
    analyzer = VertexDocumentAnalyzer(settings)
    analyzer._create_client()
    assert analyzer.connection_timeout_seconds == connection
    assert analyzer.chunk_timeout_seconds == chunk
    assert captured["http_options"]["timeout"] == http_ms
    assert analyzer._request_config(None, max_output_tokens=2048)["max_output_tokens"] == max(minimum_tokens, 2048)
    assert analyzer.processing_timeout_seconds == 1800


def test_model_override_values_are_read_from_yaml(monkeypatch, tmp_path) -> None:
    from narravant.core.settings import Settings
    from narravant.services.vertex_analysis import VertexDocumentAnalyzer

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["gemini"]["model"] = "gemini-4-argon"
    config["gemini"]["model_overrides"]["gemini-4-argon"] = {
        "minimum_output_tokens": 40960,
        "connection_timeout_seconds": 1301,
        "chunk_timeout_seconds": 1302,
        "http_timeout_milliseconds": 1303000,
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    analyzer = VertexDocumentAnalyzer(Settings.load(tmp_path))
    assert analyzer.connection_timeout_seconds == 1301
    assert analyzer.chunk_timeout_seconds == 1302
    assert analyzer.http_timeout_milliseconds == 1303000
    assert analyzer._request_config(None, max_output_tokens=2048)["max_output_tokens"] == 40960


@pytest.mark.parametrize("value", [0, "invalid"])
def test_settings_rejects_invalid_model_override(monkeypatch, tmp_path, value) -> None:
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["gemini"]["model"] = "gemini-4-argon"
    config["gemini"]["model_overrides"] = {"gemini-4-argon": {"minimum_output_tokens": value}}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(SettingsError, match="minimum_output_tokens"):
        Settings.load(tmp_path)


def test_settings_rejects_missing_required_yaml_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config.pop("sse")
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    with pytest.raises(SettingsError, match="sse.heartbeat_interval_seconds"):
        Settings.load(tmp_path)


@pytest.mark.parametrize("value", [0, 725, -1, "invalid"])
def test_settings_validates_narrator_sentence_pause(monkeypatch, tmp_path, value):
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["playback"]["narrator_sentence_pause_duration_ms"] = value
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    if isinstance(value, int) and value >= 0:
        assert Settings.load(tmp_path).playback_narrator_sentence_pause_duration_ms == value
    else:
        with pytest.raises(SettingsError, match="playback.narrator_sentence_pause_duration_ms"):
            Settings.load(tmp_path)


@pytest.mark.parametrize("key", [
    "tts_max_attempts", "scene_pause_duration_ms", "speaker_change_pause_duration_ms",
    "narrator_sentence_pause_duration_ms",
])
def test_settings_requires_playback_configuration(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str) -> None:
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["playback"].pop(key, None)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    with pytest.raises(SettingsError, match=f"playback.{key}"):
        Settings.load(tmp_path)


@pytest.mark.parametrize(
    "key",
    [
        "model",
        "tts_model",
        "operation_settings.source_voice_traits.max_attempts",
        "operation_settings.source_voice_traits.max_output_tokens",
        "operation_settings.screenplay_analysis.max_attempts",
        "generation_max_attempts",
        "operation_settings.voice_design.max_attempts",
        "operation_settings.verify_scene.max_attempts",
        "retry_backoff_seconds",
        "connection_timeout_seconds",
        "chunk_timeout_seconds",
        "processing_timeout_seconds",
        "max_output_tokens",
        "operation_settings.screenplay_analysis.default_max_character_profiles",
        "thinking_level",
    ],
)
def test_settings_rejects_missing_gemini_analysis_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    parent, name = _gemini_setting(config, key)
    parent.pop(name)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    with pytest.raises(SettingsError, match=f"gemini.{key}"):
        Settings.load(tmp_path)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("operation_settings.source_voice_traits.max_attempts", 0),
        ("operation_settings.source_voice_traits.max_output_tokens", 0),
        ("operation_settings.screenplay_analysis.max_attempts", 0),
        ("generation_max_attempts", 0),
        ("operation_settings.voice_design.max_attempts", 0),
        ("retry_backoff_seconds", 0),
        ("connection_timeout_seconds", 0),
        ("chunk_timeout_seconds", 0),
        ("processing_timeout_seconds", 0),
        ("max_output_tokens", 0),
        ("operation_settings.screenplay_analysis.default_max_character_profiles", 0),
        ("operation_settings.source_voice_traits.max_attempts", "3"),
        ("generation_max_attempts", "three"),
    ],
)
def test_settings_rejects_invalid_positive_gemini_integer(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str, value: int | str
) -> None:
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    parent, name = _gemini_setting(config, key)
    parent[name] = value
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    with pytest.raises(SettingsError) as raised:
        Settings.load(tmp_path)
    assert f"gemini.{key} must be" in str(raised.value)


def test_settings_rejects_invalid_gemini_thinking_level(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["gemini"]["thinking_level"] = "minimal"
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    with pytest.raises(SettingsError, match="gemini.thinking_level"):
        Settings.load(tmp_path)


@pytest.mark.parametrize("level", ["LOW", "MEDIUM", "HIGH", "XHIGH"])
def test_settings_accepts_allowed_gemini_thinking_levels(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, level: str
) -> None:
    from narravant.core.settings import ALLOWED_THINKING_LEVELS, Settings

    assert level in ALLOWED_THINKING_LEVELS
    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["gemini"]["thinking_level"] = level
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    settings = Settings.load(tmp_path)
    assert settings.gemini_thinking_level == level


@pytest.mark.parametrize("value", [0, "thirty-six"])
def test_settings_rejects_invalid_emotion_arc_max_points(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, value: int | str
) -> None:
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["emotion_arc"]["max_points"] = value
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    with pytest.raises(SettingsError, match="emotion_arc.max_points"):
        Settings.load(tmp_path)


def test_settings_rejects_missing_emotion_arc_max_points(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["emotion_arc"].pop("max_points")
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    with pytest.raises(SettingsError, match="emotion_arc.max_points"):
        Settings.load(tmp_path)


def test_settings_requires_valid_logging_level(monkeypatch: pytest.MonkeyPatch) -> None:
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    monkeypatch.setenv("LOG_LEVEL", "verbose")

    with pytest.raises(SettingsError, match="LOG_LEVEL"):
        Settings.load(BACKEND_ROOT)


def test_runtime_logging_keeps_external_http_transport_logs_at_warning() -> None:
    from narravant.main import configure_runtime_logging

    logger_names = (
        "narravant",
        "urllib3",
        "httpcore",
        "httpcore2",
        "httpx",
        "httpx2",
        "charset_normalizer",
        "asyncio",
        "uvicorn.access",
    )
    original_levels = {name: logging.getLogger(name).level for name in logger_names}
    try:
        configure_runtime_logging("DEBUG")

        assert logging.getLogger("narravant").level == logging.DEBUG
        assert all(logging.getLogger(name).level == logging.WARNING for name in logger_names[1:])
    finally:
        for name, level in original_levels.items():
            logging.getLogger(name).setLevel(level)


def test_settings_loads_valence_search_similarity_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from narravant.core.settings import Settings

    _set_required_environment(monkeypatch)
    settings = Settings.load(BACKEND_ROOT)
    assert settings.valence_similarity_threshold == 0.5
    assert settings.valence_max_arc_distance == 0.5


@pytest.mark.parametrize("invalid_threshold", [-0.1, 1.1, "not-a-number"])
def test_settings_rejects_invalid_valence_similarity_threshold(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, invalid_threshold: object
) -> None:
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["valence_search"]["similarity_threshold"] = invalid_threshold
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    with pytest.raises(SettingsError, match="valence_search.similarity_threshold"):
        Settings.load(tmp_path)


@pytest.mark.asyncio
async def test_request_validation_uses_common_error_envelope(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR, logger="narravant.api.errors")
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/documents/import",
            "headers": [
                (b"content-type", b"multipart/form-data; boundary=diagnostic"),
                (b"content-length", b"123"),
            ],
        }
    )
    handler = app.exception_handlers[RequestValidationError]
    response = await handler(
        request,
        RequestValidationError([{"type": "greater_than", "loc": ("query", "limit")}]),
    )

    assert response.status_code == 422
    body = response.body.decode("utf-8")
    assert '"error"' in body
    assert '"VALIDATION_ERROR"' in body
    assert '"detail"' not in body
    assert "path=/api/v1/documents/import" in caplog.text
    assert "content_type=multipart/form-data; boundary=diagnostic" in caplog.text


@pytest.mark.asyncio
async def test_known_upload_validation_error_logs_request_path(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.ERROR, logger="narravant.api.errors")
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/v1/documents/import",
            "headers": [],
        }
    )
    handler = app.exception_handlers[ApiError]

    response = await handler(
        request,
        ApiError(422, ApiErrorCode.VALIDATION_ERROR, "対応していないファイル形式です。"),
    )

    assert response.status_code == 422
    assert "path=/api/v1/documents/import" in caplog.text
    assert "code=VALIDATION_ERROR" in caplog.text


def test_settings_loads_narrative_adaptation_parameters(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from narravant.core.settings import Settings

    _set_required_environment(monkeypatch)
    settings = Settings.load(BACKEND_ROOT)

    assert settings.gemini_text_reader_source_unit_max_characters == 24000
    assert settings.gemini_text_reader_source_unit_overlap_characters == 3000
    assert settings.gemini_pdf_classifier_page_window == 8
    assert settings.gemini_pdf_reader_page_window == 6
    assert settings.gemini_pdf_reader_page_overlap == 1
    assert settings.gemini_reader_refinement_max_attempts == 2
    assert settings.gemini_scene_regeneration_max_attempts == 3
    assert settings.gemini_import_continuation_max_attempts == 9
    assert settings.gemini_classification_max_output_tokens == 2048
    assert settings.gemini_reader_max_output_tokens == 8192
    assert settings.gemini_planning_max_output_tokens == 65536
    assert settings.gemini_scene_writing_max_output_tokens == 16384
    assert settings.gemini_performance_review_max_output_tokens == settings.gemini_max_output_tokens == 65536
    assert settings.gemini_verification_max_output_tokens == settings.gemini_max_output_tokens == 65536
    assert settings.gemini_verification_max_attempts == 3
    analysis = settings.gemini_operation_settings["screenplay_analysis"]
    assert analysis.thinking_level == "HIGH"
    short_analysis = analysis.short_script
    assert short_analysis is not None
    assert short_analysis.max_scenes == 6
    assert short_analysis.max_characters == 12000
    assert short_analysis.model == "gemini-3.8-flash"
    assert short_analysis.thinking_level == "MEDIUM"


@pytest.mark.parametrize(
    ("key", "value"),
    [("max_scenes", 0), ("max_characters", 12.5), ("max_scenes", True), ("thinking_level", "TURBO")],
)
def test_settings_rejects_invalid_short_script_analysis_values(monkeypatch, tmp_path, key, value) -> None:
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["gemini"]["operation_settings"]["screenplay_analysis"]["short_script"][key] = value
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    with pytest.raises(SettingsError, match=rf"gemini\.operation_settings\.screenplay_analysis\.short_script\.{key}"):
        Settings.load(tmp_path)


@pytest.mark.parametrize(
    "key",
    [
        "operation_settings.read_text_window.window_max_characters",
        "operation_settings.read_text_window.overlap_characters",
        "operation_settings.classify_pdf_window.window_pages",
        "operation_settings.read_pdf_window.window_pages",
        "operation_settings.read_pdf_window.overlap_pages",
        "operation_settings.read_text_window.max_attempts",
        "shared_limits.scene_generation.max_attempts",
        "shared_limits.source_classification.max_output_tokens",
        "shared_limits.source_reading.max_output_tokens",
        "operation_settings.plan_scenes.max_output_tokens",
        "shared_limits.scene_generation.max_output_tokens",
        "operation_settings.verify_scene.max_output_tokens",
    ],
)
def test_settings_rejects_missing_narrative_adaptation_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, key: str
) -> None:
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    parent, name = _gemini_setting(config, key)
    parent.pop(name)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    with pytest.raises(SettingsError, match=f"gemini.{key}"):
        Settings.load(tmp_path)


def test_settings_rejects_invalid_overlap_relationships(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)

    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["gemini"]["operation_settings"]["read_text_window"]["overlap_characters"] = 24000
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(
        SettingsError,
        match="gemini.operation_settings.read_text_window.overlap_characters must be less than",
    ):
        Settings.load(tmp_path)

    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["gemini"]["operation_settings"]["read_pdf_window"]["overlap_pages"] = 6
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(
        SettingsError,
        match="gemini.operation_settings.read_pdf_window.overlap_pages must be less than window_pages",
    ):
        Settings.load(tmp_path)


def test_get_narrative_adaptation_service_constructs_with_runtime_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import MagicMock

    from narravant.api.dependencies import get_narrative_adaptation_service
    from narravant.core.settings import Settings
    from narravant.services.narrative_adaptation import NarrativeAdaptationService
    from narravant.services.vertex_analysis import VertexDocumentAnalyzer

    _set_required_environment(monkeypatch)
    settings = Settings.load(BACKEND_ROOT)
    analyzer = MagicMock(spec=VertexDocumentAnalyzer)

    service = get_narrative_adaptation_service(settings, analyzer)
    assert isinstance(service, NarrativeAdaptationService)
    assert (
        service.config.text_reader_source_unit_max_characters == settings.gemini_text_reader_source_unit_max_characters
    )
    assert (
        service.config.text_reader_source_unit_overlap_characters
        == settings.gemini_text_reader_source_unit_overlap_characters
    )
    assert service.config.pdf_classifier_page_window == settings.gemini_pdf_classifier_page_window
    assert service.config.pdf_reader_page_window == settings.gemini_pdf_reader_page_window
    assert service.config.pdf_reader_page_overlap == settings.gemini_pdf_reader_page_overlap
    assert service.config.reader_refinement_max_attempts == settings.gemini_reader_refinement_max_attempts
    assert service.config.scene_regeneration_max_attempts == settings.gemini_scene_regeneration_max_attempts
    assert service.config.classification_max_output_tokens == settings.gemini_classification_max_output_tokens
    assert service.config.reader_max_output_tokens == settings.gemini_reader_max_output_tokens
    assert service.config.planning_max_output_tokens == settings.gemini_planning_max_output_tokens
    assert service.config.scene_writing_max_output_tokens == settings.gemini_scene_writing_max_output_tokens
    assert service.config.verification_max_output_tokens == settings.gemini_verification_max_output_tokens


def test_settings_resolves_default_per_operation_models_and_thinking_levels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from narravant.core.settings import Settings

    _set_required_environment(monkeypatch)
    settings = Settings.load(BACKEND_ROOT)

    expected = {
        "classify_text_source": ("gemini-3.8-flash", "LOW"),
        "read_text_window": ("gemini-3.8-flash", "MEDIUM"),
        "build_causal_edges": ("gemini-3.8-flash", "MEDIUM"),
        "plan_scenes": ("gemini-3.8-flash", "HIGH"),
        "write_scene": ("gemini-3.8-flash", "MEDIUM"),
        "revise_scene": ("gemini-3.8-flash", "MEDIUM"),
        "repair_combined_speaker_cues": ("gemini-3.8-flash", "LOW"),
        "verify_scene": ("gemini-3.8-flash", "MEDIUM"),
        "screenplay_analysis": ("gemini-3.8-flash", "HIGH"),
        "performance_context": ("gemini-3.8-flash", "LOW"),
        "performance_review": ("gemini-3.8-flash", "LOW"),
        "pronunciation_dictionary": ("gemini-3.8-flash", "MEDIUM"),
        "voice_naming": ("gemini-3.8-flash", "LOW"),
    }
    for operation, (expected_model, expected_level) in expected.items():
        resolved = settings.resolve_gemini_operation(operation)
        assert (resolved.model, resolved.thinking_level) == (expected_model, expected_level)


@pytest.mark.asyncio
async def test_analyzer_uses_per_operation_model_thinking_and_overrides(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from time import monotonic
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from narravant.core.settings import Settings
    from narravant.services.vertex_analysis import CollectedStream, VertexDocumentAnalyzer

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["gemini"]["model"] = "gemini-3.8-flash"
    config["gemini"]["operation_settings"]["plan_scenes"].update(
        model="gemini-4-hydrogen", thinking_level="XHIGH", max_output_tokens=2048,
    )
    config["gemini"]["operation_settings"]["pronunciation_dictionary"].update(
        model="gemini-3.8-flash", thinking_level="HIGH",
    )
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    settings = Settings.load(tmp_path)
    analyzer = VertexDocumentAnalyzer(settings)

    captured_calls: list[dict[str, object]] = []

    class DummyClient:
        def __init__(self) -> None:
            self.aio = self
            self.aclose = AsyncMock()

            class Models:
                async def generate_content_stream(self, **kwargs):
                    captured_calls.append(kwargs)

                    async def stream():
                        yield SimpleNamespace(text='{"ok": true}')

                    return stream()

            self.models = Models()

    analyzer._create_client = lambda: DummyClient()
    analyzer._finish_reasons = lambda _: ("STOP",)
    analyzer._token_counts = lambda _: (10, 5, 0, 15)

    await analyzer._collect_stream_text_async(
        contents="plan prompt",
        on_progress=lambda _: None,
        config={"response_mime_type": "application/json"},
        operation="plan_scenes",
        attempt=1,
        processing_deadline=monotonic() + 60,
        allow_non_stop=False,
        max_output_tokens=2048,
    )
    assert len(captured_calls) == 1
    assert captured_calls[0]["model"] == "gemini-4-hydrogen"
    cfg = captured_calls[0]["config"]
    assert cfg["thinking_config"] == {"thinking_level": "XHIGH"}
    assert cfg["max_output_tokens"] == 32768

    # Changing top-level gemini.model to gemini-4-hydrogen switches all operations (including
    # pronunciation_dictionary and voice_naming) to gemini-4-hydrogen and its 32,768 output floor.
    hydrogen_config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    hydrogen_config["gemini"]["model"] = "gemini-4-hydrogen"
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(hydrogen_config), encoding="utf-8")
    hydrogen_settings = Settings.load(tmp_path)
    operations = list(hydrogen_config["gemini"]["operation_settings"])
    assert "pronunciation_dictionary" in operations
    assert "voice_naming" in operations
    for operation in operations:
        resolved = hydrogen_settings.resolve_gemini_operation(operation)
        assert resolved.model == "gemini-4-hydrogen"
        assert resolved.minimum_output_tokens == 32768

    hydrogen_analyzer = VertexDocumentAnalyzer(hydrogen_settings)
    pronunciation_req = hydrogen_analyzer._request_config(
        {"response_mime_type": "application/json"},
        max_output_tokens=32768,
        operation="pronunciation_dictionary",
    )
    assert pronunciation_req["max_output_tokens"] == 32768
    assert pronunciation_req["thinking_config"] == {"thinking_level": "MEDIUM"}
    hydrogen_analyzer._collect_stream_text = lambda **kwargs: CollectedStream('{"candidates":[]}', 17, ("STOP",))
    assert hydrogen_analyzer.extract_pronunciation_candidates(
        [{"fragment_id": "0", "text": "Text.", "language_code": "en-US"}]
    ) == {"candidates": []}


def test_settings_rejects_invalid_operation_settings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["gemini"]["operation_settings"]["write_scene"]["thinking_level"] = "MINIMAL"
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")

    with pytest.raises(SettingsError, match=r"gemini\.operation_settings\.write_scene\.thinking_level"):
        Settings.load(tmp_path)


def test_import_duration_settings_defaults(monkeypatch):
    from narravant.core.settings import Settings

    _set_required_environment(monkeypatch)
    settings = Settings.load(BACKEND_ROOT)
    assert settings.file_import_default_max_duration_minutes == 150
    assert settings.file_import_shortening_max_source_characters == 1_000_000


@pytest.mark.parametrize("key", ["default_max_duration_minutes", "shortening_max_source_characters"])
@pytest.mark.parametrize("value", [True, 0, 1.5, "150", None])
def test_import_duration_settings_require_strict_integers(monkeypatch, tmp_path, key, value):
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["file_import"].update(default_max_duration_minutes=150, shortening_max_source_characters=1_000_000)
    if value is None:
        del config["file_import"][key]
    else:
        config["file_import"][key] = value
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(SettingsError, match=key):
        Settings.load(tmp_path)


def test_import_duration_default_rejects_more_than_one_day(monkeypatch, tmp_path):
    from narravant.core.settings import Settings, SettingsError

    _set_required_environment(monkeypatch)
    config = yaml.safe_load((BACKEND_ROOT / "config.yaml").read_text(encoding="utf-8"))
    config["file_import"].update(default_max_duration_minutes=1441, shortening_max_source_characters=1_000_000)
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(SettingsError, match="default_max_duration_minutes"):
        Settings.load(tmp_path)
