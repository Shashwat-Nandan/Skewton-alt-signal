"""The operator's one-pair, one-day half-life exception. It puts a pair the
quality floor refused onto the live path, so it must relax that one limit for
that one pair on that one day, and nothing else."""
from __future__ import annotations

import json
import logging
from datetime import date

import pandas as pd
import pytest

import runners.run_paper_pairs as r

LOG = logging.getLogger("t")
DAY = date(2027, 1, 1)


def _row(a, b, hl=2.0, corr=0.9, p=0.01, beta=0.5):
    return {"symbol_a": a, "symbol_b": b, "correlation": corr, "hedge_ratio": beta,
            "coint_pvalue": p, "half_life_days": hl, "spread_vol_pct": 5.0,
            "latest_z_score": 0.0}


def _picks(tmp_path, rows, *, exc=("CIPLA", "SUNPHARMA"), limit=6.0, top=12, seed=None):
    csv = tmp_path / "c.csv"
    pd.DataFrame(rows).to_csv(csv, index=False)
    e = exc and {"pair": r.pair_id(*exc), "max_half_life_days": limit}
    out = set()
    picks = r.select_pairs(top, LOG, candidates_path=csv, max_age_days=0, max_pvalue=0.05,
                           seed_leg_count=seed, reentry_pairs=out, halflife_exception=e)
    return [f"{a}/{b}" for a, b in zip(picks["symbol_a"], picks["symbol_b"])], out


NORMAL = [_row("AAA", "BBB"), _row("CCC", "DDD", hl=3.0)]
SLOW = _row("CIPLA", "SUNPHARMA", hl=5.9, p=0.027)


def test_the_named_pair_is_added_after_the_normal_picks(tmp_path):
    before, _ = _picks(tmp_path, NORMAL + [SLOW], exc=None)
    assert before == ["AAA/BBB", "CCC/DDD"]
    after, reentry = _picks(tmp_path, NORMAL + [SLOW, _row("EEE", "FFF", hl=5.9)])
    assert after == before + ["CIPLA/SUNPHARMA"]      # and not the other slow pair
    assert reentry == set()


def test_it_works_when_the_screen_lists_the_pair_the_other_way_round(tmp_path):
    assert _picks(tmp_path, [_row("SUNPHARMA", "CIPLA", hl=5.9)])[0] == ["SUNPHARMA/CIPLA"]


@pytest.mark.parametrize("bad", [
    {"corr": 0.74}, {"p": 0.051}, {"beta": -0.5}, {"hl": 6.1}, {"hl": float("nan")},
    {"corr": float("nan")}, {"p": float("nan")}])
def test_every_other_rule_still_refuses_the_pair(tmp_path, bad):
    row = _row("CIPLA", "SUNPHARMA", **{"hl": 5.9, **bad})
    assert _picks(tmp_path, NORMAL + [row])[0] == ["AAA/BBB", "CCC/DDD"]


def test_it_respects_the_leg_cap_and_the_number_of_places(tmp_path):
    # Two SUNPHARMA pairs already picked here, or held by the other runner.
    picked = [_row("SUNPHARMA", "AAA"), _row("BBB", "SUNPHARMA")]
    assert len(_picks(tmp_path, picked + [SLOW])[0]) == 2
    assert len(_picks(tmp_path, NORMAL + [SLOW], seed={"SUNPHARMA": 2})[0]) == 2
    assert len(_picks(tmp_path, NORMAL + [SLOW], top=2)[0]) == 2


def _load(tmp_path, monkeypatch, content, today=DAY):
    monkeypatch.setattr(r, "DATA_CACHE", tmp_path)
    r.halflife_exception_path("persistent").write_text(
        content if isinstance(content, str) else json.dumps(content))
    return r.load_halflife_exception("persistent", today, 7, LOG)


GOOD = {"date": "2027-01-01", "pair": ["CIPLA", "SUNPHARMA"], "max_half_life_days": 6}


def test_the_file_counts_on_its_own_date_and_for_its_own_runner(tmp_path, monkeypatch):
    assert _load(tmp_path, monkeypatch, GOOD) == {
        "pair": r.pair_id("CIPLA", "SUNPHARMA"), "max_half_life_days": 6.0}
    assert r.load_halflife_exception("baseline", DAY, 7, LOG) is None
    # Left behind on disk, it must not admit the pair again on the next session.
    assert _load(tmp_path, monkeypatch, GOOD, today=date(2027, 1, 4)) is None


@pytest.mark.parametrize("content", [
    "{not json", "[]", {}, {**GOOD, "date": None}, {**GOOD, "pair": ["CIPLA"]},
    {**GOOD, "pair": ["CIPLA", "CIPLA"]}, {**GOOD, "max_half_life_days": 7.5},
    {**GOOD, "max_half_life_days": 0}, {**GOOD, "max_half_life_days": float("nan")}])
def test_a_bad_file_means_no_exception_and_never_stops_the_runner(tmp_path, monkeypatch, content):
    """A failed start leaves held pairs without stops, and its crash handling
    latches HALT_ALL for every runner."""
    assert _load(tmp_path, monkeypatch, content) is None


def test_the_start_up_path_reads_the_file(tmp_path, monkeypatch):
    """Without this wiring the file would be silently ignored."""
    from types import SimpleNamespace
    _load(tmp_path, monkeypatch, {**GOOD, "date": r.datetime.now().date().isoformat()})
    csv = tmp_path / "c.csv"
    pd.DataFrame(NORMAL + [SLOW]).to_csv(csv, index=False)
    args = SimpleNamespace(top=12, candidates=str(csv), max_csv_age_days=0,
                           quality_max_pvalue=0.05, system="persistent", max_holding_days=7)
    picks = r.select_pairs_or_manage_only(args, LOG, seed_leg_count=None, reentry_pairs=set())
    assert list(picks["symbol_a"]) == ["AAA", "CCC", "CIPLA"]
