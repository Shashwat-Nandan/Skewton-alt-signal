"""Camarilla H4/L4 breakout PAPER runner (NIFTY, BANKNIFTY; stocks by flag).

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
  4. Restore today's book after a restart; replay 5-minute history over any
     time the runner was not watching (a signal then is MISSED, never entered
     late; an open trade's stop/target is checked on those bars).
  5. Poll one batched quote (index + future of every underlying) every
     --poll-seconds and just after each 5-minute boundary. The index LTP at a
     boundary is that bar's close; an entry fills at the future's LTP on the
     same poll. Flat at 15:20.

Writes data_cache/camarilla_paper_state.json (today's live view, every poll)
and appends each finished book to data_cache/camarilla_paper_ledger.jsonl
(one line per underlying per day; readers keep the last line per id).

    python -m runners.run_paper_camarilla [--underlyings NIFTY,BANKNIFTY]
"""
from __future__ import annotations

import argparse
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
    MISSED,
    NO_SIGNAL,
    OPEN,
    PENDING,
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
QUOTE_BATCH = 40                 # Kotak rejects 50 keys in one call
SILENT_FAIL_POLLS = 20           # ~5 minutes of failed polls at 15 s
REGULAR_FIRST, REGULAR_LAST = 915, 1525   # bar STARTS of the regular session
TERMINAL = {CLOSED, NO_SIGNAL, MISSED}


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


def session_levels(bars: pd.DataFrame, prev: date):
    """(Levels, n_bars) from the previous session, as the backtest builds them:
    high and low of the regular bars, close of the 15:25 bar."""
    day = bars[bars["date"] == prev]
    if day.empty:
        raise RuntimeError(f"no 5-minute bars for the previous session {prev}")
    last = day[day["start"] == REGULAR_LAST]
    if last.empty:
        raise RuntimeError(f"previous session {prev} has no 15:25 bar, so no close")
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


def poll(client, contracts: Dict[str, dict]) -> Dict[str, Tuple[float, float]]:
    """{underlying: (index LTP, future LTP)}. Any failure raises: a partial
    poll would act on some books with stale prices."""
    keys = [k for c in contracts.values() for k in (c["spot_key"], c["fut_key"])]
    quoted: Dict[str, dict] = {}
    for i in range(0, len(keys), QUOTE_BATCH):
        quoted.update(client.quote(keys[i:i + QUOTE_BATCH]) or {})
    out = {}
    for u, c in contracts.items():
        idx = (quoted.get(c["spot_key"]) or {}).get("last_price")
        fut = (quoted.get(c["fut_key"]) or {}).get("last_price")
        if not idx or not fut:
            raise RuntimeError(f"{u}: no LTP for {c['spot_key'] if not idx else c['fut_key']}")
        out[u] = (float(idx), float(fut))
    return out


# ----------------------------------------------------------------- files

def write_state(today: date, books: Dict[str, BreakoutBook], contracts: Dict[str, dict],
                problems: Dict[str, str], last_boundary: int, status: str,
                poll_seconds: float, halt: dict) -> None:
    rows = []
    for u, b in books.items():
        rows.append({**b.to_dict(), "spot_key": contracts[u]["spot_key"],
                     "fut_key": contracts[u]["fut_key"], "expiry": contracts[u]["expiry"]})
    payload = {"date": today.isoformat(), "updated_at": datetime.now().isoformat(timespec="seconds"),
               "status": status, "poll_seconds": poll_seconds, "last_boundary": last_boundary,
               "halt": halt, "books": rows,
               "problems": [{"underlying": u, "error": e} for u, e in sorted(problems.items())]}
    DATA_CACHE.mkdir(parents=True, exist_ok=True)
    durable_write_text(STATE_PATH, json.dumps(payload, indent=2, default=str))


def load_today_state(today: date, log: logging.Logger) -> Tuple[Dict[str, BreakoutBook], int]:
    if not STATE_PATH.exists():
        return {}, 0
    try:
        payload = json.loads(STATE_PATH.read_text())
    except (OSError, ValueError) as e:
        log.error("state file %s unreadable (%s): starting today's books fresh", STATE_PATH, e)
        return {}, 0
    if payload.get("date") != today.isoformat():
        return {}, 0
    books = {}
    for row in payload.get("books", []):
        b = BreakoutBook.from_dict(row)
        if b.state == PENDING:
            b.state, b.note = MISSED, "the runner restarted between the signal and the fill"
        books[b.underlying] = b
    log.info("Restored today's books: %s",
             {u: b.state for u, b in books.items()})
    return books, int(payload.get("last_boundary") or 0)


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


def append_ledger(book: BreakoutBook, log: logging.Logger) -> None:
    """One line per finished book. Readers keep the last line per id."""
    row = book.to_dict()
    if (row["id"], row["state"]) in ledger_ids():
        return
    with open(LEDGER_PATH, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, default=str) + "\n")
    log.info("ledger: %s %s %s net %s", row["id"], row["state"], row.get("exit_reason") or "",
             None if row["net_inr"] is None else f"Rs {row['net_inr']:+,.0f}")


# ----------------------------------------------------------------- main

def parse_args(argv=None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Camarilla H4/L4 breakout paper runner")
    ap.add_argument("--mode", choices=["paper"], default="paper",
                    help="paper only: the strategy failed its backtest (PR #34)")
    ap.add_argument("--underlyings", default=DEFAULT_UNDERLYINGS,
                    help="comma-separated; indexes or NIFTY 50 stock symbols")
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
    underlyings = [u.strip().upper() for u in args.underlyings.split(",") if u.strip()]
    log.info("CAMARILLA H4/L4 BREAKOUT — PAPER — %s — %s", today, underlyings)

    from core.broker import get_market_client
    from core.broker_throttle import BrokerRateLimiter, throttle_broker
    from market_data.fetch_index_5min import candles_to_frame

    client = throttle_broker(get_market_client(CONFIG_PATH, cached_only=True),
                             BrokerRateLimiter(rate_per_sec=1.0, burst=2))
    contracts, problems = resolve_contracts(client.instruments("NSE"),
                                            client.instruments("NFO"), underlyings, today)
    prev = previous_session(today, load_holidays(HOLIDAYS_PATH))
    restored, last_boundary = load_today_state(today, log)
    books: Dict[str, BreakoutBook] = {}
    today_bars: Dict[str, pd.DataFrame] = {}
    for u, c in list(contracts.items()):
        try:
            candles = candles_to_frame(client.historical_data(
                c["spot_token"], prev - timedelta(days=1), today, "5minute") or [])
            bars = regular_bars(candles)
            lv, n = session_levels(bars, prev)
        except Exception as e:                      # one underlying sits out, loudly
            problems[u] = f"levels: {type(e).__name__}: {e}"
            log.error("%s sits out today: %s", u, problems[u])
            contracts.pop(u)
            continue
        if n < 75:
            log.warning("%s: previous session %s has %d of 75 regular bars; H/L from those",
                        u, prev, n)
        today_bars[u] = bars[bars["date"] == today]
        books[u] = restored.get(u) or BreakoutBook(u, today.isoformat(), lv, c["lot"],
                                                   fut_symbol=c["fut_symbol"])
        log.info("%s levels from %s: L5 %.1f L4 %.1f L3 %.1f C %.1f H3 %.1f H4 %.1f H5 %.1f; "
                 "future %s lot %d", u, prev, lv.l5, lv.l4, lv.l3, lv.c, lv.h3, lv.h4, lv.h5,
                 c["fut_symbol"], c["lot"])
    for u, e in problems.items():
        log.error("%s: %s", u, e)

    now = datetime.now()
    halt = {"all": HALT_ALL_PATH.exists(),
            "new_entries": HALT_NEW_ENTRIES_PATH.exists() or HALT_NEW_SCOPED.exists()}
    if args.dry_run or not books:
        write_state(today, books, contracts, problems, last_boundary,
                    "dry-run" if args.dry_run else "no books", args.poll_seconds, halt)
        if not books:
            log.critical("No underlying has levels today: %s", problems)
            return 1
        log.info("Dry run: contracts and levels resolved; not polling.")
        return 0

    open_at = now.replace(hour=MARKET_OPEN[0], minute=MARKET_OPEN[1], second=0, microsecond=0)
    hard_stop = now.replace(hour=HARD_STOP[0], minute=HARD_STOP[1], second=0, microsecond=0)
    if now >= hard_stop:
        log.info("Started after %s: nothing to do.", hard_stop.strftime("%H:%M"))
        return 0
    if now < open_at:
        sleep_until(open_at, log)
    # What the runner did not watch: history up to the last boundary.
    current = boundary_at_or_before(datetime.now())
    for u, b in books.items():
        replay(b, today_bars[u], last_boundary, current)
        if b.state in TERMINAL:
            append_ledger(b, log)
    last_boundary = max(last_boundary, current)

    install_signal_handlers(log)
    heartbeat = HeartbeatTracker(threshold=SILENT_FAIL_POLLS, sentinel_path=SILENT_FAIL_FLAG,
                                 log=log)
    status = "running"
    try:
        while True:
            now = datetime.now()
            halt = {"all": HALT_ALL_PATH.exists(),
                    "new_entries": HALT_NEW_ENTRIES_PATH.exists() or HALT_NEW_SCOPED.exists()}
            errored = False
            if not halt["all"]:
                try:
                    prices = poll(client, contracts)
                except Exception as e:
                    errored = True
                    log.warning("poll failed: %s: %s", type(e).__name__, e)
                else:
                    b_now = boundary_at_or_before(now)
                    new = b_now if b_now > last_boundary else None
                    if new is not None and add_minutes(last_boundary, 5) < new and last_boundary:
                        log.warning("bar closes after %d up to %d were not seen; their "
                                    "signals cannot be judged", last_boundary, new)
                    for u, b in books.items():
                        before = b.state
                        step(b, hhmm_of(now), new, *prices[u], can_enter=not halt["new_entries"])
                        if b.state != before:
                            log.info("%s: %s -> %s %s", u, before, b.state, b.to_dict())
                        if b.state in TERMINAL and before not in TERMINAL:
                            append_ledger(b, log)
                    if new is not None:
                        last_boundary = new
            if heartbeat.record_tick(n_ran=0 if halt["all"] else 1, n_errored=int(errored)):
                status = "silent-fail"
                break
            done = all(b.state in TERMINAL for b in books.values())
            write_state(today, books, contracts, problems, last_boundary,
                        "done" if done else status, args.poll_seconds, halt)
            if done or datetime.now() >= hard_stop:
                break
            nxt_boundary = datetime.now().replace(second=2, microsecond=0)
            nxt_boundary += timedelta(minutes=5 - nxt_boundary.minute % 5)
            wait = min(args.poll_seconds, (nxt_boundary - datetime.now()).total_seconds())
            time.sleep(max(1.0, wait))
    except KeyboardInterrupt:
        status = "stopped"
        log.info("Stopped: persisting the books as they are.")
    stuck = [u for u, b in books.items() if b.state in (OPEN, PENDING)]
    if stuck:
        status = "error" if status == "running" else status
        log.critical("Book(s) still open at the end: %s. Paper only, but the record is "
                     "incomplete; review the log.", stuck)
    write_state(today, books, contracts, problems, last_boundary,
                "done" if not stuck and status == "running" else status, args.poll_seconds, halt)
    for b in books.values():
        if b.state in TERMINAL:
            append_ledger(b, log)
    return 0 if (not stuck and status in ("running", "stopped")) else 1


if __name__ == "__main__":
    sys.exit(main())
