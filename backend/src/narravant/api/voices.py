"""API endpoint for Voice Design (voice creation)."""

from __future__ import annotations

import asyncio
import logging
from dataclasses import replace
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field

from narravant.api.authorization import authorize_document_write
from narravant.api.dependencies import (
    CurrentUser,
    get_current_user,
    get_document_repo,
    get_local_voice_usage_service,
    get_tts_client,
    get_voice_design_client,
    get_voice_management_service,
    get_voice_naming_service,
    get_voice_registry_repo,
    require_gemini_credentials,
)
from narravant.api.errors import ApiError, ApiErrorCode, ApiErrorEnvelope
from narravant.api.voice_schemas import VoiceListResponse, VoiceRegistryLabel, VoiceSummary, VoiceUsageResponse
from narravant.db.database import DocumentRepository
from narravant.db.voice_registry import VoiceRegistryRepository
from narravant.domain.voice_cast import VoiceCast, design_gender
from narravant.services.gemini_access import GeminiAccessFailure, gemini_task_error
from narravant.services.speech_segments import SegmentVoice, SpeechSegment
from narravant.services.tts import TtsClient, TtsError
from narravant.services.voice_design import VoiceDesignClient, VoiceDesignError
from narravant.services.voice_design_errors import safe_provider_code, safe_provider_status
from narravant.services.voice_management import VoiceCatalog, VoiceManagementError, VoiceManagementService
from narravant.services.voice_models import StoredVoiceRecord, canonical_voice_id, utc_iso
from narravant.services.voice_naming import VoiceNamingError, VoiceNamingService
from narravant.services.voice_prompt_guidance import split_voice_traits

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/documents", tags=["voices"])
draft_router = APIRouter(prefix="/api/v1/voices", tags=["voices"])
VOICE_API_ERROR_RESPONSES = {code: {"model": ApiErrorEnvelope} for code in (404, 422, 502, 503)}


class CreateVoiceRequest(BaseModel):
    """Request payload to create a new voice persona."""

    model_config = ConfigDict(extra="ignore")
    speaker: str = Field(min_length=1, description="Speaker name (narrator or character)")
    voice_traits: str = Field(min_length=1, description="Natural language voice description")
    voice_cast: VoiceCast | None = None
    language_code: str = Field(default="ja-JP", description="Language code")
    display_name: str | None = Field(
        default=None,
        deprecated=True,
        description="Accepted for compatibility; new voices use a server-generated trait-based name",
    )


class CreateVoiceResponse(BaseModel):
    """Response payload containing created voice assignment details."""

    model_config = ConfigDict(extra="ignore")
    speaker: str
    voice_id: str
    voice_traits: str
    display_name: str | None = None


class VoicePreviewRequest(BaseModel):
    """Request payload to synthesize a short sample line with an existing voice."""

    model_config = ConfigDict(extra="ignore")
    voice_id: str = Field(min_length=1, description="Created voice id (voice_...)")
    text: str = Field(min_length=1, max_length=500, description="Short sample line to synthesize")
    style: str = Field(default="", description="Optional performance direction")
    language_code: str = Field(default="ja-JP", description="Language code")


async def _create_voice(
    request: CreateVoiceRequest,
    voice_client: VoiceDesignClient,
    registry: VoiceRegistryRepository,
    owner_user_id: str,
    response: Response,
    owner_lock: asyncio.Lock | None = None,
    *,
    naming_service: VoiceNamingService,
    catalog: VoiceCatalog | None = None,
) -> CreateVoiceResponse:
    """Create a voice without persisting an assignment."""
    design_traits, delivery = split_voice_traits(request.voice_traits)
    language_code = request.language_code
    if "language_code" not in request.model_fields_set and delivery and request.voice_traits.startswith("Voice:"):
        language_code = "en-US"
    try:
        if request.voice_cast:
            reservation = await naming_service.prepare_voice_name(
                owner_user_id, design_traits, language_code, cast=request.voice_cast
            )
        else:
            reservation = await naming_service.prepare_voice_name(owner_user_id, design_traits, language_code)
    except VoiceNamingError as exc:
        if failure := gemini_task_error(exc):
            raise ApiError(
                exc.status_code, ApiErrorCode(failure["code"]), failure["message"],
                {"operation": "voice_naming", "creation_started": False, "retryable": failure["retryable"]},
            ) from exc
        raise ApiError(
            exc.status_code,
            ApiErrorCode.VALIDATION_ERROR,
            "Voice naming failed before voice creation. Retry this operation.",
            {"operation": "voice_naming", "reason": exc.reason, "creation_started": False, "retryable": True},
        ) from exc

    def retain_or_release(*, rejected: bool = False) -> None:
        try:
            if rejected:
                naming_service.names.release_rejected(reservation)
            else:
                if catalog is not None:
                    catalog.voices = None
                naming_service.names.mark_unknown(reservation)
        except Exception:
            logger.warning("Voice name claim result sync pending")

    try:
        created_voice = await voice_client.create_voice(
            speaker=request.speaker,
            voice_traits=design_traits,
            language_code=language_code,
            display_name=reservation.display_name,
            gender=design_gender(reservation.display_name, design_traits),
        )
        try:
            voice_id = canonical_voice_id(created_voice.voice_id)
        except ValueError as exc:
            raise VoiceDesignError("Invalid voice ID", reason="invalid_response") from exc
        if created_voice.voice_id != voice_id:
            raise VoiceDesignError("Non-canonical voice ID", reason="invalid_response")
    except VoiceDesignError as exc:
        retain_or_release(
            rejected=exc.reason
            in {
                "invalid_argument",
                "credentials",
                "permission_denied",
                "quota",
                "configuration",
                "provider_unavailable",
            }
        )
        # 上限と一時障害は既存のHTTPException prefixを維持する。
        # providerの自由文を理由判定へ使わない。
        provider_status = safe_provider_status(exc.provider_status)
        provider_code = safe_provider_code(exc.provider_code)
        logger.warning(
            "operation=voice_design reason=%s provider_status=%s provider_code=%s attempt=%s",
            exc.reason,
            provider_status,
            provider_code,
            exc.attempt,
        )
        if exc.reason == "quota":
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="VOICE_LIMIT_EXCEEDED: 作成できる声の上限に達しました。不要な古い声を削除してください。",
            ) from exc
        # 通信断は作成結果不明なので、一時障害とは別の502 contextへ送る。
        if exc.reason == "provider_unavailable" and _is_transient_provider_error(provider_status, provider_code):
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=(
                    "VOICE_PROVIDER_UNAVAILABLE: "
                    "音声生成サービスが一時的に利用できません。時間をおいて再試行してください。"
                ),
            ) from exc
        failure = GeminiAccessFailure.INVALID_KEY if exc.reason == "credentials" else None
        raise ApiError(
            status.HTTP_502_BAD_GATEWAY,
            ApiErrorCode(failure) if failure else ApiErrorCode.VALIDATION_ERROR,
            failure.message if failure else "Voice creation was rejected. The submitted description was not changed.",
            {
                "operation": "voice_design",
                "reason": exc.reason,
                "provider_status": provider_status,
                "provider_code": provider_code,
                "retryable": False,
            },
        ) from exc
    except asyncio.CancelledError:
        retain_or_release()
        raise
    except Exception as exc:
        retain_or_release()
        logger.warning(
            "operation=voice_design reason=unknown provider_status=None provider_code=UNKNOWN attempt=unknown"
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Unexpected error creating voice.",
        ) from exc

    created_at = utc_iso()
    record = StoredVoiceRecord(
        owner_user_id=owner_user_id,
        voice_id=voice_id,
        speaker_label=request.speaker,
        voice_traits=request.voice_traits,
        language_code=language_code,
        created_at=created_at,
        created_at_source="local_response",
        registered_at=created_at,
        expire_time=utc_iso(created_voice.expire_time) if created_voice.expire_time else None,
        last_checked_at=created_at,
        availability="available",
        display_name=created_voice.display_name,
    )

    def persist() -> None:
        if catalog is not None:
            catalog.remember(created_voice)
        with registry.db.immediate_session() as connection:
            naming_service.names.confirm(reservation, voice_id, connection=connection)
            # A successful creation under the previous key still owns its traits.
            retired = catalog is not None and not catalog.active
            registry.upsert(replace(record, availability="missing") if retired else record, connection=connection)

    try:
        if owner_lock is None:
            persist()
        else:
            async with owner_lock:
                persist()
    except Exception as exc:
        # Provider creation already succeeded. Preserve the successful response
        # so the client never retries and creates a duplicate billable voice.
        logger.warning("Voice registry sync failed exception_type=%s", type(exc).__name__)
        response.headers["X-Voice-Registry-Sync"] = "pending"

    return CreateVoiceResponse(
        speaker=request.speaker,
        voice_id=voice_id,
        voice_traits=request.voice_traits,
        display_name=created_voice.display_name,
    )


async def _preview_voice(
    request: VoicePreviewRequest,
    tts_client: TtsClient,
    voice_service: VoiceManagementService,
    owner_user_id: str,
    *,
    allow_current_assignment: bool,
) -> Response:
    """Validate a custom voice before synthesizing a saved or unsaved preview."""
    try:
        await voice_service.validate_voice_ids(
            owner_user_id,
            [request.voice_id],
            allow_current_assignment=allow_current_assignment,
        )
    except VoiceManagementError as exc:
        _raise_voice_management_http_error(exc)
    # 明示したstyle（空文字を含む）を優先し、省略時だけ保存した読み方を使う。
    preview_style = request.style
    record = voice_service.registry.get(owner_user_id, canonical_voice_id(request.voice_id))
    if "style" not in request.model_fields_set and record and record.voice_traits:
        preview_style = split_voice_traits(record.voice_traits)[1]
    language_code = request.language_code
    if "language_code" not in request.model_fields_set and record and record.language_code:
        language_code = record.language_code
    try:
        chunks: list[bytes] = []
        segment = SpeechSegment(
            request.text, SegmentVoice("speaker", request.voice_id), None, preview_style, language_code
        )
        async for chunk in tts_client.synthesize_segment_stream(segment):
            chunks.append(chunk)
    except TtsError as exc:
        if exc.access_failure is not None:
            raise ApiError(
                status.HTTP_502_BAD_GATEWAY, ApiErrorCode(exc.access_failure), exc.access_failure.message,
            ) from exc
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc
    return Response(
        content=b"".join(chunks),
        media_type="audio/l16; rate=24000; channels=1",
    )


@router.post(
    "/{document_id}/voices",
    response_model=CreateVoiceResponse,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_gemini_credentials)],
)
async def create_document_voice(
    document_id: str,
    request: CreateVoiceRequest,
    repo: Annotated[DocumentRepository, Depends(get_document_repo)],
    voice_client: Annotated[VoiceDesignClient, Depends(get_voice_design_client)],
    registry: Annotated[VoiceRegistryRepository, Depends(get_voice_registry_repo)],
    voice_service: Annotated[VoiceManagementService, Depends(get_voice_management_service)],
    naming_service: Annotated[VoiceNamingService, Depends(get_voice_naming_service)],
    user: Annotated[CurrentUser, Depends(get_current_user)],
    response: Response,
) -> CreateVoiceResponse:
    """Create a custom voice persona using Gemini Voice Design.

    NOTE (MF-2): This endpoint calls Voice Design and returns the created voice_id.
    It does NOT persist to the document or advance version_id. Persistence of
    voice_assignments is handled via regular PUT /api/v1/documents/{doc_id}.
    """
    # 1. Authorize document existence
    authorize_document_write(repo, document_id, user)

    # 2. Return the created voice without advancing document version.
    return await _create_voice(
        request,
        voice_client,
        registry,
        user.user_id,
        response,
        voice_service.lock_for_owner(user.user_id),
        naming_service=naming_service,
        catalog=voice_service.catalog,
    )


@draft_router.post(
    "",
    response_model=CreateVoiceResponse,
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_gemini_credentials)],
)
async def create_draft_voice(
    request: CreateVoiceRequest,
    voice_client: Annotated[VoiceDesignClient, Depends(get_voice_design_client)],
    registry: Annotated[VoiceRegistryRepository, Depends(get_voice_registry_repo)],
    voice_service: Annotated[VoiceManagementService, Depends(get_voice_management_service)],
    naming_service: Annotated[VoiceNamingService, Depends(get_voice_naming_service)],
    user: Annotated[CurrentUser, Depends(get_current_user)],
    response: Response,
) -> CreateVoiceResponse:
    """Create a voice for an unsaved import draft without creating a document."""
    return await _create_voice(
        request,
        voice_client,
        registry,
        user.user_id,
        response,
        voice_service.lock_for_owner(user.user_id),
        naming_service=naming_service,
        catalog=voice_service.catalog,
    )


def _is_transient_provider_error(
    provider_status: int | None,
    provider_code: str | None = None,
) -> bool:
    """Detect a temporary provider outage that the user should simply retry."""
    if provider_code in {"UNAVAILABLE", "DEADLINE_EXCEEDED"}:
        return True
    return provider_status in {502, 503, 504}


def _is_voice_quota_error(message: str, provider_code: str | None = None) -> bool:
    """Heuristically detect a voice-count/quota limit error from the provider."""
    if provider_code == "RESOURCE_EXHAUSTED":
        return True
    lowered = message.lower()
    quota_terms = ("quota", "limit", "exceeded", "too many", "resource_exhausted", "429")
    voice_terms = ("voice", "voices")
    return "resource_exhausted" in lowered or (
        any(q in lowered for q in quota_terms) and any(v in lowered for v in voice_terms)
    )


@router.post(
    "/{document_id}/voices/preview",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_gemini_credentials)],
)
async def preview_document_voice(
    document_id: str,
    request: VoicePreviewRequest,
    repo: Annotated[DocumentRepository, Depends(get_document_repo)],
    tts_client: Annotated[TtsClient, Depends(get_tts_client)],
    voice_service: Annotated[VoiceManagementService, Depends(get_voice_management_service)],
    user: Annotated[CurrentUser, Depends(get_current_user)],
) -> Response:
    """Synthesize a short sample line with an existing voice for the check button.

    Returns raw PCM audio (audio/l16; rate=24000; channels=1). The sample line is
    not persisted; it is used only to preview a created voice.
    """
    authorize_document_write(repo, document_id, user)
    return await _preview_voice(request, tts_client, voice_service, user.user_id, allow_current_assignment=True)


@draft_router.post(
    "/preview",
    status_code=status.HTTP_200_OK,
    dependencies=[Depends(require_gemini_credentials)],
)
async def preview_draft_voice(
    request: VoicePreviewRequest,
    tts_client: Annotated[TtsClient, Depends(get_tts_client)],
    voice_service: Annotated[VoiceManagementService, Depends(get_voice_management_service)],
    user: Annotated[CurrentUser, Depends(get_current_user)],
) -> Response:
    """Preview a voice assigned only in an unsaved import draft."""
    return await _preview_voice(request, tts_client, voice_service, user.user_id, allow_current_assignment=False)


def _raise_voice_management_http_error(error: VoiceManagementError) -> None:
    raise ApiError(error.status_code, ApiErrorCode(error.code), error.message) from error


@draft_router.get(
    "",
    response_model=VoiceListResponse,
    responses={code: schema for code, schema in VOICE_API_ERROR_RESPONSES.items() if code in {502, 503}},
    dependencies=[Depends(require_gemini_credentials)],
)
async def list_stored_voices(
    service: Annotated[VoiceManagementService, Depends(get_voice_management_service)],
    user: Annotated[CurrentUser, Depends(get_current_user)],
    include_usage: bool = True,
) -> VoiceListResponse:
    """Return the current user's reconciled custom voice library."""
    try:
        return await service.list_voices(user.user_id, include_usage=include_usage)
    except VoiceManagementError as exc:
        _raise_voice_management_http_error(exc)


@draft_router.get("/registry", response_model=list[VoiceRegistryLabel])
def list_voice_registry_labels(
    registry: Annotated[VoiceRegistryRepository, Depends(get_voice_registry_repo)],
    user: Annotated[CurrentUser, Depends(get_current_user)],
) -> list[VoiceRegistryLabel]:
    """Return saved display names without checking voice availability with Gemini."""
    return [
        VoiceRegistryLabel(voice_id=record.voice_id, display_name=record.display_name)
        for record in registry.list(user.user_id)
    ]


@draft_router.get(
    "/{voice_id}/usages",
    response_model=VoiceUsageResponse,
    responses={code: schema for code, schema in VOICE_API_ERROR_RESPONSES.items() if code in {404, 422, 503}},
)
async def get_stored_voice_usages(
    voice_id: str,
    service: Annotated[VoiceManagementService, Depends(get_local_voice_usage_service)],
    user: Annotated[CurrentUser, Depends(get_current_user)],
) -> VoiceUsageResponse:
    """Return current-version document assignments that use this voice."""
    try:
        return await service.get_usages(user.user_id, voice_id)
    except VoiceManagementError as exc:
        _raise_voice_management_http_error(exc)


@draft_router.get(
    "/{voice_id}",
    response_model=VoiceSummary,
    responses=VOICE_API_ERROR_RESPONSES,
    dependencies=[Depends(require_gemini_credentials)],
)
async def get_stored_voice(
    voice_id: str,
    service: Annotated[VoiceManagementService, Depends(get_voice_management_service)],
    user: Annotated[CurrentUser, Depends(get_current_user)],
) -> VoiceSummary:
    """Refresh and return one known custom voice's provider state."""
    try:
        return await service.get_voice(user.user_id, voice_id)
    except VoiceManagementError as exc:
        _raise_voice_management_http_error(exc)


@draft_router.delete(
    "/{voice_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    responses={code: schema for code, schema in VOICE_API_ERROR_RESPONSES.items() if code in {404, 422, 502, 503}},
    dependencies=[Depends(require_gemini_credentials)],
)
async def delete_stored_voice(
    voice_id: str,
    service: Annotated[VoiceManagementService, Depends(get_voice_management_service)],
    user: Annotated[CurrentUser, Depends(get_current_user)],
) -> Response:
    """Delete a known custom voice without modifying any document payload."""
    try:
        await service.delete_voice(user.user_id, voice_id)
    except VoiceManagementError as exc:
        _raise_voice_management_http_error(exc)
    return Response(status_code=status.HTTP_204_NO_CONTENT)
