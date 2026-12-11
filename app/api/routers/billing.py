"""Plans and checkout. Payment is web-only and, for now, stubbed: no money moves.

When a provider is chosen (Daraja STK push, Paystack or Pesapal), `POST /billing/checkout`
starts the real payment and the provider's webhook calls `plans.mark_paid`. The stub confirm
route below then goes away; it is disabled in production unless BILLING_STUB_ENABLED=true.
"""

from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from app.api.deps import current_user, require_allowed_origin
from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import Forbidden
from app.core.ratelimit import rate_limit
from app.services import plans
from app.services.auth import AuthUser

router = APIRouter(prefix="/billing", tags=["billing"])


class CheckoutIn(BaseModel):
    plan: Literal["weekly", "yearly", "lifetime"]
    # The M-Pesa number to prompt, for the provider that will need it. Optional while stubbed.
    phone: str | None = Field(default=None, pattern=r"^\+?254\d{9}$|^0\d{9}$")


@router.get("/prices", dependencies=[Depends(rate_limit("billing_prices", 60, 60))])
def get_prices(db: Session = Depends(get_db)) -> dict:
    """Public: what the website's pricing section shows. No sign-in needed."""
    return plans.public_prices(db)


@router.get("/plan")
def get_plan(user: AuthUser = Depends(current_user), db: Session = Depends(get_db)) -> dict:
    return plans.plan_summary(db, user.id)


@router.get("/payments")
def get_payments(user: AuthUser = Depends(current_user), db: Session = Depends(get_db)) -> dict:
    return {"payments": plans.list_payments(db, user.id)}


@router.post(
    "/checkout",
    status_code=201,
    dependencies=[Depends(require_allowed_origin), Depends(rate_limit("billing_checkout", 10, 60))],
)
def checkout(body: CheckoutIn, user: AuthUser = Depends(current_user), db: Session = Depends(get_db)) -> dict:
    payment = plans.create_checkout(db, user.id, body.plan, body.phone)
    db.commit()
    stub = get_settings().billing_stub_active
    return {
        "payment": payment,
        "provider": "stub",
        "stub": stub,
        "message": (
            "Test mode: no money moves. Confirm to activate Pro."
            if stub
            else "Payments are not live yet. You have not been charged."
        ),
    }


@router.post(
    "/payments/{payment_id}/confirm",
    dependencies=[Depends(require_allowed_origin), Depends(rate_limit("billing_confirm", 10, 60))],
)
def confirm_stub_payment(
    payment_id: UUID, user: AuthUser = Depends(current_user), db: Session = Depends(get_db)
) -> dict:
    """Stub only: marks the checkout paid without any money moving."""
    if not get_settings().billing_stub_active:
        raise Forbidden("Payments are not live yet.")
    payment = plans.mark_paid(db, user.id, payment_id)
    db.commit()
    return {"payment": payment, "plan": plans.plan_summary(db, user.id)}
