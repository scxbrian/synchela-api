"""Dedicated Safaricom M-Pesa PDF statement parser."""

from __future__ import annotations

import re
from datetime import datetime

from app.parsers.statements.base import (
    FEE_WORDS,
    NAIROBI,
    ParsedStatement,
    StatementParseError,
    StatementRow,
    extract_holder_phones,
    extract_tables_all_pages,
    minor,
    open_pdf,
    signed_minor,
)
from app.services import chart

_RECEIPT_RE = re.compile(r"^[A-Z0-9]{10}$")
_TITLE_RULES = (
    (r"^Customer Transfer to\s+(.+)$", "Sent to "),
    (r"^Funds received from\s+(.+)$", "Received from "),
    (r"^(?:Pay Bill|Merchant Payment)(?:\s+Online)?\s+to\s+(.+)$", ""),
    (r"^Customer Withdrawal At\s+(.+)$", "Cash withdrawal · "),
)


def _mpesa_meta(details: str, *, inflow: bool = False) -> tuple[str, str | None, str | None]:
    clean = re.sub(r"\s+", " ", details).strip()
    if not clean:
        return "M-Pesa Transaction", None, None

    savings_key = chart.match_savings_provider(clean)
    if savings_key:
        savings_name = chart.provider_name(savings_key)
        title = f"From {savings_name}" if inflow else f"To {savings_name}"
        return title, savings_name, savings_key

    mmf_key = chart.match_mmf_provider(clean)
    if mmf_key:
        mmf_name = chart.provider_name(mmf_key)
        return f"{mmf_name} Transfer", mmf_name, mmf_key

    if "400200" in clean or "co-op" in clean.lower():
        return "Co-op Bank Transfer", "Co-op Bank", "coop"

    if clean.lower().startswith("airtime purchase"):
        return "Airtime", None, None

    pochi_match = re.match(
        r"^(?:Small Business Payment|Customer Payment to Small Business)(?:\s+(?:to|-))?\s+(.+)$",
        clean,
        re.IGNORECASE,
    )
    if pochi_match:
        target = re.sub(r"[\s-]+$|(?:\s+-\s+\d+.*$)|\s+Acc\..*$", "", pochi_match.group(1), flags=re.IGNORECASE).strip()
        title = f"Pochi La Biashara · {target}" if target else "Pochi La Biashara"
        return title[:180], (target[:120] or "Pochi La Biashara"), None

    for pat, prefix in _TITLE_RULES:
        m = re.match(pat, clean, re.IGNORECASE)
        if m:
            target = re.sub(r"[\s-]+$|(?:\s+-\s+\d+.*$)|\s+Acc\..*$", "", m.group(1), flags=re.IGNORECASE).strip()
            title = f"{prefix}{target}".strip() if target else clean
            return (title or clean)[:180], (target[:120] or None), None

    return clean[:180], None, None


def _extract_mobile_number(page1_text: str) -> str | None:
    m = re.search(r"Mobile\s+Number\s*:?\s*(?:\+?254|0)([17]\d{8})\b", page1_text, re.IGNORECASE)
    if m:
        return "0" + m.group(1)
    phones = sorted(extract_holder_phones(page1_text))
    return ("0" + phones[0]) if phones else None


def parse_mpesa_pdf(pdf_bytes: bytes, password: str | None = None) -> ParsedStatement:
    with open_pdf(pdf_bytes, password) as pdf:
        page1_text = pdf.pages[0].extract_text() or ""
        if not page1_text.strip():
            raise StatementParseError("No extractable text found in M-Pesa PDF.")
        account_id = _extract_mobile_number(page1_text)
        holder_phones = extract_holder_phones(page1_text)
        tables = extract_tables_all_pages(pdf, vertical_strategy="lines", horizontal_strategy="lines")
        if not tables:
            tables = extract_tables_all_pages(pdf, vertical_strategy="text", horizontal_strategy="text")

    rows: list[StatementRow] = []
    for tbl in tables:
        for cells in tbl:
            if len(cells) < 6:
                continue
            receipt = cells[0].replace(" ", "").strip().upper()
            if not _RECEIPT_RE.match(receipt):
                continue

            ts_raw = " ".join(cells[1].split())
            try:
                occ = datetime.strptime(ts_raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=NAIROBI)
            except ValueError:
                continue

            details = " ".join(cells[2].split()).strip()
            status = cells[3].strip().lower()
            if status in ("failed", "cancelled", "reversed"):
                continue

            # Standard 7-column layout: [Receipt, Time, Details, Status, Paid In, Withdrawn, Balance]
            if len(cells) >= 7:
                paid_in = minor(cells[4]) or 0
                withdrawn = minor(cells[5]) or 0
                bal = signed_minor(cells[6])
            else:
                # 6-column fallback when Status column is omitted
                paid_in = minor(cells[3]) or 0
                withdrawn = minor(cells[4]) or 0
                bal = signed_minor(cells[5])

            if paid_in > 0 and withdrawn == 0:
                inflow, amt = True, paid_in
            elif withdrawn > 0:
                inflow, amt = False, withdrawn
            else:
                continue

            title, cp, target_prov = _mpesa_meta(details, inflow=inflow)
            if target_prov:
                kind = "transfer"
            elif not inflow and any(w in details.lower() for w in FEE_WORDS):
                kind = "fee"
            else:
                kind = "income" if inflow else "expense"

            rows.append(
                StatementRow(
                    reference=receipt,
                    occurred_at=occ,
                    title=title,
                    kind=kind,
                    amount_minor=amt,
                    balance_minor=bal,
                    note=details[:450] if details != title else None,
                    counterparty=cp,
                    target_provider=target_prov,
                    inflow=inflow,
                )
            )

    return ParsedStatement(
        provider_key="mpesa",
        rows=rows,
        account_identifier=account_id,
        holder_phones=holder_phones,
    )