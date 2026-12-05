"""Modular per-institution PDF statement parsers."""

from __future__ import annotations

from app.parsers.statements.base import ParsedStatement, StatementParseError, StatementRow, open_pdf
from app.parsers.statements.coop import parse_coop_pdf
from app.parsers.statements.equity import parse_equity_pdf
from app.parsers.statements.etica import parse_etica_pdf
from app.parsers.statements.mpesa import parse_mpesa_pdf

SUPPORTED_PROVIDERS: tuple[dict[str, str], ...] = (
    {"key": "mpesa", "name": "Safaricom M-Pesa", "category": "mobile_money"},
    {"key": "etica", "name": "Etica Capital MMF", "category": "mmf"},
    {"key": "coop", "name": "Co-operative Bank", "category": "bank"},
    {"key": "equity", "name": "Equity Bank", "category": "bank"},
)
_PROVIDER_META = {p["key"]: p for p in SUPPORTED_PROVIDERS}

_PARSERS = {
    "mpesa": parse_mpesa_pdf,
    "etica": parse_etica_pdf,
    "coop": parse_coop_pdf,
    "equity": parse_equity_pdf,
}


def list_supported_providers() -> list[dict[str, str]]:
    return [dict(p) for p in SUPPORTED_PROVIDERS]


def is_supported_provider(provider_key: str) -> bool:
    return provider_key in _PROVIDER_META


def detect_provider(pdf_bytes: bytes, password: str | None = None) -> str:
    """Detect institution from page-1 header markers when provider_key is 'auto' or omitted."""
    with open_pdf(pdf_bytes, password) as pdf:
        header = (pdf.pages[0].extract_text() or "").lower()

    if "m-pesa statement" in header or ("receipt no" in header and "paid in" in header and "withdrawn" in header):
        return "mpesa"
    if "co-operative bank" in header or "cooperative bank" in header or "co-op bank" in header:
        return "coop"
    if "etica" in header or "fundops@eticacapital" in header:
        return "etica"
    if (
        "equity bank" in header
        or ("statement of account" in header and "equity" in header)
        or "equity ordinary account" in header
    ):
        return "equity"

    raise StatementParseError(
        "Could not auto-detect institution from this PDF. Select a supported provider (M-Pesa, Co-op Bank, Equity Bank, or Etica MMF)."
    )


def parse_statement(provider_key: str, pdf_bytes: bytes, password: str | None = None) -> ParsedStatement:
    resolved_key = detect_provider(pdf_bytes, password) if provider_key in ("", "auto") else provider_key
    parser = _PARSERS.get(resolved_key)
    if parser is None:
        raise StatementParseError(f"Unsupported provider '{resolved_key}'. Submit a request to add this institution.")
    parsed = parser(pdf_bytes, password)
    sorted_rows = sorted(parsed.rows, key=lambda r: (r.occurred_at, r.reference))
    return ParsedStatement(
        provider_key=parsed.provider_key,
        rows=sorted_rows,
        account_identifier=parsed.account_identifier,
        holder_phones=parsed.holder_phones,
    )


__all__ = [
    "ParsedStatement",
    "StatementParseError",
    "StatementRow",
    "detect_provider",
    "is_supported_provider",
    "list_supported_providers",
    "parse_statement",
]
