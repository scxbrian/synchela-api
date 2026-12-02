"""Add source_provider on transactions and provider_requests quarantine table.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-02
"""

from alembic import op

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

UPGRADE = [
    "ALTER TABLE transactions ADD COLUMN source_provider text",
    "CREATE INDEX transactions_user_occurred_on_idx ON transactions (user_id, occurred_on)",
    """
    CREATE TABLE provider_requests (
        id               uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        user_id          uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        category         text NOT NULL CHECK (category IN ('mobile_money', 'mmf', 'bank')),
        institution_name text NOT NULL,
        notes            text,
        sample_pdf_path  text,
        status           text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'supported', 'purged')),
        created_at       timestamptz NOT NULL DEFAULT now(),
        purged_at        timestamptz
    )
    """,
    "CREATE INDEX provider_requests_status_idx ON provider_requests (status, created_at DESC)",
]

DOWNGRADE = [
    "DROP TABLE provider_requests",
    "DROP INDEX transactions_user_occurred_on_idx",
    "ALTER TABLE transactions DROP COLUMN source_provider",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)