"""Forgot password: codes, the same answer for unknown emails, and signing everyone out."""

import pytest
from fastapi.testclient import TestClient

from app.core.db import get_db
from app.main import create_app
from app.services import password_reset


def test_reset_codes_differ_from_verification_codes():
    from app.services import email_verify

    uid = "00000000-0000-0000-0000-000000000001"
    assert password_reset._hash(uid, "123456") != email_verify._hash(uid, "123456")


def test_a_mail_outage_is_logged_not_raised(monkeypatch):
    def boom(*_a, **_k):
        raise OSError("smtp down")

    monkeypatch.setattr(password_reset.mailer, "send", boom)
    password_reset.deliver("a@example.com", "A", "123456")


# ---- against a real database (skipped unless TEST_DATABASE_URL is set) ----------------------


@pytest.fixture
def api_client(session, monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(password_reset, "deliver", lambda email, name, code: sent.append(code))
    monkeypatch.setattr("app.services.email_verify.deliver", lambda *a: None)
    app = create_app()

    def override_get_db():
        yield session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        client.sent = sent
        yield client
    app.dependency_overrides.clear()


OLD = "correct-horse-battery-staple-99"
NEW = "lantern-harbour-mango-7"


def _register(client, email="reset@example.com"):
    res = client.post("/api/auth/register", json={"email": email, "display_name": "Re Set", "password": OLD, "device_name": "Phone"})
    assert res.status_code == 201, res.text
    return {"Authorization": f"Bearer {res.json()['token']}"}


def test_unknown_email_gets_the_same_answer(api_client: TestClient):
    res = api_client.post("/api/auth/password/forgot", json={"email": "nobody@example.com"})
    assert res.status_code == 200
    assert api_client.sent == []


def test_full_reset_signs_out_and_the_new_password_works(api_client: TestClient):
    headers = _register(api_client)
    assert api_client.post("/api/auth/password/forgot", json={"email": "RESET@example.com"}).status_code == 200
    code = api_client.sent[-1]

    res = api_client.post("/api/auth/password/reset", json={"email": "reset@example.com", "code": code, "new_password": NEW})
    assert res.status_code == 200, res.text
    assert api_client.get("/api/auth/me", headers=headers).status_code == 401  # the old phone is out

    login = api_client.post("/api/auth/login", json={"email": "reset@example.com", "password": NEW, "device_name": "Phone 2"})
    assert login.status_code == 200
    assert login.json()["user"]["email_verified"] is True
    old = api_client.post("/api/auth/login", json={"email": "reset@example.com", "password": OLD})
    assert old.status_code == 401


def test_a_code_works_once_and_wrong_guesses_run_out(api_client: TestClient):
    _register(api_client, "guess2@example.com")
    api_client.post("/api/auth/password/forgot", json={"email": "guess2@example.com"})
    real = api_client.sent[-1]
    wrong = "000000" if real != "000000" else "111111"
    for _ in range(5):
        api_client.post("/api/auth/password/reset", json={"email": "guess2@example.com", "code": wrong, "new_password": NEW})
    res = api_client.post("/api/auth/password/reset", json={"email": "guess2@example.com", "code": real, "new_password": NEW})
    assert res.status_code == 400


def test_weak_new_password_is_refused_and_the_code_survives(api_client: TestClient):
    _register(api_client, "weak@example.com")
    api_client.post("/api/auth/password/forgot", json={"email": "weak@example.com"})
    code = api_client.sent[-1]
    weak = api_client.post("/api/auth/password/reset", json={"email": "weak@example.com", "code": code, "new_password": "Password2026"})
    assert weak.status_code == 400
    ok = api_client.post("/api/auth/password/reset", json={"email": "weak@example.com", "code": code, "new_password": NEW})
    assert ok.status_code == 200
