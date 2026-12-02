"""Fountain-aware TTS segmentation and per-segment voice selection."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from narravant.core.speech_notation import PERFORMANCE_TAGS, SpeechNotation, SpeechToken, parse_speech_notation
from narravant.domain.pronunciation import ReadingDiagnostic, ReadingHint, SourceTextSpan

if TYPE_CHECKING:
    from narravant.services.playback import PlannedUtterance


MAX_TTS_SEGMENT_CHARACTERS = 180
_SENTENCE_ENDINGS = frozenset("。！？!?…")
_CLAUSE_ENDINGS = frozenset("、，,;；:")
_CLOSING_PUNCTUATION = frozenset('」』）)]}\u2019”"〉》')
_NON_TERMINAL_ABBREVIATIONS = frozenset({"dr.", "mr.", "mrs.", "ms.", "prof.", "sr.", "e.g.", "i.e."})
_TAG_SPELLINGS = tuple(f"<{tag}>" for tag in PERFORMANCE_TAGS)


@dataclass(frozen=True)
class SegmentVoice:
    """One speaker and the voice assigned to that speaker."""

    speaker: str
    voice_id: str


@dataclass(frozen=True)
class SpeechSegment:
    """One sentence-sized provider request with its required speaker voices."""

    text: str
    primary: SegmentVoice
    listener: SegmentVoice | None
    style: str
    language_code: str | None = None
    source_spans: tuple[SourceTextSpan, ...] = ()
    reading_diagnostics: tuple[ReadingDiagnostic, ...] = ()


class SpeechSegmentError(ValueError):
    """A located error while converting one planned utterance to TTS requests."""

    def __init__(
        self,
        reason: str,
        *,
        offset: int,
        scene_number: int,
        utterance_index: int,
    ) -> None:
        super().__init__(reason)
        self.reason = reason
        self.offset = offset
        self.scene_number = scene_number
        self.utterance_index = utterance_index


@dataclass(frozen=True)
class _Atom:
    text: str
    kind: str
    offset: int
    boundary_after: bool = False


def _sentence_end(text: str, index: int) -> int | None:
    character = text[index]
    is_end = character in _SENTENCE_ENDINGS
    if character == ".":
        previous = text[index - 1] if index > 0 else ""
        following = text[index + 1] if index + 1 < len(text) else ""
        preceding_token = text[: index + 1].rsplit(None, 1)[-1].lower()
        is_end = (
            preceding_token not in _NON_TERMINAL_ABBREVIATIONS
            and not (previous.isdigit() and following.isdigit())
            and (not following or following.isspace() or following in _CLOSING_PUNCTUATION)
        )
    if not is_end:
        return None

    end = index + 1
    while end < len(text) and (text[end] in _SENTENCE_ENDINGS or text[end] in _CLOSING_PUNCTUATION):
        end += 1
    return end


def ends_with_sentence_ending(text: str) -> bool:
    """制御タグと閉じ括弧を除き、文末で終わるsegmentを判定する。長文の途中分割は除外する。"""
    spoken = "".join(
        token.value for token in parse_speech_notation(text).tokens if token.kind in {"text", "pronunciation"}
    ).rstrip()
    return any(
        _sentence_end(spoken, index) == len(spoken)
        for index, character in enumerate(spoken)
        if character in "。.!?！？"
    )


def _split_long_text(text: str, offset: int, final_boundary: bool, protected=()) -> list[_Atom]:
    atoms: list[_Atom] = []
    remaining = text
    consumed = 0
    while len(remaining) > MAX_TTS_SEGMENT_CHARACTERS:
        limit = MAX_TTS_SEGMENT_CHARACTERS
        clause_positions = [
            position for position, character in enumerate(remaining[:limit]) if character in _CLAUSE_ENDINGS
        ]
        if clause_positions:
            end = clause_positions[-1] + 1
        else:
            next_clause = next(
                (
                    position + 1
                    for position, character in enumerate(remaining[limit:], start=limit)
                    if character in _CLAUSE_ENDINGS
                ),
                None,
            )
            if next_clause is not None and next_clause <= limit + 30:
                end = next_clause
            else:
                whitespace_positions = [
                    position for position, character in enumerate(remaining[:limit]) if character.isspace()
                ]
                end = whitespace_positions[-1] + 1 if whitespace_positions else limit

        if end <= 0:
            end = limit
        for start, stop in protected:
            if start < offset + consumed + end < stop:
                end = start - offset - consumed if start > offset + consumed else stop - offset - consumed
                break
        atoms.append(_Atom(remaining[:end], "text", offset + consumed, boundary_after=True))
        remaining = remaining[end:]
        consumed += end
    if remaining:
        atoms.append(_Atom(remaining, "text", offset + consumed, boundary_after=final_boundary))
    return atoms


def _text_atoms(text: str, offset: int, protected=()) -> list[_Atom]:
    sentences: list[tuple[str, int, bool]] = []
    start = 0
    cursor = 0
    while cursor < len(text):
        end = _sentence_end(text, cursor)
        if end is None:
            cursor += 1
            continue
        sentences.append((text[start:end], offset + start, True))
        start = end
        cursor = end
    if start < len(text):
        sentences.append((text[start:], offset + start, False))

    atoms: list[_Atom] = []
    for sentence, sentence_offset, has_sentence_end in sentences:
        atoms.extend(_split_long_text(sentence, sentence_offset, final_boundary=has_sentence_end, protected=protected))
    return atoms


def _raw_token_text(text: str, token: SpeechToken) -> str:
    return text[token.start : token.end]


def _visible_reaction_length(reaction: str) -> int:
    visible = reaction
    for tag in _TAG_SPELLINGS:
        visible = visible.replace(tag, "")
    return len(visible.strip())


def _has_body(atoms: list[_Atom]) -> bool:
    for atom in atoms:
        if atom.kind == "text" and atom.text.strip():
            return True
        if atom.kind == "reaction":
            inner = atom.text[1:-1]
            if _visible_reaction_length(inner):
                return True
    return False


@dataclass(frozen=True)
class SpeechTextSlice:
    text: str
    source_spans: tuple[SourceTextSpan, ...]
    first_reaction_offset: int | None = None

    @property
    def has_reaction(self) -> bool:
        return self.first_reaction_offset is not None


def split_speech_text(
    text: str,
    *,
    notation: SpeechNotation | None = None,
    reading_hints: Sequence[ReadingHint] = (),
    scene_number: int = 0,
    utterance_index: int = 0,
) -> tuple[SpeechTextSlice, ...]:
    """Split speech without resolving voice, style, or listener assignments."""
    notation = notation or parse_speech_notation(text)
    protected = tuple((hint.start, hint.end) for hint in reading_hints)
    atoms: list[_Atom] = []
    for token in notation.tokens:
        if token.kind in {"text", "pronunciation"}:
            atoms.extend(
                _text_atoms(
                    token.value,
                    token.start + (2 if token.kind == "pronunciation" else 0),
                    protected=protected,
                )
            )
            continue
        raw = _raw_token_text(text, token)
        if token.kind == "reaction":
            if _visible_reaction_length(token.value) > MAX_TTS_SEGMENT_CHARACTERS:
                raise SpeechSegmentError(
                    "reaction_too_long",
                    offset=token.start,
                    scene_number=scene_number,
                    utterance_index=utterance_index,
                )
            atoms.append(_Atom(raw, "reaction", token.start))
        else:
            atoms.append(_Atom(raw, token.kind, token.start))

    previous_pause_offset: int | None = None
    for atom in atoms:
        if atom.kind == "pause":
            if previous_pause_offset is not None:
                raise SpeechSegmentError(
                    "adjacent_pause_tags",
                    offset=atom.offset,
                    scene_number=scene_number,
                    utterance_index=utterance_index,
                )
            previous_pause_offset = atom.offset
        elif atom.kind in {"text", "reaction"} and (
            atom.text.strip() if atom.kind == "text" else _visible_reaction_length(atom.text[1:-1])
        ):
            previous_pause_offset = None
        elif atom.kind == "vocal":
            previous_pause_offset = None

    if not _has_body(atoms):
        raise SpeechSegmentError(
            "missing_speech",
            offset=0,
            scene_number=scene_number,
            utterance_index=utterance_index,
        )

    slices: list[SpeechTextSlice] = []
    current: list[_Atom] = []
    pending_vocal: list[_Atom] = []
    boundary_pending = False

    def flush() -> None:
        nonlocal current
        raw_rendered = "".join(atom.text for atom in current)
        trim = len(raw_rendered) - len(raw_rendered.lstrip())
        rendered = raw_rendered.strip()
        if not rendered or not _has_body(current):
            current = []
            return
        reaction_offset = next((atom.offset for atom in current if atom.kind == "reaction"), None)
        spans = []
        cursor = 0
        for atom in current:
            if atom.kind == "text":
                a, b = max(0, trim - cursor), min(len(atom.text), trim + len(rendered) - cursor)
                if a < b:
                    spans.append(SourceTextSpan(atom.offset + a, atom.offset + b, cursor + a - trim, cursor + b - trim))
            cursor += len(atom.text)
        slices.append(SpeechTextSlice(rendered, tuple(spans), reaction_offset))
        current = []

    for atom in atoms:
        if atom.kind == "vocal" and boundary_pending:
            pending_vocal.append(atom)
            continue
        if atom.kind == "text" and atom.text.strip() and boundary_pending and _has_body(current):
            flush()
            current.extend(pending_vocal)
            pending_vocal.clear()
            boundary_pending = False
        elif atom.kind == "text" and not atom.text.strip() and boundary_pending:
            current.append(atom)
            continue
        else:
            if pending_vocal:
                current.extend(pending_vocal)
                pending_vocal.clear()
        current.append(atom)
        if atom.boundary_after:
            boundary_pending = True

    if pending_vocal:
        current.extend(pending_vocal)
    flush()
    return tuple(slices)


def build_speech_segments(utterance: PlannedUtterance) -> tuple[SpeechSegment, ...]:
    """Split a planned utterance and resolve the voices needed by each slice."""
    primary = SegmentVoice(utterance.speaker, utterance.voice_id)
    segments: list[SpeechSegment] = []
    for speech in split_speech_text(
        utterance.text,
        notation=utterance.notation,
        reading_hints=utterance.reading_hints,
        scene_number=utterance.scene_number,
        utterance_index=utterance.utterance_index,
    ):
        listener = utterance.listener_voice if speech.has_reaction else None
        if speech.first_reaction_offset is not None and listener is None:
            raise SpeechSegmentError(
                "missing_listener_voice",
                offset=speech.first_reaction_offset,
                scene_number=utterance.scene_number,
                utterance_index=utterance.utterance_index,
            )
        segments.append(
            SpeechSegment(
                speech.text,
                primary,
                listener,
                utterance.performance_direction,
                utterance.language_code,
                source_spans=speech.source_spans,
            )
        )
    return tuple(segments)
