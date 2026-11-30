from app.services.receipt_parser import parse_receipt_payload


def test_parse_kra_qr_and_invoice() -> None:
    parsed = parse_receipt_payload(
        qr_text="https://etims.kra.go.ke/common/link/etims/receipt/index?cuin=0171505130000002846"
    )
    assert parsed.qr_url is not None
    assert parsed.invoice_number == "0171505130000002846"


def test_parse_fiscal_receipt_lines() -> None:
    sample = """
    MARIO AGENCIES LIMITED
    P.O. BOX 1234-00100 NAIROBI
    PIN: P051234567X
    DATE: 14/09/2026
    CU INVOICE NO: 0171505130000002846
    VAT AMOUNT: 3,525.52
    TOTAL: 25,560.00
    """
    parsed = parse_receipt_payload(raw_text=sample)
    assert parsed.merchant == "Mario Agencies Limited"
    assert parsed.occurred_on == "2026-09-14"
    assert parsed.invoice_number == "0171505130000002846"
    assert parsed.vat_minor == 352552
    assert parsed.total_minor == 2556000