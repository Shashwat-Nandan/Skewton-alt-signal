"""MA-momentum label on Camarilla paper signals. The owner will judge from it
whether the filter is worth having, so it must be the ma_momentum rule on the
closes known at the signal and nothing later, and a hole in the history must
leave a signal unlabelled, not mislabelled. It must never touch the ledger or
the result of the trading day."""
from __future__ import annotations

import json
import logging
import random
from datetime import date

import pandas as pd
import pytest

from runners import label_camarilla_ma as lm
from runners import run_paper_camarilla as rp
from strategies.ma_momentum import build_book

DAY, PREV = date(2026, 12, 7), date(2026, 12, 4)      # Monday, previous Friday
LOG = logging.getLogger("t")


def _candles(days, price, drop=()):
    out = []
    for d in days:
        start, i = 915, 0
        while start <= 1525:
            if (d, start) not in drop:
                px = price(d, i)
                out.append({"date": pd.Timestamp(f"{d} {start // 100:02d}:{start % 100:02d}",
                                                 tz="Asia/Kolkata").to_pydatetime(),
                            "open": px, "high": px, "low": px, "close": px, "volume": 0})
            start, i = rp.add_minutes(start, 5), i + 1
    return out


def rising(d, i):
    return 1000.0 + (75 if d == DAY else 0) + i


class Client:
    def __init__(self, candles, fail=0):
        self.candles, self.fail, self.calls = candles, fail, []

    def historical_data(self, token, frm, to, interval):
        self.calls.append((token, frm, to, interval))
        if len(self.calls) <= self.fail:
            raise RuntimeError("503")
        return [c for c in self.candles if frm <= c["date"].date() <= to]


def _ledger(tmp_path, *rows):
    p = tmp_path / "camarilla_paper_ledger.jsonl"
    p.write_text("".join(json.dumps({"id": f"{r['day']}:{r['underlying']}", **r}) + "\n" for r in rows))
    return p


def _sig(side="LONG", hhmm=1100, u="TCS", day=DAY):
    return {"underlying": u, "day": day.isoformat(), "side": side, "signal_hhmm": hhmm}


def _run(client, ledger, tokens=None):
    return lm.label_ledger(client, tokens or {"TCS": 7}, set(), LOG, ledger, lambda s: None)


def _labels(tmp_path):
    p = tmp_path / lm.LABELS_NAME
    return json.loads(p.read_text()) if p.exists() else {}


def test_the_rule_is_ma_momentums_own():
    """Same windows, same comparison: on NIFTY near its refit level the label and
    the strategy's own signal are the same on random paths."""
    rng, seen = random.Random(1), set()
    for _ in range(300):
        drift, px, closes = rng.uniform(-9, 9), 24078.5, []
        for _ in range(lm.LONG):
            closes.append(px)
            px += drift + rng.gauss(0, 8)
        shift = 24078.5 - closes[-1]                 # end at the reference level
        closes = [c + shift for c in closes]
        book = build_book("NIFTY")
        sig = [book._signal_direction(c) for c in closes][-1]
        want = {1: lm.AGREES, 0: lm.NEUTRAL, -1: lm.AGAINST}
        assert lm.label(lm.np.array(closes), "LONG")["ma"] == want[sig]
        assert lm.label(lm.np.array(closes), "SHORT")["ma"] == want[-sig]
        seen.add(sig)
    assert seen == {-1, 0, 1}


def test_only_closes_up_to_the_signal_count(tmp_path):
    """A crash after the signal must not turn "agrees" into anything else."""
    def then_crash(d, i):
        return rising(d, i) if d != DAY or i <= 20 else 1.0     # bar 20 closes at 11:00
    led = _ledger(tmp_path, _sig("LONG", 1100))
    assert _run(Client(_candles([PREV, DAY], then_crash)), led) == 0
    assert _labels(tmp_path)[f"{DAY}:TCS"]["ma"] == lm.AGREES


def test_the_signal_bar_itself_counts():
    bars = rp.regular_bars(pd.DataFrame(_candles([PREV, DAY], rising)).rename(columns={"date": "ts"}))
    c = lm.closes_to_signal(bars, DAY, PREV, 1100)
    assert len(c) == lm.LONG and c[-1] == rising(DAY, 20) and c[0] == rising(PREV, 43)


def test_a_sell_in_a_rising_market_is_against(tmp_path):
    _run(Client(_candles([PREV, DAY], rising)), _ledger(tmp_path, _sig("SHORT")))
    assert _labels(tmp_path)[f"{DAY}:TCS"]["ma"] == lm.AGAINST


@pytest.mark.parametrize("hole", [(PREV, 1500), (DAY, 1000), (DAY, 1055)])
def test_a_hole_in_the_window_leaves_the_signal_unlabelled(tmp_path, hole):
    led = _ledger(tmp_path, _sig())
    assert _run(Client(_candles([PREV, DAY], rising, drop={hole})), led) == 1
    assert _labels(tmp_path) == {}
    assert _run(Client(_candles([PREV, DAY], rising)), led) == 0        # the next run fills it
    assert _labels(tmp_path)[f"{DAY}:TCS"]["ma"] == lm.AGREES


def test_a_failed_call_is_retried_and_a_label_is_never_redone(tmp_path):
    led = _ledger(tmp_path, _sig())
    before = led.read_text()
    c = Client(_candles([PREV, DAY], rising), fail=1)
    assert _run(c, led) == 0 and len(c.calls) == 2
    again = Client([])
    assert _run(again, led) == 0 and again.calls == []
    assert led.read_text() == before


def test_quiet_days_and_sit_outs_are_not_asked_for(tmp_path):
    quiet = {"underlying": "TCS", "day": DAY.isoformat(), "side": None, "signal_hhmm": None}
    c = Client([])
    assert _run(c, _ledger(tmp_path, quiet)) == 0 and c.calls == []
