"""Six-digit email codes.

A code lives 15 minutes, allows 5 guesses, and a new one can be sent once a minute. Only an
HMAC of it is stored, keyed with the server secret and the user id, so a database leak gives
nothing usable even for the short time a code is live. A million possible codes against five
guesses is a 1-in-200,000 chance per code, and sending is rate-limited on top.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import secrets
from typing import Any
from uuid import UUID

from sqlalchemy import text

from app.core import mailer
from app.core.config import get_settings

log = logging.getLogger("synchela.email_verify")

CODE_MINUTES = 15
MAX_ATTEMPTS = 5
RESEND_SECONDS = 60


class CodeError(ValueError):
    pass


def _hash(user_id: UUID, code: str) -> str:
    key = (get_settings().session_secret or "synchela-dev").encode()
    return hmac.new(key, f"{user_id}:{code}".encode(), hashlib.sha256).hexdigest()


def is_verified(db: Any, user_id: UUID) -> bool:
    return db.execute(
        text("SELECT email_verified_at IS NOT NULL FROM users WHERE id = :u"), {"u": user_id}
    ).scalar_one()


def mark_verified(db: Any, user_id: UUID) -> None:
    db.execute(
        text("UPDATE users SET email_verified_at = COALESCE(email_verified_at, now()) WHERE id = :u"),
        {"u": user_id},
    )
    db.execute(text("DELETE FROM email_codes WHERE user_id = :u"), {"u": user_id})


def issue(db: Any, user_id: UUID) -> tuple[str, str, str] | None:
    """Saves a new code and returns (email, name, code) to send, or None if already verified.

    Raises CodeError if one was sent less than a minute ago."""
    row = db.execute(
        text(
            "SELECT u.email, u.display_name, u.email_verified_at,"
            " (SELECT sent_at > now() - make_interval(secs => :wait) FROM email_codes WHERE user_id = u.id) AS recent"
            " FROM users u WHERE u.id = :u"
        ),
        {"u": user_id, "wait": RESEND_SECONDS},
    ).one()
    if row.email_verified_at is not None:
        return None
    if row.recent:
        raise CodeError("A code was sent less than a minute ago. Check your inbox and spam folder.")
    code = f"{secrets.randbelow(1_000_000):06d}"
    db.execute(
        text(
            "INSERT INTO email_codes (user_id, code_hash, expires_at, attempts, sent_at)"
            " VALUES (:u, :h, now() + make_interval(mins => :m), 0, now())"
            " ON CONFLICT (user_id) DO UPDATE SET code_hash = EXCLUDED.code_hash,"
            "   expires_at = EXCLUDED.expires_at, attempts = 0, sent_at = now()"
        ),
        {"u": user_id, "h": _hash(user_id, code), "m": CODE_MINUTES},
    )
    return row.email, row.display_name, code


def deliver(email: str, name: str, code: str) -> None:
    """Sends the code. Run after the request commits; failures are logged, not raised."""
    first = (name or "").split(" ")[0] or "there"
    body = (
        f"Hi {first},\n\n"
        f"Your SyncHela verification code is {code}\n\n"
        f"It expires in {CODE_MINUTES} minutes. If you didn't create a SyncHela account, ignore this email.\n"
    )
    html = (
        f"<p>Hi {first},</p><p>Your SyncHela verification code is</p>"
        f'<p style="font-size:28px;font-weight:700;letter-spacing:6px">{code}</p>'
        f"<p>It expires in {CODE_MINUTES} minutes. If you didn't create a SyncHela account, ignore this email.</p>"
    )
    try:
        mailer.send(email, f"{code} is your SyncHela code", body, html)
    except Exception:
        log.exception("Could not send verification email")


def check(db: Any, user_id: UUID, code: str) -> None:
    """Marks the email verified if `code` is right; raises CodeError otherwise."""
    clean = "".join(ch for ch in code if ch.isdigit())
    row = db.execute(
        text("SELECT code_hash, attempts, expires_at < now() AS expired FROM email_codes WHERE user_id = :u FOR UPDATE"),
        {"u": user_id},
    ).one_or_none()
    if row is None:
        if is_verified(db, user_id):
            return
        raise CodeError("Send yourself a new code first.")
    if row.expired:
        raise CodeError("That code has expired. Send a new one.")
    if row.attempts >= MAX_ATTEMPTS:
        raise CodeError("Too many wrong tries. Send a new code.")
    if len(clean) != 6 or not hmac.compare_digest(row.code_hash, _hash(user_id, clean)):
        db.execute(text("UPDATE email_codes SET attempts = attempts + 1 WHERE user_id = :u"), {"u": user_id})
        left = MAX_ATTEMPTS - row.attempts - 1
        raise CodeError("That code isn't right." + (f" {left} tries left." if left else " Send a new code."))
    mark_verified(db, user_id)
