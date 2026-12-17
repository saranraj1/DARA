import { useEffect, useState, useMemo, useCallback } from "react";
import { PageHeader } from "@/components/PageHeader";
import { PanelHeader } from "@/components/PanelHeader";
import { StatusChip, statusTone } from "@/components/StatusChip";
import { audit as seedAudit, type AuditRow } from "@/lib/mock";
import { ts, short } from "@/lib/format";
import { Download } from "lucide-react";
import { toast } from "sonner";
import { api, isDemoMode, type AdminAuditItem } from "@/lib/api";

function mapAudit(raw: AdminAuditItem): AuditRow {
  const act = String(raw.action || "");
  let actionVal: string = act || "approved";
  if (act === "fix_rejected" || act === "rejected" || act.includes("reject")) {
    actionVal = "rejected";
  } else if (act === "fix_approved" || act === "approved" || act === "auto_merged") {
    actionVal = "approved";
  }
  const confidence =
    typeof raw.confidence === "number"
      ? Math.round(raw.confidence <= 1.0 ? raw.confidence * 100 : raw.confidence)
      : null;
  return {
    id: raw.id,
    timestamp: raw.created_at,
    action: actionVal,
    fix_id: raw.fix_id || "unknown_fix",
    error_class: raw.error_class || "unknown_class",
    reviewer: raw.reviewer || "system",
    comment: raw.comment || undefined,
    confidence,
  };
}

function csvCell(v: string | number | undefined): string {
  const s = String(v ?? "");
  return `"${s.replace(/"/g, '""')}"`;
}

export default function Audit() {
  const demo = isDemoMode();
  const [data, setData] = useState<AuditRow[]>(() => (demo ? seedAudit : []));
  const [action, setAction] = useState("all");
  const [reviewer, setReviewer] = useState("");
  const [loadError, setLoadError] = useState<string | null>(null);

  const loadAuditLogs = useCallback(async () => {
    if (demo) return;
    try {
      const res = await api.audit({ limit: 100 });
      setLoadError(null);
      setData(Array.isArray(res?.items) ? res.items.map(mapAudit) : []);
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : "Failed to load audit logs");
    }
  }, [demo]);

  useEffect(() => {
    void loadAuditLogs();
  }, [loadAuditLogs]);

  const rows = useMemo(() => data.filter(a =>
    (action === "all" || a.action === action) &&
    (!reviewer || a.reviewer.toLowerCase().includes(reviewer.toLowerCase())),
  ), [data, action, reviewer]);

  const exportCsv = () => {
    const header = ["timestamp", "action", "fix_id", "error_class", "reviewer", "comment", "confidence"];
    const csv = [
      header.join(","),
      ...rows.map(r => [
        csvCell(r.timestamp),
        csvCell(r.action),
        csvCell(r.fix_id),
        csvCell(r.error_class),
        csvCell(r.reviewer),
        csvCell(r.comment),
        csvCell(r.confidence != null ? `${r.confidence}%` : ""),
      ].join(",")),
    ].join("\n");
    const blob = new Blob([csv], { type: "text/csv" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "dara-audit.csv";
    a.click();
    URL.revokeObjectURL(url);
    toast.success(`exported ${rows.length} rows`);
  };

  return (
    <div>
      <PageHeader
        title="audit log"
        crumbs={["audit"]}
        subtitle="Immutable record of every HITL decision. Each row corresponds to a POST /api/v1/fixes/{id}/{approve|reject} call."
        onRefresh={loadAuditLogs}
      />

      <div className="p-6 space-y-4 animate-fade-in">
        {loadError && !demo && (
          <div className="border border-signal-err/50 bg-signal-err/10 text-signal-err px-4 py-2 font-mono text-xs flex items-center justify-between">
            <span>// audit load error: {loadError}</span>
            <button type="button" onClick={() => void loadAuditLogs()} className="underline">retry</button>
          </div>
        )}

        <div className="border border-border bg-surface-1">
          <PanelHeader title="filter & export" right={
            <button type="button" onClick={exportCsv} className="flex items-center gap-2 px-3 py-1.5 border border-border hover:border-primary hover:text-primary font-mono text-[11px] uppercase tracking-wider transition-colors">
              <Download className="w-3.5 h-3.5" /> export csv
            </button>
          } />
          <div className="p-3 grid grid-cols-1 md:grid-cols-3 gap-3">
            <label>
              <div className="label-mono mb-1">action</div>
              <select value={action} onChange={e => setAction(e.target.value)} className="w-full bg-surface-2 border border-border px-2.5 py-1.5 font-mono text-[12px] focus:outline-none focus:border-primary">
                {["all", "approved", "rejected"].map(o => <option key={o} value={o}>{o}</option>)}
              </select>
            </label>
            <label>
              <div className="label-mono mb-1">reviewer</div>
              <input value={reviewer} onChange={e => setReviewer(e.target.value)} placeholder="alice@acme"
                     className="w-full bg-surface-2 border border-border px-2.5 py-1.5 font-mono text-[12px] focus:outline-none focus:border-primary placeholder:text-muted-foreground/50" />
            </label>
            <div className="flex items-end label-mono text-muted-foreground">{rows.length} entries</div>
          </div>
        </div>

        <div className="border border-border bg-surface-1">
          <PanelHeader title="decisions" subtitle="immutable · append-only" />
          <div className="overflow-x-auto">
            <table className="w-full text-[12px] font-mono">
              <thead>
                <tr className="border-b border-border bg-surface-2">
                  {["timestamp", "action", "fix id", "error class", "reviewer", "comment", "confidence"].map(h =>
                    <th key={h} className="px-4 py-2 text-left label-mono font-normal">{h}</th>)}
                </tr>
              </thead>
              <tbody>
                {rows.length === 0 ? (
                  <tr><td colSpan={7} className="px-4 py-8 text-center text-muted-foreground">// no audit events recorded yet</td></tr>
                ) : (
                  rows.map(r => (
                    <tr key={r.id} className="border-b border-border/50 hover:bg-surface-2 transition-colors">
                      <td className="px-4 py-2 tabular-nums text-muted-foreground">{ts(r.timestamp)}</td>
                      <td className="px-4 py-2"><StatusChip tone={statusTone(r.action)}>{r.action}</StatusChip></td>
                      <td className="px-4 py-2 text-primary">{short(r.fix_id, 10)}</td>
                      <td className="px-4 py-2 text-signal-info">{r.error_class}</td>
                      <td className="px-4 py-2 text-foreground">{r.reviewer}</td>
                      <td className="px-4 py-2 text-muted-foreground italic max-w-md truncate">{r.comment || <span className="not-italic text-muted-foreground/40">—</span>}</td>
                      <td className="px-4 py-2 tabular-nums text-foreground">
                        {r.confidence != null ? `${r.confidence}%` : "—"}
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
