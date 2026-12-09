"""Add payroll_profiles table for Kenya net pay and statutory deductions.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-09
"""

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

UPGRADE = [
    """
    CREATE TABLE payroll_profiles (
        user_id                 uuid PRIMARY KEY REFERENCES users (id) ON DELETE CASCADE,
        gross_minor             bigint NOT NULL CHECK (gross_minor >= 0),
        sacco_minor             bigint NOT NULL DEFAULT 0 CHECK (sacco_minor >= 0),
        loan_minor              bigint NOT NULL DEFAULT 0 CHECK (loan_minor >= 0),
        other_deductions_minor  bigint NOT NULL DEFAULT 0 CHECK (other_deductions_minor >= 0),
        working_days_per_month  integer NOT NULL DEFAULT 22 CHECK (working_days_per_month BETWEEN 1 AND 31),
        hours_per_day           numeric(4,2) NOT NULL DEFAULT 8.00 CHECK (hours_per_day > 0 AND hours_per_day <= 24),
        created_at              timestamptz NOT NULL DEFAULT now(),
        updated_at              timestamptz NOT NULL DEFAULT now()
    )
    """,
]

DOWNGRADE = [
    "DROP TABLE IF EXISTS payroll_profiles",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
