import { useMemo } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  Area,
  AreaChart,
  CartesianGrid,
  ResponsiveContainer,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { AlertTriangle, Info } from "lucide-react";
import { api } from "@/lib/api";
import type { CamarillaBook, CamarillaGate, CamarillaResponse } from "@/lib/types";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Badge } from "@/components/ui/badge";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { Skeleton } from "@/components/ui/skeleton";
import { cn, formatINR, formatNum } from "@/lib/utils";

const POLL_MS = 15_000;

function hhmm(v: number | null | undefined): string {
  if (v == null) return "—";
  const s = String(v).padStart(4, "0");
  return `${s.slice(0, 2)}:${s.slice(2)}`;
}

function pnlClass(v: number | null | undefined): string {
  return cn("tabular-nums", v != null && v > 0 && "text-emerald-600",
    v != null && v < 0 && "text-rose-600");
}

const STATE_TEXT: Record<string, string> = {
  WAITING: "Waiting for a signal",
  PENDING: "Signal — filling",
  OPEN: "In trade",
  CLOSED: "Closed",
  NO_SIGNAL: "No signal today",
  MISSED: "Signal missed",
  SKIPPED: "Not entered",
  NO_LEVELS: "Sat out",
};

function StateBadge({ book }: { book: CamarillaBook }) {
  const variant =
    book.state === "OPEN" || book.state === "PENDING" ? "default"
      : book.state === "MISSED" ? "destructive"
        : book.state === "CLOSED" ? "secondary" : "outline";
  return <Badge variant={variant}>{STATE_TEXT[book.state] ?? book.state}</Badge>;
}

function SideBadge({ side }: { side: CamarillaBook["side"] }) {
  if (!side) return <span className="text-muted-foreground">—</span>;
  return (
    <span className={cn("font-semibold", side === "LONG" ? "text-emerald-600" : "text-rose-600")}>
      {side === "LONG" ? "BUY" : "SELL"}
    </span>
  );
}

/** H5 … L5 with the live index price slotted in where it sits. */
function LevelLadder({ book }: { book: CamarillaBook }) {
  const lv = book.levels;
  const rows: { label: string; value: number; role: string; live?: boolean }[] = [
    { label: "H5", value: lv.h5, role: "long target" },
    { label: "H4", value: lv.h4, role: "buy above" },
    { label: "H3", value: lv.h3, role: "long stop" },
    { label: "C", value: lv.c, role: "prev close" },
    { label: "L3", value: lv.l3, role: "short stop" },
    { label: "L4", value: lv.l4, role: "sell below" },
    { label: "L5", value: lv.l5, role: "short target" },
  ];
  if (book.last_index != null) {
    rows.push({ label: "LTP", value: book.last_index, role: `spot ${hhmm(book.last_hhmm)}`,
      live: true });
    rows.sort((a, b) => b.value - a.value);
  }
  return (
    <div className="divide-y divide-border rounded-md border border-border text-sm">
      {rows.map((r) => (
        <div
          key={r.label}
          className={cn(
            "flex items-center justify-between gap-3 px-3 py-1.5",
            r.live && "bg-primary/10 font-semibold",
            (r.label === "H4" || r.label === "L4") && "font-medium",
          )}
        >
          <span className="w-9 shrink-0">{r.label}</span>
          <span className="flex-1 whitespace-nowrap text-xs text-muted-foreground">{r.role}</span>
          <span className="tabular-nums">{formatNum(r.value, 1)}</span>
        </div>
      ))}
    </div>
  );
}

function Field({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div>
      <div className="text-xs uppercase tracking-wide text-muted-foreground">{label}</div>
      <div className="mt-0.5 tabular-nums">{children}</div>
    </div>
  );
}

/** A futures price with its spot level under it, so entry, stop and target compare
 * like with like. A signal that was not entered has a spot level only. */
function FutSpot({ fut, spot, at }: {
  fut: number | null; spot: number | null; at?: number | null;
}) {
  if (fut == null) {
    return spot == null ? <>—</> : (
      <span className="whitespace-nowrap text-xs text-muted-foreground">
        spot {formatNum(spot, 1)}
      </span>
    );
  }
  return (
    <div className="whitespace-nowrap">
      {formatNum(fut, 1)}{at != null && ` (${hhmm(at)})`}
      <div className="text-xs text-muted-foreground">spot {formatNum(spot, 1)}</div>
    </div>
  );
}

/** Points the spot has moved in the trade's favour. The money is on the future,
 * whose gap to spot changes, so the two can have opposite signs. */
function spotPoints(b: CamarillaBook): number | null {
  const now = b.exit_index ?? b.last_index;
  if (now == null || b.entry_index == null) return null;
  return (now - b.entry_index) * (b.side === "SHORT" ? -1 : 1);
}

function formatSigned(v: number | null): string {
  return v == null ? "—" : `${v > 0 ? "+" : ""}${formatNum(v, 1)}`;
}

/** Filled at or beyond its own stop. ``risk_points`` is a distance, so it can't tell. */
function enteredPastStop(b: CamarillaBook): boolean {
  if (b.entry_index == null || b.stop == null) return false;
  return b.side === "SHORT" ? b.entry_index >= b.stop : b.entry_index <= b.stop;
}

/** Reward over risk from the price the entry actually got. */
function entryR(b: CamarillaBook): number | null {
  return b.risk_points && b.reward_points != null ? b.reward_points / b.risk_points : null;
}

/** The trade ticket: what to enter, where it stops, where it takes profit. */
function SignalTicket({ book }: { book: CamarillaBook }) {
  const lv = book.levels;
  if (book.state === "WAITING") {
    const plans = [
      { side: "LONG" as const, when: `5-min close above H4 ${formatNum(lv.h4, 1)}`,
        stop: lv.h3, target: lv.h5, risk: lv.h4 - lv.h3, reward: lv.h5 - lv.h4 },
      { side: "SHORT" as const, when: `5-min close below L4 ${formatNum(lv.l4, 1)}`,
        stop: lv.l3, target: lv.l5, risk: lv.l3 - lv.l4, reward: lv.l4 - lv.l5 },
    ];
    return (
      <div className="min-w-0 space-y-2 text-sm">
        <p className="text-muted-foreground">
          Waiting for the first 5-minute close beyond H4/L4 (bars closing 09:20–14:30).
          Entry is 1 lot of {book.fut_symbol || "the front future"} on the next price; one
          trade today; flat at {hhmm(book.flat_at)} if neither stop nor target is hit.
        </p>
        <div className="overflow-x-auto">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Side</TableHead>
                <TableHead>Trigger</TableHead>
                <TableHead className="text-right">Stop</TableHead>
                <TableHead className="text-right">Target</TableHead>
                <TableHead className="text-right">Risk / reward at the level</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {plans.map((p) => (
                <TableRow key={p.side}>
                  <TableCell><SideBadge side={p.side} /></TableCell>
                  <TableCell className="whitespace-nowrap">{p.when}</TableCell>
                  <TableCell className="text-right tabular-nums text-rose-600">
                    {formatNum(p.stop, 1)}
                  </TableCell>
                  <TableCell className="text-right tabular-nums text-emerald-600">
                    {formatNum(p.target, 1)}
                  </TableCell>
                  <TableCell className="whitespace-nowrap text-right tabular-nums">
                    {formatNum(p.risk, 0)} / {formatNum(p.reward, 0)} pts
                    <span className="text-xs text-muted-foreground">
                      {" "}({formatINR(p.risk * book.lot)} / {formatINR(p.reward * book.lot)})
                    </span>
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
      </div>
    );
  }
  if (book.state === "NO_SIGNAL") {
    return <p className="text-sm text-muted-foreground">No close beyond H4/L4 by 14:30.</p>;
  }
  const long = book.side === "LONG";
  // At the levels: H4-H3 against H5-H4 (sell: L3-L4 against L4-L5).
  const plan = long
    ? { risk: lv.h4 - lv.h3, reward: lv.h5 - lv.h4 }
    : { risk: lv.l3 - lv.l4, reward: lv.l4 - lv.l5 };
  const open = book.state === "OPEN";
  return (
    <div className="min-w-0 space-y-3">
      <div className="break-words text-sm">
        <SideBadge side={book.side} /> {book.underlying} — signal {hhmm(book.signal_hhmm)},
        5-min close {formatNum(book.signal_close, 1)}{" "}
        {book.side === "LONG" ? `> H4 ${formatNum(lv.h4, 1)}` : `< L4 ${formatNum(lv.l4, 1)}`}
      </div>
      {(book.state === "MISSED" || book.state === "SKIPPED") && (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 p-2 text-sm">
          Not traded: {book.note || "the runner could not act on it"}.
        </div>
      )}
      {book.entry_fut != null && (
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
          <Field label={`Entry ${hhmm(book.entry_hhmm)}`}>
            {formatNum(book.entry_fut, 1)} fut
            <div className="text-xs text-muted-foreground">
              spot {formatNum(book.entry_index, 1)}
            </div>
          </Field>
          <Field label={`Stop (${book.side === "LONG" ? "H3" : "L3"})`}>
            ≈ <span className="text-rose-600">{formatNum(book.stop_fut, 1)}</span> fut
            <div className="text-xs text-muted-foreground">
              spot {formatNum(book.stop, 1)}
            </div>
          </Field>
          <Field label={`Target (${book.side === "LONG" ? "H5" : "L5"})`}>
            ≈ <span className="text-emerald-600">{formatNum(book.target_fut, 1)}</span> fut
            <div className="text-xs text-muted-foreground">
              spot {formatNum(book.target, 1)}
            </div>
          </Field>
          <Field label="Planned exit">
            {hhmm(book.flat_at)} if neither is hit
          </Field>
          <Field label="Risk / reward planned">
            {formatNum(plan.risk, 1)} / {formatNum(plan.reward, 1)} pts
            <div className="text-xs text-muted-foreground">
              {formatNum(plan.reward / plan.risk, 2)}R if entered exactly at {long ? "H4" : "L4"}
            </div>
          </Field>
          <Field label="Risk / reward from entry">
            {enteredPastStop(book) ? "past stop" : (
              <>
                {formatNum(book.risk_points, 1)} / {formatNum(book.reward_points, 1)} pts
                <div className="text-xs text-muted-foreground">
                  {formatNum(entryR(book), 2)}R · {formatINR((book.risk_points ?? 0) * book.lot)} /{" "}
                  {formatINR((book.reward_points ?? 0) * book.lot)}
                </div>
              </>
            )}
          </Field>
          <Field label={open ? `Open P&L (${hhmm(book.last_hhmm)})` : `Exit ${hhmm(book.exit_hhmm)}`}>
            {!open && (
              <div>
                {formatNum(book.exit_fut, 1)} fut · {book.exit_reason}
              </div>
            )}
            <span className={pnlClass(book.net_inr)}>{formatINR(book.net_inr)}</span>
            <span className="text-xs text-muted-foreground">
              {" "}after costs {formatINR(book.costs_inr)}
            </span>
            <div className="text-xs text-muted-foreground">
              future {formatSigned(book.points)} pts · spot {formatSigned(spotPoints(book))} pts
            </div>
          </Field>
        </div>
      )}
      {book.note && book.state !== "MISSED" && book.state !== "SKIPPED" && (
        <p className="text-xs text-muted-foreground">{book.note}</p>
      )}
    </div>
  );
}

function BookCard({ book }: { book: CamarillaBook }) {
  return (
    <Card>
      <CardHeader className="pb-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <CardTitle className="text-base">
            {book.underlying}{" "}
            <span className="text-sm font-normal text-muted-foreground">
              {book.fut_symbol} · lot {book.lot}
            </span>
          </CardTitle>
          <StateBadge book={book} />
        </div>
      </CardHeader>
      <CardContent className="grid grid-cols-1 gap-4 md:grid-cols-[15rem_minmax(0,1fr)]">
        <LevelLadder book={book} />
        <SignalTicket book={book} />
      </CardContent>
    </Card>
  );
}

/** Distance to the nearer trigger, as a fraction of price; negative = beyond it. */
function toTrigger(b: CamarillaBook): number {
  if (b.last_index == null) return Number.POSITIVE_INFINITY;
  return Math.min(b.levels.h4 - b.last_index, b.last_index - b.levels.l4) / b.last_index;
}

function StockTable({ books }: { books: CamarillaBook[] }) {
  const rank = (b: CamarillaBook) => (b.state === "WAITING" ? 0 : b.state === "NO_SIGNAL" ? 2 : 1);
  const rows = [...books].sort((a, b) => rank(a) - rank(b) || toTrigger(a) - toTrigger(b));
  return (
    <div className="overflow-x-auto rounded-md border border-border">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Stock</TableHead>
            <TableHead className="text-right">Last price</TableHead>
            <TableHead className="text-right">To trigger</TableHead>
            <TableHead className="text-right">Buy above · stop · target</TableHead>
            <TableHead className="text-right">Sell below · stop · target</TableHead>
            <TableHead>Status</TableHead>
            <TableHead className="text-right">Net</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {rows.map((b) => (
            <TableRow key={b.id}>
              <TableCell className="whitespace-nowrap">
                {b.underlying} <span className="text-xs text-muted-foreground">lot {b.lot}</span>
              </TableCell>
              <TableCell className="whitespace-nowrap text-right tabular-nums">
                {formatNum(b.last_index, 1)}
                <span className="text-xs text-muted-foreground"> {hhmm(b.last_hhmm)}</span>
              </TableCell>
              <TableCell className="text-right tabular-nums">
                {b.state === "WAITING" && b.last_index != null
                  ? `${formatNum(toTrigger(b) * 100, 2)}%` : "—"}
              </TableCell>
              <TableCell className="whitespace-nowrap text-right tabular-nums">
                {formatNum(b.levels.h4, 1)} · {formatNum(b.levels.h3, 1)} · {formatNum(b.levels.h5, 1)}
              </TableCell>
              <TableCell className="whitespace-nowrap text-right tabular-nums">
                {formatNum(b.levels.l4, 1)} · {formatNum(b.levels.l3, 1)} · {formatNum(b.levels.l5, 1)}
              </TableCell>
              <TableCell className="whitespace-nowrap"><StateBadge book={b} /></TableCell>
              <TableCell className={cn("whitespace-nowrap text-right", pnlClass(b.net_inr))}>
                {formatINR(b.net_inr)}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </div>
  );
}

function GateTable({ gates, totals }: { gates: CamarillaGate[]; totals: CamarillaGate[] }) {
  const row = (g: CamarillaGate, total: boolean) => (
    <TableRow key={g.underlying} className={cn(total && "bg-muted/40 font-medium")}>
      <TableCell>{g.underlying}</TableCell>
      <TableCell className="text-right tabular-nums">
        {total ? g.trades : `${g.trades} / ${g.min_trades}`}
      </TableCell>
      <TableCell className="text-right tabular-nums">{g.wins}</TableCell>
      <TableCell className="text-right tabular-nums">{g.missed} / {g.skipped}</TableCell>
      <TableCell className={cn("whitespace-nowrap text-right", pnlClass(g.net_inr))}>
        {formatINR(g.net_inr)}
      </TableCell>
      <TableCell className={cn("whitespace-nowrap text-right", pnlClass(g.net_inr_stressed))}>
        {formatINR(g.net_inr_stressed)}
      </TableCell>
      <TableCell>
        {g.verdict && (
          <Badge variant={g.verdict === "PASS" ? "success"
            : g.verdict === "FAIL" ? "destructive" : "outline"}>{g.verdict}</Badge>
        )}
      </TableCell>
    </TableRow>
  );
  return (
    <div className="max-h-[32rem] overflow-auto rounded-md border border-border">
      <Table>
        <TableHeader>
          <TableRow>
            <TableHead>Underlying</TableHead>
            <TableHead className="text-right">Trades</TableHead>
            <TableHead className="text-right">Wins</TableHead>
            <TableHead className="text-right">Missed / skipped</TableHead>
            <TableHead className="text-right">Net after costs</TableHead>
            <TableHead className="text-right">At 1.5× costs</TableHead>
            <TableHead>Gate</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {totals.map((g) => row(g, true))}
          {gates.map((g) => row(g, false))}
        </TableBody>
      </Table>
    </div>
  );
}

function HealthBanner({ data }: { data: CamarillaResponse }) {
  const t = data.today;
  const issues: string[] = [];
  if (data.state_error) issues.push(data.state_error);
  if (data.silent_fail) issues.push("The runner hit its silent-fail limit (quotes kept failing).");
  if (t?.stale) issues.push(`The runner has not written since ${t.updated_at}.`);
  if (t?.halt?.all) issues.push("HALT_ALL is set: the book is frozen.");
  if (t?.halt?.new_entries) issues.push("Entries are halted: new signals are marked missed.");
  const booked = new Set((t?.books ?? []).map((b) => b.underlying));
  for (const p of t?.problems ?? []) {
    issues.push(`${p.underlying}${booked.has(p.underlying) ? "" : " sits out today"}: ${p.error}`);
  }
  if (data.ledger_skipped_lines) {
    issues.push(`${data.ledger_skipped_lines} unreadable ledger line(s) skipped.`);
  }
  if (!issues.length) return null;
  return (
    <div className="space-y-1 rounded-md border border-destructive/40 bg-destructive/5 p-3 text-sm">
      {issues.map((i) => (
        <div key={i} className="flex items-start gap-2">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-destructive" />
          <span>{i}</span>
        </div>
      ))}
    </div>
  );
}

export function CamarillaPage() {
  const { data, isLoading, error } = useQuery({
    queryKey: ["camarilla-paper"],
    queryFn: api.camarillaPaper,
    refetchInterval: POLL_MS,
  });

  const chart = useMemo(
    () => (data?.cumulative ?? []).map((p, i) => ({ n: i + 1, day: p.day, value: p.cumulative_inr })),
    [data],
  );

  if (isLoading) {
    return (
      <div className="space-y-4">
        <Skeleton className="h-8 w-64" />
        <Skeleton className="h-64 w-full" />
      </div>
    );
  }
  if (error || !data) {
    return (
      <div className="rounded-md border border-border bg-card p-6 text-sm text-muted-foreground">
        Could not load the Camarilla paper book.
      </div>
    );
  }

  const today = data.today;
  const todayIds = new Set((today?.books ?? []).map((b) => b.id));
  const history = data.history.filter((b) => !todayIds.has(b.id) || b.state !== "WAITING");
  const isIndex = (b: CamarillaBook) => b.underlying === "NIFTY" || b.underlying === "BANKNIFTY";
  const inTrade = (b: CamarillaBook) => b.state === "OPEN" || b.state === "PENDING";
  const cards = (today?.books ?? []).filter((b) => isIndex(b) || inTrade(b));
  const stocks = (today?.books ?? []).filter((b) => !isIndex(b) && !inTrade(b));

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-end justify-between gap-2">
        <div>
          <h1 className="text-xl font-semibold">Camarilla H4/L4 Breakout — paper</h1>
          <p className="text-sm text-muted-foreground">
            5-minute close beyond H4/L4 → 1 lot front-month future · stop H3/L3 · target
            H5/L5 · flat 15:20 · one trade a day per underlying · BANKNIFTY not entered more
            than 0.2% beyond the trigger · from the entry price, no stock
            below 1.5R and no index below 1R
            · stocks: buys only with today's VWAP rising, and by more in the last 15 minutes
            than in the 15 before; sells only with it falling, and faster; so nothing before 09:50
          </p>
        </div>
        {today && (
          <Badge variant="outline">
            {today.date} · {today.status} · updated {today.updated_at.slice(11, 19)}
          </Badge>
        )}
      </div>

      <div className="flex items-start gap-2 rounded-md border border-amber-500/40 bg-amber-500/5 p-3 text-sm">
        <Info className="mt-0.5 h-4 w-4 shrink-0 text-amber-600" />
        <span>
          Paper only. This strategy failed its backtest (PR #34: 258 trades over 18 months,
          net −5,153 points after costs). A good paper record does not make it eligible for
          live: that needs a passing backtest as well (safety rule 3).
        </span>
      </div>

      <HealthBanner data={data} />

      <section className="space-y-3">
        <h2 className="text-sm font-semibold uppercase tracking-wide text-muted-foreground">
          {today && !today.is_today ? `Last session — ${today.date}` : "Today"}
        </h2>
        {today && !today.is_today && (
          <p className="text-sm text-muted-foreground">
            The runner has not written today's book yet (it starts at 09:05 IST on trading
            days). If it is past 09:15 on a trading day, check the camarilla-paper unit.
          </p>
        )}
        {today?.books.length ? (
          <div className="grid grid-cols-1 gap-4">
            {cards.map((b) => <BookCard key={b.id} book={b} />)}
            {stocks.length > 0 && (
              <div className="space-y-2">
                <h3 className="text-sm font-medium">
                  Stocks not in a trade ({stocks.length}), nearest to a trigger first
                </h3>
                <StockTable books={stocks} />
                <p className="text-xs text-muted-foreground">
                  A waiting stock is priced at each 5-minute close, when its signal is judged.
                </p>
              </div>
            )}
          </div>
        ) : (
          <p className="text-sm text-muted-foreground">
            No book for today yet. The runner starts at 09:05 IST on trading days and writes
            the levels before the open.
          </p>
        )}
      </section>

      <section className="space-y-3">
        <h2 className="text-sm font-semibold uppercase tracking-wide text-muted-foreground">
          Paper gate — 40 trades per underlying, net &gt; 0 after costs and at 1.5× costs
        </h2>
        {data.gates.length ? (
          <>
            <GateTable gates={data.gates} totals={data.totals} />
            <p className="text-xs text-muted-foreground">
              With 50 stocks, many can pass by luck alone, even with no edge. Read the Stocks
              total before any single name.
            </p>
          </>
        ) : (
          <p className="text-sm text-muted-foreground">No finished sessions yet.</p>
        )}
        {chart.length > 0 && (
          <Card>
            <CardHeader className="pb-2">
              <CardTitle className="text-sm">Cumulative paper P&L by trade (all underlyings)</CardTitle>
            </CardHeader>
            <CardContent className="h-56">
              <ResponsiveContainer width="100%" height="100%">
                <AreaChart data={chart}>
                  <CartesianGrid strokeDasharray="3 3" className="stroke-border" />
                  <XAxis dataKey="n" tick={{ fontSize: 11 }} />
                  <YAxis tick={{ fontSize: 11 }} width={70}
                    tickFormatter={(v: number) => formatINR(v)} />
                  <Tooltip formatter={(v: number) => formatINR(v)}
                    labelFormatter={(n: number) => `Trade ${n} · ${chart[n - 1]?.day ?? ""}`} />
                  <Area type="linear" dataKey="value" name="Cumulative"
                    stroke="hsl(var(--primary))" fill="hsl(var(--primary))" fillOpacity={0.15}
                    isAnimationActive={false} />
                </AreaChart>
              </ResponsiveContainer>
            </CardContent>
          </Card>
        )}
      </section>

      <section className="space-y-3">
        <h2 className="text-sm font-semibold uppercase tracking-wide text-muted-foreground">
          All signals
        </h2>
        <p className="text-xs text-muted-foreground">
          MA trend: did MA momentum (34 against 53 five-minute closes, 0.255% buffer) point the
          same way at the signal? Recorded after the close for the review; it does not decide trades.
        </p>
        <div className="overflow-x-auto rounded-md border border-border">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Date</TableHead>
                <TableHead>Underlying</TableHead>
                <TableHead>Side</TableHead>
                <TableHead>Signal (spot)</TableHead>
                <TableHead className="text-right">Entry (fut)</TableHead>
                <TableHead className="text-right">Stop (fut)</TableHead>
                <TableHead className="text-right">Target (fut)</TableHead>
                <TableHead className="text-right">R at entry</TableHead>
                <TableHead>MA trend</TableHead>
                <TableHead>Planned exit</TableHead>
                <TableHead className="text-right">Exit (fut)</TableHead>
                <TableHead>Reason</TableHead>
                <TableHead className="text-right">Net</TableHead>
                <TableHead>Status</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {history.length === 0 && (
                <TableRow>
                  <TableCell colSpan={14} className="text-center text-muted-foreground">
                    No signals recorded yet.
                  </TableCell>
                </TableRow>
              )}
              {history.map((b) => (
                <TableRow key={b.id}>
                  <TableCell className="whitespace-nowrap">{b.day}</TableCell>
                  <TableCell>{b.underlying}</TableCell>
                  <TableCell><SideBadge side={b.side} /></TableCell>
                  <TableCell className="whitespace-nowrap tabular-nums">
                    {b.signal_hhmm != null
                      ? `${hhmm(b.signal_hhmm)} @ ${formatNum(b.signal_close, 1)}` : "—"}
                  </TableCell>
                  <TableCell className="text-right tabular-nums">
                    <FutSpot fut={b.entry_fut} spot={b.entry_index} at={b.entry_hhmm} />
                  </TableCell>
                  <TableCell className="text-right tabular-nums">
                    <FutSpot fut={b.stop_fut} spot={b.stop} />
                  </TableCell>
                  <TableCell className="text-right tabular-nums">
                    <FutSpot fut={b.target_fut} spot={b.target} />
                  </TableCell>
                  <TableCell className="text-right tabular-nums">
                    {enteredPastStop(b) ? "past stop" : formatNum(entryR(b), 2)}
                  </TableCell>
                  <TableCell>{b.ma ?? "—"}</TableCell>
                  <TableCell>{b.entry_fut != null ? hhmm(b.flat_at) : "—"}</TableCell>
                  <TableCell className="text-right tabular-nums">
                    <FutSpot fut={b.exit_fut} spot={b.exit_index} at={b.exit_hhmm} />
                  </TableCell>
                  <TableCell title={b.note}>
                    {b.exit_reason ? `${b.exit_reason}${b.note ? " *" : ""}` : (b.note || "—")}
                    {b.exit_rechecked === false && (
                      <div className="text-xs text-muted-foreground">not rechecked</div>
                    )}
                  </TableCell>
                  <TableCell className={cn("whitespace-nowrap text-right", pnlClass(b.net_inr))}>
                    {formatINR(b.net_inr)}
                  </TableCell>
                  <TableCell><StateBadge book={b} /></TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </div>
        <p className="text-xs text-muted-foreground">
          {data.history_total > data.history.length
            ? `Newest ${data.history.length} of ${data.history_total} rows. ` : ""}
          Days without a signal are not listed. Stop and target act on the spot price (the
          index, or the share price); their futures prices are estimates from the gap to spot at
          the entry. The trade is the future, so P&L follows the future and
          can differ in sign from the spot move. After 15:45 every exit is checked against the
          day's 5-minute highs and lows, and corrected if a stop or target was touched between
          two polls; until then it says "not rechecked". * marks an exit with a note (hover to read it). Net is after brokerage, STT, charges and
          slippage.
        </p>
      </section>
    </div>
  );
}
