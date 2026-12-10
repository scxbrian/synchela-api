"""Passwords and tokens: the small, security-critical primitives."""

import hashlib
import secrets
from functools import lru_cache

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

# Argon2id with the library's defaults (the RFC 9106 low-memory recommendation: 64 MiB, 3 passes).
_hasher = PasswordHasher()

MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 128  # a ceiling, so nobody can make the server hash a megabyte
API_TOKEN_PREFIX = "fin_"  # recognisable by secret scanners if one ever leaks into a repo


# Words people build passwords from. "Password2026!" passes length and mix rules but is one of
# the first things a guesser tries, so the word left after dropping digits and symbols counts.
# The app keeps the same list (ui/screens/auth/PasswordRules.kt) so it can warn as you type.
COMMON_WORDS = frozenset(
    [
        "password",
        "passw0rd",
        "passwd",
        "pass",
        "qwerty",
        "qwertyuiop",
        "asdfgh",
        "asdfghjkl",
        "zxcvbnm",
        "abc",
        "abcdef",
        "abcdefgh",
        "letmein",
        "welcome",
        "iloveyou",
        "admin",
        "administrator",
        "login",
        "master",
        "monkey",
        "dragon",
        "football",
        "baseball",
        "soccer",
        "shadow",
        "sunshine",
        "princess",
        "superman",
        "batman",
        "michael",
        "jesus",
        "jesuslovesme",
        "god",
        "love",
        "lovely",
        "hello",
        "trustno",
        "freedom",
        "whatever",
        "secret",
        "changeme",
        "default",
        "test",
        "testing",
        "user",
        "guest",
        "computer",
        "internet",
        "samsung",
        "iphone",
        "android",
        "google",
        "facebook",
        "instagram",
        "whatsapp",
        "tiktok",
        "twitter",
        "synchela",
        "mpesa",
        "safaricom",
        "airtel",
        "equity",
        "kenya",
        "nairobi",
        "mombasa",
        "kisumu",
        "nakuru",
        "eldoret",
    ]
)
_SEQUENCES = ("abcdefghijklmnopqrstuvwxyz", "qwertyuiopasdfghjklzxcvbnm", "01234567890", "09876543210")


def validate_password(password: str, email: str | None = None, name: str | None = None) -> None:
    """Long first (NIST SP 800-63B), plus the checks that stop the passwords guessed first.

    12+ characters, at least one letter and one number or symbol, nothing built from a common
    word, a keyboard run or a repeated character, and nothing containing your email or name.
    """
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Use at least {MIN_PASSWORD_LENGTH} characters.")
    if len(password) > MAX_PASSWORD_LENGTH:
        raise ValueError(f"Use at most {MAX_PASSWORD_LENGTH} characters.")
    lowered = password.lower()
    if email and lowered.strip() == email.strip().lower():
        raise ValueError("The password must not be your email address.")
    if not any(c.isalpha() for c in password) or all(c.isalpha() for c in password):
        raise ValueError("Use letters and at least one number or symbol.")
    if len(set(lowered)) < 5:
        raise ValueError("That password repeats itself too much. Mix it up.")
    letters = "".join(c for c in lowered if c.isalpha())
    if letters in COMMON_WORDS or any(len(letters) >= 4 and letters in run for run in _SEQUENCES):
        raise ValueError("That password is too common. Try a few unrelated words together.")
    digits = "".join(c for c in lowered if c.isdigit())
    if len(digits) >= 8 and any(digits in run * 2 for run in _SEQUENCES[2:]):
        raise ValueError("That password is too common. Try a few unrelated words together.")
    local = (email or "").split("@")[0].lower()
    if len(local) >= 4 and local in lowered:
        raise ValueError("The password must not contain your email address.")
    for part in (name or "").lower().split():
        if len(part) >= 4 and part in lowered:
            raise ValueError("The password must not contain your name.")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


@lru_cache
def _dummy_hash() -> str:
    return _hasher.hash("not-a-real-password")


def verify_password(stored_hash: str | None, password: str) -> bool:
    """True only for a correct password on a real account.

    It does one full hash comparison even when there is no such account (stored_hash is
    None), so the time a login takes does not reveal which email addresses exist.
    """
    try:
        _hasher.verify(stored_hash or _dummy_hash(), password)
    except VerificationError, InvalidHashError:
        return False
    return stored_hash is not None


def needs_rehash(stored_hash: str) -> bool:
    """True when the hash was made with weaker settings than the current ones."""
    return _hasher.check_needs_rehash(stored_hash)


def new_token(prefix: str = "") -> str:
    return prefix + secrets.token_urlsafe(32)  # 256 bits from the operating system's CSPRNG


def hash_token(token: str) -> str:
    """Only this hash is stored. Tokens are random, so a fast hash is correct here: there is
    nothing to brute-force, unlike a human-chosen password."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
