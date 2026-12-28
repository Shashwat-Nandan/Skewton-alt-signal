"""Camarilla paper page. The owner reads entry, stop, target and P&L here, so
it must show what the runner stored (files written by the real runner code,
not a hand-made shape), keep one row per trade even when the ledger has a
repeat line, call a dead runner and a corrupt file what they are, and grade
the paper gate exactly as pre-registered."""
from __future__ import annotations

import json
import logging
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from backend import db, run_manager as rm
from backend.main import create_app
from backend.routers import camarilla_paper as cr
from runners import run_paper_camarilla as rp
from strategies import camarilla_breakout as cb

LV = cb.camarilla(24200.0, 24000.0, 24100.0)
LOG = logging.getLogger("t")
CONTRACTS = {"NIFTY": {"spot_key": "NSE:NIFTY 50", "fut_key": "NFO:NIFTY26DECFUT",
                       "expiry": "2026-12-29"}}


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(cr, "DATA_CACHE", tmp_path)
    monkeypatch.setattr(rp, "STATE_PATH", tmp_path / cr.STATE_NAME)
    monkeypatch.setattr(rp, "LEDGER_PATH", tmp_path / cr.LEDGER_NAME)
    return tmp_path


def _trade(day: str, exit_index: float, exit_fut: float, u: str = "NIFTY") -> cb.BreakoutBook:
    b = cb.BreakoutBook(u, day, LV, lot=65, fut_symbol="NIFTY26DECFUT")
    rp.step(b, 1000, 1000, 24215.0, 24330.0, can_enter=True)
    rp.step(b, 1100, 1100, exit_index, exit_fut, can_enter=True)
    rp.step(b, 1520, 1520, exit_index, exit_fut, can_enter=True)
    return b


def test_today_shows_the_signal_entry_stop_target_and_planned_exit(cache):
    b = cb.BreakoutBook("NIFTY", "2026-12-07", LV, lot=65, fut_symbol="NIFTY26DECFUT")
    rp.step(b, 1000, 1000, 24215.0, 24330.0, can_enter=True)
    rp.write_state(date(2026, 12, 7), {"NIFTY": b}, CONTRACTS, {}, {"NIFTY": 1000}, "running", 15.0,
                   {"all": False, "new_entries": False})
    t = cr.camarilla_paper().today
    row = t.books[0]
    assert (row.state, row.side, row.entry_fut) == ("OPEN", "LONG", 24330.0)
    assert row.stop == pytest.approx(LV.h3) and row.target == pytest.approx(LV.h5)
    assert row.stop_fut == pytest.approx(LV.h3 + 115.0) and row.flat_at == 1520
    assert row.risk_points == pytest.approx(24215.0 - LV.h3)


def test_a_runner_that_stopped_writing_is_stale(cache):
    b = cb.BreakoutBook("NIFTY", date.today().isoformat(), LV, lot=65)
    rp.write_state(date.today(), {"NIFTY": b}, CONTRACTS, {}, {"NIFTY": 1000}, "running", 15.0,
                   {})
    assert cr.camarilla_paper().today.stale is False
    assert cr._read_today(datetime.now() + timedelta(minutes=5))[0].stale is True


def test_a_corrupt_state_file_is_an_error_not_an_empty_day(cache):
    (cache / cr.STATE_NAME).write_text("{not json")
    r = cr.camarilla_paper()
    assert r.today is None and "unreadable" in r.state_error


def test_history_keeps_one_row_per_trade_and_a_running_total(cache):
    win = _trade("2026-12-07", LV.h5 + 1, 24500.0)
    loss = _trade("2026-12-08", 24150.0, 24260.0)
    for b in (win, loss):
        rp.append_ledger(b, LOG)
    with open(cache / cr.LEDGER_NAME, "a") as f:            # a repeat line from a restart
        f.write(json.dumps(loss.to_dict()) + "\n")
        f.write("garbage\n")
    r = cr.camarilla_paper()
    assert [b.day for b in r.history] == ["2026-12-08", "2026-12-07"]
    assert r.ledger_skipped_lines == 1
    assert r.cumulative[-1].cumulative_inr == pytest.approx(win.net_inr() + loss.net_inr())


def _closed(net: float, costs: float = 100.0) -> cr.Book:
    return cr.Book(id=f"{net}", underlying="NIFTY", day="2026-12-07", state="CLOSED", lot=65,
                   levels={}, entry_fut=1.0, net_inr=net, costs_inr=costs)


def test_gate_collects_until_forty_trades():
    assert cr.gate("NIFTY", [_closed(500.0)] * 39).verdict == "COLLECTING"


def test_gate_fails_when_one_and_a_half_times_costs_turn_it_negative():
    g = cr.gate("NIFTY", [_closed(40.0)] * 40)          # +40 net, costs 100 a trade
    assert g.net_inr > 0 and g.net_inr_stressed < 0 and g.verdict == "FAIL"


def test_gate_passes_a_clean_record_and_ignores_missed_days():
    missed = cr.Book(id="m", underlying="NIFTY", day="2026-12-08", state="MISSED", lot=65,
                     levels={})
    g = cr.gate("NIFTY", [_closed(500.0)] * 40 + [missed])
    assert g.verdict == "PASS" and g.trades == 40 and g.missed == 1


def test_route_is_behind_the_dashboard_session(tmp_path, cache):
    rm._manager = None
    db.reset_for_tests(tmp_path / "t.db")
    try:
        with TestClient(create_app()) as c:
            assert c.get("/api/camarilla-paper").status_code == 401
            from tests._helpers import login_client
            login_client(c)
            r = c.get("/api/camarilla-paper")
            assert r.status_code == 200 and r.json()["history"] == []
    finally:
        db.reset_for_tests(None)


def test_yesterdays_file_is_not_shown_as_today(cache):
    b = cb.BreakoutBook("NIFTY", "2026-12-04", LV, lot=65)
    rp.write_state(date(2026, 12, 4), {"NIFTY": b}, CONTRACTS, {}, {}, "done", 15.0, {})
    t, _ = cr._read_today(datetime(2026, 12, 7, 9, 0))
    assert t.is_today is False
    assert cr._read_today(datetime(2026, 12, 4, 16, 0))[0].is_today is True


def test_a_state_file_without_a_date_is_an_error_not_a_500(cache):
    (cache / cr.STATE_NAME).write_text(json.dumps({"updated_at": "2026-12-07T10:00:00",
                                                   "books": []}))
    r = cr.camarilla_paper()
    assert r.today is None and "date" in r.state_error


def test_fifty_stocks_stay_readable(cache):
    """Quiet days are counted, not listed; a sit-out is listed but is not a
    session; totals never carry a verdict; indexes come first."""
    rp.append_ledger(_trade("2026-12-24", LV.h5 + 1, 24500.0), LOG)
    rp.append_ledger(_trade("2026-12-24", 24150.0, 24260.0, u="TCS"), LOG)
    quiet = cb.BreakoutBook("ACC", "2026-12-24", LV, lot=1)
    quiet.on_bar_close(1435, LV.c)
    rp.append_ledger(quiet, LOG)
    rp.append_sat_out("SBIN", date(2026, 12, 24), "no 15:25 bar", LOG)
    r = cr.camarilla_paper()
    assert {b.underlying: b.state for b in r.history} == {
        "NIFTY": "CLOSED", "TCS": "CLOSED", "SBIN": "NO_LEVELS"}
    assert r.ledger_skipped_lines == 0 and r.history_total == 3
    assert [g.underlying for g in r.gates] == ["NIFTY", "ACC", "SBIN", "TCS"]
    assert {g.underlying: g.sessions for g in r.gates}["SBIN"] == 0
    assert [(g.underlying, g.trades, g.verdict) for g in r.totals] == [
        ("Indexes", 1, ""), ("Stocks", 1, "")]


def test_the_ma_label_is_shown_and_a_bad_labels_file_hides_only_the_label(cache):
    rp.append_ledger(_trade("2026-12-24", LV.h5 + 1, 24500.0), LOG)
    assert cr.camarilla_paper().history[0].ma is None
    path = cache / cr.MA_LABELS_NAME
    path.write_text(json.dumps({"2026-12-24:NIFTY": {"ma": "agrees", "gap": 0.004}}))
    assert cr.camarilla_paper().history[0].ma == "agrees"
    path.write_text("{broken")
    r = cr.camarilla_paper()
    assert r.history[0].ma is None and r.history[0].net_inr is not None


def test_the_page_reads_the_file_the_labeller_writes():
    from runners import label_camarilla_ma as lm
    assert lm.LABELS_NAME == cr.MA_LABELS_NAME
