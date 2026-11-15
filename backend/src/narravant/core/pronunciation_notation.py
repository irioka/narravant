"""Parse explicit pronunciation annotations without changing stored source text."""

from dataclasses import dataclass

from narravant.domain.pronunciation import PronunciationEntry, infer_pronunciation_format


@dataclass(frozen=True)
class InlinePronunciation:
    start: int
    end: int
    word_start: int
    word_end: int
    surface: str
    reading: str | None
    reading_format: str | None
    language_code: str | None


class PronunciationNotationError(ValueError):
    pass


def is_pronunciation_start(text: str, start: int) -> bool:
    if not text.startswith("{{", start):
        return False
    close = text.find("}}", start + 2)
    body = text[start + 2 : close if close >= 0 else start + 182]
    _, separator, _ = body.partition("|")
    return bool(separator)


def parse_pronunciation_at(text: str, start: int) -> InlinePronunciation:
    close = text.find("}}", start + 2)
    if close < 0 or close - start > 180:
        raise PronunciationNotationError("invalid_pronunciation_notation")
    body = text[start + 2 : close]
    word, separator, reading = body.partition("|")
    if not separator or any(c in body for c in "{}"):
        raise PronunciationNotationError("invalid_pronunciation_notation")
    reading = reading.strip(" ") or None
    try:
        language, reading_format = infer_pronunciation_format(reading) if reading is not None else (None, None)
        entry = PronunciationEntry.model_validate(
            {
                "id": "00000000-0000-0000-0000-000000000000",
                "surface": word,
                "reading": reading,
                "language_code": language or "ja-JP",
                "reading_format": reading_format or "kana",
            }
        )
        if entry.surface != word:
            raise ValueError()
    except ValueError:
        raise PronunciationNotationError("invalid_pronunciation_notation") from None
    return InlinePronunciation(
        start, close + 2, start + 2, start + 2 + len(word), word, entry.reading, reading_format, language
    )


def next_speech_pipe(text: str, start: int) -> int:
    """Keep annotation separators out of the listener/reaction grammar."""
    cursor = start
    while cursor < len(text):
        if is_pronunciation_start(text, cursor):
            close = text.find("}}", cursor + 2)
            if close >= 0:
                cursor = close + 2
                continue
        if text[cursor] == "|":
            return cursor
        cursor += 1
    return -1


def render_pronunciation(surface: str, reading: str | None) -> str:
    value = "{{" + surface + "|" + (reading or "") + "}}"
    parse_pronunciation_at(value, 0)
    return value


def source_range(source, utterance, start, end):
    first = next((s for s in utterance.source_spans if s.text_start <= start < s.text_end), None)
    last = next((s for s in utterance.source_spans if s.text_start < end <= s.text_end), None)
    if first is None or last is None:
        return None
    a = first.source_start + start - first.text_start
    b = last.source_start + end - last.text_start
    return (a, b) if source[a:b] == utterance.text[start:end] else None


def visible_source(source, parsed):
    from narravant.core.speech_notation import parse_speech_notation

    edits = []
    for utterance in parsed.all_utterances():
        for token in (utterance.speech_notation or parse_speech_notation(utterance.text)).tokens:
            if token.kind == "pronunciation":
                bounds = source_range(source, utterance, token.start, token.end)
                if bounds:
                    edits.append((*bounds, token.value))
    for a, b, value in sorted(edits, reverse=True):
        source = source[:a] + value + source[b:]
    return source
