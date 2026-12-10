"""Email verification: proving the address belongs to the person who typed it.

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-10

`email_verified_at` is set when someone enters the 6-digit code we email them, or signs in
with Google or Apple, which have already checked the address. Accounts that came in through
Google or Apple are marked verified now; password accounts start unverified and are asked.

`email_codes` holds at most one live code per person, stored only as a keyed hash.
"""

from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

UPGRADE = [
    "ALTER TABLE users ADD COLUMN email_verified_at timestamptz",
    "UPDATE users SET email_verified_at = now()"
    " WHERE id IN (SELECT user_id FROM oauth_identities WHERE email IS NOT NULL)",
    """
    CREATE TABLE email_codes (
        user_id     uuid PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
        code_hash   text NOT NULL,
        expires_at  timestamptz NOT NULL,
        attempts    integer NOT NULL DEFAULT 0,
        sent_at     timestamptz NOT NULL DEFAULT now()
    )
    """,
]

DOWNGRADE = [
    "DROP TABLE IF EXISTS email_codes",
    "ALTER TABLE users DROP COLUMN IF EXISTS email_verified_at",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
