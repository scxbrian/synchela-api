"""Zero-retention M-Pesa and Kenyan bank PDF statement parser.

PDF bytes are read strictly in memory (io.BytesIO) and never persisted to disk.
M-Pesa receipt codes map directly to `transactions.external_ref` so statement rows
deduplicate seamlessly against real-time SMS ingestion.
"""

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
MAX_STATEMENT_BYTES = 10 * 1024 * 1024  # 10 MB


class StatementParseError(ValueError):
    """Raised when a statement PDF cannot be opened, decrypted, or parsed."""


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


_MONEY_RE = re.compile(r"^-?\d{1,3}(?:,\d{3})*(?:\.\d{2})$|^-?\d+(?:\.\d{2})$")
_MPESA_ROW_START = re.compile(r"^([A-Z0-9]{10})\s+(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2})\s+(.*)$")
_BANK_DATE_START = re.compile(r"^(\d{2}[/-]\d{2}[/-]\d{4}|\d{4}-\d{2}-\d{2})\s+(.*)$")
_FEE_KEYWORDS = (
    "charge",
    "tariff",
    "excise duty",
    "withdrawal fee",
    "transaction fee",
)


def _to_minor(raw: str) -> int | None:
    cleaned = raw.replace(",", "").strip()
    if not cleaned or cleaned in ("-", "--"):
        return None
    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return None
    minor = int((dec * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return abs(minor)


def extract_pdf_text(pdf_bytes: bytes, password: str | None = None) -> str:
    if not pdf_bytes:
        raise StatementParseError("Uploaded file is empty.")
    if len(pdf_bytes) > MAX_STATEMENT_BYTES:
        raise StatementParseError("PDF exceeds the 10 MB size limit.")
    if not pdf_bytes.lstrip().startswith(b"%PDF"):
        raise StatementParseError("File is not a valid PDF document.")

    try:
        reader = PdfReader(io.BytesIO(pdf_bytes))
    except Exception as exc:
        raise StatementParseError("Could not read PDF structure.") from exc

    if reader.is_encrypted:
        if not password:
            raise StatementParseError("This PDF is password-protected. Enter your statement password (e.g. National ID).")
        try:
            status = reader.decrypt(password)
        except Exception as exc:
            raise StatementParseError("Could not decrypt PDF with the provided password.") from exc
        if status == 0:
            raise StatementParseError("Incorrect PDF password.")

    pages: list[str] = []
    for page in reader.pages:
        txt = page.extract_text() or ""
        if txt.strip():
            pages.append(txt)

    full_text = "\n".join(pages).strip()
    if not full_text:
        raise StatementParseError("No readable text found in PDF (scanned image PDFs are not supported yet).")
    return full_text


def _clean_mpesa_title(details: str) -> tuple[str, str | None, bool]:
    compact = re.sub(r"\s+", " ", details).strip()
    lower = compact.lower()

    if "ziidi" in lower:
        return ("Ziidi MMF Transfer", "Ziidi", True)

    patterns = [
        (r"^Customer Transfer to\s+(.+)$", "Sent to "),
        (r"^Funds received from\s+(.+)$", "Received from "),
        (r"^Pay Bill Online to\s+(.+)$", ""),
        (r"^Pay Bill to\s+(.+)$", ""),
        (r"^Merchant Payment Online to\s+(.+)$", ""),
        (r"^Merchant Payment to\s+(.+)$", ""),
        (r"^Airtime Purchase.*$", "Airtime"),
        (r"^Customer Withdrawal At\s+(.+)$", "Cash withdrawal · "),
    ]
    for pat, prefix in patterns:
        m = re.match(pat, compact, flags=re.IGNORECASE)
        if m:
            if prefix == "Airtime":
                return ("Airtime", None, False)
            target = re.sub(r"\s+-\s+\d+.*$", "", m.group(1)).strip()
            target = re.sub(r"\s+Acc\..*$", "", target, flags=re.IGNORECASE).strip()
            return (f"{prefix}{target}"[:180], target[:120], False)

    return (compact[:180], None, False)


def parse_mpesa_statement_text(raw_text: str) -> list[StatementRow]:
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    records: list[str] = []
    current: list[str] = []

    for ln in lines:
        if _MPESA_ROW_START.match(ln):
            if current:
                records.append(" ".join(current))
            current = [ln]
        elif current:
            if ln.startswith(("Page ", "Disclaimer:", "For self-help", "Receipt No.")):
                records.append(" ".join(current))
                current = []
            else:
                current.append(ln)
    if current:
        records.append(" ".join(current))

    rows: list[StatementRow] = []
    for rec in records:
        m = _MPESA_ROW_START.match(rec)
        if not m:
            continue
        receipt, ts_raw, rest = m.group(1), m.group(2), m.group(3)
        try:
            occurred_at = datetime.strptime(ts_raw, "%Y-%m-%d %H:%M:%S").replace(tzinfo=NAIROBI)
        except ValueError:
            continue

        tokens = rest.split()
        trailing_nums: list[tuple[int, str]] = []
        idx = len(tokens) - 1
        while idx >= 0 and len(trailing_nums) < 3:
            tok = tokens[idx]
            if _MONEY_RE.match(tok):
                trailing_nums.append((idx, tok))
                idx -= 1
            else:
                break
        trailing_nums.reverse()
        if len(trailing_nums) < 2:
            continue

        first_num_idx = trailing_nums[0][0]
        details_tokens = tokens[:first_num_idx]
        status_word = ""
        if details_tokens and details_tokens[-1].lower() in ("completed", "failed", "cancelled", "reversed"):
            status_word = details_tokens.pop().lower()
        if status_word and status_word != "completed":
            continue

        details = " ".join(details_tokens).strip()
        if not details:
            continue

        nums = [_to_minor(tok) for _, tok in trailing_nums]
        balance_minor = nums[-1]

        if len(nums) == 3:
            paid_in, withdrawn, _ = nums
            if (paid_in or 0) > 0 and (withdrawn or 0) == 0:
                is_inflow = True
                amount_minor = paid_in or 0
            elif (withdrawn or 0) > 0:
                is_inflow = False
                amount_minor = withdrawn or 0
            else:
                continue
        else:
            amount_minor = nums[0] or 0
            if amount_minor <= 0:
                continue
            low = details.lower()
            is_inflow = low.startswith(("funds received", "deposit", "reversal", "b2c", "salary"))

        is_fee = (not is_inflow) and any(k in details.lower() for k in _FEE_KEYWORDS)
        title, counterparty, is_ziidi = _clean_mpesa_title(details)

        if is_ziidi:
            kind = "transfer"
        elif is_fee:
            kind = "fee"
        elif is_inflow:
            kind = "income"
        else:
            kind = "expense"

        rows.append(
            StatementRow(
                reference=receipt,
                occurred_at=occurred_at,
                title=title,
                kind=kind,
                amount_minor=amount_minor,
                balance_minor=balance_minor,
                note=details[:450] if details != title else None,
                counterparty=counterparty,
            )
        )
    return rows


def parse_bank_statement_text(raw_text: str, provider_tag: str = "bank") -> list[StatementRow]:
    rows: list[StatementRow] = []
    for raw_ln in raw_text.splitlines():
        ln = raw_ln.strip()
        m = _BANK_DATE_START.match(ln)
        if not m:
            continue
        date_str, rest = m.group(1), m.group(2)
        occurred_at: datetime | None = None
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
            try:
                occurred_at = datetime.strptime(date_str, fmt).replace(hour=12, tzinfo=NAIROBI)
                break
            except ValueError:
                continue
        if occurred_at is None:
            continue

        tokens = rest.split()
        trailing_nums: list[tuple[int, str]] = []
        idx = len(tokens) - 1
        while idx >= 0 and len(trailing_nums) < 3:
            if _MONEY_RE.match(tokens[idx]):
                trailing_nums.append((idx, tokens[idx]))
                idx -= 1
            else:
                break
        trailing_nums.reverse()
        if len(trailing_nums) < 2:
            continue

        narration = " ".join(tokens[: trailing_nums[0][0]]).strip()
        if not narration:
            continue

        nums = [_to_minor(tok) for _, tok in trailing_nums]
        balance_minor = nums[-1]
        if len(nums) == 3:
            debit, credit, _ = nums
            if (credit or 0) > 0 and (debit or 0) == 0:
                kind = "income"
                amount_minor = credit or 0
            elif (debit or 0) > 0:
                kind = "expense"
                amount_minor = debit or 0
            else:
                continue
        else:
            raw_amt = trailing_nums[0][1].replace(",", "")
            amount_minor = nums[0] or 0
            if amount_minor <= 0:
                continue
            kind = "expense" if raw_amt.startswith("-") else "income"

        digest = hashlib.sha256(f"{provider_tag}:{date_str}:{narration}:{amount_minor}:{balance_minor}".encode()).hexdigest()[:16]
        rows.append(
            StatementRow(
                reference=f"STMT-{digest.upper()}",
                occurred_at=occurred_at,
                title=narration[:180],
                kind=kind,
                amount_minor=amount_minor,
                balance_minor=balance_minor,
            )
        )
    return rows


def import_pdf_statement(
    db: Any,
    user_id: UUID,
    pdf_bytes: bytes,
    *,
    password: str | None = None,
    account_id: UUID | None = None,
) -> ImportSummary:
    raw_text = extract_pdf_text(pdf_bytes, password=password)

    mpesa_rows = parse_mpesa_statement_text(raw_text)
    if mpesa_rows:
        provider = "mpesa"
        parsed_rows = mpesa_rows
    else:
        provider = "bank"
        parsed_rows = parse_bank_statement_text(raw_text, provider_tag="bank")

    if not parsed_rows:
        raise StatementParseError("Could not find any recognizable transaction rows in this PDF statement.")

    if account_id is not None:
        acct = db.execute(
            text("SELECT id, name, kind, archived_at FROM ledger_accounts WHERE id = :a AND user_id = :u"),
            {"a": account_id, "u": user_id},
        ).one_or_none()
        if acct is None or acct.archived_at is not None:
            raise StatementParseError("Selected target account does not exist or is archived.")
        target_account_id = acct.id
        target_account_name = acct.name
    else:
        if provider == "mpesa":
            target_account_id = chart.provider_account(db, user_id, "mpesa")
            target_account_name = chart.provider_name("mpesa")
        else:
            target_account_id = chart.get_or_create_account(db, user_id, "Bank", "asset", subtype="bank")
            target_account_name = "Bank"

    uncat_expense = chart.get_or_create_account(db, user_id, chart.UNCATEGORISED, "expense")
    uncat_income = chart.get_or_create_account(db, user_id, chart.UNCATEGORISED_INCOME, "income")
    fees_account = chart.get_or_create_account(db, user_id, chart.FEES, "expense")
    airtime_account = chart.get_or_create_account(db, user_id, chart.AIRTIME, "expense")

    imported = 0
    duplicates_skipped = 0
    failed_rows = 0

    for row in parsed_rows:
        if row.amount_minor <= 0:
            failed_rows += 1
            continue

        if row.kind == "transfer" and (row.counterparty or "").lower() == "ziidi":
            ziidi_id = chart.provider_account(db, user_id, "ziidi")
            is_to_ziidi = "to ziidi" in (row.note or row.title).lower() or "invest" in (row.note or row.title).lower()
            entries = (
                [(target_account_id, -row.amount_minor), (ziidi_id, row.amount_minor)]
                if is_to_ziidi
                else [(ziidi_id, -row.amount_minor), (target_account_id, row.amount_minor)]
            )
            tx_kind = "transfer"
        elif row.kind == "fee":
            entries = [(target_account_id, -row.amount_minor), (fees_account, row.amount_minor)]
            tx_kind = "expense"
        elif row.kind == "income":
            entries = [(target_account_id, row.amount_minor), (uncat_income, -row.amount_minor)]
            tx_kind = "income"
        else:
            cat_id = airtime_account if row.title == "Airtime" else uncat_expense
            entries = [(target_account_id, -row.amount_minor), (cat_id, row.amount_minor)]
            tx_kind = "expense"

        tx_id = db.execute(
            text(
                "INSERT INTO transactions (user_id, occurred_at, kind, title, note, source, external_ref, counterparty_name)"
                " VALUES (:u, :at, :k, :t, :n, 'import', :ref, :cname)"
                " ON CONFLICT (user_id, external_ref) WHERE external_ref IS NOT NULL DO NOTHING RETURNING id"
            ),
            {
                "u": user_id,
                "at": row.occurred_at,
                "k": tx_kind,
                "t": row.title,
                "n": row.note,
                "ref": row.reference,
                "cname": row.counterparty,
            },
        ).scalar_one_or_none()

        if tx_id is None:
            duplicates_skipped += 1
            continue

        db.execute(
            text("INSERT INTO entries (user_id, transaction_id, ledger_account_id, amount_minor) VALUES (:u, :t, :a, :m)"),
            [{"u": user_id, "t": tx_id, "a": acct_id, "m": amt} for acct_id, amt in entries],
        )
        imported += 1

    latest_balance = next((r.balance_minor for r in parsed_rows if r.balance_minor is not None), None)

    return ImportSummary(
        provider=provider,
        account_id=str(target_account_id),
        account_name=target_account_name,
        parsed_rows=len(parsed_rows),
        imported=imported,
        duplicates_skipped=duplicates_skipped,
        failed_rows=failed_rows,
        latest_balance_minor=latest_balance,
    )