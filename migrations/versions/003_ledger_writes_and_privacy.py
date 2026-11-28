"""Zero-retention SMS privacy, counterparty columns, category reassignment, mobile tokens, and user purge.

Revision ID: 0003
Revises: 0002
Create Date: 2026-11-28
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

UPGRADE = [
    # ------------------------------------------------- 1. Zero-retention SMS bodies
    "ALTER TABLE source_messages ALTER COLUMN body DROP NOT NULL",
    "ALTER TABLE source_messages ADD COLUMN purged_at timestamptz",
    """
    UPDATE source_messages
    SET body = NULL, purged_at = now()
    WHERE parse_status IN ('parsed', 'ignored') AND body IS NOT NULL
    """,
    # ------------------------------------------------- 2. Counterparty metadata on transactions
    "ALTER TABLE transactions ADD COLUMN counterparty_name text",
    "ALTER TABLE transactions ADD COLUMN counterparty_ref text",
    """
    UPDATE transactions t
    SET counterparty_name = m.parsed->>'counterparty',
        counterparty_ref = m.parsed->>'counterparty_ref'
    FROM source_messages m
    WHERE m.transaction_id = t.id
      AND m.parsed IS NOT NULL
      AND (m.parsed ? 'counterparty' OR m.parsed ? 'counterparty_ref')
    """,
    """
    CREATE OR REPLACE FUNCTION transactions_guard_update() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF (NEW.id, NEW.user_id, NEW.occurred_at, NEW.kind, NEW.source, NEW.reversal_of, NEW.created_at)
           IS DISTINCT FROM
           (OLD.id, OLD.user_id, OLD.occurred_at, OLD.kind, OLD.source, OLD.reversal_of, OLD.created_at) THEN
            RAISE EXCEPTION 'posted transactions cannot be changed: post a reversal instead'
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF OLD.external_ref IS NOT NULL AND NEW.external_ref IS DISTINCT FROM OLD.external_ref THEN
            RAISE EXCEPTION 'external_ref is already set and cannot be changed'
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF OLD.counterparty_name IS NOT NULL AND NEW.counterparty_name IS DISTINCT FROM OLD.counterparty_name THEN
            RAISE EXCEPTION 'counterparty_name is already set and cannot be changed'
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF OLD.counterparty_ref IS NOT NULL AND NEW.counterparty_ref IS DISTINCT FROM OLD.counterparty_ref THEN
            RAISE EXCEPTION 'counterparty_ref is already set and cannot be changed'
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN NEW;
    END
    $$
    """,
    # ------------------------------------------------- 3. Category reassignment + audit trail
    """
    CREATE TABLE category_audit_log (
        id             uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        user_id        uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        entry_id       uuid NOT NULL,
        old_account_id uuid NOT NULL,
        new_account_id uuid NOT NULL,
        changed_by     text NOT NULL CHECK (changed_by IN ('user', 'rule')),
        changed_at     timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX category_audit_log_user_idx ON category_audit_log (user_id, changed_at DESC)",
    """
    CREATE OR REPLACE FUNCTION forbid_change() RETURNS trigger
    LANGUAGE plpgsql AS $$
    DECLARE
        old_kind text;
        new_kind text;
    BEGIN
        IF current_setting('senti.allow_purge', true) = 'on' THEN
            RETURN COALESCE(NEW, OLD);
        END IF;

        IF TG_TABLE_NAME = 'entries' AND TG_OP = 'UPDATE' THEN
            IF (NEW.id, NEW.user_id, NEW.transaction_id, NEW.amount_minor)
               IS NOT DISTINCT FROM
               (OLD.id, OLD.user_id, OLD.transaction_id, OLD.amount_minor) THEN
                SELECT kind INTO old_kind FROM ledger_accounts WHERE id = OLD.ledger_account_id;
                SELECT kind INTO new_kind FROM ledger_accounts WHERE id = NEW.ledger_account_id;
                IF old_kind IN ('income', 'expense') AND new_kind IN ('income', 'expense') THEN
                    RETURN NEW;
                END IF;
            END IF;
        END IF;

        RAISE EXCEPTION '% on % is not allowed: the ledger is append-only, post a reversal instead',
            TG_OP, TG_TABLE_NAME USING ERRCODE = 'restrict_violation';
    END
    $$
    """,
    # ------------------------------------------------- 4. Atomic self-service account purge
    """
    CREATE FUNCTION purge_user_account(p_user_id uuid) RETURNS void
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
    # ------------------------------------------------- 5. Mobile token scope
    "ALTER TABLE api_tokens DROP CONSTRAINT api_tokens_scope_check",
    "ALTER TABLE api_tokens ADD CONSTRAINT api_tokens_scope_check CHECK (scope IN ('ingest', 'mobile'))",
    # ------------------------------------------------- 6. Seed standard Kenyan categories
    """
    INSERT INTO ledger_accounts (user_id, name, kind)
    SELECT u.id, c.name, c.kind
    FROM users u
    CROSS JOIN (VALUES
        ('Food & Dining', 'expense'),
        ('Transport & Fuel', 'expense'),
        ('Rent & Housing', 'expense'),
        ('Utilities', 'expense'),
        ('Family & Support', 'expense'),
        ('Health', 'expense'),
        ('Shopping', 'expense'),
        ('Entertainment', 'expense'),
        ('Savings & Investments', 'expense'),
        ('Salary & Income', 'income'),
        ('Side Hustle', 'income')
    ) AS c(name, kind)
    ON CONFLICT (user_id, kind, name) DO NOTHING
    """,
]

DOWNGRADE = [
    "ALTER TABLE api_tokens DROP CONSTRAINT api_tokens_scope_check",
    "DELETE FROM api_tokens WHERE scope NOT IN ('ingest')",
    "ALTER TABLE api_tokens ADD CONSTRAINT api_tokens_scope_check CHECK (scope IN ('ingest'))",
    "DROP FUNCTION purge_user_account(uuid)",
    """
    CREATE OR REPLACE FUNCTION forbid_change() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        RAISE EXCEPTION '% on % is not allowed: the ledger is append-only, post a reversal instead',
            TG_OP, TG_TABLE_NAME USING ERRCODE = 'restrict_violation';
    END
    $$
    """,
    "DROP TABLE category_audit_log",
    """
    CREATE OR REPLACE FUNCTION transactions_guard_update() RETURNS trigger
    LANGUAGE plpgsql AS $$
    BEGIN
        IF (NEW.id, NEW.user_id, NEW.occurred_at, NEW.kind, NEW.source, NEW.reversal_of, NEW.created_at)
           IS DISTINCT FROM
           (OLD.id, OLD.user_id, OLD.occurred_at, OLD.kind, OLD.source, OLD.reversal_of, OLD.created_at) THEN
            RAISE EXCEPTION 'posted transactions cannot be changed: post a reversal instead'
                USING ERRCODE = 'restrict_violation';
        END IF;
        IF OLD.external_ref IS NOT NULL AND NEW.external_ref IS DISTINCT FROM OLD.external_ref THEN
            RAISE EXCEPTION 'external_ref is already set and cannot be changed'
                USING ERRCODE = 'restrict_violation';
        END IF;
        RETURN NEW;
    END
    $$
    """,
    "ALTER TABLE transactions DROP COLUMN counterparty_ref",
    "ALTER TABLE transactions DROP COLUMN counterparty_name",
    "UPDATE source_messages SET body = '' WHERE body IS NULL",
    "ALTER TABLE source_messages DROP COLUMN purged_at",
    "ALTER TABLE source_messages ALTER COLUMN body SET NOT NULL",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)