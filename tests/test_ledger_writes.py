"""Tests for manual ledger writes, category reassignment, accounts, and account purge."""

from datetime import UTC, datetime
from uuid import UUID

import pytest
from sqlalchemy import text

from app.services import auth, chart, ledger_writes
from app.services.ledger_writes import LedgerWriteError, NotFoundError

AT = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)


@pytest.fixture
def user(db) -> UUID:
    return auth.create_user(db, "brian@example.com", "Brian", "correct-horse-battery-staple-99")


@pytest.fixture
def mpesa(db, user) -> UUID:
    return chart.provider_account(db, user, "mpesa")


@pytest.fixture
def coop(db, user) -> UUID:
    return chart.provider_account(db, user, "coop")


def _account_id(db, user: UUID, kind: str, name: str) -> UUID:
    return db.execute(
        text("SELECT id FROM ledger_accounts WHERE user_id = :u AND kind = :k AND name = :n"),
        {"u": user, "k": kind, "n": name},
    ).scalar_one()


def test_create_user_seeds_standard_kenyan_categories(db, user):
    rows = db.execute(
        text("SELECT name, kind FROM ledger_accounts WHERE user_id = :u"),
        {"u": user},
    ).all()
    seeded = {(r.name, r.kind) for r in rows}
    assert set(chart.STANDARD_CATEGORIES).issubset(seeded)


def test_manual_expense_with_fee_balances_and_splits_fee_line(db, user, mpesa):
    dining = _account_id(db, user, "expense", "Food & Dining")
    tx = ledger_writes.create_manual_transaction(
        db,
        user,
        kind="expense",
        title="Java House Lunch",
        amount_minor=125_000,
        fee_minor=1_300,
        occurred_at=AT,
        account_id=mpesa,
        category_id=dining,
        note="Team lunch",
    )

    assert tx["kind"] == "expense"
    assert tx["source"] == "manual"
    assert tx["amount_minor"] == 126_300
    assert tx["fee_minor"] == 1_300
    assert tx["category"] == "Food & Dining"
    assert tx["account"]["id"] == str(mpesa)
    assert tx["note"] == "Team lunch"

    net = db.execute(
        text("SELECT COALESCE(SUM(amount_minor), 0) FROM entries WHERE transaction_id = :t"),
        {"t": UUID(tx["id"])},
    ).scalar_one()
    assert net == 0


def test_manual_income_and_transfer(db, user, mpesa, coop):
    salary = _account_id(db, user, "income", "Salary & Income")
    inc = ledger_writes.create_manual_transaction(
        db,
        user,
        kind="income",
        title="DevBoma Retainer",
        amount_minor=5_000_000,
        occurred_at=AT,
        account_id=coop,
        category_id=salary,
    )
    assert inc["kind"] == "income"
    assert inc["amount_minor"] == 5_000_000
    assert inc["category"] == "Salary & Income"
    assert inc["account"]["id"] == str(coop)

    trf = ledger_writes.create_manual_transaction(
        db,
        user,
        kind="transfer",
        title="Move to M-Pesa",
        amount_minor=1_000_000,
        occurred_at=AT,
        account_id=coop,
        to_account_id=mpesa,
    )
    assert trf["kind"] == "transfer"
    assert trf["amount_minor"] == 1_000_000
    assert trf["account"]["id"] == str(coop)
    assert trf["to_account"]["id"] == str(mpesa)


def test_manual_transaction_rejects_invalid_inputs_and_foreign_accounts(db, user, mpesa):
    other = auth.create_user(db, "other@example.com", "Other", "a-different-strong-passphrase-42")
    other_mpesa = chart.provider_account(db, other, "mpesa")
    dining = _account_id(db, user, "expense", "Food & Dining")
    salary = _account_id(db, user, "income", "Salary & Income")

    with pytest.raises(LedgerWriteError, match="Amount"):
        ledger_writes.create_manual_transaction(
            db, user, kind="expense", title="Zero", amount_minor=0, occurred_at=AT, account_id=mpesa
        )

    with pytest.raises(LedgerWriteError, match="expense category"):
        ledger_writes.create_manual_transaction(
            db, user, kind="expense", title="Wrong cat", amount_minor=500, occurred_at=AT,
            account_id=mpesa, category_id=salary,
        )

    with pytest.raises(LedgerWriteError, match="different"):
        ledger_writes.create_manual_transaction(
            db, user, kind="transfer", title="Self", amount_minor=500, occurred_at=AT,
            account_id=mpesa, to_account_id=mpesa,
        )

    with pytest.raises(NotFoundError):
        ledger_writes.create_manual_transaction(
            db, user, kind="expense", title="Stolen", amount_minor=500, occurred_at=AT,
            account_id=other_mpesa, category_id=dining,
        )


def test_recategorise_updates_category_and_writes_audit_log(db, user, mpesa):
    uncat = chart.get_or_create_account(db, user, chart.UNCATEGORISED, "expense")
    transport = _account_id(db, user, "expense", "Transport & Fuel")

    tx = ledger_writes.create_manual_transaction(
        db,
        user,
        kind="expense",
        title="Shell Eldoret",
        amount_minor=200_000,
        fee_minor=1_500,
        occurred_at=AT,
        account_id=mpesa,
        category_id=uncat,
    )
    assert tx["category"] == "Uncategorised"

    updated = ledger_writes.recategorise_transaction(db, user, UUID(tx["id"]), transport)
    assert updated["category"] == "Transport & Fuel"
    assert updated["amount_minor"] == 201_500
    assert updated["fee_minor"] == 1_500

    audit = db.execute(
        text(
            "SELECT old_account_id, new_account_id, changed_by"
            " FROM category_audit_log WHERE user_id = :u"
        ),
        {"u": user},
    ).one()
    assert audit.old_account_id == uncat
    assert audit.new_account_id == transport
    assert audit.changed_by == "user"


def test_update_transaction_meta_updates_title_and_note(db, user, mpesa):
    tx = ledger_writes.create_manual_transaction(
        db, user, kind="expense", title="Old Title", amount_minor=10_000, occurred_at=AT, account_id=mpesa
    )
    updated = ledger_writes.update_transaction_meta(
        db, user, UUID(tx["id"]), title="Naivas Groceries", note="Weekly shop"
    )
    assert updated["title"] == "Naivas Groceries"
    assert updated["note"] == "Weekly shop"


def test_create_and_archive_custom_accounts_and_protect_builtin(db, user):
    custom = ledger_writes.create_account(db, user, name="Coffee & Snacks", kind="expense")
    assert custom["name"] == "Coffee & Snacks"
    assert custom["archived"] is False

    with pytest.raises(LedgerWriteError, match="already exists"):
        ledger_writes.create_account(db, user, name="Coffee & Snacks", kind="expense")

    archived = ledger_writes.archive_account(db, user, UUID(custom["id"]))
    assert archived["archived"] is True

    with pytest.raises(LedgerWriteError, match="archived"):
        ledger_writes.create_manual_transaction(
            db,
            user,
            kind="expense",
            title="Latte",
            amount_minor=35_000,
            occurred_at=AT,
            account_id=chart.provider_account(db, user, "mpesa"),
            category_id=UUID(custom["id"]),
        )

    fees = chart.get_or_create_account(db, user, chart.FEES, "expense")
    with pytest.raises(LedgerWriteError, match="built-in"):
        ledger_writes.archive_account(db, user, fees)


def test_delete_user_account_wipes_user_data_completely(db, user, mpesa):
    ledger_writes.create_manual_transaction(
        db, user, kind="expense", title="Test", amount_minor=1_000, occurred_at=AT, account_id=mpesa
    )
    ledger_writes.delete_user_account(db, user)

    assert db.execute(text("SELECT count(*) FROM users WHERE id = :u"), {"u": user}).scalar_one() == 0
    assert db.execute(text("SELECT count(*) FROM entries WHERE user_id = :u"), {"u": user}).scalar_one() == 0