"""Camarilla H4/L4 breakout paper book (owner rules 2026-12-06).

Why these matter: the paper book is the forward check of a strategy that
failed its backtest (PR #34). It is only a check of THAT strategy if the live
state machine trades exactly the backtest's rules, so the core test drives the
book bar by bar and requires the same trades as research.camarilla_pivots on
thousands of random sessions. The rest pin what the dashboard shows the owner
(entry, stop, target, risk, P&L) and that the book can never be made live.
"""
from __future__ import annotations

import random
from datetime import date

import pandas as pd
import pytest

from research import camarilla_pivots as cp
from strategies import camarilla_breakout as cb

LV = cb.camarilla(24200.0, 24000.0, 24100.0)   # H3 24155 H4 24210 L3 24045 L4 23990


def _book(**kw) -> cb.BreakoutBook:
    return cb.BreakoutBook("NIFTY", "2026-12-07", LV, lot=75, **kw)


def test_the_book_refuses_live():
    with pytest.raises(ValueError, match="paper-only"):
        _book(mode="live")


def test_research_uses_the_same_levels():
    assert cp.camarilla is cb.camarilla and cp.Levels is cb.Levels


# --- the life of one trade ----------------------------------------------------

def test_a_close_above_h4_buys_the_future_on_the_next_price():
    b = _book()
    b.on_bar_close(1100, 24215.0)
    assert b.state == cb.PENDING and b.side == "LONG"
    b.on_price(1100, 24216.0, 24330.0)
    assert b.state == cb.OPEN and b.entry_fut == 24330.0 and b.entry_index == 24216.0
    d = b.to_dict()
    assert d["stop"] == pytest.approx(LV.h3) and d["target"] == pytest.approx(LV.h5)
    assert d["stop_fut"] == pytest.approx(LV.h3 + 114.0)        # basis at entry
    assert d["risk_points"] == pytest.approx(24216.0 - LV.h3)
    assert d["reward_points"] == pytest.approx(LV.h5 - 24216.0)
    assert d["flat_at"] == 1520


def test_stop_and_target_read_the_index_and_fill_on_the_future():
    b = _book()
    b.on_bar_close(1000, 23985.0)
    b.on_price(1000, 23984.0, 24090.0)                          # short
    b.on_price(1010, 24050.0, 24160.0)                          # back above L3
    assert b.state == cb.CLOSED and b.exit_reason == "STOP" and b.exit_fut == 24160.0
    assert b.points() == pytest.approx(24090.0 - 24160.0)
    costs = cb.fut_cost_inr(24090.0, 75, True) + cb.fut_cost_inr(24160.0, 75, False)
    assert b.net_inr() == pytest.approx(-70.0 * 75 - costs)


def test_target_hit():
    b = _book()
    b.on_bar_close(1100, 24215.0)
    b.on_price(1100, 24216.0, 24300.0)
    b.on_price(1200, LV.h5 + 1, 24400.0)
    assert b.exit_reason == "TARGET"


def test_one_trade_a_session():
    b = _book()
    b.on_bar_close(1100, 24215.0)
    b.on_price(1100, 24216.0, 24300.0)
    b.on_price(1105, 24150.0, 24240.0)                          # stopped
    b.on_bar_close(1200, 24250.0)
    b.on_price(1200, 24250.0, 24340.0)
    assert b.state == cb.CLOSED and b.entry_hhmm == 1100


@pytest.mark.parametrize("hhmm,state", [(915, cb.WAITING), (920, cb.PENDING),
                                         (1430, cb.PENDING), (1435, cb.NO_SIGNAL)])
def test_entry_window(hhmm, state):
    b = _book()
    b.on_bar_close(hhmm, 24215.0)
    assert b.state == state


def test_flat_at_15_20():
    b = _book()
    b.on_bar_close(1400, 24215.0)
    b.on_price(1400, 24216.0, 24300.0)
    b.on_time(1515, 24190.0, 24280.0)
    assert b.state == cb.OPEN
    b.on_time(1520, 24190.0, 24280.0)
    assert b.exit_reason == "TIME" and b.exit_hhmm == 1520


def test_a_halted_or_unwatched_signal_is_missed_not_taken_later():
    b = _book()
    b.on_bar_close(1000, 24215.0, can_enter=False)
    assert b.state == cb.MISSED and "halted" in b.note
    b.on_bar_close(1100, 24220.0)
    b.on_price(1100, 24220.0, 24300.0)
    assert b.state == cb.MISSED and b.entry_fut is None
    late = _book()
    late.mark_missed(1000, 24215.0, "runner was not running")
    assert late.state == cb.MISSED and late.note == "runner was not running"


def test_restart_round_trip_keeps_an_open_trade():
    b = _book(fut_symbol="NIFTY26DECFUT")
    b.on_bar_close(1100, 24215.0)
    b.on_price(1100, 24216.0, 24330.0)
    again = cb.BreakoutBook.from_dict(b.to_dict())
    assert again == b and again.state == cb.OPEN


# --- parity with the backtest ---------------------------------------------------

def _hhmm(k: int) -> int:
    m = 9 * 60 + 20 + 5 * k
    return (m // 60) * 100 + m % 60


def _random_day(rng: random.Random) -> pd.DataFrame:
    """75 regular bars of a random walk that crosses the bands often."""
    px, rows = 24100.0 + rng.uniform(-80, 80), []
    vol = rng.choice([8.0, 15.0, 25.0])
    for k in range(75):
        o = px + (rng.gauss(0, vol * 3) if rng.random() < 0.05 else 0.0)   # some gaps
        c = o + rng.gauss(0, vol)
        h = max(o, c) + abs(rng.gauss(0, vol / 2))
        l = min(o, c) - abs(rng.gauss(0, vol / 2))
        rows.append({"hhmm": _hhmm(k), "open": o, "high": h, "low": l, "close": c})
        px = c
    return pd.DataFrame(rows)


def _drive(day: pd.DataFrame, lv: cb.Levels) -> cb.BreakoutBook:
    """Feed the book one price per bar event: the open, the extreme against an
    open position first (so the stop wins a bar that touches both, as in the
    backtest), the other extreme, then the close."""
    b = cb.BreakoutBook("NIFTY", "2025-03-04", lv, lot=75)
    for r in day.itertuples():
        start = cp._start_hhmm(r.hhmm)
        b.on_price(start, r.open, r.open)
        first, second = (r.high, r.low) if b.side == "SHORT" else (r.low, r.high)
        for px in (first, second):
            b.on_price(start, px, px)
        b.on_price(start, r.close, r.close)
        b.on_time(r.hhmm, r.close, r.close)
        b.on_bar_close(r.hhmm, r.close)
    return b


def test_the_book_trades_exactly_the_backtest_rules():
    rng = random.Random(20261206)
    trades = 0
    for _ in range(3000):
        day = _random_day(rng)
        trade, _ = cp.session_trade("B", day, LV)
        book = _drive(day, LV)
        if trade is None:
            assert book.entry_fut is None
            continue
        trades += 1
        assert book.side == trade["side"]
        assert book.entry_hhmm == trade["entry_hhmm"]
        assert book.entry_fut == pytest.approx(trade["entry_px"])      # next bar's open
        assert book.exit_reason == trade["exit_reason"]
        exit_start = book.exit_hhmm if trade["exit_reason"] == "TIME" else cp._start_hhmm(
            trade["exit_hhmm"])
        assert book.exit_hhmm == exit_start
    assert trades > 500          # the walk must actually exercise the rules


def test_parity_fails_when_the_stop_moves_to_h4(monkeypatch):
    """The parity test is only worth something if it fails on a rule change."""
    monkeypatch.setattr(cb.BreakoutBook, "stop", property(
        lambda self: None if self.side is None
        else (self.levels.h4 if self.side == "LONG" else self.levels.l4)))
    with pytest.raises(AssertionError):
        test_the_book_trades_exactly_the_backtest_rules()


def test_parity_fails_when_the_entry_fills_on_the_signal_bar(monkeypatch):
    real = cb.BreakoutBook.on_bar_close

    def fill_now(self, hhmm, index_close, *, can_enter=True):
        real(self, hhmm, index_close, can_enter=can_enter)
        if self.state == cb.PENDING:
            self.on_price(hhmm, index_close, index_close)

    monkeypatch.setattr(cb.BreakoutBook, "on_bar_close", fill_now)
    with pytest.raises(AssertionError):
        test_the_book_trades_exactly_the_backtest_rules()


def test_date_is_iso():
    assert date.fromisoformat(_book().day)


# --- entry limit (owner, 2026-12-24: BANKNIFTY, 0.2%) and corporate actions -------

@pytest.mark.parametrize("side,px,state", [
    ("LONG", 1.0019, cb.OPEN), ("LONG", 1.0021, cb.SKIPPED),
    ("SHORT", 0.9981, cb.OPEN), ("SHORT", 0.9979, cb.SKIPPED)])
def test_an_entry_beyond_the_limit_is_skipped(side, px, state):
    b = _book(max_entry_slip=0.002)
    price = (LV.h4 if side == "LONG" else LV.l4) * px
    b.on_bar_close(1000, price)
    b.on_price(1000, price, price + 100)
    assert b.side == side and b.state == state
    if state == cb.SKIPPED:
        assert b.entry_fut is None and "limit 0.20%" in b.note
        b.on_bar_close(1100, price)
        b.on_price(1100, LV.c, LV.c)
        assert b.state == cb.SKIPPED            # one signal a day, taken or not


def test_without_a_limit_any_distance_is_entered_as_backtested():
    b = _book()
    b.on_bar_close(1000, LV.h4 * 1.004)
    b.on_price(1000, LV.h4 * 1.004, LV.h4 * 1.008)
    assert b.entry_fut is not None


def test_a_split_is_not_traded_even_when_the_first_quote_is_stale():
    """A 1:1 bonus halves the price, far below L4. At 09:15:00 the LTP can still
    be the old close, so checking the first quote alone would let it through."""
    b = _book()
    b.on_price(915, LV.c, LV.c)                     # stale
    b.on_bar_close(920, LV.c / 2)
    b.on_price(920, LV.c / 2, LV.c / 2)
    assert b.state == cb.SKIPPED and "corporate action" in b.note and b.entry_fut is None
    normal = _book()
    normal.on_bar_close(920, LV.c * 1.05)           # a real gap up is still a signal
    assert normal.state == cb.PENDING


# --- minimum reward/risk (owner: stocks 2026-12-28, indexes 2026-12-30) ---------

@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_an_entry_below_the_minimum_r_is_skipped(side):
    """1R is where the entry is halfway between stop and target."""
    stop, target = (LV.h3, LV.h5) if side == "LONG" else (LV.l3, LV.l5)
    mid, step = (stop + target) / 2, (1 if side == "LONG" else -1)
    for px, state in ((mid - step, cb.OPEN), (mid, cb.OPEN), (mid + step, cb.SKIPPED),
                      (target + 5 * step, cb.SKIPPED)):       # already past the target
        b = _book(min_entry_r=1.0)
        b.on_bar_close(1000, px)
        b.on_price(1000, px, px + 100)
        assert (b.side, b.state) == (side, state), px
        assert (b.entry_fut is None) is (state == cb.SKIPPED)
    assert "minimum 1R" in b.note


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_an_entry_already_past_its_stop_is_skipped(side):
    """A signal can wait for its first price while the spot falls back through the
    stop. With no risk left R is undefined, not unlimited: entering would only pay
    the costs of an instant stop-out and count it towards the paper gate."""
    close, stop, step = ((LV.h4 + 5, LV.h3, 1) if side == "LONG" else (LV.l4 - 5, LV.l3, -1))
    for px in (stop, stop - step):
        b = _book(min_entry_r=1.0)
        b.on_bar_close(1100, close)
        b.on_price(1101, px, px + 100)
        assert (b.side, b.state) == (side, cb.SKIPPED), px
        assert b.entry_fut is None and "past the stop" in b.note
    just_inside = _book(min_entry_r=1.0)
    just_inside.on_bar_close(1100, close)
    just_inside.on_price(1101, stop + step, stop + 100)
    assert just_inside.state == cb.OPEN
    no_minimum = _book()                            # the indexes: as backtested
    no_minimum.on_bar_close(1100, close)
    no_minimum.on_price(1101, stop - step, stop + 100)
    assert no_minimum.exit_reason == "STOP"


def test_measured_at_the_levels_the_rule_would_never_skip():
    """Why the entry price is used: at H4/L4 every session offers over 1.6R."""
    for h, l, c in ((101, 100, 100), (101, 100, 101), (150, 100, 120), (24200, 24000, 24100)):
        lv = cb.camarilla(float(h), float(l), float(c))
        assert (lv.h5 - lv.h4) / (lv.h4 - lv.h3) > 1.6
        assert (lv.l4 - lv.l5) / (lv.l3 - lv.l4) > 1.6


def test_without_a_minimum_a_late_entry_is_taken_as_backtested():
    b = _book()
    b.on_bar_close(1000, LV.h5 - 1)
    b.on_price(1000, LV.h5 - 1, LV.h5 + 99)
    assert b.state == cb.OPEN


# --- Exits rechecked on completed bars ------------------------------------------------

LV_RE = cb.camarilla(24200.0, 24000.0, 24100.0)


def _closed(side, entry=1000, exit_=1520, reason="TIME"):
    lv = LV_RE
    b = cb.BreakoutBook("X", "2026-12-31", lv, lot=10, state=cb.CLOSED, side=side,
                        signal_hhmm=entry, entry_hhmm=entry, exit_hhmm=exit_, exit_reason=reason)
    b.entry_index = lv.h4 if side == "LONG" else lv.l4
    b.entry_fut = b.entry_index + 10
    b.exit_index, b.exit_fut = b.entry_index, b.entry_fut
    return b


def _bar(start, o, h, l):
    from types import SimpleNamespace
    return SimpleNamespace(start=start, hhmm=start + 5, open=o, high=h, low=l)


@pytest.mark.parametrize("side", ["LONG", "SHORT"])
def test_a_missed_touch_fills_at_the_level_or_at_a_worse_open(side):
    """A stop order fills at its level, or lower when the bar opens through it; a
    target fills at its level, never at the bar's best price."""
    s = 1 if side == "LONG" else -1

    def bar(b, start, o, worst, best):
        return _bar(start, o, max(worst, best), min(worst, best))

    b = _closed(side)
    assert b.recheck_exit([bar(b, 1100, b.entry_index, b.stop - s * 9, b.entry_index)])
    assert (b.exit_reason, b.exit_hhmm, b.exit_index) == ("STOP", 1100, pytest.approx(b.stop))
    b = _closed(side)
    assert b.recheck_exit([bar(b, 1100, b.stop - s * 4, b.stop - s * 9, b.stop)])
    assert b.exit_index == pytest.approx(b.stop - s * 4)
    b = _closed(side)
    assert b.recheck_exit([bar(b, 1100, b.entry_index, b.entry_index, b.target + s * 9)])
    assert (b.exit_reason, b.exit_index) == ("TARGET", pytest.approx(b.target))
    b = _closed(side)                                          # both in one bar: the stop
    assert b.recheck_exit([bar(b, 1100, b.entry_index, b.stop - s, b.target + s)])
    assert b.exit_reason == "STOP"


def test_only_bars_wholly_inside_the_trade_count():
    """The bar running at the entry may have made its extremes before the fill: a
    spike to the target seconds earlier is not this trade's win."""
    wild = (LV_RE.h4, LV_RE.h5 + 50, LV_RE.h3 - 50)
    for entry, own in ((1100, 1100), (1102, 1100)):
        b = _closed("LONG", entry=entry, exit_=1302, reason="TARGET")
        assert not b.recheck_exit([_bar(own, *wild), _bar(1300, *wild)])
        assert b.exit_reason == "TARGET" and b.note == "" and b.exit_rechecked is True
        assert b.recheck_exit([_bar(1105, *wild)]) and b.exit_reason == "STOP"
        assert not b.recheck_exit([_bar(1105, *wild)])         # a second run changes nothing


def test_the_recheck_fills_exactly_as_the_backtest_does():
    """Same bar, same answer, in the same order: a bar opening past the target is a
    win even if it then falls to the stop."""
    import random

    from research.adx_breakout import _exit_fill
    rng, seen = random.Random(5), set()
    for _ in range(4000):
        side = rng.choice(["LONG", "SHORT"])
        b = _closed(side)
        o, x, y = (rng.uniform(LV_RE.l5 - 60, LV_RE.h5 + 60) for _ in range(3))
        h, l = max(o, x, y), min(o, x, y)
        want = _exit_fill(1 if side == "LONG" else -1, o, h, l, b.stop, b.target, True)
        changed = b.recheck_exit([_bar(1100, o, h, l)])
        assert changed == (want is not None)
        if want:
            assert (b.exit_reason, b.exit_index) == (want[0], pytest.approx(want[1]))
            seen.add((side, want[0], o == want[1]))
    assert len(seen) == 8                                      # both sides, both exits, gap or not
