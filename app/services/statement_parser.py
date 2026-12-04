"""Ledger statement importer with same-source upsert & live-balance anchor lock."""

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text

from app.core.clock import today_nairobi
from app.parsers.statements import (
    StatementParseError,
    StatementRow,
    is_supported_provider,
    list_supported_providers,
    parse_statement,
)
from app.parsers.statements.base import MAX_BYTES
from app.services import categorizer, chart

BATCH_SIZE = 500
REQUESTS_DIR = Path(os.getenv("PROVIDER_REQUESTS_DIR", "/tmp/synchela_provider_requests"))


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
    on_progress: Callable[[str, int], None] | None = None,
) -> ImportSummary:
    if on_progress:
        on_progress("Detecting institution & parsing PDF…", 15)

    clean_key = (provider_key or "auto").strip().lower()
    if clean_key != "auto" and not is_supported_provider(clean_key):
        raise StatementParseError(f"Unsupported provider '{provider_key}'. Submit a request to add this institution.")

    parsed_stmt = parse_statement(clean_key, pdf_bytes, password)
    resolved_provider = parsed_stmt.provider_key
    parsed_rows: list[StatementRow] = parsed_stmt.rows
    if not parsed_rows:
        raise StatementParseError("No recognizable statement rows found in PDF.")

    if on_progress:
        on_progress(f"Categorizing {len(parsed_rows):,} rows…", 45)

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
        acct_id = chart.provider_account(db, user_id, resolved_provider)
        acct_name = chart.provider_name(resolved_provider)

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

    cat_cache: dict[tuple[str, str], UUID | None] = {}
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
            cp_key = r.counterparty or safe_title
            cache_key = ("income", cp_key)
            if cache_key not in cat_cache:
                cat_cache[cache_key] = categorizer.resolve_category(
                    db,
                    user_id,
                    account_kind="income",
                    tx_kind="statement.income",
                    counterparty=cp_key,
                    counterparty_ref=None,
                )
            inc_target = cat_cache[cache_key]
            entries, tx_kind = [(acct_id, r.amount_minor), (inc_target or inc_uncat, -r.amount_minor)], "income"
        else:
            if safe_title == "Airtime":
                exp_target = air_acct
            else:
                cp_key = r.counterparty or safe_title
                cache_key = ("expense", cp_key)
                if cache_key not in cat_cache:
                    cat_cache[cache_key] = categorizer.resolve_category(
                        db,
                        user_id,
                        account_kind="expense",
                        tx_kind="statement.expense",
                        counterparty=cp_key,
                        counterparty_ref=None,
                    )
                exp_target = cat_cache[cache_key]
            entries, tx_kind = [(acct_id, -r.amount_minor), (exp_target or exp_uncat, r.amount_minor)], "expense"

        existing = existing_by_ref.get(r.reference)
        if existing is True:
            dupes += 1
            continue

        if existing is not None:
            if existing.source_provider not in (None, resolved_provider):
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
                        "sp": resolved_provider,
                        "cn": r.counterparty,
                        "tid": existing.id,
                    },
                )
                existing_by_ref[r.reference] = True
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
                    "n": f"Superseded by {resolved_provider} statement ({r.reference})",
                    "sp": resolved_provider,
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
                "sp": resolved_provider,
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

    if on_progress:
        on_progress(f"Writing {len(parsed_rows):,} rows to ledger…", 75)

    if pending_entries:
        for i in range(0, len(pending_entries), BATCH_SIZE):
            db.execute(
                text(
                    "INSERT INTO entries (user_id, transaction_id, ledger_account_id, amount_minor)"
                    " VALUES (:u, :t, :a, :m)"
                ),
                pending_entries[i : i + BATCH_SIZE],
            )

    chronological_rows = sorted(parsed_rows, key=lambda row: row.occurred_at)
    latest_bal = next((r.balance_minor for r in reversed(chronological_rows) if r.balance_minor is not None), None)
    earliest_at = chronological_rows[0].occurred_at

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
        provider=resolved_provider,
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


__all__ = [
    "ImportSummary",
    "StatementParseError",
    "StatementRow",
    "create_provider_request",
    "import_pdf_statement",
    "list_supported_providers",
    "purge_provider_request",
]