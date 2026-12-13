"""Add durable coverage history review receipts and revision state."""

from pathlib import Path

from alembic import op
from alembic.util import CommandError

revision = "0010_coverage_history"
down_revision = "0009_evaluation_evidence"
branch_labels = None
depends_on = None
TABLES = ("coverage_history_attestations", "coverage_history_revisions")


def schema_statements() -> tuple[str, ...]:
    ddl = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
    return tuple(statement.strip() for statement in ddl.split(";") if statement.strip())


def upgrade() -> None:
    connection = op.get_bind()
    for statement in schema_statements():
        connection.exec_driver_sql(statement)


def downgrade() -> None:
    raise CommandError("Coverage history attestation persistence is forward-only.")
