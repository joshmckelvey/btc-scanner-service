"""Which months to review, based on the ORIGINAL submission date in America/New_York.

Rule: the 5th is the last grace day; the window advances on the 6th.
  Dec 5 submission -> Jul, Aug, Sep, Oct   (Aug-Oct required, Jul optional)
  Dec 6 submission -> Aug, Sep, Oct, Nov   (Sep-Nov required, Aug optional)
"""
from __future__ import annotations

import calendar
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def to_et_date(value) -> date:
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, date):
        return value
    else:
        s = str(value).strip()
        if len(s) == 10:
            return date.fromisoformat(s)
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo is None:  # naive timestamps are treated as Eastern
        dt = dt.replace(tzinfo=ET)
    return dt.astimezone(ET).date()


def add_months(year: int, month: int, k: int) -> tuple[int, int]:
    idx = year * 12 + (month - 1) + k
    return idx // 12, idx % 12 + 1


def month_bounds(ym: tuple[int, int]) -> tuple[date, date]:
    y, m = ym
    return date(y, m, 1), date(y, m, calendar.monthrange(y, m)[1])


def month_label(ym: tuple[int, int]) -> str:
    return calendar.month_name[ym[1]]


def month_label_long(ym: tuple[int, int]) -> str:
    return f"{calendar.month_name[ym[1]]} {ym[0]}"


def review_window(submitted: date, grace_last_day: int = 5) -> dict:
    latest = -2 if submitted.day <= grace_last_day else -1
    months = [add_months(submitted.year, submitted.month, latest - i) for i in (3, 2, 1, 0)]
    start, _ = month_bounds(months[0])
    _, end = month_bounds(months[-1])
    return {
        "months": months,          # oldest -> newest
        "optional": months[0],
        "required": months[1:],
        "start": start,
        "end": end,
    }


def daterange(a: date, b: date):
    d = a
    while d <= b:
        yield d
        d += timedelta(days=1)
