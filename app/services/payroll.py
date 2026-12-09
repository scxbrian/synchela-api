"""Kenya 2026 statutory payroll & net-pay calculator (integer minor units / cents)."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.orm import Session


def _round_minor(val: Decimal) -> int:
    return int(val.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


@dataclass(frozen=True)
class PayrollBreakdown:
    gross_minor: int
    nssf_minor: int
    shif_minor: int
    housing_levy_minor: int
    taxable_pay_minor: int
    paye_before_relief_minor: int
    personal_relief_minor: int
    insurance_relief_minor: int
    paye_minor: int
    statutory_deductions_minor: int
    sacco_minor: int
    loan_minor: int
    other_deductions_minor: int
    voluntary_deductions_minor: int
    total_deductions_minor: int
    net_pay_minor: int
    effective_tax_rate_pct: float
    working_days_per_month: int
    hours_per_day: float
    daily_net_minor: int
    hourly_net_minor: int

    def as_dict(self) -> dict:
        return {
            "has_payroll": self.gross_minor > 0,
            "gross_minor": self.gross_minor,
            "nssf_minor": self.nssf_minor,
            "shif_minor": self.shif_minor,
            "housing_levy_minor": self.housing_levy_minor,
            "taxable_pay_minor": self.taxable_pay_minor,
            "paye_before_relief_minor": self.paye_before_relief_minor,
            "personal_relief_minor": self.personal_relief_minor,
            "insurance_relief_minor": self.insurance_relief_minor,
            "paye_minor": self.paye_minor,
            "statutory_deductions_minor": self.statutory_deductions_minor,
            "sacco_minor": self.sacco_minor,
            "loan_minor": self.loan_minor,
            "other_deductions_minor": self.other_deductions_minor,
            "voluntary_deductions_minor": self.voluntary_deductions_minor,
            "total_deductions_minor": self.total_deductions_minor,
            "net_pay_minor": self.net_pay_minor,
            "effective_tax_rate_pct": self.effective_tax_rate_pct,
            "working_days_per_month": self.working_days_per_month,
            "hours_per_day": self.hours_per_day,
            "daily_net_minor": self.daily_net_minor,
            "hourly_net_minor": self.hourly_net_minor,
        }


def calculate_kenya_payroll(
    gross_minor: int,
    *,
    sacco_minor: int = 0,
    loan_minor: int = 0,
    other_deductions_minor: int = 0,
    working_days_per_month: int = 22,
    hours_per_day: float = 8.0,
) -> PayrollBreakdown:
    gross = max(0, int(gross_minor))
    sacco = max(0, int(sacco_minor))
    loan = max(0, int(loan_minor))
    other = max(0, int(other_deductions_minor))
    days = max(1, min(31, int(working_days_per_month or 22)))
    hours = float(hours_per_day) if hours_per_day and float(hours_per_day) > 0 else 8.0

    if gross == 0:
        return PayrollBreakdown(
            gross_minor=0,
            nssf_minor=0,
            shif_minor=0,
            housing_levy_minor=0,
            taxable_pay_minor=0,
            paye_before_relief_minor=0,
            personal_relief_minor=0,
            insurance_relief_minor=0,
            paye_minor=0,
            statutory_deductions_minor=0,
            sacco_minor=sacco,
            loan_minor=loan,
            other_deductions_minor=other,
            voluntary_deductions_minor=sacco + loan + other,
            total_deductions_minor=sacco + loan + other,
            net_pay_minor=0,
            effective_tax_rate_pct=0.0,
            working_days_per_month=days,
            hours_per_day=hours,
            daily_net_minor=0,
            hourly_net_minor=0,
        )

    # 1. NSSF (Phase 4 - Feb 2026: 6% up to Upper Earning Limit of KES 108,000 => max KES 6,480)
    nssf_cap_minor = 10_800_000  # KES 108,000.00
    pensionable = min(gross, nssf_cap_minor)
    nssf = _round_minor(Decimal(pensionable) * Decimal("0.06"))

    # 2. SHIF (2.75% of gross, minimum KES 300.00)
    shif_raw = _round_minor(Decimal(gross) * Decimal("0.0275"))
    shif = max(30_000, shif_raw)

    # 3. Affordable Housing Levy (1.5% of gross)
    housing_levy = _round_minor(Decimal(gross) * Decimal("0.015"))

    # 4. Taxable Income (NSSF, SHIF, and Housing Levy are tax-deductible)
    taxable = max(0, gross - nssf - shif - housing_levy)

    # 5. Progressive Monthly PAYE Bands (in minor units / cents)
    # Band 1: First KES 24,000 (2,400,000) @ 10%
    # Band 2: Next KES 8,333 (833,300) @ 25%
    # Band 3: Next KES 467,667 (46,766,700) @ 30%
    # Band 4: Next KES 300,000 (30,000,000) @ 32.5%
    # Band 5: Above KES 800,000 (80,000,000) @ 35%
    bands: list[tuple[int, Decimal]] = [
        (2_400_000, Decimal("0.10")),
        (833_300, Decimal("0.25")),
        (46_766_700, Decimal("0.30")),
        (30_000_000, Decimal("0.325")),
        (10**15, Decimal("0.35")),
    ]
    rem = taxable
    gross_tax_dec = Decimal("0")
    for width, rate in bands:
        if rem <= 0:
            break
        chunk = min(rem, width)
        gross_tax_dec += Decimal(chunk) * rate
        rem -= chunk

    paye_before_relief = _round_minor(gross_tax_dec)

    # 6. Reliefs: Personal Relief KES 2,400 + SHIF Insurance Relief (15% of SHIF, capped at KES 5,000)
    personal_relief = 240_000
    insurance_relief = min(500_000, _round_minor(Decimal(shif) * Decimal("0.15")))
    paye = max(0, paye_before_relief - personal_relief - insurance_relief)

    statutory = nssf + shif + housing_levy + paye
    voluntary = sacco + loan + other
    total_deductions = statutory + voluntary
    net_pay = max(0, gross - total_deductions)

    effective_rate = round((total_deductions / gross) * 100, 1) if gross > 0 else 0.0
    daily_net = _round_minor(Decimal(net_pay) / Decimal(days))
    total_hours = Decimal(days) * Decimal(str(hours))
    hourly_net = _round_minor(Decimal(net_pay) / total_hours) if total_hours > 0 else 0

    return PayrollBreakdown(
        gross_minor=gross,
        nssf_minor=nssf,
        shif_minor=shif,
        housing_levy_minor=housing_levy,
        taxable_pay_minor=taxable,
        paye_before_relief_minor=paye_before_relief,
        personal_relief_minor=personal_relief,
        insurance_relief_minor=insurance_relief,
        paye_minor=paye,
        statutory_deductions_minor=statutory,
        sacco_minor=sacco,
        loan_minor=loan,
        other_deductions_minor=other,
        voluntary_deductions_minor=voluntary,
        total_deductions_minor=total_deductions,
        net_pay_minor=net_pay,
        effective_tax_rate_pct=effective_rate,
        working_days_per_month=days,
        hours_per_day=hours,
        daily_net_minor=daily_net,
        hourly_net_minor=hourly_net,
    )


def get_user_payroll(db: Session, user_id: UUID) -> dict:
    row = (
        db.execute(
            text(
                """
                SELECT
                    gross_minor,
                    sacco_minor,
                    loan_minor,
                    other_deductions_minor,
                    working_days_per_month,
                    hours_per_day
                FROM payroll_profiles
                WHERE user_id = :user_id
                """
            ),
            {"user_id": str(user_id)},
        )
        .mappings()
        .first()
    )
    if not row:
        return calculate_kenya_payroll(0).as_dict()

    return calculate_kenya_payroll(
        int(row["gross_minor"] or 0),
        sacco_minor=int(row["sacco_minor"] or 0),
        loan_minor=int(row["loan_minor"] or 0),
        other_deductions_minor=int(row["other_deductions_minor"] or 0),
        working_days_per_month=int(row["working_days_per_month"] or 22),
        hours_per_day=float(row["hours_per_day"] or 8.0),
    ).as_dict()
