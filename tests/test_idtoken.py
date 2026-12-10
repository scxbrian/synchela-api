"""ID tokens from Google and Apple are trusted only when signed by them, for us, and current."""

import base64
import json
import time

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from app.core import idtoken
from app.core.errors import Unauthorized

KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def jwk(key, kid="k1"):
    n = key.public_key().public_numbers()
    return {
        "kid": kid,
        "kty": "RSA",
        "alg": "RS256",
        "n": b64(n.n.to_bytes(256, "big")),
        "e": b64(n.e.to_bytes(3, "big")),
    }


def sign(claims, key=KEY, kid="k1", alg="RS256"):
    head = b64(json.dumps({"alg": alg, "kid": kid}).encode())
    body = b64(json.dumps(claims).encode())
    sig = key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{b64(sig)}"


def claims(**over):
    base = {
        "iss": "https://accounts.google.com",
        "aud": "web-client",
        "sub": "123",
        "email": "a@b.co",
        "email_verified": True,
        "exp": time.time() + 600,
    }
    base.update(over)
    return base


@pytest.fixture(autouse=True)
def fresh_cache():
    idtoken._cache.clear()
    yield
    idtoken._cache.clear()


def fetch(_url):
    return {"k1": jwk(KEY)}


def test_a_good_google_token_verifies():
    out = idtoken.verify("google", sign(claims()), ["web-client"], fetch=fetch)
    assert out["sub"] == "123"


def test_a_forged_payload_with_a_made_up_signature_is_refused():
    head = b64(json.dumps({"alg": "RS256", "kid": "k1"}).encode())
    body = b64(json.dumps(claims(email="victim@example.com")).encode())
    with pytest.raises(Unauthorized):
        idtoken.verify("google", f"{head}.{body}.{b64(b'x' * 256)}", ["web-client"], fetch=fetch)


def test_a_token_signed_by_someone_else_is_refused():
    with pytest.raises(Unauthorized):
        idtoken.verify("google", sign(claims(), key=OTHER), ["web-client"], fetch=fetch)


@pytest.mark.parametrize("alg", ["none", "HS256"])
def test_other_algorithms_are_refused(alg):
    with pytest.raises(Unauthorized):
        idtoken.verify("google", sign(claims(), alg=alg), ["web-client"], fetch=fetch)


def test_a_token_for_another_app_is_refused():
    with pytest.raises(Unauthorized, match="not issued for this app"):
        idtoken.verify("google", sign(claims(aud="someone-else")), ["web-client"], fetch=fetch)


def test_the_wrong_issuer_is_refused():
    with pytest.raises(Unauthorized, match="wrong issuer"):
        idtoken.verify("google", sign(claims(iss="https://evil.example")), ["web-client"], fetch=fetch)


def test_an_expired_token_is_refused():
    with pytest.raises(Unauthorized, match="expired"):
        idtoken.verify("google", sign(claims(exp=time.time() - 3600)), ["web-client"], fetch=fetch)


def test_unconfigured_audiences_refuse_everything():
    with pytest.raises(Unauthorized, match="not configured"):
        idtoken.verify("google", sign(claims()), ["", ""], fetch=fetch)


def test_an_unknown_key_id_refetches_once_then_refuses():
    calls = []

    def counting(url):
        calls.append(url)
        return {"k1": jwk(KEY)}

    with pytest.raises(Unauthorized, match="unknown key"):
        idtoken.verify("google", sign(claims(), kid="rotated"), ["web-client"], fetch=counting)
    assert len(calls) == 1


def test_apple_tokens_use_apples_issuer_and_string_email_verified():
    out = idtoken.verify(
        "apple",
        sign(claims(iss="https://appleid.apple.com", aud="ke.co.scxlabs.synchela", email_verified="true")),
        ["ke.co.scxlabs.synchela"],
        fetch=fetch,
    )
    assert idtoken.email_is_verified(out)


def test_a_list_audience_matches_if_any_entry_is_ours():
    assert idtoken.verify("google", sign(claims(aud=["x", "web-client"])), ["web-client"], fetch=fetch)
