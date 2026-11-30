from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import current_user, ingest_user, require_allowed_origin
from app.core.db import get_db
from app.core.errors import AppError
from app.core.ratelimit import rate_limit
from app.schemas.ingest import SmsIn
from app.services.auth import AuthUser
from app.services.intake import ingest_sms
from app.services.receipt_parser import parse_receipt_payload
from app.services.statement_parser import StatementParseError, import_pdf_statement

router = APIRouter(tags=["ingest"])


class ReceiptParseIn(BaseModel):
    qr_text: str | None = None
    raw_text: str | None = None


@router.post("/ingest/sms", dependencies=[Depends(rate_limit("ingest_sms", 60, 60))])
def ingest(body: SmsIn, user: AuthUser = Depends(ingest_user), db: Session = Depends(get_db)) -> dict:
    """Called by the phone's SMS forwarder. Every handled message answers 200, even duplicates
    and ones ignored on purpose, so the forwarder never retries something we already dealt with."""
    outcome = ingest_sms(db, user.id, body.sender, body.body, body.received_at)
    db.commit()  # the ledger's deferred balance check runs here
    return {
        "status": outcome.status,
        "transaction_id": str(outcome.transaction_id) if outcome.transaction_id else None,
        "reason": outcome.reason,
    }


@router.post(
    "/import/statement",
    status_code=201,
    dependencies=[Depends(require_allowed_origin), Depends(rate_limit("import_statement", 6, 60))],
)
async def import_statement(
    file: UploadFile = File(...),
    password: str | None = Form(default=None),
    account_id: UUID | None = Form(default=None),
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Zero-retention PDF statement import for M-Pesa and Kenyan bank statements."""
    pdf_bytes = await file.read()
    try:
        summary = import_pdf_statement(
            db,
            user.id,
            pdf_bytes,
            password=password or None,
            account_id=account_id,
        )
    except StatementParseError as exc:
        raise AppError(str(exc)) from exc

    db.commit()
    return {
        "provider": summary.provider,
        "account_id": summary.account_id,
        "account_name": summary.account_name,
        "parsed_rows": summary.parsed_rows,
        "imported": summary.imported,
        "duplicates_skipped": summary.duplicates_skipped,
        "failed_rows": summary.failed_rows,
        "latest_balance_minor": summary.latest_balance_minor,
    }


@router.post(
    "/import/receipt",
    dependencies=[Depends(require_allowed_origin), Depends(rate_limit("import_receipt", 20, 60))],
)
def parse_receipt(
    body: ReceiptParseIn,
    user: AuthUser = Depends(current_user),
) -> dict:
    """Zero-retention receipt & KRA eTIMS/TIMS QR parser."""
    parsed = parse_receipt_payload(qr_text=body.qr_text, raw_text=body.raw_text)
    return {
        "merchant": parsed.merchant,
        "total_minor": parsed.total_minor,
        "vat_minor": parsed.vat_minor,
        "occurred_on": parsed.occurred_on,
        "invoice_number": parsed.invoice_number,
        "qr_url": parsed.qr_url,
    }