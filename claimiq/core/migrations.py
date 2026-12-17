from collections.abc import Iterator
from contextlib import closing, contextmanager
from dataclasses import dataclass
from enum import StrEnum
from functools import cache, cached_property
from io import StringIO
from logging import Filter, LogRecord, getLogger
from threading import Lock, get_ident

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError

from claimiq.core.config import Settings, get_settings
from claimiq.core.database import Database
from claimiq.core.exceptions import IncompatibleSchemaError, MigrationError
from claimiq.core.filesystem import check_sqlite_paths
from claimiq.core.fts import require_fts5
from claimiq.migrations.versions import r0003_evaluation_schema as evaluation_schema
from claimiq.migrations.versions import r0004_document_extractions as extraction_schema
from claimiq.migrations.versions import r0005_policy_chunks as chunk_schema
from claimiq.migrations.versions import r0006_policy_retrieval as retrieval_schema
from claimiq.migrations.versions import r0007_policy_context as context_schema
from claimiq.migrations.versions import r0008_clause_anchors as anchor_schema
from claimiq.migrations.versions import (
    r0009_evaluation_evidence as reimbursement_schema,
)
from claimiq.migrations.versions import r0010_coverage_history as history_schema
from claimiq.migrations.versions.r0001_initial_schema import TABLES, schema_statements

_UPGRADABLE_TABLES = frozenset(TABLES)
# The currency seed is data-only; subsequent stages extend the relational schema.
_SCHEMA_STAGES = (
    evaluation_schema,
    extraction_schema,
    chunk_schema,
    retrieval_schema,
    context_schema,
    anchor_schema,
    reimbursement_schema,
    history_schema,
)
_SCHEMA_LEVEL = {
    "0001_initial_schema": 0,
    "0002_currency_reference": 0,
    **{stage.revision: i for i, stage in enumerate(_SCHEMA_STAGES, start=1)},
}
_FTS_LEVEL = _SCHEMA_LEVEL[retrieval_schema.revision]

# Alembic's environment and operation proxies are module-scoped.
_ALEMBIC_COMMAND_LOCK = Lock()


@cache
def _expected_schema(
    level: int, include_fts: bool
) -> tuple[frozenset[str], frozenset[str]]:
    """Cache only immutable expectations from the installed migration package."""
    expected_tables = _UPGRADABLE_TABLES
    definitions = schema_statements()
    for stage in _SCHEMA_STAGES[:level]:
        expected_tables = expected_tables.union(stage.TABLES)
        stage_definitions = stage.schema_statements()
        if stage is retrieval_schema and not include_fts:
            # Exact evidence replay uses relational records and source anchors.
            stage_definitions = tuple(
                definition
                for definition in stage_definitions
                if not definition.startswith("CREATE VIRTUAL TABLE ")
            )
        definitions += stage_definitions
    if level >= _FTS_LEVEL and include_fts:
        definitions += tuple(retrieval_schema.SHADOW_DDL.values())
    return expected_tables, frozenset(definitions)


class SchemaStatus(StrEnum):
    UNINITIALIZED = "uninitialized"
    OUTDATED = "outdated"
    CURRENT = "current"
    UNVERSIONED = "unversioned"
    UNKNOWN_REVISION = "unknown_revision"
    INVALID_DATABASE = "invalid_database"
    INCOMPATIBLE_SCHEMA = "incompatible_schema"


@dataclass(frozen=True, slots=True)
class SchemaState:
    status: SchemaStatus
    current_revision: str | None
    target_revision: str
    domain_tables: tuple[str, ...] = ()
    virtual_tables: tuple[str, ...] = ()
    shadow_tables: tuple[str, ...] = ()

    @property
    def upgrade_required(self) -> bool:
        return self.status in (SchemaStatus.UNINITIALIZED, SchemaStatus.OUTDATED)


class _MigrationProgressFilter(Filter):
    def __init__(self) -> None:
        super().__init__()
        self._thread = get_ident()

    def filter(self, record: LogRecord) -> bool:
        return get_ident() != self._thread


@contextmanager
def _quiet_migration_progress() -> Iterator[None]:
    logger = getLogger("alembic.runtime.migration")
    progress_filter = _MigrationProgressFilter()
    logger.addFilter(progress_filter)
    try:
        yield
    finally:
        logger.removeFilter(progress_filter)


class MigrationManager:
    """Inspect and explicitly upgrade a configured local SQLite workspace."""

    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings if settings is not None else get_settings()

    @staticmethod
    def _config() -> Config:
        config = Config(stdout=StringIO(), output_buffer=StringIO())
        config.set_main_option("script_location", "claimiq:migrations")
        return config

    @staticmethod
    def _history(config: Config) -> tuple[str, frozenset[str]]:
        scripts = ScriptDirectory.from_config(config)
        head = scripts.get_current_head()
        if head is None:
            raise MigrationError()
        return head, frozenset(item.revision for item in scripts.walk_revisions())

    @cached_property
    def _validation_history(self) -> tuple[str, frozenset[str]]:
        """Reuse the installed revision graph for service operations."""
        return self._history(self._config())

    def get_head_revision(self) -> str:
        try:
            return self._history(self._config())[0]
        except MigrationError:
            raise
        except Exception as exc:
            raise MigrationError() from exc

    @staticmethod
    def _inspect_connection(
        connection: Connection,
        head: str,
        known: frozenset[str],
        *,
        include_fts: bool = True,
    ) -> SchemaState:
        objects = connection.exec_driver_sql(
            "SELECT name, type, sql FROM sqlite_master WHERE name NOT GLOB 'sqlite_*'"
        ).all()
        history_objects = [
            kind for name, kind, _ in objects if name == "alembic_version"
        ]
        if history_objects:
            if history_objects != ["table"]:
                return SchemaState(SchemaStatus.INVALID_DATABASE, None, head)
            columns = (
                connection.exec_driver_sql("PRAGMA table_info('alembic_version')")
                .mappings()
                .all()
            )
            if [(column["name"], column["pk"]) for column in columns] != [
                ("version_num", 1)
            ]:
                return SchemaState(SchemaStatus.INVALID_DATABASE, None, head)
            objects = [row for row in objects if row.name != "alembic_version"]
        current = MigrationContext.configure(connection).get_current_heads()
        if not current:
            status = SchemaStatus.UNVERSIONED if objects else SchemaStatus.UNINITIALIZED
            return SchemaState(status, None, head)
        if len(current) != 1 or not isinstance(current[0], str):
            return SchemaState(SchemaStatus.UNKNOWN_REVISION, None, head)
        revision = current[0]
        if revision not in known:
            return SchemaState(SchemaStatus.UNKNOWN_REVISION, revision, head)
        tables = {name for name, kind, _ in objects if kind == "table"}
        definitions = {ddl for _, kind, ddl in objects if kind in {"table", "index"}}
        level = _SCHEMA_LEVEL.get(revision)
        if level is None:
            return SchemaState(SchemaStatus.INCOMPATIBLE_SCHEMA, revision, head)
        expected_tables, expected_definitions = _expected_schema(level, include_fts)
        virtual_tables = ()
        shadow_tables = ()
        if level >= _FTS_LEVEL:
            if include_fts:
                kinds = dict(
                    connection.exec_driver_sql(
                        "SELECT name,type FROM pragma_table_list"
                        " WHERE schema='main' AND name NOT GLOB 'sqlite_*'"
                    ).all()
                )
                virtual_tables = (retrieval_schema.VIRTUAL,)
                shadow_tables = tuple(sorted(retrieval_schema.SHADOW_DDL))
                if (
                    any(kinds.get(name) != "table" for name in expected_tables)
                    or any(kinds.get(name) != "virtual" for name in virtual_tables)
                    or any(kinds.get(name) != "shadow" for name in shadow_tables)
                ):
                    return SchemaState(SchemaStatus.INCOMPATIBLE_SCHEMA, revision, head)
            else:
                tables = tables - retrieval_schema.INTERNAL_TABLES
        if tables != expected_tables.union(
            virtual_tables, shadow_tables
        ) or not definitions.issuperset(expected_definitions):
            return SchemaState(SchemaStatus.INCOMPATIBLE_SCHEMA, revision, head)
        status = SchemaStatus.CURRENT if revision == head else SchemaStatus.OUTDATED
        return SchemaState(
            status,
            revision,
            head,
            tuple(sorted(expected_tables)),
            virtual_tables,
            shadow_tables,
        )

    def _inspect_readonly(self, head: str, known: frozenset[str]) -> SchemaState:
        check_sqlite_paths(self.settings.database_path)
        try:
            self.settings.database_path.stat()
        except FileNotFoundError:
            return SchemaState(SchemaStatus.UNINITIALIZED, None, head)

        with closing(Database(self.settings, read_only=True)) as database:
            with database.engine.connect() as connection:
                connection.exec_driver_sql("BEGIN")
                return self._inspect_connection(connection, head, known)

    def inspect(self) -> SchemaState:
        """Inspect schema state without opening SQLite in create mode."""
        config = self._config()
        try:
            head, known = self._history(config)
        except Exception as exc:
            raise MigrationError() from exc
        with _quiet_migration_progress():
            try:
                return self._inspect_readonly(head, known)
            except (OSError, SQLAlchemyError):
                return SchemaState(SchemaStatus.INVALID_DATABASE, None, head)

    @staticmethod
    def _require_compatible(state: SchemaState) -> None:
        if not state.upgrade_required and state.status != SchemaStatus.CURRENT:
            raise IncompatibleSchemaError()

    def require_current(
        self, connection: Connection, *, include_fts: bool = True
    ) -> None:
        """Validate the schema in the caller's transaction snapshot."""
        with _quiet_migration_progress():
            head, known = self._validation_history
            if (
                self._inspect_connection(
                    connection, head, known, include_fts=include_fts
                ).status
                is not SchemaStatus.CURRENT
            ):
                raise IncompatibleSchemaError()

    def upgrade_to_head(self) -> SchemaState:
        """Run all pending revisions and verify foreign keys before committing."""
        config = self._config()
        try:
            head, known = self._history(config)
            with _quiet_migration_progress():
                initial = self._inspect_readonly(head, known)
                self._require_compatible(initial)
                if (
                    initial.upgrade_required
                    and _SCHEMA_LEVEL.get(head, -1) >= _FTS_LEVEL
                ):
                    require_fts5()
                with closing(Database(self.settings)) as database:
                    database.initialize()
                    with database.engine.begin() as connection:
                        connection.exec_driver_sql("BEGIN IMMEDIATE")
                        before = self._inspect_connection(connection, head, known)
                        self._require_compatible(before)
                        if before.upgrade_required:
                            config.attributes["connection"] = connection
                            with _ALEMBIC_COMMAND_LOCK:
                                command.upgrade(config, head)
                        after = self._inspect_connection(connection, head, known)
                        if after.status != SchemaStatus.CURRENT:
                            raise RuntimeError(
                                "Migration did not reach the expected head."
                            )
                        if connection.exec_driver_sql(
                            "PRAGMA foreign_key_check"
                        ).first():
                            raise RuntimeError(
                                "Migration found foreign key violations."
                            )
                        return after
        except MigrationError:
            raise
        except Exception as exc:
            raise MigrationError() from exc
