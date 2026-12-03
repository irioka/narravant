import json
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks

from narravant.api import pronunciation as api
from narravant.api.dependencies import CurrentUser
from narravant.api.errors import ApiError
from narravant.db.database import TaskRepository
from narravant.services.ingestion import ImportDraftStore
from narravant.services.tasks import EphemeralTaskEvents, TaskManager
from test_documents_api import _context
from test_pronunciation_dictionary import dictionary
from test_pronunciation_generation import SOURCE, Analyzer

SETTINGS = SimpleNamespace(
    file_import_max_size_mb=1, gemini_processing_timeout_seconds=30, file_import_draft_ttl_seconds=60
)


@pytest.mark.asyncio
async def test_resolve_checks_owner_and_never_constructs_provider(monkeypatch):
    repo, _, owner = _context()
    monkeypatch.setattr(api, "get_document_analyzer", lambda *a: pytest.fail("provider constructed"))
    payload = api.DictionaryRequest(
        context={"type": "document", "document_id": "doc-1"},
        source_fountain=SOURCE,
        pronunciation_dictionary=dictionary(),
    )
    result = await api.resolve_dictionary(payload, owner, repo, ImportDraftStore(60), SETTINGS)
    assert "東海林" in result["utterances"][0]["text"] and not result["diagnostics"]
    assert result["utterances"][0]["source_spans"]
    with pytest.raises(ApiError) as err:
        await api.resolve_dictionary(
            payload, CurrentUser("other", "other@example.test"), repo, ImportDraftStore(60), SETTINGS
        )
    assert err.value.status_code == 404


@pytest.mark.asyncio
async def test_explicit_generation_private_ephemeral_result_and_cancel_cas(monkeypatch):
    repo, _, owner = _context()
    tasks = TaskManager(TaskRepository(repo.db), ephemeral_events=EphemeralTaskEvents())
    monkeypatch.setattr(api, "get_document_analyzer", lambda *a: Analyzer())
    payload = api.DictionaryRequest(
        context={"type": "document", "document_id": "doc-1"}, source_fountain=SOURCE, pronunciation_dictionary={}
    )
    background = BackgroundTasks()
    accepted = await api.generate_dictionary(payload, background, owner, repo, ImportDraftStore(60), SETTINGS, tasks)
    background.tasks[0].func()
    row = tasks.repository.get(accepted.task_id)
    assert row["status"] == "completed"
    assert "東海林" not in row["payload_json"] and SOURCE not in row["payload_json"]
    persisted = tasks.repository.events_after(accepted.task_id, 0)
    assert all("東海林" not in e["payload_json"] for e in persisted)
    event = tasks.events_after(accepted.task_id, 0)[-1]
    assert event.payload["pronunciation_dictionary"]["dictionary"]["entries"][0]["reading"] is None
    assert event.payload["pronunciation_dictionary"]["source_fountain"] == SOURCE
    second = BackgroundTasks()
    accepted2 = await api.generate_dictionary(payload, second, owner, repo, ImportDraftStore(60), SETTINGS, tasks)
    tasks.request_cancel(accepted2.task_id)
    second.tasks[0].func()
    assert tasks.repository.get(accepted2.task_id)["status"] == "cancelled"
    assert not tasks.ephemeral_events.has(accepted2.task_id)


def test_native_v2_roundtrip_and_invalid_dictionary_rejection():
    from narravant.services.ingestion import ImportValidationError, native_exchange_to_v1
    from test_native_json_security import _imported, _native_payload

    value = _native_payload()
    value["format_version"] = 2
    value["document"]["pronunciation_dictionary"] = dictionary()
    loaded = native_exchange_to_v1(json.dumps(value), "server-doc", "owner", _imported(), max_points=36)
    assert loaded["pronunciation_dictionary"] == value["document"]["pronunciation_dictionary"]
    assert loaded["source_fountain"] == value["document"]["source_fountain"]
    value["document"]["pronunciation_dictionary"]["entries"][0]["language_code"] = "en-US"
    with pytest.raises(ImportValidationError):
        native_exchange_to_v1(json.dumps(value), "server-doc", "owner", _imported(), max_points=36)


@pytest.mark.asyncio
async def test_import_context_rejects_other_owner_and_expired_task_without_provider(monkeypatch):
    repo, _, owner = _context()
    monkeypatch.setattr(api, "get_document_analyzer", lambda *a: pytest.fail("provider constructed"))
    payload = api.DictionaryRequest(
        context={"type": "import", "import_task_id": "missing"}, source_fountain=SOURCE, pronunciation_dictionary={}
    )
    with pytest.raises(ApiError) as err:
        await api.resolve_dictionary(payload, owner, repo, ImportDraftStore(60), SETTINGS)
    assert err.value.status_code == 404


def test_native_v2_import_save_detail_and_empty_dictionary_roundtrip():
    from narravant.services.ingestion import draft_response, validate_import
    from test_import_api import _service
    from test_native_json_security import _native_payload

    value = _native_payload()
    value["format_version"] = 2
    value["document"]["pronunciation_dictionary"] = dictionary(entries=[])
    body = json.dumps(value).encode()
    service, repo, storage, tasks = _service()
    imported = validate_import(
        "synthetic.json", body, 1024 * 1024, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.70
    )
    task = service.start("owner-1", imported)
    service.run(task, body)
    draft = service.drafts.get(task)
    assert draft is not None
    assert (
        draft_response(draft).pronunciation_dictionary.model_dump(mode="json")
        == value["document"]["pronunciation_dictionary"]
    )
    doc_id, version, _ = service.save(task, "owner-1")
    stored, _ = storage.read_structured_script(doc_id, version)
    assert stored["pronunciation_dictionary"] == value["document"]["pronunciation_dictionary"]
    assert stored["pronunciation_dictionary"]["initialization"] == "completed"


@pytest.mark.asyncio
async def test_generation_other_owner_cannot_create_task_or_provider(monkeypatch):
    repo, _, _owner = _context()
    tasks = TaskManager(TaskRepository(repo.db), ephemeral_events=EphemeralTaskEvents())
    background = BackgroundTasks()
    payload = api.DictionaryRequest(
        context={"type": "document", "document_id": "doc-1"}, source_fountain=SOURCE, pronunciation_dictionary={}
    )
    monkeypatch.setattr(api, "get_document_analyzer", lambda *a: pytest.fail("provider constructed"))
    with pytest.raises(ApiError) as error:
        await api.generate_dictionary(
            payload, background, CurrentUser("other", "other@example.test"), repo, ImportDraftStore(60), SETTINGS, tasks
        )
    assert error.value.status_code == 404 and not background.tasks


@pytest.mark.asyncio
async def test_expired_import_is_rejected_before_provider_and_keeps_browser_snapshot(monkeypatch):
    from narravant.services.ingestion import validate_import
    from test_import_api import _native_bytes, _service

    service, repo, _storage, tasks = _service()
    body = _native_bytes()
    imported = validate_import(
        "synthetic.json", body, 1024 * 1024, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.70
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, body)
    expires = service.drafts.get(task_id).expires_at
    monkeypatch.setattr("narravant.services.ingestion.monotonic", lambda: expires + 1)
    monkeypatch.setattr(api, "get_document_analyzer", lambda *a: pytest.fail("provider constructed"))
    payload = api.DictionaryRequest(
        context={"type": "import", "import_task_id": task_id},
        source_fountain=SOURCE,
        pronunciation_dictionary=dictionary(),
    )
    original = payload.model_dump(mode="json")
    background = BackgroundTasks()
    with pytest.raises(ApiError) as error:
        await api.generate_dictionary(
            payload, background, CurrentUser("owner-1", "owner@example.test"), repo, service.drafts, SETTINGS, tasks
        )
    assert error.value.status_code == 404 and error.value.code.value == "TASK_NOT_FOUND"
    assert service.drafts.was_expired(task_id)
    assert payload.model_dump(mode="json") == original
    assert not background.tasks


@pytest.mark.asyncio
async def test_resolve_finds_foreign_language_words_without_language_mismatch(monkeypatch):
    repo, _, owner = _context()
    monkeypatch.setattr(api, "get_document_analyzer", lambda *a: pytest.fail("provider constructed"))
    value = dictionary()
    value["entries"][0].update(surface="API", reading="A P I", reading_format="letter_spelling", language_code="en-US")
    payload = api.DictionaryRequest(
        context={"type": "document", "document_id": "doc-1"},
        source_fountain="Title: T\n\n.INT\n\n日本語のAPIを確認した。",
        pronunciation_dictionary=value,
    )
    result = await api.resolve_dictionary(payload, owner, repo, ImportDraftStore(60), SETTINGS)
    assert "API" in result["utterances"][0]["text"] and not result["diagnostics"]
    assert not any(d["reason"] == "language_mismatch" for d in result["diagnostics"])
