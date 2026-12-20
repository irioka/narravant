"""Bounded AI dictionary proposals; no source text in task persistence or logs."""

from __future__ import annotations

import json
import logging
from hashlib import sha256
from time import monotonic
from typing import Annotated, Literal
from uuid import uuid4

from pydantic import Field, StrictInt, model_validator

from narravant.core.content_language import SourceLanguage, speech_language_code
from narravant.core.fountain import FountainParser
from narravant.domain.pronunciation import (
    PronunciationDictionary,
    PronunciationEntry,
    ReadingModel,
    infer_pronunciation_format,
)
from narravant.services.gemini_access import gemini_task_error
from narravant.services.pronunciation import ordinary_ranges

logger = logging.getLogger(__name__)


class Candidate(ReadingModel):
    fragment_id: str
    start: Annotated[StrictInt, Field(ge=0)]
    end: Annotated[StrictInt, Field(ge=1)]
    surface: str
    reading: str | None
    reading_format: Literal["kana", "letter_spelling", "english_respelling"]


class AnchoredCandidate(ReadingModel):
    entry: PronunciationEntry
    scene_number: int
    utterance_index: int
    utterance_sha256: str
    start: int
    end: int


class CandidateWindow(ReadingModel):
    candidates: list[Candidate] = Field(max_length=500)
    rejected_candidates: Annotated[StrictInt, Field(ge=0, le=500)] = 0

    @model_validator(mode="after")
    def bounded_total(self):
        if len(self.candidates) + self.rejected_candidates > 500:
            raise ValueError("Candidate limit exceeded")
        return self


class CandidateProposal(ReadingModel):
    fragment_id: str
    surface: str = Field(min_length=1, max_length=80)
    context: str = Field(min_length=1, max_length=240)
    reading: str | None


class CandidateProposalWindow(ReadingModel):
    candidates: list[CandidateProposal] = Field(max_length=500)


def anchor_candidate_proposals(fragments, proposals):
    """Resolve exact, unique quotations locally; never guess offsets or relocate a word."""
    texts = {fragment["fragment_id"]: fragment["text"] for fragment in fragments}
    languages = {fragment["fragment_id"]: fragment.get("language_code") for fragment in fragments}

    def unique_start(text, quote):
        first = text.find(quote)
        return first if first >= 0 and text.find(quote, first + 1) < 0 else None

    candidates, rejected = [], 0
    for proposal in proposals.candidates:
        text = texts.get(proposal.fragment_id)
        within = unique_start(proposal.context, proposal.surface)
        context_start = unique_start(text, proposal.context) if text is not None else None
        if within is None or context_start is None:
            rejected += 1
            continue
        start = context_start + within
        reading = proposal.reading.strip(" ") if proposal.reading is not None else None
        reading_format = (
            infer_pronunciation_format(reading)[1]
            if reading is not None
            else "kana"
            if languages[proposal.fragment_id] == "ja-JP"
            else "english_respelling"
        )
        candidates.append(
            Candidate(
                fragment_id=proposal.fragment_id,
                start=start,
                end=start + len(proposal.surface),
                surface=proposal.surface,
                reading=reading,
                reading_format=reading_format,
            )
        )
    return CandidateWindow(candidates=candidates, rejected_candidates=rejected).model_dump(exclude_defaults=True)


class PronunciationGenerationResult(ReadingModel):
    dictionary: PronunciationDictionary
    input_source_sha256: str
    input_dictionary_sha256: str
    completed_windows: int
    planned_windows: int
    diagnostics: list[str]
    source_fountain: str | None = Field(default=None, max_length=8_000_000)


class PronunciationCancelled(Exception):
    pass


def dictionary_digest(dictionary):
    return sha256(
        json.dumps(
            dictionary.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()


class PronunciationGenerationService:
    def __init__(self, analyzer):
        self.analyzer = analyzer

    def generate(
        self,
        source_fountain,
        dictionary,
        *,
        on_progress=None,
        processing_deadline=None,
        should_cancel=None,
        max_source_bytes=None,
        source_language: SourceLanguage | None = None,
    ):
        def check():
            if should_cancel and should_cancel():
                raise PronunciationCancelled()

        check()
        parsed = FountainParser.parse(source_fountain)
        lang = speech_language_code(source_language)

        windows, current, size, bindings = [], [], 0, {}
        for u in parsed.all_utterances():
            for a, b in ordinary_ranges(u):
                for start in range(a, b, 12000):
                    text = u.text[start : min(b, start + 12000)]
                    if not text.strip():
                        continue
                    if current and size + len(text) > 12000:
                        windows.append(current)
                        current, size = [], 0
                    key = str(len(bindings))
                    bindings[key] = (u, start, text)
                    current.append({"fragment_id": key, "text": text, "language_code": lang})
                    size += len(text)
        if current:
            windows.append(current)
        entries = list(dictionary.entries)
        diagnostics, completed = [], 0
        generated_candidates = []
        output_source = source_fountain
        received_candidates = 0
        initial_entry_ids = {e.id for e in entries}
        if len(windows) > 128:
            diagnostics.append("window_limit")
        else:
            for index, fragments in enumerate(windows):
                check()
                if processing_deadline is not None and monotonic() >= processing_deadline:
                    diagnostics.append("deadline")
                    break
                if len(generated_candidates) >= 500:
                    diagnostics.append("entry_limit")
                    break
                reason, candidate_count = "response", None
                try:
                    response = self.analyzer.extract_pronunciation_candidates(
                        fragments, deadline=processing_deadline, ensure_not_cancelled=check
                    )
                    check()
                    reason = "candidate_schema"
                    window = CandidateWindow.model_validate(response)
                    candidates = window.candidates
                    candidate_count = len(candidates) + window.rejected_candidates
                    received_candidates += candidate_count
                    validated = []
                    allowed = {f["fragment_id"] for f in fragments}
                    for c in candidates:
                        reason = "unknown_fragment"
                        if c.fragment_id not in allowed:
                            raise ValueError("unknown_fragment")
                        u, start, text = bindings[c.fragment_id]
                        reason = "invalid_slice"
                        if c.start >= c.end or text[c.start : c.end] != c.surface or c.end > len(text):
                            raise ValueError("invalid_slice")
                        reason = "entry_schema"
                        entry = PronunciationEntry.model_validate(
                            {
                                "id": str(uuid4()),
                                "surface": c.surface,
                                "reading": c.reading,
                                "language_code": "ja-JP" if c.reading_format == "kana" else "en-US",
                                "reading_format": c.reading_format,
                            }
                        )
                        validated.append(
                            AnchoredCandidate(
                                entry=entry,
                                scene_number=u.scene_number,
                                utterance_index=u.utterance_index,
                                utterance_sha256=sha256(u.text.encode()).hexdigest(),
                                start=start + c.start,
                                end=start + c.end,
                            )
                        )
                    # Validate the entire window before accepting any of its entries.
                    reason = "window_dictionary"
                    anchors = [
                        (c.entry.language_code, c.entry.surface, c.scene_number, c.utterance_index, c.start, c.end)
                        for c in validated
                    ]
                    if len(set(anchors)) != len(anchors):
                        raise ValueError("duplicate_candidate_anchor")
                    room = 500 - len(generated_candidates)
                    if len(validated) > room:
                        diagnostics.append("entry_limit")
                        validated = validated[:room]
                    generated_candidates.extend(validated)
                    reason = "merge"
                    if window.rejected_candidates:
                        diagnostics.append("candidate_anchor_rejected")
                        logger.warning(
                            "Pronunciation dictionary candidates rejected window=%s planned_windows=%s "
                            "reason=candidate_anchor_rejected candidate_count=%s rejected_candidates=%s",
                            index + 1,
                            len(windows),
                            candidate_count,
                            window.rejected_candidates,
                        )
                    if validated or not window.rejected_candidates:
                        completed += 1
                except PronunciationCancelled:
                    raise
                except Exception as exc:
                    if not completed and gemini_task_error(exc):
                        raise
                    diagnostics.append("window_failed")
                    # Log only fixed stages and counts; exceptions can contain manuscript/readings.
                    logger.warning(
                        "Pronunciation dictionary window rejected window=%s planned_windows=%s "
                        "reason=%s candidate_count=%s error_kind=%s",
                        index + 1,
                        len(windows),
                        reason,
                        candidate_count,
                        "invalid_data" if isinstance(exc, ValueError) else "unexpected",
                    )
                if on_progress:
                    on_progress(index + 1, len(windows))
        check()
        if completed or not windows:
            from narravant.services.pronunciation_draft import build_pronunciation_draft

            try:
                entries, output_source, draft_diagnostics = build_pronunciation_draft(
                    source_fountain, parsed, dictionary, generated_candidates, check
                )
                if len(output_source) > 8_000_000 or (
                    max_source_bytes is not None and len(output_source.encode()) > max_source_bytes
                ):
                    raise ValueError("annotation_size_limit")
                if output_source != source_fountain:
                    FountainParser.parse(output_source)
                PronunciationDictionary(entries=entries)
                diagnostics.extend(draft_diagnostics)
            except ValueError:
                entries, output_source, completed = list(dictionary.entries), source_fountain, 0
                diagnostics.append("annotation_failed")
        check()
        state = "completed" if not diagnostics else "partial" if completed else "failed"
        logger.info(
            "Pronunciation dictionary generation completed state=%s completed_windows=%s planned_windows=%s "
            "received_candidates=%s added_entries=%s diagnostics=%s",
            state,
            completed,
            len(windows),
            received_candidates,
            sum(e.id not in initial_entry_ids for e in entries),
            ",".join(dict.fromkeys(diagnostics)) or "none",
        )
        updated = dictionary.model_copy(update={"entries": entries, "initialization": state}, deep=True)
        return PronunciationGenerationResult(
            dictionary=updated,
            source_fountain=output_source,
            input_source_sha256=sha256(source_fountain.encode()).hexdigest(),
            input_dictionary_sha256=dictionary_digest(dictionary),
            completed_windows=completed,
            planned_windows=len(windows),
            diagnostics=diagnostics,
        )
