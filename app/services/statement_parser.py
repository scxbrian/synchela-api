"""Zero-retention M-Pesa and bank PDF statement parser (in-memory only)."""

from __future__ import annotations

import hashlib
import io
import re
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any
from uuid import UUID
from zoneinfo import ZoneInfo

from pypdf import PdfReader
from sqlalchemy import text

from app.services import chart

NAIROBI = ZoneInfo("Africa/Nairobi")
MAX_BYTES = 10 * 1024 * 1024
BATCH_SIZE = 500
_MONEY = re.compile(r"^-?\d{1,3}(?:,\d{3})*(?:\.\d{2})$|^-?\d+(?:\.\d{2})$")
_MPESA_RE = re.compile(r"^([A-Z0-9]{10})\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s+(.*)$")
_BANK_RE = re.compile(r"^(\d{2}[/-]\d{2}[/-]\d{4}|\d{4}-\d{2}-\d{2})\s+(.*)$")
_FEE_WORDS = ("charge", "tariff", "excise duty", "withdrawal fee", "transaction fee")
_TITLE_RULES = (
    (r"^Customer Transfer to\s+(.+)$", "Sent to "),
    (r"^Funds received from\s+(.+)$", "Received from "),
    (r"^(?:Pay Bill|Merchant Payment)(?:\s+Online)?\s+to\s+(.+)$", ""),
    (r"^Customer Withdrawal At\s+(.+)$", "Cash withdrawal · "),
)


class StatementParseError(ValueError):
    pass


@dataclass(frozen=True)
class StatementRow:
    reference: str
    occurred_at: datetime
    title: str
    kind: str  # income | expense | transfer | fee
    amount_minor: int
    balance_minor: int | None = None
    note: str | None = None
    counterparty: str | None = None


@dataclass(frozen=True)
class ImportSummary:
    provider: str
    account_id: str
    account_name: str
    parsed_rows: int
    imported: int
    duplicates_skipped: int
    failed_rows: int
    latest_balance_minor: int | None


def _minor(raw: str) -> int | None:
    s = raw.replace(",", "").strip()
    if not s or s in ("-", "--"):
        return None
    try:
        return abs(int((Decimal(s) * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP)))
    except InvalidOperation:
        return None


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
    if clean.lower().startswith("airtime purchase"):
        return "Airtime", None, None
    for pat, prefix in _TITLE_RULES:
        m = re.match(pat, clean, re.I)
        if m:
            target = re.sub(r"[\s-]+$|(?:\s+-\s+\d+.*$)|\s+Acc\..*$", "", m.group(1), flags=re.I).strip()
            title = f"{prefix}{target}".strip() if target else clean
            return (title or clean)[:180], (target[:120] or None), None
    return clean[:180], None, None
def parse_statement_rows(raw_text: str) -> tuple[str, list[StatementRow]]:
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
        title, cp, is_ziidi = _mpesa_meta(details)
        kind = "transfer" if is_ziidi else ("fee" if not inflow and any(w in details.lower() for w in _FEE_WORDS) else ("income" if inflow else "expense"))
        rows.append(StatementRow(receipt, datetime.strptime(ts_raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=NAIROBI), title, kind, amt, bal, details[:450] if details != title else None, cp))

    if rows:
        return "mpesa", rows

    for ln in lines:
        m = _BANK_RE.match(ln)
        if not m:
            continue
        dt_s, rest = m.groups()
        occ = next((datetime.strptime(dt_s, f).replace(hour=12, tzinfo=NAIROBI) for f in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y") if _try_dt(dt_s, f)), None)
        head, nums = _split_trailing_money(rest.split())
        if not occ or len(nums) < 2 or not head:
            continue
        narr = " ".join(head).strip()
        amt = (nums[1][1] or nums[0][1] or 0) if len(nums) == 3 else (nums[0][1] or 0)
        inflow = ((nums[1][1] or 0) > 0) if len(nums) == 3 else not nums[0][0].replace(",", "").startswith("-")
        if amt > 0:
            ref = "STMT-" + hashlib.sha256(f"{dt_s}:{narr}:{amt}:{nums[-1][1]}".encode()).hexdigest()[:16].upper()
            rows.append(StatementRow(ref, occ, narr[:180], "income" if inflow else "expense", amt, nums[-1][1]))
    return "bank", rows


def _try_dt(val: str, fmt: str) -> bool:
    try:
        datetime.strptime(val, fmt)
        return True
    except ValueError:
        return False


def import_pdf_statement(db: Any, user_id: UUID, pdf_bytes: bytes, *, password: str | None = None, account_id: UUID | None = None) -> ImportSummary:
    provider, parsed_rows = parse_statement_rows(extract_pdf_text(pdf_bytes, password))
    if not parsed_rows:
        raise StatementParseError("No recognizable statement rows found in PDF.")

    if account_id is not None:
        acct = db.execute(text("SELECT id, name, archived_at FROM ledger_accounts WHERE id = :a AND user_id = :u"), {"a": account_id, "u": user_id}).one_or_none()
        if not acct or acct.archived_at is not None:
            raise StatementParseError("Target account not found or archived.")
        acct_id, acct_name = acct.id, acct.name
    else:
        acct_id = chart.provider_account(db, user_id, "mpesa") if provider == "mpesa" else chart.get_or_create_account(db, user_id, "Bank", "asset", subtype="bank")
        acct_name = chart.provider_name("mpesa") if provider == "mpesa" else "Bank"

    exp_uncat = chart.get_or_create_account(db, user_id, chart.UNCATEGORISED, "expense")
    inc_uncat = chart.get_or_create_account(db, user_id, chart.UNCATEGORISED_INCOME, "income")
    fees_acct = chart.get_or_create_account(db, user_id, chart.FEES, "expense")
    air_acct = chart.get_or_create_account(db, user_id, chart.AIRTIME, "expense")
    z_id = chart.provider_account(db, user_id, "ziidi") if provider == "mpesa" else None

    imported = dupes = failed = 0
    pending_entries: list[dict[str, Any]] = []

    for r in parsed_rows:
        if r.amount_minor <= 0:
            failed += 1
            continue

        safe_title = (r.title or r.note or "M-Pesa Transaction").strip()[:180] or "M-Pesa Transaction"

        if r.kind == "transfer" and (r.counterparty or "").lower() == "ziidi" and z_id is not None:
            to_ziidi = "to ziidi" in (r.note or safe_title).lower() or "invest" in (r.note or safe_title).lower()
            entries, tx_kind = ([(acct_id, -r.amount_minor), (z_id, r.amount_minor)] if to_ziidi else [(z_id, -r.amount_minor), (acct_id, r.amount_minor)]), "transfer"
        elif r.kind == "fee":
            entries, tx_kind = [(acct_id, -r.amount_minor), (fees_acct, r.amount_minor)], "expense"
        elif r.kind == "income":
            entries, tx_kind = [(acct_id, r.amount_minor), (inc_uncat, -r.amount_minor)], "income"
        else:
            entries, tx_kind = [(acct_id, -r.amount_minor), (air_acct if safe_title == "Airtime" else exp_uncat, r.amount_minor)], "expense"

        tx_id = db.execute(
            text("INSERT INTO transactions (user_id, occurred_at, kind, title, note, source, external_ref, counterparty_name)"
                 " VALUES (:u, :at, :k, :t, :n, 'import', :ref, :cn)"
                 " ON CONFLICT (user_id, external_ref) WHERE external_ref IS NOT NULL DO NOTHING RETURNING id"),
            {"u": user_id, "at": r.occurred_at, "k": tx_kind, "t": safe_title, "n": r.note, "ref": r.reference, "cn": r.counterparty},
        ).scalar_one_or_none()
        if tx_id is None:
            dupes += 1
            continue

        for a, amt in entries:
            pending_entries.append({"u": user_id, "t": tx_id, "a": a, "m": amt})
        imported += 1

        if len(pending_entries) >= BATCH_SIZE * 2:
            db.execute(
                text("INSERT INTO entries (user_id, transaction_id, ledger_account_id, amount_minor) VALUES (:u, :t, :a, :m)"),
                pending_entries,
            )
            pending_entries.clear()

    if pending_entries:
        db.execute(
            text("INSERT INTO entries (user_id, transaction_id, ledger_account_id, amount_minor) VALUES (:u, :t, :a, :m)"),
            pending_entries,
        )

    latest_bal = next((r.balance_minor for r in parsed_rows if r.balance_minor is not None), None)
    return ImportSummary(provider, str(acct_id), acct_name, len(parsed_rows), imported, dupes, failed, latest_bal)