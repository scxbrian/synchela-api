"""OAuth identities, optional password for OAuth users, App PIN lock fields, plan tiers & trials.

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-30
"""

from alembic import op

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

UPGRADE = [
    "ALTER TABLE users ALTER COLUMN password_hash DROP NOT NULL",
    "ALTER TABLE users ADD COLUMN plan_tier text NOT NULL DEFAULT 'free' CHECK (plan_tier IN ('free', 'pro'))",
    "ALTER TABLE users ADD COLUMN plan_expires_at timestamptz",
    "ALTER TABLE users ADD COLUMN trial_ends_at timestamptz",
    "ALTER TABLE users ADD COLUMN pin_hash text",
    "ALTER TABLE users ADD COLUMN pin_failed_attempts int NOT NULL DEFAULT 0",
    "ALTER TABLE users ADD COLUMN pin_locked_until timestamptz",
    """
    CREATE TABLE oauth_identities (
        id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        user_id      uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        provider     text NOT NULL CHECK (provider IN ('google', 'apple')),
        provider_sub text NOT NULL,
        email        text,
        created_at   timestamptz NOT NULL DEFAULT now(),
        UNIQUE (provider, provider_sub)
    )
    """,
    "CREATE INDEX oauth_identities_user_idx ON oauth_identities (user_id)",
    """
    CREATE OR REPLACE FUNCTION purge_user_account(p_user_id uuid) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER AS $$
    BEGIN
        PERFORM set_config('senti.allow_purge', 'on', true);
        DELETE FROM category_audit_log WHERE user_id = p_user_id;
        DELETE FROM source_messages WHERE user_id = p_user_id;
        DELETE FROM entries WHERE user_id = p_user_id;
        DELETE FROM transactions WHERE user_id = p_user_id;
        DELETE FROM account_identifiers WHERE user_id = p_user_id;
        DELETE FROM ledger_accounts WHERE user_id = p_user_id;
        DELETE FROM oauth_identities WHERE user_id = p_user_id;
        DELETE FROM sessions WHERE user_id = p_user_id;
        DELETE FROM api_tokens WHERE user_id = p_user_id;
        DELETE FROM users WHERE id = p_user_id;
        PERFORM set_config('senti.allow_purge', '', true);
    END
    $$
    """,
]

DOWNGRADE = [
    """
    CREATE OR REPLACE FUNCTION purge_user_account(p_user_id uuid) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER AS $$
    BEGIN
        PERFORM set_config('senti.allow_purge', 'on', true);
        DELETE FROM category_audit_log WHERE user_id = p_user_id;
        DELETE FROM source_messages WHERE user_id = p_user_id;
        DELETE FROM entries WHERE user_id = p_user_id;
        DELETE FROM transactions WHERE user_id = p_user_id;
        DELETE FROM account_identifiers WHERE user_id = p_user_id;
        DELETE FROM ledger_accounts WHERE user_id = p_user_id;
        DELETE FROM sessions WHERE user_id = p_user_id;
        DELETE FROM api_tokens WHERE user_id = p_user_id;
        DELETE FROM users WHERE id = p_user_id;
        PERFORM set_config('senti.allow_purge', '', true);
    END
    $$
    """,
    "DROP TABLE oauth_identities",
    "ALTER TABLE users DROP COLUMN pin_locked_until",
    "ALTER TABLE users DROP COLUMN pin_failed_attempts",
    "ALTER TABLE users DROP COLUMN pin_hash",
    "ALTER TABLE users DROP COLUMN trial_ends_at",
    "ALTER TABLE users DROP COLUMN plan_expires_at",
    "ALTER TABLE users DROP COLUMN plan_tier",
    "UPDATE users SET password_hash = '' WHERE password_hash IS NULL",
    "ALTER TABLE users ALTER COLUMN password_hash SET NOT NULL",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)