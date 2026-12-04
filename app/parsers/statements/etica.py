"""Dedicated Etica Capital MMF PDF statement parser."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta

from app.parsers.statements.base import (
    MONTHS,
    NAIROBI,
    ParsedStatement,
    StatementParseError,
    StatementRow,
    contains_holder_phone,
    extract_holder_phones,
    extract_tables_all_pages,
    minor,
    open_pdf,
    signed_minor,
)

_ETICA_DATE_RE = re.compile(
    r"^(?:([A-Z][a-z]{2,8}\.?)\s+(\d{1,2})\s*,\s*(\d{4})|(\d{1,2})\s*,\s*(\d{4})\s+([A-Z][a-z]{2,8}\.?))$"
)


def _parse_etica_date(raw: str) -> datetime | None:
    m = _ETICA_DATE_RE.match(" ".join(raw.split()).strip())
    if not m:
        return None
    mon1, d1, y1, d2, y2, mon2 = m.groups()
    mon = MONTHS.get((mon1 or mon2).rstrip(".").lower())
    if not mon:
        return None
    try:
        return datetime(int(y1 or y2), mon, int(d1 or d2), 12, 0, tzinfo=NAIROBI)
    except ValueError:
        return None


def _extract_member_no(page1_text: str) -> str | None:
    m = re.search(r"Account\s+Number\s*:?\s*([A-Z0-9-]{5,24})\b", page1_text, re.I)
    return m.group(1) if m else None


def parse_etica_pdf(pdf_bytes: bytes, password: str | None = None) -> ParsedStatement:
    with open_pdf(pdf_bytes, password) as pdf:
        page1_text = pdf.pages[0].extract_text() or ""
        if not page1_text.strip():
            raise StatementParseError("No extractable text found in Etica MMF PDF.")
        account_id = _extract_member_no(page1_text)
        holder_phones = extract_holder_phones(page1_text)
        tables = extract_tables_all_pages(pdf, vertical_strategy="lines", horizontal_strategy="lines")
        if not tables:
            tables = extract_tables_all_pages(pdf, vertical_strategy="text", horizontal_strategy="text")

    rows: list[StatementRow] = []
    idx = 0
    for tbl in tables:
        for cells in tbl:
            if len(cells) < 4:
                continue
            occ = _parse_etica_date(cells[0])
            if occ is None:
                continue

            narr = " ".join(cells[1].split()).strip()
            if not narr or narr.lower().startswith("total"):
                continue

            if len(cells) >= 5:
                # 5-col: [Date, Description, Credit/In, Debit/Out, Balance]
                credit = minor(cells[2]) or 0
                debit = minor(cells[3]) or 0
                bal = signed_minor(cells[4])
                if credit > 0 and debit == 0:
                    amt, is_withdrawal = credit, False
                elif debit > 0:
                    amt, is_withdrawal = debit, True
                else:
                    continue
            else:
                # 4-col: [Date, Description, Amount (parentheses = debit), Balance]
                val_tok = cells[2].strip()
                amt = minor(val_tok) or 0
                bal = signed_minor(cells[3])
                if amt <= 0:
                    continue
                low_check = narr.lower()
                is_withdrawal = val_tok.startswith("(") or val_tok.startswith("-") or low_check.startswith(
                    ("withdrawal", "send money", "mpesa fee")
                )

            low = narr.lower()
            if low.startswith("interest"):
                kind, title, target_prov, inflow = "interest", "Etica Daily Interest", None, True
            elif "fee" in low:
                kind, title, target_prov, inflow = "fee", narr, None, False
            elif low.startswith("investment"):
                kind, title, target_prov, inflow = "transfer", "Invested in Etica", "mpesa", True
            elif low.startswith("withdrawal"):
                kind, title, target_prov, inflow = "transfer", "Withdrawn from Etica", "mpesa", False
            elif low.startswith("send money") and contains_holder_phone(narr, holder_phones):
                kind, title, target_prov, inflow = "transfer", "Withdrawn from Etica to M-Pesa", "mpesa", False
            else:
                kind, title, target_prov, inflow = ("expense" if is_withdrawal else "income"), narr, None, not is_withdrawal

            ref = "ETICA-" + hashlib.sha256(f"{occ.date()}:{narr}:{amt}:{bal}:{idx}".encode()).hexdigest()[:16].upper()
            rows.append(
                StatementRow(
                    reference=ref,
                    occurred_at=occ + timedelta(seconds=idx % 60),
                    title=title[:180],
                    kind=kind,
                    amount_minor=amt,
                    balance_minor=bal,
                    note=narr[:450] if narr != title else None,
                    target_provider=target_prov,
                    inflow=inflow,
                )
            )
            idx += 1

    return ParsedStatement(
        provider_key="etica",
        rows=rows,
        account_identifier=account_id,
        holder_phones=holder_phones,
    )