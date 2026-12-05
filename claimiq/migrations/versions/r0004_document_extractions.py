"""Create managed document extraction history and provenance tables."""

from pathlib import Path

from alembic import op
from alembic.util import CommandError

revision = "0004_document_extractions"
down_revision = "0003_evaluation_schema"
branch_labels = None
depends_on = None

TABLES = (
    "document_extractions",
    "extracted_pages",
    "extracted_segments",
    "structured_extractions",
    "extraction_evidence",
)


def schema_statements() -> tuple[str, ...]:
    ddl = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
    return tuple(statement.strip() for statement in ddl.split(";") if statement.strip())


def upgrade() -> None:
    for statement in schema_statements():
        op.get_bind().exec_driver_sql(statement)


def downgrade() -> None:
    raise CommandError("Document extraction history uses a forward-only migration.")
