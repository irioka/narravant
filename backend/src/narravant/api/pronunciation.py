"""Owner-scoped, explicit dictionary proposal and offline resolution endpoints."""

from __future__ import annotations

from dataclasses import asdict
from hashlib import sha256
from time import monotonic
from typing import Annotated, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException
from pydantic import Field

from narravant.api.authorization import (
    authorize_document_read,
    authorize_document_write,
    document_not_found,
    task_not_found,
)
from narravant.api.dependencies import (
    CurrentUser,
    get_current_user,
    get_document_analyzer,
    get_document_repo,
    get_import_draft_store,
    get_settings,
    get_task_manager,
    require_gemini_credentials,
)
from narravant.api.schemas import TaskAcceptedResponse
from narravant.core.content_language import SourceLanguage, speech_language_code
from narravant.core.fountain import FountainParser
from narravant.core.settings import Settings
from narravant.db.database import DocumentRepository
from narravant.domain.pronunciation import PronunciationDictionary, ReadingModel
from narravant.domain.tasks import TaskStateError, TaskStatus
from narravant.services.gemini_access import gemini_task_error
from narravant.services.ingestion import ImportDraftStore
from narravant.services.pronunciation import resolve_readings
from narravant.services.pronunciation_generation import PronunciationCancelled, PronunciationGenerationService
from narravant.services.tasks import TaskManager

router = APIRouter(prefix="/api/v1/pronunciation-dictionaries", tags=["pronunciation"])


class DocumentContext(ReadingModel):
    type: Literal["document"]
    document_id: str = Field(min_length=1, max_length=128)


class ImportContext(ReadingModel):
    type: Literal["import"]
    import_task_id: str = Field(min_length=1, max_length=128)


class DictionaryRequest(ReadingModel):
    context: Annotated[DocumentContext | ImportContext, Field(discriminator="type")]
    source_fountain: str = Field(min_length=1, max_length=8_000_000)
    source_language: SourceLanguage | None = None
    pronunciation_dictionary: PronunciationDictionary


class SourceSpanResponse(ReadingModel):
    source_start: int
    source_end: int
    text_start: int
    text_end: int


class ResolvedUtteranceResponse(ReadingModel):
    scene_number: int
    utterance_index: int
    playback_utterance_index: int
    text: str
    utterance_sha256: str
    source_spans: list[SourceSpanResponse]


class DiagnosticResponse(ReadingModel):
    entry_id: str
    reason: str
    scene_number: int
    utterance_index: int


class DictionaryResolutionResponse(ReadingModel):
    source_sha256: str
    utterances: list[ResolvedUtteranceResponse]
    diagnostics: list[DiagnosticResponse]


def authorize_context(payload, user, repo, drafts, *, write=False):
    if payload.context.type == "document":
        access = (authorize_document_write if write else authorize_document_read)(
            repo, payload.context.document_id, user
        )
        if access.document["owner_user_id"] != user.user_id:
            raise document_not_found()
    else:
        draft = drafts.get(payload.context.import_task_id)
        if draft is None or draft.owner_user_id != user.user_id:
            raise task_not_found()


@router.post("/resolve", response_model=DictionaryResolutionResponse)
async def resolve_dictionary(
    payload: DictionaryRequest,
    user: Annotated[CurrentUser, Depends(get_current_user)],
    repo: Annotated[DocumentRepository, Depends(get_document_repo)],
    drafts: Annotated[ImportDraftStore, Depends(get_import_draft_store)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> dict:
    authorize_context(payload, user, repo, drafts)
    _validate_size(payload, settings)
    parsed = FountainParser.parse(payload.source_fountain)
    dictionary = payload.pronunciation_dictionary.model_copy(deep=True)

    utterances, diagnostics, matched = [], [], set()

    from narravant.services.playback import PlannedUtterance
    from narravant.services.pronunciation import prepare_pronunciation_segment
    from narravant.services.speech_segments import build_speech_segments

    for u in parsed.all_utterances():
        digest = sha256(u.text.encode()).hexdigest()
        try:
            resolution = resolve_readings(u, dictionary, language_code=speech_language_code(payload.source_language))
        except ValueError as exc:
            raise HTTPException(422, "pronunciation_resolution_limit") from exc
        matched.update(h.entry_id for h in resolution.hints)
        matched.update(d.entry_id for d in resolution.diagnostics)
        diagnostics.extend(asdict(d) for d in resolution.diagnostics)
        utterances.append(
            {
                "scene_number": u.scene_number,
                "utterance_index": u.utterance_index,
                "playback_utterance_index": u.utterance_index
                + (
                    1
                    if FountainParser.spoken_scene_heading(
                        next(s.heading for s in parsed.scenes if s.scene_number == u.scene_number)
                    )
                    else 0
                ),
                "text": u.text,
                "utterance_sha256": digest,
                "source_spans": [asdict(s) for s in u.source_spans],
            }
        )
        planned = PlannedUtterance(
            u.scene_number,
            u.utterance_index,
            u.speaker,
            u.target_type,
            u.text,
            "Kore",
            reading_hints=resolution.hints,
            performance_direction=u.performance_direction,
        )
        for segment in build_speech_segments(planned):
            try:
                sent = prepare_pronunciation_segment(segment, resolution.hints)
                diagnostics.extend(
                    {**asdict(d), "scene_number": u.scene_number, "utterance_index": u.utterance_index}
                    for d in sent.reading_diagnostics
                )
            except ValueError as exc:
                reason = (
                    "replacement_budget"
                    if str(exc) == "pronunciation_preflight_failed:replacement_budget"
                    else "style_budget"
                )
                diagnostics.extend(
                    {
                        "entry_id": h.entry_id,
                        "reason": reason,
                        "scene_number": u.scene_number,
                        "utterance_index": u.utterance_index,
                    }
                    for h in resolution.hints
                )
    for entry in dictionary.entries:
        if str(entry.id) not in matched:
            diagnostics.append(
                {"entry_id": str(entry.id), "reason": "no_target", "scene_number": 0, "utterance_index": 0}
            )
    return {
        "source_sha256": sha256(payload.source_fountain.encode()).hexdigest(),
        "utterances": utterances,
        "diagnostics": diagnostics,
    }


def _validate_size(payload, settings):
    if len(payload.source_fountain.encode()) > settings.file_import_max_size_mb * 1024 * 1024:
        raise HTTPException(422, "source_too_large")


@router.post(
    "/generations",
    response_model=TaskAcceptedResponse,
    status_code=202,
    dependencies=[Depends(require_gemini_credentials)],
)
async def generate_dictionary(
    payload: DictionaryRequest,
    background: BackgroundTasks,
    user: Annotated[CurrentUser, Depends(get_current_user)],
    repo: Annotated[DocumentRepository, Depends(get_document_repo)],
    drafts: Annotated[ImportDraftStore, Depends(get_import_draft_store)],
    settings: Annotated[Settings, Depends(get_settings)],
    tasks: Annotated[TaskManager, Depends(get_task_manager)],
) -> TaskAcceptedResponse:
    authorize_context(payload, user, repo, drafts, write=True)
    _validate_size(payload, settings)
    task_id = tasks.create(
        user.user_id,
        "pronunciation_dictionary",
        None,
        {"source_sha256": sha256(payload.source_fountain.encode()).hexdigest()},
    )
    snapshot = payload.model_copy(deep=True)

    def run():
        def cancelled():
            row = tasks.repository.get(task_id)
            return row is None or row["status"] in {TaskStatus.CANCEL_REQUESTED.value, TaskStatus.CANCELLED.value}

        try:
            if cancelled():
                raise PronunciationCancelled()
            tasks.start(task_id)
            analyzer = get_document_analyzer(settings)
            result = PronunciationGenerationService(analyzer).generate(
                snapshot.source_fountain,
                snapshot.pronunciation_dictionary,
                source_language=snapshot.source_language,
                processing_deadline=monotonic() + settings.gemini_processing_timeout_seconds,
                should_cancel=cancelled,
                max_source_bytes=settings.file_import_max_size_mb * 1024 * 1024,
                on_progress=lambda done, total: tasks.publish(
                    task_id,
                    "progress",
                    {
                        "phase": "pronunciation_dictionary",
                        "percentage": int(done * 100 / total),
                        "message": f"読み候補を作成しています ({done}/{total})",
                    },
                ),
            )
            tasks.complete_ephemeral_result(
                task_id,
                {"pronunciation_dictionary": result.model_dump(mode="json")},
                settings.file_import_draft_ttl_seconds,
            )
        except (PronunciationCancelled, TaskStateError):
            if cancelled():
                row = tasks.repository.get(task_id)
                if row and row["status"] == TaskStatus.CANCEL_REQUESTED.value:
                    tasks.cancel(task_id, "読み候補の作成をキャンセルしました。")
            else:
                tasks.fail(
                    task_id,
                    {"code": "GENERATION_FAILED", "message": "読み候補を作成できませんでした。", "retryable": True},
                )
        except Exception as exc:
            if cancelled():
                row = tasks.repository.get(task_id)
                if row and row["status"] == TaskStatus.CANCEL_REQUESTED.value:
                    tasks.cancel(task_id, "読み候補の作成をキャンセルしました。")
            else:
                tasks.fail(
                    task_id,
                    gemini_task_error(exc)
                    or {"code": "GENERATION_FAILED", "message": "読み候補を作成できませんでした。", "retryable": True},
                )

    background.add_task(run)
    return TaskAcceptedResponse(task_id=task_id, task_type="pronunciation_dictionary")
