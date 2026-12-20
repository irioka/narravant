"""Stage and atomically activate a desktop workspace generation."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal
from uuid import uuid4

from narravant.core.settings import Settings
from narravant.db.database import SCHEMA_SQL
from narravant.db.migrations import (
    BASELINE_VERSION,
    initialize_new_database,
    load_vector_extension,
    migrate_working_copy,
    open_inspected_copy,
)
from narravant.workspace_backup import (
    copy_workspace_database,
    extract_backup_archive,
    validate_saved_documents,
    write_backup_archive,
)

DB_NAME = "narravant.sqlite3"
CONFIG_NAME = "config.yaml"
_STATE_ID = re.compile(r"[0-9a-f]{32}")
_APP_VERSION = re.compile(r"(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})")
_STATE_FORMAT = {"state_format": 1, "storage_format": "sqlite-json", "config_format": 1}


class WorkspaceError(RuntimeError):
    """A content-safe failure code for the local host."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class WorkspaceBusy(WorkspaceError):
    """Another app or workspace maintenance process holds the OS lock."""

    def __init__(self) -> None:
        super().__init__("WORKSPACE_BUSY")


@dataclass(frozen=True)
class WorkspaceTarget:
    app_version: str
    config_dir: Path
    database_version: int = BASELINE_VERSION
    migrations: Mapping[int, Sequence[str]] = field(default_factory=dict)
    validate_migration: Callable[[sqlite3.Connection], None] | None = None
    # Raise when older readers can no longer safely round-trip saved content.
    minimum_app_version: str = "0.11.0"


@dataclass(frozen=True)
class WorkspaceSource:
    kind: Literal["empty", "web_state", "active_state", "backup_archive", "previous"]
    path: Path | None = None
    config_path: Path | None = None


@dataclass(frozen=True)
class ActiveState:
    state_id: str
    directory: Path
    app_version: str
    database_version: int
    minimum_app_version: str
    previous_state_id: str | None = None


@dataclass(frozen=True)
class PreparedState:
    state_id: str
    directory: Path
    expected_current: str | None
    target: WorkspaceTarget
    counts: dict[str, int]
    previous_bytes: int | None

    @property
    def size_bytes(self) -> int:
        return _library_bytes(self.directory)


@dataclass(frozen=True)
class _Pointer:
    state_id: str | None = None
    previous_state_id: str | None = None
    retired_state_ids: tuple[str, ...] = ()


def _directory(path: Path, *, create: bool = False) -> Path:
    if create:
        path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not path.is_dir() or path.is_symlink() or path.is_junction():
        raise WorkspaceError("WORKSPACE_INVALID")
    return path


@contextmanager
def workspace_lock(root: Path) -> Iterator[None]:
    """Hold the same lock for workspace maintenance and the whole serving lifetime."""
    _directory(root, create=True)
    lock = root / "writer.lock"
    _file_stamp(lock)
    with lock.open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            raise WorkspaceBusy from None
        yield


def _file_stamp(path: Path) -> list[int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise WorkspaceError("PATH_INVALID")
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns]


def _hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _file_snapshot(path: Path, *, content: bool) -> dict | None:
    before = _file_stamp(path)
    if before is None:
        return None
    digest = _hash(path) if content else None
    if before != _file_stamp(path):
        raise WorkspaceError("SOURCE_CHANGED")
    return {"stamp": before, "hash": digest}


def _safe_json(path: Path, *, optional: bool = False) -> dict | None:
    def unique(pairs: list[tuple[str, object]]) -> dict:
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("Duplicate key")
        return result

    try:
        stamp = _file_stamp(path)
        if stamp is None and optional:
            return None
        if stamp is None or stamp[2] > 128 * 1024:
            raise ValueError("Metadata missing or too large")
        value = json.loads(path.read_bytes(), object_pairs_hook=unique)
        if not isinstance(value, dict):
            raise ValueError("Expected an object")
        return value
    except (OSError, ValueError, WorkspaceError):
        raise WorkspaceError("WORKSPACE_INVALID") from None


def _valid_id(value: object) -> bool:
    return isinstance(value, str) and _STATE_ID.fullmatch(value) is not None


def _version(value: object) -> tuple[int, ...]:
    if not isinstance(value, str) or not _APP_VERSION.fullmatch(value):
        raise WorkspaceError("WORKSPACE_INVALID")
    return tuple(int(part) for part in value.split("."))


def _read_pointer(root: Path) -> _Pointer:
    if root.exists():
        _directory(root)
    value = _safe_json(root / "current.json", optional=True)
    if value is None:
        return _Pointer()
    current = value.get("state_id")
    previous = value.get("previous_state_id")
    retired = value.get("retired_state_ids", [])
    if (
        not _valid_id(current)
        or (previous is not None and (not _valid_id(previous) or current == previous))
        or not isinstance(retired, list)
        or any(not _valid_id(item) or item in (current, previous) for item in retired)
        or len(set(retired)) != len(retired)
    ):
        raise WorkspaceError("WORKSPACE_INVALID")
    return _Pointer(current, previous, tuple(retired))


def _read_state(root: Path, state_id: str, previous: str | None = None) -> ActiveState:
    directory = _directory(_directory(root / "states") / state_id)
    manifest = _safe_json(directory / "manifest.json")
    if (
        manifest is None
        or manifest.get("state_id", state_id) != state_id
        or type(manifest.get("database_version")) is not int
        or _file_stamp(directory / DB_NAME) is None
    ):
        raise WorkspaceError("WORKSPACE_INVALID")
    if any(
        type(manifest.get(key)) is not type(value) or manifest.get(key) != value for key, value in _STATE_FORMAT.items()
    ):
        raise WorkspaceError("WORKSPACE_INCOMPATIBLE")
    writer = manifest.get("app_version")
    minimum = manifest.get("minimum_app_version", writer)
    if _version(minimum) > _version(writer):
        raise WorkspaceError("WORKSPACE_INVALID")
    return ActiveState(state_id, directory, writer, manifest["database_version"], minimum, previous)


def _manifest(state_id: str, target: WorkspaceTarget) -> dict:
    if _version(target.minimum_app_version) > _version(target.app_version):
        raise WorkspaceError("WORKSPACE_INVALID")
    return {
        **_STATE_FORMAT,
        "state_id": state_id,
        "app_version": target.app_version,
        "minimum_app_version": target.minimum_app_version,
        "database_version": target.database_version,
    }


def read_active_workspace(root: Path) -> ActiveState | None:
    pointer = _read_pointer(root)
    if pointer.state_id is None:
        return None
    return _read_state(root, pointer.state_id, pointer.previous_state_id)


def _check_compatible(state: ActiveState, target: WorkspaceTarget) -> None:
    if (
        _version(state.minimum_app_version) > _version(target.app_version)
        or not BASELINE_VERSION <= state.database_version <= target.database_version
    ):
        raise WorkspaceError("WORKSPACE_INCOMPATIBLE")


def _sync_directory(path: Path) -> None:
    if os.name != "nt":
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _write_json(path: Path, value: dict) -> None:
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=True, separators=(",", ":"))
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())


def _write_pointer(root: Path, pointer: _Pointer) -> None:
    pending = root / f".current-{uuid4().hex}.json"
    try:
        _write_json(
            pending,
            {
                "state_id": pointer.state_id,
                "previous_state_id": pointer.previous_state_id,
                "retired_state_ids": pointer.retired_state_ids,
            },
        )
        pending.replace(root / "current.json")
        _sync_directory(root)
    finally:
        pending.unlink(missing_ok=True)


def _external_path(root: Path, path: Path | None) -> Path:
    if path is None or not path.is_absolute() or path.is_symlink():
        raise WorkspaceError("PATH_INVALID")
    resolved = path.resolve()
    if resolved.is_relative_to(root.resolve()) or resolved.is_relative_to(root.parent.resolve() / "secrets"):
        raise WorkspaceError("PATH_INVALID")
    return resolved


def _copy_config(source: Path | None, local: Path, database: Path, target: WorkspaceTarget) -> None:
    if source is None or _file_stamp(source) is None:
        Settings.load(target.config_dir, desktop_database=database)
        return
    before = _file_snapshot(source, content=True)
    Settings.load(target.config_dir, desktop_database=database, desktop_config=source)
    shutil.copyfile(source, local)
    if before != _file_snapshot(source, content=True) or before["hash"] != _hash(local):
        raise WorkspaceError("SOURCE_CHANGED")
    Settings.load(target.config_dir, desktop_database=database, desktop_config=local)


def _migrate(database: Path, target: WorkspaceTarget) -> None:
    if target.database_version == BASELINE_VERSION:
        return
    if target.validate_migration is None:
        raise WorkspaceError("WORKSPACE_INCOMPATIBLE")
    try:
        with closing(sqlite3.connect(database)) as connection:
            load_vector_extension(connection)
            migrate_working_copy(connection, target.database_version, target.migrations, target.validate_migration)
    except (sqlite3.Error, RuntimeError):
        raise WorkspaceError("WORKSPACE_INCOMPATIBLE") from None


def _staged_snapshot(directory: Path) -> dict:
    files = [directory / DB_NAME, directory / CONFIG_NAME, directory / "manifest.json"]
    return {path.name: _file_snapshot(path, content=True) for path in files}


def _source_checks(paths: list[tuple[Path, bool]]) -> list[dict]:
    return [
        {"path": str(path), "content": content, "snapshot": _file_snapshot(path, content=content)}
        for path, content in paths
    ]


def _verify_sources(checks: list[dict]) -> None:
    for item in checks:
        if _file_snapshot(Path(item["path"]), content=item["content"]) != item["snapshot"]:
            raise WorkspaceError("SOURCE_CHANGED")


def _recoverable_pointer(root: Path) -> dict | None:
    path = root / "current.json"
    info = _file_stamp(path)
    if info is None or info[2] > 128 * 1024:
        return None
    return _file_snapshot(path, content=True)


def _library_bytes(directory: Path) -> int:
    return sum(
        stamp[2]
        for name in (DB_NAME, DB_NAME + "-wal", DB_NAME + "-journal", CONFIG_NAME)
        if (stamp := _file_stamp(directory / name)) is not None
    )


def previous_workspace_bytes(root: Path, active: ActiveState) -> int | None:
    return _size_of_state(root, active.previous_state_id)


def _size_of_state(root: Path, state_id: str | None) -> int | None:
    if state_id is None:
        return None
    try:
        state = _read_state(root, state_id)
        return _library_bytes(state.directory)
    except (OSError, WorkspaceError):
        return None


def _prepare_locked(root: Path, source: WorkspaceSource, target: WorkspaceTarget) -> PreparedState:
    invalid_pointer = None
    try:
        pointer = _read_pointer(root)
    except WorkspaceError:
        if source.kind != "backup_archive" or (invalid_pointer := _recoverable_pointer(root)) is None:
            raise
        # A user-selected backup can repair an unreadable pointer. Preserve all existing generations.
        pointer = _Pointer()
    _version(target.app_version)
    staging = _directory(root / "staging", create=True)
    identifier = uuid4().hex
    directory = staging / identifier
    directory.mkdir(mode=0o700)
    destination = directory / DB_NAME
    try:
        input_database = input_config = None
        paths: list[tuple[Path, bool]] = []
        if source.kind == "web_state":
            input_database = _external_path(root, source.path)
            if source.config_path is not None:
                input_config = _external_path(root, source.config_path)
                if _file_stamp(input_config) is None:
                    raise WorkspaceError("PATH_INVALID")
        elif source.kind in ("active_state", "previous"):
            source_id = pointer.state_id if source.kind == "active_state" else pointer.previous_state_id
            if source_id is None:
                raise WorkspaceError("NO_PREVIOUS")
            state = _read_state(root, source_id)
            _check_compatible(state, target)
            input_database = state.directory / DB_NAME
            input_config = state.directory / CONFIG_NAME
        elif source.kind == "backup_archive":
            paths.append((_external_path(root, source.path), False))
        if input_database is not None:
            paths.extend((Path(str(input_database) + suffix), False) for suffix in ("", "-wal", "-journal", "-shm"))
        if input_config is not None:
            paths.append((input_config, True))
        if pointer.state_id is not None:
            try:
                current = _directory(_directory(root / "states") / pointer.state_id)
                current_config = current / CONFIG_NAME
                _file_stamp(current_config)
            except (OSError, WorkspaceError):
                # An unreadable old generation must not prevent explicit recovery.
                pass
            else:
                if current_config != input_config:
                    paths.append((current_config, True))
        checks = _source_checks(paths)
        if source.kind == "empty":
            initialize_new_database(destination, SCHEMA_SQL)
            counts = {"documents": 0, "versions": 0, "voices": 0}
            _copy_config(None, directory / CONFIG_NAME, destination, target)
        elif source.kind == "backup_archive":
            with TemporaryDirectory(dir=staging, prefix=".archive-") as scratch:
                extracted = Path(scratch)
                extract_backup_archive(Path(checks[0]["path"]), extracted)
                counts = copy_workspace_database(extracted / DB_NAME, destination, portable=True)
                _copy_config(extracted / CONFIG_NAME, directory / CONFIG_NAME, destination, target)
        elif input_database is not None:
            counts = copy_workspace_database(input_database, destination, portable=source.kind == "web_state")
            _copy_config(input_config, directory / CONFIG_NAME, destination, target)
        else:
            raise WorkspaceError("WORKSPACE_INVALID")
        _migrate(destination, target)
        _verify_sources(checks)
        _write_json(directory / "manifest.json", _manifest(identifier, target))
        saved = _staged_snapshot(directory)
        for name, snapshot in saved.items():
            if snapshot is not None:
                with (directory / name).open("rb+") as stream:
                    os.fsync(stream.fileno())
        _write_json(
            directory / ".prepared.json",
            {
                "expected_current": pointer.state_id,
                "source_checks": checks,
                "files": saved,
                "counts": counts,
                "invalid_pointer": invalid_pointer,
            },
        )
        _sync_directory(directory)
        _sync_directory(staging)
    except BaseException:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    return PreparedState(
        identifier, directory, pointer.state_id, target, counts, _size_of_state(root, pointer.state_id)
    )


def prepare_workspace(root: Path, source: WorkspaceSource, *, target: WorkspaceTarget) -> PreparedState:
    with workspace_lock(root):
        return _prepare_locked(root, source, target)


def _prepared_directory(root: Path, state_id: str) -> Path:
    if not _valid_id(state_id):
        raise WorkspaceError("WORKSPACE_INVALID")
    return _directory(_directory(root / "staging") / state_id)


def _activate_locked(
    root: Path,
    state_id: str,
    target: WorkspaceTarget,
    *,
    expected_current: str | None,
) -> ActiveState:
    prepared = _prepared_directory(root, state_id)
    marker = prepared / ".prepared.json"
    metadata = _safe_json(marker)
    if metadata is None or metadata.get("expected_current") != expected_current:
        raise WorkspaceError("SOURCE_CHANGED")
    pointer_snapshot = metadata.get("invalid_pointer")
    if pointer_snapshot is not None:
        if expected_current is not None or _recoverable_pointer(root) != pointer_snapshot:
            raise WorkspaceError("SOURCE_CHANGED")
        pointer = _Pointer()
    else:
        pointer = _read_pointer(root)
    if pointer.state_id != expected_current:
        raise WorkspaceError("SOURCE_CHANGED")
    manifest = _safe_json(prepared / "manifest.json")
    if manifest != _manifest(state_id, target):
        raise WorkspaceError("WORKSPACE_INCOMPATIBLE")
    if _staged_snapshot(prepared) != metadata.get("files") or any(
        path.name not in (DB_NAME, CONFIG_NAME, "manifest.json", marker.name) for path in prepared.iterdir()
    ):
        raise WorkspaceError("SOURCE_CHANGED")
    _verify_sources(metadata["source_checks"])
    states = _directory(root / "states", create=True)
    destination = states / state_id
    if destination.exists():
        raise WorkspaceError("WORKSPACE_INVALID")
    marker.unlink()
    prepared.rename(destination)
    _sync_directory(states)
    _sync_directory(root / "staging")
    retired = pointer.retired_state_ids + ((pointer.previous_state_id,) if pointer.previous_state_id else ())
    _write_pointer(root, _Pointer(state_id, pointer.state_id, retired))
    return ActiveState(
        state_id, destination, target.app_version, target.database_version,
        manifest["minimum_app_version"], pointer.state_id,
    )


def activate_workspace(root: Path, prepared: PreparedState, *, expected_current: str | None) -> ActiveState:
    return activate_prepared_workspace(root, prepared.state_id, prepared.target, expected_current=expected_current)


def activate_prepared_workspace(
    root: Path,
    state_id: str,
    target: WorkspaceTarget,
    *,
    expected_current: str | None,
) -> ActiveState:
    with workspace_lock(root):
        return _activate_locked(root, state_id, target, expected_current=expected_current)


def discard_prepared_workspace(root: Path, state_id: str) -> None:
    with workspace_lock(root):
        stage = _prepared_directory(root, state_id)
        if _safe_json(stage / ".prepared.json") is None:
            raise WorkspaceError("WORKSPACE_INVALID")
        shutil.rmtree(stage)


def backup_active_workspace(root: Path, destination: Path, *, target: WorkspaceTarget) -> dict[str, int]:
    with workspace_lock(root):
        active = read_active_workspace(root)
        if active is None:
            raise WorkspaceError("WORKSPACE_INVALID")
        _check_compatible(active, target)
        archive = _external_path(root, destination)
        staging = _directory(root / "staging", create=True)
        with TemporaryDirectory(dir=staging, prefix=".backup-") as scratch:
            directory = Path(scratch)
            database = directory / DB_NAME
            counts = copy_workspace_database(active.directory / DB_NAME, database, portable=True)
            _copy_config(active.directory / CONFIG_NAME, directory / CONFIG_NAME, database, target)
            write_backup_archive(archive, directory, app_version=active.app_version)
            return counts


def resolve_workspace_locked(root: Path, target: WorkspaceTarget) -> ActiveState:
    """Called with the serving process's lock held before opening the active database."""
    active = read_active_workspace(root)
    if active is not None:
        _check_compatible(active, target)
        # Reuse the original manifest so earlier compatible binaries can still open it.
        if (
            active.database_version == target.database_version
            and _version(active.minimum_app_version) >= _version(target.minimum_app_version)
        ):
            _file_stamp(active.directory / CONFIG_NAME)
            if active.app_version != target.app_version:
                try:
                    with open_inspected_copy(active.directory / DB_NAME, SCHEMA_SQL) as snapshot:
                        if snapshot is None:
                            raise WorkspaceError("LIBRARY_INVALID")
                        validate_saved_documents(snapshot)
                except (RuntimeError, sqlite3.Error, ValueError, TypeError, KeyError):
                    raise WorkspaceError("LIBRARY_INVALID") from None
            return active
    source = WorkspaceSource("empty" if active is None else "active_state")
    prepared = _prepare_locked(root, source, target)
    return _activate_locked(root, prepared.state_id, target, expected_current=prepared.expected_current)


def prune_retired_workspaces_locked(root: Path, verified_state: ActiveState, *, documents_readable: bool) -> None:
    """Remove only recorded automatic predecessors after a successful startup."""
    if not documents_readable:
        return
    pointer = _read_pointer(root)
    if pointer.state_id != verified_state.state_id or not pointer.retired_state_ids:
        return
    managed = {"manifest.json", CONFIG_NAME, DB_NAME, DB_NAME + "-wal", DB_NAME + "-shm", DB_NAME + "-journal"}
    pending = []
    for state_id in pointer.retired_state_ids:
        path = root / "states" / state_id
        if not path.exists():
            continue
        try:
            _read_state(root, state_id)
            entries = list(path.iterdir())
            if any(entry.name not in managed or _file_stamp(entry) is None for entry in entries):
                pending.append(state_id)
                continue
            for entry in entries:
                entry.unlink()
            path.rmdir()
        except (OSError, WorkspaceError):
            pending.append(state_id)
    _write_pointer(root, _Pointer(pointer.state_id, pointer.previous_state_id, tuple(pending)))
