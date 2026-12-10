"""Learning from a category choice: file the look-alikes too.

When someone puts transactions into a category by hand, the ones that obviously belong with
them (same phone number, same till or paybill, same shop name) are still sitting in
Uncategorised, often going back years. This finds them, of any age, and moves them over,
then saves a rule so new SMS for the same payee land there by themselves.

Only Uncategorised entries move: anything the person already filed somewhere stays put.
"""

from __future__ import annotations

import re
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text

from app.services import categorizer, chart, plans

# Bank paybills thousands of unrelated people pay into (the account number tells them apart,
# and statements don't always carry it), so the number alone says nothing about the payee.
SHARED_PAYBILLS = frozenset({"247247", "400200", "522522", "522533", "880100", "222111", "303030", "100400", "544700"})
_CODE_RE = re.compile(r"^\d{5,7}$")


def keys_for(counterparty_name: str | None, counterparty_ref: str | None) -> set[tuple[str, str]]:
    """The (match_type, value) pairs that identify who a transaction was with."""
    keys: set[tuple[str, str]] = set()
    ref = (counterparty_ref or "").strip()
    if ref and categorizer.is_phone_number(ref):
        keys.add(("counterparty_ref", categorizer.normalize_phone(ref)))
    elif ref:
        code = re.sub(r"\s", "", ref).lower()
        if _CODE_RE.match(code) and code not in SHARED_PAYBILLS:
            keys.add(("counterparty_ref", code))
    if not (counterparty_name and categorizer.is_phone_number(counterparty_name)):
        merchant = categorizer.normalize_merchant_key(counterparty_name)
        if merchant and len(merchant) >= 3:
            keys.add(("merchant_key", merchant))
    return keys


def sweep(db: Any, user_id: UUID, category_id: UUID, transaction_ids: list[UUID]) -> dict[str, int]:
    """Moves Uncategorised look-alikes of `transaction_ids` into `category_id`.

    Returns {"moved": n, "rules": n}. Rules are saved only while the plan allows more; the
    sweep itself is not limited, since it only repeats a choice the person just made.
    """
    cat = db.execute(
        text("SELECT kind FROM ledger_accounts WHERE id = :c AND user_id = :u AND archived_at IS NULL"),
        {"c": category_id, "u": user_id},
    ).one_or_none()
    if cat is None or cat.kind not in ("expense", "income") or not transaction_ids:
        return {"moved": 0, "rules": 0}

    seeds = (
        db.execute(
            text("SELECT counterparty_name, counterparty_ref FROM transactions WHERE user_id = :u AND id IN :ids").bindparams(
                bindparam("ids", expanding=True)
            ),
            {"u": user_id, "ids": list(transaction_ids)},
        )
        .all()
    )
    wanted: set[tuple[str, str]] = set()
    for s in seeds:
        wanted |= keys_for(s.counterparty_name, s.counterparty_ref)
    if not wanted:
        return {"moved": 0, "rules": 0}

    uncat_name = chart.UNCATEGORISED if cat.kind == "expense" else chart.UNCATEGORISED_INCOME
    uncat_id = db.execute(
        text("SELECT id FROM ledger_accounts WHERE user_id = :u AND kind = :k AND name = :n"),
        {"u": user_id, "k": cat.kind, "n": uncat_name},
    ).scalar_one_or_none()

    moved = 0
    if uncat_id is not None and uncat_id != category_id:
        rows = db.execute(
            text(
                "SELECT e.id AS entry_id, t.counterparty_name, t.counterparty_ref"
                " FROM entries e JOIN transactions t ON t.id = e.transaction_id"
                " WHERE e.user_id = :u AND e.ledger_account_id = :uncat AND t.kind = :kind"
                "   AND (t.counterparty_name IS NOT NULL OR t.counterparty_ref IS NOT NULL)"
            ),
            {"u": user_id, "uncat": uncat_id, "kind": cat.kind},
        ).all()
        for r in rows:
            if not (keys_for(r.counterparty_name, r.counterparty_ref) & wanted):
                continue
            db.execute(
                text("UPDATE entries SET ledger_account_id = :c WHERE id = :e AND user_id = :u"),
                {"c": category_id, "e": r.entry_id, "u": user_id},
            )
            db.execute(
                text(
                    "INSERT INTO category_audit_log (user_id, entry_id, old_account_id, new_account_id, changed_by)"
                    " VALUES (:u, :e, :o, :n, 'rule')"
                ),
                {"u": user_id, "e": r.entry_id, "o": uncat_id, "n": category_id},
            )
            moved += 1

    rules = 0
    for match_type, value in sorted(wanted):
        try:
            plans.check_rule_quota(db, user_id, match_type, value)
        except plans.PlanLimitExceeded:
            break
        categorizer.save_rule(db, user_id, match_type=match_type, match_value=value, category_account_id=category_id)
        rules += 1
    return {"moved": moved, "rules": rules}
