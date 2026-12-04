"""Copy stopped SQLite libraries and verify portable workspace ZIP files."""

import errno
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import struct
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory, mkstemp
from typing import BinaryIO
from zipfile import ZIP_DEFLATED, ZIP_STORED, BadZipFile, LargeZipFile, ZipFile, ZipInfo
from zlib import error as ZlibError

from narravant.db.database import SCHEMA_SQL, DocumentRepository
from narravant.db.migrations import (
    BASELINE_VERSION,
    UnsupportedLibraryVersion,
    check_baseline,
    initialize_baseline,
    load_vector_extension,
    open_inspected_copy,
)

_DATABASE_NAME = "narravant.sqlite3"
_CONFIG_NAME = "config.yaml"
_MANIFEST_NAME = "manifest.json"
_BACKUP_FORMAT = 1
_CONFIG_FORMAT = 1
_STORAGE_FORMAT = "sqlite-json"
_LIMITS = {_DATABASE_NAME: 2**63 - 1, _CONFIG_NAME: 1_048_576, _MANIFEST_NAME: 65_536}
_CHUNK_SIZE = 1024 * 1024
_END_OF_DIRECTORY = struct.Struct("<4s4H2IH")
_ZIP64_LOCATOR = struct.Struct("<4sIQI")
_ZIP64_END = struct.Struct("<4sQ2H2I4Q")
_LOCAL_HEADER = struct.Struct("<4s5H3I2H")
_VERSIONS = {
    "backup_format": _BACKUP_FORMAT,
    "database_version": BASELINE_VERSION,
    "storage_format": _STORAGE_FORMAT,
    "config_format": _CONFIG_FORMAT,
}
_APP_VERSION = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+(?:-[A-Za-z0-9.-]+)?(?:\+[A-Za-z0-9.-]+)?")


class WorkspaceBackupError(RuntimeError):
    """A fixed error code suitable for a desktop operation response."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _file_stamp(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise WorkspaceBackupError("PATH_INVALID")
    return _stat_stamp(info)


def _stat_stamp(info: os.stat_result) -> tuple[int, int, int, int, int]:
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@contextmanager
def _open_unchanged(path: Path, stamp: tuple[int, int, int, int, int]) -> Iterator[BinaryIO]:
    with path.open("rb") as handle:
        opened = _stat_stamp(os.fstat(handle.fileno()))
        # Windows path and handle stats can report different ctime values for the same file.
        identity_length = 4 if os.name == "nt" else 5
        if opened[:identity_length] != stamp[:identity_length]:
            raise WorkspaceBackupError("SOURCE_CHANGED")
        yield handle
        if _stat_stamp(os.fstat(handle.fileno())) != opened or _file_stamp(path) != stamp:
            raise WorkspaceBackupError("SOURCE_CHANGED")


def _database_stamps(source: Path) -> dict[str, tuple[int, int, int, int, int] | None]:
    return {suffix: _file_stamp(source.with_name(source.name + suffix)) for suffix in ("", "-wal", "-journal", "-shm")}


def _ensure_space(path: Path, required: int) -> None:
    if shutil.disk_usage(path).free < required:
        raise WorkspaceBackupError("NO_SPACE")


def _path_error(exc: OSError) -> WorkspaceBackupError:
    no_space = exc.errno in {errno.ENOSPC, getattr(errno, "EDQUOT", errno.ENOSPC)}
    return WorkspaceBackupError("NO_SPACE" if no_space else "PATH_INVALID")


def _validate_saved_documents(conn: sqlite3.Connection) -> dict[str, int]:
    # An initial unsaved draft is valid, but cannot hide a broken pointer to saved history.
    broken_current = conn.execute(
        """
        SELECT 1 FROM documents d
        LEFT JOIN document_versions c ON c.document_id = d.document_id AND c.version_id = d.current_version_id
        WHERE d.deleted_at IS NULL AND (
            c.version_id IS NULL OR (c.is_saved = 0 AND EXISTS (
                SELECT 1 FROM document_versions v WHERE v.document_id = d.document_id AND v.is_saved = 1
            ))
        ) LIMIT 1
        """
    ).fetchone()
    if broken_current:
        raise WorkspaceBackupError("LIBRARY_INVALID")

    version_count = 0
    for document_id, version_id, generation, digest, encoded in conn.execute(
        """
        SELECT v.document_id, v.version_id, v.gcs_generation, v.payload_sha256, p.payload_json
        FROM document_versions v JOIN documents d ON d.document_id = v.document_id
        LEFT JOIN document_payloads p ON p.document_id = v.document_id AND p.version_id = v.version_id
        WHERE d.deleted_at IS NULL AND v.is_saved = 1
        """
    ):
        if (
            not isinstance(encoded, str)
            or type(generation) is not int
            or generation < 1
            or type(version_id) is not int
            or version_id < 1
            or hashlib.sha256(encoded.encode("utf-8")).hexdigest() != digest
        ):
            raise WorkspaceBackupError("LIBRARY_INVALID")
        DocumentRepository._check_identity(document_id, version_id, json.loads(encoded))
        version_count += 1
    document_count = conn.execute(
        """
        SELECT COUNT(*) FROM documents d JOIN document_versions v
        ON v.document_id = d.document_id AND v.version_id = d.current_version_id
        WHERE d.deleted_at IS NULL AND v.is_saved = 1
        """
    ).fetchone()[0]
    voice_count = conn.execute("SELECT COUNT(*) FROM voice_registry").fetchone()[0]
    return {"documents": document_count, "versions": version_count, "voices": voice_count}


def _write_portable_database(snapshot: Path, database: Path) -> None:
    database.touch(mode=0o600, exist_ok=False)
    with closing(sqlite3.connect(database)) as conn:
        load_vector_extension(conn)
        initialize_baseline(conn, SCHEMA_SQL)
        conn.execute("ATTACH DATABASE ? AS source", (str(snapshot),))
        conn.execute("PRAGMA foreign_keys=ON")
        # Build a new file from an allowlist. Deleted SQLite pages and sqlite-vec shadow data
        # never enter it. Startup reconstructs the Valence index from the saved payloads.
        with conn:
            conn.execute("INSERT INTO users SELECT * FROM source.users")
            conn.execute("INSERT INTO voice_registry SELECT * FROM source.voice_registry")
            conn.execute(
                """
                INSERT INTO voice_name_claims SELECT c.* FROM source.voice_name_claims c
                JOIN voice_registry r ON r.owner_user_id = c.owner_user_id AND r.voice_id = c.voice_id
                WHERE c.state = 'confirmed'
                """
            )
            conn.execute(
                """
                INSERT INTO documents SELECT d.* FROM source.documents d
                JOIN source.document_versions v
                    ON v.document_id = d.document_id AND v.version_id = d.current_version_id
                WHERE d.deleted_at IS NULL AND v.is_saved = 1
                """
            )
            conn.execute(
                """
                INSERT INTO document_versions SELECT v.* FROM source.document_versions v
                JOIN documents d ON d.document_id = v.document_id WHERE v.is_saved = 1
                """
            )
            conn.execute(
                """
                INSERT INTO document_payloads SELECT p.* FROM source.document_payloads p
                JOIN document_versions v ON v.document_id = p.document_id AND v.version_id = p.version_id
                """
            )


def copy_workspace_database(source: Path, destination: Path, *, portable: bool) -> dict[str, int]:
    """Verify a stopped library and publish a checked clone to a new staging path."""
    try:
        if _file_stamp(destination) is not None:
            raise WorkspaceBackupError("PATH_INVALID")
        original = _database_stamps(source)
        if original[""] is None:
            raise WorkspaceBackupError("LIBRARY_INVALID")
        source_bytes = sum(info[2] for info in original.values() if info is not None)
        # Inspection and backup can coexist. After inspection closes, the same space is
        # available for the fresh portable database on the app-owned staging volume.
        _ensure_space(destination.parent, source_bytes * 2 + _CHUNK_SIZE)

        with TemporaryDirectory(dir=destination.parent, prefix=".narravant-copy-") as directory:
            snapshot_file = Path(directory) / "snapshot.sqlite3"
            snapshot_file.touch(mode=0o600, exist_ok=False)
            with open_inspected_copy(source, SCHEMA_SQL, scratch_directory=Path(directory)) as inspected:
                if inspected is None:
                    raise WorkspaceBackupError("SOURCE_CHANGED")
                summary = _validate_saved_documents(inspected)
                with closing(sqlite3.connect(snapshot_file)) as snapshot:
                    inspected.backup(snapshot)
                    snapshot.execute("PRAGMA journal_mode=DELETE")
            if _database_stamps(source) != original:
                raise WorkspaceBackupError("SOURCE_CHANGED")

            output = snapshot_file
            if portable:
                output = Path(directory) / _DATABASE_NAME
                _write_portable_database(snapshot_file, output)
            with closing(sqlite3.connect(output)) as conn:
                load_vector_extension(conn)
                check_baseline(conn, SCHEMA_SQL)
                if _validate_saved_documents(conn) != summary:
                    raise WorkspaceBackupError("LIBRARY_INVALID")
            with output.open("r+b") as handle:
                os.fsync(handle.fileno())
            if _database_stamps(source) != original:
                raise WorkspaceBackupError("SOURCE_CHANGED")
            os.link(output, destination)
            return summary
    except WorkspaceBackupError:
        raise
    except UnsupportedLibraryVersion:
        raise WorkspaceBackupError("LIBRARY_UNSUPPORTED") from None
    except sqlite3.Error as exc:
        code = "NO_SPACE" if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL else "LIBRARY_INVALID"
        raise WorkspaceBackupError(code) from None
    except RuntimeError as exc:
        if getattr(exc.__cause__, "sqlite_errorcode", None) == sqlite3.SQLITE_FULL:
            raise WorkspaceBackupError("NO_SPACE") from None
        code = "SOURCE_CHANGED" if "during inspection" in str(exc) else "LIBRARY_INVALID"
        raise WorkspaceBackupError(code) from None
    except (ValueError, RecursionError):
        raise WorkspaceBackupError("LIBRARY_INVALID") from None
    except OSError as exc:
        raise _path_error(exc) from None


def _unique_object(items: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for name, value in items:
        if name in result:
            raise WorkspaceBackupError("BACKUP_INVALID")
        result[name] = value
    return result


def _validate_app_version(version: object) -> None:
    if not isinstance(version, str) or len(version) > 80 or not _APP_VERSION.fullmatch(version):
        raise WorkspaceBackupError("BACKUP_INVALID")


def _zip64_directory(handle: BinaryIO, end_position: int) -> tuple[int, int, int, int] | None:
    locator_position = end_position - _ZIP64_LOCATOR.size
    if locator_position < 0:
        return None
    handle.seek(locator_position)
    signature, disk, record_position, disks = _ZIP64_LOCATOR.unpack(handle.read(_ZIP64_LOCATOR.size))
    if signature != b"PK\x06\x07":
        return None
    if disk or disks != 1 or record_position != locator_position - _ZIP64_END.size:
        raise WorkspaceBackupError("BACKUP_INVALID")
    handle.seek(record_position)
    signature, size, _, _, disk, directory_disk, disk_count, count, length, start = _ZIP64_END.unpack(
        handle.read(_ZIP64_END.size)
    )
    if signature != b"PK\x06\x06" or size != _ZIP64_END.size - 12 or disk or directory_disk or disk_count != count:
        raise WorkspaceBackupError("BACKUP_INVALID")
    return record_position, start, length, count


def _zip_directory(handle: BinaryIO, size: int) -> tuple[int, int, int]:
    # Bound ZipFile's central directory read before it allocates the directory and ZipInfo objects.
    end_position = size - _END_OF_DIRECTORY.size
    if end_position < 0:
        raise WorkspaceBackupError("BACKUP_INVALID")
    handle.seek(end_position)
    signature, disk, directory_disk, disk_count, count, length, start, comment = _END_OF_DIRECTORY.unpack(
        handle.read(_END_OF_DIRECTORY.size)
    )
    if signature != b"PK\x05\x06" or disk or directory_disk or comment or count != disk_count:
        raise WorkspaceBackupError("BACKUP_INVALID")
    zip64 = _zip64_directory(handle, end_position)
    if zip64 is not None:
        end_position, start64, length64, count64 = zip64
        if (start, length, count) != (min(start64, 0xFFFFFFFF), min(length64, 0xFFFFFFFF), min(count64, 0xFFFF)):
            raise WorkspaceBackupError("BACKUP_INVALID")
        start, length, count = start64, length64, count64
    if count not in (2, 3) or length > 1024 or start + length != end_position:
        raise WorkspaceBackupError("BACKUP_INVALID")
    return start, length, count


def _validate_zip_entries(
    handle: BinaryIO, entries: list[ZipInfo], directory: tuple[int, int, int]
) -> dict[str, ZipInfo]:
    start, length, count = directory
    members: dict[str, ZipInfo] = {}
    offset = 0
    for entry in sorted(entries, key=lambda item: item.header_offset):
        name = entry.filename
        if (
            name not in _LIMITS
            or name in members
            or name != entry.orig_filename
            or entry.header_offset != offset
            or entry.comment
            or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)
            or entry.external_attr & 0x410  # DOS directory or Windows reparse point.
            or entry.flag_bits & ~0x800  # The writer uses complete local headers and never encrypts.
            or entry.compress_type not in (ZIP_STORED, ZIP_DEFLATED)
            or not (0 if name == _CONFIG_NAME else 1) <= entry.file_size <= _LIMITS[name]
            or not (0 if entry.compress_type == ZIP_STORED else 1) <= entry.compress_size <= _LIMITS[name] + _CHUNK_SIZE
            or (entry.compress_type == ZIP_STORED and entry.compress_size != entry.file_size)
        ):
            raise WorkspaceBackupError("BACKUP_INVALID")
        if entry.extra:
            sizes = struct.pack("<QQ", entry.file_size, entry.compress_size)
            position = struct.pack("<Q", entry.header_offset)
            if entry.extra not in (
                b"\x01\x00" + struct.pack("<H", len(data)) + data for data in (sizes, position, sizes + position)
            ):
                raise WorkspaceBackupError("BACKUP_INVALID")
        handle.seek(offset)
        header = _LOCAL_HEADER.unpack(handle.read(_LOCAL_HEADER.size))
        signature, _, flags, method, _, _, crc, compressed, size, name_length, extra_length = header
        expected_header = (b"PK\x03\x04", entry.flag_bits, entry.compress_type, entry.CRC, len(name))
        if (signature, flags, method, crc, name_length) != expected_header:
            raise WorkspaceBackupError("BACKUP_INVALID")
        if handle.read(len(name)) != name.encode("ascii"):
            raise WorkspaceBackupError("BACKUP_INVALID")
        if extra_length == 20 and size == compressed == 0xFFFFFFFF:
            expected = struct.pack("<HHQQ", 1, 16, entry.file_size, entry.compress_size)
            if handle.read(extra_length) != expected:
                raise WorkspaceBackupError("BACKUP_INVALID")
        elif extra_length or (size, compressed) != (entry.file_size, entry.compress_size):
            raise WorkspaceBackupError("BACKUP_INVALID")
        offset += _LOCAL_HEADER.size + len(name) + extra_length + entry.compress_size
        if offset > start:
            raise WorkspaceBackupError("BACKUP_INVALID")
        members[name] = entry
    if (
        offset != start
        or len(members) != count
        or length != sum(46 + len(name) + len(entry.extra) for name, entry in members.items())
        or not {_MANIFEST_NAME, _DATABASE_NAME} <= members.keys()
    ):
        raise WorkspaceBackupError("BACKUP_INVALID")
    return members


def _read_manifest(archive: ZipFile, entries: dict[str, ZipInfo]) -> dict[str, dict]:
    manifest = json.loads(archive.read(entries[_MANIFEST_NAME]).decode("utf-8"), object_pairs_hook=_unique_object)
    if not isinstance(manifest, dict) or set(manifest) != {*_VERSIONS, "app_version", "created_at", "files"}:
        raise WorkspaceBackupError("BACKUP_INVALID")
    if any(
        type(manifest[name]) is not type(version) or manifest[name] != version for name, version in _VERSIONS.items()
    ):
        raise WorkspaceBackupError("BACKUP_INVALID")
    _validate_app_version(manifest["app_version"])
    created = manifest["created_at"]
    if not isinstance(created, str) or len(created) > 40 or datetime.fromisoformat(created).tzinfo is None:
        raise WorkspaceBackupError("BACKUP_INVALID")
    files = manifest["files"]
    if not isinstance(files, dict) or files.keys() != entries.keys() - {_MANIFEST_NAME}:
        raise WorkspaceBackupError("BACKUP_INVALID")
    for name, metadata in files.items():
        if (
            not isinstance(metadata, dict)
            or metadata.keys() != {"size", "sha256"}
            or type(metadata["size"]) is not int
            or metadata["size"] != entries[name].file_size
            or not isinstance(metadata["sha256"], str)
            or not re.fullmatch(r"[0-9a-f]{64}", metadata["sha256"])
        ):
            raise WorkspaceBackupError("BACKUP_INVALID")
    return files


@contextmanager
def _checked_archive(source: Path) -> Iterator[tuple[ZipFile, dict[str, dict]]]:
    try:
        stamp = _file_stamp(source)
        if stamp is None:
            raise WorkspaceBackupError("PATH_INVALID")
        with _open_unchanged(source, stamp) as handle:
            directory = _zip_directory(handle, stamp[2])
            with ZipFile(handle, "r") as archive:
                entries = _validate_zip_entries(handle, archive.infolist(), directory)
                yield archive, _read_manifest(archive, entries)
    except WorkspaceBackupError:
        raise
    except (BadZipFile, RuntimeError, ValueError, EOFError, struct.error, ZlibError):
        raise WorkspaceBackupError("BACKUP_INVALID") from None
    except OSError as exc:
        raise _path_error(exc) from None


def _copy_digest(reader: BinaryIO, writer: BinaryIO | None, limit: int, error_code: str) -> dict[str, str | int]:
    digest = hashlib.sha256()
    size = 0
    while chunk := reader.read(_CHUNK_SIZE):
        size += len(chunk)
        if size > limit:
            raise WorkspaceBackupError(error_code)
        digest.update(chunk)
        if writer is not None:
            writer.write(chunk)
    return {"size": size, "sha256": digest.hexdigest()}


def _verify_archive_files(path: Path) -> None:
    with _checked_archive(path) as (archive, files):
        for name, metadata in files.items():
            with archive.open(name) as reader:
                if _copy_digest(reader, None, metadata["size"], "BACKUP_INVALID") != metadata:
                    raise WorkspaceBackupError("BACKUP_INVALID")


def write_backup_archive(destination: Path, state_directory: Path, *, app_version: str) -> None:
    """Verify and atomically publish a ZIP from an already checked portable state."""
    if destination.suffix.lower() != ".zip":
        raise WorkspaceBackupError("PATH_INVALID")
    _validate_app_version(app_version)
    temporary = None
    try:
        existing = _file_stamp(destination)
        if existing is not None:
            _verify_archive_files(destination)
        inputs = {}
        for name in (_DATABASE_NAME, _CONFIG_NAME):
            path = state_directory / name
            stamp = _file_stamp(path)
            if stamp is None and name == _CONFIG_NAME:
                continue
            if stamp is None or not (0 if name == _CONFIG_NAME else 1) <= stamp[2] <= _LIMITS[name]:
                raise WorkspaceBackupError("BACKUP_INVALID")
            if existing is not None and existing[:2] == stamp[:2]:
                raise WorkspaceBackupError("PATH_INVALID")
            inputs[name] = stamp
        input_bytes = sum(stamp[2] for stamp in inputs.values())
        _ensure_space(destination.parent, input_bytes + input_bytes // 1024 + _CHUNK_SIZE)

        descriptor, path = mkstemp(prefix=".narravant-backup-", suffix=".tmp", dir=destination.parent)
        temporary = Path(path)
        files = {}
        with os.fdopen(descriptor, "w+b") as handle:
            with ZipFile(handle, "w", compression=ZIP_DEFLATED) as archive:
                for name, stamp in inputs.items():
                    entry = ZipInfo(name)
                    entry.file_size = stamp[2]
                    entry.compress_type = ZIP_DEFLATED
                    with _open_unchanged(state_directory / name, stamp) as reader, archive.open(entry, "w") as writer:
                        files[name] = _copy_digest(reader, writer, stamp[2], "SOURCE_CHANGED")
                    if files[name]["size"] != stamp[2]:
                        raise WorkspaceBackupError("SOURCE_CHANGED")
                manifest = {
                    **_VERSIONS,
                    "app_version": app_version,
                    "created_at": datetime.now(UTC).isoformat(),
                    "files": files,
                }
                archive.writestr(_MANIFEST_NAME, json.dumps(manifest, sort_keys=True, separators=(",", ":")))
            handle.flush()
            os.fsync(handle.fileno())
        _verify_archive_files(temporary)
        if any(_file_stamp(state_directory / name) != stamp for name, stamp in inputs.items()):
            raise WorkspaceBackupError("SOURCE_CHANGED")
        if _file_stamp(destination) != existing:
            raise WorkspaceBackupError("SOURCE_CHANGED")
        if existing is not None:
            os.replace(temporary, destination)
        elif os.name == "nt":
            # Windows rename fails if the destination appeared while we prepared the ZIP.
            os.rename(temporary, destination)
        else:
            os.link(temporary, destination)
    except FileExistsError:
        raise WorkspaceBackupError("SOURCE_CHANGED") from None
    except LargeZipFile:
        raise WorkspaceBackupError("BACKUP_INVALID") from None
    except OSError as exc:
        raise _path_error(exc) from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def extract_backup_archive(source: Path, staging: Path) -> None:
    """Extract exactly the verified library files into an app-owned, empty staging directory."""
    published = []
    try:
        if not stat.S_ISDIR(staging.lstat().st_mode) or any(staging.iterdir()):
            raise WorkspaceBackupError("PATH_INVALID")
        with TemporaryDirectory(dir=staging, prefix=".narravant-restore-") as directory:
            work = Path(directory)
            with _checked_archive(source) as (archive, files):
                _ensure_space(staging, sum(metadata["size"] for metadata in files.values()))
                for name, metadata in files.items():
                    (work / name).touch(mode=0o600, exist_ok=False)
                    with archive.open(name) as reader, (work / name).open("wb") as writer:
                        if _copy_digest(reader, writer, metadata["size"], "BACKUP_INVALID") != metadata:
                            raise WorkspaceBackupError("BACKUP_INVALID")
                        writer.flush()
                        os.fsync(writer.fileno())
            for name in files:
                destination = staging / name
                os.link(work / name, destination)
                published.append(destination)
    except OSError as exc:
        for path in published:
            path.unlink(missing_ok=True)
        raise _path_error(exc) from None
