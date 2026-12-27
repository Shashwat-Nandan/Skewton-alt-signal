"""Universe hygiene: corporate-action aliases, splits, history cutoffs, drift checks.

`core/screen_pairs.NIFTY_50` is the repo's canonical symbol list, and NSE keeps
moving underneath it — tickers get renamed, companies demerge, names leave the
F&O board entirely. Two of the 50 slots had been dead for months before anyone
noticed (issue #226), because every consumer treats a symbol with no rows the
same way it treats a symbol with no signal.

This module holds the things that fix it:

* `SYMBOL_ALIASES` — a pure ticker RENAME. The security is unchanged, so the
  old symbol's history belongs to the new one and is relabelled on load.
* `HISTORY_START` — the earliest date a symbol's history is economically
  comparable to today's. A demerger keeps the ISIN but changes the company,
  so statistics must not be fitted across the boundary.
* `PRICE_FACTORS` — a SPLIT or BONUS. Same company, new price unit; earlier
  prices are restated in today's unit.
* `report_unresolved()` — fail loud (Rule 12) when a configured symbol simply
  isn't there.

A rename and a demerger look almost identical in the data and need opposite
treatments; telling them apart is the point of curating this by hand rather
than deriving it. Evidence for every entry belongs in the comment next to it.
"""
from __future__ import annotations

import logging
from datetime import date, timedelta
from typing import Dict, Iterable, List, Optional, Tuple

logger = logging.getLogger(__name__)


# ── Renames: {retired ticker: current ticker} ─────────────────────────────
# The SAME security under a new name. History is relabelled onto the current
# ticker, so a rename costs no history — without this, LTM would sit under
# screen_pairs' 80% coverage floor until ~mid-2027 and 450 usable days would
# be discarded.
SYMBOL_ALIASES: Dict[str, str] = {
    # LTIMindtree → LTM, effective 2026-02-27 (last LTIM bhavcopy row
    # 2026-02-26, first LTM row the next session). ISIN INE214T01019 is
    # identical on both sides in the equity archive — same security.
    "LTIM": "LTM",
    # The rest: every rename in NSE's symbolchange.csv since May 2024 (the start
    # of our archives) whose new ticker trades F&O. In the equity bhavcopy each
    # keeps its ISIN, the old ticker is gone the next session, and that session's
    # previous close is the old ticker's last close. scripts/reconcile_universe.py
    # reports the next one.
    "ICICIPRULI": "ICICILIFE",    # 2026-10-23, INE726G01019
    "AMIORG": "ACUTAAS",          # 2025-06-02, INE00FF01025
    "ZOMATO": "ETERNAL",          # 2025-04-09, INE758T01015
    "GMRINFRA": "GMRAIRPORT",     # 2024-12-11, INE776C01039
    "GET&D": "GVT&D",             # 2024-11-05, INE200A01026
    "MCDOWELL-N": "UNITDSPR",     # 2024-06-07, INE854D01024
}


# ── History cutoffs: {ticker: earliest economically comparable date} ──────
# Use when the ISIN survives but the COMPANY changed. Rows before the cutoff
# are dropped on load so no beta, cointegration or carry statistic is fitted
# across the boundary.
HISTORY_START: Dict[str, date] = {
    # Tata Motors demerger, effective 2025-10-24: the listed entity kept ISIN
    # INE155A01022 and was renamed TMPV (passenger vehicles) while the
    # commercial-vehicle business was demerged out into a separate company
    # that does not trade F&O. TMPV is therefore the continuing security by
    # ISIN, but pre-2025-10-24 prices are a materially different business.
    # Consequence (intended): with ~220 usable days TMPV stays under
    # screen_pairs' 80% coverage floor for now, so it will not enter pair
    # screening until it has earned the history. That is the correct answer,
    # not a bug to route around.
    "TMPV": date(2025, 10, 24),
}


# ── Splits and bonuses: {ticker: ((ex-date, factor), …)} ─────────────────
# The company is unchanged but the price unit is not: from the ex-date NSE
# divides the futures price by `factor` and multiplies the lot by it. The
# bhavcopy is not restated, so without this a split reads as a crash inside
# every regression that spans it. Each factor is the lot-size ratio of the same
# contract across the ex-date in NSE's F&O bhavcopy (BPCL, before the current
# file format: the equity bhavcopy price ratio).
# An entry may be added ahead of time: it has no effect before its ex-date, and
# on that morning the pair runner opens nothing on a hedge ratio fitted earlier
# (splits_after). Added late, re-run core.screen_pairs: ratios already in the
# candidate lists were fitted across the unadjusted step.
PRICE_FACTORS: Dict[str, Tuple[Tuple[date, float], ...]] = {
    "BPCL": ((date(2024, 6, 21), 2.0),),
    "RELIANCE": ((date(2024, 10, 28), 2.0),),
    "DRREDDY": ((date(2024, 10, 28), 5.0),),
    "WIPRO": ((date(2024, 12, 3), 2.0),),
    "SHRIRAMFIN": ((date(2025, 1, 10), 5.0),),
    "BAJFINANCE": ((date(2025, 6, 16), 10.0),),
    "NESTLEIND": ((date(2025, 8, 8), 2.0),),
    "HDFCBANK": ((date(2025, 8, 26), 2.0),),
    "KOTAKBANK": ((date(2026, 1, 14), 5.0),),
    "TECHM": ((date(2026, 11, 30), 2.0),),
}

# One-session close ratio taken as an unlisted split. Genuine one-day falls in
# this universe have reached 0.73 (INDUSINDBK 2025-03-11).
SPLIT_SUSPECT_RATIO = 0.70


def canonical(symbol: str) -> str:
    """Current ticker for `symbol`, following a rename if there is one."""
    return SYMBOL_ALIASES.get(symbol, symbol)


def retired_names(symbol: str) -> List[str]:
    """Earlier tickers of `symbol`, whose cached history belongs to it."""
    return [old for old, new in SYMBOL_ALIASES.items() if new == canonical(symbol)]


def archive_names(symbols: Iterable[str]) -> set:
    """Every ticker the archives may file `symbols` under, old and new. Filter on
    these, then map the rows with `canonical`."""
    out = set()
    for s in symbols:
        out.add(canonical(s))
        out.update(retired_names(s))
    return out


def history_start(symbol: str) -> Optional[date]:
    """Earliest economically comparable date for `symbol`, or None."""
    return HISTORY_START.get(canonical(symbol))


def price_factors(symbol: str, today: Optional[date] = None
                  ) -> Tuple[Tuple[date, float], ...]:
    """Splits/bonuses of `symbol` already in effect. A future ex-date is left
    out: live quotes are still in the old unit until that morning."""
    today = today or date.today()
    return tuple((ex, f) for ex, f in PRICE_FACTORS.get(canonical(symbol), ())
                 if ex <= today)


def splits_after(symbols: Iterable[str], since: Optional[date],
                 today: Optional[date] = None) -> List[Tuple[str, date]]:
    """(symbol, ex-date) for each split in effect today with an ex-date after
    `since`: a hedge ratio, lot or entry price from `since` is then in the old
    unit. `since=None` (date unknown) looks back 7 days, the oldest candidate
    list the runners accept by default."""
    since = since or (today or date.today()) - timedelta(days=7)
    return [(s, ex) for s in symbols for ex, _ in price_factors(s, today)
            if ex > since]


def warn_suspected_splits(panel, context: str,
                          log: Optional[logging.Logger] = None) -> List[str]:
    """Log a WARNING for one-session falls that look like a split missing from
    PRICE_FACTORS. Returns the symbols; never adjusts on a guess."""
    log = log or logger
    found = []
    for sym in panel.columns:
        s = panel[sym].dropna()
        ratio = s / s.shift(1)
        for d, r in ratio[ratio < SPLIT_SUSPECT_RATIO].items():
            found.append(sym)
            log.warning(
                "%s: %s fell to %.2fx its previous close on %s. If this is a "
                "split or bonus, add it to core.universe.PRICE_FACTORS: until "
                "then its hedge ratios and spreads are wrong.",
                context, sym, r, getattr(d, "date", lambda: d)())
    return sorted(set(found))


def apply_long(df, symbol_col: str = "symbol", date_col: str = "date"):
    """Alias + split adjustment + cutoff for a LONG frame (one row per
    date/symbol/…). `close` and `spot` are restated in today's unit and
    `lot_size` the other way, so contract value is unchanged. `volume` is in
    contracts, which a split does not change.

    Used by `research.backtest_arbitrage.load_stf_panel`, which feeds both the
    backtests and `calendar_meanreversion`'s live history seeding.
    """
    if df is None or getattr(df, "empty", True):
        return df
    out = df.copy()
    out[symbol_col] = out[symbol_col].map(lambda s: SYMBOL_ALIASES.get(s, s))
    out = _adjust_long(out, symbol_col, date_col)
    if not HISTORY_START:
        return out
    # Vectorised, not apply(axis=1): this runs on the live seeding path
    # (calendar_meanreversion → load_stf_panel) over the whole archive —
    # ~90k rows for a 50-name universe, ~370k unfiltered — and a row-wise
    # apply builds an object Series per row (review of PR #227).
    cutoffs = out[symbol_col].map(HISTORY_START)
    dates = out[date_col].map(lambda d: d.date() if hasattr(d, "date") else d)
    mask = cutoffs.notna() & (dates < cutoffs)
    dropped = int(mask.sum())
    if dropped:
        logger.info("Dropped %d row(s) before their history-start cutoff (%s)",
                    dropped, ", ".join(sorted(HISTORY_START)))
    return out[~mask]


def _adjust_long(out, symbol_col: str, date_col: str):
    present = set(out[symbol_col].unique())
    symbols = [s for s in PRICE_FACTORS if s in present]
    if not symbols:
        return out
    dates = out[date_col].map(lambda d: d.date() if hasattr(d, "date") else d)
    for sym in symbols:
        for ex, factor in price_factors(sym):
            before = (out[symbol_col] == sym) & (dates < ex)
            for col in ("close", "spot"):
                if col in out.columns:
                    out.loc[before, col] = out.loc[before, col] / factor
            if "lot_size" in out.columns:
                out.loc[before, "lot_size"] = (
                    (out.loc[before, "lot_size"] * factor).round()
                    .astype(out["lot_size"].dtype))
    return out


def apply_wide(panel):
    """Alias + split adjustment + cutoff for a WIDE price panel (index=dates,
    columns=symbols).

    Renamed columns are merged onto the current ticker (the two series never
    overlap — a rename is a clean handover — so `combine_first` is a
    concatenation, not a choice). Pre-cutoff cells become NaN, which flows
    into the caller's existing coverage filter rather than truncating the
    panel through `dropna(how="any")`.
    """
    if panel is None or getattr(panel, "empty", True):
        return panel
    out = panel.copy()
    for old, new in SYMBOL_ALIASES.items():
        if old not in out.columns:
            continue
        if new in out.columns:
            out[new] = out[new].combine_first(out[old])
        else:
            out[new] = out[old]
        out = out.drop(columns=[old])
    for sym in PRICE_FACTORS:
        if sym in out.columns:
            for ex, factor in price_factors(sym):
                before = out.index < _as_ts(out.index, ex)
                out[sym] = out[sym].where(~before, out[sym] / factor)
    for sym, cut in HISTORY_START.items():
        if sym in out.columns:
            out.loc[out.index < _as_ts(out.index, cut), sym] = float("nan")
    return out


def _as_ts(index, d: date):
    """`d` in whatever type `index` compares against (DatetimeIndex or dates)."""
    try:
        import pandas as pd
        if hasattr(index, "tz") or getattr(index, "inferred_type", "") == "datetime64":
            return pd.Timestamp(d)
    except Exception:
        pass
    return d


def report_unresolved(
    universe: Iterable[str],
    available: Iterable[str],
    context: str,
    log: Optional[logging.Logger] = None,
) -> List[str]:
    """Log a WARNING naming universe symbols absent from `available`.

    Rule 12: a configured symbol that resolves to nothing is indistinguishable
    from a quiet one unless somebody says so. Returns the missing symbols so a
    caller can act; deliberately does NOT raise — a delisting must not halt the
    paper book or the research loop (operator decision, 2026-09-09).
    """
    log = log or logger
    have = {canonical(s) for s in available}
    missing = sorted({canonical(s) for s in universe} - have)
    # A symbol whose history WE cut is not missing from the board — telling the
    # operator to alias or delist it would be actively wrong remediation for a
    # cutoff this module applied itself (review of PR #227).
    cut = sorted(s for s in missing if s in HISTORY_START)
    missing = [s for s in missing if s not in HISTORY_START]
    if cut:
        log.info(
            "%s: %s absent over this window because of a core.universe "
            "HISTORY_START cutoff, not because it left the board.",
            context, ", ".join(cut),
        )
    if missing:
        log.warning(
            "%s: %d universe symbol(s) have no data and will be silently "
            "skipped: %s. A rename needs an entry in "
            "core.universe.SYMBOL_ALIASES; a departure needs removing from the "
            "list (issue #226).",
            context, len(missing), ", ".join(missing),
        )
    return missing
