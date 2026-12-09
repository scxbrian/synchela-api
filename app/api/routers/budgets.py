from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.deps import current_user, require_allowed_origin
from app.core.clock import today_nairobi
from app.core.db import get_db
from app.services.auth import AuthUser
from app.services.payroll import calculate_kenya_payroll, get_user_payroll
from app.services.periods import MONTH_PATTERN, parse_month, whole_month

router = APIRouter(prefix="/budgets", tags=["budgets"])


class BudgetUpsert(BaseModel):
    limit_minor: int = Field(..., gt=0, le=9_000_000_000_000)


class PayrollUpsert(BaseModel):
    gross_minor: int = Field(..., ge=0, le=9_000_000_000_000)
    sacco_minor: int = Field(0, ge=0, le=9_000_000_000_000)
    loan_minor: int = Field(0, ge=0, le=9_000_000_000_000)
    other_deductions_minor: int = Field(0, ge=0, le=9_000_000_000_000)
    working_days_per_month: int = Field(22, ge=1, le=31)
    hours_per_day: float = Field(8.0, gt=0, le=24)


def _status_for(spent_minor: int, limit_minor: int) -> tuple[str, float]:
    if limit_minor <= 0:
        return "unbudgeted", 0.0
    ratio = spent_minor / limit_minor
    pct = round(ratio * 100, 1)
    if ratio >= 1.0:
        return "exceeded", pct
    if ratio >= 0.8:
        return "warning", pct
    return "ok", pct


@router.get("")
def list_budgets(
    month: str | None = Query(None, pattern=MONTH_PATTERN),
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    today = today_nairobi()
    year, mon = parse_month(month) if month else (today.year, today.month)
    period = whole_month(year, mon)
    month_str = f"{year:04d}-{mon:02d}"

    rows = (
        db.execute(
            text(
                """
                SELECT
                    la.id AS category_id,
                    la.name AS category_name,
                    la.kind AS category_kind,
                    cb.id AS budget_id,
                    cb.limit_minor,
                    COALESCE(sp.spent_minor, 0)::bigint AS spent_minor
                FROM ledger_accounts la
                LEFT JOIN category_budgets cb
                    ON cb.ledger_account_id = la.id
                   AND cb.user_id = :user_id
                   AND cb.period = 'monthly'
                LEFT JOIN (
                    SELECT
                        e.ledger_account_id,
                        COALESCE(SUM(ABS(e.amount_minor)), 0)::bigint AS spent_minor
                    FROM entries e
                    JOIN transactions t ON t.id = e.transaction_id
                    WHERE t.user_id = :user_id
                      AND t.kind = 'expense'
                      AND t.occurred_on >= :start_date
                      AND t.occurred_on <= :end_date
                    GROUP BY e.ledger_account_id
                ) sp ON sp.ledger_account_id = la.id
                WHERE la.user_id = :user_id
                  AND la.kind = 'expense'
                ORDER BY cb.limit_minor DESC NULLS LAST, la.name ASC
                """
            ),
            {
                "user_id": str(user.id),
                "start_date": period.start,
                "end_date": period.end,
            },
        )
        .mappings()
        .all()
    )

    items = []
    total_budget_minor = 0
    total_spent_minor = 0
    alerts = []

    for r in rows:
        spent = int(r["spent_minor"] or 0)
        limit_val = int(r["limit_minor"]) if r["limit_minor"] is not None else None
        status_label, pct = _status_for(spent, limit_val or 0)

        if limit_val is not None:
            total_budget_minor += limit_val
            total_spent_minor += spent
            remaining = limit_val - spent
            if status_label in ("warning", "exceeded"):
                alerts.append(
                    {
                        "category_id": str(r["category_id"]),
                        "category_name": r["category_name"],
                        "status": status_label,
                        "pct_used": pct,
                        "spent_minor": spent,
                        "limit_minor": limit_val,
                    }
                )
        else:
            remaining = None

        items.append(
            {
                "category_id": str(r["category_id"]),
                "category_name": r["category_name"],
                "budget_id": str(r["budget_id"]) if r["budget_id"] else None,
                "limit_minor": limit_val,
                "spent_minor": spent,
                "remaining_minor": remaining,
                "pct_used": pct if limit_val is not None else None,
                "status": status_label if limit_val is not None else "unbudgeted",
            }
        )

    return {
        "month": month_str,
        "period_start": period.start.isoformat(),
        "period_end": period.end.isoformat(),
        "total_budget_minor": total_budget_minor,
        "total_spent_minor": total_spent_minor,
        "total_remaining_minor": total_budget_minor - total_spent_minor,
        "alerts": alerts,
        "budgets": items,
        "payroll": get_user_payroll(db, user.id),
    }


@router.get("/payroll")
def get_payroll(
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    return get_user_payroll(db, user.id)


@router.put("/payroll", dependencies=[Depends(require_allowed_origin)])
def upsert_payroll(
    payload: PayrollUpsert,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    db.execute(
        text(
            """
            INSERT INTO payroll_profiles (
                user_id,
                gross_minor,
                sacco_minor,
                loan_minor,
                other_deductions_minor,
                working_days_per_month,
                hours_per_day
            )
            VALUES (
                :user_id,
                :gross_minor,
                :sacco_minor,
                :loan_minor,
                :other_deductions_minor,
                :working_days_per_month,
                :hours_per_day
            )
            ON CONFLICT (user_id)
            DO UPDATE SET
                gross_minor = EXCLUDED.gross_minor,
                sacco_minor = EXCLUDED.sacco_minor,
                loan_minor = EXCLUDED.loan_minor,
                other_deductions_minor = EXCLUDED.other_deductions_minor,
                working_days_per_month = EXCLUDED.working_days_per_month,
                hours_per_day = EXCLUDED.hours_per_day,
                updated_at = now()
            """
        ),
        {
            "user_id": str(user.id),
            "gross_minor": payload.gross_minor,
            "sacco_minor": payload.sacco_minor,
            "loan_minor": payload.loan_minor,
            "other_deductions_minor": payload.other_deductions_minor,
            "working_days_per_month": payload.working_days_per_month,
            "hours_per_day": payload.hours_per_day,
        },
    )
    db.commit()
    return calculate_kenya_payroll(
        payload.gross_minor,
        sacco_minor=payload.sacco_minor,
        loan_minor=payload.loan_minor,
        other_deductions_minor=payload.other_deductions_minor,
        working_days_per_month=payload.working_days_per_month,
        hours_per_day=payload.hours_per_day,
    ).as_dict()


@router.delete("/payroll", dependencies=[Depends(require_allowed_origin)])
def delete_payroll(
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    db.execute(
        text("DELETE FROM payroll_profiles WHERE user_id = :user_id"),
        {"user_id": str(user.id)},
    )
    db.commit()
    return calculate_kenya_payroll(0).as_dict()


@router.put("/{category_id}", dependencies=[Depends(require_allowed_origin)])
def upsert_budget(
    category_id: UUID,
    payload: BudgetUpsert,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    cat = (
        db.execute(
            text(
                """
                SELECT id, name, kind
                FROM ledger_accounts
                WHERE id = :category_id AND user_id = :user_id
                """
            ),
            {"category_id": str(category_id), "user_id": str(user.id)},
        )
        .mappings()
        .first()
    )

    if not cat:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Category not found.")
    if cat["kind"] != "expense":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Budgets can only be set on expense categories.",
        )

    row = (
        db.execute(
            text(
                """
                INSERT INTO category_budgets (user_id, ledger_account_id, limit_minor, period)
                VALUES (:user_id, :category_id, :limit_minor, 'monthly')
                ON CONFLICT (user_id, ledger_account_id, period)
                DO UPDATE SET
                    limit_minor = EXCLUDED.limit_minor,
                    updated_at = now()
                RETURNING id, ledger_account_id, limit_minor, period, updated_at
                """
            ),
            {
                "user_id": str(user.id),
                "category_id": str(category_id),
                "limit_minor": payload.limit_minor,
            },
        )
        .mappings()
        .first()
    )

    db.commit()
    return {
        "id": str(row["id"]),
        "category_id": str(row["ledger_account_id"]),
        "category_name": cat["name"],
        "limit_minor": int(row["limit_minor"]),
        "period": row["period"],
    }


@router.delete("/{category_id}", dependencies=[Depends(require_allowed_origin)])
def delete_budget(
    category_id: UUID,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    deleted = (
        db.execute(
            text(
                """
                DELETE FROM category_budgets
                WHERE user_id = :user_id
                  AND ledger_account_id = :category_id
                  AND period = 'monthly'
                RETURNING id
                """
            ),
            {"user_id": str(user.id), "category_id": str(category_id)},
        )
        .mappings()
        .first()
    )

    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Budget not found.")

    db.commit()
    return {"deleted": True, "category_id": str(category_id)}
