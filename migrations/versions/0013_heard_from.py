"""Where a person heard about SyncHela, asked once during onboarding.

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-10

The first answer is kept (the API never overwrites it), so attribution stays as it was at
sign-up. `heard_from_detail` holds the free text for "other", or which friend/AI tool.
"""

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

SOURCES = (
    "friend", "tiktok", "instagram", "x", "facebook", "whatsapp",
    "youtube", "google", "app_store", "ai", "other",
)

UPGRADE = [
    "ALTER TABLE users ADD COLUMN heard_from text CHECK (heard_from IN ("
    + ", ".join(f"'{s}'" for s in SOURCES)
    + "))",
    "ALTER TABLE users ADD COLUMN heard_from_detail text CHECK (length(heard_from_detail) <= 120)",
    "CREATE INDEX users_heard_from_idx ON users (heard_from, created_at)",
]

DOWNGRADE = [
    "DROP INDEX IF EXISTS users_heard_from_idx",
    "ALTER TABLE users DROP COLUMN IF EXISTS heard_from_detail",
    "ALTER TABLE users DROP COLUMN IF EXISTS heard_from",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
