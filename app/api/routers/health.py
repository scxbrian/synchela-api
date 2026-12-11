from fastapi import APIRouter, Depends
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.db import get_db
from app.core.errors import ServiceUnavailable

router = APIRouter(tags=["health"])


@router.get("/health")
def health() -> dict[str, str]:
    """Liveness: the process is up. Touches nothing else, so it can never hang.

    `sms_parser` lets the app know when the server reads messages better than when they were
    first sent, so it can send those again (the server keeps no message text to re-read).
    """
    from app.services.intake import PARSER_VERSION

    return {"status": "ok", "sms_parser": PARSER_VERSION}


@router.get("/ready")
def ready(db: Session = Depends(get_db)) -> dict[str, str]:
    """Readiness: the process is up and the database answers."""
    try:
        db.execute(text("SELECT 1"))
    except SQLAlchemyError:
        raise ServiceUnavailable("The database is not reachable.") from None
    return {"status": "ready"}