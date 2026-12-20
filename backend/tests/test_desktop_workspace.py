import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path

import pytest

from narravant.core.settings import DesktopConfigError
from narravant.db.database import DatabaseManager, DocumentRepository
from narravant.main import APP_VERSION, BACKEND_ROOT
from narravant.workspace import (
    DB_NAME,
    WorkspaceError,
    WorkspaceSource,
    WorkspaceTarget,
    activate_workspace,
    backup_active_workspace,
    prepare_workspace,
    prune_retired_workspaces_locked,
    read_active_workspace,
    resolve_workspace_locked,
    workspace_lock,
)

_major, _minor, _patch = map(int, APP_VERSION.split("."))
NEXT_APP_VERSION = f"{_major}.{_minor}.{_patch + 1}"
LATER_APP_VERSION = f"{_major}.{_minor}.{_patch + 2}"


@pytest.fixture
def target() -> WorkspaceTarget:
    return WorkspaceTarget(APP_VERSION, BACKEND_ROOT)


def test_staged_workspace_does_not_publish_until_expected_pointer_matches(tmp_path, target):
    root = tmp_path / "日本語 workspace"
    first = prepare_workspace(root, WorkspaceSource("empty"), target=target)
    assert read_active_workspace(root) is None
    old = activate_workspace(root, first, expected_current=None)
    second = prepare_workspace(root, WorkspaceSource("empty"), target=target)
    assert read_active_workspace(root) == old
    with pytest.raises(WorkspaceError, match="SOURCE_CHANGED"):
        activate_workspace(root, second, expected_current=None)
    assert read_active_workspace(root) == old
    new = activate_workspace(root, second, expected_current=old.state_id)
    assert new.previous_state_id == old.state_id
    assert old.directory.is_dir()


def test_changed_configuration_blocks_switch_without_changing_source_or_active(tmp_path, target):
    root = tmp_path / "workspace"
    source = tmp_path / "Web ライブラリ"
    source.mkdir()
    template = prepare_workspace(root, WorkspaceSource("empty"), target=target)
    database = source / "narravant.sqlite3"
    database.write_bytes((template.directory / database.name).read_bytes())
    config = source / "config.yaml"
    config.write_text("gemini:\n  model: gemini-3.8-flash\n", encoding="utf-8")
    before = database.read_bytes()
    staged = prepare_workspace(
        root,
        WorkspaceSource("web_state", path=database, config_path=config),
        target=target,
    )
    config.write_text("gemini:\n  model: gemini-4-hydrogen\n", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="SOURCE_CHANGED"):
        activate_workspace(root, staged, expected_current=None)
    assert read_active_workspace(root) is None
    assert database.read_bytes() == before
    assert "gemini-4-hydrogen" in config.read_text(encoding="utf-8")


def _active(root: Path, target: WorkspaceTarget):
    with workspace_lock(root):
        return resolve_workspace_locked(root, target)


def test_restore_preview_detects_new_current_configuration(tmp_path, target):
    root = tmp_path / "workspace"
    active = _active(root, target)
    archive = tmp_path / "backup.zip"
    backup_active_workspace(root, archive, target=target)
    staged = prepare_workspace(root, WorkspaceSource("backup_archive", archive), target=target)
    current_config = active.directory / "config.yaml"
    settings = "gemini:\n  model: gemini-4-hydrogen\n"
    current_config.write_text(settings, encoding="utf-8")
    with pytest.raises(WorkspaceError, match="SOURCE_CHANGED"):
        activate_workspace(root, staged, expected_current=active.state_id)
    assert read_active_workspace(root) == active
    assert current_config.read_text(encoding="utf-8") == settings


def test_empty_configuration_round_trips_in_workspace_backup(tmp_path, target):
    root = tmp_path / "workspace"
    first = _active(root, target)
    _synthetic_document(first.directory / DB_NAME)
    (first.directory / "config.yaml").touch()
    archive = tmp_path / "backup.zip"
    backup_active_workspace(root, archive, target=target)
    staged = prepare_workspace(root, WorkspaceSource("backup_archive", archive), target=target)
    restored = activate_workspace(root, staged, expected_current=first.state_id)
    assert (restored.directory / "config.yaml").read_bytes() == b""
    repository = DocumentRepository(DatabaseManager(str(restored.directory / DB_NAME)))
    assert repository.get_document("work")["title"] == "改題あり"


def test_web_import_refuses_invalid_yaml_and_preserves_both_profiles(tmp_path, target):
    root = tmp_path / "workspace"
    active = _active(root, target)
    source = tmp_path / "Web library.sqlite3"
    DatabaseManager(str(source)).init_schema()
    before = source.read_bytes()
    config = tmp_path / "config.yaml"
    contents = "gemini: [invalid YAML\n"
    config.write_text(contents, encoding="utf-8")
    with pytest.raises(DesktopConfigError, match="Invalid YAML"):
        prepare_workspace(root, WorkspaceSource("web_state", source, config), target=target)
    assert read_active_workspace(root) == active
    assert source.read_bytes() == before
    assert config.read_text(encoding="utf-8") == contents
    assert list((root / "staging").iterdir()) == []


def _synthetic_document(database: Path) -> DocumentRepository:
    db = DatabaseManager(str(database))
    repo = DocumentRepository(db)
    repo.ensure_user("synthetic", "synthetic@example.test", "Synthetic")
    data = {
        "document_id": "work",
        "version_id": 1,
        "title": "合成題名",
        "source_fountain": "INT. SYNTHETIC ROOM - DAY",
        "pronunciation_dictionary": {"entries": [{"surface": "合成", "reading": "ごうせい"}]},
        "voice_assignments": [{"speaker": "NARRATOR", "voice_id": "voice_synthetic"}],
    }
    repo.create_document("work", "synthetic", "合成題名", data)
    repo.update_document(
        "work",
        1,
        "保存版",
        {**data, "version_id": 2, "title": "保存版"},
        new_content_version_id=2,
    )
    repo.rename_document("work", 2, "改題あり")
    return repo


def test_web_import_backup_and_explicit_restore_preserve_saved_revisions_and_previous_state(tmp_path, target):
    root = tmp_path / "Desktop profile"
    source = tmp_path / "源本 の作品.sqlite3"
    DatabaseManager(str(source)).init_schema()
    original = _synthetic_document(source)
    before = source.read_bytes()
    (tmp_path / "secrets").mkdir()
    key = tmp_path / "secrets" / "gemini.enc"
    key.write_bytes(b"synthetic encrypted credential")
    prepared = prepare_workspace(root, WorkspaceSource("web_state", source), target=target)
    assert prepared.counts == {"documents": 1, "versions": 2, "voices": 0}
    imported = activate_workspace(root, prepared, expected_current=None)
    imported_repo = DocumentRepository(DatabaseManager(str(imported.directory / DB_NAME)))
    assert imported_repo.get_document("work")["title"] == "改題あり"
    for version in (1, 2):
        assert (
            imported_repo.read_structured_script("work", version)[0]
            == original.read_structured_script("work", version)[0]
        )
    assert source.read_bytes() == before

    exported = tmp_path / "portable backup.zip"
    assert backup_active_workspace(root, exported, target=target) == prepared.counts
    with pytest.raises(WorkspaceError, match="PATH_INVALID"):
        backup_active_workspace(root, key, target=target)
    blank = prepare_workspace(root, WorkspaceSource("empty"), target=target)
    overwritten = activate_workspace(root, blank, expected_current=imported.state_id)
    restore = prepare_workspace(root, WorkspaceSource("backup_archive", exported), target=target)
    restored = activate_workspace(root, restore, expected_current=overwritten.state_id)
    assert restored.previous_state_id == overwritten.state_id
    repo = DocumentRepository(DatabaseManager(str(restored.directory / DB_NAME)))
    assert repo.get_document("work")["title"] == "改題あり"
    assert repo.read_structured_script("work", 2)[0]["voice_assignments"][0]["voice_id"] == "voice_synthetic"
    assert key.read_bytes() == b"synthetic encrypted credential"
    assert exported.is_file()


@pytest.mark.parametrize("version", ["0.11.0", "0.11.1"])
def test_compatible_upgrade_preserves_generation_for_previous_binary(tmp_path, version):
    root = tmp_path / "workspace"
    old = WorkspaceTarget(version, BACKEND_ROOT)
    original = _active(root, old)
    file = original.directory / "manifest.json"
    legacy = json.loads(file.read_text())
    legacy.pop("minimum_app_version", None)
    file.write_text(json.dumps(legacy))
    original = read_active_workspace(root)
    pointer = (root / "current.json").read_bytes()
    upgraded = _active(root, WorkspaceTarget("0.12.0", BACKEND_ROOT))
    _synthetic_document(upgraded.directory / DB_NAME)
    assert upgraded == original == _active(root, old)
    assert (root / "current.json").read_bytes() == pointer
    repo = DocumentRepository(DatabaseManager(str(original.directory / DB_NAME)))
    assert repo.get_document("work")["title"] == "改題あり"


@pytest.mark.parametrize("change", [
    {"minimum_app_version": "0.13.0"}, {"database_version": 2}, {"config_format": 2},
    {"state_format": 2}, {"storage_format": "unknown"}, {"minimum_app_version": None},
])
def test_future_workspace_must_be_explicitly_compatible(tmp_path, change):
    root = tmp_path / "workspace"
    current = WorkspaceTarget("0.12.0", BACKEND_ROOT)
    future = _active(root, WorkspaceTarget("0.13.0", BACKEND_ROOT))
    assert _active(root, current) == future
    file = future.directory / "manifest.json"
    file.write_text(json.dumps({**json.loads(file.read_text()), **change}))
    paths = [file, root / "current.json", future.directory / DB_NAME]
    before = [path.read_bytes() for path in paths]
    with pytest.raises(WorkspaceError):
        _active(root, current)
    assert [path.read_bytes() for path in paths] == before


def _next_generation(root, version):
    target = WorkspaceTarget(version, BACKEND_ROOT)
    staged = prepare_workspace(root, WorkspaceSource("active_state"), target=target)
    return activate_workspace(root, staged, expected_current=staged.expected_current)


def test_explicit_generation_switch_retains_previous_until_verified(tmp_path, target):
    root = tmp_path / "workspace"
    baseline = _active(root, target)
    assert _active(root, target) == baseline
    successor = _next_generation(root, NEXT_APP_VERSION)
    assert successor.previous_state_id == baseline.state_id
    assert baseline.directory.is_dir()
    next_target = WorkspaceTarget(LATER_APP_VERSION, BACKEND_ROOT)
    newest = _next_generation(root, LATER_APP_VERSION)
    assert newest.previous_state_id == successor.state_id
    assert baseline.directory.is_dir()
    with workspace_lock(root):
        prune_retired_workspaces_locked(root, newest, documents_readable=False)
        assert baseline.directory.is_dir()
        prune_retired_workspaces_locked(root, newest, documents_readable=True)
    assert not baseline.directory.exists()
    assert successor.directory.is_dir()
    assert _active(root, next_target) == newest
    previous = prepare_workspace(root, WorkspaceSource("previous"), target=next_target)
    recovered = activate_workspace(root, previous, expected_current=newest.state_id)
    assert recovered.state_id != successor.state_id
    assert recovered.previous_state_id == newest.state_id


def test_retirement_keeps_unmanaged_files_in_the_configuration_folder(tmp_path, target):
    root = tmp_path / "workspace"
    old = _active(root, target)
    manual_copy = old.directory / "config.yaml.bak"
    manual_copy.write_text("# synthetic backup\n", encoding="utf-8")
    _next_generation(root, NEXT_APP_VERSION)
    current = _next_generation(root, LATER_APP_VERSION)
    with workspace_lock(root):
        prune_retired_workspaces_locked(root, current, documents_readable=True)
    assert manual_copy.read_text(encoding="utf-8") == "# synthetic backup\n"
    assert (old.directory / DB_NAME).is_file()
    assert read_active_workspace(root) == current


def test_explicit_backup_restore_repairs_corrupt_pointer_without_deleting_generations(tmp_path, target):
    root = tmp_path / "workspace"
    original = _active(root, target)
    archive = tmp_path / "backup.zip"
    backup_active_workspace(root, archive, target=target)
    pointer = root / "current.json"
    pointer.write_text('{"corrupt"', encoding="utf-8")
    with pytest.raises(WorkspaceError, match="WORKSPACE_INVALID"):
        _active(root, target)
    source = WorkspaceSource("backup_archive", archive)
    first = prepare_workspace(root, source, target=target)
    pointer.write_text("changed again", encoding="utf-8")
    with pytest.raises(WorkspaceError, match="SOURCE_CHANGED"):
        activate_workspace(root, first, expected_current=None)
    retry = prepare_workspace(root, source, target=target)
    restored = activate_workspace(root, retry, expected_current=None)
    assert original.directory.is_dir()
    assert restored.previous_state_id is None
    assert _active(root, target) == restored


def _crash(root: Path, code: str, *args: str) -> int:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(BACKEND_ROOT / "src")
    return subprocess.run(
        [sys.executable, "-c", code, str(root), str(BACKEND_ROOT), *args],
        timeout=20,
        env=env,
        check=False,
        capture_output=True,
    ).returncode


@pytest.mark.parametrize("after_swap", [False, True])
def test_actual_process_exit_at_pointer_boundary_has_only_an_old_or_complete_new_state(tmp_path, target, after_swap):
    root = tmp_path / "workspace"
    active = _active(root, target)
    candidate = prepare_workspace(root, WorkspaceSource("empty"), target=target)
    code = """
import os
import sys
from pathlib import Path
import narravant.workspace as w
root, config, old, new, version, after = sys.argv[1:]
publish = w._write_pointer
def exit_at_publish(root, pointer):
    if after == "True":
        publish(root, pointer)
    os._exit(71)
w._write_pointer = exit_at_publish
w.activate_prepared_workspace(Path(root), new, w.WorkspaceTarget(version, Path(config)), expected_current=old)
"""
    assert _crash(root, code, active.state_id, candidate.state_id, APP_VERSION, str(after_swap)) == 71
    state = _active(root, target)
    assert state.state_id == (candidate.state_id if after_swap else active.state_id)
    with closing(sqlite3.connect(state.directory / DB_NAME)) as connection:
        assert connection.execute("PRAGMA user_version").fetchone() == (1,)


@pytest.mark.parametrize("phase", ["database", "payload", "config", "migration"])
def test_process_exit_during_preparation_preserves_current_and_retry_does_not_reuse_stage(tmp_path, target, phase):
    root = tmp_path / "workspace"
    active = _active(root, target)
    _synthetic_document(active.directory / DB_NAME)
    config = active.directory / "config.yaml"
    config.write_text("{}\n", encoding="utf-8")
    before = (active.directory / DB_NAME).read_bytes()
    code = """
import os
import sqlite3
import sys
from pathlib import Path
import narravant.workspace as w
import narravant.workspace_backup as backup
root, config, next_version, phase = sys.argv[1:]
def stop(*args):
    if phase == "config":
        args[1].write_text("partial: ", encoding="utf-8")
    os._exit(73)
if phase in {"database", "payload"}:
    original_connect = sqlite3.connect
    class Connection(sqlite3.Connection):
        def backup(self, target, **kwargs):
            if phase == "database":
                return super().backup(target, pages=1, progress=lambda _status, remaining, _total: remaining and stop())
            return super().backup(target, **kwargs)
    def connect(path, *args, **kwargs):
        connection = original_connect(path, *args, factory=Connection, **kwargs)
        if phase == "payload" and Path(path).name == w.DB_NAME and ".narravant-copy-" in str(path):
            def trace(sql):
                if sql.lstrip().upper().startswith("INSERT INTO DOCUMENT_PAYLOADS"):
                    stop()
            connection.set_trace_callback(trace)
        return connection
    backup.sqlite3.connect = connect
if phase == "config":
    w._copy_config = stop
target = w.WorkspaceTarget(next_version, Path(config))
if phase == "migration":
    target = w.WorkspaceTarget(next_version, Path(config), 2, {1: ("CREATE TABLE test_only (id INTEGER)",)}, stop)
workspace = Path(root)
source = w.WorkspaceSource("active_state")
if phase == "payload":
    elsewhere = workspace.parent / "Web.sqlite3"
    elsewhere.write_bytes((w.read_active_workspace(workspace).directory / w.DB_NAME).read_bytes())
    source = w.WorkspaceSource("web_state", elsewhere)
w.prepare_workspace(workspace, source, target=target)
"""
    assert _crash(root, code, NEXT_APP_VERSION, phase) == 73
    assert read_active_workspace(root) == active
    assert (active.directory / DB_NAME).read_bytes() == before
    assert config.read_text(encoding="utf-8") == "{}\n"
    interrupted = {item.name for item in (root / "staging").iterdir()}
    assert interrupted
    retry = _next_generation(root, NEXT_APP_VERSION)
    assert retry.state_id not in interrupted and retry.previous_state_id == active.state_id
    document = DocumentRepository(DatabaseManager(str(retry.directory / DB_NAME))).get_document("work")
    assert document["title"] == "改題あり"


def test_registered_sqlite_migration_uses_a_working_copy_and_keeps_prior_schema(tmp_path, target):
    root = tmp_path / "workspace"
    active = _active(root, target)
    with closing(sqlite3.connect(active.directory / DB_NAME)) as conn:
        before = conn.execute("PRAGMA user_version").fetchone()[0]

    def check(connection):
        assert connection.execute("PRAGMA user_version").fetchone() == (2,)
        assert connection.execute("SELECT name FROM sqlite_master WHERE name='test_only'").fetchone()

    migrated_target = WorkspaceTarget(
        NEXT_APP_VERSION,
        BACKEND_ROOT,
        2,
        {1: ("CREATE TABLE test_only (id INTEGER)",)},
        check,
    )
    migrated = _active(root, migrated_target)
    with closing(sqlite3.connect(migrated.directory / DB_NAME)) as conn:
        check(conn)
    with closing(sqlite3.connect(active.directory / DB_NAME)) as conn:
        assert conn.execute("PRAGMA user_version").fetchone() == (before,)
    assert json.loads((root / "current.json").read_text())["previous_state_id"] == active.state_id


def test_raising_minimum_even_with_same_schema_requires_new_generation(tmp_path):
    root = tmp_path / "workspace"
    original = _active(root, WorkspaceTarget("0.11.0", BACKEND_ROOT))
    target = WorkspaceTarget("0.13.0", BACKEND_ROOT, minimum_app_version="0.13.0")
    updated = _active(root, target)
    assert updated.previous_state_id == original.state_id
    with pytest.raises(WorkspaceError, match="WORKSPACE_INCOMPATIBLE"):
        _active(root, WorkspaceTarget("0.12.0", BACKEND_ROOT))


def test_compatible_upgrade_detects_damaged_history_before_writing(tmp_path):
    root = tmp_path / "workspace"
    original = _active(root, WorkspaceTarget("0.11.0", BACKEND_ROOT))
    path = original.directory / DB_NAME
    repo = _synthetic_document(path)
    with repo.db.session() as conn:
        conn.execute("UPDATE document_versions SET payload_sha256 = 'bad' WHERE version_id = 1")
    before = path.read_bytes()
    with pytest.raises(WorkspaceError, match="LIBRARY_INVALID"):
        _active(root, WorkspaceTarget("0.12.0", BACKEND_ROOT))
    assert path.read_bytes() == before
    assert read_active_workspace(root) == original


def test_unmarked_future_generation_rejects_older_app(tmp_path):
    root = tmp_path / "workspace"
    future = _active(root, WorkspaceTarget("0.13.0", BACKEND_ROOT))
    file = future.directory / "manifest.json"
    manifest = json.loads(file.read_text())
    del manifest["minimum_app_version"]
    file.write_text(json.dumps(manifest))
    with pytest.raises(WorkspaceError, match="WORKSPACE_INCOMPATIBLE"):
        _active(root, WorkspaceTarget("0.12.0", BACKEND_ROOT))


def test_compatible_upgrade_refuses_linked_config(tmp_path):
    root = tmp_path / "workspace"
    original = _active(root, WorkspaceTarget("0.11.1", BACKEND_ROOT))
    external = tmp_path / "external.yaml"
    external.write_text("{}")
    try:
        (original.directory / "config.yaml").symlink_to(external)
    except OSError:
        pytest.skip("Symbolic links unavailable")
    with pytest.raises(WorkspaceError, match="PATH_INVALID"):
        _active(root, WorkspaceTarget("0.12.0", BACKEND_ROOT))
    assert external.read_text() == "{}"
