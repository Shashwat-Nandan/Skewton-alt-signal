"""Camarilla H4/L4 breakout PAPER runner (NIFTY, BANKNIFTY and the NIFTY 50 stocks).

PAPER ONLY. The strategy failed its backtest (research PR #34); this is the
owner's forward check (2026-12-06). No order call exists here, and the book
(strategies.camarilla_breakout.BreakoutBook) refuses any mode but paper.

Session:
  1. Gates: IST clock, disk, trading day + fresh holiday calendar, own lock.
  2. Cached Kotak session only (get_market_client(cached_only=True)): never a
     login, which could replace the token the live pair runner holds.
  3. Per underlying: the index row and the front-month future from the scrip
     master; the previous session's H/L/C from Kotak 5-minute history (one call
     each). No 15:25 bar for the previous session = no levels = that
     underlying sits out today, loudly.
  4. Restore today's books after a restart. A restored book is never dropped,
     even when a lookup fails: it carries its own levels.
  5. Just after each 5-minute boundary, quote the index/stock and future of
     every unfinished underlying (52 = 3 requests). Between boundaries, every
     --poll-seconds, quote only the indexes and the open trades (a waiting
     stock acts on 5-minute closes only), to spare the quota the live pair
     runner shares. A name with no price is retried; the others go on. The index LTP at a
     boundary is that bar's close; an entry fills at the future's LTP on the
     same poll. Flat at 15:20.
  6. Every book remembers the last bar close it judged. Bar closes it did not
     see live (a restart, failed polls, HALT_ALL, a poll more than
     LIVE_TOLERANCE_S after the boundary) are judged from freshly fetched
     5-minute history: a signal there is MISSED, never entered late; an open
     trade's stop/target/15:20 exit is checked on those bars. Bars the
     history does not have either: a waiting book is MISSED (its first close
     is unknown), an open book's gap is noted.
  7. A stock's signal enters only if today's VWAP moved its way over the last 15
     minutes, and by more than in the 15 before (owner, 2027-01-01). The volume comes from
     5-minute history, asked for once the signal is seen; the entry fills on the
     next poll after the answer. A few calls per poll, so open trades are still
     watched; a rate-limit answer stops them for VWAP_BACKOFF_S. Not filled in VWAP_WAIT_S = MISSED, never entered unchecked.
  8. From 15:45 every exit is rechecked on the day's 5-minute highs and lows: a
     stop or target touched between two polls is rebooked at its level. A trade
     is marked "not rechecked" from its exit until then; one still marked (no
     bars, the runner stopped early) is taken up by the next days' runs.
  9. Started after 15:30, or still holding at 15:30: the day is settled from
     history before exiting.

Writes data_cache/camarilla_paper_state.json (today's live view, every poll)
and appends each finished book to data_cache/camarilla_paper_ledger.jsonl
(one line per underlying per day; readers keep the last line per id).

    python -m runners.run_paper_camarilla [--underlyings NIFTY,BANKNIFTY,NIFTY50]

NIFTY50 stands for the constituents in market_data/nifty50_weights.csv.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd
from dotenv import load_dotenv

from core.runner_common import (
    HALT_ALL_PATH,
    HALT_NEW_ENTRIES_PATH,
    HARD_STOP,
    HOLIDAYS_PATH,
    MARKET_OPEN,
    HeartbeatTracker,
    acquire_lock,
    assert_disk_space_ok,
    assert_timezone_ist,
    durable_write_text,
    install_signal_handlers,
    is_trading_day,
    load_holidays,
    require_trading_day,
    scoped_halt_new_entries_path,
    sleep_until,
)
from strategies.camarilla_breakout import (
    CLOSED,
    ENTRY_FIRST,
    ENTRY_LAST,
    FLAT_AT,
    MISSED,
    NO_SIGNAL,
    OPEN,
    PENDING,
    SKIPPED,
    SLOPE_MINUTES,
    WAITING,
    BreakoutBook,
    camarilla,
)

HERE = Path(__file__).resolve().parent.parent
CONFIG_PATH = str(HERE / "config.ini")
LOG_DIR = HERE / "logs"
DATA_CACHE = HERE / "data_cache"
STATE_PATH = DATA_CACHE / "camarilla_paper_state.json"
LEDGER_PATH = DATA_CACHE / "camarilla_paper_ledger.jsonl"
LOCK_PATH = DATA_CACHE / ".camarilla_paper.lock"
SILENT_FAIL_FLAG = DATA_CACHE / "camarilla_paper_silent_fail.flag"
HALT_NEW_SCOPED = scoped_halt_new_entries_path("camarilla")

# Index quote / scrip-master names; a stock trades under its own symbol.
INDEX_SPOT = {"NIFTY": "NIFTY 50", "BANKNIFTY": "NIFTY BANK"}
DEFAULT_UNDERLYINGS = "NIFTY,BANKNIFTY"
NIFTY50_GROUP = "NIFTY50"
NIFTY50_PATH = HERE / "market_data" / "nifty50_weights.csv"
# Furthest an entry may be beyond H4/L4 (owner, 2026-12-24: BANKNIFTY only).
MAX_ENTRY_SLIP = {"BANKNIFTY": 0.002}
# Least reward/risk from the actual entry price (owner: the indexes 1R from
# 2026-12-30; stocks 1R from 2026-12-28 and 1.5R from 2027-01-01). At the trigger
# itself it is about 1.63, so 1.5R leaves a stock little room beyond H4/L4.
MIN_ENTRY_R_INDEX, MIN_ENTRY_R_STOCK = 1.0, 1.5
VWAP_WAIT_S = 90                 # a stock signal not filled this long after it is MISSED
VWAP_RETRY_S = 10                # per name, between two history calls for it
VWAP_BATCH = 3                   # history calls (1 s each) between two quote polls
VWAP_TIMEOUT_S = 5               # per call: open trades are not priced meanwhile
VWAP_BACKOFF_S = 60              # no VWAP calls after a 429: the live runners share the quota
RECHECK_PASSES, RECHECK_WAIT_S = 3, 20   # after the close, for names without their bars
RECHECK_DAYS = 10                # calendar days a trade not rechecked is taken up again
LEVEL_RETRY_MAX_S = 20           # wait after failures in a row: 2, 4, 8, 16, 20 s
LEVEL_ATTEMPTS = 6               # per name on a network error, when other names do load
PARTIAL_ATTEMPTS = 4             # per name on an answer without the whole previous session
LEVELS_DEADLINE = (9, 14)        # no history call for levels starts after this
LATE_START_LEVELS_S = 180        # ...or this long after a start later than that
DRY_RUN_LEVELS_S = 540           # a dry run gets what the 09:05 start has
RESTART_LEVELS_S = 30            # ...or this long when restored trades are waiting
BACKFILL_BATCH = 10              # history calls (1 s each) between two quote polls
ABSENT_ALERT_S = 120             # no price this long: flagged on the page
QUOTE_BATCH = 40                 # Kotak rejects 50 keys in one call
SILENT_FAIL_POLLS = 20           # ~5 minutes of failed polls at 15 s
REGULAR_FIRST, REGULAR_LAST = 915, 1525   # bar STARTS of the regular session
TERMINAL = {CLOSED, NO_SIGNAL, MISSED, SKIPPED}
PRE_OPEN = 910                   # the boundary before the first bar close (09:20)
LAST_CLOSE = 1530
LIVE_TOLERANCE_S = 60            # a boundary polled later than this is judged from history
DRYRUN_PATH = DATA_CACHE / "camarilla_paper_state.dryrun.json"


def setup_logging(today: date) -> logging.Logger:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)-8s [%(name)s] %(message)s",
        handlers=[logging.StreamHandler(sys.stdout),
                  logging.FileHandler(LOG_DIR / f"paper-camarilla-{today.isoformat()}.log")],
        force=True,
    )
    return logging.getLogger("run_paper_camarilla")


# ----------------------------------------------------------------- clock helpers

def hhmm_of(t: datetime) -> int:
    return t.hour * 100 + t.minute


def boundary_at_or_before(t: datetime) -> int:
    """The latest 5-minute boundary (HHMM) at or before ``t``."""
    return t.hour * 100 + (t.minute // 5) * 5


def add_minutes(hhmm: int, minutes: int) -> int:
    m = (hhmm // 100) * 60 + hhmm % 100 + minutes
    return (m // 60) * 100 + m % 60


def previous_session(today: date, holidays) -> date:
    d = today - timedelta(days=1)
    while not is_trading_day(d, holidays)[0]:
        d -= timedelta(days=1)
    return d


# ----------------------------------------------------------------- instruments

def expand_underlyings(text: str) -> List[str]:
    """The --underlyings list, NIFTY50 replaced by its constituents, no repeats."""
    out: List[str] = []
    for u in (x.strip().upper() for x in text.split(",") if x.strip()):
        if u == NIFTY50_GROUP:
            with open(NIFTY50_PATH, newline="", encoding="utf-8") as f:
                names = [r["symbol"].strip().upper() for r in csv.DictReader(f)]
            if len(names) != 50:
                raise RuntimeError(f"{NIFTY50_PATH.name} has {len(names)} symbols, not 50")
            out += names
        else:
            out.append(u)
    return list(dict.fromkeys(out))


def resolve_contracts(nse: List[dict], nfo: List[dict], underlyings: List[str],
                      today: date) -> Tuple[Dict[str, dict], Dict[str, str]]:
    """({underlying: contract}, {underlying: problem}). A problem is one
    underlying sitting out, never a guess."""
    out, problems = {}, {}
    for u in underlyings:
        spot = INDEX_SPOT.get(u, u)
        rows = [r for r in nse if str(r.get("tradingsymbol", "")).strip().upper() == spot]
        futs = sorted((r for r in nfo if r.get("name") == u and r.get("instrument_type") == "FUT"
                       and r.get("expiry") is not None and r["expiry"] >= today),
                      key=lambda r: r["expiry"])
        if len(rows) != 1:
            problems[u] = f"{len(rows)} NSE rows named {spot!r}, need exactly one"
        elif not futs:
            problems[u] = "no unexpired future in the NFO master"
        elif int(futs[0].get("lot_size") or 0) <= 0:
            problems[u] = f"front future {futs[0].get('tradingsymbol')} has no lot size"
        else:
            f = futs[0]
            out[u] = {"spot_key": f"NSE:{spot}", "spot_token": int(rows[0]["instrument_token"]),
                      "fut_key": f"NFO:{f['tradingsymbol']}", "fut_symbol": f["tradingsymbol"],
                      "lot": int(f["lot_size"]), "expiry": str(f["expiry"])}
    return out, problems


def regular_bars(candles: pd.DataFrame) -> pd.DataFrame:
    """Kotak candles (ts = bar start, IST) -> date, start, hhmm (close), OHLC;
    regular session only."""
    if candles.empty:
        return pd.DataFrame(columns=["date", "start", "hhmm", "open", "high", "low", "close"])
    ts = pd.to_datetime(candles["ts"])
    start = ts.dt.hour * 100 + ts.dt.minute
    keep = ((start >= REGULAR_FIRST) & (start <= REGULAR_LAST)).to_numpy()
    out = candles.loc[keep, ["open", "high", "low", "close"]].astype(float).copy()
    out["date"] = ts[keep].dt.date.to_numpy()
    out["start"] = start[keep].to_numpy()
    out["hhmm"] = [add_minutes(int(s), 5) for s in out["start"]]
    return out.sort_values(["date", "start"]).reset_index(drop=True)


def min_entry_r(u: str) -> float:
    return MIN_ENTRY_R_INDEX if u in INDEX_SPOT else MIN_ENTRY_R_STOCK


def needs_vwap_slope(u: str) -> bool:
    """Stocks enter only with today's VWAP slope, the indexes without it (owner,
    2027-01-01)."""
    return u not in INDEX_SPOT


def vwap_points(candles: List[dict], today: date, signal: int
                ) -> Optional[Tuple[float, float, float]]:
    """Today's VWAP at the ``signal`` close, one and two SLOPE_MINUTES earlier, or None
    while any bar up to the signal is missing or the next one is not there yet: Kotak
    lists a bar while it still forms (seen 2027-01-01), so the signal's own bar is
    known to be final only once the next has begun. Typical price times volume, from
    the 09:15 bar. Kotak sometimes sends a negative volume (seen on closing bars,
    2026-12-14, 21 and 30): counted as zero."""
    bars = {}
    for c in candles:
        t = pd.Timestamp(c["date"])
        if t.date() == today:
            bars[add_minutes(t.hour * 100 + t.minute, 5)] = c
    if add_minutes(signal, 5) not in bars:
        return None
    value = volume = 0.0
    at = {}
    for close in bar_closes(PRE_OPEN, signal):
        c = bars.get(close)
        if c is None:
            return None
        v = max(float(c.get("volume") or 0.0), 0.0)
        value += (float(c["high"]) + float(c["low"]) + float(c["close"])) / 3 * v
        volume += v
        at[close] = value / volume if volume else None
    got = tuple(at.get(add_minutes(signal, -k * SLOPE_MINUTES)) for k in range(3))
    return None if None in got else got


class IncompleteSession(RuntimeError):
    """History answered without what the levels need. Kotak does this for a while
    and then serves the full session (seen 2026-12-24), so it is worth retrying."""


def session_levels(bars: pd.DataFrame, prev: date):
    """(Levels, n_bars) from the previous session, as the backtest builds them:
    high and low of the regular bars, close of the 15:25 bar."""
    day = bars[bars["date"] == prev]
    if day.empty:
        raise IncompleteSession(f"no 5-minute bars for the previous session {prev}")
    last = day[day["start"] == REGULAR_LAST]
    if last.empty:
        raise IncompleteSession(f"previous session {prev} has no 15:25 bar, so no close")
    lv = camarilla(float(day["high"].max()), float(day["low"].min()),
                   float(last["close"].iloc[0]))
    return lv, len(day)


# ----------------------------------------------------------------- the book's day

def replay(book: BreakoutBook, today_bars: pd.DataFrame, after: int, upto: int) -> None:
    """Bars closing after ``after`` and at or before ``upto`` that the runner
    did not watch. A signal among them is MISSED. An open trade is checked on
    each bar (stop before target); its future fill is the index level plus the
    basis at entry, and the note says the exit was reconstructed."""
    for r in today_bars[(today_bars["hhmm"] > after) & (today_bars["hhmm"] <= upto)].itertuples():
        if book.state == WAITING:
            book.mark_missed(r.hhmm, r.close, "the runner was not running at the signal")
        elif book.state == OPEN:
            basis = book.entry_fut - book.entry_index
            adverse, favourable = (r.low, r.high) if book.side == "LONG" else (r.high, r.low)
            for px in (r.open, adverse, favourable, r.close):
                book.on_price(r.start, px, px + basis)
                if book.state != OPEN:
                    book.note = "exit reconstructed from 5-minute history after a restart"
                    break
            if book.state == OPEN:
                book.on_time(r.hhmm, r.close, r.close + basis)
                if book.state != OPEN:
                    book.note = "exit reconstructed from 5-minute history after a restart"
                    if r.hhmm > FLAT_AT:
                        book.note += (f"; the {FLAT_AT:04d} bar is missing from the history, "
                                      f"so it was flattened at the {r.hhmm:04d} close")


def bar_closes(after: int, upto: int) -> List[int]:
    """Regular bar closes (09:20..15:30) in (after, upto]."""
    out, t = [], add_minutes(after, 5)
    while t <= upto:
        if 920 <= t <= LAST_CLOSE:
            out.append(t)
        t = add_minutes(t, 5)
    return out


def catch_up(book: BreakoutBook, bars: Optional[pd.DataFrame], after: int, upto: int,
             log: logging.Logger) -> None:
    """Judge the bar closes in (after, upto] that were not seen live, from
    ``bars`` (today's regular bars from history; None when the call failed)."""
    if bars is not None:
        replay(book, bars, after, upto)
        present = set(bars["hhmm"])
    else:
        present = set()
    missing = [t for t in bar_closes(after, upto) if t not in present]
    if not missing:
        return
    span = f"{missing[0]:04d}-{missing[-1]:04d}" if len(missing) > 1 else f"{missing[0]:04d}"
    if book.state == WAITING and any(ENTRY_FIRST <= t <= ENTRY_LAST for t in missing):
        book.state = MISSED
        book.note = (f"bar close(s) {span} were not seen and are not in the history, "
                     "so the first close beyond H4/L4 is unknown")
        log.error("%s: %s", book.underlying, book.note)
    elif book.state == OPEN:
        book.note = f"bar close(s) {span} not seen and not in the history: stop/target unchecked there"
        log.error("%s: %s", book.underlying, book.note)


def step(book: BreakoutBook, now: int, boundary: Optional[int], index_px: float,
         fut_px: float, can_enter: bool) -> None:
    """One poll: exits on this price, then (at a new boundary) the bar's close
    and any entry it arms, filled on this same price."""
    book.on_price(now, index_px, fut_px)
    if boundary is not None:
        book.on_time(boundary, index_px, fut_px)
        book.on_bar_close(boundary, index_px, can_enter=can_enter)
        book.on_price(now, index_px, fut_px)
    book.on_time(now, index_px, fut_px)


def is_live(now: datetime) -> bool:
    """Is a quote taken at ``now`` still the close of the bar just ended?"""
    b = boundary_at_or_before(now)
    b_time = now.replace(hour=b // 100, minute=b % 100, second=0, microsecond=0)
    return (now - b_time).total_seconds() <= LIVE_TOLERANCE_S


def unseen_upto(seen: int, now: datetime, have_close: bool) -> int:
    """The last bar close that must come from history. ``have_close``: a quote
    taken live at the boundary just passed is in hand. Nothing is unseen when
    this is not after ``seen``."""
    b_now = boundary_at_or_before(now)
    return add_minutes(b_now, -5) if have_close else b_now


def due(books: Dict[str, BreakoutBook], seen: Dict[str, int], contracts: Dict[str, dict],
        now: datetime) -> Dict[str, dict]:
    """The contracts to quote on this poll: every unfinished book with a bar
    close to judge; otherwise only open trades and the indexes."""
    b_now = boundary_at_or_before(now)
    return {u: contracts[u] for u, b in books.items()
            if u in contracts and b.state not in TERMINAL
            and (b_now > seen[u] or b.state in (OPEN, PENDING) or u in INDEX_SPOT)}


def advance(book: BreakoutBook, seen: int, now: datetime, index_px: float, fut_px: float,
            can_enter: bool, fetch_bars, log: logging.Logger,
            close_px: Optional[float] = None) -> int:
    """One poll for one book; returns the last bar close now judged.

    ``close_px`` is the spot quoted live at the boundary just passed, if any
    (this poll's own price when it is itself that early). It judges that bar
    however late this runs. Every earlier unjudged close comes from history
    (``fetch_bars()``, fetched now so it has the latest bars), and then this
    poll's price is not acted on: it is old by the time history arrives. An
    entry armed here fills on the next poll."""
    if close_px is None and is_live(now):
        close_px = index_px
    b_now = boundary_at_or_before(now)
    upto = unseen_upto(seen, now, close_px is not None)
    if upto > seen:
        log.warning("%s: bar closes after %04d up to %04d were not seen live; judging "
                    "them from history", book.underlying, seen, upto)
        catch_up(book, fetch_bars(), seen, upto, log)
        if close_px is not None:
            book.on_bar_close(b_now, close_px, can_enter=can_enter)
        return b_now
    new = b_now if b_now > seen else None
    if new is not None and close_px != index_px:
        book.on_bar_close(new, close_px, can_enter=can_enter)    # judged on its own close
        new = None
    step(book, hhmm_of(now), new, index_px, fut_px, can_enter=can_enter)
    return max(seen, b_now)


def poll(client, contracts: Dict[str, dict]) -> Dict[str, Tuple[float, float]]:
    """{underlying: (index LTP, future LTP)}, leaving out a name without both
    prices. A failed request raises, and so does an answer with no price at all
    when an index was asked for (an index always has one). Stocks alone coming
    back empty is not an outage: they are tracked and flagged by the caller."""
    keys = [k for c in contracts.values() for k in (c["spot_key"], c["fut_key"])]
    quoted: Dict[str, dict] = {}
    for i in range(0, len(keys), QUOTE_BATCH):
        quoted.update(client.quote(keys[i:i + QUOTE_BATCH], omit_missing=True) or {})
    out = {}
    for u, c in contracts.items():
        idx = (quoted.get(c["spot_key"]) or {}).get("last_price")
        fut = (quoted.get(c["fut_key"]) or {}).get("last_price")
        if idx and fut:
            out[u] = (float(idx), float(fut))
    if not out and any(u in INDEX_SPOT for u in contracts):
        raise RuntimeError(f"no LTP for any of {len(contracts)} underlyings")
    return out


# ----------------------------------------------------------------- files

def write_state(today: date, books: Dict[str, BreakoutBook], contracts: Dict[str, dict],
                problems: Dict[str, str], seen: Dict[str, int], status: str,
                poll_seconds: float, halt: dict, path: Optional[Path] = None) -> None:
    rows = []
    for u, b in books.items():
        c = contracts.get(u, {})
        rows.append({**b.to_dict(), "spot_key": c.get("spot_key"), "fut_key": c.get("fut_key"),
                     "expiry": c.get("expiry"), "seen": seen.get(u)})
    payload = {"date": today.isoformat(), "updated_at": datetime.now().isoformat(timespec="seconds"),
               "status": status, "poll_seconds": poll_seconds, "seen": seen,
               "halt": halt, "books": rows,
               "problems": [{"underlying": u, "error": e} for u, e in sorted(problems.items())]}
    target = path or STATE_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    durable_write_text(target, json.dumps(payload, indent=2, default=str))


def load_today_state(today: date, log: logging.Logger) -> Tuple[Dict[str, BreakoutBook],
                                                                Dict[str, int]]:
    """Today's books and, per book, the last bar close it judged."""
    if not STATE_PATH.exists():
        return {}, {}
    try:
        payload = json.loads(STATE_PATH.read_text())
    except (OSError, ValueError) as e:
        log.error("state file %s unreadable (%s): starting today's books fresh", STATE_PATH, e)
        return {}, {}
    if payload.get("date") != today.isoformat():
        return {}, {}
    books = {}
    for row in payload.get("books", []):
        b = BreakoutBook.from_dict(row)
        if b.state == PENDING:
            b.state, b.note = MISSED, "the runner restarted between the signal and the fill"
        books[b.underlying] = b
    seen = {u: int((payload.get("seen") or {}).get(u) or PRE_OPEN) for u in books}
    log.info("Restored today's books: %s (judged up to %s)",
             {u: b.state for u, b in books.items()}, seen)
    return books, seen


def fetch_today_bars(client, token: int, today: date) -> pd.DataFrame:
    from market_data.fetch_index_5min import candles_to_frame
    bars = regular_bars(candles_to_frame(
        client.historical_data(token, today, today, "5minute") or []))
    return bars[bars["date"] == today]


def settle_day(books: Dict[str, BreakoutBook], seen: Dict[str, int], fetch,
               log: logging.Logger) -> None:
    """After 15:30: judge every unfinished book on today's history to the close.
    ``fetch(u)`` returns today's bars or None."""
    for u, b in books.items():
        if b.state in TERMINAL:
            continue
        catch_up(b, fetch(u), seen.get(u, PRE_OPEN), LAST_CLOSE, log)
        seen[u] = LAST_CLOSE
        if b.state in (WAITING, PENDING):
            b.on_time(FLAT_AT, b.last_index or 0.0, b.last_fut or 0.0)


def recheck_exits(todo: List[BreakoutBook], fetch, log: logging.Logger, sleep) -> int:
    """Rebook the exits the polls missed (BreakoutBook.recheck_exit) and write each
    checked trade to the ledger; returns how many could not be checked. ``fetch(b)``
    returns that day's bars or None. Kotak answers in part for a while, then in
    full, so a trade without all its bars is asked for again, and stays marked."""
    total, rebooked = len(todo), 0
    for attempt in range(RECHECK_PASSES):
        if attempt and todo:
            sleep(RECHECK_WAIT_S)
        left = []
        for b in todo:
            bars = fetch(b)
            need = {t for t in bar_closes(PRE_OPEN, b.exit_hhmm)
                    if add_minutes(t, -5) > b.entry_hhmm}
            if bars is None or not need <= set(bars["hhmm"]):
                left.append(b)
                continue
            if b.recheck_exit(bars.itertuples()):
                log.warning("%s %s: %s", b.underlying, b.day, b.note)
                rebooked += 1
            append_ledger(b, log, rechecked=True)
        todo = left
    log.info("Exits rechecked on 5-minute bars: %d, of which %d rebooked", total - len(todo), rebooked)
    if todo:
        log.error("Exits not rechecked, bars missing: %s; tried again at the next run",
                  sorted(f"{b.day}:{b.underlying}" for b in todo))
    return len(todo)


def not_rechecked(today: date) -> List[BreakoutBook]:
    """The ledger's recent closed trades whose exit was never rechecked. Rows
    from before the check existed do not carry the mark and are left alone."""
    rows: Dict[str, dict] = {}
    if LEDGER_PATH.exists():
        for line in LEDGER_PATH.read_text().splitlines():
            try:
                row = json.loads(line)
                rows[row["id"]] = row
            except (ValueError, KeyError, TypeError):
                continue                    # the dashboard counts and shows bad lines
    oldest = (today - timedelta(days=RECHECK_DAYS)).isoformat()
    return [BreakoutBook.from_dict(r) for r in rows.values()
            if r.get("state") == CLOSED and r.get("exit_rechecked") is False
            and r["day"] >= oldest]


def ledger_ids() -> set:
    if not LEDGER_PATH.exists():
        return set()
    out = set()
    for line in LEDGER_PATH.read_text().splitlines():
        try:
            row = json.loads(line)
            out.add((row["id"], row["state"]))
        except (ValueError, KeyError):
            continue
    return out


def append_ledger(book: BreakoutBook, log: logging.Logger, *, rechecked: bool = False) -> None:
    """One line per finished book, and one more once its exit is ``rechecked``.
    Readers keep the last line per id."""
    append_row(book.to_dict(), log, again=rechecked)


def append_sat_out(u: str, today: date, why: str, log: logging.Logger) -> None:
    """An underlying with no levels today is a line too: a day missing from
    the ledger would look like a day without a signal."""
    append_row({"id": f"{today.isoformat()}:{u}", "underlying": u, "day": today.isoformat(),
                "state": "NO_LEVELS", "lot": 0, "levels": {}, "note": why, "net_inr": None}, log)


def append_row(row: dict, log: logging.Logger, *, again: bool = False) -> None:
    if not again and (row["id"], row["state"]) in ledger_ids():
        return
    with open(LEDGER_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, default=str) + "\n")
    log.info("ledger: %s %s %s net %s", row["id"], row["state"], row.get("exit_reason") or "",
             None if row["net_inr"] is None else f"Rs {row['net_inr']:+,.0f}")


# ----------------------------------------------------------------- main

def alert_operator(log: logging.Logger, text: str) -> None:
    from runners.run_paper_pairs import alert_operator as send
    send(log, text)


def parse_args(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Camarilla H4/L4 breakout paper runner")
    ap.add_argument("--mode", choices=["paper"], default="paper",
                    help="paper only: the strategy failed its backtest (PR #34)")
    ap.add_argument("--underlyings", default=DEFAULT_UNDERLYINGS,
                    help="comma-separated: indexes, stock symbols, or NIFTY50 for all 50")
    ap.add_argument("--poll-seconds", type=float, default=15.0)
    ap.add_argument("--force", action="store_true",
                    help="run on a non-trading day (testing only)")
    ap.add_argument("--dry-run", action="store_true",
                    help="resolve contracts and levels, write the state file, then exit")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    load_dotenv(HERE / ".env")
    today = datetime.now().date()
    log = setup_logging(today)
    assert_timezone_ist(log)
    assert_disk_space_ok([DATA_CACHE, LOG_DIR], log)
    if not require_trading_day(today, log, force=args.force):
        return 0
    _lock = acquire_lock(LOCK_PATH, log, label="camarilla paper runner")  # noqa: F841
    underlyings = expand_underlyings(args.underlyings)
    log.info("CAMARILLA H4/L4 BREAKOUT — PAPER — %s — %s", today, underlyings)

    from core.broker import get_market_client
    from core.broker.errors import BrokerNetworkError
    from core.broker_throttle import BrokerRateLimiter, throttle_broker
    from market_data.fetch_index_5min import candles_to_frame

    client = throttle_broker(get_market_client(CONFIG_PATH, cached_only=True),
                             BrokerRateLimiter(rate_per_sec=1.0, burst=2))
    contracts, problems = resolve_contracts(client.instruments("NSE"),
                                            client.instruments("NFO"), underlyings, today)
    holidays = load_holidays(HOLIDAYS_PATH)
    prev = previous_session(today, holidays)
    spot_tokens = {u: c["spot_token"] for u, c in contracts.items()}
    restored, seen = load_today_state(today, log)
    books: Dict[str, BreakoutBook] = {}

    def levels_for(c: dict):
        candles = candles_to_frame(client.historical_data(
            c["spot_token"], prev - timedelta(days=1), today, "5minute") or [])
        return session_levels(regular_bars(candles), prev)

    for u, b in restored.items():                   # carry their own levels: never dropped
        books[u] = b
        b.max_entry_slip, b.min_entry_r = MAX_ENTRY_SLIP.get(u), min_entry_r(u)
        b.need_vwap_slope = needs_vwap_slope(u)
        if u not in contracts and b.state not in TERMINAL:
            problems[u] = (problems.get(u, "not resolved")
                           + "; today's restored book is kept but cannot be priced")
    began = datetime.now()
    deadline = began.replace(hour=LEVELS_DEADLINE[0], minute=LEVELS_DEADLINE[1], second=0,
                             microsecond=0)
    if args.dry_run:
        deadline = began + timedelta(seconds=DRY_RUN_LEVELS_S)
    elif any(b.state not in TERMINAL for b in books.values()):
        deadline = began + timedelta(seconds=RESTART_LEVELS_S)
    elif began >= deadline:
        deadline = began + timedelta(seconds=LATE_START_LEVELS_S)
    queue = [u for u in underlyings if u in contracts and u not in books]
    attempts: Dict[str, int] = {}
    last_error: Dict[str, str] = {}
    in_a_row = 0
    while queue:
        u = queue.pop(0)
        c = contracts[u]
        if datetime.now() >= deadline:
            problems[u] = ("levels: not loaded by the deadline"
                           + (f" ({last_error[u]})" if u in last_error else ""))
            contracts.pop(u)
            continue
        try:
            lv, n = levels_for(c)
        except (BrokerNetworkError, IncompleteSession) as e:
            attempts[u] = attempts.get(u, 0) + 1
            last_error[u] = f"{type(e).__name__}: {e}"
            partial = isinstance(e, IncompleteSession)
            if (attempts[u] >= PARTIAL_ATTEMPTS if partial
                    else books and attempts[u] >= LEVEL_ATTEMPTS):
                problems[u] = f"levels: {last_error[u]}"
                contracts.pop(u)
                continue
            log.warning("%s: no levels yet (%s); will retry", u, e)
            # An index soon again, a stock after the others.
            queue.insert(5 if u in INDEX_SPOT else len(queue), u)
            in_a_row = 0 if partial else in_a_row + 1
            time.sleep(min(LEVEL_RETRY_MAX_S, 2 ** max(1, in_a_row)))
            continue
        except Exception as e:                      # one underlying sits out, loudly
            problems[u] = f"levels: {type(e).__name__}: {e}"
            contracts.pop(u)
            continue
        in_a_row = 0
        if n < 75:
            log.warning("%s: previous session %s has %d of 75 regular bars; H/L from those",
                        u, prev, n)
        books[u] = BreakoutBook(u, today.isoformat(), lv, c["lot"], fut_symbol=c["fut_symbol"],
                                max_entry_slip=MAX_ENTRY_SLIP.get(u),
                                min_entry_r=min_entry_r(u), need_vwap_slope=needs_vwap_slope(u))
        seen[u] = PRE_OPEN
        log.info("%s levels from %s: L5 %.1f L4 %.1f L3 %.1f C %.1f H3 %.1f H4 %.1f H5 %.1f; "
                 "future %s lot %d", u, prev, lv.l5, lv.l4, lv.l3, lv.c, lv.h3, lv.h4, lv.h5,
                 c["fut_symbol"], c["lot"])
    for u, e in problems.items():
        log.error("%s: %s", u, e)

    def fetch(u: str) -> Optional[pd.DataFrame]:
        if u not in contracts:
            return None
        try:
            return fetch_today_bars(client, contracts[u]["spot_token"], today)
        except Exception as e:
            log.error("%s: today's 5-minute history unavailable: %s: %s", u, type(e).__name__, e)
            return None

    def fetch_day(b: BreakoutBook) -> Optional[pd.DataFrame]:
        if b.underlying not in spot_tokens:
            return None
        try:
            return fetch_today_bars(client, spot_tokens[b.underlying], date.fromisoformat(b.day))
        except Exception as e:
            log.warning("%s %s: 5-minute history unavailable: %s: %s", b.underlying, b.day,
                        type(e).__name__, e)
            return None

    def halt_flags() -> dict:
        return {"all": HALT_ALL_PATH.exists(),
                "new_entries": HALT_NEW_ENTRIES_PATH.exists() or HALT_NEW_SCOPED.exists()}

    def finish(status: str) -> int:
        for b in books.values():
            if b.state in TERMINAL:
                append_ledger(b, log)
        stuck = [u for u, b in books.items() if b.state not in TERMINAL]
        if stuck and status == "done":
            log.critical("Book(s) unfinished at the end: %s. Paper only, but the record is "
                         "incomplete; review the log.", stuck)
            status = "error"
        write_state(today, books, contracts, problems, seen, status, args.poll_seconds,
                    halt_flags())
        if status == "done":
            after_hours()
        return 0 if status in ("done", "stopped") else 1

    def after_hours() -> None:
        """Exits rechecked, then the MA labels, only once everything above is on
        disk: a failure here must not lose the day's record or change the exit
        code. The books are usually done by 15:20, while the live runners still
        need the quota."""
        try:
            from runners.label_camarilla_ma import FREE_FROM, label_ledger
            free = datetime.now().replace(hour=FREE_FROM[0], minute=FREE_FROM[1], second=0,
                                          microsecond=0)
            if datetime.now() < free:
                sleep_until(free, log)
        except (Exception, KeyboardInterrupt) as e:
            log.error("exits not rechecked (left marked for the next run), MA labels not "
                      "written: %s: %s", type(e).__name__, e)
            return
        try:
            # Today's own books, so the state file follows; earlier days' from the ledger.
            todo = [b for b in books.values() if b.state == CLOSED and b.exit_rechecked is False]
            todo += [b for b in not_rechecked(today) if b.day != today.isoformat()]
            try:
                recheck_exits(todo, fetch_day, log, time.sleep)
            finally:                    # the ledger may already hold some of them
                write_state(today, books, contracts, problems, seen, "done",
                            args.poll_seconds, halt_flags())
        except KeyboardInterrupt:
            log.warning("Stopped during the exit recheck: the rest stays marked for the "
                        "next run, MA labels not written.")
            return
        except Exception as e:
            log.critical("exits not rechecked: %s: %s", type(e).__name__, e)
        try:
            label_ledger(client, spot_tokens, holidays, log, LEDGER_PATH, time.sleep)
        except (Exception, KeyboardInterrupt) as e:
            log.error("MA labels not written: %s: %s", type(e).__name__, e)

    if args.dry_run:
        write_state(today, books, contracts, problems, seen, "dry-run", args.poll_seconds,
                    halt_flags(), path=DRYRUN_PATH)
        log.info("Dry run: contracts and levels resolved; wrote %s (the live state file is "
                 "untouched); not polling.", DRYRUN_PATH.name)
        return 0 if books else 1
    for u, e in problems.items():
        if u not in books:
            append_sat_out(u, today, e, log)
    if not books:
        write_state(today, books, contracts, problems, seen, "no books", args.poll_seconds,
                    halt_flags())
        log.critical("No underlying has levels today: %s", problems)
        return 1

    now = datetime.now()
    open_at = now.replace(hour=MARKET_OPEN[0], minute=MARKET_OPEN[1], second=0, microsecond=0)
    hard_stop = now.replace(hour=HARD_STOP[0], minute=HARD_STOP[1], second=0, microsecond=0)
    if now >= hard_stop:
        log.info("Started after %s: settling today's books from history.",
                 hard_stop.strftime("%H:%M"))
        settle_day(books, seen, fetch, log)
        return finish("done")
    if now < open_at:
        sleep_until(open_at, log)

    closes: Dict[str, Tuple[int, float]] = {}       # the spot quoted live at a boundary
    absent: Dict[str, datetime] = {}                # first poll without a price
    signal_at: Dict[str, datetime] = {}             # when a stock's signal began to wait
    vwap_asked: Dict[str, datetime] = {}            # last call for its VWAP
    vwap_paused = datetime.min                      # no VWAP calls until then (429)

    def note_change(b: BreakoutBook, before: str) -> None:
        if b.state != before:
            log.info("%s: %s -> %s %s", b.underlying, before, b.state, b.to_dict())
        if b.state in TERMINAL and before not in TERMINAL:
            append_ledger(b, log)

    def drop_signal(b: BreakoutBook, now: datetime, halted: bool) -> None:
        """Before every price that could fill it: a waiting stock signal is MISSED
        when entries are halted meanwhile, or when it has waited too long."""
        if b.state != PENDING or not b.need_vwap_slope:
            return
        waited = (now - signal_at.setdefault(b.underlying, now)).total_seconds()
        if halted:
            b.state, b.note = MISSED, "entries halted before the fill"
        elif waited > VWAP_WAIT_S:
            what = "today's VWAP was not available" if b.vwap_signal is None else "no price to fill"
            b.state, b.note = MISSED, f"{what} within {VWAP_WAIT_S} s of the signal"

    def ask_vwaps(names: List[str]) -> bool:
        """Fetch the VWAP of up to VWAP_BATCH waiting signals, the longest unasked
        first, stopping at the first failed call: open trades are not priced while
        this runs. A 429 stops them all for VWAP_BACKOFF_S. True when the loop
        should poll again without a pause."""
        nonlocal vwap_paused
        for u in names:
            signal_at.setdefault(u, datetime.now())
        never = datetime.min

        def ready() -> List[str]:
            t = datetime.now()
            if t < vwap_paused:
                return []
            return sorted((u for u in names if books[u].wants_vwap and (
                u not in vwap_asked or (t - vwap_asked[u]).total_seconds() >= VWAP_RETRY_S)),
                key=lambda u: vwap_asked.get(u, never))

        got_any = False
        for u in ready()[:VWAP_BATCH]:
            b = books[u]
            vwap_asked[u] = datetime.now()
            try:
                got = vwap_points(client.historical_data(
                    contracts[u]["spot_token"], today, today, "5minute",
                    timeout=VWAP_TIMEOUT_S) or [], today, b.signal_hhmm)
            except Exception as e:
                log.warning("%s: no VWAP yet: %s: %s", u, type(e).__name__, e)
                if "429" in str(e):
                    vwap_paused = datetime.now() + timedelta(seconds=VWAP_BACKOFF_S)
                    log.warning("Kotak is rate-limiting: no VWAP calls for %d s", VWAP_BACKOFF_S)
                break
            if got is None:
                log.info("%s: no VWAP yet: today's bars are not complete to %04d", u, b.signal_hhmm)
                continue
            b.vwap_signal, b.vwap_before, b.vwap_earlier = got
            got_any = True
        return got_any or bool(ready())

    def watch_absent(asked: Dict[str, dict], prices: dict, now: datetime) -> None:
        """A name the broker answers for without a price. Flagged on the page
        after ABSENT_ALERT_S, with a page to the operator for an open trade or an
        index; an open trade is judged on history bars meanwhile."""
        for u in prices:
            if absent.pop(u, None) and problems.pop(u, None):
                log.info("%s: priced again", u)
        for u in sorted(set(asked) - set(prices)):
            b = books[u]
            since = absent.setdefault(u, now)
            if (now - since).total_seconds() < ABSENT_ALERT_S:
                continue
            if u not in problems:
                problems[u] = f"no price from the broker since {since:%H:%M} ({b.state})"
                log.error("%s: %s", u, problems[u])
                if b.state == OPEN or u in INDEX_SPOT:
                    alert_operator(log, f"Camarilla PAPER: {u} {problems[u]}")
            upto = add_minutes(boundary_at_or_before(now), -5)   # a bar late, but complete
            if b.state == OPEN and upto > seen[u]:
                before = b.state
                catch_up(b, fetch(u), seen[u], upto, log)
                seen[u] = upto
                note_change(b, before)

    install_signal_handlers(log)
    heartbeat = HeartbeatTracker(threshold=SILENT_FAIL_POLLS, sentinel_path=SILENT_FAIL_FLAG,
                                 log=log)
    status = "running"
    try:
        while True:
            now = datetime.now()
            halt = halt_flags()
            errored = False
            asked = due(books, seen, contracts, now)
            backfilled = False
            if asked and not halt["all"]:
                try:
                    prices = poll(client, asked)
                except Exception as e:
                    errored = True
                    log.warning("poll failed: %s: %s", type(e).__name__, e)
                else:
                    b_now = boundary_at_or_before(now)
                    if is_live(now):
                        for u, (spot, _) in prices.items():
                            if b_now > seen[u] and closes.get(u, (0, 0.0))[0] != b_now:
                                closes[u] = (b_now, spot)

                    def close_of(u: str) -> Optional[float]:
                        return closes[u][1] if closes.get(u, (0, 0.0))[0] == b_now else None

                    def is_behind(u: str) -> bool:
                        return unseen_upto(seen[u], now, close_of(u) is not None) > seen[u]

                    # Prices in hand first; then history, open trades first, a
                    # batch at a time so the next quote poll is never far off.
                    behind = sorted((u for u in prices if is_behind(u)),
                                    key=lambda u: (books[u].state != OPEN, u not in INDEX_SPOT))
                    backfilled = bool(behind)
                    for u in [u for u in prices if u not in behind] + behind[:BACKFILL_BATCH]:
                        b, before = books[u], books[u].state
                        drop_signal(b, now, halt["new_entries"])
                        seen[u] = advance(b, seen[u], now, *prices[u],
                                          can_enter=not halt["new_entries"],
                                          fetch_bars=lambda u=u: fetch(u), log=log,
                                          close_px=close_of(u))
                        note_change(b, before)
                    backfilled |= ask_vwaps([u for u in prices if books[u].wants_vwap])
                    watch_absent(asked, prices, now)
            if heartbeat.record_tick(n_ran=1 if asked and not halt["all"] else 0,
                                     n_errored=int(errored)):
                status = "silent-fail"
                break
            done = all(b.state in TERMINAL for b in books.values())
            write_state(today, books, contracts, problems, seen,
                        "done" if done else status, args.poll_seconds, halt)
            if done or datetime.now() >= hard_stop:
                break
            if backfilled:
                continue                            # armed entries and the rest: fresh quotes now
            nxt_boundary = datetime.now().replace(second=2, microsecond=0)
            nxt_boundary += timedelta(minutes=5 - nxt_boundary.minute % 5)
            pace = args.poll_seconds
            if any(b.wants_vwap for b in books.values()):
                pace = min(pace, VWAP_RETRY_S)
            wait = min(pace, (nxt_boundary - datetime.now()).total_seconds())
            time.sleep(max(1.0, wait))
    except KeyboardInterrupt:
        log.info("Stopped: persisting the books as they are.")
        return finish("stopped")
    if status == "silent-fail":
        return finish("silent-fail")
    if datetime.now() >= hard_stop:
        settle_day(books, seen, fetch, log)        # quotes failing into the close
    return finish("done")

if __name__ == "__main__":
    sys.exit(main())
