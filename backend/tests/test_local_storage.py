"""The library auditor must never create SQLite sidecars beside a stopped library."""
from pathlib import Path

from scripts.audit_document_consistency import audit

from narravant.db.database import DatabaseManager, DocumentRepository


def test_audit_preserves_library_files(tmp_path: Path):
    path = tmp_path / "library.sqlite3"
    db = DatabaseManager(str(path))
    db.init_schema()
    repo = DocumentRepository(db)
    repo.ensure_user("user", "user@example.test", "User")
    repo.create_document("doc", "user", "Malformed", {"document_id": "doc", "version_id": 1})
    before = {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()}
    assert audit(path, max_points=36) == [("doc", 1, "schema_version is not 1")]
    assert {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in tmp_path.iterdir()} == before
