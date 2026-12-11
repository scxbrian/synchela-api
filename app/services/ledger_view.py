"""Reading the ledger back as the screens want to see it.

The ledger stores balanced entries; people think in "spent X on Y from Z". `describe` turns
one into the other. It is a pure function so every case can be tested without a database.
"""

from dataclasses import dataclass
from typing import Any
from uuid import UUID

from sqlalchemy import text

from app.services import chart
from app.services.periods import Period

HOLDING_KINDS = ("asset", "liability")  # where money sits


@dataclass(frozen=True)
class Entry:
    account_id: UUID | None
    account_name: str
    account_kind: str
    amount_minor: int


def _ref(entry: Entry | None) -> dict | None:
    if entry is None:
        return None
    return {"id": str(entry.account_id) if entry.account_id else None, "name": entry.account_name}


def describe(kind: str, entries: list[Entry]) -> dict[str, Any]:
    """amount_minor/fee_minor/category/account/to_account for one transaction.

    amount_minor is a magnitude (never negative); the kind says which way it went.
    For an expense it is the total that left the account, fee included, and fee_minor shows
    how much of that was the fee. Reversals are not produced yet and are not handled here.
    """
    holdings = [e for e in entries if e.account_kind in HOLDING_KINDS]
    spending = [e for e in entries if e.account_kind == "expense"]
    earning = [e for e in entries if e.account_kind == "income"]
    unknown = Entry(None, "Unknown account", "asset", 0)

    fee = 0
    category: str | None = None
    to_account: Entry | None = None

    if kind == "transfer" and holdings:
        account = min(holdings, key=lambda e: e.amount_minor)  # the one that lost money
        to_account = max(holdings, key=lambda e: e.amount_minor)  # the one that gained it
        amount = to_account.amount_minor
    elif kind == "expense" and holdings and spending:
        account = min(holdings, key=lambda e: e.amount_minor)
        amount = sum(e.amount_minor for e in spending)
        fee = sum(e.amount_minor for e in spending if e.account_name == chart.FEES)
        main = [e for e in spending if e.account_name != chart.FEES] or spending
        category = max(main, key=lambda e: e.amount_minor).account_name
    elif kind == "income" and holdings and earning:
        account = max(holdings, key=lambda e: e.amount_minor)
        amount = -sum(e.amount_minor for e in earning)
        category = min(earning, key=lambda e: e.amount_minor).account_name
    elif holdings:  # opening balances and adjustments
        account = max(holdings, key=lambda e: abs(e.amount_minor))
        amount = abs(account.amount_minor)
    else:
        account, amount = unknown, 0

    return {
        "amount_minor": amount,
        "fee_minor": fee,
        "category": category,
        "account": _ref(account),
        "to_account": _ref(to_account),
    }


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _filters(
    user_id: UUID,
    period: Period | None,
    kind: str | None,
    account: UUID | None,
    category: str | None,
    q: str | None,
    *,
    all_time: bool = False,
) -> tuple[str, dict]:
    where = ["t.user_id = :u", "t.kind <> 'opening'"]
    params: dict[str, Any] = {"u": user_id}
    if not all_time and period is not None:
        where.append("t.occurred_on BETWEEN :start AND :end")
        params["start"] = period.start
        params["end"] = period.end
    if kind:
        where.append("t.kind = :kind")
        params["kind"] = kind
    if account:
        where.append("EXISTS (SELECT 1 FROM entries e WHERE e.transaction_id = t.id AND e.ledger_account_id = :account)")
        params["account"] = account
    if category:
        where.append(
            "EXISTS (SELECT 1 FROM entries e JOIN ledger_accounts a ON a.id = e.ledger_account_id"
            " WHERE e.transaction_id = t.id AND a.name = :category AND a.kind IN ('expense', 'income'))"
        )
        params["category"] = category
    if q:
        where.append(
            "(t.title ILIKE :q ESCAPE '\\'"
            " OR t.note ILIKE :q ESCAPE '\\'"
            " OR COALESCE(t.counterparty_name, '') ILIKE :q ESCAPE '\\'"
            " OR EXISTS ("
            "   SELECT 1 FROM entries e JOIN ledger_accounts a ON a.id = e.ledger_account_id"
            "   WHERE e.transaction_id = t.id AND a.kind IN ('expense', 'income')"
            "     AND a.name ILIKE :q ESCAPE '\\'"
            " ))"
        )
        params["q"] = f"%{_escape_like(q)}%"
    return " AND ".join(where), params


def summarize_transactions(
    db: Any,
    user_id: UUID,
    period: Period | None,
    *,
    kind: str | None = None,
    account: UUID | None = None,
    category: str | None = None,
    q: str | None = None,
    all_time: bool = False,
) -> dict[str, Any]:
    """Lifetime or scoped totals for a search query / category filter."""
    where, params = _filters(user_id, period, kind, account, category, q, all_time=all_time)

    head_stats = db.execute(
        text(
            f"SELECT COUNT(*) AS tx_count, MIN(t.occurred_on) AS first_seen, MAX(t.occurred_on) AS last_seen"
            f" FROM transactions t WHERE {where}"
        ),
        params,
    ).one()

    flow_stats = db.execute(
        text(
            "SELECT"
            "  COALESCE(SUM(e.amount_minor) FILTER (WHERE a.kind = 'expense'), 0) AS spent_minor,"
            "  COALESCE(-SUM(e.amount_minor) FILTER (WHERE a.kind = 'income'), 0) AS received_minor,"
            "  COALESCE(SUM(e.amount_minor) FILTER (WHERE a.kind = 'expense' AND a.name = :fees_name), 0) AS fees_minor,"
            "  COALESCE(SUM(e.amount_minor) FILTER (WHERE t.kind = 'transfer' AND a.kind IN ('asset', 'liability') AND e.amount_minor > 0), 0) AS transfer_minor"
            " FROM transactions t"
            " JOIN entries e ON e.transaction_id = t.id"
            " JOIN ledger_accounts a ON a.id = e.ledger_account_id"
            f" WHERE {where}"
        ),
        {**params, "fees_name": chart.FEES},
    ).one()

    return {
        "tx_count": int(head_stats.tx_count or 0),
        "spent_minor": int(flow_stats.spent_minor or 0),
        "received_minor": int(flow_stats.received_minor or 0),
        "fees_minor": int(flow_stats.fees_minor or 0),
        "transfer_minor": int(flow_stats.transfer_minor or 0),
        "first_seen": head_stats.first_seen.isoformat() if head_stats.first_seen else None,
        "last_seen": head_stats.last_seen.isoformat() if head_stats.last_seen else None,
    }


def list_transactions(
    db: Any,
    user_id: UUID,
    period: Period | None,
    *,
    kind: str | None = None,
    account: UUID | None = None,
    category: str | None = None,
    q: str | None = None,
    all_time: bool = False,
    limit: int = 100,
    offset: int = 0,
) -> tuple[list[dict], int]:
    """(rows, total matching). Newest first. Only fixed SQL fragments are ever concatenated;
    every value the caller supplies travels as a bound parameter."""
    where, params = _filters(user_id, period, kind, account, category, q, all_time=all_time)

    total = db.execute(text(f"SELECT count(*) FROM transactions t WHERE {where}"), params).scalar_one()
    heads = db.execute(
        text(
            "SELECT t.id, t.occurred_on, t.occurred_at, t.kind, t.title, t.source FROM transactions t"
            f" WHERE {where} ORDER BY t.occurred_at DESC, t.created_at DESC, t.id DESC"
            " LIMIT :limit OFFSET :offset"
        ),
        {**params, "limit": limit, "offset": offset},
    ).all()
    if not heads:
        return [], total

    entries_by_tx: dict[UUID, list[Entry]] = {}
    for row in db.execute(
        text(
            "SELECT e.transaction_id, a.id, a.name, a.kind, e.amount_minor FROM entries e"
            " JOIN ledger_accounts a ON a.id = e.ledger_account_id WHERE e.transaction_id = ANY(:ids)"
        ),
        {"ids": [h.id for h in heads]},
    ):
        entries_by_tx.setdefault(row.transaction_id, []).append(Entry(row.id, row.name, row.kind, int(row.amount_minor)))

    rows = [
        {
            "id": str(h.id),
            "occurred_on": h.occurred_on.isoformat(),
            # The exact moment, so a client can keep a day's entries in time order.
            "occurred_at": h.occurred_at.isoformat() if h.occurred_at else None,
            "kind": h.kind,
            "title": h.title,
            **describe(h.kind, entries_by_tx.get(h.id, [])),
            "source": h.source,
        }
        for h in heads
    ]
    return rows, total

def get_transaction_detail(db: Any, user_id: UUID, transaction_id: UUID) -> dict[str, Any] | None:
    """Full single-transaction record for the dedicated #tx/<id> screen."""
    head = db.execute(
        text(
            "SELECT id, occurred_on, occurred_at, kind, title, note, source,"
            " source_provider, external_ref, counterparty_name, counterparty_ref"
            " FROM transactions"
            " WHERE id = :tid AND user_id = :u"
        ),
        {"tid": transaction_id, "u": user_id},
    ).one_or_none()
    if head is None:
        return None

    entries = [
        Entry(row.id, row.name, row.kind, int(row.amount_minor))
        for row in db.execute(
            text(
                "SELECT a.id, a.name, a.kind, e.amount_minor FROM entries e"
                " JOIN ledger_accounts a ON a.id = e.ledger_account_id"
                " WHERE e.transaction_id = :tid"
            ),
            {"tid": transaction_id},
        )
    ]
    desc = describe(head.kind, entries)

    # Compute running balance of the primary holding account right after this transaction
    balance_after_minor: int | None = None
    primary_acct_id = desc.get("account", {}).get("id") if desc.get("account") else None
    if primary_acct_id:
        bal = db.execute(
            text(
                "SELECT COALESCE(SUM(e.amount_minor), 0)"
                " FROM entries e"
                " JOIN transactions t ON t.id = e.transaction_id"
                " WHERE e.user_id = :u"
                "   AND e.ledger_account_id = :aid"
                "   AND (t.occurred_at < :occ_at OR (t.occurred_at = :occ_at AND t.id <= :tid))"
            ),
            {
                "u": user_id,
                "aid": UUID(primary_acct_id),
                "occ_at": head.occurred_at,
                "tid": head.id,
            },
        ).scalar_one_or_none()
        if bal is not None:
            balance_after_minor = int(bal)

    return {
        "id": str(head.id),
        "occurred_on": head.occurred_on.isoformat(),
        "occurred_at": head.occurred_at.isoformat() if head.occurred_at else None,
        "kind": head.kind,
        "title": head.title,
        "note": head.note,
        "source": head.source,
        "source_provider": head.source_provider,
        "external_ref": head.external_ref,
        "counterparty_name": head.counterparty_name,
        "counterparty_ref": head.counterparty_ref,
        "balance_after_minor": balance_after_minor,
        **desc,
    }

def get_insights_breakdown(
    db: Any,
    user_id: UUID,
    period: Period | None,
    *,
    all_time: bool = False,
) -> dict[str, Any]:
    """Server-side breakdown of spending by category, wallet, M-Pesa channel, and counterparty."""
    where = ["t.user_id = :u", "t.kind <> 'opening'"]
    params: dict[str, Any] = {"u": user_id, "fees_name": chart.FEES}
    if not all_time and period is not None:
        where.append("t.occurred_on BETWEEN :start AND :end")
        params["start"] = period.start
        params["end"] = period.end
    where_sql = " AND ".join(where)

    # 1. Category breakdown (expenses excluding Fees)
    cat_rows = db.execute(
        text(
            "SELECT a.name AS name, COALESCE(SUM(e.amount_minor), 0) AS minor, COUNT(DISTINCT t.id) AS tx_count"
            " FROM transactions t"
            " JOIN entries e ON e.transaction_id = t.id"
            " JOIN ledger_accounts a ON a.id = e.ledger_account_id"
            f" WHERE {where_sql} AND t.kind = 'expense' AND a.kind = 'expense' AND a.name <> :fees_name"
            " GROUP BY a.name ORDER BY minor DESC"
        ),
        params,
    ).all()

    # 2. Wallet outflow breakdown (all expense outflows including fees)
    wallet_rows = db.execute(
        text(
            "SELECT a.name AS name, COALESCE(SUM(-e.amount_minor), 0) AS minor, COUNT(DISTINCT t.id) AS tx_count"
            " FROM transactions t"
            " JOIN entries e ON e.transaction_id = t.id"
            " JOIN ledger_accounts a ON a.id = e.ledger_account_id"
            f" WHERE {where_sql} AND t.kind = 'expense' AND a.kind IN ('asset', 'liability') AND e.amount_minor < 0"
            " GROUP BY a.name ORDER BY minor DESC"
        ),
        params,
    ).all()

    # 3. Payment channel classification (M-Pesa Send Money, PayBill, Till, Pochi, Withdraw, Airtime, Bank/Other)
    channel_rows = db.execute(
        text(
            """
            WITH exp_tx AS (
              SELECT t.id, t.title, t.note, t.source_provider, t.counterparty_name, t.counterparty_ref,
                     COALESCE(SUM(e.amount_minor), 0) AS minor
              FROM transactions t
              JOIN entries e ON e.transaction_id = t.id
              JOIN ledger_accounts a ON a.id = e.ledger_account_id
              WHERE """ + where_sql + """ AND t.kind = 'expense' AND a.kind = 'expense'
              GROUP BY t.id, t.title, t.note, t.source_provider, t.counterparty_name, t.counterparty_ref
            )
            SELECT
              CASE
                WHEN title ILIKE 'Pochi La Biashara%' OR COALESCE(note, '') ILIKE '%Pochi La Biashara%'
                  THEN 'Pochi La Biashara'
                WHEN COALESCE(note, '') ILIKE 'Account:%' OR COALESCE(note, '') ILIKE '%paid to%for account%'
                  THEN 'M-Pesa PayBill'
                WHEN COALESCE(note, '') ILIKE 'Till %' OR COALESCE(note, '') ILIKE '%Buy Goods%'
                  THEN 'Buy Goods (Till)'
                WHEN title ILIKE 'Withdraw%' OR COALESCE(note, '') ILIKE '%Withdraw%' OR COALESCE(note, '') ILIKE '%Agent%'
                  THEN 'Agent Withdrawal'
                WHEN title ILIKE '%Airtime%' OR title ILIKE '%Bundles%' OR COALESCE(note, '') ILIKE '%airtime%'
                  THEN 'Airtime & Bundles'
                WHEN title ILIKE 'Sent to %' OR COALESCE(note, '') ILIKE '%sent to%'
                  THEN 'M-Pesa Send Money'
                WHEN COALESCE(source_provider, '') <> '' AND lower(source_provider) <> 'mpesa'
                  THEN initcap(source_provider)
                ELSE 'Other / Card'
              END AS channel,
              COALESCE(SUM(minor), 0) AS minor,
              COUNT(*) AS tx_count
            FROM exp_tx
            GROUP BY channel
            ORDER BY minor DESC
            """
        ),
        params,
    ).all()

    # 4. Top counterparties (normalized name)
    cp_rows = db.execute(
        text(
            """
            WITH exp_tx AS (
              SELECT t.id,
                     TRIM(COALESCE(
                       NULLIF(t.counterparty_name, ''),
                       REGEXP_REPLACE(t.title, '^(Sent to|Received from|Pochi La Biashara ·)\\s+', '', 'i')
                     )) AS cp_name,
                     COALESCE(SUM(e.amount_minor), 0) AS minor
              FROM transactions t
              JOIN entries e ON e.transaction_id = t.id
              JOIN ledger_accounts a ON a.id = e.ledger_account_id
              WHERE """ + where_sql + """ AND t.kind = 'expense' AND a.kind = 'expense'
              GROUP BY t.id, cp_name
            )
            SELECT cp_name AS name, COALESCE(SUM(minor), 0) AS minor, COUNT(*) AS tx_count
            FROM exp_tx
            WHERE cp_name <> ''
            GROUP BY cp_name
            ORDER BY minor DESC
            LIMIT 8
            """
        ),
        params,
    ).all()

    return {
        "categories": [{"name": r.name, "minor": int(r.minor), "count": int(r.tx_count)} for r in cat_rows],
        "wallets": [{"name": r.name, "minor": int(r.minor), "count": int(r.tx_count)} for r in wallet_rows],
        "channels": [{"name": r.channel, "minor": int(r.minor), "count": int(r.tx_count)} for r in channel_rows],
        "counterparties": [{"name": r.name, "minor": int(r.minor), "count": int(r.tx_count)} for r in cp_rows],
    }

def get_category_detail(
    db: Any,
    user_id: UUID,
    category_id: UUID,
    *,
    limit: int = 100,
    offset: int = 0,
) -> dict[str, Any] | None:
    cat = db.execute(
        text(
            "SELECT id, name, kind, archived_at FROM ledger_accounts"
            " WHERE id = :cid AND user_id = :u AND kind IN ('expense', 'income')"
        ),
        {"cid": category_id, "u": user_id},
    ).one_or_none()
    if cat is None:
        return None

    stats = db.execute(
        text(
            """
            SELECT
              COUNT(DISTINCT t.id) AS entry_count,
              COALESCE(SUM(CASE WHEN e.amount_minor < 0 THEN -e.amount_minor ELSE 0 END), 0) AS total_in_minor,
              COALESCE(SUM(CASE WHEN e.amount_minor > 0 THEN e.amount_minor ELSE 0 END), 0) AS total_out_minor,
              COUNT(DISTINCT wallet_e.ledger_account_id) AS account_count,
              MIN(t.occurred_on) AS first_seen,
              MAX(t.occurred_on) AS last_seen
            FROM entries e
            JOIN transactions t ON t.id = e.transaction_id
            LEFT JOIN entries wallet_e
              ON wallet_e.transaction_id = t.id
              AND wallet_e.ledger_account_id <> e.ledger_account_id
            LEFT JOIN ledger_accounts wallet_a
              ON wallet_a.id = wallet_e.ledger_account_id
              AND wallet_a.kind IN ('asset', 'liability')
            WHERE e.user_id = :u
              AND e.ledger_account_id = :cid
              AND t.kind <> 'opening'
            """
        ),
        {"u": user_id, "cid": category_id},
    ).one()

    distinct_wallets = db.execute(
        text(
            """
            SELECT DISTINCT wa.name
            FROM entries e
            JOIN transactions t ON t.id = e.transaction_id
            JOIN entries we ON we.transaction_id = t.id
            JOIN ledger_accounts wa ON wa.id = we.ledger_account_id
            WHERE e.user_id = :u
              AND e.ledger_account_id = :cid
              AND t.kind <> 'opening'
              AND wa.kind IN ('asset', 'liability')
            ORDER BY wa.name
            """
        ),
        {"u": user_id, "cid": category_id},
    ).scalars().all()

    rows, total = list_transactions(
        db,
        user_id,
        None,
        category=cat.name,
        all_time=True,
        limit=limit,
        offset=offset,
    )

    return {
        "category": {
            "id": str(cat.id),
            "name": cat.name,
            "kind": cat.kind,
            "archived": cat.archived_at is not None,
        },
        "summary": {
            "total_in_minor": int(stats.total_in_minor or 0),
            "total_out_minor": int(stats.total_out_minor or 0),
            "entry_count": int(stats.entry_count or 0),
            "account_count": len(distinct_wallets),
            "accounts": list(distinct_wallets),
            "first_seen": stats.first_seen.isoformat() if stats.first_seen else None,
            "last_seen": stats.last_seen.isoformat() if stats.last_seen else None,
        },
        "total": total,
        "transactions": rows,
    }