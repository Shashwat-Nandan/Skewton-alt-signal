"""Camarilla H4/L4 breakout paper book for the dashboard.

Reads what ``runners/run_paper_camarilla.py`` writes: today's live view
(``camarilla_paper_state.json``) and the ledger of finished books
(``camarilla_paper_ledger.jsonl``, last line per id wins). Read-only: nothing
here quotes or trades.

The paper verdict gate was fixed before any paper result (tasks/todo.md,
2026-12-06): per underlying at least 40 trades, net > 0 after costs and at
1.5x costs. A paper PASS is not a live approval: the strategy failed its
backtest (PR #34) and safety rule 3 needs a passing backtest too.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from fastapi import APIRouter
from pydantic import BaseModel

from ..settings import REPO_ROOT

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/camarilla-paper", tags=["camarilla-paper"])

DATA_CACHE = REPO_ROOT / "data_cache"
STATE_NAME = "camarilla_paper_state.json"
LEDGER_NAME = "camarilla_paper_ledger.jsonl"
MA_LABELS_NAME = "camarilla_paper_ma_labels.json"
SILENT_FAIL_NAME = "camarilla_paper_silent_fail.flag"
GATE_MIN_TRADES = 40
GATE_COST_STRESS = 1.5
INDEXES = ("NIFTY", "BANKNIFTY")
HISTORY_ROWS = 500          # newest first; the gates always read the whole ledger


class Book(BaseModel):
    id: str
    underlying: str
    day: str
    state: str
    fut_symbol: str = ""
    lot: int
    levels: Dict[str, float]
    side: Optional[str] = None
    signal_hhmm: Optional[int] = None
    signal_close: Optional[float] = None
    entry_hhmm: Optional[int] = None
    entry_index: Optional[float] = None
    entry_fut: Optional[float] = None
    stop: Optional[float] = None
    target: Optional[float] = None
    stop_fut: Optional[float] = None
    target_fut: Optional[float] = None
    flat_at: int = 1520
    risk_points: Optional[float] = None
    reward_points: Optional[float] = None
    exit_hhmm: Optional[int] = None
    exit_index: Optional[float] = None
    exit_fut: Optional[float] = None
    exit_reason: Optional[str] = None
    points: Optional[float] = None
    costs_inr: float = 0.0
    net_inr: Optional[float] = None
    last_index: Optional[float] = None
    last_fut: Optional[float] = None
    last_hhmm: Optional[int] = None
    note: str = ""
    exit_rechecked: Optional[bool] = None   # on the day's bars, after 15:45; None: older record
    ma: Optional[str] = None    # agrees / neutral / against; None: not labelled (yet)


class Gate(BaseModel):
    underlying: str
    sessions: int
    trades: int
    wins: int
    missed: int
    skipped: int
    net_inr: float
    net_inr_stressed: float
    min_trades: int = GATE_MIN_TRADES
    verdict: str            # COLLECTING / PASS / FAIL; "" on a totals row (not a gate)


class CumulativePoint(BaseModel):
    day: str
    underlying: str
    net_inr: float
    cumulative_inr: float


class Today(BaseModel):
    date: str
    is_today: bool          # False: the last session's file; today's run has not written yet
    updated_at: str
    status: str
    stale: bool
    poll_seconds: float
    halt: Dict[str, bool]
    problems: List[Dict[str, str]]
    books: List[Book]


class CamarillaResponse(BaseModel):
    today: Optional[Today] = None
    state_error: Optional[str] = None
    history: List[Book]     # signals and sit-outs; quiet days are only counted
    history_total: int
    gates: List[Gate]
    totals: List[Gate]
    cumulative: List[CumulativePoint]
    silent_fail: bool
    ledger_skipped_lines: int


def _read_today(now: datetime):
    path = DATA_CACHE / STATE_NAME
    if not path.exists():
        return None, None
    try:
        p = json.loads(path.read_text())
        books = [Book(**b) for b in p.get("books", [])]
        updated = datetime.fromisoformat(p["updated_at"])
        day = str(p["date"])
    except Exception as e:                       # a corrupt file is an error, not empty
        logger.warning("camarilla state unreadable: %s", e)
        return None, f"{STATE_NAME} unreadable: {type(e).__name__}: {e}"
    poll = float(p.get("poll_seconds") or 15.0)
    stale = (p.get("status") == "running"
             and now - updated > timedelta(seconds=max(120.0, 4 * poll)))
    # Runner and backend both run on IST wall-clock (TZ=Asia/Kolkata in both units).
    return Today(date=day, is_today=day == now.date().isoformat(),
                 updated_at=p["updated_at"], status=p.get("status", "?"),
                 stale=stale, poll_seconds=poll, halt=p.get("halt") or {},
                 problems=p.get("problems") or [], books=books), None


def _read_ledger():
    path = DATA_CACHE / LEDGER_NAME
    if not path.exists():
        return [], 0
    rows: Dict[str, Book] = {}
    skipped = 0
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        try:
            b = Book(**json.loads(line))
        except Exception:
            skipped += 1
            continue
        rows[b.id] = b
    return sorted(rows.values(), key=lambda b: (b.day, b.underlying), reverse=True), skipped


def _read_ma_labels() -> Dict[str, str]:
    """{book id: did MA momentum agree}, written after the close by
    runners/label_camarilla_ma.py. Extra information: unreadable is no label."""
    try:
        return {k: str(v["ma"]) for k, v in
                json.loads((DATA_CACHE / MA_LABELS_NAME).read_text()).items()}
    except FileNotFoundError:
        return {}
    except Exception as e:
        logger.warning("camarilla MA labels unreadable: %s", e)
        return {}


def gate(underlying: str, books: List[Book]) -> Gate:
    traded = [b for b in books if b.entry_fut is not None and b.net_inr is not None]
    net = sum(b.net_inr for b in traded)
    stressed = sum(b.net_inr - (GATE_COST_STRESS - 1.0) * b.costs_inr for b in traded)
    if len(traded) < GATE_MIN_TRADES:
        verdict = "COLLECTING"
    else:
        verdict = "PASS" if net > 0 and stressed > 0 else "FAIL"
    return Gate(underlying=underlying, sessions=len({b.day for b in books if b.state != "NO_LEVELS"}),
                trades=len(traded), wins=sum(1 for b in traded if b.net_inr > 0),
                missed=sum(1 for b in books if b.state == "MISSED"),
                skipped=sum(1 for b in books if b.state == "SKIPPED"),
                net_inr=net, net_inr_stressed=stressed, verdict=verdict)


@router.get("", response_model=CamarillaResponse)
def camarilla_paper() -> CamarillaResponse:
    today, err = _read_today(datetime.now())
    history, skipped = _read_ledger()
    ma = _read_ma_labels()
    for b in history:
        b.ma = ma.get(b.id)
    closed = [b for b in history if b.state == "CLOSED"]
    by_name: Dict[str, List[Book]] = {}
    for b in history:
        by_name.setdefault(b.underlying, []).append(b)
    gates = [gate(u, by_name[u]) for u in sorted(by_name, key=lambda u: (u not in INDEXES, u))]
    # Sums for reading only. The gate stays per underlying, as fixed on 2026-12-06.
    totals = []
    for label, want in (("Indexes", True), ("Stocks", False)):
        rows = [b for b in history if (b.underlying in INDEXES) is want]
        if rows:
            totals.append(gate(label, rows).model_copy(update={"verdict": ""}))
    signals = [b for b in history if b.state != "NO_SIGNAL"]
    cum, run = [], 0.0
    for b in sorted(closed, key=lambda b: (b.day, b.exit_hhmm or 0, b.underlying)):
        if b.net_inr is None:
            continue
        run += b.net_inr
        cum.append(CumulativePoint(day=b.day, underlying=b.underlying, net_inr=b.net_inr,
                                   cumulative_inr=run))
    return CamarillaResponse(today=today, state_error=err, history=signals[:HISTORY_ROWS],
                             history_total=len(signals), gates=gates, totals=totals,
                             cumulative=cum, silent_fail=(DATA_CACHE / SILENT_FAIL_NAME).exists(),
                             ledger_skipped_lines=skipped)
