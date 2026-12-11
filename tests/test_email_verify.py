"""Email verification codes and the account-claim rule for Google/Apple sign-in."""

import pytest
from fastapi.testclient import TestClient

from app.core.db import get_db
from app.main import create_app
from app.services import email_verify


def test_codes_are_bound_to_the_user():
    a = "00000000-0000-0000-0000-000000000001"
    b = "00000000-0000-0000-0000-000000000002"
    assert email_verify._hash(a, "123456") == email_verify._hash(a, "123456")
    assert email_verify._hash(a, "123456") != email_verify._hash(b, "123456")
    assert email_verify._hash(a, "123456") != email_verify._hash(a, "123457")


def test_delivery_failure_does_not_raise(monkeypatch):
    def boom(*_a, **_k):
        raise OSError("smtp down")

    monkeypatch.setattr(email_verify.mailer, "send", boom)
    email_verify.deliver("a@example.com", "A", "123456")  # logged, not raised


# ---- against a real database (skipped unless TEST_DATABASE_URL is set) ----------------------


@pytest.fixture
def api_client(session, monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(email_verify, "deliver", lambda email, name, code: sent.append(code))
    app = create_app()

    def override_get_db():
        yield session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        client.sent = sent
        yield client
    app.dependency_overrides.clear()


def _register(client, email="verify@example.com"):
    res = client.post(
        "/api/auth/register",
        json={"email": email, "display_name": "Ver Ify", "password": "correct-horse-battery-staple-99", "device_name": "Test"},
    )
    assert res.status_code == 201, res.text
    return res.json(), {"Authorization": f"Bearer {res.json()['token']}"}


def test_sign_up_sends_a_code_and_the_code_verifies(api_client: TestClient):
    body, headers = _register(api_client)
    assert body["user"]["email_verified"] is False
    assert len(api_client.sent) == 1

    wrong = api_client.post("/api/auth/email/verify", headers=headers, json={"code": "000000" if api_client.sent[0] != "000000" else "111111"})
    assert wrong.status_code == 400
    assert "4 tries left" in wrong.json()["detail"] or "tries left" in str(wrong.json())

    ok = api_client.post("/api/auth/email/verify", headers=headers, json={"code": api_client.sent[0]})
    assert ok.status_code == 200, ok.text
    assert ok.json()["user"]["email_verified"] is True


def test_resend_waits_a_minute(api_client: TestClient):
    _, headers = _register(api_client, "resend@example.com")
    again = api_client.post("/api/auth/email/send-code", headers=headers)
    assert again.status_code == 400


def test_five_wrong_guesses_burn_the_code(api_client: TestClient):
    _, headers = _register(api_client, "guess@example.com")
    real = api_client.sent[0]
    wrong = "999999" if real != "999999" else "888888"
    for _ in range(5):
        api_client.post("/api/auth/email/verify", headers=headers, json={"code": wrong})
    res = api_client.post("/api/auth/email/verify", headers=headers, json={"code": real})
    assert res.status_code == 400


def test_google_sign_in_takes_over_an_unverified_password_account(api_client: TestClient, session):
    from app.services import auth

    _, headers = _register(api_client, "victim@example.com")
    user = auth.get_or_create_oauth_user(session, "google", "google-sub-1", "victim@example.com", "Real Owner")
    profile = auth.get_profile(session, user.id)
    assert profile["has_password"] is False  # the squatter's password is gone
    assert profile["email_verified"] is True
    assert api_client.get("/api/auth/me", headers=headers).status_code == 401  # and their device is signed out


def test_an_account_from_before_verification_keeps_its_password_on_google_sign_in(api_client: TestClient, session):
    """0016: password accounts made before verification shipped were never asked, so they count
    as verified and a Google sign-in must not remove their password."""
    import importlib.util
    from pathlib import Path

    from sqlalchemy import text

    from app.services import auth

    path = Path(__file__).resolve().parent.parent / "migrations" / "versions" / "0016_grandfather_verified_emails.py"
    spec = importlib.util.spec_from_file_location("grandfather_0016", path)
    grandfather = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(grandfather)
    _, headers = _register(api_client, "early@example.com")
    session.execute(
        text("UPDATE users SET created_at = TIMESTAMPTZ '2026-12-01T09:00:00+03:00' WHERE email = 'early@example.com'")
    )
    for statement in grandfather.UPGRADE:
        session.execute(text(statement))

    user = auth.get_or_create_oauth_user(session, "google", "google-sub-2", "early@example.com", "Early Owner")
    session.commit()
    profile = auth.get_profile(session, user.id)
    assert profile["has_password"] is True
    assert api_client.get("/api/auth/me", headers=headers).status_code == 200
