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
    # A client-generated key (a UUID from the mobile outbox). Replaying the same key returns
    # the transaction already created instead of posting it twice. `external_ref` is accepted
    # as an alias because the mobile app's first builds send that name.
    idempotency_key: str | None = Field(default=None, min_length=8, max_length=100)
    external_ref: str | None = Field(default=None, min_length=8, max_length=100)

    @property
    def client_key(self) -> str | None:
        key = self.idempotency_key or self.external_ref
        return key.strip() if key and key.strip() else None

    @field_validator("occurred_at")
    @classmethod
    def in_nairobi_and_not_far_in_future(cls, value: datetime) -> datetime:
        nairobi_dt = value.astimezone(NAIROBI)
        if nairobi_dt > datetime.now(NAIROBI) + timedelta(days=1):
            raise ValueError("occurred_at cannot be far in the future (Africa/Nairobi).")
        return nairobi_dt


class RecategoriseIn(BaseModel):
    """`null` clears the category: the entry moves back to Uncategorised (or Uncategorised
    Income), which is what the ledger calls "no category"."""

    category_id: UUID | None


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


class LedgerResetIn(BaseModel):
    keep_structure: bool = True