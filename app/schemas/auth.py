from typing import Literal

from pydantic import BaseModel, Field


class LoginIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    password: str = Field(min_length=1, max_length=256)
    device_name: str | None = Field(default=None, min_length=1, max_length=80)


class RegisterIn(BaseModel):
    email: str = Field(min_length=3, max_length=254)
    display_name: str = Field(min_length=1, max_length=120)
    password: str = Field(min_length=12, max_length=256)
    device_name: str | None = Field(default=None, min_length=1, max_length=80)


class TokenCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    scope: Literal["mobile", "ingest"] = "mobile"

class ProfileUpdateIn(BaseModel):
    display_name: str | None = Field(default=None, min_length=1, max_length=120)
    avatar_url: str | None = Field(default=None, max_length=200_000)
    onboarding_goal: Literal["fees", "budget", "salary", "overview"] | None = None
    onboarding_completed: bool | None = None
    # Where they heard about SyncHela. Saved once: later answers are ignored.
    heard_from: Literal[
        "friend", "tiktok", "instagram", "x", "facebook", "whatsapp",
        "youtube", "google", "app_store", "ai", "other",
    ] | None = None
    heard_from_detail: str | None = Field(default=None, max_length=120)


class ChangePasswordIn(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=1, max_length=256)


class DeleteAccountIn(BaseModel):
    """Password accounts send `password`; Google-only accounts send `confirm_email`."""

    password: str | None = Field(default=None, max_length=256)
    confirm_email: str | None = Field(default=None, max_length=254)
