"""What a split breaks beyond the price panel (review of the 2026-12-26 change).

On the ex-date morning the seeded history and the quotes are both in the new
unit, so the z-score looks ordinary. The hedge ratio was screened the evening
before, in the old unit. Replayed for TECHM's 1:1 bonus, HCLTECH/TECHM came out
at z = 0.64 on β 0.78 when the right β was 1.56: an entry would have carried
half its hedge, and nothing refused it.
"""
import logging
from datetime import date, datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from core import universe as U
from research.backtest_pairs import load_lot_sizes
from runners import run_paper_kalman_pairs as K
from runners import run_paper_pairs as R

LOG = logging.getLogger("test_split_guards")
EX = date(2026, 11, 30)


@pytest.fixture
def on_ex_date(monkeypatch):
    class _Date(date):
        @classmethod
        def today(cls):
            return EX
    monkeypatch.setattr(U, "date", _Date)


@pytest.fixture
def pages(monkeypatch):
    sent = []
    monkeypatch.setattr(R, "alert_operator", lambda log, text: sent.append(text))
    return sent


def _strategy(entry=None, legs=(), a="HCLTECH", b="TECHM"):
    return SimpleNamespace(symbol_a=a, symbol_b=b, mode="live", allow_new_entries=True,
                           state=SimpleNamespace(legs=list(legs), entry_time=entry))


def _pairs(last_data_date, a="HCLTECH", b="TECHM"):
    return pd.DataFrame({"symbol_a": [a], "symbol_b": [b], "hedge_ratio": [0.78],
                         "last_data_date": [last_data_date]})


class TestPairEntries:
    def test_ratio_screened_before_the_split_opens_nothing(self, on_ex_date, pages):
        s = _strategy()
        R.block_entries_after_split([s], _pairs("2026-11-27"), LOG)
        assert s.allow_new_entries is False
        assert pages == [], "nothing is held, so nobody needs waking"

    def test_that_evenings_screen_lifts_the_block(self, on_ex_date, pages):
        # A block that outlived the re-screen would silently retire the pair.
        s = _strategy()
        R.block_entries_after_split([s], _pairs("2026-11-30"), LOG)
        assert s.allow_new_entries is True

    def test_other_pairs_keep_trading(self, on_ex_date, pages):
        s = _strategy(b="INFY")
        R.block_entries_after_split([s], _pairs("2026-11-27", b="INFY"), LOG)
        assert s.allow_new_entries is True

    def test_a_list_without_a_date_fails_closed(self, on_ex_date, pages):
        s = _strategy()
        R.block_entries_after_split([s], _pairs("x").drop(columns="last_data_date"), LOG)
        assert s.allow_new_entries is False

    def test_an_existing_block_is_not_lifted(self, on_ex_date, pages):
        s = _strategy()
        s.allow_new_entries = False          # an orphan the screen dropped
        R.block_entries_after_split([s], _pairs("2026-11-30"), LOG)
        assert s.allow_new_entries is False


class TestHeldPosition:
    def test_it_pages_the_operator_and_rewrites_nothing(self, on_ex_date, pages, caplog):
        leg = SimpleNamespace(symbol="TECHM", lot_size=600, entry_price=1850.0)
        s = _strategy(entry=datetime(2026, 11, 25, 10, 0), legs=[leg])
        R.block_entries_after_split([s], _pairs("2026-11-30"), LOG)
        assert s.allow_new_entries is False, "its saved ratio could be re-used after the exit"
        assert (leg.lot_size, leg.entry_price) == (600, 1850.0)
        assert len(pages) == 1 and "TECHM on 2026-11-30" in pages[0]
        assert "CRITICAL" in caplog.text

    def test_a_position_opened_after_the_split_is_left_alone(self, monkeypatch, pages):
        s = _strategy(entry=datetime(2026, 12, 1, 10, 0), legs=[object()])
        R.block_entries_after_split([s], _pairs("2026-12-24"), LOG)
        assert s.allow_new_entries is True and pages == []


class TestReplayLots:
    """Prices are restated from today's date, lots were read from the last file.
    Before that evening's bhavcopy the replay halved every TECHM position."""

    @staticmethod
    def _file(tmp_path, day, lot):
        pd.DataFrame({"FinInstrmTp": ["STF", "STF"], "TckrSymb": ["TECHM", "INFY"],
                      "NewBrdLotQty": [lot, 400]}).to_csv(
            tmp_path / f"bhavcopy_fo_{day}.csv", index=False)

    def test_a_file_from_before_the_split_is_restated(self, on_ex_date, tmp_path):
        self._file(tmp_path, "20261127", 600)
        assert load_lot_sizes(["TECHM", "INFY"], raw_dir=tmp_path) == {
            "TECHM": 1200, "INFY": 400}

    def test_a_file_from_the_ex_date_is_not_restated_twice(self, on_ex_date, tmp_path):
        self._file(tmp_path, "20261130", 1200)
        assert load_lot_sizes(["TECHM"], raw_dir=tmp_path) == {"TECHM": 1200}


class _Kalman:
    """The attributes restore_across_split touches; restore_state as the real one:
    it overwrites the filter fields."""
    symbol_a, symbol_b = "HCLTECH", "TECHM"

    def __init__(self):
        for k in K._FILTER_ATTRS:
            setattr(self, k, "fresh")
        self._last_step_date = None
        self.state = None

    def restore_state(self, blob):
        for k in K._FILTER_ATTRS:
            setattr(self, k, "saved")
        self._last_step_date = date.fromisoformat(blob["stepped"])
        self.state = SimpleNamespace(
            legs=blob["legs"], realized_pnl=123.0,
            entry_time=datetime(2026, 11, 25) if blob["legs"] else None)


class TestKalmanFilter:
    def test_flat_pair_drops_the_old_unit_filter_but_keeps_its_pnl(self, on_ex_date):
        s = _Kalman()
        K.restore_across_split(s, {"stepped": "2026-11-27", "legs": []}, LOG)
        assert s._filter == "fresh" and s._last_step_date is None
        assert s.state.realized_pnl == 123.0

    def test_filter_already_stepped_past_the_split_is_restored(self, on_ex_date):
        s = _Kalman()
        K.restore_across_split(s, {"stepped": "2026-11-30", "legs": []}, LOG)
        assert s._filter == "saved"

    def test_held_pair_keeps_its_filter_and_is_reported(self, on_ex_date, caplog):
        s = _Kalman()
        K.restore_across_split(s, {"stepped": "2026-11-27", "legs": [1, 2]}, LOG)
        assert s._filter == "saved"
        assert "CRITICAL" in caplog.text and "TECHM" in caplog.text

    def test_the_attribute_list_matches_the_strategy(self):
        """restore_state growing a filter field this list lacks would leave a
        half-restored filter: new-unit state with an old-unit field."""
        import inspect
        import re
        from strategies.kalman_pair_trading import KalmanPairStrategy
        src = inspect.getsource(KalmanPairStrategy.restore_state)
        fields = {f for f in re.findall(r"self\.(_\w+) = ", src)
                  if not f.startswith("_session_start_")}      # P&L, kept
        assert fields == set(K._FILTER_ATTRS)


def test_live_reconcile_refuses_a_position_held_through_a_split():
    """The alert says "check it against the broker". This is what stops the
    runner from exiting half of the position on its own."""
    leg = SimpleNamespace(symbol="TECHM", tradingsymbol="TECHM26DECFUT", quantity=1,
                          lot_size=600, entry_price=1850.0)
    s = _strategy(entry=datetime(2026, 11, 25), legs=[leg])
    s.state.position = "LONG_SPREAD"
    kite = SimpleNamespace(positions=lambda: {"net": [
        {"exchange": "NFO", "tradingsymbol": "TECHM26DECFUT", "quantity": 1200,
         "average_price": 925.0}]})
    with pytest.raises(RuntimeError):
        R.reconcile_with_broker([s], kite, LOG)
