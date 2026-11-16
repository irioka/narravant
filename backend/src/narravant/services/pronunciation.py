"""Resolve reading suggestions against original utterances, without changing text."""

from __future__ import annotations

import re
from dataclasses import replace
from hashlib import sha256
from typing import TYPE_CHECKING
from uuid import NAMESPACE_URL, uuid5

from narravant.core.pronunciation_notation import parse_pronunciation_at
from narravant.core.speech_notation import parse_speech_notation
from narravant.domain.pronunciation import (
    PronunciationDictionary,
    PronunciationEntry,
    ReadingDiagnostic,
    ReadingHint,
    ReadingResolution,
)

if TYPE_CHECKING:
    from narravant.core.fountain import UtteranceItem
    from narravant.services.speech_segments import SpeechSegment


def ordinary_ranges(utterance):
    notation = (
        getattr(utterance, "speech_notation", None)
        or getattr(utterance, "notation", None)
        or parse_speech_notation(utterance.text)
    )
    excluded = set()
    stack = []
    pairs = {"(": ")", "[": "]", "（": "）", "【": "】"}
    for index, char in enumerate(utterance.text):
        if char in pairs:
            stack.append(pairs[char])
        if stack:
            excluded.add(index)
        if stack and char == stack[-1]:
            stack.pop()
    ranges = []
    for token in notation.tokens:
        if token.kind != "text":
            continue
        start = None
        for index in range(token.start, token.end):
            if index not in excluded:
                if start is None:
                    start = index
            elif start is not None:
                ranges.append((start, index))
                start = None
        if start is not None:
            ranges.append((start, token.end))
    return ranges


def reading_language(parsed):
    from narravant.core.content_language import infer_source_language

    text = "\n".join(
        "".join(
            t.value
            for t in (u.speech_notation or parse_speech_notation(u.text)).tokens
            if t.kind in {"text", "pronunciation"}
        )
        for u in parsed.all_utterances()
    )
    detected = infer_source_language(text)
    if detected != "und":
        return {"ja": "ja-JP", "en": "en-US"}[detected]
    # This fallback only selects a dictionary language; it never changes the TTS request language.
    if re.search(r"[ぁ-ゖァ-ヺ\u3400-\u9fff]", text):
        return "ja-JP"
    return "en-US" if re.search(r"[A-Za-z]", text) else ""


def _kanji(char):
    return bool(char) and ("\u3400" <= char <= "\u9fff" or char in "々〆")


def _boundary(text, start, end, surface):
    before, after = text[start - 1 : start] if start else "", text[end : end + 1]
    if any(c.isascii() and c.isalnum() for c in surface):
        if any(
            c and (c.isalnum() or c == "_") and not re.match(r"[ぁ-ゖァ-ヺ\u3400-\u9fff]", c) for c in (before, after)
        ):
            return False
    numeric = "〇零一二三四五六七八九十百千万億兆0123456789０１２３４５６７８９"
    if (surface[0] in numeric and before in numeric and before) or (
        surface[-1] in numeric and after in numeric and after
    ):
        return False
    return not ((_kanji(surface[0]) and _kanji(before)) or (_kanji(surface[-1]) and _kanji(after)))


def has_ordinary_surface(utterance, surface: str) -> bool:
    """Return whether surface appears in ordinary text with valid word boundaries."""
    if not surface:
        return False
    for start, end in ordinary_ranges(utterance):
        pos = utterance.text.find(surface, start, end)
        while pos != -1:
            if _boundary(utterance.text, pos, pos + len(surface), surface):
                return True
            pos = utterance.text.find(surface, pos + 1, end)
    return False


def resolve_readings(
    utterance: UtteranceItem, dictionary: PronunciationDictionary, *, language_code: str
) -> ReadingResolution:
    # Entry language controls pronunciation notation, not manuscript eligibility.
    text = utterance.text
    digest = sha256(text.encode()).hexdigest()
    ranges = ordinary_ranges(utterance)
    diagnostics = []
    explicit = []
    notation = getattr(utterance, "speech_notation", None) or parse_speech_notation(text)
    for token in notation.tokens:
        if token.kind != "pronunciation":
            continue
        annotation = parse_pronunciation_at(text, token.start)
        entry = PronunciationEntry.model_validate(
            {
                "id": str(
                    uuid5(
                        NAMESPACE_URL,
                        f"narravant:inline:{digest}:{utterance.scene_number}:{utterance.utterance_index}:{token.start}",
                    )
                ),
                "surface": annotation.surface,
                "reading": annotation.reading,
                "reading_format": annotation.reading_format
                or ("kana" if language_code == "ja-JP" else "english_respelling"),
                "language_code": annotation.language_code or ("ja-JP" if language_code == "ja-JP" else "en-US"),
            }
        )
        explicit.append((annotation.word_start, annotation.word_end, entry))

    def diagnostic(entry, reason):
        if any(d.entry_id == str(entry.id) and d.reason == reason for d in diagnostics):
            return
        diagnostics.append(ReadingDiagnostic(str(entry.id), reason, utterance.scene_number, utterance.utterance_index))

    for i, (a, b, e) in enumerate(explicit):
        if any(a < d and c < b for c, d, _ in explicit[:i]):
            diagnostic(e, "overlap")
    candidates = list(explicit)
    inspected_matches = 0
    for entry in dictionary.entries:
        for match in re.finditer(re.escape(entry.surface), text):
            inspected_matches += 1
            if inspected_matches > 5000:
                raise ValueError("pronunciation_resolution_limit")
            a, b = match.span()
            if not any(c <= a < b <= d for c, d in ranges) or any(a < d and c < b for c, d, _ in explicit):
                continue
            if not _boundary(text, a, b, entry.surface):
                diagnostic(entry, "ambiguous_boundary")
                continue
            candidates.append((a, b, entry))
    pronunciations = {}
    for a, b, entry in candidates[len(explicit) :]:
        pronunciations.setdefault((a, b), set()).add(entry.reading)
    ambiguous = {span for span, readings in pronunciations.items() if len(readings) > 1}
    chosen = list(explicit)
    for a, b, entry in sorted(candidates[len(explicit) :], key=lambda c: (-(c[1] - c[0]), c[0])):
        if (a, b) in ambiguous:
            diagnostic(entry, "ambiguous_pronunciation")
            continue
        if not any(a < d and c < b for c, d, _ in chosen):
            chosen.append((a, b, entry))
    hints = []
    for a, b, entry in sorted(chosen, key=lambda c: c[0]):
        if entry.reading is None:
            diagnostic(entry, "unresolved")
        else:
            hints.append(ReadingHint(str(entry.id), a, b, entry.surface, entry.reading, entry.reading_format))
    return ReadingResolution(tuple(hints), tuple(diagnostics))


def prepare_pronunciation_segment(segment: SpeechSegment, hints: tuple[ReadingHint, ...]) -> SpeechSegment:
    selected = []
    for hint in hints:
        for span in segment.source_spans:
            if span.source_start <= hint.start < hint.end <= span.source_end:
                a = span.text_start + hint.start - span.source_start
                b = a + hint.end - hint.start
                if segment.text[a:b] == hint.surface:
                    selected.append((hint, a, b))
                    break
    if not selected:
        return segment

    # Apply once at original spans so inserted readings cannot match other entries.
    rendered = segment.text
    for hint, a, b in sorted(selected, key=lambda item: item[1], reverse=True):
        if hint.reading_format == "kana":
            reading = "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in hint.reading)
            replacement = "「" + reading + "」"
        elif hint.reading_format in {"letter_spelling", "english_respelling"}:
            reading = hint.reading.upper() if hint.reading_format == "letter_spelling" else hint.reading
            replacement = '"' + reading + '"'
        else:
            raise ValueError("pronunciation_preflight_failed:unsupported_format")
        rendered = rendered[:a] + replacement + rendered[b:]

    from narravant.services.speech_segments import MAX_TTS_SEGMENT_CHARACTERS

    if len(rendered) > max(MAX_TTS_SEGMENT_CHARACTERS, len(segment.text)):
        raise ValueError("pronunciation_preflight_failed:replacement_budget")
    if len(segment.style) > 500:
        raise ValueError("pronunciation_preflight_failed:style_budget")
    return replace(segment, text=rendered, reading_diagnostics=())
