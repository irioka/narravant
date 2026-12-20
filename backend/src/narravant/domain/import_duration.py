"""Values for generation ceilings and voice-independent duration estimates."""

from dataclasses import dataclass, field
from typing import Literal

from narravant.core.content_language import SourceLanguage

MIN_DURATION_MINUTES = 1
MAX_DURATION_MINUTES = 1440
MAX_GENERATION_INSTRUCTIONS_CHARACTERS = 4000
MAX_SHORTENING_TITLE_CHARACTERS = 200
SHORTENING_FILENAME = "shortened.fountain"

GenerationOperation = Literal["import", "shorten"]
GenerationReason = Literal[
    "time_limit_not_met",
    "revision_budget_unavailable",
    "no_safe_improvement",
    "known_pause_floor",
    "estimate_unavailable",
    "already_within_limit",
]


@dataclass(frozen=True)
class DurationProfile:
    profile_id: str
    ja_characters_per_minute: int
    en_words_per_minute: int
    scene_pause_ms: int
    speaker_change_pause_ms: int
    narrator_sentence_pause_ms: int
    short_pause_ms: int
    long_pause_ms: int


@dataclass(frozen=True)
class DurationLimit:
    max_seconds: int
    profile: DurationProfile


@dataclass(frozen=True)
class GenerationDefaults:
    default_max_duration_minutes: int
    profile: DurationProfile


@dataclass(frozen=True)
class GenerationPolicy:
    operation: GenerationOperation
    limit: DurationLimit
    instructions: str = field(repr=False)
    allow_omission: bool = True


@dataclass(frozen=True)
class GenerationOptions:
    policy: GenerationPolicy
    source_title: str | None = field(default=None, repr=False)
    source_language: SourceLanguage | None = None


@dataclass(frozen=True)
class SceneBudgetInput:
    scene_number: int
    retained_event_count: int


@dataclass(frozen=True)
class SceneTimeAllocation:
    scene_number: int
    max_seconds: int


@dataclass(frozen=True)
class SceneSourceSize:
    scene_number: int
    ja_characters: int | None
    en_words: int | None


@dataclass(frozen=True)
class SceneDurationBudget:
    scene_number: int
    max_seconds: int
    known_pause_ms: int
    speech_budget_ms: int
    ja_characters_hint: int | None
    en_words_hint: int | None


@dataclass(frozen=True)
class DurationEstimate:
    total_ms: int | None
    scene_ms: tuple[tuple[int, int], ...]
    ja_characters: int
    en_words: int
    fixed_pause_ms: int
    inline_pause_ms: int
    unavailable_reason: str | None


@dataclass(frozen=True)
class SceneDurationFeedback:
    scene_number: int
    scene_limit_seconds: int
    scene_estimated_seconds: int
    global_limit_seconds: int
    global_estimated_seconds: int
    direction: Literal["shorten"]
