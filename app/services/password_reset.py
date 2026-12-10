"""Forgot password.

1. `request(email)` emails a 6-digit code if an active account has that address. The answer
   is the same either way, so the form can't be used to find out who has an account.
2. `reset(email, code, new_password)` checks the code (15 minutes, 5 guesses, keyed hash like
   email verification), sets the password, and signs out every browser and phone, since
   whoever asks for a reset may be locking out someone who had the old one.

Entering the code proves the person reads that inbox, so the email counts as verified too.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from typing import Any
from uuid import UUID

from sqlalchemy import text

from app.core import mailer, security
from app.core.config import get_settings

log = logging.getLogger("synchela.password_reset")

CODE_MINUTES = 15
MAX_ATTEMPTS = 5
RESEND_SECONDS = 60
GENERIC = "That code isn't right or has expired. Ask for a new one."


class ResetError(ValueError):
    pass


def _hash(user_id: UUID, code: str) -> str:
    key = (get_settings().session_secret or "synchela-dev").encode()
    return hmac.new(key, f"reset:{user_id}:{code}".encode(), hashlib.sha256).hexdigest()


def _user(db: Any, email: str):
    return db.execute(
        text("SELECT id, email, display_name FROM users WHERE lower(email) = :e AND is_active"),
        {"e": email.strip().lower()},
    ).one_or_none()


def request(db: Any, email: str) -> tuple[str, str, str] | None:
    """Saves a code and returns (email, name, code) to send; None when there is nothing to send
    (no such account, or a code went out less than a minute ago)."""
    user = _user(db, email)
    if user is None:
        return None
    recent = db.execute(
        text("SELECT sent_at > now() - make_interval(secs => :w) FROM password_reset_codes WHERE user_id = :u"),
        {"u": user.id, "w": RESEND_SECONDS},
    ).scalar_one_or_none()
    if recent:
        return None
    code = f"{secrets.randbelow(1_000_000):06d}"
    db.execute(
        text(
            "INSERT INTO password_reset_codes (user_id, code_hash, expires_at, attempts, sent_at)"
            " VALUES (:u, :h, now() + make_interval(mins => :m), 0, now())"
            " ON CONFLICT (user_id) DO UPDATE SET code_hash = EXCLUDED.code_hash,"
            "   expires_at = EXCLUDED.expires_at, attempts = 0, sent_at = now()"
        ),
        {"u": user.id, "h": _hash(user.id, code), "m": CODE_MINUTES},
    )
    return user.email, user.display_name, code


def deliver(email: str, name: str, code: str) -> None:
    first = (name or "").split(" ")[0] or "there"
    body = (
        f"Hi {first},\n\nYour SyncHela password reset code is {code}\n\n"
        f"It expires in {CODE_MINUTES} minutes. If you didn't ask to reset your password, ignore this "
        "email: your password stays the same.\n"
    )
    html = (
        f"<p>Hi {first},</p><p>Your SyncHela password reset code is</p>"
        f'<p style="font-size:28px;font-weight:700;letter-spacing:6px">{code}</p>'
        f"<p>It expires in {CODE_MINUTES} minutes. If you didn't ask to reset your password, ignore this "
        "email: your password stays the same.</p>"
    )
    try:
        mailer.send(email, f"{code} is your SyncHela reset code", body, html)
    except Exception:  # logged; the answer to the form never changes
        log.exception("Could not send password reset email")


def reset(db: Any, email: str, code: str, new_password: str) -> UUID:
    """Returns the user id once the password is changed; raises ResetError or ValueError."""
    user = _user(db, email)
    if user is None:
        raise ResetError(GENERIC)
    row = db.execute(
        text(
            "SELECT code_hash, attempts, expires_at < now() AS expired"
            " FROM password_reset_codes WHERE user_id = :u FOR UPDATE"
        ),
        {"u": user.id},
    ).one_or_none()
    if row is None or row.expired or row.attempts >= MAX_ATTEMPTS:
        raise ResetError(GENERIC)
    clean = "".join(ch for ch in code if ch.isdigit())
    if len(clean) != 6 or not hmac.compare_digest(row.code_hash, _hash(user.id, clean)):
        db.execute(text("UPDATE password_reset_codes SET attempts = attempts + 1 WHERE user_id = :u"), {"u": user.id})
        left = MAX_ATTEMPTS - row.attempts - 1
        raise ResetError("That code isn't right." + (f" {left} tries left." if left else " Ask for a new one."))

    # Checked only after the code, so the rules can't be probed without the inbox.
    security.validate_password(new_password, user.email, user.display_name)
    db.execute(
        text("UPDATE users SET password_hash = :h, email_verified_at = COALESCE(email_verified_at, now()) WHERE id = :u"),
        {"h": security.hash_password(new_password), "u": user.id},
    )
    db.execute(text("DELETE FROM password_reset_codes WHERE user_id = :u"), {"u": user.id})
    db.execute(text("DELETE FROM email_codes WHERE user_id = :u"), {"u": user.id})
    db.execute(text("UPDATE sessions SET revoked_at = now() WHERE user_id = :u AND revoked_at IS NULL"), {"u": user.id})
    # Phones sign out too; the SMS forwarders (scope "ingest") keep working, since they can
    # only add entries and the person would have to set each one up again.
    db.execute(
        text("UPDATE api_tokens SET revoked_at = now() WHERE user_id = :u AND revoked_at IS NULL AND scope = 'mobile'"),
        {"u": user.id},
    )
    # A fresh start for the login lockout.
    db.execute(text("INSERT INTO login_attempts (email, succeeded) VALUES (:e, true)"), {"e": user.email.lower()})
    return user.id
