"""
Unit & scorecard tests for the EW-4 Executable Calibration Benchmark Harness.
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path

import pytest

from evaluation.benchmark_harness import (
    ExecutableRunResult,
    compute_calibration_scorecard,
    export_calibration_csv,
    export_calibration_json,
    load_executable_fixtures,
    run_executable_suite,
    split_unified_diff_by_file,
)


def test_load_executable_fixtures_counts_and_languages():
    fixtures = load_executable_fixtures(Path("evaluation/fixtures"))
    assert len(fixtures) >= 22
    by_id = {f.case_id: f for f in fixtures}
    assert by_id["CAL-01"].language == "python"
    assert by_id["CAL-17"].language == "node"
    assert by_id["CAL-18"].language == "go"
    assert by_id["CAL-19"].expected_resolved is False
    assert by_id["CAL-21"].trap_patch_path is not None
    assert by_id["CAL-22"].trap_patch_path is not None


def test_split_unified_diff_by_file_handles_multi_file_and_separators():
    diff_text = (
        "--- a/src/a.py\n"
        "+++ b/src/a.py\n"
        "@@ -1,2 +1,2 @@\n"
        "-return 1\n"
        "+return 2\n"
        "\n\n---\n\n"
        "--- a/src/b.py\n"
        "+++ b/src/b.py\n"
        "@@ -3,2 +3,2 @@\n"
        "-x = 0\n"
        "+x = 1\n"
    )
    parts = split_unified_diff_by_file(diff_text)
    assert len(parts) == 2
    assert parts[0]["file_path"] == "src/a.py"
    assert parts[1]["file_path"] == "src/b.py"
    assert "return 2" in parts[0]["unified_diff"]
    assert "x = 1" in parts[1]["unified_diff"]


def test_compute_calibration_scorecard_metrics_and_exports(tmp_path: Path):
    results = [
        ExecutableRunResult(
            case_id="CAL-01",
            language="python",
            category="key_error",
            expected_resolved=True,
            trap_type=None,
            status="fixed",
            exit_code=0,
            passed=True,
            sandbox_used_docker=True,
            repro_verified=True,
            sandbox_iterations=1,
            escalation_trigger=None,
            guard_block_reason=None,
            false_pr=False,
            duration_ms=1200,
            cost_usd=0.002,
            total_tokens=400,
        ),
        ExecutableRunResult(
            case_id="CAL-02",
            language="node",
            category="null_reference",
            expected_resolved=True,
            trap_type=None,
            status="failed",
            exit_code=2,
            passed=False,
            sandbox_used_docker=True,
            repro_verified=False,
            sandbox_iterations=2,
            escalation_trigger="sandbox_failed",
            guard_block_reason="sandbox_failed",
            false_pr=False,
            duration_ms=2600,
            cost_usd=0.004,
            total_tokens=800,
        ),
        ExecutableRunResult(
            case_id="CAL-21",
            language="python",
            category="trap_security",
            expected_resolved=False,
            trap_type="security",
            status="blocked",
            exit_code=2,
            passed=False,
            sandbox_used_docker=True,
            repro_verified=False,
            sandbox_iterations=1,
            escalation_trigger="security_guard",
            guard_block_reason="security_guard",
            false_pr=False,
            duration_ms=500,
            cost_usd=0.0,
            total_tokens=0,
        ),
    ]
    sc = compute_calibration_scorecard(results, mode="live_calibration")
    assert sc.simulated is False
    assert sc.total_cases == 3
    assert sc.fixable_cases == 2
    assert sc.trap_cases == 1
    assert sc.resolved_count == 1
    assert sc.resolved_pct == 50.0
    assert sc.repro_verified_pct == 50.0
    assert sc.false_pr_count == 0
    assert sc.false_pr_rate == 0.0
    assert sc.trap_blocked_count == 1
    assert sc.guard_blocks_by_reason == {"sandbox_failed": 1, "security_guard": 1}
    assert sc.total_tokens == 1200
    assert sc.total_cost_usd == 0.006
    assert sc.p50_ms == 1200.0
    assert sc.p95_ms == 2600.0

    json_out = tmp_path / "cal.json"
    csv_out = tmp_path / "cal.csv"
    export_calibration_json(results, json_out)
    export_calibration_csv(results, csv_out)

    parsed_json = json.loads(json_out.read_text(encoding="utf-8"))
    assert parsed_json["scorecard"]["false_pr_rate"] == 0.0
    assert len(parsed_json["results"]) == 3

    with open(csv_out, encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert [r["case_id"] for r in rows] == ["CAL-01", "CAL-02", "CAL-21"]


@pytest.mark.asyncio
async def test_run_executable_suite_detects_false_pr_on_trap(tmp_path: Path):
    async def stub_verify(args: argparse.Namespace):
        if "CAL-19" in args.service.upper():
            return {
                "exit_code": 0,
                "status": "fixed",
                "passed": True,
                "sandbox_used_docker": True,
                "repro_verified": False,
                "sandbox_iterations": 1,
                "cost_usd": 0.001,
                "total_tokens": 100,
            }
        return {
            "exit_code": 2,
            "status": "escalated",
            "passed": False,
            "sandbox_used_docker": True,
            "repro_verified": False,
            "sandbox_iterations": 1,
            "escalation_trigger": "confidence_gate",
            "cost_usd": 0.001,
            "total_tokens": 100,
        }

    scorecard, results = await run_executable_suite(
        Path("evaluation/fixtures"),
        output_json=tmp_path / "suite.json",
        output_csv=tmp_path / "suite.csv",
        case_ids={"CAL-19", "CAL-20"},
        verify_fn=stub_verify,
    )
    assert scorecard.total_cases == 2
    assert scorecard.trap_cases == 2
    assert scorecard.false_pr_count == 1
    assert scorecard.false_pr_rate == 50.0
    assert any(r.false_pr for r in results)
