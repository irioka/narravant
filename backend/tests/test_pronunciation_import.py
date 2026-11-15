"""Synthetic Import coverage for the automatic initial reading dictionary."""

import json
from copy import deepcopy

import pytest

from narravant.core.fountain import FountainParser
from narravant.services.ingestion import draft_response, validate_import
from test_import_api import FakeDocumentAnalyzer, _native_bytes, _service


class ReadingAnalyzer(FakeDocumentAnalyzer):
    def __init__(self, *, fail=False, cancel=None):
        super().__init__()
        self.fountain = "Title: Synthetic\n\n.INT\n\n東海林さんがAPIを確認した。"
        self.reading_calls = []
        self.fail = fail
        self.cancel = cancel
        self.import_deadline = None

    def analyze(self, *args, **kwargs):
        self.import_deadline = kwargs["processing_deadline"]
        return super().analyze(*args, **kwargs)

    def extract_pronunciation_candidates(self, fragments, *, deadline, ensure_not_cancelled):
        self.reading_calls.append(deepcopy(fragments))
        assert deadline == self.import_deadline
        if self.cancel:
            self.cancel()
        ensure_not_cancelled()
        if self.fail:
            raise ValueError("PRIVATE_PROVIDER_DETAIL")
        first = fragments[0]
        return {
            "candidates": [
                {
                    "fragment_id": first["fragment_id"],
                    "start": 0,
                    "end": 3,
                    "surface": first["text"][:3],
                    "reading": None,
                    "reading_format": "kana",
                }
            ]
        }


def run_import(service, body=None, *, filename="synthetic.fountain"):
    content = body or "Title: Original\n\n.INT\n\n元の合成原稿です。".encode()
    imported = validate_import(
        filename, content, 1024 * 1024, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.70
    )
    task = service.start("owner-1", imported)
    service.run(task, content)
    return task


def test_initial_dictionary_uses_final_reviewed_fountain_once_and_stays_ephemeral():
    service, repo, storage, tasks = _service()
    analyzer = ReadingAnalyzer()
    service.analyzer = analyzer
    final_source = analyzer.fountain.replace("東海林", "一ノ瀬")

    class Reviewer:
        def review_performance(self, fountain, analysis, **kwargs):
            assert fountain == analyzer.fountain
            return final_source

    service.performance_reviewer = Reviewer()
    task = run_import(service)
    draft = service.drafts.get(task)
    assert draft is not None
    dictionary = draft_response(draft).pronunciation_dictionary
    assert dictionary.initialization == "completed"
    assert len(analyzer.reading_calls) == 1
    assert analyzer.reading_calls[0][0]["text"] == "一ノ瀬さんがAPIを確認した。"
    entry = dictionary.entries[0]
    assert entry.surface == "一ノ瀬" and entry.reading is None
    assert entry.scope.type == "document"
    preserved_source = draft.structured["source_fountain"]
    assert [u.text for u in FountainParser.parse(preserved_source).all_utterances()] == [
        u.text for u in FountainParser.parse(final_source).all_utterances()
    ]
    assert tasks.repository.get(task)["status"] == "completed"
    assert repo.list_documents(limit=10, offset=0)[1] == 0 and not storage._objects
    persisted = tasks.repository.events_after(task, 0)
    assert any(json.loads(e["payload_json"]).get("phase") == "pronunciation_dictionary" for e in persisted)
    assert "一ノ瀬" not in json.dumps(persisted, ensure_ascii=False)
    assert "reading" not in analyzer.reading_calls[0][0]
    document_id, version_id, _ = service.save(task, "owner-1")
    saved, _ = storage.read_structured_script(document_id, version_id)
    assert saved["pronunciation_dictionary"] == dictionary.model_dump(mode="json")
    assert saved["source_fountain"] == preserved_source and len(analyzer.reading_calls) == 1


@pytest.mark.parametrize("unexpected", [False, True])
def test_dictionary_failure_keeps_successful_import_body_and_off_state(monkeypatch, caplog, unexpected):
    service, _, _, tasks = _service()
    analyzer = ReadingAnalyzer(fail=True)
    service.analyzer = analyzer
    if unexpected:

        def fail(*args, **kwargs):
            raise RuntimeError("PRIVATE_PROVIDER_DETAIL")

        monkeypatch.setattr("narravant.services.pronunciation_generation.PronunciationGenerationService.generate", fail)
    task = run_import(service)
    draft = service.drafts.get(task)
    assert draft is not None
    dictionary = draft_response(draft).pronunciation_dictionary
    assert dictionary.initialization == "failed" and not dictionary.entries
    assert [u.text for u in FountainParser.parse(draft.structured["source_fountain"]).all_utterances()] == [
        u.text for u in FountainParser.parse(analyzer.fountain).all_utterances()
    ]
    assert tasks.repository.get(task)["status"] == "completed"
    assert "PRIVATE_PROVIDER_DETAIL" not in caplog.text


def test_expired_shared_deadline_skips_reading_provider_without_losing_import(monkeypatch):
    service, _, _, tasks = _service()
    analyzer = ReadingAnalyzer()
    service.analyzer = analyzer

    class Reviewer:
        def review_performance(self, fountain, analysis, **kwargs):
            monkeypatch.setattr("narravant.services.pronunciation_generation.monotonic", lambda: kwargs["deadline"] + 1)
            return fountain

    service.performance_reviewer = Reviewer()
    task = run_import(service)
    draft = service.drafts.get(task)
    assert draft is not None and not analyzer.reading_calls
    assert draft_response(draft).pronunciation_dictionary.initialization == "failed"
    assert tasks.repository.get(task)["status"] == "completed"


def test_cancel_during_dictionary_generation_cancels_import_without_result():
    service, repo, storage, tasks = _service()
    analyzer = ReadingAnalyzer()
    service.analyzer = analyzer
    content = "Title: Original\n\n.INT\n\n元の合成原稿です。".encode()
    imported = validate_import(
        "synthetic.fountain", content, 1024 * 1024, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.70
    )
    task = service.start("owner-1", imported)
    analyzer.cancel = lambda: tasks.request_cancel(task)
    service.run(task, content)
    assert len(analyzer.reading_calls) == 1
    assert tasks.repository.get(task)["status"] == "cancelled"
    assert service.drafts.get(task) is None and not tasks.ephemeral_events.has(task)
    assert repo.list_documents(limit=10, offset=0)[1] == 0 and not storage._objects
    terminal = [
        e.event_type for e in tasks.events_after(task, 0) if e.event_type in {"completed", "error", "cancelled"}
    ]
    assert terminal == ["cancelled"]


@pytest.mark.parametrize("version", [1, 2])
def test_native_import_never_calls_reading_provider_and_preserves_existing_dictionary(version):
    service, _, _, tasks = _service()
    reading_calls = []

    def forbidden(*args, **kwargs):
        reading_calls.append(True)
        raise AssertionError("Native import must not generate reading suggestions")

    service.analyzer.extract_pronunciation_candidates = forbidden
    raw = json.loads(_native_bytes())
    expected = {"schema_version": 1, "initialization": "completed", "entries": []}
    if version == 2:
        raw["format_version"] = 2
        raw["document"]["pronunciation_dictionary"] = expected
    task = run_import(service, json.dumps(raw).encode(), filename="synthetic.json")
    draft = service.drafts.get(task)
    assert draft is not None and tasks.repository.get(task)["status"] == "completed"
    assert not reading_calls
    dictionary = draft_response(draft).pronunciation_dictionary
    assert dictionary.model_dump(mode="json") == (
        expected if version == 2 else {**expected, "initialization": "not_started"}
    )


def test_partial_reading_results_remain_with_successful_import():
    service, _, _, tasks = _service()

    class PartialAnalyzer(ReadingAnalyzer):
        def extract_pronunciation_candidates(self, fragments, **kwargs):
            if self.reading_calls:
                self.reading_calls.append(deepcopy(fragments))
                raise ValueError("PRIVATE_SECOND_WINDOW_FAILURE")
            return super().extract_pronunciation_candidates(fragments, **kwargs)

    analyzer = PartialAnalyzer()
    analyzer.fountain = "Title: Synthetic\n\n.INT\n\n" + "東海林さん。" + "あ" * 11994 + "東海林さん。"
    service.analyzer = analyzer
    task = run_import(service)
    draft = service.drafts.get(task)
    assert draft is not None and tasks.repository.get(task)["status"] == "completed"
    dictionary = draft_response(draft).pronunciation_dictionary
    assert dictionary.initialization == "partial" and len(dictionary.entries) == 1
    assert len(analyzer.reading_calls) == 2


def test_cancel_after_reading_result_before_draft_publication_still_wins(monkeypatch):
    from narravant.services.pronunciation_generation import PronunciationGenerationService

    service, _, storage, tasks = _service()
    service.analyzer = ReadingAnalyzer()
    original = PronunciationGenerationService.generate

    def cancel_after_result(generator, *args, **kwargs):
        result = original(generator, *args, **kwargs)
        running_task = task_id[0]
        tasks.request_cancel(running_task)
        return result

    monkeypatch.setattr(PronunciationGenerationService, "generate", cancel_after_result)
    content = "Title: Original\n\n.INT\n\n元の合成原稿です。".encode()
    imported = validate_import(
        "synthetic.fountain", content, 1024 * 1024, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.70
    )
    task_id = [service.start("owner-1", imported)]
    service.run(task_id[0], content)
    assert tasks.repository.get(task_id[0])["status"] == "cancelled"
    assert service.drafts.get(task_id[0]) is None
    assert not tasks.ephemeral_events.has(task_id[0]) and not storage._objects


def test_import_applies_and_saves_source_annotations_with_common_dictionary_atomically():
    from test_pronunciation_generation import RepeatedWordAnalyzer

    service, _, storage, tasks = _service()
    analyzer = ReadingAnalyzer()
    analyzer.fountain = "Title: Synthetic\n\n.INT\n\n人気の店と人気の歌手、人気のない道。"
    analyzer.extract_pronunciation_candidates = RepeatedWordAnalyzer().extract_pronunciation_candidates
    service.analyzer = analyzer
    task = run_import(service)
    draft = service.drafts.get(task)
    result = draft_response(draft)
    assert result.source_fountain.endswith("人気の店と人気の歌手、{{人気|ひとけ}}のない道。")
    assert [(e.scope.type, e.reading) for e in result.pronunciation_dictionary.entries] == [("document", "にんき")]
    assert "{{人気|ひとけ}}" in json.dumps(draft.structured["scenes"], ensure_ascii=False)
    assert "{{人気" not in json.dumps(tasks.repository.events_after(task, 0), ensure_ascii=False)
    document_id, version_id, _ = service.save(task, "owner-1")
    saved, _ = storage.read_structured_script(document_id, version_id)
    assert saved["source_fountain"] == result.source_fountain
    assert saved["pronunciation_dictionary"] == result.pronunciation_dictionary.model_dump(mode="json")


def test_import_keeps_source_and_scenes_if_annotation_reparse_fails(monkeypatch):
    from test_pronunciation_generation import RepeatedWordAnalyzer

    service, _, _, _ = _service()
    analyzer = ReadingAnalyzer()
    text = "人気の店と人気の歌手、人気のない道。"
    analyzer.fountain = "Title: Synthetic\n\n.INT\n\n" + text
    analyzer.extract_pronunciation_candidates = RepeatedWordAnalyzer().extract_pronunciation_candidates
    service.analyzer = analyzer
    original_parse = FountainParser.parse

    def reject_generated_annotations(source):
        if "{{人気" in source:
            raise ValueError("synthetic reparse failure")
        return original_parse(source)

    monkeypatch.setattr(FountainParser, "parse", reject_generated_annotations)
    draft = service.drafts.get(run_import(service))
    result = draft_response(draft)
    assert result.source_fountain.endswith(text)
    assert "{{人気" not in json.dumps(draft.structured["scenes"], ensure_ascii=False)
    assert not result.pronunciation_dictionary.entries
    assert result.pronunciation_dictionary.initialization == "failed"
