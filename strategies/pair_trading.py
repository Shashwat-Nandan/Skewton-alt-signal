"""
Pair Trading Strategy — Long-Short on Cointegrated Stock Futures
================================================================
Trades a cointegrated NIFTY 50 stock-futures pair (chosen by core/screen_pairs.py).

Logic:
  - Spread = price_a - hedge_ratio * price_b (hedge_ratio from screener)
  - Z-score against rolling window of spread history
  - Entry (book flat, |z| >= entry_z):
      * z < -entry_z → LONG_SPREAD  (buy A, sell hedge B)
      * z >  entry_z → SHORT_SPREAD (sell A, buy hedge B)
  - Exit  (book open):
      * |z| <= exit_z   → mean-revert exit
      * |z| >= stop_z   → stop-loss exit
  - One position at a time (no pyramiding).

History seeding:
  At init, load last `lookback_days` of front-month STF closes from
  data_cache/bhavcopy_raw/ via screen_pairs.load_front_month_panel().
  Each scan tick appends the current observation.

Mode dispatch:
  - signals: emit structured JSONL via base._emit_signal (no state mutation)
  - paper:   log + update state.positions and P&L (mock fills)
  - live:    place real kite orders + update state
"""
from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Dict, List, Literal, Optional, Tuple
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from core.broker.errors import BrokerTokenError
from core.trade_proposer import TradeProposal
from core.universe import price_factors, splits_after

from .base import BaseStrategy, ExecutionMode, OrderValidationError, validate_order

try:  # kiteconnect is the live broker; tests run without it installed
    from kiteconnect.exceptions import (
        TokenException as _TokenException,
        NetworkException as _NetworkException,
        OrderException as _OrderException,
    )
except Exception:  # pragma: no cover
    class _TokenException(Exception):  # type: ignore[no-redef]
        pass

    class _NetworkException(Exception):  # type: ignore[no-redef]
        pass

    class _OrderException(Exception):  # type: ignore[no-redef]
        pass

_TOKEN_ERRORS = (_TokenException, BrokerTokenError)

logger = logging.getLogger(__name__)

PairPosition = Literal["FLAT", "LONG_SPREAD", "SHORT_SPREAD"]
PAIR_CANDIDATES_PATH = Path("data_cache/pair_candidates.csv")

# Tradeable hedge-ratio range. |β| < 0.1 means leg B is so small the spread
# is essentially leg A alone (no hedge); |β| > 10 means leg B notional
# explodes relative to leg A. Used both as the __init__ guard and as the
# filter `_top_screener_pair` applies before picking row 0.
HEDGE_RATIO_MIN = 0.1
HEDGE_RATIO_MAX = 10.0

# Headroom over the broker-quoted entry margin: LTP (and hence SPAN) drifts
# between the precheck and leg placement; 2026-07-13 the HDFCLIFE leg rejected
# on a shortfall that opened up within seconds. Operator-overridable via
# config `margin_headroom` (read in __init__); the module default here also
# serves __new__-built test/backtest instances that skip __init__.
DEFAULT_MARGIN_HEADROOM = 1.05

HOLIDAYS_PATH = Path(__file__).resolve().parent.parent / "market_data" / "holidays.csv"


def _load_holidays(path: Path = HOLIDAYS_PATH) -> set:
    if not path.exists():
        return set()
    days = set()
    for raw in path.read_text().splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        token = line.split(",", 1)[0].strip()
        try:
            days.add(date.fromisoformat(token))
        except ValueError:
            continue
    return days


def _aggregate_book_notional(data_cache: Optional[Path] = None, *,
                             only_state_path: Optional[Path] = None) -> float:
    # H13: read paper/live state JSONs in data_cache/ and sum |entry_px * qty *
    # lot_size| across every open leg. The pair-runner shape
    # (pairs[].state.legs[]) and the taleb-runner shape (positions[].legs[])
    # are both covered. Best-effort: a malformed file is skipped (logged at
    # debug), and tick concurrency means the read is eventually consistent —
    # fine for an approximate ceiling, not for margin accounting.
    #
    # `only_state_path` scopes the sum to ONE runner's own state file
    # (2026-08-07). The original cross-runner glob is a shared gate: the LIVE
    # persistent book's open notional counted against the baseline PAPER
    # runner's cap, so a real-money position could freeze a simulation's
    # entries — the same shape as the HALT_NEW_ENTRIES flag that froze all
    # entries for 6.5 sessions (PR #196). A cap is a per-book risk limit; make
    # it per-book, exactly as halt_daily_loss_path namespaces the daily-loss
    # breaker per --system. Omitting the argument keeps the whole-cache sum
    # for callers that genuinely want total deployed capital.
    import json
    cache = data_cache or (Path(__file__).resolve().parent.parent / "data_cache")
    if not cache.exists():
        return 0.0
    if only_state_path is not None:
        if only_state_path.exists():
            paths = [only_state_path]
        else:
            # Legitimate on a runner's first session for a --system tag, but
            # indistinguishable from a mis-typed tag or a failed state write —
            # in which case the book this cap is meant to bound lives in a
            # file we are not reading, and the ceiling silently reads ₹0.
            # Warn rather than return a quiet zero (Rule 12).
            logger.warning(
                "book-notional cap is scoped to %s, which does not exist — "
                "reporting ₹0. Expected only on this --system tag's first "
                "session; otherwise the tag is wrong or the last state write "
                "failed, and the cap is not bounding anything.",
                only_state_path,
            )
            paths = []
    else:
        paths = sorted(cache.glob("*paper_state*.json"))
    total = 0.0
    for jp in paths:
        try:
            blob = json.loads(jp.read_text())
        except Exception as e:
            logger.debug("book-notional: skipping %s: %s", jp.name, e)
            continue
        for pair in blob.get("pairs", []) or []:
            for leg in (pair.get("state") or {}).get("legs", []) or []:
                px = abs(float(leg.get("entry_price") or 0))
                qty = abs(int(leg.get("quantity") or 0))
                lot = abs(int(leg.get("lot_size") or 0))
                total += px * qty * lot
        for pos in blob.get("positions", []) or []:
            for leg in pos.get("legs", []) or []:
                px = abs(float(leg.get("entry_price") or 0))
                qty = abs(int(leg.get("quantity") or leg.get("lots") or 0))
                lot = abs(int(leg.get("lot_size") or 0))
                total += px * qty * lot
    return total


def _log_entry_refusal_once(strategy, why: str) -> None:
    """The daily log is the audit trail: say once why a flat pair never trades."""
    if not getattr(strategy, "_entry_refusal_logged", False):
        strategy._entry_refusal_logged = True
        logger.info("[%s/%s] no new entries: %s.",
                    strategy.symbol_a, strategy.symbol_b, why)


def _finite_or_none(x) -> Optional[float]:
    """float(x) if it is a finite number, else None (never raises)."""
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _ist_iso(ts: Optional[datetime]) -> Optional[str]:
    """ISO timestamp with an explicit +05:30 offset. The runner's clock is
    naive IST (systemd TZ=Asia/Kolkata); an explicit offset lets readers age
    it correctly whatever their own TZ."""
    if ts is None:
        return None
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=ZoneInfo("Asia/Kolkata"))
    return ts.isoformat(timespec="seconds")


def _trading_days_between(start: date, end: date, holidays: set) -> int:
    # H6: count NSE trading days in (start, end] — weekends and
    # holidays.csv excluded. Matches the run_paper_pairs gating.
    if end <= start:
        return 0
    count = 0
    d = start
    one = pd.Timedelta(days=1)
    while True:
        d = (pd.Timestamp(d) + one).date()
        if d > end:
            break
        if d.weekday() < 5 and d not in holidays:
            count += 1
    return count


@dataclass
class PairLeg:
    """One leg of an open pair position."""
    symbol: str            # cash-equity ticker (e.g. "RELIANCE")
    tradingsymbol: str     # NFO trading symbol (e.g. "RELIANCE26APRFUT")
    lot_size: int
    quantity: int          # signed lots: +N long, -N short
    entry_price: float
    current_price: float = 0.0
    # Contract expiry as the entry proposal carried it (ISO-date-prefixed
    # string). Persisted so exit signals can name a fully-resolvable
    # instrument (PR #96 review: without it, every published EXIT had to
    # drop its legs). "" for legs restored from pre-upgrade state files —
    # those exits stay leg-less (the tagged legs_omitted path).
    expiry: str = ""


@dataclass
class PairState:
    position: PairPosition = "FLAT"
    entry_z: float = 0.0
    entry_time: Optional[datetime] = None
    entry_spread: float = 0.0
    # Per-trade stop band: max(stop_z, |entry_z| + safety_buffer). 0.0 while
    # flat. Set in _set_position_from_legs, used by check_and_rehedge.
    effective_stop_z: float = 0.0
    legs: List[PairLeg] = field(default_factory=list)
    realized_pnl: float = 0.0
    unrealized_pnl: float = 0.0
    total_transaction_costs: float = 0.0
    closed_trades: List[dict] = field(default_factory=list)
    # H5: cooldown bookkeeping. Set when execute_proposals flattens the book,
    # consulted by scan_and_propose to gate re-entry. Only STOP exits trigger
    # the cooldown gate; MEAN_REVERT and MAX_HOLD record the reason for
    # diagnostics but allow immediate re-entry.
    last_exit_time: Optional[datetime] = None
    last_exit_reason: Optional[str] = None
    # 2026-08-07: True from a STOP exit until |z| is next observed back inside
    # entry_z. `last_exit_time` alone cannot express this — the cooldown is
    # wall-clock, so it always lapses overnight and re-arms the pair into a
    # spread that never came back. HEROMOTOCO/TCS stopped at z=4.12 on
    # 2026-08-04 11:27 and re-entered at z=4.08 at 12:28 — the first tick past
    # the 60-minute gate — stopped again, then ran the same loop on 08-05.
    # Three entries, three stops, one monotonically diverging spread.
    stop_rearm_pending: bool = False
    # 2026-10-07 naked-leg incident: True when an entry batch filled one leg,
    # the sibling was rejected, and the reversal was rejected too. The pair is
    # FLAT (one leg is no spread) but state.legs still holds the filled leg,
    # which is real broker exposure. While set, the pair opens nothing and
    # retry_unwind() closes the stray legs every tick until they are gone.
    unwind_pending: bool = False
    # The z the runner itself last computed for a HELD pair (entry beta,
    # lookback_days window) and when. Display only: the Positions tab shows it
    # so an operator does not read the screener's refit z (different beta and
    # window) as the exit signal (2026-10-15, EICHERMOT/SHRIRAMFIN).
    last_z: Optional[float] = None
    last_z_at: Optional[datetime] = None
    # Baseline frozen at the moment of the stop, so the latch is cleared by the
    # spread actually coming back — not by the yardstick moving. The runner
    # re-seeds _spread_history from bhavcopy every session and the window is
    # only lookback_days long, so a permanent dislocation is absorbed into the
    # rolling mean/std within a handful of sessions: |z| then falls back inside
    # entry_z with no reversion whatsoever, and the latch clears itself. These
    # pin the pre-stop distribution instead. stop_rearm_beta guards the
    # comparison: the frozen level is in spread units, so it is only
    # meaningful while the hedge ratio that defined that spread still holds.
    stop_rearm_mean: Optional[float] = None
    stop_rearm_std: Optional[float] = None
    stop_rearm_beta: Optional[float] = None
    # The price unit the three values above are in: that of this date. None =
    # the day of the stop (last_exit_time). Set when a split restates them.
    stop_rearm_as_of: Optional[date] = None
    # M-S3: consecutive-tick count for the mean-revert exit debounce.
    # Single noisy tick at |z| <= exit_z used to fire MEAN_REVERT
    # immediately. Counter increments per qualifying tick, fires the
    # exit when it reaches exit_debounce_ticks, resets otherwise.
    mean_revert_streak: int = 0
    # M-S4: cumulative realized/tx-cost figures at the moment this position's
    # ENTRY BATCH began (before its fills book costs — code-review follow-up
    # 2026-07-11). Used at _record_close to write per-trade P&L rows
    # (delta = current - baseline) instead of running totals.
    realized_at_entry: float = 0.0
    tx_costs_at_entry: float = 0.0
    # Ledger anchor for reconcile_ledger (code-review follow-up 2026-07-11):
    # headline ≡ anchor + Σ closed-row deltas + open-position delta. Self-set
    # on the first restore of a pre-anchor state file, absorbing history the
    # rows can't express (pre-fix rows exclude their entry costs; any past
    # state surgery). Afterwards it only changes if the operator re-anchors —
    # so NEW drift (surgery, bugs, aborted-entry reversal costs) warns.
    ledger_anchor: Optional[float] = None
    # Issue #90: correlation id linking this open position to its published
    # ENTRY signal (§4.11). Set when the signal publisher accepts the entry,
    # cleared when the book flattens. None when no publisher is wired or the
    # position pre-dates signal history (bootstrap — exits then publish with
    # the unmatched-entry escape).
    position_group_id: Optional[str] = None


class PairTradingStrategy(BaseStrategy):

    name = "pair_trading"

    # False for a pair held over but no longer a candidate: manage it to exit,
    # never open it again (build_orphan_strategies).
    allow_new_entries: bool = True

    def __init__(
        self,
        client,
        config_path: str = "config.ini",
        mode: Optional[ExecutionMode] = None,
        symbol_a: Optional[str] = None,
        symbol_b: Optional[str] = None,
        hedge_ratio: Optional[float] = None,
        nfo_instruments: Optional[List[dict]] = None,
        broker_refresh: Optional[Callable[[], object]] = None,
        book_notional_fn: Optional[Callable[[], float]] = None,
        spread_panel: Optional[pd.DataFrame] = None,
        signal_publisher=None,
    ):
        super().__init__(client, config_path=config_path, mode=mode)

        # Issue #90: optional signal_plane.SignalPublisher. When wired (the
        # persistent runner's --publish-signals), every book-mutating
        # decision — entry, every exit reason, failed-entry cancel — is
        # published as a §4 contract signal before/around execution.
        # None (default) = behaviour unchanged.
        self._signal_publisher = signal_publisher
        # Runner-owned provenance for the signal tags (e.g. "persistent").
        self.signal_system_tag: Optional[str] = None

        cfg = (
            dict(self.config["pair_trading"])
            if self.config.has_section("pair_trading")
            else {}
        )

        # Pair selection: explicit args win, then config, then top of screener.
        if symbol_a and symbol_b:
            self.symbol_a, self.symbol_b = symbol_a, symbol_b
            self.hedge_ratio = float(hedge_ratio) if hedge_ratio is not None else None
        elif cfg.get("symbol_a") and cfg.get("symbol_b"):
            self.symbol_a = cfg["symbol_a"]
            self.symbol_b = cfg["symbol_b"]
            self.hedge_ratio = float(cfg["hedge_ratio"]) if cfg.get("hedge_ratio") else None
        else:
            self.symbol_a, self.symbol_b, self.hedge_ratio = self._top_screener_pair()
            logger.info(
                "No pair configured — using screener top: %s/%s (β=%.4f)",
                self.symbol_a, self.symbol_b, self.hedge_ratio,
            )

        if self.hedge_ratio is None:
            raise ValueError("hedge_ratio must be supplied via arg, config, or screener output")

        # Defensive bound on β: anything outside [HEDGE_RATIO_MIN, HEDGE_RATIO_MAX]
        # either points at a corrupted screener output or a pair so mismatched it
        # shouldn't be traded as a hedge in the first place. Refuse to construct
        # the strategy rather than letting bad β size leg-B unbounded.
        if not HEDGE_RATIO_MIN <= abs(self.hedge_ratio) <= HEDGE_RATIO_MAX:
            raise ValueError(
                f"hedge_ratio out of range for {self.symbol_a}/{self.symbol_b}: "
                f"|β|={abs(self.hedge_ratio):.4f} not in "
                f"[{HEDGE_RATIO_MIN}, {HEDGE_RATIO_MAX}]"
            )

        # Risk band. exit_z=0.75 is a deliberate deviation from Varsity Ch. 12
        # (which says exit at z=0). Sweep on the cached bhavcopy showed earlier
        # exit dominates: at entry_z=2.0, exit_z=0.75 beats exit_z=0.5 by
        # ~10% in-sample and ~2× OOS, with higher win rate. Spreads stall
        # before reaching exactly zero on this universe.
        self.entry_z = float(cfg.get("entry_z", 2.0))
        self.exit_z = float(cfg.get("exit_z", 0.75))
        self.stop_z = float(cfg.get("stop_z", 4.0))
        # 2026-05-15 RELIANCE/CIPLA: a deep entry at z=-4.22 (past stop_z=4.0)
        # produced 346 same-tick entry+stop-out round-trips because the fixed
        # global stop fired on the very first rehedge. Two knobs fix this:
        #   - max_entry_z is a hard ceiling for entries — past this is a
        #     regime break, refuse.
        #   - safety_buffer guarantees every accepted trade has breathing
        #     room before its stop: effective_stop_z = max(stop_z,
        #     |entry_z| + safety_buffer). A z=-3.8 entry therefore stops at
        #     4.55, not 4.0, so it isn't insta-stopped by sub-σ jitter.
        # Both are per-pair config-overridable.
        #
        # 2026-08-07: default lowered 5.0 → 3.25 = stop_z - safety_buffer.
        # At 5.0 the ceiling sat ABOVE stop_z, so the runner would open a
        # position already past its own stop band and then stop out almost
        # immediately: effective_stop_z = |entry_z| + safety_buffer leaves a
        # z=4.08 entry only 0.75σ of room against a 3.3σ target. That is what
        # HEROMOTOCO/TCS did on 2026-08-04 (entered 4.08, stopped 4.81 next
        # session, -₹21,351), and 4 of the 6 positions open on 08-07 were
        # entered at |z| >= 3.4 — they held -₹75.9k of the -₹88.6k unrealized.
        # 3.25 restores the invariant that stop_z is reachable only by an
        # adverse move, never by the entry itself. Chosen from that identity,
        # NOT fitted: per-trade sigma is ₹38k, so fold totals in this
        # universe cannot resolve a ceiling (pooled t = -0.95, n=437).
        self.max_entry_z = float(cfg.get("max_entry_z", 3.25))
        self.safety_buffer = float(cfg.get("safety_buffer", 0.75))
        self.lookback_days = int(cfg.get("lookback_days", 60))
        self.lots_per_leg = int(cfg.get("lots_per_leg", 1))
        # M-S3: minimum consecutive ticks inside |z| <= exit_z before
        # firing a MEAN_REVERT exit. Default 2 (~60s at 30s tick cadence)
        # catches a single-tick noise spike without delaying genuine
        # mean-reversion meaningfully. STOP is intentionally not
        # debounced — runaway moves should exit on first signal.
        self.exit_debounce_ticks = max(1, int(cfg.get("exit_debounce_ticks", 2)))
        # M-B2: paper-mode one-way slippage in basis points. Pre-fix,
        # paper filled at exact LTP; live crosses the bid/ask. Default
        # 5bp ≈ typical NIFTY-50 STF half-spread (1-1.5bp top-of-book
        # plus some intraday widening). Set to 0 to disable. Live
        # ignores this — real fills cross the real spread.
        self.paper_slippage_bps = float(cfg.get("paper_slippage_bps", 5.0))
        # Cost-hurdle: refuse entries whose expected ₹ move from current z back
        # to the exit band is below `min_edge_multiplier × round_trip_cost`.
        # 2026-05-13 paper session ate ~₹39k in friction across 28 round-trips
        # while the backtest baseline expected only ~₹1k/day gross edge — i.e.
        # the strategy was firing on z-crossings whose expected ₹ move was
        # smaller than the round-trip cost. Default 1.5× chosen to cut
        # marginal entries; set to 0.0 to disable the hurdle entirely.
        self.min_edge_multiplier = float(cfg.get("min_edge_multiplier", 1.5))
        # Net-directional-exposure cap: |net notional| / gross notional at entry.
        # Bounds the case where β<0 puts both legs on the same side, leaving the
        # "pair" a leveraged directional basket with no offsetting leg — the
        # z-score stop bounds spread divergence, not market drawdown. Across 31
        # real open positions (2026-08-29) every same-side position scored 1.00
        # while opposed ranged 0.03–0.31. Default 1.0 = OFF: this path carries
        # LIVE money and the threshold is an operator decision. Net exposure is
        # logged on every entry regardless, so it is visible before arming.
        self.max_net_exposure_pct = float(cfg.get("max_net_exposure_pct", 1.0))
        # max_holding_days=7 emerged as the win-rate peak (82.6%) in both
        # in-sample and OOS sweeps — see data_cache/backtest_2026-05-08/
        # sweep_maxhold_*.csv. Tighter time stop (7d) frees the book to
        # re-enter on natural winners; the prior 10d default sat in the
        # worst-spot valley between the 7d "fail-fast" optimum and the 14d
        # "let-winners-run" optimum. Roughly aligns with Varsity Method 1's
        # ~5-day time-stop guidance.
        self.max_holding_days = int(cfg.get("max_holding_days", 7))
        # 2026-08-07: refuse entries the time stop cannot outlive. A position
        # opened with fewer than max_holding_days of contract left is flattened
        # at expiry regardless of where the spread sits, so it is a bet on
        # reverting inside a window the strategy never chose. Live 2026-05→08:
        # 7 such trades, -₹72,548, avg -₹10,364 — the second-largest loss
        # bucket after stops, and invisible to backtests until the mock stopped
        # reporting a 2099 expiry (research/engine/mock_broker.py).
        # Buffer of 1 trading day covers the flatten itself.
        self.entry_dte_buffer_days = int(cfg.get("entry_dte_buffer_days", 1))

        # H5: post-STOP re-entry cooldown. Without this, a pair that stops
        # out at z=4.2 will re-enter on the very next tick (z still > entry_z)
        # — observed historically as runaway churn at ~₹6-10k/hr per pair on
        # bad days. 60 min default lets the spread either revert (so re-entry
        # is wanted) or drift further (so re-entry is correctly blocked by
        # max_entry_z). Only STOP exits arm the gate.
        self.stop_cooldown_minutes = int(cfg.get("stop_cooldown_minutes", 60))

        # Broker-quoted-margin headroom (see DEFAULT_MARGIN_HEADROOM). Operator
        # knob so widening/tightening after a margin incident is a config edit,
        # not a code PR + session restart on the live order path.
        self._margin_headroom = float(
            cfg.get("margin_headroom", DEFAULT_MARGIN_HEADROOM)
        )

        # Optional per-leg notional cap (₹). Without it, high-β pairs can
        # silently deploy huge amounts (e.g. β=10 with 1 lot of A → ~10 lots
        # of B by notional). When set, sizing scales BOTH legs down so the
        # hedge ratio is preserved; if even 1 lot of the larger leg breaks
        # the cap, the entry is skipped.
        mln = cfg.get("max_leg_notional", "").strip()
        self.max_leg_notional: Optional[float] = float(mln) if mln else None

        # Zerodha's API rejects naked MARKET orders on F&O ("Market orders
        # without market protection are not allowed via API", first hit
        # 2026-06-11). Live orders go out as marketable LIMITs priced
        # LTP ± this percent on the aggressive side — fills like a market
        # order, but slippage is bounded at the pad instead of unbounded.
        lpp = cfg.get("limit_protection_pct", "").strip()
        self.limit_protection_pct: float = float(lpp) if lpp else 0.25

        # max_leg_notional is the only hard cap on per-entry deployed notional.
        # In signals-only mode it's informational, but for paper / live it must
        # be set so a misconfigured hedge_ratio cannot multiply leg-B sizing.
        if self.mode != "signals" and self.max_leg_notional is None:
            raise ValueError(
                "max_leg_notional must be set in [pair_trading] config when "
                f"mode={self.mode!r}; refusing to run without a notional cap"
            )

        # Shared sizing/risk knobs from [strategy]
        self.total_capital = self.config.getfloat("strategy", "total_capital", fallback=500000)

        # State
        self.state = PairState()
        self._spread_history: List[float] = []
        self._cached_futures: Dict[str, dict] = {}  # symbol → {tradingsymbol, lot_size, expiry}
        # H5: transient stash for the reason carried from _build_exit_proposals
        # into execute_proposals (which promotes it onto state once the book is
        # actually flat). Not persisted — only state.last_exit_* survives.
        self._pending_exit_reason: Optional[str] = None
        # Issue #90: transient stash for the entry z-score carried from
        # _build_entry_proposals into execute_proposals' signal-publish hook
        # (same pattern as _pending_exit_reason).
        self._pending_entry_z: Optional[float] = None
        # H19: session-wide NFO instruments dump (~150k rows, ~5MB). The
        # runner fetches it once at startup and injects it here so 12 pairs
        # × 360 ticks/day on expiry day don't each re-fetch. None = no cache
        # injected; _get_nfo_instruments() lazy-fills from kite on first use.
        self._nfo_instruments_cache: Optional[List[dict]] = nfo_instruments
        # H8: callback that returns a fresh, fully-wrapped kite client (post
        # throttle/retry wrappers). On TokenException mid-session, the
        # live-path call sites use this to refresh the token once before
        # giving up. None → no refresh (calls fail loud, same as pre-H8).
        self._broker_refresh = broker_refresh
        # H13: callback returning the current Σ open_notional across ALL
        # paper/live runners' state files. None → cross-runner exposure
        # cap disabled. self.max_book_notional is the cap; if 0/unset the
        # check short-circuits even when the callback is wired.
        self._book_notional_fn = book_notional_fn
        mbn = cfg.get("max_book_notional_inr", "").strip()
        self.max_book_notional: Optional[float] = float(mbn) if mbn else None
        self._clock = datetime.now
        # H6: holidays.csv loaded once per session for the trading-day
        # time-stop. Cached on the instance because the strategy lives for
        # the full session and reloading per tick would re-parse the file
        # ~360 times.
        self._holidays_cache: Optional[set] = None
        # M-B5: consecutive-failure backoff for place_order. After
        # `place_order_fail_threshold` consecutive non-COMPLETE returns,
        # _live_execute short-circuits to FAILED for `skip_ticks_left`
        # ticks (doubling per re-trigger up to a cap) so a known-broken
        # account doesn't burn 360 retries × 6h. Reset on any COMPLETE.
        self._place_order_fail_streak = 0
        self._place_order_skip_ticks_left = 0
        self._place_order_skip_window = 5  # next breach skips 5 ticks
        # Session-start P&L snapshot — re-captured if/when restore_state runs.
        # Lets generate_eod_report() emit per-session delta fields even when
        # state is carried across sessions by the runner.
        self._session_start_realized: float = 0.0
        self._session_start_unrealized: float = 0.0

        # Audit 2026-06-10 task 1.1: optional preloaded bhavcopy panel
        # (rows=dates, cols=symbols), shared across all of a runner's
        # strategies — same pattern as the H19 nfo_instruments prefetch.
        # When absent (backtests, tests, ad-hoc construction),
        # _seed_spread_history self-loads exactly as before.
        self._spread_panel = spread_panel

        self._seed_spread_history()

        # Fail loud at startup if the seed is too thin for a z-score.
        # Without this warning the strategy silently produces no entries all
        # session — the only signal was a per-tick debug log inside _z_score.
        # Since the 2026-05-13 switch to seed-only z (intraday observations
        # no longer dilute the daily window), a thin seed means the pair is
        # disabled for the session. Surface that loudly at __init__.
        min_obs = max(20, self.lookback_days // 4)
        if len(self._spread_history) < min_obs:
            logger.warning(
                "%s/%s: seeded only %d spread observations (need >= %d for "
                "z-score) — this pair will REFUSE all entries this session. "
                "Verify data_cache/bhavcopy_raw/ has the most recent EOD files.",
                self.symbol_a, self.symbol_b,
                len(self._spread_history), min_obs,
            )

    # ══════════════════════════════════════════════════════════
    # PUBLIC API (BaseStrategy interface)
    # ══════════════════════════════════════════════════════════

    def scan_and_propose(self) -> List[TradeProposal]:
        if self.state.position != "FLAT":
            return []
        if not self.allow_new_entries:
            _log_entry_refusal_once(self, "not eligible for new entries today")
            return []
        # Owner rule 2026-11-05. A held pair keeps its saved β for the session
        # (restore_matching_strategies), and that β can be negative even when
        # today's screen lists the pair with a positive one.
        if not self.hedge_ratio > 0:          # NaN fails closed too
            _log_entry_refusal_once(self, f"hedge ratio {self.hedge_ratio:.4f} is not positive")
            return []
        # Naked-leg latch: never open a new spread on top of a stray leg.
        if self.state.unwind_pending or self.state.legs:
            return []
        # H5: post-STOP cooldown. Keeps a freshly-stopped pair out of the
        # entry pipeline until the gate elapses, regardless of how favourable
        # z looks — the very signal that just stopped us is the signal we
        # would re-enter on.
        if self._is_in_stop_cooldown():
            return []
        # H13: cross-runner total-book exposure cap. Orphans accumulate and
        # baseline+persistent runners co-exist; without this, total deployed
        # notional drifts monotonically until natural exits. Disabled when
        # max_book_notional is unset or callback not wired.
        if self.max_book_notional and self._book_notional_fn is not None:
            try:
                book = float(self._book_notional_fn())
            except Exception as e:
                logger.warning(
                    "book_notional callback failed (%s) — skipping cross-runner "
                    "cap check this tick", e,
                )
                book = 0.0
            if book >= self.max_book_notional:
                logger.warning(
                    "%s/%s: book notional ₹%.0f >= cap ₹%.0f — refusing entry",
                    self.symbol_a, self.symbol_b, book, self.max_book_notional,
                )
                return []
        spread, prices = self._observe_spread()
        if spread is None:
            return []
        z = self._z_score(spread)
        if z is None:
            logger.debug("Spread history too thin (%d obs) for z-score", len(self._spread_history))
            return []

        # Post-STOP re-arm. The wall-clock cooldown above cannot survive a
        # session boundary, so it re-admits a pair the very next morning with
        # the spread still outside the band. Require proof of mean reversion
        # before trusting the pair again — it is the spread's behaviour, not
        # elapsed time, that says the relationship still holds.
        if self.state.stop_rearm_pending:
            cleared, detail = self._stop_rearm_cleared_by(spread, z)
            if not cleared:
                logger.info(
                    "[%s/%s] post-STOP re-arm pending: %s — no re-entry until "
                    "the spread returns to the band.",
                    self.symbol_a, self.symbol_b, detail,
                )
                return []
            logger.info("[%s/%s] post-STOP re-arm cleared: %s.",
                        self.symbol_a, self.symbol_b, detail)
            self.state.stop_rearm_pending = False
            self.state.stop_rearm_mean = None
            self.state.stop_rearm_std = None
            self.state.stop_rearm_beta = None
            self.state.stop_rearm_as_of = None

        # Hard ceiling: past max_entry_z is a regime break, not a deep
        # mean-reversion signal. Refuse rather than enter with an ever-wider
        # stop. Below the ceiling, _set_position_from_legs widens the per-
        # trade stop by safety_buffer to avoid same-tick stop-out.
        if abs(z) >= self.max_entry_z:
            return []

        # Don't open a trade the time stop cannot outlive — expiry would
        # flatten it wherever the spread happens to be.
        min_dte = self.max_holding_days + self.entry_dte_buffer_days
        dte = self._trading_days_to_expiry()
        if dte is not None and dte < min_dte:
            logger.info(
                "[%s/%s] %d trading day(s) to expiry < %d (max_hold %d + "
                "buffer %d) — refusing entry at z=%.2f.",
                self.symbol_a, self.symbol_b, dte, min_dte,
                self.max_holding_days, self.entry_dte_buffer_days, z,
            )
            return []

        if z <= -self.entry_z:
            return self._build_entry_proposals(direction="LONG_SPREAD", z=z, spread=spread, prices=prices)
        if z >= self.entry_z:
            return self._build_entry_proposals(direction="SHORT_SPREAD", z=z, spread=spread, prices=prices)
        return []

    def _held_trading_days(self) -> Optional[int]:
        """Trading days the open position has been held (MAX_HOLD's count)."""
        if self.state.position == "FLAT" or not self.state.entry_time:
            return None
        try:
            return _trading_days_between(self.state.entry_time.date(),
                                         self._clock().date(), self._holidays())
        except Exception:
            return None

    def check_and_rehedge(self) -> List[TradeProposal]:
        if self.state.position == "FLAT":
            return []

        spread, prices = self._observe_spread()
        if spread is None:
            return []
        z = self._z_score(spread)
        self.state.last_z = _finite_or_none(z)
        self.state.last_z_at = self._clock()

        # Update marks for unrealized P&L reporting
        self._update_unrealized(prices)

        # Time-based exit (positions shouldn't drift forever).
        # H6: count NSE trading days, not calendar days. Weekend/holiday
        # gaps used to silently compress the effective hold by 1-3 days
        # vs the backtest, which steps date-by-date through trading days.
        if self.state.entry_time:
            held_days = _trading_days_between(
                self.state.entry_time.date(), self._clock().date(),
                self._holidays(),
            )
            if held_days >= self.max_holding_days:
                return self._build_exit_proposals(reason="MAX_HOLD", z=z or 0.0, prices=prices)

        if z is None:
            return []

        if abs(z) <= self.exit_z:
            # M-S3: debounce — require N consecutive ticks inside the
            # exit band before firing. A single noisy tick at |z| <=
            # exit_z used to exit prematurely on spreads that immediately
            # bounce back.
            self.state.mean_revert_streak += 1
            if self.state.mean_revert_streak >= self.exit_debounce_ticks:
                return self._build_exit_proposals(reason="MEAN_REVERT", z=z, prices=prices)
            return []
        # Reset the streak whenever |z| moves back outside the exit band.
        self.state.mean_revert_streak = 0
        # Per-trade effective stop (widened by safety_buffer for deep entries)
        # falls back to the global stop_z if state somehow missed initialisation.
        stop = self.state.effective_stop_z or self.stop_z
        if abs(z) >= stop:
            return self._build_exit_proposals(reason="STOP", z=z, prices=prices)
        return []

    def execute_proposals(self, proposals: List[TradeProposal]) -> List[Dict]:
        # signals mode: emit and return without touching state
        if self.is_signals_mode:
            return [self._emit_signal(p) for p in proposals]

        results = []
        is_entry_batch = (self.state.position == "FLAT")
        filled_entry_props: List[Tuple[TradeProposal, Dict]] = []

        # H15: kite.margins() pre-check on live entry batches. If the
        # broker reports insufficient available balance, refuse the batch
        # entirely — without this, leg B rejects on margin AFTER leg A has
        # filled, and C2 reversal eats the ~₹3k round-trip cost. Skipped
        # for paper, for exits (we already own the position), and when
        # the margins() call itself fails (transient kite hiccup — let
        # the order through and rely on C2 reversal if it rejects).
        # M-B5: tick-level cooldown decrement. Fires ONCE per call to
        # execute_proposals (≈ once per pair per tick), regardless of how
        # many legs the batch contains. Runs BEFORE margin precheck so a
        # cooldown'd pair doesn't burn a margins() call (kite is the
        # thing most likely to be broken). If the decrement clears the
        # cooldown to 0, also clear the fail_streak so the very next
        # FAILED outcome doesn't immediately re-arm the cooldown.
        # Both gates run BEFORE the signal-publish hook (review of PR #96):
        # publishing an ENTRY that a local gate then voids left subscribers
        # holding a structure the master never opened (margin path returned
        # [] before the CANCEL reconcile) or whipsawed them with an
        # ENTRY+CANCEL pair every tick of a backoff window.
        if not self.is_paper_mode and self._place_order_skip_ticks_left > 0:
            self._place_order_skip_ticks_left -= 1
            if self._place_order_skip_ticks_left == 0:
                self._place_order_fail_streak = 0
        backoff_active = (not self.is_paper_mode
                          and self._place_order_skip_ticks_left > 0)

        # Skipped during an M-B5 backoff window: _live_execute fails every
        # leg regardless, so the precheck's two broker round-trips would be
        # pure waste against the client that is already the thing most likely
        # to be broken (matches the "doesn't burn a margins() call" intent
        # of the cooldown ordering above).
        if (is_entry_batch and not self.is_paper_mode and proposals
                and not backoff_active):
            if not self._margin_precheck_ok(proposals):
                return []

        # Issue #90: publish the decision as a §4 signal BEFORE executing on
        # the master book — subscribers must never trail the master's own
        # fills (§7.2), and an exit signal must go out even if the master's
        # own exit orders then fail. Entries are NOT published while the
        # M-B5 backoff is armed (_live_execute will fail every leg, so the
        # master cannot open — same reasoning as HALT_NEW_ENTRIES: no
        # intent, no signal); exits publish regardless — the exit decision
        # stands even when the master's own orders are failing. Publish
        # failures are logged CRITICAL but never block the trading loop:
        # managing the live book beats telling subscribers about it.
        # getattr: research/backtest_pairs.py and the test fixtures build instances
        # via __new__ (no __init__), so the attribute may not exist there.
        published_entry = None
        if getattr(self, "_signal_publisher", None) is not None and proposals:
            if is_entry_batch:
                if not backoff_active:
                    published_entry = self._publish_entry_signal(proposals)
            else:
                self._publish_exit_signal(proposals)

        # M-S4 baseline, captured at entry-batch START (code-review follow-up
        # 2026-07-11): _apply_fill books each entry leg's costs into
        # realized_pnl, so a baseline captured AFTER the fills (the old
        # _set_position_from_legs placement) structurally excluded entry
        # costs from every closed row's per-trade delta — Σ rows could never
        # reconcile with the headline. Captured here, the whole trade
        # (entry costs → rehedges → exit) lands inside one delta window.
        # Harmless when the batch then fails: the baseline is only read by
        # _record_close, and the next entry batch re-captures it.
        if is_entry_batch and proposals:
            self.state.realized_at_entry = self.state.realized_pnl
            self.state.tx_costs_at_entry = self.state.total_transaction_costs

        # COMPLETE is the whitelist (not !FAILED) — PENDING/REJECTED/
        # CANCELLED returned by _live_execute all share the property that
        # the order did NOT settle, and applying the fill on those would
        # book a phantom position.
        for prop in proposals:
            result = (self._paper_execute(prop) if self.is_paper_mode
                      else self._live_execute(prop))
            results.append(result)
            # M-B5: track consecutive place_order failures in live mode so
            # a known-broken account doesn't burn ~360 retries × 6h. Only
            # arm/clear on the live path; paper mode shouldn't gate live
            # exposure.
            if not self.is_paper_mode:
                self._track_place_order_outcome(result)
            if result.get("status") != "COMPLETE":
                logger.warning(
                    "Order not COMPLETE for %s: status=%s error=%s",
                    prop.tradingsymbol, result.get("status"),
                    result.get("error"),
                )
                continue
            self._apply_fill(prop, result)
            if is_entry_batch:
                filled_entry_props.append((prop, result))

        # Entry-batch atomicity: if any leg failed AND others filled,
        # reverse the filled ones immediately. A naked single leg is the
        # worst-case outcome of a hedged strategy — never leave one open.
        if (is_entry_batch and filled_entry_props
                and len(filled_entry_props) < len(proposals)):
            logger.critical(
                "ENTRY BATCH PARTIAL FILL: %d of %d legs filled — "
                "reversing filled legs to avoid naked exposure",
                len(filled_entry_props), len(proposals),
            )
            self._reverse_filled_legs(filled_entry_props)

        # Classify the batch outcome to set position direction
        if is_entry_batch and self.state.legs:
            self._set_position_from_legs()

        # Issue #90: reconcile the published ENTRY with what actually
        # happened on the master book. Established → adopt the group id so
        # exits correlate (§4.11); not established (all legs rejected, or
        # the partial batch was reversed to flat) → CANCEL so subscribers
        # aren't left holding a structure the master never opened.
        if published_entry is not None:
            if self.state.position != "FLAT":
                self.state.position_group_id = (
                    published_entry["position_group_id"]
                )
            else:
                self._publish_cancel_signal(published_entry)

        # If the book is now flat, log the closed trade
        if not self.state.legs and not is_entry_batch:
            self._record_close()
            self.state.position = "FLAT"
            held_through_split = bool(self.state.entry_time and splits_after(
                (self.symbol_a, self.symbol_b), self.state.entry_time.date()))
            self.state.entry_time = None
            self.state.entry_z = 0.0
            self.state.entry_spread = 0.0
            self.state.effective_stop_z = 0.0
            self.state.unrealized_pnl = 0.0
            # M-S3: reset the debounce counter so the NEXT position starts
            # fresh; otherwise a closing trade's counter could leak into a
            # new entry's first ticks.
            self.state.mean_revert_streak = 0
            # H5: promote the reason stashed by _build_exit_proposals onto
            # state so scan_and_propose can enforce the cooldown across
            # ticks (and sessions, via state serialization).
            self.state.last_exit_time = self._clock()
            self.state.last_exit_reason = self._pending_exit_reason
            # A stop means the spread left the band the wrong way. Arm the
            # re-entry gate and freeze the baseline it will be judged against.
            if self._pending_exit_reason == "STOP":
                self.state.stop_rearm_pending = True
                self.state.stop_rearm_as_of = None
                # Opened before a split: β is in the old unit and the window in
                # the new one, so their spread is no baseline. Use the fallback.
                stats = None if held_through_split else self._rolling_window_stats()
                if stats is not None:
                    self.state.stop_rearm_mean, self.state.stop_rearm_std = stats
                    self.state.stop_rearm_beta = self.hedge_ratio
                else:
                    # No computable window (thin history). Leave the frozen
                    # baseline unset — _stop_rearm_cleared_by falls back to the
                    # live window, which is the pre-2026-08-08 behaviour and
                    # still strictly better than no latch.
                    self.state.stop_rearm_mean = None
                    self.state.stop_rearm_std = None
                    self.state.stop_rearm_beta = None
            self._pending_exit_reason = None
            # Issue #90: the position this group identified no longer
            # exists; the EXIT signal (published at decision time above)
            # already closed the group on the bus.
            self.state.position_group_id = None

        return results

    # ── Issue #90: signal-plane publishing (opt-in via signal_publisher) ──
    # Every book-mutating decision flows through execute_proposals, so these
    # three hooks cover the full inventory: ENTRY (scan), EXIT for every
    # reason (MEAN_REVERT/STOP/MAX_HOLD from check_and_rehedge, EXPIRY/
    # OPS_FORCE via the runner's flatten_one), and CANCEL when a published
    # entry fails to establish. Publish failures log CRITICAL and never
    # interrupt trading — the live book's safety outranks the bus.

    def _publish_entry_signal(self, proposals) -> Optional[Dict]:
        from signal_plane import pair_trading_signals as sigmap
        try:
            envelope = sigmap.build_entry_signal(
                self, proposals,
                z=(self._pending_entry_z
                   if getattr(self, "_pending_entry_z", None) is not None
                   else 0.0),
            )
            return self._signal_publisher.publish(envelope)
        except Exception as e:
            logger.critical(
                "SIGNAL PUBLISH FAILED (ENTRY %s/%s): %s — trading "
                "continues; the bus is missing this entry, so no exit "
                "will be published for it either",
                self.symbol_a, self.symbol_b, e,
            )
            return None

    def _publish_exit_signal(self, proposals) -> None:
        from signal_plane import pair_trading_signals as sigmap
        from signal_plane.contract import uuid7
        try:
            group = self.state.position_group_id
            bootstrap = group is None
            if bootstrap:
                # Position pre-dates signal history (opened before the
                # publisher was wired, or its ENTRY publish failed). Exits
                # are money events — publish anyway via the explicit
                # unmatched-entry escape rather than staying silent.
                group = uuid7()
            envelope = sigmap.build_exit_signal(
                self, proposals,
                reason=self._pending_exit_reason or "EXIT",
                group_id=group,
            )
            self._signal_publisher.publish(envelope, allow_unknown_group=True)
            if bootstrap:
                # Remember the group so a retry of a failed exit fill next
                # tick is suppressed as already-closed, not re-bootstrapped.
                self.state.position_group_id = group
        except Exception as e:
            logger.critical(
                "SIGNAL PUBLISH FAILED (EXIT %s/%s, reason=%s): %s — "
                "trading continues but SUBSCRIBERS WERE NOT TOLD TO EXIT. "
                "A retry only happens if the master still holds and a "
                "later exit decision fires; if the master's own exit "
                "fills now, the bus permanently misses this exit — "
                "OPERATOR: audit logs/signal-bus against the book.",
                self.symbol_a, self.symbol_b, self._pending_exit_reason, e,
            )

    def _publish_cancel_signal(self, entry_record: Dict) -> None:
        from signal_plane import pair_trading_signals as sigmap
        try:
            envelope = sigmap.build_cancel_signal(
                self,
                group_id=entry_record["position_group_id"],
                entry_signal_id=entry_record["signal_id"],
                entry_spot=entry_record["reference"]["spot"],
                detail="all legs rejected or partial batch reversed to flat",
            )
            self._signal_publisher.publish(envelope)
        except Exception as e:
            logger.critical(
                "SIGNAL PUBLISH FAILED (CANCEL %s/%s): %s — subscribers "
                "may hold a structure the master never opened; manual "
                "review of the signal bus required",
                self.symbol_a, self.symbol_b, e,
            )

    def generate_eod_report(self) -> Dict:
        spread, prices = self._observe_spread()
        z = self._z_score(spread) if spread is not None else None
        return {
            "strategy": self.name,
            "pair": (self.symbol_a, self.symbol_b),
            "hedge_ratio": self.hedge_ratio,
            "position": self.state.position,
            "current_z": z,
            "entry_z": self.state.entry_z,
            "realized_pnl": self.state.realized_pnl,
            "unrealized_pnl": self.state.unrealized_pnl,
            "transaction_costs": self.state.total_transaction_costs,
            "n_closed_trades": len(self.state.closed_trades),
            "spread_history_size": len(self._spread_history),
            # Session-delta fields (added 2026-05-19 when run_paper_pairs
            # stopped flattening at EOD). realized_pnl above is cumulative
            # across sessions; these two are this-session-only so the
            # verifier and dashboard can still compute per-day P&L.
            "session_realized_delta": (
                self.state.realized_pnl - self._session_start_realized
            ),
            "session_unrealized_delta": (
                self.state.unrealized_pnl - self._session_start_unrealized
            ),
        }

    # ══════════════════════════════════════════════════════════
    # CROSS-SESSION PERSISTENCE
    # ══════════════════════════════════════════════════════════

    def serialize_state(self) -> Dict:
        """Snapshot strategy state so the paper runner can persist it across
        sessions. Counterpart of restore_state(). hedge_ratio is included so
        the runner can detect a screener β-drift on a still-held position.

        Note: `_spread_history` is intentionally NOT serialised. It's
        deterministic from bhavcopy at session start (see _seed_spread_history)
        and today's bhavcopy view is always one day fresher than yesterday's
        saved view. The runner re-seeds it after restore.
        """
        return {
            "pair": [self.symbol_a, self.symbol_b],
            "hedge_ratio": self.hedge_ratio,
            # Exit thresholds in force, so the dashboard shows the real bands.
            "exit_z": self.exit_z,
            "exit_debounce_ticks": self.exit_debounce_ticks,
            "max_holding_days": self.max_holding_days,
            "state": {
                "position": self.state.position,
                "entry_z": self.state.entry_z,
                "entry_time": (
                    self.state.entry_time.isoformat()
                    if self.state.entry_time else None
                ),
                "entry_spread": self.state.entry_spread,
                "effective_stop_z": self.state.effective_stop_z,
                "legs": [
                    {
                        "symbol": leg.symbol,
                        "tradingsymbol": leg.tradingsymbol,
                        "lot_size": leg.lot_size,
                        "quantity": leg.quantity,
                        "entry_price": leg.entry_price,
                        "current_price": leg.current_price,
                        "expiry": leg.expiry,
                    }
                    for leg in self.state.legs
                ],
                "realized_pnl": self.state.realized_pnl,
                "unrealized_pnl": self.state.unrealized_pnl,
                "total_transaction_costs": self.state.total_transaction_costs,
                "mean_revert_streak": self.state.mean_revert_streak,
                "realized_at_entry": self.state.realized_at_entry,
                "tx_costs_at_entry": self.state.tx_costs_at_entry,
                "ledger_anchor": self.state.ledger_anchor,
                "closed_trades": [
                    self._serialise_closed_trade(t)
                    for t in self.state.closed_trades
                ],
                # H5: post-STOP cooldown bookkeeping. Persisted so a stop-out
                # at 14:30 IST still gates re-entry at next session's open.
                # Older state files without these keys restore as None on the
                # next line — equivalent to no active cooldown.
                "last_exit_time": (
                    self.state.last_exit_time.isoformat()
                    if self.state.last_exit_time else None
                ),
                "last_exit_reason": self.state.last_exit_reason,
                # 2026-08-07: the re-arm gate exists precisely to outlive a
                # session, so it MUST round-trip through the state file — a
                # flag that resets at 09:15 is the bug it replaces.
                "stop_rearm_pending": self.state.stop_rearm_pending,
                # Naked-leg latch: must survive a restart, or tomorrow's
                # runner treats the stray leg as an ordinary FLAT pair.
                "unwind_pending": self.state.unwind_pending,
                # Display-only fields for the Positions tab (PR #18).
                "last_z": _finite_or_none(self.state.last_z),
                "last_z_at": _ist_iso(self.state.last_z_at),
                # The stop check_and_rehedge actually applies.
                "stop_z_in_force": (self.state.effective_stop_z or self.stop_z)
                if self.state.position != "FLAT" else None,
                "held_trading_days": self._held_trading_days(),
                # The frozen pre-stop baseline the latch is judged against.
                # Without it the latch survives the session but its yardstick
                # does not, and tomorrow's re-seeded window clears it.
                "stop_rearm_mean": self.state.stop_rearm_mean,
                "stop_rearm_std": self.state.stop_rearm_std,
                "stop_rearm_beta": self.state.stop_rearm_beta,
                "stop_rearm_as_of": (self.state.stop_rearm_as_of.isoformat()
                                     if self.state.stop_rearm_as_of else None),
                # Issue #90: signal correlation id for the open position.
                # Older state files restore this as None (bootstrap path).
                "position_group_id": self.state.position_group_id,
            },
        }

    def restore_state(self, blob: Dict) -> None:
        """Inverse of serialize_state(). Fails loudly on shape mismatch — a
        corrupted or partial state file must not silently degrade into a
        fresh-start strategy (Rule 12).

        Does NOT mutate self.hedge_ratio or self._spread_history — those are
        the runner's responsibility (it decides whether to honour the saved β
        for held positions, and re-seeds spread history from today's bhavcopy).
        """
        saved_pair = blob.get("pair")
        if list(saved_pair or []) != [self.symbol_a, self.symbol_b]:
            raise ValueError(
                f"State pair {saved_pair!r} does not match strategy "
                f"({self.symbol_a}/{self.symbol_b})"
            )
        state_blob = blob["state"]
        self.state.position = state_blob["position"]
        self.state.entry_z = float(state_blob["entry_z"])
        et = state_blob.get("entry_time")
        self.state.entry_time = datetime.fromisoformat(et) if et else None
        self.state.entry_spread = float(state_blob["entry_spread"])
        self.state.effective_stop_z = float(state_blob["effective_stop_z"])
        self.state.legs = [
            PairLeg(
                symbol=l["symbol"],
                tradingsymbol=l["tradingsymbol"],
                lot_size=int(l["lot_size"]),
                quantity=int(l["quantity"]),
                entry_price=float(l["entry_price"]),
                current_price=float(l.get("current_price", l["entry_price"])),
                # Pre-upgrade state files carry no expiry — "" keeps those
                # legs on the leg-less exit-signal path.
                expiry=str(l.get("expiry", "") or ""),
            )
            for l in state_blob["legs"]
        ]
        self.state.realized_pnl = float(state_blob["realized_pnl"])
        self.state.unrealized_pnl = float(state_blob["unrealized_pnl"])
        self.state.total_transaction_costs = float(state_blob["total_transaction_costs"])
        self.state.closed_trades = [
            self._deserialise_closed_trade(t)
            for t in state_blob.get("closed_trades", [])
        ]
        # H5: cooldown bookkeeping. .get() with None default keeps older
        # state files (pre-H5) backwards-compatible — no key → no active
        # cooldown, which matches their prior behaviour.
        last_exit_time = state_blob.get("last_exit_time")
        self.state.last_exit_time = (
            datetime.fromisoformat(last_exit_time) if last_exit_time else None
        )
        self.state.last_exit_reason = state_blob.get("last_exit_reason")
        # Backwards-compat: state files written before 2026-08-07 have no
        # flag. Derive it from the recorded exit reason so a pair stopped out
        # on the last pre-upgrade session still has to prove reversion — the
        # loop this closes was live at the time those files were written.
        self.state.stop_rearm_pending = bool(state_blob.get(
            "stop_rearm_pending",
            self.state.last_exit_reason == "STOP" and not state_blob["legs"],
        ))
        # A FLAT pair that still carries legs is a stray (naked) leg whatever
        # the flag says — files written before the latch existed included.
        self.state.unwind_pending = bool(
            state_blob.get("unwind_pending")
            or (state_blob.get("position", "FLAT") == "FLAT" and state_blob["legs"])
        )
        # Display-only (Positions tab). Never allowed to fail a restore: a bad
        # value here must not abandon a live position (PR #18 review).
        self.state.last_z = _finite_or_none(state_blob.get("last_z"))
        try:
            lza = state_blob.get("last_z_at")
            ts = datetime.fromisoformat(lza) if lza else None
            if ts is not None and ts.tzinfo is not None:
                # Back to the runner's naive-IST clock.
                ts = ts.astimezone(ZoneInfo("Asia/Kolkata")).replace(tzinfo=None)
            self.state.last_z_at = ts
        except (TypeError, ValueError):
            self.state.last_z_at = None

        def _opt_float(key):
            v = state_blob.get(key)
            return None if v is None else float(v)

        # Absent in pre-2026-08-08 state files; _stop_rearm_cleared_by then
        # falls back to the live rolling window (the weaker test, but still a
        # latch — never a silent bypass).
        self.state.stop_rearm_mean = _opt_float("stop_rearm_mean")
        self.state.stop_rearm_std = _opt_float("stop_rearm_std")
        self.state.stop_rearm_beta = _opt_float("stop_rearm_beta")
        as_of = state_blob.get("stop_rearm_as_of")
        self.state.stop_rearm_as_of = date.fromisoformat(as_of) if as_of else None
        self._restate_stop_baseline()
        # M-S3: backwards-compat — older state files don't carry the streak.
        self.state.mean_revert_streak = int(state_blob.get("mean_revert_streak") or 0)
        # M-S4: backwards-compat — older state files don't carry per-trade
        # baselines. Default to current cumulative figures so a restored
        # mid-trade position records a 0-PnL trade at close rather than
        # double-counting (a one-shot loss the first time after the upgrade).
        self.state.realized_at_entry = float(
            state_blob.get("realized_at_entry", self.state.realized_pnl)
        )
        self.state.tx_costs_at_entry = float(
            state_blob.get("tx_costs_at_entry", self.state.total_transaction_costs)
        )
        # Issue #90: backwards-compat — pre-signal-plane state files carry
        # no group id; None routes exits through the bootstrap escape.
        self.state.position_group_id = state_blob.get("position_group_id")
        # Ledger reconciliation (code-review follow-up 2026-07-11). Identity:
        # headline = anchor + Σ closed-row deltas + open-position delta. A
        # pre-anchor state file self-anchors on this first restore (absorbing
        # pre-fix rows that exclude entry costs, and any historical surgery);
        # from then on the anchor is fixed, so NEW drift — state surgery, an
        # accounting bug, or an aborted-entry reversal's unattributed costs —
        # warns loudly. This is the LIVE book: a warning here means stop and
        # look before trusting the headline.
        from .base import reconcile_ledger
        ledger_sum = sum(
            float(t.get("realized_pnl", 0.0) or 0.0)
            for t in self.state.closed_trades
        )
        if self.state.position != "FLAT":
            ledger_sum += self.state.realized_pnl - self.state.realized_at_entry
        raw_anchor = state_blob.get("ledger_anchor")
        if raw_anchor is None:
            self.state.ledger_anchor = self.state.realized_pnl - ledger_sum
            logger.info(
                "ledger anchor self-set to ₹%.2f (first restore with "
                "reconciliation; absorbs pre-2026-07-11 rows that exclude "
                "entry costs) — future drift from this point warns",
                self.state.ledger_anchor)
        else:
            self.state.ledger_anchor = float(raw_anchor)
        reconcile_ledger(self.state.realized_pnl,
                         self.state.ledger_anchor + ledger_sum,
                         logger, self.name)
        # Re-baseline session deltas against the restored cumulative figures.
        self._capture_session_baseline()
        # M-S1: warn if the reseeded spread distribution has drifted enough
        # that the restored entry_z is materially different from what
        # today's window would compute for the same entry_spread. The
        # state's effective_stop_z is anchored to the OLD distribution; a
        # large drift means stop-z math fires against an unintended band.
        if self.state.position != "FLAT":
            self._warn_on_std_drift()

    def _warn_on_std_drift(self) -> None:
        stats = self._rolling_window_stats()
        if stats is None:
            return
        mean, std = stats
        recomputed_z = (self.state.entry_spread - mean) / std
        # Threshold 0.5σ: anything tighter triggers on routine daily drift;
        # anything looser misses regime shifts the audit cares about.
        drift = abs(recomputed_z - self.state.entry_z)
        if drift > 0.5:
            logger.warning(
                "M-S1: spread distribution drifted since entry — "
                "saved entry_z=%.3f, today's seed recomputes to %.3f "
                "(drift=%.3f σ). effective_stop_z=%.3f is calibrated to "
                "the OLD distribution; stop will fire %.3f σ earlier/"
                "later than intended under today's seed.",
                self.state.entry_z, recomputed_z, drift,
                self.state.effective_stop_z,
                drift,
            )

    def _capture_session_baseline(self) -> None:
        self._session_start_realized = self.state.realized_pnl
        self._session_start_unrealized = self.state.unrealized_pnl

    @staticmethod
    def _serialise_closed_trade(trade: Dict) -> Dict:
        out = dict(trade)
        for k in ("exit_time", "entry_time"):
            v = out.get(k)
            if isinstance(v, datetime):
                out[k] = v.isoformat()
        return out

    @staticmethod
    def _deserialise_closed_trade(blob: Dict) -> Dict:
        out = dict(blob)
        for k in ("exit_time", "entry_time"):
            v = out.get(k)
            if isinstance(v, str):
                try:
                    out[k] = datetime.fromisoformat(v)
                except ValueError:
                    pass
        return out

    def _get_nfo_instruments(self, *, retry: bool = False,
                              max_retries: int = 3,
                              base_backoff_s: float = 1.0) -> List[dict]:
        """H19: return the injected NFO dump if the runner pre-fetched one,
        otherwise fall back to a lazy kite.instruments('NFO') call that
        also fills the cache so subsequent ticks reuse it.

        retry=False (default): returns [] on fetch failure so callers in
            hot paths (_resolve_futures) can short-circuit safely without
            paying retry latency on transient failures.

        retry=True (H18): retries up to `max_retries` times with
            exponential backoff (base_backoff_s × 2**attempt). If every
            attempt fails, raises the last exception so the caller can
            decide whether to abort. Used by legs_expire_on at session
            end where silent-False would mean holding into cash settlement.
        """
        if self._nfo_instruments_cache is not None:
            return self._nfo_instruments_cache
        if not retry:
            try:
                self._nfo_instruments_cache = self.client.instruments("NFO") or []
            except Exception as e:
                logger.warning("instruments('NFO') failed: %s", e)
                return []
            return self._nfo_instruments_cache
        last_exc: Optional[Exception] = None
        for attempt in range(max_retries):
            try:
                result = self.client.instruments("NFO") or []
                self._nfo_instruments_cache = result
                if attempt > 0:
                    logger.info(
                        "instruments('NFO') succeeded on retry #%d", attempt,
                    )
                return result
            except Exception as e:
                last_exc = e
                if attempt + 1 < max_retries:
                    wait = base_backoff_s * (2 ** attempt)
                    logger.warning(
                        "instruments('NFO') failed (attempt %d/%d): %s — "
                        "retrying in %.1fs",
                        attempt + 1, max_retries, e, wait,
                    )
                    time.sleep(wait)
        raise RuntimeError(
            f"instruments('NFO') failed {max_retries} consecutive times; "
            f"last error: {last_exc!r}"
        )

    def legs_expire_on(self, today: date) -> bool:
        """True if any open leg's futures contract has its last trading day
        on `today`. The paper runner uses this to force-flatten before
        contract expiry rather than holding a contract into settlement.

        H18: when this is asked AND there are open legs, the NFO fetch
        retries up to 3× with backoff and raises on persistent failure
        rather than silently returning False. A silent False on expiry
        day means carrying a contract into cash settlement — the worst
        possible outcome — so we'd rather the runner exit non-zero and
        alert the operator than silently proceed.
        """
        if not self.state.legs:
            return False
        instruments = self._get_nfo_instruments(retry=True)
        if not instruments:
            # H18: empty list with no exception is the "broker returned
            # nothing" edge — treat as failure to surface (don't carry).
            raise RuntimeError(
                "instruments('NFO') returned an empty list — cannot verify "
                "whether held legs expire today. Refusing to silently "
                "return False."
            )
        expiry_by_ts: Dict[str, date] = {}
        for row in instruments:
            ts = row.get("tradingsymbol")
            if not ts:
                continue
            exp = row.get("expiry")
            if isinstance(exp, str):
                try:
                    exp = datetime.strptime(exp[:10], "%Y-%m-%d").date()
                except ValueError:
                    continue
            elif hasattr(exp, "date"):
                exp = exp.date()
            if exp is not None:
                expiry_by_ts[ts] = exp
        return any(
            expiry_by_ts.get(leg.tradingsymbol) == today
            for leg in self.state.legs
        )

    # ══════════════════════════════════════════════════════════
    # SPREAD / Z-SCORE
    # ══════════════════════════════════════════════════════════

    def _observe_spread(self) -> Tuple[Optional[float], Dict[str, float]]:
        """Fetch live front-month quotes for both legs and return (spread, prices).

        Does NOT mutate `_spread_history`. The rolling z-window is daily-only,
        seeded once at __init__ from bhavcopy and untouched intraday — see
        2026-05-13 incident in tasks/todo.md where appending minute-tick
        observations collapsed the rolling std (60-day daily seed got
        overwritten by ~6 hours of intraday wiggle), making `|z|=2` trigger
        on intraday-noise excursions and producing 28 round-trips of pure
        cost bleed. The strategy is tuned on daily-bar spread distributions;
        the z denominator must come from the same distribution.
        """
        prices = {}
        for sym in (self.symbol_a, self.symbol_b):
            fut = self._resolve_futures(sym)
            if not fut:
                return None, {}
            quote = self._get_last_price(fut["tradingsymbol"])
            if quote is None:
                return None, {}
            prices[sym] = quote
        spread = prices[self.symbol_a] - self.hedge_ratio * prices[self.symbol_b]
        return spread, prices

    def _rolling_window_stats(self) -> Optional[Tuple[float, float]]:
        """Return (mean, std) of the last `lookback_days` of seeded spread
        observations, or None if the window is too thin or std is zero.

        Single source of truth for `_z_score` and the cost-hurdle filter so
        both compute against the same baseline.
        """
        recent = self._spread_history[-self.lookback_days:]
        if len(recent) < max(20, self.lookback_days // 4):
            return None
        mean = float(np.mean(recent))
        std = float(np.std(recent))
        if std == 0:
            return None
        return mean, std

    def _z_score(self, spread_now: float) -> Optional[float]:
        stats = self._rolling_window_stats()
        if stats is None:
            return None
        mean, std = stats
        return (spread_now - mean) / std

    # ══════════════════════════════════════════════════════════
    # PROPOSAL BUILDERS
    # ══════════════════════════════════════════════════════════

    def _build_entry_proposals(
        self, direction: PairPosition, z: float,
        spread: float, prices: Dict[str, float],
    ) -> List[TradeProposal]:
        """
        LONG_SPREAD  → buy A, sell hedge-equivalent B (expect spread to rise)
        SHORT_SPREAD → sell A, buy hedge-equivalent B (expect spread to fall)

        Sizing follows Varsity Trading Systems Ch. 13/14 (share-count β-weighted):
        spread = A − β·B is hedged by qty_B_shares = |β|·qty_A_shares. We anchor
        on `lots_per_leg` lots of A; if that would round B below 1 lot
        (Varsity Ch. 14: HDFC β=0.79 vs ICICI lot 2750), we anchor on B and
        scale A up to preserve the share-count ratio.

        If max_leg_notional is set, both legs scale down proportionally so the
        hedge ratio is preserved.
        """
        fut_a = self._resolve_futures(self.symbol_a)
        fut_b = self._resolve_futures(self.symbol_b)
        if not (fut_a and fut_b):
            return []

        # M-B3: refuse new entries when either leg's expiry == today. The
        # `_exp_date(r) >= today` filter in _resolve_futures returns the
        # contract settling at 15:30 on expiry day, so a 14:00 entry on
        # that contract is a same-day exit by construction (and loses
        # the round-trip cost). Exits on existing held positions are
        # unaffected — they target the leg's stored tradingsymbol, not
        # today's front-month. Parses expiry the same way _resolve_futures
        # does (exp[:10] slice tolerates "YYYY-MM-DDTHH:MM:SS" forms).
        today = self._clock().date()
        for fut in (fut_a, fut_b):
            exp = fut.get("expiry")
            try:
                if isinstance(exp, str):
                    exp_date = datetime.strptime(exp[:10], "%Y-%m-%d").date()
                elif hasattr(exp, "date"):
                    exp_date = exp.date()
                else:
                    exp_date = exp  # assume already a date
            except (ValueError, AttributeError, TypeError):
                exp_date = None
            if exp_date == today:
                logger.warning(
                    "%s/%s: refusing new entry — %s expires today (%s); "
                    "would settle at 15:30 IST.",
                    self.symbol_a, self.symbol_b,
                    fut.get("tradingsymbol"), exp_date,
                )
                return []

        # Refuse if 1 lot of EITHER leg busts the cap — we can't size below
        # 1 lot, so the cap can't be honoured under any anchoring.
        if self.max_leg_notional:
            one_lot_a_notional = fut_a["lot_size"] * prices[self.symbol_a]
            one_lot_b_notional = fut_b["lot_size"] * prices[self.symbol_b]
            if max(one_lot_a_notional, one_lot_b_notional) > self.max_leg_notional:
                logger.warning(
                    "%s/%s: 1 lot of the larger leg deploys ₹%.0f, exceeds cap ₹%.0f — skipping entry",
                    self.symbol_a, self.symbol_b,
                    max(one_lot_a_notional, one_lot_b_notional),
                    self.max_leg_notional,
                )
                return []

        # Share-count β-weighted sizing (Varsity Ch. 13/14).
        beta_abs = abs(self.hedge_ratio)
        qty_a = self.lots_per_leg
        target_b_shares = beta_abs * qty_a * fut_a["lot_size"]
        qty_b = round(target_b_shares / fut_b["lot_size"])
        if qty_b < 1:
            # Anchoring on A would put B below 1 lot — flip the anchor to B
            # and scale A up so the realized ratio still tracks β. This is
            # the Varsity HDFC/ICICI case (small β, big lot mismatch).
            qty_b = self.lots_per_leg
            target_a_shares = qty_b * fut_b["lot_size"] / beta_abs
            qty_a = max(round(target_a_shares / fut_a["lot_size"]), 1)

        notional_a = qty_a * fut_a["lot_size"] * prices[self.symbol_a]
        notional_b = qty_b * fut_b["lot_size"] * prices[self.symbol_b]

        # Apply per-leg cap by scaling BOTH legs down proportionally.
        if self.max_leg_notional:
            max_natural = max(notional_a, notional_b)
            if max_natural > self.max_leg_notional:
                scale = self.max_leg_notional / max_natural
                # H12: surface aggressive notional-cap clamps. If the cap
                # forces a >2× downscale, the operator's --lots-per-leg
                # config is bigger than the cap can support — flag it so
                # they tighten either knob deliberately rather than learn
                # via a much-smaller-than-expected fill.
                if scale < 0.5:
                    logger.warning(
                        "%s/%s: notional cap clamped lots from (%d, %d) "
                        "by %.1fx (scale=%.3f). Either --lots-per-leg is "
                        "too large for --max-leg-notional, or β is so "
                        "skewed that the smaller side is forced to 1 lot.",
                        self.symbol_a, self.symbol_b, qty_a, qty_b,
                        1.0 / scale, scale,
                    )
                qty_a = max(int(round(qty_a * scale)), 1)
                qty_b = max(int(round(qty_b * scale)), 1)

        # Cost-hurdle gate: refuse entries whose expected ₹ move from current z
        # back to the exit band is below the cost-hurdle threshold.
        if not self._expected_edge_passes_cost_hurdle(
            z, prices, qty_a, qty_b, fut_a, fut_b,
        ):
            return []

        # Sign convention: spread = A - β·B
        # LONG_SPREAD wants spread to rise → +A, sign of -β on B
        # SHORT_SPREAD wants spread to fall → -A, sign of +β on B
        beta_sign = 1 if self.hedge_ratio >= 0 else -1
        if direction == "LONG_SPREAD":
            side_a, side_b = "BUY", ("SELL" if beta_sign > 0 else "BUY")
        else:
            side_a, side_b = "SELL", ("BUY" if beta_sign > 0 else "SELL")

        # Net directional exposure of the structure we are about to open. With
        # both legs on the same side (β<0) there is NO offsetting leg: the
        # position is a leveraged directional basket, and the z-score stop bounds
        # SPREAD divergence, not market drawdown. Across 31 real open positions
        # from the baseline/persistent books (2026-08-29) every same-side
        # position scored 1.00 while opposed positions ranged 0.03–0.31, so a cap
        # between those separates them without naming leg direction.
        # NOTE this system sizes by share-count β (raw-price spread A − βB), not
        # dollar-weighted, so its opposed pairs do NOT net to ~0 the way the
        # kalman system's do — pick the threshold from the logged values here,
        # not from that system's.
        sign_a = 1 if side_a == "BUY" else -1
        sign_b = 1 if side_b == "BUY" else -1
        # Recompute from the FINAL lots: the max_leg_notional clamp above rounds
        # each leg to a whole lot with a floor of 1, which can shift the realized
        # ratio away from the pre-clamp notionals.
        final_a = qty_a * fut_a["lot_size"] * prices[self.symbol_a]
        final_b = qty_b * fut_b["lot_size"] * prices[self.symbol_b]
        gross = final_a + final_b
        net = sign_a * final_a + sign_b * final_b
        net_pct = abs(net) / gross if gross > 0 else 0.0
        if net_pct > self.max_net_exposure_pct:
            logger.info(
                "%s/%s: entry skipped — net directional exposure ₹%.0f is %.0f%% "
                "of ₹%.0f gross, over the %.0f%% cap (β=%.4f): this structure is "
                "a directional basket, not a hedge",
                self.symbol_a, self.symbol_b, net, 100 * net_pct, gross,
                100 * self.max_net_exposure_pct, self.hedge_ratio,
            )
            return []
        logger.info("%s/%s: entry net exposure ₹%.0f (%.0f%% of ₹%.0f gross)",
                    self.symbol_a, self.symbol_b, net, 100 * net_pct, gross)

        rationale = (
            f"{direction} on {self.symbol_a}/{self.symbol_b} "
            f"z={z:.2f} (entry_z={self.entry_z}) "
            f"spread={spread:.2f} β={self.hedge_ratio:.4f}"
        )
        # Issue #90: stash the decision z for the signal-publish hook in
        # execute_proposals (mirrors the _pending_exit_reason pattern).
        self._pending_entry_z = z
        return [
            self._make_fut_proposal(fut_a, qty_a, prices[self.symbol_a], side_a, rationale),
            self._make_fut_proposal(fut_b, qty_b, prices[self.symbol_b], side_b, rationale),
        ]

    # Hedge-ratio drift past this fraction means the weekly re-screen refitted
    # the relationship materially, so a spread level frozen under the old β no
    # longer describes the same series and the latch cannot be evaluated
    # against it. Observed drift across a normal re-screen is ~3%.
    STOP_REARM_BETA_TOLERANCE = 0.10

    def _restate_stop_baseline(self) -> None:
        """Carry the frozen stop baseline across a split of either leg.

        The spread is A − β·B. Dividing A's price by f divides the spread and β
        by f; dividing B's by f multiplies β by f and leaves the spread alone.
        Without this the re-screened β is off by f, reads as a refit, and
        _stop_rearm_cleared_by releases a pair whose spread never came back."""
        st = self.state
        since = st.stop_rearm_as_of or (
            st.last_exit_time.date() if st.last_exit_time else None)
        if (not st.stop_rearm_pending or since is None or st.stop_rearm_mean is None
                or not st.stop_rearm_std or not st.stop_rearm_beta):
            return
        done = []
        for ex, f in price_factors(self.symbol_a):
            if ex > since:
                st.stop_rearm_mean /= f
                st.stop_rearm_std /= f
                st.stop_rearm_beta /= f
                done.append((ex, self.symbol_a, f))
        for ex, f in price_factors(self.symbol_b):
            if ex > since:
                st.stop_rearm_beta *= f
                done.append((ex, self.symbol_b, f))
        if done:
            st.stop_rearm_as_of = max(done)[0]
            logger.warning(
                "[%s/%s] post-STOP baseline restated for %s; still no re-entry until "
                "the spread returns to the band.", self.symbol_a, self.symbol_b,
                ", ".join(f"{s} x{f:g} on {ex}" for ex, s, f in done))

    def _stop_rearm_cleared_by(self, spread: float,
                               live_z: float) -> Tuple[bool, str]:
        """Has the spread proved it still reverts since the stop?

        Judged against the mean/std frozen when the stop fired, NOT the live
        rolling window. The runner re-seeds `_spread_history` from bhavcopy
        every session and the window is only `lookback_days` long, so a
        permanent dislocation is absorbed into the rolling mean within a few
        sessions — the live |z| then drops back inside `entry_z` with no
        reversion at all, clearing the latch and re-admitting the pair at the
        new, broken level. Freezing the baseline makes the test require an
        actual price move back toward where the spread used to trade.

        Falls back to the live window when no frozen baseline exists (state
        written before 2026-08-08, or a stop taken on history too thin to
        compute stats). That is the weaker pre-existing test, but it is still
        a latch, so the fallback never silently disables the gate.
        """
        mean = self.state.stop_rearm_mean
        std = self.state.stop_rearm_std
        beta = self.state.stop_rearm_beta

        if mean is None or not std:
            inside = abs(live_z) < self.entry_z
            return inside, (
                f"z={live_z:.2f} vs ±{self.entry_z:.2f} (live window; no "
                f"frozen stop baseline)"
            )

        if beta is not None and abs(beta) > 1e-9:
            drift = abs(self.hedge_ratio - beta) / abs(beta)
            if drift > self.STOP_REARM_BETA_TOLERANCE:
                # A materially refitted β is a different spread series, and
                # the screener re-validated cointegration to produce it. The
                # frozen level is meaningless now; release rather than latch
                # the pair forever on a stale yardstick.
                return True, (
                    f"hedge ratio refitted {beta:.4f}→{self.hedge_ratio:.4f} "
                    f"({drift:.0%} > {self.STOP_REARM_BETA_TOLERANCE:.0%}); "
                    f"frozen stop baseline no longer describes this spread"
                )

        frozen_z = (spread - mean) / std
        return abs(frozen_z) < self.entry_z, (
            f"z={frozen_z:.2f} against the frozen pre-stop baseline "
            f"(µ={mean:.2f} σ={std:.2f}) vs ±{self.entry_z:.2f}; "
            f"live-window z={live_z:.2f}"
        )

    def _is_in_stop_cooldown(self) -> bool:
        """H5: True if the last exit was a STOP and the cooldown window has
        not yet elapsed. Default cooldown is 60 min — long enough that the
        spread either reverts (so re-entry is wanted on its own merits) or
        drifts further (so re-entry would have been wrong anyway).
        Set stop_cooldown_minutes=0 to disable. Reasons other than STOP
        don't arm the gate."""
        if self.stop_cooldown_minutes <= 0:
            return False
        if self.state.last_exit_reason != "STOP":
            return False
        if self.state.last_exit_time is None:
            return False
        elapsed_min = (
            (self._clock() - self.state.last_exit_time).total_seconds() / 60.0
        )
        if elapsed_min < self.stop_cooldown_minutes:
            logger.info(
                "[%s/%s] STOP cooldown active: %.1f of %d min elapsed since "
                "last stop-out — no re-entry yet.",
                self.symbol_a, self.symbol_b,
                elapsed_min, self.stop_cooldown_minutes,
            )
            return True
        return False

    def _build_exit_proposals(
        self, reason: str, z: float, prices: Dict[str, float],
    ) -> List[TradeProposal]:
        # Use the leg's STORED tradingsymbol, not today's front-month
        # via _resolve_futures. Pre-fix: a position held over a roll
        # would exit on the new front-month (opening a naked position)
        # while the original-contract leg sat unmanaged.
        # H5: stash the reason so execute_proposals can promote it onto
        # state once the legs actually fill and the book goes flat. The
        # exit proposals themselves only carry it in the rationale string.
        self._pending_exit_reason = reason
        rationale = (
            f"EXIT_{reason} on {self.symbol_a}/{self.symbol_b} "
            f"z={z:.2f} entry_z={self.state.entry_z:.2f}"
        )
        proposals = []
        for leg in self.state.legs:
            side = "SELL" if leg.quantity > 0 else "BUY"
            price = prices.get(leg.symbol, leg.current_price)
            proposals.append(
                self._make_exit_proposal_from_leg(leg, price, side, rationale)
            )
        return proposals

    def _make_exit_proposal_from_leg(self, leg, price: float,
                                      side: str, rationale: str
                                      ) -> TradeProposal:
        # Build the exit proposal from the leg's stored contract identity,
        # not today's resolved front-month. instrument_token isn't required
        # by place_order (tradingsymbol is the routing key).
        notional = price * leg.lot_size * abs(leg.quantity)
        return TradeProposal(
            tradingsymbol=leg.tradingsymbol,
            instrument_token=0,
            strike=0.0,
            expiry=leg.expiry,
            option_type="FUT",
            lot_size=int(leg.lot_size),
            quantity=int(abs(leg.quantity)),
            price=float(price),
            transaction_type=side,
            iv=0.0,
            bid_ask_spread_pct=0.0,
            margin_required=notional * 0.20,
            rationale=rationale,
        )

    def _expected_edge_passes_cost_hurdle(
        self,
        z_now: float,
        prices: Dict[str, float],
        qty_a: int,
        qty_b: int,
        fut_a: dict,
        fut_b: dict,
    ) -> bool:
        """True if expected ₹ gain at mean-reversion ≥ multiplier × round-trip cost.

        Expected ₹ gain uses Varsity Ch. 13 share-count β-weighted P&L: when
        the spread changes by 1 in the favourable direction, P&L ≈
        qty_a_shares (the B leg is sized to cancel β·ΔB, so net P&L per unit
        spread move equals the A-leg share count). Expected Δspread =
        (|z_now| − exit_z) × rolling_std. Cost is the full round-trip
        (entry + exit on both legs) at the current quotes, summed via the
        existing FUT branch of `estimate_transaction_cost`.

        Approximation: exit prices are unknown at entry, so cost is computed
        at entry prices. This is conservative on average — actual exit
        notional drifts with the trade — and good enough as a yes/no filter.
        """
        if self.min_edge_multiplier <= 0:
            return True

        stats = self._rolling_window_stats()
        if stats is None:
            # No baseline → no edge estimate → refuse. (Reaching here means
            # the seeded window is too thin; the __init__ WARN already fired.)
            return False
        _mean, std = stats

        # Expected Δspread magnitude when mean-reverting from z_now to ±exit_z.
        expected_dspread = (abs(z_now) - self.exit_z) * std
        if expected_dspread <= 0:
            return False

        qty_a_shares = qty_a * fut_a["lot_size"]
        expected_gain_inr = expected_dspread * qty_a_shares

        # LIVE-GATE FREEZE: pin the legacy futures exchange and stamp rates here
        # so the cost-accuracy fixes (2026-06-19: a ~10x-high FUT exchange
        # charge, ~30% of round-trip cost; 2026-12-30: stamp duty 0.003% ->
        # 0.002%, 0.1 bp per buy) do NOT silently loosen this live
        # entry hurdle. Re-tuning the pair gate to the corrected cost is a
        # separate, deliberate decision — until then this runner's behavior is
        # unchanged. (Accounting in _apply_fill uses the corrected default.)
        from strategies.taleb_karpathy import (
            _FUT_EXCHANGE_RATE_LEGACY,
            _FUT_STAMP_RATE_LEGACY,
            estimate_transaction_cost,
        )
        rt_cost = (
            estimate_transaction_cost(
                prices[self.symbol_a], qty_a, fut_a["lot_size"], "BUY",
                instrument_type="FUT", fut_exchange_rate=_FUT_EXCHANGE_RATE_LEGACY,
                fut_stamp_rate=_FUT_STAMP_RATE_LEGACY,
            )
            + estimate_transaction_cost(
                prices[self.symbol_b], qty_b, fut_b["lot_size"], "SELL",
                instrument_type="FUT", fut_exchange_rate=_FUT_EXCHANGE_RATE_LEGACY,
                fut_stamp_rate=_FUT_STAMP_RATE_LEGACY,
            )
            + estimate_transaction_cost(
                prices[self.symbol_a], qty_a, fut_a["lot_size"], "SELL",
                instrument_type="FUT", fut_exchange_rate=_FUT_EXCHANGE_RATE_LEGACY,
                fut_stamp_rate=_FUT_STAMP_RATE_LEGACY,
            )
            + estimate_transaction_cost(
                prices[self.symbol_b], qty_b, fut_b["lot_size"], "BUY",
                instrument_type="FUT", fut_exchange_rate=_FUT_EXCHANGE_RATE_LEGACY,
                fut_stamp_rate=_FUT_STAMP_RATE_LEGACY,
            )
        )

        threshold = self.min_edge_multiplier * rt_cost
        if expected_gain_inr < threshold:
            logger.info(
                "%s/%s: skipping entry — expected ₹%.0f gain < %.2f× round-trip "
                "cost ₹%.0f (threshold ₹%.0f) at z=%.2f, std=%.2f",
                self.symbol_a, self.symbol_b,
                expected_gain_inr, self.min_edge_multiplier,
                rt_cost, threshold, z_now, std,
            )
            return False
        return True

    def _make_fut_proposal(
        self, fut: dict, quantity: int, price: float,
        transaction_type: str, rationale: str,
    ) -> TradeProposal:
        notional = price * fut["lot_size"] * quantity
        return TradeProposal(
            tradingsymbol=fut["tradingsymbol"],
            instrument_token=int(fut.get("instrument_token", 0)),
            strike=0.0,
            expiry=str(fut.get("expiry", "")),
            option_type="FUT",
            lot_size=int(fut["lot_size"]),
            quantity=int(quantity),
            price=float(price),
            transaction_type=transaction_type,
            iv=0.0,
            bid_ask_spread_pct=0.0,
            margin_required=notional * 0.20,  # rough 20% SPAN+exposure proxy
            rationale=rationale,
        )

    # ══════════════════════════════════════════════════════════
    # FILL HANDLING / STATE UPDATES
    # ══════════════════════════════════════════════════════════

    def _apply_fill(self, prop: TradeProposal,
                    result: Optional[Dict] = None) -> None:
        # Use the actual fill (from _live_execute polling or _paper_execute)
        # when available; fall back to proposal values for legacy callers
        # (direct test invocations).
        filled_lots = (result.get("filled_lots") if result else None) or prop.quantity
        fill_price = (result.get("average_price") if result else None) or prop.price

        symbol = self._symbol_from_tradingsymbol(prop.tradingsymbol)
        signed_qty = filled_lots if prop.transaction_type == "BUY" else -filled_lots

        # Transaction cost — stock futures cost model is close enough to
        # the existing FUT branch in dynamic_hedger.estimate_transaction_cost.
        from strategies.taleb_karpathy import estimate_transaction_cost
        cost = estimate_transaction_cost(
            fill_price, filled_lots, prop.lot_size, prop.transaction_type,
            instrument_type="FUT",
        )
        self.state.total_transaction_costs += cost
        self.state.realized_pnl -= cost

        existing = next((l for l in self.state.legs if l.symbol == symbol), None)
        if existing is None:
            self.state.legs.append(PairLeg(
                symbol=symbol, tradingsymbol=prop.tradingsymbol,
                lot_size=prop.lot_size, quantity=signed_qty,
                entry_price=fill_price, current_price=fill_price,
                expiry=str(prop.expiry or ""),
            ))
            return

        old_qty = existing.quantity
        new_qty = old_qty + signed_qty
        if new_qty == 0:
            realized = (fill_price - existing.entry_price) * old_qty * existing.lot_size
            self.state.realized_pnl += realized
            self.state.legs.remove(existing)
            logger.info("Closed %s leg: realized ₹%.0f", symbol, realized)
        elif old_qty * signed_qty < 0:
            closed_qty = min(abs(old_qty), abs(signed_qty)) * (1 if old_qty > 0 else -1)
            realized = (fill_price - existing.entry_price) * closed_qty * existing.lot_size
            self.state.realized_pnl += realized
            existing.quantity = new_qty
        else:
            # Adding to position — VWAP entry price
            existing.entry_price = (
                existing.entry_price * old_qty + fill_price * signed_qty
            ) / new_qty
            existing.quantity = new_qty

    def _set_position_from_legs(self) -> None:
        leg_a = next((l for l in self.state.legs if l.symbol == self.symbol_a), None)
        leg_b = next((l for l in self.state.legs if l.symbol == self.symbol_b), None)
        if leg_a is None or leg_b is None:
            return
        self.state.position = "LONG_SPREAD" if leg_a.quantity > 0 else "SHORT_SPREAD"
        self.state.entry_time = self._clock()
        # entry_spread/entry_z from the actual fill prices, not from
        # _spread_history[-1] (which is yesterday's daily close under the
        # seed-only-z regime — stale by hours).
        entry_spread = leg_a.entry_price - self.hedge_ratio * leg_b.entry_price
        self.state.entry_spread = entry_spread
        self.state.entry_z = self._z_score(entry_spread) or 0.0
        # Widen the stop band by safety_buffer past |entry_z|, but never below
        # the global stop_z floor — shallow entries still respect the original
        # band.
        self.state.effective_stop_z = max(
            self.stop_z, abs(self.state.entry_z) + self.safety_buffer,
        )
        # M-S4 baselines are NOT captured here: this runs after the entry
        # fills booked their costs, which would exclude them from the trade's
        # delta (they are captured at entry-batch start in execute_proposals;
        # code-review follow-up 2026-07-11).

    def _update_unrealized(self, prices: Dict[str, float]) -> None:
        unrealized = 0.0
        for leg in self.state.legs:
            cur = prices.get(leg.symbol, leg.current_price)
            leg.current_price = cur
            unrealized += (cur - leg.entry_price) * leg.quantity * leg.lot_size
        self.state.unrealized_pnl = unrealized

    def _record_close(self) -> None:
        # M-S4: record per-trade P&L (delta from entry baseline) instead
        # of the running cumulative total. The old shape made adjacent
        # rows differ only by a few %, and per-trade audit required
        # diff'ing — fragile when rows are reordered or filtered.
        # `cumulative_realized_pnl` is preserved as a second column so
        # readers that need the running total still have it.
        trade_realized = self.state.realized_pnl - self.state.realized_at_entry
        trade_costs = self.state.total_transaction_costs - self.state.tx_costs_at_entry
        self.state.closed_trades.append({
            "exit_time": self._clock(),
            "entry_time": self.state.entry_time,
            "entry_z": self.state.entry_z,
            "entry_spread": self.state.entry_spread,
            "realized_pnl": trade_realized,
            "transaction_costs": trade_costs,
            "cumulative_realized_pnl": self.state.realized_pnl,
            "position": self.state.position,
        })

    # ══════════════════════════════════════════════════════════
    # KITE / DATA HELPERS
    # ══════════════════════════════════════════════════════════

    def _resolve_futures(self, symbol: str) -> Optional[dict]:
        """Return {tradingsymbol, lot_size, expiry, instrument_token} for the
        front-month STF on `symbol`, cached per session."""
        if symbol in self._cached_futures:
            return self._cached_futures[symbol]
        instruments = self._get_nfo_instruments()
        if not instruments:
            return None

        today = self._clock().date()
        candidates = [
            i for i in instruments
            if i.get("name") == symbol and i.get("instrument_type") == "FUT"
        ]
        if not candidates:
            logger.warning("No FUT contracts found for %s", symbol)
            return None

        # Smallest expiry on or after today
        def _exp_date(row):
            exp = row.get("expiry")
            if isinstance(exp, str):
                return datetime.strptime(exp[:10], "%Y-%m-%d").date()
            if hasattr(exp, "date"):
                return exp.date()
            return exp

        future_rows = [r for r in candidates if _exp_date(r) >= today]
        if not future_rows:
            return None
        front = min(future_rows, key=_exp_date)

        info = {
            "tradingsymbol": front["tradingsymbol"],
            "lot_size": int(front.get("lot_size", 0) or 0),
            "expiry": front.get("expiry"),
            "instrument_token": int(front.get("instrument_token", 0) or 0),
        }
        self._cached_futures[symbol] = info
        return info

    # A batched snapshot is trusted for this long. Order placement and fill
    # polling inside a tick take ~10 s per leg, so a tick-start snapshot read
    # by a later pair would decide on prices tens of seconds old (PR #12
    # review). Past this age every read goes back to a fresh quote.
    TICK_QUOTE_MAX_AGE_S = 3.0
    # Snapshot marker: the batch was rate-limited, so this tick reads no
    # quotes at all rather than bursting 2N single requests into a 429.
    RATE_LIMITED = "__rate_limited__"

    def quote_keys(self) -> List[str]:
        """Front-month NFO keys this pair's spread reads each tick. The runner
        batches them across every pair into one quotes request (Kotak takes
        up to 50). Held legs are not included: nothing reads them from the
        snapshot, and an expired or illiquid one would fail the whole batch."""
        keys = []
        for sym in (self.symbol_a, self.symbol_b):
            fut = self._resolve_futures(sym)
            if fut:
                keys.append(f"NFO:{fut['tradingsymbol']}")
        return keys

    def set_tick_quotes(self, snapshot: Optional[Dict[str, float]],
                        taken_at: Optional[float] = None) -> None:
        """Install (or clear, with None) this tick's batched last prices."""
        self._tick_quotes = snapshot
        self._tick_quotes_at = time.monotonic() if taken_at is None else taken_at

    def _snapshot_price(self, key: str):
        """(hit, price) from the tick snapshot; hit=False means quote fresh."""
        snap = getattr(self, "_tick_quotes", None)   # __new__-built fixtures
        if snap is None:
            return False, None
        age = time.monotonic() - getattr(self, "_tick_quotes_at", 0.0)
        if age > self.TICK_QUOTE_MAX_AGE_S:
            return False, None
        if snap.get(self.RATE_LIMITED):
            return True, None                        # skip, don't burst
        if key in snap:
            return True, snap[key]
        return False, None

    def _get_last_price(self, tradingsymbol: str) -> Optional[float]:
        key = f"NFO:{tradingsymbol}"
        # Batched per-tick snapshot first (2026-10-07: one request per leg,
        # two runners firing at second :00, ran the account into Kotak 429s).
        hit, price = self._snapshot_price(key)
        if hit:
            return price
        try:
            quote = self.client.quote([key])
            return float(quote[key]["last_price"])
        except _TOKEN_ERRORS as e:
            # H8: token expired mid-session. Refresh once and retry.
            if not self._try_refresh_broker("quote", tradingsymbol, e):
                return None
            try:
                quote = self.client.quote([key])
                return float(quote[key]["last_price"])
            except Exception as e2:
                logger.critical(
                    "quote failed for %s even after token refresh: %s",
                    tradingsymbol, e2,
                )
                return None
        except Exception as e:
            logger.warning("quote failed for %s: %s", tradingsymbol, e)
            return None

    def _margin_precheck_ok(self, proposals: List[TradeProposal]) -> bool:
        # H15: returns True if the entry batch should proceed, False if
        # kite.margins() reports insufficient available balance.
        # Transient margins() failure → True (let order flow; C2 reversal
        # handles any post-fact margin reject).
        try:
            margins = self.client.margins()
        except _TOKEN_ERRORS as e:
            if not self._try_refresh_broker("margins", "entry_precheck", e):
                logger.warning(
                    "%s/%s: margins() raised TokenException with no refresh — "
                    "proceeding without margin precheck", self.symbol_a, self.symbol_b,
                )
                return True
            try:
                margins = self.client.margins()
            except Exception as e2:
                logger.warning(
                    "%s/%s: margins() failed after token refresh (%s) — "
                    "proceeding without margin precheck",
                    self.symbol_a, self.symbol_b, e2,
                )
                return True
        except Exception as e:
            logger.warning(
                "%s/%s: margins() failed (%s) — proceeding without margin precheck",
                self.symbol_a, self.symbol_b, e,
            )
            return True

        try:
            # Prefer equity.net: Zerodha's own free-margin figure. It includes
            # pledged collateral (preserving the 2026-06-11 fix — a fully
            # pledged account shows live_balance=0 with all usable margin
            # under available.collateral) AND subtracts utilised debits.
            # The previous live_balance+collateral sum double-counted
            # collateral already consumed by open positions (2026-07-13:
            # ₹690k computed vs ₹464k actual net). Caveat (operator-
            # accepted): the exchange's 50:50 rule means cash short of 50%
            # of margin accrues Zerodha delayed-payment interest
            # (~0.035%/day) while a position is on.
            equity = margins["equity"]
            if not isinstance(equity, dict):
                # None / non-dict blob (degraded payload): raise into the
                # shape-guard below rather than let equity.get(...) throw an
                # AttributeError that escapes this handler.
                raise TypeError("equity blob is not a dict")
            net = equity.get("net")
            # cash/collateral are for the log breakdown only; read them
            # defensively so a missing/renamed available blob can NEVER
            # discard a valid `net` (the actual gating figure).
            avail_blob = equity.get("available")
            if not isinstance(avail_blob, dict):
                avail_blob = {}
            cash = float(avail_blob.get("live_balance") or 0)
            collateral = float(avail_blob.get("collateral") or 0)
            if net is not None:
                available = float(net)
                gate_source = "net"
            else:
                # No net figure — gate on cash+collateral, which needs a
                # usable available blob; nothing to gate on otherwise.
                if not avail_blob:
                    raise KeyError("margins() has neither 'net' nor 'available'")
                available = cash + collateral
                gate_source = "cash+collateral"
        except (KeyError, TypeError, ValueError, AttributeError) as e:
            logger.warning(
                "%s/%s: margins() shape unexpected (%s) — proceeding without "
                "margin precheck", self.symbol_a, self.symbol_b, e,
            )
            return True

        required = self._batch_margin_required(proposals)
        if required > available:
            logger.warning(
                "%s/%s: insufficient margin — required ₹%.0f > available ₹%.0f "
                "(%s; cash ₹%.0f, collateral ₹%.0f). Skipping entry batch (H15).",
                self.symbol_a, self.symbol_b, required, available, gate_source,
                cash, collateral,
            )
            return False
        return True

    def _batch_margin_required(self, proposals: List[TradeProposal]) -> float:
        """Broker-quoted margin for the entry batch, with estimate fallback.

        kite.basket_order_margins(consider_positions=True) returns what the
        RMS will actually demand for these orders given existing positions —
        the only number that is correct for cross-stock pairs, where SPAN
        nets nothing and the 0.20×notional proposal estimate understates
        high-vol legs by up to ~35% (2026-07-03: ADANIENT/RELIANCE real
        ₹511k vs estimated ₹328k; 2026-07-13: SBILIFE/HDFCLIFE rejected at
        the broker after the estimate passed). max(initial, final) is used
        because legs are placed sequentially: the peak (pre-benefit)
        requirement must clear, not just the settled basket figure.

        Any API failure or shape surprise falls back to the Σ estimate —
        same don't-block-on-flake philosophy as the margins() call; the C2
        batch reversal remains the backstop for a post-fact broker reject.
        """
        estimate = sum(float(p.margin_required or 0) for p in proposals)
        # getattr default covers __new__-built backtest/test instances that
        # skip __init__ (same pattern as _signal_publisher etc.).
        headroom = getattr(self, "_margin_headroom", DEFAULT_MARGIN_HEADROOM)
        # Built outside the try: a bug in the proposal fields (None price,
        # etc.) is a code error, not an "API flake", and must not be silently
        # reclassified into the estimate fallback.
        params = [
            {
                "exchange": "NFO",
                "tradingsymbol": p.tradingsymbol,
                "transaction_type": p.transaction_type,
                "variety": "regular",
                "product": "NRML",
                "order_type": "LIMIT",
                "quantity": int(abs(p.quantity)) * int(p.lot_size),
                "price": float(p.price),
            }
            for p in proposals
        ]

        def _quote() -> float:
            basket = self.client.basket_order_margins(params, consider_positions=True)
            # max(initial, final): legs are placed sequentially, so the peak
            # (pre-netting-benefit) requirement must clear, not just the
            # settled basket figure.
            return max(
                float(basket["initial"]["total"]),
                float(basket["final"]["total"]),
            )

        try:
            raw = _quote()
        except _TOKEN_ERRORS as e:
            # Mirror the margins() sibling: refresh-and-retry once. Without
            # this, a token invalidated between margins() and this call
            # (2026-06-17 concurrent-login incident class) would silently
            # degrade the gate to the understated Σ estimate — the exact
            # 2026-07-13 failure this precheck exists to prevent.
            if not self._try_refresh_broker("basket_order_margins", "entry_precheck", e):
                logger.warning(
                    "%s/%s: basket_order_margins TokenException, no refresh — "
                    "falling back to Σ estimate ₹%.0f",
                    self.symbol_a, self.symbol_b, estimate,
                )
                return estimate
            try:
                raw = _quote()
            except Exception as e2:
                logger.warning(
                    "%s/%s: basket_order_margins failed after refresh (%s) — "
                    "falling back to Σ estimate ₹%.0f",
                    self.symbol_a, self.symbol_b, e2, estimate,
                )
                return estimate
        except Exception as e:
            logger.warning(
                "%s/%s: basket_order_margins failed (%s) — falling back to "
                "Σ estimate ₹%.0f (known to understate cross-stock pairs)",
                self.symbol_a, self.symbol_b, e, estimate,
            )
            return estimate

        if raw <= 0:
            # Shape-valid but vacuous quote (zeroed totals from a degraded RMS
            # response) would pass the gate trivially — trust the estimate
            # instead rather than book a phantom-zero requirement.
            logger.warning(
                "%s/%s: basket_order_margins returned non-positive total "
                "(₹%.0f) — falling back to Σ estimate ₹%.0f",
                self.symbol_a, self.symbol_b, raw, estimate,
            )
            return estimate

        required = raw * headroom
        logger.info(
            "%s/%s: broker basket margin ₹%.0f ×%.2f headroom → ₹%.0f (est ₹%.0f)",
            self.symbol_a, self.symbol_b, raw, headroom, required, estimate,
        )
        return required

    def _try_refresh_broker(self, op: str, ctx: str, err: Exception) -> bool:
        # H8: refresh the kite client via the runner-supplied callback.
        # Returns True if a fresh client is now bound, False if no callback
        # was provided or the refresh itself failed (caller MUST handle
        # the failure path — typically by returning a FAILED order or None).
        if self._broker_refresh is None:
            logger.error(
                "TokenException during %s (%s) but no broker_refresh callback "
                "is configured — cannot recover: %s", op, ctx, err,
            )
            return False
        try:
            self.client = self._broker_refresh()
            logger.warning(
                "Token refreshed mid-session after %s on %s: %s", op, ctx, err,
            )
            return True
        except Exception as e:
            logger.critical(
                "broker_refresh callback failed during %s (%s): original=%s "
                "refresh_err=%s", op, ctx, err, e,
            )
            return False

    def _symbol_from_tradingsymbol(self, tradingsymbol: str) -> str:
        # Existing legs first: a rolled-leg's tradingsymbol may not match
        # today's _cached_futures (which holds today's front-month).
        # Without this lookup, an exit fill for a rolled contract would
        # fabricate a phantom leg keyed on the contract code.
        for leg in self.state.legs:
            if leg.tradingsymbol == tradingsymbol:
                return leg.symbol
        for sym, fut in self._cached_futures.items():
            if fut["tradingsymbol"] == tradingsymbol:
                return sym
        # Don't silently fabricate a symbol — that's how phantom legs
        # accumulated pre-fix. Caller (_apply_fill) is exception-wrapped
        # by tick_one so the strategy survives but the bad fill surfaces.
        raise ValueError(
            f"Cannot reverse-map tradingsymbol={tradingsymbol!r} to a known "
            f"symbol. cache={[f['tradingsymbol'] for f in self._cached_futures.values()]} "
            f"state_legs={[l.tradingsymbol for l in self.state.legs]}"
        )

    def _holidays(self) -> set:
        if self._holidays_cache is None:
            self._holidays_cache = _load_holidays()
        return self._holidays_cache

    def _trading_days_to_expiry(self) -> Optional[int]:
        """Trading days from today to the nearer leg's front-month expiry.

        The pair is flattened when EITHER leg expires, so the binding contract
        is the earlier of the two. Returns None when the contract can't be
        resolved (no NFO dump / unknown symbol), which the caller treats as
        "don't gate" — the same fail-open stance _resolve_futures already
        takes in the entry path, since a hard failure there would take the
        book offline for a data problem.
        """
        today = self._clock().date()
        holidays = self._holidays()
        remaining = []
        for sym in (self.symbol_a, self.symbol_b):
            fut = self._resolve_futures(sym)
            if not fut:
                return None
            exp = fut.get("expiry")
            if isinstance(exp, str):
                try:
                    exp = datetime.strptime(exp[:10], "%Y-%m-%d").date()
                except ValueError:
                    return None
            elif hasattr(exp, "date"):
                exp = exp.date()
            if exp is None:
                return None
            remaining.append(_trading_days_between(today, exp, holidays))
        return min(remaining) if remaining else None

    def _seed_spread_history(self) -> None:
        """
        Bootstrap the rolling spread series from cached bhavcopy front-month STF
        closes for both legs. If bhavcopy isn't available the strategy starts
        with an empty buffer and accumulates intraday observations until z-score
        becomes computable (~20 ticks).

        Prefers the runner-injected `_spread_panel` (audit 1.1): one bhavcopy
        read shared by every pair instead of ~520 CSVs re-read per pair —
        the per-pair reads kept the live runner blind past 09:19. Per-pair
        column slicing stays here either way.
        """
        if self._spread_panel is not None:
            panel = self._spread_panel
        else:
            try:
                from core.screen_pairs import load_front_month_panel
                panel = load_front_month_panel(
                    [self.symbol_a, self.symbol_b],
                    min_coverage=0.5,
                )
            except Exception as e:
                logger.warning(
                    "Could not seed spread history from bhavcopy: %s — "
                    "z-score will be unavailable until ~20 intraday ticks accumulate.",
                    e,
                )
                return

        if self.symbol_a not in panel.columns or self.symbol_b not in panel.columns:
            logger.warning("Bhavcopy panel missing one or both pair legs; spread seed empty")
            return

        seed = (panel[self.symbol_a] - self.hedge_ratio * panel[self.symbol_b]).dropna().tolist()
        # Keep at most lookback_days*3 so the warm-up doesn't dominate the rolling window
        self._spread_history = seed[-self.lookback_days * 3:]
        logger.info(
            "Seeded %d historical spread observations for %s/%s",
            len(self._spread_history), self.symbol_a, self.symbol_b,
        )

    @staticmethod
    def _top_screener_pair() -> Tuple[str, str, float]:
        if not PAIR_CANDIDATES_PATH.exists():
            raise FileNotFoundError(
                f"{PAIR_CANDIDATES_PATH} not found — "
                "run `python -m core.screen_pairs` to generate pair candidates first."
            )
        df = pd.read_csv(PAIR_CANDIDATES_PATH).sort_values("rank_score")
        if df.empty:
            raise RuntimeError(f"{PAIR_CANDIDATES_PATH} has no candidates")
        # Filter to pairs the strategy can actually trade. The screener has no
        # β-range filter, so its row 0 (best rank_score) can be a pair the
        # __init__ guard would reject — see 2026-05-08 LT/MARUTI β=0.077 incident.
        beta_abs = df["hedge_ratio"].abs()
        tradeable = df[(beta_abs >= HEDGE_RATIO_MIN) & (beta_abs <= HEDGE_RATIO_MAX)]
        if tradeable.empty:
            raise RuntimeError(
                f"{PAIR_CANDIDATES_PATH} has {len(df)} candidates but none with "
                f"|β| in [{HEDGE_RATIO_MIN}, {HEDGE_RATIO_MAX}] — re-run "
                "`python -m core.screen_pairs` or set pair_trading.symbol_a/b in config."
            )
        row = tradeable.iloc[0]
        return str(row["symbol_a"]), str(row["symbol_b"]), float(row["hedge_ratio"])

    # ══════════════════════════════════════════════════════════
    # EXECUTION (paper / live)
    # ══════════════════════════════════════════════════════════

    def _paper_execute(self, prop: TradeProposal) -> Dict:
        # M-B1: apply the same validate_order gate as the live path so a
        # NaN/garbage proposal doesn't "fill" in paper while it would
        # reject in live. Paper-vs-live divergence here historically
        # hid mis-priced quotes that only surfaced at cutover.
        try:
            validate_order(prop)
        except OrderValidationError as e:
            logger.error("[PAPER] Order rejected pre-submit: %s — %s", e, prop)
            return {"order_id": None, "status": "FAILED",
                    "filled_lots": 0, "average_price": 0.0,
                    "error": f"validation: {e}", "mode": "paper"}
        # M-B2: model spread crossing as a one-sided fill-price slip.
        # Pre-fix, paper filled at exact LTP; live crosses the bid/ask
        # so day-1 live P&L diverged from paper by the real spread × qty
        # per round-trip. Apply `paper_slippage_bps / 1e4` one-way on the
        # unfavourable side (buyer pays LTP × (1 + slip), seller hits
        # LTP × (1 − slip)). Set paper_slippage_bps=0 in config to
        # disable for tests that need exact fills.
        slip = self.paper_slippage_bps / 1e4
        fill_price = (prop.price * (1.0 + slip)
                      if prop.transaction_type == "BUY"
                      else prop.price * (1.0 - slip))
        logger.info(
            "[PAPER] %s %d lots %s @ %.2f (LTP %.2f, slip %.1fbp) — %s",
            prop.transaction_type, prop.quantity, prop.tradingsymbol,
            fill_price, prop.price, self.paper_slippage_bps, prop.rationale,
        )
        return {
            "order_id": f"PAPER-{int(time.time() * 1000)}",
            "status": "COMPLETE",
            "filled_lots": prop.quantity,
            "average_price": fill_price,
            "mode": "paper",
        }

    def _order_executor(self):
        # Audit 2.2: delegate live order placement to the shared
        # OrderExecutor (place -> poll-until-terminal -> cancel /
        # partial-reverse, marketable LIMIT). The executor was ported FROM
        # this strategy so semantics are identical; pair keeps the
        # surrounding M-B5 backoff (gate below + _track_place_order_outcome),
        # H15 margin precheck, and C2 batch reversal. Lazy so __new__-bypass
        # tests and paper/signals runs never construct it.
        if getattr(self, "_live_order_executor", None) is None:
            from .order_executor import OrderExecutor
            self._live_order_executor = OrderExecutor(
                self.client,
                order_tag=self._order_tag,
                limit_protection_pct=self.limit_protection_pct,
                exchange="NFO",
                get_instruments=self._get_nfo_instruments,
                broker_refresh=self._broker_refresh,
            )
        return self._live_order_executor

    def _live_execute(self, prop: TradeProposal,
                      bypass_backoff: bool = False) -> Dict:
        # Marketable LIMIT with protection (Zerodha rejects naked MARKET on
        # F&O). State is booked only on a confirmed COMPLETE inside the shared
        # executor (poll-until-terminal, cancel-on-timeout, H7 inline
        # partial-reverse); execute_proposals applies the C2 batch reversal on
        # any FAILED sibling leg.
        # M-B5: consecutive-failure backoff. Check (don't decrement) the
        # tick-counter here so a multi-leg batch in one tick only counts as
        # ONE tick of cooldown; the decrement happens in execute_proposals
        # before the per-prop loop.
        # bypass_backoff: closing a naked leg reduces risk, so the M-B5
        # backoff (which exists to stop hammering a broken account with new
        # exposure) must not hold an unwind back for up to an hour.
        if self._place_order_skip_ticks_left > 0 and not bypass_backoff:
            logger.warning(
                "%s/%s: place_order backoff in effect (%d ticks remaining)",
                self.symbol_a, self.symbol_b,
                self._place_order_skip_ticks_left,
            )
            return {"order_id": None, "status": "FAILED",
                    "filled_lots": 0, "average_price": 0.0,
                    "error": "place_order backoff (M-B5)",
                    "mode": "live"}
        executor = self._order_executor()
        # Rebind in case the runner swapped the kite client (token refresh).
        executor.client = self.client
        return executor.execute(prop)

    def _track_place_order_outcome(self, result: Dict) -> None:
        # M-B5: streak-based backoff. Threshold = 3 consecutive failures
        # arms a skip window starting at 5 ticks and doubling on each
        # subsequent re-arm (cap 60 ticks ≈ 1h at 60s tick cadence).
        # The "backoff" FAILED return from _live_execute decrements
        # skip_ticks_left BEFORE returning, so a re-arm there doesn't
        # double-count.
        threshold = 3
        cap = 60
        # Not a broker refusal: arming the backoff would hold off the retry that
        # adopts the fill once the order can be read.
        if result.get("status") == "UNKNOWN":
            return
        if result.get("status") == "COMPLETE":
            if self._place_order_fail_streak:
                logger.info("%s/%s: place_order recovered — clearing streak",
                            self.symbol_a, self.symbol_b)
            self._place_order_fail_streak = 0
            self._place_order_skip_window = 5
            return
        # Don't compound the streak while the cooldown is already running
        # — that would cancel the skip window's purpose (allow time to
        # heal). The cooldown FAILED return is already counted by its own
        # decrement in _live_execute.
        if self._place_order_skip_ticks_left > 0:
            return
        self._place_order_fail_streak += 1
        if self._place_order_fail_streak >= threshold:
            self._place_order_skip_ticks_left = self._place_order_skip_window
            logger.warning(
                "%s/%s: %d consecutive place_order failures — backing off "
                "for %d ticks (M-B5)",
                self.symbol_a, self.symbol_b, self._place_order_fail_streak,
                self._place_order_skip_window,
            )
            self._place_order_skip_window = min(self._place_order_skip_window * 2, cap)
            self._place_order_fail_streak = 0

    def settle_unknown_orders(self) -> List[str]:
        """Contracts blocked by an order whose outcome is unknown, for any pair
        on this runner, after reading this pair's own once more."""
        from .order_executor import blocked_contracts

        executor = getattr(self, "_live_order_executor", None)
        return executor.settle_unresolved() if executor is not None else blocked_contracts()

    def _order_tag(self, prop: TradeProposal) -> str:
        # Kite tag limit is 20 chars. Short symbol prefixes so the broker
        # UI can tell algo-pair orders apart from manual flow.
        sa = (self.symbol_a or "")[:5]
        sb = (self.symbol_b or "")[:5]
        return f"pair-{sa}-{sb}"[:20]

    # At most this many close orders per stray leg per session. Each attempt
    # is preceded by a broker position check, so a close that filled but was
    # reported FAILED is seen as flat next tick, never re-sent; the cap bounds
    # a broker that keeps accepting then contradicting itself.
    MAX_UNWIND_ATTEMPTS = 5

    def _broker_shares(self, tradingsymbol: str) -> Optional[int]:
        """Signed net shares the broker holds in one contract, None if unknown."""
        try:
            net = (self.client.positions() or {}).get("net", []) or []
        except Exception as e:
            logger.critical("%s/%s: positions() failed before unwind: %s",
                            self.symbol_a, self.symbol_b, e)
            return None
        total = 0
        for row in net:
            if row.get("tradingsymbol") == tradingsymbol:
                total += int(row.get("quantity", 0) or 0)
        return total

    def _drop_leg_closed_outside(self, leg) -> None:
        """Remove a stray leg the broker no longer holds (a manual square-off,
        or a close that filled unseen). No order of ours, so no cost: book the
        mark against entry and drop it."""
        logger.critical("%s/%s: broker is flat in %s — dropping the stray leg "
                        "from state", self.symbol_a, self.symbol_b,
                        leg.tradingsymbol)
        mark = leg.current_price or leg.entry_price
        self.state.realized_pnl += (
            (mark - leg.entry_price) * leg.quantity * leg.lot_size)
        self.state.legs.remove(leg)

    def sync_stray_legs(self, broker_net: Dict[str, int]) -> List[str]:
        """Start-up, read-only: drop stray legs the broker no longer holds.

        2026-10-08: two stray legs squared off by hand the day before were
        still in state, so the start-up reconcile saw state -475 / +100
        against broker 0, refused to start five times, and the failure
        handler latched HALT_ALL for every runner. retry_unwind already drops
        a broker-flat leg, but it runs in the tick loop, which start-up never
        reached. Sends no orders: a leg the broker still holds stays, passes
        reconcile, and is unwound by the tick loop.
        """
        if not (self.state.unwind_pending
                or (self.state.position == "FLAT" and self.state.legs)):
            return []
        dropped = []
        for leg in list(self.state.legs):
            if broker_net.get(leg.tradingsymbol, 0) == 0:
                self._drop_leg_closed_outside(leg)
                dropped.append(leg.tradingsymbol)
        if dropped and not self.state.legs:
            self._record_close()
            self.state.unwind_pending = False
        return dropped

    def retry_unwind(self) -> bool:
        """Close every stray leg left by a failed reversal. True once flat.

        Live: the broker's net position is read before each order and is the
        quantity closed, so a close that filled but came back FAILED (poll
        timeout, cancel after fill) is seen as flat and never re-sent — a
        blind retry would flip the leg to the other side every tick. Signals
        mode never reaches the broker. Goes straight to the executor, not
        execute_proposals, which on a FLAT pair would run the closes as an
        ENTRY batch.
        """
        if not self.state.legs:
            self.state.unwind_pending = False
            return True
        self.state.unwind_pending = True
        if self.is_signals_mode:
            logger.critical(
                "%s/%s: naked leg(s) %s in a signals-mode book — no orders are "
                "sent from signals mode; square off manually.",
                self.symbol_a, self.symbol_b,
                [leg.tradingsymbol for leg in self.state.legs],
            )
            return False
        attempts = getattr(self, "_unwind_attempts", None)
        if attempts is None:
            attempts = self._unwind_attempts = {}
        try:
            _spread, prices = self._observe_spread()
        except Exception:
            prices = {}
        for leg in list(self.state.legs):
            ts = leg.tradingsymbol
            if prices.get(leg.symbol):
                leg.current_price = float(prices[leg.symbol])
            if not self.is_paper_mode:
                held = self._broker_shares(ts)
                if held is None:
                    continue                      # unknown → send nothing
                want = leg.quantity * leg.lot_size
                if held == 0:
                    self._drop_leg_closed_outside(leg)
                    continue
                if held * want < 0 or abs(held) % leg.lot_size:
                    logger.critical(
                        "%s/%s: broker holds %d shares of %s against state %d — "
                        "refusing to unwind blind; square off manually.",
                        self.symbol_a, self.symbol_b, held, ts, want)
                    continue
                if held != want:
                    logger.critical("%s/%s: syncing stray leg %s to broker %d "
                                    "shares (state had %d)", self.symbol_a,
                                    self.symbol_b, ts, held, want)
                    leg.quantity = held // leg.lot_size
            n = attempts.get(ts, 0)
            if n >= self.MAX_UNWIND_ATTEMPTS:
                logger.critical(
                    "%s/%s: %d unwind attempts for %s this session — giving up; "
                    "square off manually.", self.symbol_a, self.symbol_b, n, ts)
                continue
            attempts[ts] = n + 1
            side = "SELL" if leg.quantity > 0 else "BUY"
            prop = self._make_exit_proposal_from_leg(
                leg, leg.current_price or leg.entry_price, side,
                f"UNWIND_NAKED_LEG on {self.symbol_a}/{self.symbol_b}",
            )
            result = (self._paper_execute(prop) if self.is_paper_mode
                      else self._live_execute(prop, bypass_backoff=True))
            if result.get("status") == "COMPLETE":
                self._apply_fill(prop, result)
                logger.critical("%s/%s: UNWIND closed stray leg %s",
                                self.symbol_a, self.symbol_b, ts)
            else:
                logger.critical(
                    "%s/%s: UNWIND attempt %d/%d FAILED for %s — naked leg still "
                    "open. status=%s error=%s", self.symbol_a, self.symbol_b,
                    n + 1, self.MAX_UNWIND_ATTEMPTS, ts,
                    result.get("status"), result.get("error"),
                )
        if self.state.legs:
            return False
        # The failed entry and its unwind are one trade: the entry batch set
        # the realized/cost baselines, so the row holds exactly this loss.
        self._record_close()
        self.state.unwind_pending = False
        logger.critical("%s/%s: unwind complete — book flat",
                        self.symbol_a, self.symbol_b)
        return True

    def _reverse_filled_legs(self,
                              filled_props: List[Tuple[TradeProposal, Dict]],
                              ) -> None:
        # Best-effort MARKET reversal of legs that filled in an entry
        # batch where another leg failed. Strategy MUST end the batch
        # flat — alert CRITICAL if a reversal also fails (operator must
        # square off manually before the next session).
        for prop, fill_result in filled_props:
            reverse_prop = TradeProposal(
                tradingsymbol=prop.tradingsymbol,
                instrument_token=prop.instrument_token,
                strike=prop.strike, expiry=prop.expiry,
                option_type=prop.option_type, lot_size=prop.lot_size,
                quantity=fill_result.get("filled_lots") or prop.quantity,
                price=fill_result.get("average_price") or prop.price,
                transaction_type=("SELL" if prop.transaction_type == "BUY"
                                  else "BUY"),
                iv=prop.iv, bid_ask_spread_pct=prop.bid_ask_spread_pct,
                margin_required=prop.margin_required,
                rationale="UNWIND_PARTIAL_BATCH (paired leg failed)",
            )
            result = (self._paper_execute(reverse_prop) if self.is_paper_mode
                      else self._live_execute(reverse_prop))
            if result.get("status") != "COMPLETE":
                self.state.unwind_pending = True
                logger.critical(
                    "REVERSAL FAILED for %s — NAKED LEG IN MARKET. Latching "
                    "unwind_pending: retry_unwind() will try to close it every "
                    "tick and the runner halts new entries. status=%s error=%s",
                    prop.tradingsymbol, result.get("status"),
                    result.get("error"),
                )
                continue
            self._apply_fill(reverse_prop, result)
            logger.info(
                "Reversed leg %s (%d lots): post-reverse legs=%d",
                prop.tradingsymbol, reverse_prop.quantity,
                len(self.state.legs),
            )
