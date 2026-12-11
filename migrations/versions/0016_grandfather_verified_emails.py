"""Password accounts made before email verification existed count as verified.

Revision ID: 0016
Revises: 0015
Create Date: 2026-12-11

0014 marked only Google/Apple accounts verified, so every older password account started
unverified. The account-claim rule (services/auth.py, _claim_by_verified_email) then removed
the password of any such account the moment its owner signed in with Google, and their
password logins failed from then on with "Email or password is incorrect."

Those accounts were made when there was nothing to verify, so they are treated as verified
from the day they were created. Accounts made after verification shipped are left alone:
for them the claim rule still does its job. A password already removed is not restored
(the hash is gone); its owner signs in with Google or uses "Forgot password?".
"""

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

# The day email verification shipped (0014). Anyone who signed up before it was never asked.
CUTOFF = "2026-12-11T00:00:00+03:00"

UPGRADE = [
    "UPDATE users SET email_verified_at = created_at"
    " WHERE email_verified_at IS NULL AND password_hash IS NOT NULL"
    f" AND created_at < TIMESTAMPTZ '{CUTOFF}'",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    # Nothing to undo safely: we cannot tell these rows from accounts verified by code since.
    pass
