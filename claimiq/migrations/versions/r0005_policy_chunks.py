"""Add source-backed policy chunk preparation and receipt history."""

from pathlib import Path

from alembic import op
from alembic.util import CommandError

revision = "0005_policy_chunks"
down_revision = "0004_document_extractions"
branch_labels = None
depends_on = None

TABLES = (
    "policy_chunk_generations",
    "policy_chunks",
    "policy_chunk_spans",
    "policy_chunk_receipts",
)


def schema_statements() -> tuple[str, ...]:
    ddl = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
    return tuple(statement.strip() for statement in ddl.split(";") if statement.strip())


def upgrade() -> None:
    for statement in schema_statements():
        op.get_bind().exec_driver_sql(statement)


def downgrade() -> None:
    raise CommandError("Policy chunk history uses a forward-only migration.")
