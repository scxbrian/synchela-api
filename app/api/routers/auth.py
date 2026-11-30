from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import clear_session_cookie, current_user, require_allowed_origin, set_session_cookie
from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import AppError, Conflict, NotFound
from app.core.ratelimit import rate_limit
from app.schemas.auth import LoginIn, RegisterIn, TokenCreateIn
from app.services import auth, ledger_writes
from app.services.auth import AuthUser

router = APIRouter(prefix="/auth", tags=["auth"])


def _user_body(user: AuthUser, token: str | None = None) -> dict:
    body: dict = {"user": {"id": str(user.id), "email": user.email, "display_name": user.display_name}}
    if token is not None:
        body["token"] = token
    return body


@router.post(
    "/register",
    status_code=201,
    dependencies=[Depends(require_allowed_origin), Depends(rate_limit("auth_register", 5, 300))],
)
def register(body: RegisterIn, request: Request, response: Response, db: Session = Depends(get_db)) -> dict:
    try:
        user_id = auth.create_user(db, body.email, body.display_name, body.password)
    except ValueError as exc:
        raise AppError(str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise Conflict("An account with that email already exists.") from exc

    mobile_token = None
    if body.device_name:
        mobile_token = auth.create_api_token(db, user_id, body.device_name.strip(), scope="mobile")
    db.commit()

    user, session_token = auth.login(db, body.email, body.password, request.headers.get("user-agent", ""))
    set_session_cookie(response, session_token)
    return _user_body(user, mobile_token)


@router.post(
    "/login",
    dependencies=[Depends(require_allowed_origin), Depends(rate_limit("auth_login", 10, 60))],
)
def login(body: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)) -> dict:
    user, session_token = auth.login(db, body.email, body.password, request.headers.get("user-agent", ""))
    mobile_token = None
    if body.device_name:
        mobile_token = auth.create_api_token(db, user.id, body.device_name.strip(), scope="mobile")
        db.commit()
    set_session_cookie(response, session_token)
    return _user_body(user, mobile_token)

@router.post("/logout", dependencies=[Depends(require_allowed_origin)])
def logout(request: Request, response: Response, db: Session = Depends(get_db)) -> dict:
    token = request.cookies.get(get_settings().session_cookie_name)
    if token:
        auth.revoke_session(db, token)
        db.commit()
    clear_session_cookie(response)
    return {"ok": True}  # signing out twice is not an error


@router.get("/me")
def me(user: AuthUser = Depends(current_user)) -> dict:
    return _user_body(user)


@router.delete("/me", dependencies=[Depends(require_allowed_origin)])
def delete_me(
    response: Response,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    ledger_writes.delete_user_account(db, user.id)
    db.commit()
    clear_session_cookie(response)
    return {"ok": True}


@router.post("/tokens", status_code=201, dependencies=[Depends(require_allowed_origin)])
def create_token(
    body: TokenCreateIn,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    clean_name = body.name.strip()
    if not clean_name:
        raise AppError("Token name is required.")
    token = auth.create_api_token(db, user.id, clean_name, scope=body.scope)
    db.commit()
    return {"name": clean_name, "scope": body.scope, "token": token}


@router.delete("/tokens/{name}", dependencies=[Depends(require_allowed_origin)])
def revoke_token(
    name: str,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    if not auth.revoke_api_token(db, user.id, name):
        raise NotFound("Token not found.")
    db.commit()
    return {"ok": True}