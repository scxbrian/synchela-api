from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
import re
from urllib.parse import parse_qs, urlparse


@dataclass(slots=True)
class ParsedReceipt:
    merchant: str | None
    total_minor: int | None
    vat_minor: int | None
    occurred_on: str | None
    invoice_number: str | None
    qr_url: str | None


_MONEY_RE = re.compile(r"(?:KES|KSH|TOTAL|GROSS|AMOUNT\s*DUE)?\s*[:=]?\s*([0-9]{1,3}(?:,[0-9]{3})*\.[0-9]{2}|[0-9]+\.[0-9]{2})", re.IGNORECASE)
_TOTAL_LINE_RE = re.compile(r"\b(?:GRAND\s+TOTAL|TOTAL\s+AMOUNT|TOTAL|AMOUNT\s+DUE|NET\s+PAYABLE)\b", re.IGNORECASE)
_VAT_LINE_RE = re.compile(r"\b(?:TOTAL\s+VAT|VAT\s+AMOUNT|VAT\b|TAX\b)", re.IGNORECASE)
_INVOICE_RE = re.compile(r"\b(?:CU\s*INVOICE\s*(?:NO|NUMBER)?|INVOICE\s*(?:NO|NUMBER|#)|RECEIPT\s*(?:NO|#))\s*[:#-]?\s*([A-Z0-9/-]{6,32})", re.IGNORECASE)
_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{2,4})\b")


def _to_minor(raw: str) -> int | None:
    try:
        val = Decimal(raw.replace(",", ""))
        if val <= 0:
            return None
        return int((val * 100).quantize(Decimal("1")))
    except InvalidOperation:
        return None


def _normalize_date(raw: str) -> str | None:
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y"):
        try:
            return datetime.strptime(raw, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def parse_receipt_payload(qr_text: str | None = None, raw_text: str | None = None) -> ParsedReceipt:
    merchant: str | None = None
    total_minor: int | None = None
    vat_minor: int | None = None
    occurred_on: str | None = None
    invoice_number: str | None = None
    qr_url: str | None = None

    clean_qr = (qr_text or "").strip()
    if clean_qr:
        if clean_qr.startswith(("http://", "https://")):
            qr_url = clean_qr
            parsed = urlparse(clean_qr)
            qs = parse_qs(parsed.query)
            for key in ("cuin", "inv", "invoice", "receipt", "num"):
                if qs.get(key):
                    invoice_number = qs[key][0].strip()
                    break
            if not invoice_number:
                tail = [seg for seg in parsed.path.split("/") if seg]
                if tail and len(tail[-1]) >= 8 and any(ch.isdigit() for ch in tail[-1]):
                    invoice_number = tail[-1]
        else:
            raw_text = f"{clean_qr}\n{raw_text or ''}".strip()

    lines = [ln.strip() for ln in (raw_text or "").splitlines() if ln.strip()]
    for ln in lines[:6]:
        upper = ln.upper()
        if any(skip in upper for skip in ("P.O.", "BOX", "PIN:", "VAT:", "TEL:", "RECEIPT", "INVOICE", "ETIMS", "TIMS")):
            continue
        if len(ln) >= 3 and sum(c.isalpha() for c in ln) >= 3:
            merchant = ln.title() if ln.isupper() else ln
            break

    candidate_amounts: list[int] = []
    for ln in lines:
        if not occurred_on:
            dm = _DATE_RE.search(ln)
            if dm:
                occurred_on = _normalize_date(dm.group(1))
        if not invoice_number:
            im = _INVOICE_RE.search(ln)
            if im:
                invoice_number = im.group(1).strip()

        amounts_in_line = [_to_minor(m.group(1)) for m in _MONEY_RE.finditer(ln)]
        amounts_in_line = [a for a in amounts_in_line if a is not None]
        if amounts_in_line:
            candidate_amounts.extend(amounts_in_line)
            if _TOTAL_LINE_RE.search(ln):
                total_minor = max(amounts_in_line)
            elif _VAT_LINE_RE.search(ln) and vat_minor is None:
                vat_minor = max(amounts_in_line)

    if total_minor is None and candidate_amounts:
        total_minor = max(candidate_amounts)

    return ParsedReceipt(
        merchant=merchant,
        total_minor=total_minor,
        vat_minor=vat_minor,
        occurred_on=occurred_on or date.today().isoformat(),
        invoice_number=invoice_number,
        qr_url=qr_url,
    )

from pydantic import BaseModel
from app.services.receipt_parser import parse_receipt_payload


class ReceiptParseIn(BaseModel):
    qr_text: str | None = None
    raw_text: str | None = None


