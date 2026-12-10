from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy import bindparam, text
from sqlalchemy.orm import Session

from app.api.deps import current_user, require_allowed_origin
from app.core.db import get_db
from app.core.errors import AppError, NotFound
from app.schemas.ledger import (
    AccountBalanceIn,
    AccountCreateIn,
    AccountUpdateIn,
    BulkAssignCategoryIn,
    LedgerResetIn,
    ManualTransactionIn,
    RecategoriseIn,
    TransactionMetaIn,
)
from app.services import autolearn, categorizer, chart, ledger_view, ledger_writes, plans, reconcile
from app.services.auth import AuthUser
from app.services.ledger_writes import LedgerWriteError, NotFoundError

router = APIRouter(tags=["ledger"])


def _run_write(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except NotFoundError as exc:
        raise NotFound(str(exc)) from exc
    except LedgerWriteError as exc:
        raise AppError(str(exc)) from exc


@router.post("/transactions", status_code=201, dependencies=[Depends(require_allowed_origin)])
def create_transaction(
    body: ManualTransactionIn,
    response: Response,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    tx = _run_write(
        ledger_writes.create_manual_transaction,
        db,
        user.id,
        kind=body.kind,
        title=body.title,
        amount_minor=body.amount_minor,
        occurred_at=body.occurred_at,
        account_id=body.account_id,
        category_id=body.category_id,
        to_account_id=body.to_account_id,
        fee_minor=body.fee_minor,
        note=body.note,
        client_key=body.client_key,
    )
    db.commit()
    if tx.pop("replayed", False):
        response.status_code = 200  # an outbox replay: nothing new was created
    return {"transaction": tx}


@router.get("/transactions/{transaction_id}")
def get_transaction(
    transaction_id: UUID,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    tx = ledger_view.get_transaction_detail(db, user.id, transaction_id)
    if tx is None:
        raise NotFound("Transaction not found.")
    return {"transaction": tx}

@router.patch("/transactions/{transaction_id}", dependencies=[Depends(require_allowed_origin)])
def update_transaction(
    transaction_id: UUID,
    body: TransactionMetaIn,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    fields = body.model_fields_set
    tx = _run_write(
        ledger_writes.update_transaction_meta,
        db,
        user.id,
        transaction_id,
        title=body.title if "title" in fields else None,
        # An explicit null clears the note; the service treats "" as "clear" and None as "keep".
        note=(body.note or "") if "note" in fields else None,
        exclude_from_totals=body.exclude_from_totals if "exclude_from_totals" in fields else None,
    )
    db.commit()
    return {"transaction": tx}


@router.patch("/transactions/{transaction_id}/category", dependencies=[Depends(require_allowed_origin)])
def recategorise_transaction(
    transaction_id: UUID,
    body: RecategoriseIn,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    tx = _run_write(
        ledger_writes.recategorise_transaction,
        db,
        user.id,
        transaction_id,
        body.category_id,
    )
    db.commit()
    return {"transaction": tx}


@router.get("/accounts")
def list_accounts(
    include_archived: bool = Query(False),
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    where = "user_id = :u" if include_archived else "user_id = :u AND archived_at IS NULL"
    rows = db.execute(
        text(
            f"SELECT id, name, kind, subtype, archived_at FROM ledger_accounts"
            f" WHERE {where} ORDER BY kind, name"
        ),
        {"u": user.id},
    ).all()
    return {
        "accounts": [
            {
                "id": str(r.id),
                "name": r.name,
                "kind": r.kind,
                "subtype": r.subtype,
                "archived": r.archived_at is not None,
            }
            for r in rows
        ]
    }


@router.post("/accounts", status_code=201, dependencies=[Depends(require_allowed_origin)])
def create_account(
    body: AccountCreateIn,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    acct = _run_write(
        ledger_writes.create_account,
        db,
        user.id,
        name=body.name,
        kind=body.kind,
        subtype=body.subtype,
    )
    db.commit()
    return {"account": acct}


@router.post("/accounts/{account_id}/balance", dependencies=[Depends(require_allowed_origin)])
def anchor_account_balance(
    account_id: UUID,
    body: AccountBalanceIn,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    try:
        tx_id = reconcile.set_account_balance(
            db,
            user.id,
            account_id,
            body.balance_minor,
            at=body.occurred_at,
        )
    except LookupError as exc:
        raise NotFound(str(exc)) from exc
    except ValueError as exc:
        raise AppError(str(exc)) from exc
    db.commit()
    return {
        "account_id": str(account_id),
        "balance_minor": body.balance_minor,
        "opening_transaction_id": str(tx_id) if tx_id else None,
    }

@router.patch("/accounts/{account_id}", dependencies=[Depends(require_allowed_origin)])
def update_account(
    account_id: UUID,
    body: AccountUpdateIn,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    acct = _run_write(ledger_writes.rename_account, db, user.id, account_id, name=body.name)
    db.commit()
    return {"account": acct}

@router.post("/categories/recategorize", dependencies=[Depends(require_allowed_origin)])
def recategorize_uncategorised_history(
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    uncat_rows = db.execute(
        text(
            "SELECT id, kind FROM ledger_accounts"
            " WHERE user_id = :u AND name IN (:exp, :inc)"
        ),
        {"u": user.id, "exp": chart.UNCATEGORISED, "inc": chart.UNCATEGORISED_INCOME},
    ).all()
    uncat_by_kind = {r.kind: r.id for r in uncat_rows}
    if not uncat_by_kind:
        return {"ok": True, "updated": 0}

    stmt = text(
        "SELECT e.id AS entry_id, e.ledger_account_id AS old_cat_id,"
        "       a.kind AS kind, t.kind AS tx_kind, t.counterparty_name, t.counterparty_ref"
        " FROM entries e"
        " JOIN transactions t ON t.id = e.transaction_id"
        " JOIN ledger_accounts a ON a.id = e.ledger_account_id"
        " WHERE e.user_id = :u"
        "   AND e.ledger_account_id IN :uncat_ids"
    ).bindparams(bindparam("uncat_ids", expanding=True))

    candidates = db.execute(
        stmt,
        {"u": user.id, "uncat_ids": list(uncat_by_kind.values())},
    ).all()

    updated = 0
    for row in candidates:
        matched_id = categorizer.resolve_category(
            db,
            user.id,
            account_kind=row.kind,
            tx_kind=row.tx_kind or "",
            counterparty=row.counterparty_name,
            counterparty_ref=row.counterparty_ref,
        )
        if matched_id is None or matched_id == row.old_cat_id:
            continue

        db.execute(
            text("UPDATE entries SET ledger_account_id = :new_cat WHERE id = :eid AND user_id = :u"),
            {"new_cat": matched_id, "eid": row.entry_id, "u": user.id},
        )
        db.execute(
            text(
                "INSERT INTO category_audit_log"
                " (user_id, entry_id, old_account_id, new_account_id, changed_by)"
                " VALUES (:u, :eid, :old_c, :new_c, 'rule')"
            ),
            {
                "u": user.id,
                "eid": row.entry_id,
                "old_c": row.old_cat_id,
                "new_c": matched_id,
            },
        )
        updated += 1

    db.commit()
    return {"ok": True, "updated": updated}

@router.get("/categories/{category_id}")
def get_category(
    category_id: UUID,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    detail = ledger_view.get_category_detail(db, user.id, category_id, limit=limit, offset=offset)
    if detail is None:
        raise NotFound("Category not found.")
    return detail

@router.post("/categories/{category_id}/entries", dependencies=[Depends(require_allowed_origin)])
def bulk_assign_category_entries(
    category_id: UUID,
    body: BulkAssignCategoryIn,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    updated = _run_write(
        ledger_writes.bulk_recategorise_transactions,
        db,
        user.id,
        category_id,
        body.transaction_ids,
    )
    # The look-alikes of what was just filed, of any age, follow it (see services/autolearn).
    learned = autolearn.sweep(db, user.id, category_id, body.transaction_ids)
    db.commit()
    return {"ok": True, "updated": updated, "similar_moved": learned["moved"], "rules_saved": learned["rules"]}

@router.delete("/accounts/{account_id}", dependencies=[Depends(require_allowed_origin)])
def archive_account(
    account_id: UUID,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    acct = _run_write(ledger_writes.archive_account, db, user.id, account_id)
    db.commit()
    return {"account": acct}

class RuleCreateIn(BaseModel):
    match_type: Literal["counterparty_ref", "merchant_key"]
    match_value: str = Field(min_length=2, max_length=120)
    category_account_id: UUID
    apply_to_existing: bool = True


@router.post("/rules", status_code=201, dependencies=[Depends(require_allowed_origin)])
def create_or_update_rule(
    body: RuleCreateIn,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    cat = db.execute(
        text(
            "SELECT id, name, kind, archived_at FROM ledger_accounts"
            " WHERE id = :cid AND user_id = :u"
        ),
        {"cid": body.category_account_id, "u": user.id},
    ).one_or_none()
    if cat is None or cat.archived_at is not None:
        raise NotFound("Category account not found.")
    if cat.kind != "expense":
        raise AppError("Rules currently support expense categories.")

    plans.check_rule_quota(db, user.id, body.match_type, body.match_value)
    try:
        categorizer.save_rule(
            db,
            user.id,
            match_type=body.match_type,
            match_value=body.match_value,
            category_account_id=body.category_account_id,
        )
    except ValueError as exc:
        raise AppError(str(exc)) from exc

    updated_entries = 0
    if body.apply_to_existing:
        uncat_id = db.execute(
            text(
                "SELECT id FROM ledger_accounts"
                " WHERE user_id = :u AND kind = 'expense' AND name = :n"
            ),
            {"u": user.id, "n": chart.UNCATEGORISED},
        ).scalar_one_or_none()

        if uncat_id is not None and uncat_id != body.category_account_id:
            clean_val = (
                categorizer.normalize_phone(body.match_value)
                if body.match_type == "counterparty_ref" and categorizer.is_phone_number(body.match_value)
                else (
                    categorizer.normalize_merchant_key(body.match_value)
                    if body.match_type == "merchant_key"
                    else body.match_value.strip().lower()
                )
            )
            if clean_val:
                if body.match_type == "counterparty_ref":
                    matching_txs = db.execute(
                        text(
                            "SELECT id FROM transactions"
                            " WHERE user_id = :u AND counterparty_ref IS NOT NULL"
                            "   AND lower(regexp_replace(counterparty_ref, '[^0-9+]', '', 'g')) IN (:raw, :norm)"
                        ),
                        {
                            "u": user.id,
                            "raw": body.match_value.strip().lower(),
                            "norm": clean_val,
                        },
                    ).scalars().all()
                else:
                    matching_txs = db.execute(
                        text(
                            "SELECT id FROM transactions"
                            " WHERE user_id = :u AND counterparty_name IS NOT NULL"
                            "   AND lower(counterparty_name) LIKE :pat"
                        ),
                        {"u": user.id, "pat": f"%{clean_val}%"},
                    ).scalars().all()

                if matching_txs:
                    entries_to_move = db.execute(
                        text(
                            "SELECT id FROM entries"
                            " WHERE user_id = :u AND transaction_id = ANY(:txs)"
                            "   AND ledger_account_id = :uncat"
                        ),
                        {"u": user.id, "txs": matching_txs, "uncat": uncat_id},
                    ).scalars().all()

                    for eid in entries_to_move:
                        db.execute(
                            text(
                                "UPDATE entries SET ledger_account_id = :new_cat"
                                " WHERE id = :eid AND user_id = :u"
                            ),
                            {"new_cat": body.category_account_id, "eid": eid, "u": user.id},
                        )
                        db.execute(
                            text(
                                "INSERT INTO category_audit_log"
                                " (user_id, entry_id, old_account_id, new_account_id, changed_by)"
                                " VALUES (:u, :eid, :old_c, :new_c, 'rule')"
                            ),
                            {
                                "u": user.id,
                                "eid": eid,
                                "old_c": uncat_id,
                                "new_c": body.category_account_id,
                            },
                        )
                        updated_entries += 1

    db.commit()
    return {
        "ok": True,
        "match_type": body.match_type,
        "category_id": str(body.category_account_id),
        "updated_existing_entries": updated_entries,
    }

@router.post("/ledger/reset", dependencies=[Depends(require_allowed_origin)])
def reset_ledger(
    body: LedgerResetIn,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Clears the ledger. keep_structure (default true) keeps wallets, categories, rules,
    budgets and payroll; false starts over from the default categories."""
    ledger_writes.reset_ledger(db, user.id, keep_structure=body.keep_structure)
    db.commit()
    return {"ok": True, "keep_structure": body.keep_structure}
