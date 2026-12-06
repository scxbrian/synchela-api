"""PDF statement parsing: detection, layouts, references and signs.

These parsers previously had no tests, which is how an institution could be advertised in
SUPPORTED_PROVIDERS with no account in the chart of accounts: every import of it failed.
"""

import pytest
from statement_fixtures import equity_statement, write_pdf

from app.parsers.statements import (
    SUPPORTED_PROVIDERS,
    StatementParseError,
    detect_provider,
    parse_statement,
)
from app.services import chart

SIX_COL = ["Tran Date", "Value Date", "Particulars", "Money Out", "Money In", "Balance"]
SIX_COL_X = [60, 140, 220, 470, 560, 650]


def six_col_rows():
    return [
        ["01/03/2026", "01/03/2026", "/CASH/628711977806/CASH DEPOSIT", "0.00", "5,000.00", "5,000.00 Cr"],
        ["03/03/2026", "03/03/2026", "MPESAC2B/0712345678/TRANSFER", "1,000.00", "0.00", "4,000.00 Cr"],
        ["03/03/2026", "03/03/2026", "EXCISE DUTY ON /CASH/628711977806", "12.00", "0.00", "3,988.00 Cr"],
        ["05/03/2026", "05/03/2026", "/POS/NAIVAS SUPERMARKET/CARD", "2,340.00", "0.00", "1,648.00 Cr"],
        ["28/03/2026", "28/03/2026", "CREDIT INTEREST", "0.00", "15.50", "1,663.50 Cr"],
    ]


@pytest.fixture
def equity_pdf():
    return equity_statement(SIX_COL, six_col_rows(), x_positions=SIX_COL_X)


# ---- every advertised provider must be bankable ------------------------------------------
def test_every_supported_provider_has_an_account_in_the_chart():
    """Without this, importing a listed provider dies with KeyError deep in the job."""
    missing = [p["key"] for p in SUPPORTED_PROVIDERS if p["key"] not in chart.PROVIDER_ACCOUNTS]
    assert missing == []


def test_every_supported_provider_resolves_a_display_name():
    for provider in SUPPORTED_PROVIDERS:
        assert chart.provider_name(provider["key"])


# ---- detection ---------------------------------------------------------------------------
def test_equity_is_detected_from_the_page_header(equity_pdf):
    assert detect_provider(equity_pdf) == "equity"


def test_an_unknown_institution_is_refused_clearly():
    pdf = write_pdf([(500, [(60, "Totally Unknown Savings Society")])], None)
    with pytest.raises(StatementParseError, match="auto-detect"):
        detect_provider(pdf)


def test_a_file_that_is_not_a_pdf_is_refused():
    with pytest.raises(StatementParseError, match="Invalid or oversized"):
        parse_statement("equity", b"this is not a pdf")


# ---- the Equity six-column layout --------------------------------------------------------
def test_the_six_column_layout_reads_every_row(equity_pdf):
    parsed = parse_statement("equity", equity_pdf)
    assert parsed.provider_key == "equity"
    assert parsed.account_identifier == "0170123456789"
    assert [(r.kind, r.amount_minor, r.inflow) for r in parsed.rows] == [
        ("income", 500_000, True),
        ("transfer", 100_000, False),
        ("fee", 1_200, False),
        ("expense", 234_000, False),
        ("interest", 1_550, True),
    ]


def test_the_account_number_is_not_mistaken_for_the_holders_phone(equity_pdf):
    """'0170123456789' contains '123456789'; a false phone turns payments into transfers."""
    assert parse_statement("equity", equity_pdf).holder_phones == {"712345678"}


def test_running_balances_are_signed_and_kept(equity_pdf):
    assert [r.balance_minor for r in parse_statement("equity", equity_pdf).rows] == [
        500_000, 400_000, 398_800, 164_800, 166_350,
    ]


def test_an_overdrawn_balance_is_negative():
    """Dr/Cr often lands in its own column; dropping it reads an overdraft as money."""
    columns = [*SIX_COL, "Dr/Cr"]
    positions = [60, 130, 200, 420, 500, 580, 680]
    rows = [
        ["01/03/2026", "01/03/2026", "/CASH/628711977806/DEPOSIT", "0.00", "4,800.00", "4,800.00", "Cr"],
        ["02/03/2026", "02/03/2026", "/POS/RENT PAYMENT/CARD", "6,000.00", "0.00", "1,200.00", "Dr"],
    ]
    parsed = parse_statement("equity", equity_statement(columns, rows, x_positions=positions))
    assert [r.balance_minor for r in parsed.rows] == [480_000, -120_000]


# ---- references --------------------------------------------------------------------------
def test_every_row_gets_its_own_reference(equity_pdf):
    """A charge row quotes the code of the transaction it charges for; both must survive."""
    refs = [r.reference for r in parse_statement("equity", equity_pdf).rows]
    assert len(set(refs)) == len(refs)


def test_a_narration_word_is_never_used_as_a_reference(equity_pdf):
    refs = [r.reference for r in parse_statement("equity", equity_pdf).rows]
    assert "MPESAC2B" not in refs
    assert "0712345678" not in refs  # a phone number is not a reference either


def test_repeated_m_pesa_transfers_all_keep_their_own_reference():
    rows = [
        [f"0{day}/03/2026", f"0{day}/03/2026", "MPESAC2B/0712345678/TRANSFER",
         f"{day}00.00", "0.00", "1,000.00 Cr"]
        for day in (1, 2, 3, 4)
    ]
    parsed = parse_statement("equity", equity_statement(SIX_COL, rows, x_positions=SIX_COL_X))
    assert len(parsed.rows) == 4
    assert len({r.reference for r in parsed.rows}) == 4


def test_the_same_statement_parses_to_the_same_references_twice(equity_pdf):
    """Re-importing a statement must be a no-op, which needs stable references."""
    first = [r.reference for r in parse_statement("equity", equity_pdf).rows]
    second = [r.reference for r in parse_statement("equity", equity_pdf).rows]
    assert first == second


# ---- the single signed Amount layout -----------------------------------------------------
AMOUNT_COL = ["Date", "Value Date", "Transaction Details", "Amount", "Balance"]
AMOUNT_COL_X = [60, 150, 240, 560, 660]


def test_a_single_amount_column_with_dr_cr_markers_is_read():
    rows = [
        ["01/03/2026", "01/03/2026", "CASH DEPOSIT NAIROBI", "5,000.00 Cr", "5,000.00 Cr"],
        ["05/03/2026", "05/03/2026", "NAIVAS SUPERMARKET", "2,340.00 Dr", "2,660.00 Cr"],
    ]
    parsed = parse_statement("equity", equity_statement(AMOUNT_COL, rows, x_positions=AMOUNT_COL_X))
    assert [(r.kind, r.amount_minor, r.inflow) for r in parsed.rows] == [
        ("income", 500_000, True),
        ("expense", 234_000, False),
    ]


def test_an_unsigned_amount_column_takes_its_direction_from_the_balance():
    rows = [
        ["01/03/2026", "01/03/2026", "CASH DEPOSIT NAIROBI", "5,000.00", "5,000.00"],
        ["05/03/2026", "05/03/2026", "NAIVAS SUPERMARKET", "2,340.00", "2,660.00"],
        ["06/03/2026", "06/03/2026", "SALARY MARCH", "1,000.00", "3,660.00"],
    ]
    parsed = parse_statement("equity", equity_statement(AMOUNT_COL, rows, x_positions=AMOUNT_COL_X))
    # The first row has nothing before it to compare against, so it is left out rather than guessed.
    assert [(r.amount_minor, r.inflow) for r in parsed.rows] == [(234_000, False), (100_000, True)]


# ---- dates -------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "written",
    ["01/03/2026", "01-Mar-2026", "01.03.2026", "2026-03-01", "01/03/2026 10:18", "1/3/26"],
)
def test_the_date_formats_equity_actually_prints_are_all_accepted(written):
    rows = [
        [written, written, "CASH DEPOSIT NAIROBI", "0.00", "5,000.00", "5,000.00 Cr"],
        [written, written, "NAIVAS SUPERMARKET LTD", "2,340.00", "0.00", "2,660.00 Cr"],
    ]
    parsed = parse_statement("equity", equity_statement(SIX_COL, rows, x_positions=SIX_COL_X))
    assert {str(r.occurred_at.date()) for r in parsed.rows} == {"2026-03-01"}


# ---- noise -------------------------------------------------------------------------------
def test_totals_and_carried_forward_lines_are_not_transactions():
    rows = [
        *six_col_rows(),
        ["31/03/2026", "31/03/2026", "PAGE TOTAL", "3,352.00", "5,015.50", "1,663.50 Cr"],
        ["31/03/2026", "31/03/2026", "CLOSING BALANCE", "0.00", "0.00", "1,663.50 Cr"],
    ]
    parsed = parse_statement("equity", equity_statement(SIX_COL, rows, x_positions=SIX_COL_X))
    assert len(parsed.rows) == 5


def test_a_statement_with_no_transaction_rows_says_so():
    rows = [
        ["31/03/2026", "31/03/2026", "CLOSING BALANCE", "0.00", "0.00", "1,663.50 Cr"],
        ["31/03/2026", "31/03/2026", "PAGE TOTAL", "0.00", "0.00", "1,663.50 Cr"],
    ]
    with pytest.raises(StatementParseError, match="No Equity Bank transactions"):
        parse_statement("equity", equity_statement(SIX_COL, rows, x_positions=SIX_COL_X))


def test_rows_come_back_in_chronological_order(equity_pdf):
    rows = parse_statement("equity", equity_pdf).rows
    assert [r.occurred_at for r in rows] == sorted(r.occurred_at for r in rows)
