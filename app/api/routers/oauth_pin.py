"""Google & Apple OAuth flows plus App PIN setup/verification."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from urllib.parse import urlencode
from urllib.request import Request as UrlRequest
from urllib.request import urlopen

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.api.deps import current_user, require_allowed_origin, set_session_cookie
from app.core import security
from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import AppError, Unauthorized
from app.core.ratelimit import rate_limit
from app.services import auth
from app.services.auth import AuthUser

router = APIRouter(tags=["auth-oauth-pin"])

STATE_COOKIE = "synchela_oauth_state"


class PinSetIn(BaseModel):
    pin: str = Field(min_length=4, max_length=6)


class PinVerifyIn(BaseModel):
    pin: str = Field(min_length=4, max_length=6)


def _signing_key() -> bytes:
    secret = get_settings().session_secret
    if secret:
        return secret.encode("utf-8")
    return hashlib.sha256(get_settings().database_url.encode("utf-8")).digest()


def _sign_state(provider: str) -> str:
    payload = {"p": provider, "n": secrets.token_urlsafe(12), "exp": int(time.time()) + 600}
    raw = base64.urlsafe_b64encode(json.dumps(payload).encode("utf-8")).decode("ascii")
    sig = hmac.new(_signing_key(), raw.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


def _verify_state(cookie_val: str | None, state_param: str | None, provider: str) -> None:
    if not cookie_val or not state_param or cookie_val != state_param:
        raise Unauthorized("Invalid or expired OAuth state.")
    parts = state_param.split(".", 1)
    if len(parts) != 2:
        raise Unauthorized("Malformed OAuth state.")
    raw, sig = parts
    expected = hmac.new(_signing_key(), raw.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        raise Unauthorized("OAuth state signature mismatch.")
    try:
        data = json.loads(base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8"))
        if not isinstance(data, dict):
            raise Unauthorized("Malformed OAuth state.")
        signed_provider = data.get("p")
        # `.get("exp", 0)` only defaults an ABSENT key: an explicit null, or any
        # non-numeric value, reached int() and raised, turning a failed verification
        # into a 500. The signature has already matched at this point, so this is
        # defensive, but it must still fail as an authorization error.
        expires_at = int(data.get("exp") or 0)
    except Unauthorized:
        raise
    except (ValueError, TypeError) as exc:
        raise Unauthorized("Malformed OAuth state.") from exc
    if signed_provider != provider or expires_at < int(time.time()):
        raise Unauthorized("OAuth state expired.")


def _default_redirect_uri(request: Request, provider: str) -> str:
    return str(request.url_for("oauth_callback", provider=provider))


def _frontend_redirect(path_or_url: str) -> str:
    base = (get_settings().frontend_url or "").strip().rstrip("/")
    if not base:
        return "/"
    return f"{base}{path_or_url if path_or_url.startswith('/') else '/' + path_or_url}"


def _exchange_google_code(code: str, redirect_uri: str) -> dict:
    s = get_settings()
    if not s.google_client_id or not s.google_client_secret:
        raise AppError("Google OAuth is not configured on the server.")
    body = urlencode(
        {
            "code": code,
            "client_id": s.google_client_id,
            "client_secret": s.google_client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }
    ).encode("utf-8")
    req = UrlRequest(
        "https://oauth2.googleapis.com/token",
        data=body,
        headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
        method="POST",
    )
    with urlopen(req, timeout=10) as resp:
        tokens = json.loads(resp.read().decode("utf-8"))

    access_token = tokens.get("access_token") if isinstance(tokens, dict) else None
    if not access_token:
        raise Unauthorized("Google token exchange failed.")
    info_req = UrlRequest(
        "https://www.googleapis.com/oauth2/v3/userinfo",
        headers={"Authorization": f"Bearer {access_token}"},
    )
    with urlopen(info_req, timeout=10) as info_resp:
        info = json.loads(info_resp.read().decode("utf-8"))
    if not isinstance(info, dict):
        raise Unauthorized("Invalid Google userinfo response.")
    return info


def _decode_jwt_payload_unverified(jwt_token: str) -> dict:
    parts = jwt_token.split(".")
    if len(parts) != 3:
        raise Unauthorized("Invalid ID token.")
    padded = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise Unauthorized("Invalid ID token payload.") from exc
    if not isinstance(payload, dict):
        raise Unauthorized("Invalid ID token payload.")
    return payload


@router.get("/auth/oauth/{provider}/start", dependencies=[Depends(rate_limit("oauth_start", 20, 60))])
def oauth_start(provider: str, request: Request) -> RedirectResponse:
    if provider not in ("google", "apple"):
        raise AppError("Unsupported OAuth provider.")

    state = _sign_state(provider)
    s = get_settings()
    redirect_uri = (
        s.google_redirect_uri if provider == "google" and s.google_redirect_uri else
        s.apple_redirect_uri if provider == "apple" and s.apple_redirect_uri else
        _default_redirect_uri(request, provider)
    )

    if provider == "google":
        if not s.google_client_id:
            raise AppError("Google OAuth is not configured.")
        auth_url = "https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(
            {
                "client_id": s.google_client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": "openid email profile",
                "state": state,
                "access_type": "online",
                "prompt": "select_account",
            }
        )
    else:
        if not s.apple_client_id:
            raise AppError("Apple Sign-In is not configured.")
        auth_url = "https://appleid.apple.com/auth/authorize?" + urlencode(
            {
                "client_id": s.apple_client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code id_token",
                "response_mode": "form_post",
                "scope": "name email",
                "state": state,
            }
        )

    resp = RedirectResponse(url=auth_url, status_code=302)
    resp.set_cookie(
        STATE_COOKIE,
        state,
        max_age=600,
        httponly=True,
        secure=s.use_secure_cookies,
        samesite="lax",
        path="/",
    )
    return resp


@router.api_route(
    "/auth/oauth/{provider}/callback",
    name="oauth_callback",
    methods=["GET", "POST"],
    dependencies=[Depends(rate_limit("oauth_callback", 20, 60))],
)
async def oauth_callback(
    provider: str,
    request: Request,
    db: Session = Depends(get_db),
    code: str | None = Query(default=None),
    id_token: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> RedirectResponse:
    if provider not in ("google", "apple"):
        raise AppError("Unsupported OAuth provider.")

    form_user_name: str | None = None
    if request.method == "POST":
        form = await request.form()
        code = code or (str(form.get("code")) if form.get("code") else None)
        id_token = id_token or (str(form.get("id_token")) if form.get("id_token") else None)
        state = state or (str(form.get("state")) if form.get("state") else None)
        error = error or (str(form.get("error")) if form.get("error") else None)
        raw_user = form.get("user")
        if isinstance(raw_user, str) and raw_user.strip():
            try:
                parsed_user = json.loads(raw_user)
                if isinstance(parsed_user, dict):
                    name_obj = parsed_user.get("name")
                    given = name_obj.get("firstName", "") if isinstance(name_obj, dict) else ""
                    family = name_obj.get("lastName", "") if isinstance(name_obj, dict) else ""
                    form_user_name = f"{given} {family}".strip() or None
            except ValueError:
                pass

    if error:
        target = _frontend_redirect(f"/#login?oauth_error={urlencode({'e': error})[2:]}")
        return RedirectResponse(url=target, status_code=302)

    _verify_state(request.cookies.get(STATE_COOKIE), state, provider)

    if provider == "google":
        if not code:
            raise Unauthorized("Missing Google authorization code.")
        s = get_settings()
        redirect_uri = s.google_redirect_uri or _default_redirect_uri(request, "google")
        info = _exchange_google_code(code, redirect_uri)
        if not info.get("email_verified"):
            raise Unauthorized("Google account email is not verified.")
        sub = str(info.get("sub") or "")
        email = info.get("email")
        name = info.get("name")
    else:
        # Apple Sign-In: decode id_token claims; note production should also verify signature against
        # Apple's JWKS keys and client_secret JWT on token exchange.
        if not id_token and not code:
            raise Unauthorized("Missing Apple identity token or code.")
        claims = _decode_jwt_payload_unverified(id_token) if id_token else {}
        sub = str(claims.get("sub") or code or "")
        email = claims.get("email")
        name = form_user_name

    user = auth.get_or_create_oauth_user(db, provider, sub, email, name)
    session_token = security.new_token()
    db.execute(
        text(
            "INSERT INTO sessions (user_id, token_hash, expires_at, user_agent)"
            " VALUES (:u, :h, now() + :max, :ua)"
        ),
        {
            "u": user.id,
            "h": security.hash_token(session_token),
            "max": auth.SESSION_MAX,
            "ua": (request.headers.get("user-agent", "")[:255]) or None,
        },
    )
    resp = RedirectResponse(url=_frontend_redirect("/#overview"), status_code=302)
    resp.delete_cookie(STATE_COOKIE, path="/")
    set_session_cookie(resp, session_token)
    db.commit()
    return resp


@router.post("/auth/pin/set", dependencies=[Depends(require_allowed_origin), Depends(rate_limit("pin_set", 10, 60))])
def set_pin(
    body: PinSetIn,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    try:
        auth.set_user_pin(db, user.id, body.pin)
    except ValueError as exc:
        raise AppError(str(exc)) from exc
    db.commit()
    return {"ok": True, "pin_enabled": True}


@router.post("/auth/pin/verify", dependencies=[Depends(require_allowed_origin), Depends(rate_limit("pin_verify", 15, 60))])
def verify_pin(
    body: PinVerifyIn,
    user: AuthUser = Depends(current_user),
    db: Session = Depends(get_db),
) -> dict:
    ok = auth.verify_user_pin(db, user.id, body.pin)
    db.commit()
    if not ok:
        raise Unauthorized("Incorrect PIN.")
    return {"ok": True, "unlocked": True}