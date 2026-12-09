"""Index additional exact source anchors without changing finalized chunks."""

from pathlib import Path

from alembic import op
from alembic.util import CommandError

revision = "0008_clause_anchors"
down_revision = "0007_policy_context"
branch_labels = None
depends_on = None
TABLES = ("policy_printed_clause_anchors",)


def schema_statements() -> tuple[str, ...]:
    ddl = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
    return tuple(statement.strip() for statement in ddl.split(";") if statement.strip())


def upgrade() -> None:
    connection = op.get_bind()
    for statement in schema_statements():
        connection.exec_driver_sql(statement)


def downgrade() -> None:
    raise CommandError("Additional printed clause anchors are forward-only.")
