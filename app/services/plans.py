"""SyncHela plan entitlements: Free captures everything; Pro unlocks deep insight & automation."""

from __future__ import annotations

from calendar import monthrange
from datetime import UTC, datetime, time, timedelta
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from sqlalchemy import text

from app.core.errors import AppError, Conflict, NotFound, PlanRequired

NAIROBI = ZoneInfo("Africa/Nairobi")
FREE_STATEMENT_MONTHLY_LIMIT = 3
FREE_RULES_LIMIT = 10
FREE_BUDGETS_LIMIT = 3
TRIAL_DAYS = 30

WEEKLY_PRICE_MINOR = 7_500  # KES 75
# Yearly is 40 weeks of the weekly price (52 weeks would be KES 3,900): about 23% off,
# so the plan that brings cash in up front is the obvious choice.
PRICES_MINOR: dict[str, int] = {
    "weekly": WEEKLY_PRICE_MINOR,
    "yearly": 300_000,  # KES 3,000
    "lifetime": 1_500_000,  # default price for a new lifetime offer (KES 15,000)
}
# Lifetime is never on open sale: only through an active offer (see lifetime_offers).
# A started checkout holds its spot this long, so the last spots cannot be oversold.
OFFER_HOLD = timedelta(minutes=15)
PLAN_DAYS: dict[str, int | None] = {"weekly": 7, "yearly": 365, "lifetime": None}

# What Pro adds. The clients show these as locked on Free; the API enforces them.
PRO_FEATURES = (
    "unlimited_statements",
    "unlimited_rules",
    "unlimited_budgets",
    "budget_alerts",
    "insights_full",
    "payroll",
    "reconcile",
    "receipt_scan",
)


class PlanLimitExceeded(AppError):
    """A Free quota is used up. 402 like PlanRequired, so clients open the plan sheet."""

    status_code, code = 402, "plan_limit_exceeded"


def get_effective_plan(db: Any, user_id: UUID) -> str:
    row = db.execute(
        text("SELECT plan_tier, plan_expires_at, trial_ends_at FROM users WHERE id = :u"),
        {"u": user_id},
    ).one_or_none()
    if row is None:
        return "free"
    now = datetime.now(UTC)
    if row.plan_tier == "pro" and (row.plan_expires_at is None or row.plan_expires_at > now):
        return "pro"
    if getattr(row, "trial_ends_at", None) is not None and row.trial_ends_at > now:
        return "pro"
    return "free"


def _clamp_day(year: int, month: int, day: int) -> int:
    return min(day, monthrange(year, month)[1])


def billing_cycle_bounds_utc(db: Any, user_id: UUID, now_utc: datetime | None = None) -> tuple[datetime, datetime]:
    """Current billing cycle [start_utc, end_utc) anchored to user's signup day in Africa/Nairobi."""
    now = (now_utc or datetime.now(UTC)).astimezone(NAIROBI)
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
    return start_local.astimezone(UTC), end_local.astimezone(UTC)


def statement_usage(db: Any, user_id: UUID) -> dict[str, int | bool]:
    plan = get_effective_plan(db, user_id)
    start_utc, end_utc = billing_cycle_bounds_utc(db, user_id)
    used = int(
        db.execute(
            text(
                "SELECT count(*) FROM statement_imports"
                " WHERE user_id = :u AND created_at >= :start AND created_at < :end"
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

def record_statement_import(db: Any, user_id: UUID, provider: str, imported: int) -> None:
    db.execute(
        text("INSERT INTO statement_imports (user_id, provider, imported) VALUES (:u, :p, :n)"),
        {"u": user_id, "p": provider, "n": imported},
    )


def require_pro(db: Any, user_id: UUID, feature_name: str) -> None:
    """Raises 402 plan_required unless the user is on Pro (paid or trial)."""
    if get_effective_plan(db, user_id) != "pro":
        raise PlanRequired(f"{feature_name} is part of SyncHela Pro.")


def budget_usage(db: Any, user_id: UUID) -> dict[str, int | bool]:
    plan = get_effective_plan(db, user_id)
    used = int(
        db.execute(
            text("SELECT count(DISTINCT ledger_account_id) FROM category_budgets WHERE user_id = :u"),
            {"u": user_id},
        ).scalar_one()
    )
    return {
        "used": used,
        "limit": FREE_BUDGETS_LIMIT,
        "unlimited": plan == "pro",
        "near_limit": plan != "pro" and used >= FREE_BUDGETS_LIMIT - 1,
        "at_limit": plan != "pro" and used >= FREE_BUDGETS_LIMIT,
    }


def check_budget_quota(db: Any, user_id: UUID, category_id: UUID) -> None:
    """Free accounts may budget 3 categories. Editing one of those is always allowed."""
    if get_effective_plan(db, user_id) == "pro":
        return
    already = db.execute(
        text("SELECT 1 FROM category_budgets WHERE user_id = :u AND ledger_account_id = :c LIMIT 1"),
        {"u": user_id, "c": category_id},
    ).one_or_none()
    if already is None and budget_usage(db, user_id)["at_limit"]:
        raise PlanLimitExceeded(
            f"Free accounts can budget {FREE_BUDGETS_LIMIT} categories. Upgrade to Pro for unlimited budgets."
        )


def plan_summary(db: Any, user_id: UUID) -> dict[str, Any]:
    """Everything a client needs to draw the plan badge, trial banner, locks and plan sheet."""
    row = db.execute(
        text("SELECT plan_tier, plan_expires_at, plan_interval, trial_ends_at FROM users WHERE id = :u"),
        {"u": user_id},
    ).one()
    now = datetime.now(UTC)
    offer = public_offer(db)
    paid = row.plan_tier == "pro" and (row.plan_expires_at is None or row.plan_expires_at > now)
    trialing = not paid and row.trial_ends_at is not None and row.trial_ends_at > now
    plan = "pro" if paid or trialing else "free"
    trial_days_left = None
    if row.trial_ends_at is not None and row.trial_ends_at > now:
        trial_days_left = max(0, -(-int((row.trial_ends_at - now).total_seconds()) // 86_400))
    return {
        "plan": plan,
        "status": "active" if paid else ("trialing" if trialing else "free"),
        "interval": row.plan_interval if paid else None,
        "expires_at": row.plan_expires_at.isoformat() if paid and row.plan_expires_at else None,
        "trial_ends_at": row.trial_ends_at.isoformat() if row.trial_ends_at else None,
        "trial_days_left": trial_days_left,
        "features": {name: plan == "pro" for name in PRO_FEATURES},
        "limits": {
            "statements": statement_usage(db, user_id),
            "rules": rule_usage(db, user_id),
            "budgets": budget_usage(db, user_id),
        },
        "prices": _prices(offer),
        "offer": offer,
    }


# ---- checkout (stubbed until a payment provider is chosen) -------------------------------
def create_checkout(db: Any, user_id: UUID, plan: str, phone: str | None) -> dict[str, Any]:
    if plan not in PRICES_MINOR:
        raise AppError("Choose weekly, yearly or lifetime.")
    amount = PRICES_MINOR[plan]
    offer_id = None
    if plan == "lifetime":
        # Lock the offer row so two buyers cannot both take the last spot.
        offer = _active_offer(db, lock=True)
        if offer is None:
            raise Conflict("Pro Forever isn't available right now.")
        if _spots_left(db, offer) <= 0:
            raise Conflict(f"All {offer.spots_total} {offer.label} spots are taken.")
        amount, offer_id = int(offer.price_minor), offer.id
    row = db.execute(
        text(
            "INSERT INTO billing_payments (user_id, plan, amount_minor, phone, offer_id)"
            " VALUES (:u, :p, :a, :ph, :o) RETURNING id, plan, amount_minor, status, provider, created_at"
        ),
        {"u": user_id, "p": plan, "a": amount, "ph": phone, "o": offer_id},
    ).one()
    return _payment_dict(row)


# ---- lifetime offers ---------------------------------------------------------------------
def _active_offer(db: Any, *, lock: bool = False) -> Any:
    """The live offer: switched on, started, and not past its end time."""
    return db.execute(
        text(
            "SELECT id, label, price_minor, spots_total, starts_at, ends_at FROM lifetime_offers"
            " WHERE active AND starts_at <= now() AND (ends_at IS NULL OR ends_at > now())"
            + (" FOR UPDATE" if lock else "")
        )
    ).one_or_none()


def _spots_taken(db: Any, offer_id: UUID) -> tuple[int, int]:
    """(sold, held): paid lifetime payments, and pending ones still inside the hold window."""
    row = db.execute(
        text(
            "SELECT count(*) FILTER (WHERE status = 'paid') AS sold,"
            " count(*) FILTER (WHERE status = 'pending' AND created_at > now() - :hold) AS held"
            " FROM billing_payments WHERE offer_id = :o"
        ),
        {"o": offer_id, "hold": OFFER_HOLD},
    ).one()
    return int(row.sold), int(row.held)


def _spots_left(db: Any, offer: Any) -> int:
    sold, held = _spots_taken(db, offer.id)
    return max(0, int(offer.spots_total) - sold - held)


def public_offer(db: Any) -> dict[str, Any] | None:
    """What clients show on the Forever card, or None when no offer is running."""
    offer = _active_offer(db)
    if offer is None:
        return None
    left = _spots_left(db, offer)
    return {
        "label": offer.label,
        "price_minor": int(offer.price_minor),
        "spots_total": int(offer.spots_total),
        "spots_left": left,
        "sold_out": left == 0,
        "ends_at": offer.ends_at.isoformat() if offer.ends_at else None,
    }


def public_prices(db: Any) -> dict[str, Any]:
    """For the public website: the plans on sale right now, with no account needed.

    The one-time plan is listed only while a lifetime offer is running and not sold out.
    """
    offer = public_offer(db)
    return {"prices": _prices(offer), "offer": offer}


def _prices(offer: dict[str, Any] | None) -> list[dict[str, Any]]:
    prices = [
        {"plan": key, "amount_minor": PRICES_MINOR[key], "days": PLAN_DAYS[key]}
        for key in ("weekly", "yearly")
    ]
    if offer and not offer["sold_out"]:
        prices.append({"plan": "lifetime", "amount_minor": offer["price_minor"], "days": None})
    return prices


def start_offer(
    db: Any, *, label: str, spots: int, price_minor: int | None = None, ends_at: datetime | None = None
) -> dict[str, Any]:
    """Starts a new promo, stopping any running one. Spots are counted from zero."""
    if spots <= 0:
        raise ValueError("Spots must be at least 1.")
    price = price_minor or PRICES_MINOR["lifetime"]
    if price <= 0:
        raise ValueError("Price must be greater than zero.")
    if ends_at is not None and ends_at <= datetime.now(UTC):
        raise ValueError("The end time must be in the future.")
    stop_offer(db)
    db.execute(
        text(
            "INSERT INTO lifetime_offers (label, price_minor, spots_total, ends_at)"
            " VALUES (:l, :p, :s, :e)"
        ),
        {"l": label.strip(), "p": price, "s": spots, "e": ends_at},
    )
    return offer_report(db)


def update_offer(
    db: Any,
    *,
    spots: int | None = None,
    label: str | None = None,
    price_minor: int | None = None,
    ends_at: datetime | None = None,
    clear_end: bool = False,
) -> dict[str, Any]:
    """Changes the running offer in place: more or fewer spots, a new label, price or end."""
    offer = db.execute(
        text("SELECT id, spots_total FROM lifetime_offers WHERE active FOR UPDATE")
    ).one_or_none()
    if offer is None:
        raise ValueError("No offer is running. Start one first.")
    sets, params = [], {"id": offer.id}
    if spots is not None:
        sold, _ = _spots_taken(db, offer.id)
        if spots < max(sold, 1):
            raise ValueError(f"{sold} spots are already sold; spots cannot go below that.")
        sets.append("spots_total = :s")
        params["s"] = spots
    if label is not None:
        sets.append("label = :l")
        params["l"] = label.strip()
    if price_minor is not None:
        if price_minor <= 0:
            raise ValueError("Price must be greater than zero.")
        sets.append("price_minor = :p")
        params["p"] = price_minor
    if clear_end:
        sets.append("ends_at = NULL")
    elif ends_at is not None:
        sets.append("ends_at = :e")
        params["e"] = ends_at
    if sets:
        db.execute(text(f"UPDATE lifetime_offers SET {', '.join(sets)} WHERE id = :id"), params)
    return offer_report(db)


def stop_offer(db: Any) -> bool:
    """Switches the running offer off. Lifetime buyers keep Pro forever, of course."""
    result = db.execute(
        text("UPDATE lifetime_offers SET active = false, stopped_at = now() WHERE active")
    )
    return result.rowcount > 0


def offer_report(db: Any) -> dict[str, Any]:
    """The owner's view: the running offer (if any) with sold/held counts, and past offers."""
    rows = db.execute(
        text(
            "SELECT id, label, price_minor, spots_total, starts_at, ends_at, active, stopped_at"
            " FROM lifetime_offers ORDER BY created_at DESC, (stopped_at IS NULL) DESC LIMIT 20"
        )
    ).all()
    offers = []
    for r in rows:
        sold, held = _spots_taken(db, r.id)
        expired = r.ends_at is not None and r.ends_at <= datetime.now(UTC)
        offers.append(
            {
                "id": str(r.id),
                "label": r.label,
                "price_minor": int(r.price_minor),
                "spots_total": int(r.spots_total),
                "sold": sold,
                "held": held,
                "spots_left": max(0, int(r.spots_total) - sold - held),
                "starts_at": r.starts_at.isoformat(),
                "ends_at": r.ends_at.isoformat() if r.ends_at else None,
                "status": "live" if r.active and not expired else ("ended" if r.active else "stopped"),
            }
        )
    return {"offers": offers}


def mark_paid(db: Any, user_id: UUID, payment_id: UUID) -> dict[str, Any]:
    """Marks a pending checkout paid and extends Pro. The real provider's webhook will call
    this; until then only the stub confirm endpoint does. Paying twice is a no-op."""
    pay = db.execute(
        text(
            "SELECT id, plan, amount_minor, status, provider, created_at FROM billing_payments"
            " WHERE id = :p AND user_id = :u FOR UPDATE"
        ),
        {"p": payment_id, "u": user_id},
    ).one_or_none()
    if pay is None:
        raise NotFound("Payment not found.")
    if pay.status == "paid":
        return _payment_dict(pay)
    if pay.status != "pending":
        raise AppError("This payment can no longer be completed.")

    days = PLAN_DAYS[pay.plan]
    if days is None:
        db.execute(
            text("UPDATE users SET plan_tier = 'pro', plan_expires_at = NULL, plan_interval = 'lifetime' WHERE id = :u"),
            {"u": user_id},
        )
    else:
        # Time adds on: renewing early, or buying during the trial, never loses days.
        current = db.execute(
            text("SELECT plan_tier, plan_expires_at, plan_interval, trial_ends_at FROM users WHERE id = :u"),
            {"u": user_id},
        ).one()
        if current.plan_tier == "pro" and current.plan_expires_at is None and current.plan_interval == "lifetime":
            raise AppError("You already have SyncHela Pro forever.")
        now = datetime.now(UTC)
        start = max(
            now,
            current.plan_expires_at if current.plan_tier == "pro" and current.plan_expires_at else now,
            current.trial_ends_at or now,
        )
        db.execute(
            text("UPDATE users SET plan_tier = 'pro', plan_expires_at = :e, plan_interval = :i WHERE id = :u"),
            {"e": start + timedelta(days=days), "i": pay.plan, "u": user_id},
        )
    row = db.execute(
        text(
            "UPDATE billing_payments SET status = 'paid', paid_at = now() WHERE id = :p"
            " RETURNING id, plan, amount_minor, status, provider, created_at"
        ),
        {"p": payment_id},
    ).one()
    return _payment_dict(row)


def list_payments(db: Any, user_id: UUID) -> list[dict[str, Any]]:
    rows = db.execute(
        text(
            "SELECT id, plan, amount_minor, status, provider, created_at FROM billing_payments"
            " WHERE user_id = :u ORDER BY created_at DESC LIMIT 50"
        ),
        {"u": user_id},
    ).all()
    return [_payment_dict(r) for r in rows]


def _payment_dict(row: Any) -> dict[str, Any]:
    return {
        "id": str(row.id),
        "plan": row.plan,
        "amount_minor": int(row.amount_minor),
        "status": row.status,
        "provider": row.provider,
        "created_at": row.created_at.isoformat(),
    }


def payroll_for(db: Any, user_id: UUID) -> dict[str, Any]:
    """The payroll block for overview and budgets: real on Pro, an empty locked one on Free."""
    from app.services.payroll import calculate_kenya_payroll, get_user_payroll

    if get_effective_plan(db, user_id) == "pro":
        return {**get_user_payroll(db, user_id), "locked": False}
    return {**calculate_kenya_payroll(0).as_dict(), "locked": True}
