import asyncio
import json
from dataclasses import replace

import pytest
from google.genai.errors import ClientError
from httpx import ASGITransport, AsyncClient, ConnectError

from narravant.api import dependencies, playback
from narravant.core.settings import Settings
from narravant.db.database import DocumentRepository
from narravant.db.voice_registry import VoiceRegistryRepository
from narravant.main import BACKEND_ROOT, create_app
from narravant.services.ingestion import draft_response
from narravant.services.voice_design import FakeVoiceDesignClient, VoiceDesignError
from narravant.services.voice_models import StoredVoiceRecord, utc_iso
from narravant.services.voice_naming import FakeVoiceNameClient
from test_import_api import _native_bytes


@pytest.fixture
async def desktop(tmp_path, monkeypatch):
    settings = Settings.load(BACKEND_ROOT, desktop_database=tmp_path / "library.sqlite3", desktop_key=None)
    api = create_app(desktop_settings=settings)

    def unexpected_provider(*args, **kwargs):
        raise AssertionError("An offline operation must stop before constructing a provider client")

    monkeypatch.setattr(dependencies, "create_voice_design_client", unexpected_provider)
    monkeypatch.setattr(dependencies, "GeminiVoiceNameClient", unexpected_provider)
    monkeypatch.setattr(dependencies, "VertexDocumentAnalyzer", unexpected_provider)
    monkeypatch.setattr(playback, "_build_tts_client", unexpected_provider)
    monkeypatch.setattr("narravant.services.tts.create_tts_client", unexpected_provider)

    async with api.router.lifespan_context(api):
        async with AsyncClient(transport=ASGITransport(app=api), base_url="http://test") as client:
            yield api, client


@pytest.mark.parametrize(
    ("pending", "code"), [(False, "GEMINI_KEY_REQUIRED"), (True, "GEMINI_KEY_UPDATING")]
)
async def test_new_ai_operations_reject_before_creating_desktop_tasks(desktop, pending, code):
    api, client = desktop
    api.state.credential_update_pending = pending
    if pending:
        api.state.settings = replace(api.state.settings, gemini_api_key="synthetic-previous-key")

    screenplay = "Title: Offline\n\nINT. ROOM - DAY #1#\n\nAction.\n"
    for path, data in (
        ("/api/v1/documents/import", {}),
        ("/api/v1/documents/shorten", {"source_title": "Offline", "target_duration_minutes": "5"}),
    ):
        response = await client.post(path, files={"file": ("offline.fountain", screenplay)}, data=data)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == code

    with api.state.db_manager.session() as connection:
        assert connection.execute("SELECT count(*) FROM background_tasks").fetchone()[0] == 0

    for method, path, kwargs in (
        ("GET", "/api/v1/voices", {}),
        ("GET", "/api/v1/voices/voice_local", {}),
        ("DELETE", "/api/v1/voices/voice_local", {}),
        ("POST", "/api/v1/voices", {"json": {"speaker": "ALICE", "voice_traits": "Gentle"}}),
        ("POST", "/api/v1/voices/preview", {"json": {"voice_id": "voice_local", "text": "Synthetic"}}),
    ):
        response = await client.request(method, path, **kwargs)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == code


@pytest.mark.parametrize("configured_key", [None, "synthetic-key"])
async def test_desktop_native_restore_registry_and_save_remain_local(desktop, configured_key):
    api, client = desktop
    api.state.settings = replace(api.state.settings, gemini_api_key=configured_key)
    imported = await client.post("/api/v1/documents/import", files={"file": ("native.json", _native_bytes())})
    assert imported.status_code == 202
    task_id = imported.json()["task_id"]
    draft = api.state.import_draft_store.get(task_id)
    value = draft_response(draft).model_dump(mode="json")

    api.state.credential_update_pending = True
    registry = VoiceRegistryRepository(api.state.db_manager)
    local_record = StoredVoiceRecord(
        owner_user_id="local-user", voice_id="voice_local", speaker_label="A", voice_traits="Gentle",
        language_code="en-US", created_at=None, created_at_source="unknown", registered_at=utc_iso(),
        expire_time=None, last_checked_at=None, availability="unknown", display_name="Local voice",
    )
    registry.upsert(local_record)
    DocumentRepository(api.state.db_manager).ensure_user("other", "other@example.test", "Other")
    registry.upsert(replace(local_record, owner_user_id="other", voice_id="voice_other", display_name="Other voice"))
    cached = await client.get("/api/v1/voices/registry")
    assert cached.status_code == 200
    assert cached.json() == [{"voice_id": "voice_local", "display_name": "Local voice"}]

    assignments = [
        {"speaker": "A", "voice_id": "voice_local", "voice_traits": "Gentle"},
        {"speaker": "NARRATOR", "voice_id": "voice_unregistered", "voice_traits": "Measured"},
    ]
    saved = await client.post(f"/api/v1/documents/import/{task_id}/save", json={
        "title": "Edited offline",
        "fountain_text": value["source_fountain"],
        "metadata": value["metadata"],
        "analysis": value["analysis"],
        "emotion_arc": value["emotion_arc"],
        "voice_assignments": assignments,
    })
    assert saved.status_code == 200
    doc_id = saved.json()["document_id"]
    document = (await client.get(f"/api/v1/documents/{doc_id}")).json()
    assert document["title"] == "Edited offline"
    assert document["voice_assignments"] == assignments
    assert (await client.get(f"/api/v1/documents/{doc_id}/versions/1")).status_code == 200
    usages = await client.get("/api/v1/voices/voice_local/usages")
    assert usages.status_code == 200
    assert usages.json() == {
        "usages": [{"document_id": doc_id, "title": "Edited offline", "speaker": "A"}], "complete": True,
    }

    for path, payload in (
        (f"/api/v1/documents/{doc_id}/emotion-arc/reanalyze", None),
        ("/api/v1/pronunciation-dictionaries/generations", {
            "context": {"type": "document", "document_id": doc_id},
            "source_fountain": value["source_fountain"],
            "pronunciation_dictionary": {},
        }),
    ):
        response = await client.post(path, json=payload)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "GEMINI_KEY_UPDATING"


async def test_voice_requests_use_updated_key_in_the_same_desktop_api(desktop, monkeypatch):
    api, client = desktop
    constructed_keys = []

    def build_voice_client(settings):
        constructed_keys.append(settings.gemini_api_key)
        return FakeVoiceDesignClient()

    monkeypatch.setattr(dependencies, "create_voice_design_client", build_voice_client)
    api.state.settings = replace(api.state.settings, gemini_api_key="synthetic-before")
    assert (await client.get("/api/v1/voices")).status_code == 200

    api.state.credential_update_pending = True
    assert (await client.get("/api/v1/voices")).status_code == 503
    assert constructed_keys == ["synthetic-before"]

    api.state.settings = replace(api.state.settings, gemini_api_key="synthetic-after")
    api.state.credential_update_pending = False
    assert (await client.get("/api/v1/voices")).status_code == 200
    assert constructed_keys == ["synthetic-before", "synthetic-after"]


@pytest.mark.parametrize(
    ("reason", "code"),
    [("key", "GEMINI_KEY_INVALID"), ("network", "GEMINI_UNREACHABLE"), ("request", "IMPORT_FAILED")],
)
async def test_desktop_import_distinguishes_gemini_failures_in_sse(desktop, reason, code):
    api, client = desktop
    api.state.settings = replace(api.state.settings, gemini_api_key="synthetic-key")
    report = []
    api.state.task_failure_diagnostic = lambda *fields: report.append(fields)
    detail = {"@type": "type.googleapis.com/google.rpc.ErrorInfo", "reason": "API_KEY_INVALID"}
    result = {"error": {"message": "Synthetic private upstream text", "status": "INVALID_ARGUMENT"}}
    if reason == "key":
        result["error"]["details"] = [detail]

    class FailedAnalyzer:
        def normalize_screenplay_text(self, *args, **kwargs):
            if reason == "network":
                raise ConnectError("Synthetic private upstream text")
            raise ClientError(404 if reason == "request" else 400, result)

    api.dependency_overrides[dependencies.get_import_generation_clients] = lambda: lambda: (FailedAnalyzer(), None)
    screenplay = "Title: Offline\n\nINT. ROOM - DAY #1#\n\nAction.\n"
    response = await client.post("/api/v1/documents/import", files={"file": ("offline.fountain", screenplay)})
    assert response.status_code == 202
    task_id = response.json()["task_id"]
    progress = await client.get(f"/api/v1/tasks/{task_id}/progress")
    assert progress.status_code == 200
    events = progress.text
    assert "event: error" in events and f'"code":"{code}"' in events.replace(" ", "")
    assert "Synthetic private upstream text" not in events
    assert [(operation, diagnostic_code) for operation, diagnostic_code, _, _ in report] == [
        ("document_import", code),
    ]
    if reason == "request":
        assert report[0][2:] == (False, 404)


@pytest.mark.parametrize(("provider_code", "code"), [
    ("API_KEY_INVALID", "GEMINI_KEY_INVALID"),
    ("NETWORK_ERROR", "GEMINI_UNREACHABLE"),
])
async def test_desktop_voice_library_reports_gemini_failure_codes(desktop, monkeypatch, provider_code, code):
    api, client = desktop
    api.state.settings = replace(api.state.settings, gemini_api_key="synthetic-key")

    class FailedProvider(FakeVoiceDesignClient):
        async def list_voices(self, page_token=None):
            raise VoiceDesignError("Synthetic private upstream text", provider_code=provider_code)

    monkeypatch.setattr(dependencies, "create_voice_design_client", lambda settings: FailedProvider())
    response = await client.get("/api/v1/voices")
    assert response.status_code in {502, 503}
    assert response.json()["error"]["code"] == code
    assert "Synthetic private upstream text" not in response.text
    monkeypatch.setattr(dependencies, "GeminiVoiceNameClient", lambda settings: FakeVoiceNameClient())
    response = await client.post("/api/v1/voices", json={"speaker": "A", "voice_traits": "Gentle"})
    error = response.json()["error"]
    assert error["code"] == code and error["context"]["creation_started"] is False


@pytest.mark.parametrize(("provider_code", "reason", "code", "states"), [
    ("API_KEY_INVALID", "credentials", "GEMINI_KEY_INVALID", []),
    ("NETWORK_ERROR", "transport_unknown", "VALIDATION_ERROR", ["unknown"]),
])
async def test_desktop_voice_creation_reports_rejection_without_retrying_ambiguous_creation(
    desktop, monkeypatch, provider_code, reason, code, states,
):
    api, client = desktop
    api.state.settings = replace(api.state.settings, gemini_api_key="synthetic-key")

    class FailedProvider(FakeVoiceDesignClient):
        async def create_voice(self, *args, **kwargs):
            raise VoiceDesignError("Synthetic private upstream text", provider_code=provider_code, reason=reason)

    monkeypatch.setattr(dependencies, "create_voice_design_client", lambda settings: FailedProvider())
    monkeypatch.setattr(dependencies, "GeminiVoiceNameClient", lambda settings: FakeVoiceNameClient())
    response = await client.post("/api/v1/voices", json={"speaker": "A", "voice_traits": "Gentle"})
    assert response.status_code == 502
    error = response.json()["error"]
    assert error["code"] == code
    assert error["context"]["reason"] == reason and error["context"]["retryable"] is False
    assert "Synthetic private upstream text" not in response.text
    with api.state.db_manager.session() as connection:
        assert [row[0] for row in connection.execute("SELECT state FROM voice_name_claims")] == states


@pytest.mark.parametrize(
    ("pending", "error_code"), [(False, "GEMINI_KEY_REQUIRED"), (True, "GEMINI_KEY_UPDATING")]
)
async def test_desktop_playback_sends_terminal_credential_error_before_client_construction(
    desktop, pending, error_code,
):
    api, _ = desktop
    api.state.credential_update_pending = pending
    messages = asyncio.Queue()
    messages.put_nowait({"type": "websocket.connect"})
    messages.put_nowait({"type": "websocket.receive", "text": json.dumps({
        "action": "start", "draft": {"source_fountain": "INT. ROOM - DAY #1#\n\nAction.", "voice_assignments": []},
    })})
    output = []

    async def send(message):
        output.append(message)

    scope = {
        "type": "websocket", "path": "/api/v1/documents/playback", "scheme": "ws", "query_string": b"", "headers": [],
    }
    await asyncio.wait_for(api(scope, messages.get, send), timeout=2)
    assert output[0]["type"] == "websocket.accept"
    event = json.loads(output[1]["text"])
    assert event["event"] == "error"
    assert event["code"] == error_code
    assert output[2]["type"] == "websocket.close"
