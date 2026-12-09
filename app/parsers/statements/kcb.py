"""Dedicated KCB Bank PDF statement parser (Mini Statement & Full Statement of Account)."""

from __future__ import annotations

import hashlib
import re
from collections import Counter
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
)

_DMY_NAMED_RE = re.compile(r"^(\d{1,2})[-/\s]([A-Za-z]{3,9})[-/\s](\d{2,4})$")
_DMY_NUM_RE = re.compile(r"^(\d{1,2})[-/.](\d{1,2})[-/.](\d{2,4})$")
_YMD_RE = re.compile(r"^(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})$")
_MONTH_HEADER_RE = re.compile(r"^[A-Za-z]{3,9}\s+\d{4}$")

_SKIP_LABELS = (
    "for people",
    "for better",
    "www.kcbgroup.com",
    "opening balance",
    "closing balance",
    "brought forward",
    "carried forward",
    "total",
)


def _parse_kcb_date(raw: str) -> datetime | None:
    cleaned = " ".join(raw.split()).strip()
    if not cleaned or _MONTH_HEADER_RE.match(cleaned):
        return None

    def build(year: int, mon: int, day: int) -> datetime | None:
        if not 1 <= mon <= 12:
            return None
        try:
            return datetime(year, mon, day, 12, 0, tzinfo=NAIROBI)
        except ValueError:
            return None

    m = _DMY_NAMED_RE.match(cleaned)
    if m:
        d_s, mon_s, y_s = m.groups()
        mon = MONTHS.get(mon_s.lower())
        if mon:
            return build(int(y_s) + (2000 if len(y_s) == 2 else 0), mon, int(d_s))
        return None

    m = _DMY_NUM_RE.match(cleaned)
    if m:
        d_s, m_s, y_s = m.groups()
        return build(int(y_s) + (2000 if len(y_s) == 2 else 0), int(m_s), int(d_s))

    m = _YMD_RE.match(cleaned)
    if m:
        y_s, m_s, d_s = m.groups()
        return build(int(y_s), int(m_s), int(d_s))

    return None


def _parse_kcb_amount(raw: str | None) -> tuple[int, bool] | None:
    """Parse '-KES 10.00' -> (1000, False) or 'KES 30,000.00' -> (3000000, True)."""
    if not raw or not raw.strip():
        return None
    cleaned = " ".join(raw.split()).strip()
    is_neg = bool(re.match(r"^(?:-|KES\s*-|\()", cleaned, re.IGNORECASE))
    is_dr = bool(re.search(r"\bdr\b", cleaned, re.IGNORECASE))
    num_match = re.search(r"\d{1,3}(?:,\d{3})*(?:\.\d{2})|\d+(?:\.\d{2})", cleaned)
    if not num_match:
        return None
    amt = minor(num_match.group(0))
    if not amt:
        return None
    inflow = not (is_neg or is_dr)
    return amt, inflow


def _extract_kcb_account(page1_text: str) -> str | None:
    m = re.search(r"Mini\s+Statement\s+([0-9*]{6,16})", page1_text, re.IGNORECASE)
    if m:
        return m.group(1)
    m = re.search(r"(?:Account\s*(?:No|Number|#)|A/C)\s*:?\s*([0-9*]{6,16})", page1_text, re.IGNORECASE)
    if m:
        return m.group(1)
    return None


def _clean_kcb_details(raw: str) -> str:
    # Join wrapped lines cleanly and strip dangling hyphens (e.g. '254708018448- JOEMIK')
    joined = " ".join(raw.split()).strip()
    joined = re.sub(r"-\s+", " ", joined)
    joined = re.sub(r"-$", "", joined).strip()
    return " ".join(joined.split())


def _extract_counterparty(details: str) -> str | None:
    m = re.search(r"(?:254|0)[17]\d{8}\s+([A-Za-z][A-Za-z0-9\s.&'-]{1,60})$", details)
    if m:
        return m.group(1).strip()
    m = re.search(r"^INHouse\s+([A-Za-z][A-Za-z0-9\s.&'-]{1,50}?)(?:\s+\d{3,}|$)", details, re.IGNORECASE)
    if m:
        return m.group(1).strip()
    return None


def _classify_kcb_row(details: str, inflow: bool, holder_phones: set[str]) -> tuple[str, str | None]:
    low = details.lower()
    if any(w in low for w in FEE_WORDS) or "excise" in low or "stamp duty" in low:
        return "fee", None
    if ("mobile money" in low or "mpesa" in low or "m-pesa" in low) and contains_holder_phone(low, holder_phones):
        return "transfer", "mpesa"
    if "interest" in low and inflow:
        return "interest", None
    return ("income" if inflow else "expense"), None


def parse_kcb_pdf(pdf_bytes: bytes, password: str | None = None) -> ParsedStatement:
    with open_pdf(pdf_bytes, password) as pdf:
        page1_text = pdf.pages[0].extract_text() or ""
        if not page1_text.strip():
            raise StatementParseError("No extractable text found in KCB Bank PDF.")
        account_id = _extract_kcb_account(page1_text)
        holder_phones = extract_holder_phones(page1_text)

        tables = extract_tables_all_pages(pdf, vertical_strategy="lines", horizontal_strategy="lines")
        if not tables:
            tables = extract_tables_all_pages(pdf, vertical_strategy="text", horizontal_strategy="lines")

    rows: list[StatementRow] = []
    same_day_counts: Counter[tuple[str, str, int, bool]] = Counter()
    idx = 0

    for tbl in tables:
        col_map: dict[str, int] = {}
        for cells in tbl:
            low_cells = [" ".join(c.lower().split()) for c in cells]
            joined_low = " ".join(low_cells)
            if any(lbl in joined_low for lbl in _SKIP_LABELS):
                continue

            if any(k in low_cells for k in ("details", "particulars", "description", "narration")) and (
                "amount" in low_cells or "balance" in low_cells
            ):
                col_map = {}
                for i, h in enumerate(low_cells):
                    if "date" in h and "date" not in col_map:
                        col_map["date"] = i
                    elif any(k in h for k in ("details", "particulars", "description", "narration")):
                        col_map["details"] = i
                    elif any(k in h for k in ("money out", "debit", "withdraw")):
                        col_map["debit"] = i
                    elif any(k in h for k in ("money in", "credit", "deposit")):
                        col_map["credit"] = i
                    elif "amount" in h:
                        col_map["amount"] = i
                    elif "balance" in h:
                        col_map["balance"] = i
                continue

            date_idx = col_map.get("date", 0)
            if date_idx >= len(cells):
                continue
            occ = _parse_kcb_date(cells[date_idx])
            if occ is None:
                continue

            if col_map:
                raw_details = cells[col_map["details"]] if col_map.get("details") is not None and col_map["details"] < len(cells) else ""
                amt_cell = cells[col_map["amount"]] if col_map.get("amount") is not None and col_map["amount"] < len(cells) else ""
                debit_cell = cells[col_map["debit"]] if col_map.get("debit") is not None and col_map["debit"] < len(cells) else ""
                credit_cell = cells[col_map["credit"]] if col_map.get("credit") is not None and col_map["credit"] < len(cells) else ""
                bal_cell = cells[col_map["balance"]] if col_map.get("balance") is not None and col_map["balance"] < len(cells) else ""
            elif len(cells) >= 3:
                raw_details = cells[1]
                amt_cell = cells[2]
                debit_cell = credit_cell = ""
                bal_cell = cells[3] if len(cells) >= 4 else ""
            else:
                continue

            details = _clean_kcb_details(raw_details)
            if not details:
                continue

            bal = minor(bal_cell) if bal_cell else None
            if amt_cell:
                parsed_amt = _parse_kcb_amount(amt_cell)
                if parsed_amt is None:
                    continue
                amt, inflow = parsed_amt
            else:
                d_val = minor(debit_cell) or 0
                c_val = minor(credit_cell) or 0
                if c_val > 0 and d_val == 0:
                    amt, inflow = c_val, True
                elif d_val > 0:
                    amt, inflow = d_val, False
                else:
                    continue

            sig = (occ.date().isoformat(), details.lower(), amt, inflow)
            occ_num = same_day_counts[sig]
            same_day_counts[sig] += 1

            digest = hashlib.sha256(
                f"{account_id or 'kcb'}:{occ.date()}:{details}:{amt}:{inflow}:{occ_num}".encode()
            ).hexdigest()[:16].upper()
            ref = f"KCB-{digest}"

            kind, target_prov = _classify_kcb_row(details, inflow, holder_phones)
            counterparty = _extract_counterparty(details)

            rows.append(
                StatementRow(
                    reference=ref,
                    occurred_at=occ + timedelta(seconds=idx % 60),
                    title=details[:180],
                    kind=kind,
                    amount_minor=amt,
                    balance_minor=bal,
                    note=details[:450],
                    counterparty=counterparty,
                    target_provider=target_prov,
                    inflow=inflow,
                )
            )
            idx += 1

    if not rows:
        # Fallback for borderless KCB Mini Statements where pdfplumber finds no table lines
        with open_pdf(pdf_bytes, password) as pdf:
            all_lines = [
                line.strip()
                for page in pdf.pages
                for line in (page.extract_text() or "").splitlines()
                if line.strip()
            ]

        date_line_re = re.compile(r"^(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})\b\s*(.*)$")
        amt_tail_re = re.compile(r"(-?\s*KES\s*[\d,]+\.\d{2})\s*$", re.IGNORECASE)
        blocks: list[tuple[datetime, str]] = []
        cur_occ: datetime | None = None
        cur_parts: list[str] = []

        for line in all_lines:
            low = line.lower()
            if any(lbl in low for lbl in _SKIP_LABELS) or low in ("date", "details", "amount", "date details amount"):
                if cur_occ and cur_parts:
                    blocks.append((cur_occ, " ".join(cur_parts)))
                    cur_occ, cur_parts = None, []
                continue
            if _MONTH_HEADER_RE.match(line):
                continue
            dm = date_line_re.match(line)
            if dm:
                if cur_occ and cur_parts:
                    blocks.append((cur_occ, " ".join(cur_parts)))
                cur_occ = _parse_kcb_date(dm.group(1))
                cur_parts = [dm.group(2)] if dm.group(2) else []
            elif cur_occ is not None:
                cur_parts.append(line)

        if cur_occ and cur_parts:
            blocks.append((cur_occ, " ".join(cur_parts)))

        for occ, blob in blocks:
            am = amt_tail_re.search(blob)
            if not am:
                continue
            parsed_amt = _parse_kcb_amount(am.group(1))
            if parsed_amt is None:
                continue
            amt, inflow = parsed_amt
            details = _clean_kcb_details(blob[: am.start()])
            if not details:
                continue

            sig = (occ.date().isoformat(), details.lower(), amt, inflow)
            occ_num = same_day_counts[sig]
            same_day_counts[sig] += 1
            digest = hashlib.sha256(
                f"{account_id or 'kcb'}:{occ.date()}:{details}:{amt}:{inflow}:{occ_num}".encode()
            ).hexdigest()[:16].upper()
            kind, target_prov = _classify_kcb_row(details, inflow, holder_phones)
            rows.append(
                StatementRow(
                    reference=f"KCB-{digest}",
                    occurred_at=occ + timedelta(seconds=idx % 60),
                    title=details[:180],
                    kind=kind,
                    amount_minor=amt,
                    balance_minor=None,
                    note=details[:450],
                    counterparty=_extract_counterparty(details),
                    target_provider=target_prov,
                    inflow=inflow,
                )
            )
            idx += 1

    if not rows:
        # Fallback for borderless KCB Mini Statements where pdfplumber finds no table lines
        with open_pdf(pdf_bytes, password) as pdf:
            all_lines = [
                line.strip()
                for page in pdf.pages
                for line in (page.extract_text() or "").splitlines()
                if line.strip()
            ]

        date_line_re = re.compile(r"^(\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})\b\s*(.*)$")
        amt_tail_re = re.compile(r"(-?\s*KES\s*[\d,]+\.\d{2})\s*$", re.IGNORECASE)
        blocks: list[tuple[datetime, str]] = []
        cur_occ: datetime | None = None
        cur_parts: list[str] = []

        for line in all_lines:
            low = line.lower()
            if any(lbl in low for lbl in _SKIP_LABELS) or low in ("date", "details", "amount", "date details amount"):
                if cur_occ and cur_parts:
                    blocks.append((cur_occ, " ".join(cur_parts)))
                    cur_occ, cur_parts = None, []
                continue
            if _MONTH_HEADER_RE.match(line):
                continue
            dm = date_line_re.match(line)
            if dm:
                if cur_occ and cur_parts:
                    blocks.append((cur_occ, " ".join(cur_parts)))
                cur_occ = _parse_kcb_date(dm.group(1))
                cur_parts = [dm.group(2)] if dm.group(2) else []
            elif cur_occ is not None:
                cur_parts.append(line)

        if cur_occ and cur_parts:
            blocks.append((cur_occ, " ".join(cur_parts)))

        for occ, blob in blocks:
            am = amt_tail_re.search(blob)
            if not am:
                continue
            parsed_amt = _parse_kcb_amount(am.group(1))
            if parsed_amt is None:
                continue
            amt, inflow = parsed_amt
            details = _clean_kcb_details(blob[: am.start()])
            if not details:
                continue

            sig = (occ.date().isoformat(), details.lower(), amt, inflow)
            occ_num = same_day_counts[sig]
            same_day_counts[sig] += 1
            digest = hashlib.sha256(
                f"{account_id or 'kcb'}:{occ.date()}:{details}:{amt}:{inflow}:{occ_num}".encode()
            ).hexdigest()[:16].upper()
            kind, target_prov = _classify_kcb_row(details, inflow, holder_phones)
            rows.append(
                StatementRow(
                    reference=f"KCB-{digest}",
                    occurred_at=occ + timedelta(seconds=idx % 60),
                    title=details[:180],
                    kind=kind,
                    amount_minor=amt,
                    balance_minor=None,
                    note=details[:450],
                    counterparty=_extract_counterparty(details),
                    target_provider=target_prov,
                    inflow=inflow,
                )
            )
            idx += 1

    if not rows:
        raise StatementParseError("No KCB Bank transactions could be extracted from the PDF.")

    return ParsedStatement(
        provider_key="kcb",
        rows=rows,
        account_identifier=account_id,
        holder_phones=holder_phones,
    )
