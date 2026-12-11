"""Plans, the 30-day trial, Free/Pro gates, and the stubbed checkout, through HTTP."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.core.config import get_settings
from app.core.db import get_db
from app.main import create_app
from app.services import auth, chart, plans

EMAIL = "brian@example.com"
PASSWORD = "a perfectly fine passphrase"


@pytest.fixture
def make_client(session, monkeypatch):
    def build(env: dict | None = None) -> TestClient:
        monkeypatch.delenv("COOKIE_SECURE", raising=False)
        for key, value in (env or {}).items():
            monkeypatch.setenv(key, value)
        get_settings.cache_clear()
        app = create_app()
        app.dependency_overrides[get_db] = lambda: session
        return TestClient(app)

    yield build
    get_settings.cache_clear()


@pytest.fixture
def user(session):
    return auth.create_user(session, EMAIL, "Brian", PASSWORD)


@pytest.fixture
def client(make_client, user):
    c = make_client()
    c.post("/api/auth/login", json={"email": EMAIL, "password": PASSWORD})
    return c


def end_trial(session, user):
    session.execute(text("UPDATE users SET trial_ends_at = now() - interval '1 day' WHERE id = :u"), {"u": user})


def expense_category(session, user, name="Food & Dining"):
    return str(session.execute(
        text("SELECT id FROM ledger_accounts WHERE user_id = :u AND name = :n"), {"u": user, "n": name}
    ).scalar_one())


# ---- trial -------------------------------------------------------------------------------
def test_a_new_account_starts_a_30_day_pro_trial(client):
    plan = client.get("/api/billing/plan").json()
    assert (plan["plan"], plan["status"]) == ("pro", "trialing")
    assert plan["trial_days_left"] in (30, 31)
    assert all(plan["features"].values())


def test_after_the_trial_the_account_is_free(client, session, user):
    end_trial(session, user)
    plan = client.get("/api/billing/plan").json()
    assert (plan["plan"], plan["status"], plan["trial_days_left"]) == ("free", "free", None)
    assert not any(plan["features"].values())


def test_prices_are_weekly_75_and_yearly_3000_with_no_forever_by_default(client):
    plan = client.get("/api/billing/plan").json()
    prices = {p["plan"]: p["amount_minor"] for p in plan["prices"]}
    assert prices == {"weekly": 7_500, "yearly": 300_000}
    assert plan["offer"] is None


# ---- gates -------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "call",
    [
        lambda c: c.get("/api/reconcile"),
        lambda c: c.get("/api/budgets/payroll"),
        lambda c: c.put("/api/budgets/payroll", json={"gross_minor": 6_000_000}),
        lambda c: c.post("/api/import/receipt", json={"raw_text": "TOTAL 100"}),
        lambda c: c.get("/api/insights", params={"granularity": "year"}),
        lambda c: c.get("/api/insights", params={"granularity": "month", "date": "2020-01-15"}),
    ],
    ids=["reconcile", "payroll-get", "payroll-put", "receipt", "insights-year", "insights-old-month"],
)
def test_pro_features_answer_402_on_free(client, session, user, call):
    end_trial(session, user)
    response = call(client)
    assert response.status_code == 402
    assert response.json()["error"]["code"] == "plan_required"


def test_free_still_gets_this_months_insights_and_home(client, session, user):
    end_trial(session, user)
    assert client.get("/api/insights").status_code == 200
    overview = client.get("/api/overview").json()
    assert overview["payroll"]["locked"] is True


def test_free_can_budget_three_categories_and_edit_them(client, session, user):
    end_trial(session, user)
    names = ["Food & Dining", "Transport", "Shopping", "Entertainment"]
    ids = []
    for name in names:
        row = session.execute(
            text("SELECT id FROM ledger_accounts WHERE user_id = :u AND kind = 'expense' AND name = :n"),
            {"u": user, "n": name},
        ).scalar_one_or_none()
        ids.append(str(row or chart.get_or_create_account(session, user, name, "expense")))
    for cid in ids[:3]:
        assert client.put(f"/api/budgets/{cid}", json={"limit_minor": 100_000}).status_code == 200
    fourth = client.put(f"/api/budgets/{ids[3]}", json={"limit_minor": 100_000})
    assert fourth.status_code == 402
    assert fourth.json()["error"]["code"] == "plan_limit_exceeded"
    assert client.put(f"/api/budgets/{ids[0]}", json={"limit_minor": 200_000}).status_code == 200


def test_statement_quota_counts_imports_not_transactions(session, user):
    end_trial(session, user)
    for _ in range(2):
        plans.record_statement_import(session, user, "mpesa", imported=400)
    assert plans.statement_usage(session, user)["used"] == 2
    plans.check_statement_quota(session, user)  # 2 of 3: still allowed
    plans.record_statement_import(session, user, "mpesa", imported=1)
    with pytest.raises(plans.PlanLimitExceeded):
        plans.check_statement_quota(session, user)


# ---- stubbed checkout --------------------------------------------------------------------
def test_stub_checkout_then_confirm_activates_pro(client, session, user):
    end_trial(session, user)
    started = client.post("/api/billing/checkout", json={"plan": "weekly"})
    assert started.status_code == 201
    payment = started.json()["payment"]
    assert (payment["status"], payment["amount_minor"], payment["provider"]) == ("pending", 7_500, "stub")
    assert client.get("/api/billing/plan").json()["plan"] == "free"  # nothing until paid

    confirmed = client.post(f"/api/billing/payments/{payment['id']}/confirm")
    assert confirmed.status_code == 200
    plan = confirmed.json()["plan"]
    assert (plan["plan"], plan["status"], plan["interval"]) == ("pro", "active", "weekly")
    expires = datetime.fromisoformat(plan["expires_at"])
    assert 6 <= (expires - datetime.now(UTC)).days <= 7


def test_confirming_twice_does_not_add_time_twice(client, session, user):
    end_trial(session, user)
    pid = client.post("/api/billing/checkout", json={"plan": "weekly"}).json()["payment"]["id"]
    first = client.post(f"/api/billing/payments/{pid}/confirm").json()["plan"]["expires_at"]
    second = client.post(f"/api/billing/payments/{pid}/confirm").json()["plan"]["expires_at"]
    assert first == second


def test_buying_during_the_trial_keeps_the_trial_days(client):
    pid = client.post("/api/billing/checkout", json={"plan": "weekly"}).json()["payment"]["id"]
    plan = client.post(f"/api/billing/payments/{pid}/confirm").json()["plan"]
    left = (datetime.fromisoformat(plan["expires_at"]) - datetime.now(UTC)).days
    assert left >= 36  # 30 trial days, then 7 paid


def test_lifetime_has_no_expiry(client, session):
    plans.start_offer(session, label="Founding member", spots=500)
    pid = client.post("/api/billing/checkout", json={"plan": "lifetime"}).json()["payment"]["id"]
    plan = client.post(f"/api/billing/payments/{pid}/confirm").json()["plan"]
    assert (plan["plan"], plan["interval"], plan["expires_at"]) == ("pro", "lifetime", None)


def test_the_stub_cannot_confirm_in_production_by_default(make_client, session, user):
    c = make_client({"APP_ENV": "production", "APP_ORIGINS": "https://web.example.com", "COOKIE_SECURE": "false"})
    token = auth.create_api_token(session, user, "Pixel", scope="mobile")
    headers = {"Authorization": f"Bearer {token}"}
    pid = c.post("/api/billing/checkout", json={"plan": "weekly"}, headers=headers).json()["payment"]["id"]
    assert c.post(f"/api/billing/payments/{pid}/confirm", headers=headers).status_code == 403


def test_another_users_payment_cannot_be_confirmed(make_client, client, session):
    pid = client.post("/api/billing/checkout", json={"plan": "yearly"}).json()["payment"]["id"]
    other = auth.create_user(session, "eve@example.com", "Eve", PASSWORD)
    token = auth.create_api_token(session, other, "Pixel", scope="mobile")
    response = make_client().post(
        f"/api/billing/payments/{pid}/confirm", headers={"Authorization": f"Bearer {token}"}
    )
    assert response.status_code == 404


# ---- onboarding --------------------------------------------------------------------------
def test_onboarding_goal_and_completion_are_saved(client):
    assert client.get("/api/auth/me").json()["user"]["onboarding"] == {"goal": None, "completed": False, "heard_from": None}
    client.patch("/api/auth/me", json={"onboarding_goal": "fees"})
    user = client.patch("/api/auth/me", json={"onboarding_completed": True}).json()["user"]
    assert user["onboarding"] == {"goal": "fees", "completed": True, "heard_from": None}


# ---- lifetime offers ---------------------------------------------------------------------
def _buy_lifetime(client):
    response = client.post("/api/billing/checkout", json={"plan": "lifetime"})
    if response.status_code != 201:
        return response
    pid = response.json()["payment"]["id"]
    return client.post(f"/api/billing/payments/{pid}/confirm")


def test_forever_cannot_be_bought_without_an_offer(client):
    response = client.post("/api/billing/checkout", json={"plan": "lifetime"})
    assert response.status_code == 409


def test_a_running_offer_shows_on_the_plan_with_its_price_and_spots(client, session):
    plans.start_offer(session, label="Founding member", spots=500, price_minor=900_000)
    plan = client.get("/api/billing/plan").json()
    assert plan["offer"]["label"] == "Founding member"
    assert (plan["offer"]["spots_total"], plan["offer"]["spots_left"]) == (500, 500)
    assert {p["plan"]: p["amount_minor"] for p in plan["prices"]}["lifetime"] == 900_000


def test_a_started_checkout_holds_a_spot_and_a_paid_one_keeps_it(client, session):
    plans.start_offer(session, label="Promo", spots=2)
    client.post("/api/billing/checkout", json={"plan": "lifetime"})
    assert client.get("/api/billing/plan").json()["offer"]["spots_left"] == 1


def test_the_offer_sells_out(make_client, client, session):
    plans.start_offer(session, label="Promo", spots=1)
    assert _buy_lifetime(client).status_code == 200
    other = auth.create_user(session, "eve@example.com", "Eve", PASSWORD)
    token = auth.create_api_token(session, other, "Pixel", scope="mobile")
    c = make_client()
    headers = {"Authorization": f"Bearer {token}"}
    plan = c.get("/api/billing/plan", headers=headers).json()
    assert plan["offer"]["sold_out"] is True
    assert "lifetime" not in {p["plan"] for p in plan["prices"]}
    assert c.post("/api/billing/checkout", json={"plan": "lifetime"}, headers=headers).status_code == 409


def test_a_hold_expires_after_15_minutes(client, session):
    plans.start_offer(session, label="Promo", spots=1)
    client.post("/api/billing/checkout", json={"plan": "lifetime"})
    session.execute(text("UPDATE billing_payments SET created_at = now() - interval '16 minutes'"))
    assert client.get("/api/billing/plan").json()["offer"]["spots_left"] == 1


def test_spots_can_be_raised_but_not_below_what_is_sold(client, session):
    plans.start_offer(session, label="Promo", spots=5)
    _buy_lifetime(client)
    assert plans.update_offer(session, spots=50)["offers"][0]["spots_total"] == 50
    with pytest.raises(ValueError, match="already sold"):
        plans.update_offer(session, spots=0)


def test_a_new_promo_stops_the_old_one_and_counts_from_zero(client, session):
    plans.start_offer(session, label="Founding member", spots=500)
    _buy_lifetime(client)
    report = plans.start_offer(session, label="Easter promo", spots=100, price_minor=800_000)
    live, old = report["offers"][0], report["offers"][1]
    assert (live["label"], live["status"], live["sold"]) == ("Easter promo", "live", 0)
    assert (old["label"], old["status"], old["sold"]) == ("Founding member", "stopped", 1)


def test_stopping_takes_forever_off_sale_but_buyers_keep_pro(client, session):
    plans.start_offer(session, label="Promo", spots=10)
    _buy_lifetime(client)
    assert plans.stop_offer(session) is True
    plan = client.get("/api/billing/plan").json()
    assert plan["offer"] is None
    assert (plan["plan"], plan["interval"]) == ("pro", "lifetime")


def test_an_expired_offer_is_off_sale(client, session):
    plans.start_offer(session, label="Promo", spots=10, ends_at=datetime.now(UTC) + timedelta(days=1))
    session.execute(text("UPDATE lifetime_offers SET starts_at = now() - interval '3 days',"
                         " ends_at = now() - interval '1 day'"))
    assert client.get("/api/billing/plan").json()["offer"] is None
    assert client.post("/api/billing/checkout", json={"plan": "lifetime"}).status_code == 409


# ---- where they heard about SyncHela ----------------------------------------------------
def test_heard_from_is_saved_once_with_its_detail(client, session, user):
    first = client.patch("/api/auth/me", json={"heard_from": "ai", "heard_from_detail": " ChatGPT "})
    assert first.json()["user"]["onboarding"]["heard_from"] == "ai"
    client.patch("/api/auth/me", json={"heard_from": "tiktok", "heard_from_detail": "a video"})
    row = session.execute(
        text("SELECT heard_from, heard_from_detail FROM users WHERE id = :u"), {"u": user}
    ).one()
    assert (row.heard_from, row.heard_from_detail) == ("ai", "ChatGPT")


def test_an_unknown_source_is_a_validation_error(client):
    assert client.patch("/api/auth/me", json={"heard_from": "billboard"}).status_code == 422


def test_the_source_report_counts_signups_and_payers(client, session, user, capsys):
    from app.cli import _signups_by_source

    client.patch("/api/auth/me", json={"heard_from": "ai", "heard_from_detail": "Claude"})
    pid = client.post("/api/billing/checkout", json={"plan": "weekly"}).json()["payment"]["id"]
    client.post(f"/api/billing/payments/{pid}/confirm")
    auth.create_user(session, "eve@example.com", "Eve", PASSWORD)
    _signups_by_source(session, 30, details=True)
    out = capsys.readouterr().out
    assert "Sign-ups in the last 30 days: 2" in out
    ai_line = next(line for line in out.splitlines() if line.startswith("ai "))
    assert ai_line.split()[1:4] == ["1", "50%", "1"]  # 1 signup, 50% share, 1 paid
    assert "claude" in out


# ---- the public price list (the website) -------------------------------------------------
def test_the_public_price_list_needs_no_sign_in_and_hides_forever_without_an_offer(make_client):
    body = make_client().get("/api/billing/prices").json()
    assert {p["plan"]: p["amount_minor"] for p in body["prices"]} == {"weekly": 7_500, "yearly": 300_000}
    assert body["offer"] is None


def test_the_public_price_list_shows_forever_while_an_offer_runs(make_client, session):
    plans.start_offer(session, label="Founding member", spots=50)
    body = make_client().get("/api/billing/prices").json()
    assert {p["plan"]: p["amount_minor"] for p in body["prices"]}["lifetime"] == 1_500_000  # KES 15,000 by default
    assert body["offer"]["spots_left"] == 50
