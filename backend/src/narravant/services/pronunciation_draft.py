"""Build a document-wide dictionary and source annotations as one draft."""

from collections import Counter
from hashlib import sha256
from uuid import uuid4

from narravant.core.fountain import FountainParser
from narravant.core.pronunciation_notation import parse_pronunciation_at, render_pronunciation, source_range
from narravant.core.speech_notation import parse_speech_notation
from narravant.domain.pronunciation import PronunciationDictionary, PronunciationEntry
from narravant.services.pronunciation import (
    has_ordinary_surface,
    ordinary_ranges,
    reading_language,
    resolve_readings,
)


def build_pronunciation_draft(source, parsed, original, candidates, check):
    utterances = {(u.scene_number, u.utterance_index): u for u in parsed.all_utterances()}
    entries = list(original.entries)
    edits, diagnostics, groups = [], [], {}

    for candidate in candidates:
        check()
        u = utterances.get((candidate.scene_number, candidate.utterance_index))
        if u is None or sha256(u.text.encode()).hexdigest() != candidate.utterance_sha256:
            diagnostics.append("source_anchor_rejected")
            continue
        if not any(a <= candidate.start < candidate.end <= b for a, b in ordinary_ranges(u)):
            diagnostics.append("source_anchor_rejected")
            continue
        bounds = source_range(source, u, candidate.start, candidate.end)
        if bounds is None or source[bounds[0] : bounds[1]] != candidate.entry.surface:
            diagnostics.append("source_anchor_rejected")
            continue
        groups.setdefault(candidate.entry.surface, []).append((bounds, candidate.entry))

    language = reading_language(parsed)
    for surface, group in sorted(groups.items(), key=lambda pair: -len(pair[0])):
        check()
        existing = [e for e in entries if e.surface == surface]
        if existing:
            continue
        if len(entries) >= 500:
            diagnostics.append("entry_limit")
            continue
        # Resolve a nonempty probe to find effective targets, including unspecified readings.
        # Longer registered words must shield their occurrences from AI defaults and annotations.
        probe = group[0][1]
        if probe.reading is None:
            probe = probe.model_copy(update={"reading": "あ" if probe.reading_format == "kana" else "A"})
        selection = PronunciationDictionary(entries=[*entries, probe])
        actual = set()
        for u in utterances.values():
            check()
            if surface not in u.text:
                continue
            for hint in resolve_readings(u, selection, language_code=language).hints:
                if hint.entry_id == str(probe.id):
                    bounds = source_range(source, u, hint.start, hint.end)
                    if bounds:
                        actual.add(bounds)
        group = [(bounds, entry) for bounds, entry in group if bounds in actual]
        if not group:
            continue
        positions = {bounds for bounds, _ in group}
        counts = Counter((e.language_code, e.reading_format, e.reading) for _, e in group if e.reading is not None)
        frequency = max(counts.values(), default=0)
        winners = [key for key, count in counts.items() if count == frequency]
        dominant = winners[0] if len(winners) == 1 and actual == positions else None
        ordered = sorted(group)
        first = next(
            (e for _, e in ordered if (e.language_code, e.reading_format, e.reading) == dominant), ordered[0][1]
        )
        default = first.model_copy(update={"reading": dominant[2] if dominant else None}, deep=True)
        entries.append(default)
        for bounds, entry in ordered:
            if (entry.language_code, entry.reading_format, entry.reading) != dominant:
                if entry.reading is not None or dominant is not None:
                    edits.append((*bounds, render_pronunciation(surface, entry.reading)))
        if actual != positions:
            diagnostics.append("source_occurrence_uncovered")
    edits.sort()
    if any(a < previous_end for (_, previous_end, _), (a, _, _) in zip(edits, edits[1:], strict=False)):
        raise ValueError("annotation_overlap")
    output = source
    for a, b, value in reversed(edits):
        output = output[:a] + value + output[b:]
    current_parsed = FountainParser.parse(output) if output != source else parsed
    entries, output, consolidated_diagnostics = _consolidate_uniform_readings(output, current_parsed, entries, check)
    return entries, output, diagnostics + consolidated_diagnostics


def _consolidate_uniform_readings(source, parsed, entries, check):
    utterances = parsed.all_utterances()
    groups = {}
    for u in utterances:
        check()
        for token in (u.speech_notation or parse_speech_notation(u.text, u.listener)).tokens:
            if token.kind != "pronunciation":
                continue
            annotation = parse_pronunciation_at(u.text, token.start)
            bounds = source_range(source, u, annotation.start, annotation.end)
            if bounds is None:
                return entries, source, []
            groups.setdefault(annotation.surface, []).append((bounds, annotation, u))

    updated, edits, diagnostics = list(entries), [], []
    for surface, occurrences in groups.items():
        check()
        values = {(a.language_code, a.reading_format, a.reading) for _, a, _ in occurrences}
        if len(values) != 1 or next(iter(values))[2] is None:
            continue
        value = next(iter(values))
        if any(has_ordinary_surface(u, surface) for u in utterances):
            continue
        existing = [(i, e) for i, e in enumerate(updated) if e.surface == surface]
        if len(existing) > 1:
            continue
        if existing:
            _, entry = existing[0]
            if entry.reading is not None and (entry.language_code, entry.reading_format, entry.reading) != value:
                continue
        elif len(updated) >= 500:
            diagnostics.append("entry_limit")
            continue
        else:
            entry = None
        data = entry.model_dump() if entry is not None else {"id": uuid4(), "surface": surface}
        data.update(language_code=value[0], reading_format=value[1], reading=value[2])
        common = PronunciationEntry.model_validate(data)
        if existing:
            updated[existing[0][0]] = common
        else:
            updated.append(common)
        edits.extend((bounds[0], bounds[1], surface, value, u) for bounds, _, u in occurrences)

    if not edits:
        return entries, source, diagnostics
    edits.sort(key=lambda e: e[0])
    if any(a < previous[1] for previous, (a, *_rest) in zip(edits, edits[1:], strict=False)):
        return entries, source, diagnostics
    expected, delta = {}, 0
    for a, b, surface, value, u in edits:
        expected[(a + delta, a + delta + len(surface), surface)] = (value, u.scene_number, u.utterance_index, u.speaker)
        delta += len(surface) - (b - a)
    output = source
    for a, b, surface, _, _ in reversed(edits):
        output = output[:a] + surface + output[b:]

    # Prove that removing markup retains every explicit reading and utterance identity.
    restored = FountainParser.parse(output)
    dictionary = PronunciationDictionary(entries=updated)
    language = reading_language(restored)
    found = {}
    try:
        for u in restored.all_utterances():
            check()
            for hint in resolve_readings(u, dictionary, language_code=language).hints:
                bounds = source_range(output, u, hint.start, hint.end)
                if bounds is not None:
                    found[(*bounds, hint.surface)] = (
                        ("ja-JP" if hint.reading_format == "kana" else "en-US", hint.reading_format, hint.reading),
                        u.scene_number,
                        u.utterance_index,
                        u.speaker,
                    )
    except ValueError:
        return entries, source, diagnostics
    if any(found.get(position) != value for position, value in expected.items()):
        return entries, source, diagnostics
    return updated, output, diagnostics
