from __future__ import annotations

from datetime import UTC, datetime

import pytest

from narravant.db.database import DatabaseManager, DocumentRepository
from narravant.db.voice_registry import VoiceRegistryRepository
from narravant.services.voice_models import StoredVoiceRecord


def _record(
    owner: str,
    *,
    traits: str | None = "warm narrator",
    expire_time: str | None = "2027-10-01T00:00:00+00:00",
    availability: str = "available",
) -> StoredVoiceRecord:
    now = datetime.now(UTC).isoformat()
    return StoredVoiceRecord(
        owner_user_id=owner,
        voice_id="voice_shared_1",
        speaker_label="Narrator",
        voice_traits=traits,
        language_code="ja-JP",
        created_at=now,
        created_at_source="local_response",
        registered_at=now,
        expire_time=expire_time,
        last_checked_at=now,
        availability=availability,  # type: ignore[arg-type]
    )


@pytest.fixture
def database() -> DatabaseManager:
    db = DatabaseManager(":memory:")
    db.init_schema()
    with db.session() as conn:
        conn.executemany(
            "INSERT INTO users (user_id, email, display_name, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
            [
                ("owner-a", "a@example.test", "A", "2026-10-15T00:00:00+00:00", "2026-10-15T00:00:00+00:00"),
                ("owner-b", "b@example.test", "B", "2026-10-15T00:00:00+00:00", "2026-10-15T00:00:00+00:00"),
            ],
        )
    return db


def test_voice_registry_is_scoped_by_owner_and_requires_an_owner(database: DatabaseManager) -> None:
    repository = VoiceRegistryRepository(database)
    repository.upsert(_record("owner-a", traits="A traits"))
    repository.upsert(_record("owner-b", traits="B traits"))

    assert repository.get("owner-a", "voice_shared_1").voice_traits == "A traits"  # type: ignore[union-attr]
    assert repository.get("owner-b", "voices/voice_shared_1").voice_traits == "B traits"  # type: ignore[union-attr]
    assert repository.list("owner-a")[0].voice_traits == "A traits"
    assert repository.list("owner-b")[0].voice_traits == "B traits"
    assert repository.ids_registered_for_other_owners("owner-a", ["voice_shared_1"]) == {"voice_shared_1"}
    assert repository.ids_registered_for_other_owners("owner-b", ["voice_shared_1"]) == {"voice_shared_1"}
    with pytest.raises(ValueError, match="owner_user_id is required"):
        repository.list("")


@pytest.mark.parametrize(
    "alter_schema",
    [
        "DROP TABLE voice_registry",
        "ALTER TABLE voice_registry DROP COLUMN display_name",
        "CREATE TABLE document_shares (document_id TEXT)",
    ],
)
def test_rejects_stale_registry_or_sharing_schema(database, alter_schema):
    with database.session() as conn:
        conn.execute(alter_schema)

    with pytest.raises(RuntimeError, match="schema does not match"):
        database.init_schema()


def test_registry_retains_one_updated_record_after_database_manager_restart(tmp_path) -> None:
    db_path = str(tmp_path / "narravant.sqlite3")
    first_manager = DatabaseManager(db_path)
    first_manager.init_schema()
    DocumentRepository(first_manager).ensure_user("owner-a", "a@example.test", "A")
    from dataclasses import replace

    record = replace(_record("owner-a"), display_name="Warm Velvet")
    registry = VoiceRegistryRepository(first_manager)
    registry.upsert(record)
    registry.upsert(replace(record, voice_traits=None, expire_time=None))

    restarted_manager = DatabaseManager(db_path)
    restarted_manager.init_schema()

    assert VoiceRegistryRepository(restarted_manager).list("owner-a") == [replace(record, expire_time=None)]


def test_registry_name_cache_tracks_provider_without_preserving_a_local_alias(database):
    from dataclasses import replace

    registry = VoiceRegistryRepository(database)
    base = _record("owner-a")
    registry.upsert(replace(base, display_name="Old local alias"))
    for value, expected in [
        ("Gemini display name", "Gemini display name"), (None, None), ("", None),
        ("   ", None), ("  Provider spacing  ", "  Provider spacing  "),
    ]:
        registry.upsert(replace(base, display_name=value))
        assert registry.get("owner-a", base.voice_id).display_name == expected
