"""SQLite database management with WAL mode, optimistic locking, and 10D Valence search."""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
from collections.abc import Generator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from threading import RLock
from typing import Any, Literal

import sqlite_vec

from narravant.db import migrations
from narravant.storage.protocol import StoredObjectMetadata


class OptimisticLockError(Exception):
    """Raised when an update fails due to a version conflict (lost update prevention)."""

    def __init__(self, document_id: str, expected_version: int, actual_version: int | None = None) -> None:
        msg = (
            f"Optimistic lock conflict on document {document_id}: "
            f"expected version {expected_version}, but was {actual_version}"
        )
        super().__init__(msg)
        self.document_id = document_id
        self.expected_version = expected_version
        self.actual_version = actual_version


DocumentSortField = Literal["title", "owner_email", "shared_count", "updated_at", "version_id", "arc_distance"]
SortDirection = Literal["asc", "desc"]
DOCUMENT_LIST_COLUMNS = """
    d.document_id,
    d.owner_user_id,
    d.title,
    d.current_version_id,
    d.current_version_id AS version_id,
    d.version_id AS expected_version,
    d.created_at,
    d.updated_at,
    0 AS shared_count
"""


@dataclass(frozen=True)
class DocumentSort:
    """Allowed list sort column and direction. SQL identifiers are derived only from this type."""

    field: DocumentSortField
    direction: SortDirection


SCHEMA_SQL = """
-- Users table
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    display_name TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- Custom voice metadata is separate from document payloads and scoped to one user.
CREATE TABLE IF NOT EXISTS voice_registry (
    owner_user_id TEXT NOT NULL REFERENCES users(user_id) ON DELETE CASCADE,
    voice_id TEXT NOT NULL,
    speaker_label TEXT,
    voice_traits TEXT,
    language_code TEXT,
    created_at TEXT,
    created_at_source TEXT NOT NULL CHECK (created_at_source IN ('local_response', 'unknown')),
    registered_at TEXT NOT NULL,
    expire_time TEXT,
    last_checked_at TEXT,
    availability TEXT NOT NULL CHECK (availability IN ('available', 'missing', 'unknown')),
    display_name TEXT,
    PRIMARY KEY (owner_user_id, voice_id)
);

CREATE TABLE IF NOT EXISTS voice_name_claims (
    owner_user_id TEXT NOT NULL REFERENCES users(user_id),
    name_key TEXT NOT NULL,
    display_name TEXT NOT NULL,
    attempt_id TEXT NOT NULL UNIQUE,
    voice_id TEXT,
    state TEXT NOT NULL CHECK (state IN ('reserved', 'confirmed', 'unknown')),
    created_at TEXT NOT NULL,
    PRIMARY KEY (owner_user_id, name_key)
);

-- Documents metadata table
CREATE TABLE IF NOT EXISTS documents (
    document_id TEXT PRIMARY KEY,
    owner_user_id TEXT NOT NULL REFERENCES users(user_id),
    title TEXT NOT NULL,
    current_version_id INTEGER NOT NULL DEFAULT 1,
    version_id INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    deleted_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_documents_owner ON documents(owner_user_id);
CREATE INDEX IF NOT EXISTS idx_documents_deleted ON documents(deleted_at);

CREATE TABLE IF NOT EXISTS background_tasks (
    task_id TEXT PRIMARY KEY,
    owner_user_id TEXT NOT NULL REFERENCES users(user_id),
    task_type TEXT NOT NULL,
    document_id TEXT,
    status TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    result_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_background_tasks_owner_status_updated
    ON background_tasks(owner_user_id, status, updated_at);

CREATE TABLE IF NOT EXISTS task_events (
    task_id TEXT NOT NULL REFERENCES background_tasks(task_id) ON DELETE CASCADE,
    event_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (task_id, event_id)
);

CREATE INDEX IF NOT EXISTS idx_task_events_task_event ON task_events(task_id, event_id);

-- Document versions history table
CREATE TABLE IF NOT EXISTS document_versions (
    document_id TEXT NOT NULL REFERENCES documents(document_id) ON DELETE CASCADE,
    version_id INTEGER NOT NULL,
    gcs_uri TEXT,
    gcs_generation INTEGER NOT NULL CHECK (gcs_generation > 0),
    payload_sha256 TEXT NOT NULL,
    title TEXT NOT NULL,
    is_saved INTEGER NOT NULL CHECK (is_saved IN (0, 1)),
    created_at TEXT NOT NULL,
    PRIMARY KEY (document_id, version_id)
);

CREATE TABLE IF NOT EXISTS document_payloads (
    document_id TEXT NOT NULL,
    version_id INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    PRIMARY KEY (document_id, version_id),
    FOREIGN KEY (document_id, version_id)
        REFERENCES document_versions(document_id, version_id) ON DELETE CASCADE
);

-- sqlite-vec virtual table for 10-dimensional Valence cosine search
CREATE VIRTUAL TABLE IF NOT EXISTS valence_vectors USING vec0(
    valence_vector_id INTEGER PRIMARY KEY AUTOINCREMENT,
    document_id TEXT,
    version_id INTEGER,
    valence_vector float[10] distance_metric=cosine
);
"""


class DatabaseManager:
    """Manages SQLite connections with WAL, busy_timeout, and sqlite-vec extension."""

    def __init__(self, db_path: str = migrations.DEFAULT_DATABASE_PATH) -> None:
        self.db_path = db_path
        self._memory_conn: sqlite3.Connection | None = None
        self._session_lock = RLock() if db_path == ":memory:" else nullcontext()
        self._initialized = False

    def _open_connection(self) -> sqlite3.Connection:
        if self._memory_conn is not None:
            return self._memory_conn
        uri = Path(self.db_path).absolute().as_uri() + "?mode=rw"
        conn = sqlite3.connect(uri, uri=True, timeout=30.0, check_same_thread=False)
        try:
            if conn.execute("PRAGMA user_version").fetchone()[0] != migrations.BASELINE_VERSION:
                raise RuntimeError("SQLite library version changed after inspection.")
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA foreign_keys=ON")
            migrations.load_vector_extension(conn)
            return conn
        except BaseException:
            conn.close()
            raise

    def create_connection(self) -> sqlite3.Connection:
        """Open the accepted library, including for callers that use a fresh manager."""
        if not self._initialized:
            self.init_schema()
        return self._open_connection()

    @contextmanager
    def session(self) -> Generator[sqlite3.Connection, None, None]:
        """Context manager for acquiring a managed connection and handling transactions."""
        # A shared in-memory connection cannot isolate overlapping transactions.
        with self._session_lock:
            conn = self.create_connection()
            try:
                with conn:
                    yield conn
            finally:
                if self.db_path != ":memory:":
                    conn.close()

    @contextmanager
    def immediate_session(self) -> Generator[sqlite3.Connection, None, None]:
        """Context manager for acquiring a connection serialized by BEGIN IMMEDIATE."""
        with self.session() as conn:
            conn.execute("BEGIN IMMEDIATE")
            yield conn

    def init_schema(self) -> None:
        """Initialize a new library or validate an existing one before enabling writes."""
        self._initialized = False
        if self.db_path == ":memory:":
            if self._memory_conn is None:
                conn = sqlite3.connect(":memory:", timeout=30.0, check_same_thread=False)
                try:
                    conn.row_factory = sqlite3.Row
                    conn.execute("PRAGMA foreign_keys=ON")
                    migrations.load_vector_extension(conn)
                    migrations.initialize_baseline(conn, SCHEMA_SQL)
                except BaseException:
                    conn.close()
                    raise
                self._memory_conn = conn
            else:
                migrations.check_baseline(self._memory_conn, SCHEMA_SQL)
        else:
            path = Path(self.db_path)
            if migrations.inspect_database(path, SCHEMA_SQL) is None:
                migrations.initialize_new_database(path, SCHEMA_SQL)
        self._initialized = True


def now_utc_iso() -> str:
    """Current UTC timestamp in ISO 8601 format."""
    return datetime.now(UTC).isoformat()


def _serialize_valence_vector(vector: Sequence[float]) -> bytes:
    """Validate the current 10-dimensional unit-vector contract before sqlite-vec storage."""
    if len(vector) != 10:
        raise ValueError("valence_vector must have 10 dimensions")
    try:
        values = [float(value) for value in vector]
    except (TypeError, ValueError) as exc:
        raise ValueError("valence_vector must contain only finite values") from exc
    if not all(math.isfinite(value) for value in values):
        raise ValueError("valence_vector must contain only finite values")
    norm = math.sqrt(math.fsum(value * value for value in values))
    if not math.isclose(norm, 1.0, rel_tol=0.0, abs_tol=1e-6):
        raise ValueError("valence_vector must be a unit vector")
    return sqlite_vec.serialize_float32(values)


DOCUMENT_SORT_COLUMNS: dict[DocumentSortField, str] = {
    "title": "d.title",
    "owner_email": "u.email",
    "shared_count": "shared_count",
    "updated_at": "d.updated_at",
    "version_id": "d.version_id",
    "arc_distance": "matches.arc_distance",
}
DEFAULT_DOCUMENT_SORTS: tuple[DocumentSort, ...] = (DocumentSort("updated_at", "desc"),)
DEFAULT_SIMILARITY_SORTS: tuple[DocumentSort, ...] = (DocumentSort("arc_distance", "asc"),)
DOCUMENT_ID_TIE_BREAKER = "d.document_id ASC"
DOCUMENT_VISIBILITY_SQL = "d.owner_user_id = ?"


class DocumentRepository:
    """Handles CRUD, optimistic locking, and similarity searches."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def ensure_user(self, user_id: str, email: str, display_name: str) -> None:
        """Ensure default/seed user exists in database."""
        now = now_utc_iso()
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO users (user_id, email, display_name, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(user_id) DO UPDATE SET updated_at = excluded.updated_at
                """,
                (user_id, email, display_name, now, now),
            )

    @staticmethod
    def _check_identity(document_id: str, version_id: int, structured: dict[str, Any]) -> None:
        if (
            not isinstance(structured, dict)
            or structured.get("document_id") != document_id
            or type(structured.get("version_id")) is not int
            or structured["version_id"] != version_id
        ):
            raise ValueError("Structured document identity does not match its revision")

    @classmethod
    def _encode_payload(cls, document_id: str, version_id: int, structured: dict[str, Any]) -> tuple[str, str]:
        cls._check_identity(document_id, version_id, structured)
        encoded = json.dumps(structured, ensure_ascii=False, indent=2, allow_nan=False)
        return encoded, hashlib.sha256(encoded.encode("utf-8")).hexdigest()

    @staticmethod
    def _insert_revision(
        conn: sqlite3.Connection,
        document_id: str,
        version_id: int,
        title: str,
        encoded: str,
        digest: str,
        saved: bool,
        now: str,
    ) -> None:
        conn.execute(
            """
            INSERT INTO document_versions
                (document_id, version_id, title, gcs_generation, payload_sha256, is_saved, created_at)
            VALUES (?, ?, ?, 1, ?, ?, ?)
            """,
            (document_id, version_id, title, digest, int(saved), now),
        )
        conn.execute(
            "INSERT INTO document_payloads (document_id, version_id, payload_json) VALUES (?, ?, ?)",
            (document_id, version_id, encoded),
        )

    @staticmethod
    def _set_current_vector(
        conn: sqlite3.Connection,
        document_id: str,
        version_id: int,
        vector: Sequence[float] | None,
    ) -> None:
        conn.execute("DELETE FROM valence_vectors WHERE document_id = ?", (document_id,))
        if vector is not None:
            conn.execute(
                "INSERT INTO valence_vectors (document_id, version_id, valence_vector) VALUES (?, ?, ?)",
                (document_id, version_id, _serialize_valence_vector(vector)),
            )

    def create_document(
        self,
        document_id: str,
        owner_user_id: str,
        title: str,
        structured: dict[str, Any],
        valence_vector: list[float] | None = None,
        initial_is_saved: bool = True,
    ) -> dict[str, Any]:
        """Create metadata, content, and the saved current vector together."""
        encoded, digest = self._encode_payload(document_id, 1, structured)
        now = now_utc_iso()
        with self.db.immediate_session() as conn:
            inserted = conn.execute(
                """
                INSERT INTO documents
                    (document_id, owner_user_id, title, current_version_id, version_id, created_at, updated_at)
                VALUES (?, ?, ?, 1, 1, ?, ?) ON CONFLICT(document_id) DO NOTHING
                """,
                (document_id, owner_user_id, title, now, now),
            )
            if not inserted.rowcount:
                raise OptimisticLockError(document_id, 0)
            self._insert_revision(conn, document_id, 1, title, encoded, digest, initial_is_saved, now)
            if initial_is_saved:
                self._set_current_vector(conn, document_id, 1, valence_vector)
            return dict(self._document_row(conn, document_id))

    def read_structured_script(self, document_id: str, version_id: int) -> tuple[dict[str, Any], StoredObjectMetadata]:
        with self.db.session() as conn:
            row = conn.execute(
                """
                SELECT v.gcs_generation, v.payload_sha256, p.payload_json
                FROM documents d
                JOIN document_versions v ON v.document_id = d.document_id
                JOIN document_payloads p ON p.document_id = v.document_id AND p.version_id = v.version_id
                WHERE d.document_id = ? AND v.version_id = ? AND d.deleted_at IS NULL
                """,
                (document_id, version_id),
            ).fetchone()
        if row is None:
            raise FileNotFoundError(f"Document content not found: {document_id}/{version_id}")
        encoded = row["payload_json"]
        generation = row["gcs_generation"]
        if (
            not isinstance(encoded, str)
            or not isinstance(generation, int)
            or generation < 1
            or hashlib.sha256(encoded.encode("utf-8")).hexdigest() != row["payload_sha256"]
        ):
            raise ValueError("Invalid stored document integrity metadata")
        structured = json.loads(encoded)
        self._check_identity(document_id, version_id, structured)
        return structured, StoredObjectMetadata(None, generation, row["payload_sha256"])

    @staticmethod
    def _document_row(conn: sqlite3.Connection, document_id: str) -> sqlite3.Row | None:
        return conn.execute(
            """
            SELECT d.*, d.version_id AS expected_version, v.gcs_uri, v.is_saved, u.email AS owner_email,
                   0 AS shared_count
            FROM documents d
            JOIN users u ON u.user_id = d.owner_user_id
            JOIN document_versions v ON d.document_id = v.document_id AND d.current_version_id = v.version_id
            WHERE d.document_id = ? AND d.deleted_at IS NULL
            """,
            (document_id,),
        ).fetchone()

    def get_document(self, document_id: str) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = self._document_row(conn, document_id)
            return dict(row) if row else None

    def _check_expected(self, conn: sqlite3.Connection, document_id: str, expected_version: int) -> sqlite3.Row:
        current = self._document_row(conn, document_id)
        if current is None:
            raise FileNotFoundError(f"Document not found: {document_id}")
        if current["version_id"] != expected_version:
            raise OptimisticLockError(document_id, expected_version, current["version_id"])
        return current

    def list_document_versions(self, document_id: str) -> tuple[int, list[dict[str, Any]]] | None:
        """Return immutable history metadata without reading canonical payload bodies."""
        with self.db.session() as conn:
            document = conn.execute(
                """
                SELECT current_version_id
                FROM documents
                WHERE document_id = ? AND deleted_at IS NULL
                """,
                (document_id,),
            ).fetchone()
            if document is None:
                return None
            current_version_id = int(document["current_version_id"])
            rows = conn.execute(
                """
                SELECT version_id, title, created_at, payload_sha256
                FROM document_versions
                WHERE document_id = ? AND is_saved = 1
                ORDER BY version_id DESC
                """,
                (document_id,),
            ).fetchall()
        return current_version_id, [dict(row) for row in rows]

    def get_document_version(self, document_id: str, version_id: int) -> dict[str, Any] | None:
        """Return metadata for one visible immutable version."""
        with self.db.session() as conn:
            row = conn.execute(
                """
                SELECT v.*, d.current_version_id
                FROM document_versions v
                JOIN documents d ON d.document_id = v.document_id
                WHERE v.document_id = ? AND v.version_id = ? AND d.deleted_at IS NULL
                """,
                (document_id, version_id),
            ).fetchone()
            return dict(row) if row else None

    def has_unpublished_draft_version(self, document_id: str) -> bool:
        """Return whether a document already owns a replacement draft awaiting Save or discard."""
        with self.db.session() as conn:
            row = conn.execute(
                "SELECT 1 FROM document_versions WHERE document_id = ? AND is_saved = 0 LIMIT 1",
                (document_id,),
            ).fetchone()
        return row is not None

    def list_documents(
        self,
        query: str | None = None,
        limit: int = 50,
        offset: int = 0,
        similar_to_vector: list[float] | None = None,
        max_arc_distance: float | None = None,
        sorts: Sequence[DocumentSort] | None = None,
        viewer_user_id: str | None = None,
        viewer_email: str | None = None,
    ) -> tuple[list[dict[str, Any]], int]:
        """List documents with SQL filtering, stable multi-sort, and optional arc similarity."""
        with self.db.session() as conn:
            # This predicate also applies to metadata-only count and similarity queries.
            where_clauses = [
                "d.deleted_at IS NULL",
                "EXISTS (SELECT 1 FROM document_versions saved WHERE saved.document_id = d.document_id "
                "AND saved.version_id = d.current_version_id AND saved.is_saved = 1)",
            ]
            params: list[Any] = []
            if viewer_user_id is not None:
                where_clauses.append(DOCUMENT_VISIBILITY_SQL)
                params.append(viewer_user_id)
            if query:
                where_clauses.append("d.title LIKE ?")
                params.append(f"%{query}%")
            where_sql = " AND ".join(where_clauses)

            if similar_to_vector is not None:
                eligible_count_row = conn.execute(
                    f"SELECT COUNT(*) FROM documents d WHERE {where_sql}", params
                ).fetchone()
                eligible_count = eligible_count_row[0] if eligible_count_row else 0
                if eligible_count == 0:
                    return [], 0

                vector_count_row = conn.execute("SELECT COUNT(*) FROM valence_vectors").fetchone()
                vector_count = vector_count_row[0] if vector_count_row else 0
                if vector_count == 0:
                    return [], 0

                serialized = _serialize_valence_vector(similar_to_vector)
                cte_sql = """
                WITH matches AS (
                    SELECT document_id, version_id, distance AS arc_distance
                    FROM valence_vectors
                    WHERE valence_vector MATCH ? AND k = ?
                )
                """
                dist_clause = " AND matches.arc_distance <= ?" if max_arc_distance is not None else ""
                dist_params = [max_arc_distance] if max_arc_distance is not None else []
                total_row = conn.execute(
                    f"""
                    {cte_sql}
                    SELECT COUNT(*)
                    FROM matches
                    JOIN documents d
                        ON d.document_id = matches.document_id
                        AND d.current_version_id = matches.version_id
                    WHERE {where_sql}{dist_clause}
                    """,
                    [serialized, vector_count, *params, *dist_params],
                ).fetchone()
                total = total_row[0] if total_row else 0
                order_sql = self._order_by_sql(sorts or DEFAULT_SIMILARITY_SORTS, include_distance=True)
                select_sql = f"""
                {cte_sql}
                SELECT {DOCUMENT_LIST_COLUMNS}, v.gcs_uri, v.is_saved, u.email AS owner_email,
                       matches.arc_distance
                FROM matches
                JOIN documents d
                    ON d.document_id = matches.document_id
                    AND d.current_version_id = matches.version_id
                JOIN users u ON u.user_id = d.owner_user_id
                LEFT JOIN document_versions v
                    ON d.document_id = v.document_id AND d.current_version_id = v.version_id
                WHERE {where_sql}{dist_clause}
                ORDER BY {order_sql}
                LIMIT ? OFFSET ?
                """
                rows = conn.execute(
                    select_sql, [serialized, vector_count, *params, *dist_params, limit, offset]
                ).fetchall()
                return [dict(r) for r in rows], total

            count_row = conn.execute(f"SELECT COUNT(*) FROM documents d WHERE {where_sql}", params).fetchone()
            total = count_row[0] if count_row else 0
            order_sql = self._order_by_sql(sorts or DEFAULT_DOCUMENT_SORTS, include_distance=False)
            select_sql = f"""
            SELECT {DOCUMENT_LIST_COLUMNS}, v.gcs_uri, v.is_saved, u.email AS owner_email
            FROM documents d
            JOIN users u ON u.user_id = d.owner_user_id
            LEFT JOIN document_versions v
                ON d.document_id = v.document_id AND d.current_version_id = v.version_id
            WHERE {where_sql}
            ORDER BY {order_sql}
            LIMIT ? OFFSET ?
            """
            rows = conn.execute(select_sql, [*params, limit, offset]).fetchall()
            return [dict(r) for r in rows], total

    def list_current_document_versions(self) -> list[tuple[str, int]]:
        """Return saved current revisions for local Valence-index reconstruction."""
        with self.db.session() as conn:
            rows = conn.execute(
                """
                SELECT d.document_id, d.current_version_id
                FROM documents d
                JOIN document_versions v
                    ON v.document_id = d.document_id
                    AND v.version_id = d.current_version_id
                WHERE d.deleted_at IS NULL AND v.is_saved = 1
                """
            ).fetchall()
        return [(str(row["document_id"]), int(row["current_version_id"])) for row in rows]

    def replace_current_valence_vectors(
        self,
        entries: Sequence[tuple[str, int, Sequence[float]]],
        *,
        scanned_versions: Sequence[tuple[str, int]],
    ) -> None:
        """Replace only scanned, still-current vectors so concurrent saves survive a startup scan."""
        vectors = {(document_id, version_id): vector for document_id, version_id, vector in entries}
        with self.db.immediate_session() as conn:
            for document_id, version_id in scanned_versions:
                current = self._document_row(conn, document_id)
                if current and current["is_saved"] and current["current_version_id"] == version_id:
                    self._set_current_vector(conn, document_id, version_id, vectors.get((document_id, version_id)))

    @staticmethod
    def _order_by_sql(sorts: Sequence[DocumentSort], *, include_distance: bool) -> str:
        """Build ORDER BY only from the fixed field allow-list, then add a stable tie-breaker."""
        clauses: list[str] = []
        for sort in sorts:
            if sort.field == "arc_distance" and not include_distance:
                raise ValueError("arc_distance sorting requires a similarity query")
            column = DOCUMENT_SORT_COLUMNS.get(sort.field)
            if column is None:
                raise ValueError(f"Unsupported document sort field: {sort.field}")
            if sort.direction not in {"asc", "desc"}:
                raise ValueError(f"Unsupported document sort direction: {sort.direction}")
            clauses.append(f"{column} {sort.direction.upper()}")
        clauses.append(DOCUMENT_ID_TIE_BREAKER)
        return ", ".join(clauses)

    def update_document(
        self,
        document_id: str,
        expected_version: int,
        title: str,
        structured: dict[str, Any],
        new_valence_vector: list[float] | None = None,
        *,
        new_content_version_id: int,
    ) -> dict[str, Any]:
        """Append a revision under the document's optimistic lock."""
        encoded, digest = self._encode_payload(document_id, new_content_version_id, structured)
        now = now_utc_iso()
        with self.db.immediate_session() as conn:
            self._check_expected(conn, document_id, expected_version)
            self._check_next_revision(conn, document_id, new_content_version_id, expected_version)
            self._insert_revision(conn, document_id, new_content_version_id, title, encoded, digest, True, now)
            self._set_current_vector(conn, document_id, new_content_version_id, new_valence_vector)
            return self._make_current(conn, document_id, new_content_version_id, title, now)

    @staticmethod
    def _check_next_revision(
        conn: sqlite3.Connection, document_id: str, version_id: int, expected_version: int
    ) -> None:
        maximum = conn.execute(
            "SELECT MAX(version_id) FROM document_versions WHERE document_id = ?", (document_id,)
        ).fetchone()[0]
        if version_id != maximum + 1:
            raise OptimisticLockError(document_id, expected_version)

    def _make_current(
        self,
        conn: sqlite3.Connection,
        document_id: str,
        version_id: int,
        title: str,
        now: str,
    ) -> dict[str, Any]:
        conn.execute(
            """
            UPDATE documents SET current_version_id = ?, title = ?, version_id = version_id + 1, updated_at = ?
            WHERE document_id = ? AND deleted_at IS NULL
            """,
            (version_id, title, now, document_id),
        )
        return dict(self._document_row(conn, document_id))

    def rename_document(self, document_id: str, expected_version: int, title: str) -> dict[str, Any]:
        """Rename the current version without rewriting its immutable JSON."""
        with self.db.immediate_session() as conn:
            current = self._check_expected(conn, document_id, expected_version)
            version_id = current["current_version_id"]
            conn.execute(
                "UPDATE document_versions SET title = ? WHERE document_id = ? AND version_id = ?",
                (title, document_id, version_id),
            )
            return self._make_current(conn, document_id, version_id, title, now_utc_iso())

    def create_unpublished_draft_version(
        self,
        document_id: str,
        expected_version: int,
        version_id: int,
        structured: dict[str, Any],
        title: str,
    ) -> None:
        """Store an unpublished draft without changing the published revision or index."""
        encoded, digest = self._encode_payload(document_id, version_id, structured)
        with self.db.immediate_session() as conn:
            self._check_expected(conn, document_id, expected_version)
            unsaved = conn.execute(
                "SELECT 1 FROM document_versions WHERE document_id = ? AND is_saved = 0", (document_id,)
            ).fetchone()
            if unsaved:
                raise ValueError("Document already has an unpublished draft")
            self._check_next_revision(conn, document_id, version_id, expected_version)
            self._insert_revision(conn, document_id, version_id, title, encoded, digest, False, now_utc_iso())

    def finalize_draft_version(
        self,
        document_id: str,
        expected_version: int,
        version_id: int,
        title: str,
        structured: dict[str, Any],
        valence_vector: list[float] | None,
    ) -> dict[str, Any]:
        """Publish the chosen draft and its final content in one transaction."""
        encoded, digest = self._encode_payload(document_id, version_id, structured)
        with self.db.immediate_session() as conn:
            self._check_expected(conn, document_id, expected_version)
            draft = conn.execute(
                "SELECT is_saved FROM document_versions WHERE document_id = ? AND version_id = ?",
                (document_id, version_id),
            ).fetchone()
            if draft is None:
                raise FileNotFoundError(f"Document draft not found: {document_id}/{version_id}")
            if draft["is_saved"]:
                raise ValueError("Document version is already saved")
            cursor = conn.execute(
                "UPDATE document_payloads SET payload_json = ? WHERE document_id = ? AND version_id = ?",
                (encoded, document_id, version_id),
            )
            if not cursor.rowcount:
                raise FileNotFoundError(f"Document draft content not found: {document_id}/{version_id}")
            conn.execute(
                """
                UPDATE document_versions
                SET gcs_generation = gcs_generation + 1, payload_sha256 = ?, title = ?, is_saved = 1
                WHERE document_id = ? AND version_id = ?
                """,
                (digest, title, document_id, version_id),
            )
            self._set_current_vector(conn, document_id, version_id, valence_vector)
            return self._make_current(conn, document_id, version_id, title, now_utc_iso())

    def delete_unpublished_draft_version(self, document_id: str, expected_version: int, version_id: int) -> None:
        """Discard a non-current draft and its payload using the composite foreign key."""
        with self.db.immediate_session() as conn:
            current = self._check_expected(conn, document_id, expected_version)
            if current["current_version_id"] == version_id:
                raise ValueError("Current document version cannot be discarded")
            cursor = conn.execute(
                "DELETE FROM document_versions WHERE document_id = ? AND version_id = ? AND is_saved = 0",
                (document_id, version_id),
            )
            if not cursor.rowcount:
                raise FileNotFoundError(f"Unpublished document draft not found: {document_id}/{version_id}")
            # A later draft can reuse the discarded content ID. Invalidate stale draft editors.
            conn.execute("UPDATE documents SET version_id = version_id + 1 WHERE document_id = ?", (document_id,))

    def finalize_initial_draft(
        self,
        document_id: str,
        expected_version: int,
        title: str,
        structured: dict[str, Any],
        valence_vector: list[float] | None,
    ) -> dict[str, Any]:
        return self.finalize_draft_version(document_id, expected_version, 1, title, structured, valence_vector)

    def activate_existing_version(
        self,
        document_id: str,
        expected_version: int,
        target_version_id: int,
        valence_vector: list[float] | None,
        *,
        title: str | None = None,
    ) -> dict[str, Any]:
        """Activate a saved revision and restore its vector, including after an index rebuild."""
        with self.db.immediate_session() as conn:
            self._check_expected(conn, document_id, expected_version)
            target = conn.execute(
                "SELECT title FROM document_versions WHERE document_id = ? AND version_id = ? AND is_saved = 1",
                (document_id, target_version_id),
            ).fetchone()
            if target is None:
                raise FileNotFoundError(f"Document version not found: {document_id}/{target_version_id}")
            if title is None:
                title = target["title"]
            elif title != target["title"]:
                conn.execute(
                    "UPDATE document_versions SET title=? WHERE document_id=? AND version_id=?",
                    (title, document_id, target_version_id),
                )
            self._set_current_vector(conn, document_id, target_version_id, valence_vector)
            return self._make_current(conn, document_id, target_version_id, title, now_utc_iso())

    def next_content_version_id(self, document_id: str) -> int:
        with self.db.session() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(version_id), 0) AS maximum FROM document_versions WHERE document_id = ?",
                (document_id,),
            ).fetchone()
        return int(row["maximum"]) + 1

    def soft_delete_document(self, document_id: str) -> bool:
        """Hide the document and remove its derived vector atomically."""
        now = now_utc_iso()
        with self.db.immediate_session() as conn:
            cursor = conn.execute(
                "UPDATE documents SET deleted_at = ?, updated_at = ? WHERE document_id = ? AND deleted_at IS NULL",
                (now, now, document_id),
            )
            if cursor.rowcount:
                conn.execute("DELETE FROM valence_vectors WHERE document_id = ?", (document_id,))
            return cursor.rowcount > 0


class TaskRepository:
    """SQLite persistence for task state and strictly monotonic task events."""

    def __init__(self, db: DatabaseManager) -> None:
        self.db = db

    def create(
        self,
        task_id: str,
        owner_user_id: str,
        task_type: str,
        document_id: str | None,
        payload: dict[str, Any],
    ) -> None:
        now = now_utc_iso()
        with self.db.session() as conn:
            conn.execute(
                """
                INSERT INTO background_tasks (
                    task_id, owner_user_id, task_type, document_id, status, payload_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'queued', ?, ?, ?)
                """,
                (task_id, owner_user_id, task_type, document_id, json.dumps(payload), now, now),
            )

    def get(self, task_id: str) -> dict[str, Any] | None:
        with self.db.session() as conn:
            row = conn.execute("SELECT * FROM background_tasks WHERE task_id = ?", (task_id,)).fetchone()
        return dict(row) if row else None

    @staticmethod
    def _transition(conn: sqlite3.Connection, task_id: str, expected_status: str, status: str) -> bool:
        cursor = conn.execute(
            "UPDATE background_tasks SET status = ?, updated_at = ? WHERE task_id = ? AND status = ?",
            (status, now_utc_iso(), task_id, expected_status),
        )
        return cursor.rowcount == 1

    def transition(self, task_id: str, expected_status: str, status: str) -> bool:
        with self.db.session() as conn:
            return self._transition(conn, task_id, expected_status, status)

    def transition_and_append_event(
        self, task_id: str, expected_status: str, status: str, event_type: str, payload: dict[str, Any],
    ) -> bool:
        with self.db.immediate_session() as conn:
            if not self._transition(conn, task_id, expected_status, status):
                return False
            self._append_event(conn, task_id, event_type, payload)
        return True

    @staticmethod
    def _append_event(conn: sqlite3.Connection, task_id: str, event_type: str, payload: dict[str, Any]) -> int:
        row = conn.execute(
            "SELECT COALESCE(MAX(event_id), 0) + 1 FROM task_events WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        next_id = int(row[0])
        conn.execute(
            """
            INSERT INTO task_events (task_id, event_id, event_type, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (task_id, next_id, event_type, json.dumps(payload), now_utc_iso()),
        )
        return next_id

    def append_event(self, task_id: str, event_type: str, payload: dict[str, Any]) -> int:
        with self.db.immediate_session() as conn:
            return self._append_event(conn, task_id, event_type, payload)

    def events_after(self, task_id: str, event_id: int) -> list[dict[str, Any]]:
        with self.db.session() as conn:
            rows = conn.execute(
                "SELECT * FROM task_events WHERE task_id = ? AND event_id > ? ORDER BY event_id", (task_id, event_id)
            ).fetchall()
        return [dict(row) for row in rows]

    def fail_interrupted(self, payload: dict[str, Any]) -> list[str]:
        """Record interrupted work and its replayable terminal event together."""
        with self.db.immediate_session() as conn:
            rows = conn.execute(
                "SELECT task_id FROM background_tasks WHERE status IN ('queued', 'running', 'cancel_requested')"
            ).fetchall()
            task_ids = [str(row["task_id"]) for row in rows]
            conn.execute(
                """
                UPDATE background_tasks
                SET status = 'failed', updated_at = ?
                WHERE status IN ('queued', 'running', 'cancel_requested')
                """,
                (now_utc_iso(),),
            )
            for task_id in task_ids:
                self._append_event(conn, task_id, "error", payload)
        return task_ids
