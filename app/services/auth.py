"""Accounts, sessions and API tokens.

Only `login` commits by itself: a failed attempt must be recorded even though the request
then fails, otherwise the lockout could never count. Everything else leaves committing to
the caller.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from sqlalchemy import text

from app.core import security
from app.core.errors import TooManyRequests, Unauthorized, WrongPassword
from app.services import chart

SESSION_IDLE = timedelta(minutes=15)  # signed out after this long without use
SESSION_MAX = timedelta(hours=24)  # and never stays signed in longer than this
TOUCH_EVERY = timedelta(minutes=2)  # how often "last seen" is written, to keep writes rare
MAX_FAILURES = 5
FAILURE_WINDOW = timedelta(minutes=15)

BAD_CREDENTIALS = "Email or password is incorrect."  # the same words for every failure


@dataclass(frozen=True)
class AuthUser:
    id: UUID
    email: str
    display_name: str


def normalise_email(email: str) -> str:
    return email.strip().lower()


# ---- accounts -----------------------------------------------------------------------------
def create_user(db: Any, email: str, display_name: str, password: str) -> UUID:
    email = normalise_email(email)
    if "@" not in email or len(email) > 254:
        raise ValueError("Enter a valid email address.")
    if not display_name.strip():
        raise ValueError("Enter a name.")
    security.validate_password(password, email, display_name)
    user_id = db.execute(
        text("INSERT INTO users (email, display_name, password_hash) VALUES (:e, :n, :h) RETURNING id"),
        {"e": email, "n": display_name.strip(), "h": security.hash_password(password)},
    ).scalar_one()
    chart.seed_default_categories(db, user_id)
    return user_id

AVATAR_MAX_CHARS = 200_000


def get_profile(db: Any, user_id: UUID) -> dict[str, Any]:
    """The user object every auth response returns."""
    row = db.execute(
        text(
            "SELECT id, email, display_name, avatar_url, password_hash IS NOT NULL AS has_password,"
            " onboarding_goal, onboarding_completed_at, heard_from, email_verified_at FROM users WHERE id = :u"
        ),
        {"u": user_id},
    ).one()
    return {
        "id": str(row.id),
        "email": row.email,
        "display_name": row.display_name,
        "avatar_url": row.avatar_url,
        "has_password": bool(row.has_password),
        "email_verified": row.email_verified_at is not None,
        "onboarding": {
            "goal": row.onboarding_goal,
            "completed": row.onboarding_completed_at is not None,
            "heard_from": row.heard_from,
        },
    }


def update_profile(db: Any, user_id: UUID, fields: dict[str, Any]) -> None:
    """Applies only the keys present in `fields`: display_name and/or avatar_url (None removes it)."""
    sets: list[str] = []
    params: dict[str, Any] = {"u": user_id}
    if "display_name" in fields:
        name = (fields["display_name"] or "").strip()
        if not name:
            raise ValueError("Enter a name.")
        sets.append("display_name = :n")
        params["n"] = name
    if "avatar_url" in fields:
        url = fields["avatar_url"]
        if url is not None:
            url = url.strip()
            if not url.startswith(("data:image/", "https://")):
                raise ValueError("The photo must be an image.")
            if len(url) > AVATAR_MAX_CHARS:
                raise ValueError("That photo is too large. Choose a smaller one.")
        sets.append("avatar_url = :a")
        params["a"] = url or None
    if "onboarding_goal" in fields:
        sets.append("onboarding_goal = :g")
        params["g"] = fields["onboarding_goal"]
    if fields.get("heard_from"):
        # First answer wins, so attribution reflects sign-up, not a later edit.
        detail = (fields.get("heard_from_detail") or "").strip() or None
        sets.append("heard_from = COALESCE(heard_from, :hf)")
        sets.append("heard_from_detail = CASE WHEN heard_from IS NULL THEN :hfd ELSE heard_from_detail END")
        params["hf"] = fields["heard_from"]
        params["hfd"] = detail
    if fields.get("onboarding_completed") is True:
        sets.append("onboarding_completed_at = COALESCE(onboarding_completed_at, now())")
    if sets:
        db.execute(text(f"UPDATE users SET {', '.join(sets)} WHERE id = :u"), params)


def change_password(
    db: Any, user_id: UUID, current_password: str, new_password: str, keep_session_token: str | None
) -> None:
    """Verifies the current password, stores the new one, and signs out every other browser.

    Accounts created through Google have no password; they cannot set one here, because a
    stolen session would otherwise be enough to take the account over. Device tokens are
    left alone: they are listed and revoked separately.
    """
    row = db.execute(text("SELECT email, password_hash FROM users WHERE id = :u"), {"u": user_id}).one()
    if row.password_hash is None:
        raise ValueError("This account signs in with Google and has no password to change.")
    if not security.verify_password(row.password_hash, current_password):
        raise WrongPassword("Your current password is incorrect.")
    security.validate_password(new_password, row.email)
    db.execute(
        text("UPDATE users SET password_hash = :h WHERE id = :u"),
        {"h": security.hash_password(new_password), "u": user_id},
    )
    keep_hash = security.hash_token(keep_session_token) if keep_session_token else ""
    db.execute(
        text(
            "UPDATE sessions SET revoked_at = now()"
            " WHERE user_id = :u AND revoked_at IS NULL AND token_hash <> :k"
        ),
        {"u": user_id, "k": keep_hash},
    )


def confirm_account_deletion(db: Any, user_id: UUID, password: str | None, confirm_email: str | None) -> None:
    """Proves the person, not only their token, wants the account gone.

    Password accounts must give the password. Google-only accounts must type their email.
    """
    row = db.execute(text("SELECT email, password_hash FROM users WHERE id = :u"), {"u": user_id}).one()
    if row.password_hash is not None:
        if not password or not security.verify_password(row.password_hash, password):
            raise WrongPassword("Your password is incorrect.")
        return
    if not confirm_email or normalise_email(confirm_email) != normalise_email(row.email):
        raise WrongPassword("Type this account's email address to confirm.")


def revoke_all_sessions(db: Any, user_id: UUID) -> int:
    result = db.execute(
        text("UPDATE sessions SET revoked_at = now() WHERE user_id = :u AND revoked_at IS NULL"), {"u": user_id}
    )
    return result.rowcount


def set_password(db: Any, email: str, password: str) -> None:
    """Changes the password and signs the user out everywhere."""
    email = normalise_email(email)
    security.validate_password(password, email)
    user_id = db.execute(text("SELECT id FROM users WHERE lower(email) = :e"), {"e": email}).scalar_one_or_none()
    if user_id is None:
        raise LookupError("No such user.")
    db.execute(
        text("UPDATE users SET password_hash = :h WHERE id = :u"),
        {"h": security.hash_password(password), "u": user_id},
    )
    revoke_all_sessions(db, user_id)


# ---- login --------------------------------------------------------------------------------
def _locked_out(db: Any, email: str) -> bool:
    failures = db.execute(
        text(
            "SELECT count(*) FROM login_attempts WHERE email = :e AND NOT succeeded"
            " AND attempted_at > now() - :window"
            " AND attempted_at > COALESCE((SELECT max(attempted_at) FROM login_attempts"
            "                              WHERE email = :e AND succeeded), CAST('-infinity' AS timestamptz))"
        ),
        {"e": email, "window": FAILURE_WINDOW},
    ).scalar_one()
    return failures >= MAX_FAILURES


def _record_attempt(db: Any, email: str, succeeded: bool) -> None:
    db.execute(
        text("INSERT INTO login_attempts (email, succeeded) VALUES (:e, :s)"), {"e": email, "s": succeeded}
    )


def login(db: Any, email: str, password: str, user_agent: str = "") -> tuple[AuthUser, str]:
    """Returns the user and a new session token, or raises Unauthorized / TooManyRequests."""
    email = normalise_email(email)

    if _locked_out(db, email):
        # Checked BEFORE the password, so guessing during a lockout learns nothing.
        raise TooManyRequests("Too many failed attempts. Try again in 15 minutes.")

    row = db.execute(
        text("SELECT id, email, display_name, password_hash, is_active FROM users WHERE lower(email) = :e"),
        {"e": email},
    ).one_or_none()

    correct = security.verify_password(row.password_hash if row else None, password)
    if not (row and row.is_active and correct):
        _record_attempt(db, email, False)
        db.commit()
        raise Unauthorized(BAD_CREDENTIALS)

    if security.needs_rehash(row.password_hash):  # quietly upgrade old hashes
        db.execute(
            text("UPDATE users SET password_hash = :h WHERE id = :u"),
            {"h": security.hash_password(password), "u": row.id},
        )

    token = security.new_token()
    db.execute(
        text(
            "INSERT INTO sessions (user_id, token_hash, expires_at, user_agent)"
            " VALUES (:u, :h, now() + :max, :ua)"
        ),
        {"u": row.id, "h": security.hash_token(token), "max": SESSION_MAX, "ua": user_agent[:255] or None},
    )
    _record_attempt(db, email, True)
    db.commit()
    return AuthUser(row.id, row.email, row.display_name), token


# ---- sessions -----------------------------------------------------------------------------
def authenticate_session(db: Any, token: str) -> AuthUser | None:
    row = db.execute(
        text(
            "SELECT s.id AS session_id, u.id, u.email, u.display_name"
            " FROM sessions s JOIN users u ON u.id = s.user_id"
            " WHERE s.token_hash = :h AND s.revoked_at IS NULL AND s.expires_at > now()"
            "   AND s.last_seen_at > now() - :idle AND u.is_active"
        ),
        {"h": security.hash_token(token), "idle": SESSION_IDLE},
    ).one_or_none()
    if row is None:
        return None
    db.execute(
        text("UPDATE sessions SET last_seen_at = now() WHERE id = :s AND last_seen_at < now() - :touch"),
        {"s": row.session_id, "touch": TOUCH_EVERY},
    )
    return AuthUser(row.id, row.email, row.display_name)


def revoke_session(db: Any, token: str) -> None:
    db.execute(
        text("UPDATE sessions SET revoked_at = now() WHERE token_hash = :h AND revoked_at IS NULL"),
        {"h": security.hash_token(token)},
    )

PIN_MAX_FAILURES = 5
PIN_LOCK_DURATION = timedelta(minutes=15)


def set_user_pin(db: Any, user_id: UUID, pin: str) -> None:
    clean = pin.strip()
    if not clean.isdigit() or not (4 <= len(clean) <= 6):
        raise ValueError("PIN must be 4 to 6 digits.")
    db.execute(
        text(
            "UPDATE users SET pin_hash = :h, pin_failed_attempts = 0, pin_locked_until = NULL"
            " WHERE id = :u"
        ),
        {"h": security.hash_password(clean), "u": user_id},
    )


def verify_user_pin(db: Any, user_id: UUID, pin: str) -> bool:
    row = db.execute(
        text("SELECT pin_hash, pin_failed_attempts, pin_locked_until FROM users WHERE id = :u"),
        {"u": user_id},
    ).one_or_none()
    if row is None or not row.pin_hash:
        raise Unauthorized("No App PIN is set on this account.")

    now = datetime.now(UTC)
    if row.pin_locked_until is not None and row.pin_locked_until > now:
        raise TooManyRequests("Too many PIN attempts. Try again in 15 minutes.")

    clean = pin.strip()
    if security.verify_password(row.pin_hash, clean):
        db.execute(
            text("UPDATE users SET pin_failed_attempts = 0, pin_locked_until = NULL WHERE id = :u"),
            {"u": user_id},
        )
        return True

    attempts = int(row.pin_failed_attempts or 0) + 1
    locked_until = now + PIN_LOCK_DURATION if attempts >= PIN_MAX_FAILURES else None
    db.execute(
        text(
            "UPDATE users SET pin_failed_attempts = :a, pin_locked_until = :l WHERE id = :u"
        ),
        {"a": attempts, "l": locked_until, "u": user_id},
    )
    return False


def get_or_create_oauth_user(
    db: Any,
    provider: str,
    provider_sub: str,
    email: str | None,
    display_name: str | None,
) -> AuthUser:
    clean_sub = provider_sub.strip()
    if not clean_sub:
        raise ValueError("Missing OAuth subject identifier.")

    linked = db.execute(
        text(
            "SELECT u.id, u.email, u.display_name, u.is_active"
            " FROM oauth_identities oi JOIN users u ON u.id = oi.user_id"
            " WHERE oi.provider = :p AND oi.provider_sub = :s"
        ),
        {"p": provider, "s": clean_sub},
    ).one_or_none()
    if linked is not None:
        if not linked.is_active:
            raise Unauthorized("Account is inactive.")
        return AuthUser(linked.id, linked.email, linked.display_name)

    norm_email = normalise_email(email) if email else None
    user_row = None
    if norm_email:
        user_row = db.execute(
            text("SELECT id, email, display_name, is_active FROM users WHERE lower(email) = :e"),
            {"e": norm_email},
        ).one_or_none()

    if user_row is not None:
        if not user_row.is_active:
            raise Unauthorized("Account is inactive.")
        user_id = user_row.id
        _claim_by_verified_email(db, user_id)
        resolved_email = user_row.email
        resolved_name = user_row.display_name
    else:
        resolved_email = norm_email or f"{provider}_{clean_sub}@oauth.synchela.local"
        resolved_name = (display_name or "").strip() or (resolved_email.split("@")[0].replace(".", " ").title())
        user_id = db.execute(
            text(
                "INSERT INTO users (email, display_name, password_hash, email_verified_at)"
                " VALUES (:e, :n, NULL, CASE WHEN :verified THEN now() END) RETURNING id"
            ),
            {"e": resolved_email, "n": resolved_name, "verified": norm_email is not None},
        ).scalar_one()
        chart.seed_default_categories(db, user_id)

    db.execute(
        text(
            "INSERT INTO oauth_identities (user_id, provider, provider_sub, email)"
            " VALUES (:u, :p, :s, :e)"
            " ON CONFLICT (provider, provider_sub) DO NOTHING"
        ),
        {"u": user_id, "p": provider, "s": clean_sub, "e": norm_email},
    )
    return AuthUser(user_id, resolved_email, resolved_name)
def _claim_by_verified_email(db: Any, user_id: UUID) -> None:
    """Google or Apple just proved this person owns the account's email.

    If the account was made with a password and its email was never verified, that password
    may belong to someone else who signed up with this address first. It is removed and every
    session and device is signed out, so only the real owner keeps access; they can set a new
    password later. Callers pass an email only when the provider has verified it.
    """
    row = db.execute(
        text("SELECT email_verified_at, password_hash IS NOT NULL AS has_password FROM users WHERE id = :u"),
        {"u": user_id},
    ).one()
    if row.email_verified_at is None and row.has_password:
        db.execute(text("UPDATE users SET password_hash = NULL WHERE id = :u"), {"u": user_id})
        revoke_all_sessions(db, user_id)
        db.execute(
            text("UPDATE api_tokens SET revoked_at = now() WHERE user_id = :u AND revoked_at IS NULL"),
            {"u": user_id},
        )
    db.execute(
        text("UPDATE users SET email_verified_at = COALESCE(email_verified_at, now()) WHERE id = :u"),
        {"u": user_id},
    )


# ---- API tokens (for the phone's SMS forwarder) -------------------------------------------
def create_api_token(db: Any, user_id: UUID, name: str, scope: str = "ingest") -> str:
    """Returns the token. This is the only time it exists in readable form."""
    token = security.new_token(security.API_TOKEN_PREFIX)
    db.execute(
        # One row per (user, name), and signing out only marks a row revoked. Reusing a name
        # (signing in again on the same phone) replaces the old token instead of failing on
        # the unique constraint, which used to surface as a 500.
        text(
            "INSERT INTO api_tokens (user_id, name, token_hash, scope) VALUES (:u, :n, :h, :s)"
            " ON CONFLICT (user_id, name) DO UPDATE SET token_hash = EXCLUDED.token_hash,"
            " scope = EXCLUDED.scope, created_at = now(), last_used_at = NULL, revoked_at = NULL"
        ),
        {"u": user_id, "n": name, "h": security.hash_token(token), "s": scope},
    )
    return token


def revoke_api_token(db: Any, user_id: UUID, name: str) -> bool:
    result = db.execute(
        text("UPDATE api_tokens SET revoked_at = now() WHERE user_id = :u AND name = :n AND revoked_at IS NULL"),
        {"u": user_id, "n": name},
    )
    return result.rowcount > 0


def authenticate_api_token(db: Any, token: str, scope: str) -> AuthUser | None:
    row = db.execute(
        text(
            "SELECT t.id AS token_id, u.id, u.email, u.display_name"
            " FROM api_tokens t JOIN users u ON u.id = t.user_id"
            " WHERE t.token_hash = :h AND t.scope = :s AND t.revoked_at IS NULL AND u.is_active"
        ),
        {"h": security.hash_token(token), "s": scope},
    ).one_or_none()
    if row is None:
        return None
    db.execute(
        text(
            "UPDATE api_tokens SET last_used_at = now() WHERE id = :t"
            " AND (last_used_at IS NULL OR last_used_at < now() - interval '1 minute')"
        ),
        {"t": row.token_id},
    )
    return AuthUser(row.id, row.email, row.display_name)