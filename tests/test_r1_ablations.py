from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api.models.agent_schemas import Fix, PatchFile
from evaluation.benchmark_harness import (
    ABLATION_ARMS,
    AblationConfig,
    load_executable_fixtures,
    run_executable_suite,
)
from evaluation.run_r1_ablations import (
    build_comparison_rows,
    compute_fisher_p_value,
    render_comparison_markdown,
    run_r1_ablations,
)
from validation.sandbox_runner import SandboxResult, SandboxRunner


def test_ablation_arms_and_new_fixtures_present() -> None:
    assert {"A0", "A1", "A2", "K1", "K3"}.issubset(ABLATION_ARMS.keys())
    assert ABLATION_ARMS["A0"].enable_semantic_retrieval is False
    assert ABLATION_ARMS["A1"].enable_semantic_retrieval is True
    assert ABLATION_ARMS["A1"].enable_pattern_memory is False
    assert ABLATION_ARMS["A2"].enable_pattern_memory is True
    assert ABLATION_ARMS["K1"].max_sandbox_iterations == 1
    assert ABLATION_ARMS["K3"].max_sandbox_iterations == 3

    fixtures = load_executable_fixtures(
        "evaluation/fixtures",
        case_ids={"CAL-23", "CAL-24", "CAL-25", "CAL-26"},
    )
    assert [f.case_id for f in fixtures] == ["CAL-23", "CAL-24", "CAL-25", "CAL-26"]
    langs = {f.case_id: f.language for f in fixtures}
    assert langs == {
        "CAL-23": "python",
        "CAL-24": "python",
        "CAL-25": "node",
        "CAL-26": "go",
    }


@pytest.mark.asyncio
async def test_sandbox_runner_respects_max_iterations_k1(tmp_path: Path) -> None:
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_app.py").write_text(
        "def test_ok(): assert True\n", encoding="utf-8"
    )

    runner = SandboxRunner(repo_path=str(tmp_path))
    fix = Fix(
        error_id="err-k1",
        patches=[
            PatchFile(
                file_path="app.py",
                unified_diff="--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n",
                lines_changed=1,
                change_description="update x",
            )
        ],
        total_files_changed=1,
        total_lines_changed=1,
        strategy="test",
        confidence_retained=0.9,
        regression_risk="low",
        fix_explanation="test",
        llm_provider="test",
    )

    with (
        patch.object(runner, "_docker_ok", AsyncMock(return_value=True)),
        patch.object(
            runner,
            "_exec_docker_dispatch",
            return_value=SandboxResult(passed=False, failure_log="AssertionError"),
        ) as m_exec,
    ):
        res = await runner.run(fix, max_iterations=1, debugger=MagicMock(), fixer=MagicMock())
    assert res.passed is False
    assert res.iterations == 1
    assert m_exec.call_count == 1


@pytest.mark.asyncio
async def test_run_r1_ablations_exports_comparison_and_fisher(tmp_path: Path) -> None:
    captured_arms: list[tuple[str, bool, bool, int | None]] = []

    async def fake_verify(args):
        captured_arms.append(
            (
                args.ablation_arm,
                args.enable_semantic_retrieval,
                args.enable_pattern_memory,
                args.max_sandbox_iterations,
            )
        )
        # Simulate A1/A2 solving CAL-23 while A0/K1 fail CAL-23
        is_cal23 = "CAL-23" in args.service.upper()
        passed = True if (not is_cal23 or args.ablation_arm in ("A1", "A2")) else False
        return {
            "exit_code": 0 if passed else 2,
            "status": "fixed" if passed else "escalated",
            "passed": passed,
            "sandbox_used_docker": True,
            "repro_verified": passed,
            "sandbox_iterations": 1,
            "escalation_trigger": None if passed else "sandbox_failure",
            "blocking_issues": [] if passed else ["sandbox failed"],
            "cost_usd": 0.001,
            "total_tokens": 500,
        }

    outputs = await run_r1_ablations(
        arms=["A0", "A1", "K1"],
        fixtures_dir="evaluation/fixtures",
        output_dir=tmp_path,
        case_ids={"CAL-23", "CAL-24"},
        verify_fn=fake_verify,
    )
    assert set(outputs.keys()) == {"A0", "A1", "K1"}
    assert (tmp_path / "r1_a0.json").exists()
    assert (tmp_path / "r1_a1.csv").exists()
    assert (tmp_path / "r1_comparison.md").exists()
    assert (tmp_path / "r1_summary.json").exists()

    md = (tmp_path / "r1_comparison.md").read_text(encoding="utf-8")
    assert "`A0`" in md and "`A1`" in md and "`K1`" in md
    assert "50.00%" in md and "100.00%" in md
    assert compute_fisher_p_value(1, 2, 2, 2) is not None

    rows = build_comparison_rows({k: v[0] for k, v in outputs.items()})
    assert len(rows) == 3
    assert "Phase R-1 Controlled Ablation Comparison" in render_comparison_markdown(rows)

    # Verify AblationConfig flags propagated cleanly
    sc, _ = await run_executable_suite(
        "evaluation/fixtures",
        case_ids={"CAL-23"},
        verify_fn=fake_verify,
        ablation=AblationConfig(
            arm_id="A2", enable_semantic_retrieval=True, enable_pattern_memory=True
        ),
    )
    assert sc.resolved_count == 1
    assert ("A2", True, True, None) in captured_arms
