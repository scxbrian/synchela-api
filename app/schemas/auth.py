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