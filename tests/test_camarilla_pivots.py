"""Camarilla pivots research backtest (plan approved 2026-12-05).

What must not go wrong: a level built from the session it trades (look-ahead
that would flatter both variants), a bar-order call that books a fill or a
target the tape cannot prove, more than one trade a session, an entry outside
09:20-14:30, and costs or gates that do not match the pre-registered plan.
"""
from __future__ import annotations

from datetime import date, timedelta

import pandas as pd
import pytest

from research import camarilla_pivots as cp

D0, D1 = date(2025, 3, 3), date(2025, 3, 4)
# H 24200, L 24000, C 24100 -> R 200.
LV = cp.camarilla(24200.0, 24000.0, 24100.0)


def _hhmm(k: int) -> int:
    m = 9 * 60 + 20 + 5 * k
    return (m // 60) * 100 + m % 60


def _day(d: date, rows, fill: float = 24100.0, lot: int = 75) -> pd.DataFrame:
    """A full 75-bar session. ``rows`` maps a bar CLOSE hhmm to (o, h, l, c);
    every other bar is flat at ``fill``."""
    out = []
    for k in range(75):
        t = _hhmm(k)
        o, h, l, c = rows.get(t, (fill, fill, fill, fill))
        out.append({"date": d, "hhmm": t, "open": o, "high": h, "low": l, "close": c,
                    "lot": lot})
    return pd.DataFrame(out)


def _trade(variant, rows, fill=24100.0, lv=LV):
    return cp.session_trade(variant, _day(D1, rows, fill), lv)


def test_levels_match_the_published_formulas_by_hand():
    assert LV.c == 24100.0
    assert LV.h3 == pytest.approx(24155.0) and LV.l3 == pytest.approx(24045.0)
    assert LV.h4 == pytest.approx(24210.0) and LV.l4 == pytest.approx(23990.0)
    # Owner's targets: H5 = H/L * C, L5 mirrors it about C.
    assert LV.h5 == pytest.approx(24200 / 24000 * 24100)
    assert LV.l5 == pytest.approx(24100 - (LV.h5 - 24100))
    # The breakout's target is past its entry band on both sides.
    assert LV.h5 > LV.h4 and LV.l5 < LV.l4


def test_levels_use_only_the_previous_session():
    """Rewriting the traded session's own bars must not move its levels."""
    prev = _day(D0, {930: (24100, 24200, 24000, 24100)})
    today = _day(D1, {})
    levels, skipped = cp.levels_by_date(pd.concat([prev, today]), [D0, D1])
    assert skipped == {} and D0 not in levels
    assert levels[D1] == LV
    wild = _day(D1, {1000: (24100, 30000, 20000, 25000)})
    assert cp.levels_by_date(pd.concat([prev, wild]), [D0, D1])[0][D1] == LV


def test_a_session_after_one_without_bars_is_skipped_not_given_older_levels():
    """2024-11-04 follows the Muhurat session, which has no regular bars:
    levels from 2024-10-31 would be two sessions old."""
    muhurat = date(2025, 3, 3)
    before, after = date(2025, 2, 28), date(2025, 3, 4)
    bars = pd.concat([_day(before, {}), _day(after, {})])
    levels, skipped = cp.levels_by_date(bars, [before, muhurat, after])
    assert list(skipped) == [after] and after not in levels


def test_a_partial_previous_session_gives_no_levels():
    """2025-01-31 lacks its 11:25 bar: that bar could hold the day's high or
    low, so the next session's levels would be guesses."""
    short = _day(D0, {}).query("hhmm != 1130")
    levels, skipped = cp.levels_by_date(pd.concat([short, _day(D1, {})]), [D0, D1])
    assert D1 not in levels and "partial" in skipped[D1]
    no_close = _day(D0, {}).query("hhmm != 1530")
    assert D1 in cp.levels_by_date(pd.concat([no_close, _day(D1, {})]), [D0, D1])[1]


def test_the_session_after_a_known_missing_session_is_skipped():
    """2025-02-01 (Budget-day Saturday) traded but is in neither archive, so
    2025-02-03's real previous session is unknown."""
    fri, mon = date(2025, 1, 31), date(2025, 2, 3)
    levels, skipped = cp.levels_by_date(pd.concat([_day(fri, {}), _day(mon, {})]), [fri, mon])
    assert mon not in levels and "Budget" in skipped[mon]


def test_a_open_filter_needs_the_0915_bar():
    day = _day(D1, {1000: (24150, 24156, 24148, 24152)}).query("hhmm != 920")
    assert cp.session_trade("A", day, LV)[0] is None


def test_close_is_the_last_regular_bar():
    day = _day(D0, {1530: (24100, 24120, 24090, 24111)})
    assert cp.session_hlc(day).loc[D0, "close"] == 24111


# --- A: reversion ---------------------------------------------------------

def test_a_needs_the_open_inside_the_h3_l3_band():
    rows = {920: (24160, 24160, 24160, 24160), 1000: (24150, 24160, 24140, 24150)}
    assert _trade("A", rows)[0] is None


def test_a_short_at_h3_then_target_c():
    rows = {1000: (24150, 24156, 24148, 24152),      # touches H3 24155 from below
            1100: (24120, 24120, 24095, 24100)}      # reaches C 24100
    t, _ = _trade("A", rows)
    assert t["side"] == "SHORT" and t["entry_px"] == pytest.approx(LV.h3)
    assert t["entry_hhmm"] == 955
    assert t["exit_reason"] == "TARGET" and t["exit_px"] == pytest.approx(LV.c)
    assert t["points_gross"] == pytest.approx(LV.h3 - LV.c)


def test_a_entry_bar_through_the_stop_is_a_stop():
    """A bar from below H3 that reaches H4 crossed H3 first: the stop is real."""
    t, _ = _trade("A", {1000: (24150, 24215, 24148, 24200)})
    assert t["exit_reason"] == "STOP" and t["exit_px"] == pytest.approx(LV.h4)
    assert t["exit_hhmm"] == 1000


def test_a_target_is_not_live_on_the_entry_bar():
    """C may have printed before the fill inside that bar; booking it would
    flatter A. The flat session then ends the trade at 15:20."""
    t, _ = _trade("A", {1000: (24140, 24160, 24090, 24150)}, fill=24150.0)
    assert t["exit_reason"] == "TIME" and t["exit_hhmm"] == 1520


def test_a_limit_through_at_the_open_fills_at_the_open():
    rows = {955: (24150, 24152, 24148, 24154), 1000: (24158, 24160, 24150, 24152)}
    t, _ = _trade("A", rows)
    assert t["entry_px"] == 24158 and t["side"] == "SHORT"


def test_a_bar_spanning_both_limits_is_ambiguous_and_not_traded():
    t, ambiguous = _trade("A", {1000: (24100, 24160, 24040, 24100)})
    assert t is None and ambiguous


def test_a_long_at_l3_gap_stop_fills_at_the_worse_open():
    rows = {1000: (24050, 24052, 24044, 24048),      # touches L3 24045 from above
            1005: (23980, 23985, 23970, 23975)}      # opens below L4 23990
    t, _ = _trade("A", rows)
    assert t["side"] == "LONG" and t["exit_reason"] == "STOP"
    assert t["exit_px"] == 23980


# --- B: breakout ----------------------------------------------------------

def test_b_takes_a_breakout_at_any_time_of_day():
    """Owner, 2026-12-05: not only the opening bars."""
    rows = {1300: (24200, 24220, 24200, 24215),       # first close above H4 24210
            1305: (24216, 24218, 24212, 24214)}
    t, _ = _trade("B", rows, fill=24200.0)
    assert t["side"] == "LONG" and t["entry_hhmm"] == 1300 and t["entry_px"] == 24216


def test_b_long_targets_h5():
    rows = {1300: (24200, 24220, 24200, 24215), 1400: (24250, 24310, 24250, 24300)}
    t, _ = _trade("B", rows, fill=24215.0)
    assert t["exit_reason"] == "TARGET" and t["exit_px"] == pytest.approx(LV.h5)


def test_b_short_stops_back_at_l3_and_one_trade_a_session():
    rows = {1000: (24000, 24000, 23980, 23985),       # close below L4 23990
            1030: (23990, 24050, 23985, 24040),       # back to L3 24045: stop
            1100: (23990, 23990, 23900, 23950)}       # a second close below L4
    t, _ = _trade("B", rows, fill=23985.0)
    assert t["side"] == "SHORT" and t["exit_reason"] == "STOP"
    assert t["exit_px"] == pytest.approx(LV.l3) and t["exit_hhmm"] == 1030


def test_b_stop_wins_when_one_bar_touches_stop_and_target():
    rows = {1300: (24200, 24220, 24200, 24215), 1305: (24215, 24310, 24150, 24200)}
    t, _ = _trade("B", rows, fill=24215.0)
    assert t["exit_reason"] == "STOP"


@pytest.mark.parametrize("signal_close,traded", [(1430, True), (1435, False)])
def test_b_entry_window_ends_with_a_fill_bar_starting_14_30(signal_close, traded):
    rows = {signal_close: (24200, 24220, 24200, 24215)}
    t, _ = _trade("B", rows, fill=24200.0)
    assert (t is not None) is traded


def test_first_fill_is_no_earlier_than_09_20():
    """The 09:15 bar's close can signal; the fill is the 09:20 bar."""
    t, _ = _trade("B", {920: (24200, 24220, 24200, 24215)}, fill=24215.0)
    assert t["entry_hhmm"] == 920


# --- costs, summary, gates --------------------------------------------------

def test_costs_use_the_stt_in_force_on_the_date():
    old = cp.cost_points(24000, 100, 75, True, date(2024, 8, 1))
    new = cp.cost_points(24000, 100, 75, True, date(2026, 5, 4))
    assert new - old == pytest.approx(24100 * (0.0005 - 0.000125), rel=1e-6)


def test_one_point_slippage_line_replaces_core_slippage():
    core = cp.cost_points(24000, 0, 75, False, D1)
    one = cp.cost_points(24000, 0, 75, False, D1, slippage_points=1.0)
    assert core - one == pytest.approx(24000 * 0.0002 - 1.0, rel=1e-6)


def test_simulate_refuses_a_session_without_levels():
    with pytest.raises(ValueError, match="no levels"):
        cp.simulate("B", _day(D1, {}), {}, {D1: 100.0}, [D1])


def test_round_trip_cost_is_about_seventeen_points():
    """The plan's stated hurdle at 2025 levels and STT."""
    rows = {1300: (24200, 24220, 24200, 24215)}
    trades, _ = cp.simulate("B", _day(D1, rows, fill=24215.0), {D1: LV}, {D1: 100.0}, [D1])
    assert 14 < trades[0].cost_points < 20


def _summary(nets, trades=None):
    days = [date(2025, 1, 1) + timedelta(days=i) for i in range(len(nets))]
    ts = [cp.Trade("B", "LONG", d, d, 930, 1520, 0, 0, "TIME", n + 10, 10, n, 75)
          for d, n in zip(days, nets)]
    return cp.summarize(ts, days), cp.summarize(ts, days, cp.COST_STRESS)


def test_train_kills_on_too_few_trades_even_when_profitable():
    base, stressed = _summary([50.0, 40.0] * 49 + [50.0])
    verdict, why = cp.train_verdict(base, stressed)
    assert verdict == "KILL" and why == ["99 trades < 100"]


def test_train_kills_when_1_5x_costs_turn_it_negative():
    base, stressed = _summary([4.0, -2.0] * 60)          # +1/trade, costs 10
    assert base["net_points"] > 0 and stressed["net_points"] < 0
    assert cp.train_verdict(base, stressed)[0] == "KILL"


def test_train_passes_a_clean_edge():
    base, stressed = _summary([20.0, -5.0] * 60)
    assert cp.train_verdict(base, stressed) == ("PASS", [])


def test_holdout_needs_forty_trades():
    base, stressed = _summary([20.0] * 39)
    assert cp.holdout_verdict(base, stressed)[0] == "FAIL"
