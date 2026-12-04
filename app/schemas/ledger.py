from datetime import datetime, timedelta
from typing import Literal
from uuid import UUID
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, Field, field_validator

NAIROBI = ZoneInfo("Africa/Nairobi")


class ManualTransactionIn(BaseModel):
    kind: Literal["expense", "income", "transfer"]
    title: str = Field(min_length=1, max_length=200)
    amount_minor: int = Field(gt=0)
    occurred_at: AwareDatetime
    account_id: UUID
    category_id: UUID | None = None
    to_account_id: UUID | None = None
    fee_minor: int = Field(default=0, ge=0)
    note: str | None = Field(default=None, max_length=500)

    @field_validator("occurred_at")
    @classmethod
    def in_nairobi_and_not_far_in_future(cls, value: datetime) -> datetime:
        nairobi_dt = value.astimezone(NAIROBI)
        if nairobi_dt > datetime.now(NAIROBI) + timedelta(days=1):
            raise ValueError("occurred_at cannot be far in the future (Africa/Nairobi).")
        return nairobi_dt


class RecategoriseIn(BaseModel):
    category_id: UUID


class TransactionMetaIn(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    note: str | None = Field(default=None, max_length=500)
    exclude_from_totals: bool | None = None

class AccountCreateIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    kind: Literal["asset", "liability", "expense", "income"]
    subtype: Literal["cash", "mpesa", "bank", "mmf", "savings", "card", "loan"] | None = None


class AccountBalanceIn(BaseModel):
    balance_minor: int
    occurred_at: AwareDatetime | None = None


class AccountUpdateIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)

class BulkAssignCategoryIn(BaseModel):
    transaction_ids: list[UUID] = Field(min_length=1, max_length=200)