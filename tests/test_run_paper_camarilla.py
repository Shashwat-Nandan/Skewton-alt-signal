"""Camarilla paper runner. What must not happen: levels from the wrong session
or a partial one, a late runner entering a signal it did not see, a stop missed
while the runner was down, one stale price acting on a book, a second ledger
line for the same finished trade, or any path to a live mode or a fresh login."""
from __future__ import annotations

import json
from datetime import date

import pandas as pd
import pytest

from runners import run_paper_camarilla as rp
from strategies import camarilla_breakout as cb

TODAY, PREV = date(2026, 12, 7), date(2026, 12, 4)    # Monday, previous Friday
LV = cb.camarilla(24200.0, 24000.0, 24100.0)


def _hhmm(start: int) -> int:
    return rp.add_minutes(start, 5)


def _bars(d: date, rows=None, fill=24100.0, drop=()) -> pd.DataFrame:
    """Regular bars for one day; ``rows`` maps a bar START to (o, h, l, c)."""
    rows = rows or {}
    out = []
    start = 915
    while start <= 1525:
        if start not in drop:
            o, h, l, c = rows.get(start, (fill, fill, fill, fill))
            out.append({"date": d, "start": start, "hhmm": _hhmm(start),
                        "open": o, "high": h, "low": l, "close": c})
        start = rp.add_minutes(start, 5)
    return pd.DataFrame(out)


def test_previous_session_skips_weekends_and_holidays():
    assert rp.previous_session(TODAY, set()) == PREV
    assert rp.previous_session(TODAY, {PREV}) == date(2026, 12, 3)


def test_levels_are_the_backtests_high_low_and_15_25_close():
    bars = pd.concat([_bars(PREV, {1000: (24100, 24200, 24100, 24150),
                                   1100: (24100, 24100, 24000, 24050),
                                   1525: (24100, 24110, 24090, 24100)}),
                      _bars(TODAY, {915: (24300, 24400, 23000, 24300)})])
    lv, n = rp.session_levels(bars, PREV)
    assert lv == LV and n == 75          # today's wild bar does not leak in


def test_no_15_25_bar_means_no_levels_not_a_guess():
    with pytest.raises(RuntimeError, match="15:25"):
        rp.session_levels(_bars(PREV, drop={1525}), PREV)
    with pytest.raises(RuntimeError, match="no 5-minute bars"):
        rp.session_levels(_bars(TODAY), PREV)


def test_regular_bars_drop_the_closing_print_and_keep_close_times():
    ts = pd.to_datetime(["2026-12-04 09:15", "2026-12-04 15:25", "2026-12-04 15:30"]
                        ).tz_localize("Asia/Kolkata")
    candles = pd.DataFrame({"ts": ts, "open": 1.0, "high": 1.0, "low": 1.0, "close": 1.0})
    out = rp.regular_bars(candles)
    assert list(out["start"]) == [915, 1525] and list(out["hhmm"]) == [920, 1530]


def test_resolve_contracts_takes_the_front_future_and_names_problems():
    nse = [{"tradingsymbol": "NIFTY 50", "instrument_token": 26000}]
    nfo = [{"name": "NIFTY", "instrument_type": "FUT", "expiry": date(2027, 1, 28),
            "tradingsymbol": "NIFTY27JANFUT", "lot_size": 65},
           {"name": "NIFTY", "instrument_type": "FUT", "expiry": date(2026, 12, 29),
            "tradingsymbol": "NIFTY26DECFUT", "lot_size": 65},
           {"name": "NIFTY", "instrument_type": "FUT", "expiry": date(2026, 11, 25),
            "tradingsymbol": "NIFTY26NOVFUT", "lot_size": 75}]
    got, problems = rp.resolve_contracts(nse, nfo, ["NIFTY", "BANKNIFTY"], TODAY)
    assert got["NIFTY"]["fut_key"] == "NFO:NIFTY26DECFUT" and got["NIFTY"]["lot"] == 65
    assert got["NIFTY"]["spot_key"] == "NSE:NIFTY 50"
    assert "BANKNIFTY" in problems and "BANKNIFTY" not in got


def _book() -> cb.BreakoutBook:
    return cb.BreakoutBook("NIFTY", TODAY.isoformat(), LV, lot=65)


def test_a_boundary_close_arms_and_the_same_poll_fills_on_the_future():
    b = _book()
    rp.step(b, 1100, 1100, 24215.0, 24330.0, can_enter=True)
    assert b.state == cb.OPEN and b.entry_fut == 24330.0 and b.signal_hhmm == 1100


def test_between_boundaries_a_price_beyond_h4_is_not_a_signal():
    b = _book()
    rp.step(b, 1102, None, 24250.0, 24360.0, can_enter=True)
    assert b.state == cb.WAITING


def test_halted_entries_mark_the_signal_missed():
    b = _book()
    rp.step(b, 1100, 1100, 24215.0, 24330.0, can_enter=False)
    assert b.state == cb.MISSED


def test_flat_at_the_15_20_boundary():
    b = _book()
    rp.step(b, 1400, 1400, 24215.0, 24330.0, can_enter=True)
    rp.step(b, 1520, 1520, 24190.0, 24300.0, can_enter=True)
    assert b.exit_reason == "TIME"


def test_a_late_start_marks_an_earlier_signal_missed_never_enters_it():
    b = _book()
    rp.replay(b, _bars(TODAY, {955: (24200, 24215, 24200, 24212)}), 0, 1030)
    assert b.state == cb.MISSED and b.signal_hhmm == 1000
    rp.step(b, 1035, 1035, 24250.0, 24360.0, can_enter=True)
    assert b.entry_fut is None


def test_a_stop_hit_while_the_runner_was_down_is_booked_from_history():
    b = _book()
    rp.step(b, 1000, 1000, 24215.0, 24330.0, can_enter=True)      # basis 115
    rp.replay(b, _bars(TODAY, {1010: (24200, 24205, 24140, 24150)}, fill=24200.0), 1000, 1030)
    assert b.state == cb.CLOSED and b.exit_reason == "STOP"
    assert b.exit_fut == pytest.approx(24140.0 + 115.0) and "reconstructed" in b.note


class _Quotes:
    def __init__(self, prices):
        self.prices = prices

    def quote(self, keys):
        return {k: {"last_price": self.prices[k]} for k in keys if k in self.prices}


CONTRACTS = {"NIFTY": {"spot_key": "NSE:NIFTY 50", "fut_key": "NFO:NIFTY26DECFUT"},
             "BANKNIFTY": {"spot_key": "NSE:NIFTY BANK", "fut_key": "NFO:BANKNIFTY26DECFUT"}}


def test_poll_returns_both_prices_per_underlying():
    q = _Quotes({"NSE:NIFTY 50": 1.0, "NFO:NIFTY26DECFUT": 2.0,
                 "NSE:NIFTY BANK": 3.0, "NFO:BANKNIFTY26DECFUT": 4.0})
    assert rp.poll(q, CONTRACTS) == {"NIFTY": (1.0, 2.0), "BANKNIFTY": (3.0, 4.0)}


def test_one_missing_price_fails_the_whole_poll():
    q = _Quotes({"NSE:NIFTY 50": 1.0, "NFO:NIFTY26DECFUT": 2.0, "NSE:NIFTY BANK": 3.0})
    with pytest.raises(RuntimeError, match="BANKNIFTY26DECFUT"):
        rp.poll(q, CONTRACTS)


def test_the_ledger_records_a_finished_book_once(tmp_path, monkeypatch):
    monkeypatch.setattr(rp, "LEDGER_PATH", tmp_path / "ledger.jsonl")
    b = _book()
    rp.step(b, 1000, 1000, 24215.0, 24330.0, can_enter=True)
    rp.step(b, 1100, 1100, LV.h5 + 1, 24500.0, can_enter=True)
    log = rp.logging.getLogger("t")
    rp.append_ledger(b, log)
    rp.append_ledger(b, log)
    lines = (tmp_path / "ledger.jsonl").read_text().splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["exit_reason"] == "TARGET"


def test_a_restart_turns_a_pending_fill_into_missed(tmp_path, monkeypatch):
    monkeypatch.setattr(rp, "STATE_PATH", tmp_path / "state.json")
    b = _book()
    b.on_bar_close(1000, 24215.0)
    contracts = {"NIFTY": {"spot_key": "s", "fut_key": "f", "expiry": "2026-12-29"}}
    rp.write_state(TODAY, {"NIFTY": b}, contracts, {}, 1000, "running", 15.0, {})
    books, last = rp.load_today_state(TODAY, rp.logging.getLogger("t"))
    assert books["NIFTY"].state == cb.MISSED and last == 1000
    assert rp.load_today_state(date(2026, 12, 8), rp.logging.getLogger("t"))[0] == {}


def test_only_paper_mode_parses():
    with pytest.raises(SystemExit):
        rp.parse_args(["--mode", "live"])


def test_the_runner_never_asks_for_a_trading_login():
    src = (rp.HERE / "runners" / "run_paper_camarilla.py").read_text()
    assert "get_market_client(CONFIG_PATH, cached_only=True)" in src
    assert "get_trading_client" not in src and "place_order" not in src
