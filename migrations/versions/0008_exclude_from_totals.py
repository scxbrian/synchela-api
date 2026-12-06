"""Add transactions.exclude_from_totals so a row can be kept out of income/expense totals.

The column was already read by app/services/overview.py and written by
app/services/ledger_writes.py; without it every overview request failed with
UndefinedColumn. NOT NULL with a false default keeps `NOT t.exclude_from_totals`
from going NULL-blind on existing rows.

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-06
"""

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

UPGRADE = [
    "ALTER TABLE transactions ADD COLUMN exclude_from_totals boolean NOT NULL DEFAULT false",
]

DOWNGRADE = [
    "ALTER TABLE transactions DROP COLUMN exclude_from_totals",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
