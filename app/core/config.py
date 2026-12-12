"""Settings, read once from environment variables (or a local .env file)."""

import os
from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


def _split(value: str) -> list[str]:
    return [item.strip() for item in value.split(",") if item.strip()]


class Settings(BaseSettings):
    # extra="ignore": the shared .env also holds POSTGRES_* values for Docker Compose.
    # ENV_FILE lets the tests opt out of .env entirely: otherwise whatever the developer
    # (or CI, which copies .env.example) happens to have set there leaks into every test.
    model_config = SettingsConfigDict(env_file=os.environ.get("ENV_FILE", ".env"), extra="ignore")

    app_env: Literal["development", "production"] = "development"
    database_url: str  # required; the app refuses to start without it
    cors_origins: str = ""  # comma-separated; leave empty in production

    # Origins of the web app (e.g. https://finance-web.vercel.app). Browser requests that
    # change data must come from one of these. In production, empty means "refuse them all".
    app_origins: str = ""
    # None = decide from app_env. Set false only to test over plain http.
    cookie_secure: bool | None = None

    # OAuth & session signing settings (all optional until OAuth is enabled in .env)
    session_secret: str = ""
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = ""
    apple_client_id: str = ""
    # The iOS app's bundle id: the audience of ID tokens from native Sign in with Apple.
    apple_bundle_id: str = ""
    # More Google client ids whose ID tokens we accept (e.g. the iOS client), comma-separated.
    # The Android app asks for tokens addressed to google_client_id, so it needs nothing here.
    google_extra_client_ids: str = ""
    apple_team_id: str = ""
    apple_key_id: str = ""
    apple_private_key: str = ""
    apple_redirect_uri: str = ""
    frontend_url: str = ""

    # Shared with the Cloudflare Worker that serves the web app. Requests from the Worker carry
    # it in X-Synchela-Proxy-Key with the visitor's real IP in X-Synchela-Client-IP; without
    # it every web visitor would look like one of a few Cloudflare addresses to the rate
    # limiter. Generate with: openssl rand -hex 32. Empty = the Worker's IP header is ignored.
    proxy_secret: str = ""

    # Outgoing email (verification codes). Any SMTP provider; port 465 uses SSL, others STARTTLS.
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_user: str = ""
    smtp_password: str = ""
    mail_from: str = ""  # e.g. "SyncHela <hello@synchela.co.ke>"; defaults to smtp_user

    # Payments are stubbed until a provider (Daraja, Paystack, Pesapal) is chosen. While the
    # stub is on, POST /api/billing/payments/{id}/confirm marks a checkout paid with no money
    # moving. None = on in development, off in production; set BILLING_STUB_ENABLED=true to
    # test the paywall on a server that only has test users.
    billing_stub_enabled: bool | None = None

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    @property
    def cors_origin_list(self) -> list[str]:
        return _split(self.cors_origins)

    @property
    def app_origin_list(self) -> list[str]:
        return _split(self.app_origins)

    @property
    def billing_stub_active(self) -> bool:
        return (not self.is_production) if self.billing_stub_enabled is None else self.billing_stub_enabled

    @property
    def use_secure_cookies(self) -> bool:
        return self.is_production if self.cookie_secure is None else self.cookie_secure

    @property
    def session_cookie_name(self) -> str:
        # The __Host- prefix makes browsers refuse the cookie unless it is Secure, has
        # Path=/ and names no Domain, so a sibling subdomain cannot overwrite it.
        return "__Host-session" if self.use_secure_cookies else "session"


@lru_cache
def get_settings() -> Settings:
    return Settings()