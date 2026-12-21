"""
Phase R-1 Controlled Ablation Runner
====================================
Executes DARA's frozen executable fixtures (`CAL-01`..`CAL-26`) across controlled
ablation arms (`A0`, `A1`, `A2`, `K1`, `K3`), exports per-arm JSON/CSV scorecards,
and generates a statistical comparison markdown report using Fisher's exact test.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from scipy.stats import fisher_exact

from evaluation.benchmark_harness import (
    ABLATION_ARMS,
    ExecutableRunResult,
    RunScorecard,
    run_executable_suite,
)


@dataclass(frozen=True)
class ArmComparisonRow:
    arm_id: str
    description: str
    fixable_resolved: int
    fixable_total: int
    resolved_pct: float
    repro_verified_pct: float
    false_pr_rate: float
    total_tokens: int
    total_cost_usd: float
    p50_ms: float
    p95_ms: float
    fisher_p_vs_a0: float | None = None


def compute_fisher_p_value(
    baseline_resolved: int,
    baseline_total: int,
    arm_resolved: int,
    arm_total: int,
) -> float | None:
    """Two-sided Fisher's exact test comparing fixable resolution counts vs A0."""
    if baseline_total <= 0 or arm_total <= 0:
        return None
    table = [
        [arm_resolved, max(0, arm_total - arm_resolved)],
        [baseline_resolved, max(0, baseline_total - baseline_resolved)],
    ]
    _, p_val = fisher_exact(table, alternative="two-sided")
    return round(float(p_val), 4)


def build_comparison_rows(
    arm_scorecards: dict[str, RunScorecard],
    *,
    baseline_arm: str = "A0",
) -> list[ArmComparisonRow]:
    """Build ordered comparison rows with Fisher exact p-values against `baseline_arm`."""
    base = arm_scorecards.get(baseline_arm)
    rows: list[ArmComparisonRow] = []
    for arm_id, sc in arm_scorecards.items():
        cfg = ABLATION_ARMS.get(arm_id)
        desc = cfg.description if cfg else arm_id
        p_val: float | None = None
        if base is not None and arm_id != baseline_arm:
            p_val = compute_fisher_p_value(
                base.resolved_count,
                base.fixable_cases,
                sc.resolved_count,
                sc.fixable_cases,
            )
        rows.append(
            ArmComparisonRow(
                arm_id=arm_id,
                description=desc,
                fixable_resolved=sc.resolved_count,
                fixable_total=sc.fixable_cases,
                resolved_pct=sc.resolved_pct,
                repro_verified_pct=sc.repro_verified_pct,
                false_pr_rate=sc.false_pr_rate,
                total_tokens=sc.total_tokens,
                total_cost_usd=sc.total_cost_usd,
                p50_ms=sc.p50_ms,
                p95_ms=sc.p95_ms,
                fisher_p_vs_a0=p_val,
            )
        )
    return rows


def render_comparison_markdown(
    rows: list[ArmComparisonRow],
    *,
    baseline_arm: str = "A0",
) -> str:
    """Render a publication-ready Markdown ablation table."""
    lines = [
        "# Phase R-1 Controlled Ablation Comparison",
        "",
        "| Arm | Configuration | Resolved | Resolve % | Repro % | False-PR % | Tokens | Cost (USD) | p50 (ms) | p95 (ms) | p vs A0 |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: | :---: |",
    ]
    for r in rows:
        p_txt = (
            "—"
            if r.arm_id == baseline_arm or r.fisher_p_vs_a0 is None
            else f"{r.fisher_p_vs_a0:.4f}"
        )
        lines.append(
            f"| `{r.arm_id}` | {r.description} | {r.fixable_resolved}/{r.fixable_total} "
            f"| {r.resolved_pct:.2f}% | {r.repro_verified_pct:.2f}% | {r.false_pr_rate:.2f}% "
            f"| {r.total_tokens} | ${r.total_cost_usd:.5f} | {r.p50_ms:.0f} | {r.p95_ms:.0f} | {p_txt} |"
        )
    lines.append("")
    return "\n".join(lines)


async def run_r1_ablations(
    *,
    arms: list[str],
    fixtures_dir: Path | str = Path("evaluation/fixtures"),
    output_dir: Path | str = Path("artifacts/measurements"),
    case_ids: set[str] | None = None,
    retry_spacing_s: float = 0.0,
    verify_fn: Any = None,
) -> dict[str, tuple[RunScorecard, list[ExecutableRunResult]]]:
    """Run all requested R-1 ablation arms and emit JSON, CSV, and Markdown comparison."""
    out_root = Path(output_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    outputs: dict[str, tuple[RunScorecard, list[ExecutableRunResult]]] = {}
    scorecards: dict[str, RunScorecard] = {}

    for arm_id in arms:
        cfg = ABLATION_ARMS[arm_id]
        sc, results = await run_executable_suite(
            fixtures_dir=fixtures_dir,
            output_json=out_root / f"r1_{arm_id.lower()}.json",
            output_csv=out_root / f"r1_{arm_id.lower()}.csv",
            case_ids=case_ids,
            mode=f"ablation_{arm_id}",
            verify_fn=verify_fn,
            ablation=cfg,
            retry_spacing_s=retry_spacing_s,
        )
        outputs[arm_id] = (sc, results)
        scorecards[arm_id] = sc

    rows = build_comparison_rows(scorecards)
    md = render_comparison_markdown(rows)
    (out_root / "r1_comparison.md").write_text(md, encoding="utf-8")
    summary_payload = {
        "arms": [r.__dict__ for r in rows],
        "pareto_false_pr_zero": all(sc.false_pr_rate == 0.0 for sc in scorecards.values()),
    }
    (out_root / "r1_summary.json").write_text(
        json.dumps(summary_payload, indent=2) + "\n", encoding="utf-8"
    )
    return outputs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run Phase R-1 controlled ablation study")
    parser.add_argument(
        "--arms",
        nargs="+",
        default=["A0", "A1", "A2", "K1"],
        choices=sorted(ABLATION_ARMS.keys()),
    )
    parser.add_argument("--fixtures-dir", default="evaluation/fixtures")
    parser.add_argument("--output-dir", default="artifacts/measurements")
    parser.add_argument("--cases", nargs="*", default=None)
    parser.add_argument("--retry-spacing-s", type=float, default=1.5)
    ns = parser.parse_args(argv)

    case_filter = set(ns.cases) if ns.cases else None
    asyncio.run(
        run_r1_ablations(
            arms=ns.arms,
            fixtures_dir=ns.fixtures_dir,
            output_dir=ns.output_dir,
            case_ids=case_filter,
            retry_spacing_s=ns.retry_spacing_s,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
