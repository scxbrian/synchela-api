from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.deps import (
    clear_session_cookie,
    current_user,
    require_allowed_origin,
    require_allowed_origin_or_native,
    set_session_cookie,
)
from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import AppError, Conflict, NotFound
from app.core.ratelimit import rate_limit
from app.schemas.auth import (
    ChangePasswordIn,
    DeleteAccountIn,
    LoginIn,
    ProfileUpdateIn,
    RegisterIn,
    TokenCreateIn,
)
from app.services import auth, email_verify, ledger_writes, password_reset
from app.services.auth import AuthUser

router = APIRouter(prefix="/auth", tags=["auth"])


def _user_body(db: Session, user: AuthUser, token: str | None = None) -> dict:
    body: dict = {"user": auth.get_profile(db, user.id)}
    if token is not None:
        body["token"] = token
    return body


@router.post(
    "/register",
    status_code=201,
    dependencies=[Depends(require_allowed_origin_or_native), Depends(rate_limit("auth_register", 5, 300))],
)
def register(
    body: RegisterIn,
    request: Request,
    response: Response,
    background: BackgroundTasks,
    db: Session = Depends(get_db),
) -> dict:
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
    pending = email_verify.issue(db, user_id)
    db.commit()
    if pending:
        background.add_task(email_verify.deliver, *pending)

    user, session_token = auth.login(db, body.email, body.password, request.headers.get("user-agent", ""))
    set_session_cookie(response, session_token)
    return _user_body(db, user, mobile_token)


@router.post(
    "/login",
    dependencies=[Depends(require_allowed_origin_or_native), Depends(rate_limit("auth_login", 10, 60))],
)
def login(body: LoginIn, request: Request, response: Response, db: Session = Depends(get_db)) -> dict:
    user, session_token = auth.login(db, body.email, body.password, request.headers.get("user-agent", ""))
    mobile_token = None
    if body.device_name:
        mobile_token = auth.create_api_token(db, user.id, body.device_name.strip(), scope="mobile")
        db.commit()
    set_session_cookie(response, session_token)
    return _user_body(db, user, mobile_token)

@router.post("/logout", dependencies=[Depends(require_allowed_origin)])
def logout(request: Request, response: Response, db: Session = Depends(get_db)) -> dict:
    token = request.cookies.get(get_settings().session_cookie_name)
    if token:
        auth.revoke_session(db, token)
        db.commit()
    clear_session_cookie(response)
    return {"ok": True}  # signing out twice is not an error


@router.get("/me")
def me(user: AuthUser = Depends(current_user), db: Session = Depends(get_db)) -> dict:
    return _user_body(db, user)


@router.patch("/me", dependencies=[Depends(require_allowed_origin)])
def update_me(
    body: ProfileUpdateIn,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Updates display_name and/or avatar_url. Send avatar_url: null to remove the photo."""
    fields = {key: getattr(body, key) for key in body.model_fields_set}
    if "display_name" in fields and fields["display_name"] is None:
        raise AppError("Enter a name.", fields={"display_name": "Enter a name."})
    try:
        auth.update_profile(db, user.id, fields)
    except ValueError as exc:
        raise AppError(str(exc)) from exc
    db.commit()
    return _user_body(db, user)


@router.post(
    "/change-password",
    dependencies=[Depends(require_allowed_origin), Depends(rate_limit("change_password", 5, 300))],
)
def change_password(
    body: ChangePasswordIn,
    request: Request,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    try:
        auth.change_password(
            db,
            user.id,
            body.current_password,
            body.new_password,
            keep_session_token=request.cookies.get(get_settings().session_cookie_name),
        )
    except ValueError as exc:
        raise AppError(str(exc), fields={"new_password": str(exc)}) from exc
    db.commit()
    return {"ok": True}


def _delete_account(body: DeleteAccountIn | None, response: Response, user: AuthUser, db: Session) -> dict:
    body = body or DeleteAccountIn()
    auth.confirm_account_deletion(db, user.id, body.password, body.confirm_email)
    ledger_writes.delete_user_account(db, user.id)
    db.commit()
    clear_session_cookie(response)
    return {"ok": True}


@router.delete(
    "/me",
    dependencies=[Depends(require_allowed_origin), Depends(rate_limit("delete_account", 5, 300))],
)
def delete_me(
    response: Response,
    body: DeleteAccountIn | None = None,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    return _delete_account(body, response, user, db)


@router.post(
    "/delete-account",
    dependencies=[Depends(require_allowed_origin), Depends(rate_limit("delete_account", 5, 300))],
)
def delete_account(
    response: Response,
    body: DeleteAccountIn | None = None,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    """Same as DELETE /auth/me, for clients that cannot send a body with DELETE."""
    return _delete_account(body, response, user, db)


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

# ---- email verification -------------------------------------------------------------------
class VerifyEmailIn(BaseModel):
    code: str = Field(min_length=4, max_length=12)


@router.post(
    "/email/send-code",
    dependencies=[Depends(require_allowed_origin), Depends(rate_limit("email_code", 6, 3600))],
)
def send_email_code(background: BackgroundTasks, user: AuthUser = Depends(current_user), db: Session = Depends(get_db)) -> dict:
    """Emails a new 6-digit code to the signed-in person's address."""
    try:
        pending = email_verify.issue(db, user.id)
    except email_verify.CodeError as exc:
        raise AppError(str(exc)) from exc
    db.commit()
    if pending is None:
        return {"ok": True, "already_verified": True}
    background.add_task(email_verify.deliver, *pending)
    return {"ok": True, "already_verified": False, "expires_in_minutes": email_verify.CODE_MINUTES}


@router.post(
    "/email/verify",
    dependencies=[Depends(require_allowed_origin), Depends(rate_limit("email_verify", 15, 600))],
)
def verify_email(body: VerifyEmailIn, user: AuthUser = Depends(current_user), db: Session = Depends(get_db)) -> dict:
    try:
        email_verify.check(db, user.id, body.code)
    except email_verify.CodeError as exc:
        db.commit()  # keep the wrong-guess count
        raise AppError(str(exc)) from exc
    db.commit()
    return _user_body(db, user)


# ---- forgot password ------------------------------------------------------------------------
class ForgotPasswordIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)


class ResetPasswordIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    code: str = Field(min_length=4, max_length=12)
    new_password: str = Field(min_length=1, max_length=256)


@router.post(
    "/password/forgot",
    dependencies=[Depends(require_allowed_origin_or_native), Depends(rate_limit("password_forgot", 5, 900))],
)
def forgot_password(body: ForgotPasswordIn, background: BackgroundTasks, db: Session = Depends(get_db)) -> dict:
    """Always the same answer, whether or not the email has an account."""
    pending = password_reset.request(db, body.email)
    db.commit()
    if pending:
        background.add_task(password_reset.deliver, *pending)
    return {"ok": True, "expires_in_minutes": password_reset.CODE_MINUTES}


@router.post(
    "/password/reset",
    dependencies=[Depends(require_allowed_origin_or_native), Depends(rate_limit("password_reset", 10, 900))],
)
def reset_password(body: ResetPasswordIn, db: Session = Depends(get_db)) -> dict:
    """Sets the new password and signs out everywhere; the caller then logs in with it."""
    try:
        password_reset.reset(db, body.email, body.code, body.new_password)
    except password_reset.ResetError as exc:
        db.commit()  # keep the wrong-guess count
        raise AppError(str(exc)) from exc
    except ValueError as exc:  # the new password broke a rule
        raise AppError(str(exc)) from exc
    db.commit()
    return {"ok": True}
