"""A renamed stock must keep its history in every reader, not only the pair panel.

ICICIPRULI became ICICILIFE on 2026-10-23 (same ISIN). Every loader that filters
an archive by ticker then saw two short-lived stocks. The earnings book needs 120
sessions of IV history, so it would have refused ICICILIFE until spring and
looked exactly as if there was no signal.
"""
from datetime import date

import pandas as pd
import pytest

from core import universe as U
from market_data import fetch_bhavcopy_eq, fetch_board_meetings, fetch_deliv
from scripts import reconcile_universe as rec
from strategies import _atm_iv, _delivery, _eq_data, _oi_signal

OLD, NEW = "ICICIPRULI", "ICICILIFE"
D1, D2 = "2026-10-22", "2026-10-23"


def test_archive_names_work_from_either_ticker():
    assert U.archive_names([OLD]) == U.archive_names([NEW]) == {OLD, NEW}
    assert U.archive_names(["INFY"]) == {"INFY"}


def test_every_alias_points_at_a_current_ticker():
    # canonical() is one hop: a second rename must rewrite the first entry.
    assert not set(U.SYMBOL_ALIASES.values()) & set(U.SYMBOL_ALIASES)


def test_a_universe_file_with_the_old_ticker_loads_the_new_one(tmp_path):
    # nifty200.csv lives on the host and is not updated by a deploy.
    f = tmp_path / "nifty200.csv"
    f.write_text(f"symbol\n{OLD}\nINFY\n")
    assert _eq_data.load_universe(f) == [NEW, "INFY"]


def _ohlcv(day, px):
    return pd.DataFrame({"date": pd.to_datetime([day]), "open": px, "high": px,
                         "low": px, "close": px, "volume": 10})


def test_equity_cache_joins_both_tables(tmp_path, monkeypatch):
    monkeypatch.setattr(_eq_data, "EQ_CACHE_DIR", tmp_path)
    _ohlcv(D1, 431.0).to_parquet(tmp_path / f"{OLD}.parquet")
    _ohlcv(D2, 422.2).to_parquet(tmp_path / f"{NEW}.parquet")
    out = _eq_data.load_equity_panel([NEW], source="cache")
    assert out["close"].tolist() == [431.0, 422.2]
    assert set(out["symbol"]) == {NEW}


@pytest.fixture
def fo_dir(tmp_path):
    for day, sym, px in ((D1, OLD, 431.0), (D2, NEW, 422.2)):
        pd.DataFrame([{"TradDt": day, "FinInstrmTp": "STF", "TckrSymb": sym,
                       "XpryDt": "2026-10-27", "OpnPric": px, "HghPric": px, "LwPric": px,
                       "ClsPric": px, "TtlTradgVol": 2, "NewBrdLotQty": 925,
                       "OpnIntrst": 100}]).to_csv(
            tmp_path / f"bhavcopy_fo_{day.replace('-', '')}.csv", index=False)
    return tmp_path


def test_futures_proxy_and_open_interest_read_through_the_rename(fo_dir):
    # The OI signal compares with N sessions ago: split history reads NEUTRAL.
    proxy = _eq_data._load_stf_proxy([NEW], raw_dir=fo_dir)
    oi = _oi_signal.load_total_oi([NEW], raw_dir=fo_dir)
    for out in (proxy, oi):
        assert out["symbol"].tolist() == [NEW, NEW]
        assert out["close"].tolist() == [431.0, 422.2]


def test_iv_percentile_ranks_against_the_old_tickers_sessions(tmp_path):
    days = pd.bdate_range(end=D2, periods=130)
    cached = pd.DataFrame({"date": days, "symbol": [OLD] * 100 + [NEW] * 30,
                           "atm_iv": [0.2] * 130})
    path = tmp_path / "panel.parquet"
    cached.to_parquet(path)
    panel = _atm_iv.build_panel(panel_path=path, raw_dir=tmp_path)
    asof = days[-1] + pd.Timedelta(days=1)
    assert _atm_iv.iv_percentile(cached, NEW, 0.3, asof) is None, "the bug"
    assert _atm_iv.iv_percentile(panel, NEW, 0.3, asof) == 100.0


@pytest.mark.parametrize("universe", [[NEW], None])
def test_delivery_panel_joins_both_tables(tmp_path, universe):
    for day, sym in ((D1, OLD), (D2, NEW)):
        pd.DataFrame({"date": pd.to_datetime([day]), "traded_qty": 10, "deliv_qty": 5,
                      "deliv_per": 50.0}).to_parquet(tmp_path / f"{sym}.parquet")
    out = _delivery.load_delivery_panel(universe, cache_dir=tmp_path)
    assert out["symbol"].tolist() == [NEW, NEW]


@pytest.mark.parametrize("listed", [OLD, NEW])
def test_fetchers_file_either_ticker_under_the_current_one(listed):
    # With the old name in nifty200.csv the daily fetch matched nothing at all
    # from the rename on.
    for sym, day in ((OLD, D1), (NEW, D2)):
        d = pd.Timestamp(day).to_pydatetime()
        eq = pd.DataFrame([{"TckrSymb": sym, "SctySrs": "EQ", "OpnPric": 1, "HghPric": 1,
                            "LwPric": 1, "ClsPric": 1, "TtlTradgVol": 1}])
        dl = pd.DataFrame([{c: 1 for c in fetch_deliv.REQUIRED_COLS}
                           | {"SYMBOL": sym, "SERIES": "EQ"}])
        assert fetch_bhavcopy_eq._parse_eq_day(eq, d, {listed})["symbol"].tolist() == [NEW]
        assert fetch_deliv._parse_deliv_day(dl, d, {listed})["symbol"].tolist() == [NEW]


def test_a_results_meeting_filed_before_the_rename_is_found(tmp_path):
    (tmp_path / "2026-10.json").write_text(
        f'[{{"bm_symbol": "{OLD}", "bm_date": "27-Oct-2026", "bm_purpose": '
        '"Financial Results", "bm_desc": "to consider financial results", '
        '"bm_timestamp": "10-Oct-2026 10:00:00"}]')
    cal = fetch_board_meetings.load_results_calendar(tmp_path)
    assert cal["symbol"].tolist() == [NEW]


class TestNextRenameIsReported:
    BOARD = {NEW, "TMPV", "NEWCO"}

    def test_only_a_rename_nobody_handled(self):
        changes = [(OLD, NEW, date(2026, 10, 23)),             # aliased
                   ("TATAMOTORS", "TMPV", date(2025, 10, 24)),  # judged: demerger
                   ("OLDCO", "NEWCO", date(2027, 1, 5)),
                   ("SMALL", "SMALLER", date(2027, 1, 5)),      # not on the board
                   ("ANCIENT", "NEWCO", date(2010, 1, 1))]      # before our archives
        assert rec.unhandled_renames(changes, self.BOARD) == ["OLDCO -> NEWCO (2027-01-05)"]

    def test_nse_file_with_a_comma_in_the_company_name(self, monkeypatch):
        import requests

        class _Resp:
            content = (b'"Foo, Bar Limited",OLDCO,NEWCO,05-JAN-2027\nbad row\n')

            def raise_for_status(self):
                pass
        monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp())
        assert rec.fetch_symbol_changes() == [("OLDCO", "NEWCO", date(2027, 1, 5))]
