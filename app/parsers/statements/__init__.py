"""Modular per-institution PDF statement parsers."""

from __future__ import annotations

from app.parsers.statements.base import ParsedStatement, StatementParseError, StatementRow
from app.parsers.statements.coop import parse_coop_pdf
from app.parsers.statements.etica import parse_etica_pdf
from app.parsers.statements.mpesa import parse_mpesa_pdf

SUPPORTED_PROVIDERS: tuple[dict[str, str], ...] = (
    {"key": "mpesa", "name": "Safaricom M-Pesa", "category": "mobile_money"},
    {"key": "etica", "name": "Etica Capital MMF", "category": "mmf"},
    {"key": "coop", "name": "Co-operative Bank", "category": "bank"},
)
_PROVIDER_META = {p["key"]: p for p in SUPPORTED_PROVIDERS}

_PARSERS = {
    "mpesa": parse_mpesa_pdf,
    "etica": parse_etica_pdf,
    "coop": parse_coop_pdf,
}


def list_supported_providers() -> list[dict[str, str]]:
    return [dict(p) for p in SUPPORTED_PROVIDERS]


def is_supported_provider(provider_key: str) -> bool:
    return provider_key in _PROVIDER_META


def parse_statement(provider_key: str, pdf_bytes: bytes, password: str | None = None) -> ParsedStatement:
    parser = _PARSERS.get(provider_key)
    if parser is None:
        raise StatementParseError(f"Unsupported provider '{provider_key}'. Submit a request to add this institution.")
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
    "is_supported_provider",
    "list_supported_providers",
    "parse_statement",
]