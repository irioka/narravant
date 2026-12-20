"""Import contract checkpoints: no persistence before Save, then CAS-backed publication."""

from __future__ import annotations

import json
import logging
from copy import deepcopy
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import BackgroundTasks, HTTPException
from httpx import ASGITransport, AsyncClient
from pypdf import PdfWriter

from narravant.api.dependencies import CurrentUser
from narravant.api.documents import save_import_draft
from narravant.api.emotion_arc import reanalyze_import_draft_emotion_arc
from narravant.api.schemas import ImportDraftReanalyzeRequest, ImportDraftSaveRequest
from narravant.core.content_language import NormalizedScreenplay
from narravant.db.database import DatabaseManager, DocumentRepository, TaskRepository
from narravant.domain.import_duration import GenerationDefaults
from narravant.main import app
from narravant.services.import_duration import make_duration_profile
from narravant.services.ingestion import (
    ImportDraftStore,
    ImportService,
    ImportValidationError,
    draft_response,
    validate_import,
)
from narravant.services.narrative_adaptation import (
    AdaptationResult,
    NarrativeAdaptationError,
    SourceContext,
    SourceKind,
    TextSourceClassification,
)
from narravant.services.reanalysis import ImportDraftReanalysisService
from narravant.services.tasks import EphemeralTaskEvents, TaskManager
from narravant.services.vertex_analysis import CanonicalAnalysis
from storage_fixtures import payload_count


def _native_bytes() -> bytes:
    return json.dumps(
        {
            "format": "narravant-native",
            "format_version": 2,
            "exported_at": "2026-09-12T12:34:56Z",
            "document": {
                "pronunciation_dictionary": {"schema_version": 1, "initialization": "not_started", "entries": []},
                "title": "Native",
                "source_fountain": "Title: Native\n\nINT. ROOM - DAY #1#\n\nAction.\n",
                "metadata": {
                    "title": "Native",
                    "logline": "Logline",
                    "synopsis": "Synopsis",
                    "theme_setting": "Theme",
                },
                "analysis": {
                    "status": "completed",
                    "turning_points": [
                        {
                            "tp_number": number,
                            "availability": "identified",
                            "scene_number": 1,
                            "change": f"Change {number}",
                            "involved_characters": [
                                {
                                    "name": "A",
                                    "goal": "g",
                                    "conflict": "c",
                                    "choice": "q",
                                    "action": "a",
                                    "change": "d",
                                }
                            ],
                            "reason": None,
                        }
                        for number in range(1, 6)
                    ],
                    "characters": [
                        {
                            "name": "A",
                            "external_goal": "Goal",
                            "internal_need": "Need",
                            "fear_or_cost": "Cost",
                            "obstacle": "Obstacle",
                            "choice": "Choice",
                            "agency": "Agency",
                            "goal_to_outcome": "Outcome",
                            "related_turning_points": [1],
                        }
                    ],
                },
                "emotion_arc": {
                    "valence": [4],
                    "tension": [0],
                    "characters": {"A": [4]},
                },
            },
        }
    ).encode()


class NoGeminiAnalyzer:
    def normalize_screenplay_text(self, *_args, **_kwargs):  # pragma: no cover - assertion carries the contract
        raise AssertionError("Native JSON must not call Gemini")

    def normalize_screenplay_pdf(self, *_args, **_kwargs):  # pragma: no cover
        raise AssertionError("Native JSON must not call Gemini")

    def analyze(self, *_args, **_kwargs):  # pragma: no cover
        raise AssertionError("Native JSON must not call Gemini")


class NoGeminiAdapter:
    def classify_text(self, *_args, **_kwargs):  # pragma: no cover
        raise AssertionError("Native JSON must not call Gemini")

    def classify_pdf(self, *_args, **_kwargs):  # pragma: no cover
        raise AssertionError("Native JSON must not call Gemini")

    def adapt_text(self, *_args, **_kwargs):  # pragma: no cover
        raise AssertionError("Native JSON must not call Gemini")

    def adapt_pdf(self, *_args, **_kwargs):  # pragma: no cover
        raise AssertionError("Native JSON must not call Gemini")


class TransientPdfAdapter:
    def classify_pdf(self, *_args, **_kwargs):
        raise RuntimeError("upstream-only diagnostic must not reach the application log")


def _service() -> tuple[ImportService, DocumentRepository, DocumentRepository, TaskManager]:
    db = DatabaseManager(":memory:")
    db.init_schema()
    repository = DocumentRepository(db)
    repository.ensure_user("owner-1", "owner@example.test", "Owner")
    storage = repository
    tasks = TaskManager(TaskRepository(db), ephemeral_events=EphemeralTaskEvents())
    service = ImportService(
        repository,
        tasks,
        ImportDraftStore(3600),
        NoGeminiAnalyzer(),
        NoGeminiAdapter(),
        generation_defaults=GenerationDefaults(
            150,
            make_duration_profile(
                scene_pause_ms=3000,
                speaker_change_pause_ms=1000,
                narrator_sentence_pause_ms=1000,
            ),
        ),
        shortening_max_source_characters=1_000_000,
        processing_timeout_seconds=60,
        max_size_bytes=1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.70,
        emotion_arc_max_points=36,
    )
    return service, repository, storage, tasks


def test_import_cancelled_before_worker_start_never_runs_analysis():
    service, repository, storage, tasks = _service()
    content = _native_bytes()
    imported = validate_import(
        "synthetic.json", content, 1024 * 1024,
        pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.70,
    )
    task_id = service.start("owner-1", imported)
    tasks.request_cancel(task_id)
    service.run(task_id, content)
    assert tasks.repository.get(task_id)["status"] == "cancelled"
    assert tasks.events_after(task_id, 0)[-1].event_type == "cancelled"
    assert service.drafts.get(task_id) is None
    assert repository.list_documents(limit=10, offset=0)[1] == 0
    assert payload_count(storage) == 0


def test_import_cancel_between_queued_read_and_start_cas(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    service, repository, storage, tasks = _service()
    content = _native_bytes()
    imported = validate_import(
        "synthetic.json", content, 1024 * 1024,
        pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.70,
    )
    task_id = service.start("owner-1", imported)
    reached, release = Event(), Event()
    transition = tasks.repository.transition

    def paused_transition(task_id, expected, target):
        if expected == "queued" and target == "running":
            reached.set()
            assert release.wait(5)
        return transition(task_id, expected, target)

    monkeypatch.setattr(tasks.repository, "transition", paused_transition)
    with ThreadPoolExecutor() as pool:
        worker = pool.submit(service.run, task_id, content)
        try:
            assert reached.wait(5)
            tasks.request_cancel(task_id)
        finally:
            release.set()
        worker.result(timeout=5)
    assert tasks.repository.get(task_id)["status"] == "cancelled"
    assert [e.event_type for e in tasks.events_after(task_id, 0)].count("cancelled") == 1
    assert service.drafts.get(task_id) is None
    assert repository.list_documents(limit=10, offset=0)[1] == 0
    assert payload_count(storage) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("pause_validation", [False, True])
async def test_background_import_allows_other_document_requests_before_release(monkeypatch, pause_validation):
    import asyncio
    from threading import Event

    from fastapi import FastAPI

    from narravant.api import dependencies as deps
    from narravant.api import documents as document_api
    from narravant.api import voices as voice_api
    from narravant.db.voice_registry import VoiceRegistryRepository
    from narravant.services.voice_design import FakeVoiceDesignClient
    from narravant.services.voice_naming import FakeVoiceNameClient

    service, repository, storage, tasks = _service()
    content = _native_bytes()
    imported = validate_import(
        "synthetic.json", content, 1024 * 1024,
        pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.70,
    )
    previous = service.start("owner-1", imported)
    service.run(previous, content)
    doc_id, _, _ = service.save(previous, "owner-1")
    reached, release = Event(), Event()
    run = service.run
    validate = document_api.validate_import

    def blocking_worker(task_id, body, *, options=None):
        reached.set()
        assert release.wait(5)
        run(task_id, body, options=options)

    def blocking_validation(*args, **kwargs):
        reached.set()
        assert release.wait(5)
        return validate(*args, **kwargs)

    if pause_validation:
        monkeypatch.setattr(document_api, "validate_import", blocking_validation)
    else:
        monkeypatch.setattr(service, "run", blocking_worker)
    monkeypatch.setattr(document_api, "_import_service", lambda *args: service)
    settings = SimpleNamespace(
        file_import_default_max_duration_minutes=150,
        file_import_shortening_max_source_characters=1_000_000,
        playback_scene_pause_duration_ms=3000,
        playback_speaker_change_pause_duration_ms=1000,
        playback_narrator_sentence_pause_duration_ms=1000,
        file_import_max_size_mb=1, file_import_pdf_max_pages=100, file_import_fdx_max_depth=32,
        file_import_txt_minimum_confidence=0.70, emotion_arc_max_points=36,
    )
    from narravant.services.voice_management import VoiceManagementService
    provider = FakeVoiceDesignClient()
    registry = VoiceRegistryRepository(repository.db)
    voice_service = VoiceManagementService(provider, registry, repository, storage, local_owner_id='owner-1')
    isolated_app = FastAPI()
    isolated_app.include_router(document_api.router)
    isolated_app.include_router(voice_api.router)
    # 機密設定と実providerを参照しない、実endpointを使う合成構成。
    isolated_app.dependency_overrides.update({
        deps.get_current_user: lambda: CurrentUser("owner-1", "owner@example.test"),
        deps.get_document_repo: lambda: repository,
        deps.get_storage_client: lambda: storage,
        deps.get_task_manager: lambda: tasks,
        deps.get_import_draft_store: lambda: service.drafts,
        deps.get_import_generation_clients: lambda: lambda: (service.analyzer, service.adapter),
        deps.get_settings: lambda: settings,
        deps.get_voice_design_client: lambda: provider,
        deps.get_db_manager: lambda: repository.db,
        deps.get_voice_name_client: lambda: FakeVoiceNameClient(),
        deps.get_voice_management_service: lambda: voice_service,
        deps.get_voice_registry_repo: lambda: VoiceRegistryRepository(repository.db),
    })
    async with AsyncClient(transport=ASGITransport(app=isolated_app), base_url="http://synthetic") as client:
        post = asyncio.create_task(client.post(
            "/api/v1/documents/import", files={"file": ("synthetic.json", content, "application/json")},
        ))
        try:
            assert await asyncio.to_thread(reached.wait, 2)
            response = await asyncio.wait_for(client.get(f"/api/v1/documents/{doc_id}"), 1)
            assert response.status_code == 200
            update = await asyncio.wait_for(client.put(f"/api/v1/documents/{doc_id}", json={
                "expected_version": response.json()["expected_version"], "title": "Edited while importing",
            }), 1)
            assert update.status_code == 200
            voice = await asyncio.wait_for(client.post(f"/api/v1/documents/{doc_id}/voices", json={
                "speaker": "A", "voice_traits": "Synthetic warm voice",
            }), 1)
            assert voice.status_code == 200
            assert not release.is_set()
            assert not post.done()
        finally:
            release.set()
            response = await post
        assert response.status_code == 202


def test_native_import_keeps_every_content_store_empty_until_explicit_save() -> None:
    service, repository, storage, tasks = _service()
    content = _native_bytes()
    imported = validate_import(
        "native.json",
        content,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.70,
    )
    task_id = service.start("owner-1", imported)

    service.run(task_id, content)

    task = tasks.repository.get(task_id)
    assert task is not None and task["status"] == "completed"
    assert repository.list_documents(limit=10, offset=0)[1] == 0
    assert payload_count(storage) == 0  # type: ignore[attr-defined]
    persisted_payloads = [event.payload for event in tasks.events_after(task_id, 0) if event.event_type != "completed"]
    assert all("source_fountain" not in json.dumps(payload) for payload in persisted_payloads)
    completed = tasks.events_after(task_id, 0)[-1]
    assert completed.event_type == "completed"
    assert completed.payload["import_draft"]["document_id"] == task["document_id"]

    document_id, content_version, lock_version = service.save(task_id, "owner-1")

    assert content_version == 1 and lock_version == 1
    assert repository.get_document(document_id) is not None
    persisted, _ = storage.read_structured_script(document_id, 1)
    assert persisted["metadata"]["title"] == "Native"


def test_import_after_a_saved_document_always_creates_a_distinct_unsaved_draft() -> None:
    """Import never uses the selected document as a replacement target."""
    service, repository, storage, _ = _service()
    content = _native_bytes()
    imported = validate_import(
        "native.json", content, 1024 * 1024, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.70
    )
    original_task_id = service.start("owner-1", imported)
    service.run(original_task_id, content)
    original_document_id, _, _ = service.save(original_task_id, "owner-1")

    second_task_id = service.start("owner-1", imported)
    service.run(second_task_id, content)
    second_draft = service.drafts.get(second_task_id)

    assert second_draft is not None
    assert second_draft.document_id != original_document_id
    assert second_draft.expected_version is None
    assert repository.list_documents(limit=10, offset=0)[1] == 1
    original, _ = storage.read_structured_script(original_document_id, 1)
    assert original["metadata"]["title"] == "Native"


@pytest.mark.asyncio
async def test_import_draft_reanalysis_api_is_owner_only_and_does_not_persist_editor_text() -> None:
    service, _, _, tasks = _service()
    content = _native_bytes()
    imported = validate_import(
        "native.json", content, 1024 * 1024, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.70
    )
    import_task_id = service.start("owner-1", imported)
    service.run(import_task_id, content)
    source_fountain = "Title: Unsaved Native Edit\n\nINT. EDITED ROOM - NIGHT #1#\n\n@BOB\nSynthetic line."
    request = ImportDraftReanalyzeRequest(source_fountain=source_fountain)
    background = BackgroundTasks()

    accepted = await reanalyze_import_draft_emotion_arc(
        import_task_id=import_task_id,
        background_tasks=background,
        request=request,
        user=CurrentUser("owner-1", "owner@example.test"),
        drafts=service.drafts,
        tasks=tasks,
        analyzer=NoGeminiAnalyzer(),
        settings=SimpleNamespace(emotion_arc_max_points=36),
    )

    queued = tasks.repository.get(accepted.task_id)
    assert accepted.task_type == "emotion_arc_reanalysis"
    assert queued is not None and queued["status"] == "queued"
    assert source_fountain not in queued["payload_json"]
    assert len(background.tasks) == 1
    assert background.tasks[0].kwargs == {
        "import_task_id": import_task_id,
        "source_fountain": source_fountain,
    }

    with pytest.raises(HTTPException) as caught:
        await reanalyze_import_draft_emotion_arc(
            import_task_id=import_task_id,
            background_tasks=BackgroundTasks(),
            request=request,
            user=CurrentUser("other-user", "other@example.test"),
            drafts=service.drafts,
            tasks=tasks,
            analyzer=NoGeminiAnalyzer(),
            settings=SimpleNamespace(emotion_arc_max_points=36),
        )
    assert caught.value.status_code == 404


def test_import_draft_reanalysis_uses_editor_fountain_without_publishing_a_document() -> None:
    from narravant.core.emotion_arc_resolution import scene_mapping_payload
    from narravant.services.vertex_analysis import CanonicalAnalysis

    import_service, repository, storage, tasks = _service()
    content = _native_bytes()
    imported = validate_import(
        "native.json", content, 1024 * 1024, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.70
    )
    import_task_id = import_service.start("owner-1", imported)
    import_service.run(import_task_id, content)
    draft = import_service.drafts.get(import_task_id)
    assert draft is not None
    original_draft = deepcopy(draft.structured)
    source_fountain = "Title: Unsaved Native Edit\n\nINT. EDITED ROOM - NIGHT #1#\n\n@BOB\nSynthetic line."
    analyzed_sources: list[str] = []

    class Analyzer:
        def analyze(
            self, fountain, _on_progress, *, expected_characters=None, source_character_cards=(), source_language="und",
        ):
            analyzed_sources.append(fountain)
            assert expected_characters is None
            return CanonicalAnalysis(
                metadata={},
                emotion_arc={
                    "valence": [6],
                    "tension": [1],
                    "characters": {"BOB": [6]},
                    "scene_mapping": scene_mapping_payload(1, 36),
                },
                characters=[{"name": "BOB"}],
                turning_points=deepcopy(draft.structured["analysis"]["turning_points"]),
            )

    reanalysis = ImportDraftReanalysisService(
        tasks,
        import_service.drafts,
        Analyzer(),
        emotion_arc_max_points=36,
    )
    reanalysis_task_id = reanalysis.start("owner-1", draft)

    reanalysis.run(
        reanalysis_task_id,
        import_task_id=import_task_id,
        source_fountain=source_fountain,
    )

    task = tasks.repository.get(reanalysis_task_id)
    completed = tasks.events_after(reanalysis_task_id, 0)[-1]
    assert task is not None and task["status"] == "completed"
    assert source_fountain not in task["payload_json"]
    assert analyzed_sources == [source_fountain]
    assert import_service.drafts.get(import_task_id).structured == original_draft  # type: ignore[union-attr]
    assert repository.list_documents(limit=10, offset=0)[1] == 0
    assert payload_count(storage) == 0  # type: ignore[attr-defined]
    assert completed.payload["reanalysis"]["emotion_arc"]["characters"] == {"BOB": [6]}
    assert source_fountain not in json.dumps(completed.payload)


def test_import_save_publishes_the_current_client_edited_draft_atomically() -> None:
    """Import画面で編集した本文・分析を、最初のSaveで一度だけ確定する。"""
    service, repository, storage, _ = _service()
    content = _native_bytes()
    imported = validate_import(
        "native.json",
        content,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.70,
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, content)
    draft = service.drafts.get(task_id)
    assert draft is not None
    assert repository.list_documents(limit=10, offset=0)[1] == 0
    assert payload_count(storage) == 0  # type: ignore[attr-defined]

    metadata = deepcopy(draft.structured["metadata"])
    metadata["synopsis"] = "Edited synopsis"
    analysis = deepcopy(draft.structured["analysis"])
    analysis["turning_points"][0]["label"] = "tampered label"
    analysis["characters"][0]["external_goal"] = "Edited goal"
    emotion_arc = deepcopy(draft.structured["emotion_arc"])
    emotion_arc["valence_vector"] = [999.0] * 10
    edits = ImportDraftSaveRequest(
        title="Edited Native",
        fountain_text=str(draft.structured["source_fountain"]),
        metadata=metadata,
        analysis=analysis,
        emotion_arc=emotion_arc,
    )

    document_id, content_version, lock_version = service.save(task_id, "owner-1", edits)

    assert content_version == 1 and lock_version == 1
    persisted, _ = storage.read_structured_script(document_id, 1)
    assert persisted["metadata"]["title"] == "Edited Native"
    assert persisted["metadata"]["synopsis"] == "Edited synopsis"
    assert persisted["analysis"]["characters"][0]["external_goal"] == "Edited goal"
    assert persisted["analysis"]["turning_points"][0]["label"] == "Opportunity"
    assert persisted["emotion_arc"]["valence_vector"] != [999.0] * 10


@pytest.mark.asyncio
async def test_import_save_api_accepts_and_publishes_the_current_client_draft() -> None:
    """Save APIはSSEで展開済みの編集ドラフトを同一のpublishで確定する。"""
    service, repository, storage, tasks = _service()
    content = _native_bytes()
    imported = validate_import(
        "native.json",
        content,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.70,
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, content)
    draft = service.drafts.get(task_id)
    assert draft is not None
    metadata = deepcopy(draft.structured["metadata"])
    metadata["synopsis"] = "Saved through API"
    metadata["characters"] = ["Character A", "Character B"]
    payload = ImportDraftSaveRequest(
        title="API Edited Native",
        fountain_text=str(draft.structured["source_fountain"]),
        metadata=metadata,
        analysis=deepcopy(draft.structured["analysis"]),
        emotion_arc=deepcopy(draft.structured["emotion_arc"]),
    )
    settings = SimpleNamespace(
        gemini_performance_review_max_attempts=2,
        gemini_performance_context_window_max_characters=24000,
        gemini_processing_timeout_seconds=60,
        vertex_ai_processing_timeout_seconds=60,
        file_import_default_max_duration_minutes=150,
        file_import_shortening_max_source_characters=1_000_000,
        playback_scene_pause_duration_ms=3000,
        playback_speaker_change_pause_duration_ms=1000,
        playback_narrator_sentence_pause_duration_ms=1000,
        file_import_max_size_mb=1,
        file_import_pdf_max_pages=100,
        file_import_fdx_max_depth=32,
        file_import_txt_minimum_confidence=0.70,
        emotion_arc_max_points=36,
        sse_poll_interval_milliseconds=100,
        file_import_draft_ttl_seconds=3600,
    )
    response = await save_import_draft(
        task_id,
        payload,
        repository,
        tasks,
        service.drafts,
        settings,
        CurrentUser("owner-1", "owner@example.test"),
    )

    assert response.document_id == draft.document_id
    assert repository.get_document(draft.document_id) is not None
    persisted, _ = storage.read_structured_script(draft.document_id, 1)
    assert persisted["metadata"]["title"] == "API Edited Native"
    assert persisted["metadata"]["synopsis"] == "Saved through API"


def test_import_validation_rejects_docx_and_non_utf8_fountain() -> None:
    with pytest.raises(ImportValidationError) as unsupported:
        validate_import(
            "legacy.docx",
            b"not-a-word-file",
            1024,
            pdf_max_pages=100,
            fdx_max_depth=32,
            txt_minimum_confidence=0.70,
        )
    assert unsupported.value.status_code == 422
    with pytest.raises(ImportValidationError) as invalid_encoding:
        validate_import(
            "script.fountain",
            b"\xff\xfe",
            1024,
            pdf_max_pages=100,
            fdx_max_depth=32,
            txt_minimum_confidence=0.70,
        )
    assert invalid_encoding.value.status_code == 422


def test_import_validation_rejects_pdf_with_excessive_xref_size() -> None:
    pdf_stream = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(pdf_stream)
    original = pdf_stream.getvalue()
    header_start = original.index(b"xref\n") + len(b"xref\n")
    header_end = original.index(b"\n", header_start)
    content = original[:header_start] + b"0 1000000000" + original[header_end:]

    with pytest.raises(ImportValidationError) as caught:
        validate_import(
            "oversized-xref.pdf",
            content,
            1024 * 1024,
            pdf_max_pages=1,
            fdx_max_depth=8,
            txt_minimum_confidence=0.70,
        )
    assert caught.value.status_code == 422
    assert caught.value.code == "MALFORMED_PDF"


def test_import_validation_accepts_txt_fdx_and_preflighted_pdf() -> None:
    txt = validate_import(
        "script.txt",
        b"INT. ROOM - DAY\n\nAction.",
        1024,
        pdf_max_pages=1,
        fdx_max_depth=8,
        txt_minimum_confidence=0.70,
    )
    assert txt.text is not None and txt.extension == ".txt"

    fdx = validate_import(
        "script.fdx",
        (
            b"<FinalDraft><Content><Paragraph Type='Scene Heading'><Text>INT. ROOM - DAY</Text></Paragraph>"
            b"<Paragraph Type='Character'><Text>ALICE</Text></Paragraph>"
            b"<Paragraph Type='Dialogue'><Text>Hello.</Text></Paragraph></Content></FinalDraft>"
        ),
        1024,
        pdf_max_pages=1,
        fdx_max_depth=8,
        txt_minimum_confidence=0.70,
    )
    assert fdx.text == "INT. ROOM - DAY\n\n@ALICE\n\nHello."

    pdf_stream = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(pdf_stream)
    pdf = validate_import(
        "script.pdf",
        pdf_stream.getvalue(),
        1024 * 1024,
        pdf_max_pages=1,
        fdx_max_depth=8,
        txt_minimum_confidence=0.70,
    )
    assert pdf.extension == ".pdf" and pdf.text is None


def test_transient_vertex_failure_logs_safe_summary_without_sdk_traceback(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, _, _, tasks = _service()
    service.adapter = TransientPdfAdapter()  # type: ignore[assignment]
    monkeypatch.setattr("narravant.services.ingestion.is_transient_vertex_error", lambda _exc: True)
    pdf_stream = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(pdf_stream)
    content = pdf_stream.getvalue()
    imported = validate_import(
        "scanned.pdf",
        content,
        1024 * 1024,
        pdf_max_pages=1,
        fdx_max_depth=8,
        txt_minimum_confidence=0.70,
    )
    task_id = service.start("owner-1", imported)

    caplog.set_level(logging.ERROR, logger="narravant.services.ingestion")
    service.run(task_id, content)

    error = tasks.events_after(task_id, 0)[-1]
    assert error.event_type == "error"
    assert error.payload["retryable"] is True
    records = [record for record in caplog.records if record.name == "narravant.services.ingestion"]
    assert len(records) == 1
    assert records[0].exc_info is None
    assert "Traceback" not in caplog.text
    assert "upstream-only diagnostic" not in caplog.text


@pytest.mark.parametrize("response_model", ["reader", "plan"])
def test_invalid_generated_response_does_not_log_source_or_intermediate_input(caplog, response_model):
    from narravant.services.vertex_analysis import PlannedScenesResult, ReaderEventsResult

    marker = "SYNTHETIC_PRIVATE_SOURCE_MARKER"
    model = ReaderEventsResult if response_model == "reader" else PlannedScenesResult
    adapter = FakeNarrativeAdapter(text_kind=SourceKind.NARRATIVE_PROSE)
    service, _, _, tasks = _service_with_adapter(adapter)

    def fail(*_args, **_kwargs):
        model.model_validate({"events": [{"summary": marker}], "story_plan": marker})

    adapter.adapt_text = fail
    content = "合成した物語を読み取る検証です。".encode()
    imported = validate_import(
        "synthetic.txt",
        content,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    with caplog.at_level(logging.ERROR):
        service.run(task_id, content)
    assert marker not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    assert tasks.events_after(task_id, 0)[-1].event_type == "error"
    assert service.drafts.get(task_id) is None


@pytest.mark.parametrize(
    ("filename", "content", "max_size", "expected_status"),
    [
        ("empty.fountain", b" \n\t", 1024, 422),
        ("large.fountain", b"x" * 5, 4, 413),
        ("invalid.fdx", b"<FinalDraft>", 1024, 422),
        ("invalid.pdf", b"%PDF-not-a-document", 1024, 422),
    ],
)
def test_import_validation_rejects_empty_oversize_and_malformed_files(
    filename: str, content: bytes, max_size: int, expected_status: int
) -> None:
    with pytest.raises(ImportValidationError) as caught:
        validate_import(
            filename,
            content,
            max_size,
            pdf_max_pages=1,
            fdx_max_depth=8,
            txt_minimum_confidence=0.70,
        )
    assert caught.value.status_code == expected_status


@pytest.mark.asyncio
async def test_legacy_routes_are_not_registered() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post("/api/v1/documents/" + "upload")).status_code == 404
        assert (await client.post("/api/v1/documents/a-document/" + "upload")).status_code == 404
        assert (await client.get("/api/v1/documents/" + "upload")).status_code == 404
        assert (await client.get("/api/v1/documents/a-document/" + "upload")).status_code == 404


class FakeNarrativeAdapter:
    def __init__(
        self,
        text_kind: SourceKind = SourceKind.NARRATIVE_PROSE,
        pdf_kind: SourceKind = SourceKind.NARRATIVE_PROSE,
    ) -> None:
        self.text_kind = text_kind
        self.source_language = "und"
        self.text_title: str | None = None
        self.text_author: str | None = None
        self.pdf_kind = pdf_kind
        self.calls: list[str] = []
        self.fountain = "Title: Adapted\n\nINT. ROOM - DAY #1#\n\nAdapted scene.\n"
        self.adapt_languages: list[str] = []
        self.initial_analyses: list[dict[str, object]] = []
        self.revised_fountain: str | None = None
        self.fail_final_verification = False

    def classify_text(self, text: str, on_progress=None, deadline=None) -> TextSourceClassification:
        self.calls.append("classify_text")
        if on_progress:
            on_progress(100)
        return TextSourceClassification(
            source_language=self.source_language,
            source_type=self.text_kind, source_title=self.text_title, source_author=self.text_author,
        )

    def classify_pdf(self, pdf_bytes: bytes, on_progress=None, deadline=None) -> TextSourceClassification:
        self.calls.append("classify_pdf")
        if on_progress:
            on_progress(100)
        return TextSourceClassification(source_type=self.pdf_kind, source_language=self.source_language)

    def adapt_text(
        self,
        text: str,
        on_progress=None,
        ensure_not_cancelled=None,
        deadline=None,
        *,
        source_language: str = "und",
        generation_policy=None,
    ) -> AdaptationResult:
        self.calls.append("adapt_text")
        self.adapt_languages.append(source_language)
        if on_progress:
            on_progress("reading", 1)
        return AdaptationResult(
            fountain=self.fountain,
            source_context=SourceContext.from_text(text, ()),
        )

    def adapt_pdf(
        self,
        pdf_bytes: bytes,
        on_progress=None,
        ensure_not_cancelled=None,
        deadline=None,
        *,
        source_language="und",
        generation_policy=None,
    ) -> AdaptationResult:
        self.calls.append("adapt_pdf")
        if on_progress:
            on_progress("reading", 1)
        return AdaptationResult(
            fountain=self.fountain,
            source_context=SourceContext.from_pdf(pdf_bytes, ()),
        )

    def verify_after_analysis(
        self,
        result: AdaptationResult,
        analysis_context: dict[str, object],
        on_progress=None,
        ensure_not_cancelled=None,
        deadline=None,
        *,
        allow_revision: bool = True,
        source_language: str = "und",
    ) -> AdaptationResult:
        self.calls.append("verify_after_analysis")
        self.initial_analyses.append(analysis_context)
        if self.fail_final_verification and not allow_revision:
            raise NarrativeAdaptationError("ADAPTATION_VERIFICATION_FAILED")
        if self.revised_fountain is not None and allow_revision:
            return replace(result, fountain=self.revised_fountain)
        return result


@pytest.mark.parametrize("revised", [False, True])
def test_novel_import_passes_source_cards(monkeypatch, revised):
    from narravant.services.narrative_adaptation import CharacterKnowledge, SourceCharacterCard

    adapter = FakeNarrativeAdapter()
    original_adapt = adapter.adapt_text
    knowledge = CharacterKnowledge(
        character_name="石松",
        evidence_event_ids=["ev_synthetic"],
        defining_traits=["原文だけにある老職人の低くかすれた声"],
        state_by_event={"ev_synthetic": "この場面では怒っている"},
    )

    def adapt(*args, **kwargs):
        return replace(original_adapt(*args, **kwargs), character_knowledge=(knowledge,))

    monkeypatch.setattr(adapter, "adapt_text", adapt)
    if revised:
        adapter.revised_fountain = adapter.fountain.replace("Adapted scene.", "Revised scene.")
    analyzer = FakeDocumentAnalyzer()
    received = []
    original_analyze = analyzer.analyze

    def analyze(*args, source_character_cards=(), **kwargs):
        received.append(source_character_cards)
        return original_analyze(*args, **kwargs)

    monkeypatch.setattr(analyzer, "analyze", analyze)
    service, _, _, _ = _service_with_adapter(adapter, analyzer)
    content = "合成した短い小説本文です。".encode()
    imported = validate_import(
        "synthetic.txt", content, 1048576, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.7
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, content)
    expected = (SourceCharacterCard("石松", ("原文だけにある老職人の低くかすれた声",)),)
    assert received == [expected] * (2 if revised else 1)
    if revised:
        assert received[0] is received[1]


class FakeDocumentAnalyzer:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.fountain = "Title: Normalized\n\nINT. ROOM - DAY #1#\n\nNormalized scene.\n"
        self.analyzed_fountains: list[str] = []
        self.source_language = "und"
        self.normalize_languages: list[str] = []
        self.analyze_languages: list[str] = []
        self.analysis_speed_preferences: list[bool] = []

    def normalize_screenplay_text(
        self,
        text: str,
        on_progress=None,
        deadline=None,
        *,
        source_language: str | None = None,
    ) -> NormalizedScreenplay:
        self.calls.append("normalize_screenplay_text")
        language = self.source_language if source_language is None else source_language
        self.normalize_languages.append(language)
        return NormalizedScreenplay(self.fountain, language)

    def classify_text_source(self, text, *, on_progress, deadline):
        return TextSourceClassification(source_type=SourceKind.SCREENPLAY, source_language=self.source_language)

    def extract_screenplay_character_cards_text(
        self,
        source_text,
        speakers,
        on_progress,
        *,
        deadline,
        source_language,
        ensure_not_cancelled=None,
    ):
        if ensure_not_cancelled:
            ensure_not_cancelled()
        self.calls.append("extract_screenplay_character_cards_text")
        return ()

    def extract_screenplay_character_cards_pdf(
        self,
        source_pdf,
        speakers,
        on_progress,
        *,
        deadline,
        source_language,
        ensure_not_cancelled=None,
    ):
        if ensure_not_cancelled:
            ensure_not_cancelled()
        self.calls.append("extract_screenplay_character_cards_pdf")
        return ()

    def normalize_screenplay_pdf(self, pdf_bytes: bytes, on_progress=None, deadline=None, *, source_language) -> str:
        self.calls.append("normalize_screenplay_pdf")
        return self.fountain

    def analyze(
        self,
        fountain: str,
        on_progress=None,
        *,
        processing_deadline: float | None = None,
        source_filename: str | None = None,
        expected_characters: list[str] | None = None,
        source_language: str = "und",
        source_character_cards=(),
        prefer_fast_analysis: bool = False,
    ) -> CanonicalAnalysis:
        self.calls.append("analyze")
        self.analysis_speed_preferences.append(prefer_fast_analysis)
        self.analyzed_fountains.append(fountain)
        self.analyze_languages.append(source_language)
        from narravant.services.vertex_analysis import CanonicalAnalysis

        return CanonicalAnalysis(
            metadata={
                "title": "森の石松",
                "logline": "Logline",
                "synopsis": "Synopsis",
                "theme_setting": "Theme",
            },
            emotion_arc={
                "valence": [4],
                "tension": [0],
                "characters": {"石松": [4]},
                "scene_mapping": [
                    {
                        "point_number": 1,
                        "start_scene_number": 1,
                        "end_scene_number": 1,
                        "representative_scene_number": 1,
                    }
                ],
                "valence_vector": [0.0] * 9 + [1.0],
            },
            characters=[
                {
                    "name": "石松",
                    "external_goal": "旅を続ける",
                    "internal_need": "義理を果たす",
                    "fear_or_cost": "命を落とす",
                    "obstacle": "刺客",
                    "choice": "立ち向かう",
                    "agency": "強い",
                    "goal_to_outcome": "無念の死",
                    "related_turning_points": [1],
                    "voice_traits": "若々しく威勢のいい侠客の声",
                }
            ],
            turning_points=[
                {
                    "tp_number": n,
                    "label": [
                        "INCITING_INCIDENT",
                        "LOCK_IN",
                        "FIRST_CULMINATION",
                        "MAIN_CULMINATION",
                        "THIRD_ACT_TWIST",
                    ][n - 1],
                    "availability": "identified",
                    "scene_number": 1,
                    "change": f"Change {n}",
                    "involved_characters": [
                        {
                            "name": "石松",
                            "goal": "旅を続ける",
                            "conflict": "敵の出現",
                            "choice": "立ち向かう",
                            "action": "戦う",
                            "change": "決意を新たにする",
                        }
                    ],
                    "reason": None,
                }
                for n in range(1, 6)
            ],
            narrator={
                "voice_traits": "講談調の朗々とした語り口",
            },
        )


def _service_with_adapter(
    adapter: FakeNarrativeAdapter | None = None,
    analyzer: FakeDocumentAnalyzer | None = None,
) -> tuple[ImportService, DocumentRepository, DocumentRepository, TaskManager]:
    db = DatabaseManager(":memory:")
    db.init_schema()
    repository = DocumentRepository(db)
    repository.ensure_user("owner-1", "owner@example.test", "Owner")
    storage = repository
    tasks = TaskManager(TaskRepository(db), ephemeral_events=EphemeralTaskEvents())
    service = ImportService(
        repository,
        tasks,
        ImportDraftStore(3600),
        analyzer or FakeDocumentAnalyzer(),
        adapter or FakeNarrativeAdapter(),
        generation_defaults=GenerationDefaults(
            150,
            make_duration_profile(
                scene_pause_ms=3000,
                speaker_change_pause_ms=1000,
                narrator_sentence_pause_ms=1000,
            ),
        ),
        shortening_max_source_characters=1_000_000,
        processing_timeout_seconds=60,
        max_size_bytes=1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.70,
        emotion_arc_max_points=36,
    )
    return service, repository, storage, tasks


def test_provider_rejection_at_analysis_65_logs_safe_metadata_and_fails_without_persistence(caplog):
    from google.genai.errors import ClientError

    marker = "SYNTHETIC_PRIVATE_PROVIDER_RESPONSE"
    service, repository, storage, tasks = _service_with_adapter()
    calls = []

    def reject(*_args, **_kwargs):
        calls.append(True)
        raise ClientError(400, {"error": {"status": "INVALID_ARGUMENT", "message": marker}})

    service.analyzer.analyze = reject
    content = b"Title: Synthetic\n\nINT. ROOM - DAY #1#\n\nA synthetic story.\n"
    imported = validate_import(
        "synthetic.fountain",
        content,
        1048576,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    with caplog.at_level(logging.ERROR):
        service.run(task_id, content)

    events = tasks.events_after(task_id, 0)
    assert calls == [True]
    assert any(event.payload.get("percentage") == 65 for event in events)
    assert events[-1].event_type == "error"
    assert events[-1].payload["retryable"] is False
    assert "error_code=400 error_status=INVALID_ARGUMENT reason=unspecified" in caplog.text
    assert "error_type=ClientError" in caplog.text
    assert marker not in caplog.text and marker not in json.dumps(events[-1].payload)
    assert all(record.exc_info is None for record in caplog.records)
    assert service.drafts.get(task_id) is None
    assert repository.list_documents(limit=10, offset=0)[1] == 0
    assert payload_count(storage) == 0


def test_analysis_validation_failure_keeps_safe_context_and_never_persists(caplog):
    from narravant.services.vertex_analysis import VertexAnalysisValidationError

    service, repository, storage, tasks = _service_with_adapter()

    def fail(*_args, **_kwargs):
        raise VertexAnalysisValidationError("valence_length", 2, 2, 15)

    service.analyzer.analyze = fail
    content = b"Title: Synthetic\n\nINT. ROOM - DAY #1#\n\nA synthetic story.\n"
    imported = validate_import(
        "synthetic.fountain", content, 1048576,
        pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    with caplog.at_level(logging.ERROR):
        service.run(task_id, content)
    terminal = tasks.events_after(task_id, 0)[-1]
    assert terminal.event_type == "error" and terminal.payload["code"] == "IMPORT_FAILED"
    assert terminal.payload["context"] == {
        "reason": "analysis_valence_length", "phase": "analyzing", "attempt_count": 2,
        "max_attempts": 2, "expected_scene_count": 15,
    }
    assert "reason=analysis_valence_length" in caplog.text
    assert all(record.exc_info is None for record in caplog.records)
    assert service.drafts.get(task_id) is None
    assert repository.list_documents(limit=10, offset=0)[1] == 0
    assert payload_count(storage) == 0


@pytest.mark.parametrize(
    ("revised", "instructions"), [(False, ""), (False, "Keep it quiet."), (True, "Keep it quiet.")]
)
def test_performance_review_runs_after_final_verification_once(revised, instructions):
    from narravant.domain.import_duration import GenerationOptions, GenerationPolicy
    from narravant.services.import_duration import make_duration_limit

    adapter = FakeNarrativeAdapter()
    if revised:
        adapter.revised_fountain = adapter.fountain.replace("Adapted scene.", "Revised scene.")
    analyzer = FakeDocumentAnalyzer()
    service, repository, storage, tasks = _service_with_adapter(adapter=adapter, analyzer=analyzer)
    reviewed = []

    class Reviewer:
        def review_performance(self, fountain, analysis, **kwargs):
            assert analyzer.analyzed_fountains[-1] == fountain
            assert adapter.calls[-1] == "verify_after_analysis"
            assert kwargs["preserve_existing_directions"] is False
            source = kwargs.get("source_adaptation")
            assert (source is not None) == bool(instructions)
            if source is not None:
                assert source.fountain == fountain
                assert source.source_context.source_text == content.decode()
            kwargs["ensure_not_cancelled"]()
            reviewed.append(fountain)
            return fountain

    service.performance_reviewer = Reviewer()
    content = b"The traveler left home and found a path."
    imported = validate_import(
        "story.txt", content, 1024 * 1024, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.7
    )
    task_id = service.start("owner-1", imported)
    limit = make_duration_limit(150, service.generation_defaults.profile)
    options = GenerationOptions(GenerationPolicy("import", limit, instructions))
    service.run(task_id, content, options=options)
    assert reviewed == [adapter.revised_fountain or adapter.fountain]
    assert service.drafts.get(task_id) is not None


def test_native_import_never_reviews_performance():
    service, *_ = _service()

    class ForbiddenReviewer:
        def review_performance(self, *args, **kwargs):
            raise AssertionError("Native JSON must not be reviewed")

    service.performance_reviewer = ForbiddenReviewer()
    content = _native_bytes()
    imported = validate_import(
        "native.json", content, 1024 * 1024, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.7
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, content)
    assert service.drafts.get(task_id) is not None


def test_native_save_roundtrip_keeps_performance_order_and_voice_assignments():
    from narravant.services.playback import build_playback_plan

    service, _, storage, _ = _service()
    envelope = json.loads(_native_bytes())
    source = "Title: Native\n\nINT. ROOM - DAY #1#\n\n@A\n(calm)\nHello.<short pause>\n(urgent)\nWait.\n"
    envelope["document"]["source_fountain"] = source
    envelope["document"]["voice_assignments"] = [
        {"speaker": "A", "voice_id": "voice_synthetic_a"},
        {"speaker": "Narrator", "voice_id": "voice_synthetic_narrator"},
    ]

    def imported(payload):
        content = json.dumps(payload).encode()
        task_id = service.start(
            "owner-1",
            validate_import(
                "roundtrip.json", content, 1024 * 1024, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.7
            ),
        )
        service.run(task_id, content)
        draft = service.drafts.get(task_id)
        assert draft is not None
        return task_id, draft

    task_id, first = imported(envelope)
    document_id, *_ = service.save(task_id, "owner-1")
    saved, _ = storage.read_structured_script(document_id, 1)
    assert saved["source_fountain"] == source
    assert "narrator_style" not in json.dumps(saved)
    envelope["document"]["source_fountain"] = saved["source_fountain"]
    envelope["document"]["voice_assignments"] = saved["voice_assignments"]
    _, second = imported(envelope)
    plan = build_playback_plan(second.structured, start_utterance_index=1)
    assert [(u.text, u.performance_direction, u.voice_id) for u in plan.utterances] == [
        ("Hello.<short pause>", "calm", "voice_synthetic_a"),
        ("Wait.", "urgent", "voice_synthetic_a"),
    ]


@pytest.mark.parametrize("fail", [False, True])
def test_screenplay_review_invalid_edits_do_not_discard_verified_draft(fail):
    from narravant.core.fountain import FountainParser
    from narravant.services.performance_review import (
        PerformanceReviewConfig,
        PerformanceReviewResult,
        PerformanceReviewService,
        TurnPerformance,
    )

    service, *_ = _service_with_adapter()

    class Client:
        def summarize_performance_window(self, text, numbers, analysis, **kwargs):
            return {n: "PRIVATE_PERFORMANCE_CONTEXT_SENTINEL" for n in numbers}

        def review_scene_performance(self, number, utterances, context, **kwargs):
            assert kwargs["preserve_existing_directions"] is True
            return PerformanceReviewResult(
                edits=[
                    TurnPerformance(
                        scene_number=number, utterance_index=999, split_offsets=[], styles=["calm"], insertions=[]
                    )
                ]
                if fail
                else []
            )

    service.performance_reviewer = PerformanceReviewService(Client(), PerformanceReviewConfig())
    content = b"INT. ROOM - DAY #1#\n\n@MINA\nHello.\n"
    imported = validate_import(
        "test.fountain", content, 1024 * 1024, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.7
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, content)
    draft = service.drafts.get(task_id)
    assert draft is not None
    assert (
        FountainParser.parse(draft.structured["source_fountain"]).raw_script_body
        == FountainParser.parse(service.analyzer.analyzed_fountains[-1]).raw_script_body
    )
    assert service.tasks.events_after(task_id, 0)[-1].event_type == "completed"
    assert "PRIVATE_PERFORMANCE_CONTEXT_SENTINEL" not in json.dumps(draft.structured)


def test_parallel_performance_review_cancellation_stops_before_next_batch():
    from threading import Barrier

    from narravant.services.performance_review import PerformanceReviewConfig, PerformanceReviewService

    analyzer = FakeDocumentAnalyzer()
    analyzer.fountain = "\n\n".join(
        f"INT. ROOM - DAY #{number}#\n\n@MINA\nSynthetic dialogue."
        for number in range(1, 4)
    )
    service, _, _, tasks = _service_with_adapter(analyzer=analyzer)
    barrier = Barrier(2, timeout=3)
    started = []
    observed_cancellation = []

    class Client:
        def summarize_performance_window(self, text, numbers, analysis, **kwargs):
            return {number: "Synthetic intent" for number in numbers}

        def review_scene_performance(self, number, utterances, context, **kwargs):
            started.append(number)
            barrier.wait()
            if number == 1:
                tasks.request_cancel(task_id)
            barrier.wait()
            with pytest.raises(RuntimeError, match="cancelled"):
                kwargs["ensure_not_cancelled"]()
            observed_cancellation.append(number)
            barrier.wait()
            kwargs["ensure_not_cancelled"]()
            pytest.fail("cancelled scene review continued")

    service.performance_reviewer = PerformanceReviewService(Client(), PerformanceReviewConfig(parallel_scenes=2))
    content = analyzer.fountain.encode()
    imported = validate_import(
        "test.fountain", content, 1024 * 1024, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.7
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, content)

    assert sorted(started) == [1, 2]
    assert sorted(observed_cancellation) == [1, 2]
    terminal = [
        event.event_type for event in tasks.events_after(task_id, 0)
        if event.event_type in {"cancelled", "error", "completed"}
    ]
    assert terminal == ["cancelled"]
    assert service.drafts.get(task_id) is None


@pytest.mark.parametrize(
    "extension,language", [(".fountain", "en"), (".fdx", "ja"), (".txt", "ja"), (".pdf", "en")]
)
def test_screenplay_original_material_reaches_cards_without_persistence(extension, language, monkeypatch, caplog):
    from narravant.services.narrative_adaptation import SourceCharacterCard

    original = "原文紹介SENTINEL: 石松は老職人。" if language == "ja" else "SOURCE_SENTINEL: An elderly craftsman."
    spoken = (
        "ここでしばらく待っていれば、みんながきっと迎えに来てくれるでしょう。"
        if language == "ja"
        else "She was waiting with the children and they were looking for their friend."
    )
    analyzer = FakeDocumentAnalyzer()
    analyzer.fountain = f"Title: Script\n\nINT. ROOM - DAY #1#\n\n@石松\n{spoken}\n"
    content = original.encode()
    if extension == ".fdx":
        content = (
            f"<FinalDraft><Content><Paragraph Type='Action'><Text>{original}</Text></Paragraph></Content></FinalDraft>"
        ).encode()
    elif extension == ".pdf":
        output = BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        writer.write(output)
        content = output.getvalue()
    imported = validate_import(
        "synthetic" + extension, content, 1048576, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.7
    )
    received = []
    cards = (SourceCharacterCard("石松", ("中間カードSENTINEL: 老職人の低い声",)),)

    def extract(material, speakers, on_progress, *, deadline, source_language, ensure_not_cancelled):
        assert material == (content if extension == ".pdf" else imported.text)
        assert speakers == ["石松"], repr(speakers)
        assert source_language == language
        ensure_not_cancelled()
        received.append(("extract", deadline))
        return cards

    original_analyze = analyzer.analyze

    def analyze(*args, source_character_cards=(), **kwargs):
        assert source_character_cards is cards
        received.append(("analyze", kwargs["processing_deadline"]))
        result = original_analyze(*args, **kwargs)
        result.characters[0]["voice_traits"] = "低く落ち着いた職人の声"
        return result

    monkeypatch.setattr(
        analyzer,
        "extract_screenplay_character_cards_pdf" if extension == ".pdf" else "extract_screenplay_character_cards_text",
        extract,
    )
    monkeypatch.setattr(analyzer, "analyze", analyze)
    adapter = FakeNarrativeAdapter(text_kind=SourceKind.SCREENPLAY, pdf_kind=SourceKind.SCREENPLAY)
    analyzer.source_language = adapter.source_language = language
    service, repo, storage, tasks = _service_with_adapter(adapter, analyzer)
    task_id = service.start("owner-1", imported)
    with caplog.at_level(logging.INFO):
        service.run(task_id, content)
    draft = service.drafts.get(task_id)
    assert draft is not None, repr(received)
    assert received[0][0] == "extract" and received[1] == ("analyze", received[0][1])
    view = json.dumps(
        {
            "draft": draft_response(draft).model_dump(mode="json"),
            "events": [e.payload for e in tasks.events_after(task_id, 0)],
            "db": tasks.repository.get(task_id),
        },
        ensure_ascii=False,
    )
    for sentinel in [original, "中間カードSENTINEL", "source_character_cards", "source_anchor"]:
        assert sentinel not in view and sentinel not in caplog.text
    assert "低く落ち着いた職人の声" in view
    assert repo.list_documents(limit=10, offset=0)[1] == 0
    assert payload_count(storage) == 0
    assert adapter.initial_analyses == []


@pytest.mark.parametrize("failure", ["cancel", "deadline", "invalid"])
def test_screenplay_extraction_failure_never_analyzes_or_publishes(failure, monkeypatch):
    import narravant.services.ingestion as ingestion

    analyzer = FakeDocumentAnalyzer()
    service, repo, storage, tasks = _service_with_adapter(analyzer=analyzer)
    imported = validate_import(
        "synthetic.fountain",
        b"INT. ROOM - DAY\n\nAction.",
        1048576,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)

    def extract(*args, ensure_not_cancelled, deadline, **kwargs):
        if failure == "cancel":
            tasks.request_cancel(task_id)
            ensure_not_cancelled()
        if failure == "deadline":
            monkeypatch.setattr(ingestion, "monotonic", lambda: deadline + 1)
            return ()
        raise ValueError("source_voice_trait_evidence_invalid")

    monkeypatch.setattr(analyzer, "extract_screenplay_character_cards_text", extract)
    service.run(task_id, b"INT. ROOM - DAY\n\nAction.")
    assert "analyze" not in analyzer.calls
    assert service.drafts.get(task_id) is None
    assert repo.list_documents(limit=10, offset=0)[1] == 0
    assert payload_count(storage) == 0
    assert tasks.events_after(task_id, 0)[-1].event_type in {"cancelled", "error"}


@pytest.mark.parametrize("invalid", [False, True])
def test_real_source_extractor_in_import_route(monkeypatch, invalid):
    from test_source_voice_traits import make_analyzer

    extractor = make_analyzer()
    extractor.text_reader_source_unit_max_characters = 24000
    extractor.text_reader_source_unit_overlap_characters = 3000
    analyzer = FakeDocumentAnalyzer()
    analyzer.fountain = "Title: Script\n\nINT. ROOM - DAY #1#\n\n@石松\nここで待とう。\n"
    calls = []

    def collect(**kwargs):
        calls.append(kwargs)
        material = json.loads(kwargs["contents"].split("\n")[-1])["source_material"][0]
        anchor = material["anchor"]
        if invalid:
            anchor["end_offset"] += 1
        return SimpleNamespace(
            text=json.dumps(
                {"traits": [{"character_name": "石松", "description": "老職人の低い声", "evidence": anchor}]}
            )
        )

    extractor._collect_stream_text = collect
    monkeypatch.setattr(
        analyzer, "extract_screenplay_character_cards_text", extractor.extract_screenplay_character_cards_text
    )
    received = []
    original_analyze = analyzer.analyze

    def analyze(*args, source_character_cards=(), **kwargs):
        received.extend(source_character_cards)
        return original_analyze(*args, **kwargs)

    monkeypatch.setattr(analyzer, "analyze", analyze)
    service, _, _, tasks = _service_with_adapter(analyzer=analyzer)
    content = "石松は低い声の老職人である。".encode()
    imported = validate_import(
        "synthetic.fountain", content, 1048576, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.7
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, content)
    if invalid:
        assert len(calls) == 2 and not received
        assert service.drafts.get(task_id) is None
        assert tasks.events_after(task_id, 0)[-1].event_type == "error"
    else:
        assert len(calls) == 1
        assert received[0].defining_traits == ("老職人の低い声",)
        assert service.drafts.get(task_id) is not None


def test_import_routes_screenplay_and_prose_correctly() -> None:
    # 1. .fountain -> normalize_screenplay_text -> analyze (no adapter)
    adapter = FakeNarrativeAdapter()
    analyzer = FakeDocumentAnalyzer()
    service, _, _, tasks = _service_with_adapter(adapter, analyzer)
    content = b"Title: Script\n\nINT. SCENE - DAY #1#\n\nAction.\n"
    imported = validate_import(
        "test.fountain",
        content,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, content)
    assert analyzer.calls == ["normalize_screenplay_text", "extract_screenplay_character_cards_text", "analyze"]
    assert adapter.calls == []

    # 2. .fdx -> normalize_screenplay_text -> analyze (no adapter)
    adapter = FakeNarrativeAdapter()
    analyzer = FakeDocumentAnalyzer()
    service, _, _, tasks = _service_with_adapter(adapter, analyzer)
    fdx_content = (
        b"<FinalDraft><Content><Paragraph Type='Scene Heading'>"
        b"<Text>INT. SCENE - DAY</Text></Paragraph></Content></FinalDraft>"
    )
    imported = validate_import(
        "test.fdx",
        fdx_content,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, fdx_content)
    assert analyzer.calls == ["normalize_screenplay_text", "extract_screenplay_character_cards_text", "analyze"]
    assert adapter.calls == []

    # 3. .txt (SCREENPLAY) -> classify_text -> normalize_screenplay_text -> analyze
    adapter = FakeNarrativeAdapter(text_kind=SourceKind.SCREENPLAY)
    analyzer = FakeDocumentAnalyzer()
    service, _, _, tasks = _service_with_adapter(adapter, analyzer)
    txt_content = b"INT. SCENE - DAY\n\nAction."
    imported = validate_import(
        "test.txt",
        txt_content,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, txt_content)
    assert adapter.calls == ["classify_text"]
    assert analyzer.calls == ["normalize_screenplay_text", "extract_screenplay_character_cards_text", "analyze"]

    # 4. .txt (NARRATIVE_PROSE) -> classify_text -> adapt_text -> analyze
    adapter = FakeNarrativeAdapter(text_kind=SourceKind.NARRATIVE_PROSE)
    analyzer = FakeDocumentAnalyzer()
    service, _, _, tasks = _service_with_adapter(adapter, analyzer)
    prose_content = "ある日、主人公は歩いていた。".encode()
    imported = validate_import(
        "novel.txt",
        prose_content,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, prose_content)
    assert adapter.calls == ["classify_text", "adapt_text", "verify_after_analysis"]
    assert analyzer.calls == ["analyze"]
    assert adapter.initial_analyses[0]["metadata"]


@pytest.mark.parametrize(("reason", "parsed_count"), [("scene_heading_mismatch", None), ("scene_count_mismatch", 0)])
def test_import_logs_terminal_scene_validation_reason_without_generated_text(reason, parsed_count, caplog, monkeypatch):
    adapter = FakeNarrativeAdapter()
    error = NarrativeAdaptationError.scene_failure(reason, 1, 2, 2)
    if parsed_count is not None:
        error.context["parsed_scene_count"] = parsed_count

    def fail_adaptation(*args, **kwargs):
        raise NarrativeAdaptationError(
            error.code, "Synthetic private generated text", context=error.context,
        )

    monkeypatch.setattr(adapter, "adapt_text", fail_adaptation)
    service, _, _, tasks = _service_with_adapter(adapter, FakeDocumentAnalyzer())
    content = "合成原稿です。".encode()
    imported = validate_import(
        "novel.txt", content, service.max_size_bytes,
        pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, content)

    terminal = tasks.events_after(task_id, 0)[-1]
    assert terminal.event_type == "error" and terminal.payload["context"] == error.context
    record, = [
        record for record in caplog.records
        if record.name == "narravant.services.ingestion" and record.levelno == logging.ERROR
    ]
    assert f"task_id={task_id}" in record.message
    assert "code=ADAPTATION_VERIFICATION_FAILED" in record.message
    assert f"reason={reason}" in record.message
    assert f"parsed_scene_count={parsed_count}" in record.message
    assert "scene_number=1" in record.message
    assert "revision_count=2" in record.message and "max_retries=2" in record.message
    assert "Synthetic private generated text" not in caplog.text


@pytest.mark.parametrize(
    ("text", "expected_title"),
    [
        ("\ufeff架空の研究棟からの脱出\r\n\r\n研究員は窓の外を見た。", "架空の研究棟からの脱出"),
        ("架空の研究棟からの脱出\n著者：野村美香\n\n研究員は窓の外を見た。", "架空の研究棟からの脱出"),
        ("題名：架空の研究棟からの脱出\n研究員は窓の外を見た。", "架空の研究棟からの脱出"),
        ("研究員は窓の外を見て\n静かに廊下へ出た。", None),
        ("研究員は窓の外を見て\nlooked away\n静かに廊下へ出た。", None),
    ],
)
def test_prose_title_fallback_recognizes_headings(text, expected_title):
    from narravant.services.ingestion import _prose_text_title

    assert _prose_text_title(text) == expected_title


@pytest.mark.parametrize(
    ("kind", "text", "candidate", "author_candidate", "expected_title", "expected_author"),
    [
        pytest.param(
            SourceKind.NARRATIVE_PROSE,
            "\ufeff架空の研究棟からの脱出\r\nMikaNomura\r\n研究員は窓の外を見た。",
            None, "MikaNomura", "架空の研究棟からの脱出", "MikaNomura",
            id="prose-title-fallback",
        ),
        pytest.param(
            SourceKind.SCREENPLAY,
            "創作ノート\n下書き\n『灯台の\n手紙』\n野村美香\n\n無線が鳴った。",
            "灯台の 手紙", "野村美香", "灯台の 手紙", "野村美香",
            id="screenplay-title-and-author",
        ),
        pytest.param(
            SourceKind.NARRATIVE_PROSE,
            "研究員は窓の外を見た。\n\nやがて廊下に足音が近づいた。\n野村\n美香",
            "自動生成した題名", "野村\n美香", "森の石松", None,
            id="unusable-candidates",
        ),
        pytest.param(
            SourceKind.SCREENPLAY,
            "創作ノート\n下書き\n野村美香\n\n無線が鳴った。",
            None, "野村美香", "森の石松", "野村美香",
            id="screenplay-author-only",
        ),
    ],
)
def test_txt_import_preserves_source_title_page_through_save(
    kind, text, candidate, author_candidate, expected_title, expected_author,
):
    adapter = FakeNarrativeAdapter(text_kind=kind)
    adapter.text_title = candidate
    adapter.text_author = author_candidate
    adapter.revised_fountain = "Title: Revised\nAuthor: Generated Name\n\nINT. ROOM - DAY #1#\n\nRevised scene.\n"
    analyzer = FakeDocumentAnalyzer()
    analyzer.fountain = adapter.revised_fountain
    service, _, storage, _ = _service_with_adapter(adapter, analyzer)
    content = text.encode("utf-8")
    imported = validate_import(
        "different-title.txt", content, service.max_size_bytes,
        pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, content)

    draft = draft_response(service.drafts.get(task_id))
    assert draft.title == expected_title
    assert draft.source_fountain.startswith(f"Title: {expected_title}\n")
    expected_author_lines = [f"Author: {expected_author}"] if expected_author else []
    assert [line for line in draft.source_fountain.splitlines() if line.startswith("Author:")] == expected_author_lines
    document_id, _, _ = service.save(task_id, "owner-1")
    stored, _ = storage.read_structured_script(document_id, 1)
    assert stored["metadata"]["title"] == expected_title
    assert stored["source_fountain"] == draft.source_fountain
    assert adapter.calls.count("classify_text") == 1


def test_fountain_import_keeps_the_original_title_page_through_normalization():
    analyzer = FakeDocumentAnalyzer()
    service, _, _, _ = _service_with_adapter(FakeNarrativeAdapter(), analyzer)
    content = b"Title: The Arrival\nAuthors: Maya Park and Sam Reed\n\nINT. ROOM #1#\n\nThe door opens."
    imported = validate_import(
        "source.fountain", content, service.max_size_bytes,
        pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, content)

    draft = draft_response(service.drafts.get(task_id))
    assert draft.title == "The Arrival"
    assert draft.source_fountain.startswith("Title: The Arrival\nAuthor: Maya Park and Sam Reed\n\n")


def test_import_reanalyzes_only_revised_novel_and_verifies_final_analysis_before_publish() -> None:
    adapter = FakeNarrativeAdapter()
    adapter.revised_fountain = "Title: Revised\n\nINT. ROOM - DAY #1#\n\nRevised scene.\n"
    analyzer = FakeDocumentAnalyzer()
    service, repository, storage, tasks = _service_with_adapter(adapter, analyzer)
    content = "原作小説本文。".encode()
    imported = validate_import(
        "novel.txt",
        content,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.7,
    )

    task_id = service.start("owner-1", imported)
    service.run(task_id, content)

    assert analyzer.calls == ["analyze", "analyze"]
    assert analyzer.analyzed_fountains == [adapter.fountain, adapter.revised_fountain]
    assert analyzer.analysis_speed_preferences == [True, False]
    assert len(adapter.initial_analyses) == 2
    assert adapter.calls == ["classify_text", "adapt_text", "verify_after_analysis", "verify_after_analysis"]
    draft = service.drafts.get(task_id)
    assert draft is not None
    assert "Revised scene." in draft.structured["source_fountain"]
    assert "Adapted scene." not in draft.structured["source_fountain"]
    assert repository.list_documents(limit=10, offset=0)[1] == 0
    assert payload_count(storage) == 0
    assert tasks.events_after(task_id, 0)[-1].event_type == "completed"


def test_import_does_not_publish_when_final_analysis_verification_fails() -> None:
    adapter = FakeNarrativeAdapter()
    adapter.revised_fountain = "Title: Revised\n\nINT. ROOM - DAY #1#\n\nRevised scene.\n"
    adapter.fail_final_verification = True
    service, repository, storage, tasks = _service_with_adapter(adapter)
    content = "原作小説本文。".encode()
    imported = validate_import(
        "novel.txt",
        content,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.7,
    )

    task_id = service.start("owner-1", imported)
    service.run(task_id, content)

    assert tasks.events_after(task_id, 0)[-1].event_type == "error"
    assert tasks.events_after(task_id, 0)[-1].payload["code"] == "ADAPTATION_VERIFICATION_FAILED"
    assert service.drafts.get(task_id) is None
    assert repository.list_documents(limit=10, offset=0)[1] == 0
    assert payload_count(storage) == 0

    # 5. .pdf (SCREENPLAY) -> classify_pdf -> normalize_screenplay_pdf -> analyze
    adapter = FakeNarrativeAdapter(pdf_kind=SourceKind.SCREENPLAY)
    analyzer = FakeDocumentAnalyzer()
    service, _, _, tasks = _service_with_adapter(adapter, analyzer)
    pdf_stream = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(pdf_stream)
    pdf_bytes = pdf_stream.getvalue()
    imported = validate_import(
        "script.pdf",
        pdf_bytes,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, pdf_bytes)
    assert adapter.calls == ["classify_pdf"]
    assert analyzer.calls == ["normalize_screenplay_pdf", "extract_screenplay_character_cards_pdf", "analyze"]

    # 6. .pdf (NARRATIVE_PROSE) -> classify_pdf -> adapt_pdf -> analyze
    adapter = FakeNarrativeAdapter(pdf_kind=SourceKind.NARRATIVE_PROSE)
    analyzer = FakeDocumentAnalyzer()
    service, _, _, tasks = _service_with_adapter(adapter, analyzer)
    imported = validate_import(
        "novel.pdf",
        pdf_bytes,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, pdf_bytes)
    assert adapter.calls == ["classify_pdf", "adapt_pdf", "verify_after_analysis"]
    assert analyzer.calls == ["analyze"]


def test_adaptation_source_context_stays_out_of_drafts_events_database_and_logs(caplog) -> None:
    source_text = "合成原文の本文はImport中のメモリにだけ保持します。"
    content = source_text.encode()
    adapter = FakeNarrativeAdapter(text_kind=SourceKind.NARRATIVE_PROSE)
    service, repository, storage, tasks = _service_with_adapter(adapter)
    imported = validate_import(
        "synthetic-novel.txt",
        content,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)

    with caplog.at_level(logging.INFO):
        service.run(task_id, content)

    draft = service.drafts.get(task_id)
    assert draft is not None
    events = [event.payload for event in tasks.events_after(task_id, 0)]
    task = tasks.repository.get(task_id)
    assert task is not None
    persisted_view = json.dumps(
        {
            "draft": draft.structured,
            "events": events,
            "task_payload": task["payload_json"],
            "documents": repository.list_documents(limit=10, offset=0)[0],
            "payload_count": payload_count(storage),  # type: ignore[attr-defined]
        },
        ensure_ascii=False,
    )
    assert source_text not in persisted_view
    assert "source_context" not in persisted_view
    assert source_text not in caplog.text
    assert repository.list_documents(limit=10, offset=0)[1] == 0
    assert payload_count(storage) == 0  # type: ignore[attr-defined]


def test_import_inconclusive_pdf_and_failed_adaptation_emit_terminal_error_without_persistence() -> None:
    pdf_stream = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    writer.write(pdf_stream)
    pdf_bytes = pdf_stream.getvalue()

    # Case A: SOURCE_CLASSIFICATION_INCONCLUSIVE
    class InconclusiveAdapter(FakeNarrativeAdapter):
        def classify_pdf(self, pdf_bytes: bytes, on_progress=None, deadline=None) -> SourceKind:
            raise NarrativeAdaptationError(
                "SOURCE_CLASSIFICATION_INCONCLUSIVE",
                "文書の分類を特定できませんでした。",
            )

    service, repo, storage, tasks = _service_with_adapter(InconclusiveAdapter())
    imported = validate_import(
        "inconclusive.pdf",
        pdf_bytes,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, pdf_bytes)

    event = tasks.events_after(task_id, 0)[-1]
    assert event.event_type == "error"
    assert event.payload["code"] == "SOURCE_CLASSIFICATION_INCONCLUSIVE"
    assert event.payload["retryable"] is False
    assert repo.list_documents(limit=10, offset=0)[1] == 0
    assert payload_count(storage) == 0
    persisted = [e.payload for e in tasks.events_after(task_id, 0)]
    assert all("source_fountain" not in json.dumps(p) for p in persisted)

    # Case B: ADAPTATION_VERIFICATION_FAILED
    class FailedAdaptationAdapter(FakeNarrativeAdapter):
        def adapt_text(
            self,
            text: str,
            on_progress=None,
            ensure_not_cancelled=None,
            deadline=None,
            *,
            source_language: str = "und",
            generation_policy=None,
        ) -> str:
            raise NarrativeAdaptationError(
                "ADAPTATION_VERIFICATION_FAILED",
                "シーン再生成の上限に達しました。",
                context={
                    "reason": "revision_budget_exhausted", "scene_number": 2,
                    "revision_count": 2, "max_retries": 2, "issue_types": ["event_omission"],
                },
            )

    service, repo, storage, tasks = _service_with_adapter(FailedAdaptationAdapter())
    prose_bytes = "原作小説本文".encode()
    imported = validate_import(
        "prose.txt",
        prose_bytes,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, prose_bytes)

    event = tasks.events_after(task_id, 0)[-1]
    assert event.event_type == "error"
    assert event.payload["code"] == "ADAPTATION_VERIFICATION_FAILED"
    assert event.payload["retryable"] is False
    assert event.payload["context"] == {
        "reason": "revision_budget_exhausted", "scene_number": 2,
        "revision_count": 2, "max_retries": 2, "issue_types": ["event_omission"],
    }
    assert repo.list_documents(limit=10, offset=0)[1] == 0
    assert payload_count(storage) == 0
    persisted = [e.payload for e in tasks.events_after(task_id, 0)]
    assert all("source_fountain" not in json.dumps(p) for p in persisted)


def test_compose_enriched_fountain_language_headings():
    from narravant.services.ingestion import compose_enriched_fountain

    # Japanese input
    ja_analysis = CanonicalAnalysis(
        metadata={
            "title": "走れメロス",
            "logline": "メロスは激怒した。",
            "synopsis": "処刑台に向かうメロス。",
            "theme_setting": "信義。根拠は第1シーン",
        },
        emotion_arc={"valence": [4], "tension": [0], "characters": {}},
        characters=[],
        turning_points=[],
    )
    ja_fountain = "INT. ROOM - DAY #1#\n\nメロスは走る。"
    ja_result = compose_enriched_fountain(ja_fountain, ja_analysis)
    assert "# テーマ設定" not in ja_result
    assert "# スクリプト" not in ja_result
    assert "# Theme Setting" not in ja_result
    assert "# Script" not in ja_result

    # English input
    en_analysis = CanonicalAnalysis(
        metadata={
            "title": "A Christmas Carol",
            "logline": "Scrooge is visited by three ghosts.",
            "synopsis": "Ebenezer Scrooge learns kindness.",
            "theme_setting": "Dominant theme candidates are redemption and charity. Evidence: Scene 1.",
        },
        emotion_arc={"valence": [4], "tension": [0], "characters": {}},
        characters=[],
        turning_points=[],
    )
    en_fountain = "INT. OFFICE - DAY #1#\n\nScrooge counts his money."
    en_result = compose_enriched_fountain(en_fountain, en_analysis)
    assert "# Theme Setting" not in en_result
    assert "# Script" not in en_result
    assert "# テーマ設定" not in en_result
    assert "# スクリプト" not in en_result


def test_import_draft_carries_voice_traits_from_analyzer() -> None:
    analyzer = FakeDocumentAnalyzer()
    service, _, _, _ = _service_with_adapter(analyzer=analyzer)
    content = b"Title: Script\n\nINT. SCENE - DAY #1#\n\nAction.\n"
    imported = validate_import(
        "test.fountain",
        content,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, content)

    draft = service.drafts.get(task_id)
    assert draft is not None
    assert draft.structured["narrator"]["voice_traits"] == "講談調の朗々とした語り口"
    assert draft.structured["analysis"]["characters"][0]["voice_traits"] == "若々しく威勢のいい侠客の声"

    res = draft_response(draft)
    assert res.narrator.voice_traits == "講談調の朗々とした語り口"
    assert res.analysis.characters[0].voice_traits == "若々しく威勢のいい侠客の声"


@pytest.mark.asyncio
async def test_import_and_save_pipeline_with_sqlite_library(tmp_path: Path) -> None:
    db = DatabaseManager(str(tmp_path / "library.sqlite3"))
    db.init_schema()
    repository = DocumentRepository(db)
    repository.ensure_user("owner-1", "owner@example.test", "Owner")
    storage = repository
    tasks = TaskManager(TaskRepository(db), ephemeral_events=EphemeralTaskEvents())
    analyzer = FakeDocumentAnalyzer()
    adapter = FakeNarrativeAdapter()
    service = ImportService(
        repository,
        tasks,
        ImportDraftStore(3600),
        analyzer,
        adapter,
        generation_defaults=GenerationDefaults(
            150,
            make_duration_profile(
                scene_pause_ms=3000,
                speaker_change_pause_ms=1000,
                narrator_sentence_pause_ms=1000,
            ),
        ),
        shortening_max_source_characters=1_000_000,
        processing_timeout_seconds=60,
        max_size_bytes=1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.70,
        emotion_arc_max_points=36,
    )

    content = b"Title: Local Test\n\nINT. SCENE - DAY #1#\n\nAction.\n"
    imported = validate_import(
        "local_test.fountain",
        content,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, content)

    draft = service.drafts.get(task_id)
    assert draft is not None
    assert draft.structured["narrator"]["voice_traits"] == "講談調の朗々とした語り口"
    assert draft.structured["analysis"]["characters"][0]["voice_traits"] == "若々しく威勢のいい侠客の声"

    payload = ImportDraftSaveRequest(
        title="Local Saved Script",
        fountain_text=str(draft.structured["source_fountain"]),
        metadata=deepcopy(draft.structured["metadata"]),
        analysis=deepcopy(draft.structured["analysis"]),
        emotion_arc=deepcopy(draft.structured["emotion_arc"]),
        narrator=deepcopy(draft.structured["narrator"]),
        voice_assignments=deepcopy(draft.structured.get("voice_assignments", [])),
    )
    settings = SimpleNamespace(
        gemini_performance_review_max_attempts=2,
        gemini_performance_context_window_max_characters=24000,
        gemini_processing_timeout_seconds=60,
        vertex_ai_processing_timeout_seconds=60,
        file_import_default_max_duration_minutes=150,
        file_import_shortening_max_source_characters=1_000_000,
        playback_scene_pause_duration_ms=3000,
        playback_speaker_change_pause_duration_ms=1000,
        playback_narrator_sentence_pause_duration_ms=1000,
        file_import_max_size_mb=1,
        file_import_pdf_max_pages=100,
        file_import_fdx_max_depth=32,
        file_import_txt_minimum_confidence=0.70,
        emotion_arc_max_points=36,
        sse_poll_interval_milliseconds=100,
        file_import_draft_ttl_seconds=3600,
    )
    save_res = await save_import_draft(
        task_id,
        payload,
        repository,
        tasks,
        service.drafts,
        settings,
        CurrentUser("owner-1", "owner@example.test"),
    )

    doc_id = save_res.document_id
    assert doc_id == draft.document_id
    assert repository.get_document(doc_id) is not None

    local_script_path = tmp_path / "scripts" / doc_id / "v1.json"
    assert not local_script_path.exists()
    assert not (tmp_path / "search_texts").exists()

    stored_json, _ = storage.read_structured_script(doc_id, 1)
    assert stored_json["metadata"]["title"] == "Local Saved Script"
    assert stored_json["narrator"]["voice_traits"] == "講談調の朗々とした語り口"
    assert stored_json["analysis"]["characters"][0]["voice_traits"] == "若々しく威勢のいい侠客の声"


def test_import_service_propagates_source_language() -> None:
    analyzer = FakeDocumentAnalyzer()
    adapter = FakeNarrativeAdapter(text_kind=SourceKind.SCREENPLAY)
    service, _repo, _storage, _tasks = _service_with_adapter(adapter, analyzer=analyzer)

    en_screenplay = (
        b"Title: Storm Cabin\n\n"
        b"INT. CABIN - DAY #1#\n\n"
        b"@MAYA\n"
        b"The river rose, and she knew that her friend must find shelter with the group.\n"
    )
    imported_en = validate_import(
        "storm.fountain",
        en_screenplay,
        1024 * 1024,
        pdf_max_pages=10,
        fdx_max_depth=10,
        txt_minimum_confidence=0.7,
    )
    analyzer.source_language = "en"
    task_en = service.start("owner-1", imported_en)
    service.run(task_en, en_screenplay)
    assert analyzer.normalize_languages == ["en"]
    assert analyzer.analyze_languages == ["en"]

    analyzer.normalize_languages.clear()
    analyzer.analyze_languages.clear()
    ja_screenplay = (
        "Title: 嵐の小屋\n\n"
        "INT. CABIN - DAY #1#\n\n"
        "@マヤ\n"
        "川の水が増えたため、少女は友人と一緒に安全な小屋を探しました。二人は協力しながら出口を見つけました。\n"
    ).encode()
    imported_ja = validate_import(
        "storm_ja.fountain",
        ja_screenplay,
        1024 * 1024,
        pdf_max_pages=10,
        fdx_max_depth=10,
        txt_minimum_confidence=0.7,
    )
    analyzer.source_language = "ja"
    task_ja = service.start("owner-1", imported_ja)
    service.run(task_ja, ja_screenplay)
    assert analyzer.normalize_languages == ["ja"]
    assert analyzer.analyze_languages == ["ja"]

    # Prose novel import test
    adapter_prose = FakeNarrativeAdapter(text_kind=SourceKind.NARRATIVE_PROSE)
    analyzer_prose = FakeDocumentAnalyzer()
    service_prose, _, _, _ = _service_with_adapter(adapter_prose, analyzer=analyzer_prose)

    en_novel = (
        b"The river rose, and Maya knew that her friend must find shelter with the group. "
        b"They were walking toward a small cabin when the wind broke a branch above their heads. "
        b"She held the map while Jon searched for a safer path. Their plan was to wait inside, "
        b"but the door was locked and they had to find another way before the storm arrived."
    )
    imported_en_novel = validate_import(
        "novel_en.txt",
        en_novel,
        1024 * 1024,
        pdf_max_pages=10,
        fdx_max_depth=10,
        txt_minimum_confidence=0.7,
    )
    adapter_prose.source_language = "en"
    task_en_novel = service_prose.start("owner-1", imported_en_novel)
    service_prose.run(task_en_novel, en_novel)
    assert adapter_prose.adapt_languages == ["en"]
    assert analyzer_prose.analyze_languages == ["en"]


def test_import_sentence_in_cue_respects_known_source_speakers() -> None:
    analyzer = FakeDocumentAnalyzer()
    analyzer.fountain = "Title: Test\n\nINT. CABIN - DAY #1#\n\n@MAYA van Meer.\nI am here.\n"
    adapter = FakeNarrativeAdapter(text_kind=SourceKind.SCREENPLAY)

    # 1. Known in source: accepted
    service, repo, storage, tasks = _service_with_adapter(adapter, analyzer=analyzer)
    content_with_known = b"Title: Test\n\nINT. CABIN - DAY #1#\n\n@MAYA van Meer.\nI am here.\n"
    imported_known = validate_import(
        "test.fountain",
        content_with_known,
        1024 * 1024,
        pdf_max_pages=10,
        fdx_max_depth=10,
        txt_minimum_confidence=0.7,
    )
    task_id_1 = service.start("owner-1", imported_known)
    service.run(task_id_1, content_with_known)

    events_1 = tasks.events_after(task_id_1, 0)
    assert events_1[-1].event_type == "completed"
    assert len(analyzer.analyze_languages) == 1

    # 2. Unknown in source: rejected as sentence_in_cue -> INVALID_SCRIPT_STRUCTURE
    analyzer.analyze_languages.clear()
    service2, repo2, storage2, tasks2 = _service_with_adapter(adapter, analyzer=analyzer)
    content_without_known = b"Title: Test\n\nINT. CABIN - DAY #1#\n\n@OTHER\nHello.\n"
    imported_unknown = validate_import(
        "test.fountain",
        content_without_known,
        1024 * 1024,
        pdf_max_pages=10,
        fdx_max_depth=10,
        txt_minimum_confidence=0.7,
    )
    task_id_2 = service2.start("owner-1", imported_unknown)
    service2.run(task_id_2, content_without_known)

    events_2 = tasks2.events_after(task_id_2, 0)
    assert events_2[-1].event_type == "error"
    assert events_2[-1].payload["code"] == "INVALID_SCRIPT_STRUCTURE"
    assert len(analyzer.analyze_languages) == 0


def test_import_fails_on_generated_speech_language_mismatch() -> None:
    analyzer = FakeDocumentAnalyzer()
    analyzer.source_language = "en"
    # Generated fountain has Japanese dialogue
    analyzer.fountain = (
        "Title: Storm Cabin\n\n"
        "INT. CABIN - DAY #1#\n\n"
        "@MAYA\n"
        "川の水が増えたため、少女は友人と一緒に安全な小屋を探しました。二人は協力しながら出口を見つけました。\n"
    )
    adapter = FakeNarrativeAdapter(text_kind=SourceKind.SCREENPLAY)
    service, _repo, _storage, tasks = _service_with_adapter(adapter, analyzer=analyzer)

    # Source is English
    en_screenplay = (
        b"Title: Storm Cabin\n\n"
        b"INT. CABIN - DAY #1#\n\n"
        b"@MAYA\n"
        b"The river rose, and she knew that her friend must find shelter with the group.\n"
    )
    imported = validate_import(
        "storm.fountain",
        en_screenplay,
        1024 * 1024,
        pdf_max_pages=10,
        fdx_max_depth=10,
        txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, en_screenplay)

    events = tasks.events_after(task_id, 0)
    error = events[-1]
    assert error.event_type == "error"
    assert error.payload["code"] == "IMPORT_FAILED"
    assert len(analyzer.analyze_languages) == 0


@pytest.mark.parametrize(
    ("filename", "kind", "invalid_cue_body"),
    [
        ("script.fountain", SourceKind.SCREENPLAY, None),
        ("script.fdx", SourceKind.SCREENPLAY, None),
        ("screenplay.txt", SourceKind.SCREENPLAY, None),
        ("novel.txt", SourceKind.NARRATIVE_PROSE, None),
        ("screenplay.pdf", SourceKind.SCREENPLAY, None),
        ("novel.pdf", SourceKind.NARRATIVE_PROSE, None),
        ("script.fountain", SourceKind.SCREENPLAY, "@MAYA sits on the wooden floor.\nThe shutter rattles."),
        ("script.fountain", SourceKind.SCREENPLAY, "@MAYA\n(quietly)\n\n@JON\nHello."),
    ],
)
def test_all_import_formats_reject_invalid_cue_at_final_boundary(
    filename: str, kind: SourceKind, invalid_cue_body: str | None
) -> None:
    cue_body = invalid_cue_body or "@MAYA stands beside @JON, watching the rain.\nThe shutter rattles."
    invalid_fountain = f"Title: Test\n\nINT. CABIN - DAY #1#\n\n{cue_body}\n"
    analyzer = FakeDocumentAnalyzer()
    analyzer.fountain = invalid_fountain
    adapter = FakeNarrativeAdapter(text_kind=kind, pdf_kind=kind)
    adapter.fountain = invalid_fountain
    service, repo, storage, tasks = _service_with_adapter(adapter, analyzer=analyzer)

    extension = Path(filename).suffix
    if extension == ".pdf":
        pdf_stream = BytesIO()
        writer = PdfWriter()
        writer.add_blank_page(width=72, height=72)
        writer.write(pdf_stream)
        content = pdf_stream.getvalue()
    elif extension == ".fdx":
        content = (
            b'<?xml version="1.0" encoding="UTF-8"?>\n'
            b'<FinalDraft DocumentType="Script" Template="No" Version="1">\n'
            b'<Content><Paragraph Type="Scene Heading"><Text>INT. CABIN - DAY</Text></Paragraph>'
            b'<Paragraph Type="Character"><Text>MAYA</Text></Paragraph>'
            b'<Paragraph Type="Dialogue"><Text>Hello.</Text></Paragraph></Content></FinalDraft>'
        )
    else:
        content = b"Title: Test\n\nINT. CABIN - DAY #1#\n\n@MAYA\nHello.\n"

    imported = validate_import(
        filename,
        content,
        1024 * 1024,
        pdf_max_pages=10,
        fdx_max_depth=10,
        txt_minimum_confidence=0.7,
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, content)

    events = tasks.events_after(task_id, 0)
    assert events[-1].event_type == "error"
    assert events[-1].payload["code"] == "INVALID_SCRIPT_STRUCTURE"
    assert len(analyzer.analyze_languages) == 0
    assert not any(event.event_type == "completed" for event in events)
    assert service.drafts.get(task_id) is None
    assert repo.list_documents(limit=10, offset=0)[1] == 0
    assert payload_count(storage) == 0


@pytest.mark.asyncio
async def test_shortening_options_and_endpoint_reject_invalid_forms_before_creating_a_task(monkeypatch):
    from fastapi import FastAPI

    from narravant.api import dependencies as deps
    from narravant.api import documents as document_api
    from narravant.api.errors import register_error_handlers

    service, repo, storage, tasks = _service()
    isolated = FastAPI()
    isolated.include_router(document_api.router)
    register_error_handlers(isolated)
    settings = SimpleNamespace(
        file_import_default_max_duration_minutes=97,
        file_import_shortening_max_source_characters=80,
        file_import_max_size_mb=1,
        file_import_pdf_max_pages=10,
        file_import_fdx_max_depth=32,
        file_import_txt_minimum_confidence=0.70,
    )
    isolated.dependency_overrides.update(
        {
            deps.get_current_user: lambda: CurrentUser("owner-1", "owner@example.test"),
            deps.get_document_repo: lambda: repo,
            deps.get_storage_client: lambda: storage,
            deps.get_task_manager: lambda: tasks,
            deps.get_import_draft_store: lambda: service.drafts,
            deps.get_import_generation_clients: lambda: lambda: (service.analyzer, service.adapter),
            deps.get_settings: lambda: settings,
        }
    )
    starts = []
    runs = []

    def start_task(owner, imported, **kwargs):
        starts.append((owner, imported, kwargs))
        return "synthetic-task"

    monkeypatch.setattr(service, "start", start_task)
    monkeypatch.setattr(service, "run", lambda task_id, content, *, options: runs.append((content, options)))
    monkeypatch.setattr(document_api, "_import_service", lambda *args: service)
    async with AsyncClient(transport=ASGITransport(app=isolated), base_url="http://synthetic") as client:
        response = await client.get("/api/v1/documents/import/options")
        assert response.status_code == 200
        assert response.json() == {
            "default_max_duration_minutes": 97,
            "min_duration_minutes": 1,
            "max_duration_minutes": 1440,
            "max_instructions_characters": 4000,
            "max_source_characters": 80,
            "max_upload_bytes": 1048576,
        }
        good = ("input.fountain", b"INT. ROOM #1#\n\n@MAYA\nSynthetic line.")
        cases = [
            (good, {"target_duration_minutes": "012"}, 422, "VALIDATION_ERROR"),
            (good, {"target_duration_minutes": "1.0"}, 422, "VALIDATION_ERROR"),
            (good, {"target_duration_minutes": ""}, 422, "VALIDATION_ERROR"),
            (good, {"instructions": "😀" * 4001}, 422, "VALIDATION_ERROR"),
            (good, {"source_title": "\ufeff\u00a0"}, 422, "VALIDATION_ERROR"),
            (good, {"source_title": " \ta"}, 422, "VALIDATION_ERROR"),
            (good, {"source_title": "a\u2028b"}, 422, "VALIDATION_ERROR"),
            (("input.txt", good[1]), {}, 422, "UNSUPPORTED_MEDIA_TYPE"),
            (("input.fountain", b"\xff"), {}, 422, "INVALID_ENCODING"),
            (("input.fountain", good[1] + b"x" * 80), {}, 413, "FILE_TOO_LARGE"),
            (("input.fountain", b"Title: Synthetic input"), {}, 422, "INVALID_SCRIPT_STRUCTURE"),
            (
                ("input.fountain", b"INT. ROOM #1#\n\n@MAYA\n{{secret synthetic input|@@@}}"),
                {},
                422,
                "INVALID_SCRIPT_STRUCTURE",
            ),
        ]
        for file, fields, status, code in cases:
            data = {"source_title": "Synthetic", "target_duration_minutes": "10", **fields}
            response = await client.post("/api/v1/documents/shorten", files={"file": file}, data=data)
            assert response.status_code == status, (fields, response.text)
            assert response.json()["error"]["code"] == code
            assert "secret synthetic input" not in response.text
        assert starts == [] and runs == []
        for form, minutes in (({}, 97), ({"max_duration_minutes": ""}, 97), ({"max_duration_minutes": "12"}, 12)):
            response = await client.post("/api/v1/documents/import", files={"file": good}, data=form)
            assert response.status_code == 202
            assert runs[-1][1].policy.limit.max_seconds == minutes * 60
        response = await client.post(
            "/api/v1/documents/import", files={"file": good}, data={"max_duration_minutes": " "}
        )
        assert response.status_code == 422
        assert len(starts) == len(runs) == 3

        source = good[1] + b" " * (80 - len(good[1]))
        response = await client.post(
            "/api/v1/documents/shorten",
            files={"file": ("input.fountain", source)},
            data={
                "source_title": "\ufeff" + "😀" * 200 + "\u3000",
                "target_duration_minutes": "1440",
                "source_language": "en",
                "instructions": "😀" * 4000,
            },
        )
        assert response.status_code == 202
        assert response.json()["task_type"] == "document_shortening"
        assert starts[-1][1].filename == "shortened.fountain"
        assert runs[-1][0] == source
        assert runs[-1][1].source_title == "😀" * 200
        assert runs[-1][1].source_language == "en"

        baseline = runs[0][1].policy
        for instructions in ("", " \r\n\t", "\u3000\ufeff\u2028"):
            response = await client.post(
                "/api/v1/documents/import", files={"file": good}, data={"instructions": instructions}
            )
            assert response.status_code == 202
            assert runs[-1][1].policy == baseline

        settled = len(starts)
        private_text = "synthetic private instruction"
        for file, instructions in (
            (good, "😀" * 4001 + private_text),
            (good, " \x00" + private_text),
            (good, "\v"),
            (("backup.JSON", _native_bytes()), private_text),
        ):
            response = await client.post(
                "/api/v1/documents/import", files={"file": file}, data={"instructions": instructions}
            )
            assert response.status_code == 422
            assert response.json()["error"]["code"] == "VALIDATION_ERROR"
            assert private_text not in response.text
        assert len(starts) == len(runs) == settled

        instructions = " \t" + "😀" * 3997 + "\n"
        for file, value in ((good, instructions), (("backup.JSON", _native_bytes()), "\ufeff\u3000")):
            response = await client.post(
                "/api/v1/documents/import", files={"file": file}, data={"instructions": value}
            )
            assert response.status_code == 202
            assert runs[-1][1].policy.instructions == (instructions if file == good else "")
        assert instructions not in repr(runs[-2][1])


def test_shortening_is_a_new_ephemeral_draft_and_save_excludes_report():
    from narravant.domain.import_duration import GenerationOptions, GenerationPolicy
    from narravant.services.import_duration import make_duration_limit

    analyzer = FakeDocumentAnalyzer()
    analyzer.classify_text_source = lambda *args, **kwargs: pytest.fail("reuse the existing model decision")
    adapter = NoGeminiAdapter()
    service, repo, storage, tasks = _service_with_adapter(adapter, analyzer=analyzer)
    source = (
        b"INT. CABIN - DAY #1#\n\n@MAYA\nThe river rose, and she knew that the group with her would need shelter.\n"
    )
    imported = validate_import(
        "shortened.fountain",
        source,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.70,
    )
    native_content = _native_bytes()
    native = validate_import(
        "original.json",
        native_content,
        service.max_size_bytes,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.70,
    )
    original_task = service.start("owner-1", native)
    service.run(original_task, native_content)
    assert service.drafts.get(original_task).generation_report is None
    original_id, _, _ = service.save(original_task, "owner-1")
    original_row = deepcopy(repo.get_document(original_id))
    original_payload, original_generation = storage.read_structured_script(original_id, 1)
    profile = make_duration_profile(scene_pause_ms=3000, speaker_change_pause_ms=1000, narrator_sentence_pause_ms=1000)
    options = GenerationOptions(GenerationPolicy("shorten", make_duration_limit(10, profile), ""), "Original", "en")
    task_id = service.start("owner-1", imported, operation="shorten")
    service.run(task_id, source, options=options)
    task = tasks.repository.get(task_id)
    assert task["task_type"] == "document_shortening" and task["status"] == "completed"
    assert set(json.loads(task["payload_json"])) == {"filename", "document_id"}
    draft = service.drafts.get(task_id)
    assert draft is not None and repo.get_document(draft.document_id) is None
    assert draft_response(draft).generation_report.reason_codes == ["already_within_limit"]
    assert "generation_report" not in draft.structured
    with pytest.raises(KeyError):
        service.save(task_id, "other-owner")
    assert service.drafts.get(task_id) is draft
    document_id, _, _ = service.save(task_id, "owner-1")
    stored, _ = storage.read_structured_script(document_id, 1)
    assert document_id == draft.document_id and document_id != original_id
    assert stored["metadata"]["title"] == "Original (Shortened)"
    assert stored["source_language"] == "en"
    assert "generation_report" not in stored
    assert repo.get_document(original_id) == original_row
    source_now, source_generation = storage.read_structured_script(original_id, 1)
    assert source_now == original_payload and source_generation == original_generation


@pytest.mark.parametrize(
    "dialogue",
    ["[[listener:B]]\nThis road |yes| leads home.", "The sign read ١."],
    ids=["overlapping-reaction", "unsupported-digit"],
)
def test_shortening_without_instructions_keeps_unestimated_source(monkeypatch, dialogue):
    from narravant.domain.import_duration import GenerationOptions, GenerationPolicy
    from narravant.services.import_duration import make_duration_limit

    analyzer = FakeDocumentAnalyzer()
    analyzed = []
    analyze = analyzer.analyze

    def record_analyze(fountain, *args, **kwargs):
        analyzed.append(fountain)
        return analyze(fountain, *args, **kwargs)

    monkeypatch.setattr(analyzer, "analyze", record_analyze)
    service, repo, _, tasks = _service_with_adapter(NoGeminiAdapter(), analyzer=analyzer)
    fountain = f"INT. CABIN #1#\n\n@A\n{dialogue}\n"
    content = fountain.encode()
    imported = validate_import(
        "shortened.fountain",
        content,
        service.max_size_bytes,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.70,
    )
    options = GenerationOptions(
        GenerationPolicy("shorten", make_duration_limit(10, service.generation_defaults.profile), ""),
        "Original",
    )
    task_id = service.start("owner-1", imported, operation="shorten")
    service.run(task_id, content, options=options)

    assert tasks.repository.get(task_id)["status"] == "completed"
    assert analyzed == [fountain]
    draft = service.drafts.get(task_id)
    assert draft is not None and repo.get_document(draft.document_id) is None
    assert dialogue in draft.structured["source_fountain"]
    report = draft_response(draft).generation_report
    assert report.status == "unavailable"
    assert report.estimated_seconds is None
    assert report.reason_codes == ["estimate_unavailable"]


def test_shortening_report_uses_final_performance_pauses_without_another_revision():
    from narravant.domain.import_duration import GenerationOptions, GenerationPolicy
    from narravant.services.import_duration import make_duration_limit

    analyzer = FakeDocumentAnalyzer()
    analyzer.source_language = "en"
    service, _, _, tasks = _service_with_adapter(NoGeminiAdapter(), analyzer=analyzer)
    text = "INT. CABIN - DAY #1#\n\n@MAYA\n" + "She was with them " * 36 + "Then the tide rose"
    imported = validate_import(
        "synthetic.fountain",
        text.encode(),
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.70,
    )
    analyzed = []
    analyze = analyzer.analyze

    def record_analyze(fountain, *args, **kwargs):
        analyzed.append((fountain, kwargs))
        return analyze(fountain, *args, **kwargs)

    def add_pause(fountain, analysis, **kwargs):
        assert analysis.metadata["title"] == "Script (Shortened)"
        return fountain.strip() + " <long pause>\n"

    analyzer.analyze = record_analyze
    service.performance_reviewer = SimpleNamespace(review_performance=add_pause)
    opts = GenerationOptions(
        GenerationPolicy("shorten", make_duration_limit(1, service.generation_defaults.profile), ""),
        "Script",
    )
    task = service.start("owner-1", imported, operation="shorten")
    service.run(task, text.encode(), options=opts)
    assert tasks.repository.get(task)["status"] == "completed"
    draft = service.drafts.get(task)
    assert draft.generation_report.status == "above_limit"
    assert draft.generation_report.reason_codes == ["time_limit_not_met"]
    assert analyzed[0][0] == text and len(analyzed) == 1
    assert analyzed[0][1]["source_filename"] is None
    assert analyzed[0][1]["source_character_cards"] == ()
    assert draft.structured["source"]["filename"] == "shortened.fountain"


@pytest.mark.parametrize("status", ["within_limit", "above_limit", "unavailable"])
def test_screenplay_import_estimates_normalized_fountain_before_deciding_to_reconstruct(monkeypatch, status):
    from narravant.services import ingestion

    original = b"INT. CABIN #1#\n\n@OLD SPEAKER\nSynthetic original."
    lines = {
        "within_limit": "The normalized scene begins.",
        "above_limit": "Long normalized content. " * 100,
        "unavailable": "Visible digits ١.",
    }
    analyzer = FakeDocumentAnalyzer()
    analyzer.fountain = f"INT. CABIN #1#\n\n@NEW SPEAKER\n{lines[status]}"
    adapter = FakeNarrativeAdapter()
    service, _, _, tasks = _service_with_adapter(adapter, analyzer)
    service.generation_defaults = replace(service.generation_defaults, default_max_duration_minutes=1)
    observed = []

    def reconstruct(fountain, *, generation_policy, **kwargs):
        observed.append(fountain)
        assert generation_policy.limit.max_seconds == 60
        return AdaptationResult(
            fountain="INT. CABIN #1#\n\n@NEW SPEAKER\nA concise scene.",
            source_context=SourceContext.from_text(fountain, ()),
        )

    validation = []
    validate = ingestion.validate_generated_fountain_cues

    def capture(fountain, *, known_source_speakers, strict_speaker_names):
        validation.append((fountain, known_source_speakers))
        return validate(
            fountain, known_source_speakers=known_source_speakers, strict_speaker_names=strict_speaker_names
        )

    adapter.adapt_script = reconstruct
    monkeypatch.setattr(ingestion, "validate_generated_fountain_cues", capture)
    imported = validate_import(
        "script.fountain",
        original,
        service.max_size_bytes,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.70,
    )
    task = service.start("owner-1", imported)
    service.run(task, original)
    assert tasks.repository.get(task)["status"] == "completed"
    assert validation[0] == (analyzer.fountain, ["OLD SPEAKER"])
    report = service.drafts.get(task).generation_report
    if status == "above_limit":
        assert observed == [analyzer.fountain]
        assert validation[1][1] == ["NEW SPEAKER"]
        assert "extract_screenplay_character_cards_text" not in analyzer.calls
        assert report.status == "within_limit"
    else:
        assert observed == []
        assert validation == [(analyzer.fountain, ["OLD SPEAKER"])]
        assert "extract_screenplay_character_cards_text" in analyzer.calls
        assert report.status == status


_INSTRUCTION_FIXTURES = Path(__file__).parent / "fixtures" / "import-content-instructions"
_INSTRUCTION_CASES = json.loads((_INSTRUCTION_FIXTURES / "cases.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", _INSTRUCTION_CASES, ids=lambda case: case["filename"])
def test_import_instructions_baseline_preserves_existing_routes(case):
    from narravant.domain.import_duration import GenerationOptions, GenerationPolicy
    from narravant.services.import_duration import make_duration_limit

    filename = case["filename"]
    content = (_INSTRUCTION_FIXTURES / filename).read_bytes()
    is_novel = case["kind"] == "novel"
    kind = SourceKind.NARRATIVE_PROSE if is_novel else SourceKind.SCREENPLAY
    fixture_fountain = (
        "INT. CABIN #1#\n\n@MAYA\n彼女は川の近くで青い鍵を見つけました。"
        if case["language"] == "ja"
        else "INT. CABIN #1#\n\n@MAYA\nShe found the key when she walked down to the river."
    )
    traces = []
    for explicit_empty in (False, True):
        analyzer = FakeDocumentAnalyzer()
        analyzer.fountain = fixture_fountain
        adapter = FakeNarrativeAdapter(text_kind=kind, pdf_kind=kind)
        adapter.fountain = fixture_fountain
        verify = adapter.verify_after_analysis

        def verify_with_unsolicited_note(*args, verify=verify, **kwargs):
            return replace(verify(*args, **kwargs), generation_notes=("Synthetic planning summary.",))

        adapter.verify_after_analysis = verify_with_unsolicited_note
        service, _, _, tasks = _service_with_adapter(adapter, analyzer)
        imported = validate_import(
            filename, content, service.max_size_bytes, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.7
        )
        task = service.start("owner-1", imported)
        options = None
        if explicit_empty:
            defaults = service.generation_defaults
            limit = make_duration_limit(defaults.default_max_duration_minutes, defaults.profile)
            options = GenerationOptions(GenerationPolicy("import", limit, ""))
        service.run(task, content, options=options)
        assert tasks.repository.get(task)["status"] == "completed"
        draft = service.drafts.get(task)
        assert draft is not None and draft.generation_report.limit_seconds == 150 * 60
        assert not draft.generation_report.notes
        traces.append((adapter.calls, analyzer.calls, draft.structured["source_fountain"]))

    assert traces[0] == traces[1]
    if is_novel:
        media = "pdf" if Path(filename).suffix == ".pdf" else "text"
        assert traces[0][0] == [f"classify_{media}", f"adapt_{media}", "verify_after_analysis"]
    else:
        assert traces[0][0] == []
        assert "normalize_screenplay_text" in traces[0][1]


@pytest.mark.parametrize(
    ("filename", "fixture"),
    [("source.fountain", "pump.fountain"), ("source.fdx", "lantern.fdx"),
     ("source.txt", "pump.fountain"), ("source.pdf", "window.pdf")],
)
def test_screenplay_import_instructions_trigger_reconstruction_of_normalized_source(filename, fixture, monkeypatch):
    from narravant.domain.import_duration import GenerationOptions, GenerationPolicy
    from narravant.services.import_duration import make_duration_limit

    content = (_INSTRUCTION_FIXTURES / fixture).read_bytes()
    analyzer = FakeDocumentAnalyzer()
    analyzer.fountain = (
        "INT. CABIN #1#\n\n@MAYA\n彼女は川の近くで鍵を見つけました。"
        if fixture == "pump.fountain"
        else "INT. CABIN #1#\n\n@MAYA\nShe found the key when she walked down to the river."
    )
    adapter = FakeNarrativeAdapter(text_kind=SourceKind.SCREENPLAY, pdf_kind=SourceKind.SCREENPLAY)
    service, repo, storage, tasks = _service_with_adapter(adapter, analyzer)
    limit = make_duration_limit(150, service.generation_defaults.profile)
    policy = GenerationPolicy("import", limit, "Synthetic request")
    notes = ("The agreed ending was kept.",)
    reconstructions = []

    def reconstruct(fountain, *, generation_policy, **kwargs):
        reconstructions.append((fountain, generation_policy))
        return AdaptationResult(
            fountain=fountain, source_context=SourceContext.from_text(fountain, ()), generation_notes=notes,
        )

    monkeypatch.setattr(adapter, "adapt_script", reconstruct, raising=False)
    imported = validate_import(
        filename, content, service.max_size_bytes, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.7
    )
    task = service.start("owner-1", imported)
    service.run(task, content, options=GenerationOptions(policy))

    assert reconstructions == [(analyzer.fountain, policy)]
    row = tasks.repository.get(task)
    assert row["status"] == "completed" and policy.instructions not in row["payload_json"]
    draft = service.drafts.get(task)
    assert draft is not None and repo.get_document(draft.document_id) is None
    assert draft.generation_report.notes == list(notes)
    assert "generation_report" not in draft.structured
    assert "extract_screenplay_character_cards_text" not in analyzer.calls
    assert "extract_screenplay_character_cards_pdf" not in analyzer.calls
    persisted_events = json.dumps(tasks.repository.events_after(task, 0))
    assert policy.instructions not in persisted_events and notes[0] not in persisted_events
    document_id, _, _ = service.save(task, "owner-1")
    stored, _ = storage.read_structured_script(document_id, 1)
    encoded = json.dumps(stored)
    assert "generation_report" not in stored and policy.instructions not in encoded and notes[0] not in encoded


@pytest.mark.parametrize(
    ("line", "language", "suffix", "reason_codes"),
    [
        ("She was with the group, and her brother followed.", "en", " (Shortened)", []),
        ("She was with the group at gate ١, and her brother followed.", "en", " (Shortened)", ["estimate_unavailable"]),
        ("青い空が広がっていて、みんなで桟橋に向かいました。", "ja", "（短縮版）", []),
        ("Go.", "und", "（短縮版）", []),
    ],
)
def test_current_fountain_can_be_shortened_twice_without_the_original_file(line, language, suffix, reason_codes):
    from narravant.core.fountain import FountainParser
    from narravant.domain.import_duration import GenerationOptions, GenerationPolicy
    from narravant.services.import_duration import make_duration_limit

    analyzer = FakeDocumentAnalyzer()
    analyzer.source_language = language
    adapter = FakeNarrativeAdapter()
    service, repo, storage, tasks = _service_with_adapter(adapter, analyzer)
    current_fountain = (
        f"Title: Current\nAuthor: Sam Reed\n\nINT. ROOM #1#\n\n@MAYA\n(quietly)\n{line} <long pause> " + "{{Test|A I}}."
    )
    title = "\ufeff" + "X" * 200 + "\u00a0"
    captures = []
    analysis_options = []
    analyze = analyzer.analyze

    def adapt(fountain, *, generation_policy, source_language, **kwargs):
        captures.append(fountain)
        assert generation_policy.instructions == "Keep the scene."
        assert source_language == language
        return AdaptationResult(
            fountain=fountain.replace("Author: Sam Reed\n", ""),
            source_context=SourceContext.from_text(fountain, ()),
            generation_notes=("Retained the scene.",),
        )

    def capture_analysis(fountain, *args, **kwargs):
        analysis_options.append(kwargs)
        assert "{{Test|A I}}" in fountain and "<long pause>" in fountain and "(quietly)" in fountain
        return analyze(fountain, *args, **kwargs)

    adapter.adapt_script = adapt
    analyzer.analyze = capture_analysis
    policy = GenerationPolicy(
        "shorten", make_duration_limit(150, service.generation_defaults.profile), "Keep the scene."
    )
    document_ids = set()
    for _ in range(2):
        content = current_fountain.encode()
        validated = validate_import(
            "ignored-original-name.fountain",
            content,
            service.max_size_bytes,
            pdf_max_pages=100,
            fdx_max_depth=32,
            txt_minimum_confidence=0.70,
        )
        task_id = service.start("owner-1", validated, operation="shorten")
        service.run(task_id, content, options=GenerationOptions(policy, title))
        assert tasks.repository.get(task_id)["status"] == "completed"
        draft = service.drafts.get(task_id)
        report = draft_response(draft).generation_report
        assert report.notes == ["Retained the scene."]
        assert report.reason_codes == reason_codes
        assert captures[-1] == current_fountain
        current_fountain = draft.structured["source_fountain"]
        title = draft.structured["metadata"]["title"]
        assert len(title) == 200 and title.endswith(suffix)
        assert FountainParser.parse(current_fountain).metadata.title == title
        assert FountainParser.parse(current_fountain).metadata.raw_key_values["author"] == "Sam Reed"
        document_ids.add(draft.document_id)
    assert len(document_ids) == 2
    assert all(call["source_filename"] is None for call in analysis_options)
    assert analyzer.analysis_speed_preferences == [True, True]
    assert adapter.calls == ["verify_after_analysis", "verify_after_analysis"]
    assert analyzer.calls == ["analyze", "analyze"]
    assert repo.list_documents(limit=10, offset=0)[1] == 0
    assert payload_count(storage) == 0


def test_lighthouse_import_uses_spoken_language_for_generated_directions():
    source = (
        "Title: Night at the Lighthouse\n\nINT. LIGHTHOUSE - NIGHT\n\n@NARRATOR\n"
        "Mina, a lighthouse keeper in her twenties, opened the window overlooking the bay.\n\n"
        "@MINA\nThere! Two blue lights.\n\n@NARRATOR\nBeyond the waves, the blue lights drew closer.\n\n"
        "@MINA\n(静かに)\nWelcome home.\n"
    )
    analyzer = FakeDocumentAnalyzer()
    analyzer.source_language = "en"
    analyzer.fountain = source.replace("NIGHT", "NIGHT #1#").replace("There!", "(驚いて)\nThere!")
    service, *_ = _service_with_adapter(FakeNarrativeAdapter(), analyzer)
    reviews = []

    class Reviewer:
        def review_performance(self, fountain, analysis, **kwargs):
            reviews.append(kwargs["source_language"])
            return fountain

    service.performance_reviewer = Reviewer()
    content = source.encode()
    imported = validate_import(
        "english.fountain", content, 1048576, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.7
    )
    task_id = service.start("owner-1", imported)
    service.run(task_id, content)
    assert analyzer.normalize_languages == ["en"]
    assert reviews == ["en"]
    draft = draft_response(service.drafts.get(task_id))
    assert draft.source_language == "en"
    assert "(驚いて)" not in draft.source_fountain
    assert "(静かに)\nWelcome home." in draft.source_fountain
    assert "There! Two blue lights." in draft.source_fountain


def test_und_from_model_is_not_reclassified_from_english_dialogue():
    analyzer = FakeDocumentAnalyzer()
    analyzer.source_language = "und"
    analyzer.fountain = "INT. ROOM - DAY #1#\n\n@MAYA\nThe river rose and she was with her friends in the garden."
    service, *_ = _service_with_adapter(FakeNarrativeAdapter(), analyzer)
    content = analyzer.fountain.encode()
    imported = validate_import(
        "mixed.fountain", content, 1048576, pdf_max_pages=100, fdx_max_depth=32, txt_minimum_confidence=0.7,
    )
    task = service.start("owner-1", imported)
    service.run(task, content)
    assert analyzer.analyze_languages == ["und"]
    assert draft_response(service.drafts.get(task)).source_language == "und"
