"""Ledger write operations: manual transactions, category reassignment, accounts, and account purge.

Every function runs inside the caller's database transaction and never calls commit(), keeping
writes atomic and aligned with PostgreSQL's append-only ledger triggers.
"""

from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import bindparam, text
from sqlalchemy.exc import IntegrityError

from app.services import chart, ledger_view
from app.services.ledger_view import HOLDING_KINDS, Entry


class LedgerWriteError(ValueError):
    """Domain validation error for manual ledger writes."""


class NotFoundError(LookupError):
    """Requested transaction or account does not exist for this user."""


_PROTECTED_ACCOUNTS = {
    chart.UNCATEGORISED,
    chart.UNCATEGORISED_INCOME,
    chart.FEES,
}


def _fetch_account(db: Any, user_id: UUID, account_id: UUID) -> tuple[UUID, str, str, datetime | None]:
    row = db.execute(
        text(
            "SELECT id, name, kind, archived_at FROM ledger_accounts"
            " WHERE id = :a AND user_id = :u"
        ),
        {"a": account_id, "u": user_id},
    ).one_or_none()
    if row is None:
        raise NotFoundError("Account not found.")
    return row.id, row.name, row.kind, row.archived_at


def _load_transaction_dict(db: Any, user_id: UUID, transaction_id: UUID) -> dict[str, Any]:
    head = db.execute(
        text(
            "SELECT id, occurred_on, kind, title, note, source, counterparty_name, counterparty_ref"
            " FROM transactions WHERE id = :t AND user_id = :u"
        ),
        {"t": transaction_id, "u": user_id},
    ).one_or_none()
    if head is None:
        raise NotFoundError("Transaction not found.")

    entries = [
        Entry(row.id, row.name, row.kind, int(row.amount_minor))
        for row in db.execute(
            text(
                "SELECT a.id, a.name, a.kind, e.amount_minor FROM entries e"
                " JOIN ledger_accounts a ON a.id = e.ledger_account_id"
                " WHERE e.transaction_id = :t AND e.user_id = :u"
            ),
            {"t": transaction_id, "u": user_id},
        )
    ]
    return {
        "id": str(head.id),
        "occurred_on": head.occurred_on.isoformat(),
        "kind": head.kind,
        "title": head.title,
        "note": head.note,
        "counterparty_name": head.counterparty_name,
        "counterparty_ref": head.counterparty_ref,
        **ledger_view.describe(head.kind, entries),
        "source": head.source,
    }


def create_manual_transaction(
    db: Any,
    user_id: UUID,
    *,
    kind: str,
    title: str,
    amount_minor: int,
    occurred_at: datetime,
    account_id: UUID,
    category_id: UUID | None = None,
    to_account_id: UUID | None = None,
    fee_minor: int = 0,
    note: str | None = None,
    client_key: str | None = None,
) -> dict[str, Any]:
    """Posts a manual entry. With `client_key`, a replay returns the first result unchanged.

    The key is stored as `external_ref` with a `client:` prefix, so it can never collide with
    a provider receipt code (M-Pesa, bank) that SMS and statement intake store in the same
    per-user unique column.
    """
    external_ref = f"client:{client_key}" if client_key else None
    if external_ref is not None:
        existing = _find_by_external_ref(db, user_id, external_ref)
        if existing is not None:
            return {**_load_transaction_dict(db, user_id, existing), "replayed": True}

    clean_title = title.strip()
    if not clean_title:
        raise LedgerWriteError("Title is required.")
    if amount_minor <= 0:
        raise LedgerWriteError("Amount must be greater than zero.")
    if fee_minor < 0:
        raise LedgerWriteError("Fee cannot be negative.")
    if kind not in ("expense", "income", "transfer"):
        raise LedgerWriteError("Kind must be expense, income, or transfer.")

    _, _, src_kind, src_archived = _fetch_account(db, user_id, account_id)
    if src_archived is not None:
        raise LedgerWriteError("Source account is archived.")
    if src_kind not in HOLDING_KINDS:
        raise LedgerWriteError("Source account must be a wallet, bank, MMF, or liability account.")

    entries: list[tuple[UUID, int]] = []

    if kind == "expense":
        if category_id is None:
            cat_id = chart.get_or_create_account(db, user_id, chart.UNCATEGORISED, "expense")
        else:
            cat_id, _, cat_kind, cat_archived = _fetch_account(db, user_id, category_id)
            if cat_archived is not None:
                raise LedgerWriteError("Category is archived.")
            if cat_kind != "expense":
                raise LedgerWriteError("Expense transactions require an expense category.")
        entries.append((account_id, -(amount_minor + fee_minor)))
        entries.append((cat_id, amount_minor))
        if fee_minor > 0:
            fees_id = chart.get_or_create_account(db, user_id, chart.FEES, "expense")
            entries.append((fees_id, fee_minor))

    elif kind == "income":
        if fee_minor != 0:
            raise LedgerWriteError("Income transactions do not support fee_minor.")
        if category_id is None:
            cat_id = chart.get_or_create_account(db, user_id, chart.UNCATEGORISED_INCOME, "income")
        else:
            cat_id, _, cat_kind, cat_archived = _fetch_account(db, user_id, category_id)
            if cat_archived is not None:
                raise LedgerWriteError("Category is archived.")
            if cat_kind != "income":
                raise LedgerWriteError("Income transactions require an income category.")
        entries.append((account_id, amount_minor))
        entries.append((cat_id, -amount_minor))

    else:  # transfer
        if fee_minor != 0:
            raise LedgerWriteError("Transfers do not support fee_minor.")
        if to_account_id is None:
            raise LedgerWriteError("Transfers require a destination account.")
        if to_account_id == account_id:
            raise LedgerWriteError("Source and destination accounts must be different.")
        _, _, dst_kind, dst_archived = _fetch_account(db, user_id, to_account_id)
        if dst_archived is not None:
            raise LedgerWriteError("Destination account is archived.")
        if dst_kind not in HOLDING_KINDS:
            raise LedgerWriteError("Destination account must be a wallet, bank, MMF, or liability account.")
        entries.append((account_id, -amount_minor))
        entries.append((to_account_id, amount_minor))

    clean_note = note.strip() if note and note.strip() else None
    tx_id = db.execute(
        text(
            "INSERT INTO transactions (user_id, occurred_at, kind, title, note, source, external_ref)"
            " VALUES (:u, :at, :k, :t, :n, 'manual', :r)"
            " ON CONFLICT (user_id, external_ref) WHERE external_ref IS NOT NULL DO NOTHING"
            " RETURNING id"
        ),
        {"u": user_id, "at": occurred_at, "k": kind, "t": clean_title, "n": clean_note, "r": external_ref},
    ).scalar_one_or_none()
    if tx_id is None:
        # A concurrent request with the same key won the race between our check and insert.
        existing = _find_by_external_ref(db, user_id, external_ref)
        return {**_load_transaction_dict(db, user_id, existing), "replayed": True}

    db.execute(
        text("INSERT INTO entries (user_id, transaction_id, ledger_account_id, amount_minor) VALUES (:u, :t, :a, :m)"),
        [{"u": user_id, "t": tx_id, "a": acct, "m": amt} for acct, amt in entries],
    )
    return _load_transaction_dict(db, user_id, tx_id)


def _find_by_external_ref(db: Any, user_id: UUID, external_ref: str | None) -> UUID | None:
    if external_ref is None:
        return None
    return db.execute(
        text("SELECT id FROM transactions WHERE user_id = :u AND external_ref = :r"),
        {"u": user_id, "r": external_ref},
    ).scalar_one_or_none()


def reset_ledger(db: Any, user_id: UUID, *, keep_structure: bool) -> None:
    """Erases the user's transactions; without keep_structure, also wallets, categories,
    rules, budgets and payroll, then seeds the default categories again."""
    db.execute(
        text("SELECT reset_user_ledger(:u, :k)"), {"u": user_id, "k": bool(keep_structure)}
    )
    if not keep_structure:
        chart.seed_default_categories(db, user_id)


def recategorise_transaction(
    db: Any,
    user_id: UUID,
    transaction_id: UUID,
    new_category_id: UUID | None,
    *,
    changed_by: str = "user",
) -> dict[str, Any]:
    tx = db.execute(
        text("SELECT id, kind FROM transactions WHERE id = :t AND user_id = :u"),
        {"t": transaction_id, "u": user_id},
    ).one_or_none()
    if tx is None:
        raise NotFoundError("Transaction not found.")
    if tx.kind not in ("expense", "income"):
        raise LedgerWriteError("Only expense and income transactions can be recategorised.")

    if new_category_id is None:  # clearing the category
        fallback = chart.UNCATEGORISED if tx.kind == "expense" else chart.UNCATEGORISED_INCOME
        new_category_id = chart.get_or_create_account(db, user_id, fallback, tx.kind)

    target_id, _, target_kind, target_archived = _fetch_account(db, user_id, new_category_id)
    if target_archived is not None:
        raise LedgerWriteError("Target category is archived.")
    if target_kind != tx.kind:
        raise LedgerWriteError(f"A {tx.kind} transaction requires a {tx.kind} category.")

    cat_entries = db.execute(
        text(
            "SELECT e.id AS entry_id, a.id AS account_id, a.name AS account_name, e.amount_minor"
            " FROM entries e JOIN ledger_accounts a ON a.id = e.ledger_account_id"
            " WHERE e.transaction_id = :t AND e.user_id = :u AND a.kind = :k"
        ),
        {"t": transaction_id, "u": user_id, "k": tx.kind},
    ).all()
    if not cat_entries:
        raise LedgerWriteError("Transaction has no category entry to update.")

    if tx.kind == "expense":
        non_fee = [r for r in cat_entries if r.account_name != chart.FEES] or cat_entries
        target_entry = max(non_fee, key=lambda r: int(r.amount_minor))
    else:
        target_entry = min(cat_entries, key=lambda r: int(r.amount_minor))

    if target_entry.account_id != target_id:
        db.execute(
            text("UPDATE entries SET ledger_account_id = :new WHERE id = :e AND user_id = :u"),
            {"new": target_id, "e": target_entry.entry_id, "u": user_id},
        )
        db.execute(
            text(
                "INSERT INTO category_audit_log (user_id, entry_id, old_account_id, new_account_id, changed_by)"
                " VALUES (:u, :e, :old, :new, :by)"
            ),
            {
                "u": user_id,
                "e": target_entry.entry_id,
                "old": target_entry.account_id,
                "new": target_id,
                "by": changed_by,
            },
        )

    return _load_transaction_dict(db, user_id, transaction_id)


def update_transaction_meta(
    db: Any,
    user_id: UUID,
    transaction_id: UUID,
    *,
    title: str | None = None,
    note: str | None = None,
    exclude_from_totals: bool | None = None,
) -> dict:
    sets: list[str] = []
    params: dict[str, Any] = {"tid": transaction_id, "u": user_id}
    if title is not None:
        sets.append("title = :title")
        params["title"] = title.strip()
    if note is not None:
        sets.append("note = :note")
        params["note"] = note.strip() or None
    if exclude_from_totals is not None:
        sets.append("exclude_from_totals = :excl")
        params["excl"] = bool(exclude_from_totals)

    if sets:
        res = db.execute(
            text(f"UPDATE transactions SET {', '.join(sets)} WHERE id = :tid AND user_id = :u RETURNING id"),
            params,
        ).one_or_none()
        if res is None:
            raise NotFoundError("Transaction not found.")

    from app.services import ledger_view
    tx = ledger_view.get_transaction_detail(db, user_id, transaction_id)
    if tx is None:
        raise NotFoundError("Transaction not found.")
    return tx

def create_account(
    db: Any,
    user_id: UUID,
    *,
    name: str,
    kind: str,
    subtype: str | None = None,
) -> dict[str, Any]:
    clean_name = name.strip()
    if not clean_name:
        raise LedgerWriteError("Account name is required.")
    if kind not in ("asset", "liability", "expense", "income"):
        raise LedgerWriteError("Kind must be asset, liability, expense, or income.")

    clean_subtype = subtype.strip().lower() if subtype and subtype.strip() else None
    if kind in HOLDING_KINDS and clean_subtype not in (None, "cash", "mpesa", "bank", "mmf", "savings", "card", "loan"):
        raise LedgerWriteError("Invalid account subtype.")
    if kind not in HOLDING_KINDS and clean_subtype is not None:
        raise LedgerWriteError("Only asset and liability accounts may have a subtype.")

    try:
        with db.begin_nested():
            row = db.execute(
                text(
                    "INSERT INTO ledger_accounts (user_id, name, kind, subtype)"
                    " VALUES (:u, :n, :k, :s) RETURNING id, name, kind, subtype, archived_at"
                ),
                {"u": user_id, "n": clean_name, "k": kind, "s": clean_subtype},
            ).one()
    except IntegrityError as exc:
        raise LedgerWriteError(f"An account named {clean_name!r} already exists in {kind}.") from exc

    return {
        "id": str(row.id),
        "name": row.name,
        "kind": row.kind,
        "subtype": row.subtype,
        "archived": row.archived_at is not None,
    }


def archive_account(db: Any, user_id: UUID, account_id: UUID) -> dict[str, Any]:
    acct_id, name, _kind, _ = _fetch_account(db, user_id, account_id)
    if name in _PROTECTED_ACCOUNTS:
        raise LedgerWriteError(f"{name} is a built-in account and cannot be archived.")

    row = db.execute(
        text(
            "UPDATE ledger_accounts SET archived_at = COALESCE(archived_at, now())"
            " WHERE id = :a AND user_id = :u RETURNING id, name, kind, subtype, archived_at"
        ),
        {"a": acct_id, "u": user_id},
    ).one()
    return {
        "id": str(row.id),
        "name": row.name,
        "kind": row.kind,
        "subtype": row.subtype,
        "archived": row.archived_at is not None,
    }


def delete_user_account(db: Any, user_id: UUID) -> None:
    db.execute(text("SELECT purge_user_account(:u)"), {"u": user_id})

PROTECTED_ACCOUNTS = {
    chart.UNCATEGORISED,
    chart.UNCATEGORISED_INCOME,
    chart.FEES,
}


def rename_account(db: Any, user_id: UUID, account_id: UUID, *, name: str) -> dict:
    clean = name.strip()
    if not clean:
        raise LedgerWriteError("Category name cannot be empty.")

    row = db.execute(
        text("SELECT id, name, kind, subtype, archived_at FROM ledger_accounts WHERE id = :id AND user_id = :u"),
        {"id": account_id, "u": user_id},
    ).one_or_none()
    if row is None or row.archived_at is not None:
        raise NotFoundError("Category not found.")
    if row.name in PROTECTED_ACCOUNTS:
        raise LedgerWriteError(f'"{row.name}" is a built-in system category and cannot be renamed.')

    conflict = db.execute(
        text(
            "SELECT id FROM ledger_accounts"
            " WHERE user_id = :u AND kind = :k AND lower(name) = lower(:n) AND id <> :id"
        ),
        {"u": user_id, "k": row.kind, "n": clean, "id": account_id},
    ).scalar_one_or_none()
    if conflict is not None:
        raise LedgerWriteError(f'A category named "{clean}" already exists.')

    db.execute(
        text("UPDATE ledger_accounts SET name = :n WHERE id = :id AND user_id = :u"),
        {"n": clean, "id": account_id, "u": user_id},
    )
    return {
        "id": str(row.id),
        "name": clean,
        "kind": row.kind,
        "subtype": row.subtype,
        "archived": False,
    }

def bulk_recategorise_transactions(
    db: Any,
    user_id: UUID,
    category_id: UUID,
    transaction_ids: list[UUID],
) -> int:
    cat = db.execute(
        text(
            "SELECT id, name, kind, archived_at FROM ledger_accounts"
            " WHERE id = :cid AND user_id = :u AND kind IN ('expense', 'income')"
        ),
        {"cid": category_id, "u": user_id},
    ).one_or_none()
    if cat is None or cat.archived_at is not None:
        raise NotFoundError("Category not found.")

    unique_ids = list(dict.fromkeys(transaction_ids))
    if not unique_ids:
        return 0

    stmt = text(
        "SELECT e.id AS entry_id, e.ledger_account_id AS old_cat_id"
        " FROM entries e"
        " JOIN transactions t ON t.id = e.transaction_id"
        " JOIN ledger_accounts a ON a.id = e.ledger_account_id"
        " WHERE e.user_id = :u"
        "   AND t.id IN :tids"
        "   AND t.kind = :kind"
        "   AND a.kind = :kind"
        "   AND e.ledger_account_id <> :new_cat"
    ).bindparams(bindparam("tids", expanding=True))

    rows = db.execute(
        stmt,
        {
            "u": user_id,
            "tids": unique_ids,
            "kind": cat.kind,
            "new_cat": category_id,
        },
    ).all()

    updated = 0
    for r in rows:
        db.execute(
            text("UPDATE entries SET ledger_account_id = :new_cat WHERE id = :eid AND user_id = :u"),
            {"new_cat": category_id, "eid": r.entry_id, "u": user_id},
        )
        db.execute(
            text(
                "INSERT INTO category_audit_log"
                " (user_id, entry_id, old_account_id, new_account_id, changed_by)"
                " VALUES (:u, :eid, :old_c, :new_c, 'user')"
            ),
            {
                "u": user_id,
                "eid": r.entry_id,
                "old_c": r.old_cat_id,
                "new_c": category_id,
            },
        )
        updated += 1

    return updated