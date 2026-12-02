"""Create the evaluation, snapshot, and reasoning task tables."""

from pathlib import Path

from alembic import op
from alembic.util import CommandError

revision = "0003_evaluation_schema"
down_revision = "0002_currency_reference"
branch_labels = None
depends_on = None

TABLES = ("evaluation_runs", "evaluation_snapshots", "reasoning_tasks")


def schema_statements() -> tuple[str, ...]:
    ddl = (
        Path(__file__)
        .with_name("r0003_evaluation_schema.sql")
        .read_text(encoding="utf-8")
    )
    return tuple(statement.strip() for statement in ddl.split(";") if statement.strip())


def upgrade() -> None:
    for statement in schema_statements():
        op.get_bind().exec_driver_sql(statement)


def downgrade() -> None:
    for table in TABLES:
        if op.get_bind().exec_driver_sql(f"SELECT 1 FROM {table} LIMIT 1").first():
            raise CommandError("Evaluation history must be empty before downgrade.")
    for table in reversed(TABLES):
        op.drop_table(table)
