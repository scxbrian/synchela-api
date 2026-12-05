"""Dedicated Equity Bank PDF statement parser (Equity Ordinary Account / Eazzy / Online)."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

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
)

_DMY_DATE_RE = re.compile(r"^(\d{1,2})[-/](\d{1,2})[-/](\d{2,4})$")
_NAMED_DATE_RE = re.compile(r"^(\d{1,2})[-/\s]([A-Za-z]{3,9})[-/\s](\d{2,4})$")
_EMBEDDED_DATE_RE = re.compile(
    r"(?:^|\n)\s*\d{1,2}[-/\s](?:[A-Za-z]{3,9}|\d{1,2})[-/\s]\d{2,4}\s*(?:\n|$)"
)
_SKIP_LABELS = (
    "page total",
    "grand total",
    "uncleared cheques",
    "opening balance",
    "closing balance",
    "brought forward",
    "carried forward",
    "do you need foreign exchange",
)


def _parse_equity_date(raw: str) -> datetime | None:
    cleaned = " ".join(raw.split()).strip()

    m_dmy = _DMY_DATE_RE.match(cleaned)
    if m_dmy:
        d_s, m_s, y_s = m_dmy.groups()
        day, mon = int(d_s), int(m_s)
        year = int(y_s) + (2000 if len(y_s) == 2 else 0)
        if 1 <= mon <= 12:
            try:
                return datetime(year, mon, day, 12, 0, tzinfo=NAIROBI)
            except ValueError:
                return None
        return None

    m_named = _NAMED_DATE_RE.match(cleaned)
    if m_named:
        d_s, mon_s, y_s = m_named.groups()
        day = int(d_s)
        mon = MONTHS.get(mon_s.lower())
        year = int(y_s) + (2000 if len(y_s) == 2 else 0)
        if mon and 1 <= mon <= 12:
            try:
                return datetime(year, mon, day, 12, 0, tzinfo=NAIROBI)
            except ValueError:
                return None
    return None


def _parse_equity_balance(raw: str | None) -> int | None:
    """Parse Equity balances such as '2,532.80 Cr' or '1,200.00 Dr' into signed minor units."""
    if not raw:
        return None
    cleaned = " ".join(raw.split()).strip()
    is_dr = bool(re.search(r"\bdr\b", cleaned, re.IGNORECASE))
    num_match = re.search(r"\(?[+-]?\d{1,3}(?:,\d{3})*(?:\.\d{1,2})?\)?", cleaned)
    if not num_match:
        return None
    token = num_match.group(0)
    is_neg = is_dr or token.startswith("-") or (token.startswith("(") and token.endswith(")"))
    num_str = token.replace(",", "").replace("(", "").replace(")", "").lstrip("+-")
    try:
        val = int((Decimal(num_str) * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))
    except InvalidOperation:
        return None
    return -val if is_neg else val


def _extract_account_no(page1_text: str) -> str | None:
    patterns = (
        r"A/C\s*No\.?\s*:?\s*(\d{8,16})\b",
        r"(?:Account\s*(?:No|Number|#))\s*:?\s*(\d{8,16})\b",
    )
    for pat in patterns:
        m = re.search(pat, page1_text, re.IGNORECASE)
        if m:
            return m.group(1)
    return None


def _classify_equity_row(narr: str, inflow: bool, holder_phones: set[str]) -> tuple[str, str | None]:
    low = narr.lower()
    is_mpesa_out = (
        ("m-pesa" in low or "mpesa" in low or "equitel" in low)
        and ("transfer" in low or "send" in low or "to " in low)
        and contains_holder_phone(low, holder_phones)
    )
    if "mpesac2b" in low or is_mpesa_out:
        return "transfer", "mpesa"
    if any(w in low for w in FEE_WORDS) or "excise" in low or "stamp duty" in low:
        return "fee", None
    if "interest" in low and inflow:
        return "interest", None
    return ("income" if inflow else "expense"), None


def parse_equity_pdf(pdf_bytes: bytes, password: str | None = None) -> ParsedStatement:
    with open_pdf(pdf_bytes, password) as pdf:
        page1_text = pdf.pages[0].extract_text() or ""
        if not page1_text.strip():
            raise StatementParseError("No extractable text found in Equity Bank PDF.")
        account_id = _extract_account_no(page1_text)
        holder_phones = extract_holder_phones(page1_text)

        tables = extract_tables_all_pages(pdf, vertical_strategy="lines", horizontal_strategy="lines")
        has_tx_header = any(
            any(
                any(k in c.lower() for k in ("particulars", "narration", "details", "description"))
                for c in row
            )
            and any("balance" in c.lower() for r in tbl for c in r)
            for tbl in tables
            for row in tbl
        )
        if not has_tx_header:
            tables = extract_tables_all_pages(pdf, vertical_strategy="text", horizontal_strategy="lines")
        if not tables:
            tables = extract_tables_all_pages(pdf, vertical_strategy="text", horizontal_strategy="text")

    rows: list[StatementRow] = []
    idx = 0

    for tbl in tables:
        col_map: dict[str, int] = {}
        for cells in tbl:
            low_cells = [" ".join(c.lower().split()) for c in cells]
            joined_low = " ".join(low_cells)

            if any(lbl in joined_low for lbl in _SKIP_LABELS):
                continue

            if any(
                any(k in c for k in ("particulars", "narration", "details", "description"))
                for c in low_cells
            ) and any("balance" in c for c in low_cells):
                col_map = {}
                for i, h in enumerate(low_cells):
                    if ("tran" in h and "date" in h) or ("posting" in h and "date" in h) or (
                        h == "date" and "date" not in col_map
                    ):
                        col_map["date"] = i
                    elif "value" in h and "date" in h:
                        col_map["val_date"] = i
                    elif any(k in h for k in ("particulars", "narration", "details", "description")):
                        col_map["narr"] = i
                    elif any(k in h for k in ("money out", "debit", "withdraw")):
                        col_map["debit"] = i
                    elif any(k in h for k in ("money in", "credit", "deposit")):
                        col_map["credit"] = i
                    elif "balance" in h:
                        col_map["balance"] = i
                continue

            date_idx = col_map.get("date", 0)
            if date_idx >= len(cells):
                continue
            occ = _parse_equity_date(cells[date_idx])
            if occ is None:
                continue

            if col_map:
                raw_narr = cells[col_map["narr"]] if col_map.get("narr", 99) < len(cells) else ""
                debit = minor(cells[col_map["debit"]]) if col_map.get("debit", 99) < len(cells) else 0
                credit = minor(cells[col_map["credit"]]) if col_map.get("credit", 99) < len(cells) else 0
                bal = _parse_equity_balance(
                    cells[col_map["balance"]] if col_map.get("balance", 99) < len(cells) else None
                )
            elif len(cells) >= 6:
                # Statement of Account 6-col layout: [Date, Value, Particulars, Money Out, Money In, Balance]
                raw_narr = cells[2]
                debit = minor(cells[3]) or 0
                credit = minor(cells[4]) or 0
                bal = _parse_equity_balance(cells[5])
            else:
                continue

            cleaned_narr = _EMBEDDED_DATE_RE.sub(" ", raw_narr)
            narr = " ".join(cleaned_narr.split()).strip()
            if not narr or any(lbl in narr.lower() for lbl in _SKIP_LABELS):
                continue

            if (credit or 0) > 0 and (debit or 0) == 0:
                inflow, amt = True, credit or 0
            elif (debit or 0) > 0:
                inflow, amt = False, debit or 0
            else:
                continue

            # Extract embedded /TOKEN/ or /CODE/ segments (e.g. /CASH/628711977806/... or /REV/...)
            tokens = [tok for tok in narr.split("/") if tok.strip()]
            ref_tok = next(
                (t.strip() for t in tokens if re.fullmatch(r"[A-Z0-9]{8,16}", t.strip())),
                "",
            )
            ref = (
                ref_tok
                if ref_tok
                else "EQ-"
                + hashlib.sha256(f"{occ.date()}:{narr}:{amt}:{bal}:{idx}".encode()).hexdigest()[:16].upper()
            )

            kind, target_prov = _classify_equity_row(narr, inflow, holder_phones)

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

    if not rows:
        raise StatementParseError("No Equity Bank transactions could be extracted from the PDF.")

    return ParsedStatement(
        provider_key="equity",
        rows=rows,
        account_identifier=account_id,
        holder_phones=holder_phones,
    )