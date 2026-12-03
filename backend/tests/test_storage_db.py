"""Spike & Stabilize tests for storage (CAS) and database (optimistic locking, sqlite-vec)."""

import hashlib
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from narravant.db.database import (
    DatabaseManager,
    DocumentRepository,
    DocumentSort,
    OptimisticLockError,
)


def test_failed_save_rolls_back_payload_version_current_and_index():
    db = DatabaseManager(":memory:")
    db.init_schema()
    repo = DocumentRepository(db)
    repo.ensure_user("user", "user@example.test", "Synthetic user")
    initial = {"document_id": "doc", "version_id": 1, "text": "合成"}
    repo.create_document("doc", "user", "Title", initial, valence_vector=[1.0] + [0.0] * 9)
    with db.session() as conn:
        conn.execute("""
            CREATE TRIGGER fail_save BEFORE UPDATE OF current_version_id ON documents
            BEGIN SELECT RAISE(ABORT, 'simulated failure'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="simulated failure"):
        repo.update_document(
            "doc",
            1,
            "Second",
            {**initial, "version_id": 2},
            new_content_version_id=2,
            new_valence_vector=[0.0] * 9 + [1.0],
        )
    assert repo.read_structured_script("doc", 1)[0] == initial
    assert repo.get_document("doc")["current_version_id"] == 1
    with db.session() as conn:
        for table in ("document_versions", "document_payloads", "valence_vectors"):
            assert [r[0] for r in conn.execute(f"SELECT version_id FROM {table}")] == [1]


def test_schema_has_no_sharing():
    db = DatabaseManager(":memory:")
    db.init_schema()
    with db.session() as conn:
        user_cols = {row["name"] for row in conn.execute("PRAGMA table_info(users)")}
        assert {"user_id", "email", "display_name", "created_at", "updated_at"} <= user_cols

        doc_cols = {row["name"] for row in conn.execute("PRAGMA table_info(documents)")}
        assert "is_public" not in doc_cols
        assert "sharing_version" not in doc_cols

        tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert "document_shares" not in tables


def test_sqlite_optimistic_locking_prevents_lost_updates():
    db = DatabaseManager(":memory:")
    db.init_schema()
    repo = DocumentRepository(db)
    repo.ensure_user("u-1", "u1@example.com", "User 1")

    first = {"document_id": "doc-opt-1", "version_id": 1, "text": "Synthetic A"}
    doc = repo.create_document("doc-opt-1", "u-1", "Original Draft", first)
    assert doc["version_id"] == 1
    assert doc["gcs_uri"] is None
    stored, meta = repo.read_structured_script("doc-opt-1", 1)
    assert stored == first and meta.generation == 1 and meta.uri is None
    version = repo.get_document_version("doc-opt-1", 1)
    assert (
        version["payload_sha256"]
        == meta.sha256
        == hashlib.sha256(json.dumps(first, ensure_ascii=False, indent=2).encode()).hexdigest()
    )

    second = {**first, "version_id": 2}
    repo.update_document("doc-opt-1", 1, "Draft v2", second, new_content_version_id=2)
    current = repo.get_document("doc-opt-1")
    assert current["version_id"] == 2 and current["title"] == "Draft v2"
    with pytest.raises(OptimisticLockError) as exc_info:
        repo.update_document("doc-opt-1", 1, "Conflicting Draft", second, new_content_version_id=2)
    assert exc_info.value.expected_version == 1


def test_sqlite_vec_cosine_distance_query():
    db = DatabaseManager(":memory:")
    db.init_schema()
    repo = DocumentRepository(db)
    repo.ensure_user("u-1", "u1@example.com", "User 1")

    vec_a = [1.0] + [0.0] * 9
    vec_b = [0.0] * 9 + [1.0]

    for document_id, title, vector in (("doc-a", "Doc A", vec_a), ("doc-b", "Doc B", vec_b)):
        repo.create_document(document_id, "u-1", title, {"document_id": document_id, "version_id": 1}, vector)

    # Search for vector identical to vec_a
    results, total = repo.list_documents(similar_to_vector=vec_a, limit=10)
    assert total == 2
    # First match should be Doc A with distance near 0.0
    assert results[0]["document_id"] == "doc-a"
    assert results[0]["arc_distance"] < 0.001
    assert results[0]["expected_version"] == 1

    # Search with max_arc_distance threshold filters out dissimilar doc-b
    filtered, filtered_total = repo.list_documents(similar_to_vector=vec_a, max_arc_distance=0.5, limit=10)
    assert filtered_total == 1
    assert len(filtered) == 1
    assert filtered[0]["document_id"] == "doc-a"
    assert filtered[0]["arc_distance"] < 0.001


def test_init_schema_creates_the_10_dimension_valence_index() -> None:
    db = DatabaseManager(":memory:")
    db.init_schema()

    with db.session() as connection:
        row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'valence_vectors'"
        ).fetchone()

    assert row is not None
    assert "valence_vector float[10]" in row["sql"]


def test_document_list_uses_stable_sql_multi_sort_and_share_counts():
    """一覧のページング結果は SQL の複数列ソートで安定する。"""
    db = DatabaseManager(":memory:")
    db.init_schema()
    repo = DocumentRepository(db)
    repo.ensure_user("u-a", "alpha@example.com", "Alpha")
    repo.ensure_user("u-b", "bravo@example.com", "Bravo")

    for document_id, owner_user_id, title in (
        ("doc-alpha-z", "u-a", "Zulu"),
        ("doc-alpha-a", "u-a", "Alpha"),
        ("doc-bravo-z", "u-b", "Zulu"),
        ("doc-bravo-a", "u-b", "Alpha"),
    ):
        repo.create_document(
            document_id,
            owner_user_id,
            title,
            {"document_id": document_id, "version_id": 1},
        )

    # List documents with multi-sort
    first_page, total = repo.list_documents(
        limit=2,
        sorts=[DocumentSort("owner_email", "asc"), DocumentSort("title", "desc")],
    )
    second_page, _ = repo.list_documents(
        limit=2,
        offset=2,
        sorts=[DocumentSort("owner_email", "asc"), DocumentSort("title", "desc")],
    )

    assert total == 4
    assert [row["document_id"] for row in first_page + second_page] == [
        "doc-alpha-z",
        "doc-alpha-a",
        "doc-bravo-z",
        "doc-bravo-a",
    ]
    assert first_page[0]["owner_email"] == "alpha@example.com"
    assert first_page[0]["shared_count"] == 0
    assert first_page[0]["expected_version"] == 1

    from narravant.api.schemas import DocumentItem

    assert DocumentItem(**first_page[0]).expected_version == 1


def test_concurrent_saves_publish_exactly_one_matching_revision(tmp_path):
    db = DatabaseManager(str(tmp_path / "library.db"))
    db.init_schema()
    repo = DocumentRepository(db)
    repo.ensure_user("u", "user@example.test", "Synthetic")
    initial = {"document_id": "doc", "version_id": 1}
    repo.create_document("doc", "u", "Title", initial)
    ready = Barrier(2)

    def save(label):
        ready.wait(timeout=5)
        try:
            repo.update_document("doc", 1, label, {**initial, "version_id": 2, "text": label}, new_content_version_id=2)
        except OptimisticLockError:
            return None
        return label

    with ThreadPoolExecutor(2) as pool:
        winners = [label for label in pool.map(save, ["First", "Second"]) if label is not None]
    assert len(winners) == 1
    assert repo.get_document("doc")["title"] == repo.read_structured_script("doc", 2)[0]["text"] == winners[0]
    assert len(repo.list_document_versions("doc")[1]) == 2


def test_draft_visibility_rename_and_delete_preserve_revision_identity():
    db = DatabaseManager(":memory:")
    db.init_schema()
    repo = DocumentRepository(db)
    repo.ensure_user("u", "user@example.test", "Synthetic")
    payload = {"document_id": "doc", "version_id": 1, "metadata": {"title": "Original"}}
    vector = [1.0] + [0.0] * 9
    repo.create_document("doc", "u", "Original", payload, vector, initial_is_saved=False)
    assert repo.list_documents() == ([], 0)
    assert repo.list_documents(similar_to_vector=vector) == ([], 0)
    assert repo.list_current_document_versions() == []
    assert repo.list_document_versions("doc") == (1, [])
    repo.finalize_initial_draft("doc", 1, "Original", payload, vector)
    original, metadata = repo.read_structured_script("doc", 1)
    assert metadata.generation == 2
    repo.rename_document("doc", 2, "Renamed")
    assert repo.read_structured_script("doc", 1) == (original, metadata)
    assert repo.list_document_versions("doc")[1][0]["title"] == "Renamed"
    repo.create_unpublished_draft_version("doc", 3, 2, {**payload, "version_id": 2}, "Replacement")
    assert len(repo.list_document_versions("doc")[1]) == 1
    repo.delete_unpublished_draft_version("doc", 3, 2)
    with db.session() as conn:
        assert not conn.execute("SELECT 1 FROM document_payloads WHERE version_id = 2").fetchone()
    assert repo.soft_delete_document("doc")
    assert repo.list_current_document_versions() == []
    with pytest.raises(FileNotFoundError):
        repo.read_structured_script("doc", 1)
    with pytest.raises(FileNotFoundError):
        repo.rename_document("doc", 3, "Stale")


def test_integrity_checks_detect_corruption_and_identity_substitution():
    db = DatabaseManager(":memory:")
    db.init_schema()
    repo = DocumentRepository(db)
    repo.ensure_user("u", "user@example.test", "Synthetic")
    payload = {"document_id": "doc", "version_id": 1}
    repo.create_document("doc", "u", "Title", payload)
    with pytest.raises(ValueError, match="identity"):
        repo.create_document("other", "u", "Title", payload)
    corrupt = json.dumps({**payload, "document_id": "different"})
    with db.session() as conn:
        conn.execute("UPDATE document_payloads SET payload_json = ?", (corrupt,))
    with pytest.raises(ValueError, match="integrity"):
        repo.read_structured_script("doc", 1)
    with db.session() as conn:
        conn.execute("UPDATE document_versions SET payload_sha256 = ?", (hashlib.sha256(corrupt.encode()).hexdigest(),))
    with pytest.raises(ValueError, match="identity"):
        repo.read_structured_script("doc", 1)


def test_rebuild_skips_a_revision_changed_during_the_scan():
    db = DatabaseManager(":memory:")
    db.init_schema()
    repo = DocumentRepository(db)
    repo.ensure_user("u", "user@example.test", "Synthetic")
    first = {"document_id": "doc", "version_id": 1}
    vector = [1.0] + [0.0] * 9
    repo.create_document("doc", "u", "Title", first, vector)
    scan = repo.list_current_document_versions()
    repo.update_document("doc", 1, "New", {**first, "version_id": 2}, vector, new_content_version_id=2)
    repo.replace_current_valence_vectors([], scanned_versions=scan)
    assert repo.list_documents(similar_to_vector=vector)[0][0]["version_id"] == 2


def test_document_sharing_methods_absent() -> None:
    repo = DocumentRepository(DatabaseManager(":memory:"))
    assert not hasattr(repo, "get_document_sharing")
    assert not hasattr(repo, "replace_document_sharing")
    assert not hasattr(repo, "has_document_view_grant")
