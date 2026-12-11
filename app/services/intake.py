"""Intake: one received SMS in, ledger entries out.

    parse -> store the message -> work out what it means -> post it, or attach it to the
    transaction another message already created for the same event.

The caller owns the database transaction and commits it. Nothing here commits, so a failure
half-way leaves no half-written ledger (and the database refuses unbalanced ones anyway).
"""

import hashlib
import json
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import text

from app.parsers import Ignored, Parsed, Unrecognised, parse_message
from app.parsers.common import normalise
from app.services.posting import NeedsReview, Plan, build_plan
from app.services.reconcile import sync_provider_from_latest_message

PARSER_VERSION = "2"  # bump when parser behaviour changes, so old messages can be re-read


@dataclass(frozen=True)
class Outcome:
    status: str  # created | merged | conflict | ignored | unrecognised | duplicate | discarded
    transaction_id: UUID | None = None
    message_id: UUID | None = None
    reason: str | None = None


def _json(value: Any) -> str:
    return json.dumps(value, default=lambda o: o.isoformat() if isinstance(o, datetime) else str(o))


def _store_message(db, user_id, sender, body, digest, received_at, status, reason, parsed) -> UUID | None:
    """Returns the new row's id, or None when this exact message was already stored."""
    purge_now = status == "ignored"
    return db.execute(
        text(
            "INSERT INTO source_messages (user_id, sender, body, body_sha256, received_at, parse_status,"
            " parse_reason, parser_version, parsed, purged_at)"
            " VALUES (:u, :s, :b, :h, :at, :st, :r, :v, CAST(:p AS jsonb),"
            " CASE WHEN :purge THEN now() ELSE NULL END)"
            " ON CONFLICT (user_id, body_sha256, received_at) DO NOTHING RETURNING id"
        ),
        {
            "u": user_id,
            "s": sender,
            "b": None if purge_now else body,
            "h": digest,
            "at": received_at,
            "st": status,
            "r": reason,
            "v": PARSER_VERSION,
            "p": _json(asdict(parsed)) if parsed else None,
            "purge": purge_now,
        },
    ).scalar_one_or_none()


def _anchor_balances(db, user_id: UUID, parsed: Parsed) -> None:
    """Every wallet this message states a balance for ends up at the newest stated balance."""
    if parsed.balance_after_minor is not None:
        sync_provider_from_latest_message(db, user_id, parsed.provider)
    for provider in parsed.side_balances or {}:
        sync_provider_from_latest_message(db, user_id, provider)


def _learn_side_balances(db, user_id: UUID, digest: str, received_at: datetime, parsed: Parsed) -> None:
    """Adds `side_balances` to a stored message that lacks them, then anchors those wallets."""
    updated = db.execute(
        text(
            "UPDATE source_messages SET parsed = parsed || jsonb_build_object('side_balances', CAST(:sb AS jsonb))"
            " WHERE user_id = :u AND body_sha256 = :h AND received_at = :at"
            "   AND parse_status = 'parsed' AND jsonb_typeof(parsed->'side_balances') IS DISTINCT FROM 'object'"
            " RETURNING id"
        ),
        {"sb": _json(parsed.side_balances), "u": user_id, "h": digest, "at": received_at},
    ).scalar_one_or_none()
    if updated is not None:
        for provider in parsed.side_balances:
            sync_provider_from_latest_message(db, user_id, provider)


def _flag_for_review(db, message_id: UUID, reason: str) -> None:
    db.execute(
        text(
            "UPDATE source_messages SET parse_status = 'unrecognised', parse_reason = :r, purged_at = NULL"
            " WHERE id = :m"
        ),
        {"r": reason, "m": message_id},
    )


def _link(db, message_id: UUID, transaction_id: UUID) -> None:
    db.execute(
        text("UPDATE source_messages SET transaction_id = :t, body = NULL, purged_at = now() WHERE id = :m"),
        {"t": transaction_id, "m": message_id},
    )


def _existing_totals(db, transaction_id: UUID) -> dict[UUID, int]:
    rows = db.execute(
        text("SELECT ledger_account_id, sum(amount_minor) FROM entries WHERE transaction_id = :t GROUP BY 1"),
        {"t": transaction_id},
    ).all()
    return {account: int(total) for account, total in rows if total != 0}


def _post(db, user_id: UUID, parsed: Parsed, plan: Plan) -> tuple[UUID, bool]:
    """Create the transaction. Returns (id, created). created=False means the reference already
    belonged to a transaction, whose id is returned instead."""
    new_id = db.execute(
        text(
            "INSERT INTO transactions (user_id, occurred_at, kind, title, note, source, external_ref,"
            " counterparty_name, counterparty_ref)"
            " VALUES (:u, :at, :k, :t, :n, 'sms', :ref, :cname, :cref)"
            " ON CONFLICT (user_id, external_ref) WHERE external_ref IS NOT NULL DO NOTHING RETURNING id"
        ),
        {
            "u": user_id,
            "at": parsed.occurred_at,
            "k": plan.kind,
            "t": plan.title,
            "n": plan.note,
            "ref": parsed.reference,
            "cname": parsed.counterparty,
            "cref": parsed.counterparty_ref,
        },
    ).scalar_one_or_none()

    if new_id is None:
        existing = db.execute(
            text("SELECT id FROM transactions WHERE user_id = :u AND external_ref = :r"),
            {"u": user_id, "r": parsed.reference},
        ).scalar_one()
        return existing, False

    db.execute(
        text("INSERT INTO entries (user_id, transaction_id, ledger_account_id, amount_minor) VALUES (:u, :t, :a, :m)"),
        [{"u": user_id, "t": new_id, "a": account, "m": amount} for account, amount in plan.entries],
    )
    return new_id, True


def ingest_sms(db: Any, user_id: UUID, sender: str, body: str, received_at: datetime) -> Outcome:
    """`db` is a SQLAlchemy Session or Connection. `received_at` must carry a timezone."""
    result = parse_message(sender, body, received_at)

    # A one-time code is a secret: it is not even written to the message log.
    if isinstance(result, Ignored) and not result.store_raw:
        return Outcome("discarded", reason=result.reason)

    # Only senders we know are ever kept. A message from anyone else (a friend, family) is not
    # financial data and must never land in the message log, even if a phone is set to forward
    # everything. Like a login code, it is acknowledged and dropped.
    if isinstance(result, Unrecognised) and result.reason == "unknown_sender":
        return Outcome("discarded", reason="unknown_sender")

    digest = hashlib.sha256(normalise(body).encode("utf-8")).hexdigest()
    parsed = result if isinstance(result, Parsed) else None
    status = {Parsed: "parsed", Ignored: "ignored", Unrecognised: "unrecognised"}[type(result)]
    reason = getattr(result, "reason", None)

    message_id = _store_message(db, user_id, sender, body, digest, received_at, status, reason, parsed)
    if message_id is None:
        # The same message again, e.g. a forwarder retry. It may carry a balance the first read
        # missed (an older parser): the stored text is gone by now, so this is the only chance.
        if parsed is not None and parsed.side_balances:
            _learn_side_balances(db, user_id, digest, received_at, parsed)
        return Outcome("duplicate")

    if parsed is None:
        return Outcome(status, message_id=message_id, reason=reason)

    try:
        plan = build_plan(db, user_id, parsed)
    except NeedsReview as review:
        _flag_for_review(db, message_id, review.reason)
        return Outcome("unrecognised", message_id=message_id, reason=review.reason)

    transaction_id, created = _post(db, user_id, parsed, plan)
    if created:
        _link(db, message_id, transaction_id)
        _anchor_balances(db, user_id, parsed)
        return Outcome("created", transaction_id, message_id)

    # Another message already described this event. If it means the same thing, this one is
    # just a second witness. If it means something different, a person must decide: the
    # ledger is append-only, so we never silently rewrite what is already posted.
    if _existing_totals(db, transaction_id) == plan.totals():
        _link(db, message_id, transaction_id)
        _anchor_balances(db, user_id, parsed)
        return Outcome("merged", transaction_id, message_id)

    _flag_for_review(db, message_id, "conflicts_with_existing_transaction")
    return Outcome("conflict", transaction_id, message_id, "conflicts_with_existing_transaction")