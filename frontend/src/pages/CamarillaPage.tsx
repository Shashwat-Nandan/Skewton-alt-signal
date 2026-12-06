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
    rows.push({ label: "LTP", value: book.last_index, role: `index ${hhmm(book.last_hhmm)}`,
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
  const lot = book.lot;
  const riskInr = book.risk_points != null ? book.risk_points * lot : null;
  const rewardInr = book.reward_points != null ? book.reward_points * lot : null;
  const rr = book.risk_points && book.reward_points != null
    ? book.reward_points / book.risk_points : null;
  const open = book.state === "OPEN";
  return (
    <div className="min-w-0 space-y-3">
      <div className="break-words text-sm">
        <SideBadge side={book.side} /> {book.underlying} — signal {hhmm(book.signal_hhmm)},
        5-min close {formatNum(book.signal_close, 1)}{" "}
        {book.side === "LONG" ? `> H4 ${formatNum(lv.h4, 1)}` : `< L4 ${formatNum(lv.l4, 1)}`}
      </div>
      {book.state === "MISSED" && (
        <div className="rounded-md border border-destructive/40 bg-destructive/5 p-2 text-sm">
          Not traded: {book.note || "the runner could not act on it"}.
        </div>
      )}
      {book.entry_fut != null && (
        <div className="grid grid-cols-2 gap-3 sm:grid-cols-3">
          <Field label={`Entry ${hhmm(book.entry_hhmm)}`}>
            {formatNum(book.entry_fut, 1)} fut
            <div className="text-xs text-muted-foreground">
              index {formatNum(book.entry_index, 1)}
            </div>
          </Field>
          <Field label={`Stop (${book.side === "LONG" ? "H3" : "L3"})`}>
            <span className="text-rose-600">{formatNum(book.stop, 1)}</span> index
            <div className="text-xs text-muted-foreground">
              ≈ {formatNum(book.stop_fut, 1)} fut
            </div>
          </Field>
          <Field label={`Target (${book.side === "LONG" ? "H5" : "L5"})`}>
            <span className="text-emerald-600">{formatNum(book.target, 1)}</span> index
            <div className="text-xs text-muted-foreground">
              ≈ {formatNum(book.target_fut, 1)} fut
            </div>
          </Field>
          <Field label="Planned exit">
            {hhmm(book.flat_at)} if neither is hit
          </Field>
          <Field label="Risk / reward">
            {formatNum(book.risk_points, 0)} / {formatNum(book.reward_points, 0)} pts
            <div className="text-xs text-muted-foreground">
              {formatINR(riskInr)} / {formatINR(rewardInr)}
              {rr != null ? ` · ${formatNum(rr, 2)}R` : ""}
            </div>
          </Field>
          <Field label={open ? `Open P&L (${hhmm(book.last_hhmm)})` : `Exit ${hhmm(book.exit_hhmm)}`}>
            {!open && (
              <div>
                {formatNum(book.exit_fut, 1)} fut · {book.exit_reason}
              </div>
            )}
            <span className={pnlClass(book.net_inr)}>{formatINR(book.net_inr)}</span>
            <span className="text-xs text-muted-foreground">
              {" "}({formatNum(book.points, 1)} pts, costs {formatINR(book.costs_inr)})
            </span>
          </Field>
        </div>
      )}
      {book.note && book.state !== "MISSED" && (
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

function GateCard({ gate }: { gate: CamarillaGate }) {
  const pct = Math.min(100, (gate.trades / gate.min_trades) * 100);
  return (
    <Card>
      <CardContent className="space-y-2 pt-5 text-sm">
        <div className="flex items-center justify-between">
          <span className="font-semibold">{gate.underlying}</span>
          <Badge variant={gate.verdict === "PASS" ? "success"
            : gate.verdict === "FAIL" ? "destructive" : "outline"}>
            {gate.verdict}
          </Badge>
        </div>
        <div>
          <div className="flex justify-between text-xs text-muted-foreground">
            <span>{gate.trades} of {gate.min_trades} trades</span>
            <span>{gate.wins} wins · {gate.missed} missed</span>
          </div>
          <div className="mt-1 h-1.5 rounded bg-muted">
            <div className="h-1.5 rounded bg-primary" style={{ width: `${pct}%` }} />
          </div>
        </div>
        <div className="flex justify-between">
          <span className="text-muted-foreground">Net after costs</span>
          <span className={pnlClass(gate.net_inr)}>{formatINR(gate.net_inr)}</span>
        </div>
        <div className="flex justify-between">
          <span className="text-muted-foreground">At 1.5× costs</span>
          <span className={pnlClass(gate.net_inr_stressed)}>{formatINR(gate.net_inr_stressed)}</span>
        </div>
      </CardContent>
    </Card>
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
  for (const p of t?.problems ?? []) issues.push(`${p.underlying} sits out today: ${p.error}`);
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

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-end justify-between gap-2">
        <div>
          <h1 className="text-xl font-semibold">Camarilla H4/L4 Breakout — paper</h1>
          <p className="text-sm text-muted-foreground">
            5-minute close beyond H4/L4 → 1 lot front-month future · stop H3/L3 · target
            H5/L5 · flat 15:20 · one trade a day per underlying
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
            The runner has not written today's book yet (it starts at 09:13 IST on trading
            days). If it is past 09:15 on a trading day, check the camarilla-paper unit.
          </p>
        )}
        {today?.books.length ? (
          <div className="grid grid-cols-1 gap-4">
            {today.books.map((b) => <BookCard key={b.id} book={b} />)}
          </div>
        ) : (
          <p className="text-sm text-muted-foreground">
            No book for today yet. The runner starts at 09:13 IST on trading days and writes
            the levels before the open.
          </p>
        )}
      </section>

      <section className="space-y-3">
        <h2 className="text-sm font-semibold uppercase tracking-wide text-muted-foreground">
          Paper gate — 40 trades per underlying, net &gt; 0 after costs and at 1.5× costs
        </h2>
        {data.gates.length ? (
          <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
            {data.gates.map((g) => <GateCard key={g.underlying} gate={g} />)}
          </div>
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
        <div className="overflow-x-auto rounded-md border border-border">
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Date</TableHead>
                <TableHead>Underlying</TableHead>
                <TableHead>Side</TableHead>
                <TableHead>Signal</TableHead>
                <TableHead className="text-right">Entry (fut)</TableHead>
                <TableHead className="text-right">Stop</TableHead>
                <TableHead className="text-right">Target</TableHead>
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
                  <TableCell colSpan={12} className="text-center text-muted-foreground">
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
                    {b.entry_fut != null ? `${formatNum(b.entry_fut, 1)} (${hhmm(b.entry_hhmm)})` : "—"}
                  </TableCell>
                  <TableCell className="text-right tabular-nums">{formatNum(b.stop, 1)}</TableCell>
                  <TableCell className="text-right tabular-nums">{formatNum(b.target, 1)}</TableCell>
                  <TableCell>{b.entry_fut != null ? hhmm(b.flat_at) : "—"}</TableCell>
                  <TableCell className="text-right tabular-nums">
                    {b.exit_fut != null ? `${formatNum(b.exit_fut, 1)} (${hhmm(b.exit_hhmm)})` : "—"}
                  </TableCell>
                  <TableCell>{b.exit_reason ?? (b.state === "MISSED" ? b.note : "—")}</TableCell>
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
          Stop and target are index levels (the rules read the index); the trade is the future,
          so its fills include the futures basis. Net is after brokerage, STT, charges and
          slippage.
        </p>
      </section>
    </div>
  );
}
