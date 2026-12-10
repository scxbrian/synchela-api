"""Profile photo on users, and a ledger reset that respects the append-only guard.

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-10

`reset_user_ledger` is the only way, besides `purge_user_account`, to remove posted
transactions. It runs with `senti.allow_purge` set for the length of the call, exactly like
the purge, so the append-only triggers keep protecting every other code path.

With p_keep_structure = true it removes only the money: transactions, their entries, the SMS
and statement messages that produced them, and the category audit trail. Wallets, categories,
rules, budgets and the payroll profile stay. With false it also removes all of those; the
caller re-seeds the default categories in the same database transaction.
"""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

# A 256 px JPEG data URL from the web app is roughly 20-60 KB. 200 000 characters leaves room
# without letting the users table carry arbitrary blobs.
UPGRADE = [
    "ALTER TABLE users ADD COLUMN avatar_url text CHECK (avatar_url IS NULL OR length(avatar_url) <= 200000)",
    """
    CREATE OR REPLACE FUNCTION reset_user_ledger(p_user_id uuid, p_keep_structure boolean) RETURNS void
    LANGUAGE plpgsql SECURITY DEFINER AS $$
    BEGIN
        PERFORM set_config('senti.allow_purge', 'on', true);
        DELETE FROM category_audit_log WHERE user_id = p_user_id;
        DELETE FROM source_messages WHERE user_id = p_user_id;
        DELETE FROM entries WHERE user_id = p_user_id;
        DELETE FROM transactions WHERE user_id = p_user_id;
        IF NOT p_keep_structure THEN
            DELETE FROM category_budgets WHERE user_id = p_user_id;
            DELETE FROM categorization_rules WHERE user_id = p_user_id;
            DELETE FROM payroll_profiles WHERE user_id = p_user_id;
            DELETE FROM account_identifiers WHERE user_id = p_user_id;
            DELETE FROM ledger_accounts WHERE user_id = p_user_id;
        END IF;
        PERFORM set_config('senti.allow_purge', '', true);
    END
    $$
    """,
]

DOWNGRADE = [
    "DROP FUNCTION IF EXISTS reset_user_ledger(uuid, boolean)",
    "ALTER TABLE users DROP COLUMN IF EXISTS avatar_url",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
