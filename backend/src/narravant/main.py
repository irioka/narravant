"""NARRAVANT FastAPI entrypoint."""

import logging
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from importlib.metadata import version
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI
from fastapi.openapi.utils import get_openapi
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from narravant.api.dependencies import (
    LOCAL_USER_DISPLAY_NAME,
    LOCAL_USER_EMAIL,
    LOCAL_USER_ID,
    get_db_manager,
    get_storage_client,
)
from narravant.api.documents import router as documents_router
from narravant.api.emotion_arc import catalog_router as emotion_arc_catalog_router
from narravant.api.emotion_arc import router as emotion_arc_router
from narravant.api.errors import ApiErrorEnvelope, register_error_handlers
from narravant.api.playback import router as playback_router
from narravant.api.pronunciation import router as pronunciation_router
from narravant.api.schemas import (
    ReanalysisTaskResultEvent,
    TaskCancelledEvent,
    TaskCompletedEvent,
    TaskErrorEvent,
    TaskProgressEvent,
)
from narravant.api.tasks import router as tasks_router
from narravant.api.voices import draft_router as draft_voices_router
from narravant.api.voices import router as voices_router
from narravant.core.settings import Settings
from narravant.core.valence_vector import ValenceVectorizer
from narravant.db.database import DatabaseManager, DocumentRepository, TaskRepository
from narravant.db.migrations import UnsupportedLibraryVersion
from narravant.services.tasks import TaskManager

logger = logging.getLogger(__name__)
BACKEND_ROOT = Path(__file__).resolve().parents[2]
_VERSION_FILE = Path(getattr(sys, "_MEIPASS", BACKEND_ROOT.parent)) / "VERSION"
APP_VERSION = _VERSION_FILE.read_text(encoding="utf-8").strip() if _VERSION_FILE.is_file() else version("narravant")
QUIET_LOGGERS = (
    "asyncio",
    "charset_normalizer",
    "httpcore",
    "httpcore2",
    "httpx",
    "httpx2",
    "urllib3",
    "uvicorn.access",
)
COMMON_ERROR_RESPONSES = {
    401: {"model": ApiErrorEnvelope},
    403: {"model": ApiErrorEnvelope},
    404: {"model": ApiErrorEnvelope},
    409: {"model": ApiErrorEnvelope},
    422: {"model": ApiErrorEnvelope},
    500: {"model": ApiErrorEnvelope},
    503: {"model": ApiErrorEnvelope},
}


def configure_runtime_logging(log_level: str) -> None:
    """Configure product diagnostics without exposing transport-level chatter."""
    logging.basicConfig(
        level=getattr(logging, log_level),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    logging.getLogger("narravant").setLevel(log_level)
    for logger_name in QUIET_LOGGERS:
        logging.getLogger(logger_name).setLevel(logging.WARNING)


def library_startup_diagnostics(app: ASGIApp) -> ASGIApp:
    async def middleware(scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "lifespan":
            await app(scope, receive, send)
            return

        async def report(message: Message) -> None:
            # Starlette sends the failure event while handling the original exception.
            error = sys.exception()
            if message["type"] == "lifespan.startup.failed" and isinstance(error, UnsupportedLibraryVersion):
                message = {**message, "message": str(error)}
            await send(message)

        await app(scope, receive, report)

    return middleware


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Application startup and shutdown events."""
    # Explicit test dependency injection intentionally bypasses production startup wiring.
    if get_db_manager not in app.dependency_overrides or get_storage_client not in app.dependency_overrides:
        if getattr(app.state, "desktop_mode", False):
            settings = getattr(app.state, "desktop_settings", None)
            if settings is None:
                settings = app.state.settings
            else:
                del app.state.desktop_settings
        else:
            load_dotenv(BACKEND_ROOT.parent / ".env", override=False)
            settings = Settings.load(BACKEND_ROOT)
            configure_runtime_logging(settings.log_level)
        logger.info("Application logging configured level=%s", settings.log_level)
        db_manager = DatabaseManager(db_path=str(settings.sqlite_db_path))
        db_manager.init_schema()
        repository = DocumentRepository(db_manager)
        vectorizer = ValenceVectorizer(settings.valence_vectorization)
        documents_readable = _rebuild_current_valence_index(repository, vectorizer)
        if getattr(app.state, "desktop_mode", False):
            app.state.current_documents_readable = documents_readable
        repository.ensure_user(LOCAL_USER_ID, LOCAL_USER_EMAIL, LOCAL_USER_DISPLAY_NAME)
        TaskManager(
            TaskRepository(db_manager),
            settings.sse_poll_interval_milliseconds / 1000,
        ).recover_interrupted()
        app.state.settings = settings
        if hasattr(app.state, "voice_catalog"):
            del app.state.voice_catalog
        del settings
        app.state.db_manager = db_manager
        app.state.storage_client = repository
    yield


def _rebuild_current_valence_index(
    repository: DocumentRepository,
    vectorizer: ValenceVectorizer,
) -> bool:
    """Rebuild only derived 10D data; canonical local documents remain untouched."""
    entries: list[tuple[str, int, list[float]]] = []
    documents_readable = True
    versions = repository.list_current_document_versions()
    for document_id, version_id in versions:
        try:
            payload, _ = repository.read_structured_script(document_id, version_id)
            vector = vectorizer.document_vector(payload)
            if vector is not None:
                entries.append((document_id, version_id, vector))
        except (FileNotFoundError, ValueError, TypeError):
            # A damaged document must not block startup or cause an empty write;
            # its normal detail endpoint will surface the canonical error.
            documents_readable = False
    repository.replace_current_valence_vectors(entries, scanned_versions=versions)
    return documents_readable


def create_app(desktop_settings: Settings | None = None) -> FastAPI:
    desktop = desktop_settings is not None
    api = FastAPI(
        title="NARRAVANT API",
        description="Intelligent screenplay analysis and narrative arc workbench API",
        version=APP_VERSION,
        lifespan=lifespan,
        responses=COMMON_ERROR_RESPONSES,
        openapi_url=None if desktop else "/openapi.json",
        redirect_slashes=not desktop,
    )
    if desktop:
        api.state.desktop_mode = True
        api.state.desktop_settings = desktop_settings
    api.add_middleware(library_startup_diagnostics)
    for router in (
        documents_router, voices_router, draft_voices_router, playback_router, pronunciation_router,
        emotion_arc_catalog_router, emotion_arc_router, tasks_router,
    ):
        api.include_router(router)
    api.add_api_route("/healthz", healthz, methods=["GET"])
    api.add_api_route("/api/v1/version", get_version, methods=["GET"])
    register_error_handlers(api)
    return api


def _schemas_compatible(existing: dict[str, Any], candidate: dict[str, Any]) -> bool:
    if existing == candidate:
        return True
    if existing.get("type") == candidate.get("type") and existing.get("title") == candidate.get("title"):
        existing_props = set(existing.get("properties", {}).keys())
        candidate_props = set(candidate.get("properties", {}).keys())
        if existing_props == candidate_props:
            existing_req = set(existing.get("required", []))
            candidate_req = set(candidate.get("required", []))
            if existing_req == candidate_req:
                return True
    return False


def _custom_openapi() -> dict:
    """Expose SSE event payload Pydantic schemas without pretending SSE is JSON."""
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        description=app.description,
        routes=app.routes,
    )
    components = schema.setdefault("components", {}).setdefault("schemas", {})
    event_models = (
        TaskProgressEvent,
        ReanalysisTaskResultEvent,
        TaskCompletedEvent,
        TaskErrorEvent,
        TaskCancelledEvent,
    )
    for model in event_models:
        event_schema = model.model_json_schema(ref_template="#/components/schemas/{model}")
        nested_models = event_schema.pop("$defs", {})
        for def_name, def_schema in nested_models.items():
            if def_name in components:
                if not _schemas_compatible(components[def_name], def_schema):
                    raise ValueError(f"Schema conflict for component {def_name}")
            else:
                components[def_name] = def_schema
        if model.__name__ in components and not _schemas_compatible(components[model.__name__], event_schema):
            raise ValueError(f"Schema conflict for component {model.__name__}")
        if model.__name__ not in components:
            components[model.__name__] = event_schema
    progress_response = schema["paths"]["/api/v1/tasks/{task_id}/progress"]["get"]["responses"]["200"]
    progress_response["description"] = "Persisted task SSE events; comments may be heartbeat frames."
    progress_response.setdefault("content", {})["text/event-stream"] = {
        "schema": {
            "oneOf": [
                {"$ref": f"#/components/schemas/{model.__name__}"}
                for model in (
                    TaskProgressEvent,
                    TaskCompletedEvent,
                    TaskErrorEvent,
                    TaskCancelledEvent,
                )
            ]
        }
    }
    app.openapi_schema = schema
    return schema


async def healthz() -> dict[str, str]:
    """Health check endpoint."""
    return {"status": "ok", "service": "narravant"}


async def get_version() -> dict[str, str]:
    """API version endpoint."""
    return {"version": APP_VERSION, "name": "NARRAVANT"}


app = create_app()
app.openapi = _custom_openapi
