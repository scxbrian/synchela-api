"""SyncHela plan entitlements: Free captures everything; Pro unlocks deep insight & automation."""

from __future__ import annotations

from calendar import monthrange
from datetime import datetime, time, timezone
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.core.errors import AppError

NAIROBI = ZoneInfo("Africa/Nairobi")
FREE_STATEMENT_MONTHLY_LIMIT = 3
FREE_RULES_LIMIT = 10


class PlanLimitExceeded(AppError):
    code = "plan_limit_exceeded"


def get_effective_plan(db: Any, user_id: UUID) -> str:
    row = db.execute(
        text("SELECT plan_tier, plan_expires_at, trial_ends_at FROM users WHERE id = :u"),
        {"u": user_id},
    ).one_or_none()
    if row is None:
        return "free"
    now = datetime.now(timezone.utc)
    if row.plan_tier == "pro" and (row.plan_expires_at is None or row.plan_expires_at > now):
        return "pro"
    if getattr(row, "trial_ends_at", None) is not None and row.trial_ends_at > now:
        return "pro"
    return "free"


def _clamp_day(year: int, month: int, day: int) -> int:
    return min(day, monthrange(year, month)[1])


def billing_cycle_bounds_utc(db: Any, user_id: UUID, now_utc: datetime | None = None) -> tuple[datetime, datetime]:
    """Current billing cycle [start_utc, end_utc) anchored to user's signup day in Africa/Nairobi."""
    now = (now_utc or datetime.now(timezone.utc)).astimezone(NAIROBI)
    created_at = db.execute(
        text("SELECT created_at FROM users WHERE id = :u"),
        {"u": user_id},
    ).scalar_one_or_none()
    anchor_day = (created_at.astimezone(NAIROBI).day if created_at else now.day)

    if now.day >= anchor_day:
        start_y, start_m = now.year, now.month
    else:
        start_y = now.year - 1 if now.month == 1 else now.year
        start_m = 12 if now.month == 1 else now.month

    if start_m == 12:
        end_y, end_m = start_y + 1, 1
    else:
        end_y, end_m = start_y, start_m + 1

    start_local = datetime.combine(
        datetime(start_y, start_m, _clamp_day(start_y, start_m, anchor_day)).date(),
        time.min,
        tzinfo=NAIROBI,
    )
    end_local = datetime.combine(
        datetime(end_y, end_m, _clamp_day(end_y, end_m, anchor_day)).date(),
        time.min,
        tzinfo=NAIROBI,
    )
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def statement_usage(db: Any, user_id: UUID) -> dict[str, int | bool]:
    plan = get_effective_plan(db, user_id)
    start_utc, end_utc = billing_cycle_bounds_utc(db, user_id)
    used = int(
        db.execute(
            text(
                "SELECT count(*) FROM transactions"
                " WHERE user_id = :u AND source = 'import'"
                "   AND created_at >= :start AND created_at < :end"
            ),
            {"u": user_id, "start": start_utc, "end": end_utc},
        ).scalar_one()
    )
    limit = FREE_STATEMENT_MONTHLY_LIMIT
    return {
        "used": used,
        "limit": limit,
        "unlimited": plan == "pro",
        "near_limit": plan != "pro" and used >= int(limit * 0.8),
        "at_limit": plan != "pro" and used >= limit,
    }


def rule_usage(db: Any, user_id: UUID) -> dict[str, int | bool]:
    plan = get_effective_plan(db, user_id)
    used = int(
        db.execute(
            text("SELECT count(*) FROM categorization_rules WHERE user_id = :u"),
            {"u": user_id},
        ).scalar_one()
    )
    limit = FREE_RULES_LIMIT
    return {
        "used": used,
        "limit": limit,
        "unlimited": plan == "pro",
        "near_limit": plan != "pro" and used >= int(limit * 0.8),
        "at_limit": plan != "pro" and used >= limit,
    }


def check_statement_quota(db: Any, user_id: UUID) -> None:
    usage = statement_usage(db, user_id)
    if not usage["unlimited"] and usage["at_limit"]:
        raise PlanLimitExceeded(
            f"You've used all {FREE_STATEMENT_MONTHLY_LIMIT} free statement imports for this billing cycle. "
            "Upgrade to Pro for unlimited PDF statement imports."
        )


def check_rule_quota(db: Any, user_id: UUID, match_type: str, match_value: str) -> None:
    if get_effective_plan(db, user_id) == "pro":
        return
    existing = db.execute(
        text(
            "SELECT 1 FROM categorization_rules"
            " WHERE user_id = :u AND match_type = :t AND match_value = :v"
        ),
        {"u": user_id, "t": match_type, "v": match_value.strip().lower()},
    ).one_or_none()
    if existing is not None:
        return

    usage = rule_usage(db, user_id)
    if usage["at_limit"]:
        raise PlanLimitExceeded(
            f"You've used all {FREE_RULES_LIMIT} free categorization rules. "
            "Existing rules keep working—upgrade to Pro to add more."
        )