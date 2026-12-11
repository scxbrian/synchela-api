"""Balance reconciliation: retroactive opening balances, SMS balance anchoring, and mismatch checks."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text

from app.services import chart


@dataclass(frozen=True)
class Mismatch:
    message_id: UUID
    transaction_id: UUID | None
    reference: str | None
    title: str | None
    occurred_at: str
    expected_minor: int
    reported_minor: int
    delta_minor: int
    step_delta_minor: int
    is_root_cause: bool
    reason: str
    fix_hint: str


@dataclass(frozen=True)
class ReconciliationReport:
    provider: str
    account_id: UUID
    opening_transaction_id: UUID | None
    opening_balance_minor: int | None
    checked_messages: int
    mismatches: list[Mismatch]


def _has_opening_transaction(db: Any, user_id: UUID, account_id: UUID) -> bool:
    return bool(
        db.execute(
            text(
                "SELECT EXISTS ("
                "  SELECT 1 FROM transactions t"
                "  JOIN entries e ON e.transaction_id = t.id"
                "  WHERE t.user_id = :u AND t.kind = 'opening' AND e.ledger_account_id = :a"
                ")"
            ),
            {"u": user_id, "a": account_id},
        ).scalar_one()
    )


def _post_opening_balance(
    db: Any,
    user_id: UUID,
    account_id: UUID,
    label: str,
    amount_minor: int,
    at: datetime,
    note: str = "Retroactively inferred from earliest reported SMS balance",
) -> UUID:
    equity_id = chart.get_or_create_account(db, user_id, "Opening Balances", "equity")
    tx_id = db.execute(
        text(
            "INSERT INTO transactions (user_id, occurred_at, kind, title, note, source)"
            " VALUES (:u, :at, 'opening', :title, :note, 'manual')"
            " RETURNING id"
        ),
        {
            "u": user_id,
            "at": at,
            "title": f"{label} balance adjustment",
            "note": note,
        },
    ).scalar_one()
    db.execute(
        text(
            "INSERT INTO entries (user_id, transaction_id, ledger_account_id, amount_minor) VALUES"
            " (:u, :t, :asset, :asset_amt),"
            " (:u, :t, :eq, :eq_amt)"
        ),
        {
            "u": user_id,
            "t": tx_id,
            "asset": account_id,
            "asset_amt": amount_minor,
            "eq": equity_id,
            "eq_amt": -amount_minor,
        },
    )
    return tx_id


def set_account_balance(
    db: Any,
    user_id: UUID,
    account_id: UUID,
    target_balance_minor: int,
    *,
    at: datetime | None = None,
    note: str = "Anchored to user-specified current account balance",
) -> UUID | None:
    """Anchor an asset/liability account to `target_balance_minor` via a balanced adjustment entry."""
    acct = db.execute(
        text(
            "SELECT id, name, kind, archived_at FROM ledger_accounts"
            " WHERE id = :a AND user_id = :u"
        ),
        {"a": account_id, "u": user_id},
    ).one_or_none()
    if acct is None:
        raise LookupError("Account not found.")
    if acct.archived_at is not None:
        raise ValueError("Cannot set balance on an archived account.")
    if acct.kind not in ("asset", "liability"):
        raise ValueError("Only asset and liability accounts can be reconciled.")

    current_balance = int(
        db.execute(
            text(
                "SELECT COALESCE(sum(e.amount_minor), 0) FROM entries e"
                " JOIN transactions t ON t.id = e.transaction_id"
                " WHERE e.user_id = :u AND e.ledger_account_id = :a"
            ),
            {"u": user_id, "a": account_id},
        ).scalar_one()
    )
    delta_needed = int(target_balance_minor) - current_balance
    if delta_needed == 0:
        return None
    anchor_at = at or datetime.now(UTC)
    return _post_opening_balance(
        db,
        user_id,
        account_id,
        acct.name,
        delta_needed,
        anchor_at,
        note=note,
    )


def sync_provider_from_latest_message(db: Any, user_id: UUID, provider: str) -> UUID | None:
    """Anchor `provider`'s ledger balance to the most recent parsed SMS that reported a balance,
    preserving any subsequent ledger transactions recorded after that SMS."""
    if provider not in chart.PROVIDER_ACCOUNTS:
        return None

    # The balance for `provider` is either the message's own (its provider) or one it states
    # for another wallet (side_balances: an M-Shwari transfer reports M-Shwari's balance too).
    latest = db.execute(
        text(
            "SELECT m.id, m.transaction_id, m.received_at,"
            "       COALESCE((m.parsed->>'occurred_at')::timestamptz, m.received_at) AS event_at,"
            "       COALESCE("
            "         CASE WHEN m.parsed->>'provider' = :p THEN (m.parsed->>'balance_after_minor')::bigint END,"
            "         (m.parsed->'side_balances'->>:p)::bigint"
            "       ) AS reported_minor"
            " FROM source_messages m"
            " WHERE m.user_id = :u"
            "   AND m.parse_status = 'parsed'"
            "   AND ((m.parsed->>'provider' = :p AND m.parsed->>'balance_after_minor' IS NOT NULL)"
            "        OR m.parsed->'side_balances'->>:p IS NOT NULL)"
            " ORDER BY COALESCE((m.parsed->>'occurred_at')::timestamptz, m.received_at) DESC,"
            "          m.received_at DESC, m.created_at DESC"
            " LIMIT 1"
        ),
        {"u": user_id, "p": provider},
    ).one_or_none()
    if latest is None or latest.reported_minor is None:
        return None

    account_id = chart.provider_account(db, user_id, provider)

    if latest.transaction_id is not None:
        tx_meta = db.execute(
            text("SELECT occurred_at, created_at FROM transactions WHERE id = :t"),
            {"t": latest.transaction_id},
        ).one_or_none()
    else:
        tx_meta = None

    if tx_meta is not None:
        ledger_at_msg = int(
            db.execute(
                text(
                    "SELECT COALESCE(sum(e.amount_minor), 0) FROM entries e"
                    " JOIN transactions t ON t.id = e.transaction_id"
                    " WHERE e.user_id = :u AND e.ledger_account_id = :a"
                    "   AND (t.occurred_at < :occ"
                    "        OR (t.occurred_at = :occ AND t.created_at <= :cre))"
                ),
                {"u": user_id, "a": account_id, "occ": tx_meta.occurred_at, "cre": tx_meta.created_at},
            ).scalar_one()
        )
        anchor_at = tx_meta.occurred_at - timedelta(microseconds=1)
    else:
        ledger_at_msg = int(
            db.execute(
                text(
                    "SELECT COALESCE(sum(e.amount_minor), 0) FROM entries e"
                    " JOIN transactions t ON t.id = e.transaction_id"
                    " WHERE e.user_id = :u AND e.ledger_account_id = :a"
                    "   AND t.occurred_at <= :ev"
                ),
                {"u": user_id, "a": account_id, "ev": latest.event_at},
            ).scalar_one()
        )
        anchor_at = latest.event_at - timedelta(microseconds=1)

    delta_needed = int(latest.reported_minor) - ledger_at_msg
    if delta_needed == 0:
        return None

    return _post_opening_balance(
        db,
        user_id,
        account_id,
        chart.provider_name(provider),
        delta_needed,
        anchor_at,
        note="Anchored from reported SMS balance",
    )


def sync_all_from_latest_messages(db: Any, user_id: UUID) -> dict[str, UUID]:
    """Sync every provider that has at least one parsed SMS reporting `balance_after_minor`."""
    providers = db.execute(
        text(
            "SELECT DISTINCT parsed->>'provider' FROM source_messages"
            " WHERE user_id = :u AND parse_status = 'parsed'"
            "   AND parsed ? 'balance_after_minor'"
            "   AND parsed->>'balance_after_minor' IS NOT NULL"
            " UNION"
            " SELECT DISTINCT jsonb_object_keys(parsed->'side_balances') FROM source_messages"
            " WHERE user_id = :u AND parse_status = 'parsed'"
            "   AND jsonb_typeof(parsed->'side_balances') = 'object'"
        ),
        {"u": user_id},
    ).scalars().all()
    anchored: dict[str, UUID] = {}
    for p in providers:
        if p:
            tx_id = sync_provider_from_latest_message(db, user_id, p)
            if tx_id is not None:
                anchored[p] = tx_id
    return anchored


def _diagnose_mismatch(
    provider: str,
    *,
    is_first_check: bool,
    step_delta_minor: int,
    delta_minor: int,
) -> tuple[bool, str, str]:
    """Return (is_root_cause, reason, fix_hint) for a running balance discrepancy."""
    if step_delta_minor == 0:
        return (
            False,
            "Carried forward from an earlier balance gap",
            "This transaction itself matched; fixing the earlier root-cause gap resolves it.",
        )

    abs_step = abs(step_delta_minor)
    if is_first_check:
        return (
            True,
            "Missing opening balance before your first synced message",
            "Sync to the reported balance or import your earlier PDF statement.",
        )

    if provider == "ziidi" and abs_step <= 5000:
        return (
            True,
            "Unlogged Ziidi MMF daily interest / yield accrual",
            "Sync balance to record the accrued interest, or import your Ziidi statement.",
        )

    if abs_step <= 500:
        return (
            True,
            "Small rounding or unparsed tariff/Fuliza fee difference",
            "Tap Sync balance to post a minor adjustment entry.",
        )

    return (
        True,
        "Missed SMS or unrecorded transfer/fee before this entry",
        "Import your PDF statement to fill the missing transaction, or tap Sync balance.",
    )


def reconcile_provider(db: Any, user_id: UUID, provider: str, *, apply_opening: bool = True) -> ReconciliationReport:
    """Reconcile a provider asset account against reported balances in parsed SMS messages."""
    account_id = chart.provider_account(db, user_id, provider)

    rows = db.execute(
        text(
            "SELECT m.id AS message_id, m.transaction_id, m.received_at,"
            "       m.parsed->>'kind' AS kind,"
            "       m.parsed->>'reference' AS reference,"
            "       m.parsed->>'occurred_at' AS occurred_at,"
            "       (m.parsed->>'balance_after_minor')::bigint AS reported_minor,"
            "       COALESCE(("
            "         SELECT sum(e.amount_minor) FROM entries e"
            "         WHERE e.transaction_id = m.transaction_id AND e.ledger_account_id = :a"
            "       ), 0) AS tx_delta_minor"
            " FROM source_messages m"
            " WHERE m.user_id = :u"
            "   AND m.parse_status = 'parsed'"
            "   AND m.parsed->>'provider' = :p"
            "   AND m.parsed ? 'balance_after_minor'"
            "   AND m.parsed->>'balance_after_minor' IS NOT NULL"
            " ORDER BY COALESCE((m.parsed->>'occurred_at')::timestamptz, m.received_at) ASC,"
            "          m.received_at ASC, m.created_at ASC"
        ),
        {"u": user_id, "p": provider, "a": account_id},
    ).all()

    opening_tx_id: UUID | None = None
    opening_balance_minor: int | None = None

    if rows and apply_opening and not _has_opening_transaction(db, user_id, account_id):
        first = rows[0]
        reported_first = int(first.reported_minor)
        tx_delta_first = int(first.tx_delta_minor)
        prior_ledger_balance = int(
            db.execute(
                text(
                    "SELECT COALESCE(sum(e.amount_minor), 0) FROM entries e"
                    " JOIN transactions t ON t.id = e.transaction_id"
                    " WHERE e.user_id = :u AND e.ledger_account_id = :a"
                    "   AND t.occurred_at < COALESCE((:occ)::timestamptz, :rec)"
                ),
                {"u": user_id, "a": account_id, "occ": first.occurred_at, "rec": first.received_at},
            ).scalar_one()
        )
        implied_before = reported_first - tx_delta_first
        delta_needed = implied_before - prior_ledger_balance
        if delta_needed != 0:
            opening_at = first.received_at - timedelta(seconds=1)
            opening_tx_id = _post_opening_balance(
                db, user_id, account_id, chart.provider_name(provider), delta_needed, opening_at
            )
            opening_balance_minor = delta_needed

    # Walk ALL ledger transactions chronologically (including 'opening' balance adjustments)
    # so adjustments dated at a specific point in time resolve discrepancies from that point onward.
    tx_rows = db.execute(
        text(
            "SELECT t.id AS tx_id, t.kind, t.title, t.occurred_at, COALESCE(sum(e.amount_minor), 0) AS delta"
            " FROM transactions t"
            " JOIN entries e ON e.transaction_id = t.id"
            " WHERE t.user_id = :u AND e.ledger_account_id = :a"
            " GROUP BY t.id, t.kind, t.title, t.occurred_at, t.created_at"
            " ORDER BY t.occurred_at ASC, t.created_at ASC, t.id ASC"
        ),
        {"u": user_id, "a": account_id},
    ).all()

    latest_anchor_at: datetime | None = None
    for r in tx_rows:
        if r.kind == "opening" and (latest_anchor_at is None or r.occurred_at > latest_anchor_at):
            latest_anchor_at = r.occurred_at

    msg_by_tx: dict[UUID, Any] = {}
    for r in rows:
        if r.transaction_id is not None and r.transaction_id not in msg_by_tx:
            msg_by_tx[r.transaction_id] = r

    running_balance = 0
    checked = 0
    prev_delta = 0
    mismatches: list[Mismatch] = []

    for r in tx_rows:
        running_balance += int(r.delta)
        if r.kind == "opening":
            prev_delta = 0
            continue

        msg = msg_by_tx.get(r.tx_id)
        if msg is not None and msg.reported_minor is not None:
            checked += 1
            reported = int(msg.reported_minor)
            delta = reported - running_balance
            step_delta = delta - prev_delta
            prev_delta = delta

            # Ignore historical pre-anchor entries once the user has explicitly anchored at a later point
            if latest_anchor_at is not None and r.occurred_at <= latest_anchor_at:
                continue

            if delta != 0:
                is_root, reason, fix_hint = _diagnose_mismatch(
                    provider,
                    is_first_check=(checked == 1),
                    step_delta_minor=step_delta,
                    delta_minor=delta,
                )
                mismatches.append(
                    Mismatch(
                        message_id=msg.message_id,
                        transaction_id=r.tx_id,
                        reference=msg.reference,
                        title=r.title,
                        occurred_at=msg.occurred_at or msg.received_at.isoformat(),
                        expected_minor=running_balance,
                        reported_minor=reported,
                        delta_minor=delta,
                        step_delta_minor=step_delta,
                        is_root_cause=is_root,
                        reason=reason,
                        fix_hint=fix_hint,
                    )
                )

    return ReconciliationReport(
        provider=provider,
        account_id=account_id,
        opening_transaction_id=opening_tx_id,
        opening_balance_minor=opening_balance_minor,
        checked_messages=checked,
        mismatches=mismatches,
    )