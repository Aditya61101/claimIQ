"""Create the 15 Stage 2C tables and their SQLite constraints."""

from pathlib import Path

from alembic import op
from alembic.util import CommandError

revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None

TABLES = (
    "currencies",
    "documents",
    "persons",
    "document_revisions",
    "policies",
    "policy_periods",
    "claims",
    "coverage_pools",
    "policy_versions",
    "claim_documents",
    "claim_settlements",
    "coverage_pool_versions",
    "policy_documents",
    "coverage_transactions",
    "policy_members",
)


def schema_statements() -> tuple[str, ...]:
    ddl = (
        Path(__file__).with_name("r0001_initial_schema.sql").read_text(encoding="utf-8")
    )
    return tuple(statement.strip() for statement in ddl.split(";") if statement.strip())


def upgrade() -> None:
    connection = op.get_bind()
    for statement in schema_statements():
        connection.exec_driver_sql(statement)


def downgrade() -> None:
    """Remove the schema only in development workspaces with no domain data."""
    connection = op.get_bind()
    for table in TABLES:
        if connection.exec_driver_sql(f"SELECT 1 FROM {table} LIMIT 1").first():
            raise CommandError(
                "The development downgrade requires empty domain tables."
            )
    for table in reversed(TABLES):
        op.drop_table(table)
