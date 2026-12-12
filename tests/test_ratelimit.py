"""Which address the rate limiter counts against.

Web traffic arrives through the Cloudflare Worker, whose address many visitors share; the
Worker's X-Synchela-Client-IP is believed only together with the shared secret. Everything
else is counted by the last X-Forwarded-For entry, the one our own proxy wrote.
"""

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.errors import install_error_handlers
from app.core.ratelimit import _client_ip, rate_limit, reset_rate_limits

SECRET = "s3cret-for-tests"


@pytest.fixture
def with_secret(monkeypatch):
    monkeypatch.setenv("PROXY_SECRET", SECRET)
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def ip_for(headers: dict[str, str]) -> str:
    app = FastAPI()

    @app.get("/ip")
    def ip(request_ip: str = Depends(_client_ip)) -> dict:
        return {"ip": request_ip}

    return TestClient(app).get("/ip", headers=headers).json()["ip"]


def test_worker_visitor_ip_used_with_the_secret(with_secret):
    headers = {
        "X-Synchela-Proxy-Key": SECRET,
        "X-Synchela-Client-IP": "41.90.1.2",
        "X-Forwarded-For": "172.70.0.9",
    }
    assert ip_for(headers) == "41.90.1.2"


def test_worker_visitor_ip_ignored_with_a_wrong_secret(with_secret):
    headers = {"X-Synchela-Proxy-Key": "guess", "X-Synchela-Client-IP": "1.1.1.1", "X-Forwarded-For": "41.90.1.2"}
    assert ip_for(headers) == "41.90.1.2"


def test_worker_visitor_ip_ignored_when_no_secret_is_configured():
    get_settings.cache_clear()
    headers = {"X-Synchela-Proxy-Key": "", "X-Synchela-Client-IP": "1.1.1.1", "X-Forwarded-For": "41.90.1.2"}
    assert ip_for(headers) == "41.90.1.2"


def test_last_forwarded_entry_wins_over_client_supplied_ones():
    assert ip_for({"X-Forwarded-For": "6.6.6.6, 41.90.1.2"}) == "41.90.1.2"


def test_falls_back_to_the_connection_address():
    assert ip_for({}) == "testclient"


def test_visitors_behind_the_worker_get_separate_allowances(with_secret, monkeypatch):
    reset_rate_limits()
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/limited", dependencies=[Depends(rate_limit("t", 2, 60))])
    def limited() -> dict:
        return {"ok": True}

    client = TestClient(app)

    def call(visitor: str) -> int:
        headers = {
            "x-enforce-rate-limit": "1",
            "X-Synchela-Proxy-Key": SECRET,
            "X-Synchela-Client-IP": visitor,
            "X-Forwarded-For": "172.70.0.9",  # the same Cloudflare address for everyone
        }
        return client.get("/limited", headers=headers).status_code

    assert [call("41.90.1.2") for _ in range(3)] == [200, 200, 429]
    assert call("41.90.7.7") == 200
    reset_rate_limits()
