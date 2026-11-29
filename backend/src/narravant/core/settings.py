"""Validated runtime settings for the FastAPI application."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml

from narravant.core.gemini_safety import validate_safety_threshold
from narravant.core.valence_pattern import (
    ValencePattern,
    ValencePatternConfigurationError,
    load_valence_patterns,
)
from narravant.core.valence_vector import (
    ValenceVectorizationError,
    ValenceVectorizationProfile,
    load_valence_vectorization_profile,
)
from narravant.domain.import_duration import MAX_DURATION_MINUTES


class SettingsError(RuntimeError):
    """Raised when a required startup setting is missing or invalid."""


LOG_LEVEL_NAMES = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})
THINKING_LEVEL_ORDER = ("LOW", "MEDIUM", "HIGH", "XHIGH")
ALLOWED_THINKING_LEVELS = frozenset(THINKING_LEVEL_ORDER)
ThinkingLevel = Literal["LOW", "MEDIUM", "HIGH", "XHIGH"]
_OVERRIDE_LIMIT_KEYS = frozenset(
    {
        "minimum_output_tokens",
        "connection_timeout_seconds",
        "chunk_timeout_seconds",
        "http_timeout_milliseconds",
    }
)
_OPERATION_SETTING_KEYS = frozenset({"model", "thinking_level", "max_output_tokens"})
# Map runtime fields to their grouped YAML settings.
_PROCESS_SETTING_PATHS = {
    "performance_review_max_attempts": ("shared_limits", "performance_review", "max_attempts"),
    "performance_review_max_output_tokens": ("shared_limits", "performance_review", "max_output_tokens"),
    "performance_context_window_max_characters": ("operation_settings", "performance_context", "window_max_characters"),
    "source_voice_traits_max_attempts": ("operation_settings", "source_voice_traits", "max_attempts"),
    "source_voice_traits_max_output_tokens": ("operation_settings", "source_voice_traits", "max_output_tokens"),
    "analysis_max_attempts": ("operation_settings", "screenplay_analysis", "max_attempts"),
    "max_main_characters": ("operation_settings", "screenplay_analysis", "default_max_character_profiles"),
    "planning_max_attempts": ("operation_settings", "plan_scenes", "max_attempts"),
    "planning_max_output_tokens": ("operation_settings", "plan_scenes", "max_output_tokens"),
    "voice_design_max_attempts": ("operation_settings", "voice_design", "max_attempts"),
    "import_continuation_max_attempts": ("shared_limits", "screenplay_conversion", "max_attempts"),
    "import_max_fountain_characters": ("shared_limits", "screenplay_conversion", "max_fountain_characters"),
    "text_reader_source_unit_max_characters": ("operation_settings", "read_text_window", "window_max_characters"),
    "text_reader_source_unit_overlap_characters": ("operation_settings", "read_text_window", "overlap_characters"),
    "pdf_classifier_page_window": ("operation_settings", "classify_pdf_window", "window_pages"),
    "pdf_reader_page_window": ("operation_settings", "read_pdf_window", "window_pages"),
    "pdf_reader_page_overlap": ("operation_settings", "read_pdf_window", "overlap_pages"),
    "reader_refinement_max_attempts": ("operation_settings", "read_text_window", "max_attempts"),
    "scene_regeneration_max_attempts": ("shared_limits", "scene_generation", "max_attempts"),
    "scene_writing_max_output_tokens": ("shared_limits", "scene_generation", "max_output_tokens"),
    "classification_max_output_tokens": ("shared_limits", "source_classification", "max_output_tokens"),
    "reader_max_output_tokens": ("shared_limits", "source_reading", "max_output_tokens"),
    "verification_max_output_tokens": ("operation_settings", "verify_scene", "max_output_tokens"),
    "verification_max_attempts": ("operation_settings", "verify_scene", "max_attempts"),
}


def _required_environment(name: str) -> str:
    value = os.getenv(name)
    if value is None or not value.strip():
        raise SettingsError(f"Required environment variable {name} is not configured")
    return value.strip()


def _required_non_empty_string(data: dict[str, Any], *path: str) -> str:
    value = _required_yaml_value(data, *path)
    if not isinstance(value, str) or not value.strip():
        dotted_path = ".".join(path)
        raise SettingsError(f"{dotted_path} must be a non-empty string")
    return value.strip()


def _parse_positive_int(raw_value: Any, error_label: str) -> int:
    if isinstance(raw_value, bool):
        raise SettingsError(f"{error_label} must be an integer")
    try:
        value = int(raw_value)
    except (TypeError, ValueError) as exc:
        raise SettingsError(f"{error_label} must be an integer") from exc
    if value < 1:
        raise SettingsError(f"{error_label} must be at least 1")
    return value


def _parse_model_overrides(gemini: dict[str, Any]) -> dict[str, GeminiModelOverride]:
    overrides = _required_yaml_value({"gemini": gemini}, "gemini", "model_overrides")
    if not isinstance(overrides, dict):
        raise SettingsError("gemini.model_overrides must be a mapping")
    parsed: dict[str, GeminiModelOverride] = {}
    for model_name, raw_override in overrides.items():
        if not isinstance(model_name, str) or not model_name.strip():
            raise SettingsError("gemini.model_overrides keys must be non-empty strings")
        if not isinstance(raw_override, dict):
            raise SettingsError(f"gemini.model_overrides.{model_name} must be a mapping")
        if set(raw_override) - _OVERRIDE_LIMIT_KEYS:
            raise SettingsError(f"gemini.model_overrides.{model_name} contains unsupported settings")
        parsed[model_name.strip()] = GeminiModelOverride(
            minimum_output_tokens=(
                _parse_positive_int(
                    raw_override["minimum_output_tokens"],
                    f"gemini.model_overrides.{model_name}.minimum_output_tokens",
                )
                if "minimum_output_tokens" in raw_override
                else None
            ),
            connection_timeout_seconds=(
                _parse_positive_int(
                    raw_override["connection_timeout_seconds"],
                    f"gemini.model_overrides.{model_name}.connection_timeout_seconds",
                )
                if "connection_timeout_seconds" in raw_override
                else None
            ),
            chunk_timeout_seconds=(
                _parse_positive_int(
                    raw_override["chunk_timeout_seconds"],
                    f"gemini.model_overrides.{model_name}.chunk_timeout_seconds",
                )
                if "chunk_timeout_seconds" in raw_override
                else None
            ),
            http_timeout_milliseconds=(
                _parse_positive_int(
                    raw_override["http_timeout_milliseconds"],
                    f"gemini.model_overrides.{model_name}.http_timeout_milliseconds",
                )
                if "http_timeout_milliseconds" in raw_override
                else None
            ),
        )
    return parsed


def _parse_operation_settings(gemini: dict[str, Any]) -> dict[str, GeminiOperationSetting]:
    if "operation_settings" not in gemini:
        return {}
    raw_ops = gemini["operation_settings"]
    if not isinstance(raw_ops, dict):
        raise SettingsError("gemini.operation_settings must be a mapping")
    parsed: dict[str, GeminiOperationSetting] = {}
    for op_name, raw_entry in raw_ops.items():
        if not isinstance(op_name, str) or not op_name.strip():
            raise SettingsError("gemini.operation_settings keys must be non-empty strings")
        if not isinstance(raw_entry, dict):
            raise SettingsError(f"gemini.operation_settings.{op_name} must be a mapping")
        normalized_name = op_name.strip()
        allowed_keys = _OPERATION_SETTING_KEYS | {
            key
            for section, name, key in _PROCESS_SETTING_PATHS.values()
            if section == "operation_settings" and name == normalized_name
        }
        if normalized_name == "screenplay_analysis":
            allowed_keys = allowed_keys | {"short_script"}
        if set(raw_entry) - allowed_keys:
            raise SettingsError(f"gemini.operation_settings.{op_name} contains unsupported settings")
        model: str | None = None
        if "model" in raw_entry and raw_entry["model"] is not None:
            raw_model = raw_entry["model"]
            if not isinstance(raw_model, str) or not raw_model.strip():
                raise SettingsError(f"gemini.operation_settings.{op_name}.model must be a non-empty string")
            model = raw_model.strip()
        thinking_level: str | None = None
        if "thinking_level" in raw_entry and raw_entry["thinking_level"] is not None:
            raw_level = raw_entry["thinking_level"]
            if not isinstance(raw_level, str) or raw_level.strip().upper() not in ALLOWED_THINKING_LEVELS:
                raise SettingsError(
                    f"gemini.operation_settings.{op_name}.thinking_level must be LOW, MEDIUM, HIGH, or XHIGH"
                )
            thinking_level = raw_level.strip().upper()
        parsed[normalized_name] = GeminiOperationSetting(
            model=model,
            thinking_level=thinking_level,
            short_script=_parse_short_script_analysis(gemini, op_name) if "short_script" in raw_entry else None,
            max_output_tokens=(
                _required_strict_positive_integer(
                    {"gemini": gemini}, "gemini", "operation_settings", op_name, "max_output_tokens"
                )
                if "max_output_tokens" in raw_entry
                else None
            ),
        )
    return parsed


@dataclass(frozen=True)
class GeminiModelOverride:
    """Optional limit and timeout overrides keyed by Gemini model name."""

    minimum_output_tokens: int | None = None
    connection_timeout_seconds: int | None = None
    chunk_timeout_seconds: int | None = None
    http_timeout_milliseconds: int | None = None


@dataclass(frozen=True)
class GeminiOperationSetting:
    """Optional model and thinking-level overrides keyed by operation name."""

    model: str | None = None
    thinking_level: str | None = None
    short_script: GeminiShortScriptAnalysis | None = None
    max_output_tokens: int | None = None


@dataclass(frozen=True)
class GeminiShortScriptAnalysis:
    max_scenes: int
    max_characters: int
    model: str
    thinking_level: str


@dataclass(frozen=True)
class ResolvedGeminiOperation:
    """Resolved model, thinking level, output floor, and timeouts for an operation."""

    model: str
    thinking_level: str
    minimum_output_tokens: int
    connection_timeout_seconds: int
    chunk_timeout_seconds: int
    http_timeout_milliseconds: int


def _required_yaml_value(data: dict[str, Any], *path: str) -> Any:
    value: Any = data
    for part in path:
        if not isinstance(value, dict) or part not in value:
            dotted_path = ".".join(path)
            raise SettingsError(f"Required config.yaml key {dotted_path} is not configured")
        value = value[part]
    if value is None:
        dotted_path = ".".join(path)
        raise SettingsError(f"Required config.yaml key {dotted_path} is not configured")
    return value


def _required_strict_positive_integer(data: dict[str, Any], *path: str, maximum: int | None = None) -> int:
    raw = _required_yaml_value(data, *path)
    if type(raw) is not int or raw < 1 or (maximum is not None and raw > maximum):
        bounds = f"1 to {maximum}" if maximum is not None else "at least 1"
        raise SettingsError(f"Required config.yaml key {'.'.join(path)} must be an integer {bounds}")
    return raw


def _validate_shared_limits(gemini: dict[str, Any]) -> None:
    limits = gemini.get("shared_limits", {})
    if not isinstance(limits, dict):
        raise SettingsError("gemini.shared_limits must be a mapping")
    for name, entry in limits.items():
        allowed = {
            key
            for section, group, key in _PROCESS_SETTING_PATHS.values()
            if section == "shared_limits" and group == name
        }
        if not allowed:
            raise SettingsError(f"gemini.shared_limits.{name} is not a supported group")
        if not isinstance(entry, dict):
            raise SettingsError(f"gemini.shared_limits.{name} must be a mapping")
        if set(entry) - allowed:
            raise SettingsError(f"gemini.shared_limits.{name} contains unsupported settings")


def _parse_short_script_analysis(gemini: dict[str, Any], operation: str) -> GeminiShortScriptAnalysis | None:
    raw = gemini["operation_settings"][operation]["short_script"]
    if raw is None:
        return None
    path = ("gemini", "operation_settings", operation, "short_script")
    label = ".".join(path)
    if not isinstance(raw, dict):
        raise SettingsError(f"{label} must be a mapping or null")
    if set(raw) - {"max_scenes", "max_characters", "model", "thinking_level"}:
        raise SettingsError(f"{label} contains unsupported settings")
    config = {"gemini": gemini}
    initial = _required_non_empty_string(config, *path, "thinking_level").upper()
    if initial not in ALLOWED_THINKING_LEVELS:
        raise SettingsError(f"{label}.thinking_level must be LOW, MEDIUM, HIGH, or XHIGH")
    return GeminiShortScriptAnalysis(
        max_scenes=_required_strict_positive_integer(config, *path, "max_scenes"),
        max_characters=_required_strict_positive_integer(config, *path, "max_characters"),
        model=_required_non_empty_string(config, *path, "model"),
        thinking_level=initial,
    )


@dataclass(frozen=True)
class Settings:
    """All values needed to construct the production runtime dependencies."""

    log_level: str
    sqlite_db_path: Path
    local_storage_path: Path
    gemini_api_key: str
    gemini_model: str
    gemini_tts_model: str
    gemini_safety_threshold: str
    gemini_performance_review_max_attempts: int
    gemini_performance_review_max_output_tokens: int
    gemini_performance_context_window_max_characters: int
    gemini_source_voice_traits_max_attempts: int
    gemini_source_voice_traits_max_output_tokens: int
    gemini_analysis_max_attempts: int
    gemini_planning_max_attempts: int
    gemini_generation_max_attempts: int
    gemini_voice_design_max_attempts: int
    gemini_retry_backoff_seconds: int
    gemini_connection_timeout_seconds: int
    gemini_chunk_timeout_seconds: int
    gemini_processing_timeout_seconds: int
    gemini_http_timeout_milliseconds: int
    gemini_minimum_output_tokens: int
    gemini_max_output_tokens: int
    gemini_max_main_characters: int
    gemini_thinking_level: str
    gemini_import_continuation_max_attempts: int
    gemini_import_max_fountain_characters: int
    gemini_text_reader_source_unit_max_characters: int
    gemini_text_reader_source_unit_overlap_characters: int
    gemini_pdf_classifier_page_window: int
    gemini_pdf_reader_page_window: int
    gemini_pdf_reader_page_overlap: int
    gemini_reader_refinement_max_attempts: int
    gemini_scene_regeneration_max_attempts: int
    gemini_classification_max_output_tokens: int
    gemini_reader_max_output_tokens: int
    gemini_planning_max_output_tokens: int
    gemini_scene_writing_max_output_tokens: int
    gemini_verification_max_output_tokens: int
    gemini_verification_max_attempts: int
    playback_tts_max_attempts: int
    playback_scene_pause_duration_ms: int
    playback_speaker_change_pause_duration_ms: int
    playback_narrator_sentence_pause_duration_ms: int
    emotion_arc_max_points: int
    sse_heartbeat_interval_seconds: int
    sse_poll_interval_milliseconds: int
    file_import_default_max_duration_minutes: int
    file_import_shortening_max_source_characters: int
    file_import_max_size_mb: int
    file_import_pdf_max_pages: int
    file_import_fdx_max_depth: int
    file_import_txt_minimum_confidence: float
    file_import_draft_ttl_seconds: int
    valence_vectorization: ValenceVectorizationProfile
    valence_patterns: tuple[ValencePattern, ...]
    valence_similarity_threshold: float
    gemini_model_overrides: dict[str, GeminiModelOverride] = field(default_factory=dict)
    gemini_operation_settings: dict[str, GeminiOperationSetting] = field(default_factory=dict)
    gemini_base_minimum_output_tokens: int | None = None
    gemini_base_connection_timeout_seconds: int | None = None
    gemini_base_chunk_timeout_seconds: int | None = None
    gemini_base_http_timeout_milliseconds: int | None = None

    @property
    def valence_max_arc_distance(self) -> float:
        return round(1.0 - self.valence_similarity_threshold, 6)

    @property
    def valence_vector_profile_fingerprint(self) -> str:
        return self.valence_vectorization.fingerprint()

    def resolve_model_limits(self, model: str) -> tuple[int, int, int, int]:
        """Resolve output-token floor and transport timeouts for the given Gemini model."""
        base_min = (
            self.gemini_base_minimum_output_tokens
            if self.gemini_base_minimum_output_tokens is not None
            else self.gemini_minimum_output_tokens
        )
        base_conn = (
            self.gemini_base_connection_timeout_seconds
            if self.gemini_base_connection_timeout_seconds is not None
            else self.gemini_connection_timeout_seconds
        )
        base_chunk = (
            self.gemini_base_chunk_timeout_seconds
            if self.gemini_base_chunk_timeout_seconds is not None
            else self.gemini_chunk_timeout_seconds
        )
        base_http = (
            self.gemini_base_http_timeout_milliseconds
            if self.gemini_base_http_timeout_milliseconds is not None
            else self.gemini_http_timeout_milliseconds
        )
        override = self.gemini_model_overrides.get(model)
        if override is None:
            return (base_min, base_conn, base_chunk, base_http)
        return (
            override.minimum_output_tokens if override.minimum_output_tokens is not None else base_min,
            override.connection_timeout_seconds if override.connection_timeout_seconds is not None else base_conn,
            override.chunk_timeout_seconds if override.chunk_timeout_seconds is not None else base_chunk,
            override.http_timeout_milliseconds if override.http_timeout_milliseconds is not None else base_http,
        )

    def resolve_gemini_operation(
        self,
        operation: str | None = None,
        *,
        default_model: str | None = None,
        default_thinking_level: str | None = None,
    ) -> ResolvedGeminiOperation:
        """Resolve effective model, thinking level, output floor, and timeouts for an operation."""
        op_setting = self.gemini_operation_settings.get(operation or "")
        model = (
            default_model
            if default_model is not None and default_model != self.gemini_model
            else (op_setting.model if op_setting and op_setting.model else (default_model or self.gemini_model))
        )
        thinking_level = (
            default_thinking_level
            if default_thinking_level is not None and default_thinking_level != self.gemini_thinking_level
            else (
                op_setting.thinking_level
                if op_setting and op_setting.thinking_level
                else (default_thinking_level or self.gemini_thinking_level)
            )
        )
        minimum_output_tokens, connection_timeout_seconds, chunk_timeout_seconds, http_timeout_milliseconds = (
            self.resolve_model_limits(model)
        )
        return ResolvedGeminiOperation(
            model=model,
            thinking_level=thinking_level,
            minimum_output_tokens=minimum_output_tokens,
            connection_timeout_seconds=connection_timeout_seconds,
            chunk_timeout_seconds=chunk_timeout_seconds,
            http_timeout_milliseconds=http_timeout_milliseconds,
        )

    @classmethod
    def load(cls, backend_root: Path) -> Settings:
        """Load required environment and YAML values without applying defaults.

        ``config.yaml`` lives under ``backend/``, while the project ``.env``
        lives at the repository root.  Relative local-runtime paths therefore
        resolve from the repository root as users naturally expect (for
        example ``./runtime/storage`` is ``<repo>/runtime/storage``), not from
        the backend package directory.
        """
        config_path = backend_root / "config.yaml"
        try:
            raw_config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise SettingsError(f"Unable to read required config file {config_path}") from exc
        except yaml.YAMLError as exc:
            raise SettingsError(f"Invalid YAML in {config_path}") from exc

        if not isinstance(raw_config, dict):
            raise SettingsError(f"Required config file {config_path} must contain a mapping")

        raw_db_path = _required_environment("SQLITE_DB_PATH")
        db_path = Path(raw_db_path)
        if not db_path.is_absolute():
            db_path = backend_root.parent / db_path

        raw_storage_path = (os.getenv("LOCAL_STORAGE_PATH") or "").strip() or "runtime/storage"
        storage_path = Path(raw_storage_path)
        if not storage_path.is_absolute():
            storage_path = backend_root.parent / storage_path

        gemini_api_key = _required_environment("GEMINI_API_KEY")
        gemini_section = _required_yaml_value(raw_config, "gemini")
        if not isinstance(gemini_section, dict):
            raise SettingsError("gemini must be a mapping")
        gemini_model = _required_non_empty_string(raw_config, "gemini", "model")
        gemini_tts_model = _required_non_empty_string(raw_config, "gemini", "tts_model")

        base_model_limits = {
            key: _parse_positive_int(gemini_section[key], f"gemini.{key}")
            for key in _OVERRIDE_LIMIT_KEYS
            if key in gemini_section and gemini_section[key] is not None
        }
        model_overrides = _parse_model_overrides(gemini_section)
        operation_settings = _parse_operation_settings(gemini_section)
        _validate_shared_limits(gemini_section)

        # モデル名に対応する上書きを解決し、以後は共通の設定検証を通す。
        raw_overrides = gemini_section["model_overrides"]
        selected_override = raw_overrides.get(gemini_model, {})
        gemini_section.update(selected_override)

        try:
            valence_vectorization = load_valence_vectorization_profile(
                _required_yaml_value(raw_config, "valence_vectorization")
            )
        except ValenceVectorizationError as exc:
            raise SettingsError(f"Invalid valence_vectorization: {exc}") from exc

        try:
            valence_patterns = load_valence_patterns(
                _required_yaml_value(raw_config, "valence_patterns"),
                value_min=valence_vectorization.value_min,
                value_max=valence_vectorization.value_max,
            )
        except ValencePatternConfigurationError as exc:
            raise SettingsError(f"Invalid valence_patterns: {exc}") from exc

        raw_threshold = _required_yaml_value(raw_config, "valence_search", "similarity_threshold")
        try:
            valence_similarity_threshold = float(raw_threshold)
        except (TypeError, ValueError) as exc:
            raise SettingsError("valence_search.similarity_threshold must be a numeric value") from exc
        if not 0.0 <= valence_similarity_threshold <= 1.0:
            raise SettingsError("valence_search.similarity_threshold must be between 0.0 and 1.0")

        log_level = _required_environment("LOG_LEVEL").upper()
        if log_level not in LOG_LEVEL_NAMES:
            raise SettingsError("LOG_LEVEL must be a standard Python log level")
        positive_gemini_integers = {
            key: _required_strict_positive_integer(raw_config, "gemini", *path)
            for key, path in _PROCESS_SETTING_PATHS.items()
        }
        for key in (
            "generation_max_attempts",
            "retry_backoff_seconds",
            "connection_timeout_seconds",
            "chunk_timeout_seconds",
            "processing_timeout_seconds",
            "http_timeout_milliseconds",
            "minimum_output_tokens",
            "max_output_tokens",
        ):
            positive_gemini_integers[key] = _parse_positive_int(
                _required_yaml_value(raw_config, "gemini", key), f"gemini.{key}"
            )
        playback_tts_max_attempts = cls._required_positive_integer(raw_config, "playback", "tts_max_attempts")
        playback_scene_pause_duration_ms = cls._required_nonnegative_integer(
            raw_config, "playback", "scene_pause_duration_ms"
        )
        playback_speaker_change_pause_duration_ms = cls._required_nonnegative_integer(
            raw_config, "playback", "speaker_change_pause_duration_ms"
        )
        playback_narrator_sentence_pause_duration_ms = cls._required_nonnegative_integer(
            raw_config, "playback", "narrator_sentence_pause_duration_ms"
        )
        try:
            emotion_arc_max_points = int(_required_yaml_value(raw_config, "emotion_arc", "max_points"))
        except (TypeError, ValueError) as exc:
            raise SettingsError("emotion_arc.max_points must be an integer") from exc
        if emotion_arc_max_points < 1:
            raise SettingsError("emotion_arc.max_points must be at least 1")
        if (
            positive_gemini_integers["text_reader_source_unit_overlap_characters"]
            >= positive_gemini_integers["text_reader_source_unit_max_characters"]
        ):
            raise SettingsError(
                "gemini.operation_settings.read_text_window.overlap_characters must be less than window_max_characters"
            )
        if positive_gemini_integers["pdf_reader_page_overlap"] >= positive_gemini_integers["pdf_reader_page_window"]:
            raise SettingsError(
                "gemini.operation_settings.read_pdf_window.overlap_pages must be less than window_pages"
            )
        try:
            safety_threshold = validate_safety_threshold(_required_yaml_value(raw_config, "gemini", "safety_threshold"))
        except ValueError as exc:
            raise SettingsError(str(exc)) from exc
        raw_thinking = _required_yaml_value(raw_config, "gemini", "thinking_level")
        if not isinstance(raw_thinking, str):
            raise SettingsError("gemini.thinking_level must be LOW, MEDIUM, HIGH, or XHIGH")
        thinking_level = raw_thinking.strip().upper()
        if thinking_level not in ALLOWED_THINKING_LEVELS:
            raise SettingsError("gemini.thinking_level must be LOW, MEDIUM, HIGH, or XHIGH")

        return cls(
            log_level=log_level,
            sqlite_db_path=db_path,
            local_storage_path=storage_path,
            gemini_api_key=gemini_api_key,
            gemini_model=gemini_model,
            gemini_tts_model=gemini_tts_model,
            gemini_safety_threshold=safety_threshold,
            gemini_performance_review_max_attempts=positive_gemini_integers["performance_review_max_attempts"],
            gemini_performance_review_max_output_tokens=positive_gemini_integers[
                "performance_review_max_output_tokens"
            ],
            gemini_performance_context_window_max_characters=positive_gemini_integers[
                "performance_context_window_max_characters"
            ],
            gemini_source_voice_traits_max_attempts=positive_gemini_integers["source_voice_traits_max_attempts"],
            gemini_source_voice_traits_max_output_tokens=positive_gemini_integers[
                "source_voice_traits_max_output_tokens"
            ],
            gemini_analysis_max_attempts=positive_gemini_integers["analysis_max_attempts"],
            gemini_planning_max_attempts=positive_gemini_integers["planning_max_attempts"],
            gemini_generation_max_attempts=positive_gemini_integers["generation_max_attempts"],
            gemini_voice_design_max_attempts=positive_gemini_integers["voice_design_max_attempts"],
            gemini_retry_backoff_seconds=positive_gemini_integers["retry_backoff_seconds"],
            gemini_connection_timeout_seconds=positive_gemini_integers["connection_timeout_seconds"],
            gemini_chunk_timeout_seconds=positive_gemini_integers["chunk_timeout_seconds"],
            gemini_processing_timeout_seconds=positive_gemini_integers["processing_timeout_seconds"],
            gemini_http_timeout_milliseconds=positive_gemini_integers["http_timeout_milliseconds"],
            gemini_minimum_output_tokens=positive_gemini_integers["minimum_output_tokens"],
            gemini_max_output_tokens=positive_gemini_integers["max_output_tokens"],
            gemini_max_main_characters=positive_gemini_integers["max_main_characters"],
            gemini_thinking_level=thinking_level,
            gemini_import_continuation_max_attempts=positive_gemini_integers["import_continuation_max_attempts"],
            gemini_import_max_fountain_characters=positive_gemini_integers["import_max_fountain_characters"],
            gemini_text_reader_source_unit_max_characters=positive_gemini_integers[
                "text_reader_source_unit_max_characters"
            ],
            gemini_text_reader_source_unit_overlap_characters=positive_gemini_integers[
                "text_reader_source_unit_overlap_characters"
            ],
            gemini_pdf_classifier_page_window=positive_gemini_integers["pdf_classifier_page_window"],
            gemini_pdf_reader_page_window=positive_gemini_integers["pdf_reader_page_window"],
            gemini_pdf_reader_page_overlap=positive_gemini_integers["pdf_reader_page_overlap"],
            gemini_reader_refinement_max_attempts=positive_gemini_integers["reader_refinement_max_attempts"],
            gemini_scene_regeneration_max_attempts=positive_gemini_integers["scene_regeneration_max_attempts"],
            gemini_classification_max_output_tokens=positive_gemini_integers["classification_max_output_tokens"],
            gemini_reader_max_output_tokens=positive_gemini_integers["reader_max_output_tokens"],
            gemini_planning_max_output_tokens=positive_gemini_integers["planning_max_output_tokens"],
            gemini_scene_writing_max_output_tokens=positive_gemini_integers["scene_writing_max_output_tokens"],
            gemini_verification_max_output_tokens=positive_gemini_integers["verification_max_output_tokens"],
            gemini_verification_max_attempts=positive_gemini_integers["verification_max_attempts"],
            playback_tts_max_attempts=playback_tts_max_attempts,
            playback_scene_pause_duration_ms=playback_scene_pause_duration_ms,
            playback_speaker_change_pause_duration_ms=playback_speaker_change_pause_duration_ms,
            playback_narrator_sentence_pause_duration_ms=playback_narrator_sentence_pause_duration_ms,
            emotion_arc_max_points=emotion_arc_max_points,
            sse_heartbeat_interval_seconds=int(_required_yaml_value(raw_config, "sse", "heartbeat_interval_seconds")),
            sse_poll_interval_milliseconds=int(_required_yaml_value(raw_config, "sse", "poll_interval_milliseconds")),
            file_import_default_max_duration_minutes=_required_strict_positive_integer(
                raw_config, "file_import", "default_max_duration_minutes", maximum=MAX_DURATION_MINUTES
            ),
            file_import_shortening_max_source_characters=_required_strict_positive_integer(
                raw_config, "file_import", "shortening_max_source_characters"
            ),
            file_import_max_size_mb=int(_required_yaml_value(raw_config, "file_import", "max_size_mb")),
            file_import_pdf_max_pages=int(_required_yaml_value(raw_config, "file_import", "pdf_max_pages")),
            file_import_fdx_max_depth=int(_required_yaml_value(raw_config, "file_import", "fdx_max_depth")),
            file_import_txt_minimum_confidence=float(
                _required_yaml_value(raw_config, "file_import", "txt_minimum_confidence")
            ),
            file_import_draft_ttl_seconds=int(_required_yaml_value(raw_config, "file_import", "draft_ttl_seconds")),
            valence_vectorization=valence_vectorization,
            valence_patterns=valence_patterns,
            valence_similarity_threshold=valence_similarity_threshold,
            gemini_model_overrides=model_overrides,
            gemini_operation_settings=operation_settings,
            gemini_base_minimum_output_tokens=base_model_limits.get(
                "minimum_output_tokens", positive_gemini_integers["minimum_output_tokens"]
            ),
            gemini_base_connection_timeout_seconds=base_model_limits.get(
                "connection_timeout_seconds", positive_gemini_integers["connection_timeout_seconds"]
            ),
            gemini_base_chunk_timeout_seconds=base_model_limits.get(
                "chunk_timeout_seconds", positive_gemini_integers["chunk_timeout_seconds"]
            ),
            gemini_base_http_timeout_milliseconds=base_model_limits.get(
                "http_timeout_milliseconds", positive_gemini_integers["http_timeout_milliseconds"]
            ),
        )

    @staticmethod
    def _required_positive_integer(data: dict[str, Any], *path: str) -> int:
        try:
            value = int(_required_yaml_value(data, *path))
        except (TypeError, ValueError) as exc:
            raise SettingsError(f"{'.'.join(path)} must be an integer") from exc
        if value < 1:
            raise SettingsError(f"{'.'.join(path)} must be at least 1")
        return value

    @staticmethod
    def _required_nonnegative_integer(data: dict[str, Any], *path: str) -> int:
        try:
            value = int(_required_yaml_value(data, *path))
        except (TypeError, ValueError) as exc:
            raise SettingsError(f"{'.'.join(path)} must be an integer") from exc
        if value < 0:
            raise SettingsError(f"{'.'.join(path)} must be at least 0")
        return value
