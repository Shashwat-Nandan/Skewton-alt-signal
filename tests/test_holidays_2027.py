"""The checked-in calendar against NSE circular NSE/FAOP/78112 (2026-12-22).

A missing date trades (or pages) on a closed market; a calendar that runs out
stops every runner, the live one included, as on 2026-11-26."""
from __future__ import annotations

import os
import subprocess
from datetime import date, timedelta
from pathlib import Path

from core.runner_common import (
    HOLIDAYS_PATH,
    holiday_data_problem,
    is_trading_day,
    load_holidays,
)

CIRCULAR_WEEKDAYS = {date(2027, m, d) for m, d in (
    (1, 26), (3, 10), (3, 22), (3, 26), (4, 14), (4, 15), (4, 19), (5, 17), (6, 16), (10, 29))}


# Closures NSE announces during the year (as 2026-01-15): add them here and to
# holidays.csv together, with the circular's number.
LATER_AMENDMENTS: set = set()


def test_2027_closed_weekdays_are_the_circulars_plus_listed_amendments():
    holidays = load_holidays(HOLIDAYS_PATH)
    day, closed = date(2027, 1, 1), set()
    while day.year == 2027:
        if day.weekday() < 5 and not is_trading_day(day, holidays)[0]:
            closed.add(day)
        day += timedelta(days=1)
    assert closed == CIRCULAR_WEEKDAYS | LATER_AMENDMENTS


def test_the_runners_can_start_from_now_until_the_next_circular_is_due():
    """No refusal from 2026-12-24 through 2027-12-27; the 2026 circular came on
    22 December, so a gate that ran out in November would stop the live runner."""
    holidays = load_holidays(HOLIDAYS_PATH)
    day = date(2026, 12, 24)
    while day <= date(2027, 12, 27):
        assert holiday_data_problem(holidays, day) is None, day
        day += timedelta(days=1)


def test_the_live_watchdog_reads_the_calendar_where_it_lives(tmp_path):
    """It looked in the repo root, found nothing, and would have paged all day on
    every weekday holiday."""
    script = Path(__file__).resolve().parent.parent / "deploy" / "pair-live-watchdog.sh"
    (tmp_path / "market_data").mkdir()
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    fakes = {"date": 'case "$*" in *%H%M*) echo 1100;; *%F*) echo 2027-03-10;; *) echo 0;; esac',
             "curl": f'echo curl >> "{calls}"', "logger": f'echo "logger $*" >> "{calls}"',
             "systemctl": f'echo systemctl >> "{calls}"; exit 3'}
    for name, body in fakes.items():
        (bin_dir / name).write_text(f"#!/bin/sh\n{body}\n")
        (bin_dir / name).chmod(0o755)
    env = {**os.environ, "PATH": f"{bin_dir}:/usr/bin:/bin", "PROJECT_DIR": str(tmp_path),
           "HC_PING_URL_LIVE": "http://127.0.0.1:9/x"}
    (tmp_path / "market_data" / "holidays.csv").write_text("2027-03-10,Id-Ul-Fitr\n")
    subprocess.run(["bash", str(script)], env=env, capture_output=True, timeout=20)
    assert not calls.exists()
    (tmp_path / "market_data" / "holidays.csv").write_text("2027-03-22,Holi\n")
    subprocess.run(["bash", str(script)], env=env, capture_output=True, timeout=20)
    assert calls.exists()                    # an ordinary day is still watched
