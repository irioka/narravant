"""完成稿の本文を固定した演技レビュー。中間資料はメモリ内だけで扱う。"""

from __future__ import annotations

import json
import logging
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from dataclasses import dataclass, field, replace
from itertools import batched
from threading import Event, Lock
from time import monotonic
from typing import TYPE_CHECKING, Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from narravant.core.content_language import SourceLanguage, direction_language_conflicts
from narravant.core.fountain import FountainParser, is_parenthetical_line
from narravant.core.speech_notation import AllowedPerformanceTag, SpeechNotationError, parse_speech_notation
from narravant.services.narrative_adaptation import NarrativeAdaptationError

if TYPE_CHECKING:
    from narravant.core.fountain import ParsedScene, ParsedScript, UtteranceItem
    from narravant.services.narrative_adaptation import AdaptationResult
    from narravant.services.vertex_analysis import CanonicalAnalysis

logger = logging.getLogger(__name__)

_PERFORMANCE_VALIDATION_REASONS = frozenset({
    "performance_invalid_target", "performance_listener_edit", "performance_invalid_offset",
    "performance_style_language", "performance_invalid_style", "performance_existing_direction",
    "performance_invalid_insertion",
    "performance_source_range", "performance_empty_fragment", "performance_adjacent_pause",
    "performance_note_boundary", "performance_scene_changed", "performance_text_changed",
    "performance_wrong_scene", "performance_context_coverage", "performance_duplicate_scene",
})


class _PerformanceResponseExhausted(NarrativeAdaptationError):
    """Raised only when the bounded response-validation attempts are exhausted."""


class InlineCue(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    offset: int = Field(ge=0)
    tag: AllowedPerformanceTag


class TurnPerformance(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    scene_number: int = Field(ge=1)
    utterance_index: int = Field(ge=0)
    split_offsets: list[int]
    styles: list[str]
    insertions: list[InlineCue]


class PerformanceReviewResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    edits: list[TurnPerformance]


def candidate_offsets(text: str) -> list[int]:
    """提示した句読点・語境界のみを編集に使う。タグ内部を除く。"""
    tokens = parse_speech_notation(text).tokens
    forbidden = {i for t in tokens if t.kind != "text" for i in range(t.start + 1, t.end)}
    return [
        i
        for i in range(1, len(text))
        if i not in forbidden
        and (text[i - 1].isspace() or text[i].isspace() or text[i - 1] in "。！？.!?、,;；:：…」』）)")
        and not (text[i - 1].isascii() and text[i].isascii() and text[i - 1].isalnum() and text[i].isalnum())
    ]


def _spoken(text: str) -> str:
    return "".join(t.value for t in parse_speech_notation(text).tokens if t.kind == "text")


def remove_mismatched_generated_directions(
    fountain: str, original: str | None, language: SourceLanguage,
) -> str:
    """Discard wrong-language additions before freezing the script for performance review."""
    if original is None or language == "und" or not any(is_parenthetical_line(line) for line in fountain.splitlines()):
        return fountain
    supplied = {
        line.strip()[1:-1].strip() for line in original.splitlines() if is_parenthetical_line(line)
    }
    edits = []
    for turn in FountainParser.parse(fountain).all_utterances():
        style = turn.performance_direction
        if not style or not direction_language_conflicts(style, language):
            continue
        if style in supplied or turn.listener or "|" in turn.text:
            continue
        edits.append(TurnPerformance(
            scene_number=turn.scene_number, utterance_index=turn.utterance_index,
            split_offsets=[], styles=[""], insertions=[],
        ))
    try:
        return apply_performance_review(fountain, edits)
    except ValueError:
        # Leave the draft intact if re-rendering would change a speech or note boundary.
        logger.warning("performance_review reason=direction_cleanup_skipped")
        return fountain


def apply_performance_review(
    source_fountain: str,
    edits: Sequence[TurnPerformance],
    *,
    preserve_existing_directions: bool = False,
    source_language: SourceLanguage = "und",
) -> str:
    """元のsliceと許可した制御行だけを描画し、再parseで固定発話を照合する。"""
    if not edits:
        return source_fountain
    parsed = FountainParser.parse(source_fountain)
    turns = {(u.scene_number, u.utterance_index): u for u in parsed.all_utterances()}
    # source_lineはsanitize後の1始まり。先頭空白行の分だけ元稿へ戻す。
    leading = len(source_fountain) - len(source_fountain.lstrip())
    line_shift = source_fountain[:leading].count("\n")
    lines = source_fountain.splitlines(keepends=True)
    replacements: list[tuple[int, int, str]] = []
    expected: dict[tuple[int, int], list[tuple[str, str]]] = {}
    seen = set()
    for edit in edits:
        key = (edit.scene_number, edit.utterance_index)
        if key in seen or key not in turns:
            raise ValueError("performance_invalid_target")
        seen.add(key)
        u = turns[key]
        if u.listener or "|" in u.text:
            raise ValueError("performance_listener_edit")
        offsets = edit.split_offsets
        allowed = candidate_offsets(u.text)
        if offsets != sorted(set(offsets)) or any(i not in allowed for i in offsets):
            raise ValueError("performance_invalid_offset")
        if len(edit.styles) != len(offsets) + 1 or any(
            len(s) > 120 or any(c in s for c in "\r\n()（）[]<>@") for s in edit.styles
        ):
            raise ValueError("performance_invalid_style")
        if (
            preserve_existing_directions
            and u.performance_direction
            and any(s != u.performance_direction for s in edit.styles)
        ):
            raise ValueError("performance_existing_direction")
        if any(s != u.performance_direction and direction_language_conflicts(s, source_language) for s in edit.styles):
            raise ValueError("performance_style_language")
        insertions = edit.insertions
        if len({c.offset for c in insertions}) != len(insertions) or any(
            c.offset not in [0, *allowed, len(u.text)] for c in insertions
        ):
            raise ValueError("performance_invalid_insertion")
        start = (u.source_line or 1) - 1 + line_shift
        end = start
        collected: list[str] = []
        notes: list[tuple[int, str]] = []
        while end < len(lines):
            value = lines[end].strip()
            if value.startswith("[[") and not value.lower().startswith("[[listener:"):
                note_lines = [lines[end]]
                end += 1
                while "]]" not in note_lines[-1] and end < len(lines):
                    note_lines.append(lines[end])
                    end += 1
                if "]]" not in note_lines[-1]:
                    raise ValueError("performance_source_range")
                position = len(" ".join(collected))
                if notes and notes[-1][0] == position:
                    notes[-1] = (position, notes[-1][1] + "".join(note_lines))
                else:
                    notes.append((position, "".join(note_lines)))
                continue
            if not value or value.startswith("@") or is_parenthetical_line(value):
                break
            candidate = " ".join([*collected, value])
            if u.target_type == "narrator" and value.startswith("!") and not u.text.startswith(candidate):
                value = value[1:].strip()
            collected.append(value)
            end += 1
            if " ".join(collected) == u.text:
                break
        if " ".join(collected) != u.text:
            raise ValueError("performance_source_range")
        while start > 0 and is_parenthetical_line(lines[start - 1].strip()):
            start -= 1
        cuts = [0, *offsets, len(u.text)]
        rendered_texts = []
        blocks = []
        expected[key] = []
        for n, (a, b) in enumerate(zip(cuts, cuts[1:], strict=False)):
            fragment = u.text[a:b]
            if not _spoken(fragment).strip():
                raise ValueError("performance_empty_fragment")
            local_cues = [c for c in insertions if a <= c.offset < b or c.offset == b == len(u.text)]
            for cue in sorted(local_cues, key=lambda c: c.offset, reverse=True):
                at = cue.offset - a
                fragment = fragment[:at] + f"<{cue.tag}>" + fragment[at:]
            notation = parse_speech_notation(fragment)
            events = [t for t in notation.tokens if t.kind != "text" or t.value.strip()]
            if any(x.kind == y.kind == "pause" for x, y in zip(events, events[1:], strict=False)):
                raise ValueError("performance_adjacent_pause")
            style = edit.styles[n]
            expected[key].append((fragment.strip(), style))
            rendered_texts.append(fragment)
            for position, note in reversed(notes):
                if a <= position < b:
                    at = position - a + sum(len(c.tag) + 2 for c in local_cues if c.offset <= position)
                    if fragment[at : at + 1] != " ":
                        raise ValueError("performance_note_boundary")
                    fragment = fragment[:at] + "\n" + note + fragment[at + 1 :]
            has_existing_cue = n == 0 and start > 0 and lines[start - 1].strip() in {f"@{u.speaker}", u.speaker}
            cue = "" if has_existing_cue else f"@{u.speaker}\n"
            blocks.append(cue + (f"({style})\n" if style else "") + fragment)
        events = [
            t for t in parse_speech_notation("".join(rendered_texts)).tokens if t.kind != "text" or t.value.strip()
        ]
        if any(x.kind == y.kind == "pause" for x, y in zip(events, events[1:], strict=False)):
            raise ValueError("performance_adjacent_pause")
        # 元cueは残る。空cueに続く同名cueはparserで発話を増やさない。
        replacements.append((start, end, "\n\n".join(blocks) + "\n"))
    for start, end, replacement in sorted(replacements, reverse=True):
        lines[start:end] = [replacement]
    result = "".join(lines)
    after = FountainParser.parse(result)
    if [(s.scene_number, s.heading) for s in parsed.scenes] != [(s.scene_number, s.heading) for s in after.scenes]:
        raise ValueError("performance_scene_changed")
    for old_scene, new_scene in zip(parsed.scenes, after.scenes, strict=True):
        projected = []
        for u in old_scene.utterances:
            key = (u.scene_number, u.utterance_index)
            projected.extend(
                (u.speaker, text, style) for text, style in expected.get(key, [(u.text, u.performance_direction)])
            )
        if projected != [(u.speaker, u.text, u.performance_direction) for u in new_scene.utterances]:
            raise ValueError("performance_text_changed")
    return result


@dataclass(frozen=True)
class PerformanceContext:
    work_summary: str
    scene_intents: dict[int, str]
    reviewed_turn_intents: tuple[dict[str, str | int], ...] = field(default=(), repr=False)
    source_turns: tuple[dict[str, int], ...] = field(default=(), repr=False)


def _turn_identity(turn: UtteranceItem) -> tuple[str, str]:
    return turn.speaker, turn.text


def _source_turns_by_scene(
    draft: ParsedScript, fountain: str, adaptation: AdaptationResult
) -> dict[int, tuple[dict[str, int], ...]]:
    """Link only locally preserved dialogue to transient, anchored source evidence."""
    source_text = adaptation.source_context.source_text
    if source_text is None or adaptation.fountain != fountain or not adaptation.scene_contexts:
        return {}
    try:
        source = FountainParser.parse(source_text)
    except SpeechNotationError:
        return {}

    source_turns: dict[tuple[str, str], list[tuple[UtteranceItem, UtteranceItem | None]]] = defaultdict(list)
    for source_scene in source.scenes:
        previous = None
        for turn in source_scene.utterances:
            source_turns[_turn_identity(turn)].append((turn, previous))
            previous = turn
    draft_counts = Counter(_turn_identity(turn) for turn in draft.all_utterances())
    scene_uses = Counter(
        event.event_id for context in adaptation.scene_contexts.values() for event in context.retained_events
    )
    by_scene = {}
    for scene in draft.scenes:
        context = adaptation.scene_contexts.get(scene.scene_number)
        if context is None or context.scene_number != scene.scene_number:
            continue
        anchors = [
            anchor
            for event in context.retained_events
            if scene_uses[event.event_id] == 1
            and (anchor := event.source_anchor).kind == "text"
            and anchor.start_offset is not None
            and anchor.end_offset is not None
            and 0 <= anchor.start < anchor.end <= len(source_text)
        ]
        if not anchors:
            continue
        notes = []
        for index, turn in enumerate(scene.utterances):
            key = _turn_identity(turn)
            matches = source_turns.get(key, [])
            if turn.target_type != "character" or turn.listener or len(matches) != 1 or draft_counts[key] != 1:
                continue
            original, original_previous = matches[0]
            previous = scene.utterances[index - 1] if index else None
            if (
                original.target_type != "character"
                or original.listener
                or not original.source_spans
                or original_previous is None
                or previous is None
            ):
                continue
            previous_key = _turn_identity(original_previous)
            if (
                _turn_identity(previous) != previous_key
                or len(source_turns[previous_key]) != 1
                or draft_counts[previous_key] != 1
                or original_previous.target_type != "character"
                or previous.target_type != "character"
                or original_previous.listener
                or previous.listener
                or not original_previous.source_spans
            ):
                continue
            spans = (*original_previous.source_spans, *original.source_spans)
            if any(
                all(anchor.start <= span.source_start < span.source_end <= anchor.end for span in spans)
                for anchor in anchors
            ):
                notes.append({
                    "utterance_index": turn.utterance_index,
                    "previous_utterance_index": previous.utterance_index,
                })
                if len(notes) == 4:
                    break
        if notes:
            by_scene[scene.scene_number] = tuple(notes)
    return by_scene


@dataclass(frozen=True)
class SourcePerformanceIntent:
    """One manually reviewed annotation for an exact turn of a frozen draft."""

    scene_number: int
    utterance_index: int
    speaker: str
    utterance_text: str = field(repr=False)
    event_id: str
    source_excerpt: str = field(repr=False)
    purpose: str = field(repr=False)
    known: str = field(default="", repr=False)
    restraint: str = field(default="", repr=False)


@dataclass(frozen=True)
class ReviewedPerformanceEvidence:
    """Opt-in research input; it stays in memory and is not draft metadata."""

    adaptation: AdaptationResult = field(repr=False)
    intents: tuple[SourcePerformanceIntent, ...] = field(repr=False)

    def for_draft(self, source_fountain: str, parsed: ParsedScript) -> dict[int, tuple[dict[str, str | int], ...]]:
        adaptation = self.adaptation
        if adaptation.fountain != source_fountain or adaptation.source_context.source_text is None:
            return {}

        turns = {(u.scene_number, u.utterance_index): u for u in parsed.all_utterances()}
        event_usage = Counter(
            event.event_id for context in adaptation.scene_contexts.values() for event in context.retained_events
        )
        results: dict[int, dict[int, dict[str, str | int]]] = {}
        for intent in self.intents:
            turn = turns.get((intent.scene_number, intent.utterance_index))
            context = adaptation.scene_contexts.get(intent.scene_number)
            if (
                turn is None
                or turn.listener
                or turn.speaker != intent.speaker
                or turn.text != intent.utterance_text
                or context is None
                or context.scene_number != intent.scene_number
                or event_usage[intent.event_id] != 1
            ):
                continue
            event = next((event for event in context.retained_events if event.event_id == intent.event_id), None)
            excerpt = intent.source_excerpt.strip()
            notes = {key: value.strip() for key, value in (
                ("purpose", intent.purpose), ("known", intent.known), ("restraint", intent.restraint),
            )}
            if (
                event is None
                or event.source_anchor.kind != "text"
                or not 1 <= len(excerpt) <= 400
                or not notes["purpose"]
                or any(len(note) > 160 for note in notes.values())
            ):
                continue
            try:
                anchored_text = adaptation.source_context.resolve_anchor(event.source_anchor)
            except NarrativeAdaptationError:
                continue
            if not isinstance(anchored_text, str):
                continue
            first_match = anchored_text.find(excerpt)
            if first_match < 0 or first_match != anchored_text.rfind(excerpt):
                continue

            scene = results.setdefault(intent.scene_number, {})
            if len(scene) < 4:
                scene.setdefault(
                    intent.utterance_index, {"utterance_index": intent.utterance_index, **notes}
                )
        return {number: tuple(entries.values()) for number, entries in results.items()}


@dataclass(frozen=True)
class PerformanceReviewConfig:
    max_attempts: int = 2
    window_max_characters: int = 24000
    parallel_scenes: int = 1


class PerformanceGenerationClient(Protocol):
    def summarize_performance_window(
        self,
        window_fountain: str,
        scene_numbers: Sequence[int],
        analysis: Any,
        *,
        deadline: float,
        ensure_not_cancelled: Callable[[], None] | None = None,
    ) -> dict[int, str]: ...

    def review_scene_performance(
        self, scene_number: int, utterances: Sequence[Any], context: PerformanceContext, **kwargs: Any
    ) -> PerformanceReviewResult: ...


class PerformanceReviewService:
    def __init__(self, client: PerformanceGenerationClient, config: PerformanceReviewConfig) -> None:
        self.client = client
        self.config = config

    @staticmethod
    def _check(deadline: float, ensure_not_cancelled: Callable[[], None]) -> None:
        ensure_not_cancelled()
        if monotonic() >= deadline:
            raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")

    def _request(
        self,
        request: Callable[[str | None], Any],
        validate: Callable[[Any], Any],
        *,
        scene: int,
        deadline: float,
        ensure_not_cancelled: Callable[[], None],
    ) -> Any:
        retry_reason = None
        attempts = min(self.config.max_attempts, 2)
        for attempt in range(1, attempts + 1):
            self._check(deadline, ensure_not_cancelled)
            try:
                result = validate(request(retry_reason))
            except ValueError as exc:
                reason = exc.args[0] if exc.args and isinstance(exc.args[0], str) else ""
                if reason not in _PERFORMANCE_VALIDATION_REASONS:
                    reason = "invalid_response"
                retry_reason = reason
                logger.log(
                    logging.INFO if attempt < attempts else logging.WARNING,
                    "performance_review scene=%d attempt=%d reason=%s", scene, attempt, reason,
                )
                continue
            self._check(deadline, ensure_not_cancelled)
            return result
        self._check(deadline, ensure_not_cancelled)
        raise _PerformanceResponseExhausted("ADAPTATION_VERIFICATION_FAILED")

    def build_performance_context(
        self,
        source_fountain: str,
        analysis: CanonicalAnalysis,
        *,
        deadline: float,
        ensure_not_cancelled: Callable[[], None],
    ) -> PerformanceContext:
        parsed = FountainParser.parse(source_fountain)
        intents: dict[int, list[str]] = {s.scene_number: [] for s in parsed.scenes}
        limit = self.config.window_max_characters
        windows: list[tuple[str, list[int]]] = []
        window = ""
        numbers: list[int] = []
        for scene in parsed.scenes:
            for u in scene.utterances:
                text = f"Scene {scene.scene_number} {scene.heading}: @{u.speaker}\n{u.text}\n"
                # 長い発話もタグ外の合法境界で分割する。
                if len(text) > limit and window:
                    windows.append((window, numbers))
                    window, numbers = "", []
                while len(text) > limit:
                    boundaries = [i for i in candidate_offsets(text) if i <= limit]
                    if not boundaries:
                        raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")
                    cut = boundaries[-1]
                    windows.append((text[:cut], [scene.scene_number]))
                    text = text[cut:]
                if len(window) + len(text) > limit:
                    windows.append((window, numbers))
                    window, numbers = "", []
                window += text
                if scene.scene_number not in numbers:
                    numbers = [*numbers, scene.scene_number]
            if not scene.utterances:
                windows.append((scene.heading[:limit], [scene.scene_number]))
        if window:
            windows.append((window, numbers))
        for text, scene_numbers in windows:

            def validate(value: dict[int, str], expected=scene_numbers) -> dict[int, str]:
                if set(value) != set(expected) or any(not isinstance(v, str) or not v.strip() for v in value.values()):
                    raise ValueError("performance_context_coverage")
                return value

            values = self._request(
                lambda _retry_reason, text=text, numbers=scene_numbers: self.client.summarize_performance_window(
                    text,
                    numbers,
                    analysis,
                    deadline=deadline,
                    ensure_not_cancelled=ensure_not_cancelled,
                ),
                validate,
                scene=0,
                deadline=deadline,
                ensure_not_cancelled=ensure_not_cancelled,
            )
            for number, intent in values.items():
                intents[number].append(intent)
        if any(not value for value in intents.values()):
            raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")
        return PerformanceContext(
            json.dumps(
                {
                    "synopsis": analysis.metadata.get("synopsis", ""),
                    "theme": analysis.metadata.get("theme_setting", ""),
                    "turning_points": getattr(analysis, "turning_points", []),
                    "characters": getattr(analysis, "characters", []),
                },
                ensure_ascii=False,
            ),
            {n: "\n".join(v) for n, v in intents.items()},
        )

    def review_performance(
        self,
        source_fountain: str,
        analysis: CanonicalAnalysis,
        *,
        source_cards: Sequence[Any],
        deadline: float,
        ensure_not_cancelled: Callable[[], None],
        on_progress: Callable[[int], None],
        preserve_existing_directions: bool,
        source_language: SourceLanguage = "und",
        reviewed_evidence: ReviewedPerformanceEvidence | None = None,
        source_adaptation: AdaptationResult | None = None,
    ) -> str:
        context = self.build_performance_context(
            source_fountain, analysis, deadline=deadline, ensure_not_cancelled=ensure_not_cancelled
        )
        parsed = FountainParser.parse(source_fountain)
        scenes = parsed.scenes
        reviewed_intents = reviewed_evidence.for_draft(source_fountain, parsed) if reviewed_evidence else {}
        source_turns = (
            _source_turns_by_scene(parsed, source_fountain, source_adaptation)
            if source_adaptation is not None else {}
        )
        stopped = Event()
        cancellation_lock = Lock()

        def check_running() -> None:
            with cancellation_lock:
                if stopped.is_set():
                    raise RuntimeError("performance_review_batch_stopped")
                ensure_not_cancelled()

        def review_scene(item: tuple[int, ParsedScene]) -> list[TurnPerformance]:
            index, scene = item
            turn_intents = reviewed_intents.get(scene.scene_number, ())
            grounded_turns = source_turns.get(scene.scene_number, ())
            scene_context = (
                replace(context, reviewed_turn_intents=turn_intents, source_turns=grounded_turns)
                if turn_intents or grounded_turns else context
            )
            related = (scenes[index - 1].utterances[-2:] if index else []) + (
                scenes[index + 1].utterances[:2] if index + 1 < len(scenes) else []
            )

            def validate(result: PerformanceReviewResult) -> PerformanceReviewResult:
                if any(e.scene_number != scene.scene_number for e in result.edits):
                    raise ValueError("performance_wrong_scene")
                apply_performance_review(
                    source_fountain, result.edits, preserve_existing_directions=preserve_existing_directions,
                    source_language=source_language,
                )
                return result

            def request(retry_reason: str | None) -> PerformanceReviewResult:
                return self.client.review_scene_performance(
                    scene.scene_number,
                    scene.utterances,
                    scene_context,
                    related_turns=related,
                    source_cards=source_cards,
                    deadline=deadline,
                    preserve_existing_directions=preserve_existing_directions,
                    ensure_not_cancelled=check_running,
                    source_language=source_language,
                    **({"retry_reason": retry_reason} if retry_reason else {}),
                )

            try:
                return self._request(
                    request,
                    validate,
                    scene=scene.scene_number,
                    deadline=deadline,
                    ensure_not_cancelled=check_running,
                ).edits
            except _PerformanceResponseExhausted:
                logger.warning("performance_review scene=%d reason=scene_edits_skipped", scene.scene_number)
                return []

        def review_results() -> Iterator[list[TurnPerformance]]:
            workers = min(max(1, self.config.parallel_scenes), len(scenes))
            if workers <= 1:
                yield from map(review_scene, enumerate(scenes))
                return
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="performance-review") as pool:
                for batch in batched(enumerate(scenes), workers):
                    self._check(deadline, check_running)
                    futures = [pool.submit(review_scene, item) for item in batch]
                    completed, _ = wait(futures, return_when=FIRST_EXCEPTION)
                    for future in futures:
                        if future in completed and future.exception() is not None:
                            stopped.set()
                            future.result()
                    yield from (future.result() for future in futures)

        edits: list[TurnPerformance] = []
        for index, scene_edits in enumerate(review_results()):
            self._check(deadline, check_running)
            try:
                if scene_edits:
                    apply_performance_review(
                        source_fountain, [*edits, *scene_edits],
                        preserve_existing_directions=preserve_existing_directions,
                    )
                    edits.extend(scene_edits)
            except ValueError:
                logger.warning("performance_review scene=%d reason=scene_merge_rejected", scenes[index].scene_number)
            on_progress(index + 1)
        self._check(deadline, ensure_not_cancelled)
        return apply_performance_review(
            source_fountain, edits, preserve_existing_directions=preserve_existing_directions
        )
