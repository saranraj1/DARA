import { useEffect, useState, useCallback } from "react";
import { PageHeader } from "@/components/PageHeader";
import { PanelHeader } from "@/components/PanelHeader";
import { StatusChip, statusTone } from "@/components/StatusChip";
import { patterns as seedPatterns, type PatternRow } from "@/lib/mock";
import { rel } from "@/lib/format";
import { Sparkles } from "lucide-react";
import { api, isDemoMode, type AdminPatternItem } from "@/lib/api";
import { toast } from "sonner";

function mapPattern(raw: AdminPatternItem): PatternRow {
  const sr = raw.success_rate ?? 0;
  return {
    id: raw.id,
    name: `${raw.error_class} Matcher (${raw.language || "Python"})`,
    error_class: raw.error_class,
    description: `Auto-generated template matching similar ${raw.error_class} errors.`,
    match_count: raw.times_used ?? 0,
    success_rate: sr <= 1.0 ? Math.round(sr * 100) : Math.round(sr),
    threshold: 75,
    last_matched: raw.last_used_at || new Date().toISOString(),
    status: "active",
  };
}

export default function Patterns() {
  const demo = isDemoMode();
  const [data, setData] = useState<PatternRow[]>(() => (demo ? seedPatterns : []));
  const [candidates, setCandidates] = useState(0);
  const [promoting, setPromoting] = useState(false);
  const [loadError, setLoadError] = useState<string | null>(null);

  const loadPatterns = useCallback(async () => {
    if (demo) return;
    try {
      const [res, statsRes] = await Promise.all([
        api.patterns(),
        api.patternStats().catch(() => null),
      ]);
      setLoadError(null);
      if (res && Array.isArray(res.items)) {
        setData(res.items.map(mapPattern));
      } else {
        setData([]);
      }
      if (statsRes) {
        setCandidates(statsRes.promotion_candidates ?? 0);
      }
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : "Failed to fetch pattern library");
    }
  }, [demo]);

  useEffect(() => {
    void loadPatterns();
  }, [loadPatterns]);

  const handleAutoPromote = async () => {
    if (demo) {
      toast.info("Demo mode: auto-promote simulated locally");
      return;
    }
    setPromoting(true);
    try {
      const res = await api.patternsPromote(false);
      toast.success(`Promoted ${res.promoted_count} eligible pattern(s)`);
      await loadPatterns();
    } catch (err) {
      toast.error(err instanceof Error ? err.message : "Auto-promote failed");
    } finally {
      setPromoting(false);
    }
  };

  return (
    <div>
      <PageHeader
        title="pattern library"
        crumbs={["patterns"]}
        subtitle="Recurring error signatures DARA has learned from accepted fixes. Each pattern represents a solved class of problems."
        onRefresh={loadPatterns}
      />

      <div className="p-6 space-y-4 animate-fade-in">
        {loadError && !demo && (
          <div className="border border-signal-err/50 bg-signal-err/10 text-signal-err px-4 py-2 font-mono text-xs flex items-center justify-between">
            <span>// pattern load error: {loadError}</span>
            <button type="button" onClick={() => void loadPatterns()} className="underline">retry</button>
          </div>
        )}

        <div className="border border-border bg-surface-1">
          <PanelHeader
            title="promotion gate"
            subtitle={`${candidates} inactive candidate(s) ready (≥3 uses & ≥75% success)`}
            right={
              <button
                type="button"
                disabled={promoting || (!demo && candidates === 0)}
                onClick={() => void handleAutoPromote()}
                className="flex items-center gap-1.5 px-3 py-1.5 border border-primary/50 text-primary hover:bg-primary/10 font-mono text-[11px] uppercase tracking-wider disabled:opacity-40"
              >
                <Sparkles className="w-3.5 h-3.5" />
                {promoting ? "promoting..." : `auto-promote (${candidates})`}
              </button>
            }
          />
        </div>

        {data.length === 0 ? (
          <div className="border border-dashed border-border bg-surface-1 p-12 text-center">
            <div className="label-mono mb-2">// empty state</div>
            <p className="text-muted-foreground text-sm">Patterns are auto-created after fixes are accepted. Approve a fix in the HITL queue to seed the library.</p>
          </div>
        ) : (
          <div className="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3">
            {data.map(p => (
              <article key={p.id} className="relative bg-surface-1 border border-border p-4 hover:border-primary/40 transition-colors group">
                <div className="absolute top-0 left-0 w-2 h-2 border-t border-l border-primary/60" />
                <div className="flex items-start justify-between gap-2 mb-2">
                  <div>
                    <div className="label-mono mb-1">{p.error_class}</div>
                    <h3 className="font-mono text-sm font-semibold text-foreground leading-snug">{p.name}</h3>
                  </div>
                  <StatusChip tone={statusTone(p.status)}>{p.status}</StatusChip>
                </div>
                <p className="text-[12px] text-muted-foreground leading-relaxed mb-4">{p.description}</p>

                <dl className="grid grid-cols-2 gap-x-4 gap-y-2 font-mono text-[11px] border-t border-border pt-3">
                  <div>
                    <dt className="label-mono">matches</dt>
                    <dd className="tabular-nums text-foreground text-base">{p.match_count}</dd>
                  </div>
                  <div>
                    <dt className="label-mono">success rate</dt>
                    <dd className="flex items-center gap-2 mt-0.5">
                      <div className="flex-1 h-1 bg-surface-3"><div className="h-full bg-signal-ok" style={{ width: `${p.success_rate}%` }} /></div>
                      <span className="tabular-nums text-foreground">{p.success_rate}%</span>
                    </dd>
                  </div>
                  <div>
                    <dt className="label-mono">threshold</dt>
                    <dd className="tabular-nums text-foreground">≥ {p.threshold}</dd>
                  </div>
                  <div>
                    <dt className="label-mono">last match</dt>
                    <dd className="text-foreground">{rel(p.last_matched)}</dd>
                  </div>
                </dl>
              </article>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}
