"""Did MA momentum agree with each Camarilla paper signal? A label, never a rule.

Owner, 2026-12-28: record it next to the paper trades for the review. On the
train backtest it was the best filter tried and still lost after costs, so
nothing here may decide a trade: it runs after the day's books are saved and
writes only its own file, ``camarilla_paper_ma_labels.json``.

The rule is NIFTY's frozen ``strategies.ma_momentum`` one: SMA(34) against
SMA(53) of 5-minute spot closes up to the signal bar, with its buffer as a share
of price so that it means the same for a stock.

The camarilla runner calls it at the end of the day. By hand, for any signal
still without a label (cached broker session, read-only):

    .venv/bin/python -m runners.label_camarilla_ma
"""
from __future__ import annotations

import json
import logging
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from core.runner_common import HOLIDAYS_PATH, durable_write_text, load_holidays
from runners.run_paper_camarilla import (
    CONFIG_PATH,
    INDEX_SPOT,
    LAST_CLOSE,
    LEDGER_PATH,
    PRE_OPEN,
    bar_closes,
    previous_session,
    regular_bars,
)
from strategies.ma_momentum import FROZEN_PARAMS

LABELS_NAME = "camarilla_paper_ma_labels.json"     # next to the ledger
SHORT, LONG = FROZEN_PARAMS["NIFTY"]["short"], FROZEN_PARAMS["NIFTY"]["long"]
# NIFTY spot at the 2026-07-15 refit that froze the 61.4-point buffer: 0.255%.
BUFFER = FROZEN_PARAMS["NIFTY"]["offset"] / 24078.5
AGREES, NEUTRAL, AGAINST = "agrees", "neutral", "against"
PASSES, PASS_WAIT_S = 2, 10


def closes_to_signal(bars: pd.DataFrame, day: date, prev: date,
                     signal_hhmm: int) -> Optional[np.ndarray]:
    """The LONG spot closes ending at the signal bar, or None if any is missing:
    an average over a hole would be a label for some other window."""
    want = ([(prev, t) for t in bar_closes(PRE_OPEN, LAST_CLOSE)]
            + [(day, t) for t in bar_closes(PRE_OPEN, signal_hhmm)])[-LONG:]
    have = {(r.date, r.hhmm): r.close for r in bars.itertuples()}
    got = [have.get(k) for k in want]
    if len(got) < LONG or any(v is None or not np.isfinite(v) for v in got):
        return None
    return np.array(got, dtype=float)


def label(closes: np.ndarray, side: str) -> dict:
    """The label, and the gap between the averages in the trade's direction as a
    share of price (above +BUFFER agrees, below -BUFFER is against)."""
    gap = (closes[-SHORT:].mean() - closes.mean()) / closes[-1] * (1 if side == "LONG" else -1)
    return {"ma": AGREES if gap > BUFFER else AGAINST if gap < -BUFFER else NEUTRAL,
            "gap": round(float(gap), 6)}


def read_signals(path: Path) -> List[dict]:
    """The ledger's books that had a signal, the last line per id."""
    rows: Dict[str, dict] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            try:
                row = json.loads(line)
                rows[row["id"]] = row
            except (ValueError, KeyError, TypeError):
                continue                    # the dashboard counts and shows bad lines
    return [r for r in rows.values() if r.get("side") and r.get("signal_hhmm")]


def label_ledger(client, spot_tokens: Dict[str, int], holidays, log: logging.Logger,
                 ledger: Path, sleep: Callable[[float], None]) -> int:
    """Label every signal in ``ledger`` without one; returns how many are still without."""
    from market_data.fetch_index_5min import candles_to_frame
    out = ledger.with_name(LABELS_NAME)
    # Unreadable labels raise: starting over would silently drop them.
    labels = json.loads(out.read_text()) if out.exists() else {}
    todo: Dict[str, List[dict]] = {}
    for r in read_signals(ledger):
        if r["id"] not in labels:
            todo.setdefault(r["underlying"], []).append(r)
    done = 0
    for attempt in range(PASSES):
        if attempt and todo:
            sleep(PASS_WAIT_S)
        for u in list(todo):
            if u not in spot_tokens:
                continue
            days = {r["id"]: date.fromisoformat(r["day"]) for r in todo[u]}
            prevs = {i: previous_session(d, holidays) for i, d in days.items()}
            try:
                bars = regular_bars(candles_to_frame(client.historical_data(
                    spot_tokens[u], min(prevs.values()) - timedelta(days=1),
                    max(days.values()), "5minute") or []))
            except Exception as e:
                log.warning("MA label: %s history failed: %s: %s", u, type(e).__name__, e)
                continue
            left = []
            for r in todo[u]:
                c = closes_to_signal(bars, days[r["id"]], prevs[r["id"]], int(r["signal_hhmm"]))
                if c is None:
                    left.append(r)
                else:
                    labels[r["id"]] = label(c, r["side"])
                    done += 1
            if left:
                todo[u] = left
            else:
                del todo[u]
    if done:
        durable_write_text(out, json.dumps(labels, indent=1, sort_keys=True))
    missing = sorted(r["id"] for rows in todo.values() for r in rows)
    log.info("MA label: %d signal(s) labelled, %d without", done, len(missing))
    if missing:
        log.warning("MA label: no complete history for %s; retried at the next run", missing)
    return len(missing)


def main() -> int:
    from dotenv import load_dotenv

    from core.broker import get_market_client
    from core.broker_throttle import BrokerRateLimiter, throttle_broker
    from runners.run_paper_camarilla import HERE, resolve_contracts
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-8s %(message)s")
    log = logging.getLogger("label_camarilla_ma")
    load_dotenv(HERE / ".env")
    names = sorted({r["underlying"] for r in read_signals(LEDGER_PATH)},
                   key=lambda u: (u not in INDEX_SPOT, u))
    client = throttle_broker(get_market_client(CONFIG_PATH, cached_only=True),
                             BrokerRateLimiter(rate_per_sec=1.0, burst=2))
    contracts, problems = resolve_contracts(client.instruments("NSE"), client.instruments("NFO"),
                                            names, datetime.now().date())
    for u, e in problems.items():
        log.error("%s: %s", u, e)
    missing = label_ledger(client, {u: c["spot_token"] for u, c in contracts.items()},
                           load_holidays(HOLIDAYS_PATH), log, LEDGER_PATH, time.sleep)
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
