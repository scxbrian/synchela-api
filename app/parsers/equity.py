"""Equity Bank / Equitel SMS alert parser (sender EquityBank / Equity / Equitel)."""

import re
from datetime import datetime

from app.core.clock import NAIROBI
from app.parsers.common import (
    AMOUNT,
    mask_phone,
    month_number,
    nairobi,
    to_minor,
    trailing_digits,
)
from app.parsers.types import Ignored, Parsed, ParseResult, Unrecognised

# --- messages that have no ledger effect -------------------------------------------------
_DECLINED = re.compile(r"\b(?:declined|unsuccessful)\b", re.IGNORECASE)
_FAILED = re.compile(r"\btransaction\s+failed\b", re.IGNORECASE)
_REQUEST = re.compile(r"\brequest\s+to\s+pay\b.*\bhas\s+been\s+received\b", re.IGNORECASE)
_MARKETING = re.compile(r"\b(?:do not qualify|pre-?approved loan|win big|dial \*\d+#)\b", re.IGNORECASE)

_TS = (
    r"(?:on\s+)?"
    r"(?P<d>\d{1,2})[-/](?P<mon>[A-Za-z]{3}|\d{1,2})[-/](?P<y>\d{2,4})"
    r"(?:\s+(?:at\s+)?(?P<h>\d{1,2}):(?P<mi>\d{2})(?::(?P<s>\d{2}))?(?:\s*(?P<ap>AM|PM))?)?"
)
_BAL = r"(?:new\s+|avail(?:able)?\s+)?(?:equitel\s+)?bal(?:ance)?\s*(?:is\s*)?(?:KES|Ksh)\.?\s*(?P<bal>" + AMOUNT + r")"
_REF = r"(?:Ref(?:erence)?|Txn|Receipt)\.?\s*:?\s*(?P<ref>[A-Z0-9]{8,14})"
_FEE = r"(?:Transaction\s+cost|Charges?|Fee)\s*(?:is\s*)?(?:KES|Ksh)\.?\s*(?P<fee>" + AMOUNT + r")"
_STOP = r"(?=\s+(?:to\s+(?:a/c|account)|from\s+(?:a/c|account)|on\s+\d|Ref(?:erence)?\.?|Txn|Receipt|(?:new\s+|avail(?:able)?\s+)?(?:equitel\s+)?bal|Transaction\s+cost|Charges?|Fee)|\.|$)"

# --- incoming funds / credit alert --------------------------------------------------------
_CREDITED = re.compile(
    r"(?:Dear [^,]+,\s*)?"
    r"(?:you have received|your (?:a/c|account)\s*(?P<acct1>[\d*X]+)?\s*has been credited with)\s+"
    r"(?P<cur>KES|Ksh)\.?\s*(?P<amt>" + AMOUNT + r")"
    r"(?:\s+from\s+(?P<who>.+?)" + _STOP + r")?"
    r"(?:\s+to\s+(?:a/c|account)\s*(?P<acct2>[\d*X]+))?"
    r"(?:\s+" + _TS + r")?"
    r"(?:.*?" + _REF + r")?"
    r"(?:.*?" + _BAL + r")?",
    re.IGNORECASE | re.DOTALL,
)

# --- outgoing transfer / debit / payment alert --------------------------------------------
_DEBITED = re.compile(
    r"(?:Dear [^,]+,\s*)?"
    r"(?:you have (?:sent|paid|transferred|withdrawn)|your (?:a/c|account)\s*(?P<acct1>[\d*X]+)?\s*has been debited with)\s+"
    r"(?P<cur>KES|Ksh)\.?\s*(?P<amt>" + AMOUNT + r")"
    r"(?:\s+(?:to|at)\s+(?P<who>.+?)" + _STOP + r")?"
    r"(?:\s+from\s+(?:a/c|account)\s*(?P<acct2>[\d*X]+))?"
    r"(?:\s+" + _TS + r")?"
    r"(?:.*?" + _REF + r")?"
    r"(?:.*?" + _BAL + r")?"
    r"(?:.*?" + _FEE + r")?",
    re.IGNORECASE | re.DOTALL,
)

# --- card / POS / online payment ----------------------------------------------------------
_CARD = re.compile(
    r"Card\s+(?:PAYMENT|purchase)\s+.*?of\s+(?P<cur>[A-Z]{3})\s+(?P<amt>" + AMOUNT + r")"
    r"\s+(?:at\s+)?(?P<merchant>.+?)\s+(?:was\s+)?successful"
    r"(?:.*?" + _TS + r")?"
    r"(?:.*?" + _REF + r")?"
    r"(?:.*?" + _BAL + r")?",
    re.IGNORECASE | re.DOTALL,
)

# --- Equitel USSD / SIM wallet confirmation format ----------------------------------------
_EQUITEL_CONFIRMED = re.compile(
    r"^(?P<ref>[A-Z0-9]{8,14})\s+Confirmed\.\s*"
    r"(?P<cur>KES|Ksh)\.?\s*(?P<amt>" + AMOUNT + r")\s+"
    r"(?P<verb>sent to|paid to|received from|withdrawn from)\s+"
    r"(?P<who>.+?)" + _STOP +
    r"(?:\s+" + _TS + r")?"
    r"(?:.*?" + _BAL + r")?"
    r"(?:.*?" + _FEE + r")?",
    re.IGNORECASE | re.DOTALL,
)


def _parse_ts(m: re.Match[str], arrival: datetime) -> tuple[datetime, bool]:
    gd = m.groupdict()
    if not gd.get("d") or not gd.get("mon") or not gd.get("y"):
        return arrival, False
    mon_raw = gd["mon"]
    mon = int(mon_raw) if mon_raw.isdigit() else month_number(mon_raw)
    y_raw = gd["y"]
    year = int(y_raw) + (2000 if len(y_raw) == 2 else 0)
    hour = int(gd["h"]) if gd.get("h") else 12
    minute = int(gd["mi"]) if gd.get("mi") else 0
    second = int(gd["s"]) if gd.get("s") else 0
    return nairobi(year, mon, int(gd["d"]), hour, minute, second, meridiem=gd.get("ap")), True


def parse(text: str, received_at: datetime) -> ParseResult:
    arrival = received_at.astimezone(NAIROBI)

    if _DECLINED.search(text):
        return Ignored("declined")
    if _FAILED.search(text):
        return Ignored("failed")
    if _REQUEST.search(text):
        return Ignored("request_acknowledged")
    if _MARKETING.search(text):
        return Ignored("marketing")

    try:
        if m := _CARD.search(text):
            amount = to_minor(m["amt"])
            if amount == 0:
                return Ignored("zero_amount")
            occ, from_msg = _parse_ts(m, arrival)
            return Parsed(
                kind="equity.card_purchase",
                provider="equity",
                amount_minor=amount,
                currency=m["cur"].upper(),
                counterparty=m["merchant"].strip(" ."),
                reference=m.groupdict().get("ref"),
                balance_after_minor=to_minor(m["bal"]) if m.groupdict().get("bal") else None,
                occurred_at=occ,
                date_from_message=from_msg,
            )

        if m := _EQUITEL_CONFIRMED.search(text.strip()):
            amount = to_minor(m["amt"])
            if amount == 0:
                return Ignored("zero_amount")
            gd = m.groupdict()
            occ, from_msg = _parse_ts(m, arrival)
            verb = gd["verb"].lower()
            who = (gd.get("who") or "").strip(" .") or None
            phone_match = re.search(r"\b(0[17]\d{8}|254[17]\d{8})\b", who or "")
            if "received" in verb:
                kind = "equity.credited"
            elif "withdrawn" in verb:
                kind = "equity.withdrawal"
            elif "mpesa" in text.lower() or "m-pesa" in text.lower():
                kind = "equity.mpesa_transfer"
            else:
                kind = "equity.debited"
            return Parsed(
                kind=kind,
                provider="equity",
                amount_minor=amount,
                reference=gd.get("ref"),
                counterparty=who,
                counterparty_ref=mask_phone(phone_match.group(1)) if phone_match else None,
                balance_after_minor=to_minor(gd["bal"]) if gd.get("bal") else None,
                fee_minor=to_minor(gd["fee"]) if gd.get("fee") else None,
                occurred_at=occ,
                date_from_message=from_msg,
            )

        if m := _CREDITED.search(text):
            amount = to_minor(m["amt"])
            if amount == 0:
                return Ignored("zero_amount")
            gd = m.groupdict()
            occ, from_msg = _parse_ts(m, arrival)
            acct = gd.get("acct1") or gd.get("acct2")
            who = (gd.get("who") or "").strip(" .") or None
            low = text.lower()
            kind = "equity.deposit_from_mpesa" if ("mpesa" in low or "m-pesa" in low) else "equity.credited"
            return Parsed(
                kind=kind,
                provider="equity",
                amount_minor=amount,
                reference=gd.get("ref"),
                counterparty=who,
                account_suffix=trailing_digits(acct) if acct else None,
                balance_after_minor=to_minor(gd["bal"]) if gd.get("bal") else None,
                occurred_at=occ,
                date_from_message=from_msg,
            )

        if m := _DEBITED.search(text):
            amount = to_minor(m["amt"])
            if amount == 0:
                return Ignored("zero_amount")
            gd = m.groupdict()
            occ, from_msg = _parse_ts(m, arrival)
            acct = gd.get("acct1") or gd.get("acct2")
            who = (gd.get("who") or "").strip(" .") or None
            low = text.lower()
            if "mpesa" in low or "m-pesa" in low:
                kind = "equity.mpesa_transfer"
            elif "withdraw" in low or "atm" in low:
                kind = "equity.withdrawal"
            else:
                kind = "equity.debited"
            phone_match = re.search(r"\b(0[17]\d{8}|254[17]\d{8})\b", who or "")
            return Parsed(
                kind=kind,
                provider="equity",
                amount_minor=amount,
                reference=gd.get("ref"),
                counterparty=who,
                counterparty_ref=mask_phone(phone_match.group(1)) if phone_match else None,
                account_suffix=trailing_digits(acct) if acct else None,
                balance_after_minor=to_minor(gd["bal"]) if gd.get("bal") else None,
                fee_minor=to_minor(gd["fee"]) if gd.get("fee") else None,
                occurred_at=occ,
                date_from_message=from_msg,
            )
    except (ValueError, KeyError):
        return Unrecognised("invalid_value")

    return Unrecognised("equity_unknown_format")