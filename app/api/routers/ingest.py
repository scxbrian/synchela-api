import logging
from dataclasses import asdict
from datetime import UTC, datetime
from threading import Lock
from uuid import UUID, uuid4

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, UploadFile
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.api.deps import current_user, ingest_user, require_allowed_origin
from app.core.db import get_db, get_sessionmaker
from app.core.errors import AppError
from app.core.ratelimit import rate_limit
from app.schemas.ingest import SmsBatchIn, SmsIn
from app.services import plans
from app.services.auth import AuthUser
from app.services.intake import ingest_sms
from app.services.receipt_parser import parse_receipt_payload
from app.services.statement_parser import (
    StatementParseError,
    create_provider_request,
    import_pdf_statement,
    list_supported_providers,
)

router = APIRouter(tags=["ingest"])
logger = logging.getLogger(__name__)

_IMPORT_JOBS: dict[str, dict] = {}
_JOBS_LOCK = Lock()


def _prune_old_jobs() -> None:
    now = datetime.now(UTC).timestamp()
    stale = [jid for jid, j in _IMPORT_JOBS.items() if now - j["created_ts"] > 3600]
    for jid in stale:
        _IMPORT_JOBS.pop(jid, None)


def _run_statement_job(
    job_id: str,
    user_id: UUID,
    pdf_bytes: bytes,
    provider_key: str,
    password: str | None,
    account_id: UUID | None,
) -> None:
    def on_progress(stage: str, pct: int) -> None:
        with _JOBS_LOCK:
            if job_id in _IMPORT_JOBS:
                _IMPORT_JOBS[job_id]["stage"] = stage
                _IMPORT_JOBS[job_id]["progress"] = pct

    SessionLocal = get_sessionmaker()
    with SessionLocal() as db:
        try:
            summary = import_pdf_statement(
                db,
                user_id,
                pdf_bytes,
                provider_key=provider_key,
                password=password,
                account_id=account_id,
                on_progress=on_progress,
            )
            plans.record_statement_import(db, user_id, summary.provider, summary.imported)
            db.commit()
            with _JOBS_LOCK:
                if job_id in _IMPORT_JOBS:
                    _IMPORT_JOBS[job_id].update(
                        {
                            "status": "done",
                            "stage": "Import complete",
                            "progress": 100,
                            "result": {
                                "provider": summary.provider,
                                "account_id": summary.account_id,
                                "account_name": summary.account_name,
                                "parsed_rows": summary.parsed_rows,
                                "imported": summary.imported,
                                "overwritten": summary.overwritten,
                                "duplicates_skipped": summary.duplicates_skipped,
                                "failed_rows": summary.failed_rows,
                                "latest_balance_minor": summary.latest_balance_minor,
                            },
                        }
                    )
        except Exception as exc:
            db.rollback()
            logger.exception("Statement import job %s failed", job_id)
            msg = (
                str(exc)
                if isinstance(exc, StatementParseError)
                else f"Import error ({type(exc).__name__}): {str(exc)[:180]}"
            )
            with _JOBS_LOCK:
                if job_id in _IMPORT_JOBS:
                    _IMPORT_JOBS[job_id].update(
                        {
                            "status": "failed",
                            "stage": "Import failed",
                            "progress": 100,
                            "error": msg,
                        }
                    )


class ReceiptParseIn(BaseModel):
    qr_text: str | None = None
    raw_text: str | None = None


@router.post("/ingest/sms", dependencies=[Depends(rate_limit("ingest_sms", 60, 60))])
def ingest(body: SmsIn, user: AuthUser = Depends(ingest_user), db: Session = Depends(get_db)) -> dict:
    outcome = ingest_sms(db, user.id, body.sender, body.body, body.received_at)
    db.commit()
    return {
        "status": outcome.status,
        "transaction_id": str(outcome.transaction_id) if outcome.transaction_id else None,
        "reason": outcome.reason,
    }


@router.post("/ingest/sms/batch", dependencies=[Depends(rate_limit("ingest_sms_batch", 30, 60))])
def ingest_batch(body: SmsBatchIn, user: AuthUser = Depends(ingest_user), db: Session = Depends(get_db)) -> dict:
    """Ingests each message on its own savepoint, so one bad message never loses the rest.

    Answers one result per message, in the order sent. "error" means that message failed on
    the server; the others in the batch are kept either way.
    """
    results = []
    for message in body.messages:
        try:
            with db.begin_nested():
                outcome = ingest_sms(db, user.id, message.sender, message.body, message.received_at)
            results.append(
                {
                    "status": outcome.status,
                    "transaction_id": str(outcome.transaction_id) if outcome.transaction_id else None,
                    "reason": outcome.reason,
                }
            )
        except Exception:
            logger.exception("SMS in a batch failed to ingest")
            results.append({"status": "error", "transaction_id": None, "reason": "server_error"})
    db.commit()
    return {"results": results}


@router.get("/import/providers")
def import_providers(user: AuthUser = Depends(current_user)) -> dict:
    return {"providers": list_supported_providers()}


@router.post(
    "/import/statement",
    status_code=202,
    dependencies=[Depends(require_allowed_origin), Depends(rate_limit("import_statement", 6, 60))],
)
async def import_statement(
    background_tasks: BackgroundTasks,
    provider_key: str = Form(default="auto"),
    file: UploadFile = File(...),
    password: str | None = Form(default=None),
    account_id: UUID | None = Form(default=None),
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    plans.check_statement_quota(db, user.id)
    pdf_bytes = await file.read()
    if not pdf_bytes:
        raise AppError("Uploaded PDF is empty.")

    job_id = str(uuid4())
    with _JOBS_LOCK:
        _prune_old_jobs()
        _IMPORT_JOBS[job_id] = {
            "job_id": job_id,
            "user_id": str(user.id),
            "filename": (file.filename or "statement.pdf")[:120],
            "status": "processing",
            "stage": "Queued on server…",
            "progress": 5,
            "created_ts": datetime.now(UTC).timestamp(),
            "result": None,
            "error": None,
        }

    background_tasks.add_task(
        _run_statement_job,
        job_id,
        user.id,
        pdf_bytes,
        provider_key.strip().lower(),
        password or None,
        account_id,
    )
    return {
        "job_id": job_id,
        "status": "processing",
        "stage": "Queued on server…",
        "progress": 5,
    }


@router.get("/import/jobs/{job_id}")
def get_import_job(job_id: str, user: AuthUser = Depends(current_user)) -> dict:
    with _JOBS_LOCK:
        job = _IMPORT_JOBS.get(job_id)
        if not job or job["user_id"] != str(user.id):
            raise AppError("Import job not found.", status_code=404)
        return {k: v for k, v in job.items() if k not in ("user_id", "created_ts")}


@router.post(
    "/import/provider-requests",
    status_code=201,
    dependencies=[Depends(require_allowed_origin), Depends(rate_limit("provider_requests", 5, 300))],
)
async def request_provider(
    category: str = Form(...),
    institution_name: str = Form(...),
    notes: str | None = Form(default=None),
    file: UploadFile | None = File(default=None),
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    pdf_bytes = await file.read() if file is not None else None
    try:
        req_id = create_provider_request(
            db,
            user.id,
            category=category,
            institution_name=institution_name,
            notes=notes,
            pdf_bytes=pdf_bytes,
        )
    except StatementParseError as exc:
        raise AppError(str(exc)) from exc

    db.commit()
    return {"id": req_id, "status": "queued"}


@router.post(
    "/import/receipt",
    dependencies=[Depends(require_allowed_origin), Depends(rate_limit("import_receipt", 30, 60))],
)
def parse_receipt(
    body: ReceiptParseIn, user: AuthUser = Depends(current_user), db: Session = Depends(get_db)
) -> dict:
    plans.require_pro(db, user.id, "Receipt scanning")
    try:
        # asdict: a dataclass against the `-> dict` annotation failed response validation (500).
        return asdict(parse_receipt_payload(qr_text=body.qr_text, raw_text=body.raw_text))
    except ValueError as exc:
        raise AppError(str(exc)) from exc