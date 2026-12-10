"""Pro trial at signup, plan interval, statement import counting, stub billing, onboarding.

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-10

- Every new user gets 30 days of Pro, no card: `trial_ends_at` defaults to signup + 30 days,
  which covers both password and Google sign-up without touching either code path. Existing
  users are back-filled from their own `created_at`.
- `plan_interval` records what was bought: weekly, yearly or lifetime.
- `statement_imports` counts successful PDF imports. The Free quota (3 per billing cycle) used
  to count imported *transactions*, which blocked a Free user after three rows.
  A ledger reset does not clear it, so resetting is not a way around the quota.
- `billing_payments` holds checkouts. Until a provider is chosen every row has provider
  'stub'; the real provider fills provider_ref and is the only thing that marks a row paid.
"""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None

UPGRADE = [
    "ALTER TABLE users ALTER COLUMN trial_ends_at SET DEFAULT now() + interval '30 days'",
    "UPDATE users SET trial_ends_at = created_at + interval '30 days' WHERE trial_ends_at IS NULL",
    "ALTER TABLE users ADD COLUMN plan_interval text CHECK (plan_interval IN ('weekly', 'yearly', 'lifetime'))",
    "ALTER TABLE users ADD COLUMN onboarding_goal text"
    " CHECK (onboarding_goal IN ('fees', 'budget', 'salary', 'overview'))",
    "ALTER TABLE users ADD COLUMN onboarding_completed_at timestamptz",
    """
    CREATE TABLE statement_imports (
        id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        user_id     uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        provider    text NOT NULL,
        imported    integer NOT NULL DEFAULT 0,
        created_at  timestamptz NOT NULL DEFAULT now()
    )
    """,
    "CREATE INDEX statement_imports_user_idx ON statement_imports (user_id, created_at DESC)",
    """
    CREATE TABLE billing_payments (
        id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        user_id       uuid NOT NULL REFERENCES users (id) ON DELETE CASCADE,
        plan          text NOT NULL CHECK (plan IN ('weekly', 'yearly', 'lifetime')),
        amount_minor  bigint NOT NULL CHECK (amount_minor > 0),
        status        text NOT NULL DEFAULT 'pending'
                      CHECK (status IN ('pending', 'paid', 'failed', 'cancelled')),
        provider      text NOT NULL DEFAULT 'stub',
        provider_ref  text,
        phone         text,
        created_at    timestamptz NOT NULL DEFAULT now(),
        paid_at       timestamptz,
        UNIQUE (provider, provider_ref)
    )
    """,
    "CREATE INDEX billing_payments_user_idx ON billing_payments (user_id, created_at DESC)",
]

DOWNGRADE = [
    "DROP TABLE IF EXISTS billing_payments",
    "DROP TABLE IF EXISTS statement_imports",
    "ALTER TABLE users DROP COLUMN IF EXISTS onboarding_completed_at",
    "ALTER TABLE users DROP COLUMN IF EXISTS onboarding_goal",
    "ALTER TABLE users DROP COLUMN IF EXISTS plan_interval",
    "ALTER TABLE users ALTER COLUMN trial_ends_at DROP DEFAULT",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
