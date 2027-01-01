"""Camarilla H4/L4 breakout, one underlying per book. PAPER ONLY.

Owner rules (2026-12-06): a 5-minute close above H4 buys, below L4 sells;
stop H3 (L3), target H5 (L5); front-month futures, 1 lot. Plan defaults: one
trade a session, signal bar closing 09:20-14:30, flat at 15:20.

This strategy FAILED its backtest (research PR #34, variant B: net -5,153
points on 18 months of train). Paper trading it is the owner's forward check;
safety rule 3 still bars live, so the book refuses any mode but "paper".

The book reads the INDEX for every decision, as the backtest does, and fills
at the front-month FUTURE's price at that moment:

* ``on_bar_close(hhmm, index_close)`` at each 5-minute boundary. The first
  close beyond H4/L4 inside the window arms the entry (PENDING).
* ``on_price(hhmm, index_px, fut_px)`` on every price: a PENDING entry fills
  here (the next bar's open), then the stop is checked before the target, on
  the index. A price already through either fills there at once (a gap).
* ``on_time(hhmm, index_px, fut_px)`` flattens an open trade at 15:20.

Session times from 2026-12-07 (NSE circulars of 2026-12-03, as reported; the
circulars themselves not read): the cash market and so the index stay 09:15-
15:30; non-expiring index futures trade to 15:45, expiring ones stop at 15:30
on their expiry day. The rules read the index, so they end with it: the 15:20
flat stays as backtested, and it is inside both futures closes.

``research.camarilla_pivots.session_trade("B", ...)`` is the backtest of the
same rules; tests/test_camarilla_breakout.py checks the two agree on side,
entry bar, exit bar and exit reason over random sessions.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, fields
from typing import Optional

from core.costs import estimate_transaction_cost

ENTRY_FIRST, ENTRY_LAST = 920, 1430     # signal bar CLOSE = fill bar START, HHMM
FLAT_AT = 1520

# Book states.
WAITING = "WAITING"        # no close beyond H4/L4 yet
PENDING = "PENDING"        # signal seen; fills on the next price
OPEN = "OPEN"
CLOSED = "CLOSED"
NO_SIGNAL = "NO_SIGNAL"    # the entry window ended without a signal
MISSED = "MISSED"          # a signal came while the book could not act on it
SKIPPED = "SKIPPED"        # the book chose not to trade: entry too far, or bad levels
# A move this large from the previous close is taken as a corporate action
# (split, bonus, demerger): the previous session's levels no longer apply.
MAX_OPEN_GAP = 0.08
# VWAP slope: how far today's VWAP moved in the 15 minutes to the signal, against
# the 15 before. The first bar closes at 09:20, so 09:50 is the first signal with both.
SLOPE_MINUTES = 15
FIRST_SLOPE = 950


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
    """Levels from the previous session's high, low and close (R = H - L)."""
    if not (low > 0 and high >= low and low <= close <= high):
        raise ValueError(f"not a session: H={high} L={low} C={close}")
    r = high - low
    h5 = high / low * close
    return Levels(c=close, h3=close + 1.1 * r / 4, l3=close - 1.1 * r / 4,
                  h4=close + 1.1 * r / 2, l4=close - 1.1 * r / 2,
                  h5=h5, l5=close - (h5 - close))


def fut_cost_inr(price: float, lot: int, sell: bool) -> float:
    """One side's charges for 1 lot of futures, today's rates and slippage."""
    return estimate_transaction_cost(price, 1, lot, "SELL" if sell else "BUY", "FUT")


@dataclass
class BreakoutBook:
    """One underlying, one session, at most one trade."""

    underlying: str
    day: str                       # ISO date
    levels: Levels
    lot: int
    fut_symbol: str = ""
    mode: str = "paper"
    state: str = WAITING
    side: Optional[str] = None     # LONG / SHORT
    signal_hhmm: Optional[int] = None
    signal_close: Optional[float] = None
    entry_hhmm: Optional[int] = None
    entry_index: Optional[float] = None
    entry_fut: Optional[float] = None
    exit_hhmm: Optional[int] = None
    exit_index: Optional[float] = None
    exit_fut: Optional[float] = None
    exit_reason: Optional[str] = None
    note: str = ""
    # Exit checked on the day's 5-minute bars after the close? None: a record from
    # before this check existed (or no exit).
    exit_rechecked: Optional[bool] = None
    # Furthest an entry may be beyond H4/L4, as a fraction of the level. None = no
    # limit, as backtested.
    max_entry_slip: Optional[float] = None
    # Least reward/risk an entry may have, measured from the price it would fill
    # at. None = no minimum, as backtested. Measured at the levels it would be
    # no rule at all: (H5-H4)/(H4-H3) is at least 1.63 for every session.
    min_entry_r: Optional[float] = None
    # Enter only if today's VWAP moved the trade's way over SLOPE_MINUTES, and by
    # more than over the SLOPE_MINUTES before (owner, 2027-01-01). False = no such rule, as backtested.
    need_vwap_slope: bool = False
    vwap_signal: Optional[float] = None     # at the signal bar's close
    vwap_before: Optional[float] = None     # SLOPE_MINUTES earlier
    vwap_earlier: Optional[float] = None    # twice SLOPE_MINUTES earlier
    last_index: Optional[float] = None
    last_fut: Optional[float] = None
    last_hhmm: Optional[int] = None

    def __post_init__(self):
        if self.mode != "paper":
            raise ValueError("Camarilla breakout is paper-only: it failed its backtest "
                             "(PR #34) and safety rule 3 bars live trading")
        if self.lot <= 0:
            raise ValueError(f"{self.underlying}: lot must be positive, got {self.lot}")

    # -- levels for the trade -------------------------------------------------
    @property
    def sign(self) -> int:
        return {"LONG": 1, "SHORT": -1}.get(self.side or "", 0)

    @property
    def stop(self) -> Optional[float]:
        if self.side is None:
            return None
        return self.levels.h3 if self.side == "LONG" else self.levels.l3

    @property
    def target(self) -> Optional[float]:
        if self.side is None:
            return None
        return self.levels.h5 if self.side == "LONG" else self.levels.l5

    @property
    def trigger(self) -> Optional[float]:
        if self.side is None:
            return None
        return self.levels.h4 if self.side == "LONG" else self.levels.l4

    def entry_slip(self, index_px: float) -> float:
        """How far ``index_px`` is beyond the trigger, as a fraction of it."""
        return self.sign * (index_px - self.trigger) / self.trigger

    def entry_r(self, index_px: float) -> Optional[float]:
        """Reward/risk of an entry at ``index_px``. Zero or less: at or past the
        target. None: at or past the stop, where there is no risk to measure."""
        risk = self.sign * (index_px - self.stop)
        reward = self.sign * (self.target - index_px)
        return reward / risk if risk > 0 else None

    @property
    def wants_vwap(self) -> bool:
        """A signal that passed every other check so far and waits for its VWAP."""
        return (self.state == PENDING and self.need_vwap_slope and self.vwap_signal is None
                and self.signal_hhmm >= FIRST_SLOPE)

    # -- events ------------------------------------------------------------------
    def on_bar_close(self, hhmm: int, index_close: float, *, can_enter: bool = True) -> None:
        if self.state != WAITING:
            return
        if hhmm > ENTRY_LAST:
            self.state = NO_SIGNAL
            return
        if hhmm < ENTRY_FIRST:
            return
        # Judged at the close that would be the signal, not at the first quote:
        # at 09:15:00 the LTP can still be the unadjusted previous close.
        move = index_close / self.levels.c - 1
        if abs(move) > MAX_OPEN_GAP:
            self.state = SKIPPED
            self.note = (f"{index_close:.1f} is {move:+.1%} from the previous close "
                         f"{self.levels.c:.1f}: likely a corporate action, levels not valid")
            return
        side = ("LONG" if index_close > self.levels.h4
                else "SHORT" if index_close < self.levels.l4 else None)
        if side is None:
            return
        self.side, self.signal_hhmm, self.signal_close = side, hhmm, float(index_close)
        if can_enter:
            self.state = PENDING
        else:
            self.state, self.note = MISSED, "entries halted when the signal came"

    def mark_missed(self, hhmm: int, index_close: float, why: str) -> None:
        """A signal at ``hhmm`` that the book was not running to take."""
        self.on_bar_close(hhmm, index_close, can_enter=False)
        if self.state == MISSED:
            self.note = why

    def on_price(self, hhmm: int, index_px: float, fut_px: float) -> None:
        self.last_hhmm, self.last_index, self.last_fut = hhmm, float(index_px), float(fut_px)
        if self.state == PENDING and self.max_entry_slip is not None:
            slip = self.entry_slip(index_px)
            if slip > self.max_entry_slip:
                self.state = SKIPPED
                self.note = (f"not entered: {slip:.2%} beyond the trigger, limit "
                             f"{self.max_entry_slip:.2%}")
                return
        if self.state == PENDING and self.min_entry_r is not None:
            r = self.entry_r(index_px)
            if r is None:
                self.state = SKIPPED
                self.note = (f"not entered: {index_px:.1f} is already past the stop "
                             f"{self.stop:.1f}")
                return
            if r < self.min_entry_r:
                self.state = SKIPPED
                self.note = (f"not entered: {r:.2f}R from {index_px:.1f} (stop {self.stop:.1f}, "
                             f"target {self.target:.1f}), minimum {self.min_entry_r:g}R")
                return
        if self.state == PENDING and self.need_vwap_slope:
            if self.signal_hhmm < FIRST_SLOPE:
                self.state = SKIPPED
                self.note = (f"not entered: no two {SLOPE_MINUTES}-minute VWAP moves before "
                             f"{FIRST_SLOPE // 100:02d}:{FIRST_SLOPE % 100:02d}")
                return
            if self.vwap_signal is None:
                return                       # not known yet: no fill on this price
            last = self.vwap_signal - self.vwap_before
            prior = self.vwap_before - self.vwap_earlier
            if self.sign * last <= 0 or self.sign * (last - prior) <= 0:
                self.state = SKIPPED
                way = "rising" if self.sign > 0 else "falling"
                self.note = (f"not entered: VWAP moved {last:+.2f} in the last {SLOPE_MINUTES} "
                             f"minutes and {prior:+.2f} in the {SLOPE_MINUTES} before, a "
                             f"{'buy' if self.sign > 0 else 'sell'} needs it {way}, and faster")
                return
        if self.state == PENDING:
            self.state = OPEN
            self.entry_hhmm, self.entry_index, self.entry_fut = hhmm, float(index_px), float(fut_px)
        if self.state != OPEN:
            return
        if self.sign * (index_px - self.stop) <= 0:
            self._close(hhmm, index_px, fut_px, "STOP")
        elif self.sign * (index_px - self.target) >= 0:
            self._close(hhmm, index_px, fut_px, "TARGET")

    def on_time(self, hhmm: int, index_px: float, fut_px: float) -> None:
        if hhmm < FLAT_AT:
            return
        if self.state == OPEN:
            self._close(hhmm, index_px, fut_px, "TIME")
        elif self.state == PENDING:          # no price came between signal and 15:20
            self.state, self.note = MISSED, "no price to fill before 15:20"
        elif self.state == WAITING:
            self.state = NO_SIGNAL

    def recheck_exit(self, bars) -> bool:
        """After the close: did a completed bar reach the stop or target before
        the exit on record? Polls are ~15 s apart and miss a brief touch, which a
        resting order would not. If so the exit is rebooked there, filled in the
        backtest's order (``research.adx_breakout._exit_fill``): an open past the
        stop, an open past the target, the stop, the target. Returns whether it
        was. ``bars``: today's (start, hhmm, open, high, low) in order.

        Two bars are left as the polls saw them: the one running at the entry,
        whose extremes may be older than the trade, and the one of the exit."""
        if self.state != CLOSED:
            return False
        s, old = self.sign, (self.exit_reason, self.exit_hhmm, self.net_inr())
        changed = False
        for r in bars:
            if r.start <= self.entry_hhmm or r.hhmm > self.exit_hhmm:
                continue
            adverse, favourable = (r.low, r.high) if s > 0 else (r.high, r.low)
            if s * (r.open - self.stop) <= 0:
                reason, px = "STOP", r.open
            elif s * (r.open - self.target) >= 0:
                reason, px = "TARGET", r.open
            elif s * (adverse - self.stop) <= 0:
                reason, px = "STOP", self.stop
            elif s * (favourable - self.target) >= 0:
                reason, px = "TARGET", self.target
            else:
                continue
            self._close(int(r.start), float(px), float(px) + self.entry_fut - self.entry_index, reason)
            self.note = (f"{reason.lower()} reached in the {r.start:04d} bar, between two polls; "
                         f"was {old[0]} {old[1]:04d}, net Rs {old[2]:+,.0f}")
            changed = True
            break
        self.exit_rechecked = True
        return changed

    def _close(self, hhmm: int, index_px: float, fut_px: float, reason: str) -> None:
        self.state = CLOSED
        self.exit_hhmm, self.exit_index, self.exit_fut = hhmm, float(index_px), float(fut_px)
        self.exit_reason = reason
        self.exit_rechecked = False

    # -- money -------------------------------------------------------------------
    def costs_inr(self) -> float:
        if self.entry_fut is None:
            return 0.0
        out = fut_cost_inr(self.entry_fut, self.lot, sell=self.side == "SHORT")
        exit_px = self.exit_fut if self.exit_fut is not None else self.last_fut
        if exit_px is not None:
            out += fut_cost_inr(exit_px, self.lot, sell=self.side == "LONG")
        return out

    def points(self) -> Optional[float]:
        """Futures points, realised or marked to the last price."""
        if self.entry_fut is None:
            return None
        px = self.exit_fut if self.exit_fut is not None else self.last_fut
        return None if px is None else self.sign * (px - self.entry_fut)

    def net_inr(self) -> Optional[float]:
        """After the round trip's costs (an open trade is charged its exit too)."""
        pts = self.points()
        return None if pts is None else pts * self.lot - self.costs_inr()

    # -- persistence -------------------------------------------------------------
    def to_dict(self) -> dict:
        out = asdict(self)
        out["levels"] = asdict(self.levels)
        basis = (self.entry_fut - self.entry_index) if self.entry_fut is not None else None
        out.update({
            "id": f"{self.day}:{self.underlying}",
            "stop": self.stop, "target": self.target, "flat_at": FLAT_AT,
            "basis_at_entry": basis,
            "stop_fut": None if basis is None else self.stop + basis,
            "target_fut": None if basis is None else self.target + basis,
            "risk_points": None if self.entry_index is None else abs(self.entry_index - self.stop),
            "reward_points": (None if self.entry_index is None
                              else self.sign * (self.target - self.entry_index)),
            "points": self.points(), "costs_inr": self.costs_inr(), "net_inr": self.net_inr(),
        })
        return out

    @classmethod
    def from_dict(cls, d: dict) -> "BreakoutBook":
        names = {f.name for f in fields(cls)}
        kw = {k: v for k, v in d.items() if k in names}
        kw["levels"] = Levels(**d["levels"])
        return cls(**kw)
