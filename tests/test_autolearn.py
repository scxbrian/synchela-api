"""Which transactions count as "the same payee" when one is filed by hand."""

import pytest

from app.services.autolearn import keys_for


@pytest.mark.parametrize(
    ("name", "ref", "expected"),
    [
        ("JOHN DOE", "254712345678", {("counterparty_ref", "0712345678"), ("merchant_key", "john doe")}),
        (None, "+254712345678", {("counterparty_ref", "0712345678")}),
        ("NAIVAS SUPERMARKET - WESTLANDS", "123456", {("counterparty_ref", "123456"), ("merchant_key", "naivas")}),
        ("Naivas Supermarket Kilimani", None, {("merchant_key", "naivas")}),
        ("KPLC PREPAID", "888880", {("counterparty_ref", "888880"), ("merchant_key", "kplc prepaid")}),
    ],
)
def test_keys_identify_the_payee(name, ref, expected):
    assert keys_for(name, ref) == expected


def test_a_shared_bank_paybill_is_not_a_payee_by_itself():
    assert keys_for("Equity Paybill Account", "247247") == {("merchant_key", "equity paybill account")}


def test_a_phone_number_in_the_name_is_only_used_as_a_number():
    assert keys_for("0712345678", None) == set()


def test_nothing_to_go_on_gives_no_keys():
    assert keys_for(None, None) == set()
    assert keys_for("ab", "x") == set()


# ---- against a real database (skipped unless TEST_DATABASE_URL is set) ----------------------

from fastapi.testclient import TestClient  # noqa: E402

from app.core.db import get_db  # noqa: E402
from app.main import create_app  # noqa: E402


@pytest.fixture
def api_client(session):
    app = create_app()

    def override_get_db():
        yield session

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as client:
        yield client
    app.dependency_overrides.clear()


def _sms(client, headers, code, amount, name, phone, day):
    body = (
        f"{code} Confirmed. Ksh{amount}.00 sent to {name} {phone} on {day}/11/25 at 10:15 PM."
        " New M-PESA balance is Ksh8,500.00. Transaction cost, Ksh0.00."
    )
    res = client.post("/api/ingest/sms", headers=headers, json={"sender": "MPESA", "body": body, "received_at": f"2025-11-{day}T22:15:05+03:00"})
    assert res.status_code == 200, res.text


def test_filing_one_payment_files_its_older_look_alikes(api_client: TestClient):
    reg = api_client.post(
        "/api/auth/register",
        json={"email": "learn@example.com", "display_name": "Learner", "password": "correct-horse-battery-staple-99", "device_name": "Test"},
    )
    headers = {"Authorization": f"Bearer {reg.json()['token']}"}
    _sms(api_client, headers, "SKA0000001", "1,000", "MAMA MBOGA", "0711000111", "10")
    _sms(api_client, headers, "SKA0000002", "1,200", "MAMA MBOGA", "0711000111", "12")
    _sms(api_client, headers, "SKA0000003", "900", "MAMA MBOGA", "0711000111", "14")
    _sms(api_client, headers, "SKA0000004", "5,000", "SOMEONE ELSE", "0722000222", "15")

    txs = api_client.get("/api/transactions", headers=headers, params={"all_time": "true", "q": "MAMA"}).json()["transactions"]
    assert len(txs) == 3
    food = next(a for a in api_client.get("/api/accounts", headers=headers).json()["accounts"] if a["name"] == "Food & Dining")

    res = api_client.post(f"/api/categories/{food['id']}/entries", headers=headers, json={"transaction_ids": [txs[0]["id"]]})
    assert res.status_code == 200, res.text
    assert res.json()["updated"] == 1
    assert res.json()["similar_moved"] == 2

    after = api_client.get("/api/transactions", headers=headers, params={"all_time": "true"}).json()["transactions"]
    by_name = {}
    for t in after:
        by_name.setdefault(t["title"], set()).add(t["category"])
    assert by_name.get("Sent to MAMA MBOGA") == {"Food & Dining"}
    assert "Food & Dining" not in by_name.get("Sent to SOMEONE ELSE", set())
