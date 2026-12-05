"""Dedicated Co-operative Bank PDF statement parser (internet banking & Yea App)."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta

from app.parsers.statements.base import (
    FEE_WORDS,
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

_DATE_RE = re.compile(r"^(\d{1,2})[-/\s]*([A-Za-z]{3}|\d{2})[-/\s]+(\d{2,4})$")
_EMBEDDED_DATE_RE = re.compile(r"(?:^|\n)\s*\d{1,2}[-/\s]*(?:[A-Za-z]{3}|\d{2})[-/\s]+\d{2,4}\s*(?:\n|$)")


def _parse_coop_date(raw: str) -> datetime | None:
    cleaned = " ".join(raw.split()).strip()
    m = _DATE_RE.match(cleaned)
    if not m:
        return None
    d_s, mon_s, y_s = m.groups()
    mon = int(mon_s) if mon_s.isdigit() else MONTHS.get(mon_s.lower())
    if not mon or not (1 <= mon <= 12):
        return None
    year = int(y_s) + (2000 if len(y_s) == 2 else 0)
    try:
        return datetime(year, mon, int(d_s), 12, 0, tzinfo=NAIROBI)
    except ValueError:
        return None


def _extract_account_no(page1_text: str) -> str | None:
    m = re.search(r"Account(?:\s+(?:No|Number))?\s*:?\s*(\d{10,16})\b", page1_text, re.IGNORECASE)
    return m.group(1) if m else None


def parse_coop_pdf(pdf_bytes: bytes, password: str | None = None) -> ParsedStatement:
    with open_pdf(pdf_bytes, password) as pdf:
        page1_text = pdf.pages[0].extract_text() or ""
        if not page1_text.strip():
            raise StatementParseError("No extractable text found in Co-operative Bank PDF.")
        account_id = _extract_account_no(page1_text)
        holder_phones = extract_holder_phones(page1_text)

        # Yea App statements use horizontal rules with borderless vertical columns;
        # classic internet banking statements use full grid lines.
        tables = extract_tables_all_pages(pdf, vertical_strategy="text", horizontal_strategy="lines")
        has_tx_header = any(
            any("narration" in c.lower() or "details" in c.lower() or "description" in c.lower() for c in row)
            and any("balance" in c.lower() for row in tbl for c in row)
            for tbl in tables
            for row in tbl
        )
        if not has_tx_header:
            tables = extract_tables_all_pages(pdf, vertical_strategy="lines", horizontal_strategy="lines")
        if not tables:
            tables = extract_tables_all_pages(pdf, vertical_strategy="text", horizontal_strategy="text")

    rows: list[StatementRow] = []
    idx = 0
    for tbl in tables:
        col_map: dict[str, int] = {}
        for cells in tbl:
            low_cells = [" ".join(c.lower().split()) for c in cells]
            # Detect header row dynamically per table
            if any("narration" in c or "details" in c or "description" in c for c in low_cells) and any(
                "balance" in c for c in low_cells
            ):
                col_map = {}
                for i, h in enumerate(low_cells):
                    if ("trans" in h and "date" in h) or (h == "date" and "date" not in col_map):
                        col_map["date"] = i
                    elif "narration" in h or "details" in h or "description" in h:
                        col_map["narr"] = i
                    elif "ref" in h or "cheque" in h:
                        col_map["ref"] = i
                    elif "debit" in h or "withdraw" in h or "money out" in h:
                        col_map["debit"] = i
                    elif "credit" in h or "deposit" in h or "money in" in h:
                        col_map["credit"] = i
                    elif "balance" in h:
                        col_map["balance"] = i
                continue

            date_idx = col_map.get("date", 0)
            if date_idx >= len(cells):
                continue
            occ = _parse_coop_date(cells[date_idx])
            if occ is None:
                continue

            if col_map:
                raw_narr = cells[col_map["narr"]] if col_map.get("narr", 99) < len(cells) else ""
                ref_tok = cells[col_map["ref"]] if col_map.get("ref", 99) < len(cells) else ""
                debit = minor(cells[col_map["debit"]]) if col_map.get("debit", 99) < len(cells) else 0
                credit = minor(cells[col_map["credit"]]) if col_map.get("credit", 99) < len(cells) else 0
                bal = signed_minor(cells[col_map["balance"]]) if col_map.get("balance", 99) < len(cells) else None
            elif len(cells) >= 7:
                # Yea App 7-col layout: [Date, Value Date, Transaction Details, Ref Number, Money In, Money Out, Balance]
                raw_narr = cells[2]
                ref_tok = cells[3]
                credit = minor(cells[4]) or 0
                debit = minor(cells[5]) or 0
                bal = signed_minor(cells[6])
            elif len(cells) >= 6:
                # Default Co-op 6-col layout: [Trans Date, Value Date, Narration, Debit, Credit, Balance]
                raw_narr = cells[2]
                ref_tok = ""
                debit = minor(cells[3]) or 0
                credit = minor(cells[4]) or 0
                bal = signed_minor(cells[5])
            else:
                continue

            # Strip any embedded Value Date line when pdfplumber merges Value Date + Transaction Details on page 2+
            cleaned_narr = _EMBEDDED_DATE_RE.sub(" ", raw_narr)
            narr = " ".join(cleaned_narr.split()).strip()
            if not narr:
                continue

            if (credit or 0) > 0 and (debit or 0) == 0:
                inflow, amt = True, credit or 0
            elif (debit or 0) > 0:
                inflow, amt = False, debit or 0
            else:
                continue

            low = narr.lower()
            clean_ref_tok = " ".join(ref_tok.split()).strip()
            mpesa_code_match = re.match(r"^([A-Z0-9]{10})(?:[~-]|$)", clean_ref_tok or narr)
            ref = (
                mpesa_code_match.group(1)
                if mpesa_code_match
                else (
                    f"COOP-{clean_ref_tok}"
                    if clean_ref_tok and clean_ref_tok.upper() != "EXCISE DUTY"
                    else "COOP-"
                    + hashlib.sha256(f"{occ.date()}:{narr}:{amt}:{bal}:{idx}".encode()).hexdigest()[:16].upper()
                )
            )

            is_own_mpesa_out = "transfer to m-pesa" in low and contains_holder_phone(low, holder_phones)
            if "mpesac2b" in low or is_own_mpesa_out:
                kind, target_prov = "transfer", "mpesa"
            elif any(w in low for w in FEE_WORDS):
                kind, target_prov = "fee", None
            else:
                kind, target_prov = ("income" if inflow else "expense"), None

            rows.append(
                StatementRow(
                    reference=ref,
                    occurred_at=occ + timedelta(seconds=idx % 60),
                    title=narr.replace("~", " ")[:180],
                    kind=kind,
                    amount_minor=amt,
                    balance_minor=bal,
                    note=narr.replace("~", " ")[:450],
                    target_provider=target_prov,
                    inflow=inflow,
                )
            )
            idx += 1

    return ParsedStatement(
        provider_key="coop",
        rows=rows,
        account_identifier=account_id,
        holder_phones=holder_phones,
    )