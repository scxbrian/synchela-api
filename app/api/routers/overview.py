from datetime import date, timedelta
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy.orm import Session

from app.api.deps import current_user
from app.core.clock import today_nairobi
from app.core.db import get_db
from app.services import chart, ledger_view, plans, reconcile
from app.services.auth import AuthUser
from app.services.overview import build_overview
from app.services.periods import (
    DATE_PATTERN,
    GRANULARITY_PATTERN,
    MONTH_PATTERN,
    Period,
    parse_iso_date,
    parse_month,
    whole_month,
)

router = APIRouter(tags=["read"])


def _month(month: str | None) -> tuple[str, date]:
    today = today_nairobi()
    return month or today.strftime("%Y-%m"), today


def _resolve_ledger_period(
    granularity: str,
    anchor: date,
    month: str | None,
) -> Period:
    if granularity == "day":
        return Period(anchor, anchor)
    if granularity == "week":
        week_start = anchor - timedelta(days=anchor.weekday())
        return Period(week_start, week_start + timedelta(days=6))
    if granularity == "year":
        return Period(date(anchor.year, 1, 1), date(anchor.year, 12, 31))
    if month:
        return whole_month(*parse_month(month))
    return whole_month(anchor.year, anchor.month)


@router.get("/overview")
def overview(
    granularity: str = Query("month", pattern=GRANULARITY_PATTERN),
    anchor_date: str | None = Query(None, alias="date", pattern=DATE_PATTERN),
    month: str | None = Query(None, pattern=MONTH_PATTERN),
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    today = today_nairobi()
    if anchor_date:
        anchor = parse_iso_date(anchor_date)
    elif month:
        y, m = parse_month(month)
        anchor = date(y, m, 1)
    else:
        anchor = today
    payload = build_overview(db, user.id, today, granularity=granularity, anchor=anchor)
    payload["payroll"] = plans.payroll_for(db, user.id)
    return payload


@router.get("/transactions")
def transactions(
    granularity: str = Query("month", pattern=GRANULARITY_PATTERN),
    anchor_date: str | None = Query(None, alias="date", pattern=DATE_PATTERN),
    month: str | None = Query(None, pattern=MONTH_PATTERN),
    all_time: bool = Query(False),
    kind: str | None = Query(None, pattern="^(income|expense|transfer|opening|adjustment)$"),
    account: UUID | None = None,
    category: str | None = Query(None, max_length=100),
    q: str | None = Query(None, max_length=100),
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0),
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    today = today_nairobi()
    if anchor_date:
        anchor = parse_iso_date(anchor_date)
    elif month:
        y, m = parse_month(month)
        anchor = date(y, m, 1)
    else:
        anchor = today

    resolved_month = month or anchor.strftime("%Y-%m")
    effective_all_time = (
        all_time
        or granularity == "all"
        or bool((q and q.strip()) or (category and category.strip()))
    )
    period = (
        None
        if effective_all_time
        else _resolve_ledger_period(granularity, anchor, month if granularity == "month" else None)
    )

    rows, total = ledger_view.list_transactions(
        db,
        user.id,
        period,
        kind=kind,
        account=account,
        category=category,
        q=q or None,
        all_time=effective_all_time,
        limit=limit,
        offset=offset,
    )
    summary = (
        ledger_view.summarize_transactions(
            db,
            user.id,
            period,
            kind=kind,
            account=account,
            category=category,
            q=q or None,
            all_time=effective_all_time,
        )
        if effective_all_time
        else None
    )
    return {
        "granularity": "all" if effective_all_time else granularity,
        "month": resolved_month,
        "all_time": effective_all_time,
        "period": None if effective_all_time or period is None else period.as_json(),
        "total": total,
        "summary": summary,
        "transactions": rows,
    }


@router.get("/insights")
def insights(
    granularity: str = Query("month", pattern=GRANULARITY_PATTERN),
    anchor_date: str | None = Query(None, alias="date", pattern=DATE_PATTERN),
    month: str | None = Query(None, pattern=MONTH_PATTERN),
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    today = today_nairobi()
    if anchor_date:
        anchor = parse_iso_date(anchor_date)
    elif month:
        y, m = parse_month(month)
        anchor = date(y, m, 1)
    else:
        anchor = today

    # Free shows the current month's summary; other periods and ranges are Pro.
    if not (granularity == "month" and (anchor.year, anchor.month) == (today.year, today.month)):
        plans.require_pro(db, user.id, "Insights for other periods")

    ov = build_overview(db, user.id, today, granularity=granularity, anchor=anchor)
    is_all = granularity == "all"
    period = (
        None
        if is_all
        else Period(
            parse_iso_date(ov["period"]["from"]),
            parse_iso_date(ov["period"]["to"]),
        )
    )
    breakdown = ledger_view.get_insights_breakdown(db, user.id, period, all_time=is_all)
    return {
        "overview": ov,
        **breakdown,
    }


@router.get("/reconcile")
def reconciliation_status(
    apply_opening: bool = Query(False),
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    plans.require_pro(db, user.id, "Balance reconciliation")
    reports = []
    for provider in chart.PROVIDER_ACCOUNTS:
        rep = reconcile.reconcile_provider(db, user.id, provider, apply_opening=apply_opening)
        reports.append(
            {
                "provider": rep.provider,
                "account_id": str(rep.account_id),
                "opening_transaction_id": str(rep.opening_transaction_id) if rep.opening_transaction_id else None,
                "opening_balance_minor": rep.opening_balance_minor,
                "checked_messages": rep.checked_messages,
                "mismatches": [
                    {
                        "message_id": str(m.message_id),
                        "transaction_id": str(m.transaction_id) if m.transaction_id else None,
                        "reference": m.reference,
                        "title": m.title,
                        "occurred_at": m.occurred_at,
                        "expected_minor": m.expected_minor,
                        "reported_minor": m.reported_minor,
                        "delta_minor": m.delta_minor,
                        "step_delta_minor": m.step_delta_minor,
                        "is_root_cause": m.is_root_cause,
                        "reason": m.reason,
                        "fix_hint": m.fix_hint,
                    }
                    for m in rep.mismatches
                ],
            }
        )
    return {"providers": reports}
