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

# A date cell may carry a posting time ("01/03/2026 10:18"), so the time is stripped before
# matching rather than being allowed to fail the whole row.
_TIME_SUFFIX_RE = re.compile(r"\s+\d{1,2}:\d{2}(?::\d{2})?(?:\s*[AaPp]\.?[Mm]\.?)?$")
_DMY_DATE_RE = re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})$")
_YMD_DATE_RE = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
_NAMED_DATE_RE = re.compile(r"^(\d{1,2})[-/.\s]([A-Za-z]{3,9})[-/.\s](\d{2,4})$")
_NAMED_FIRST_DATE_RE = re.compile(r"^([A-Za-z]{3,9})[-/.\s](\d{1,2}),?[-/.\s](\d{2,4})$")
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
_NARRATION_KEYS = ("particulars", "narration", "details", "description", "transaction detail")
_DR_CR_CELL_RE = re.compile(r"^(?:dr|cr)\.?$", re.IGNORECASE)

# Words that appear between slashes in Equity narrations and are NOT transaction
# references. Without this, 'MPESAC2B/0712345678/...' makes every M-Pesa transfer in a
# statement share the reference 'MPESAC2B', and all but the first are dropped as duplicates.
_NOT_A_REFERENCE = {
    "MPESAC2B",
    "MPESAB2C",
    "TRANSFER",
    "DEPOSIT",
    "WITHDRAWAL",
    "PAYMENT",
    "REVERSAL",
    "INTEREST",
    "CHARGES",
    "EQUITEL",
    "AIRTIME",
    "SALARY",
    "STANDING",
    "CHEQUE",
    "MOBILE",
    "BANKING",
    "INWARD",
    "OUTWARD",
}


def _parse_equity_date(raw: str) -> datetime | None:
    cleaned = " ".join(raw.split()).strip()
    cleaned = _TIME_SUFFIX_RE.sub("", cleaned).strip()

    def build(year: int, mon: int, day: int) -> datetime | None:
        if not 1 <= mon <= 12:
            return None
        try:
            return datetime(year, mon, day, 12, 0, tzinfo=NAIROBI)
        except ValueError:
            return None

    m = _YMD_DATE_RE.match(cleaned)
    if m:
        y_s, m_s, d_s = m.groups()
        return build(int(y_s), int(m_s), int(d_s))

    m = _DMY_DATE_RE.match(cleaned)
    if m:
        d_s, m_s, y_s = m.groups()
        return build(int(y_s) + (2000 if len(y_s) == 2 else 0), int(m_s), int(d_s))

    m = _NAMED_DATE_RE.match(cleaned)
    if m:
        d_s, mon_s, y_s = m.groups()
        mon = MONTHS.get(mon_s.lower())
        if mon:
            return build(int(y_s) + (2000 if len(y_s) == 2 else 0), mon, int(d_s))
        return None

    m = _NAMED_FIRST_DATE_RE.match(cleaned)
    if m:
        mon_s, d_s, y_s = m.groups()
        mon = MONTHS.get(mon_s.lower())
        if mon:
            return build(int(y_s) + (2000 if len(y_s) == 2 else 0), mon, int(d_s))
    return None


def _parse_equity_balance(raw: str | None) -> int | None:
    """Parse Equity balances such as '2,532.80 Cr' or '1,200.00 Dr' into signed minor units."""
    if not raw:
        return None
    cleaned = " ".join(raw.split()).strip()
    is_dr = bool(re.search(r"\bdr\b|\bdr\.|\d\s*dr$", cleaned, re.IGNORECASE))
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


def _signed_amount(raw: str | None) -> tuple[int, bool] | None:
    """A single Amount column: '2,340.00 Dr' -> (234000, outflow). None when unreadable.

    Returns (absolute minor units, is_inflow). An unsigned value yields None for the
    direction's sake, so the caller can fall back to the balance movement.
    """
    if not raw or not raw.strip():
        return None
    signed = _parse_equity_balance(raw)
    if signed is None or signed == 0:
        return None
    has_marker = bool(re.search(r"\bdr\b|\bcr\b|\bdr\.|\bcr\.", raw, re.IGNORECASE)) or bool(
        re.search(r"^\s*[-+(]|\)\s*$", raw)
    )
    if not has_marker:
        return None
    return abs(signed), signed > 0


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


def _is_tx_header(low_cells: list[str]) -> bool:
    return any(any(k in c for k in _NARRATION_KEYS) for c in low_cells) and any(
        "balance" in c for c in low_cells
    )


def _pick_tables(pdf) -> list[list[list[str]]]:
    """The first extraction strategy that finds a real transaction header wins.

    Equity PDFs come both fully ruled and borderless, and a ruled page can also yield
    junk grid tables, so a strategy that produced *some* table is not good enough.
    """
    fallback: list[list[list[str]]] = []
    for vertical, horizontal in (("lines", "lines"), ("text", "lines"), ("text", "text")):
        tables = extract_tables_all_pages(pdf, vertical_strategy=vertical, horizontal_strategy=horizontal)
        if not tables:
            continue
        if any(_is_tx_header([" ".join(c.lower().split()) for c in row]) for tbl in tables for row in tbl):
            return tables
        if not fallback:
            fallback = tables
    return fallback


def _cell(cells: list[str], idx: int | None) -> str:
    if idx is None or idx >= len(cells):
        return ""
    return cells[idx]


def _cell_with_marker(cells: list[str], idx: int | None) -> str:
    """The cell, plus a following bare 'Cr'/'Dr' that the table split into its own column.

    Without this an overdrawn 'Dr' balance reads as a positive number and the importer's
    opening anchor is written with the wrong sign.
    """
    value = _cell(cells, idx)
    if not value or idx is None:
        return value
    nxt = _cell(cells, idx + 1)
    if nxt and _DR_CR_CELL_RE.match(nxt.strip()):
        return f"{value} {nxt.strip()}"
    return value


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


def _reference(narr: str, occ: datetime, amt: int, bal: int | None, idx: int, used: set[str]) -> str:
    """A reference that is unique within the statement and stable across re-imports.

    Equity has no per-row transaction id; the only candidate is a token embedded in the
    narration, and one token is routinely shared by a transaction and its own charge row.
    The first row to claim a token keeps it; anything else gets a deterministic digest, so
    no row is ever silently swallowed as a duplicate of another.
    """
    digest = hashlib.sha256(f"{occ.date()}:{narr}:{amt}:{bal}:{idx}".encode()).hexdigest()[:16].upper()
    candidate = ""
    for token in (t.strip() for t in narr.split("/")):
        if not re.fullmatch(r"[A-Z0-9]{8,16}", token) or token in _NOT_A_REFERENCE:
            continue
        if re.fullmatch(r"(?:254|0)[17]\d{8}", token):
            continue  # a phone number, shared by every row that pays the same person
        digits = sum(c.isdigit() for c in token)
        letters = sum(c.isalpha() for c in token)
        # A real reference is mostly digits, or an M-Pesa-style 10-character receipt code.
        if digits >= 4 or (len(token) == 10 and digits >= 2 and letters >= 2):
            candidate = token
            break
    if candidate and candidate not in used:
        return candidate
    return f"EQ-{digest}"


def parse_equity_pdf(pdf_bytes: bytes, password: str | None = None) -> ParsedStatement:
    with open_pdf(pdf_bytes, password) as pdf:
        page1_text = pdf.pages[0].extract_text() or ""
        if not page1_text.strip():
            raise StatementParseError("No extractable text found in Equity Bank PDF.")
        account_id = _extract_account_no(page1_text)
        holder_phones = extract_holder_phones(page1_text)
        tables = _pick_tables(pdf)

    rows: list[StatementRow] = []
    used_refs: set[str] = set()
    idx = 0

    for tbl in tables:
        col_map: dict[str, int] = {}
        prev_bal: int | None = None

        for cells in tbl:
            low_cells = [" ".join(c.lower().split()) for c in cells]
            joined_low = " ".join(low_cells)

            if any(lbl in joined_low for lbl in _SKIP_LABELS):
                continue

            if _is_tx_header(low_cells):
                col_map = {}
                for i, h in enumerate(low_cells):
                    if ("tran" in h and "date" in h) or ("posting" in h and "date" in h) or (
                        h == "date" and "date" not in col_map
                    ):
                        col_map["date"] = i
                    elif "value" in h and "date" in h:
                        col_map["val_date"] = i
                    elif any(k in h for k in _NARRATION_KEYS):
                        col_map["narr"] = i
                    elif any(k in h for k in ("money out", "debit", "withdraw")):
                        col_map["debit"] = i
                    elif any(k in h for k in ("money in", "credit", "deposit")):
                        col_map["credit"] = i
                    elif "balance" in h:
                        col_map["balance"] = i
                    elif "amount" in h:
                        col_map["amount"] = i
                continue

            date_idx = col_map.get("date", 0)
            if date_idx >= len(cells):
                continue
            occ = _parse_equity_date(cells[date_idx])
            if occ is None:
                continue

            amount_cell = ""
            if col_map:
                raw_narr = _cell(cells, col_map.get("narr"))
                debit = minor(_cell(cells, col_map.get("debit"))) or 0
                credit = minor(_cell(cells, col_map.get("credit"))) or 0
                amount_cell = _cell_with_marker(cells, col_map.get("amount"))
                bal = _parse_equity_balance(_cell_with_marker(cells, col_map.get("balance")))
            elif len(cells) >= 6:
                # Statement of Account 6-col layout: [Date, Value, Particulars, Money Out, Money In, Balance]
                raw_narr = cells[2]
                debit = minor(cells[3]) or 0
                credit = minor(cells[4]) or 0
                bal = _parse_equity_balance(_cell_with_marker(cells, 5))
            else:
                continue

            cleaned_narr = _EMBEDDED_DATE_RE.sub(" ", raw_narr)
            narr = " ".join(cleaned_narr.split()).strip()
            if not narr or any(lbl in narr.lower() for lbl in _SKIP_LABELS):
                continue

            # Advance the running balance before any `continue`, so that a row this parser
            # skips still gives the next row something to compare against.
            bal_before = prev_bal
            if bal is not None:
                prev_bal = bal

            if credit > 0 and debit == 0:
                inflow, amt = True, credit
            elif debit > 0:
                inflow, amt = False, debit
            else:
                # One signed 'Amount' column (Dr/Cr, a leading sign, or brackets). When the
                # value carries no direction at all, the balance movement decides.
                signed = _signed_amount(amount_cell)
                if signed is not None:
                    amt, inflow = signed
                else:
                    amt = minor(amount_cell) or 0
                    if not amt or bal is None or bal_before is None:
                        continue
                    inflow = bal > bal_before

            if amt <= 0:
                continue

            ref = _reference(narr, occ, amt, bal, idx, used_refs)
            used_refs.add(ref)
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
