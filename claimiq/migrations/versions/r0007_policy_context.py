"""Add exact clause keys and resumable refinement windows."""

from pathlib import Path

from alembic import op
from alembic.util import CommandError

revision = "0007_policy_context"
down_revision = "0006_policy_retrieval"
branch_labels = None
depends_on = None
TABLES = ("policy_printed_clause_keys", "policy_refinement_windows")


def schema_statements() -> tuple[str, ...]:
    ddl = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
    return tuple(statement.strip() for statement in ddl.split(";") if statement.strip())


def upgrade() -> None:
    connection = op.get_bind()
    for statement in schema_statements():
        connection.exec_driver_sql(statement)
    connection.exec_driver_sql("""
        INSERT INTO policy_printed_clause_keys(chunk_key, label)
        SELECT row_key, json_extract(metadata_payload, '$.printed_clause.label')
        FROM policy_chunks
        WHERE json_type(metadata_payload, '$.printed_clause.label') = 'text'
    """)


def downgrade() -> None:
    raise CommandError("Policy refinement history uses a forward-only migration.")
