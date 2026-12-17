import json
import logging
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from importlib.resources import files
from sqlite3 import ProgrammingError
from uuid import uuid4

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from alembic.util import CommandError
from claimiq.application import create_application
from claimiq.core import migrations as migration_module
from claimiq.core.config import Settings
from claimiq.core.database import Base, Database
from claimiq.core.exceptions import IncompatibleSchemaError, MigrationError
from claimiq.core.migrations import MigrationManager, SchemaStatus
from claimiq.domain.enums import ClaimType, DocumentType
from claimiq.evaluation.types import (
    EvaluationMode,
    EvaluationStatus,
    TaskKind,
    TaskStatus,
)
from claimiq.extraction.ingestion import Segment, SourceUnit
from claimiq.extraction.types import (
    ContentMode,
    ExtractionState,
    Origin,
    SourceLayout,
    UnitState,
)
from claimiq.migrations.versions.r0006_policy_retrieval import INTERNAL_TABLES
from claimiq.models import (
    Claim,
    ClaimDocument,
    Currency,
    Document,
    DocumentExtraction,
    DocumentRevision,
    EvaluationRun,
    EvaluationSnapshot,
    Person,
    ReasoningTask,
)
from claimiq.services.common import insert, now
from claimiq.services.extraction_content import accept_units
from claimiq.storage.local import DocumentCategory
from sqlalchemy import create_engine, event, inspect, select
from sqlalchemy.exc import DatabaseError, IntegrityError

INITIAL = "0001_initial_schema"
PHASE_THREE = "0003_evaluation_schema"
PHASE_FOUR = "0004_document_extractions"
PHASE_FIVE_B = "0005_policy_chunks"
PHASE_FIVE_C = "0006_policy_retrieval"
HEAD = "0010_coverage_history"


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path / "scratch % workspace")


@pytest.fixture
def manager(settings):
    return MigrationManager(settings)


def run_dev_revision(settings, operation, target):
    database = Database(settings)
    try:
        database.initialize()
        with database.engine.begin() as connection:
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            config = MigrationManager._config()
            config.attributes["connection"] = connection
            operation(config, target)
    finally:
        database.close()


def schema_objects(database):
    with database.engine.connect() as connection:
        rows = connection.exec_driver_sql(
            "SELECT name, type, sql FROM sqlite_master "
            "WHERE name NOT GLOB 'sqlite_*' AND name <> 'alembic_version' ORDER BY name"
        ).all()
        return [(name, kind, " ".join(ddl.split())) for name, kind, ddl in rows]


def test_package_imports_and_head_inspection_leave_workspace_absent(settings):
    subprocess.run(
        [
            sys.executable,
            "-c",
            "from claimiq.core.migrations import MigrationManager; "
            "assert MigrationManager().inspect().current_revision is None",
        ],
        env={**os.environ, "CLAIMIQ_DATA_DIR": str(settings.data_dir)},
        check=True,
        timeout=30,
    )
    assert not settings.data_dir.exists()


@pytest.mark.parametrize(
    "revision",
    [
        INITIAL,
        "0002_currency_reference",
        PHASE_THREE,
        PHASE_FOUR,
        PHASE_FIVE_B,
        PHASE_FIVE_C,
        "0007_policy_context",
        "0008_clause_anchors",
        "0009_evaluation_evidence",
    ],
)
def test_every_historical_revision_upgrades_without_schema_drift(
    settings, manager, revision
):
    run_dev_revision(settings, command.upgrade, revision)
    before = manager.inspect()
    assert before.current_revision == revision
    assert before.status is SchemaStatus.OUTDATED
    assert before.upgrade_required
    after = manager.upgrade_to_head()
    assert after.current_revision == HEAD
    assert after.status is SchemaStatus.CURRENT
    assert set(after.domain_tables) == set(Base.metadata.tables)
    assert set(before.domain_tables).issubset(after.domain_tables)
    assert manager.inspect() == after


def test_initial_upgrade_current_and_repeat_preserve_data(settings, manager):
    assert manager.get_head_revision() == HEAD
    initial = manager.inspect()
    assert (initial.status, initial.current_revision, initial.target_revision) == (
        SchemaStatus.UNINITIALIZED,
        None,
        HEAD,
    )
    assert initial.upgrade_required
    assert not settings.data_dir.exists()
    assert manager.upgrade_to_head().current_revision == HEAD
    with create_application(settings) as app:
        assert set(inspect(app.database.engine).get_table_names()) == {
            *Base.metadata.tables,
            *INTERNAL_TABLES,
            "alembic_version",
        }
        with app.database.transaction() as session:
            person = Person(full_name="Synthetic person")
            session.add(person)

    assert manager.upgrade_to_head() == manager.inspect()
    assert manager.inspect().status is SchemaStatus.CURRENT
    assert not manager.inspect().upgrade_required
    with create_application(settings) as app, app.database.session() as session:
        assert session.get(Person, person.id).full_name == "Synthetic person"
        assert len(session.scalars(select(Currency)).all()) == 155


@pytest.mark.parametrize(
    "predecessor", [PHASE_THREE, PHASE_FOUR, PHASE_FIVE_B, PHASE_FIVE_C]
)
def test_upgrade_preserves_managed_revisions_evaluation_and_extraction_history(
    settings, manager, tmp_path, predecessor
):
    run_dev_revision(settings, command.upgrade, predecessor)
    assert manager.inspect().current_revision == predecessor
    assert manager.inspect().status is SchemaStatus.OUTDATED
    source = tmp_path / "phase-three.txt"
    source.write_text("Synthetic Phase 3 source", encoding="utf-8")
    revision_id, evaluation_id = uuid4(), uuid4()
    person_id, claim_id, document_id = uuid4(), uuid4(), uuid4()
    timestamp = "2026-01-01 00:00:00.000000"
    with create_application(settings) as app:
        managed = app.storage.import_file(source, DocumentCategory.CLAIM)
        original_schema = schema_objects(app.database)
        with app.database.transaction() as session:
            session.add(Person(id=person_id, full_name="Synthetic holder"))
            session.flush()
            session.add(
                Claim(
                    id=claim_id,
                    person_id=person_id,
                    claim_reference="SYNTHETIC-P3",
                    claim_type=ClaimType.HOSPITALIZATION,
                )
            )
            session.add(
                Document(
                    id=document_id,
                    document_category=DocumentCategory.CLAIM,
                    document_type=DocumentType.OTHER,
                    display_name="Synthetic Phase 3 source",
                )
            )
            session.flush()
            session.add(ClaimDocument(document_id=document_id, claim_id=claim_id))
            session.add(
                DocumentRevision(
                    id=revision_id,
                    document_id=document_id,
                    document_category=DocumentCategory.CLAIM,
                    revision_number=1,
                    original_filename=source.name,
                    storage_id=managed.storage_id,
                    relative_path=managed.relative_path.as_posix(),
                    file_size_bytes=managed.size_bytes,
                    sha256=managed.sha256,
                )
            )
            session.connection().exec_driver_sql(
                "INSERT INTO evaluation_runs "
                "(id, mode, status, workflow_type, workflow_version, engine_version, "
                "created_at, started_at, updated_at) VALUES "
                "(?, ?, ?, 'synthetic', 1, '0.1.0', ?, ?, ?)",
                (
                    evaluation_id.hex,
                    EvaluationMode.QUICK,
                    EvaluationStatus.AWAITING_REASONING,
                    timestamp,
                    timestamp,
                    timestamp,
                ),
            )
            session.add(
                EvaluationSnapshot(
                    evaluation_id=evaluation_id,
                    schema_version=1,
                    payload={"marker": "Phase 3 snapshot"},
                    payload_sha256="a" * 64,
                )
            )
            session.add(
                ReasoningTask(
                    evaluation_id=evaluation_id,
                    sequence_number=1,
                    task_type="coverage_limit",
                    task_version=1,
                    task_kind=TaskKind.REASONING,
                    status=TaskStatus.PENDING,
                    interrupt_id="synthetic-interrupt",
                    request_payload={"marker": "Phase 3 task"},
                )
            )
            if predecessor != PHASE_THREE:
                session.flush()
                created = now()
                extraction = insert(
                    session,
                    DocumentExtraction(
                        document_revision_id=revision_id,
                        version=1,
                        classification=DocumentType.OTHER,
                        mode=ContentMode.FULL,
                        layout=SourceLayout.DOCUMENT,
                        state=ExtractionState.DRAFT,
                        known_units=1,
                        local_warnings=[],
                        created_at=created,
                        updated_at=created,
                    ),
                )
                accept_units(
                    session,
                    extraction,
                    (
                        SourceUnit(
                            position=1,
                            key="document",
                            state=UnitState.EXTRACTED,
                            segments=(Segment(text="Preserved Phase 4 source"),),
                        ),
                    ),
                    origin=Origin.HOST,
                    provider=None,
                )
                extraction.state = ExtractionState.FINALIZED
                extraction.closed_at = extraction.updated_at = now()
        with app.database.session() as session:
            original_data = {
                name: session.connection()
                .exec_driver_sql(f"SELECT * FROM {name} ORDER BY rowid")
                .all()
                for name, kind, _ in original_schema
                if kind == "table" and name not in INTERNAL_TABLES
            }
    assert manager.upgrade_to_head().current_revision == HEAD
    with create_application(settings) as app, app.database.session() as session:
        assert set(schema_objects(app.database)).issuperset(original_schema)
        for name, rows in original_data.items():
            assert (
                session.connection()
                .exec_driver_sql(f"SELECT * FROM {name} ORDER BY rowid")
                .all()
                == rows
            )
        assert (
            session.get(EvaluationRun, evaluation_id).status
            is EvaluationStatus.AWAITING_REASONING
        )
        assert (
            app.services.documents.lookup(revision_id).read_bytes()
            == source.read_bytes()
        )
        status = app.services.extractions.start(revision_id)
        assert status.extraction.document_revision_id == revision_id
        if predecessor != PHASE_THREE:
            assert status.extraction.id == extraction.id
            (unit,) = app.services.extractions.get_content(extraction.id).units
            assert unit.segments[0].text == "Preserved Phase 4 source"


def test_coverage_history_upgrade_is_additive(settings, manager):
    predecessor = "0009_evaluation_evidence"
    run_dev_revision(settings, command.upgrade, predecessor)
    assert manager.inspect().status is SchemaStatus.OUTDATED
    with create_application(settings) as app:
        previous_schema = schema_objects(app.database)
    assert manager.upgrade_to_head().current_revision == HEAD
    with create_application(settings) as app:
        assert set(schema_objects(app.database)).issuperset(previous_schema)
        with app.database.engine.connect() as connection:
            for name in (
                "coverage_history_attestations",
                "coverage_history_revisions",
            ):
                statement = f"SELECT count(*) FROM {name}"
                count = connection.exec_driver_sql(statement).scalar_one()
                assert count == 0


def test_phase_four_table_drift_blocks_existing_workspace(settings, manager):
    manager.upgrade_to_head()
    with create_application(settings) as app, app.database.engine.begin() as connection:
        connection.exec_driver_sql("DROP TABLE extraction_evidence")
    assert manager.inspect().status is SchemaStatus.INCOMPATIBLE_SCHEMA
    with pytest.raises(IncompatibleSchemaError):
        manager.upgrade_to_head()


def test_upgrade_existing_empty_phase_one_database(settings, manager):
    with create_application(settings) as app:
        assert inspect(app.database.engine).get_table_names() == []
    assert settings.database_path.is_file()
    assert manager.inspect().status is SchemaStatus.UNINITIALIZED
    assert manager.upgrade_to_head().status is SchemaStatus.CURRENT


def test_versioned_schema_drift_blocks_inspection_and_upgrade(settings, manager):
    manager.upgrade_to_head()
    database = Database(settings)
    try:
        with database.engine.begin() as connection:
            connection.exec_driver_sql(
                "CREATE INDEX custom_index ON persons (full_name)"
            )
        assert manager.inspect().status is SchemaStatus.CURRENT
        with database.engine.begin() as connection:
            connection.exec_driver_sql("DROP INDEX uq_coverage_pools_shared")
            connection.exec_driver_sql(
                "CREATE UNIQUE INDEX uq_coverage_pools_shared "
                "ON coverage_pools (policy_period_id) WHERE pool_type = 'INDIVIDUAL'"
            )
        assert manager.inspect().status is SchemaStatus.INCOMPATIBLE_SCHEMA
        with pytest.raises(IncompatibleSchemaError):
            manager.upgrade_to_head()
    finally:
        database.close()


@pytest.mark.parametrize("include_fts", [True, False])
def test_warm_schema_validation_still_rejects_live_drift(
    settings, manager, monkeypatch, include_fts
):
    manager.upgrade_to_head()
    database = Database(settings)
    try:
        with database.engine.begin() as connection:
            connection.exec_driver_sql("BEGIN")
            manager.require_current(connection, include_fts=include_fts)

        def unexpected_reload(*args):
            pytest.fail("Installed migration expectations should already be cached.")

        monkeypatch.setattr(manager, "_history", unexpected_reload)
        monkeypatch.setattr(migration_module, "schema_statements", unexpected_reload)
        with database.engine.begin() as connection:
            connection.exec_driver_sql("BEGIN")
            manager.require_current(connection, include_fts=include_fts)

        with database.engine.begin() as connection:
            connection.exec_driver_sql("DROP INDEX uq_coverage_pools_shared")

        with database.engine.begin() as connection:
            connection.exec_driver_sql("BEGIN")
            with pytest.raises(IncompatibleSchemaError):
                manager.require_current(connection, include_fts=include_fts)
    finally:
        database.close()


def test_alembic_rejects_injected_connection_without_foreign_keys():
    engine = create_engine("sqlite://")
    try:
        with engine.begin() as connection:
            connection.exec_driver_sql("PRAGMA foreign_keys=OFF")
            connection.exec_driver_sql("BEGIN IMMEDIATE")
            config = MigrationManager._config()
            config.attributes["connection"] = connection
            with pytest.raises(CommandError, match="foreign keys to be enabled"):
                command.upgrade(config, INITIAL)
            assert inspect(connection).get_table_names() == []
    finally:
        engine.dispose()


def test_sqlite_schema_equivalence_and_constraints(settings, manager, tmp_path):
    manager.upgrade_to_head()
    model = Database(Settings(data_dir=tmp_path / "model"))
    migrated = Database(settings)
    try:
        model.initialize()
        Base.metadata.create_all(model.engine)
        assert [
            item for item in schema_objects(migrated) if item[0] not in INTERNAL_TABLES
        ] == schema_objects(model)
        with migrated.engine.connect() as connection:
            assert not compare_metadata(
                MigrationContext.configure(
                    connection,
                    opts={
                        "include_name": lambda name, kind, _: (
                            kind != "table" or name not in INTERNAL_TABLES
                        ),
                    },
                ),
                Base.metadata,
            )
            assert connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() == 1
            assert (
                connection.exec_driver_sql("PRAGMA journal_mode").scalar_one() == "wal"
            )
            assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
    finally:
        migrated.close()
        model.close()


def test_restrictive_and_sqlite_specific_constraints_are_live(settings, manager):
    manager.upgrade_to_head()
    database = Database(settings)
    try:
        policy_id, period1, period2, version, pool = (uuid4().hex for _ in range(5))
        timestamp = "2026-12-01 00:00:00"
        with database.engine.begin() as connection:
            connection.exec_driver_sql(
                "INSERT INTO policies "
                "(id, insurer_name, display_name, created_at, updated_at) "
                "VALUES (?, 'Synthetic', 'Synthetic', ?, ?)",
                (policy_id, timestamp, timestamp),
            )
            for number, period in enumerate((period1, period2), 1):
                connection.exec_driver_sql(
                    "INSERT INTO policy_periods "
                    "(id, policy_id, period_number, start_date, end_date_exclusive, "
                    "currency_code, created_at) VALUES (?, ?, ?, '2026-01-01', "
                    "'2027-01-01', 'INR', ?)",
                    (period, policy_id, number, timestamp),
                )
            connection.exec_driver_sql(
                "INSERT INTO policy_versions (id, policy_period_id, version_number, "
                "effective_from, version_type, status, created_at) "
                "VALUES (?, ?, 1, '2026-01-01', 'INITIAL', 'DRAFT', ?)",
                (version, period2, timestamp),
            )
            connection.exec_driver_sql(
                "INSERT INTO coverage_pools (id, policy_period_id, pool_type, "
                "display_name, created_at) VALUES (?, ?, 'SHARED', 'Test', ?)",
                (pool, period1, timestamp),
            )
            with pytest.raises(IntegrityError, match="UNIQUE"):
                connection.exec_driver_sql(
                    "INSERT INTO coverage_pools (id, policy_period_id, pool_type, "
                    "display_name, created_at) VALUES (?, ?, 'SHARED', 'Duplicate', ?)",
                    (uuid4().hex, period1, timestamp),
                )
            with pytest.raises(IntegrityError, match="FOREIGN KEY"):
                connection.exec_driver_sql(
                    "INSERT INTO coverage_pool_versions (id, policy_period_id, "
                    "coverage_pool_id, policy_version_id, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (uuid4().hex, period1, pool, version, timestamp),
                )
            with pytest.raises(IntegrityError, match="amount_minor_range"):
                connection.exec_driver_sql(
                    "INSERT INTO coverage_transactions (id, coverage_pool_id, "
                    "transaction_type, amount_minor, effective_date, source_type, "
                    "created_at) VALUES (?, ?, 'ADJUSTMENT', 1.5, "
                    "'2026-01-01', 'USER_REPORTED', ?)",
                    (uuid4().hex, pool, timestamp),
                )
            with pytest.raises(IntegrityError, match="FOREIGN KEY"):
                connection.exec_driver_sql("DELETE FROM currencies WHERE code = 'INR'")
            assert connection.exec_driver_sql("PRAGMA foreign_key_check").all() == []
    finally:
        database.close()


def test_currency_snapshot_matches_seed(settings, manager):
    resource = files("claimiq.reference_data")
    dataset = json.loads(
        resource.joinpath("iso4217_2026_09_17.json").read_text("utf-8")
    )
    assert dataset["version"] == "2026-09-17"
    assert dataset["acquired_on"] and dataset["source_url"] and dataset["filters"]
    assert len(dataset["source_sha256"]) == len(dataset["names_source_sha256"]) == 64
    assert resource.joinpath("LICENSE-UNICODE-CLDR-48.txt").is_file()
    source = {}
    for item in dataset["currencies"]:
        code = item["code"]
        assert code.isascii() and code.isalpha() and code.isupper() and len(code) == 3
        assert type(item["minor_unit"]) is int and 0 <= item["minor_unit"] <= 4
        assert code not in source
        source[code] = (item["name"], item["minor_unit"], True)
    for code, minor_unit in {
        "INR": 2,
        "EUR": 2,
        "USD": 2,
        "GBP": 2,
        "JPY": 0,
        "KRW": 0,
        "KWD": 3,
        "BHD": 3,
        "CHF": 2,
    }.items():
        assert source[code][1] == minor_unit
    assert {"XAF", "XCG", "XOF"} <= source.keys()
    assert not {"XAU", "XTS", "XXX", "XAD", "CLF", "UYW"} & source.keys()
    assert len(source) == 155
    manager.upgrade_to_head()
    manager.upgrade_to_head()
    with create_application(settings) as app, app.database.session() as session:
        actual = {
            row.code: (row.name, row.minor_unit, row.is_active)
            for row in session.scalars(select(Currency))
        }
    assert actual == source


def test_older_schema_preserves_referenced_inactive_currency(settings, manager):
    run_dev_revision(settings, command.upgrade, INITIAL)
    before = manager.inspect()
    assert before.status is SchemaStatus.OUTDATED and before.current_revision == INITIAL
    assert before.upgrade_required
    with create_application(settings) as app, app.database.transaction() as session:
        session.add(
            Currency(
                code="JPY",
                name="Synthetic historical yen",
                minor_unit=0,
                is_active=False,
            )
        )
        session.flush()
        policy_id = uuid4().hex
        ts = "2026-12-01 00:00:00"
        connection = session.connection()
        connection.exec_driver_sql(
            "INSERT INTO policies "
            "(id, insurer_name, display_name, created_at, updated_at) "
            "VALUES (?, 'Synthetic', 'Synthetic', ?, ?)",
            (policy_id, ts, ts),
        )
        connection.exec_driver_sql(
            "INSERT INTO policy_periods "
            "(id, policy_id, period_number, start_date, end_date_exclusive, "
            "currency_code, created_at) VALUES (?, ?, 1, '2026-01-01', "
            "'2027-01-01', 'JPY', ?)",
            (uuid4().hex, policy_id, ts),
        )
    assert manager.upgrade_to_head().current_revision == HEAD
    with create_application(settings) as app, app.database.session() as session:
        jpy = session.get(Currency, "JPY")
        assert (jpy.name, jpy.minor_unit, jpy.is_active) == (
            "Synthetic historical yen",
            0,
            False,
        )
        assert (
            not session.connection().exec_driver_sql("PRAGMA foreign_key_check").all()
        )


def test_precision_conflict_preserves_existing_rows_and_revision(settings, manager):
    run_dev_revision(settings, command.upgrade, INITIAL)
    with create_application(settings) as app, app.database.transaction() as session:
        session.add(Currency(code="JPY", name="Synthetic legacy row", minor_unit=2))
    with pytest.raises(MigrationError) as error:
        manager.upgrade_to_head()
    assert isinstance(error.value.__cause__, CommandError)
    assert error.value.to_public_error()["code"] == "migration_error"
    assert manager.inspect().current_revision == INITIAL
    with create_application(settings) as app, app.database.session() as session:
        assert {
            row.code: row.minor_unit for row in session.scalars(select(Currency))
        } == {"JPY": 2}


@pytest.mark.parametrize(
    ("statements", "status", "revision"),
    [
        (["CREATE TABLE synthetic (id INTEGER)"], SchemaStatus.UNVERSIONED, None),
        (["CREATE VIEW synthetic AS SELECT 1"], SchemaStatus.UNVERSIONED, None),
        (
            [
                "CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)",
                "CREATE TABLE synthetic (id INTEGER)",
            ],
            SchemaStatus.UNVERSIONED,
            None,
        ),
        (
            [
                "CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)",
                "INSERT INTO alembic_version VALUES ('future_revision')",
            ],
            SchemaStatus.UNKNOWN_REVISION,
            "future_revision",
        ),
        (
            [
                "CREATE TABLE alembic_version (version_num VARCHAR(32) PRIMARY KEY)",
                f"INSERT INTO alembic_version VALUES ('{HEAD}')",
            ],
            SchemaStatus.INCOMPATIBLE_SCHEMA,
            HEAD,
        ),
        (
            ["CREATE TABLE alembic_version (id INTEGER)"],
            SchemaStatus.INVALID_DATABASE,
            None,
        ),
        (
            [
                "CREATE VIEW alembic_version AS "
                "SELECT '0002_currency_reference' AS version_num"
            ],
            SchemaStatus.INVALID_DATABASE,
            None,
        ),
    ],
)
def test_invalid_histories_are_not_adopted(
    settings, manager, statements, status, revision
):
    database = Database(settings)
    try:
        database.initialize()
        with database.engine.begin() as connection:
            for statement in statements:
                connection.exec_driver_sql(statement)
        original = schema_objects(database)
        state = manager.inspect()
        assert state.status is status
        assert state.current_revision == revision
        assert not state.upgrade_required
        error_class = (
            MigrationError
            if status is SchemaStatus.INVALID_DATABASE
            else IncompatibleSchemaError
        )
        with pytest.raises(error_class):
            manager.upgrade_to_head()
        assert schema_objects(database) == original
    finally:
        database.close()


def test_malformed_database_is_preserved(settings, manager):
    path = settings.database_path
    path.parent.mkdir(parents=True)
    synthetic = b"synthetic bytes, not sqlite"
    path.write_bytes(synthetic)
    assert manager.inspect().status is SchemaStatus.INVALID_DATABASE
    with pytest.raises(MigrationError) as error:
        manager.upgrade_to_head()
    assert isinstance(error.value.__cause__, DatabaseError)
    assert "file is not a database" in str(error.value.__cause__)
    assert str(path) not in str(error.value)
    assert path.read_bytes() == synthetic


def test_failure_rolls_back_ddl_seed_and_revision(settings, manager, monkeypatch):
    real_upgrade = command.upgrade

    def fail_after_upgrade(config, head):
        real_upgrade(config, head)
        raise OSError(str(settings.database_path))

    with monkeypatch.context() as patch:
        patch.setattr(command, "upgrade", fail_after_upgrade)
        with pytest.raises(MigrationError) as error:
            manager.upgrade_to_head()
    assert isinstance(error.value.__cause__, OSError)
    assert str(settings.database_path) not in repr(error.value.to_public_error())
    assert manager.inspect().status is SchemaStatus.UNINITIALIZED
    with create_application(settings) as app:
        assert inspect(app.database.engine).get_table_names() == []
    assert manager.upgrade_to_head().current_revision == HEAD


@pytest.mark.parametrize("fail", [False, True])
def test_migration_releases_owned_connections(settings, manager, monkeypatch, fail):
    opened = []
    configure = Database._configure_sqlite

    def track_connections(database):
        configure(database)

        def connect(connection, _record):
            opened.append(connection)

        event.listen(database.engine, "connect", connect)

    def fail_upgrade(config, revision):
        raise OSError("synthetic migration failure")

    monkeypatch.setattr(Database, "_configure_sqlite", track_connections)
    if fail:
        monkeypatch.setattr(command, "upgrade", fail_upgrade)
        with pytest.raises(MigrationError):
            manager.upgrade_to_head()
    else:
        assert manager.upgrade_to_head().status is SchemaStatus.CURRENT
    assert manager.inspect().status is (
        SchemaStatus.UNINITIALIZED if fail else SchemaStatus.CURRENT
    )
    assert len(opened) >= 2
    for connection in opened:
        with pytest.raises(ProgrammingError, match="closed"):
            connection.execute("SELECT 1")


def test_development_downgrade_requires_empty_schema_before_seed(settings, manager):
    run_dev_revision(settings, command.upgrade, INITIAL)
    with create_application(settings) as app, app.database.transaction() as session:
        person = Person(full_name="Synthetic record")
        session.add(person)
    with pytest.raises(CommandError, match="empty domain tables"):
        run_dev_revision(settings, command.downgrade, "base")
    assert manager.inspect().current_revision == INITIAL
    with create_application(settings) as app, app.database.transaction() as session:
        session.delete(session.get(Person, person.id))
    run_dev_revision(settings, command.downgrade, "base")
    assert manager.inspect().status is SchemaStatus.UNINITIALIZED
    manager.upgrade_to_head()
    with pytest.raises(CommandError, match="forward-only"):
        run_dev_revision(settings, command.downgrade, INITIAL)
    assert manager.inspect().current_revision == HEAD


def test_no_stdout_and_independent_workspaces(settings, manager, tmp_path, capsys):
    root = logging.getLogger()
    handler = logging.StreamHandler(sys.stdout)
    previous_level = root.level
    root.addHandler(handler)
    root.setLevel(logging.INFO)
    expected = tuple(root.handlers)
    try:
        assert manager.upgrade_to_head().status is SchemaStatus.CURRENT
        assert manager.inspect().status is SchemaStatus.CURRENT
        assert tuple(root.handlers) == expected and root.level == logging.INFO
    finally:
        root.removeHandler(handler)
        root.setLevel(previous_level)
    assert capsys.readouterr().out == ""
    other = MigrationManager(Settings(data_dir=tmp_path / "independent"))
    assert other.inspect().status is SchemaStatus.UNINITIALIZED
    assert not other.settings.data_dir.exists()


def test_cooperating_processes_cannot_migrate_concurrently(settings, manager):
    code = """
from alembic import command
from claimiq.core.migrations import MigrationManager
real_upgrade = command.upgrade
def hold(config, revision):
    print('locked', flush=True)
    assert input() == 'resume'
    real_upgrade(config, revision)
command.upgrade = hold
state = MigrationManager().upgrade_to_head()
assert state.current_revision == '0010_coverage_history'
"""
    with subprocess.Popen(
        [sys.executable, "-c", code],
        env={**os.environ, "CLAIMIQ_DATA_DIR": str(settings.data_dir)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as process:
        try:
            assert process.stdout.readline().strip() == "locked"
            with pytest.raises(MigrationError) as error:
                manager.upgrade_to_head()
            assert "locked" in str(error.value.__cause__)
            _, stderr = process.communicate("resume\n", timeout=30)
            assert process.returncode == 0, stderr
        finally:
            if process.poll() is None:
                process.kill()
    assert manager.upgrade_to_head().current_revision == HEAD


def test_migration_commands_are_safe_in_distinct_workspace_threads(tmp_path):
    managers = [
        MigrationManager(Settings(data_dir=tmp_path / label))
        for label in ("first", "second")
    ]
    with ThreadPoolExecutor(max_workers=2) as pool:
        pending = [pool.submit(manager.upgrade_to_head) for manager in managers]
        assert all(
            result.result(timeout=30).current_revision == HEAD for result in pending
        )
    assert all(manager.inspect().status is SchemaStatus.CURRENT for manager in managers)
