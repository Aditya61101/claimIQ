"""Seed the bundled September 2026 currency reference snapshot."""

import json
from importlib.resources import files

import sqlalchemy as sa
from alembic import op
from alembic.util import CommandError

revision = "0002_currency_reference"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None

_DATASET = "iso4217_2026_09_17.json"


def upgrade() -> None:
    resource = files("claimiq.reference_data").joinpath(_DATASET)
    rows = json.loads(resource.read_text(encoding="utf-8"))["currencies"]
    table = sa.table(
        "currencies",
        sa.column("code", sa.CHAR(3)),
        sa.column("name", sa.String(100)),
        sa.column("minor_unit", sa.SmallInteger()),
        sa.column("is_active", sa.Boolean()),
    )
    connection = op.get_bind()
    existing = dict(
        connection.execute(sa.select(table.c.code, table.c.minor_unit)).all()
    )
    pending = []
    for row in rows:
        code = row["code"]
        if code in existing:
            if existing[code] != row["minor_unit"]:
                raise CommandError(
                    "The snapshot conflicts with existing currency precision."
                )
        else:
            pending.append({**row, "is_active": True})
    if pending:
        op.bulk_insert(table, pending)


def downgrade() -> None:
    # A matching reference may predate this revision or now have business references.
    raise CommandError("The currency reference revision is forward-only.")
