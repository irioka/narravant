from pathlib import Path

import pytest

from narravant.core.settings import Settings, SettingsError

BACKEND_ROOT = Path(__file__).resolve().parents[1]


def test_desktop_settings_merge_nested_overrides_and_inherit_defaults(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    original = """# User-owned settings
gemini:
  model: synthetic-text
  model_overrides:
    gemini-4-argon:
      chunk_timeout_seconds: 97
    synthetic-text:
      minimum_output_tokens: 21
  operation_settings:
    write_scene:
      model: gemini-4-argon
    classify_text_source:
      thinking_level: null
    read_pdf_window: {}
    screenplay_analysis:
      short_script: null
playback:
  scene_pause_duration_ms: 0
"""
    config.write_text(original, encoding="utf-8")

    database = tmp_path / "narravant.sqlite3"
    settings = Settings.load(BACKEND_ROOT, desktop_database=database, desktop_config=config)

    assert settings.sqlite_db_path == database
    assert settings.gemini_api_key is None
    assert settings.gemini_model == "synthetic-text"
    assert settings.gemini_tts_model == "gemini-3.8-flash-tts"
    assert settings.gemini_minimum_output_tokens == 21
    write = settings.resolve_gemini_operation("write_scene")
    assert write.model == "gemini-4-argon"
    assert write.thinking_level == "MEDIUM"
    assert write.chunk_timeout_seconds == 97
    assert write.connection_timeout_seconds == 1200
    assert settings.resolve_gemini_operation("classify_text_source").thinking_level == "MEDIUM"
    assert settings.gemini_pdf_reader_page_window == 6
    assert settings.gemini_operation_settings["screenplay_analysis"].short_script is None
    assert settings.playback_scene_pause_duration_ms == 0
    assert config.read_text(encoding="utf-8") == original


def test_desktop_settings_replace_pattern_array(tmp_path: Path) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(
        """valence_patterns:
  - {id: n, name: Synthetic, description: First, control_values: [2, 6, 2, 6]}
  - {id: reverse_n, name: Reverse N, control_values: [7, 1, 7, 1]}
  - {id: v, name: V, control_values: [7, 1, 7]}
  - {id: reverse_v, name: Reverse V, control_values: [1, 7, 1]}
  - {id: rise, name: Rise, control_values: [1, 7]}
  - {id: fall, name: Fall, control_values: [7, 1]}
""",
        encoding="utf-8",
    )

    settings = Settings.load(BACKEND_ROOT, desktop_database=tmp_path / "db", desktop_config=config)

    assert len(settings.valence_patterns) == 6
    assert settings.valence_patterns[0].name == "Synthetic"
    assert settings.valence_patterns[0].control_values == (2, 6, 2, 6)


@pytest.mark.parametrize("content", [None, "", "# Empty settings\n", "{}\n"])
def test_desktop_settings_accept_no_overrides(tmp_path: Path, content: str | None) -> None:
    config = tmp_path / "config.yaml"
    if content is not None:
        config.write_text(content, encoding="utf-8")

    settings = Settings.load(BACKEND_ROOT, desktop_database=tmp_path / "db", desktop_config=config)

    assert settings.gemini_model == "gemini-3.8-flash"
    assert config.exists() == (content is not None)


@pytest.mark.parametrize(
    ("content", "line", "setting"),
    [
        ("gemini:\n  api_key: synthetic-private-value\n", 2, "gemini"),
        ("sqlite_db_path: synthetic-private-value\n", 1, None),
        ("gemini:\n  base_url: synthetic-private-value\n", 2, "gemini"),
        ("playback:\n  inter_utterance_pause_ms: 10\n", 2, "playback"),
        ("gemini:\n  model: example\n  model: synthetic-private-value\n", 3, None),
        ("gemini:\n  model: [synthetic-private-value\n", 3, None),
        ("gemini: null\n", 1, "gemini"),
        ("null\n", 1, None),
        ("''\n", 1, None),
        ("gemini:\n  model: 'synthetic-private-value\x00'\n", 2, None),
        ("gemini:\n  model: null\n", 2, "gemini.model"),
        ("gemini:\n  operation_settings:\n    synthetic-private-value: {}\n", 3, "gemini.operation_settings"),
        ("gemini:\n  model_overrides:\n    GEMINI_API_KEY: {}\n", 3, "gemini.model_overrides"),
        (
            "gemini:\n  model_overrides:\n    synthetic-private-value:\n      chunk_timeout_seconds: 0\n",
            4,
            "gemini.model_overrides",
        ),
        (
            "gemini:\n  operation_settings:\n    write_scene:\n      thinking_level: synthetic-private-value\n",
            4,
            "gemini.operation_settings.write_scene.thinking_level",
        ),
        (
            "gemini:\n  operation_settings:\n    read_text_window:\n      overlap_characters: 25000\n",
            4,
            "gemini.operation_settings.read_text_window.overlap_characters",
        ),
        ("valence_vectorization:\n  algorithm: synthetic-private-value\n", 2, "valence_vectorization.algorithm"),
        ("sse:\n  heartbeat_interval_seconds: -1\n", 2, "sse.heartbeat_interval_seconds"),
        ("playback:\n  tts_max_attempts: true\n", 2, "playback.tts_max_attempts"),
        ("file_import:\n  txt_minimum_confidence: 1.5\n", 2, "file_import.txt_minimum_confidence"),
        ("valence_patterns: []\n", 1, "valence_patterns"),
    ],
)
def test_desktop_settings_reject_invalid_overrides_with_safe_diagnostics(
    tmp_path: Path, content: str, line: int, setting: str | None
) -> None:
    config = tmp_path / "config.yaml"
    config.write_text(content, encoding="utf-8")

    with pytest.raises(SettingsError) as raised:
        Settings.load(BACKEND_ROOT, desktop_database=tmp_path / "db", desktop_config=config)

    from narravant.core.settings import DesktopConfigError

    error = raised.value
    assert isinstance(error, DesktopConfigError)
    assert error.line == line
    assert isinstance(error.column, int) and error.column >= 1
    assert error.setting == setting
    assert "synthetic-private-value" not in str(error)
    assert str(config) not in str(error)
    assert config.read_text(encoding="utf-8") == content
