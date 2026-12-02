"""Which days a period view covers, and which days it is compared against.

A half-finished period must not be compared with a whole one: on the 15th, "spent 31,000 vs
36,800 last month" would look like good news only because half of this month has not happened
yet. So for the CURRENT week/month/year the comparison covers the same number of elapsed days
at the start of the previous period.
"""

import calendar
import re
from dataclasses import dataclass
from datetime import date, timedelta

MONTH_PATTERN = r"^20\d{2}-(0[1-9]|1[0-2])$"  # 2000-01 .. 2099-12
DATE_PATTERN = r"^20\d{2}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$"
GRANULARITY_PATTERN = r"^(day|week|month|year|all)$"

_MONTH = re.compile(MONTH_PATTERN)
_DATE = re.compile(DATE_PATTERN)


@dataclass(frozen=True)
class Period:
    start: date
    end: date  # inclusive

    def as_json(self) -> dict[str, str]:
        return {"from": self.start.isoformat(), "to": self.end.isoformat()}


def parse_month(month: str) -> tuple[int, int]:
    if not _MONTH.match(month):
        raise ValueError(f"not a month in YYYY-MM form: {month!r}")
    return int(month[:4]), int(month[5:])


def parse_iso_date(raw: str) -> date:
    if not _DATE.match(raw):
        raise ValueError(f"not a date in YYYY-MM-DD form: {raw!r}")
    y, m, d = raw.split("-")
    return date(int(y), int(m), int(d))


def whole_month(year: int, month: int) -> Period:
    return Period(date(year, month, 1), date(year, month, calendar.monthrange(year, month)[1]))


def periods_for(month: str, today: date) -> tuple[Period, Period]:
    """(the period to summarise, the period to compare it with) for a YYYY-MM month."""
    year, mon = parse_month(month)
    this = whole_month(year, mon)
    previous = whole_month(year - 1, 12) if mon == 1 else whole_month(year, mon - 1)

    if (year, mon) == (today.year, today.month):
        same_days_end = min(previous.start + timedelta(days=today.day - 1), previous.end)
        return Period(this.start, today), Period(previous.start, same_days_end)
    return this, previous


def periods_for_granularity(
    granularity: str,
    anchor: date,
    today: date,
    earliest: date | None = None,
) -> tuple[Period, Period | None]:
    """Return (current_period, comparison_period) for day | week | month | year | all."""
    if granularity == "day":
        prev_day = anchor - timedelta(days=1)
        return Period(anchor, anchor), Period(prev_day, prev_day)

    if granularity == "week":
        # Monday = 0 .. Sunday = 6
        week_start = anchor - timedelta(days=anchor.weekday())
        week_end = week_start + timedelta(days=6)
        prev_start = week_start - timedelta(days=7)
        prev_end = week_start - timedelta(days=1)
        if week_start <= today <= week_end:
            elapsed = (today - week_start).days
            return Period(week_start, today), Period(prev_start, prev_start + timedelta(days=elapsed))
        return Period(week_start, week_end), Period(prev_start, prev_end)

    if granularity == "year":
        year = anchor.year
        this_year = Period(date(year, 1, 1), date(year, 12, 31))
        prev_year = Period(date(year - 1, 1, 1), date(year - 1, 12, 31))
        if year == today.year:
            elapsed = (today - this_year.start).days
            same_end = min(prev_year.start + timedelta(days=elapsed), prev_year.end)
            return Period(this_year.start, today), Period(prev_year.start, same_end)
        return this_year, prev_year

    if granularity == "all":
        start = min(earliest, today) if earliest else today
        return Period(start, today), None

    # Default: "month"
    return periods_for(anchor.strftime("%Y-%m"), today)