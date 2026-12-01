from alembic import context
from alembic.util import CommandError
from sqlalchemy.engine import Connection

import claimiq.models  # noqa: F401 - register model metadata for Alembic
from claimiq.core.database import Base


def run_migrations() -> None:
    connection = context.config.attributes.get("connection")
    if context.is_offline_mode() or not isinstance(connection, Connection):
        raise CommandError("ClaimIQ migrations require an injected SQLite connection.")
    if (
        connection.dialect.name != "sqlite"
        or not connection.in_transaction()
        or not connection.connection.driver_connection.in_transaction
    ):
        raise CommandError("ClaimIQ migrations require an explicit SQLite transaction.")
    if connection.exec_driver_sql("PRAGMA foreign_keys").scalar_one() != 1:
        raise CommandError(
            "ClaimIQ migrations require SQLite foreign keys to be enabled."
        )

    context.configure(
        connection=connection,
        target_metadata=Base.metadata,
        transactional_ddl=True,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


run_migrations()
