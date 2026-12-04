import errno
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import zipfile
from contextlib import closing, contextmanager
from pathlib import Path
from types import SimpleNamespace
from zipfile import ZipFile, ZipInfo

import pytest

from narravant import workspace_backup
from narravant.db.database import DatabaseManager, DocumentRepository
from narravant.workspace_backup import (
    WorkspaceBackupError,
    copy_workspace_database,
    extract_backup_archive,
    write_backup_archive,
)


def _payload(document_id: str, version_id: int, title: str) -> dict:
    return {
        "document_id": document_id,
        "version_id": version_id,
        "title": title,
        "pronunciation_dictionary": [{"surface": "合成", "reading": "ごうせい"}],
        "voice_assignments": {"narrator": "voice_synthetic"},
    }


@pytest.fixture
def library(tmp_path: Path) -> Path:
    source = tmp_path / "先行 Web ライブラリ.sqlite3"
    db = DatabaseManager(str(source))
    db.init_schema()
    repo = DocumentRepository(db)
    repo.ensure_user("local-user", "local@example.test", "Synthetic")
    repo.create_document("active", "local-user", "Original", _payload("active", 1, "Original"))
    repo.update_document("active", 1, "Second", _payload("active", 2, "Second"), new_content_version_id=2)
    repo.rename_document("active", 2, "Renamed")
    repo.create_unpublished_draft_version(
        "active", 3, 3, _payload("active", 3, "UNSAVED_REVISION_MARKER"), "UNSAVED_REVISION_MARKER"
    )
    repo.create_document("removed", "local-user", "DELETED_DOCUMENT_MARKER", _payload("removed", 1, "Removed"))
    repo.soft_delete_document("removed")
    repo.create_document(
        "draft", "local-user", "INITIAL_DRAFT_MARKER", _payload("draft", 1, "Draft"), initial_is_saved=False
    )
    with db.session() as conn:
        conn.execute(
            "INSERT INTO voice_registry (owner_user_id, voice_id, created_at_source, registered_at, availability) "
            "VALUES ('local-user', 'voice_synthetic', 'unknown', 'now', 'unknown')"
        )
        conn.execute(
            "INSERT INTO voice_name_claims VALUES "
            "('local-user', 'synthetic', 'Synthetic', 'attempt-1', 'voice_synthetic', 'confirmed', 'now'), "
            "('local-user', 'abandoned', 'ABANDONED_VOICE_MARKER', 'attempt-2', NULL, 'reserved', 'now')"
        )
        conn.execute(
            "INSERT INTO background_tasks VALUES "
            "('task', 'local-user', 'import', NULL, 'queued', 'TASK_MARKER', NULL, 'now', 'now')"
        )
        conn.execute("INSERT INTO task_events VALUES ('task', 1, 'queued', 'EVENT_MARKER', 'now')")
    return source


@pytest.mark.parametrize("corruption", ["missing", "wrong_hash", "wrong_identity", "missing_current"])
def test_copy_rejects_corrupt_saved_history(library: Path, tmp_path: Path, corruption: str) -> None:
    with closing(sqlite3.connect(library)) as conn, conn:
        if corruption == "missing":
            conn.execute("DELETE FROM document_payloads WHERE document_id = 'active' AND version_id = 1")
        elif corruption == "wrong_hash":
            conn.execute("UPDATE document_payloads SET payload_json = '{}' WHERE document_id = 'active'")
        elif corruption == "wrong_identity":
            payload = json.dumps(_payload("other", 1, "Original"))
            conn.execute(
                "UPDATE document_payloads SET payload_json = ? WHERE document_id = 'active' AND version_id = 1",
                (payload,),
            )
            conn.execute(
                "UPDATE document_versions SET payload_sha256 = ? WHERE document_id = 'active' AND version_id = 1",
                (hashlib.sha256(payload.encode()).hexdigest(),),
            )
        else:
            conn.execute("UPDATE documents SET current_version_id = 17 WHERE document_id = 'active'")
    destination = tmp_path / "staged.sqlite3"
    before = library.read_bytes()
    with pytest.raises(WorkspaceBackupError) as error:
        copy_workspace_database(library, destination, portable=True)
    assert error.value.code == "LIBRARY_INVALID"
    assert not destination.exists()
    assert library.read_bytes() == before


def test_portable_copy_includes_wal_and_only_saved_authoritative_data(library: Path, tmp_path: Path) -> None:
    destination = tmp_path / "staged.sqlite3"
    with closing(sqlite3.connect(library)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("UPDATE documents SET title = '確定済み WAL' WHERE document_id = 'active'")
        writer.commit()
        # Preserve the DB + WAL left by an abruptly stopped writer without retaining the writer or SHM.
        stopped = tmp_path / "停止済み Web.sqlite3"
        wal = Path(f"{stopped}-wal")
        stopped.write_bytes(library.read_bytes())
        wal.write_bytes(Path(f"{library}-wal").read_bytes())
    sources = {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (stopped, wal)}
    assert copy_workspace_database(stopped, destination, portable=True) == {
        "documents": 1,
        "versions": 2,
        "voices": 1,
    }
    assert {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in sources} == sources
    assert not Path(f"{stopped}-shm").exists()
    for marker in ("DELETED_DOCUMENT", "INITIAL_DRAFT", "UNSAVED_REVISION", "TASK", "EVENT", "ABANDONED_VOICE"):
        assert f"{marker}_MARKER".encode() not in destination.read_bytes()
    with closing(sqlite3.connect(destination)) as conn:
        assert conn.execute("SELECT document_id, title, current_version_id FROM documents").fetchall() == [
            ("active", "確定済み WAL", 2)
        ]
        assert conn.execute("SELECT voice_id FROM voice_registry").fetchall() == [("voice_synthetic",)]
        assert conn.execute("SELECT state, voice_id FROM voice_name_claims").fetchall() == [
            ("confirmed", "voice_synthetic")
        ]
        payloads = conn.execute("SELECT payload_json FROM document_payloads ORDER BY version_id").fetchall()
        assert [json.loads(row[0]) for row in payloads] == [
            _payload("active", 1, "Original"),
            _payload("active", 2, "Second"),
        ]


def test_recovery_clone_keeps_state_for_previous_generation(library: Path, tmp_path: Path) -> None:
    output = tmp_path / "previous.sqlite3"
    assert copy_workspace_database(library, output, portable=False) == {"documents": 1, "versions": 2, "voices": 1}
    with closing(sqlite3.connect(output)) as conn:
        assert conn.execute(
            "SELECT document_id, deleted_at IS NOT NULL FROM documents ORDER BY document_id"
        ).fetchall() == [
            ("active", 0),
            ("draft", 0),
            ("removed", 1),
        ]
        assert conn.execute("SELECT event_type FROM task_events").fetchall() == [("queued",)]


def test_copy_refuses_a_source_that_changes_after_inspection(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "staged.sqlite3"
    real_inspect = workspace_backup.open_inspected_copy

    @contextmanager
    def inspect_then_change(path, schema, **kwargs):
        with real_inspect(path, schema, **kwargs) as inspected:
            snapshot = Path(inspected.execute("PRAGMA database_list").fetchone()[2])
            assert snapshot.is_relative_to(output.parent)
            yield inspected
            info = path.stat()
            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns - 1_000_000_000))

    monkeypatch.setattr(workspace_backup, "open_inspected_copy", inspect_then_change)
    with pytest.raises(WorkspaceBackupError) as error:
        copy_workspace_database(library, output, portable=True)
    assert error.value.code == "SOURCE_CHANGED"
    assert not output.exists()
    assert list(tmp_path.glob(".narravant-copy-*")) == []


def test_copy_rejects_symlinked_wal(library: Path, tmp_path: Path) -> None:
    sidecar = Path(f"{library}-wal")
    target = tmp_path / "foreign-wal"
    target.write_bytes(b"synthetic")
    try:
        sidecar.symlink_to(target)
    except OSError:
        pytest.skip("This platform cannot create filesystem symlinks in the test profile")
    with pytest.raises(WorkspaceBackupError) as error:
        copy_workspace_database(library, tmp_path / "staged.sqlite3", portable=True)
    assert error.value.code == "PATH_INVALID"
    assert target.read_bytes() == b"synthetic"


def test_copy_rejects_insufficient_space_before_writing(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    output = tmp_path / "staged.sqlite3"
    monkeypatch.setattr(shutil, "disk_usage", lambda path: SimpleNamespace(free=0))
    with pytest.raises(WorkspaceBackupError) as error:
        copy_workspace_database(library, output, portable=True)
    assert error.value.code == "NO_SPACE"
    assert list(tmp_path.glob(".narravant-copy-*")) == []
    assert not output.exists()


@pytest.mark.parametrize("zip64", [False, True])
def test_archive_restores_only_manifest_verified_files(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, zip64: bool
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    copy_workspace_database(library, state / "narravant.sqlite3", portable=True)
    (state / "config.yaml").write_text("{}\n", encoding="utf-8")
    (state / "unrelated.log").write_text("LOG_MARKER", encoding="utf-8")
    backup = tmp_path / "バックアップ.zip"
    if zip64:
        # Exercise ZIP64 headers and directory records without needing multi-gigabyte fixtures.
        monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 100)
    write_backup_archive(backup, state, app_version="0.10.0")
    assert (b"PK\x06\x06" in backup.read_bytes()) == zip64
    with ZipFile(backup) as archive:
        assert set(archive.namelist()) == {"manifest.json", "narravant.sqlite3", "config.yaml"}
        manifest = json.loads(archive.read("manifest.json"))
        assert manifest["database_version"] == 1
        assert manifest["files"]["config.yaml"] == {"size": 3, "sha256": hashlib.sha256(b"{}\n").hexdigest()}
    stage = tmp_path / "restore"
    stage.mkdir()
    extract_backup_archive(backup, stage)
    assert {entry.name: entry.read_bytes() for entry in stage.iterdir()} == {
        "narravant.sqlite3": (state / "narravant.sqlite3").read_bytes(),
        "config.yaml": b"{}\n",
    }


def test_failed_archive_publication_keeps_the_existing_backup(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    backup = tmp_path / "backup.zip"
    copy_workspace_database(library, state / "narravant.sqlite3", portable=True)
    write_backup_archive(backup, state, app_version="0.10.0")
    before = backup.read_bytes()

    def no_space(source, destination):
        raise OSError(errno.ENOSPC, "Synthetic filesystem error")

    monkeypatch.setattr(os, "replace", no_space)
    with pytest.raises(WorkspaceBackupError) as error:
        write_backup_archive(backup, state, app_version="0.11.0")
    assert error.value.code == "NO_SPACE"
    assert backup.read_bytes() == before
    assert list(tmp_path.glob(".narravant-backup-*")) == []


@pytest.mark.parametrize("filename", ["backup", "backup.zip.tmp"])
def test_backup_requires_a_final_zip_suffix(library: Path, tmp_path: Path, filename: str) -> None:
    state = tmp_path / "state"
    state.mkdir()
    backup = tmp_path / filename
    copy_workspace_database(library, state / "narravant.sqlite3", portable=True)
    with pytest.raises(WorkspaceBackupError) as error:
        write_backup_archive(backup, state, app_version="0.10.0")
    assert error.value.code == "PATH_INVALID"
    assert not backup.exists()


@pytest.mark.parametrize("existing", ["corrupt", "unrelated", "wrong_hash"])
def test_backup_keeps_an_unverified_existing_file(library: Path, tmp_path: Path, existing: str) -> None:
    state = tmp_path / "state"
    state.mkdir()
    backup = tmp_path / "backup.zip"
    copy_workspace_database(library, state / "narravant.sqlite3", portable=True)
    if existing == "corrupt":
        backup.write_bytes(b"This existing file is not a ZIP.")
    elif existing == "unrelated":
        with ZipFile(backup, "w") as archive:
            archive.writestr("unrelated.txt", "Keep this user file.")
    else:
        (state / "config.yaml").write_text("{}\n", encoding="utf-8")
        reference = tmp_path / "reference.zip"
        write_backup_archive(reference, state, app_version="0.10.0")
        with ZipFile(reference) as source, ZipFile(backup, "w") as archive:
            archive.writestr("manifest.json", source.read("manifest.json"))
            archive.writestr("narravant.sqlite3", source.read("narravant.sqlite3"))
            archive.writestr("config.yaml", "[]\n")
    original = backup.read_bytes()
    with pytest.raises(WorkspaceBackupError) as error:
        write_backup_archive(backup, state, app_version="0.11.0")
    assert error.value.code == "BACKUP_INVALID"
    assert backup.read_bytes() == original


def test_backup_allows_replacing_a_verified_zip_with_uppercase_extension(library: Path, tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    backup = tmp_path / "backup.ZIP"
    copy_workspace_database(library, state / "narravant.sqlite3", portable=True)
    write_backup_archive(backup, state, app_version="0.10.0")
    write_backup_archive(backup, state, app_version="0.11.0")
    with ZipFile(backup) as archive:
        assert json.loads(archive.read("manifest.json"))["app_version"] == "0.11.0"


def test_backup_keeps_an_existing_destination_edited_after_validation(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    backup = tmp_path / "backup.zip"
    copy_workspace_database(library, state / "narravant.sqlite3", portable=True)
    write_backup_archive(backup, state, app_version="0.10.0")
    fsync = os.fsync

    def edit_destination(descriptor):
        backup.write_bytes(b"Edited while the new backup was being written.")
        fsync(descriptor)

    monkeypatch.setattr(os, "fsync", edit_destination)
    with pytest.raises(WorkspaceBackupError) as error:
        write_backup_archive(backup, state, app_version="0.11.0")
    assert error.value.code == "SOURCE_CHANGED"
    assert backup.read_bytes() == b"Edited while the new backup was being written."


def test_new_backup_does_not_clobber_a_file_created_at_publication(
    library: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    backup = tmp_path / "backup.zip"
    copy_workspace_database(library, state / "narravant.sqlite3", portable=True)
    method = "rename" if os.name == "nt" else "link"
    publish = getattr(os, method)
    replace = os.replace

    def create_competing_file(operation):
        def raced(source, destination):
            Path(destination).write_bytes(b"Created by another process.")
            return operation(source, destination)

        return raced

    monkeypatch.setattr(os, method, create_competing_file(publish))
    monkeypatch.setattr(os, "replace", create_competing_file(replace))
    with pytest.raises(WorkspaceBackupError) as error:
        write_backup_archive(backup, state, app_version="0.10.0")
    assert error.value.code == "SOURCE_CHANGED"
    assert backup.read_bytes() == b"Created by another process."
    assert list(tmp_path.glob(".narravant-backup-*")) == []


@pytest.mark.parametrize(
    "fault", ["traversal", "case_collision", "duplicate", "link", "wrong_hash", "future_version", "duplicate_key"]
)
def test_archive_rejects_invalid_members_without_extracting(tmp_path: Path, fault: str) -> None:
    data = b"synthetic"
    payload = {
        "backup_format": 1,
        "database_version": 2 if fault == "future_version" else 1,
        "storage_format": "sqlite-json",
        "config_format": 1,
        "app_version": "0.10.0",
        "created_at": "2026-12-03T12:00:00+00:00",
        "files": {
            "narravant.sqlite3": {
                "size": len(data),
                "sha256": "0" * 64 if fault == "wrong_hash" else hashlib.sha256(data).hexdigest(),
            }
        },
    }
    backup = tmp_path / "malformed.zip"
    with ZipFile(backup, "w") as archive:
        manifest = json.dumps(payload)
        if fault == "duplicate_key":
            manifest = manifest.replace('"backup_format": 1', '"backup_format": 2, "backup_format": 1')
        archive.writestr("manifest.json", manifest)
        if fault == "link":
            symlink = ZipInfo("narravant.sqlite3")
            symlink.create_system = 3
            symlink.external_attr = (stat.S_IFLNK | 0o777) << 16
            archive.writestr(symlink, data)
        else:
            archive.writestr("narravant.sqlite3", data)
        if fault == "duplicate":
            with pytest.warns(UserWarning, match="Duplicate name"):
                archive.writestr("narravant.sqlite3", data)
        if fault in {"traversal", "case_collision"}:
            archive.writestr("../escaped" if fault == "traversal" else "NARRAVANT.SQLITE3", data)
    stage = tmp_path / "restore"
    stage.mkdir()
    with pytest.raises(WorkspaceBackupError) as error:
        extract_backup_archive(backup, stage)
    assert error.value.code == "BACKUP_INVALID"
    assert not list(stage.iterdir())
    assert not (tmp_path / "escaped").exists()
