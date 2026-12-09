"""The user's chart of accounts: finds an account, or creates the standard one on first use.

Accounts appear as messages arrive, so a new user needs no setup. Each provider gets one
asset account for now; several accounts at one provider would use `account_identifiers`.
"""

from typing import Any
from uuid import UUID

from sqlalchemy import text

# provider -> (account name, subtype)
PROVIDER_ACCOUNTS: dict[str, tuple[str, str]] = {
    "mpesa": ("M-Pesa", "mpesa"),
    "coop": ("Co-op Bank", "bank"),
    "equity": ("Equity Bank", "bank"),
    "kcb": ("KCB Bank", "bank"),
    "mshwari": ("M-Shwari", "savings"),
    "ziidi": ("Ziidi", "mmf"),
    "etica": ("Etica", "mmf"),
    "cic": ("CIC MMF", "mmf"),
    "sanlam": ("Sanlam MMF", "mmf"),
    "britam": ("Britam MMF", "mmf"),
    "old_mutual": ("Old Mutual MMF", "mmf"),
    "ncba": ("NCBA MMF", "mmf"),
    "icea": ("ICEA Lion MMF", "mmf"),
    "madison": ("Madison MMF", "mmf"),
    "jubilee": ("Jubilee MMF", "mmf"),
    "mali": ("Mali", "mmf"),
    "cytonn": ("Cytonn MMF", "mmf"),
}

MMF_ALIASES: tuple[tuple[str, str], ...] = (
    ("ziidi", "ziidi"),
    ("4145555", "ziidi"),
    ("etica", "etica"),
    ("4096483", "etica"),
    ("cytonn", "cytonn"),
    ("775093", "cytonn"),
    ("cic unit", "cic"),
    ("cic money", "cic"),
    ("cic mmf", "cic"),
    ("sanlam", "sanlam"),
    ("britam", "britam"),
    ("old mutual", "old_mutual"),
    ("ncba unit", "ncba"),
    ("ncba money", "ncba"),
    ("ncba mmf", "ncba"),
    ("icea", "icea"),
    ("madison", "madison"),
    ("jubilee", "jubilee"),
    ("mali", "mali"),
)

SAVINGS_ALIASES: tuple[tuple[str, str], ...] = (
    ("m-shwari", "mshwari"),
    ("mshwari", "mshwari"),
)

UNCATEGORISED = "Uncategorised"
UNCATEGORISED_INCOME = "Uncategorised Income"
FEES = "Fees"
AIRTIME = "Airtime & Data"
INTEREST = "Interest & Dividends"


STANDARD_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("Food & Dining", "expense"),
    ("Transport & Fuel", "expense"),
    ("Rent & Housing", "expense"),
    ("Utilities", "expense"),
    ("Family & Support", "expense"),
    ("Health", "expense"),
    ("Shopping", "expense"),
    ("Entertainment", "expense"),
    ("Savings & Investments", "expense"),
    ("Salary & Income", "income"),
    ("Side Hustle", "income"),
    ("Client & Freelance", "income"),
    ("Business & Sales", "income"),
    ("Gifts & Family", "income"),
    ("Refunds & Reversals", "income"),
    ("Chama & Group Payouts", "income"),
)

_FIND = text("SELECT id FROM ledger_accounts WHERE user_id = :u AND kind = :k AND name = :n")
_CREATE = text(
    "INSERT INTO ledger_accounts (user_id, name, kind, subtype) VALUES (:u, :n, :k, :s)"
    " ON CONFLICT (user_id, kind, name) DO NOTHING"
)


def get_or_create_account(db: Any, user_id: UUID, name: str, kind: str, subtype: str | None = None) -> UUID:
    params = {"u": user_id, "n": name, "k": kind}
    found = db.execute(_FIND, params).scalar_one_or_none()
    if found is not None:
        return found
    db.execute(_CREATE, {**params, "s": subtype})  # DO NOTHING: a concurrent request may have won
    return db.execute(_FIND, params).scalar_one()


def seed_default_categories(db: Any, user_id: UUID) -> None:
    for name, kind in STANDARD_CATEGORIES:
        get_or_create_account(db, user_id, name, kind)


def provider_name(provider: str) -> str:
    return PROVIDER_ACCOUNTS[provider][0]


def provider_account(db: Any, user_id: UUID, provider: str) -> UUID:
    name, subtype = PROVIDER_ACCOUNTS[provider]
    return get_or_create_account(db, user_id, name, "asset", subtype)


def match_mmf_provider(counterparty: str | None) -> str | None:
    """Return a canonical MMF provider key if the counterparty name matches a known Kenyan MMF."""
    if not counterparty:
        return None
    norm = " ".join(counterparty.lower().split())
    if norm == "cic":
        return "cic"
    if norm == "ncba":
        return "ncba"
    for keyword, provider_key in MMF_ALIASES:
        if keyword in norm:
            return provider_key
    return None


def match_savings_provider(counterparty: str | None) -> str | None:
    """Return a canonical savings provider key (e.g. M-Shwari) if the counterparty matches."""
    if not counterparty:
        return None
    norm = " ".join(counterparty.lower().split())
    for keyword, provider_key in SAVINGS_ALIASES:
        if keyword in norm:
            return provider_key
    return None


def resolve_own_account(
    db: Any, user_id: UUID, counterparty: str | None, *, exclude_provider: str = "mpesa"
) -> tuple[UUID, str] | None:
    """Resolve a counterparty name to one of the user's own asset/liability accounts, MMF, or savings wallet."""
    if not counterparty:
        return None

    mmf_key = match_mmf_provider(counterparty)
    if mmf_key and mmf_key != exclude_provider:
        return provider_account(db, user_id, mmf_key), provider_name(mmf_key)

    savings_key = match_savings_provider(counterparty)
    if savings_key and savings_key != exclude_provider:
        return provider_account(db, user_id, savings_key), provider_name(savings_key)

    norm = " ".join(counterparty.lower().split())
    excluded_name = PROVIDER_ACCOUNTS.get(exclude_provider, ("", ""))[0].lower()
    rows = db.execute(
        text(
            "SELECT id, name FROM ledger_accounts"
            " WHERE user_id = :u AND kind IN ('asset', 'liability') AND archived_at IS NULL"
        ),
        {"u": user_id},
    ).all()

    for r in rows:
        acct_norm = " ".join((r.name or "").lower().split())
        if not acct_norm or acct_norm == excluded_name:
            continue
        if norm == acct_norm or norm.startswith(f"{acct_norm} ") or acct_norm.startswith(f"{norm} "):
            return r.id, r.name

    return None