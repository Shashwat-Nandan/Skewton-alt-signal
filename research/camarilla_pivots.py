"""Camarilla pivots on 5-minute NIFTY, two pre-registered rule sets. Research only.

Plan approved by the owner 2026-12-05 (tasks/todo.md, "Camarilla pivots on
NIFTY"). Nothing here places an order.

Levels for a session come from the PREVIOUS session's regular 5-minute index
bars (high H, low L, close C = the 15:25 bar's close; R = H - L):

    H3 = C + 1.1 R/4    L3 = C - 1.1 R/4
    H4 = C + 1.1 R/2    L4 = C - 1.1 R/2
    H5 = (H / L) C      L5 = C - (H5 - C)

"Previous" is the previous session of the futures bhavcopy calendar. When that
session has no regular 5-minute bars (the 2024-11-01 Muhurat evening session),
the next session has no levels and is skipped and counted: the levels would
otherwise come from two sessions back.

A. Reversion: only when the session's first bar opens strictly inside L3..H3.
   A sell limit at H3 works on a bar when the previous bar closed below H3; a
   buy limit at L3 when it closed above L3. Fill at the level, or at the bar's
   open when it opens through the level. Stop H4 (L4), target C.
B. Breakout: the first bar, at any time, that closes above H4 buys at the next
   bar's open; below L4 sells. Stop H3 (L3), target H5 (L5).

Both: one trade a session; the fill bar starts 09:20..14:30; flat at the close
of the 15:15 bar (15:20); intraday only.

Bar ordering, the calls a 5-minute bar cannot make by itself:
* An order decided at a bar's close works from the next bar. No same-bar
  signal and fill.
* A's entry bar: the bar came from the near side of the level, so it crossed
  the level before reaching the stop beyond it. A stop touched on that bar is
  a stop. The target (C, back on the near side) is not live on the entry bar:
  the bar may have printed C before the fill.
* B fills at an open, so the whole entry bar is after the fill.
* A bar touching both stop and target books the stop. A gap through either
  fills at the open (``research.adx_breakout._exit_fill``).
* A bar whose range reaches both H3 and L3 when A has both limits working
  cannot be ordered: no trade that session, counted as ``ambiguous``.

Prices: P&L is NIFTY index points, as in the PR 19 study. Futures move with the
index intraday; the session's basis (front-month future close minus index
close) only sets the price the costs are charged on. One lot NIFTY futures,
lot by date. Costs: ``core.costs`` futures charges with the STT in force on the
date, plus core's 0.02% slippage a side (about 17 points a round trip at 2025
levels).
"""
from __future__ import annotations

import argparse
import json
import math
from dataclasses import asdict, dataclass
from datetime import date
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
import pandas as pd

from core.costs import estimate_transaction_cost
from research.adx_breakout import _exit_fill, _window_nets, fut_stt_rate

# Frozen before any result (plan, 2026-11-18).
TRAIN = (date(2024, 7, 15), date(2025, 12, 31))
HOLDOUT = (date(2026, 1, 1), date(2026, 8, 20))
ENTRY_FIRST, ENTRY_LAST = 920, 1430     # fill bar START, HHMM
FLAT_BAR_CLOSE = 1520                   # flat at the close of the bar ending 15:20
BAR_MINUTES = 5
TRAIN_MIN_TRADES, HOLDOUT_MIN_TRADES = 100, 40
COST_STRESS = 1.5
ONE_POINT = 1.0                         # the slippage line: points a side
VARIANTS = ("A", "B")
FULL_SESSION_BARS = 75
FIRST_BAR_START, LAST_BAR_CLOSE = 915, 1530
# Sessions that traded but are in neither archive (the calendar is the
# bhavcopy's dates, so it cannot see them). The session after one has no
# levels: its true previous session has no data.
SESSIONS_NOT_IN_ARCHIVES = {
    date(2025, 2, 1): "Budget-day special session (Saturday); not in the bhavcopy "
                      "archive or the Kotak 5-minute data",
}


@dataclass(frozen=True)
class Levels:
    c: float
    h3: float
    l3: float
    h4: float
    l4: float
    h5: float
    l5: float


def camarilla(high: float, low: float, close: float) -> Levels:
    if not (low > 0 and high >= low and low <= close <= high):
        raise ValueError(f"not a session: H={high} L={low} C={close}")
    r = high - low
    h5 = high / low * close
    return Levels(c=close, h3=close + 1.1 * r / 4, l3=close - 1.1 * r / 4,
                  h4=close + 1.1 * r / 2, l4=close - 1.1 * r / 2,
                  h5=h5, l5=close - (h5 - close))


def session_hlc(bars: pd.DataFrame) -> pd.DataFrame:
    """Per session: high, low, and the last regular bar's close."""
    g = bars.sort_values(["date", "hhmm"]).groupby("date")
    return pd.DataFrame({"high": g["high"].max(), "low": g["low"].min(),
                         "close": g["close"].last()})


def levels_by_date(bars: pd.DataFrame, calendar: Sequence[date]) -> Tuple[Dict[date, Levels],
                                                                          Dict[date, str]]:
    """Each session's levels from the previous calendar session's bars.

    Returns (levels, skipped {session: why}). A session is skipped, never given
    older or partial levels, when its previous session has no bars, is not a
    whole session (all 75 regular bars, the last closing 15:30: a lost bar can
    hold the day's high or low, a lost last bar changes C), or is a known
    session missing from the archives. Only earlier sessions are read."""
    hlc = session_hlc(bars)
    counts = bars.groupby("date").size()
    last_close = bars.groupby("date")["hhmm"].max()
    cal = sorted(set(calendar))
    prev_of = {d: p for p, d in zip(cal, cal[1:])}
    out: Dict[date, Levels] = {}
    skipped: Dict[date, str] = {}
    for d in hlc.index:
        p = prev_of.get(d)
        if p is None:
            continue                     # the calendar's first session, or not in it
        lost = [s for s in SESSIONS_NOT_IN_ARCHIVES if p < s < d]
        if lost:
            skipped[d] = f"previous session {lost[0]}: {SESSIONS_NOT_IN_ARCHIVES[lost[0]]}"
            continue
        if p not in hlc.index:
            skipped[d] = f"previous session {p} has no bars"
            continue
        if counts[p] < FULL_SESSION_BARS or last_close[p] != LAST_BAR_CLOSE:
            skipped[d] = (f"previous session {p} is partial ({counts[p]} bars, last "
                          f"closing {last_close[p]})")
            continue
        row = hlc.loc[p]
        out[d] = camarilla(float(row["high"]), float(row["low"]), float(row["close"]))
    return out, skipped


def _start_hhmm(close_hhmm: int) -> int:
    m = (close_hhmm // 100) * 60 + close_hhmm % 100 - BAR_MINUTES
    return (m // 60) * 100 + m % 60


@dataclass
class Fill:
    side: int                 # +1 long, -1 short
    entry_i: int
    entry_px: float
    at_open: bool


def _entry_a(o, h, l, c, starts, lv: Levels) -> Tuple[Optional[Fill], bool]:
    """(fill, ambiguous). The open filter needs the session's own 09:15 bar."""
    if starts[0] != FIRST_BAR_START or not (lv.l3 < o[0] < lv.h3):
        return None, False
    for i in range(1, len(o)):
        if not ENTRY_FIRST <= starts[i] <= ENTRY_LAST:
            continue
        sell = c[i - 1] < lv.h3 and h[i] >= lv.h3
        buy = c[i - 1] > lv.l3 and l[i] <= lv.l3
        if sell and buy:
            return None, True
        if sell:
            at_open = o[i] >= lv.h3
            return Fill(-1, i, float(o[i] if at_open else lv.h3), at_open), False
        if buy:
            at_open = o[i] <= lv.l3
            return Fill(1, i, float(o[i] if at_open else lv.l3), at_open), False
    return None, False


def _entry_b(o, c, starts, lv: Levels) -> Optional[Fill]:
    for i in range(1, len(o)):
        if not ENTRY_FIRST <= starts[i] <= ENTRY_LAST:
            continue
        if c[i - 1] > lv.h4:
            return Fill(1, i, float(o[i]), True)
        if c[i - 1] < lv.l4:
            return Fill(-1, i, float(o[i]), True)
    return None


def session_trade(variant: str, day: pd.DataFrame, lv: Levels) -> Tuple[Optional[dict], bool]:
    """At most one trade in one session's regular bars (sorted by time).
    Returns (trade or None, ambiguous)."""
    o, h, l, c = (day[k].to_numpy(float) for k in ("open", "high", "low", "close"))
    hhmm = day["hhmm"].to_numpy(int)
    starts = [_start_hhmm(x) for x in hhmm]
    if variant == "A":
        fill, ambiguous = _entry_a(o, h, l, c, starts, lv)
        if fill is None:
            return None, ambiguous
        stop = lv.h4 if fill.side < 0 else lv.l4
        target = lv.c
    elif variant == "B":
        fill = _entry_b(o, c, starts, lv)
        if fill is None:
            return None, False
        stop = lv.h3 if fill.side > 0 else lv.l3
        target = lv.h5 if fill.side > 0 else lv.l5
    else:
        raise ValueError(f"unknown variant {variant!r}")
    exit_i, exit_px, reason = None, None, None
    for j in range(fill.entry_i, len(o)):
        if hhmm[j] > FLAT_BAR_CLOSE:
            break
        first = j == fill.entry_i
        hit = _exit_fill(fill.side, o[j], h[j], l[j], stop, target,
                         allow_target=not (first and variant == "A"),
                         allow_open_gap=fill.at_open or not first)
        if hit is not None:
            reason, exit_px = hit
            exit_i = j
            break
        exit_i, exit_px, reason = j, float(c[j]), "TIME"
    if exit_i is None:
        raise ValueError(f"entry at bar {fill.entry_i} has no bar to exit on")
    return {"side": "LONG" if fill.side > 0 else "SHORT", "entry_hhmm": int(starts[fill.entry_i]),
            "exit_hhmm": int(hhmm[exit_i]), "entry_px": fill.entry_px, "exit_px": float(exit_px),
            "exit_reason": reason, "stop": stop, "target": target,
            "points_gross": fill.side * (float(exit_px) - fill.entry_px)}, False


@dataclass
class Trade:
    variant: str
    side: str
    entry_date: date
    exit_date: date
    entry_hhmm: int
    exit_hhmm: int
    entry_px: float
    exit_px: float
    exit_reason: str
    points_gross: float
    cost_points: float
    points_net: float
    lot: int


def cost_points(index_px: float, basis: float, lot: int, sell: bool, on: date,
                slippage_points: Optional[float] = None) -> float:
    """One side's charges per unit, on the futures price (index + basis)."""
    px = index_px + basis
    if lot <= 0 or not math.isfinite(px) or px <= 0:
        raise ValueError(f"cannot cost a fill at price={px} lot={lot}")
    slip = None if slippage_points is None else slippage_points / px
    rupees = estimate_transaction_cost(px, 1, lot, "SELL" if sell else "BUY", "FUT",
                                       stt_rate=fut_stt_rate(on), slippage_rate=slip)
    return rupees / lot


def simulate(variant: str, bars: pd.DataFrame, levels: Dict[date, Levels],
             basis: Dict[date, float], sessions: Sequence[date],
             slippage_points: Optional[float] = None) -> Tuple[List[Trade], int]:
    """(trades, ambiguous sessions) over ``sessions``. A session without levels
    or without a basis is a caller error: it is refused, not skipped."""
    want = set(sessions)
    trades: List[Trade] = []
    ambiguous = 0
    for d, day in bars[bars["date"].isin(want)].groupby("date", sort=True):
        if d not in levels or d not in basis:
            raise ValueError(f"{d}: no levels or no basis; leave it out of the sessions")
        t, amb = session_trade(variant, day.sort_values("hhmm"), levels[d])
        ambiguous += amb
        if t is None:
            continue
        lot = int(day["lot"].iloc[0])
        long = t["side"] == "LONG"
        cost = (cost_points(t["entry_px"], basis[d], lot, not long, d, slippage_points)
                + cost_points(t["exit_px"], basis[d], lot, long, d, slippage_points))
        trades.append(Trade(variant, t["side"], d, d, t["entry_hhmm"], t["exit_hhmm"],
                            t["entry_px"], t["exit_px"], t["exit_reason"],
                            t["points_gross"], cost, t["points_gross"] - cost, lot))
    return trades, ambiguous


def summarize(trades: Sequence[Trade], sessions: Sequence[date],
              cost_mult: float = 1.0) -> dict:
    """Points and rupees; daily Sharpe over every session (no trade = 0)."""
    sessions = sorted(sessions)
    nets = [t.points_gross - cost_mult * t.cost_points for t in trades]
    daily = pd.Series(0.0, index=pd.Index(sessions))
    for t, n in zip(trades, nets):
        daily.loc[t.exit_date] += n
    std = float(daily.std(ddof=1)) if len(daily) > 1 else 0.0
    equity = daily.cumsum()
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n < 0]
    reasons: Dict[str, int] = {}
    for t in trades:
        reasons[t.exit_reason] = reasons.get(t.exit_reason, 0) + 1
    scaled = [Trade(**{**asdict(t), "points_net": n}) for t, n in zip(trades, nets)]
    return {
        "sessions": len(sessions),
        "trades": len(trades),
        "long_share": (sum(t.side == "LONG" for t in trades) / len(trades)) if trades else 0.0,
        "gross_points": float(sum(t.points_gross for t in trades)),
        "cost_points": float(cost_mult * sum(t.cost_points for t in trades)),
        "net_points": float(sum(nets)),
        "inr": float(sum(n * t.lot for t, n in zip(trades, nets))),
        "points_per_trade": (float(sum(nets)) / len(trades)) if trades else 0.0,
        "win_rate": (len(wins) / len(trades)) if trades else 0.0,
        "profit_factor": (sum(wins) / -sum(losses)) if losses else None,
        "sharpe": float(daily.mean() / std * math.sqrt(252)) if std > 0 else 0.0,
        "max_dd_points": float((equity.cummax() - equity).max()) if len(equity) else 0.0,
        "exit_reasons": reasons,
        "windows": _window_nets(scaled, sessions),
    }


def train_verdict(base: dict, stressed: dict) -> Tuple[str, List[str]]:
    fails = []
    if base["trades"] < TRAIN_MIN_TRADES:
        fails.append(f"{base['trades']} trades < {TRAIN_MIN_TRADES}")
    if base["net_points"] <= 0:
        fails.append("net <= 0")
    if base["sharpe"] <= 0:
        fails.append("daily Sharpe <= 0")
    if stressed["net_points"] <= 0:
        fails.append(f"net <= 0 at {COST_STRESS}x costs")
    if base["windows"] and all(w < 0 for w in base["windows"]):
        fails.append("all three windows negative")
    return ("PASS" if not fails else "KILL"), fails


def holdout_verdict(base: dict, stressed: dict) -> Tuple[str, List[str]]:
    fails = []
    if base["trades"] < HOLDOUT_MIN_TRADES:
        fails.append(f"{base['trades']} trades < {HOLDOUT_MIN_TRADES}")
    if base["net_points"] <= 0:
        fails.append("net <= 0")
    if stressed["net_points"] <= 0:
        fails.append(f"net <= 0 at {COST_STRESS}x costs")
    return ("PASS" if not fails else "FAIL"), fails


def _in(sessions: Sequence[date], span: Tuple[date, date]) -> List[date]:
    return sorted(d for d in sessions if span[0] <= d <= span[1])


def evaluate(variant: str, bars, levels, basis, sessions) -> dict:
    trades, ambiguous = simulate(variant, bars, levels, basis, sessions)
    one_pt, _ = simulate(variant, bars, levels, basis, sessions, slippage_points=ONE_POINT)
    return {"base": summarize(trades, sessions), "ambiguous": ambiguous,
            "stressed": summarize(trades, sessions, COST_STRESS),
            "slippage_1pt": summarize(one_pt, sessions), "_trades": trades}


def prose(s: dict) -> str:
    return (f"{s['trades']} trades, gross {s['gross_points']:+.0f} pts, costs "
            f"{s['cost_points']:.0f}, net {s['net_points']:+.0f} pts (Rs {s['inr']:+,.0f}), "
            f"{s['points_per_trade']:+.1f}/trade, win {s['win_rate']:.0%}, Sharpe "
            f"{s['sharpe']:+.2f}, maxDD {s['max_dd_points']:.0f}, windows "
            + "/".join(f"{w:+.0f}" for w in s["windows"]))


def _jsonable(v):
    if isinstance(v, dict):
        return {str(k): _jsonable(x) for k, x in v.items() if not str(k).startswith("_")}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, date):
        return v.isoformat()
    if isinstance(v, (np.integer, np.floating)):
        return v.item()
    return v


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--raw-dir", default="data_cache/research_bhavcopy_raw")
    ap.add_argument("--five-min-dir", default="data_cache/research_nifty_5min")
    ap.add_argument("--accept-short", type=date.fromisoformat, action="append", default=None,
                    help="short sessions to accept (default 2025-01-31, as PR 19)")
    ap.add_argument("--holdout", action="store_true",
                    help="also score the holdout for a variant that passed train")
    ap.add_argument("--out", default="data_cache/camarilla_pivots.json")
    args = ap.parse_args(argv)
    if args.accept_short is None:
        args.accept_short = [date(2025, 1, 31)]
    return args


def main(argv: Optional[List[str]] = None) -> int:
    args = parse_args(argv)
    from market_data.fetch_index_5min import load_all
    from research.optimize_adx_breakout import five_min_span, load_nifty_front

    front = load_nifty_front(Path(args.raw_dir))
    bars, dropped = five_min_span(load_all(Path(args.five_min_dir)), front, HOLDOUT[1],
                                  args.accept_short)
    levels, skipped = levels_by_date(bars, list(front["date"]))
    # Costs only: each fill is charged on index + that session's basis (future
    # close - index close), which is known at 15:30. Gross P&L is index points
    # and never sees it; the cost difference from intraday basis drift is tiny.
    index_close = session_hlc(bars)["close"]
    fut_close = front.set_index("date")["close"]
    basis = {d: float(fut_close[d] - index_close[d]) for d in index_close.index
             if d in fut_close.index}
    usable = sorted(d for d in levels if d in basis)
    print(f"sessions with levels: {len(usable)}; dropped: {[str(d) for d in dropped]}",
          flush=True)
    for d, why in sorted(skipped.items()):
        print(f"skipped {d}: {why}", flush=True)
    train, hold = _in(usable, TRAIN), _in(usable, HOLDOUT)
    if not train:
        raise RuntimeError(f"no train sessions in {TRAIN[0]} -> {TRAIN[1]}: check the data span")
    print(f"train {len(train)} sessions {train[0]} -> {train[-1]}; holdout "
          + (f"{len(hold)} sessions {hold[0]} -> {hold[-1]}" if hold else "has no sessions"),
          flush=True)
    payload: Dict[str, object] = {"train_sessions": len(train), "holdout_sessions": len(hold),
                                  "skipped": skipped, "variants": {}}
    for v in VARIANTS:
        r = evaluate(v, bars, levels, basis, train)
        verdict, why = train_verdict(r["base"], r["stressed"])
        out = {"train": r, "train_verdict": verdict, "train_fails": why}
        print(f"\n[{v}] train: {prose(r['base'])}; exits {r['base']['exit_reasons']}; "
              f"ambiguous {r['ambiguous']}", flush=True)
        print(f"[{v}]   1.5x costs: {prose(r['stressed'])}", flush=True)
        print(f"[{v}]   1-pt slippage: {prose(r['slippage_1pt'])}", flush=True)
        print(f"[{v}] TRAIN VERDICT: {verdict} {why}", flush=True)
        if verdict == "PASS" and args.holdout:
            h = evaluate(v, bars, levels, basis, hold)
            hv, hwhy = holdout_verdict(h["base"], h["stressed"])
            out.update({"holdout": h, "holdout_verdict": hv, "holdout_fails": hwhy})
            print(f"[{v}] holdout: {prose(h['base'])}", flush=True)
            print(f"[{v}] HOLDOUT VERDICT: {hv} {hwhy}", flush=True)
        elif verdict == "PASS":
            print(f"[{v}] holdout not scored: rerun with --holdout", flush=True)
        payload["variants"][v] = out
    Path(args.out).write_text(json.dumps(_jsonable(payload), indent=2))
    print(f"\nwrote {args.out}", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
