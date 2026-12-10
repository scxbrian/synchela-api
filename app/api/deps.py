"""Request dependencies: who is calling, and is this request allowed to change anything."""

from fastapi import Depends, Request, Response
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import Forbidden, Unauthorized
from app.services import auth
from app.services.auth import AuthUser

SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class OriginNotAllowed(Forbidden):
    code = "origin_not_allowed"


def _bearer_token(request: Request) -> str | None:
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and token.strip():
        return token.strip()
    return None


def require_allowed_origin(request: Request) -> None:
    """CSRF defence for browser requests that change data.

    The session cookie is SameSite=Lax, which already stops most cross-site posts. This
    second layer checks the Origin header the browser attaches. Native mobile requests
    authenticate via Authorization: Bearer rather than cookies and are exempt from Origin
    checks. In production an empty APP_ORIGINS refuses everything else, failing closed.
    """
    if request.method in SAFE_METHODS:
        return
    settings = get_settings()
    # A bearer request is exempt only when it carries no session cookie. If it has one,
    # current_user authenticates by the cookie first, so the cookie is what a forged request
    # would ride on, and the Origin check must still apply.
    if _bearer_token(request) is not None and settings.session_cookie_name not in request.cookies:
        return
    _check_origin(request)


def require_allowed_origin_or_native(request: Request) -> None:
    """For sign-in and sign-up, which is where a native app gets its token.

    A native client sends neither an Origin header nor cookies. Every current browser attaches
    Origin to a POST, so a request without one is not a browser form being forged, and
    without a cookie there is no session to ride. Anything that looks like a browser still
    goes through the normal Origin check.
    """
    if request.method in SAFE_METHODS:
        return
    if request.headers.get("origin") is None and not request.cookies:
        return
    _check_origin(request)


def _check_origin(request: Request) -> None:
    settings = get_settings()
    allowed = settings.app_origin_list
    if not allowed and not settings.is_production:
        return  # local development convenience only
    if request.headers.get("origin") not in allowed:
        raise OriginNotAllowed("This request did not come from the web app.")


def set_session_cookie(response: Response, token: str) -> None:
    settings = get_settings()
    response.set_cookie(
        settings.session_cookie_name,
        token,
        max_age=int(auth.SESSION_MAX.total_seconds()),
        httponly=True,  # JavaScript can never read it, so an XSS bug cannot steal it
        secure=settings.use_secure_cookies,
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    settings = get_settings()
    # Same attributes as when it was set, or browsers ignore the deletion of a __Host- cookie.
    response.set_cookie(
        settings.session_cookie_name, "", max_age=0, httponly=True,
        secure=settings.use_secure_cookies, samesite="lax", path="/",
    )


def current_user(request: Request, db: Session = Depends(get_db)) -> AuthUser:
    cookie_token = request.cookies.get(get_settings().session_cookie_name)
    if cookie_token:
        user = auth.authenticate_session(db, cookie_token)
        if user is not None:
            db.commit()  # persists the occasional "last seen" update
            return user

    bearer = _bearer_token(request)
    if bearer:
        user = auth.authenticate_api_token(db, bearer, "mobile")
        if user is not None:
            db.commit()
            return user

    raise Unauthorized("Sign in required.")


def ingest_user(request: Request, db: Session = Depends(get_db)) -> AuthUser:
    """Authenticates the phone's forwarder or mobile app by bearer token. Cookies are never accepted."""
    bearer = _bearer_token(request)
    user = None
    if bearer:
        user = auth.authenticate_api_token(db, bearer, "ingest") or auth.authenticate_api_token(
            db, bearer, "mobile"
        )
    if user is None:
        raise Unauthorized("A valid ingest or mobile token is required.")
    db.commit()
    return user