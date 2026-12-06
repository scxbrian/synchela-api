"""Add category_budgets table for monthly category spending limits.

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-06
"""

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

UPGRADE = [
    """
    CREATE TABLE category_budgets (
        id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        user_id           uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        ledger_account_id uuid NOT NULL REFERENCES ledger_accounts (id) ON DELETE CASCADE,
        limit_minor       bigint NOT NULL CHECK (limit_minor > 0),
        period            text NOT NULL DEFAULT 'monthly' CHECK (period IN ('monthly')),
        created_at        timestamptz NOT NULL DEFAULT now(),
        updated_at        timestamptz NOT NULL DEFAULT now(),
        UNIQUE (user_id, ledger_account_id, period)
    )
    """,
    "CREATE INDEX category_budgets_user_idx ON category_budgets (user_id, period)",
]

DOWNGRADE = [
    "DROP INDEX category_budgets_user_idx",
    "DROP TABLE category_budgets",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)