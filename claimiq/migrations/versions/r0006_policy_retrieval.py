"""Add immutable retrieval manifests and the shared SQLite policy index."""

from pathlib import Path

from alembic import op
from alembic.util import CommandError

from claimiq.core.fts import require_fts5

revision = "0006_policy_retrieval"
down_revision = "0005_policy_chunks"
branch_labels = None
depends_on = None

TABLES = (
    "policy_retrieval_manifests",
    "policy_retrieval_manifest_entries",
    "policy_index_catalog",
    "policy_chunk_index_state",
)
VIRTUAL = "policy_fts"
SHADOW_DDL = {
    "policy_fts_data": "CREATE TABLE 'policy_fts_data'"
    "(id INTEGER PRIMARY KEY, block BLOB)",
    "policy_fts_idx": "CREATE TABLE 'policy_fts_idx'"
    "(segid, term, pgno, PRIMARY KEY(segid, term)) WITHOUT ROWID",
    "policy_fts_content": "CREATE TABLE 'policy_fts_content'"
    "(id INTEGER PRIMARY KEY, c0, c1, c2)",
    "policy_fts_docsize": "CREATE TABLE 'policy_fts_docsize'"
    "(id INTEGER PRIMARY KEY, sz BLOB)",
    "policy_fts_config": "CREATE TABLE 'policy_fts_config'"
    "(k PRIMARY KEY, v) WITHOUT ROWID",
}
INTERNAL_TABLES = frozenset({VIRTUAL, *SHADOW_DDL})


def schema_statements() -> tuple[str, ...]:
    ddl = Path(__file__).with_suffix(".sql").read_text(encoding="utf-8")
    return tuple(statement.strip() for statement in ddl.split(";") if statement.strip())


def upgrade() -> None:
    require_fts5()
    connection = op.get_bind()
    for statement in schema_statements():
        connection.exec_driver_sql(statement)
    connection.exec_driver_sql(
        "INSERT INTO policy_index_catalog"
        " (id, epoch, projection_version, healthy, token_key)"
        " VALUES (1, 0, 1, 1, randomblob(32))"
    )


def downgrade() -> None:
    raise CommandError("Policy retrieval history uses a forward-only migration.")
