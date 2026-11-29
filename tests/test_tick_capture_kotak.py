"""The Kotak quote poll runs beside the live pair runner and shares its
Kotak session and quote quota. These pin the ways it could hurt that
runner (a fresh login that replaces the shared token, a burst of calls
into a rate limit) and the ways it could fail quietly (a day of retries
that ends in an empty tape and exit 0)."""
from __future__ import annotations

import sys
from types import SimpleNamespace

import pytest

from core.broker.errors import (
    BrokerNetworkError,
    BrokerOrderError,
    BrokerQuoteMissingError,
    BrokerTokenError,
)
from market_data import tick_capture as tc


class _Quotes:
    """Raises like Kotak: the first key without an LTP fails the call."""

    def __init__(self, fail_with=None, missing=()):
        self.calls = 0
        self.fail_with, self.missing = fail_with, set(missing)

    def quote(self, keys):
        self.calls += 1
        if self.fail_with is not None:
            raise self.fail_with
        for k in keys:
            if k in self.missing:
                raise BrokerQuoteMissingError(f"Kotak quote for {k} had no LTP", k)
        return {k: {"last_price": 100.0} for k in keys}


PAIRS = [(i, f"NFO:NIFTY{i}CE") for i in range(8)]


@pytest.fixture(autouse=True)
def _quiet_log(monkeypatch):
    monkeypatch.setattr(tc, "_LOG", tc.logging.getLogger("test"))


def test_a_rate_limited_pass_is_one_call_not_a_split_storm():
    client = _Quotes(fail_with=BrokerNetworkError("Kotak rate-limited (429)"))
    with pytest.raises(BrokerNetworkError):
        tc._poll_quotes(client, PAIRS, set())
    assert client.calls == 1


def test_any_other_reject_is_one_call_too():
    """Kotak raises BrokerOrderError for a 4xx or a Not_Ok body, which is
    how a throttle can arrive. Only a named missing LTP is retried."""
    client = _Quotes(fail_with=BrokerOrderError("Kotak 400: too many requests"))
    with pytest.raises(BrokerOrderError):
        tc._poll_quotes(client, PAIRS, set())
    assert client.calls == 1


def test_a_dead_strike_costs_one_extra_call_once_not_every_pass():
    client = _Quotes(missing={"NFO:NIFTY3CE"})
    dead = set()
    rows = tc._poll_quotes(client, PAIRS, dead)
    assert sorted(r["instrument_token"] for r in rows) == [0, 1, 2, 4, 5, 6, 7]
    assert dead == {"NFO:NIFTY3CE"} and client.calls == 2
    tc._poll_quotes(client, PAIRS, dead)
    assert client.calls == 3


def test_a_dead_strike_re_requests_only_its_own_batch():
    """Kotak quotes QUOTE_BATCH keys a request and fails the whole call on one
    missing LTP. Batching here means the batches that came back are not
    fetched again."""
    pairs = [(i, f"NFO:K{i}") for i in range(120)]
    client = _Quotes(missing={"NFO:K110"})
    rows = tc._poll_quotes(client, pairs, set())
    assert len(rows) == 119
    assert client.calls == -(-120 // tc.QUOTE_BATCH) + 1


def test_setting_many_keys_aside_is_progress_not_a_failed_pass():
    """At the open many far strikes can lack an LTP. Each pass spends at
    most MAX_NEW_DEAD_PER_PASS extra calls setting them aside and returns
    what it has; it must not raise, or the outage counter would end the
    day."""
    healthy = [(100 + i, f"NFO:OK{i}") for i in range(60)]
    client = _Quotes(missing={key for _, key in PAIRS})
    dead = set()
    rows = tc._poll_quotes(client, PAIRS + healthy, dead)   # batches of 40 and 28
    assert len(rows) == 28        # the first batch waits for the next pass
    assert len(dead) == tc.MAX_NEW_DEAD_PER_PASS
    calls = client.calls
    rows = tc._poll_quotes(client, PAIRS + healthy, dead)
    assert len(rows) == 60
    assert dead == {key for _, key in PAIRS}
    assert client.calls - calls == 2 + (8 - tc.MAX_NEW_DEAD_PER_PASS)


def test_a_re_check_is_bounded_and_walks_the_whole_set():
    dead = {key for _, key in PAIRS}
    client = _Quotes(missing=set(dead))
    _, nxt = tc._reprobe(client, PAIRS, dead, 0)
    assert client.calls <= tc.MAX_NEW_DEAD_PER_PASS + 1
    client.missing = set()
    rows, _ = tc._reprobe(client, PAIRS, dead, nxt)
    assert len(rows) == tc.MAX_NEW_DEAD_PER_PASS
    assert len(dead) == len(PAIRS) - tc.MAX_NEW_DEAD_PER_PASS
    rows, _ = tc._reprobe(client, PAIRS, dead, 0)
    assert not dead


def test_a_set_aside_key_rejoins_when_its_ltp_returns():
    client = _Quotes(missing={"NFO:NIFTY5CE"})
    dead = {"NFO:NIFTY3CE", "NFO:NIFTY5CE"}
    rows, _ = tc._reprobe(client, PAIRS, dead)
    assert [r["instrument_token"] for r in rows] == [3]
    assert dead == {"NFO:NIFTY5CE"}


def _loop(monkeypatch, steps, stop_after):
    """Fake clock and file for _run_quote_poll: each time() call moves 1 s
    and the cutoff is at `stop_after`. Returns the list of sleeps."""
    sleeps, now = [], [0.0]

    def tick():
        now[0] += 1.0
        return now[0]

    monkeypatch.setattr(tc, "time", SimpleNamespace(time=tick, time_ns=lambda: 0,
                                                    sleep=sleeps.append))
    monkeypatch.setattr(tc, "_STOP_EPOCH", stop_after)
    monkeypatch.setattr(tc, "_TICK_COUNT", 0)
    monkeypatch.setattr(tc, "_OUT_FILE", SimpleNamespace(write=lambda _: None,
                                                         flush=lambda: None))
    calls = iter(steps)

    def poll(client, pairs, dead):
        step = next(calls, None)
        if isinstance(step, Exception):
            raise step
        return [{"instrument_token": 1}] if step == "row" else []

    monkeypatch.setattr(tc, "_poll_quotes", poll)
    return sleeps


def test_failed_passes_back_off_doubling_and_the_loop_continues(monkeypatch):
    sleeps = _loop(monkeypatch, [BrokerNetworkError("429")] * 3 + ["row"], 1e6)
    assert tc._run_quote_poll(object(), [], {}, poll_seconds=10.0)
    assert sleeps[:4] == [10.0, 20.0, 40.0, 10.0]


def test_backoff_stops_at_the_cutoff(monkeypatch):
    sleeps = _loop(monkeypatch, ["row", BrokerNetworkError("429")], 4.0)
    tc._run_quote_poll(object(), [], {}, poll_seconds=10.0)
    assert sleeps and all(s <= 2.0 for s in sleeps)


def test_a_long_outage_keeps_polling_but_fails_the_day(monkeypatch):
    """A 7-minute Kotak outage must not cost the rest of the day's tape,
    and must still exit 1 so the failure alert fires."""
    _loop(monkeypatch, [BrokerNetworkError("429")] * tc.MAX_CONSECUTIVE_FAILURES
          + ["row"] * 3, 1e6)
    monkeypatch.setattr(tc, "_STOP_EPOCH", 30.0)
    assert tc._run_quote_poll(object(), [], {}, poll_seconds=1.0) is False
    assert tc._TICK_COUNT == 3        # recorded after the outage


def test_a_short_outage_is_a_good_day(monkeypatch):
    _loop(monkeypatch, [BrokerNetworkError("429")] * 3 + ["row"], 10.0)
    assert tc._run_quote_poll(object(), [], {}, poll_seconds=1.0) is True


def test_an_empty_tape_is_not_a_success(monkeypatch):
    _loop(monkeypatch, [None] * 5, 8.0)
    assert tc._run_quote_poll(object(), [], {}, poll_seconds=1.0) is False


def test_a_failed_re_check_does_not_cost_the_live_pass(monkeypatch):
    _loop(monkeypatch, [], 1e6)
    monkeypatch.setattr(tc, "REPROBE_S", 0.0)
    passes = []

    def poll(client, pairs, dead):
        dead.add("NFO:DEAD")
        passes.append(1)
        if len(passes) == 3:
            monkeypatch.setattr(tc, "_STOP_EPOCH", 0.0)
        return [{"instrument_token": 1}]

    def reprobe(*a):
        raise BrokerNetworkError("429")

    monkeypatch.setattr(tc, "_poll_quotes", poll)
    monkeypatch.setattr(tc, "_reprobe", reprobe)
    assert tc._run_quote_poll(object(), [], {}, poll_seconds=1.0) is True
    assert len(passes) == 3


def _main(monkeypatch, tmp_path, argv, profile_error=None):
    import core.broker as broker

    class _Client:
        def profile(self):
            if profile_error:
                raise profile_error
            return {"user_name": "u", "user_id": "x"}

    seen = {}

    def market(path, cached_only=False):
        seen["cached_only"] = cached_only
        return _Client()

    monkeypatch.setattr(broker, "get_market_client", market)
    monkeypatch.setattr(broker, "get_trading_client", lambda *_: (
        _Client() if profile_error else pytest.fail("must not log in")))
    monkeypatch.setattr(broker, "read_broker_name", lambda *_: "kotak")
    monkeypatch.setattr(tc, "resolve_instruments", lambda *a, **k: ([1], {1: "NIFTY 50"}))
    monkeypatch.setattr(tc, "LOG_DIR", tmp_path)
    monkeypatch.setattr(sys, "argv", ["tick_capture", "--validate", *argv])
    return tc.main(), seen


def test_a_stale_cached_trade_token_does_not_cost_the_day(monkeypatch, tmp_path):
    """Kotak quotes use the consumer key only; profile() uses the trade
    token. A stale cached session must not stop a quote-only capture."""
    rc, _ = _main(monkeypatch, tmp_path, ["--cached-session"], BrokerTokenError("403"))
    assert rc == 0
    # What Kotak actually sent for a day-old token on 2026-10-20.
    rc, _ = _main(monkeypatch, tmp_path, ["--cached-session"],
                  BrokerOrderError("invalid session token"))
    assert rc == 0
    with pytest.raises(BrokerTokenError):
        _main(monkeypatch, tmp_path, [], BrokerTokenError("403"))


def test_cached_session_never_starts_a_login(monkeypatch, tmp_path):
    rc, seen = _main(monkeypatch, tmp_path, ["--cached-session"])
    assert rc == 0
    assert seen == {"cached_only": True}


_NFO_ROWS = [{"instrument_token": 7, "tradingsymbol": "NIFTY26N0924000CE", "name": "NIFTY",
                 "expiry": "2026-11-09", "strike": 24000.0, "instrument_type": "CE",
                 "lot_size": 65},
                {"instrument_token": 8, "tradingsymbol": "TCS26NOVFUT", "name": "TCS",
              "expiry": "2026-11-24", "strike": 0.0, "instrument_type": "FUT", "lot_size": 175}]


def test_a_tape_gets_a_same_broker_master_from_its_own_day(monkeypatch, tmp_path):
    """Without one the tape cannot replay, and an expired contract is gone from
    the scrip master. Every tape to 2026-11-06 was captured this way."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("market_data.fetch_historical_data.CACHE_DIR", tmp_path)
    assert tc.save_instrument_masters(_NFO_ROWS, ["NIFTY"], "kotak") is True
    files = list(tmp_path.glob("instruments_NIFTY_kotak_*.csv"))
    assert len(files) == 1
    text = files[0].read_text()
    assert "NIFTY26N0924000CE" in text and "TCS" not in text


def _full_main(monkeypatch, tmp_path, *, masters_ok, poll_ok=True):
    import core.broker as broker

    class _Client:
        def profile(self):
            return {"user_name": "u", "user_id": "x"}

    monkeypatch.setattr(broker, "get_market_client", lambda *a, **k: _Client())
    monkeypatch.setattr(broker, "read_broker_name", lambda *_: "kotak")
    monkeypatch.setattr(tc, "resolve_instruments", lambda *a, **k: ([1], {1: "NIFTY 50"}))
    monkeypatch.setattr(tc, "LOG_DIR", tmp_path)
    monkeypatch.setattr(tc, "TICKS_DIR", tmp_path / "ticks")
    monkeypatch.setattr(tc, "_run_quote_poll", lambda *a, **k: poll_ok)
    monkeypatch.setattr(tc, "save_instrument_masters", lambda *a: masters_ok)
    monkeypatch.setattr(sys, "argv", ["tick_capture", "--cached-session"])

    class _MidSession(tc.datetime):        # past 15:30 main() exits before any of this
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 9, 10, 0, tzinfo=tz)      # a Monday, not a holiday

    monkeypatch.setattr(tc, "datetime", _MidSession)
    return tc.main()


def test_a_failed_master_keeps_recording_but_fails_the_day(monkeypatch, tmp_path):
    """The tape is still worth having; the alert says it needs a backfill."""
    assert _full_main(monkeypatch, tmp_path, masters_ok=True) == 0
    assert _full_main(monkeypatch, tmp_path, masters_ok=False) == 1


def test_a_master_failure_is_reported_not_raised(monkeypatch, tmp_path):
    monkeypatch.setattr("market_data.fetch_historical_data.CACHE_DIR", tmp_path)
    assert tc.save_instrument_masters(_NFO_ROWS, ["BANKNIFTY"], "kotak") is False


def test_the_master_comes_from_the_rows_resolution_fetched(monkeypatch, tmp_path):
    """A second NFO download before the first poll spends the runners' quota and,
    with no timeout, could hang past the open: no tape at all."""
    class _Kite:
        calls = 0

        def instruments(self, exchange):
            _Kite.calls += 1
            return _NFO_ROWS

    out = []
    monkeypatch.setattr(tc, "resolve_instruments_for", lambda *a, **k: ([1], {1: "NIFTY 50"}))
    tc.resolve_instruments(_Kite(), tc._LOG, ["NIFTY"], nfo_out=out)
    assert out == _NFO_ROWS and _Kite.calls == 1


def test_the_kiteticker_path_also_fails_the_day_without_a_master(monkeypatch, tmp_path):
    import types

    class _Ticker:
        def __init__(self, **kw):
            pass

        def connect(self, threaded=False):
            return None

    monkeypatch.setitem(sys.modules, "kiteconnect", types.SimpleNamespace(KiteTicker=_Ticker))
    import core.broker as broker

    class _Client:
        api_key, access_token = "k", "t"

        def profile(self):
            return {"user_name": "u", "user_id": "x"}

    monkeypatch.setattr(broker, "get_trading_client", lambda *a, **k: _Client())
    monkeypatch.setattr(broker, "read_broker_name", lambda *_: "zerodha")
    monkeypatch.setattr(tc, "resolve_instruments", lambda *a, **k: ([1], {1: "NIFTY 50"}))
    monkeypatch.setattr(tc, "LOG_DIR", tmp_path)
    monkeypatch.setattr(tc, "TICKS_DIR", tmp_path / "ticks")
    monkeypatch.setattr(sys, "argv", ["tick_capture"])

    class _MidSession(tc.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 9, 10, 0, tzinfo=tz)

    monkeypatch.setattr(tc, "datetime", _MidSession)
    monkeypatch.setattr(tc, "save_instrument_masters", lambda *a: False)
    assert tc.main() == 1
    monkeypatch.setattr(tc, "save_instrument_masters", lambda *a: True)
    assert tc.main() == 0


def _on_day(monkeypatch, tmp_path, day, argv=("--cached-session",), calendar=None):
    """Run main() at 10:00 IST on `day`; return (exit code, whether it polled).
    `calendar` replaces market_data/holidays.csv when given."""
    import core.broker as broker
    import core.runner_common as rc

    class _Client:
        def profile(self):
            return {"user_name": "u", "user_id": "x"}

    polled = []
    monkeypatch.setattr(broker, "get_market_client", lambda *a, **k: _Client())
    monkeypatch.setattr(broker, "get_trading_client", lambda *a, **k: _Client())
    monkeypatch.setattr(broker, "read_broker_name", lambda *_: "kotak")
    monkeypatch.setattr(tc, "resolve_instruments", lambda *a, **k: ([1], {1: "NIFTY 50"}))
    monkeypatch.setattr(tc, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(tc, "TICKS_DIR", tmp_path / "ticks")
    monkeypatch.setattr(tc, "save_instrument_masters", lambda *a: True)
    monkeypatch.setattr(tc, "_run_quote_poll", lambda *a, **k: polled.append(1) or True)
    monkeypatch.setattr(sys, "argv", ["tick_capture", *argv])
    cal = tmp_path / "holidays.csv"
    cal.write_text(calendar if calendar is not None else _FRESH_CALENDAR)
    monkeypatch.setattr(rc, "HOLIDAYS_PATH", cal)

    class _At(tc.datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(day.year, day.month, day.day, 10, 0, tzinfo=tz)

    monkeypatch.setattr(tc, "datetime", _At)
    return tc.main(), bool(polled)


# A calendar that passes assert_holiday_data_fresh on the test dates: 2026-11-10
# listed, more than 8 for the year, and an entry > 30 days ahead.
_FRESH_CALENDAR = "\n".join(
    ["2026-01-26", "2026-03-04", "2026-03-31", "2026-04-03", "2026-05-01",
     "2026-08-15", "2026-10-02", "2026-11-10", "2026-12-25", "2027-01-26"]) + "\n"


def test_an_nse_holiday_records_nothing(monkeypatch, tmp_path):
    """2026-11-10 (Diwali-Balipratipada): the timer fired and the recorder polled
    a closed market all day, stale quotes with no bhavcopy behind them. A no-op
    day must not leave a ticks-<date>.log that reads like a session either."""
    from datetime import date
    assert _on_day(monkeypatch, tmp_path, date(2026, 11, 10)) == (0, False)
    assert not (tmp_path / "ticks").exists() and not (tmp_path / "logs").exists()


def test_a_weekend_records_nothing(monkeypatch, tmp_path):
    from datetime import date
    assert _on_day(monkeypatch, tmp_path, date(2026, 11, 14)) == (0, False)


def test_a_trading_day_records(monkeypatch, tmp_path):
    from datetime import date
    assert _on_day(monkeypatch, tmp_path, date(2026, 11, 11)) == (0, True)


def test_force_records_a_special_session_inside_market_hours(monkeypatch, tmp_path):
    from datetime import date
    assert _on_day(monkeypatch, tmp_path, date(2026, 11, 10),
                   ("--cached-session", "--force")) == (0, True)


def test_validate_still_runs_on_a_holiday(monkeypatch, tmp_path):
    """A pre-market sanity check must not silently do nothing."""
    from datetime import date
    rc, _ = _on_day(monkeypatch, tmp_path, date(2026, 11, 10),
                    ("--cached-session", "--validate"))
    assert rc == 0 and (tmp_path / "logs").exists()


def test_a_stale_calendar_records_but_fails_the_day(monkeypatch, tmp_path):
    """No 2027 dates: every weekday after late November reads as trading. Losing
    a real session's tape over it would be worse, so record and page."""
    from datetime import date
    stale = "\n".join(_FRESH_CALENDAR.split("\n")[:-2]) + "\n"     # drop 2027-01-26
    assert _on_day(monkeypatch, tmp_path, date(2026, 12, 1), calendar=stale) == (1, True)


def test_a_malformed_calendar_records_but_fails_the_day(monkeypatch, tmp_path):
    from datetime import date
    assert _on_day(monkeypatch, tmp_path, date(2026, 11, 11),
                   calendar=_FRESH_CALENDAR + "2026-13-05\n") == (1, True)


def test_validate_and_a_late_start_report_a_broken_calendar(monkeypatch, tmp_path):
    """Both would otherwise say all is well on a day the real run exits 1."""
    from datetime import date
    bad = _FRESH_CALENDAR + "2026-13-05\n"
    rc, _ = _on_day(monkeypatch, tmp_path, date(2026, 11, 11),
                    ("--cached-session", "--validate"), calendar=bad)
    assert rc == 1


def test_an_unreadable_calendar_records_but_fails_the_day(monkeypatch, tmp_path):
    """A permissions error must not crash away a trading day's tape."""
    import core.runner_common as rc_mod
    from datetime import date

    def unreadable(path):
        raise PermissionError(13, "Permission denied", str(path))

    monkeypatch.setattr(rc_mod, "load_holidays", unreadable)
    assert _on_day(monkeypatch, tmp_path, date(2026, 11, 11)) == (1, True)


def test_the_recorder_gate_does_not_say_it_refuses_to_start(monkeypatch, tmp_path, caplog):
    """It records anyway; a "Refusing to start" line would read as a runner
    that did not run."""
    from datetime import date
    stale = "\n".join(_FRESH_CALENDAR.split("\n")[:-2]) + "\n"
    with caplog.at_level("INFO"):
        _on_day(monkeypatch, tmp_path, date(2026, 12, 1), calendar=stale)
    assert "Refusing to start" not in caplog.text and "recording anyway" in caplog.text


def test_the_no_op_line_is_logged_once(monkeypatch, tmp_path, capsys):
    """With a root handler configured (any harness, or a second main() in one
    process) the gate's own handler and root would both print it."""
    import logging
    from datetime import date
    gate = logging.getLogger("tick_capture.gate")
    # main() builds the gate's handler once per process, on the stderr of the
    # time; start this test from none so it writes to the captured stderr.
    monkeypatch.setattr(gate, "handlers", [])
    root = logging.getLogger()
    extra = logging.StreamHandler()
    root.addHandler(extra)
    try:
        _on_day(monkeypatch, tmp_path, date(2026, 11, 10))
    finally:
        root.removeHandler(extra)
    assert capsys.readouterr().err.count("No-op") == 1
def test_an_unknown_scrip_fails_the_pass_instead_of_being_set_aside():
    """A wrong symbol or a stale master is not an illiquid strike. Set aside as
    "no LTP", it would vanish from every tape without anyone told."""
    from core.broker.errors import BrokerScripMissingError

    class _Client:
        calls = 0

        def quote(self, keys):
            _Client.calls += 1
            raise BrokerScripMissingError("No Kotak scrip token", keys[0])

    dead = set()
    with pytest.raises(BrokerScripMissingError):
        tc._poll_quotes(_Client(), PAIRS, dead)
    assert not dead and _Client.calls == 1
