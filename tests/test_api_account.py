"""Profile, password change, account deletion, ledger reset, and idempotent manual writes,
through the HTTP layer. These are the endpoints synchela-web and synchela-mobile call."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.config import get_settings
from app.core.db import get_db
from app.main import create_app
from app.services import auth, chart

EMAIL = "brian@example.com"
PASSWORD = "a perfectly fine passphrase"
WEB = "https://finance-web.example.com"
PRODUCTION = {"APP_ENV": "production", "APP_ORIGINS": WEB}
AT = datetime(2026, 11, 28, 12, 0, tzinfo=UTC).isoformat()


@pytest.fixture
def make_client(session, monkeypatch):
    def build(env: dict | None = None, base_url: str = "http://testserver") -> TestClient:
        monkeypatch.delenv("COOKIE_SECURE", raising=False)
        for key, value in (env or {}).items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()
        app = create_app()
        app.dependency_overrides[get_db] = lambda: session
        return TestClient(app, base_url=base_url)

    yield build
    get_settings.cache_clear()


@pytest.fixture
def user(session):
    return auth.create_user(session, EMAIL, "Brian", PASSWORD)


@pytest.fixture
def client(make_client, user):
    c = make_client()
    assert c.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}).status_code == 200
    return c


@pytest.fixture
def mpesa(session, user):
    return str(chart.provider_account(session, user, "mpesa"))


def _count(session, sql, **params):
    return session.execute(text(sql), params).scalar_one()


# ---- profile ---------------------------------------------------------------------------
def test_me_returns_avatar_and_password_flag(client):
    body = client.get("/api/auth/me").json()["user"]
    assert body["avatar_url"] is None
    assert body["has_password"] is True


def test_patch_me_sets_and_removes_the_photo(client):
    photo = "data:image/jpeg;base64,AAAA"
    assert client.patch("/api/auth/me", json={"avatar_url": photo}).json()["user"]["avatar_url"] == photo
    assert client.get("/api/auth/me").json()["user"]["avatar_url"] == photo
    assert client.patch("/api/auth/me", json={"avatar_url": None}).json()["user"]["avatar_url"] is None


def test_patch_me_renames_and_leaves_the_photo_alone(client):
    client.patch("/api/auth/me", json={"avatar_url": "data:image/png;base64,AA"})
    user = client.patch("/api/auth/me", json={"display_name": "  Brian K  "}).json()["user"]
    assert user["display_name"] == "Brian K"
    assert user["avatar_url"] == "data:image/png;base64,AA"


@pytest.mark.parametrize("bad", ["javascript:alert(1)", "http://insecure.example/a.png"])
def test_patch_me_refuses_anything_but_an_image(client, bad):
    response = client.patch("/api/auth/me", json={"avatar_url": bad})
    assert response.status_code == 400


# ---- password change -------------------------------------------------------------------
def test_change_password_needs_the_current_one(client):
    response = client.post(
        "/api/auth/change-password", json={"current_password": "nope", "new_password": "another fine passphrase"}
    )
    assert response.status_code == 403
    assert response.json()["error"]["code"] == "wrong_password"
    assert client.get("/api/auth/me").status_code == 200  # still signed in


def test_change_password_keeps_this_session_and_ends_the_others(make_client, client, user):
    other = make_client()
    other.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
    response = client.post(
        "/api/auth/change-password",
        json={"current_password": PASSWORD, "new_password": "another fine passphrase"},
    )
    assert response.status_code == 200
    assert client.get("/api/auth/me").status_code == 200
    assert other.get("/api/auth/me").status_code == 401
    fresh = make_client()
    assert fresh.post(
        "/api/auth/login", json={"email": EMAIL, "password": "another fine passphrase"}
    ).status_code == 200


def test_change_password_enforces_the_length_rule(client):
    response = client.post("/api/auth/change-password", json={"current_password": PASSWORD, "new_password": "short"})
    assert response.status_code == 400
    assert "new_password" in response.json()["error"]["fields"]


# ---- account deletion ------------------------------------------------------------------
def test_delete_without_the_password_is_refused(client, session, user):
    for call in (lambda: client.post("/api/auth/delete-account", json={}),
                 lambda: client.request("DELETE", "/api/auth/me")):
        response = call()
        assert response.status_code == 403
        assert response.json()["error"]["code"] == "wrong_password"
    assert _count(session, "SELECT count(*) FROM users WHERE id = :u", u=user) == 1


def test_delete_with_the_password_erases_everything(client, session, user):
    response = client.post("/api/auth/delete-account", json={"password": PASSWORD})
    assert response.status_code == 200
    assert _count(session, "SELECT count(*) FROM users WHERE id = :u", u=user) == 0


def test_delete_me_accepts_a_body_too(client, session, user):
    assert client.request("DELETE", "/api/auth/me", json={"password": PASSWORD}).status_code == 200
    assert _count(session, "SELECT count(*) FROM users WHERE id = :u", u=user) == 0


def test_a_google_only_account_confirms_with_its_email(make_client, session):
    google = auth.get_or_create_oauth_user(session, "google", "sub-123", "wanjiru@example.com", "Wanjiru")
    token = auth.create_api_token(session, google.id, "Pixel", scope="mobile")
    c = make_client()
    headers = {"Authorization": f"Bearer {token}"}
    assert c.get("/api/auth/me", headers=headers).json()["user"]["has_password"] is False
    wrong = c.post("/api/auth/delete-account", json={"confirm_email": "other@example.com"}, headers=headers)
    assert wrong.status_code == 403
    ok = c.post("/api/auth/delete-account", json={"confirm_email": " Wanjiru@Example.com "}, headers=headers)
    assert ok.status_code == 200
    assert _count(session, "SELECT count(*) FROM users WHERE id = :u", u=google.id) == 0


# ---- origin check with bearer + cookie -------------------------------------------------
def test_a_bearer_header_does_not_excuse_a_cookie_request_from_the_origin_check(make_client, session, user):
    c = make_client(PRODUCTION, base_url="https://testserver")
    c.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD}, headers={"origin": WEB})
    forged = c.post("/api/auth/logout", headers={"Authorization": "Bearer fin_bogus"})
    assert forged.status_code == 403
    assert forged.json()["error"]["code"] == "origin_not_allowed"


def test_a_pure_bearer_write_needs_no_origin(make_client, session, user, mpesa):
    token = auth.create_api_token(session, user, "Pixel", scope="mobile")
    c = make_client(PRODUCTION, base_url="https://testserver")
    response = c.post(
        "/api/transactions",
        json={"kind": "expense", "title": "Lunch", "amount_minor": 50000, "occurred_at": AT, "account_id": mpesa},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 201


# ---- idempotent manual transactions -----------------------------------------------------
def _expense(mpesa, **extra):
    return {"kind": "expense", "title": "Naivas", "amount_minor": 234000, "occurred_at": AT,
            "account_id": mpesa, **extra}


@pytest.mark.parametrize("field", ["idempotency_key", "external_ref"])
def test_a_replayed_key_returns_the_same_transaction(client, session, user, mpesa, field):
    key = "6f1c2e0a-3b7d-4c55-9a1e-2f8b9d0c1a22"
    first = client.post("/api/transactions", json=_expense(mpesa, **{field: key}))
    again = client.post("/api/transactions", json=_expense(mpesa, **{field: key}))
    assert (first.status_code, again.status_code) == (201, 200)
    assert first.json()["transaction"]["id"] == again.json()["transaction"]["id"]
    assert "replayed" not in again.json()["transaction"]
    assert _count(session, "SELECT count(*) FROM transactions WHERE user_id = :u AND source = 'manual'", u=user) == 1


def test_without_a_key_two_posts_are_two_transactions(client, session, user, mpesa):
    client.post("/api/transactions", json=_expense(mpesa))
    client.post("/api/transactions", json=_expense(mpesa))
    assert _count(session, "SELECT count(*) FROM transactions WHERE user_id = :u AND source = 'manual'", u=user) == 2


# ---- clearing a category ---------------------------------------------------------------
def test_null_category_moves_an_expense_back_to_uncategorised(client, session, user, mpesa):
    dining = str(session.execute(
        text("SELECT id FROM ledger_accounts WHERE user_id = :u AND name = 'Food & Dining'"), {"u": user}
    ).scalar_one())
    tx = client.post("/api/transactions", json=_expense(mpesa, category_id=dining)).json()["transaction"]
    assert tx["category"] == "Food & Dining"
    cleared = client.patch(f"/api/transactions/{tx['id']}/category", json={"category_id": None})
    assert cleared.status_code == 200
    assert cleared.json()["transaction"]["category"] in (None, chart.UNCATEGORISED)


def test_an_explicit_null_note_clears_it(client, mpesa):
    tx = client.post("/api/transactions", json=_expense(mpesa, note="team lunch")).json()["transaction"]
    updated = client.patch(f"/api/transactions/{tx['id']}", json={"note": None}).json()["transaction"]
    assert updated["note"] is None


# ---- ledger reset ----------------------------------------------------------------------
def test_reset_keeping_structure_removes_only_money(client, session, user, mpesa):
    client.post("/api/transactions", json=_expense(mpesa))
    accounts_before = _count(session, "SELECT count(*) FROM ledger_accounts WHERE user_id = :u", u=user)
    response = client.post("/api/ledger/reset", json={"keep_structure": True})
    assert response.status_code == 200
    assert _count(session, "SELECT count(*) FROM transactions WHERE user_id = :u", u=user) == 0
    assert _count(session, "SELECT count(*) FROM entries WHERE user_id = :u", u=user) == 0
    assert _count(session, "SELECT count(*) FROM ledger_accounts WHERE user_id = :u", u=user) == accounts_before


def test_full_reset_starts_over_from_default_categories(client, session, user, mpesa):
    client.post("/api/transactions", json=_expense(mpesa))
    client.put("/api/budgets/payroll", json={"gross_minor": 6000000})
    assert client.post("/api/ledger/reset", json={"keep_structure": False}).status_code == 200
    names = {r[0] for r in session.execute(
        text("SELECT name FROM ledger_accounts WHERE user_id = :u"), {"u": user}).all()}
    assert {name for name, _ in chart.STANDARD_CATEGORIES} <= names
    assert "M-Pesa" not in names
    assert _count(session, "SELECT count(*) FROM payroll_profiles WHERE user_id = :u", u=user) == 0


def test_the_append_only_guard_still_holds_after_a_reset(client, session, user, mpesa):
    """reset_user_ledger switches the guard off only inside its own call."""
    client.post("/api/ledger/reset", json={"keep_structure": True})
    tx = client.post("/api/transactions", json=_expense(mpesa)).json()["transaction"]
    with pytest.raises(Exception, match="append-only"), session.begin_nested():
        session.execute(text("DELETE FROM transactions WHERE id = :t"), {"t": tx["id"]})
