"""Splits in the cash-equity books (swing, delivery, buy-on-gap) and calendars.

equity_ohlcv/ holds prices as NSE printed them, though the loader's comments said
they were split-adjusted. TECHM's 1:1 bonus (2026-11-30) read as a 49% fall, and
a position held into it would have been stopped out at a loss nobody took.
"""
import logging
from datetime import date, datetime
from types import SimpleNamespace

import pandas as pd
import pytest

from backend import db
from core import universe as U
from strategies import _delivery, _eq_data, _oi_signal

LOG = logging.getLogger("test_equity_splits")
DAYS = pd.to_datetime(["2026-11-26", "2026-11-27", "2026-11-30", "2026-12-01"])
PX = [1868.0, 1826.0, 931.0, 926.0]


def _bars(px=PX, volume=(100, 100, 210, 190)):
    return pd.DataFrame({"date": DAYS, "open": px, "high": px, "low": px, "close": px,
                         "volume": list(volume)})


@pytest.fixture
def cache(tmp_path, monkeypatch):
    monkeypatch.setattr(_eq_data, "EQ_CACHE_DIR", tmp_path)
    return tmp_path


class TestPanel:
    def test_no_crash_and_turnover_unchanged(self, cache):
        _bars().to_parquet(cache / "TECHM.parquet")
        out = _eq_data.load_equity_panel(["TECHM"], source="cache")
        assert out["close"].tolist() == [934.0, 913.0, 931.0, 926.0]
        assert out["volume"].tolist() == [200, 200, 210, 190]
        # Liquidity gates read close x volume in rupees.
        assert out["close"].iloc[0] * out["volume"].iloc[0] == 1868.0 * 100

    def test_the_cache_file_is_not_rewritten(self, cache):
        # Adjusting on disk would adjust again on the next read.
        _bars().to_parquet(cache / "TECHM.parquet")
        _eq_data.load_equity_panel(["TECHM"], source="cache")
        assert pd.read_parquet(cache / "TECHM.parquet")["close"].tolist() == PX

    def test_a_demerger_cuts_history_instead(self, cache):
        # VEDL fell to 0.35x because four businesses left. Dividing the past by
        # a factor would invent a company that never traded.
        d = pd.to_datetime(["2026-04-28", "2026-04-29", "2026-04-30", "2026-05-04"])
        _bars([770.0, 773.6, 271.6, 280.0]).assign(date=d).to_parquet(cache / "VEDL.parquet")
        out = _eq_data.load_equity_panel(["VEDL"], source="cache")
        assert out["close"].tolist() == [271.6, 280.0]

    def test_an_unlisted_split_is_named(self, cache, caplog):
        _bars().to_parquet(cache / "NEWCO.parquet")
        _eq_data.load_equity_panel(["NEWCO"], source="cache")
        assert "NEWCO" in caplog.text and "PRICE_FACTORS" in caplog.text


def _fo(tmp_path):
    for d, px, oi, lot in zip(DAYS, PX, (16_000_000, 16_028_400, 31_294_800, 31_000_000),
                              (600, 600, 1200, 1200)):
        pd.DataFrame([{"TradDt": str(d.date()), "FinInstrmTp": "STF", "TckrSymb": "TECHM",
                       "XpryDt": "2026-12-29", "OpnPric": px, "HghPric": px, "LwPric": px,
                       "ClsPric": px, "TtlTradgVol": 10, "NewBrdLotQty": lot,
                       "OpnIntrst": oi}]).to_csv(
            tmp_path / f"bhavcopy_fo_{d:%Y%m%d}.csv", index=False)
    return tmp_path


def test_split_is_not_a_short_buildup(tmp_path):
    """Price halves and the open share count doubles: raw, that is the exact
    signature that vetoes a long entry."""
    sig = _oi_signal.build_oi_panel(["TECHM"], lookback=1, raw_dir=_fo(tmp_path))
    assert "SHORT_BUILDUP" not in sig["oi_signal"].tolist()


def test_futures_proxy_keeps_the_stock(tmp_path):
    # Its >30% filter used to drop a split stock from the whole panel.
    out = _eq_data._load_stf_proxy(["TECHM"], raw_dir=_fo(tmp_path))
    assert out["close"].round(1).tolist() == [934.0, 913.0, 931.0, 926.0]
    assert out["volume"].tolist() == [12000.0] * 4


def test_delivery_value_does_not_halve_with_the_adjusted_close(tmp_path):
    pd.DataFrame({"date": DAYS, "traded_qty": [100, 100, 200, 200],
                  "deliv_qty": [50, 50, 100, 100], "deliv_per": 50.0}
                 ).to_parquet(tmp_path / "TECHM.parquet")
    out = _delivery.load_delivery_panel(["TECHM"], cache_dir=tmp_path)
    assert out["deliv_qty"].tolist() == [100] * 4
    assert out["deliv_per"].tolist() == [50.0] * 4


@pytest.fixture
def tmp_db(tmp_path):
    db.reset_for_tests(tmp_path / "t.db")
    db.init_schema()
    yield
    db.reset_for_tests(None)


POS = {"symbol": "TECHM", "side": "LONG", "entry_dt": "2026-11-20T00:00:00",
       "entry_px": 1800.0, "qty": 11, "initial_sl": 1700.0, "current_sl": 1750.0,
       "target": 2000.0, "atr_at_entry": 40.0, "rationale": "r",
       "last_mtm_dt": "2026-11-27T00:00:00", "last_mtm_px": 1826.0,
       "high_watermark": 1868.0}


@pytest.mark.parametrize("kind", ["equity", "delivery"])
class TestHeldPosition:
    def _mod(self, kind):
        from runners import run_delivery_accum, run_equity_swing
        return run_equity_swing if kind == "equity" else run_delivery_accum

    def _load(self, kind):
        s = SimpleNamespace(positions={})
        self._mod(kind)._load_open_positions_into_strategy(s, LOG)
        return s

    def _insert(self, kind, **over):
        return getattr(db, f"insert_{kind}_position")({**POS, **over}, opened_by_scan="close")

    def test_restated_in_memory_and_in_the_db(self, tmp_db, kind):
        self._insert(kind)
        p = self._load(kind).positions["TECHM"]
        assert (p.qty, p.entry_px, p.current_sl, p.target) == (22, 900.0, 875.0, 1000.0)
        assert p.current_sl < 931.0, "the ex-date price must not trip the stop"
        assert (931.0 - p.entry_px) * p.qty == (1862.0 - 1800.0) * 11
        row = getattr(db, f"list_{kind}_positions")(status="OPEN")[0]
        assert (row["qty"], row["entry_px"], row["last_mtm_px"]) == (22, 900.0, 913.0)

    def test_the_next_run_does_not_restate_it_again(self, tmp_db, kind):
        # Two scans a day load these rows. Twice would quarter the price.
        self._insert(kind)
        for _ in range(3):
            p = self._load(kind).positions["TECHM"]
        assert (p.qty, p.entry_px) == (22, 900.0)

    def test_opened_on_or_after_the_ex_date_is_untouched(self, tmp_db, kind):
        self._insert(kind, entry_dt="2026-11-30T00:00:00", entry_px=931.0)
        p = self._load(kind).positions["TECHM"]
        assert (p.qty, p.entry_px) == (11, 931.0)

    def test_a_position_under_a_retired_ticker_is_still_priced(self, tmp_db, kind):
        # Its bars now arrive as ICICILIFE; under the old name no exit would run.
        self._insert(kind, symbol="ICICIPRULI")
        s = self._load(kind)
        assert list(s.positions) == ["ICICILIFE"] == list(s._db_id_by_symbol)

    def test_a_second_position_under_the_new_ticker_is_not_lost_quietly(
            self, tmp_db, kind, caplog):
        # Bought as ICICIPRULI, then again as ICICILIFE: one slot, two rows.
        self._insert(kind, symbol="ICICIPRULI", entry_dt="2026-10-20T00:00:00", qty=5)
        self._insert(kind, symbol="ICICILIFE", entry_dt="2026-11-05T00:00:00", qty=7)
        s = SimpleNamespace(positions={})
        got = self._mod(kind)._load_open_positions_into_strategy(s, LOG)
        assert (got, getattr(s, "n_unmanaged_rows", None)) in ((1, 1), ((1, 1), None))
        assert "UNMANAGED" in caplog.text
        # The row it manages and the row it will close must be the same one.
        rows = {r["id"]: r for r in getattr(db, f"list_{kind}_positions")(status="OPEN")}
        assert rows[s._db_id_by_symbol["ICICILIFE"]]["qty"] == s.positions["ICICILIFE"].qty


def test_restate_refuses_another_table(tmp_db):
    with pytest.raises(ValueError):
        db.restate_position("pairs", {})


def test_calendar_held_through_a_split_is_reported(caplog):
    from runners.run_paper_arbitrage import report_calendars_held_through_split
    cal = {"TECHM": SimpleNamespace(entry_time=datetime(2026, 11, 25, 10)),
           "INFY": SimpleNamespace(entry_time=datetime(2026, 11, 25, 10)),
           "HDFCBANK": SimpleNamespace(entry_time=datetime(2026, 12, 1, 10))}
    s = SimpleNamespace(state=SimpleNamespace(open_calendars=cal))
    assert report_calendars_held_through_split(s, LOG) == ["TECHM"]
    assert "CRITICAL" in caplog.text


class TestTable:
    def test_entries_are_ordered_and_plausible(self):
        for sym, items in U.PRICE_FACTORS.items():
            dates = [ex for ex, _ in items]
            assert dates == sorted(set(dates)), sym
            assert all(1.0 < f <= 20.0 for _, f in items), sym
            assert all(ex.weekday() < 5 or ex >= date(2027, 1, 1) for ex in dates), sym

    def test_listed_under_current_tickers_only(self):
        # price_factors() looks up the canonical name; an old one is dead text.
        assert not set(U.PRICE_FACTORS) & set(U.SYMBOL_ALIASES)

    def test_no_stock_is_both_a_split_and_a_demerger_on_one_day(self):
        for sym, cut in U.HISTORY_START.items():
            assert cut not in [ex for ex, _ in U.PRICE_FACTORS.get(sym, ())]
