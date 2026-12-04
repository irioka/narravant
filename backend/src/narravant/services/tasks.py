"""Persisted task state machine and replayable SSE event source."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import suppress
from dataclasses import dataclass
from threading import RLock
from time import monotonic, time
from typing import Any

from narravant.db.database import TaskRepository
from narravant.domain.tasks import TERMINAL_TASK_STATUSES, TaskStateError, TaskStatus, validate_transition

TaskFailureDiagnostic = Callable[[str, str, bool, int | None], None]


@dataclass(frozen=True)
class PersistedTaskEvent:
    event_id: int
    event_type: str
    payload: dict[str, Any]


class EphemeralTaskEvents:
    """Process-local completed import payloads, deliberately excluded from SQLite replay."""

    def __init__(self) -> None:
        # Synchronize completion registration and SSE reads across per-request TaskManager instances.
        self.completion_lock = RLock()
        self._events: dict[str, tuple[PersistedTaskEvent, float]] = {}

    def put(self, task_id: str, event_id: int, payload: dict[str, Any], ttl_seconds: int) -> None:
        self._events[task_id] = (PersistedTaskEvent(event_id, "completed", payload), monotonic() + ttl_seconds)

    def after(self, task_id: str, event_id: int) -> list[PersistedTaskEvent]:
        event = self._live_event(task_id)
        return [event] if event is not None and event.event_id > event_id else []

    def has(self, task_id: str) -> bool:
        return self._live_event(task_id) is not None

    def _live_event(self, task_id: str) -> PersistedTaskEvent | None:
        item = self._events.get(task_id)
        if item is None:
            return None
        event, expires_at = item
        if monotonic() >= expires_at:
            del self._events[task_id]
            return None
        return event


ephemeral_task_events = EphemeralTaskEvents()


EPHEMERAL_RESULT_LOST_MESSAGES = {
    "document_import": "サーバー再起動またはdraft有効期限切れのため、Importを再実行してください。",
    "document_shortening": "サーバー再起動またはdraft有効期限切れのため、短縮版の生成を再実行してください。",
    "pronunciation_dictionary": "サーバー再起動または有効期限切れのため、読み候補の作成を再実行してください。",
}


def import_cancellation_message(task_type: str) -> str:
    if task_type == "document_shortening":
        return "短縮版の生成をキャンセルしました。"
    return "Importをキャンセルしました。"


class TaskManager:
    def __init__(
        self,
        repository: TaskRepository,
        poll_interval_seconds: float = 0.25,
        ephemeral_events: EphemeralTaskEvents | None = None,
        failure_diagnostic: TaskFailureDiagnostic | None = None,
    ) -> None:
        self.repository = repository
        self.poll_interval_seconds = poll_interval_seconds
        self.ephemeral_events = ephemeral_events or ephemeral_task_events
        self.failure_diagnostic = failure_diagnostic
        self._import_completion_lock = self.ephemeral_events.completion_lock

    def create(self, owner_user_id: str, task_type: str, document_id: str | None, payload: dict[str, Any]) -> str:
        task_id = str(uuid.uuid4())
        self.repository.create(task_id, owner_user_id, task_type, document_id, payload)
        self.publish(task_id, "progress", {"phase": "queued", "percentage": 0, "message": "処理を開始します。"})
        return task_id

    def start(self, task_id: str) -> None:
        self._transition(task_id, TaskStatus.RUNNING)

    def request_cancel(self, task_id: str) -> None:
        event = ("progress", {"phase": "cancelling", "percentage": 0, "message": "キャンセルを要求しました。"})
        try:
            self._transition(task_id, TaskStatus.CANCEL_REQUESTED, event)
        except TaskStateError:
            # A worker can start the task between the snapshot and the write.
            current = self.repository.get(task_id)
            if current is None or TaskStatus(current["status"]) is not TaskStatus.RUNNING:
                raise
            self._transition(task_id, TaskStatus.CANCEL_REQUESTED, event)

    def complete(self, task_id: str, payload: dict[str, Any]) -> None:
        self._transition(task_id, TaskStatus.COMPLETED, ("completed", payload))

    def complete_import_draft(self, task_id: str, payload: dict[str, Any], ttl_seconds: int) -> bool:
        return self.complete_ephemeral_result(task_id, payload, ttl_seconds)

    def complete_ephemeral_result(self, task_id: str, payload: dict[str, Any], ttl_seconds: int) -> bool:
        """Register a completed payload only if completion wins the cancellation CAS."""
        with self._import_completion_lock:
            if not self.repository.transition(task_id, TaskStatus.RUNNING.value, TaskStatus.COMPLETED.value):
                task = self.repository.get(task_id)
                if task is not None and TaskStatus(task["status"]) is TaskStatus.CANCEL_REQUESTED:
                    self.cancel(task_id, import_cancellation_message(task["task_type"]))
                    return False
                raise TaskStateError(f"Cannot complete import task {task_id}")
            persisted = self.events_after(task_id, 0)
            next_event_id = (persisted[-1].event_id if persisted else 0) + 1
            self.ephemeral_events.put(task_id, next_event_id, payload, ttl_seconds)
            return True

    def complete_after_publication(self, task_id: str, payload: dict[str, Any]) -> None:
        """Record completion when cancellation races with an already-published document.

        Workers check cancellation before publishing. Once the revision commits,
        completion records that outcome even if cancellation arrived concurrently.
        """
        task = self.repository.get(task_id)
        if task is None:
            raise KeyError(task_id)
        current = TaskStatus(task["status"])
        if current is TaskStatus.RUNNING:
            self.complete(task_id, payload)
            return
        if current is TaskStatus.CANCEL_REQUESTED and self.repository.transition_and_append_event(
            task_id, TaskStatus.CANCEL_REQUESTED.value, TaskStatus.COMPLETED.value, "completed", payload
        ):
            return
        raise TaskStateError(f"Cannot complete published task from {current}")

    def fail(self, task_id: str, payload: dict[str, Any], *, provider_status: int | None = None) -> None:
        task_type = self._transition(task_id, TaskStatus.FAILED, ("error", payload))
        code = payload.get("code")
        if self.failure_diagnostic is not None and isinstance(code, str):
            # Diagnostics are best-effort after the task state and its error event are committed.
            with suppress(Exception):
                self.failure_diagnostic(task_type, code, payload.get("retryable") is True, provider_status)

    def cancel(self, task_id: str, message: str) -> None:
        self._transition(task_id, TaskStatus.CANCELLED, ("cancelled", {"message": message}))

    def recover_interrupted(self) -> list[str]:
        return self.repository.fail_interrupted(
            {"code": "PROCESS_RESTARTED", "message": "サーバー再起動のため処理を中断しました。", "retryable": True},
        )

    def publish(self, task_id: str, event_type: str, payload: dict[str, Any]) -> int:
        return self.repository.append_event(task_id, event_type, payload)

    def events_after(self, task_id: str, last_event_id: int) -> list[PersistedTaskEvent]:
        persisted = [
            PersistedTaskEvent(row["event_id"], row["event_type"], json.loads(row["payload_json"]))
            for row in self.repository.events_after(task_id, last_event_id)
        ]
        return [
            *persisted,
            *self.ephemeral_events.after(task_id, persisted[-1].event_id if persisted else last_event_id),
        ]

    async def stream(
        self,
        task_id: str,
        last_event_id: int,
        heartbeat_seconds: float,
        expires_at_epoch_seconds: int | None = None,
        clock: Callable[[], float] = time,
    ) -> AsyncIterator[str]:
        cursor = last_event_id
        last_activity = monotonic()
        while True:
            with self._import_completion_lock:
                task = self.repository.get(task_id)
                events = self.events_after(task_id, cursor)
                completed_import_without_payload = (
                    task is not None
                    and TaskStatus(task["status"]) is TaskStatus.COMPLETED
                    and task["task_type"] in EPHEMERAL_RESULT_LOST_MESSAGES
                    and not self.ephemeral_events.has(task_id)
                )
            for event in events:
                cursor = event.event_id
                last_activity = monotonic()
                yield self._format_event(event)
            if task is None or TaskStatus(task["status"]) in TERMINAL_TASK_STATUSES:
                if completed_import_without_payload:
                    yield self._format_event(
                        PersistedTaskEvent(
                            cursor + 1,
                            "error",
                            {
                                "code": "PROCESS_RESTARTED",
                                "message": EPHEMERAL_RESULT_LOST_MESSAGES[task["task_type"]],
                                "retryable": True,
                            },
                        )
                    )
                return
            if expires_at_epoch_seconds is not None and clock() >= expires_at_epoch_seconds:
                return
            if monotonic() - last_activity >= heartbeat_seconds:
                last_activity = monotonic()
                yield ": heartbeat\n\n"
            await asyncio.sleep(self.poll_interval_seconds)

    def _transition(
        self, task_id: str, target: TaskStatus, event: tuple[str, dict[str, Any]] | None = None,
    ) -> str:
        task = self.repository.get(task_id)
        if task is None:
            raise KeyError(task_id)
        current = TaskStatus(task["status"])
        validate_transition(current, target)
        if event is None:
            changed = self.repository.transition(task_id, current.value, target.value)
        else:
            changed = self.repository.transition_and_append_event(task_id, current.value, target.value, *event)
        if not changed:
            raise TaskStateError(f"Concurrent task state change for {task_id}")
        return task["task_type"]

    @staticmethod
    def _format_event(event: PersistedTaskEvent) -> str:
        payload = json.dumps(event.payload, ensure_ascii=False)
        return f"id: {event.event_id}\nevent: {event.event_type}\ndata: {payload}\n\n"
