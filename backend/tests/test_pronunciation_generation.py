import json
from time import monotonic

import pytest

from narravant.domain.pronunciation import PronunciationDictionary
from narravant.services.pronunciation_generation import PronunciationCancelled, PronunciationGenerationService

SOURCE = "Title: T\n\n.INT\n\n東海林さんがAPIを確認した。"


class Analyzer:
    def __init__(self, fail=False):
        self.inputs = []
        self.fail = fail

    def extract_pronunciation_candidates(self, fragments, **kwargs):
        self.inputs.append(json.dumps(fragments, ensure_ascii=False))
        if self.fail:
            raise ValueError("synthetic private source error")
        return {
            "candidates": [
                {
                    "fragment_id": "0",
                    "start": 0,
                    "end": 3,
                    "surface": "東海林",
                    "reading": None,
                    "reading_format": "kana",
                }
            ]
        }


def test_generation_null_reading_original_anchor_and_no_oracle_input():
    analyzer = Analyzer()
    result = PronunciationGenerationService(analyzer).generate(
        SOURCE, PronunciationDictionary(), processing_deadline=monotonic() + 10
    )
    e = result.dictionary.entries[0]
    assert e.reading is None and e.scope.type == "document"
    assert result.dictionary.initialization == "completed"
    assert "reading" not in json.loads(analyzer.inputs[0])[0]
    assert "しょうじ" not in analyzer.inputs[0]


def test_invalid_window_is_discarded_and_failure_does_not_expose_exception():
    result = PronunciationGenerationService(Analyzer(fail=True)).generate(
        SOURCE, PronunciationDictionary(), processing_deadline=monotonic() + 10
    )
    assert result.dictionary.initialization == "failed"
    assert not result.dictionary.entries
    assert "private" not in result.model_dump_json()


def test_cancel_and_window_budget_do_not_call_provider():
    a = Analyzer()
    with pytest.raises(PronunciationCancelled):
        PronunciationGenerationService(a).generate(SOURCE, PronunciationDictionary(), should_cancel=lambda: True)
    result = PronunciationGenerationService(a).generate(
        "Title: T\n\n.INT\n\n" + "あ" * (12000 * 128 + 1), PronunciationDictionary()
    )
    assert result.dictionary.initialization == "failed" and not a.inputs


@pytest.mark.parametrize(
    "change",
    [
        {"start": True},
        {"start": 1},
        {"end": 999},
        {"fragment_id": "invented"},
        {"reading": "Showji"},
        {"reading": "しょうじ", "extra": "private"},
    ],
)
def test_invalid_candidates_discard_whole_window(change):
    class Invalid(Analyzer):
        def extract_pronunciation_candidates(self, fragments, **kwargs):
            response = super().extract_pronunciation_candidates(fragments, **kwargs)
            response["candidates"][0].update(change)
            return response

    result = PronunciationGenerationService(Invalid()).generate(SOURCE, PronunciationDictionary())
    assert result.dictionary.initialization == "failed"
    assert not result.dictionary.entries and result.diagnostics == ["window_failed"]


def test_existing_user_and_null_entries_are_not_overwritten():
    from test_pronunciation_dictionary import dictionary

    v = dictionary()
    d = PronunciationDictionary.model_validate(v)
    result = PronunciationGenerationService(Analyzer()).generate(SOURCE, d)
    assert result.dictionary.entries == d.entries
    assert result.dictionary.initialization == "completed"


def test_deadline_expired_does_not_call_provider():
    analyzer = Analyzer()
    result = PronunciationGenerationService(analyzer).generate(
        SOURCE, PronunciationDictionary(), processing_deadline=monotonic() - 1
    )
    assert result.diagnostics == ["deadline"] and not analyzer.inputs


@pytest.mark.parametrize("finish", [("MAX_TOKENS",), (), ("STOP", "SAFETY")])
def test_vertex_incomplete_json_is_never_accepted(finish):
    from narravant.services.vertex_analysis import CollectedStream, VertexDocumentAnalyzer

    analyzer = VertexDocumentAnalyzer.__new__(VertexDocumentAnalyzer)
    analyzer.minimum_output_tokens = 1
    requests = []

    def collect(**kwargs):
        requests.append(kwargs)
        return CollectedStream('{"candidates":[]}', 17, finish)

    analyzer._collect_stream_text = collect
    with pytest.raises(ValueError, match="incomplete_window"):
        analyzer.extract_pronunciation_candidates([{"fragment_id": "0", "text": "Synthetic", "language_code": "en-US"}])
    assert len(requests) == 1 and requests[0]["max_output_tokens"] == 32768


def test_vertex_model_minimum_above_32768_expands_pronunciation_output_budget():
    from narravant.services.vertex_analysis import CollectedStream, VertexDocumentAnalyzer

    analyzer = VertexDocumentAnalyzer.__new__(VertexDocumentAnalyzer)
    analyzer.minimum_output_tokens = 40960
    analyzer.max_output_tokens = 65536
    analyzer.thinking_level = "MEDIUM"
    analyzer.safety_threshold = "BLOCK_NONE"
    request_configs = []

    def collect(**kwargs):
        assert kwargs["max_output_tokens"] == 32768
        request_configs.append(
            analyzer._request_config(
                kwargs["config"],
                max_output_tokens=kwargs["max_output_tokens"],
                operation=kwargs["operation"],
            )
        )
        return CollectedStream('{"candidates":[]}', 17, ("STOP",))

    analyzer._collect_stream_text = collect
    assert analyzer.extract_pronunciation_candidates([]) == {"candidates": []}
    assert len(request_configs) == 1
    assert request_configs[0]["max_output_tokens"] == 40960


def test_pronunciation_uses_json_mode_and_validates_schema_locally():
    from narravant.services.pronunciation_generation import CandidateProposalWindow, CandidateWindow
    from narravant.services.vertex_analysis import CollectedStream, VertexDocumentAnalyzer

    analyzer = VertexDocumentAnalyzer.__new__(VertexDocumentAnalyzer)
    analyzer.minimum_output_tokens = 1
    requests = []

    def collect(**kwargs):
        requests.append(kwargs)
        return CollectedStream('{"candidates":[]}', 17, ("STOP",))

    analyzer._collect_stream_text = collect
    assert analyzer.extract_pronunciation_candidates([]) == {"candidates": []}
    assert requests[0]["config"] == {"response_mime_type": "application/json"}
    supplied = json.loads(requests[0]["contents"].rsplit("\nOUTPUT JSON SCHEMA:\n", 1)[1])
    local = CandidateProposalWindow.model_json_schema()
    assert supplied == local
    assert local["properties"]["candidates"]["maxItems"] == 500
    candidate = {
        "fragment_id": "0",
        "start": 0,
        "end": 3,
        "surface": "API",
        "reading": "A P I",
        "reading_format": "letter_spelling",
    }
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        CandidateWindow.model_validate({"candidates": [candidate] * 501})
    with pytest.raises(ValidationError):
        CandidateWindow.model_validate({"candidates": [{**candidate, "start": -1}]})


def test_schema_complexity_diagnostic_does_not_log_private_error_text():
    from google.genai.errors import ClientError

    from narravant.services.vertex_analysis import safe_vertex_error_metadata

    exc = ClientError(
        400,
        {
            "error": {
                "status": "INVALID_ARGUMENT",
                "message": "The constraint has too many states for serving. PRIVATE_SOURCE",
            }
        },
    )
    metadata = safe_vertex_error_metadata(exc)
    assert metadata.reason == "schema_complexity"
    assert "PRIVATE_SOURCE" not in repr(metadata)


def test_real_sdk_sends_json_mode_without_provider_schema_or_real_network():
    from time import monotonic

    import httpx
    from google import genai

    from narravant.services.vertex_analysis import VertexDocumentAnalyzer

    requests = []

    def respond(request):
        body = json.loads(request.content)
        requests.append(body)
        config = body["generationConfig"]
        assert config["responseMimeType"] == "application/json"
        assert "responseSchema" not in config and "responseJsonSchema" not in config
        assert "OUTPUT JSON SCHEMA:" in body["contents"][0]["parts"][0]["text"]
        data = {
            "candidates": [
                {"content": {"role": "model", "parts": [{"text": '{"candidates":[]}'}]}, "finishReason": "STOP"}
            ]
        }
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, text="data: " + json.dumps(data) + "\n\n"
        )

    analyzer = VertexDocumentAnalyzer.__new__(VertexDocumentAnalyzer)
    analyzer.minimum_output_tokens = 1
    analyzer.max_output_tokens = 4096
    analyzer.generation_max_attempts = 1
    analyzer.safety_threshold = "BLOCK_NONE"
    analyzer.thinking_level = "LOW"
    analyzer.model = "synthetic-model"
    analyzer.connection_timeout_seconds = 3
    analyzer.chunk_timeout_seconds = 3
    analyzer.retry_backoff_seconds = 0
    analyzer._create_client = lambda: genai.Client(
        api_key="synthetic",
        vertexai=False,
        http_options={
            "base_url": "https://example.invalid",
            "async_client_args": {"transport": httpx.MockTransport(respond)},
            "retry_options": {"attempts": 1},
        },
    )
    result = analyzer.extract_pronunciation_candidates(
        [{"fragment_id": "0", "text": "Synthetic.", "language_code": "en-US"}], deadline=monotonic() + 5
    )
    assert result == {"candidates": []} and len(requests) == 1


@pytest.mark.parametrize(
    "fault, expected_reason",
    [
        ("response", "response"),
        ("candidate_schema", "candidate_schema"),
        ("unknown_fragment", "unknown_fragment"),
        ("invalid_slice", "invalid_slice"),
        ("entry_schema", "entry_schema"),
        ("window_dictionary", "window_dictionary"),
    ],
)
def test_rejected_window_logs_only_safe_stage_and_counts(fault, expected_reason, caplog):
    class Invalid(Analyzer):
        def extract_pronunciation_candidates(self, fragments, **kwargs):
            if fault == "response":
                raise ValueError("SYNTHETIC_PRIVATE_RESPONSE")
            response = super().extract_pronunciation_candidates(fragments, **kwargs)
            candidate = response["candidates"][0]
            if fault == "candidate_schema":
                candidate["extra"] = "SYNTHETIC_PRIVATE_RESPONSE"
            elif fault == "unknown_fragment":
                candidate["fragment_id"] = "SYNTHETIC_PRIVATE_FRAGMENT"
            elif fault == "invalid_slice":
                candidate["start"] = 1
            elif fault == "entry_schema":
                candidate["reading"] = "SYNTHETIC_PRIVATE_READING"
            elif fault == "window_dictionary":
                response["candidates"].append(dict(candidate))
            return response

    with caplog.at_level("INFO", logger="narravant.services.pronunciation_generation"):
        result = PronunciationGenerationService(Invalid()).generate(SOURCE, PronunciationDictionary())
    assert result.dictionary.initialization == "failed"
    assert result.diagnostics == ["window_failed"] and not result.dictionary.entries
    assert f"reason={expected_reason}" in caplog.text
    assert "window=1 planned_windows=1" in caplog.text
    assert "state=failed completed_windows=0 planned_windows=1" in caplog.text
    assert "SYNTHETIC_PRIVATE" not in caplog.text and "東海林" not in caplog.text


def test_empty_candidates_are_success_and_log_no_candidates_distinctly(caplog):
    class Empty(Analyzer):
        def extract_pronunciation_candidates(self, fragments, **kwargs):
            return {"candidates": []}

    with caplog.at_level("INFO", logger="narravant.services.pronunciation_generation"):
        result = PronunciationGenerationService(Empty()).generate(SOURCE, PronunciationDictionary())
    assert result.dictionary.initialization == "completed"
    assert not result.dictionary.entries and not result.diagnostics
    assert "state=completed completed_windows=1 planned_windows=1" in caplog.text
    assert "received_candidates=0 added_entries=0" in caplog.text
    assert "window rejected" not in caplog.text


def test_quote_proposals_resolve_repeated_words_and_emoji_without_model_offsets():
    from narravant.services.vertex_analysis import CollectedStream, VertexDocumentAnalyzer

    analyzer = VertexDocumentAnalyzer.__new__(VertexDocumentAnalyzer)
    analyzer.minimum_output_tokens = 1
    text = "😀人気の店と人気のない道。"
    proposals = {
        "candidates": [
            {
                "fragment_id": "0",
                "surface": "人気",
                "context": "人気の店",
                "reading": "にんき",
            },
            {
                "fragment_id": "0",
                "surface": "人気",
                "context": "人気のない道",
                "reading": "ひとけ",
            },
        ]
    }
    calls = []

    def collect(**kwargs):
        calls.append(kwargs)
        return CollectedStream(json.dumps(proposals), 1, ("STOP",))

    analyzer._collect_stream_text = collect
    result = analyzer.extract_pronunciation_candidates([{"fragment_id": "0", "text": text, "language_code": "ja-JP"}])
    assert [(c["start"], c["end"]) for c in result["candidates"]] == [(1, 3), (6, 8)]
    assert len(calls) == 1 and calls[0]["max_output_tokens"] == 32768
    schema = json.loads(calls[0]["contents"].rsplit("\nOUTPUT JSON SCHEMA:\n", 1)[1])
    assert "start" not in schema["$defs"]["CandidateProposal"]["properties"]


@pytest.mark.parametrize("context", ["人気", "人気の店", "架空の人気", "人気の店と人気の店"])
def test_ambiguous_or_changed_quotes_are_unapplied_instead_of_relocated(context):
    from narravant.services.vertex_analysis import CollectedStream, VertexDocumentAnalyzer

    analyzer = VertexDocumentAnalyzer.__new__(VertexDocumentAnalyzer)
    analyzer.minimum_output_tokens = 1
    proposals = {"candidates": [{"fragment_id": "0", "surface": "人気", "context": context, "reading": "にんき"}]}
    analyzer._collect_stream_text = lambda **kw: CollectedStream(json.dumps(proposals), 1, ("STOP",))
    result = analyzer.extract_pronunciation_candidates(
        [{"fragment_id": "0", "text": "人気の店と人気の店", "language_code": "ja-JP"}]
    )
    assert result["candidates"] == [] and result["rejected_candidates"] == 1


@pytest.mark.parametrize("all_rejected", [False, True])
def test_rejected_anchors_are_partial_or_failed_without_losing_existing_dictionary(all_rejected, caplog):
    from test_pronunciation_dictionary import dictionary

    existing = PronunciationDictionary.model_validate(dictionary())

    class Partial(Analyzer):
        def extract_pronunciation_candidates(self, fragments, **kwargs):
            response = super().extract_pronunciation_candidates(fragments, **kwargs)
            response["rejected_candidates"] = 1
            if all_rejected:
                response["candidates"] = []
            return response

    with caplog.at_level("INFO", logger="narravant.services.pronunciation_generation"):
        result = PronunciationGenerationService(Partial()).generate(SOURCE, existing)
    assert result.dictionary.entries == existing.entries
    assert result.dictionary.initialization == ("failed" if all_rejected else "partial")
    assert result.diagnostics == ["candidate_anchor_rejected"]
    assert "SYNTHETIC_PRIVATE" not in caplog.text and "東海林" not in caplog.text


def test_quote_proposals_keep_valid_candidates_when_another_quote_is_ambiguous():
    from narravant.services.vertex_analysis import CollectedStream, VertexDocumentAnalyzer

    analyzer = VertexDocumentAnalyzer.__new__(VertexDocumentAnalyzer)
    analyzer.minimum_output_tokens = 1
    proposals = {
        "candidates": [
            {
                "fragment_id": "0",
                "surface": "東海林",
                "context": "東海林さん",
                "reading": None,
            },
            {"fragment_id": "0", "surface": "人気", "context": "人気", "reading": "にんき"},
        ]
    }
    analyzer._collect_stream_text = lambda **kw: CollectedStream(json.dumps(proposals), 1, ("STOP",))

    class Quoted:
        def extract_pronunciation_candidates(self, fragments, **kwargs):
            return analyzer.extract_pronunciation_candidates(fragments, **kwargs)

    text = "Title: T\n\n.INT\n\n東海林さんと人気の店、人気の歌手。"
    result = PronunciationGenerationService(Quoted()).generate(text, PronunciationDictionary())
    assert result.dictionary.initialization == "partial"
    assert [(e.surface, e.reading) for e in result.dictionary.entries] == [("東海林", None)]
    assert result.dictionary.entries[0].scope.type == "document"
    assert result.source_fountain == text


def test_quotes_never_choose_overlapping_or_unknown_matches_and_preserve_canonical_limits():
    from pydantic import ValidationError

    from narravant.services.pronunciation_generation import (
        CandidateProposalWindow,
        CandidateWindow,
        anchor_candidate_proposals,
    )

    candidate = {
        "fragment_id": "0",
        "surface": "aa",
        "context": "aaa",
        "reading": "ah",
    }
    proposals = CandidateProposalWindow.model_validate(
        {"candidates": [candidate, {**candidate, "fragment_id": "unknown"}]}
    )
    result = anchor_candidate_proposals([{"fragment_id": "0", "text": "aaa"}], proposals)
    assert result == {"candidates": [], "rejected_candidates": 2}
    with pytest.raises(ValidationError):
        CandidateProposalWindow.model_validate({"candidates": [{**candidate, "context": "a" * 241}]})
    with pytest.raises(ValidationError):
        CandidateProposalWindow.model_validate({"candidates": [candidate] * 501})
    with pytest.raises(ValidationError):
        CandidateWindow.model_validate({"candidates": [], "rejected_candidates": True})


def test_quote_anchoring_keeps_global_offsets_across_windows_and_mixed_pronunciation_languages():
    from narravant.services.pronunciation_generation import CandidateProposalWindow, anchor_candidate_proposals

    class Quoted:
        def __init__(self):
            self.calls = 0

        def extract_pronunciation_candidates(self, fragments, **kwargs):
            self.calls += 1
            proposals = []
            for fragment in fragments:
                if "API" in fragment["text"]:
                    proposals.append(
                        {
                            "fragment_id": fragment["fragment_id"],
                            "surface": "API",
                            "context": "APIを",
                            "reading": "A P I",
                        }
                    )
            return anchor_candidate_proposals(
                fragments, CandidateProposalWindow.model_validate({"candidates": proposals})
            )

    analyzer = Quoted()
    text = "あ" * 12001 + "APIを確認した。"
    result = PronunciationGenerationService(analyzer).generate("Title: T\n\n.INT\n\n" + text, PronunciationDictionary())
    assert result.dictionary.initialization == "completed" and analyzer.calls == 2
    entry = result.dictionary.entries[0]
    assert entry.scope.type == "document"
    assert result.source_fountain.endswith("APIを確認した。")
    assert entry.language_code == "en-US" and entry.reading == "A P I"
    assert entry.surface == "API"


class RepeatedWordAnalyzer:
    def __init__(self, *, omit_last=False, fail=False):
        self.calls = 0
        self.omit_last = omit_last
        self.fail = fail

    def extract_pronunciation_candidates(self, fragments, **kwargs):
        import re

        self.calls += 1
        if self.fail:
            raise ValueError("synthetic failure")
        candidates = []
        for fragment in fragments:
            for match in re.finditer("人気", fragment["text"]):
                after = fragment["text"][match.end() :]
                reading = None if after.startswith("らしい") else "ひとけ" if after.startswith("のない") else "にんき"
                candidates.append(
                    {
                        "fragment_id": fragment["fragment_id"],
                        "surface": "人気",
                        "start": match.start(),
                        "end": match.end(),
                        "reading": reading,
                        "reading_format": "kana",
                    }
                )
        return {"candidates": candidates[:-1] if self.omit_last else candidates}


@pytest.mark.parametrize(
    "text, expected",
    [
        ("人気の店、人気の店。", [("document", "にんき")]),
        ("人気の店、人気の店、人気のない道。", [("document", "にんき")]),
        (
            "人気の店、人気の店、人気のない道、人気らしい。",
            [("document", "にんき")],
        ),
        ("人気の店、人気のない道。", [("document", None)]),
        ("不人気の店、不人気の店、不人気の店。", []),
    ],
)
def test_ai_common_pronunciation_uses_the_unique_most_frequent_reading(text, expected):
    analyzer = RepeatedWordAnalyzer()
    result = PronunciationGenerationService(analyzer).generate("Title: T\n\n.INT\n\n" + text, PronunciationDictionary())
    assert [(e.scope.type, e.reading) for e in result.dictionary.entries] == expected
    assert result.dictionary.initialization == "completed" and analyzer.calls == 1
    assert all(entry.scope.type == "document" for entry in result.dictionary.entries)


def test_uncovered_occurrences_are_not_generalized():
    text = "人気の店、人気の店、人気の店。"
    analyzer = RepeatedWordAnalyzer(omit_last=True)
    result = PronunciationGenerationService(analyzer).generate("Title: T\n\n.INT\n\n" + text, PronunciationDictionary())
    assert all(e.scope.type == "document" and e.reading is None for e in result.dictionary.entries)
    assert "{{人気|にんき}}" in result.source_fountain


def test_majority_is_computed_across_windows_without_extra_provider_calls():
    analyzer = RepeatedWordAnalyzer()
    source = "Title: T\n\n.INT\n\n人気の店。" + "あ" * 12000 + "人気の店。"
    result = PronunciationGenerationService(analyzer).generate(source, PronunciationDictionary())
    assert analyzer.calls == result.planned_windows == 2
    assert [(e.scope.type, e.reading) for e in result.dictionary.entries] == [("document", "にんき")]


@pytest.mark.parametrize("reading", ["にんき", "ひとけ", None])
def test_existing_dictionary_pronunciations_are_preserved_on_generation(reading):
    from test_pronunciation_dictionary import dictionary

    value = dictionary()
    value["entries"][0].update(surface="人気", reading=reading)
    existing = PronunciationDictionary.model_validate(value)
    before = existing.model_dump()
    source = "Title: T\n\n.INT\n\n人気の店、人気の店、人気のない道。"
    result = PronunciationGenerationService(RepeatedWordAnalyzer()).generate(source, existing)
    assert result.dictionary.entries == existing.entries
    assert result.source_fountain == source
    assert existing.model_dump() == before


def test_provider_proposals_have_no_format_label_and_infer_values_locally():
    from narravant.services.pronunciation_generation import CandidateProposalWindow, anchor_candidate_proposals

    cases = [
        ("ひとけ", "en-US", "kana"),
        ("A P I", "ja-JP", "letter_spelling"),
        ("A", "en-US", "letter_spelling"),
        ("NAS-uh", "ja-JP", "english_respelling"),
        ("Showji", "ja-JP", "english_respelling"),
        (None, "ja-JP", "kana"),
        (None, "en-US", "english_respelling"),
    ]
    fragments = [
        {"fragment_id": str(index), "text": "Check API.", "language_code": language}
        for index, (_, language, _) in enumerate(cases)
    ]
    proposals = [
        {"fragment_id": fragment["fragment_id"], "surface": "API", "context": "Check API.", "reading": reading}
        for fragment, (reading, _, _) in zip(fragments, cases, strict=True)
    ]
    schema = CandidateProposalWindow.model_json_schema()["$defs"]["CandidateProposal"]["properties"]
    assert "reading_format" not in schema and "language_code" not in schema
    parsed = CandidateProposalWindow.model_validate({"candidates": proposals})
    result = anchor_candidate_proposals(fragments, parsed)
    assert [
        (candidate["fragment_id"], candidate["reading"], candidate["reading_format"])
        for candidate in result["candidates"]
    ] == [(str(index), reading, expected) for index, (reading, _, expected) in enumerate(cases)]
    with pytest.raises(ValueError):
        CandidateProposalWindow.model_validate({"candidates": [{**proposals[0], "reading_format": "kana"}]})


@pytest.mark.parametrize("reading", ["kana:ひとけ", "letters:A P I", "respell:NAS-uh", "人け", "/næsə/", "-"])
def test_provider_pronunciation_value_rejects_prefixes_and_unsupported_characters(reading):
    from narravant.services.pronunciation_generation import CandidateProposalWindow, anchor_candidate_proposals

    proposals = CandidateProposalWindow.model_validate(
        {
            "candidates": [
                {
                    "fragment_id": "0",
                    "surface": "API",
                    "context": "API",
                    "reading": reading,
                }
            ]
        }
    )
    with pytest.raises(ValueError, match="invalid_pronunciation_value"):
        anchor_candidate_proposals([{"fragment_id": "0", "text": "API", "language_code": "en-US"}], proposals)


@pytest.mark.parametrize("language, code", [("ja", "ja-JP"), ("en", "en-US"), ("und", None), (None, None)])
def test_generation_passes_only_the_import_language_to_gemini(language, code):
    analyzer = Analyzer()
    PronunciationGenerationService(analyzer).generate(
        SOURCE, PronunciationDictionary(), source_language=language, processing_deadline=monotonic() + 10,
    )
    assert json.loads(analyzer.inputs[0])[0]["language_code"] == code
