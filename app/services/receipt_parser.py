from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import parse_qs, urlparse


@dataclass(slots=True)
class ParsedReceipt:
    merchant: str | None
    total_minor: int | None
    vat_minor: int | None
    occurred_on: str | None
    invoice_number: str | None
    qr_url: str | None


_MONEY_RE = re.compile(r"(?<![\d.])([0-9]{1,3}(?:,[0-9]{3})+\.[0-9]{2}|[0-9]+\.[0-9]{2})(?![\d])")
# On a line that says TOTAL, "KES 1,450" without cents still counts.
_LOOSE_MONEY_RE = re.compile(r"(?<![\d.,/:-])([0-9]{1,3}(?:,[0-9]{3})+|[0-9]{2,7})(?:\.([0-9]{2}))?(?![\d/:-])")
_TOTAL_LINE_RE = re.compile(r"\b(?:GRAND\s*TOTAL|TOTAL\s*(?:AMOUNT|DUE|PAYABLE|KES|KSH)?|AMOUNT\s*DUE|NET\s*PAYABLE|AMOUNT\s*PAYABLE)\b", re.IGNORECASE)
# "TOTAL VAT", "SUBTOTAL", "TOTAL ITEMS"... are not the amount paid.
_NOT_TOTAL_RE = re.compile(r"VAT|TAX|SUB\s*-?\s*TOTAL|ITEMS?\b|QTY|QUANTITY|DISCOUNT|SAVINGS|POINTS|EXCL|TAXABLE|EXEMPT|ZERO\s*RATED", re.IGNORECASE)
_VAT_LINE_RE = re.compile(r"\b(?:TOTAL\s+VAT|VAT\s*AMOUNT|VAT\b|TAX\b|TAX\s*AMOUNT)", re.IGNORECASE)
# Money handed over and given back: bigger than the bill, never the bill.
_TENDER_RE = re.compile(r"\b(?:CASH|CHANGE|TENDER(?:ED)?|BALANCE|ROUNDING)\b", re.IGNORECASE)
_TAXABLE_RE = re.compile(r"TAXABLE|WITHOUT\s*TAX|EXCL", re.IGNORECASE)
_INVOICE_RE = re.compile(r"\b(?:CU\s*INVOICE\s*(?:NO|NUMBER)?|INVOICE\s*(?:NO|NUMBER|#)|RECEIPT\s*(?:NO|NUMBER|#)|TRANS(?:ACTION)?\s*(?:NO|ID))\s*[.:#-]?\s*([A-Z0-9/-]{6,32})", re.IGNORECASE)
_DATE_RE = re.compile(
    r"\b(\d{4}[-/]\d{2}[-/]\d{2}|\d{1,2}[/.-]\d{1,2}[/.-]\d{2,4}|\d{1,2}[\s-](?:JAN|FEB|MAR|APR|MAY|JUN|JUL|AUG|SEP|OCT|NOV|DEC)[A-Z]*[\s-]\d{2,4})\b",
    re.IGNORECASE,
)
_SKIP_MERCHANT = ("P.O.", "BOX", "PIN", "VAT", "TEL", "RECEIPT", "INVOICE", "ETIMS", "TIMS", "WELCOME", "CASH SALE", "KRA", "DATE", "TIME", "WWW", "@")


def _to_minor(raw: str) -> int | None:
    try:
        val = Decimal(raw.replace(",", ""))
        if val <= 0:
            return None
        return int((val * 100).quantize(Decimal(1)))
    except InvalidOperation:
        return None


def _loose_amounts(line: str) -> list[int]:
    out = []
    for m in _LOOSE_MONEY_RE.finditer(line):
        minor = _to_minor(m.group(1) + ("." + m.group(2) if m.group(2) else ""))
        if minor is not None:
            out.append(minor)
    return out


def _normalize_date(raw: str) -> str | None:
    clean = re.sub(r"\s+", " ", raw.strip())
    for fmt in (
        "%Y-%m-%d", "%Y/%m/%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%d/%m/%y", "%d-%m-%y", "%d.%m.%y",
        "%d %b %Y", "%d-%b-%Y", "%d %b %y", "%d-%b-%y", "%d %B %Y",
    ):
        try:
            day = datetime.strptime(clean.title() if "%b" in fmt or "%B" in fmt else clean, fmt).date()
        except ValueError:
            continue
        # A receipt from the future, or from before M-Pesa existed, is an OCR misread.
        if date(2007, 1, 1) <= day <= date.today():
            return day.isoformat()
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
        if any(skip in upper for skip in _SKIP_MERCHANT):
            continue
        if sum(c.isdigit() for c in ln) > len(ln) / 3:
            continue
        if len(ln) >= 3 and sum(c.isalpha() for c in ln) >= 3:
            merchant = ln.title() if ln.isupper() else ln
            break

    candidate_amounts: list[int] = []
    totals: list[int] = []
    total_label_waiting = False  # "TOTAL" on its own line, the amount on the next
    taxable_minor: int | None = None
    for ln in lines:
        if not occurred_on:
            dm = _DATE_RE.search(ln)
            if dm:
                occurred_on = _normalize_date(dm.group(1))
        if not invoice_number:
            im = _INVOICE_RE.search(ln)
            if im:
                invoice_number = im.group(1).strip()

        if _TOTAL_LINE_RE.search(ln) and not _NOT_TOTAL_RE.search(ln):
            found = _loose_amounts(_TOTAL_LINE_RE.split(ln, maxsplit=1)[-1])
            totals.extend(found)
            total_label_waiting = not found
            continue
        if total_label_waiting:
            total_label_waiting = False
            below = [a for a in (_to_minor(m.group(1)) for m in _MONEY_RE.finditer(ln)) if a is not None]
            if below:
                totals.extend(below)
                continue
        amounts_in_line = [a for a in (_to_minor(m.group(1)) for m in _MONEY_RE.finditer(ln)) if a is not None]
        if not amounts_in_line:
            continue
        if _TAXABLE_RE.search(ln):
            if taxable_minor is None:
                taxable_minor = max(amounts_in_line)
            continue
        if _VAT_LINE_RE.search(ln):
            if vat_minor is None:
                vat_minor = max(amounts_in_line)
            continue
        if not _TENDER_RE.search(ln):
            candidate_amounts.extend(amounts_in_line)

    # The grand total is the biggest "total" (a subtotal before a levy is smaller).
    if totals:
        total_minor = max(totals)
    elif candidate_amounts:
        total_minor = max(candidate_amounts)
    if vat_minor is not None and total_minor is not None and vat_minor >= total_minor:
        vat_minor = None
    # eTIMS receipts print taxable + VAT = total. Thermal print reads 0 as 8 often enough that
    # when the sum is close to the total read, the sum is the better number.
    if taxable_minor is not None and vat_minor is not None:
        summed = taxable_minor + vat_minor
        if total_minor is None or abs(summed - total_minor) <= max(100, total_minor // 50):
            total_minor = summed

    return ParsedReceipt(
        merchant=merchant,
        total_minor=total_minor,
        vat_minor=vat_minor,
        occurred_on=occurred_on,  # None when the receipt shows no readable date
        invoice_number=invoice_number,
        qr_url=qr_url,
    )
