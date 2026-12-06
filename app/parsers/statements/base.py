"""Shared types and pdfplumber table/coordinate utilities for statement parsers."""

from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

import pdfplumber

NAIROBI = ZoneInfo("Africa/Nairobi")
MAX_BYTES = 10 * 1024 * 1024

MONEY_RE = re.compile(r"^-?\d{1,3}(?:,\d{3})*(?:\.\d{2})$|^-?\d+(?:\.\d{2})$")
SIGNED_MONEY_RE = re.compile(r"^\(?[+-]?\d{1,3}(?:,\d{3})*(?:\.\d{2})\)?$")

FEE_WORDS = (
    "charge",
    "tariff",
    "excise duty",
    "withdrawal fee",
    "transaction fee",
    "annual fe",
    "commission",
    "card issuing fee",
)

MONTHS = {
    "jan": 1, "january": 1,
    "feb": 2, "february": 2,
    "mar": 3, "march": 3,
    "apr": 4, "april": 4,
    "may": 5,
    "jun": 6, "june": 6,
    "jul": 7, "july": 7,
    "aug": 8, "august": 8,
    "sep": 9, "sept": 9, "september": 9,
    "oct": 10, "october": 10,
    "nov": 11, "november": 11,
    "dec": 12, "december": 12,
}


class StatementParseError(ValueError):
    pass


@dataclass(frozen=True)
class StatementRow:
    reference: str
    occurred_at: datetime
    title: str
    kind: str  # income | expense | transfer | fee | interest
    amount_minor: int
    balance_minor: int | None = None
    note: str | None = None
    counterparty: str | None = None
    target_provider: str | None = None
    inflow: bool = False


@dataclass(frozen=True)
class ParsedStatement:
    provider_key: str
    rows: list[StatementRow]
    account_identifier: str | None = None  # e.g. '0712345678', Co-op account no, MMF member no
    holder_phones: set[str] = field(default_factory=set)


def minor(raw: str | None) -> int | None:
    if not raw:
        return None
    s = raw.replace(",", "").replace("(", "").replace(")", "").strip()
    if not s or s in ("-", "--", "0.00", "0"):
        return 0 if s in ("0.00", "0") else None
    try:
        return abs(int((Decimal(s) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP)))
    except InvalidOperation:
        return None


def signed_minor(raw: str | None) -> int | None:
    if not raw:
        return None
    s = raw.replace(",", "").strip()
    if not s or s in ("-", "--"):
        return None
    neg = s.startswith("-") or (s.startswith("(") and s.endswith(")"))
    val = minor(s)
    if val is None:
        return None
    return -val if neg else val


def extract_holder_phones(header_text: str) -> set[str]:
    """Extract normalized 9-digit Kenyan phone suffixes (e.g. '705984412') from page-1 metadata.

    An account number is a long digit run that can hide something phone-shaped (Equity's
    '0170123456789' contains '123456789'), and a false suffix here makes
    contains_holder_phone() mistake an ordinary payment for a transfer to the user's own
    wallet. A candidate therefore counts only when it does not sit inside a longer run.
    """
    found: set[str] = set()
    for m in re.finditer(r"(?:\+?254|0)([17]\d{8})\b", header_text[:1500]):
        before = header_text[: m.start()]
        if len(before) - len(before.rstrip("0123456789")):
            continue  # embedded in a longer number, e.g. an account number
        found.add(m.group(1))
    return found


def contains_holder_phone(text_val: str, holder_phones: set[str]) -> bool:
    if not holder_phones:
        return False
    digits_only = re.sub(r"\D", "", text_val)
    return any(p in digits_only for p in holder_phones)


def open_pdf(pdf_bytes: bytes, password: str | None = None) -> pdfplumber.PDF:
    if not pdf_bytes or len(pdf_bytes) > MAX_BYTES or not pdf_bytes.lstrip().startswith(b"%PDF"):
        raise StatementParseError("Invalid or oversized PDF file (max 10 MB).")
    try:
        pdf = pdfplumber.open(io.BytesIO(pdf_bytes), password=password or "")
        if not pdf.pages:
            pdf.close()
            raise StatementParseError("PDF contains no pages.")
        return pdf
    except StatementParseError:
        raise
    except Exception as exc:
        msg = str(exc).lower()
        if "password" in msg or "encrypt" in msg:
            raise StatementParseError("PDF requires a valid password (e.g. National ID).") from exc
        raise StatementParseError("Unable to read PDF content.") from exc


def extract_tables_all_pages(
    pdf: pdfplumber.PDF,
    *,
    vertical_strategy: str = "lines",
    horizontal_strategy: str = "lines",
) -> list[list[list[str]]]:
    """Extract cleaned 2D tables across all pages using grid lines or text alignment."""
    tables: list[list[list[str]]] = []
    settings = {
        "vertical_strategy": vertical_strategy,
        "horizontal_strategy": horizontal_strategy,
        "snap_tolerance": 4,
        "join_tolerance": 4,
    }
    for page in pdf.pages:
        for raw_tbl in page.extract_tables(settings) or []:
            cleaned = [
                [" ".join((cell or "").split()).strip() for cell in row]
                for row in raw_tbl
                if any((cell or "").strip() for cell in row)
            ]
            if cleaned:
                tables.append(cleaned)
    return tables