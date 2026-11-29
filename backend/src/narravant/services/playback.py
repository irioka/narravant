"""Playback planning service for audiobook speech synthesis and playback."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any

from narravant.core.content_language import infer_source_language
from narravant.core.fountain import (
    NARRATOR_SPEAKERS,
    FountainParser,
    ParsedScript,
    UtteranceItem,
    normalize_speaker_name,
)
from narravant.core.speech_notation import SpeechNotation, parse_speech_notation
from narravant.domain.pronunciation import ReadingDiagnostic, ReadingHint, read_pronunciation_dictionary
from narravant.services.pronunciation import (
    prepare_pronunciation_segment,
    reading_language,
    resolve_readings,
)
from narravant.services.speech_segments import SegmentVoice, build_speech_segments
from narravant.services.voice_prompt_guidance import compose_delivery, split_voice_traits


class PlaybackPlanError(Exception):
    """Exception raised when a playback plan cannot be constructed."""

    def __init__(
        self,
        code: str,
        message: str,
        speaker: str | None = None,
        scene_number: int | None = None,
        utterance_index: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.speaker = speaker
        self.scene_number = scene_number
        self.utterance_index = utterance_index


@dataclass(frozen=True)
class PlannedUtterance:
    """A single utterance ready for TTS synthesis and playback."""

    scene_number: int
    utterance_index: int
    speaker: str
    target_type: str  # "narrator" or "character"
    text: str
    voice_id: str
    performance_direction: str = ""  # Fountain parenthetical, sent to TTS as guidance
    notation: SpeechNotation | None = None
    listener_voice: SegmentVoice | None = None
    is_scene_heading: bool = False  # 再生内部専用。保存・公開イベントには含めない。
    language_code: str | None = None  # 原稿全体からの推定。短い台詞にも引き継ぐ。
    reading_hints: tuple[ReadingHint, ...] = ()
    reading_diagnostics: tuple[ReadingDiagnostic, ...] = ()


@dataclass(frozen=True)
class PlaybackPlan:
    """An ordered plan of utterances for real-time playback."""

    document_id: str
    version_id: int
    utterances: list[PlannedUtterance]
    total_utterances: int


def build_playback_plan(
    document_data: dict[str, Any],
    start_scene: int = 1,
    start_utterance_index: int = 0,
    *,
    narrator_style: str | None = None,
    start_source_offset: int | None = None,
) -> PlaybackPlan:
    """Build a validated playback plan from document structured data.

    Validates:
    - Screenplay has at least one utterance (R2.6 / SC-2).
    - Every utterance has an identified speaker (R4.5).
    - Every speaker has an assigned, valid voice_id (R4.5, R4.6).

    Filters utterances to begin from (start_scene, start_utterance_index)
    to support resume / retry from point of failure (R6.1, R7.1).
    """
    if narrator_style is not None:
        if not isinstance(narrator_style, str) or len(narrator_style) > 500:
            raise ValueError("invalid_narrator_style")
        narrator_style = narrator_style.strip() or None
    document_id = document_data.get("document_id", "")
    version_id = document_data.get("version_id", 1)
    source_fountain = document_data.get("source_fountain", "")

    source_language = infer_source_language(source_fountain)
    language_code = {"en": "en-US", "ja": "ja-JP"}.get(source_language)
    parsed = FountainParser.parse(source_fountain)
    from narravant.core.pronunciation_notation import visible_source

    visible = visible_source(source_fountain, parsed)
    if visible != source_fountain:
        source_language = infer_source_language(visible)
        language_code = {"en": "en-US", "ja": "ja-JP"}.get(source_language)
    dictionary = read_pronunciation_dictionary(document_data.get("pronunciation_dictionary", {}))
    dictionary_language = reading_language(parsed)
    text_items = playback_text_items(parsed)
    spoken_heading_scenes = {item.utterance.scene_number for item in text_items if item.is_scene_heading}
    if not text_items:
        raise PlaybackPlanError(
            code="NO_UTTERANCES",
            message="No utterances found in screenplay source",
        )

    # Build speaker -> voice_id lookup map from voice_assignments.
    # Keep an exact-name map plus a normalized fallback so a voice assigned to a
    # shortened display name (e.g. "奥の声") still resolves an utterance whose
    # cue carries the full alias (e.g. "奥の声（山猫たち）"), and vice versa. The
    # fountain parser only strips ASCII parentheses from cues, so analysis and
    # playback can otherwise disagree on full-width aliased names.
    raw_assignments = document_data.get("voice_assignments") or []
    voice_map: dict[str, str] = {}
    normalized_voice_map: dict[str, str] = {}
    delivery_map: dict[str, str] = {}
    normalized_delivery_map: dict[str, str] = {}
    for item in raw_assignments:
        speaker = item.get("speaker")
        voice_id = item.get("voice_id")
        if speaker and voice_id:
            voice_map[speaker] = voice_id
            delivery = split_voice_traits(item.get("voice_traits") or "")[1]
            delivery_map[speaker] = delivery
            normalized_key = normalize_speaker_name(speaker)
            if normalized_key:
                normalized_voice_map.setdefault(normalized_key, voice_id)
                normalized_delivery_map.setdefault(normalized_key, delivery)

    if start_source_offset is not None:
        if type(start_source_offset) is not int or not 0 <= start_source_offset < len(source_fountain):
            raise PlaybackPlanError("INVALID_PLAYBACK_REQUEST", "invalid source offset")
        target = next(
            (
                item.utterance
                for item in text_items
                if (item.utterance.scene_number, item.utterance.utterance_index) == (start_scene, start_utterance_index)
            ),
            None,
        )
        if (
            target is None
            or not target.source_spans
            or not target.source_spans[0].source_start <= start_source_offset < target.source_spans[-1].source_end
        ):
            raise PlaybackPlanError("INVALID_PLAYBACK_REQUEST", "offset outside selected utterance")

    # Validate all utterances and resolve voices
    all_planned: list[PlannedUtterance] = []
    for item in text_items:
        u = item.utterance
        speaker = (u.speaker or "").strip()
        if not speaker:
            raise PlaybackPlanError(
                code="MISSING_SPEAKER",
                message=f"Missing speaker for utterance in scene {u.scene_number}",
                scene_number=u.scene_number,
                utterance_index=u.utterance_index,
            )

        voice_id = voice_map.get(speaker) or normalized_voice_map.get(normalize_speaker_name(speaker))
        default_delivery = delivery_map.get(speaker, normalized_delivery_map.get(normalize_speaker_name(speaker), ""))
        if not voice_id and u.target_type == "narrator":
            # 旧版の日本語キーと英語 cue は、同じナレーター役の声として照合する。
            assigned_narrator = next((name for name in NARRATOR_SPEAKERS if name in voice_map), None)
            voice_id = voice_map.get(assigned_narrator)
            default_delivery = delivery_map.get(assigned_narrator, "")
        if not voice_id:
            raise PlaybackPlanError(
                code="UNASSIGNED_VOICE",
                message=f"Speaker '{speaker}' is not assigned a voice in scene {u.scene_number}",
                speaker=speaker,
                scene_number=u.scene_number,
                utterance_index=u.utterance_index,
            )

        if u.target_type == "narrator" and narrator_style:
            default_delivery = narrator_style
        notation = u.speech_notation or parse_speech_notation(u.text, u.listener)
        listener_voice = None
        if notation.listener and any(token.kind == "reaction" for token in notation.tokens):
            listener_speaker = notation.listener
            listener_voice_id = voice_map.get(listener_speaker) or normalized_voice_map.get(
                normalize_speaker_name(listener_speaker)
            )
            if not listener_voice_id:
                raise PlaybackPlanError(
                    code="UNASSIGNED_VOICE",
                    message=(f"Listener '{listener_speaker}' is not assigned a voice in scene {u.scene_number}"),
                    speaker=listener_speaker,
                    scene_number=u.scene_number,
                    utterance_index=u.utterance_index,
                )
            listener_voice = SegmentVoice(listener_speaker, listener_voice_id)

        original = replace(u, utterance_index=u.utterance_index - (1 if u.scene_number in spoken_heading_scenes else 0))
        try:
            resolution = resolve_readings(original, dictionary, language_code=dictionary_language)
        except ValueError as exc:
            raise PlaybackPlanError(
                "pronunciation_preflight_failed",
                "resolution_limit",
                scene_number=u.scene_number,
                utterance_index=u.utterance_index,
            ) from exc
        if start_source_offset is not None and (u.scene_number, u.utterance_index) == (
            start_scene,
            start_utterance_index,
        ):
            span = next(s for s in u.source_spans if s.source_end > start_source_offset)
            cut = span.text_start + max(0, start_source_offset - span.source_start)
            from narravant.services.pronunciation import ordinary_ranges

            inline = next((t for t in notation.tokens if t.kind == "pronunciation" and t.start <= cut < t.end), None)
            if inline is not None:
                cut = inline.start
            if inline is None and not any(a <= cut < b for a, b in ordinary_ranges(u)):
                raise PlaybackPlanError("INVALID_PLAYBACK_REQUEST", "offset is not ordinary text")
            u = replace(u, text=u.text[cut:], speech_notation=parse_speech_notation(u.text[cut:], u.listener))
            notation = u.speech_notation
            resolution = replace(
                resolution,
                hints=tuple(
                    replace(h, start=h.start - cut, end=h.end - cut) for h in resolution.hints if h.start >= cut
                ),
            )
        if any(d.reason == "overlap" for d in resolution.diagnostics):
            raise PlaybackPlanError(
                "pronunciation_preflight_failed",
                "overlap",
                scene_number=u.scene_number,
                utterance_index=u.utterance_index,
            )
        all_planned.append(
            PlannedUtterance(
                scene_number=u.scene_number,
                utterance_index=u.utterance_index,
                speaker=speaker,
                target_type=u.target_type,
                text=u.text,
                voice_id=voice_id,
                performance_direction=compose_delivery(default_delivery, getattr(u, "performance_direction", "") or ""),
                language_code=language_code,
                notation=notation,
                reading_hints=resolution.hints,
                reading_diagnostics=resolution.diagnostics,
                listener_voice=listener_voice,
                is_scene_heading=item.is_scene_heading,
            )
        )

    # Filter starting position
    filtered = [
        item
        for item in all_planned
        if (item.scene_number > start_scene)
        or (item.scene_number == start_scene and item.utterance_index >= start_utterance_index)
    ]

    for item in filtered:
        if item.reading_hints:
            for segment in build_speech_segments(item):
                try:
                    prepare_pronunciation_segment(segment, item.reading_hints)
                except ValueError as exc:
                    raise PlaybackPlanError(
                        "pronunciation_preflight_failed",
                        "replacement_budget"
                        if str(exc) == "pronunciation_preflight_failed:replacement_budget"
                        else "style_budget",
                        scene_number=item.scene_number,
                        utterance_index=item.utterance_index,
                    ) from exc
    return PlaybackPlan(
        document_id=document_id,
        version_id=version_id,
        utterances=filtered,
        total_utterances=len(all_planned),
    )


@dataclass(frozen=True)
class PlaybackTextItem:
    utterance: UtteranceItem
    is_scene_heading: bool


def playback_text_items(parsed: ParsedScript) -> tuple[PlaybackTextItem, ...]:
    """Add speakable scene-heading content to the playback-only utterance list."""
    existing_utterances = parsed.all_utterances()
    narrator_speaker = next(
        (item.speaker for item in existing_utterances if item.target_type == "narrator"),
        None,
    )
    if narrator_speaker is None:
        has_japanese = any(
            "\u3040" <= character <= "\u30ff" or "\u3400" <= character <= "\u9fff"
            for character in parsed.source_fountain
        )
        narrator_speaker = "ナレーター" if has_japanese else "Narrator"

    result: list[PlaybackTextItem] = []
    for scene in parsed.scenes:
        spoken_heading = FountainParser.spoken_scene_heading(scene.heading)
        heading_offset = 0
        if spoken_heading:
            result.append(
                PlaybackTextItem(
                    UtteranceItem(
                        scene_number=scene.scene_number,
                        utterance_index=0,
                        speaker=narrator_speaker,
                        target_type="narrator",
                        text=spoken_heading,
                    ),
                    is_scene_heading=True,
                )
            )
            heading_offset = 1
        result.extend(
            PlaybackTextItem(
                replace(item, utterance_index=item.utterance_index + heading_offset), is_scene_heading=False
            )
            for item in scene.utterances
        )
    return tuple(result)
