"""Inspect libraries without writing to the source and initialize schema version 1."""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import struct
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import ExitStack, closing, contextmanager
from functools import lru_cache
from pathlib import Path
from tempfile import TemporaryDirectory
from time import sleep

import sqlite_vec

BASELINE_VERSION = 1
DEFAULT_DATABASE_PATH = "runtime/library/narravant.sqlite3"


class UnsupportedLibraryVersion(RuntimeError):
    """The selected library must be opened with a compatible app."""


def load_vector_extension(conn: sqlite3.Connection) -> None:
    conn.enable_load_extension(True)
    try:
        sqlite_vec.load(conn)
    finally:
        conn.enable_load_extension(False)


def _schema_statements(schema_sql: str) -> Iterator[str]:
    statement = ""
    for line in schema_sql.splitlines(keepends=True):
        statement += line
        if sqlite3.complete_statement(statement):
            yield statement
            statement = ""
    if statement.strip():
        raise ValueError("Incomplete baseline DDL")


def _schema_objects(conn: sqlite3.Connection) -> dict:
    rows = conn.execute(
        "SELECT type, name, sql FROM sqlite_schema WHERE name NOT GLOB 'sqlite_*' AND sql IS NOT NULL"
    )
    return {(kind, name): sql for kind, name, sql in rows}


@lru_cache(maxsize=1)
def _baseline_objects(schema_sql: str) -> dict:
    # Include indexes, constraints, virtual tables and their shadow tables.
    with closing(sqlite3.connect(":memory:")) as reference:
        load_vector_extension(reference)
        for statement in _schema_statements(schema_sql):
            reference.execute(statement)
        return _schema_objects(reference)


def check_baseline(conn: sqlite3.Connection, schema_sql: str) -> None:
    if conn.execute("PRAGMA user_version").fetchone()[0] != BASELINE_VERSION:
        raise RuntimeError("Invalid SQLite baseline version.")
    if _schema_objects(conn) != _baseline_objects(schema_sql):
        raise RuntimeError("SQLite schema does not match library version 1.")
    if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
        raise RuntimeError("SQLite library integrity check failed.")
    if conn.execute("PRAGMA foreign_key_check").fetchone():
        raise RuntimeError("SQLite library integrity check failed.")
    # Accessing a virtual table also checks its sqlite-vec metadata.
    conn.execute("SELECT valence_vector_id FROM valence_vectors LIMIT 1").fetchone()


def initialize_baseline(conn: sqlite3.Connection, schema_sql: str) -> None:
    """Called only for a pristine private file or an empty in-memory library."""
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("PRAGMA user_version").fetchone()[0] or conn.execute("SELECT 1 FROM sqlite_schema").fetchone():
            raise RuntimeError("Baseline initialization requires an empty database.")
        for statement in _schema_statements(schema_sql):
            conn.execute(statement)
        conn.execute(f"PRAGMA user_version={BASELINE_VERSION}")
        check_baseline(conn, schema_sql)


def _file_state(path: Path) -> tuple[int, int, int, int] | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode):
        raise RuntimeError("SQLite library or journal path is not a regular file.")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def inspect_database(path: Path, schema_sql: str) -> int | None:
    """Return None for a new path, the supported version, or raise before any source writes."""
    with open_inspected_copy(path, schema_sql) as conn:
        return BASELINE_VERSION if conn is not None else None


@contextmanager
def open_inspected_copy(
    path: Path, schema_sql: str, *, scratch_directory: Path | None = None
) -> Iterator[sqlite3.Connection | None]:
    """Keep the accepted snapshot available to readers without opening the source for recovery."""
    with ExitStack() as snapshot:
        for attempt in range(3):
            try:
                conn = _open_stable_copy(path, schema_sql, snapshot, scratch_directory)
                if conn is None and attempt:
                    raise RuntimeError("SQLite library disappeared during inspection.")
                break
            except (FileNotFoundError, _LibraryChanged):
                snapshot.close()
                sleep(0.01)
            except sqlite3.DatabaseError as exc:
                raise RuntimeError("Unable to read a valid SQLite library.") from exc
        else:
            raise RuntimeError("SQLite library changed during inspection. Stop the other writer and retry.")
        yield conn


class _LibraryChanged(Exception):
    """A concurrent commit or checkpoint invalidated this snapshot."""


def _require_supported_version(conn: sqlite3.Connection) -> int:
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version != BASELINE_VERSION:
        raise UnsupportedLibraryVersion(
            "This version of NARRAVANT cannot open the selected SQLite database. "
            "Check SQLITE_DB_PATH in .env. To transfer a document, open the database "
            "in a compatible version of NARRAVANT and export the document as Native JSON."
        )
    return version


def _check_wal_header(path: Path) -> None:
    """Detect a damaged header before SQLite can silently discard the journal."""
    with path.open("rb") as stream:
        header = stream.read(32)
    if not header:
        return
    if len(header) != 32:
        raise RuntimeError("Incomplete SQLite WAL header.")
    magic, version, page_size = struct.unpack_from(">III", header)
    if magic not in (0x377F0682, 0x377F0683) or version != 3007000:
        raise RuntimeError("Unrecognized SQLite WAL header.")
    if not 512 <= page_size <= 65536 or page_size & (page_size - 1):
        raise RuntimeError("Invalid SQLite WAL header page size.")
    # https://sqlite.org/fileformat2.html#checksum_algorithm
    # Only the input word order depends on the magic.
    word_pair = "<II" if magic == 0x377F0682 else ">II"
    first = second = 0
    for left, right in struct.iter_unpack(word_pair, header[:24]):
        first = (first + left + second) & 0xFFFFFFFF
        second = (second + right + first) & 0xFFFFFFFF
    if (first, second) != struct.unpack_from(">II", header, 24):
        raise RuntimeError("Invalid SQLite WAL header checksum.")


def _open_stable_copy(
    path: Path, schema_sql: str, snapshot: ExitStack, scratch_directory: Path | None
) -> sqlite3.Connection | None:
    parts = {suffix: Path(str(path) + suffix) for suffix in ("", "-wal", "-journal")}
    before = {suffix: _file_state(part) for suffix, part in parts.items()}
    shm = _file_state(Path(str(path) + "-shm"))
    if before[""] is None:
        if any(before.values()) or shm:
            raise RuntimeError("SQLite library file is missing but its journal files exist.")
        return None

    # SQLite can update shared memory or recover a hot journal even during inspection.
    # Copy committed WAL frames, never the transient shared-memory index or its locks.
    if not before["-wal"] and not before["-journal"]:
        # Reject an ordinary older file from its header before copying any document pages.
        uri = path.absolute().as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as source:
            _require_supported_version(source)
    directory = snapshot.enter_context(TemporaryDirectory(dir=scratch_directory, prefix="narravant-inspect-"))
    copy = Path(directory) / "library.sqlite3"
    for suffix, part in parts.items():
        if before[suffix] is not None:
            shutil.copyfile(part, str(copy) + suffix)
    if before != {suffix: _file_state(part) for suffix, part in parts.items()}:
        raise _LibraryChanged
    if before["-wal"] is not None:
        _check_wal_header(Path(str(copy) + "-wal"))
    conn = snapshot.enter_context(closing(sqlite3.connect(copy)))
    conn.row_factory = sqlite3.Row
    _require_supported_version(conn)
    load_vector_extension(conn)
    check_baseline(conn, schema_sql)
    if before != {suffix: _file_state(part) for suffix, part in parts.items()}:
        raise _LibraryChanged
    conn.execute("PRAGMA query_only=ON")
    return conn


def initialize_new_database(path: Path, schema_sql: str) -> None:
    """Publish a fully initialized, owner-only database without replacing an existing file."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with TemporaryDirectory(dir=path.parent, prefix=".narravant-init-") as directory:
        work = Path(directory) / "library.sqlite3"
        work.touch(mode=0o600)
        with closing(sqlite3.connect(work)) as conn:
            load_vector_extension(conn)
            initialize_baseline(conn, schema_sql)
        try:
            os.link(work, path)
        except FileExistsError:
            # A competing initializer may have published its complete file first.
            if inspect_database(path, schema_sql) is None:
                raise RuntimeError("SQLite library disappeared during initialization.") from None


def migrate_working_copy(
    conn: sqlite3.Connection,
    target_version: int,
    steps: Mapping[int, Sequence[str]],
    validate: Callable[[sqlite3.Connection], None],
) -> None:
    """Apply registered N-to-N+1 steps and verify the staged copy before committing."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        current = conn.execute("PRAGMA user_version").fetchone()[0]
        if current < BASELINE_VERSION or current > target_version:
            raise RuntimeError(f"Unsupported SQLite migration from {current} to {target_version}.")
        for version in range(current, target_version):
            if version not in steps:
                raise RuntimeError(f"No SQLite migration registered for version {version}.")
            for statement in steps[version]:
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version={version + 1}")
        validate(conn)
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
