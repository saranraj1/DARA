import { FormEvent, useEffect, useState, useCallback } from "react";
import { PageHeader } from "@/components/PageHeader";
import { PanelHeader } from "@/components/PanelHeader";
import { StatusChip, statusTone } from "@/components/StatusChip";
import { strategiesData as seedStrategies, type StrategyRow } from "@/lib/mock";
import { format } from "date-fns";
import { api, isDemoMode, type AdminStrategyItem, type RepoPolicyItem } from "@/lib/api";
import { toast } from "sonner";
import { Line, LineChart, ResponsiveContainer, Tooltip, XAxis, YAxis, CartesianGrid } from "recharts";

function mapStrategy(item: AdminStrategyItem): StrategyRow {
  const status: StrategyRow["status"] =
    item.status === "draft" || item.status === "active" || item.status === "retired" ? item.status : "testing";
  return {
    id: item.id,
    error_class: item.error_class,
    variant_name: item.variant_name,
    status,
    acceptance_rate: item.acceptance_rate,
    total_uses: item.total_uses,
    success_rate: Math.round(item.success_rate),
    generated_by: item.generated_by === "monitor" ? "monitor" : "llm",
    created_at: item.created_at || new Date().toISOString(),
  };
}

interface TrendBucket {
  week: string;
  acceptance_rate: number;
  avg_confidence: number;
  total: number;
}

export default function Strategy() {
  const demo = isDemoMode();
  const [data, setData] = useState<StrategyRow[]>(() => (demo ? seedStrategies : []));
  const [trend, setTrend] = useState<TrendBucket[]>([]);
  const [policies, setPolicies] = useState<RepoPolicyItem[]>([]);
  const [serviceInput, setServiceInput] = useState("");
  const [repoInput, setRepoInput] = useState("");
  const [repairMode, setRepairMode] = useState<"draft_only" | "auto_merge">("draft_only");
  const [savingPolicy, setSavingPolicy] = useState(false);

  const loadAll = useCallback(async () => {
    if (demo) return;
    try {
      const [stratRes, trendRes, polRes] = await Promise.all([
        api.strategies(),
        api.confidenceTrend(8).catch(() => null),
        api.policies().catch(() => null),
      ]);
      setData(Array.isArray(stratRes?.items) ? stratRes.items.map(mapStrategy) : []);
      if (trendRes?.buckets) setTrend(trendRes.buckets);
      if (polRes?.items) setPolicies(polRes.items);
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to load strategy telemetry");
    }
  }, [demo]);

  useEffect(() => {
    void loadAll();
  }, [loadAll]);

  const handleSavePolicy = async (e: FormEvent) => {
    e.preventDefault();
    if (!serviceInput.trim() || !repoInput.trim()) {
      toast.error("Service name and GitHub owner/repo slug are required.");
      return;
    }
    if (demo) {
      toast.info("Demo mode: policy save skipped");
      return;
    }
    setSavingPolicy(true);
    try {
      await api.upsertPolicy(serviceInput.trim(), {
        repo_full_name: repoInput.trim(),
        default_branch: "main",
        language: "python",
        repair_mode: repairMode,
        auto_merge_min_confidence: 0.88,
        require_repro_test: true,
        is_active: true,
      });
      toast.success(`Saved policy for ${serviceInput.trim()} (${repairMode})`);
      setServiceInput("");
      setRepoInput("");
      await loadAll();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to save repo policy");
    } finally {
      setSavingPolicy(false);
    }
  };

  const togglePolicyMode = async (p: RepoPolicyItem) => {
    if (demo) return;
    const nextMode = p.repair_mode === "draft_only" ? "auto_merge" : "draft_only";
    try {
      await api.upsertPolicy(p.service_name, {
        repo_full_name: p.repo_full_name,
        default_branch: p.default_branch,
        language: p.language,
        repair_mode: nextMode,
        test_command: p.test_command ?? null,
        auto_merge_min_confidence: p.auto_merge_min_confidence,
        require_repro_test: p.require_repro_test,
        is_active: p.is_active,
      });
      toast.success(`${p.service_name} repair mode → ${nextMode}`);
      await loadAll();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Failed to update policy");
    }
  };

  const activeByClass = data.filter(s => s.status === "active");

  return (
    <div>
      <PageHeader
        title="strategy & policies"
        crumbs={["strategy"]}
        subtitle="A/B-tested LLM prompt strategies and per-service GitHub repair policies (Draft PR default + policy-gated Auto-Merge)."
        onRefresh={loadAll}
      />

      <div className="p-6 space-y-4 animate-fade-in">
        {/* Active banner */}
        <div className="border border-primary/40 bg-primary/5 relative overflow-hidden">
          <div className="absolute top-0 left-0 right-0 h-px bg-gradient-to-r from-transparent via-primary to-transparent" />
          <div className="px-4 py-3 flex items-center gap-3 border-b border-primary/20">
            <span className="text-primary blink">●</span>
            <span className="font-mono text-sm font-semibold text-primary">active strategies — live</span>
            <span className="label-mono ml-auto">{activeByClass.length} in production</span>
          </div>
          {activeByClass.length === 0 ? (
            <div className="p-4 font-mono text-xs text-muted-foreground">// no active strategies evaluated yet</div>
          ) : (
            <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 divide-x divide-primary/20">
              {activeByClass.map(s => (
                <div key={s.id} className="p-4">
                  <div className="label-mono">{s.error_class}</div>
                  <div className="font-mono text-sm text-foreground mt-1">{s.variant_name}</div>
                  <div className="mt-2 flex items-baseline gap-2">
                    <span className="font-mono text-2xl font-bold text-signal-ok tabular-nums">{s.acceptance_rate}%</span>
                    <span className="label-mono">acceptance · {s.total_uses} uses</span>
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>

        {/* Confidence & acceptance weekly trend */}
        {trend.length > 0 && (
          <div className="border border-border bg-surface-1">
            <PanelHeader title="acceptance vs confidence trend" subtitle="last 8 weeks" />
            <div className="p-3 h-[200px]">
              <ResponsiveContainer width="100%" height="100%">
                <LineChart data={trend} margin={{ top: 8, right: 12, bottom: 0, left: -16 }}>
                  <CartesianGrid stroke="hsl(var(--border))" strokeDasharray="2 4" vertical={false} />
                  <XAxis dataKey="week" stroke="hsl(var(--muted-foreground))" fontSize={10} fontFamily="JetBrains Mono" />
                  <YAxis stroke="hsl(var(--muted-foreground))" fontSize={10} fontFamily="JetBrains Mono" />
                  <Tooltip contentStyle={{ background: "hsl(var(--surface-2))", border: "1px solid hsl(var(--border))", fontFamily: "JetBrains Mono", fontSize: 11 }} />
                  <Line type="monotone" dataKey="acceptance_rate" name="acceptance %" stroke="hsl(var(--signal-ok))" strokeWidth={1.5} dot={false} />
                  <Line type="monotone" dataKey="avg_confidence" name="confidence %" stroke="hsl(var(--primary))" strokeWidth={1.5} dot={false} />
                </LineChart>
              </ResponsiveContainer>
            </div>
          </div>
        )}

        {/* Strategy variants table */}
        <div className="border border-border bg-surface-1">
          <PanelHeader title="all variants" subtitle="draft · testing · active · retired" />
          <div className="overflow-x-auto">
            <table className="w-full text-[12px] font-mono">
              <thead>
                <tr className="border-b border-border bg-surface-2">
                  {["error class", "variant", "status", "acceptance", "uses", "avg confidence", "by", "created"].map(h =>
                    <th key={h} className="px-4 py-2 text-left label-mono font-normal">{h}</th>)}
                </tr>
              </thead>
              <tbody>
                {data.length === 0 ? (
                  <tr><td colSpan={8} className="px-4 py-8 text-center text-muted-foreground">// no strategy executions recorded yet</td></tr>
                ) : (
                  data.map(s => (
                    <tr key={s.id} className="border-b border-border/50 hover:bg-surface-2 transition-colors">
                      <td className="px-4 py-2 text-signal-info">{s.error_class}</td>
                      <td className="px-4 py-2 text-foreground">{s.variant_name}</td>
                      <td className="px-4 py-2"><StatusChip tone={statusTone(s.status)}>{s.status}</StatusChip></td>
                      <td className="px-4 py-2 tabular-nums text-foreground">{s.acceptance_rate}%</td>
                      <td className="px-4 py-2 tabular-nums text-muted-foreground">{s.total_uses}</td>
                      <td className="px-4 py-2 w-48">
                        <div className="flex items-center gap-2">
                          <div className="flex-1 h-1 bg-surface-3"><div className="h-full bg-primary" style={{ width: `${s.success_rate}%` }} /></div>
                          <span className="tabular-nums text-[11px] w-8">{s.success_rate}%</span>
                        </div>
                      </td>
                      <td className="px-4 py-2">
                        <span className={`text-[10px] uppercase tracking-wider px-1.5 py-0.5 border ${s.generated_by === "llm" ? "border-signal-violet/40 text-signal-violet" : "border-signal-info/40 text-signal-info"}`}>{s.generated_by}</span>
                      </td>
                      <td className="px-4 py-2 text-muted-foreground tabular-nums">
                        {s.created_at ? format(new Date(s.created_at), "yyyy-MM-dd") : "—"}
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>

        {/* Multi-repo repair policies */}
        <div className="border border-border bg-surface-1">
          <PanelHeader title="repo repair policies" subtitle="draft_only (default) vs policy-gated auto_merge" />
          <form onSubmit={(e) => void handleSavePolicy(e)} className="p-3 border-b border-border grid grid-cols-1 md:grid-cols-4 gap-3 font-mono text-xs">
            <input
              value={serviceInput}
              onChange={(e) => setServiceInput(e.target.value)}
              placeholder="service name (e.g. payment-svc)"
              className="bg-surface-2 border border-border px-2.5 py-1.5 focus:outline-none focus:border-primary"
            />
            <input
              value={repoInput}
              onChange={(e) => setRepoInput(e.target.value)}
              placeholder="owner/repo (e.g. acme/payments)"
              className="bg-surface-2 border border-border px-2.5 py-1.5 focus:outline-none focus:border-primary"
            />
            <select
              value={repairMode}
              onChange={(e) => setRepairMode(e.target.value as "draft_only" | "auto_merge")}
              className="bg-surface-2 border border-border px-2.5 py-1.5 focus:outline-none focus:border-primary"
            >
              <option value="draft_only">draft_only (safe default)</option>
              <option value="auto_merge">auto_merge (repro + low blast)</option>
            </select>
            <button
              type="submit"
              disabled={savingPolicy}
              className="border border-primary/50 text-primary hover:bg-primary/10 px-3 py-1.5 uppercase tracking-wider text-[11px] disabled:opacity-40"
            >
              {savingPolicy ? "saving..." : "+ save policy"}
            </button>
          </form>
          <div className="overflow-x-auto">
            <table className="w-full text-[12px] font-mono">
              <thead>
                <tr className="border-b border-border bg-surface-2">
                  {["service", "github repo", "branch", "repair mode", "min conf", "repro required", "action"].map(h =>
                    <th key={h} className="px-4 py-2 text-left label-mono font-normal">{h}</th>)}
                </tr>
              </thead>
              <tbody>
                {policies.length === 0 ? (
                  <tr><td colSpan={7} className="px-4 py-6 text-center text-muted-foreground">// all services default to draft_only PR mode</td></tr>
                ) : (
                  policies.map(p => (
                    <tr key={p.service_name} className="border-b border-border/50 hover:bg-surface-2">
                      <td className="px-4 py-2 text-foreground">{p.service_name}</td>
                      <td className="px-4 py-2 text-signal-info">{p.repo_full_name}</td>
                      <td className="px-4 py-2 text-muted-foreground">{p.default_branch}</td>
                      <td className="px-4 py-2">
                        <StatusChip tone={p.repair_mode === "auto_merge" ? "warn" : "ok"}>{p.repair_mode}</StatusChip>
                      </td>
                      <td className="px-4 py-2 tabular-nums">{Math.round(p.auto_merge_min_confidence * 100)}%</td>
                      <td className="px-4 py-2">{p.require_repro_test ? "yes" : "no"}</td>
                      <td className="px-4 py-2">
                        <button
                          type="button"
                          onClick={() => void togglePolicyMode(p)}
                          className="text-[10px] uppercase tracking-wider text-primary hover:underline"
                        >
                          switch to {p.repair_mode === "draft_only" ? "auto_merge" : "draft_only"}
                        </button>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>
      </div>
    </div>
  );
}
