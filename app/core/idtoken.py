"""Checks a Google or Apple ID token the way their docs require, before anyone is signed in.

An ID token is a JWT signed with RS256 by the provider. Trusting one means checking, in order:
the signature against the provider's published keys (JWKS), the issuer, that it was issued for
this app (the audience), and that it has not expired. A payload that is only decoded proves
nothing: anyone can write {"email": "victim@example.com"} and base64 it.
"""

from __future__ import annotations

import base64
import json
import threading
import time
from collections.abc import Callable, Iterable
from typing import Any
from urllib.request import urlopen

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.core.errors import Unauthorized

PROVIDERS: dict[str, dict[str, Any]] = {
    "google": {
        "jwks": "https://www.googleapis.com/oauth2/v3/certs",
        "issuers": {"accounts.google.com", "https://accounts.google.com"},
    },
    "apple": {
        "jwks": "https://appleid.apple.com/auth/keys",
        "issuers": {"https://appleid.apple.com"},
    },
}

KEYS_TTL_S = 6 * 60 * 60  # both providers rotate keys slowly and publish new ones ahead of use
LEEWAY_S = 60  # clock skew between us and the provider

_cache: dict[str, tuple[float, dict[str, dict[str, Any]]]] = {}
_lock = threading.Lock()


def _b64url(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _fetch_jwks(url: str) -> dict[str, dict[str, Any]]:
    with urlopen(url, timeout=8) as resp:
        body = json.loads(resp.read().decode("utf-8"))
    return {k["kid"]: k for k in body.get("keys", []) if isinstance(k, dict) and "kid" in k}


def _key_for(provider: str, kid: str, fetch: Callable[[str], dict[str, dict[str, Any]]]) -> dict[str, Any]:
    url = PROVIDERS[provider]["jwks"]
    with _lock:
        cached = _cache.get(provider)
        if cached and time.time() - cached[0] < KEYS_TTL_S and kid in cached[1]:
            return cached[1][kid]
    # Unknown kid: the provider may have rotated. Fetch once more, then give up.
    keys = fetch(url)
    with _lock:
        _cache[provider] = (time.time(), keys)
    if kid not in keys:
        raise Unauthorized("Sign-in token was signed with an unknown key.")
    return keys[kid]


def verify(
    provider: str,
    token: str,
    audiences: Iterable[str],
    *,
    fetch: Callable[[str], dict[str, dict[str, Any]]] = _fetch_jwks,
    now: float | None = None,
) -> dict[str, Any]:
    """The verified claims, or Unauthorized. `audiences` are this app's client ids."""
    if provider not in PROVIDERS:
        raise Unauthorized("Unsupported sign-in provider.")
    allowed = {a for a in audiences if a}
    if not allowed:
        raise Unauthorized(f"{provider.title()} sign-in is not configured.")

    parts = token.split(".")
    if len(parts) != 3:
        raise Unauthorized("Invalid sign-in token.")
    try:
        header = json.loads(_b64url(parts[0]))
        claims = json.loads(_b64url(parts[1]))
        signature = _b64url(parts[2])
    except (ValueError, json.JSONDecodeError) as exc:
        raise Unauthorized("Invalid sign-in token.") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise Unauthorized("Invalid sign-in token.")
    if header.get("alg") != "RS256" or not header.get("kid"):
        # Refuses "none" and any HMAC trick: only the provider's RSA keys count.
        raise Unauthorized("Invalid sign-in token.")

    jwk = _key_for(provider, str(header["kid"]), fetch)
    try:
        public_key = rsa.RSAPublicNumbers(
            int.from_bytes(_b64url(jwk["e"]), "big"), int.from_bytes(_b64url(jwk["n"]), "big")
        ).public_key()
        public_key.verify(signature, f"{parts[0]}.{parts[1]}".encode("ascii"), padding.PKCS1v15(), hashes.SHA256())
    except (InvalidSignature, KeyError, ValueError) as exc:
        raise Unauthorized("Sign-in token signature is not valid.") from exc

    if claims.get("iss") not in PROVIDERS[provider]["issuers"]:
        raise Unauthorized("Sign-in token is from the wrong issuer.")
    aud = claims.get("aud")
    token_auds = set(aud) if isinstance(aud, list) else {aud}
    if not token_auds & allowed:
        raise Unauthorized("Sign-in token was not issued for this app.")
    t = time.time() if now is None else now
    try:
        exp = float(claims["exp"])
    except (KeyError, TypeError, ValueError) as exc:
        raise Unauthorized("Sign-in token has no expiry.") from exc
    if exp + LEEWAY_S < t:
        raise Unauthorized("Sign-in token has expired. Try again.")
    if not claims.get("sub"):
        raise Unauthorized("Sign-in token has no subject.")
    return claims


def email_is_verified(claims: dict[str, Any]) -> bool:
    """Google sends a bool; Apple sometimes sends the string "true"."""
    value = claims.get("email_verified")
    return value is True or (isinstance(value, str) and value.lower() == "true")
