"""Smart auto-categorization for named Tills/PayBills and learned user rules."""

from __future__ import annotations

import re
from typing import Any
from uuid import UUID

from sqlalchemy import text

from app.services import chart

_PHONE_RE = re.compile(r"^(?:\+?254|0)[17]\d{8}$")
_BRANCH_STRIP_RE = re.compile(
    r"(?:\s+-\s+.*$|\s+(?:supermarket|supermarkets|limited|ltd|kenya|branch|mall|express|online)\b.*$)",
    re.IGNORECASE,
)

# Built-in Kenyan named merchant/till/paybill hints (matched ONLY on named businesses/tills, never phone numbers).
_BUILTIN_MERCHANT_CATEGORIES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("naivas", "quickmart", "carrefour", "cleanshelf", "magunas", "chandarana", "khetias", "java house", "artcaffe", "kfc", "chicken inn", "pizza inn", "galitos", "glovo", "uber eats"), "Food & Dining"),
    (("kplc", "kenya power", "nairobi water", "eldowas", "kiwasco", "zuku", "safaricom home", "faiba", "jtl", "starlink", "gotv", "dstv", "showmax"), "Utilities"),
    (("totalenergies", "total ", "rubis", "shell", "vivo energy", "ola energy", "hass petroleum", "uber", "bolt", "little cab", "super metro", "kenya airways", "jambojet", "sgr", "madaraka express"), "Transport & Fuel"),
    (("goodlife", "haltons", "aga khan", "nairobi hospital", "gertrude", "mp shah", "equity afia", "bliss", "sha ", "shif", "nhif"), "Health"),
    (("jumia", "kilimall", "decathlon", "lc waikiki", "miniso", "woolworths"), "Shopping"),
    (("angama", "imax", "century cinemax", "anga cinema", "netflix", "spotify"), "Entertainment"),
)


def is_phone_number(value: str | None) -> bool:
    if not value:
        return False
    digits = re.sub(r"[\s\-()]", "", value.strip())
    return bool(_PHONE_RE.match(digits))


def normalize_phone(value: str) -> str:
    digits = re.sub(r"[\s\-()]", "", value.strip())
    if digits.startswith("+254"):
        return "0" + digits[4:]
    if digits.startswith("254") and len(digits) == 12:
        return "0" + digits[3:]
    return digits


def normalize_merchant_key(name: str | None) -> str | None:
    if not name:
        return None
    cleaned = _BRANCH_STRIP_RE.sub("", name.strip())
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned.lower())
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) < 2 or is_phone_number(cleaned):
        return None
    return cleaned[:120]


def resolve_category(
    db: Any,
    user_id: UUID,
    *,
    account_kind: str = "expense",
    tx_kind: str = "",
    counterparty: str | None = None,
    counterparty_ref: str | None = None,
) -> UUID:
    """Resolve an expense or income category account ID using learned user rules + built-in merchant hints."""
    norm_ref = (
        normalize_phone(counterparty_ref)
        if counterparty_ref and is_phone_number(counterparty_ref)
        else (counterparty_ref.strip().lower() if counterparty_ref and counterparty_ref.strip() else None)
    )
    merchant_key = normalize_merchant_key(counterparty)

    # 1. Exact counterparty_ref rule (phone number or till/paybill code)
    if norm_ref:
        cat_id = db.execute(
            text(
                "SELECT r.category_account_id FROM categorization_rules r"
                " JOIN ledger_accounts a ON a.id = r.category_account_id"
                " WHERE r.user_id = :u AND r.match_type = 'counterparty_ref' AND r.match_value = :v"
                "   AND a.kind = :kind AND a.archived_at IS NULL"
            ),
            {"u": user_id, "v": norm_ref, "kind": account_kind},
        ).scalar_one_or_none()
        if cat_id is not None:
            db.execute(
                text(
                    "UPDATE categorization_rules SET hit_count = hit_count + 1, updated_at = now()"
                    " WHERE user_id = :u AND match_type = 'counterparty_ref' AND match_value = :v"
                ),
                {"u": user_id, "v": norm_ref},
            )
            return cat_id

    # 2. Learned merchant_key rule
    if merchant_key:
        cat_id = db.execute(
            text(
                "SELECT r.category_account_id FROM categorization_rules r"
                " JOIN ledger_accounts a ON a.id = r.category_account_id"
                " WHERE r.user_id = :u AND r.match_type = 'merchant_key' AND r.match_value = :v"
                "   AND a.kind = :kind AND a.archived_at IS NULL"
            ),
            {"u": user_id, "v": merchant_key, "kind": account_kind},
        ).scalar_one_or_none()
        if cat_id is not None:
            db.execute(
                text(
                    "UPDATE categorization_rules SET hit_count = hit_count + 1, updated_at = now()"
                    " WHERE user_id = :u AND match_type = 'merchant_key' AND match_value = :v"
                ),
                {"u": user_id, "v": merchant_key},
            )
            return cat_id

    # 3. Built-in Kenyan Till/PayBill/Merchant defaults (expenses only)
    if account_kind == "expense":
        is_business_flow = tx_kind in {"mpesa.paybill", "mpesa.till", "coop.till_payment", "coop.card_purchase"}
        if merchant_key and (is_business_flow or not is_phone_number(counterparty)):
            haystack = f" {merchant_key} "
            for keywords, category_name in _BUILTIN_MERCHANT_CATEGORIES:
                if any(kw in haystack for kw in keywords):
                    return chart.get_or_create_account(db, user_id, category_name, "expense")
        return chart.get_or_create_account(db, user_id, chart.UNCATEGORISED, "expense")

    return chart.get_or_create_account(db, user_id, chart.UNCATEGORISED_INCOME, "income")


def resolve_expense_category(
    db: Any,
    user_id: UUID,
    *,
    tx_kind: str,
    counterparty: str | None,
    counterparty_ref: str | None,
) -> UUID:
    return resolve_category(
        db,
        user_id,
        account_kind="expense",
        tx_kind=tx_kind,
        counterparty=counterparty,
        counterparty_ref=counterparty_ref,
    )

def save_rule(
    db: Any,
    user_id: UUID,
    *,
    match_type: str,
    match_value: str,
    category_account_id: UUID,
) -> None:
    if match_type not in ("counterparty_ref", "merchant_key"):
        raise ValueError("Invalid rule match_type.")
    clean_val = (
        normalize_phone(match_value)
        if match_type == "counterparty_ref" and is_phone_number(match_value)
        else (normalize_merchant_key(match_value) if match_type == "merchant_key" else match_value.strip().lower())
    )
    if not clean_val:
        raise ValueError("Rule match value cannot be empty.")

    db.execute(
        text(
            "INSERT INTO categorization_rules (user_id, match_type, match_value, category_account_id)"
            " VALUES (:u, :t, :v, :c)"
            " ON CONFLICT (user_id, match_type, match_value)"
            " DO UPDATE SET category_account_id = EXCLUDED.category_account_id, updated_at = now()"
        ),
        {"u": user_id, "t": match_type, "v": clean_val, "c": category_account_id},
    )