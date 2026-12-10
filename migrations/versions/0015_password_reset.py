"""Forgot password: a 6-digit code emailed to the account's address.

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-11

Kept apart from email_codes so asking for a reset never cancels a pending verification code
(or the other way round). At most one live code per person, stored only as a keyed hash.
"""

from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

UPGRADE = [
    """
    CREATE TABLE password_reset_codes (
        user_id     uuid PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
        code_hash   text NOT NULL,
        expires_at  timestamptz NOT NULL,
        attempts    integer NOT NULL DEFAULT 0,
        sent_at     timestamptz NOT NULL DEFAULT now()
    )
    """,
]

DOWNGRADE = ["DROP TABLE IF EXISTS password_reset_codes"]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
