"""Task state machine and persisted-event contract tests."""

import sqlite3
from threading import Event, Thread, Timer

import pytest

from narravant.db.database import DatabaseManager, TaskRepository


@pytest.mark.parametrize("diagnostic_fails", [False, True])
def test_import_failure_reports_diagnostics_after_the_terminal_event_commits(tmp_path, diagnostic_fails) -> None:
    from narravant.db.database import DocumentRepository
    from narravant.services.tasks import TaskManager

    db = DatabaseManager(str(tmp_path / "tasks.sqlite3"))
    db.init_schema()
    DocumentRepository(db).ensure_user("synthetic", "synthetic@example.test", "Synthetic")
    repo = TaskRepository(db)
    reported = []

    def report(task_type, code, retryable, provider_status):
        assert repo.get(task_id)["status"] == "failed"
        assert repo.events_after(task_id, 0)[-1]["event_type"] == "error"
        reported.append((task_type, code, retryable, provider_status))
        if diagnostic_fails:
            raise RuntimeError("Synthetic diagnostic error")

    manager = TaskManager(repo, failure_diagnostic=report)
    task_id = manager.create("synthetic", "document_import", None, {})
    manager.start(task_id)
    manager.fail(
        task_id, {"code": "IMPORT_FAILED", "message": "Private test text", "retryable": False}, provider_status=404,
    )
    assert reported == [("document_import", "IMPORT_FAILED", False, 404)]


async def test_cancel_terminal_event_is_atomic_and_live_stream_does_not_miss_it(tmp_path, monkeypatch) -> None:
    from narravant.db.database import DocumentRepository
    from narravant.services.tasks import TaskManager

    db = DatabaseManager(str(tmp_path / "tasks.sqlite3"))
    db.init_schema()
    DocumentRepository(db).ensure_user("synthetic", "synthetic@example.test", "Synthetic")
    repo = TaskRepository(db)
    manager = TaskManager(repo, poll_interval_seconds=0)
    task_id = manager.create("synthetic", "document_import", None, {})
    manager.start(task_id)
    manager.request_cancel(task_id)
    with db.session() as conn:
        conn.execute("""
            CREATE TRIGGER reject_cancelled BEFORE INSERT ON task_events WHEN NEW.event_type='cancelled'
            BEGIN SELECT RAISE(ABORT,'synthetic insert failure'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="synthetic insert failure"):
        manager.cancel(task_id, "Synthetic")
    assert repo.get(task_id)["status"] == "cancel_requested"
    with db.session() as conn:
        conn.execute("DROP TRIGGER reject_cancelled")

    read_events = manager.events_after

    def cancel_after_first_read(task, cursor):
        events = read_events(task, cursor)
        monkeypatch.setattr(manager, "events_after", read_events)
        manager.cancel(task, "Synthetic")
        return events

    monkeypatch.setattr(manager, "events_after", cancel_after_first_read)
    live = [frame async for frame in manager.stream(task_id, 2, 1)]
    replay = [frame async for frame in manager.stream(task_id, 2, 1)]
    assert live == replay
    assert sum("event: cancelled" in frame for frame in live) == 1


@pytest.mark.asyncio
async def test_non_terminal_task_stream_stops_at_actual_token_expiry() -> None:
    from narravant.services.tasks import TaskManager

    class Repository:
        def events_after(self, task_id: str, cursor: int):
            return []

        def get(self, task_id: str):
            return {"status": "running"}

    clock_values = iter((99.0, 100.0))
    manager = TaskManager(Repository(), poll_interval_seconds=0)
    frames = [
        frame
        async for frame in manager.stream(
            "task-1",
            0,
            heartbeat_seconds=15,
            expires_at_epoch_seconds=100,
            clock=lambda: next(clock_values),
        )
    ]
    assert frames == []


def test_task_missing_and_not_owned_have_identical_404() -> None:
    from narravant.api.dependencies import CurrentUser
    from narravant.api.errors import ApiError, ApiErrorCode
    from narravant.api.tasks import _owned_task

    class Repository:
        def get(self, task_id: str):
            if task_id == "owned-by-other":
                return {"owner_user_id": "other"}
            return None

    manager = type("Manager", (), {"repository": Repository()})()
    errors = []
    for task_id in ("owned-by-other", "missing"):
        with pytest.raises(ApiError) as caught:
            _owned_task(manager, task_id, CurrentUser("user", "user@example.test"))
        errors.append(caught.value)
    assert [(error.status_code, error.code, error.message, error.context) for error in errors] == [
        (404, ApiErrorCode.TASK_NOT_FOUND, "指定されたタスクが見つかりません。", None),
        (404, ApiErrorCode.TASK_NOT_FOUND, "指定されたタスクが見つかりません。", None),
    ]


def test_task_transitions_reject_terminal_restart_and_worker_owned_cancellation() -> None:
    from narravant.domain.tasks import TaskStateError, TaskStatus, validate_transition

    validate_transition(TaskStatus.QUEUED, TaskStatus.RUNNING)
    validate_transition(TaskStatus.RUNNING, TaskStatus.CANCEL_REQUESTED)
    validate_transition(TaskStatus.CANCEL_REQUESTED, TaskStatus.CANCELLED)

    with pytest.raises(TaskStateError):
        validate_transition(TaskStatus.COMPLETED, TaskStatus.RUNNING)
    with pytest.raises(TaskStateError):
        validate_transition(TaskStatus.QUEUED, TaskStatus.CANCELLED)


def test_latest_v1_schema_contains_persisted_task_and_monotonic_event_tables() -> None:
    db = DatabaseManager(":memory:")
    db.init_schema()
    with db.session() as conn:
        tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"background_tasks", "task_events"} <= tables


def test_task_events_are_persisted_with_monotonic_ids() -> None:
    db = DatabaseManager(":memory:")
    db.init_schema()
    with db.session() as conn:
        now = "2026-09-09T00:00:00+00:00"
        conn.execute(
            """
            INSERT INTO users (user_id, email, display_name, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("u-1", "u-1@example.test", "Test", now, now),
        )
    tasks = TaskRepository(db)
    tasks.create("task-1", "u-1", "upload", None, {"filename": "draft.fountain"})
    assert tasks.append_event("task-1", "progress", {"percentage": 10}) == 1
    assert tasks.append_event("task-1", "progress", {"percentage": 20}) == 2
    assert [event["event_id"] for event in tasks.events_after("task-1", 1)] == [2]


def test_task_manager_replays_events_and_requires_explicit_cancel() -> None:
    from narravant.services.tasks import TaskManager

    db = DatabaseManager(":memory:")
    db.init_schema()
    repo = TaskRepository(db)
    with db.session() as conn:
        now = "2026-09-09T00:00:00+00:00"
        conn.execute(
            """
            INSERT INTO users (user_id, email, display_name, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("u-1", "u-1@example.test", "Test", now, now),
        )
    manager = TaskManager(repo)
    task_id = manager.create("u-1", "upload", None, {})
    manager.start(task_id)
    manager.publish(task_id, "progress", {"percentage": 50})
    manager.request_cancel(task_id)

    assert [event.event_id for event in manager.events_after(task_id, 1)] == [2, 3]
    assert repo.get(task_id)["status"] == "cancel_requested"


@pytest.mark.asyncio
@pytest.mark.parametrize("separate_managers", [False, True])
async def test_import_completion_stream_emits_completed_event_when_payload_registration_is_in_progress(
    separate_managers,
) -> None:
    """A successful import must not turn into PROCESS_RESTARTED during completion."""
    from narravant.services.tasks import EphemeralTaskEvents, TaskManager

    class DelayedEphemeralEvents(EphemeralTaskEvents):
        def __init__(self) -> None:
            super().__init__()
            self.registration_started = Event()
            self.allow_registration = Event()

        def put(self, task_id: str, event_id: int, payload: dict[str, object], ttl_seconds: int) -> None:
            self.registration_started.set()
            assert self.allow_registration.wait(timeout=1)
            super().put(task_id, event_id, payload, ttl_seconds)

    db = DatabaseManager(":memory:")
    db.init_schema()
    repo = TaskRepository(db)
    with db.session() as conn:
        now = "2026-09-09T00:00:00+00:00"
        conn.execute(
            """
            INSERT INTO users (user_id, email, display_name, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("u-1", "u-1@example.test", "Test", now, now),
        )
    events = DelayedEphemeralEvents()
    manager = TaskManager(repo, poll_interval_seconds=0, ephemeral_events=events)
    stream_manager = (
        TaskManager(TaskRepository(db), poll_interval_seconds=0, ephemeral_events=events)
        if separate_managers else manager
    )
    task_id = manager.create("u-1", "document_import", None, {})
    manager.start(task_id)

    worker = Thread(
        target=manager.complete_import_draft,
        args=(task_id, {"import_draft": {"document_id": "draft-1"}}, 60),
    )
    worker.start()
    assert events.registration_started.wait(timeout=1)
    release = Timer(0.1, events.allow_registration.set)
    release.start()
    frames = [frame async for frame in stream_manager.stream(task_id, 1, heartbeat_seconds=15)]
    release.join()
    worker.join()

    assert len(frames) == 1
    assert "event: completed\n" in frames[0]
    assert '"import_draft"' in frames[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_first", [True, False])
@pytest.mark.parametrize("operation", ["import", "shorten"])
async def test_import_completion_cancel_race_has_one_terminal_and_matching_draft(monkeypatch, cancel_first, operation):
    from concurrent.futures import ThreadPoolExecutor

    from narravant.domain.import_duration import GenerationOptions, GenerationPolicy
    from narravant.domain.tasks import TaskStateError
    from narravant.services.import_duration import make_duration_limit
    from narravant.services.ingestion import validate_import
    from test_import_api import _native_bytes, _service, _service_with_adapter

    if operation == "shorten":
        service, _, _, manager = _service_with_adapter()
        filename = "shortened.fountain"
        content = (
            b"INT. CABIN - DAY #1#\n\n@MAYA\nThe river rose, and she knew that the group with her would need shelter.\n"
        )
        options = GenerationOptions(
            GenerationPolicy("shorten", make_duration_limit(10, service.generation_defaults.profile), ""),
            "Synthetic",
        )
    else:
        service, _, _, manager = _service()
        filename = "synthetic.json"
        content = _native_bytes()
        options = None
    imported = validate_import(
        filename,
        content,
        1024 * 1024,
        pdf_max_pages=100,
        fdx_max_depth=32,
        txt_minimum_confidence=0.70,
    )
    task_id = service.start("owner-1", imported, operation=operation)
    reached, release = Event(), Event()
    original = manager.repository.transition

    def paused_transition(task_id, expected, target):
        if expected == "running" and target == "completed":
            if cancel_first:
                reached.set()
                assert release.wait(5)
                return original(task_id, expected, target)
            result = original(task_id, expected, target)
            reached.set()
            assert release.wait(5)
            return result
        return original(task_id, expected, target)

    monkeypatch.setattr(manager.repository, "transition", paused_transition)
    with ThreadPoolExecutor() as pool:
        worker = pool.submit(service.run, task_id, content, options=options)
        try:
            assert reached.wait(5)
            if cancel_first:
                manager.request_cancel(task_id)
            else:
                with pytest.raises(TaskStateError):
                    manager.request_cancel(task_id)
        finally:
            release.set()
        worker.result(timeout=5)
    status = manager.repository.get(task_id)["status"]
    assert status == ("cancelled" if cancel_first else "completed")
    assert (service.drafts.get(task_id) is not None) is (not cancel_first)
    frames = [frame async for frame in manager.stream(task_id, 0, heartbeat_seconds=15)]
    terminals = [
        frame for frame in frames
        if any(f"event: {name}\n" in frame for name in ("completed", "error", "cancelled"))
    ]
    assert len(terminals) == 1
    assert f"event: {status}\n" in terminals[0]
    if cancel_first and operation == "shorten":
        assert "短縮版の生成をキャンセルしました。" in terminals[0]
    if not cancel_first:
        # 完了後の後処理例外が成功draftだけを削除しない。
        service._fail(task_id, "IMPORT_FAILED", "synthetic cleanup failure", retryable=False)
        assert service.drafts.get(task_id) is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("task_type", ["document_import", "document_shortening"])
async def test_completed_import_without_process_local_payload_still_requires_reimport(task_type) -> None:
    from narravant.db.database import DocumentRepository
    from narravant.services.tasks import EphemeralTaskEvents, TaskManager

    db = DatabaseManager(":memory:")
    db.init_schema()
    DocumentRepository(db).ensure_user("u-1", "u-1@example.test", "Test")
    repo = TaskRepository(db)
    manager = TaskManager(repo, ephemeral_events=EphemeralTaskEvents())
    task_id = manager.create("u-1", task_type, None, {})
    manager.start(task_id)
    manager.complete_import_draft(
        task_id, {"import_draft": {"source_fountain": "PRIVATE_SYNTHETIC_CONTENT"}}, 60,
    )
    restarted_manager = TaskManager(
        TaskRepository(db), poll_interval_seconds=0, ephemeral_events=EphemeralTaskEvents(),
    )

    frames = [
        frame async for frame in restarted_manager.stream(task_id, 1, heartbeat_seconds=15)
    ]

    assert len(frames) == 1
    assert "event: error\n" in frames[0]
    assert "PROCESS_RESTARTED" in frames[0]
    assert "PRIVATE_SYNTHETIC_CONTENT" not in frames[0]
    assert all("PRIVATE_SYNTHETIC_CONTENT" not in row["payload_json"] for row in repo.events_after(task_id, 0))


def test_published_document_completion_wins_a_cancellation_race_without_losing_sse_terminal_event() -> None:
    from narravant.services.tasks import TaskManager

    db = DatabaseManager(":memory:")
    db.init_schema()
    repo = TaskRepository(db)
    with db.session() as conn:
        now = "2026-09-09T00:00:00+00:00"
        conn.execute(
            """
            INSERT INTO users (user_id, email, display_name, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("u-1", "u-1@example.test", "Test", now, now),
        )
    manager = TaskManager(repo)
    task_id = manager.create("u-1", "upload", "doc-1", {})
    manager.start(task_id)
    manager.request_cancel(task_id)

    manager.complete_after_publication(task_id, {"document_id": "doc-1", "version_id": 1})

    assert repo.get(task_id)["status"] == "completed"
    assert manager.events_after(task_id, 0)[-1].event_type == "completed"


def test_startup_recovery_marks_inflight_task_failed_and_persists_retryable_error() -> None:
    from narravant.services.tasks import TaskManager

    db = DatabaseManager(":memory:")
    db.init_schema()
    repo = TaskRepository(db)
    with db.session() as conn:
        now = "2026-09-09T00:00:00+00:00"
        conn.execute(
            """
            INSERT INTO users (user_id, email, display_name, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            ("u-1", "u-1@example.test", "Test", now, now),
        )
    manager = TaskManager(repo)
    task_id = manager.create("u-1", "upload", None, {})
    manager.start(task_id)

    with db.session() as conn:
        conn.execute("""
            CREATE TRIGGER reject_recovery BEFORE INSERT ON task_events WHEN NEW.event_type='error'
            BEGIN SELECT RAISE(ABORT,'synthetic recovery interruption'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="synthetic recovery interruption"):
        manager.recover_interrupted()
    assert repo.get(task_id)["status"] == "running"
    with db.session() as conn:
        conn.execute("DROP TRIGGER reject_recovery")

    assert manager.recover_interrupted() == [task_id]
    assert repo.get(task_id)["status"] == "failed"
    assert manager.events_after(task_id, 1)[-1].payload["code"] == "PROCESS_RESTARTED"


def test_openapi_exposes_all_task_sse_payload_schemas() -> None:
    from narravant.main import app

    openapi = app.openapi()
    event_schema = openapi["paths"]["/api/v1/tasks/{task_id}/progress"]["get"]["responses"]["200"]["content"][
        "text/event-stream"
    ]["schema"]
    references = {item["$ref"] for item in event_schema["oneOf"]}

    assert references == {
        "#/components/schemas/TaskProgressEvent",
        "#/components/schemas/TaskCompletedEvent",
        "#/components/schemas/TaskErrorEvent",
        "#/components/schemas/TaskCancelledEvent",
    }


def test_openapi_canonical_tp_and_sse_schema_references_exist() -> None:
    from narravant.main import app

    openapi = app.openapi()
    schemas = openapi["components"]["schemas"]

    analysis_schema = schemas["AnalysisSchema"]
    tp_items = analysis_schema["properties"]["turning_points"]["items"]
    assert "oneOf" in tp_items
    assert tp_items["discriminator"]["propertyName"] == "availability"
    refs = [item["$ref"] for item in tp_items["oneOf"]]
    assert refs == [
        "#/components/schemas/IdentifiedTurningPointSchema",
        "#/components/schemas/NotApplicableTurningPointSchema",
    ]

    event_schema = openapi["paths"]["/api/v1/tasks/{task_id}/progress"]["get"]["responses"]["200"]["content"][
        "text/event-stream"
    ]["schema"]
    for event_ref in event_schema["oneOf"]:
        schema_name = event_ref["$ref"].split("/")[-1]
        assert schema_name in schemas
        event_obj = schemas[schema_name]
        for prop in event_obj.get("properties", {}).values():
            if "$ref" in prop:
                ref_name = prop["$ref"].split("/")[-1]
                assert ref_name in schemas, f"Missing schema for ref {prop['$ref']}"


def test_openapi_rejects_conflicting_schema_definitions() -> None:
    from narravant.main import _schemas_compatible

    existing = {
        "type": "object",
        "title": "Model",
        "properties": {"a": {"type": "string"}},
        "required": ["a"],
    }
    conflicting = {
        "type": "object",
        "title": "Model",
        "properties": {"b": {"type": "integer"}},
        "required": ["b"],
    }
    assert not _schemas_compatible(existing, conflicting)
