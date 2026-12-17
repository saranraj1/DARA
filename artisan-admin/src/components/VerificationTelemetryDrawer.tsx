import { ExternalLink, ShieldAlert, ShieldCheck } from "lucide-react";
import { StatusChip } from "@/components/StatusChip";
import type { TelemetryMetadata } from "@/lib/mock";

interface VerificationTelemetryPanelProps {
  telemetry: TelemetryMetadata;
}

export function VerificationTelemetryPanel({ telemetry }: VerificationTelemetryPanelProps) {
  const usedDocker = Boolean(telemetry.sandbox_used_docker);
  const reproVerified = Boolean(telemetry.repro_verified);
  const iterations = telemetry.sandbox_iterations ?? 0;
  const findings = telemetry.guard_findings || [];
  const durations = Object.entries(telemetry.stage_durations || {}).filter(
    ([, ms]) => typeof ms === "number" && Number.isFinite(ms),
  );
  const maxMs = Math.max(1, ...durations.map(([, ms]) => ms));

  return (
    <div className="space-y-4 text-[11px] font-mono" data-testid="verification-telemetry-panel">
      <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
        <div className="border border-border bg-surface-1 p-2.5">
          <div className="label-mono text-[10px]">docker sandbox</div>
          <div className="mt-1">
            <StatusChip tone={usedDocker ? "ok" : "neutral"}>
              {usedDocker ? "isolated container" : "not executed"}
            </StatusChip>
          </div>
        </div>
        <div className="border border-border bg-surface-1 p-2.5">
          <div className="label-mono text-[10px]">fail-to-pass</div>
          <div className="mt-1">
            <StatusChip tone={reproVerified ? "ok" : "warn"}>
              {reproVerified ? "repro verified" : "unverified"}
            </StatusChip>
          </div>
        </div>
        <div className="border border-border bg-surface-1 p-2.5">
          <div className="label-mono text-[10px]">sandbox iterations</div>
          <div className="mt-1 text-foreground text-xs tabular-nums">{iterations} / 3</div>
        </div>
        <div className="border border-border bg-surface-1 p-2.5">
          <div className="label-mono text-[10px]">pull request</div>
          <div className="mt-1 truncate">
            {telemetry.pr_url ? (
              <a
                href={telemetry.pr_url}
                target="_blank"
                rel="noreferrer"
                className="inline-flex items-center gap-1 text-primary hover:underline"
              >
                #{telemetry.pr_url.split("/").pop()} <ExternalLink className="w-3 h-3" />
              </a>
            ) : (
              <span className="text-muted-foreground/60">—</span>
            )}
          </div>
        </div>
      </div>

      <div>
        <div className="label-mono mb-1.5 flex items-center gap-1.5">
          {findings.length > 0 ? (
            <ShieldAlert className="w-3.5 h-3.5 text-signal-warn" />
          ) : (
            <ShieldCheck className="w-3.5 h-3.5 text-signal-ok" />
          )}
          <span>guard & security findings ({findings.length})</span>
        </div>
        {findings.length === 0 ? (
          <div className="border border-border bg-surface-1 px-3 py-2 text-signal-ok/90">
            // 0 spec-gaming or Bandit/Semgrep guard findings
          </div>
        ) : (
          <ul className="border border-signal-warn/40 bg-signal-warn/5 divide-y divide-border/50">
            {findings.map((f, idx) => {
              const label =
                typeof f === "string"
                  ? f
                  : `[${f.code || f.severity || "GUARD"}] ${f.message || f.reason || JSON.stringify(f)}${f.line ? ` (L${f.line})` : ""}`;
              return (
                <li key={idx} className="px-3 py-1.5 text-foreground/90 break-all">
                  {label}
                </li>
              );
            })}
          </ul>
        )}
      </div>

      {durations.length > 0 && (
        <div>
          <div className="label-mono mb-1.5">stage durations</div>
          <div className="border border-border bg-surface-1 p-3 space-y-1.5">
            {durations.map(([stage, ms]) => {
              const pct = Math.min(100, Math.max(4, Math.round((ms / maxMs) * 100)));
              return (
                <div key={stage} className="grid grid-cols-12 items-center gap-2">
                  <span className="col-span-4 text-muted-foreground truncate">
                    {stage.replace(/_ms$/, "")}
                  </span>
                  <div className="col-span-6 h-1.5 bg-surface-3">
                    <div className="h-full bg-primary/80" style={{ width: `${pct}%` }} />
                  </div>
                  <span className="col-span-2 text-right tabular-nums text-foreground">
                    {ms >= 1000 ? `${(ms / 1000).toFixed(2)}s` : `${ms}ms`}
                  </span>
                </div>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}
