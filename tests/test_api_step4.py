"""End-to-end API tests for Step 4: registration, mobile tokens, Nairobi timezone, and ledger routes."""

from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.core.db import get_db
from app.main import create_app

NAIROBI = ZoneInfo("Africa/Nairobi")


@pytest.fixture
def api_client(session):
    app = create_app()

    def override_get_db():
        yield session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


def test_register_provisions_mobile_token_and_seeds_categories(api_client: TestClient):
    res = api_client.post(
        "/api/auth/register",
        json={
            "email": "brian@devboma.co.ke",
            "display_name": "Brian Kennedy",
            "password": "correct-horse-battery-staple-99",
            "device_name": "Samsung Galaxy A12",
        },
    )
    assert res.status_code == 201
    payload = res.json()
    assert payload["user"]["email"] == "brian@devboma.co.ke"
    mobile_token = payload["token"]
    assert mobile_token

    # Bearer token alone authenticates mobile endpoints without cookies or Origin headers
    headers = {"Authorization": f"Bearer {mobile_token}"}
    me = api_client.get("/api/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json()["user"]["display_name"] == "Brian Kennedy"

    accounts = api_client.get("/api/accounts", headers=headers)
    assert accounts.status_code == 200
    names = {a["name"] for a in accounts.json()["accounts"]}
    assert "Food & Dining" in names
    assert "Transport & Fuel" in names


def test_mobile_token_works_for_ingest_and_manual_transactions_with_nairobi_time(api_client: TestClient):
    reg = api_client.post(
        "/api/auth/register",
        json={
            "email": "mobile@devboma.co.ke",
            "display_name": "Mobile User",
            "password": "correct-horse-battery-staple-99",
            "device_name": "Pixel Test",
        },
    )
    headers = {"Authorization": f"Bearer {reg.json()['token']}"}

    # Ingest one M-Pesa SMS using the same mobile bearer token
    sms_res = api_client.post(
        "/api/ingest/sms",
        headers=headers,
        json={
            "sender": "MPESA",
            "body": (
                "SKS1234567 Confirmed. Ksh1,500.00 sent to JANE DOE 0712345678"
                " on 28/11/26 at 10:15 PM. New M-PESA balance is Ksh8,500.00."
                " Transaction cost, Ksh23.00."
            ),
            "received_at": "2026-11-28T22:15:05+03:00",
        },
    )
    assert sms_res.status_code == 200
    assert sms_res.json()["status"] == "created"

    # Fetch accounts to get M-Pesa wallet and Food & Dining category
    accts = api_client.get("/api/accounts", headers=headers).json()["accounts"]
    mpesa = next(a for a in accts if a["subtype"] == "mpesa")
    dining = next(a for a in accts if a["name"] == "Food & Dining")
    transport = next(a for a in accts if a["name"] == "Transport & Fuel")

    # 2026-11-28T22:30:00Z is 2026-11-29 01:30:00 EAT (Nairobi) -> occurred_on must be 2026-11-29
    tx_res = api_client.post(
        "/api/transactions",
        headers=headers,
        json={
            "kind": "expense",
            "title": "Late Night Chapati",
            "amount_minor": 35_000,
            "occurred_at": "2026-11-28T22:30:00Z",
            "account_id": mpesa["id"],
            "category_id": dining["id"],
            "note": "Eldoret kibanda",
        },
    )
    assert tx_res.status_code == 201
    tx = tx_res.json()["transaction"]
    assert tx["occurred_on"] == "2026-11-29"
    assert tx["category"] == "Food & Dining"

    # Recategorise to Transport & Fuel and edit title/note
    recat = api_client.patch(
        f"/api/transactions/{tx['id']}/category",
        headers=headers,
        json={"category_id": transport["id"]},
    )
    assert recat.status_code == 200
    assert recat.json()["transaction"]["category"] == "Transport & Fuel"

    meta = api_client.patch(
        f"/api/transactions/{tx['id']}",
        headers=headers,
        json={"title": "Late Night Boda", "note": "Ride home"},
    )
    assert meta.status_code == 200
    assert meta.json()["transaction"]["title"] == "Late Night Boda"
    assert meta.json()["transaction"]["note"] == "Ride home"


def test_custom_account_token_lifecycle_and_self_service_account_delete(api_client: TestClient):
    api_client.post(
        "/api/auth/register",
        json={
            "email": "delete-me@devboma.co.ke",
            "display_name": "Delete Test",
            "password": "correct-horse-battery-staple-99",
        },
    )

    # Create and archive a custom account using session cookie auth
    created_acct = api_client.post(
        "/api/accounts",
        json={"name": "Cash Wallet", "kind": "asset", "subtype": "cash"},
    )
    assert created_acct.status_code == 201
    acct_id = created_acct.json()["account"]["id"]

    archived = api_client.delete(f"/api/accounts/{acct_id}")
    assert archived.status_code == 200
    assert archived.json()["account"]["archived"] is True

    # Mint and revoke an ingest token
    tok = api_client.post("/api/auth/tokens", json={"name": "Backup Forwarder", "scope": "ingest"})
    assert tok.status_code == 201
    assert tok.json()["token"]

    revoked = api_client.delete("/api/auth/tokens/Backup Forwarder")
    assert revoked.status_code == 200

    # Delete user account completely
    # It asks for the password first (POST: the same as DELETE /auth/me, with a body).
    deleted = api_client.post("/api/auth/delete-account", json={"password": "correct-horse-battery-staple-99"})
    assert deleted.status_code == 200
    assert deleted.json() == {"ok": True}

    # Session is immediately invalid after account purge
    assert api_client.get("/api/auth/me").status_code == 401

def test_sms_batch_ingests_each_message_and_answers_in_order(api_client: TestClient):
    reg = api_client.post(
        "/api/auth/register",
        json={
            "email": "batch@devboma.co.ke",
            "display_name": "Batch User",
            "password": "correct-horse-battery-staple-99",
            "device_name": "Pixel Test",
        },
    )
    headers = {"Authorization": f"Bearer {reg.json()['token']}"}
    sent = {
        "sender": "MPESA",
        "body": (
            "SKS7654321 Confirmed. Ksh700.00 sent to JOHN DOE 0712345679"
            " on 27/11/26 at 9:15 AM. New M-PESA balance is Ksh9,300.00."
            " Transaction cost, Ksh13.00."
        ),
        "received_at": "2026-11-27T09:15:05+03:00",
    }
    res = api_client.post(
        "/api/ingest/sms/batch",
        headers=headers,
        json={"messages": [sent, sent, {"sender": "Mum", "body": "Call me", "received_at": "2026-11-27T10:00:00+03:00"}]},
    )
    assert res.status_code == 200, res.text
    statuses = [r["status"] for r in res.json()["results"]]
    assert statuses == ["created", "duplicate", "discarded"]

