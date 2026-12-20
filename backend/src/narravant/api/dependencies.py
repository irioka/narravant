"""FastAPI runtime dependency accessors."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated

from fastapi import Depends, Request, status
from starlette.datastructures import State

from narravant.api.errors import ApiError, ApiErrorCode
from narravant.core.settings import Settings
from narravant.db.database import (
    DatabaseManager,
    DocumentRepository,
    TaskRepository,
)
from narravant.db.voice_names import VoiceNameRepository
from narravant.db.voice_registry import VoiceRegistryRepository
from narravant.services.ingestion import DocumentAnalyzer, ImportDraftStore, NarrativeAdapter
from narravant.services.narrative_adaptation import (
    NarrativeAdaptationConfig,
    NarrativeAdaptationService,
)
from narravant.services.tasks import TaskManager
from narravant.services.vertex_analysis import VertexDocumentAnalyzer
from narravant.services.voice_design import VoiceDesignClient, create_voice_design_client
from narravant.services.voice_management import VoiceCatalog, VoiceManagementService
from narravant.services.voice_naming import GeminiVoiceNameClient, VoiceNameClient, VoiceNamingService
from narravant.storage.protocol import ScriptStorageClient

if TYPE_CHECKING:
    from narravant.services.tts import TtsClient

LOCAL_USER_ID = "local-user"
LOCAL_USER_EMAIL = "local@narravant.local"
LOCAL_USER_DISPLAY_NAME = "Local User"
ImportGenerationClients = Callable[[], tuple[DocumentAnalyzer, NarrativeAdapter]]


@dataclass(frozen=True)
class CurrentUser:
    user_id: str
    email: str
    display_name: str = ""


async def get_settings(request: Request) -> Settings:
    return getattr(request.state, "gemini_operation_settings", None) or request.app.state.settings


def gemini_credential_error(state: State, settings: Settings) -> ApiError | None:
    """Return a safe admission error when desktop credentials cannot be used yet."""
    if not getattr(state, "desktop_mode", False):
        return None
    if getattr(state, "credential_update_pending", False):
        return ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            ApiErrorCode.GEMINI_KEY_UPDATING,
            "Gemini API キーを更新しています。しばらくしてから再試行してください。",
        )
    if not settings.gemini_api_key:
        return ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            ApiErrorCode.GEMINI_KEY_REQUIRED,
            "設定で Gemini API キーを登録してください。",
        )
    return None


async def require_gemini_credentials(request: Request) -> None:
    state = request.app.state
    if not getattr(state, "desktop_mode", False):
        return
    settings = state.settings
    error = gemini_credential_error(state, settings)
    if error is not None:
        raise error
    request.state.gemini_operation_settings = settings


def get_db_manager(request: Request) -> DatabaseManager:
    return request.app.state.db_manager


def get_storage_client(request: Request) -> ScriptStorageClient:
    return request.app.state.storage_client


# NOTE: WebSocket routes (e.g. api/playback.py) cannot use the HTTP
# `Request`-based accessors above, since FastAPI injects a `WebSocket` on WS
# connections. The playback route resolves app.state directly from its
# `WebSocket` object instead of via these dependencies.


def get_document_repo(
    db: Annotated[DatabaseManager, Depends(get_db_manager)],
) -> DocumentRepository:
    return DocumentRepository(db)


def get_voice_registry_repo(
    db: Annotated[DatabaseManager, Depends(get_db_manager)],
) -> VoiceRegistryRepository:
    return VoiceRegistryRepository(db)


def get_task_repo(
    db: Annotated[DatabaseManager, Depends(get_db_manager)],
) -> TaskRepository:
    return TaskRepository(db)


def get_task_manager(
    request: Request,
    repository: Annotated[TaskRepository, Depends(get_task_repo)],
    settings: Annotated[Settings, Depends(get_settings)],
) -> TaskManager:
    return TaskManager(
        repository,
        settings.sse_poll_interval_milliseconds / 1000,
        failure_diagnostic=getattr(request.app.state, "task_failure_diagnostic", None),
    )


def get_import_draft_store(
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
) -> ImportDraftStore:
    """Keep pre-Save import content in process memory only."""
    store = getattr(request.app.state, "import_draft_store", None)
    if store is None:
        store = ImportDraftStore(settings.file_import_draft_ttl_seconds)
        request.app.state.import_draft_store = store
    return store


def get_document_analyzer(
    settings: Annotated[Settings, Depends(get_settings)],
) -> VertexDocumentAnalyzer:
    """Construct the real Vertex-backed analyzer; tests inject a synthetic implementation."""
    return VertexDocumentAnalyzer(settings)


def get_narrative_adaptation_service(
    settings: Annotated[Settings, Depends(get_settings)],
    analyzer: Annotated[VertexDocumentAnalyzer, Depends(get_document_analyzer)],
) -> NarrativeAdaptationService:
    """Construct the adaptation service from the admitted operation settings."""
    config = NarrativeAdaptationConfig(
        text_reader_source_unit_max_characters=settings.gemini_text_reader_source_unit_max_characters,
        text_reader_source_unit_overlap_characters=settings.gemini_text_reader_source_unit_overlap_characters,
        pdf_classifier_page_window=settings.gemini_pdf_classifier_page_window,
        pdf_reader_page_window=settings.gemini_pdf_reader_page_window,
        pdf_reader_page_overlap=settings.gemini_pdf_reader_page_overlap,
        reader_refinement_max_attempts=settings.gemini_reader_refinement_max_attempts,
        scene_regeneration_max_attempts=settings.gemini_scene_regeneration_max_attempts,
        classification_max_output_tokens=settings.gemini_classification_max_output_tokens,
        reader_max_output_tokens=settings.gemini_reader_max_output_tokens,
        planning_max_output_tokens=settings.gemini_planning_max_output_tokens,
        scene_writing_max_output_tokens=settings.gemini_scene_writing_max_output_tokens,
        verification_max_output_tokens=settings.gemini_verification_max_output_tokens,
        parallel_verification_scenes=2,
    )
    return NarrativeAdaptationService(analyzer, config)


def get_import_generation_clients(
    settings: Annotated[Settings, Depends(get_settings)],
) -> ImportGenerationClients:
    """Defer construction of AI clients until the import is known to need them."""
    def build() -> tuple[DocumentAnalyzer, NarrativeAdapter]:
        analyzer = get_document_analyzer(settings)
        return analyzer, get_narrative_adaptation_service(settings, analyzer)

    return build


def get_current_user(
    repo: Annotated[DocumentRepository, Depends(get_document_repo)],
) -> CurrentUser:
    """Return the single local user, ensuring existence in DB."""
    repo.ensure_user(LOCAL_USER_ID, LOCAL_USER_EMAIL, LOCAL_USER_DISPLAY_NAME)
    return CurrentUser(LOCAL_USER_ID, LOCAL_USER_EMAIL, LOCAL_USER_DISPLAY_NAME)


def get_voice_design_client(
    settings: Annotated[Settings, Depends(get_settings)],
) -> VoiceDesignClient:
    """Provide the VoiceDesignClient instance."""
    return create_voice_design_client(settings)


def voice_catalog_for(state: State, settings: Settings) -> VoiceCatalog:
    # An operation admitted before a credential change must never use the new catalog.
    if settings is not getattr(state, "settings", None):
        retired = VoiceCatalog()
        retired.retire()
        return retired
    if not hasattr(state, "voice_catalog"):
        state.voice_catalog = VoiceCatalog()
    return state.voice_catalog


async def get_voice_management_service(
    request: Request,
    provider: Annotated[VoiceDesignClient, Depends(get_voice_design_client)],
    settings: Annotated[Settings, Depends(get_settings)],
    registry: Annotated[VoiceRegistryRepository, Depends(get_voice_registry_repo)],
    documents: Annotated[DocumentRepository, Depends(get_document_repo)],
    storage: Annotated[ScriptStorageClient, Depends(get_storage_client)],
) -> VoiceManagementService:
    """Provide management orchestration with app-scoped owner locks."""
    owner_locks = getattr(request.app.state, "voice_management_owner_locks", None)
    if owner_locks is None:
        owner_locks = {}
        request.app.state.voice_management_owner_locks = owner_locks
    return VoiceManagementService(
        provider,
        registry,
        documents,
        storage,
        local_owner_id=LOCAL_USER_ID,
        owner_locks=owner_locks,
        catalog=voice_catalog_for(request.app.state, settings),
    )


def get_voice_name_client(settings: Annotated[Settings, Depends(get_settings)]) -> VoiceNameClient:
    return GeminiVoiceNameClient(settings)


def get_voice_naming_service(
    client: Annotated[VoiceNameClient, Depends(get_voice_name_client)],
    management: Annotated[VoiceManagementService, Depends(get_voice_management_service)],
    db: Annotated[DatabaseManager, Depends(get_db_manager)],
) -> VoiceNamingService:
    return VoiceNamingService(client, management, VoiceNameRepository(db))


def get_local_voice_usage_service(
    registry: Annotated[VoiceRegistryRepository, Depends(get_voice_registry_repo)],
    documents: Annotated[DocumentRepository, Depends(get_document_repo)],
    storage: Annotated[ScriptStorageClient, Depends(get_storage_client)],
) -> VoiceManagementService:
    """Inspect saved voice assignments without resolving a Gemini client."""
    return VoiceManagementService(None, registry, documents, storage, local_owner_id=LOCAL_USER_ID)


def get_tts_client(
    settings: Annotated[Settings, Depends(get_settings)],
) -> TtsClient:
    """Provide the TtsClient instance."""
    from narravant.services.tts import create_tts_client

    return create_tts_client(settings)
