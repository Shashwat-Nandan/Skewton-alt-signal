"""
Pair Screener — Find Cointegrated Stock-Futures Pairs from NSE F&O Bhavcopy
============================================================================

Reads cached F&O bhavcopy CSVs (data_cache/bhavcopy_raw/), extracts the
front-month single-stock-futures (STF) close-price series for the NIFTY 50
universe, then runs Engle-Granger cointegration on every pair. Ranks
surviving pairs by p-value + half-life of mean reversion + spread vol so
the top of the list is both statistically robust *and* tradeable.

Output:
  data_cache/pair_candidates.csv — one row per qualifying pair with
  hedge ratio, p-value, half-life (days), spread vol (% of mean), and a
  composite rank score (lower = better).

Usage:
  python -m core.screen_pairs
  python -m core.screen_pairs --top 20 --min-coverage 0.85
  python -m core.screen_pairs --universe my_symbols.txt
"""
from __future__ import annotations

import argparse
import logging
import sys
from collections import defaultdict
from itertools import combinations
from pathlib import Path
from typing import Dict, List, Tuple

import numpy as np
import pandas as pd

from core.data_cache_io import find_tables, read_table
from statsmodels.regression.linear_model import OLS
from statsmodels.tools import add_constant
from statsmodels.tsa.stattools import coint

logger = logging.getLogger(__name__)

CACHE_DIR = Path("./data_cache")
RAW_DIR = CACHE_DIR / "bhavcopy_raw"
OUTPUT_PATH = CACHE_DIR / "pair_candidates.csv"

# Trailing window used both to drop symbols that have fallen off the tape and
# to decide whether a universe symbol is still resolvable. One number: a
# symbol dropped for tail coverage and a symbol reported as gone should be
# judged over the same window.
_TAIL_DAYS = 30

# NIFTY 50 constituents (snapshot, last reconciled 2026-09-09 — issue #226).
#
# This is the repo's canonical universe: the calendar/arbitrage strategies,
# the pair screener below (whose output feeds the LIVE pair book) and three
# market_data fetchers all read it. Symbols missing from the bhavcopy are
# still skipped rather than fatal, but they are no longer SILENT — every
# consumer now reports them via core.universe.report_unresolved(), because a
# dead ticker looked exactly like a quiet one and two of them survived here
# for 10.5 and 6.4 months.
#
# Corporate actions belong in core/universe.py, not in edits to this list's
# history: a rename gets a SYMBOL_ALIASES entry (history carries over), a split
# or bonus gets a PRICE_FACTORS entry (earlier prices are restated), a demerger
# gets a HISTORY_START cutoff (history does not).
# Reconciled weekly by scripts/reconcile_universe.py, which reports both
# departures and newly-listed F&O names.
NIFTY_50 = [
    "RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "HINDUNILVR", "ITC",
    "LT", "KOTAKBANK", "SBIN", "BHARTIARTL", "BAJFINANCE", "ASIANPAINT",
    "AXISBANK", "MARUTI", "M&M", "SUNPHARMA", "NESTLEIND", "ULTRACEMCO",
    "TITAN", "HCLTECH", "WIPRO", "ADANIENT", "ADANIPORTS", "NTPC",
    "POWERGRID", "ONGC", "COALINDIA", "JSWSTEEL", "TATASTEEL", "HINDALCO",
    "BAJAJFINSV", "BAJAJ-AUTO", "BRITANNIA", "DRREDDY", "CIPLA", "EICHERMOT",
    "GRASIM", "HEROMOTOCO", "BPCL", "INDUSINDBK", "DIVISLAB", "APOLLOHOSP",
    "TECHM", "SHRIRAMFIN", "TATACONSUM", "LTM", "HDFCLIFE", "SBILIFE",
    "TMPV",
]


def load_front_month_panel(
    universe: List[str],
    raw_dir: Path = RAW_DIR,
    min_coverage: float = 0.80,
) -> pd.DataFrame:
    """
    Build a wide DataFrame (rows=trading dates, cols=symbols) of front-month
    single-stock-futures close prices.

    Front-month rule: for each (date, symbol), keep the row whose XpryDt is
    the smallest value strictly >= the trading date. On expiry day this is
    today's contract; the next day it rolls to next month automatically.

    Drops symbols whose coverage (non-NaN trading days / total trading days)
    is below `min_coverage`.
    """
    files = find_tables(raw_dir, "bhavcopy_fo_*")
    if not files:
        raise RuntimeError(f"No bhavcopy tables found in {raw_dir}")
    logger.info("Reading %d bhavcopy files from %s", len(files), raw_dir)

    # Load rows for retired tickers too: a renamed symbol's history lives
    # under its OLD name in the archive, and apply_wide() merges the two
    # columns below (issue #226).
    from core import universe as universe_mod
    universe_set = set(universe) | {
        old_sym for old_sym, new_sym in universe_mod.SYMBOL_ALIASES.items()
        if new_sym in set(universe)
    }
    rows = []
    for f in files:
        df = read_table(
            f,
            usecols=["TradDt", "FinInstrmTp", "TckrSymb", "XpryDt", "ClsPric"],
            dtype={"TckrSymb": str, "FinInstrmTp": str},
        )
        df = df[(df["FinInstrmTp"] == "STF") & (df["TckrSymb"].isin(universe_set))]
        if df.empty:
            continue
        df["TradDt"] = pd.to_datetime(df["TradDt"]).dt.date
        df["XpryDt"] = pd.to_datetime(df["XpryDt"]).dt.date
        df = df[df["XpryDt"] >= df["TradDt"]]  # drop already-expired rows
        # Front month per (date, symbol): min XpryDt
        idx = df.groupby(["TradDt", "TckrSymb"])["XpryDt"].idxmin()
        df = df.loc[idx, ["TradDt", "TckrSymb", "ClsPric"]]
        rows.append(df)

    if not rows:
        raise RuntimeError("No STF rows for the requested universe")

    long = pd.concat(rows, ignore_index=True)
    panel = long.pivot(index="TradDt", columns="TckrSymb", values="ClsPric").sort_index()
    panel.index = pd.to_datetime(panel.index)
    # Corporate actions BEFORE coverage is measured: a rename's two part-series
    # merge into one full-coverage column, pre-split prices are restated in
    # today's unit, and a demerger's pre-cutoff cells
    # become NaN so the coverage filter — not a truncating dropna — decides
    # whether the symbol has earned enough post-event history (issue #226).
    panel = universe_mod.apply_wide(panel)
    universe_mod.warn_suspected_splits(panel, "pair screener panel", log=logger)
    # Resolve against the RECENT TAIL, not the full-archive columns. A symbol
    # that traded for years and then stopped still HAS a column, so checking
    # `panel.columns` would have stayed silent for all 10.5 months of the
    # TATAMOTORS decay — the exact case this warning exists for (review of
    # PR #227). Only a symbol with zero rows in the whole archive (a typo)
    # would ever have fired it.
    _tail = panel.iloc[-_TAIL_DAYS:] if len(panel) >= _TAIL_DAYS else panel
    universe_mod.report_unresolved(
        universe, _tail.columns[_tail.notna().any()],
        f"pair screener panel (last {len(_tail)} sessions)", log=logger)

    n_days = len(panel)
    coverage = panel.notna().sum() / n_days
    keep = coverage[coverage >= min_coverage].index.tolist()
    dropped = sorted(set(panel.columns) - set(keep))
    if dropped:
        logger.info("Dropped %d symbols below %.0f%% coverage: %s",
                    len(dropped), min_coverage * 100, ", ".join(dropped))

    # Recent-tail coverage filter: a symbol can pass the full-window 80%
    # threshold while having dropped off the tape in the last few months
    # (e.g. LTIM had no STF rows from 2026-02-27 onward but still passed
    # the full-window filter on its prior ~450 days of data). With
    # dropna(how="any") below, a single such symbol truncates the panel
    # back to the day it disappeared. Apply the same coverage threshold
    # to the trailing TAIL_DAYS sessions to drop symbols that have fallen
    # off the tape, regardless of their long-window history.
    TAIL_DAYS = _TAIL_DAYS
    if n_days >= TAIL_DAYS and keep:
        tail = panel[keep].iloc[-TAIL_DAYS:]
        tail_coverage = tail.notna().sum() / TAIL_DAYS
        tail_keep = tail_coverage[tail_coverage >= min_coverage].index.tolist()
        tail_dropped = sorted(set(keep) - set(tail_keep))
        if tail_dropped:
            logger.info("Dropped %d symbols below %.0f%% coverage in last %d sessions: %s",
                        len(tail_dropped), min_coverage * 100, TAIL_DAYS,
                        ", ".join(tail_dropped))
        keep = tail_keep

    panel = panel[keep].dropna(how="any")
    logger.info("Final panel: %d trading days × %d symbols", len(panel), panel.shape[1])

    # Rule 12: surface a stale panel loudly. The screener silently used
    # data ending 2026-02-26 on 2026-05-17 because a per-symbol NaN
    # cliff truncated dropna(how="any") — the only signal downstream was
    # the last_data_date column. A trailing gap of >5 trading days from
    # the file system's latest bhavcopy almost certainly indicates a
    # data-pipeline problem worth investigating before trading.
    if len(panel) > 0:
        latest_bhav_date = max(
            pd.to_datetime(f.stem.removeprefix("bhavcopy_fo_"), format="%Y%m%d")
            for f in files
        )
        gap_days = (latest_bhav_date - panel.index[-1]).days
        if gap_days > 5:
            logger.warning(
                "Panel ends %s but latest bhavcopy is %s (gap=%dd) — "
                "one or more symbols may have fallen off the tape after "
                "the panel's last clean date. Investigate before trading.",
                panel.index[-1].date(), latest_bhav_date.date(), gap_days,
            )

    return panel


def _fit(y: np.ndarray, x: np.ndarray):
    """OLS y on x with intercept. Returns the fitted statsmodels result."""
    return OLS(y, add_constant(x)).fit()


def _hedge_ratio(y: np.ndarray, x: np.ndarray) -> float:
    """OLS slope of y on x with intercept (hedge ratio for the long leg)."""
    return float(_fit(y, x).params[1])


def _error_ratio(fit) -> float:
    """Varsity Ch. 10 Error Ratio = SE(intercept) / SE(regression).
    Lower ER → smaller intercept relative to residual scale → the y/x assignment
    where the regression is doing more of the explanatory work and the
    intercept is doing less. Used to pick which side is X vs Y when both
    directions are statistically plausible."""
    se_intercept = float(fit.bse[0])      # intercept is at index 0 (add_constant prepends)
    se_regression = float(np.sqrt(fit.scale))
    if se_regression == 0:
        return float("inf")
    return se_intercept / se_regression


def _half_life(spread: np.ndarray) -> float:
    """
    Half-life of mean reversion via AR(1) on the spread:
      ΔS_t = α + φ * S_{t-1} + ε   →   half-life = -ln(2) / ln(1 + φ)
    Returns +inf if the spread is non-mean-reverting (φ >= 0).
    """
    s = spread - spread.mean()
    s_lag = s[:-1]
    delta_s = s[1:] - s[:-1]
    if len(s_lag) < 2:
        return float("inf")
    phi = float(OLS(delta_s, add_constant(s_lag)).fit().params[1])
    if phi >= 0:
        return float("inf")
    return float(-np.log(2) / np.log(1 + phi))


def _choose_direction(panel: pd.DataFrame, raw_a: str, raw_b: str):
    """Varsity Ch. 10 Error-Ratio direction choice: regress both ways and keep
    the orientation with the lower Error Ratio = SE(intercept)/SE(regression) —
    the cleaner residual. Returns (a, b, fit, error_ratio) for the chosen y=a on
    x=b. Shared by screen_pairs and screen_pairs_book (the latter previously
    recomputed the error ratio a third time when building its row)."""
    fit_ab = _fit(panel[raw_a].values, panel[raw_b].values)   # y=raw_a on x=raw_b
    fit_ba = _fit(panel[raw_b].values, panel[raw_a].values)   # y=raw_b on x=raw_a
    er_ab, er_ba = _error_ratio(fit_ab), _error_ratio(fit_ba)
    if er_ab <= er_ba:
        return raw_a, raw_b, fit_ab, er_ab
    return raw_b, raw_a, fit_ba, er_ba


BETA_SIGN_WINDOW_DAYS = 250
BETA_SIGN_STEP_DAYS = 5


def _beta_sign_agreement(panel: pd.DataFrame, a: str, b: str, *,
                         window: int = BETA_SIGN_WINDOW_DAYS,
                         step: int = BETA_SIGN_STEP_DAYS) -> float:
    """Fraction of rolling windows whose OLS slope has the SAME SIGN as the
    full-sample slope. 1.0 = the hedge never changes direction.

    A pair whose β flips sign is not cointegrated in any usable sense: the fit is
    re-estimating a relationship that isn't there, and the "hedge" points the
    wrong way for part of any holding period. The |β| guard cannot see this — it
    reads a single full-sample fit, which is an average over both regimes.

    Measured 2026-08-29: of 28 pairs the three pair systems actually traded, 26
    flipped sign across rolling windows (8/8 of those traded with both legs on
    the same side); `DRREDDY/HCLTECH` ranged −10.01 to +1.69. All passed |β|.

    Returns nan when the window does not fit the panel — NOT EVALUATED, never a
    passing score. `screen_pairs_persistent` screens ~130-day sub-windows, so a
    250-day stability window cannot be judged there; arming the gate for that
    path means lowering `beta_sign_window_days` too.
    """
    if a not in panel.columns or b not in panel.columns:
        return float("nan")
    y, x = panel[a].values, panel[b].values
    if len(x) < window + step:
        return float("nan")
    betas = [_hedge_ratio(y[i:i + window], x[i:i + window])
             for i in range(0, len(x) - window, step)]
    if len(betas) < 5:
        return float("nan")
    full = _hedge_ratio(y, x)
    return float(np.mean(np.sign(betas) == np.sign(full)))


def _pair_metrics_row(panel: pd.DataFrame, a: str, b: str, *, beta: float,
                      intercept: float, error_ratio: float, p_value: float,
                      correlation: float):
    """Build the per-pair diagnostics row shared by screen_pairs and
    screen_pairs_book (the ~17 columns the output CSV / candidate schema
    guarantee). Returns None when the average leg price is non-positive
    (degenerate spread normalization) so the caller skips the pair.

    `correlation` is passed in because the two screeners derive it differently
    (screen_pairs from the |corr| matrix it already built for its prefilter;
    screen_pairs_book from a signed np.corrcoef) — kept as-is to avoid any
    behaviour change. Callers add screener-specific keys (e.g. `npd`) after."""
    ya, yb = panel[a].values, panel[b].values
    spread = ya - beta * yb
    spread_mean = float(np.mean(spread))
    spread_std = float(np.std(spread))
    # Normalize spread vol by average leg price (a tradeable-move proxy).
    # Coefficient of variation (std/mean) blows up when the OLS hedge produces a
    # spread that oscillates around zero — common for pairs with similar absolute
    # price levels.
    avg_leg_price = (float(np.mean(ya)) + abs(beta) * float(np.mean(yb))) / 2.0
    if avg_leg_price <= 0:
        return None
    latest_spread = float(spread[-1])
    return {
        "symbol_a": a,
        "symbol_b": b,
        "correlation": correlation,
        "hedge_ratio": beta,
        # Direction-stability of the hedge across rolling windows (see
        # _beta_sign_agreement). Always emitted so a threshold can be chosen
        # from real data; the gate itself is off unless armed.
        "beta_sign_agreement": _beta_sign_agreement(panel, a, b),
        "intercept": intercept,
        "error_ratio": error_ratio,
        "coint_pvalue": float(p_value),
        "half_life_days": _half_life(spread),
        "spread_vol_pct": spread_std / avg_leg_price * 100,
        "spread_mean": spread_mean,
        "spread_std": spread_std,
        "latest_spread": latest_spread,
        "latest_z_score": (
            (latest_spread - spread_mean) / spread_std if spread_std > 0 else None
        ),
        "last_close_a": float(ya[-1]),
        "last_close_b": float(yb[-1]),
        "last_data_date": panel.index[-1].strftime("%Y-%m-%d"),
        "n_obs": len(panel),
    }


def _composite_rank(df: pd.DataFrame) -> pd.Series:
    """Composite selection score (lower = better): low coint p-value + low
    half-life + high spread vol, each as a scale-free percentile rank, averaged.
    Single definition shared by screen_pairs, screen_pairs_book (rank_by=
    'composite'), and screen_pairs_persistent so a rank tweak lands in one place."""
    p_rank = df["coint_pvalue"].rank(pct=True)               # lower better
    hl_rank = df["half_life_days"].rank(pct=True)            # lower better
    vol_rank = (-df["spread_vol_pct"]).rank(pct=True)        # higher vol → lower rank
    return (p_rank + hl_rank + vol_rank) / 3.0


def screen_pairs(
    panel: pd.DataFrame,
    p_threshold: float = 0.05,
    min_correlation: float = 0.5,
    min_hedge_ratio: float = 0.1,
    max_hedge_ratio: float = 10.0,
    min_beta_sign_agreement: float = 0.0,
) -> pd.DataFrame:
    """
    Run pairwise Engle-Granger cointegration and return one row per
    qualifying pair with diagnostics.

    Pre-filter: skip pairs whose Pearson correlation is below
    `min_correlation` — uncorrelated series rarely cointegrate, and the
    coint() call dominates runtime.

    Tradeable-β filter: skip pairs whose |β| is outside
    [min_hedge_ratio, max_hedge_ratio]. Defaults match
    `strategies.pair_trading.HEDGE_RATIO_MIN`/`HEDGE_RATIO_MAX` so the
    output CSV is always consumable by that strategy without further
    filtering on the consumer side.

    Hedge-direction-stability filter: skip pairs whose `beta_sign_agreement`
    (fraction of rolling windows agreeing in sign with the full-sample β) is
    below `min_beta_sign_agreement`. **Default 0.0 = OFF**, so the tradeable
    universe is unchanged unless the operator arms it — the static system's
    candidates feed a LIVE money runner. The diagnostic column is emitted
    regardless, so a threshold can be chosen from real data rather than guessed.

    Reference points, re-screening the 2026-08-29 panel (30 pairs pass the
    existing coint/|β| gates; median agreement 1.00, min 0.44):
        ≥0.70 → 27 pairs, 1 of 4 same-side survives
        ≥0.80 → 25 pairs, 1 of 4 same-side survives
        ≥0.90 → 22 pairs, 0 same-side survive
    Note a *stricter* zero-flip criterion on a shorter 120-day window dropped
    every pair, so the window and threshold have to be chosen together — this is
    a graded score, not a binary "is cointegrated".
    Pairs whose window does not fit (nan) are NOT dropped, but are counted and
    logged — a filter that cannot be evaluated must not silently pass as one
    that was.
    """
    symbols = panel.columns.tolist()
    n_pairs = len(symbols) * (len(symbols) - 1) // 2
    logger.info("Screening %d pairs across %d symbols (%d trading days)",
                n_pairs, len(symbols), len(panel))

    corr = panel.corr().abs()

    skipped_beta = 0
    skipped_sign = 0
    unjudged = 0
    results = []
    for raw_a, raw_b in combinations(symbols, 2):
        if corr.loc[raw_a, raw_b] < min_correlation:
            continue
        # Error-Ratio direction choice (Varsity Ch. 10): without it,
        # combinations() would lock in statistically-arbitrary alphabetical order.
        a, b, fit, error_ratio = _choose_direction(panel, raw_a, raw_b)

        ya = panel[a].values
        yb = panel[b].values
        try:
            _, p_value, _ = coint(ya, yb)
        except Exception as e:
            logger.debug("coint failed for %s/%s: %s", a, b, e)
            continue
        if p_value > p_threshold:
            continue

        beta = float(fit.params[1])
        if not min_hedge_ratio <= abs(beta) <= max_hedge_ratio:
            skipped_beta += 1
            logger.debug(
                "Skipped %s/%s: |β|=%.4f outside [%.2f, %.2f]",
                a, b, abs(beta), min_hedge_ratio, max_hedge_ratio,
            )
            continue
        row = _pair_metrics_row(
            panel, a, b, beta=beta, intercept=float(fit.params[0]),
            error_ratio=error_ratio, p_value=p_value,
            correlation=float(corr.loc[a, b]),
        )
        if row is None:      # degenerate avg leg price
            continue
        agree = row["beta_sign_agreement"]
        if min_beta_sign_agreement > 0 and not (agree != agree):  # nan = not evaluated
            if agree < min_beta_sign_agreement:
                skipped_sign += 1
                continue
        elif min_beta_sign_agreement > 0:
            unjudged += 1
        results.append(row)

    if skipped_sign or unjudged:
        logger.info(
            "Hedge-direction gate (min_beta_sign_agreement=%.2f): dropped %d "
            "pair(s); %d could not be evaluated (window did not fit) and were "
            "kept", min_beta_sign_agreement, skipped_sign, unjudged)
    if skipped_beta:
        logger.info("Skipped %d pair(s) with |β| outside [%.2f, %.2f]",
                    skipped_beta, min_hedge_ratio, max_hedge_ratio)

    if not results:
        logger.warning("No pairs passed p-value %.3f and correlation %.2f filters",
                       p_threshold, min_correlation)
        return pd.DataFrame()

    df = pd.DataFrame(results)
    df["rank_score"] = _composite_rank(df)
    df = df.sort_values("rank_score").reset_index(drop=True)
    return df


def _npd(ya: np.ndarray, yb: np.ndarray) -> float:
    """Normalized Price Distance (Gatev et al. 2006; Palomar §15.4.1):
    Σ(p̃_a − p̃_b)² with p̃ = p / p₀. Lower = the two normalized price paths track
    more closely = a better pairs-trading candidate (the book's cheap prescreen)."""
    pa = ya / ya[0]
    pb = yb / yb[0]
    return float(np.sum((pa - pb) ** 2))


def screen_pairs_book(
    panel: pd.DataFrame,
    p_threshold: float = 0.05,
    npd_prescreen_keep: int = 150,
    min_hedge_ratio: float = 0.1,
    max_hedge_ratio: float = 10.0,
    rank_by: str = "npd",
    min_beta_sign_agreement: float = 0.0,
) -> pd.DataFrame:
    """Pair selection per Palomar Ch.15 §15.4 — the KALMAN system's selection,
    deliberately distinct from `screen_pairs`' composite ranking (which the static
    system uses; left untouched). Three steps, matching the book:
      1. PRESCREEN by Normalized Price Distance (§15.4.1) — keep the
         `npd_prescreen_keep` pairs whose normalized price paths track closest.
         The book uses NPD, not correlation ("it is the cointegration that matters,
         and not the correlation", p. 411).
      2. GATE by the cointegration test (Engle–Granger, §15.4.2): keep p<p_threshold.
      3. RANK by `rank_by`: "npd" (book — price-path proximity) or "composite"
         (the static system's p-value/half-life/vol score). The A/B showed pure
         NPD ranking over-trades low-vol pairs on NIFTY, so "composite" keeps the
         book's NPD DISCOVERY but the vol-aware ranking that beats costs.
    `min_beta_sign_agreement` gates on hedge-direction stability exactly as in
    `screen_pairs` (default 0.0 = OFF; see that docstring). The kalman system
    fits γ on LOG prices while this screen fits raw, but the sign-agreement
    measured either way was identical across the 2026-08-29 universe.

    Output columns match `screen_pairs` (downstream unchanged) plus `npd`;
    rank_score follows `rank_by` so existing `.sort_values('rank_score')`
    consumers get the chosen order. See tasks/kalman-pairs-rebase-plan.md."""
    symbols = panel.columns.tolist()
    # 1. NPD prescreen over all pairs (cheap), keep the closest-tracking ones.
    npds = []
    for a, b in combinations(symbols, 2):
        ya, yb = panel[a].values, panel[b].values
        if len(ya) == 0 or ya[0] <= 0 or yb[0] <= 0:
            continue
        npds.append((a, b, _npd(ya, yb)))
    npds.sort(key=lambda t: t[2])
    candidates = npds[:npd_prescreen_keep]
    logger.info("screen_pairs_book: NPD prescreen kept %d of %d pairs",
                len(candidates), len(npds))

    results = []
    skipped_sign = 0
    unjudged = 0
    for a0, b0, npd in candidates:
        # Same Error-Ratio direction choice + per-pair metrics as screen_pairs
        # (shared helpers — parity guaranteed). Book differs only in the NPD
        # prescreen above, the signed correlation, and the added `npd` column.
        a, b, fit, error_ratio = _choose_direction(panel, a0, b0)
        ya, yb = panel[a].values, panel[b].values
        # 2. Cointegration gate.
        try:
            _, p_value, _ = coint(ya, yb)
        except Exception as e:
            logger.debug("coint failed for %s/%s: %s", a, b, e)
            continue
        if p_value > p_threshold:
            continue
        beta = float(fit.params[1])
        if not min_hedge_ratio <= abs(beta) <= max_hedge_ratio:
            continue
        row = _pair_metrics_row(
            panel, a, b, beta=beta, intercept=float(fit.params[0]),
            error_ratio=error_ratio, p_value=p_value,
            correlation=float(np.corrcoef(ya, yb)[0, 1]),   # signed (book)
        )
        if row is None:      # degenerate avg leg price
            continue
        agree = row["beta_sign_agreement"]
        if min_beta_sign_agreement > 0:
            if agree != agree:                     # nan = not evaluated
                unjudged += 1
            elif agree < min_beta_sign_agreement:
                skipped_sign += 1
                continue
        row["npd"] = npd
        results.append(row)
    if skipped_sign or unjudged:
        logger.info(
            "screen_pairs_book: hedge-direction gate "
            "(min_beta_sign_agreement=%.2f) dropped %d pair(s); %d could not be "
            "evaluated (window did not fit) and were kept",
            min_beta_sign_agreement, skipped_sign, unjudged)
    if not results:
        logger.warning("screen_pairs_book: no pairs passed NPD prescreen + "
                       "coint p<%.3f", p_threshold)
        return pd.DataFrame()
    df = pd.DataFrame(results)
    if rank_by == "composite":
        df["rank_score"] = _composite_rank(df)
    else:
        df["rank_score"] = df["npd"]            # rank by NPD ascending
    return df.sort_values("rank_score").reset_index(drop=True)


def screen_pairs_persistent(
    panel: pd.DataFrame,
    *,
    min_persistence: int,
    window_days: int = 130,
    step_days: int = 45,
    p_threshold: float = 0.05,
    min_correlation: float = 0.5,
    min_hedge_ratio: float = 0.1,
    max_hedge_ratio: float = 10.0,
) -> pd.DataFrame:
    """Rolling-window cointegration screen. A pair is admitted only if it
    passes `p<p_threshold` in ≥`min_persistence` of the rolling windows.

    Per-pair stats (β, p, half-life, latest_z, etc.) are taken from the
    MOST RECENT window where the pair passed, so the runner trades against
    the current cointegration parameters, not a stale window's.

    Backed by 2026-05-17 verification: across three OOS test windows
    (W4/W5/W7 spanning Feb 2025 → Feb 2026), pairs admitted under
    min_persistence=2 produced 22/23 profitable pair-windows and ₹1.73M
    aggregate net. Same pairs under the single-window screener collapsed
    to -₹450k on the worst slice. See tasks/todo.md (2026-05-17 entry).
    """
    end = len(panel)
    windows: List[Tuple[int, int]] = []
    while end - window_days >= 0:
        windows.append((end - window_days, end))
        end -= step_days
    windows.reverse()

    if len(windows) < min_persistence:
        logger.error(
            "Only %d rolling windows fit (window=%dd, step=%dd, panel=%dd) — "
            "need ≥%d for min_persistence=%d. Either lower min_persistence, "
            "shrink window_days/step_days, or fetch more bhavcopy history.",
            len(windows), window_days, step_days, len(panel),
            min_persistence, min_persistence,
        )
        return pd.DataFrame()

    logger.info(
        "Persistence screen: %d rolling windows × %dd, step %dd, min_persistence=%d",
        len(windows), window_days, step_days, min_persistence,
    )

    # pair_key -> {window_idx: row_dict}
    pair_results: Dict[Tuple[str, str], Dict[int, dict]] = defaultdict(dict)
    for i, (s, e) in enumerate(windows):
        sub = panel.iloc[s:e]
        screened = screen_pairs(
            sub,
            p_threshold=p_threshold,
            min_correlation=min_correlation,
            min_hedge_ratio=min_hedge_ratio,
            max_hedge_ratio=max_hedge_ratio,
        )
        for _, r in screened.iterrows():
            pair_results[(r["symbol_a"], r["symbol_b"])][i] = r.to_dict()
        logger.info(
            "  W%d: %s → %s — %d pairs passed",
            i, sub.index[0].date(), sub.index[-1].date(), len(screened),
        )

    # The most recent window IS the "current" cointegration test. A pair that
    # passed in W0/W3 but not W_last is not currently cointegrating — admitting
    # it would have the runner trade on stale hedge ratios. So the admission
    # rule is: pass in the latest window AND in ≥(min_persistence-1) prior
    # windows. Mirrors the OOS verification of 2026-05-17.
    last_w = len(windows) - 1
    rows = []
    for (a, b), window_rows in pair_results.items():
        if last_w not in window_rows:
            continue
        if len(window_rows) < min_persistence:
            continue
        row = dict(window_rows[last_w])
        row["persistence_count"] = len(window_rows)
        row["persistence_windows"] = ",".join(str(w) for w in sorted(window_rows.keys()))
        rows.append(row)

    if not rows:
        logger.warning(
            "No pairs passed in ≥%d windows out of %d. "
            "The universe may have no durable cointegration on this lookback — "
            "consider lowering min_persistence or running an alternative strategy.",
            min_persistence, len(windows),
        )
        return pd.DataFrame()

    df = pd.DataFrame(rows)
    # Same composite rank_score as single-window screen (uses LATEST window's
    # stats). Persistence is a separate admission filter, not a rank component —
    # the runner's classify_pair_candidates does its own composite rerank, and
    # we want the downstream code to see a familiar shape.
    df = drop_untradeable_candidates(df)
    if df.empty:
        logger.warning("No persistent pair has β > 0 and corr >= %.2f", QUALITY_MIN_CORR)
        return df

    logger.info(
        "Persistence screen admitted %d pair(s) (≥%d / %d windows)",
        len(df), min_persistence, len(windows),
    )
    return df


def main():
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)-8s %(message)s")

    p = argparse.ArgumentParser(description="Screen NIFTY 50 stock-futures pairs")
    p.add_argument("--top", type=int, default=25,
                   help="Print this many top candidates (default: 25)")
    p.add_argument("--min-coverage", type=float, default=0.80,
                   help="Drop symbols with fewer than this fraction of trading days (default: 0.80)")
    p.add_argument("--p-threshold", type=float, default=0.05,
                   help="Cointegration p-value cutoff (default: 0.05)")
    p.add_argument("--min-correlation", type=float, default=0.5,
                   help="Pre-filter: skip pairs below this |Pearson| (default: 0.5)")
    p.add_argument("--min-hedge-ratio", type=float, default=0.1,
                   help="Skip pairs with |β| below this (default: 0.1, matches strategy floor)")
    p.add_argument("--max-hedge-ratio", type=float, default=10.0,
                   help="Skip pairs with |β| above this (default: 10.0, matches strategy ceiling)")
    p.add_argument("--universe", type=str, default=None,
                   help="Path to a newline-separated symbol list (default: NIFTY 50)")
    p.add_argument("--output", type=str, default=str(OUTPUT_PATH),
                   help=f"Output CSV path (default: {OUTPUT_PATH})")
    p.add_argument("--window-days", type=int, default=130,
                   help="Baseline (single-window) mode: take the trailing N "
                        "trading days of the panel for the cointegration fit "
                        "(default: 130, matches --persistence-window-days). "
                        "Pass 0 to disable and fit over the full panel. "
                        "Ignored in persistence mode.")
    p.add_argument("--persistence-min", type=int, default=None,
                   help="If set, switch to persistence mode: only emit pairs "
                        "that pass p<p_threshold in ≥M rolling windows. The "
                        "single-window screen is bypassed. Reproducibly admits "
                        "durably cointegrating pairs; see tasks/todo.md "
                        "(2026-05-17) for OOS validation results.")
    p.add_argument("--persistence-window-days", type=int, default=130,
                   help="Persistence-mode rolling window length (default: 130)")
    p.add_argument("--persistence-step-days", type=int, default=45,
                   help="Persistence-mode step between windows (default: 45)")
    args = p.parse_args()

    if args.universe:
        universe = [s.strip() for s in Path(args.universe).read_text().splitlines() if s.strip()]
    else:
        universe = NIFTY_50

    panel = load_front_month_panel(universe, min_coverage=args.min_coverage)
    if panel.shape[1] < 2:
        logger.error("Need at least 2 symbols with sufficient coverage; got %d",
                     panel.shape[1])
        return 1

    if args.persistence_min is not None:
        df = screen_pairs_persistent(
            panel,
            min_persistence=args.persistence_min,
            window_days=args.persistence_window_days,
            step_days=args.persistence_step_days,
            p_threshold=args.p_threshold,
            min_correlation=args.min_correlation,
            min_hedge_ratio=args.min_hedge_ratio,
            max_hedge_ratio=args.max_hedge_ratio,
        )
    else:
        # Trailing-window slice for the baseline fit. Without this, the
        # screener fits one cointegration over every bhavcopy file ever
        # cached (~503 days at time of writing), which absorbs years of
        # drift into the regression and inflates half-lives well past
        # the runtime quality floor (HL ≤ 5d). 130 matches
        # --persistence-window-days so baseline and persistence are
        # using comparable lookbacks.
        baseline_panel = panel
        if args.window_days > 0 and len(panel) > args.window_days:
            baseline_panel = panel.iloc[-args.window_days:]
            logger.info("Baseline window: trailing %d of %d trading days (%s → %s)",
                        args.window_days, len(panel),
                        baseline_panel.index[0].date(),
                        baseline_panel.index[-1].date())
        df = screen_pairs(
            baseline_panel,
            p_threshold=args.p_threshold,
            min_correlation=args.min_correlation,
            min_hedge_ratio=args.min_hedge_ratio,
            max_hedge_ratio=args.max_hedge_ratio,
        )
        df = drop_untradeable_candidates(df)

    # Replace in one step: a crash mid-write must not leave a truncated list.
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)

    def write_list() -> None:
        tmp = output.with_name(output.name + ".tmp")
        df.to_csv(tmp, index=False)
        tmp.replace(output)

    if df.empty:
        # The gate rejected every row (they carry columns): write the empty
        # list, or yesterday's rows, which today's data rejects, stay tradeable
        # until the age limit. No columns means the screen could not judge
        # (archive too shallow, nothing cointegrated): the old file stays.
        if len(df.columns):
            write_list()
            logger.error("No pair passes the gate; wrote an empty %s", output)
        else:
            logger.error("Screen produced nothing; %s left unchanged", output)
        # Persistent is the last step of the screen scripts and the live book's
        # list, so it fails loud. Baseline runs first under `set -e`: exit 1
        # there would stop the live list refreshing over a paper-only result.
        return 1 if args.persistence_min is not None else 0

    write_list()
    logger.info("Wrote %d candidates to %s", len(df), args.output)

    has_persistence = "persistence_count" in df.columns
    print()
    print(f"Top {min(args.top, len(df))} pair candidates "
          f"(of {len(df)} total passing filters)")
    print("=" * 110)
    pers_header = "  pers" if has_persistence else ""
    print(f"{'#':<3} {'Symbol A (Y)':<14} {'Symbol B (X)':<14} {'corr':>6} "
          f"{'β':>8} {'ER':>6} {'p-val':>8} {'half-life':>11} {'vol%':>7} {'score':>7}{pers_header}")
    print("-" * (110 + len(pers_header)))
    for i, row in df.head(args.top).iterrows():
        hl = f"{row['half_life_days']:.1f}d" if np.isfinite(row['half_life_days']) else "  inf "
        pers_cell = f"  {int(row['persistence_count']):>3d}" if has_persistence else ""
        print(f"{i+1:<3} {row['symbol_a']:<14} {row['symbol_b']:<14} "
              f"{row['correlation']:>6.3f} {row['hedge_ratio']:>8.3f} "
              f"{row['error_ratio']:>6.3f} "
              f"{row['coint_pvalue']:>8.4f} {hl:>11} "
              f"{row['spread_vol_pct']:>6.2f}% {row['rank_score']:>7.3f}{pers_cell}")
    print("=" * (110 + len(pers_header)))
    print(f"Saved to: {args.output}")
    return 0


# ──────────────────────────────────────────────────────────
# Candidate classification (audit 3.8: moved here from run_paper_pairs so
# backtests/sweeps can import the screen logic without importing the live
# runner). run_paper_pairs re-exports these for its own use + back-compat.
# ──────────────────────────────────────────────────────────

# Quality floor — pairs below any of these may be statistically cointegrated
# but are economically untradeable: half-life longer than max_holding_days
# rules out reversion in window; correlation below 0.75 means the relationship
# is too weak to anchor the spread (owner decision 2026-11-05, was 0.65); p above
# 0.025 (tighter than the screener's default 0.05) cuts the false-positive rate
# across a multi-pair book.
QUALITY_MIN_CORR = 0.75
QUALITY_MAX_HALFLIFE = 5.0   # days
QUALITY_MAX_PVALUE = 0.025

# Leg-concentration cap — no single symbol may participate in more than this
# many pairs in the book. Prevents one stock's idiosyncratic move from
# driving multiple positions' P&L in the same direction.
LEG_CONCENTRATION_CAP = 2


def _candidate_rule(df: pd.DataFrame) -> tuple[pd.Series, pd.Series]:
    """The owner's rule as two masks: (β > 0, corr >= QUALITY_MIN_CORR). The
    single definition behind the screen's gate and the runner's selection."""
    beta = pd.to_numeric(df["hedge_ratio"], errors="coerce")
    corr = pd.to_numeric(df["correlation"], errors="coerce")
    return beta > 0, corr >= QUALITY_MIN_CORR


def drop_untradeable_candidates(df: pd.DataFrame) -> pd.DataFrame:
    """Remove rows pair trading must never see: a negative hedge ratio, or
    correlation below QUALITY_MIN_CORR (owner decision 2026-11-05).

    Applied to the final candidate rows, not inside screen_pairs(): each
    rolling window of the persistence test keeps its own `min_correlation`
    prefilter, so this does not change what "persistent" means. `correlation`
    is |corr| of prices, but OLS β and corr share a sign on one window, so
    β > 0 and |corr| >= floor is signed corr >= floor. NaN is dropped.

    Survivors are re-ranked and sorted, so percentile scores are over the rows
    that are actually candidates."""
    if df.empty:
        return df
    beta_ok, corr_ok = _candidate_rule(df)
    keep = beta_ok & corr_ok
    if not keep.all():
        logger.info(
            "Candidate gate (β > 0, corr >= %.2f) dropped %d of %d: %s",
            QUALITY_MIN_CORR, int((~keep).sum()), len(df),
            ", ".join(f"{a}/{b}" for a, b in zip(df.loc[~keep, "symbol_a"],
                                                 df.loc[~keep, "symbol_b"])))
    kept = df[keep].copy()
    if kept.empty:
        return kept.reset_index(drop=True)
    kept["rank_score"] = _composite_rank(kept)
    return kept.sort_values("rank_score").reset_index(drop=True)


def classify_pair_candidates(
    df: pd.DataFrame,
    top: int,
    log: logging.Logger | None = None,
    *,
    exclude_symbols: set[str] | None = None,
    max_hedge_ratio: float | None = None,
    max_pvalue: float | None = None,
    seed_leg_count: dict[str, int] | None = None,
) -> pd.DataFrame:
    """Annotate every candidate row with its disposition under the four-pass
    runner logic (see `run_paper_pairs.select_pairs` for the passes).

    Adds three columns to a copy of `df`:
      - `select_score`: composite percentile-rank score (NaN if dropped by
         excluded/β/quality before scoring).
      - `processing_rank`: 1..N admit order (NaN if not admitted).
      - `skip_reason`: '' for admitted, otherwise one of {'excluded', 'beta',
         'quality', 'leg_cap', 'cutoff'}. 'beta' covers a negative hedge ratio.

    Optional rule overrides (defaults preserve live runner behavior):
      - `exclude_symbols`: skip any pair where either leg is in this set
         (skip_reason='excluded'). Used to blacklist e.g. Adani group when
         the OOS backtest flags them as a persistent drag.
      - `max_hedge_ratio`: override `HEDGE_RATIO_MAX` for the |β| upper
         bound. Used to tighten the tradeable hedge-ratio band beyond the
         strategy's defensive defaults.
      - `max_pvalue`: override `QUALITY_MAX_PVALUE` for the cointegration
         p-value ceiling. The persistent system passes 0.05 here: its CSV
         already cleared the persistence screen's p<0.05 in ≥2 of N rolling
         windows, so re-testing the latest single window at the tighter 0.025
         is double-jeopardy. corr / half-life floors are unaffected — those
         are economic-tradeability gates, system-agnostic.

    Row order is preserved so callers can render the original candidate
    sequence with annotations layered on. Used by both `select_pairs` (which
    filters down to admitted rows) and the dashboard API (which surfaces the
    full annotated list).
    """
    from strategies.pair_trading import HEDGE_RATIO_MIN, HEDGE_RATIO_MAX

    beta_upper = max_hedge_ratio if max_hedge_ratio is not None else HEDGE_RATIO_MAX
    pvalue_ceiling = max_pvalue if max_pvalue is not None else QUALITY_MAX_PVALUE

    out = df.copy()
    # Coerce numeric columns to float, mapping non-coercible values (e.g. a
    # manually-edited CSV with a typo, or the test_malformed_row_skipped
    # fixture) to NaN. Without this, pandas ≥2 reads a mixed-type column as
    # object dtype and any comparison like `correlation >= 0.65` raises a
    # TypeError on the underlying StringArray. NaN naturally fails all the
    # downstream quality_mask comparisons → the row gets skip_reason='quality'.
    for col in ("correlation", "hedge_ratio", "coint_pvalue", "half_life_days",
                "spread_vol_pct"):
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce")

    out["select_score"] = float("nan")
    out["processing_rank"] = pd.NA
    out["skip_reason"] = ""

    # Excluded-symbol blacklist runs before the β filter so a banned symbol
    # never costs a rank slot even when its hedge ratio is benign.
    if exclude_symbols:
        excluded_mask = (
            out["symbol_a"].isin(exclude_symbols)
            | out["symbol_b"].isin(exclude_symbols)
        )
        out.loc[excluded_mask, "skip_reason"] = "excluded"
        if log is not None and excluded_mask.any():
            log.info("Excluded %d candidate(s) via blacklist: %s",
                     int(excluded_mask.sum()),
                     ", ".join(sorted(exclude_symbols)))
    else:
        excluded_mask = pd.Series(False, index=out.index)

    # A CSV written before the candidate gate, or by hand, can still hold a
    # negative β: refuse it here too, since this is what the runner trades from.
    abs_beta = out["hedge_ratio"].abs()
    beta_positive, corr_floor = _candidate_rule(out)
    beta_mask = (
        ~excluded_mask
        & beta_positive
        & (abs_beta >= HEDGE_RATIO_MIN)
        & (abs_beta <= beta_upper)
    )
    beta_dropped = ~excluded_mask & ~beta_mask
    out.loc[beta_dropped, "skip_reason"] = "beta"
    if log is not None and beta_dropped.any():
        log.info("Skipped %d candidate(s): β negative or |β| outside [%.2f, %.2f]",
                 int(beta_dropped.sum()), HEDGE_RATIO_MIN, beta_upper)

    quality_mask = (
        beta_mask
        & corr_floor
        & (out["half_life_days"] <= QUALITY_MAX_HALFLIFE)
        & (out["coint_pvalue"] <= pvalue_ceiling)
    )
    quality_dropped = beta_mask & ~quality_mask
    out.loc[quality_dropped, "skip_reason"] = "quality"
    if log is not None and quality_dropped.any():
        log.info("Quality floor (corr≥%.2f, HL≤%.1fd, p≤%.3f) dropped %d more",
                 QUALITY_MIN_CORR, QUALITY_MAX_HALFLIFE, pvalue_ceiling,
                 int(quality_dropped.sum()))

    if not quality_mask.any():
        return out

    # Recompute percentile ranks within the quality-passing subset so the
    # added corr_rank component is calibrated to the candidates that are
    # actually selectable, not the whole 46-row screen.
    sub = out.loc[quality_mask]
    p_rank = sub["coint_pvalue"].rank(pct=True)
    hl_rank = sub["half_life_days"].rank(pct=True)
    vol_rank = (-sub["spread_vol_pct"]).rank(pct=True)
    corr_rank = (-sub["correlation"]).rank(pct=True)
    out.loc[quality_mask, "select_score"] = (p_rank + hl_rank + vol_rank + corr_rank) / 4.0

    # Percentile ranks over an 18-row quality-passing set produce many ties.
    # Break them by correlation desc — consistent with this whole composite's
    # bias toward mean-reversion confidence over bps-per-reversion.
    walk_order = (
        out.loc[quality_mask]
        .sort_values(["select_score", "correlation"], ascending=[True, False])
        .index.tolist()
    )

    admitted_count = 0
    # H17: seed with cross-runner counts so two runners (baseline + persistent)
    # can't each independently admit the same symbol up to the per-runner cap
    # and end up with 2× per-symbol exposure overall.
    leg_count: dict[str, int] = dict(seed_leg_count or {})
    for idx in walk_order:
        if admitted_count >= top:
            out.loc[idx, "skip_reason"] = "cutoff"
            continue
        a = out.at[idx, "symbol_a"]
        b = out.at[idx, "symbol_b"]
        if (leg_count.get(a, 0) >= LEG_CONCENTRATION_CAP
                or leg_count.get(b, 0) >= LEG_CONCENTRATION_CAP):
            out.loc[idx, "skip_reason"] = "leg_cap"
            if log is not None:
                log.info("  skipped %s/%s — leg-concentration cap (%dx) reached",
                         a, b, LEG_CONCENTRATION_CAP)
            continue
        admitted_count += 1
        out.loc[idx, "processing_rank"] = admitted_count
        leg_count[a] = leg_count.get(a, 0) + 1
        leg_count[b] = leg_count.get(b, 0) + 1

    return out


if __name__ == "__main__":
    sys.exit(main())
