"""OAuth state signing, the Google and Apple callbacks, and the App PIN endpoints.

The helper and `oauth_start` tests need no database. The callback and PIN tests do, and
skip unless TEST_DATABASE_URL is set, like the rest of the suite.
"""

import base64
import hashlib
import hmac
import json
import time
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.api.routers import oauth_pin
from app.core.config import get_settings
from app.core.db import get_db
from app.core.errors import Unauthorized
from app.main import create_app
from app.services import auth

CLIENT_ID = "test-client-id.apps.googleusercontent.com"
CLIENT_SECRET = "test-client-secret"
FRONTEND = "https://app.example.com"
SIGNING_SECRET = "s" * 64

EMAIL = "alice@example.com"
PASSWORD = "a perfectly fine passphrase"
GOOGLE_SUB = "google-subject-1234567890"

# Every OAuth setting is pinned here, including the deliberately empty ones. Settings
# reads the developer's own .env, and an *absent* environment variable falls through to
# it, so a test that left GOOGLE_CLIENT_ID unset would see real credentials on a
# developer machine and empty ones in CI.
BASE_ENV = {
    "APP_ENV": "development",
    "APP_ORIGINS": "",
    "CORS_ORIGINS": "",
    "COOKIE_SECURE": "false",
    "SESSION_SECRET": SIGNING_SECRET,
    "FRONTEND_URL": FRONTEND,
    "GOOGLE_CLIENT_ID": CLIENT_ID,
    "GOOGLE_CLIENT_SECRET": CLIENT_SECRET,
    "GOOGLE_REDIRECT_URI": "",
    "APPLE_CLIENT_ID": "",
    "APPLE_TEAM_ID": "",
    "APPLE_KEY_ID": "",
    "APPLE_PRIVATE_KEY": "",
    "APPLE_REDIRECT_URI": "",
}


@pytest.fixture
def env(monkeypatch):
    """Applies BASE_ENV plus any overrides, then rebuilds the settings cache."""

    def apply(**overrides):
        for key, value in {**BASE_ENV, **overrides}.items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()
        return get_settings()

    apply()
    yield apply
    get_settings.cache_clear()


@pytest.fixture
def plain_client(env):
    """An app with no database behind it: enough for oauth_start and the state guards."""

    def build(**overrides):
        env(**overrides)
        app = create_app()
        app.dependency_overrides[get_db] = lambda: None  # never reached in these tests
        return TestClient(app, base_url="http://testserver", follow_redirects=False)

    return build


def craft_state(provider="google", *, exp_offset=600, key=None, payload=None):
    """Builds a state string the way _sign_state does, so tests can bend one field."""
    body = {"p": provider, "n": "fixed-nonce", "exp": int(time.time()) + exp_offset}
    body.update(payload or {})
    raw = base64.urlsafe_b64encode(json.dumps(body).encode("utf-8")).decode("ascii")
    signing_key = SIGNING_SECRET.encode("utf-8") if key is None else key
    sig = hmac.new(signing_key, raw.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{raw}.{sig}"


def query_of(response):
    return parse_qs(urlparse(response.headers["location"]).query)


# ---- the signing key ---------------------------------------------------------------------
def test_an_explicit_session_secret_is_the_signing_key(env):
    env()
    assert oauth_pin._signing_key() == SIGNING_SECRET.encode("utf-8")


def test_without_a_session_secret_the_key_falls_back_to_the_database_url(env):
    settings = env(SESSION_SECRET="")
    expected = hashlib.sha256(settings.database_url.encode("utf-8")).digest()
    assert oauth_pin._signing_key() == expected


def test_a_state_signed_under_a_different_secret_is_rejected(env):
    env()
    foreign = craft_state("google", key=b"a different secret entirely")
    with pytest.raises(Unauthorized, match="signature mismatch"):
        oauth_pin._verify_state(foreign, foreign, "google")


# ---- state signing and verification ------------------------------------------------------
def test_a_freshly_signed_state_verifies(env):
    env()
    state = oauth_pin._sign_state("google")
    oauth_pin._verify_state(state, state, "google")  # does not raise


def test_each_state_is_unique(env):
    env()
    assert oauth_pin._sign_state("google") != oauth_pin._sign_state("google")


def test_a_state_is_bound_to_the_provider_that_signed_it(env):
    env()
    state = oauth_pin._sign_state("google")
    with pytest.raises(Unauthorized, match="expired"):
        oauth_pin._verify_state(state, state, "apple")


def test_an_expired_state_is_rejected(env):
    env()
    stale = craft_state("google", exp_offset=-1)
    with pytest.raises(Unauthorized, match="expired"):
        oauth_pin._verify_state(stale, stale, "google")


def test_a_state_with_no_expiry_at_all_is_rejected(env):
    env()
    forged = craft_state("google", payload={"exp": None})
    with pytest.raises(Unauthorized):
        oauth_pin._verify_state(forged, forged, "google")


def test_a_correctly_signed_but_corrupt_payload_is_refused_not_crashed(env):
    """Regression: a null or non-numeric `exp` reached int() and raised, which the
    global handler turned into a 500 instead of a 401."""
    env()
    raw = base64.urlsafe_b64encode(b"not json at all").decode("ascii")
    sig = hmac.new(SIGNING_SECRET.encode("utf-8"), raw.encode("ascii"), hashlib.sha256).hexdigest()
    state = f"{raw}.{sig}"
    with pytest.raises(Unauthorized, match="Malformed"):
        oauth_pin._verify_state(state, state, "google")


@pytest.mark.parametrize("exp", [None, "soon", [], {}])
def test_a_non_numeric_expiry_is_refused_not_crashed(env, exp):
    env()
    state = craft_state("google", payload={"exp": exp})
    with pytest.raises(Unauthorized):
        oauth_pin._verify_state(state, state, "google")


def test_a_tampered_payload_fails_the_signature(env):
    env()
    state = oauth_pin._sign_state("google")
    _raw, sig = state.split(".", 1)
    swapped = base64.urlsafe_b64encode(
        json.dumps({"p": "google", "n": "x", "exp": int(time.time()) + 600}).encode("utf-8")
    ).decode("ascii")
    with pytest.raises(Unauthorized, match="signature mismatch"):
        oauth_pin._verify_state(f"{swapped}.{sig}", f"{swapped}.{sig}", "google")


def test_a_state_with_no_signature_separator_is_malformed(env):
    env()
    with pytest.raises(Unauthorized, match="Malformed"):
        oauth_pin._verify_state("no-dot-here", "no-dot-here", "google")


@pytest.mark.parametrize(
    "cookie, param",
    [
        (None, "x"),            # no cookie
        ("x", None),            # no query parameter
        (None, None),           # neither
        ("", "x"),              # empty cookie
        ("one", "another"),     # the double-submit halves disagree
    ],
)
def test_the_cookie_and_the_parameter_must_both_be_present_and_equal(env, cookie, param):
    env()
    with pytest.raises(Unauthorized, match="Invalid or expired"):
        oauth_pin._verify_state(cookie, param, "google")


# ---- frontend redirects ------------------------------------------------------------------
@pytest.mark.parametrize(
    "frontend_url, path, expected",
    [
        (FRONTEND, "/#overview", f"{FRONTEND}/#overview"),
        (FRONTEND + "/", "/#overview", f"{FRONTEND}/#overview"),   # trailing slash trimmed
        (FRONTEND, "#overview", f"{FRONTEND}/#overview"),          # leading slash added
        ("", "/#overview", "/"),                                   # unset: nothing to send to
        ("  " + FRONTEND + "  ", "/#overview", f"{FRONTEND}/#overview"),
    ],
)
def test_frontend_redirect_builds_the_target(env, frontend_url, path, expected):
    env(FRONTEND_URL=frontend_url)
    assert oauth_pin._frontend_redirect(path) == expected


# ---- unverified JWT decoding -------------------------------------------------------------
def test_an_id_token_payload_is_decoded_without_its_signature(env):
    env()
    claims = {"sub": "apple-sub", "email": "someone@privaterelay.appleid.com"}
    body = base64.urlsafe_b64encode(json.dumps(claims).encode("utf-8")).decode("ascii").rstrip("=")
    assert oauth_pin._decode_jwt_payload_unverified(f"header.{body}.signature") == claims


@pytest.mark.parametrize("token", ["", "only.two", "a.b.c.d"])
def test_a_token_without_three_parts_is_rejected(env, token):
    env()
    with pytest.raises(Unauthorized, match="Invalid ID token"):
        oauth_pin._decode_jwt_payload_unverified(token)


# ---- starting the flow -------------------------------------------------------------------
def test_an_unknown_provider_is_refused(plain_client):
    response = plain_client().get("/api/auth/oauth/facebook/start")
    assert response.status_code == 400
    assert "Unsupported OAuth provider" in response.json()["error"]["message"]


def test_google_start_refuses_when_no_client_id_is_configured(plain_client):
    response = plain_client(GOOGLE_CLIENT_ID="").get("/api/auth/oauth/google/start")
    assert response.status_code == 400
    assert response.json()["error"]["message"] == "Google OAuth is not configured."


def test_apple_start_refuses_when_no_client_id_is_configured(plain_client):
    response = plain_client().get("/api/auth/oauth/apple/start")
    assert response.status_code == 400
    assert "not configured" in response.json()["error"]["message"]


def test_google_start_redirects_to_google_with_the_expected_parameters(plain_client):
    response = plain_client().get("/api/auth/oauth/google/start")
    assert response.status_code == 302
    location = response.headers["location"]
    assert location.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    params = query_of(response)
    assert params["client_id"] == [CLIENT_ID]
    assert params["response_type"] == ["code"]
    assert params["scope"] == ["openid email profile"]
    assert params["state"]
    assert params["prompt"] == ["select_account"]


def test_google_start_sets_the_state_cookie_to_the_state_it_sent(plain_client):
    response = plain_client().get("/api/auth/oauth/google/start")
    cookie = response.cookies[oauth_pin.STATE_COOKIE].strip('"')
    assert cookie == query_of(response)["state"][0]


def test_the_state_cookie_is_httponly_and_short_lived(plain_client):
    response = plain_client().get("/api/auth/oauth/google/start")
    header = response.headers["set-cookie"].lower()
    assert "httponly" in header
    assert "max-age=600" in header
    assert "path=/" in header
    assert "secure" not in header  # plain-http development only


def test_in_production_the_state_cookie_is_secure(plain_client):
    response = plain_client(APP_ENV="production", COOKIE_SECURE="true").get(
        "/api/auth/oauth/google/start"
    )
    assert "secure" in response.headers["set-cookie"].lower()


def test_an_explicit_redirect_uri_is_sent_to_google_unchanged(plain_client):
    configured = "https://app.example.com/api/auth/oauth/google/callback"
    response = plain_client(GOOGLE_REDIRECT_URI=configured).get("/api/auth/oauth/google/start")
    assert query_of(response)["redirect_uri"] == [configured]


def test_without_one_the_redirect_uri_is_derived_from_the_request(plain_client):
    response = plain_client(GOOGLE_REDIRECT_URI="").get("/api/auth/oauth/google/start")
    assert query_of(response)["redirect_uri"] == [
        "http://testserver/api/auth/oauth/google/callback"
    ]


def test_apple_start_asks_for_a_form_post_response(plain_client):
    response = plain_client(APPLE_CLIENT_ID="apple-client").get("/api/auth/oauth/apple/start")
    assert response.status_code == 302
    assert response.headers["location"].startswith("https://appleid.apple.com/auth/authorize?")
    params = query_of(response)
    assert params["response_mode"] == ["form_post"]
    assert params["response_type"] == ["code id_token"]


def test_the_state_apple_signs_is_not_accepted_by_the_google_callback(plain_client):
    client = plain_client(APPLE_CLIENT_ID="apple-client")
    apple_state = query_of(client.get("/api/auth/oauth/apple/start"))["state"][0]
    response = client.get(
        "/api/auth/oauth/google/callback", params={"code": "x", "state": apple_state}
    )
    assert response.status_code == 401


# ---- callback guards ---------------------------------------------------------------------
def test_the_callback_refuses_an_unknown_provider(plain_client):
    response = plain_client().get("/api/auth/oauth/facebook/callback")
    assert response.status_code == 400


def test_the_callback_refuses_a_request_with_no_state(plain_client):
    response = plain_client().get("/api/auth/oauth/google/callback", params={"code": "x"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


def test_a_provider_error_is_handed_back_to_the_frontend(plain_client):
    response = plain_client().get(
        "/api/auth/oauth/google/callback", params={"error": "access_denied"}
    )
    assert response.status_code == 302
    assert response.headers["location"] == f"{FRONTEND}/#login?oauth_error=access_denied"


def test_a_provider_error_is_reported_before_the_state_is_even_checked(plain_client):
    """The user cancelled at Google; there is no state to validate, and no error to raise."""
    response = plain_client().get("/api/auth/oauth/google/callback", params={"error": "x"})
    assert response.status_code == 302


def test_the_state_cookie_survives_the_round_trip_despite_base64_padding(plain_client):
    """The state ends in '=' padding, so the Set-Cookie value is quoted. If quoting were
    not unwound on the way back, _verify_state's equality check would fail every time
    and Google sign-in would never complete."""
    client = plain_client()
    state = query_of(client.get("/api/auth/oauth/google/start"))["state"][0]
    assert state.endswith("=") or "=" in state
    response = client.get("/api/auth/oauth/google/callback", params={"state": state})
    # Got past _verify_state: the only complaint left is the absent code.
    assert response.status_code == 401
    assert "authorization code" in response.json()["error"]["message"]


def test_google_callback_needs_an_authorization_code(plain_client):
    client = plain_client()
    state = query_of(client.get("/api/auth/oauth/google/start"))["state"][0]
    response = client.get("/api/auth/oauth/google/callback", params={"state": state})
    assert response.status_code == 401
    assert "authorization code" in response.json()["error"]["message"]


# ---- the Google flow end to end, against a real database ---------------------------------
@pytest.fixture
def db_client(env, session):
    """An app bound to the test database session."""

    def build(**overrides):
        env(**overrides)
        app = create_app()
        app.dependency_overrides[get_db] = lambda: session
        return TestClient(app, base_url="http://testserver", follow_redirects=False)

    return build


@pytest.fixture
def google_returns(monkeypatch):
    """Replaces the token exchange, so no test ever reaches the network."""

    def install(**claims):
        payload = {"sub": GOOGLE_SUB, "email": EMAIL, "email_verified": True, "name": "Alice"}
        payload.update(claims)
        for key in [k for k, v in payload.items() if v is ...]:
            del payload[key]  # `...` means "omit this claim entirely"
        monkeypatch.setattr(
            oauth_pin, "_exchange_google_code", lambda code, redirect_uri: payload
        )
        return payload

    return install


def complete_google_signin(client):
    """Walks /start then /callback, carrying the state cookie the way a browser would."""
    state = query_of(client.get("/api/auth/oauth/google/start"))["state"][0]
    return client.get("/api/auth/oauth/google/callback", params={"code": "auth-code", "state": state})


def test_a_new_google_user_is_created_and_signed_in(db_client, google_returns, session):
    google_returns()
    client = db_client()
    response = complete_google_signin(client)

    assert response.status_code == 302
    assert response.headers["location"] == f"{FRONTEND}/#overview"
    assert client.cookies.get("session")

    row = session.execute(
        text("SELECT email, password_hash FROM users WHERE email = :e"),
        {"e": EMAIL},
    ).one()
    assert row.email == EMAIL
    assert row.password_hash is None  # an OAuth account has no password to guess


def test_signing_in_twice_reuses_the_same_account(db_client, google_returns, session):
    google_returns()
    complete_google_signin(db_client())
    complete_google_signin(db_client())

    users = session.execute(text("SELECT count(*) FROM users WHERE email = :e"), {"e": EMAIL}).scalar_one()
    identities = session.execute(
        text("SELECT count(*) FROM oauth_identities WHERE provider_sub = :s"), {"s": GOOGLE_SUB}
    ).scalar_one()
    assert users == 1
    assert identities == 1


def test_google_links_to_an_existing_password_account_with_the_same_email(
    db_client, google_returns, session
):
    existing = auth.create_user(session, EMAIL, "Alice", PASSWORD)
    google_returns()
    assert complete_google_signin(db_client()).status_code == 302

    linked = session.execute(
        text("SELECT user_id FROM oauth_identities WHERE provider = 'google' AND provider_sub = :s"),
        {"s": GOOGLE_SUB},
    ).scalar_one()
    assert linked == existing
    assert session.execute(text("SELECT count(*) FROM users")).scalar_one() == 1


def test_an_explicitly_unverified_google_email_is_refused(db_client, google_returns):
    google_returns(email_verified=False)
    response = complete_google_signin(db_client())
    assert response.status_code == 401
    assert "not verified" in response.json()["error"]["message"]


def test_a_google_response_with_no_email_verified_claim_is_refused(db_client, google_returns):
    """Regression: `is False` let a missing claim through, and the email is what links
    an OAuth identity to an existing account."""
    google_returns(email_verified=...)
    response = complete_google_signin(db_client())
    assert response.status_code == 401
    assert "not verified" in response.json()["error"]["message"]


def test_an_unverified_email_never_reaches_the_database(db_client, google_returns, session):
    auth.create_user(session, EMAIL, "Alice", PASSWORD)
    google_returns(email_verified=False)
    complete_google_signin(db_client())
    assert session.execute(text("SELECT count(*) FROM oauth_identities")).scalar_one() == 0


def test_a_successful_callback_clears_the_state_cookie(db_client, google_returns):
    google_returns()
    client = db_client()
    response = complete_google_signin(client)
    assert response.status_code == 302
    assert not client.cookies.get(oauth_pin.STATE_COOKIE)


def test_the_session_cookie_from_oauth_authenticates_later_requests(db_client, google_returns):
    google_returns()
    client = db_client()
    complete_google_signin(client)
    me = client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["user"]["email"] == EMAIL


def test_a_google_account_with_no_email_still_gets_a_usable_account(
    db_client, google_returns, session
):
    google_returns(email=..., email_verified=True)
    assert complete_google_signin(db_client()).status_code == 302
    # '_' is a single-character wildcard in LIKE, so match the address exactly.
    expected = f"google_{GOOGLE_SUB}@oauth.synchela.local"
    found = session.execute(
        text("SELECT email FROM users WHERE email = :e"), {"e": expected}
    ).scalar_one()
    assert found == expected


# ---- the App PIN -------------------------------------------------------------------------
@pytest.fixture
def signed_in(db_client, session):
    """A client signed in with a password, ready to set or verify a PIN."""
    auth.create_user(session, EMAIL, "Alice", PASSWORD)
    client = db_client()
    assert client.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).status_code == 200
    return client


@pytest.mark.parametrize("path", ["/api/auth/pin/set", "/api/auth/pin/verify"])
def test_the_pin_endpoints_need_a_session(db_client, path):
    response = db_client().post(path, json={"pin": "1234"})
    assert response.status_code == 401
    assert response.json()["error"]["code"] == "unauthorized"


def test_a_pin_can_be_set_and_then_verified(signed_in):
    assert signed_in.post("/api/auth/pin/set", json={"pin": "1234"}).json() == {
        "ok": True,
        "pin_enabled": True,
    }
    assert signed_in.post("/api/auth/pin/verify", json={"pin": "1234"}).json() == {
        "ok": True,
        "unlocked": True,
    }


def test_the_wrong_pin_is_refused(signed_in):
    signed_in.post("/api/auth/pin/set", json={"pin": "1234"})
    response = signed_in.post("/api/auth/pin/verify", json={"pin": "9999"})
    assert response.status_code == 401
    assert response.json()["error"]["message"] == "Incorrect PIN."


def test_verifying_before_a_pin_exists_says_so(signed_in):
    response = signed_in.post("/api/auth/pin/verify", json={"pin": "1234"})
    assert response.status_code == 401
    assert "No App PIN" in response.json()["error"]["message"]


@pytest.mark.parametrize("pin", ["123", "1234567"])
def test_a_pin_must_be_four_to_six_characters(signed_in, pin):
    assert signed_in.post("/api/auth/pin/set", json={"pin": pin}).status_code == 422


@pytest.mark.parametrize("pin", ["abcd", "12 4", "12.4"])
def test_a_pin_must_be_digits(signed_in, pin):
    response = signed_in.post("/api/auth/pin/set", json={"pin": pin})
    assert response.status_code == 400
    assert "4 to 6 digits" in response.json()["error"]["message"]


def test_six_digit_pins_are_allowed(signed_in):
    assert signed_in.post("/api/auth/pin/set", json={"pin": "123456"}).status_code == 200


def test_repeated_wrong_pins_lock_the_pin(signed_in):
    signed_in.post("/api/auth/pin/set", json={"pin": "1234"})
    for _ in range(auth.PIN_MAX_FAILURES):
        assert signed_in.post("/api/auth/pin/verify", json={"pin": "0000"}).status_code == 401

    locked = signed_in.post("/api/auth/pin/verify", json={"pin": "1234"})
    assert locked.status_code == 429
    assert locked.json()["error"]["code"] == "too_many_attempts"


def test_setting_a_pin_again_clears_an_existing_lock(signed_in):
    signed_in.post("/api/auth/pin/set", json={"pin": "1234"})
    for _ in range(auth.PIN_MAX_FAILURES):
        signed_in.post("/api/auth/pin/verify", json={"pin": "0000"})
    assert signed_in.post("/api/auth/pin/verify", json={"pin": "1234"}).status_code == 429

    assert signed_in.post("/api/auth/pin/set", json={"pin": "5678"}).status_code == 200
    assert signed_in.post("/api/auth/pin/verify", json={"pin": "5678"}).status_code == 200