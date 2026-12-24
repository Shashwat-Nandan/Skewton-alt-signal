"""The checked-in calendar against NSE circular NSE/FAOP/78112 (2026-12-22).

A missing date trades (or pages) on a closed market; a calendar that runs out
stops every runner, the live one included, as on 2026-11-26."""
from __future__ import annotations

from datetime import date, timedelta

from core.runner_common import (
    HOLIDAYS_PATH,
    holiday_data_problem,
    is_trading_day,
    load_holidays,
)

CIRCULAR_WEEKDAYS = {date(2027, m, d) for m, d in (
    (1, 26), (3, 10), (3, 22), (3, 26), (4, 14), (4, 15), (4, 19), (5, 17), (6, 16), (10, 29))}


def test_2027_closed_weekdays_are_exactly_the_circulars():
    holidays = load_holidays(HOLIDAYS_PATH)
    day, closed = date(2027, 1, 1), set()
    while day.year == 2027:
        if day.weekday() < 5 and not is_trading_day(day, holidays)[0]:
            closed.add(day)
        day += timedelta(days=1)
    assert closed == CIRCULAR_WEEKDAYS


def test_the_runners_can_start_from_now_until_the_next_circular_is_due():
    """No refusal from 2026-12-24 through 2027-11-25; NSE publishes in December."""
    holidays = load_holidays(HOLIDAYS_PATH)
    day = date(2026, 12, 24)
    while day <= date(2027, 11, 25):
        assert holiday_data_problem(holidays, day) is None, day
        day += timedelta(days=1)
