import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { PageHeader } from "@/components/PageHeader";
import { PanelHeader } from "@/components/PanelHeader";
import { StatusChip, statusTone } from "@/components/StatusChip";
import { fixes as seedFixes, makeLiveFix, type FixRow } from "@/lib/mock";
import { rel, ts, short } from "@/lib/format";
import { Sheet, SheetContent, SheetDescription, SheetTitle } from "@/components/ui/sheet";
import { Check, ExternalLink, X } from "lucide-react";
import { toast } from "sonner";
import { useLiveTail } from "@/hooks/useLiveTail";
import { LiveTailToggle } from "@/components/LiveTailToggle";
import { TailRateSpark } from "@/components/TailRateSpark";
import { usePersistedBool } from "@/hooks/usePersistedBool";
import { beepCritical } from "@/lib/sound";
import { api, isDemoMode, type AdminFixItem } from "@/lib/api";
import { VerificationTelemetryPanel } from "@/components/VerificationTelemetryDrawer";

const OUTCOMES = ["all", "pending", "accepted", "rejected", "auto_merged"];
const SSE_FIX_EVENTS = ["fix.new", "fix.approved", "fix.rejected", "fix.auto_merged"];

function mapBackendFix(raw: AdminFixItem): FixRow {
  let validation: FixRow["validation"] = "pending";
  if (raw.validation_pass === true) validation = "pass";
  if (raw.validation_pass === false) validation = "fail";

  const outcome: FixRow["outcome"] =
    raw.outcome === "accepted" || raw.outcome === "rejected" || raw.outcome === "auto_merged"
      ? raw.outcome
      : "pending";

  return {
    id: raw.id,
    error_id: raw.error_id,
    error_class: raw.error_class || "unknown_class",
    strategy: raw.strategy || "llm_single_file",
    confidence: raw.confidence != null ? Math.round(raw.confidence * 100) : 50,
    validation,
    outcome,
    pr_url: raw.pr_url || undefined,
    files_changed: raw.files_changed || [],
    diff: raw.patch_content || raw.patch_preview || "",
    explanation: raw.fix_explanation || raw.reviewer_notes || "Generated fix awaiting review.",
    validation_output: raw.test_results ? JSON.stringify(raw.test_results, null, 2) : "No validation logs available.",
    created_at: raw.created_at,
    sandbox_used_docker: raw.sandbox_used_docker,
    repro_verified: raw.repro_verified,
    sandbox_iterations: raw.sandbox_iterations,
    guard_findings: raw.guard_findings,
    stage_durations: raw.stage_durations,
  };
}

export default function Fixes() {
  const demo = isDemoMode();
  const [outcome, setOutcome] = useState("all");
  const [open, setOpen] = useState<FixRow | null>(null);
  const [rejectModalFixId, setRejectModalFixId] = useState<string | null>(null);
  const [rejectReason, setRejectReason] = useState("");
  const [submittingId, setSubmittingId] = useState<string | null>(null);

  const [soundOn, setSoundOn] = usePersistedBool("dara.tail.fixes.sound", false);
  const soundOnRef = useRef(soundOn);
  useEffect(() => { soundOnRef.current = soundOn; }, [soundOn]);

  const generate = useCallback(() => makeLiveFix(), []);
  const handleArrive = useCallback((row: FixRow) => {
    if (soundOnRef.current && row.validation === "fail") beepCritical();
  }, []);

  const fetchLatest = useCallback(async () => {
    const res = await api.fixes({ page: 1, page_size: 50 });
    return Array.isArray(res?.items) ? res.items.map(mapBackendFix) : [];
  }, []);

  const tail = useLiveTail<FixRow>({
    storageKey: "dara.tail.fixes",
    seed: seedFixes,
    generate,
    fetchLatest,
    sseEventTypes: SSE_FIX_EVENTS,
    getId: (f) => f.id,
    intervalMs: 6000,
    freshMs: 2500,
    externallyPaused: !!open || !!rejectModalFixId,
    onArrive: handleArrive,
  });

  const [overrides, setOverrides] = useState<Record<string, FixRow["outcome"]>>({});
  const data = useMemo(
    () => tail.rows.map(f => (overrides[f.id] ? { ...f, outcome: overrides[f.id] } : f)),
    [tail.rows, overrides],
  );
  const list = useMemo(() => (outcome === "all" ? data : data.filter(f => f.outcome === outcome)), [outcome, data]);

  const openDetail = async (row: FixRow) => {
    setOpen(row);
    if (demo || row.id.startsWith("fix_")) return;
    try {
      const detail = await api.fixDetail(row.id);
      setOpen(mapBackendFix(detail));
    } catch {
      // keep preview row if detail fetch fails
    }
  };

  const decide = async (id: string, action: "accepted" | "rejected", comment = "") => {
    const trimmedComment = comment.trim();
    if (action === "rejected" && !trimmedComment) {
      toast.error("Rejection reason is required.");
      return;
    }

    const priorRow = data.find(r => r.id === id);
    const priorOutcome: FixRow["outcome"] = priorRow?.outcome ?? "pending";
    const priorOverride = overrides[id];

    setSubmittingId(id);
    setOverrides(prev => ({ ...prev, [id]: action }));
    if (open?.id === id) setOpen(prev => (prev ? { ...prev, outcome: action } : null));

    try {
      if (id.startsWith("fix_")) {
        toast.info(`Mock fix ${short(id)} updated locally (demo mode)`);
        setRejectModalFixId(null);
        setRejectReason("");
        return;
      }

      if (action === "accepted") {
        await api.approveFix(id, trimmedComment);
      } else {
        await api.rejectFix(id, trimmedComment);
      }
      toast.success(`fix ${short(id)} → ${action}`);
      setRejectModalFixId(null);
      setRejectReason("");
      await tail.refreshNow();
    } catch (err) {
      // Revert optimistic state on error
      setOverrides(prev => {
        const next = { ...prev };
        if (priorOverride !== undefined) next[id] = priorOverride;
        else delete next[id];
        return next;
      });
      if (open?.id === id) {
        setOpen(prev => (prev ? { ...prev, outcome: priorOutcome } : null));
      }
      toast.error(`Failed to submit decision: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setSubmittingId(null);
    }
  };

  return (
    <div>
      <PageHeader
        title="fixes · hitl queue"
        crumbs={["fixes"]}
        subtitle="Human-in-the-loop review of AI-generated patches. Approve to merge, reject with rationale, or let policy-gated auto-merge handle high-confidence fixes."
        onRefresh={tail.refreshNow}
      />

      <div className="p-6 space-y-4 animate-fade-in">
        {tail.error && !demo && (
          <div className="border border-signal-err/50 bg-signal-err/10 text-signal-err px-4 py-2 font-mono text-xs flex items-center justify-between">
            <span>// fixes sync error: {tail.error}</span>
            <button type="button" onClick={() => void tail.refreshNow()} className="underline">retry</button>
          </div>
        )}

        <div className="border border-border bg-surface-1">
          <PanelHeader title="filter" subtitle={`${list.length} fixes`} />
          <div className="p-3 flex gap-2 flex-wrap">
            {OUTCOMES.map(o => (
              <button type="button" key={o} onClick={() => setOutcome(o)}
                className={`px-3 py-1.5 font-mono text-[11px] uppercase tracking-wider border transition-colors ${outcome === o ? "border-primary text-primary bg-primary/5" : "border-border text-muted-foreground hover:border-foreground hover:text-foreground"}`}>
                {o.replace("_", " ")}
              </button>
            ))}
          </div>
        </div>

        <div className="border border-border bg-surface-1">
          <PanelHeader
            title="patch queue"
            subtitle={tail.enabled && !tail.effectivePaused ? "awaiting review · streaming" : tail.effectivePaused ? (tail.paused ? "awaiting review · paused" : "awaiting review · auto-paused") : "awaiting review"}
            right={
              <div className="flex items-center gap-4">
                <TailRateSpark data={tail.rateSeries} label="fixes/min" />
                <LiveTailToggle
                  enabled={tail.enabled}
                  paused={tail.paused}
                  effectivePaused={tail.effectivePaused}
                  buffered={tail.buffered}
                  soundOn={soundOn}
                  onToggleSound={() => setSoundOn(v => !v)}
                  onToggleEnabled={() => tail.setEnabled(!tail.enabled)}
                  onTogglePaused={() => tail.setPaused(!tail.paused)}
                />
              </div>
            }
          />
          <div className="overflow-x-auto">
            <table className="w-full text-[12px] font-mono">
              <thead>
                <tr className="border-b border-border bg-surface-2">
                  <Th>fix id</Th>
                  <Th>error</Th>
                  <Th>strategy</Th>
                  <Th className="w-40">confidence</Th>
                  <Th>validation</Th>
                  <Th>outcome</Th>
                  <Th>pr</Th>
                  <Th>files</Th>
                  <Th className="text-right pr-4">action</Th>
                </tr>
              </thead>
              <tbody>
                {list.length === 0 && (
                  <tr><td colSpan={9} className="px-4 py-12 text-center text-muted-foreground">// no fixes in queue for outcome filter '{outcome}'</td></tr>
                )}
                {list.map(f => {
                  const fresh = tail.freshIds.has(f.id);
                  const busy = submittingId === f.id;
                  return (
                    <tr key={f.id} className={`border-b border-border/50 hover:bg-surface-2 transition-colors ${fresh ? "row-fresh" : ""}`}>
                      <td className="px-4 py-2"><button type="button" onClick={() => void openDetail(f)} className="text-primary hover:underline">{fresh && <span className="mr-1">●</span>}{short(f.id, 10)}</button></td>
                      <td className="px-4 py-2 text-signal-info">{f.error_class}</td>
                      <td className="px-4 py-2 text-muted-foreground">{f.strategy}</td>
                      <td className="px-4 py-2"><ConfBar value={f.confidence} /></td>
                      <td className="px-4 py-2"><StatusChip tone={statusTone(f.validation)}>{f.validation}</StatusChip></td>
                      <td className="px-4 py-2"><StatusChip tone={statusTone(f.outcome)}>{f.outcome.replace("_", " ")}</StatusChip></td>
                      <td className="px-4 py-2">
                        {f.pr_url ? <a href={f.pr_url} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 text-primary hover:underline">#{f.pr_url.split("/").pop()} <ExternalLink className="w-3 h-3" /></a> : <span className="text-muted-foreground/50">—</span>}
                      </td>
                      <td className="px-4 py-2 text-muted-foreground text-[11px] max-w-[200px] truncate">{f.files_changed.join(", ")}</td>
                      <td className="px-4 py-2 text-right">
                        {f.outcome === "pending" ? (
                          <div className="inline-flex gap-1">
                            <button type="button" disabled={busy} onClick={() => void decide(f.id, "accepted")} className="px-2 py-1 border border-signal-ok/40 text-signal-ok hover:bg-signal-ok/10 text-[10px] uppercase tracking-wider disabled:opacity-40"><Check className="w-3 h-3 inline" /> approve</button>
                            <button type="button" disabled={busy} onClick={() => { setRejectModalFixId(f.id); setRejectReason(""); }} className="px-2 py-1 border border-signal-err/40 text-signal-err hover:bg-signal-err/10 text-[10px] uppercase tracking-wider disabled:opacity-40"><X className="w-3 h-3 inline" /> reject</button>
                          </div>
                        ) : <span className="text-muted-foreground/50 text-[10px]">{rel(f.created_at)}</span>}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      </div>

      {rejectModalFixId && (
        <div className="fixed inset-0 z-50 bg-black/70 flex items-center justify-center p-4" role="dialog" aria-modal="true" aria-label="Reject fix reason">
          <div className="w-full max-w-md border border-border bg-surface-1 font-mono text-xs">
            <div className="px-4 py-3 border-b border-border flex items-center justify-between">
              <span className="text-signal-err uppercase tracking-wider">// reject fix · {short(rejectModalFixId, 12)}</span>
              <button type="button" onClick={() => setRejectModalFixId(null)} className="text-muted-foreground hover:text-foreground">✕</button>
            </div>
            <div className="p-4 space-y-3">
              <label className="block space-y-1.5">
                <span className="label-mono block">rejection reason (required for RLHF feedback)</span>
                <textarea
                  autoFocus
                  rows={3}
                  value={rejectReason}
                  onChange={(e) => setRejectReason(e.target.value)}
                  placeholder="e.g. Null check misses async boundary or breaks upstream contract"
                  className="w-full bg-background border border-border p-2.5 text-foreground focus:outline-none focus:border-primary resize-none"
                />
              </label>
              <div className="flex gap-2 justify-end">
                <button type="button" onClick={() => setRejectModalFixId(null)} className="px-3 py-1.5 border border-border text-muted-foreground hover:text-foreground uppercase tracking-wider">cancel</button>
                <button
                  type="button"
                  disabled={!rejectReason.trim() || submittingId === rejectModalFixId}
                  onClick={() => void decide(rejectModalFixId, "rejected", rejectReason)}
                  className="px-3 py-1.5 border border-signal-err/60 text-signal-err hover:bg-signal-err/10 uppercase tracking-wider disabled:opacity-40"
                >
                  confirm reject
                </button>
              </div>
            </div>
          </div>
        </div>
      )}

      <Sheet open={!!open} onOpenChange={(v) => !v && setOpen(null)}>
        <SheetContent side="right" className="w-full sm:max-w-3xl bg-background border-l border-border p-0 font-mono">
          <SheetTitle className="sr-only">Fix review details</SheetTitle>
          <SheetDescription className="sr-only">Diff preview, validation output, and approval actions for the selected fix.</SheetDescription>
          {open && (
            <FixDetail
              f={open}
              submitting={submittingId === open.id}
              onDecide={decide}
            />
          )}
        </SheetContent>
      </Sheet>
    </div>
  );
}

function ConfBar({ value }: { value: number }) {
  const tone = value >= 80 ? "bg-signal-ok" : value >= 60 ? "bg-signal-warn" : "bg-signal-err";
  return (
    <div className="flex items-center gap-2">
      <div className="w-24 h-1.5 bg-surface-3 relative">
        <div className={`absolute left-0 top-0 h-full ${tone}`} style={{ width: `${value}%` }} />
      </div>
      <span className="text-[11px] tabular-nums text-foreground w-8">{value}%</span>
    </div>
  );
}

function FixDetail({
  f,
  submitting,
  onDecide,
}: {
  f: FixRow;
  submitting: boolean;
  onDecide: (id: string, a: "accepted" | "rejected", comment?: string) => Promise<void>;
}) {
  const [comment, setComment] = useState("");
  return (
    <div className="h-full flex flex-col">
      <div className="px-5 py-4 border-b border-border bg-surface-1">
        <div className="label-mono">// fix · {short(f.id, 14)}</div>
        <div className="mt-1 flex items-center gap-3">
          <span className="text-signal-info text-sm">{f.error_class}</span>
          <span className="text-muted-foreground text-xs">via {f.strategy}</span>
        </div>
        <div className="mt-3 flex flex-wrap gap-2">
          <StatusChip tone={statusTone(f.validation)}>validation: {f.validation}</StatusChip>
          <StatusChip tone={statusTone(f.outcome)}>{f.outcome.replace("_", " ")}</StatusChip>
          <span className="ml-auto text-[11px] text-muted-foreground">confidence <span className="text-foreground tabular-nums">{f.confidence}%</span></span>
        </div>
      </div>

      <div className="flex-1 overflow-y-auto">
        <Section title="root cause & fix explanation">
          <p className="text-[12px] leading-relaxed text-foreground/90">{f.explanation}</p>
        </Section>

        <Section title={`diff · ${f.files_changed.length} file${f.files_changed.length === 1 ? "" : "s"}`}>
          <pre className="bg-surface-1 border border-border text-[11px] leading-relaxed overflow-x-auto">
            {(f.diff || "// no unified diff recorded").split("\n").map((line, i) => {
              const isAdd = line.startsWith("+") && !line.startsWith("+++");
              const isDel = line.startsWith("-") && !line.startsWith("---");
              const isMeta = line.startsWith("@@") || line.startsWith("diff") || line.startsWith("---") || line.startsWith("+++");
              return (
                <div key={i} className={`px-3 ${isAdd ? "bg-signal-ok/10 text-signal-ok" : isDel ? "bg-signal-err/10 text-signal-err" : isMeta ? "text-signal-violet" : "text-foreground/80"}`}>
                  <span className="select-none text-muted-foreground/40 inline-block w-6 text-right pr-2">{i + 1}</span>
                  {line || " "}
                </div>
              );
            })}
          </pre>
        </Section>

        <Section title="verification & telemetry">
          <VerificationTelemetryPanel telemetry={f} />
        </Section>

        <Section title="validation output">
          <pre className="bg-surface-1 border border-border p-3 text-[11px] leading-relaxed text-foreground/90 overflow-x-auto whitespace-pre">{f.validation_output}</pre>
        </Section>
      </div>

      {f.outcome === "pending" && (
        <div className="border-t border-border bg-surface-1 p-4 space-y-3">
          <textarea
            value={comment}
            onChange={e => setComment(e.target.value)}
            placeholder="// reviewer note (required when rejecting)"
            className="w-full bg-background border border-border p-2 text-[12px] focus:outline-none focus:border-primary resize-none"
            rows={2}
          />
          <div className="flex gap-2">
            <button type="button" disabled={submitting} onClick={() => void onDecide(f.id, "accepted", comment)} className="flex-1 py-2 border border-signal-ok/50 text-signal-ok hover:bg-signal-ok/10 text-[11px] uppercase tracking-wider font-medium disabled:opacity-40">
              <Check className="w-3.5 h-3.5 inline mr-1" /> approve & create pr
            </button>
            <button type="button" disabled={submitting} onClick={() => void onDecide(f.id, "rejected", comment)} className="flex-1 py-2 border border-signal-err/50 text-signal-err hover:bg-signal-err/10 text-[11px] uppercase tracking-wider font-medium disabled:opacity-40">
              <X className="w-3.5 h-3.5 inline mr-1" /> reject
            </button>
          </div>
        </div>
      )}
    </div>
  );
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="border-b border-border">
      <div className="px-5 py-2 label-mono bg-surface-2/50">{title}</div>
      <div className="p-5">{children}</div>
    </div>
  );
}

function Th({ children, className = "" }: { children: React.ReactNode; className?: string }) {
  return <th className={`px-4 py-2 text-left label-mono font-normal ${className}`}>{children}</th>;
}
