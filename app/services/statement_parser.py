"""Provider-keyed PDF statement parser with same-source upsert & live-balance anchor lock."""

from __future__ import annotations

import hashlib
import io
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from pypdf import PdfReader
from sqlalchemy import text

from app.core.clock import today_nairobi
from app.services import categorizer, chart

NAIROBI = ZoneInfo("Africa/Nairobi")
MAX_BYTES = 10 * 1024 * 1024
BATCH_SIZE = 500
REQUESTS_DIR = Path(os.getenv("PROVIDER_REQUESTS_DIR", "/tmp/synchela_provider_requests"))

_MONEY = re.compile(r"^-?\d{1,3}(?:,\d{3})*(?:\.\d{2})$|^-?\d+(?:\.\d{2})$")
_SIGNED_MONEY_TOK = re.compile(r"^\(?[+-]?\d{1,3}(?:,\d{3})*(?:\.\d{2})\)?$")
_MPESA_RE = re.compile(r"^([A-Z0-9]{10})\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s+(.*)$")
_FEE_WORDS = (
    "charge",
    "tariff",
    "excise duty",
    "withdrawal fee",
    "transaction fee",
    "annual fe",
    "commission",
    "card issuing fee",
)
_TITLE_RULES = (
    (r"^Customer Transfer to\s+(.+)$", "Sent to "),
    (r"^Funds received from\s+(.+)$", "Received from "),
    (r"^(?:Pay Bill|Merchant Payment)(?:\s+Online)?\s+to\s+(.+)$", ""),
    (r"^Customer Withdrawal At\s+(.+)$", "Cash withdrawal · "),
)

_MONTHS = {
    "jan": 1,
    "january": 1,
    "feb": 2,
    "february": 2,
    "mar": 3,
    "march": 3,
    "apr": 4,
    "april": 4,
    "may": 5,
    "jun": 6,
    "june": 6,
    "jul": 7,
    "july": 7,
    "aug": 8,
    "august": 8,
    "sep": 9,
    "sept": 9,
    "september": 9,
    "oct": 10,
    "october": 10,
    "nov": 11,
    "november": 11,
    "dec": 12,
    "december": 12,
}

SUPPORTED_PROVIDERS: tuple[dict[str, str], ...] = (
    {"key": "mpesa", "name": "Safaricom M-Pesa", "category": "mobile_money"},
    {"key": "etica", "name": "Etica Capital MMF", "category": "mmf"},
    {"key": "coop", "name": "Co-operative Bank", "category": "bank"},
)
_PROVIDER_META = {p["key"]: p for p in SUPPORTED_PROVIDERS}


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
class ImportSummary:
    provider: str
    account_id: str
    account_name: str
    parsed_rows: int
    imported: int
    overwritten: int
    duplicates_skipped: int
    failed_rows: int
    latest_balance_minor: int | None


def list_supported_providers() -> list[dict[str, str]]:
    return [dict(p) for p in SUPPORTED_PROVIDERS]


def _minor(raw: str) -> int | None:
    s = raw.replace(",", "").replace("(", "").replace(")", "").strip()
    if not s or s in ("-", "--"):
        return None
    try:
        return abs(int((Decimal(s) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)))
    except InvalidOperation:
        return None


def _signed_minor(raw: str) -> int | None:
    s = raw.replace(",", "").strip()
    if not s or s in ("-", "--"):
        return None
    neg = s.startswith("-") or (s.startswith("(") and s.endswith(")"))
    val = _minor(s)
    if val is None:
        return None
    return -val if neg else val


def _extract_holder_phones(raw_text: str) -> set[str]:
    """Extract normalized 9-digit Kenyan phone suffixes (e.g. '705984412') from statement headers."""
    phones: set[str] = set()
    for m in re.finditer(r"(?:\+?254|0)([17]\d{8})\b", raw_text[:1000]):
        phones.add(m.group(1))
    return phones


def _contains_holder_phone(text_val: str, holder_phones: set[str]) -> bool:
    if not holder_phones:
        return False
    digits_only = re.sub(r"\D", "", text_val)
    return any(p in digits_only for p in holder_phones)


def extract_pdf_text(pdf_bytes: bytes, password: str | None = None) -> str:
    if not pdf_bytes or len(pdf_bytes) > MAX_BYTES or not pdf_bytes.lstrip().startswith(b"%PDF"):
        raise StatementParseError("Invalid or oversized PDF file (max 10 MB).")
    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
        if reader.is_encrypted:
            if not password or reader.decrypt(password) == 0:
                raise StatementParseError("PDF requires a valid password (e.g. National ID).")
        text_out = "\n".join((p.extract_text() or "") for p in reader.pages).strip()
    except StatementParseError:
        raise
    except Exception as exc:
        raise StatementParseError("Unable to read PDF content.") from exc
    if not text_out:
        raise StatementParseError("No extractable text found in PDF.")
    return text_out


def _split_trailing_money(tokens: list[str]) -> tuple[list[str], list[tuple[str, int | None]]]:
    nums: list[tuple[str, int | None]] = []
    i = len(tokens) - 1
    while i >= 0 and len(nums) < 3 and _MONEY.match(tokens[i]):
        nums.append((tokens[i], _minor(tokens[i])))
        i -= 1
    nums.reverse()
    return tokens[: i + 1], nums


def _mpesa_meta(details: str) -> tuple[str, str | None, str | None]:
    clean = re.sub(r"\s+", " ", details).strip()
    if not clean:
        return "M-Pesa Transaction", None, None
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
        re.I,
    )
    if pochi_match:
        target = re.sub(r"[\s-]+$|(?:\s+-\s+\d+.*$)|\s+Acc\..*$", "", pochi_match.group(1), flags=re.I).strip()
        title = f"Pochi La Biashara · {target}" if target else "Pochi La Biashara"
        return title[:180], (target[:120] or "Pochi La Biashara"), None
    for pat, prefix in _TITLE_RULES:
        m = re.match(pat, clean, re.I)
        if m:
            target = re.sub(r"[\s-]+$|(?:\s+-\s+\d+.*$)|\s+Acc\..*$", "", m.group(1), flags=re.I).strip()
            title = f"{prefix}{target}".strip() if target else clean
            return (title or clean)[:180], (target[:120] or None), None
    return clean[:180], None, None


def _parse_mpesa(raw_text: str) -> list[StatementRow]:
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    records, cur = [], []
    for ln in lines:
        if _MPESA_RE.match(ln):
            if cur:
                records.append(" ".join(cur))
            cur = [ln]
        elif cur and not ln.startswith(("Page ", "Disclaimer:", "For self-help", "Receipt No.")):
            cur.append(ln)
    if cur:
        records.append(" ".join(cur))

    rows: list[StatementRow] = []
    for rec in records:
        m = _MPESA_RE.match(rec)
        if not m:
            continue
        receipt, ts_raw, rest = m.groups()
        head, nums = _split_trailing_money(rest.split())
        if len(nums) < 2 or not head:
            continue
        if head[-1].lower() in ("failed", "cancelled", "reversed"):
            continue
        if head[-1].lower() == "completed":
            head.pop()
        details = re.sub(r"\s+", " ", " ".join(head)).strip()
        bal = nums[-1][1]
        raw_amt, amt = nums[0][0].replace(",", ""), nums[0][1] or 0
        if len(nums) == 3:
            in_amt, out_amt = nums[0][1] or 0, nums[1][1] or 0
            inflow = not raw_amt.startswith("-") and in_amt > 0 and out_amt == 0
            amt = in_amt if inflow else (out_amt or in_amt)
        else:
            inflow = not raw_amt.startswith("-") and details.lower().startswith(
                ("funds received", "deposit", "reversal", "b2c", "salary", "unit trust withdraw")
            )
        if amt <= 0:
            continue
        title, cp, target_prov = _mpesa_meta(details)
        if target_prov:
            kind = "transfer"
        elif not inflow and any(w in details.lower() for w in _FEE_WORDS):
            kind = "fee"
        else:
            kind = "income" if inflow else "expense"
        occ = datetime.strptime(ts_raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=NAIROBI)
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
    return rows


_ETICA_ROW_START = re.compile(
    r"^(?:([A-Z][a-z]{2,8}\.?)\s+(\d{1,2})\s*,\s*(\d{4})|(\d{1,2})\s*,\s*(\d{4})\s+([A-Z][a-z]{2,8}\.?))\s+(.*)$"
)
_ETICA_SKIP_PREFIXES = (
    "Date ",
    "Kindly ",
    "Thank you",
    "Yours ",
    "Etica",
    "Suite ",
    "P.O. ",
    "fundops@",
    "www.",
    "RE:",
    "Dear ",
    "Account Number:",
    "imagine more",
)


def _parse_etica(raw_text: str) -> list[StatementRow]:
    holder_phones = _extract_holder_phones(raw_text)
    # Only stitch genuinely split dates across newlines:
    # 1) "Aug. 1\n, 2026" -> "Aug. 1, 2026"
    joined = re.sub(r"\n\s*(,\s*\d{4}\b)", r"\1", raw_text)
    # 2) "Nov.\n10, 2026" -> "Nov. 10, 2026"
    joined = re.sub(r"(\b[A-Z][a-z]{2,8}\.)\s*\n\s*(\d{1,2}\s*,\s*\d{4}\b)", r"\1 \2", joined)
    # 3) "25, 2026\nAug." -> "25, 2026 Aug."
    joined = re.sub(r"(\b\d{1,2}\s*,\s*\d{4})\s*\n\s*([A-Z][a-z]{2,8}\.?)(?=\s|\n)", r"\1 \2", joined)

    records: list[str] = []
    cur: list[str] = []
    for raw_ln in joined.splitlines():
        ln = " ".join(raw_ln.replace("|", " ").split())
        if not ln:
            continue
        if _ETICA_ROW_START.match(ln):
            if cur:
                records.append(" ".join(cur))
            cur = [ln]
        elif cur and not ln.startswith(_ETICA_SKIP_PREFIXES):
            cur.append(ln)
    if cur:
        records.append(" ".join(cur))

    rows: list[StatementRow] = []
    for idx, rec in enumerate(records):
        m = _ETICA_ROW_START.match(rec)
        if not m:
            continue
        mon1, d1, y1, d2, y2, mon2, rest = m.groups()
        mon_s = mon1 or mon2
        d_s = d1 or d2
        y_s = y1 or y2
        mon = _MONTHS.get(mon_s.rstrip(".").lower())
        if not mon:
            continue
        try:
            occ = datetime(int(y_s), mon, int(d_s), 12, 0, tzinfo=NAIROBI)
        except ValueError:
            continue

        tokens = rest.split()
        nums: list[str] = []
        while tokens and len(nums) < 3 and _SIGNED_MONEY_TOK.match(tokens[-1]):
            nums.append(tokens.pop())
        nums.reverse()
        narr = " ".join(tokens).strip()
        if len(nums) < 2 or not narr or narr.lower().startswith("total"):
            continue

        bal = _signed_minor(nums[-1])
        val_tok = nums[0]
        amt = _minor(val_tok) or 0
        if amt <= 0:
            continue  # Skip 0.00 daily interest rows

        low = narr.lower()
        is_withdrawal = val_tok.startswith("(") or low.startswith(("withdrawal", "send money", "mpesa fee"))
        if low.startswith("interest"):
            kind, title, target_prov, inflow = "interest", "Etica Daily Interest", None, True
        elif "fee" in low:
            kind, title, target_prov, inflow = "fee", narr, None, False
        elif low.startswith("investment"):
            kind, title, target_prov, inflow = "transfer", "Invested in Etica", "mpesa", True
        elif low.startswith("withdrawal"):
            kind, title, target_prov, inflow = "transfer", "Withdrawn from Etica", "mpesa", False
        elif low.startswith("send money") and _contains_holder_phone(narr, holder_phones):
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
    return rows


_COOP_DATE_PAT = r"\d{1,2}[-]?[A-Za-z]{3}[-]{1,2}\d{2,4}"
_COOP_ROW_START = re.compile(rf"^({_COOP_DATE_PAT})\s+(.*)$")
_COOP_DATE_TOK = re.compile(rf"^{_COOP_DATE_PAT}$")
_COOP_SKIP_PREFIXES = (
    "Printed On:",
    "Printed From:",
    "Page:",
    "Page ",
    "Co-operative Bank",
    "End of Report",
    "* Kindly",
    "Contact the bank",
    "Date Value Date",
    "Date Transaction Details",
)


def _parse_coop(raw_text: str) -> list[StatementRow]:
    holder_phones = _extract_holder_phones(raw_text)

    # Separate glued trailing dates after balances: "-140.1011-May-26" -> "-140.10\n11-May-26"
    normalized = re.sub(rf"(-?\d{{1,3}}(?:,\d{{3}})*\.\d{{2}})({_COOP_DATE_PAT})", r"\1\n\2", raw_text)
    # Separate two glued dates: "31-Mar-2631-Mar-26" -> "31-Mar-26 31-Mar-26"
    normalized = re.sub(rf"({_COOP_DATE_PAT})({_COOP_DATE_PAT})", r"\1 \2", normalized)

    records: list[str] = []
    cur: list[str] = []
    for raw_ln in normalized.splitlines():
        ln = " ".join(raw_ln.replace("|", " ").split())
        if not ln:
            continue
        if _COOP_ROW_START.match(ln):
            if cur:
                records.append(" ".join(cur))
            cur = [ln]
        elif cur and not ln.startswith(_COOP_SKIP_PREFIXES):
            cur.append(ln)
    if cur:
        records.append(" ".join(cur))

    rows: list[StatementRow] = []
    for idx, rec in enumerate(records):
        m = _COOP_ROW_START.match(rec)
        if not m:
            continue
        dt_raw, rest = m.groups()
        dm = re.match(r"^(\d{1,2})[-]?([A-Za-z]{3})[-]{1,2}(\d{2,4})$", dt_raw)
        if not dm:
            continue
        d_s, mon_s, y_s = dm.groups()
        mon = _MONTHS.get(mon_s.lower())
        if not mon:
            continue
        year = int(y_s) + (2000 if len(y_s) == 2 else 0)
        try:
            occ = datetime(year, mon, int(d_s), 12, 0, tzinfo=NAIROBI)
        except ValueError:
            continue

        # Normalize standalone sign tokens ("- 200.00" -> "-200.00", "+ 100.00" -> "+100.00", "130.00 -" -> "-130.00")
        rest = re.sub(r"(?:^|\s)([+-])\s+(\d{1,3}(?:,\d{3})*\.\d{2})", r" \1\2", rest)
        rest = re.sub(r"(\d{1,3}(?:,\d{3})*\.\d{2})\s+-(?=\s+-?\d{1,3}(?:,\d{3})*\.\d{2}$)", r"-\1", rest)

        tokens = rest.split()
        # Strip duplicate Value Date token if it immediately follows Date
        if tokens and _COOP_DATE_TOK.match(tokens[0]):
            tokens.pop(0)
        # Strip trailing Value Date token if it appeared at end of line
        if tokens and _COOP_DATE_TOK.match(tokens[-1]):
            tokens.pop()

        nums: list[str] = []
        while tokens and len(nums) < 2 and _SIGNED_MONEY_TOK.match(tokens[-1]):
            nums.append(tokens.pop())
        nums.reverse()
        if len(nums) < 2 or not tokens:
            continue

        # Strip Ref Number token at end of details if distinct from narration
        ref_tok = ""
        if len(tokens) > 1 and re.match(r"^[A-Z0-9]{8,22}$", tokens[-1]):
            ref_tok = tokens.pop()
        if len(tokens) > 1 and _COOP_DATE_TOK.match(tokens[-1]):
            tokens.pop()

        narr = " ".join(tokens).strip()
        if not narr:
            continue

        bal = _signed_minor(nums[-1])
        raw_val = nums[0]
        amt = _minor(raw_val) or 0
        if amt <= 0:
            continue

        low = narr.lower()
        inflow = raw_val.startswith("+") or (not raw_val.startswith("-") and low.startswith("rev:"))
        mpesa_code_match = re.match(r"^([A-Z0-9]{10})(?:[~-]|$)", ref_tok or narr)
        ref = (
            mpesa_code_match.group(1)
            if mpesa_code_match
            else "COOP-" + hashlib.sha256(f"{occ.date()}:{narr}:{amt}:{bal}:{idx}".encode()).hexdigest()[:16].upper()
        )

        is_own_mpesa_out = "transfer to m-pesa" in low and _contains_holder_phone(low, holder_phones)
        if "mpesac2b" in low or is_own_mpesa_out:
            kind, target_prov = "transfer", "mpesa"
        elif any(w in low for w in _FEE_WORDS):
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
    return rows


_ADAPTERS = {
    "mpesa": _parse_mpesa,
    "etica": _parse_etica,
    "coop": _parse_coop,
}


def parse_statement_rows(provider_key: str, raw_text: str) -> list[StatementRow]:
    parser = _ADAPTERS.get(provider_key)
    if parser is None:
        raise StatementParseError(f"Unsupported provider '{provider_key}'. Submit a provider request to add it.")
    rows = parser(raw_text)
    # Sort oldest -> newest deterministically for multi-year chronological integrity
    return sorted(rows, key=lambda r: (r.occurred_at, r.reference))


def _live_balance_minor(db: Any, user_id: UUID, acct_id: UUID, today) -> int:
    return int(
        db.execute(
            text(
                "SELECT COALESCE(SUM(e.amount_minor), 0)"
                " FROM entries e JOIN transactions t ON t.id = e.transaction_id"
                " WHERE e.user_id = :u AND e.ledger_account_id = :a AND t.occurred_on <= :today"
            ),
            {"u": user_id, "a": acct_id, "today": today},
        ).scalar_one()
    )


def _reanchor_opening_balance(
    db: Any, user_id: UUID, acct_id: UUID, target_live_minor: int, earliest_at: datetime, today
) -> None:
    """Keep today's live balance fixed via an append-only opening anchor adjustment."""
    current_live = _live_balance_minor(db, user_id, acct_id, today)
    delta = target_live_minor - current_live
    if delta == 0:
        return

    anchor_at = earliest_at - timedelta(days=1)
    equity_id = chart.get_or_create_account(db, user_id, "Opening Balances", "equity")
    tx_id = db.execute(
        text(
            "INSERT INTO transactions (user_id, occurred_at, kind, title, source, source_provider)"
            " VALUES (:u, :at, 'opening', 'Opening balance', 'import', 'anchor') RETURNING id"
        ),
        {"u": user_id, "at": anchor_at},
    ).scalar_one()
    db.execute(
        text(
            "INSERT INTO entries (user_id, transaction_id, ledger_account_id, amount_minor)"
            " VALUES (:u, :t, :a, :m), (:u, :t, :eq, :neg)"
        ),
        {"u": user_id, "t": tx_id, "a": acct_id, "m": delta, "eq": equity_id, "neg": -delta},
    )


def import_pdf_statement(
    db: Any,
    user_id: UUID,
    pdf_bytes: bytes,
    *,
    provider_key: str,
    password: str | None = None,
    account_id: UUID | None = None,
) -> ImportSummary:
    if provider_key not in _PROVIDER_META:
        raise StatementParseError(f"Unsupported provider '{provider_key}'. Submit a request to add this institution.")

    parsed_rows = parse_statement_rows(provider_key, extract_pdf_text(pdf_bytes, password))
    if not parsed_rows:
        raise StatementParseError("No recognizable statement rows found in PDF.")

    today = today_nairobi()
    if account_id is not None:
        acct = db.execute(
            text("SELECT id, name, archived_at FROM ledger_accounts WHERE id = :a AND user_id = :u"),
            {"a": account_id, "u": user_id},
        ).one_or_none()
        if not acct or acct.archived_at is not None:
            raise StatementParseError("Target account not found or archived.")
        acct_id, acct_name = acct.id, acct.name
    else:
        acct_id = chart.provider_account(db, user_id, provider_key)
        acct_name = chart.provider_name(provider_key)

    # Snapshot live balances for the primary account AND every peer account before any writes
    touched_accts: set[UUID] = {acct_id}
    peer_cache: dict[str, UUID] = {}
    for r in parsed_rows:
        if r.kind == "transfer" and r.target_provider:
            if r.target_provider not in peer_cache:
                peer_cache[r.target_provider] = chart.provider_account(db, user_id, r.target_provider)
            touched_accts.add(peer_cache[r.target_provider])

    has_history_before: dict[UUID, bool] = {}
    live_before_map: dict[UUID, int] = {}
    for aid in touched_accts:
        has_history_before[aid] = bool(
            db.execute(
                text("SELECT 1 FROM entries WHERE user_id = :u AND ledger_account_id = :a LIMIT 1"),
                {"u": user_id, "a": aid},
            ).scalar_one_or_none()
        )
        live_before_map[aid] = _live_balance_minor(db, user_id, aid, today)

    # Preload existing external_refs in one query so multi-year M-Pesa PDFs don't N+1
    existing_by_ref: dict[str, Any] = {
        row.external_ref: row
        for row in db.execute(
            text(
                "SELECT id, kind, source_provider, title, external_ref FROM transactions"
                " WHERE user_id = :u AND external_ref IS NOT NULL"
            ),
            {"u": user_id},
        )
    }

    exp_uncat = chart.get_or_create_account(db, user_id, chart.UNCATEGORISED, "expense")
    inc_uncat = chart.get_or_create_account(db, user_id, chart.UNCATEGORISED_INCOME, "income")
    interest_acct = chart.get_or_create_account(db, user_id, chart.INTEREST, "income")
    fees_acct = chart.get_or_create_account(db, user_id, chart.FEES, "expense")
    air_acct = chart.get_or_create_account(db, user_id, chart.AIRTIME, "expense")

    cat_cache: dict[str, UUID | None] = {}
    pending_entries: list[dict[str, Any]] = []
    imported = overwritten = dupes = failed = 0

    for r in parsed_rows:
        if r.amount_minor <= 0:
            failed += 1
            continue

        safe_title = (r.title or r.note or f"{acct_name} Transaction").strip()[:180]

        if r.kind == "transfer" and r.target_provider:
            peer_id = peer_cache[r.target_provider]
            entries = (
                [(peer_id, -r.amount_minor), (acct_id, r.amount_minor)]
                if r.inflow
                else [(acct_id, -r.amount_minor), (peer_id, r.amount_minor)]
            )
            tx_kind = "transfer"
        elif r.kind == "fee":
            entries, tx_kind = [(acct_id, -r.amount_minor), (fees_acct, r.amount_minor)], "expense"
        elif r.kind == "interest":
            entries, tx_kind = [(acct_id, r.amount_minor), (interest_acct, -r.amount_minor)], "income"
        elif r.kind == "income":
            entries, tx_kind = [(acct_id, r.amount_minor), (inc_uncat, -r.amount_minor)], "income"
        else:
            if safe_title == "Airtime":
                exp_target = air_acct
            else:
                cp_key = r.counterparty or safe_title
                if cp_key not in cat_cache:
                    cat_cache[cp_key] = categorizer.resolve_expense_category(
                        db,
                        user_id,
                        tx_kind="statement.expense",
                        counterparty=cp_key,
                        counterparty_ref=None,
                    )
                exp_target = cat_cache[cp_key]
            entries, tx_kind = [(acct_id, -r.amount_minor), (exp_target or exp_uncat, r.amount_minor)], "expense"

        existing = existing_by_ref.get(r.reference)

        if existing is not None:
            if existing.source_provider not in (None, provider_key):
                dupes += 1
                continue

            cur_entries = sorted(
                (row.ledger_account_id, int(row.amount_minor))
                for row in db.execute(
                    text("SELECT ledger_account_id, amount_minor FROM entries WHERE transaction_id = :tid"),
                    {"tid": existing.id},
                )
            )
            want_entries = sorted(entries)

            if cur_entries == want_entries:
                db.execute(
                    text(
                        "UPDATE transactions"
                        " SET title = :t, note = COALESCE(:n, note), source_provider = :sp,"
                        "     counterparty_name = COALESCE(counterparty_name, :cn)"
                        " WHERE id = :tid"
                    ),
                    {
                        "t": safe_title,
                        "n": r.note,
                        "sp": provider_key,
                        "cn": r.counterparty,
                        "tid": existing.id,
                    },
                )
                overwritten += 1
                continue

            replacement_ref = f"{r.reference}#stmt"
            if replacement_ref in existing_by_ref:
                dupes += 1
                continue

            rev_id = db.execute(
                text(
                    "INSERT INTO transactions"
                    " (user_id, occurred_at, kind, title, note, source, source_provider, reversal_of)"
                    " VALUES (:u, :at, :rev_kind, :t, :n, 'import', :sp, :rev_of) RETURNING id"
                ),
                {
                    "u": user_id,
                    "at": r.occurred_at,
                    "rev_kind": existing.kind,
                    "t": f"Reversal: {existing.title}"[:180],
                    "n": f"Superseded by {provider_key} statement ({r.reference})",
                    "sp": provider_key,
                    "rev_of": existing.id,
                },
            ).scalar_one()
            for a, amt in cur_entries:
                pending_entries.append({"u": user_id, "t": rev_id, "a": a, "m": -amt})
            r_ref = replacement_ref
        else:
            r_ref = r.reference

        tx_id = db.execute(
            text(
                "INSERT INTO transactions"
                " (user_id, occurred_at, kind, title, note, source, source_provider, external_ref, counterparty_name)"
                " VALUES (:u, :at, :k, :t, :n, 'import', :sp, :ref, :cn) RETURNING id"
            ),
            {
                "u": user_id,
                "at": r.occurred_at,
                "k": tx_kind,
                "t": safe_title,
                "n": r.note,
                "sp": provider_key,
                "ref": r_ref,
                "cn": r.counterparty,
            },
        ).scalar_one()
        existing_by_ref[r_ref] = True
        for a, amt in entries:
            pending_entries.append({"u": user_id, "t": tx_id, "a": a, "m": amt})

        if existing is not None:
            overwritten += 1
        else:
            imported += 1

    if pending_entries:
        for i in range(0, len(pending_entries), BATCH_SIZE):
            db.execute(
                text(
                    "INSERT INTO entries (user_id, transaction_id, ledger_account_id, amount_minor)"
                    " VALUES (:u, :t, :a, :m)"
                ),
                pending_entries[i : i + BATCH_SIZE],
            )

    latest_bal = next((r.balance_minor for r in reversed(parsed_rows) if r.balance_minor is not None), None)
    earliest_at = parsed_rows[0].occurred_at

    # Re-anchor EVERY touched account (primary + any transfer peer accounts like M-Pesa)
    for aid in touched_accts:
        if aid == acct_id:
            target_balance = (
                live_before_map[aid]
                if has_history_before[aid]
                else (latest_bal if latest_bal is not None else live_before_map[aid])
            )
        else:
            target_balance = live_before_map[aid]
        _reanchor_opening_balance(db, user_id, aid, target_balance, earliest_at, today)

    return ImportSummary(
        provider=provider_key,
        account_id=str(acct_id),
        account_name=acct_name,
        parsed_rows=len(parsed_rows),
        imported=imported,
        overwritten=overwritten,
        duplicates_skipped=dupes,
        failed_rows=failed,
        latest_balance_minor=latest_bal,
    )


def create_provider_request(
    db: Any,
    user_id: UUID,
    *,
    category: str,
    institution_name: str,
    notes: str | None = None,
    pdf_bytes: bytes | None = None,
) -> str:
    clean_cat = category.strip().lower()
    if clean_cat not in ("mobile_money", "mmf", "bank"):
        raise StatementParseError("Category must be mobile_money, mmf, or bank.")
    clean_name = " ".join(institution_name.split()).strip()[:120]
    if not clean_name:
        raise StatementParseError("Institution name is required.")

    saved_path: str | None = None
    if pdf_bytes:
        if len(pdf_bytes) > MAX_BYTES or not pdf_bytes.lstrip().startswith(b"%PDF"):
            raise StatementParseError("Sample attachment must be a valid PDF under 10 MB.")
        REQUESTS_DIR.mkdir(parents=True, exist_ok=True)
        dest = REQUESTS_DIR / f"{uuid4()}.pdf"
        dest.write_bytes(pdf_bytes)
        saved_path = str(dest)

    req_id = db.execute(
        text(
            "INSERT INTO provider_requests (user_id, category, institution_name, notes, sample_pdf_path)"
            " VALUES (:u, :c, :n, :notes, :path) RETURNING id"
        ),
        {
            "u": user_id,
            "c": clean_cat,
            "n": clean_name,
            "notes": (notes or "").strip()[:500] or None,
            "path": saved_path,
        },
    ).scalar_one()
    return str(req_id)


def purge_provider_request(db: Any, request_id: UUID) -> bool:
    row = db.execute(
        text("SELECT id, sample_pdf_path FROM provider_requests WHERE id = :id"),
        {"id": request_id},
    ).one_or_none()
    if row is None:
        return False
    if row.sample_pdf_path:
        try:
            Path(row.sample_pdf_path).unlink(missing_ok=True)
        except OSError:
            pass
    db.execute(
        text(
            "UPDATE provider_requests"
            " SET sample_pdf_path = NULL, status = 'purged', purged_at = :now"
            " WHERE id = :id"
        ),
        {"now": datetime.now(timezone.utc), "id": request_id},
    )
    return True