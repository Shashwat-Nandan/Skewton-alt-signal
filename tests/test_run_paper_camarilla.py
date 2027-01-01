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

    def quote(self, keys, *, omit_missing=False):
        assert omit_missing          # else Kotak fails the whole batch
        return {k: {"last_price": self.prices[k]} for k in keys if k in self.prices}


CONTRACTS = {"NIFTY": {"spot_key": "NSE:NIFTY 50", "fut_key": "NFO:NIFTY26DECFUT"},
             "BANKNIFTY": {"spot_key": "NSE:NIFTY BANK", "fut_key": "NFO:BANKNIFTY26DECFUT"}}


def test_poll_returns_both_prices_per_underlying():
    q = _Quotes({"NSE:NIFTY 50": 1.0, "NFO:NIFTY26DECFUT": 2.0,
                 "NSE:NIFTY BANK": 3.0, "NFO:BANKNIFTY26DECFUT": 4.0})
    assert rp.poll(q, CONTRACTS) == {"NIFTY": (1.0, 2.0), "BANKNIFTY": (3.0, 4.0)}


def test_one_missing_price_leaves_that_name_out_and_keeps_the_rest():
    """With 50 stocks one untraded contract must not stall every open trade."""
    q = _Quotes({"NSE:NIFTY 50": 1.0, "NFO:NIFTY26DECFUT": 2.0, "NSE:NIFTY BANK": 3.0})
    assert rp.poll(q, CONTRACTS) == {"NIFTY": (1.0, 2.0)}


def test_no_price_at_all_is_a_failed_poll():
    with pytest.raises(RuntimeError, match="no LTP"):
        rp.poll(_Quotes({}), CONTRACTS)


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
    rp.write_state(TODAY, {"NIFTY": b}, contracts, {}, {"NIFTY": 1000}, "running", 15.0, {})
    books, seen = rp.load_today_state(TODAY, rp.logging.getLogger("t"))
    assert books["NIFTY"].state == cb.MISSED and seen == {"NIFTY": 1000}
    assert rp.load_today_state(date(2026, 12, 8), rp.logging.getLogger("t"))[0] == {}


def test_only_paper_mode_parses():
    with pytest.raises(SystemExit):
        rp.parse_args(["--mode", "live"])


def test_the_runner_never_asks_for_a_trading_login():
    src = (rp.HERE / "runners" / "run_paper_camarilla.py").read_text()
    assert "get_market_client(CONFIG_PATH, cached_only=True)" in src
    assert "get_trading_client" not in src and "place_order" not in src


# --- review fixes (2026-12-06) ---------------------------------------------------

LOG = rp.logging.getLogger("t")


def _at(hhmm: int, sec: int = 2):
    return rp.datetime(2026, 12, 7, hhmm // 100, hhmm % 100, sec)


def test_failed_polls_across_a_signal_never_enter_a_later_close():
    """Quotes down 10:03-10:11: the 10:05 close above H4 is in history, so the
    book records it MISSED and must not go long on the 10:15 close."""
    b = _book()
    seen = rp.advance(b, 1000, _at(1000), 24100.0, 24200.0, True, lambda: None, LOG)
    hist = _bars(TODAY, {1000: (24200, 24215, 24200, 24212)})     # closes 10:05
    seen = rp.advance(b, seen, _at(1015), 24230.0, 24340.0, True, lambda: hist, LOG)
    assert b.state == cb.MISSED and b.signal_hhmm == 1005 and b.entry_fut is None
    assert seen == 1015


def test_unseen_bars_missing_from_history_make_a_waiting_book_missed():
    b = _book()
    seen = rp.advance(b, 1000, _at(1000), 24100.0, 24200.0, True, lambda: None, LOG)
    rp.advance(b, seen, _at(1015), 24230.0, 24340.0, True, lambda: None, LOG)
    assert b.state == cb.MISSED and "first close" in b.note


def test_a_stop_during_failed_polls_is_booked_from_history():
    b = _book()
    seen = rp.advance(b, 955, _at(1000), 24215.0, 24330.0, True, lambda: None, LOG)
    assert b.state == cb.OPEN
    hist = _bars(TODAY, {1000: (24200, 24205, 24140, 24150)}, fill=24200.0)
    rp.advance(b, seen, _at(1015), 24180.0, 24295.0, True, lambda: hist, LOG)
    assert b.exit_reason == "STOP" and b.exit_hhmm == 1000 and "reconstructed" in b.note


def test_a_boundary_polled_late_is_judged_from_history_not_the_stale_price():
    """A restart at 10:04:58 whose first poll lands at 10:06:30: the LTP then is
    not the 10:05 close."""
    b = _book()
    hist = _bars(TODAY, {1000: (24200, 24205, 24195, 24200)})     # 10:05 close inside the band
    seen = rp.advance(b, rp.PRE_OPEN, _at(1006, 30), 24260.0, 24370.0, True, lambda: hist, LOG)
    assert b.state == cb.WAITING and seen == 1005


def test_an_on_time_boundary_is_judged_live():
    b = _book()
    rp.advance(b, 1000, _at(1005, 3), 24215.0, 24330.0, True, lambda: pytest.fail("no fetch"), LOG)
    assert b.state == cb.OPEN and b.entry_fut == 24330.0


def test_settle_day_closes_an_open_book_at_15_20_from_history():
    b = _book()
    rp.step(b, 1400, 1400, 24215.0, 24330.0, can_enter=True)
    w = cb.BreakoutBook("BANKNIFTY", TODAY.isoformat(), LV, lot=30)
    hist = _bars(TODAY, {1515: (24200, 24205, 24195, 24190)}, fill=24200.0)
    rp.settle_day({"NIFTY": b, "BANKNIFTY": w}, {"NIFTY": 1515, "BANKNIFTY": 1515},
                  lambda u: hist, LOG)
    assert b.exit_reason == "TIME" and b.exit_index == 24190.0
    assert w.state == cb.NO_SIGNAL


def _run_main(monkeypatch, tmp_path, restored=None, history_error=False):
    """main() with a fake Kotak client; returns (rc, dry-run payload)."""
    for name in ("STATE_PATH", "LEDGER_PATH", "LOCK_PATH", "DRYRUN_PATH", "SILENT_FAIL_FLAG",
                 "HALT_NEW_SCOPED"):
        monkeypatch.setattr(rp, name, tmp_path / name.lower())
    monkeypatch.setattr(rp, "DATA_CACHE", tmp_path)
    monkeypatch.setattr(rp, "LOG_DIR", tmp_path)
    monkeypatch.setattr(rp, "assert_timezone_ist", lambda log: None)
    monkeypatch.setattr(rp, "assert_disk_space_ok", lambda *a: None)
    monkeypatch.setattr(rp, "require_trading_day", lambda *a, **k: True)
    monkeypatch.setattr(rp, "load_holidays", lambda p: set())
    # The real setup_logging reconfigures the root logger for the whole test run.
    monkeypatch.setattr(rp, "setup_logging", lambda today: rp.logging.getLogger("t"))

    class Client:
        def instruments(self, seg):
            if seg == "NSE":
                return [{"tradingsymbol": "NIFTY 50", "instrument_token": 1}]
            return [{"name": "NIFTY", "instrument_type": "FUT", "expiry": date(2099, 1, 1),
                     "tradingsymbol": "NIFTY99JANFUT", "lot_size": 65}]

        def historical_data(self, *a):
            raise rp.RuntimeError("Kotak 503") if history_error else NotImplementedError

    import core.broker as broker
    monkeypatch.setattr(broker, "get_market_client", lambda *a, **k: Client())
    if restored is not None:
        c = {"NIFTY": {"spot_key": "s", "fut_key": "f", "expiry": "2099-01-01"}}
        rp.write_state(rp.datetime.now().date(), {"NIFTY": restored}, c, {}, {"NIFTY": 1100},
                       "running", 15.0, {})
    before = rp.STATE_PATH.read_text() if rp.STATE_PATH.exists() else None
    rc = rp.main(["--dry-run", "--force", "--underlyings", "NIFTY"])
    assert (rp.STATE_PATH.read_text() if rp.STATE_PATH.exists() else None) == before
    return rc, json.loads(rp.DRYRUN_PATH.read_text())


def test_a_restored_open_trade_survives_a_failed_history_call(monkeypatch, tmp_path):
    b = cb.BreakoutBook("NIFTY", rp.datetime.now().date().isoformat(), LV, lot=65)
    rp.step(b, 1100, 1100, 24215.0, 24330.0, can_enter=True)
    rc, payload = _run_main(monkeypatch, tmp_path, restored=b, history_error=True)
    assert rc == 0 and [r["state"] for r in payload["books"]] == ["OPEN"]
    assert payload["seen"] == {"NIFTY": 1100}


def test_dry_run_never_touches_the_live_state_file(monkeypatch, tmp_path):
    rc, payload = _run_main(monkeypatch, tmp_path, history_error=True)
    assert rc == 1 and payload["status"] == "dry-run" and payload["books"] == []
    assert not rp.STATE_PATH.exists()


def test_a_restart_after_15_30_settles_an_open_trade_from_history(monkeypatch, tmp_path):
    """Quotes failed into the close, the runner exited 1, systemd restarted it
    at 15:45: the open trade must be closed at 15:20 from history and
    reach the ledger, not stay OPEN for good."""
    class At1545(rp.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 7, 15, 45)

    monkeypatch.setattr(rp, "datetime", At1545)
    b = _book()
    rp.step(b, 1400, 1400, 24215.0, 24330.0, can_enter=True)
    candles = [{"date": f"2026-12-07T{r.start // 100:02d}:{r.start % 100:02d}:00+05:30",
                "open": r.open, "high": r.high, "low": r.low, "close": r.close}
               for r in _bars(TODAY, {1515: (24200, 24205, 24185, 24190)}, fill=24200.0
                              ).itertuples()]

    class Client:
        def instruments(self, seg):
            if seg == "NSE":
                return [{"tradingsymbol": "NIFTY 50", "instrument_token": 1}]
            return [{"name": "NIFTY", "instrument_type": "FUT", "expiry": date(2099, 1, 1),
                     "tradingsymbol": "NIFTY99JANFUT", "lot_size": 65}]

        def historical_data(self, token, frm, to, interval):
            return candles

    for name in ("STATE_PATH", "LEDGER_PATH", "LOCK_PATH", "DRYRUN_PATH", "SILENT_FAIL_FLAG",
                 "HALT_NEW_SCOPED"):
        monkeypatch.setattr(rp, name, tmp_path / name.lower())
    monkeypatch.setattr(rp, "LOG_DIR", tmp_path)
    for name in ("assert_timezone_ist", "assert_disk_space_ok"):
        monkeypatch.setattr(rp, name, lambda *a: None)
    monkeypatch.setattr(rp, "require_trading_day", lambda *a, **k: True)
    monkeypatch.setattr(rp, "load_holidays", lambda p: set())
    # The real setup_logging reconfigures the root logger for the whole test run.
    monkeypatch.setattr(rp, "setup_logging", lambda today: rp.logging.getLogger("t"))
    import core.broker as broker
    monkeypatch.setattr(broker, "get_market_client", lambda *a, **k: Client())
    rp.write_state(TODAY, {"NIFTY": b}, {}, {}, {"NIFTY": 1400}, "running", 15.0, {})
    assert rp.main(["--force", "--underlyings", "NIFTY"]) == 0
    row = json.loads(rp.LEDGER_PATH.read_text().splitlines()[-1])
    assert row["state"] == "CLOSED" and row["exit_reason"] == "TIME" and row["exit_index"] == 24190


def test_a_missing_15_20_bar_flattens_at_the_next_close_and_says_so():
    """Kotak's history often lacks the late bars (2026-12-04 had no 15:25 close)."""
    b = _book()
    rp.step(b, 1400, 1400, 24215.0, 24330.0, can_enter=True)
    rp.replay(b, _bars(TODAY, {1520: (24200, 24205, 24185, 24190)}, fill=24200.0,
                       drop={1515}), 1400, 1530)
    assert b.exit_reason == "TIME" and b.exit_hhmm == 1525 and "1520 bar is missing" in b.note


# --- BANKNIFTY entry limit and the NIFTY 50 stocks (2026-12-24) -------------------

def test_only_banknifty_has_an_entry_limit_and_it_is_0_2_percent():
    assert rp.MAX_ENTRY_SLIP == {"BANKNIFTY": 0.002}


def test_nifty50_expands_to_the_official_constituents_once_each():
    got = rp.expand_underlyings("NIFTY,BANKNIFTY,RELIANCE,NIFTY50")
    assert got[:3] == ["NIFTY", "BANKNIFTY", "RELIANCE"]
    assert len(got) == 52 and len(set(got)) == 52


def _named(u, state=cb.WAITING):
    b = cb.BreakoutBook(u, TODAY.isoformat(), LV, lot=1)
    b.state = state
    return b


def test_waiting_stocks_are_quoted_at_boundaries_only():
    """Everything at the close; between closes only what can act on a price.
    52 names every 15 s would eat the quota the live pair runner shares."""
    books = {"NIFTY": _named("NIFTY"), "TCS": _named("TCS"), "INFY": _named("INFY", cb.OPEN),
             "SBIN": _named("SBIN", cb.CLOSED)}
    c = {u: {"u": u} for u in books}
    seen = dict.fromkeys(books, 1000)
    assert set(rp.due(books, seen, c, _at(1005))) == {"NIFTY", "TCS", "INFY"}
    seen = dict.fromkeys(books, 1005)
    assert set(rp.due(books, seen, c, _at(1006))) == {"NIFTY", "INFY"}
    seen["TCS"] = 1000           # its boundary quote failed: ask again
    assert "TCS" in rp.due(books, seen, c, _at(1005, 40))


def test_a_day_without_levels_is_in_the_ledger(tmp_path, monkeypatch):
    """2026-12-09: NIFTY sat out and left no trace."""
    monkeypatch.setattr(rp, "LEDGER_PATH", tmp_path / "l.jsonl")
    rp.append_sat_out("NIFTY", TODAY, "no 15:25 bar", LOG)
    rp.append_sat_out("NIFTY", TODAY, "no 15:25 bar", LOG)
    rows = [json.loads(x) for x in (tmp_path / "l.jsonl").read_text().splitlines()]
    assert len(rows) == 1 and rows[0]["state"] == "NO_LEVELS" and rows[0]["note"] == "no 15:25 bar"


class _Session:
    """A fake broker and clock for one whole session. ``path(u, hhmm)`` is the
    spot price; the future is spot + 10. Quotes fail inside ``outage``."""

    def __init__(self, path, outage=(0, 0)):
        self.path, self.outage = path, outage
        self.t = rp.datetime(2026, 12, 7, 9, 5)
        self.names = ["NIFTY", "BANKNIFTY", "TCS"]
        self.requests = []
        self.dead = set()             # keys the broker answers for without a price
        self.history_s = 0.0          # how long one history call takes
        self.history_fails = lambda name, t: False
        self.volume = lambda u, hhmm: 100
        self.wick = {}                # {(u, bar close): (high, low)} no quote ever shows
        self.lag_s = 0                # how far the history is behind the clock
        self.forming_volume = 1       # of the bar not finished yet
        self.vwap_calls = []

    def sleep(self, seconds):
        self.t += rp.timedelta(seconds=seconds)

    def instruments(self, seg):
        spot = {u: rp.INDEX_SPOT.get(u, u) for u in self.names}
        if seg == "NSE":
            return [{"tradingsymbol": spot[u], "instrument_token": k}
                    for k, u in enumerate(self.names)]
        return [{"name": u, "instrument_type": "FUT", "expiry": date(2026, 12, 29),
                 "tradingsymbol": f"{u}FUT", "lot_size": 10} for u in self.names]

    def quote(self, keys, *, omit_missing=False):
        now = rp.hhmm_of(self.t)
        if self.outage[0] <= now < self.outage[1]:
            raise RuntimeError("Kotak down")
        self.requests.append((now, len(keys)))
        out = {}
        for u in self.names:
            px = self.path(u, now)
            out[f"NSE:{rp.INDEX_SPOT.get(u, u)}"] = {"last_price": px}
            out[f"NFO:{u}FUT"] = {"last_price": px + 10}
        return {k: out.get(k, {"last_price": self.path(k.split(":")[1].removesuffix("FUT"), now)})
                for k in keys if k not in self.dead}

    def historical_data(self, token, frm, to, interval, timeout=60):
        self.sleep(self.history_s)
        if frm == to and rp.hhmm_of(self.t) < 1545:
            self.vwap_calls.append((token, rp.hhmm_of(self.t)))
        if self.history_fails(self.names[token], self.t):
            from core.broker.errors import BrokerNetworkError
            raise BrokerNetworkError("history timed out")
        rows = []
        for d in (PREV, TODAY):
            for b in _bars(d, {1000: (24100, 24200, 24100, 24100),
                               1100: (24100, 24100, 24000, 24100)} if d == PREV else {}
                           ).itertuples():
                if d == TODAY:
                    upto = rp.hhmm_of(self.t - rp.timedelta(seconds=self.lag_s))
                    if b.start > upto:
                        continue            # a bar still forming is listed, as Kotak does
                    px = self.path(self.names[token], b.hhmm)
                    o = h = l = c = px
                    h, l = self.wick.get((self.names[token], b.hhmm), (h, l))
                else:
                    o, h, l, c = b.open, b.high, b.low, b.close
                rows.append({"date": f"{d}T{b.start // 100:02d}:{b.start % 100:02d}:00+05:30",
                             "open": o, "high": h, "low": l, "close": c,
                             "volume": self.volume(self.names[token], b.hhmm)
                             if d == PREV or b.hhmm <= upto else self.forming_volume})
        return rows


def _play(monkeypatch, tmp_path, session, pages=None):
    class Clock(rp.datetime):
        @classmethod
        def now(cls, tz=None):
            t = session.t
            return cls(t.year, t.month, t.day, t.hour, t.minute, t.second, t.microsecond)

    from types import SimpleNamespace

    import core.broker as broker
    import core.broker_throttle as throttle
    for name in ("STATE_PATH", "LEDGER_PATH", "LOCK_PATH", "DRYRUN_PATH", "SILENT_FAIL_FLAG",
                 "HALT_NEW_SCOPED", "HALT_ALL_PATH", "HALT_NEW_ENTRIES_PATH"):
        monkeypatch.setattr(rp, name, tmp_path / name.lower())
    monkeypatch.setattr(rp, "LOG_DIR", tmp_path)
    for name in ("assert_timezone_ist", "assert_disk_space_ok", "install_signal_handlers"):
        monkeypatch.setattr(rp, name, lambda *a: None)
    monkeypatch.setattr(rp, "require_trading_day", lambda *a, **k: True)
    monkeypatch.setattr(rp, "load_holidays", lambda p: set())
    monkeypatch.setattr(rp, "setup_logging", lambda today: LOG)
    monkeypatch.setattr(rp, "datetime", Clock)
    monkeypatch.setattr(rp, "time", SimpleNamespace(sleep=session.sleep))
    monkeypatch.setattr(rp, "sleep_until", lambda t, log: setattr(session, "t", t))
    monkeypatch.setattr(broker, "get_market_client", lambda *a, **k: session)
    monkeypatch.setattr(throttle, "throttle_broker", lambda client, limiter: client)
    monkeypatch.setattr(rp, "alert_operator",
                        lambda log, text: (pages if pages is not None else []).append(text))
    rc = rp.main(["--underlyings", ",".join(session.names)])
    rows = [json.loads(x) for x in rp.LEDGER_PATH.read_text().splitlines()]
    return rc, {r["underlying"]: r for r in rows}, len([r for r in rows
                                                        if not r.get("exit_rechecked")])


def test_a_whole_session_applies_the_limit_to_banknifty_only(monkeypatch, tmp_path):
    """Both indexes break out 0.35% beyond H4 at 10:00. BANKNIFTY is skipped by
    its own limit; NIFTY has none, so only the 1R minimum stops it. TCS never
    signals."""
    def path(u, hhmm):
        return LV.c if u == "TCS" or hhmm < 1000 else 24210.0 * 1.0035

    s = _Session(path)
    rc, books, n = _play(monkeypatch, tmp_path, s)
    assert rc == 0 and n == 3
    assert books["BANKNIFTY"]["state"] == "SKIPPED" and "limit 0.20%" in books["BANKNIFTY"]["note"]
    assert books["NIFTY"]["state"] == "SKIPPED" and "minimum 1R" in books["NIFTY"]["note"]
    assert books["TCS"]["state"] == "NO_SIGNAL"


def test_a_whole_session_needs_1_5r_for_stocks_and_1r_for_indexes(monkeypatch, tmp_path):
    """Owner, 2027-01-01: 1.5R for stocks only. All three break out at the same
    price, 1.25R: the indexes are entered and ride to 15:20, the stock is not."""
    px = LV.h3 + (LV.h5 - LV.h3) / 2.25
    rc, books, _ = _play(monkeypatch, tmp_path,
                         _Session(lambda u, hhmm: LV.c if hhmm < 1000 else px))
    assert rc == 0
    assert books["TCS"]["state"] == "SKIPPED" and "1.25R" in books["TCS"]["note"]
    assert "minimum 1.5R" in books["TCS"]["note"]
    for u in ("NIFTY", "BANKNIFTY"):
        assert books[u]["state"] == "CLOSED" and books[u]["entry_hhmm"] == 1000, books[u]["note"]


def test_an_index_below_1r_is_still_not_entered(monkeypatch, tmp_path):
    """NIFTY was bought at 0.70R on 2026-12-30."""
    px = (LV.h3 + LV.h5) / 2 + 5
    _, books, _ = _play(monkeypatch, tmp_path,
                        _Session(lambda u, hhmm: LV.c if hhmm < 1000 else px))
    assert books["NIFTY"]["state"] == "SKIPPED" and "minimum 1R" in books["NIFTY"]["note"]


def test_a_book_restored_after_a_restart_keeps_the_stock_minimum(monkeypatch, tmp_path):
    """A restart before the breakout must not let a stock in at 1.25R."""
    monkeypatch.setattr(rp, "STATE_PATH", tmp_path / "state_path")
    c = {"TCS": {"spot_key": "s", "fut_key": "f", "expiry": "2026-12-29"}}
    b = cb.BreakoutBook("TCS", TODAY.isoformat(), LV, lot=10)
    rp.write_state(TODAY, {"TCS": b}, c, {}, {"TCS": rp.PRE_OPEN}, "running", 15.0, {})
    px = LV.h3 + (LV.h5 - LV.h3) / 2.25
    _, books, _ = _play(monkeypatch, tmp_path,
                        _Session(lambda u, hhmm: LV.c if hhmm < 1000 else px))
    assert books["TCS"]["state"] == "SKIPPED" and "minimum 1.5R" in books["TCS"]["note"]


def test_a_quote_outage_books_the_stop_once_from_history(monkeypatch, tmp_path):
    """Quotes fail 11:00-11:04 while TCS is open, and it is through its stop only
    at 11:00. The exit comes from history; the names still waiting carry on."""
    def path(u, hhmm):
        if u != "TCS" or hhmm < 1000:
            return LV.c
        return 24100.0 if hhmm == 1100 else LV.h4 + 2

    s = _Session(path, outage=(1100, 1104))
    rc, books, n = _play(monkeypatch, tmp_path, s)
    assert rc == 0 and n == 3
    assert books["TCS"]["exit_reason"] == "STOP" and "reconstructed" in books["TCS"]["note"]
    assert books["NIFTY"]["state"] == books["BANKNIFTY"]["state"] == "NO_SIGNAL"


def test_between_closes_a_waiting_stock_costs_no_quotes(monkeypatch, tmp_path):
    s = _Session(lambda u, hhmm: LV.c)
    _play(monkeypatch, tmp_path, s)
    off_boundary = [n for t, n in s.requests if t % 5]
    assert off_boundary and set(off_boundary) == {4}            # the two indexes only


# --- review of PR #38 (2026-12-24) -------------------------------------------------

def test_a_stock_that_never_prints_is_flagged_not_an_outage(monkeypatch, tmp_path):
    """Once every other book is done, only the dead name is asked for. That used
    to count as an outage: exit 1, restart and a page every five minutes."""
    s = _Session(lambda u, hhmm: LV.c)
    s.dead = {"NFO:TCSFUT"}
    pages = []
    rc, books, n = _play(monkeypatch, tmp_path, s, pages)
    assert rc == 0 and not rp.SILENT_FAIL_FLAG.exists()
    assert books["TCS"]["state"] == "NO_SIGNAL" and n == 3   # settled from history at the close
    problems = json.loads(rp.STATE_PATH.read_text())["problems"]
    assert "no price from the broker since 09:15" in problems[0]["error"]
    assert pages == []                                       # a waiting stock does not page


def test_an_open_trade_without_a_price_pages_and_still_gets_its_stop(monkeypatch, tmp_path):
    def path(u, hhmm):
        if hhmm >= 1100:
            s.dead = {"NFO:TCSFUT"}
        if u != "TCS" or hhmm < 1000:
            return LV.c
        return LV.h4 + 2 if hhmm < 1200 else 24100.0           # through the stop at 12:00

    s = _Session(path)
    pages, booked = [], {}
    real = rp.append_ledger
    monkeypatch.setattr(rp, "append_ledger", lambda b, log: (
        booked.setdefault(b.underlying, rp.hhmm_of(s.t)), real(b, log)))
    rc, books, _ = _play(monkeypatch, tmp_path, s, pages)
    assert rc == 0 and len(pages) == 1 and "TCS no price" in pages[0]
    assert booked["TCS"] <= 1206             # a bar late, not at the end-of-day settlement
    assert books["TCS"]["exit_reason"] == "STOP" and books["TCS"]["exit_hhmm"] == 1155
    assert "reconstructed" in books["TCS"]["note"]


def test_a_backfill_does_not_lose_the_close_quoted_live(monkeypatch, tmp_path):
    """Quotes are down 10:59-11:05 and return 2 s after the 11:05 close, where 20 of
    60 stocks break out. A second a history call is over the 60 s live window,
    yet every breakout was quoted live and must be entered."""
    stocks = [f"S{k:02d}" for k in range(60)]

    def path(u, hhmm):
        return LV.h4 + 2 if u in stocks[40:] and hhmm >= 1105 else LV.c

    s = _Session(path, outage=(1059, 1105))
    s.names = ["NIFTY", "BANKNIFTY", *stocks]
    monkeypatch.setattr(rp, "SILENT_FAIL_POLLS", 1000)       # this is about the backfill
    slowed = []
    base = s.historical_data

    def slow(token, frm, to, interval, timeout=60):
        if rp.hhmm_of(s.t) >= 1059:
            s.sleep(1.5)
            slowed.append(token)
        return base(token, frm, to, interval)

    s.historical_data = slow
    rc, books, _ = _play(monkeypatch, tmp_path, s)
    assert rc == 0 and len(slowed) >= 60
    assert {books[u]["state"] for u in stocks[40:]} == {"CLOSED"}
    assert {books[u]["signal_hhmm"] for u in stocks[40:]} == {1105}
    assert {books[u]["state"] for u in stocks[:40]} == {"NO_SIGNAL"}


def test_a_hung_history_service_cannot_hold_up_the_open(monkeypatch, tmp_path):
    """Every call hangs 60 s. Loading must stop by 09:15, not an hour later."""
    s = _Session(lambda u, hhmm: LV.c)
    s.names = ["NIFTY", "BANKNIFTY", *(f"S{k:02d}" for k in range(50))]
    s.history_s, s.history_fails = 60, lambda name, t: True
    rc, books, n = _play(monkeypatch, tmp_path, s)
    assert rc == 1 and n == 52 and {b["state"] for b in books.values()} == {"NO_LEVELS"}
    assert s.t <= rp.datetime(2026, 12, 7, 9, 15, 30)


def test_a_short_history_outage_at_start_up_recovers_every_name(monkeypatch, tmp_path):
    s = _Session(lambda u, hhmm: LV.c)
    s.history_fails = lambda name, t: t < rp.datetime(2026, 12, 7, 9, 8)
    rc, books, _ = _play(monkeypatch, tmp_path, s)
    assert rc == 0 and {b["state"] for b in books.values()} == {"NO_SIGNAL"}


def _fifty(session):
    session.names = ["NIFTY", "BANKNIFTY", *(f"S{k:02d}" for k in range(50))]
    session.history_s = 1                    # the throttle's pace
    return session


def test_a_flaky_history_service_still_loads_every_name_by_the_open(monkeypatch, tmp_path):
    """2026-12-24, 15:28: Kotak's history failed about every other call for minutes
    ("circuit breaker is open"); a fixed 20 s wait after each loaded 3 of 52."""
    s = _fifty(_Session(lambda u, hhmm: LV.c))
    calls = []

    def fails(name, t):
        calls.append(name)
        return len(calls) % 5 < 2 or rp.datetime(2026, 12, 7, 9, 6) < t < rp.datetime(
            2026, 12, 7, 9, 7)

    s.history_fails = fails
    rc, books, n = _play(monkeypatch, tmp_path, s)
    assert rc == 0 and n == 52 and {b["state"] for b in books.values()} == {"NO_SIGNAL"}


@pytest.mark.parametrize("lacking,state", [(2, "NO_SIGNAL"), (99, "NO_LEVELS")])
def test_an_answer_without_the_previous_session_is_asked_again(monkeypatch, tmp_path, lacking,
                                                               state):
    """Kotak answered two-day requests with one day. A few tries later it was
    whole; a session that stays incomplete sits out, and holds up nobody."""
    s = _Session(lambda u, hhmm: LV.c)
    base, asked = s.historical_data, []

    def partial(token, frm, to, interval):
        rows = base(token, frm, to, interval)
        if token == 0 and frm < TODAY:
            asked.append(1)
            if len(asked) <= lacking:
                return [r for r in rows if not r["date"].startswith(str(PREV))]
        return rows

    s.historical_data = partial
    rc, books, _ = _play(monkeypatch, tmp_path, s)
    assert rc == 0 and books["NIFTY"]["state"] == state
    assert books["TCS"]["state"] == "NO_SIGNAL" and len(asked) <= 4


# --- MA-momentum label (owner, 2026-12-28: recorded for the review, never a rule) ----

def _breakout(u, hhmm):
    return LV.c if u != "NIFTY" or hhmm < 1000 else 24215.0


def test_the_label_is_written_after_the_days_record(monkeypatch, tmp_path):
    """And only from 15:45: the live pair runner shares the Kotak quota."""
    from runners import label_camarilla_ma as lm
    seen = []
    real = lm.label_ledger

    def spy(client, tokens, holidays, log, ledger, sleep):
        seen.append((json.loads(rp.STATE_PATH.read_text())["status"], len(rp.ledger_ids()),
                     rp.hhmm_of(s.t)))
        return real(client, tokens, holidays, log, ledger, sleep)

    monkeypatch.setattr(lm, "label_ledger", spy)
    s = _Session(_breakout)
    rc, books, n = _play(monkeypatch, tmp_path, s)
    assert rc == 0 and seen == [("done", 3, 1545)] and n == 3
    # One bar beyond H4 after a flat day: no trend yet, by the strategy's buffer.
    labels = json.loads((tmp_path / lm.LABELS_NAME).read_text())
    assert {k: v["ma"] for k, v in labels.items()} == {f"{TODAY}:NIFTY": lm.NEUTRAL}


@pytest.mark.parametrize("error", [RuntimeError("bad labels file"), KeyboardInterrupt()])
def test_a_label_failure_changes_nothing_about_the_day(monkeypatch, tmp_path, error):
    from runners import label_camarilla_ma as lm

    def boom(*a):
        raise error

    monkeypatch.setattr(lm, "label_ledger", boom)
    rc, books, n = _play(monkeypatch, tmp_path, _Session(_breakout))
    assert rc == 0 and n == 3 and books["NIFTY"]["state"] == "CLOSED"
    assert json.loads(rp.STATE_PATH.read_text())["status"] == "done"


# --- VWAP slope at the entry (owner, 2026-12-31) --------------------------------------

def _candles(rows, day=TODAY):
    """(bar start, price, volume) -> what Kotak sends."""
    return [{"date": f"{day}T{s // 100:02d}:{s % 100:02d}:00+05:30", "open": p, "high": p,
             "low": p, "close": p, "volume": v} for s, p, v in rows]


def test_the_vwap_is_todays_only_volume_weighted_and_15_minutes_apart():
    bars = [(915, 100.0, 10), (920, 200.0, 30), (925, 100.0, 0), (930, 300.0, 40), (935, 300.0, 0),
            (940, 300.0, 0), (945, 200.0, 80), (950, 999.0, 9)]     # 09:50 is still forming
    got = rp.vwap_points(_candles([(1525, 5000.0, 99)], PREV) + _candles(bars), TODAY, 950)
    # To 09:50 (19000 + 16000) / 160; to 09:35 (1000 + 6000 + 12000) / 80; to 09:20 100.
    assert got == (pytest.approx(218.75), pytest.approx(237.5), 100.0)


def test_a_missing_bar_is_no_vwap_and_a_negative_volume_counts_as_zero():
    """Kotak sent -1,351,162 for one closing bar on 2026-12-30, which turned a
    3,440 VWAP into 3,786."""
    full = [(s, 100.0, 10) for s in (915, 920, 925, 930, 935, 940)] + [
        (945, 110.0, 10), (950, 110.0, 1)]
    assert rp.vwap_points(_candles(full), TODAY, 950) is not None
    assert rp.vwap_points(_candles(full[:1] + full[2:]), TODAY, 950) is None    # a hole
    assert rp.vwap_points(_candles(full[:-2] + full[-1:]), TODAY, 950) is None  # signal bar not in
    assert rp.vwap_points(_candles(full[:-1]), TODAY, 950) is None              # may still form
    bad = [full[0], (920, 500.0, -9), *full[2:]]
    assert rp.vwap_points(_candles(bad), TODAY, 950)[0] == pytest.approx(6100 / 60)


def _breaks_at(at, side=1):
    px = LV.h4 + 2 if side > 0 else LV.l4 - 2
    return lambda u, hhmm: LV.c if u != "TCS" or hhmm < at else px


def test_a_breakout_with_its_vwap_moving_the_same_way_is_entered(monkeypatch, tmp_path):
    for k, side in enumerate((1, -1)):
        (tmp_path / str(k)).mkdir()
        s = _Session(_breaks_at(1000, side))
        rc, books, _ = _play(monkeypatch, tmp_path / str(k), s)
        b = books["TCS"]
        assert rc == 0 and b["state"] == "CLOSED" and b["entry_hhmm"] == 1000, b["note"]
        assert side * (b["vwap_signal"] - b["vwap_before"]) > 0 == b["vwap_before"] - b["vwap_earlier"]
        assert s.vwap_calls == [(2, 1000)]       # one call, for the one signal


@pytest.mark.parametrize("side", [1, -1])
def test_a_breakout_against_its_vwap_slope_is_not_entered(monkeypatch, tmp_path, side):
    """Price opens beyond the later breakout level, on volume, comes back, then
    breaks out on almost none: VWAP is still moving the other way."""
    far = LV.c + side * 700
    px = LV.h4 + 2 if side > 0 else LV.l4 - 2

    def path(u, hhmm):
        return LV.c if u != "TCS" else far if hhmm <= 915 else LV.c if hhmm < 1000 else px

    s = _Session(path)
    s.wick = {("TCS", 920): (max(far, LV.c), min(far, LV.c))}    # traded far away in the first bar
    s.volume = lambda u, hhmm: 1 if hhmm == 1000 else 100
    _, books, _ = _play(monkeypatch, tmp_path, s)
    b = books["TCS"]
    assert b["state"] == "SKIPPED" and "VWAP moved" in b["note"]
    assert ("buy needs it rising" if side > 0 else "sell needs it falling") in b["note"]


@pytest.mark.parametrize("side", [1, -1])
def test_a_vwap_moving_the_right_way_but_slowing_is_not_entered(monkeypatch, tmp_path, side):
    """Owner, 2027-01-01: V(T) - V(T-15) must beat V(T-15) - V(T-30)."""
    mid, px = LV.c + side * 90, LV.c + side * (LV.h4 + 2 - LV.c)

    def path(u, hhmm):
        return LV.c if u != "TCS" or hhmm < 940 else mid if hhmm < 1000 else px

    s = _Session(path)
    s.volume = lambda u, hhmm: 1000 if hhmm == 945 else 10     # the big move came first
    _, books, _ = _play(monkeypatch, tmp_path, s)
    b = books["TCS"]
    last, prior = b["vwap_signal"] - b["vwap_before"], b["vwap_before"] - b["vwap_earlier"]
    assert 0 < side * last < side * prior
    assert b["state"] == "SKIPPED" and "and faster" in b["note"]


def test_a_signal_before_09_50_has_no_slope_and_costs_no_call(monkeypatch, tmp_path):
    s = _Session(_breaks_at(945))
    _, books, _ = _play(monkeypatch, tmp_path, s)
    assert books["TCS"]["state"] == "SKIPPED" and "before 09:50" in books["TCS"]["note"]
    assert s.vwap_calls == []


def test_the_first_signal_with_a_slope_is_09_50(monkeypatch, tmp_path):
    _, books, _ = _play(monkeypatch, tmp_path, _Session(_breaks_at(950)))
    assert books["TCS"]["entry_hhmm"] == 950


def test_the_indexes_enter_without_the_vwap_rule(monkeypatch, tmp_path):
    """Owner, 2027-01-01: stocks only. The same 09:25 breakout is taken on NIFTY
    and refused on a stock, and the index costs no history call."""
    s = _Session(lambda u, hhmm: LV.c if u == "BANKNIFTY" or hhmm < 925 else LV.h4 + 2)
    _, books, _ = _play(monkeypatch, tmp_path, s)
    assert books["NIFTY"]["state"] == "CLOSED" and books["NIFTY"]["entry_hhmm"] == 925
    assert books["TCS"]["state"] == "SKIPPED" and "before 09:50" in books["TCS"]["note"]
    assert s.vwap_calls == []


def test_a_late_bar_delays_the_entry_and_a_missing_one_never_enters(monkeypatch, tmp_path):
    for k, (lag, state) in enumerate(((25, "CLOSED"), (600, "MISSED"))):
        (tmp_path / str(k)).mkdir()
        s = _Session(_breaks_at(1000))
        s.lag_s = lag
        _, books, _ = _play(monkeypatch, tmp_path / str(k), s)
        assert books["TCS"]["state"] == state, books["TCS"]["note"]
        assert len(s.vwap_calls) <= rp.VWAP_WAIT_S // rp.VWAP_RETRY_S + 1
        if state == "MISSED":
            assert books["TCS"]["entry_fut"] is None and "VWAP was not available" in books["TCS"]["note"]


def test_a_halt_while_the_vwap_is_awaited_blocks_the_entry(monkeypatch, tmp_path):
    s = _Session(_breaks_at(1000))
    s.lag_s = 40

    def path(u, hhmm):
        if (hhmm, s.t.second >= 15) == (1000, True):
            rp.HALT_NEW_SCOPED.touch()
        return _breaks_at(1000)(u, hhmm)

    s.path = path
    _, books, _ = _play(monkeypatch, tmp_path, s)
    assert books["TCS"]["state"] == "MISSED" and "halted" in books["TCS"]["note"]


# --- Exits the polls missed ---------------------------------------------------------------

def test_a_stop_touched_between_polls_is_rebooked_after_the_close(monkeypatch, tmp_path):
    """POWERGRID, 2026-12-31: 268.05 traded against a 268.15 stop, no poll saw it,
    and the paper trade was booked as a small win at 15:20."""
    s = _Session(_breaks_at(1000))
    s.wick = {("TCS", 1140): (LV.h4 + 2, LV.h3 - 1)}
    rc, books, n = _play(monkeypatch, tmp_path, s)
    b = books["TCS"]
    assert rc == 0 and (b["exit_reason"], b["exit_hhmm"]) == ("STOP", 1135)
    assert b["exit_index"] == pytest.approx(LV.h3)           # at the level, not the bar's low
    assert b["exit_fut"] == pytest.approx(LV.h3 + 10) and "was TIME 1520" in b["note"]
    assert n == 3 and b["exit_rechecked"] is True
    state = {x["underlying"]: x for x in json.loads(rp.STATE_PATH.read_text())["books"]}
    assert state["TCS"]["exit_reason"] == "STOP"


def test_an_untouched_trade_keeps_its_exit_and_one_ledger_line(monkeypatch, tmp_path):
    s = _Session(_breaks_at(1000))
    s.wick = {("TCS", 955): (LV.h4, LV.l3 - 50),             # before the entry
              ("TCS", 1530): (LV.h5 + 50, LV.h3 - 50)}       # after the exit
    _, books, n = _play(monkeypatch, tmp_path, s)
    assert books["TCS"]["exit_reason"] == "TIME" and books["TCS"]["note"] == "" and n == 3
    assert books["TCS"]["exit_rechecked"] is True


def test_exits_are_rechecked_only_after_the_live_runners_hours(monkeypatch, tmp_path):
    seen = []
    real = rp.recheck_exits
    monkeypatch.setattr(rp, "recheck_exits", lambda *a: (seen.append(rp.hhmm_of(s.t)), real(*a))[1])
    s = _Session(_breaks_at(1000))
    _play(monkeypatch, tmp_path, s)
    assert seen == [1545]


def test_a_trade_without_its_bars_is_asked_again_then_left_marked(monkeypatch, tmp_path):
    for k, (until, checked) in enumerate((((15, 45, 10), True), ((23, 0, 0), False))):
        (tmp_path / str(k)).mkdir()
        s = _Session(_breaks_at(1000))
        s.wick = {("TCS", 1140): (LV.h4 + 2, LV.h3 - 1)}
        s.history_fails = lambda name, t: rp.datetime(2026, 12, 7, 15, 45) <= t < rp.datetime(
            2026, 12, 7, *until)
        rc, books, _ = _play(monkeypatch, tmp_path / str(k), s)
        assert rc == 0 and books["TCS"]["exit_rechecked"] is checked
        assert books["TCS"]["exit_reason"] == ("STOP" if checked else "TIME")


def test_a_runner_stopped_before_15_45_leaves_the_mark_and_a_later_run_checks(monkeypatch,
                                                                            tmp_path):
    """The stop at 11:35 was missed by the polls; the operator deployed at 15:30."""
    s = _Session(_breaks_at(1000))
    s.wick = {("TCS", 1140): (LV.h4 + 2, LV.h3 - 1)}
    real = rp.recheck_exits
    monkeypatch.setattr(rp, "recheck_exits", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
    rc, books, _ = _play(monkeypatch, tmp_path, s)
    assert rc == 0 and (books["TCS"]["exit_reason"], books["TCS"]["exit_rechecked"]) == ("TIME", False)

    later = rp.date(2026, 12, 8)
    todo = rp.not_rechecked(later)
    assert [b.underlying for b in todo] == ["TCS"]
    bars = _bars(TODAY, {1135: (LV.h4, LV.h4, LV.h3 - 1, LV.h4)}, fill=LV.h4)
    assert real(todo, lambda b: bars, LOG, s.sleep) == 0
    last = json.loads(rp.LEDGER_PATH.read_text().splitlines()[-1])
    assert (last["exit_reason"], last["exit_rechecked"]) == ("STOP", True)
    assert rp.not_rechecked(later) == []
    assert rp.not_rechecked(rp.date(2027, 6, 1)) == []


def test_the_days_own_run_takes_up_an_earlier_days_trade(monkeypatch, tmp_path):
    b = cb.BreakoutBook("TCS", PREV.isoformat(), LV, lot=10, state=cb.CLOSED, side="LONG",
                        signal_hhmm=1200, entry_hhmm=1200, entry_index=LV.h4, entry_fut=LV.h4 + 10,
                        exit_hhmm=1520, exit_index=LV.h4, exit_fut=LV.h4 + 10, exit_reason="TIME",
                        exit_rechecked=False)
    old = {**b.to_dict(), "id": f"{PREV}:INFY", "underlying": "INFY", "exit_rechecked": None}
    (tmp_path / "ledger_path").write_text(json.dumps(b.to_dict()) + "\n" + json.dumps(old) + "\n")
    _play(monkeypatch, tmp_path, _Session(lambda u, hhmm: LV.c))
    rows = [json.loads(x) for x in rp.LEDGER_PATH.read_text().splitlines()]
    mine = [r for r in rows if r["id"] == f"{PREV}:TCS"]
    # The previous day's flat 24100 bars are below H3 (24155): a stop at their open.
    assert len(mine) == 2 and mine[-1]["exit_rechecked"] and mine[-1]["exit_reason"] == "STOP"
    assert len([r for r in rows if r["id"] == f"{PREV}:INFY"]) == 1    # an older record: untouched


# --- Many signals at once, and halts ---------------------------------------------------------

def test_open_trades_are_still_priced_while_many_vwaps_are_fetched(monkeypatch, tmp_path):
    """30 stocks break out on one close. One history call is a second, so one
    after the other left an open trade without a stop for half a minute."""
    s = _Session(lambda u, hhmm: LV.c if hhmm < (935 if u == "NIFTY" else 1000) else LV.h4 + 2)
    s.names = ["NIFTY"] + [f"S{k}" for k in range(30)]
    s.history_s = 1.0
    quotes, real = [], s.quote
    monkeypatch.setattr(s, "quote", lambda keys, **k: (quotes.append(s.t), real(keys, **k))[1])
    _, books, _ = _play(monkeypatch, tmp_path, s)
    near = [t for t in quotes if 1000 <= rp.hhmm_of(t) < 1002]
    assert max((b - a).total_seconds() for a, b in zip(near, near[1:])) <= 16      # the usual pace
    first = [t for t in near if (t.minute, t.second) < (0, 40)]
    assert max((b - a).total_seconds() for a, b in zip(first, first[1:])) <= rp.VWAP_BATCH + 1
    assert all(books[f"S{k}"]["entry_hhmm"] == 1000 for k in range(30))


def test_a_hung_history_service_holds_up_one_short_call_per_poll(monkeypatch, tmp_path):
    from core.broker.errors import BrokerNetworkError
    s = _Session(lambda u, hhmm: LV.c if hhmm < (935 if u == "NIFTY" else 1000) else LV.h4 + 2)
    s.names = ["NIFTY"] + [f"S{k}" for k in range(10)]
    real, asked, between = s.historical_data, [], [0]      # calls between two quote polls

    def hung(token, frm, to, interval, timeout=60):
        if 1000 <= rp.hhmm_of(s.t) < 1545:
            asked.append(timeout)
            between[-1] += 1
            s.sleep(timeout)
            raise BrokerNetworkError("read timed out")
        return real(token, frm, to, interval)

    s.historical_data = hung
    quotes, quote = [], s.quote
    s.quote = lambda keys, **k: (quotes.append(s.t), between.append(0), quote(keys, **k))[2]
    _, books, _ = _play(monkeypatch, tmp_path, s)
    assert set(asked) == {rp.VWAP_TIMEOUT_S} and max(between) == 1
    near = [t for t in quotes if 1000 <= rp.hhmm_of(t) < 1005]
    assert max((b - a).total_seconds() for a, b in zip(near, near[1:])) <= 20
    assert all(books[f"S{k}"]["state"] == "MISSED" for k in range(10))


def test_a_halt_after_the_vwap_arrived_still_blocks_the_entry(monkeypatch, tmp_path):
    s = _Session(_breaks_at(1000))
    real = s.historical_data

    def then_halt(token, frm, to, interval, timeout=60):
        rows = real(token, frm, to, interval)
        if rp.hhmm_of(s.t) == 1000:
            rp.HALT_NEW_SCOPED.touch()
        return rows

    s.historical_data = then_halt
    _, books, _ = _play(monkeypatch, tmp_path, s)
    assert s.vwap_calls == [(2, 1000)] and books["TCS"]["vwap_signal"] is not None
    assert books["TCS"]["state"] == "MISSED" and "halted" in books["TCS"]["note"]


def test_a_signal_bar_still_forming_in_the_history_is_not_used(monkeypatch, tmp_path):
    """PR #44's second review: the history can be a little behind the clock, and
    lists the unfinished bar. Its volume here would turn the decision round."""
    def path(u, hhmm):
        return LV.c if u != "TCS" or hhmm < 940 else LV.c + 90 if hhmm < 1000 else LV.h4 + 2

    s = _Session(path)
    s.volume = lambda u, hhmm: 1000 if hhmm == 945 else 10      # slowing, once 10:00 is final
    s.forming_volume, s.lag_s = 100_000, 8
    _, books, _ = _play(monkeypatch, tmp_path, s)
    assert books["TCS"]["state"] == "SKIPPED" and len(s.vwap_calls) == 2


def test_a_rate_limit_stops_every_vwap_call_for_a_while(monkeypatch, tmp_path):
    """The live pair runners share the quota: 30 names each retrying on their own
    clock kept the requests coming (PR #44's second review)."""
    from core.broker.errors import BrokerNetworkError
    s = _Session(lambda u, hhmm: LV.c if hhmm < (935 if u == "NIFTY" else 1000) else LV.h4 + 2)
    s.names = ["NIFTY"] + [f"S{k}" for k in range(30)]
    real, asked, quotes, quote = s.historical_data, [], [], s.quote

    def limited(token, frm, to, interval, timeout=60):
        if 1000 <= rp.hhmm_of(s.t) < 1005:
            asked.append(s.t)
            raise BrokerNetworkError("Kotak historical_data HTTP 429: too many requests")
        return real(token, frm, to, interval)

    s.historical_data = limited
    s.quote = lambda keys, **k: (quotes.append(s.t), quote(keys, **k))[1]
    _, books, _ = _play(monkeypatch, tmp_path, s)
    assert len(asked) == 2
    assert (asked[1] - asked[0]).total_seconds() >= rp.VWAP_BACKOFF_S
    # And the quote polls keep their normal pace: no loop without a pause.
    near = sorted({t for t in quotes if 1000 <= rp.hhmm_of(t) < 1002})     # 62 keys: 2 requests
    assert min((b - a).total_seconds() for a, b in zip(near, near[1:])) >= 5
    assert all(books[f"S{k}"]["state"] == "MISSED" for k in range(30))


def test_a_stop_during_the_recheck_saves_what_was_rebooked_and_ends(monkeypatch, tmp_path):
    """Otherwise the page shows an exit the ledger no longer has, for good: later
    runs read the ledger only (PR #44's second review)."""
    from runners import label_camarilla_ma as lm
    monkeypatch.setattr(lm, "label_ledger", lambda *a: pytest.fail("the run was told to stop"))
    s = _Session(lambda u, hhmm: LV.c if u != "TCS" and u != "INFY" or hhmm < 1000 else LV.h4 + 2)
    s.names = ["NIFTY", "TCS", "INFY"]
    s.wick = {(u, 1140): (LV.h4 + 2, LV.h3 - 1) for u in ("TCS", "INFY")}
    real, calls = s.historical_data, []

    def stop_at_the_second(*a, **k):
        if rp.hhmm_of(s.t) >= 1545:
            calls.append(a[0])
            if len(calls) == 2:
                raise KeyboardInterrupt
        return real(*a, **k)

    s.historical_data = stop_at_the_second
    rc, books, _ = _play(monkeypatch, tmp_path, s)
    state = {b["underlying"]: b for b in json.loads(rp.STATE_PATH.read_text())["books"]}
    assert rc == 0 and len(calls) == 2
    assert sorted(b["exit_reason"] for u, b in state.items() if u != "NIFTY") == ["STOP", "TIME"]
    for u in ("TCS", "INFY"):
        assert (state[u]["exit_reason"], state[u]["exit_rechecked"]) == (
            books[u]["exit_reason"], books[u]["exit_rechecked"])
