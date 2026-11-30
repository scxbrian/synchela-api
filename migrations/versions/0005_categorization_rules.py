"""Per-user auto-categorization rules for recurring payees, tills, and phone numbers.

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-30
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

UPGRADE = [
    """
    CREATE TABLE categorization_rules (
        id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        user_id             uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        match_type          text NOT NULL CHECK (match_type IN ('counterparty_ref', 'merchant_key')),
        match_value         text NOT NULL,
        category_account_id uuid NOT NULL REFERENCES ledger_accounts (id) ON DELETE CASCADE,
        hit_count           int NOT NULL DEFAULT 1,
        created_at          timestamptz NOT NULL DEFAULT now(),
        updated_at          timestamptz NOT NULL DEFAULT now(),
        UNIQUE (user_id, match_type, match_value)
    )
    """,
    "CREATE INDEX categorization_rules_user_idx ON categorization_rules (user_id)",
]

DOWNGRADE = [
    "DROP TABLE categorization_rules",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)