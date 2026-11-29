from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.deps import current_user, require_allowed_origin
from app.core.db import get_db
from app.core.errors import AppError, NotFound
from app.schemas.ledger import (
    AccountBalanceIn,
    AccountCreateIn,
    ManualTransactionIn,
    RecategoriseIn,
    TransactionMetaIn,
)
from app.services import ledger_writes, reconcile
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
    )
    db.commit()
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
        note=body.note if "note" in fields else None,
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


@router.delete("/accounts/{account_id}", dependencies=[Depends(require_allowed_origin)])
def archive_account(
    account_id: UUID,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    acct = _run_write(ledger_writes.archive_account, db, user.id, account_id)
    db.commit()
    return {"account": acct}