"""Synthetic cutover and transactional migration coverage."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Event

import pytest

from narravant.db.database import DatabaseManager
from narravant.db.migrations import UnsupportedLibraryVersion


def _snapshot(root):
    return {
        path.relative_to(root): (path.read_bytes(), path.stat().st_mtime_ns)
        for path in root.rglob("*")
        if path.is_file()
    }


@pytest.mark.parametrize("kind", ["legacy", "future", "corrupt", "empty", "invalid-baseline", "orphan-wal"])
def test_refused_library_and_storage_are_untouched(tmp_path, kind):
    library = tmp_path / "作品 library.sqlite3"
    storage = tmp_path / "storage"
    storage.mkdir()
    (storage / "synthetic.json").write_text('{"synthetic":true}')
    if kind == "corrupt":
        library.write_bytes(b"synthetic corrupt SQLite file")
        (tmp_path / (library.name + "-wal")).write_bytes(b"synthetic corrupt journal")
        (tmp_path / (library.name + "-shm")).write_bytes(b"synthetic shared-memory index")
    elif kind == "empty":
        library.touch()
    elif kind == "orphan-wal":
        (tmp_path / (library.name + "-wal")).write_bytes(b"synthetic orphan")
    else:
        with closing(sqlite3.connect(library)) as conn:
            conn.execute("CREATE TABLE legacy_metadata(id INTEGER PRIMARY KEY)")
            conn.execute(f"PRAGMA user_version={dict(legacy=0, future=20).get(kind, 1)}")

    before = _snapshot(tmp_path)
    with pytest.raises(RuntimeError):
        DatabaseManager(str(library)).init_schema()
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("version", [0, 27])
def test_uncheckpointed_unsupported_version_does_not_touch_wal_or_shm(tmp_path, version, monkeypatch):
    import sqlite_vec

    library = tmp_path / "synthetic.sqlite3"
    with closing(sqlite3.connect(library)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA user_version=1")
        writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        writer.execute(f"PRAGMA user_version={version}")
        before = _snapshot(tmp_path)
        assert {p.suffix for p in before} == {".sqlite3", ".sqlite3-wal", ".sqlite3-shm"}
        monkeypatch.setattr(sqlite_vec, "load", lambda _: pytest.fail("unsupported DB loaded extension"))
        with pytest.raises(UnsupportedLibraryVersion):
            DatabaseManager(str(library)).init_schema()
        assert _snapshot(tmp_path) == before


def test_new_baseline_reopens_and_preserves_data(tmp_path):
    library = tmp_path / "新規 library" / "narravant.sqlite3"
    db = DatabaseManager(str(library))
    db.init_schema()
    with db.session() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
        conn.execute("INSERT INTO users VALUES ('a', 'a@example.test', 'A', 'synthetic', 'synthetic')")
    restarted = DatabaseManager(str(library))
    restarted.init_schema()
    with restarted.session() as conn:
        assert conn.execute("SELECT user_id FROM users").fetchone()[0] == "a"
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


@pytest.mark.parametrize("damage", ["short", "garbage", "checksum"])
def test_invalid_wal_header_does_not_open_valid_library_for_writes(tmp_path, damage):
    library = tmp_path / "library.sqlite3"
    db = DatabaseManager(str(library))
    db.init_schema()
    wal = tmp_path / "library.sqlite3-wal"
    with db.session() as conn:
        conn.execute("INSERT INTO users VALUES ('a', 'a@example.test', 'A', 'now', 'now')")
        conn.commit()
        data = bytearray(wal.read_bytes())
    data[24] ^= 0xFF
    wal.write_bytes({"short": b"partial", "garbage": b"X" * 2400, "checksum": data}[damage])
    (tmp_path / "library.sqlite3-shm").write_bytes(b"synthetic stale SHM")
    before = _snapshot(tmp_path)
    with pytest.raises(RuntimeError, match="WAL header"):
        with DatabaseManager(str(library)).session():
            pytest.fail("invalid WAL reached an application session")
    assert _snapshot(tmp_path) == before


@pytest.mark.parametrize("empty", [True, False])
def test_empty_wal_or_partial_tail_after_committed_frames_is_accepted(tmp_path, empty):
    source = tmp_path / "source.sqlite3"
    library = tmp_path / "recovered.sqlite3"
    db = DatabaseManager(str(source))
    db.init_schema()
    with db.session() as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if not empty:
            conn.execute("INSERT INTO users VALUES ('a', 'a@example.test', 'A', 'now', 'now')")
            conn.commit()
        library.write_bytes(source.read_bytes())
        wal = (tmp_path / "source.sqlite3-wal").read_bytes()
        (tmp_path / "recovered.sqlite3-wal").write_bytes(wal + (b"" if empty else b"partial final frame"))
    with DatabaseManager(str(library)).session() as conn:
        assert conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == int(not empty)


def test_restarted_wal_can_retain_frames_from_the_previous_checkpoint(tmp_path):
    source = tmp_path / "source.sqlite3"
    snapshot = tmp_path / "snapshot.sqlite3"
    db = DatabaseManager(str(source))
    db.init_schema()
    wal = tmp_path / "source.sqlite3-wal"
    with db.session() as conn:
        conn.execute("INSERT INTO users VALUES ('a', 'a@example.test', ?, 'now', 'now')", ("A" * 65536,))
        conn.commit()
        old = wal.read_bytes()
        assert conn.execute("PRAGMA wal_checkpoint(RESTART)").fetchone()[0] == 0
        conn.execute("INSERT INTO users VALUES ('b', 'b@example.test', 'B', 'now', 'now')")
        conn.commit()
        new = wal.read_bytes()
        assert old[16:24] != new[16:24] and old[-4096:] == new[-4096:]
        snapshot.write_bytes(source.read_bytes())
        (tmp_path / "snapshot.sqlite3-wal").write_bytes(new)
    with DatabaseManager(str(snapshot)).session() as conn:
        assert [row[0] for row in conn.execute("SELECT user_id FROM users ORDER BY user_id")] == ["a", "b"]


def test_failed_new_initialization_publishes_no_partial_file(tmp_path, monkeypatch):
    import sqlite_vec

    def unavailable(_):
        raise sqlite3.OperationalError("synthetic extension failure")

    monkeypatch.setattr(sqlite_vec, "load", unavailable)
    with pytest.raises(sqlite3.OperationalError, match="synthetic extension failure"):
        DatabaseManager(str(tmp_path / "library.sqlite3")).init_schema()
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("start, target", [(0, 1), (1, 3), (3, 2)])
def test_unsupported_or_incomplete_migration_path_rolls_back(start, target):
    from narravant.db.migrations import migrate_working_copy

    with closing(sqlite3.connect(":memory:")) as conn:
        conn.execute(f"PRAGMA user_version={start}")
        with pytest.raises(RuntimeError):
            migrate_working_copy(conn, target, {1: ("CREATE TABLE partial(id INTEGER)",)}, lambda _: None)
        assert conn.execute("PRAGMA user_version").fetchone() == (start,)
        assert conn.execute("SELECT name FROM sqlite_schema").fetchall() == []


def test_in_memory_transactions_serialize_concurrent_sessions():
    db = DatabaseManager(":memory:")
    db.init_schema()
    started = Event()

    def insert_b():
        started.set()
        with db.immediate_session() as conn:
            conn.execute("INSERT INTO users VALUES ('b', 'b@example.test', 'B', 'now', 'now')")

    with ThreadPoolExecutor(max_workers=1) as threads:
        with db.immediate_session() as conn:
            conn.execute("INSERT INTO users VALUES ('a', 'a@example.test', 'A', 'now', 'now')")
            other = threads.submit(insert_b)
            assert started.wait(3)
            with pytest.raises(TimeoutError):
                other.result(timeout=0.05)
        other.result(timeout=3)
    with db.session() as conn:
        assert [row[0] for row in conn.execute("SELECT user_id FROM users ORDER BY user_id")] == ["a", "b"]


@pytest.mark.parametrize("fail", [False, True])
def test_sequential_migration_on_synthetic_working_copy(tmp_path, fail):
    from narravant.db.migrations import migrate_working_copy

    library = tmp_path / "work.sqlite3"
    DatabaseManager(str(library)).init_schema()
    with closing(sqlite3.connect(library)) as conn:
        def verify_migration(connection):
            assert connection.execute("SELECT id FROM sample").fetchone() == (17,)
            if fail:
                raise ValueError("synthetic failure")

        steps = {1: ("CREATE TABLE sample(id INTEGER)", "INSERT INTO sample VALUES(17)")}
        if fail:
            with pytest.raises(ValueError, match="synthetic failure"):
                migrate_working_copy(conn, 2, steps, verify_migration)
            assert conn.execute("SELECT count(*) FROM sqlite_schema WHERE name='sample'").fetchone() == (0,)
            assert conn.execute("PRAGMA user_version").fetchone() == (1,)
        else:
            migrate_working_copy(conn, 2, steps, verify_migration)
            assert conn.execute("PRAGMA user_version").fetchone() == (2,)
            assert conn.execute("SELECT id FROM sample").fetchone() == (17,)
