"""Everything the Home screen shows, computed in one pass (see docs/api-contract.md)."""

from datetime import date
from typing import Any
from uuid import UUID

from sqlalchemy import text

from app.core.clock import today_nairobi
from app.services import chart
from app.services.ledger_view import list_transactions
from app.services.periods import Period, parse_month, periods_for_granularity

# Contract "type" values. Money market funds are savings products from the user's point of view.
ACCOUNT_TYPES = {"mpesa": "mpesa", "bank": "bank", "cash": "cash", "savings": "savings", "mmf": "savings"}
SAVINGS_SUBTYPES = {"mmf", "savings"}


def _flows(db: Any, user_id: UUID, period: Period) -> dict[str, int]:
    """Income, expenses, net savings movement, and fees in a period (excluding opening anchors and pass-throughs)."""
    rows = db.execute(
        text(
            "SELECT a.kind, sum(e.amount_minor) FROM entries e"
            " JOIN transactions t ON t.id = e.transaction_id"
            " JOIN ledger_accounts a ON a.id = e.ledger_account_id"
            " WHERE e.user_id = :u AND a.kind IN ('income', 'expense')"
            "   AND NOT t.exclude_from_totals"
            "   AND t.occurred_on BETWEEN :start AND :end GROUP BY a.kind"
        ),
        {"u": user_id, "start": period.start, "end": period.end},
    ).all()
    totals = {kind: int(total) for kind, total in rows}
    income = -totals.get("income", 0)
    expenses = totals.get("expense", 0)

    mmf_net = db.execute(
        text(
            "SELECT COALESCE(sum(e.amount_minor), 0) FROM entries e"
            " JOIN transactions t ON t.id = e.transaction_id"
            " JOIN ledger_accounts a ON a.id = e.ledger_account_id"
            " WHERE e.user_id = :u AND a.kind = 'asset'"
            "   AND lower(COALESCE(a.subtype, '')) IN ('mmf', 'savings')"
            "   AND t.kind <> 'opening'"
            "   AND NOT t.exclude_from_totals"
            "   AND t.occurred_on BETWEEN :start AND :end"
        ),
        {"u": user_id, "start": period.start, "end": period.end},
    ).scalar_one()

    explicit_savings_net = db.execute(
        text(
            "SELECT COALESCE(sum(e.amount_minor), 0) FROM entries e"
            " JOIN transactions t ON t.id = e.transaction_id"
            " JOIN ledger_accounts a ON a.id = e.ledger_account_id"
            " WHERE e.user_id = :u AND t.kind = 'savings'"
            "   AND a.kind = 'asset'"
            "   AND lower(COALESCE(a.subtype, '')) NOT IN ('mmf', 'savings')"
            "   AND NOT t.exclude_from_totals"
            "   AND t.occurred_on BETWEEN :start AND :end"
        ),
        {"u": user_id, "start": period.start, "end": period.end},
    ).scalar_one()

    fees_total = db.execute(
        text(
            "SELECT COALESCE(sum(e.amount_minor), 0) FROM entries e"
            " JOIN transactions t ON t.id = e.transaction_id"
            " JOIN ledger_accounts a ON a.id = e.ledger_account_id"
            " WHERE e.user_id = :u AND a.kind = 'expense'"
            "   AND a.name = :fees_name"
            "   AND NOT t.exclude_from_totals"
            "   AND t.occurred_on BETWEEN :start AND :end"
        ),
        {"u": user_id, "fees_name": chart.FEES, "start": period.start, "end": period.end},
    ).scalar_one()

    saved = int(mmf_net or 0) + int(explicit_savings_net or 0)
    return {
        "income_minor": income,
        "expenses_minor": expenses,
        "saved_minor": saved,
        "fees_minor": int(fees_total or 0),
    }


def _accounts(db: Any, user_id: UUID, today: date) -> tuple[list[dict], int, int]:
    """Balances as of the end of `today` (Nairobi).
    Returns (shown_accounts, liquid_total_minor, saved_total_minor).
    """
    rows = db.execute(
        text(
            "SELECT a.id, a.name, a.subtype, a.kind, a.archived_at IS NOT NULL AS archived,"
            "       COALESCE(sum(e.amount_minor) FILTER (WHERE t.occurred_on <= :today), 0) AS balance"
            " FROM ledger_accounts a"
            " LEFT JOIN entries e ON e.ledger_account_id = a.id"
            " LEFT JOIN transactions t ON t.id = e.transaction_id"
            " WHERE a.user_id = :u AND a.kind IN ('asset', 'liability') GROUP BY a.id"
        ),
        {"u": user_id, "today": today},
    ).all()

    liquid_total = 0
    saved_total = 0
    for r in rows:
        if r.archived:
            continue  # removed by the person (closed, or never theirs): out of the totals too
        bal = int(r.balance)
        sub = (r.subtype or "").lower()
        if r.kind == "liability":
            liquid_total -= abs(bal)
        elif r.kind == "asset":
            if sub in SAVINGS_SUBTYPES:
                saved_total += bal
            else:
                liquid_total += bal

    shown = sorted(
        (
            {
                "id": str(r.id),
                "name": r.name,
                "type": "liability" if r.kind == "liability" else ACCOUNT_TYPES.get((r.subtype or "").lower(), "other"),
                "balance_minor": int(r.balance),
            }
            for r in rows
            if not r.archived
        ),
        key=lambda a: (-a["balance_minor"], a["name"]),
    )
    return shown, liquid_total, saved_total


def build_overview(
    db: Any,
    user_id: UUID,
    today: date | str,
    legacy_today: date | None = None,
    *,
    granularity: str = "month",
    anchor: date | None = None,
    recent: int = 5,
) -> dict:
    # Legacy call shape, still used by callers that only ever ask for one month:
    #   build_overview(db, user_id, "2026-11", today)
    if isinstance(today, str):
        year, month_no = parse_month(today)
        granularity, anchor, today = "month", date(year, month_no, 1), legacy_today or today_nairobi()
    resolved_anchor = anchor or today
    earliest: date | None = None
    if granularity == "all":
        earliest = db.execute(
            text("SELECT MIN(occurred_on) FROM transactions WHERE user_id = :u AND kind <> 'opening'"),
            {"u": user_id},
        ).scalar_one_or_none()

    current, previous = periods_for_granularity(granularity, resolved_anchor, today, earliest=earliest)
    accounts, total_balance, total_saved = _accounts(db, user_id, today)

    has_history = False
    if previous is not None:
        has_history = bool(
            db.execute(
                text("SELECT EXISTS (SELECT 1 FROM transactions WHERE user_id = :u AND occurred_on < :start)"),
                {"u": user_id, "start": current.start},
            ).scalar_one()
        )

    recent_rows, _ = list_transactions(db, user_id, current, limit=recent)
    return {
        "granularity": granularity,
        "anchor_date": resolved_anchor.isoformat(),
        "month": resolved_anchor.strftime("%Y-%m"),
        "period": current.as_json(),
        "previous_period": previous.as_json() if previous else None,
        "total_balance_minor": total_balance,
        "total_saved_minor": total_saved,
        "accounts": accounts,
        "summary": {
            **_flows(db, user_id, current),
            "previous": _flows(db, user_id, previous) if (previous and has_history) else None,
        },
        "recent_transactions": recent_rows,
    }