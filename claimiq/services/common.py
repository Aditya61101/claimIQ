import sqlite3
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy.exc import (
    IntegrityError,
    OperationalError,
    SQLAlchemyError,
    TimeoutError,
)
from sqlalchemy.orm import Session

from claimiq.core.database import Base, Database
from claimiq.core.exceptions import ClaimIQError, ErrorCode
from claimiq.core.filesystem import check_sqlite_paths
from claimiq.core.migrations import MigrationManager
from claimiq.models import Currency


class DomainError(ClaimIQError):
    """A domain or persistence failure with a stable public code."""

    def __init__(self, code: ErrorCode, diagnostic: str | None = None) -> None:
        self.code = code
        super().__init__(diagnostic or self.public_message)

    def __str__(self) -> str:
        return self.public_message


class ReimbursementValidationError(DomainError):
    """Correctable input failure; the MCP adapter renders safe diagnostics."""

    def __init__(self, problem: Exception, *, prefix: str) -> None:
        super().__init__(ErrorCode.DOMAIN_INVALID)
        self.problem = problem
        self.prefix = prefix


def invalid(diagnostic: str) -> DomainError:
    return DomainError(ErrorCode.DOMAIN_INVALID, diagnostic)


def conflict(diagnostic: str) -> DomainError:
    return DomainError(ErrorCode.DOMAIN_CONFLICT, diagnostic)


def now() -> datetime:
    return datetime.now(UTC)


def require[T: Base](session: Session, model: type[T], key: UUID | str) -> T:
    record = session.get(model, key)
    if record is None:
        raise DomainError(ErrorCode.NOT_FOUND)
    return record


def currency(session: Session, code: str, *, active: bool = True) -> Currency:
    record = require(session, Currency, code)
    if active and not record.is_active:
        raise invalid("The currency is inactive.")
    return record


def insert[T: Base](session: Session, row: T) -> T:
    session.add(row)
    session.flush()
    return row


class ServiceContext:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.migrations = MigrationManager(database.settings)

    @contextmanager
    def operation(
        self, *, write: bool = False, include_fts: bool = True
    ) -> Iterator[Session]:
        """Start SQLite's transaction before reading schema or checking invariants."""
        try:
            with self._transaction(write=write, include_fts=include_fts) as session:
                yield session
        except IntegrityError as exc:
            name = getattr(exc.orig, "sqlite_errorname", "")
            if name in {"SQLITE_CONSTRAINT_UNIQUE", "SQLITE_CONSTRAINT_PRIMARYKEY"}:
                raise conflict("A unique record already exists.") from exc
            raise invalid("A database integrity rule rejected the operation.") from exc
        except OperationalError as exc:
            code = getattr(exc.orig, "sqlite_errorcode", 0) & 0xFF
            if code in {sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED}:
                raise DomainError(ErrorCode.DATABASE_BUSY) from exc
            raise DomainError(ErrorCode.PERSISTENCE_ERROR) from exc
        except TimeoutError as exc:
            raise DomainError(ErrorCode.DATABASE_BUSY) from exc
        except SQLAlchemyError as exc:
            raise DomainError(ErrorCode.PERSISTENCE_ERROR) from exc
        except OverflowError as exc:
            raise DomainError(ErrorCode.AMOUNT_OUT_OF_RANGE) from exc

    @contextmanager
    def _transaction(self, *, write: bool, include_fts: bool) -> Iterator[Session]:
        resources = ExitStack()
        try:
            try:
                check_sqlite_paths(self.database.settings.database_path)
            except OSError as exc:
                raise DomainError(ErrorCode.PERSISTENCE_ERROR) from exc
            session = resources.enter_context(self.database.session())
            connection = session.connection()
            connection.exec_driver_sql("BEGIN IMMEDIATE" if write else "BEGIN")
            self.migrations.require_current(connection, include_fts=include_fts)
            yield session
            if write:
                session.commit()
        except BaseException as original:
            try:
                # Closing the session also rolls back any remaining transaction.
                resources.close()
            except BaseException:
                original.add_note("Database session cleanup could not be confirmed.")
            raise
        else:
            resources.close()
