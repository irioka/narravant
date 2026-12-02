"""Voice-independent playback estimates and per-scene generation ceilings."""

from __future__ import annotations

import re
import string
import unicodedata
from collections.abc import Sequence
from fractions import Fraction
from math import ceil
from typing import TYPE_CHECKING

from narravant.core.content_language import SourceLanguage
from narravant.core.fountain import FountainParser
from narravant.core.playback_timing import PlaybackTimingCursor
from narravant.core.pronunciation_notation import PronunciationNotationError, parse_pronunciation_at
from narravant.core.speech_notation import SpeechNotationError, parse_speech_notation
from narravant.domain.import_duration import (
    MAX_DURATION_MINUTES,
    MIN_DURATION_MINUTES,
    DurationEstimate,
    DurationLimit,
    DurationProfile,
    GenerationDefaults,
    SceneBudgetInput,
    SceneDurationBudget,
    SceneSourceSize,
    SceneTimeAllocation,
)
from narravant.services.playback import playback_text_items
from narravant.services.speech_segments import SpeechSegmentError, ends_with_sentence_ending, split_speech_text

if TYPE_CHECKING:
    from narravant.core.settings import Settings
    from narravant.services.narrative_adaptation import PlannedScene

_MINUTE_MS = 60_000
_HALF_WIDTH_KANA = re.compile(r"[\uff66-\uff9f]+")
_FULL_WIDTH_ALPHANUMERIC = str.maketrans(
    {chr(code + 0xFEE0): chr(code) for code in map(ord, string.digits + string.ascii_letters)}
)
_WORD_CONNECTORS = frozenset("'\u2019‐‑-")
_JAPANESE_MARKS = frozenset("々〆〻〇ー〡〢〣〤〥〦〧〨〩")


def parse_duration_minutes(raw: str) -> int:
    if not isinstance(raw, str) or re.fullmatch(r"[1-9][0-9]{0,3}", raw) is None:
        raise ValueError("invalid_duration_minutes")
    minutes = int(raw)
    if not MIN_DURATION_MINUTES <= minutes <= MAX_DURATION_MINUTES:
        raise ValueError("invalid_duration_minutes")
    return minutes


def make_duration_profile(
    *, scene_pause_ms: int, speaker_change_pause_ms: int, narrator_sentence_pause_ms: int
) -> DurationProfile:
    return DurationProfile(
        "reading-v1", 350, 160, scene_pause_ms, speaker_change_pause_ms, narrator_sentence_pause_ms, 300, 1000
    )


def make_generation_defaults(settings: Settings) -> GenerationDefaults:
    return GenerationDefaults(
        settings.file_import_default_max_duration_minutes,
        make_duration_profile(
            scene_pause_ms=settings.playback_scene_pause_duration_ms,
            speaker_change_pause_ms=settings.playback_speaker_change_pause_duration_ms,
            narrator_sentence_pause_ms=settings.playback_narrator_sentence_pause_duration_ms,
        ),
    )


def make_duration_limit(minutes: int, profile: DurationProfile) -> DurationLimit:
    if type(minutes) is not int or not MIN_DURATION_MINUTES <= minutes <= MAX_DURATION_MINUTES:
        raise ValueError("invalid_duration_minutes")
    return DurationLimit(minutes * 60, profile)


def _unit_kind(character: str) -> str:
    category = unicodedata.category(character)
    name = unicodedata.name(character, "")
    if (
        character in _JAPANESE_MARKS
        or name.startswith(("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-"))
        or (category.startswith("L") and name.startswith(("HIRAGANA", "KATAKANA")))
    ):
        return "ja"
    if character in "0123456789" or (category.startswith("L") and name.startswith("LATIN ")):
        return "word"
    if category in {"Nl", "No"}:
        return "number"
    if category.startswith("M"):
        return "mark"
    if character in _WORD_CONNECTORS:
        return "connector"
    if character.isspace() or category[0] in "PSZ":
        return "separator"
    return "unsupported"


def count_source_units(text: str) -> tuple[int, int] | None:
    normalized = unicodedata.normalize(
        "NFC",
        _HALF_WIDTH_KANA.sub(lambda match: unicodedata.normalize("NFKC", match[0]), text),
    ).translate(_FULL_WIDTH_ALPHANUMERIC)
    ja_characters = en_words = 0
    in_word = False
    for index, character in enumerate(normalized):
        kind = _unit_kind(character)
        if kind == "unsupported":
            return None
        if kind == "mark":
            continue
        if kind == "connector" and in_word and index + 1 < len(normalized):
            if _unit_kind(normalized[index + 1]) == "word":
                continue
        ja_characters += kind == "ja"
        en_words += kind == "number" or (kind == "word" and not in_word)
        in_word = kind == "word"
    return ja_characters, en_words


def _unavailable(reason: str) -> DurationEstimate:
    return DurationEstimate(None, (), 0, 0, 0, 0, reason)


def estimate_duration(fountain: str, profile: DurationProfile) -> DurationEstimate:
    timing = PlaybackTimingCursor(
        profile.scene_pause_ms, profile.speaker_change_pause_ms, profile.narrator_sentence_pause_ms
    )
    scene_ms: dict[int, Fraction] = {}
    ja_characters = en_words = fixed_pause_ms = inline_pause_ms = 0
    pauses = {"short pause": profile.short_pause_ms, "long pause": profile.long_pause_ms}
    try:
        for item in playback_text_items(FountainParser.parse(fountain)):
            utterance = item.utterance
            number = utterance.scene_number
            is_narrator = utterance.target_type == "narrator"
            notation = utterance.speech_notation or parse_speech_notation(utterance.text, utterance.listener)
            slices = split_speech_text(
                utterance.text, notation=notation, scene_number=number, utterance_index=utterance.utterance_index
            )
            if any(speech.has_reaction for speech in slices):
                return _unavailable("overlapping_reaction")

            fixed = timing.start_utterance(number) or 0
            for speech in slices:
                fixed += timing.before_segment(utterance.speaker, is_narrator, item.is_scene_heading) or 0
                timing.end_segment(utterance.speaker, is_narrator, ends_with_sentence_ending(speech.text))
            fixed += timing.end_utterance(number, item.is_scene_heading) or 0

            spoken_parts = []
            inline = 0
            for token in notation.tokens:
                if token.kind == "text":
                    spoken_parts.append(token.value)
                elif token.kind == "pronunciation":
                    reading = parse_pronunciation_at(utterance.text, token.start)
                    spoken_parts.append(reading.reading or reading.surface)
                elif token.kind == "pause":
                    inline += pauses[token.value]
                    spoken_parts.append(" ")
            counts = count_source_units("".join(spoken_parts))
            if counts is None:
                return _unavailable("unsupported_spoken_units")
            ja, en = counts
            ja_characters += ja
            en_words += en
            fixed_pause_ms += fixed
            inline_pause_ms += inline
            scene_ms[number] = (
                scene_ms.get(number, Fraction(0))
                + Fraction(ja * _MINUTE_MS, profile.ja_characters_per_minute)
                + Fraction(en * _MINUTE_MS, profile.en_words_per_minute)
                + fixed
                + inline
            )
    except (SpeechNotationError, SpeechSegmentError, PronunciationNotationError):
        return _unavailable("invalid_speech_notation")
    if not (ja_characters or en_words):
        return _unavailable("no_spoken_units")
    rounded = tuple((number, ceil(milliseconds)) for number, milliseconds in scene_ms.items())
    return DurationEstimate(
        sum(milliseconds for _, milliseconds in rounded),
        rounded,
        ja_characters,
        en_words,
        fixed_pause_ms,
        inline_pause_ms,
        None,
    )


def allocate_scene_budgets(inputs: Sequence[SceneBudgetInput], max_seconds: int) -> tuple[SceneTimeAllocation, ...]:
    if type(max_seconds) is not int or max_seconds < 1 or not inputs:
        raise ValueError("invalid_scene_budget")
    weights: dict[int, int] = {}
    for item in inputs:
        if (
            type(item.scene_number) is not int
            or item.scene_number < 1
            or item.scene_number in weights
            or type(item.retained_event_count) is not int
            or item.retained_event_count < 0
        ):
            raise ValueError("invalid_scene_budget")
        weights[item.scene_number] = max(1, item.retained_event_count)
    total_weight = sum(weights.values())
    shares = {number: divmod(max_seconds * weight, total_weight) for number, weight in weights.items()}
    remaining = max_seconds - sum(whole for whole, _ in shares.values())
    remainder_order = sorted(shares, key=lambda number: (-shares[number][1], number))
    bonuses = set(remainder_order[:remaining])
    return tuple(SceneTimeAllocation(number, shares[number][0] + (number in bonuses)) for number in sorted(shares))


def _ceiling_hint(capacity: int, source_count: int | None) -> int | None:
    return capacity if source_count is not None and capacity < source_count else None


def build_scene_duration_budgets(
    plans: Sequence[PlannedScene],
    limit: DurationLimit,
    source_language: SourceLanguage,
    *,
    source_sizes: Sequence[SceneSourceSize],
) -> tuple[SceneDurationBudget, ...]:
    plans_by_number = {plan.scene_number: plan for plan in plans}
    allocations = allocate_scene_budgets(
        [SceneBudgetInput(plan.scene_number, len(set(plan.retained_event_ids))) for plan in plans], limit.max_seconds
    )
    sizes: dict[int, SceneSourceSize] = {}
    for size in source_sizes:
        if size.scene_number not in plans_by_number or size.scene_number in sizes:
            raise ValueError("invalid_scene_source_size")
        if any(
            count is not None and (type(count) is not int or count < 0) for count in (size.ja_characters, size.en_words)
        ):
            raise ValueError("invalid_scene_source_size")
        sizes[size.scene_number] = size

    profile = limit.profile
    result = []
    for index, allocation in enumerate(allocations):
        number = allocation.scene_number
        heading = FountainParser.spoken_scene_heading(plans_by_number[number].heading)
        known_pause = profile.scene_pause_ms * (int(index > 0) + int(bool(heading)))
        speech_budget = max(0, allocation.max_seconds * 1000 - known_pause)
        size = sizes.get(number)
        ja_hint = en_hint = None
        if size is not None:
            if source_language == "ja":
                ja_hint = _ceiling_hint(
                    speech_budget * profile.ja_characters_per_minute // _MINUTE_MS, size.ja_characters
                )
            elif source_language == "en":
                en_hint = _ceiling_hint(speech_budget * profile.en_words_per_minute // _MINUTE_MS, size.en_words)
        result.append(SceneDurationBudget(number, allocation.max_seconds, known_pause, speech_budget, ja_hint, en_hint))
    return tuple(result)
