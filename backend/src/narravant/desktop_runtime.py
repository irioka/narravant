"""Start the desktop sidecar over a private, bounded stdin/stdout protocol."""

import asyncio
import errno
import json
import os
import re
import socket
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import replace
from pathlib import Path
from typing import Literal

import uvicorn
from fastapi import FastAPI
from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError

from narravant.api.desktop_session import DesktopSession, mount_desktop_ui
from narravant.core.settings import DesktopConfigError, Settings
from narravant.main import APP_VERSION, create_app
from narravant.workspace import (
    CONFIG_NAME,
    DB_NAME,
    WorkspaceBusy,
    WorkspaceError,
    WorkspaceSource,
    WorkspaceTarget,
    activate_prepared_workspace,
    backup_active_workspace,
    discard_prepared_workspace,
    prepare_workspace,
    previous_workspace_bytes,
    prune_retired_workspaces_locked,
    resolve_workspace_locked,
    workspace_lock,
)
from narravant.workspace_backup import WorkspaceBackupError

PROTOCOL_VERSION = 1
MAX_FRAME_BYTES = 64 * 1024
_EMIT_LOCK = threading.Lock()


class LoopbackBindFailed(RuntimeError):
    """The sidecar could not acquire a local listener."""


class Launch(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["launch"]
    protocolVersion: Literal[1]
    hostPid: int = Field(ge=1, le=2**32 - 1)
    workspaceRoot: str = Field(min_length=1)
    assetsDir: str = Field(min_length=1)
    configDir: str = Field(min_length=1)
    appVersion: str = Field(min_length=1)
    token: SecretStr = Field(min_length=64, max_length=64)
    geminiKey: SecretStr | None = Field(default=None, min_length=1, max_length=4096)


class Maintenance(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal["maintenance"]
    protocolVersion: Literal[1]
    hostPid: int = Field(ge=1, le=2**32 - 1)
    workspaceRoot: str = Field(min_length=1)
    configDir: str = Field(min_length=1)
    appVersion: str = Field(min_length=1)
    operation: Literal["prepare", "activate", "discard", "backup"]
    source: Literal["web_state", "backup_archive", "previous"] | None = None
    sourcePath: str | None = Field(default=None, min_length=1)
    configPath: str | None = Field(default=None, min_length=1)
    destinationPath: str | None = Field(default=None, min_length=1)
    stateId: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")
    expectedCurrent: str | None = Field(default=None, pattern=r"^[0-9a-f]{32}$")


class Control(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    type: Literal[
        "shutdown", "credential_prepare", "credential_apply", "credential_abort", "credential_status", "settings_status"
    ]
    requestId: str | None = Field(default=None, pattern=r"^[0-9a-f-]{36}$")
    revision: int | None = Field(default=None, ge=1, le=2**53 - 1)
    key: SecretStr | None = Field(default=None, min_length=1, max_length=4096)


class Credentials:
    """Stage a key in memory and expose acknowledgements containing only status."""

    def __init__(self, app: FastAPI):
        self.app = app
        self.revision = 0
        self.state = "idle"
        self.pending: SecretStr | None = None
        self.app.state.credential_update_pending = False

    def handle(self, frame: Control) -> None:
        if frame.type == "settings_status":
            settings = self.app.state.settings
            _emit(
                "settings", requestId=frame.requestId, text=settings.gemini_model, voice=settings.gemini_tts_model,
                overrides=sorted(
                    (operation, config.model) for operation, config in settings.gemini_operation_settings.items()
                    if config.model and config.model != settings.gemini_model
                ),
            )
            return
        revision = frame.revision
        if revision is None:
            _emit("failed", code="INVALID_CONTROL_FRAME", requestId=frame.requestId)
            return
        status = "unknown"
        if frame.type == "credential_prepare" and revision > self.revision and self.state != "prepared":
            self.revision = revision
            self.pending = frame.key
            self.state = "prepared"
            self.app.state.credential_update_pending = True
        if frame.type == "credential_abort" and revision > self.revision and self.state != "prepared":
            # Record a rejected revision even if preparation never arrived.
            self.revision = revision
            self.state = "aborted"
        if revision == self.revision:
            if self.state == "prepared" and frame.type in {"credential_apply", "credential_abort"}:
                if frame.type == "credential_apply":
                    key = self.pending.get_secret_value() if self.pending is not None else None
                    if hasattr(self.app.state, "voice_catalog"):
                        self.app.state.voice_catalog.retire()
                        del self.app.state.voice_catalog
                    self.app.state.settings = replace(self.app.state.settings, gemini_api_key=key)
                self.pending = None
                self.state = "applied" if frame.type == "credential_apply" else "aborted"
                self.app.state.credential_update_pending = False
            status = self.state
        _emit("credential", revision=revision, state=status, requestId=frame.requestId)


def _emit(kind: str, **fields: object) -> None:
    message = json.dumps({"type": kind, **fields}, ensure_ascii=True, separators=(",", ":"))
    if len(message) > MAX_FRAME_BYTES:
        message = json.dumps({"type": "failed", "code": "RESPONSE_TOO_LARGE", "requestId": fields.get("requestId")})
    # HTTP workers and control handlers share the same line-delimited pipe.
    with _EMIT_LOCK:
        print(message, flush=True)


def _diagnose_task_failure(operation: str, code: str, retryable: bool, provider_status: int | None) -> None:
    if operation not in {"document_import", "document_shortening"}:
        return
    if re.fullmatch(r"[A-Z_]{1,64}", code) is None:
        code = "UNKNOWN_TASK_FAILURE"
    with suppress(OSError):
        _emit("task_failure", operation=operation, code=code, retryable=retryable, providerStatus=provider_status)


def _read_frames(fd: int) -> Iterator[bytes]:
    buffer = bytearray()
    while chunk := os.read(fd, 4096):
        buffer.extend(chunk)
        while (ending := buffer.find(b"\n")) >= 0:
            if ending > MAX_FRAME_BYTES:
                raise ValueError("Control frame exceeds limit")
            frame = bytes(buffer[:ending])
            del buffer[:ending + 1]
            yield frame
        if len(buffer) > MAX_FRAME_BYTES:
            raise ValueError("Control frame exceeds limit")
    if buffer:
        raise ValueError("Control frame is incomplete")


def _control(
    frames: Iterator[bytes], dispatch: Callable[[Control], None], stop: Callable[[], None],
) -> None:
    try:
        for raw in frames:
            frame = Control.model_validate_json(raw)
            if frame.type == "shutdown":
                break
            if frame.requestId is None or (frame.type == "credential_prepare" and "key" not in frame.model_fields_set):
                raise ValueError("Missing required control field")
            dispatch(frame)
    except (OSError, ValueError):
        _emit("failed", code="INVALID_CONTROL_FRAME")
    finally:
        stop()


@contextmanager
def _watch_windows_parent(pid: int, stop: Callable[[], None]) -> Iterator[None]:
    if sys.platform != "win32":
        yield
        return

    # Windows can retain a pipe handle after Electron's main process is killed.
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.WaitForSingleObject.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    kernel.WaitForSingleObject.restype = wintypes.DWORD
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    synchronize = 0x00100000
    wait_timeout = 258
    handle = kernel.OpenProcess(synchronize, False, pid)
    if not handle:
        raise ctypes.WinError(ctypes.get_last_error())
    finished = threading.Event()

    def wait_for_exit() -> None:
        while not finished.is_set():
            if kernel.WaitForSingleObject(handle, 200) != wait_timeout:
                stop()
                if not finished.wait(8):
                    os._exit(1)
                return

    watcher = threading.Thread(target=wait_for_exit, daemon=True)
    watcher.start()
    try:
        yield
    finally:
        finished.set()
        watcher.join()
        kernel.CloseHandle(handle)


class DesktopServer(uvicorn.Server):
    def __init__(self, config: uvicorn.Config, on_ready: Callable[[], None]):
        super().__init__(config)
        self.on_ready = on_ready
        self.ready = False

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets=sockets)
        if self.started and not self.should_exit:
            self.on_ready()
            self.ready = True


async def _serve(
    launch: Launch, frames: Iterator[bytes], root: Path, token: str, configure: Callable[[FastAPI], None] | None,
) -> bool:
    target = WorkspaceTarget(APP_VERSION, Path(launch.configDir))
    state = resolve_workspace_locked(root, target)
    key = launch.geminiKey.get_secret_value() if launch.geminiKey is not None else None
    settings = Settings.load(
        target.config_dir, desktop_database=state.directory / DB_NAME,
        desktop_key=key, desktop_config=state.directory / CONFIG_NAME,
    )
    launch.geminiKey = None
    del key
    app = create_app(settings)
    app.state.task_failure_diagnostic = _diagnose_task_failure
    del settings
    if configure is not None:
        configure(app)
    mount_desktop_ui(app, Path(launch.assetsDir))
    credentials = Credentials(app)
    loop = asyncio.get_running_loop()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        try:
            if sys.platform == "win32":
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            listener.bind(("127.0.0.1", 0))
        except OSError as exc:
            raise LoopbackBindFailed from exc
        port = listener.getsockname()[1]

        def ready() -> None:
            with suppress(OSError):
                prune_retired_workspaces_locked(
                    root, state, documents_readable=getattr(app.state, "current_documents_readable", False),
                )
            _emit("ready", protocolVersion=PROTOCOL_VERSION, port=port, version=APP_VERSION)

        server = DesktopServer(uvicorn.Config(
            DesktopSession(app, token, port), lifespan="on", proxy_headers=False, access_log=False,
            log_config=None, log_level="critical", timeout_graceful_shutdown=5, ws="websockets-sansio",
        ), ready)

        def dispatch(frame: Control) -> None:
            def handle() -> None:
                if server.ready:
                    credentials.handle(frame)
                else:
                    _emit("failed", code="NOT_READY", requestId=frame.requestId)

            loop.call_soon_threadsafe(handle)

        def stop() -> None:
            if not loop.is_closed():
                loop.call_soon_threadsafe(setattr, server, "should_exit", True)

        threading.Thread(target=_control, args=(frames, dispatch, stop), daemon=True).start()
        with _watch_windows_parent(launch.hostPid, stop):
            await server.serve(sockets=[listener])
        return server.ready


def main(configure: Callable[[FastAPI], None] | None = None) -> int:
    frames = _read_frames(sys.stdin.fileno())
    try:
        first = json.loads(next(frames))
        if isinstance(first, dict) and first.get("type") == "maintenance":
            return _maintenance_main(first)
        launch = Launch.model_validate(first)
        token = launch.token.get_secret_value()
        if not re.fullmatch(r"[0-9a-f]{64}", token) or launch.hostPid != os.getppid():
            raise ValueError("Invalid launch credentials")
        if not all(Path(path).is_absolute() for path in (launch.workspaceRoot, launch.assetsDir, launch.configDir)):
            raise ValueError("Desktop paths must be absolute")
    except (StopIteration, OSError, ValidationError, ValueError):
        _emit("failed", code="INVALID_LAUNCH")
        return 1
    if launch.appVersion != APP_VERSION:
        _emit("failed", code="VERSION_MISMATCH")
        return 1

    root = Path(launch.workspaceRoot)
    try:
        with workspace_lock(root):
            _emit("progress", stage="workspace")
            if asyncio.run(_serve(launch, frames, root, token, configure)):
                return 0
    except WorkspaceBusy:
        _emit("failed", code="WORKSPACE_BUSY")
        return 1
    except LoopbackBindFailed:
        _emit("failed", code="BIND_FAILED")
        return 1
    except DesktopConfigError as exc:
        _emit("failed", code="CONFIG_INVALID", line=exc.line, column=exc.column, setting=exc.setting)
        return 1
    except (WorkspaceError, WorkspaceBackupError) as exc:
        _emit("failed", code=exc.code)
        return 1
    except OSError as exc:
        _emit("failed", code="NO_SPACE" if exc.errno == errno.ENOSPC else "STARTUP_FAILED")
        return 1
    except Exception:
        # Startup exceptions can contain details from private settings or paths.
        _emit("failed", code="STARTUP_FAILED")
        return 1
    _emit("failed", code="STARTUP_FAILED")
    return 1


def _maintenance_main(frame: dict) -> int:
    operation = frame.get("operation")
    safe_operation = operation if operation in ("prepare", "activate", "discard", "backup") else None
    try:
        action = Maintenance.model_validate(frame)
        if action.hostPid != os.getppid():
            raise WorkspaceError("PROTOCOL_ERROR")
        if action.appVersion != APP_VERSION:
            raise WorkspaceError("VERSION_MISMATCH")
        paths = (action.workspaceRoot, action.configDir, action.sourcePath, action.configPath, action.destinationPath)
        if not all(path is None or Path(path).is_absolute() for path in paths):
            raise WorkspaceError("PATH_INVALID")
        with _watch_windows_parent(action.hostPid, lambda: os._exit(1)):
            result = _maintenance(action)
    except ValidationError:
        _emit("maintenance_result", operation=safe_operation, ok=False, code="PROTOCOL_ERROR")
    except DesktopConfigError as exc:
        _emit(
            "maintenance_result", operation=safe_operation, ok=False, code="CONFIG_INVALID",
            line=exc.line, column=exc.column, setting=exc.setting,
        )
    except (WorkspaceError, WorkspaceBackupError) as exc:
        _emit("maintenance_result", operation=safe_operation, ok=False, code=exc.code)
    except OSError as exc:
        code = "NO_SPACE" if exc.errno == errno.ENOSPC else "WORKSPACE_FAILED"
        _emit("maintenance_result", operation=safe_operation, ok=False, code=code)
    except Exception:
        _emit("maintenance_result", operation=safe_operation, ok=False, code="WORKSPACE_FAILED")
    else:
        _emit("maintenance_result", operation=safe_operation, ok=True, **result)
        return 0
    return 1


def _maintenance(action: Maintenance) -> dict:
    root = Path(action.workspaceRoot)
    target = WorkspaceTarget(APP_VERSION, Path(action.configDir))
    fields = action.model_fields_set - {
        "type", "protocolVersion", "hostPid", "workspaceRoot", "configDir", "appVersion", "operation",
    }
    if action.operation == "prepare" and fields <= {"source", "sourcePath", "configPath"}:
        if action.source is None or (
            (action.source == "previous") != (action.sourcePath is None)
            or (action.configPath is not None and action.source != "web_state")
        ):
            raise WorkspaceError("PROTOCOL_ERROR")
        source = WorkspaceSource(
            action.source,
            Path(action.sourcePath) if action.sourcePath is not None else None,
            Path(action.configPath) if action.configPath is not None else None,
        )
        stage = prepare_workspace(root, source, target=target)
        return {
            "stateId": stage.state_id, "expectedCurrent": stage.expected_current,
            "databaseVersion": stage.target.database_version, "stateBytes": stage.size_bytes,
            "previousBytes": stage.previous_bytes, **stage.counts,
        }
    if action.operation == "activate" and fields == {"stateId", "expectedCurrent"} and action.stateId is not None:
        active = activate_prepared_workspace(root, action.stateId, target, expected_current=action.expectedCurrent)
        return {
            "stateId": active.state_id, "databaseVersion": active.database_version,
            "previousBytes": previous_workspace_bytes(root, active),
        }
    if action.operation == "discard" and fields == {"stateId"} and action.stateId is not None:
        discard_prepared_workspace(root, action.stateId)
        return {}
    if action.operation == "backup" and fields == {"destinationPath"} and action.destinationPath is not None:
        return backup_active_workspace(root, Path(action.destinationPath), target=target)
    raise WorkspaceError("PROTOCOL_ERROR")


if __name__ == "__main__":
    raise SystemExit(main())
