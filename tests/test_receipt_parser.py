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

def test_total_vat_and_cash_lines_do_not_become_the_total() -> None:
    sample = """
    NAIVAS SUPERMARKET
    WESTLANDS BRANCH
    05/12/2026 14:32
    MILK 500ML        2 x 65.00     130.00
    BREAD                            70.00
    SUBTOTAL                        200.00
    TOTAL                         1,450.00
    TOTAL VAT                       200.00
    CASH                          2,000.00
    CHANGE                          550.00
    """
    parsed = parse_receipt_payload(raw_text=sample)
    assert parsed.merchant == "Naivas Supermarket"
    assert parsed.total_minor == 145000
    assert parsed.vat_minor == 20000
    assert parsed.occurred_on == "2026-12-05"


def test_total_without_cents_and_a_month_name_date() -> None:
    parsed = parse_receipt_payload(raw_text="Java House\n3 Dec 2026\nTotal KES 1,250\nThank you")
    assert parsed.total_minor == 125000
    assert parsed.occurred_on == "2026-12-03"


def test_no_date_stays_unknown_rather_than_today() -> None:
    assert parse_receipt_payload(raw_text="SHOP\nTOTAL 100.00").occurred_on is None


def test_without_a_total_line_cash_tendered_is_ignored() -> None:
    parsed = parse_receipt_payload(raw_text="KIOSK\nSUGAR 1KG 180.00\nCASH 500.00\nCHANGE 320.00")
    assert parsed.total_minor == 18000


def test_the_receipt_endpoint_returns_json(monkeypatch) -> None:
    """It used to return the dataclass itself, which FastAPI refused with a 500 every time."""
    import uuid

    from fastapi.testclient import TestClient

    from app.api import deps
    from app.core.db import get_db
    from app.main import create_app
    from app.services import plans
    from app.services.auth import AuthUser

    monkeypatch.setattr(plans, "require_pro", lambda *_a, **_k: None)
    app = create_app()
    app.dependency_overrides[deps.current_user] = lambda: AuthUser(uuid.uuid4(), "a@example.com", "A")
    app.dependency_overrides[get_db] = lambda: None
    app.dependency_overrides[deps.require_allowed_origin] = lambda: None
    res = TestClient(app).post("/api/import/receipt", json={"raw_text": "SHOP\nTOTAL\n850.00"})
    assert res.status_code == 200, res.text
    assert res.json()["total_minor"] == 85000


def test_a_phone_ocr_read_with_the_total_below_its_label() -> None:
    """Text as ML Kit read a real hardware-shop receipt, noise and all."""
    sample = """SANIRAM HARDWARE WHOLESALERS
ITD
MPESA TILL NO:
835760
Cash Sale
DATE;21 Sep 26
LOCAION: UGANDA ROAD
NAILS 3" 1 KG
5 KGS ) 1/0 00   850 05
Npesa UII OP'I   85y00   0.00
X I6.000   11724
iSUBIOLAL
732.76;
TOTAL
850.00
CU SN:   CU INV:
KRAMW0011202207061005 0110610050000005B071"""
    parsed = parse_receipt_payload(raw_text=sample)
    assert parsed.merchant == "Saniram Hardware Wholesalers"
    assert parsed.total_minor == 85000
    assert parsed.occurred_on == "2026-09-21"


def test_etims_taxable_plus_vat_corrects_a_misread_total() -> None:
    """A real eTIMS receipt as the phone read it: TOTAL became "TOLA" and 0s became 8s."""
    sample = """MARIO AGENCIES LIMITED
P.O BOX 298-30100
1%   25,568.80
TOLA
TAXABLE VAT A   22,034.48
TAX VAT A 16.88%   3,525.52
TOTAL TAX
3,525.52
CASH   25,568.80
DATE:14/89/2828"""
    parsed = parse_receipt_payload(raw_text=sample)
    assert parsed.total_minor == 2556000
    assert parsed.vat_minor == 352552
    assert parsed.occurred_on is None  # 14/89/2828 is not a date
