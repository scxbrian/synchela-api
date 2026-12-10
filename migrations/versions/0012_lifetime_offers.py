"""Lifetime ("Forever") is sold only through a limited offer, switched on and off by the owner.

Revision ID: 0012
Revises: 0011
Create Date: 2026-12-10

Each promotion is one row: a label ("Founding member"), a price, a number of spots, and an
optional end time. At most one offer is active at a time. Spots are counted per offer, so a
new promo starts from zero sold. Payments record the offer they were bought under.

Control it from the server with `python -m app.cli lifetime-offer ...`.
"""

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

UPGRADE = [
    """
    CREATE TABLE lifetime_offers (
        id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        label        text NOT NULL CHECK (length(btrim(label)) BETWEEN 1 AND 60),
        price_minor  bigint NOT NULL CHECK (price_minor > 0),
        spots_total  integer NOT NULL CHECK (spots_total > 0),
        starts_at    timestamptz NOT NULL DEFAULT now(),
        ends_at      timestamptz,
        active       boolean NOT NULL DEFAULT true,
        created_at   timestamptz NOT NULL DEFAULT now(),
        stopped_at   timestamptz,
        CHECK (ends_at IS NULL OR ends_at > starts_at)
    )
    """,
    # At most one live offer: starting a new promo stops the previous one first.
    "CREATE UNIQUE INDEX lifetime_offers_one_active ON lifetime_offers (active) WHERE active",
    "ALTER TABLE billing_payments ADD COLUMN offer_id uuid REFERENCES lifetime_offers (id)",
    "CREATE INDEX billing_payments_offer_idx ON billing_payments (offer_id, status) WHERE offer_id IS NOT NULL",
]

DOWNGRADE = [
    "ALTER TABLE billing_payments DROP COLUMN IF EXISTS offer_id",
    "DROP TABLE IF EXISTS lifetime_offers",
]


def upgrade() -> None:
    for statement in UPGRADE:
        op.execute(statement)


def downgrade() -> None:
    for statement in DOWNGRADE:
        op.execute(statement)
