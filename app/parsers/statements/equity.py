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
    compact = re.sub(r"\s+", " ", page1_text)
    de_kerned = re.sub(r"\s*/\s*", "/", compact)
    de_kerned = re.sub(r"(?<=[A-Za-z])\s+(?=[A-Za-z](?:\b|\.))", "", de_kerned)
    patterns = (
        r"A/C\s*No\.?\s*:?\s*(\d{8,17})\b",
        r"(?:Account\s*(?:No|Number|#))\s*:?\s*(\d{8,17})\b",
        r"\b(\d{10,16})\s*-\s*EQUITY\b",
    )
    for text_variant in (compact, de_kerned):
        for pat in patterns:
            m = re.search(pat, text_variant, re.IGNORECASE)
            if m:
                return m.group(1)
    return None


def _is_tx_header(low_cells: list[str]) -> bool:
    return any(any(k in c for k in _NARRATION_KEYS) for c in low_cells) and any(
        "balance" in c for c in low_cells
    )


def _pick_tables(pdf) -> list[list[list[str]]]:
    """The first extraction strategy that finds a real transaction header wins."""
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
    """The cell, plus a following bare 'Cr'/'Dr' that the table split into its own column."""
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
    digest = hashlib.sha256(f"{occ.date()}:{narr}:{amt}:{bal}:{idx}".encode()).hexdigest()[:16].upper()
    candidate = ""
    for token in (t.strip() for t in narr.split("/")):
        if not re.fullmatch(r"[A-Z0-9]{8,16}", token) or token in _NOT_A_REFERENCE:
            continue
        if re.fullmatch(r"(?:254|0)[17]\d{8}", token):
            continue
        digits = sum(c.isdigit() for c in token)
        letters = sum(c.isalpha() for c in token)
        if digits >= 4 or (len(token) == 10 and digits >= 2 and letters >= 2):
            candidate = token
            break
    if candidate and candidate not in used:
        return candidate
    return f"EQ-{digest}"


def _extract_tables_by_word_coords(pdf) -> list[list[list[str]]]:
    """Slice borderless Equity rows using header (x0, x1) coordinates and merge wrapped lines."""
    extracted: list[list[list[str]]] = []
    for page in pdf.pages:
        words = page.extract_words(use_text_flow=False, keep_blank_chars=False) or []
        if not words:
            continue

        lines: list[list[dict]] = []
        for w in sorted(words, key=lambda item: (round(item["top"] / 3), item["x0"])):
            if not lines or abs(w["top"] - lines[-1][0]["top"]) > 4.5:
                lines.append([w])
            else:
                lines[-1].append(w)

        header_idx = None
        col_bounds: list[tuple[str, float, float]] = []
        for li, line_words in enumerate(lines):
            line_words.sort(key=lambda item: item["x0"])
            joined = " ".join(w["text"].lower() for w in line_words)
            if ("particulars" in joined or "narration" in joined or "details" in joined) and "balance" in joined:
                anchors: list[tuple[str, float, float]] = []
                for idx_w, w in enumerate(line_words):
                    t = w["text"].lower()
                    nxt_w = line_words[idx_w + 1] if idx_w + 1 < len(line_words) else None
                    nxt = nxt_w["text"].lower() if nxt_w else ""
                    if t == "date" and not any(a[0] == "Date" for a in anchors):
                        anchors.append(("Date", w["x0"], w["x1"]))
                    elif t == "value":
                        end_x1 = nxt_w["x1"] if (nxt_w and nxt == "date") else w["x1"]
                        anchors.append(("Value Date", w["x0"], end_x1))
                    elif t in ("particulars", "narration", "details", "description"):
                        anchors.append(("Particulars", w["x0"], w["x1"]))
                    elif t == "money" and nxt == "out" and nxt_w:
                        anchors.append(("Money Out", w["x0"], nxt_w["x1"]))
                    elif t in ("debit", "withdrawals"):
                        anchors.append(("Money Out", w["x0"], w["x1"]))
                    elif t == "money" and nxt == "in" and nxt_w:
                        anchors.append(("Money In", w["x0"], nxt_w["x1"]))
                    elif t in ("credit", "deposits"):
                        anchors.append(("Money In", w["x0"], w["x1"]))
                    elif t == "amount":
                        anchors.append(("Amount", w["x0"], w["x1"]))
                    elif t == "balance":
                        anchors.append(("Balance", w["x0"], w["x1"]))

                if len(anchors) >= 4:
                    anchors.sort(key=lambda a: a[1])
                    num_cols = {"Money Out", "Money In", "Amount", "Balance"}
                    edges: list[float] = [0.0]
                    for ai in range(1, len(anchors)):
                        prev_name, _prev_x0, prev_x1 = anchors[ai - 1]
                        cur_name, cur_x0, _ = anchors[ai]
                        if cur_name in num_cols and prev_name not in num_cols:
                            edges.append(cur_x0 - 10.0)
                        elif cur_name in num_cols and prev_name in num_cols:
                            edges.append((prev_x1 + cur_x0) / 2.0)
                        else:
                            edges.append(cur_x0 - 8.0)
                    edges.append(float("inf"))
                    for ai, (name, _, _) in enumerate(anchors):
                        col_bounds.append((name, edges[ai], edges[ai + 1]))
                    header_idx = li
                    break

        if header_idx is None or not col_bounds:
            continue

        header_names = [name for name, _, _ in col_bounds]
        narr_col = header_names.index("Particulars") if "Particulars" in header_names else None
        tbl: list[list[str]] = [header_names]

        for line_words in lines[header_idx + 1 :]:
            line_words.sort(key=lambda item: item["x0"])
            buckets = [[] for _ in col_bounds]
            for w in line_words:
                cx = (w["x0"] + w["x1"]) / 2.0
                placed = False
                for bi, (_, left, right) in enumerate(col_bounds):
                    if left <= cx < right:
                        buckets[bi].append(w["text"])
                        placed = True
                        break
                if not placed:
                    buckets[-1].append(w["text"])
            row_cells = [" ".join(b).strip() for b in buckets]
            if not any(row_cells):
                continue

            joined_low = " ".join(c.lower() for c in row_cells)
            if set(joined_low.replace(" ", "")) <= {"-"}:
                continue
            if any(lbl in joined_low for lbl in _SKIP_LABELS) or joined_low.startswith("note:"):
                break

            # Merge multi-line wrapped narration into the active transaction row
            if (
                not row_cells[0]
                and narr_col is not None
                and row_cells[narr_col]
                and not any(row_cells[i] for i in range(len(row_cells)) if i != narr_col)
                and len(tbl) > 1
                and _parse_equity_date(tbl[-1][0]) is not None
            ):
                tbl[-1][narr_col] = f"{tbl[-1][narr_col]} {row_cells[narr_col]}".strip()
                continue

            tbl.append(row_cells)

        if len(tbl) > 1:
            extracted.append(tbl)
    return extracted


def _rows_from_tables(
    tables: list[list[list[str]]],
    holder_phones: set[str],
) -> list[StatementRow]:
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

            bal_before = prev_bal
            if bal is not None:
                prev_bal = bal

            if credit > 0 and debit == 0:
                inflow, amt = True, credit
            elif debit > 0:
                inflow, amt = False, debit
            else:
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

    return rows


def parse_equity_pdf(pdf_bytes: bytes, password: str | None = None) -> ParsedStatement:
    with open_pdf(pdf_bytes, password) as pdf:
        page1_text = pdf.pages[0].extract_text() or ""
        if not page1_text.strip():
            raise StatementParseError("No extractable text found in Equity Bank PDF.")
        account_id = _extract_account_no(page1_text)
        holder_phones = extract_holder_phones(page1_text)

        rows = _rows_from_tables(_extract_tables_by_word_coords(pdf), holder_phones)
        if not rows:
            rows = _rows_from_tables(_pick_tables(pdf), holder_phones)

    if not rows:
        raise StatementParseError("No Equity Bank transactions could be extracted from the PDF.")

    return ParsedStatement(
        provider_key="equity",
        rows=rows,
        account_identifier=account_id,
        holder_phones=holder_phones,
    )