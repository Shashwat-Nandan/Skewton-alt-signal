#!/usr/bin/env python3
"""Re-run the pair screen once NSE publishes a file the 19:00 run missed.

NSE often publishes the F&O bhavcopy after 19:00 IST (19:05-20:35 on the late
evenings checked in December 2026; about half of evenings from mid-November).
The 19:00 screen then builds the live pair list without that session. Before a
long weekend that left the list 5 days old on 2026-12-29: the live runner
refused it, crash-looped, and the latch set HALT_ALL.

``screen-pairs-retry.timer`` runs this in the evening and before the open. It
does nothing when the latest session's NSE file has already been screened, so
an evening when NSE is on time costs nothing. If the file is still missing on
the morning run it exits 1, so the owner is alerted before the open. A run
caught up between 08:15 and 18:00 on a trading day rewrites nothing, but exits 1
if the list is behind.

    python -m scripts.retry_pair_screen --screen /path/to/screen_script.sh
"""
from __future__ import annotations

import argparse
import json
import logging
import subprocess
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import requests  # noqa: E402

from market_data import fetch_bhavcopy as fb  # noqa: E402

log = logging.getLogger("retry_pair_screen")

# The screen's last output: written after the bhavcopy refresh, so a list newer
# than the session's file was built from it.
SCREENED = Path("pair_candidates_persistent.csv")
PUBLISHED_FROM = time(18, 0)    # the screen scripts leave today out before this
# The screen unit may take 45 minutes and the runners read the lists from 09:05.
# A catch-up run after a reboot must not rewrite them under a live book.
LAST_START = time(8, 15)
# Re-runs of the screen on one NSE file. A screen that finds nothing it can judge
# fails and leaves the old list, so the list's age alone would repeat it, and its
# alert, at every run. The second covers a one-off failure.
TRIES = Path("pair_screen_retry.json")
MAX_TRIES = 2


def latest_session(now: datetime, holidays: set) -> date:
    """The latest session whose file could be out at ``now`` (IST)."""
    d = now.date() if now.time() >= PUBLISHED_FROM else now.date() - timedelta(days=1)
    while d.weekday() >= 5 or d in holidays:
        d -= timedelta(days=1)
    return d


def nse_file(day: date) -> Path | None:
    """The cached NSE file for ``day``; None if missing or a broker fallback."""
    base = fb.RAW_DIR / f"bhavcopy_fo_{day:%Y%m%d}.parquet"
    if fb.has_fallback_marker(base):
        return None
    return next((p for p in (base, base.with_suffix(".csv")) if p.exists()), None)


def screened(got: Path | None) -> bool:
    """Whether the live pair list was built after NSE file ``got`` arrived."""
    listed = fb.CACHE_DIR / SCREENED
    return (got is not None and listed.exists()
            and listed.stat().st_mtime >= got.stat().st_mtime)


def tries_on(got: Path) -> int:
    """Re-runs already started on this very file (a newer download counts anew)."""
    try:
        seen = json.loads((fb.CACHE_DIR / TRIES).read_text())
        return int(seen["tries"]) if seen["file"] == _key(got) else 0
    except (OSError, ValueError, KeyError, TypeError):
        return 0


def _key(got: Path) -> str:
    return f"{got.name}@{got.stat().st_mtime_ns}"


def run(now: datetime, screen: str) -> int:
    holidays = fb.load_holidays()
    trading_today = now.weekday() < 5 and now.date() not in holidays
    day = latest_session(now, holidays)
    if trading_today and LAST_START <= now.time() < PUBLISHED_FROM:
        if screened(nse_file(day)):
            log.info("%s is already screened: nothing to do", day)
            return 0
        log.error("The live pair list was built without %s. %s is too close to, or in, "
                  "market hours to rewrite it: nothing done", day, now.strftime("%H:%M"))
        return 1

    if nse_file(day) is None:
        log.info("NSE file for %s not cached yet: trying again", day)
        fb._download_bhavcopy(datetime.combine(day, time()), requests.Session())
    got = nse_file(day)
    if got is None:
        if now.time() < PUBLISHED_FROM:
            log.error("NSE file for %s is still missing this morning: the live pair list "
                      "leaves that session out", day)
            return 1
        log.warning("NSE file for %s is not out yet: left to the next retry", day)
        return 0

    if screened(got):
        log.info("%s is already screened: nothing to do", day)
        return 0
    tries = tries_on(got)
    if tries >= MAX_TRIES:
        log.warning("The screen already failed %d times on the NSE file for %s: not run again. "
                    "The live pair list leaves that session out", tries, day)
        return 0
    (fb.CACHE_DIR / TRIES).write_text(json.dumps({"file": _key(got), "tries": tries + 1}))
    log.info("NSE file for %s is in and not screened: running %s", day, screen)
    return subprocess.run([screen]).returncode


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--screen", required=True, help="the script screen-pairs.service runs")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-8s %(message)s")
    return run(datetime.now(fb.IST).replace(tzinfo=None), args.screen)


if __name__ == "__main__":
    sys.exit(main())
