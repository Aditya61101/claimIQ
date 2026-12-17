import os

import pytest
from claimiq.core.config import Settings
from claimiq.core.database import Database
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError


@pytest.fixture
def database(tmp_path):
    settings = Settings(
        data_dir=tmp_path / "claimiq",
    )

    db = Database(settings)
    db.initialize()

    try:
        yield db
    finally:
        db.close()


def create_test_table(database):
    with database.transaction() as session:
        session.execute(
            text("""
                CREATE TABLE test_records (
                    id INTEGER PRIMARY KEY,
                    name TEXT NOT NULL
                )
            """)
        )


# Test 1
def test_database_creation_is_lazy(tmp_path):
    settings = Settings(
        data_dir=tmp_path / "claimiq",
    )

    db = Database(settings)

    try:
        assert not settings.database_path.exists()
        assert not settings.data_dir.exists()
    finally:
        db.close()


# Test 2
def test_database_initialization(database):
    assert database.settings.database_path.exists()


# Test 3
def test_database_initialization_is_idempotent(database):
    create_test_table(database)

    with database.transaction() as session:
        session.execute(
            text("""
                INSERT INTO test_records (name)
                VALUES ('existing record')
            """)
        )

    database.initialize()

    with database.session() as session:
        count = session.execute(text("SELECT COUNT(*) FROM test_records")).scalar_one()

    assert count == 1


# Test 4
def test_foreign_keys_enabled(database):
    with database.session() as session:
        enabled = session.execute(text("PRAGMA foreign_keys")).scalar_one()

    assert enabled == 1


# Test 5
def test_wal_mode_enabled(database):
    with database.session() as session:
        journal_mode = session.execute(text("PRAGMA journal_mode")).scalar_one()

    assert journal_mode.lower() == "wal"


# Test 6
def test_busy_timeout(database):
    with database.session() as session:
        timeout = session.execute(text("PRAGMA busy_timeout")).scalar_one()

    assert timeout == 5000


def test_connection_pool_wait_is_bounded(database):
    assert database.engine.pool.timeout() == 5.0


# Test 7
def test_synchronous_mode(database):
    with database.session() as session:
        mode = session.execute(text("PRAGMA synchronous")).scalar_one()

    # SQLite represents FULL as 2.
    assert mode == 2


# Test 8
def test_transaction_commit(database):
    create_test_table(database)

    with database.transaction() as session:
        session.execute(
            text("""
                INSERT INTO test_records (name)
                VALUES ('ClaimIQ')
            """)
        )

    with database.session() as session:
        result = session.execute(text("SELECT name FROM test_records")).scalar_one()

    assert result == "ClaimIQ"


# Test 9
def test_transaction_rollback(database):
    create_test_table(database)

    with pytest.raises(ValueError, match="Simulated failure"):
        with database.transaction() as session:
            session.execute(
                text("""
                    INSERT INTO test_records (name)
                    VALUES ('temporary record')
                """)
            )

            raise ValueError("Simulated failure")

    with database.session() as session:
        count = session.execute(text("SELECT COUNT(*) FROM test_records")).scalar_one()

    assert count == 0


# Test 10
def test_session_does_not_auto_commit(database):
    create_test_table(database)

    with database.session() as session:
        session.execute(
            text("""
                INSERT INTO test_records (name)
                VALUES ('uncommitted record')
            """)
        )

    with database.session() as session:
        count = session.execute(text("SELECT COUNT(*) FROM test_records")).scalar_one()

    assert count == 0


# Test 11
def test_foreign_key_constraint_enforcement(database):
    with database.transaction() as session:
        session.execute(
            text("""
                CREATE TABLE parent (
                    id INTEGER PRIMARY KEY
                )
            """)
        )

        session.execute(
            text("""
                CREATE TABLE child (
                    id INTEGER PRIMARY KEY,
                    parent_id INTEGER NOT NULL,
                    FOREIGN KEY (parent_id)
                        REFERENCES parent(id)
                )
            """)
        )

    with pytest.raises(IntegrityError):
        with database.transaction() as session:
            session.execute(
                text("""
                    INSERT INTO child (parent_id)
                    VALUES (999)
                """)
            )


# Test 12
def test_independent_database_instances(tmp_path):
    first = Database(Settings(data_dir=tmp_path / "first"))

    second = Database(Settings(data_dir=tmp_path / "second"))

    try:
        first.initialize()
        second.initialize()

        create_test_table(first)
        create_test_table(second)

        with first.transaction() as session:
            session.execute(
                text("""
                    INSERT INTO test_records (name)
                    VALUES ('first workspace')
                """)
            )

        with second.session() as session:
            count = session.execute(
                text("SELECT COUNT(*) FROM test_records")
            ).scalar_one()

        assert count == 0

    finally:
        first.close()
        second.close()


# Test 13
def test_database_persistence_after_reopening(tmp_path):
    settings = Settings(data_dir=tmp_path / "claimiq")

    first = Database(settings)

    try:
        first.initialize()
        create_test_table(first)

        with first.transaction() as session:
            session.execute(
                text("""
                    INSERT INTO test_records (name)
                    VALUES ('persisted record')
                """)
            )

    finally:
        first.close()

    second = Database(settings)

    try:
        second.initialize()

        with second.session() as session:
            result = session.execute(text("SELECT name FROM test_records")).scalar_one()

        assert result == "persisted record"

    finally:
        second.close()


@pytest.mark.parametrize("suffix", ["", "-wal", "-shm", "-journal"])
def test_database_rejects_hardlinked_file_or_sidecar(tmp_path, suffix):
    settings = Settings(data_dir=tmp_path / "workspace")
    settings.database_dir.mkdir(parents=True)
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"private")
    path = settings.database_path.with_name(settings.database_path.name + suffix)
    try:
        os.link(outside, path)
    except OSError as exc:
        pytest.skip(f"Hard links unavailable: {exc}")
    db = Database(settings)
    try:
        with pytest.raises(OSError):
            db.initialize()
    finally:
        db.close()
    assert outside.read_bytes() == b"private"
