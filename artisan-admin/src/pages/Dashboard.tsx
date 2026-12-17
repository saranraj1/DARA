import { useState, useEffect, useCallback } from "react";
import { Link } from "react-router-dom";
import { PageHeader } from "@/components/PageHeader";
import { KpiCard } from "@/components/KpiCard";
import { PanelHeader } from "@/components/PanelHeader";
import { StatusChip, statusTone } from "@/components/StatusChip";
import { dashboardStats, throughputSeries, errorsByClass, errors as errorRows, type ErrorRow } from "@/lib/mock";
import { api, isDemoMode, type AdminErrorItem } from "@/lib/api";
import { rel } from "@/lib/format";
import { Area, AreaChart, Bar, BarChart, ResponsiveContainer, Tooltip, XAxis, YAxis, CartesianGrid } from "recharts";

const chartTooltipStyle = {
  contentStyle: {
    background: "hsl(var(--surface-2))",
    border: "1px solid hsl(var(--border))",
    borderRadius: 0,
    fontFamily: "JetBrains Mono, monospace",
    fontSize: 11,
  },
  labelStyle: {
    color: "hsl(var(--muted-foreground))",
    fontSize: 10,
    textTransform: "uppercase" as const,
    letterSpacing: "0.1em",
  },
};

interface DashboardKpis {
  total: number;
  fixed: number;
  pending: number;
  escalated: number;
  avgConf: number;
  apiHealth: number;
}

interface ThroughputBucket {
  label: string;
  ingested: number;
  fixed: number;
}

interface ClassCount {
  class: string;
  count: number;
}

function mapAdminError(e: AdminErrorItem): ErrorRow {
  const sev = e.severity === "critical" || e.severity === "high" || e.severity === "low" ? e.severity : "medium";
  const validStatuses = new Set([
    "pending",
    "analyzing",
    "fixing",
    "validating",
    "fixed",
    "failed",
    "escalated",
    "ignored",
  ]);
  const st: ErrorRow["status"] = validStatuses.has(e.status)
    ? (e.status as ErrorRow["status"])
    : "pending";
  return {
    id: e.id,
    error_class: e.error_class,
    message: e.message,
    stack: e.stack_trace || "",
    service: e.service || "unknown-service",
    repo: e.service || "unknown",
    commit: e.commit_sha || "HEAD",
    pipeline_run_id: "-",
    github_run_url: "#",
    severity: sev,
    status: st,
    created_at: e.created_at,
  };
}

export default function Dashboard() {
  const demo = isDemoMode();
  const [stats, setStats] = useState<DashboardKpis>(() =>
    demo
      ? dashboardStats()
      : { total: 0, fixed: 0, pending: 0, escalated: 0, avgConf: 0, apiHealth: 100 },
  );
  const [series, setSeries] = useState<ThroughputBucket[]>(() => (demo ? throughputSeries() : []));
  const [byClass, setByClass] = useState<ClassCount[]>(() => (demo ? errorsByClass() : []));
  const [recent, setRecent] = useState<ErrorRow[]>(() =>
    demo
      ? [...errorRows].sort((a, b) => +new Date(b.created_at) - +new Date(a.created_at)).slice(0, 5)
      : [],
  );
  const [loadError, setLoadError] = useState<string | null>(null);

  const loadData = useCallback(async () => {
    if (demo) return;
    try {
      const [rawStats, rawThroughput, rawByClass, rawErrors, rawHealth] = await Promise.all([
        api.stats(),
        api.throughput().catch(() => null),
        api.errorsByClass().catch(() => null),
        api.errors({ page: 1, page_size: 5 }).catch(() => null),
        api.health().catch(() => null),
      ]);

      setLoadError(null);
      if (rawStats) {
        setStats({
          total: rawStats.total_errors ?? 0,
          fixed: rawStats.fixed ?? 0,
          pending: rawStats.pending ?? 0,
          escalated: rawStats.escalated ?? 0,
          avgConf: Math.round((rawStats.avg_confidence ?? 0) * 100),
          apiHealth: rawHealth?.status === "ok" ? 100 : 80,
        });
      }
      if (rawThroughput?.buckets) {
        setSeries(rawThroughput.buckets);
      }
      if (rawByClass?.items) {
        setByClass(rawByClass.items.map((i) => ({ class: i.class, count: i.count })));
      }
      if (rawErrors?.items) {
        setRecent(rawErrors.items.map(mapAdminError));
      }
    } catch (e) {
      const msg = e instanceof Error ? e.message : "Failed to fetch dashboard telemetry";
      setLoadError(msg);
      setStats((prev) => ({ ...prev, apiHealth: 0 }));
    }
  }, [demo]);

  useEffect(() => {
    void loadData();
    if (demo) return;
    const timer = setInterval(() => void loadData(), 30000);
    const unsub = api.subscribeEvents(() => {
      void loadData();
    });
    return () => {
      clearInterval(timer);
      unsub();
    };
  }, [demo, loadData]);

  const resolutionPct = stats.total > 0 ? Math.round((stats.fixed / stats.total) * 100) : 0;

  return (
    <div>
      <PageHeader
        title="dashboard"
        crumbs={["dashboard"]}
        subtitle="High-level summary of the autonomous debugging pipeline. KPI counters refresh via SSE & 30s polling."
        onRefresh={loadData}
      />

      <div className="p-6 space-y-6 animate-fade-in">
        {loadError && (
          <div className="border border-signal-err/50 bg-signal-err/10 text-signal-err px-4 py-2 font-mono text-xs flex items-center justify-between">
            <span>// backend unreachable: {loadError}</span>
            <button type="button" onClick={() => void loadData()} className="underline hover:text-foreground">
              retry
            </button>
          </div>
        )}

        {/* KPIs */}
        <div className="grid grid-cols-2 md:grid-cols-3 lg:grid-cols-6 gap-3">
          <KpiCard label="// total errors" value={stats.total} hint="ingested · all-time" />
          <KpiCard label="// fixed" value={stats.fixed} hint={`${resolutionPct}% resolution`} tone="ok" />
          <KpiCard label="// pending" value={stats.pending} hint="awaiting hitl review" tone="warn" />
          <KpiCard label="// escalated" value={stats.escalated} hint="no fix found" tone="err" />
          <KpiCard label="// avg confidence" value={`${stats.avgConf}%`} hint="across active fixes" tone="info" />
          <KpiCard
            label="// api health"
            value={
              <div className="flex items-center gap-2">
                <span className={stats.apiHealth >= 80 ? "text-signal-ok" : "text-signal-err"}>{stats.apiHealth}</span>
                <span className="text-base text-muted-foreground">/100</span>
              </div>
            }
            hint={stats.apiHealth >= 80 ? "all probes green" : "probe degraded"}
            tone={stats.apiHealth >= 80 ? "ok" : "err"}
            spark={
              <div className="flex gap-0.5">
                {[5, 7, 6, 8, 7, 9, 8, 9].map((h, i) => (
                  <div key={i} className="w-0.5 bg-signal-ok/70" style={{ height: h * 2 }} />
                ))}
              </div>
            }
          />
        </div>

        {/* Charts row */}
        <div className="grid grid-cols-1 lg:grid-cols-3 gap-3">
          <div className="lg:col-span-2 border border-border bg-surface-1">
            <PanelHeader title="pipeline throughput" subtitle="last 60min · 5min buckets" right={<span className="label-mono">errors → fixes</span>} />
            <div className="p-3 h-[260px]">
              {series.length === 0 ? (
                <div className="h-full grid place-items-center font-mono text-xs text-muted-foreground">
                  // no throughput buckets recorded yet
                </div>
              ) : (
                <ResponsiveContainer width="100%" height="100%">
                  <AreaChart data={series} margin={{ top: 10, right: 8, bottom: 0, left: -20 }}>
                    <defs>
                      <linearGradient id="gIng" x1="0" y1="0" x2="0" y2="1">
                        <stop offset="0%" stopColor="hsl(var(--signal-err))" stopOpacity={0.45} />
                        <stop offset="100%" stopColor="hsl(var(--signal-err))" stopOpacity={0} />
                      </linearGradient>
                      <linearGradient id="gFix" x1="0" y1="0" x2="0" y2="1">
                        <stop offset="0%" stopColor="hsl(var(--signal-ok))" stopOpacity={0.4} />
                        <stop offset="100%" stopColor="hsl(var(--signal-ok))" stopOpacity={0} />
                      </linearGradient>
                    </defs>
                    <CartesianGrid stroke="hsl(var(--border))" strokeDasharray="2 4" vertical={false} />
                    <XAxis dataKey="label" stroke="hsl(var(--muted-foreground))" fontSize={10} tickLine={false} axisLine={false} fontFamily="JetBrains Mono" />
                    <YAxis stroke="hsl(var(--muted-foreground))" fontSize={10} tickLine={false} axisLine={false} fontFamily="JetBrains Mono" />
                    <Tooltip {...chartTooltipStyle} cursor={{ stroke: "hsl(var(--primary))", strokeDasharray: "2 2" }} />
                    <Area type="monotone" dataKey="ingested" stroke="hsl(var(--signal-err))" strokeWidth={1.5} fill="url(#gIng)" />
                    <Area type="monotone" dataKey="fixed" stroke="hsl(var(--signal-ok))" strokeWidth={1.5} fill="url(#gFix)" />
                  </AreaChart>
                </ResponsiveContainer>
              )}
            </div>
          </div>

          <div className="border border-border bg-surface-1">
            <PanelHeader title="errors by class" subtitle="distribution" />
            <div className="p-3 h-[260px]">
              {byClass.length === 0 ? (
                <div className="h-full grid place-items-center font-mono text-xs text-muted-foreground">
                  // no classified errors yet
                </div>
              ) : (
                <ResponsiveContainer width="100%" height="100%">
                  <BarChart data={byClass} layout="vertical" margin={{ top: 4, right: 12, bottom: 0, left: 8 }}>
                    <CartesianGrid stroke="hsl(var(--border))" strokeDasharray="2 4" horizontal={false} />
                    <XAxis type="number" stroke="hsl(var(--muted-foreground))" fontSize={10} tickLine={false} axisLine={false} fontFamily="JetBrains Mono" />
                    <YAxis type="category" dataKey="class" stroke="hsl(var(--muted-foreground))" fontSize={10} tickLine={false} axisLine={false} width={120} fontFamily="JetBrains Mono" />
                    <Tooltip {...chartTooltipStyle} cursor={{ fill: "hsl(var(--primary) / 0.08)" }} />
                    <Bar dataKey="count" fill="hsl(var(--primary))" radius={0} />
                  </BarChart>
                </ResponsiveContainer>
              )}
            </div>
          </div>
        </div>

        {/* Recent outcomes */}
        <div className="border border-border bg-surface-1">
          <PanelHeader
            title="recent outcomes"
            subtitle="last 5 pipeline runs"
            right={<Link className="label-mono hover:text-primary" to={demo ? "/errors?demo=true" : "/errors"}>view all →</Link>}
          />
          <div className="divide-y divide-border">
            {recent.length === 0 ? (
              <div className="px-4 py-8 text-center font-mono text-xs text-muted-foreground">
                // no pipeline errors ingested yet. Send an event to POST /api/v1/errors/ingest to start.
              </div>
            ) : (
              recent.map((e) => (
                <div key={e.id} className="grid grid-cols-12 items-center gap-4 px-4 py-3 hover:bg-surface-2 transition-colors">
                  <div className="col-span-1 label-mono">{rel(e.created_at)}</div>
                  <div className="col-span-2 font-mono text-[11px] text-signal-info">{e.error_class}</div>
                  <div className="col-span-5 text-xs text-foreground/90 truncate">{e.message}</div>
                  <div className="col-span-2 font-mono text-[11px] text-muted-foreground">{e.service}</div>
                  <div className="col-span-2 flex justify-end">
                    <StatusChip tone={statusTone(e.status)}>{e.status}</StatusChip>
                  </div>
                </div>
              ))
            )}
          </div>
        </div>
      </div>
    </div>
  );
}
