from collections.abc import Iterator
from contextlib import contextmanager

from sqlalchemy import URL, Engine, MetaData, create_engine, event
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from claimiq.core.config import Settings, get_settings
from claimiq.core.filesystem import check_sqlite_paths


class Base(DeclarativeBase):
    """Base class for all ClaimIQ ORM models."""

    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_N_name)s_%(referred_table_name)s",
            "pk": "pk_%(table_name)s",
        }
    )


class Database:
    """Manages ClaimIQ database connections and sessions."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        read_only: bool = False,
    ) -> None:
        self.settings = settings if settings is not None else get_settings()

        path = self.settings.database_path
        database_url = URL.create(
            drivername="sqlite+pysqlite",
            database=path.as_uri() if read_only else str(path),
            query={"mode": "ro", "uri": "true"} if read_only else {},
        )

        self.engine: Engine = create_engine(
            database_url,
            pool_timeout=5.0,
            connect_args={
                "check_same_thread": False,
                "timeout": 5.0,
            },
        )

        try:
            self._configure_sqlite()
            self._session_factory = sessionmaker(
                bind=self.engine,
                autoflush=False,
                expire_on_commit=False,
            )
        except BaseException as exc:
            try:
                self.engine.dispose()
            except Exception:
                exc.add_note("The database engine also failed to close.")
            raise

    def _configure_sqlite(self) -> None:
        """Configure every newly created SQLite connection."""

        @event.listens_for(self.engine, "do_connect")
        def check_connection(dialect, connection_record, cargs, cparams):
            check_sqlite_paths(self.settings.database_path)

        @event.listens_for(self.engine, "connect")
        def configure_connection(
            dbapi_connection,
            connection_record,
        ):
            cursor = dbapi_connection.cursor()

            try:
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=5000")
                cursor.execute("PRAGMA synchronous=FULL")
            finally:
                cursor.close()

    def initialize(self) -> None:
        """Initialize the database and its persistent settings."""

        check_sqlite_paths(self.settings.database_path)
        self.settings.database_dir.mkdir(
            parents=True,
            exist_ok=True,
        )

        with self.engine.connect() as connection:
            journal_mode = connection.exec_driver_sql(
                "PRAGMA journal_mode=WAL"
            ).scalar_one()

            if journal_mode.lower() != "wal":
                raise RuntimeError("Failed to enable SQLite WAL mode")

    @contextmanager
    def session(self) -> Iterator[Session]:
        """Provide a session with explicit transaction management."""

        with self._session_factory() as session:
            yield session

    @contextmanager
    def transaction(self) -> Iterator[Session]:
        """Provide an automatically managed transaction."""

        with self._session_factory.begin() as session:
            yield session

    def close(self) -> None:
        """Dispose of the database connection pool."""

        self.engine.dispose()
