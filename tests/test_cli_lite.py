"""
tests/test_cli_lite.py
=======================
Comprehensive unit & headless integration tests for Phase EW-3:
  - cli.py (`dara doctor`, `dara verify`, exit codes 0 / 1 / 2, artifacts, RSS tracking)
  - Offline null-object fallbacks (`ContextRetriever`, `ContextBuilder`, `BlastRadiusAnalyzer`, `Orchestrator`)
  - Shared Proof-Carrying Verification Dossier helper (`build_verification_dossier`)
  - Security parity (no `--no-sandbox`, test lock active, Bandit/Semgrep reviewer gate)
  - `.github/workflows/dara-autofix-template.yml` schema checks
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml

import cli
from agents.orchestrator import PipelineResult
from api.models.agent_schemas import Fix, PatchFile, ReviewResult, RootCauseResult
from context.builder import ContextBuilder
from context.retriever import ContextRetriever
from graph.blast_radius import BlastRadiusAnalyzer
from output.github_pr import build_verification_dossier
from validation.engine import ValidationReport
from validation.test_runner import TestRunResult as _TestRunResult

ROOT = Path(__file__).resolve().parent.parent


class TestVerificationDossierHelper:
    def test_build_verification_dossier_matches_pr_sections(self):
        md = build_verification_dossier(
            patches=[
                {"file_path": "src/app.py", "unified_diff": "--- a/src/app.py\n+++ b/src/app.py\n"}
            ],
            verification_summary={
                "commit_sha": "a" * 64,
                "sandbox_image": "dara-sandbox:latest",
                "used_docker": True,
                "test_lock": "verified",
                "repro_verified": True,
                "tests_passed": 5,
                "test_count": 5,
                "blast_risk": "low",
                "llm_provider": "groq",
                "duration_s": 12.34,
                "cost_usd": 0.001234,
            },
            draft=True,
            attached_repro_path="tests/regressions/test_dara_12345678.py",
        )
        assert "### Verification Dossier" in md
        assert "**Repair Mode:** `draft_only`" in md
        assert f"**Base Commit SHA:** `{'a' * 64}`" in md
        assert "**Immutable Test Lock:** `verified`" in md
        assert "**Fail-to-Pass Verified:** `True`" in md
        assert "**Tests Passed:** `5/5`" in md
        assert "**Attached Regression Test:** `tests/regressions/test_dara_12345678.py`" in md


class TestOfflineNullObjectFallbacks:
    @pytest.mark.asyncio
    async def test_context_retriever_qdrant_none_skips_embeddings(self):
        mock_llm = MagicMock()
        mock_llm.embed = AsyncMock(
            side_effect=AssertionError("Must not call embed when qdrant is None")
        )
        retriever = ContextRetriever(qdrant=None, llm_router=mock_llm)

        code = await retriever.retrieve_relevant_code("KeyError: missing key", error_file="a.py")
        errs = await retriever.retrieve_similar_errors(
            "KeyError: missing key", error_class="KeyError"
        )
        indexed = await retriever.index_code_chunks([MagicMock()], service="svc")
        await retriever.index_error_embedding({"id": "1", "error_class": "KeyError"})

        assert code == []
        assert errs == []
        assert indexed == 0
        mock_llm.embed.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_context_builder_offline_uses_local_ast_only(self, tmp_path: Path):
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "calc.py").write_text(
            "def divide(a: int, b: int) -> float:\n    return a / b\n", encoding="utf-8"
        )
        mock_llm = MagicMock()
        mock_llm.embed = AsyncMock(side_effect=AssertionError("Must not embed offline"))
        retriever = ContextRetriever(qdrant=None, llm_router=mock_llm)
        builder = ContextBuilder(
            retriever=retriever,
            repo_path=str(tmp_path),
            enable_semantic_retrieval=False,
        )
        bundle = await builder.build(
            {
                "id": "err-local-1",
                "error_class": "ZeroDivisionError",
                "message": "division by zero",
                "file_path": "src/calc.py",
                "line_number": 2,
                "service": "local-svc",
            }
        )
        assert bundle.erroring_file == "src/calc.py"
        assert "def divide" in (bundle.erroring_code or "")
        assert bundle.related_functions == []
        assert bundle.similar_past_bugs == []
        mock_llm.embed.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_blast_radius_neo4j_none_scans_local_callers(self, tmp_path: Path):
        (tmp_path / "src").mkdir()
        (tmp_path / "src" / "core.py").write_text("def safe_div(a, b):\n    return a / b\n")
        (tmp_path / "src" / "api.py").write_text(
            "from src.core import safe_div\nx = safe_div(4, 2)\n"
        )

        analyzer = BlastRadiusAnalyzer(neo4j=None, repo_path=str(tmp_path))
        fix = Fix(
            error_id="err-1",
            patches=[
                PatchFile(
                    file_path="src/core.py",
                    unified_diff="--- a/src/core.py\n+++ b/src/core.py\n@@ -1,2 +1,3 @@\n-def safe_div(a, b):\n+def safe_div(a: float, b: float) -> float:\n+    if b == 0: return 0.0\n",
                    lines_changed=2,
                    change_description="guard zero",
                )
            ],
            total_files_changed=1,
            total_lines_changed=1,
            fix_explanation="guard zero",
            confidence_retained=0.9,
            regression_risk="low",
            strategy="logic_error",
            llm_provider="groq",
        )
        report = await analyzer.analyze(fix, service_name="local-svc")
        assert report.risk_level == "low"
        assert report.downstream_count == 0
        assert len(report.downstream_functions) == 1
        assert report.downstream_functions[0]["file_path"] == "src/api.py"


class TestDaraDoctorCLI:
    def test_doctor_passes_when_all_required_checks_succeed(self, capsys):
        fake_settings = SimpleNamespace(
            llm_mode="groq",
            groq_api_key="gsk_test_1234",
            sandbox_image="dara-sandbox:latest",
            sandbox_node_image="node:20-alpine",
            sandbox_go_image="dara-sandbox-golang:latest",
        )

        def _fake_subproc(cmd, **kwargs):
            if cmd[:2] == ["docker", "info"]:
                return SimpleNamespace(returncode=0, stdout="27.3.1\n", stderr="")
            if cmd[:3] == ["docker", "image", "inspect"]:
                return SimpleNamespace(returncode=0, stdout="sha256:abc123\n", stderr="")
            if cmd[:2] == ["git", "--version"]:
                return SimpleNamespace(returncode=0, stdout="git version 2.45.0\n", stderr="")
            return SimpleNamespace(returncode=1, stdout="", stderr="")

        with (
            patch("cli.get_settings", return_value=fake_settings),
            patch("cli.shutil.which", return_value="/usr/bin/tool"),
            patch("cli.subprocess.run", side_effect=_fake_subproc),
            patch("cli.shutil.disk_usage", return_value=SimpleNamespace(free=20 * 1024**3)),
            patch("cli._get_system_ram_gib", return_value=8.0),
        ):
            code = cli.main(["doctor", "--offline", "--json"])

        assert code == 0
        out = json.loads(capsys.readouterr().out)
        assert out["ok"] is True
        assert any(c["name"] == "docker_daemon" and c["ok"] for c in out["checks"])
        assert any(c["name"] == "image:dara-sandbox:latest" and c["ok"] for c in out["checks"])

    def test_doctor_fails_when_docker_daemon_unreachable(self, capsys):
        fake_settings = SimpleNamespace(
            llm_mode="groq",
            groq_api_key="",
            sandbox_image="dara-sandbox:latest",
        )

        def _fake_subproc(cmd, **kwargs):
            return SimpleNamespace(
                returncode=1, stdout="", stderr="Cannot connect to the Docker daemon"
            )

        with (
            patch("cli.get_settings", return_value=fake_settings),
            patch(
                "cli.shutil.which", side_effect=lambda b: None if b == "docker" else "/usr/bin/git"
            ),
            patch("cli.subprocess.run", side_effect=_fake_subproc),
            patch("cli.shutil.disk_usage", return_value=SimpleNamespace(free=20 * 1024**3)),
            patch("cli._get_system_ram_gib", return_value=8.0),
        ):
            code = cli.main(["doctor", "--offline"])

        assert code == 1
        out = capsys.readouterr().out
        assert "[FAIL] docker_daemon" in out
        assert "[FAIL] llm:groq" in out


class TestDaraVerifyCLI:
    def test_cli_forbids_no_sandbox_bypass_flag(self):
        src = (ROOT / "cli.py").read_text(encoding="utf-8")
        assert "--no-sandbox" not in src
        with pytest.raises(SystemExit):
            cli.build_parser().parse_args(["verify", "--error-json", "e.json", "--no-sandbox"])

    def test_verify_writes_artifacts_and_exits_0_on_verified_fix(self, tmp_path: Path, capsys):
        repo_dir = tmp_path / "target_repo"
        repo_dir.mkdir()
        (repo_dir / "calc.py").write_text("def f(x):\n    return 10 / x\n", encoding="utf-8")

        err_file = tmp_path / "error.json"
        err_file.write_text(
            json.dumps(
                {
                    "error_class": "ZeroDivisionError",
                    "message": "division by zero",
                    "file_path": "calc.py",
                    "line_number": 2,
                    "commit_sha": "b" * 64,
                }
            ),
            encoding="utf-8",
        )
        repro_file = tmp_path / "repro.py"
        repro_file.write_text("def test_div():\n    assert True\n", encoding="utf-8")
        out_dir = tmp_path / "out"

        sample_patch = PatchFile(
            file_path="calc.py",
            unified_diff="--- a/calc.py\n+++ b/calc.py\n@@ -1,2 +1,4 @@\n def f(x):\n+    if x == 0:\n+        return 0\n     return 10 / x\n",
            lines_changed=2,
            change_description="Guard x == 0",
        )
        fake_fix = Fix(
            error_id="err-lite-1",
            patches=[sample_patch],
            total_files_changed=1,
            total_lines_changed=2,
            fix_explanation="Return 0 when divisor is zero.",
            confidence_retained=0.95,
            regression_risk="low",
            strategy="logic_error",
            llm_provider="groq",
        )
        fake_val = ValidationReport(
            fix_id="err-lite-1-prelim",
            passed=True,
            test_results=_TestRunResult(
                passed=True,
                test_count=4,
                tests_passed=4,
                tests_failed=0,
                coverage_pct=None,
                duration_ms=1200,
            ),
            sandbox_passed=True,
            sandbox_iterations=1,
            sandbox_used_docker=True,
            repro_verified=True,
            final_fix=fake_fix,
        )
        fake_rev = ReviewResult(
            quality_score=0.94,
            correctness_passes=True,
            security_passes=True,
            overall_recommendation="approve",
            rejection_reason=None,
            reviewer_notes="Clean, minimal division-by-zero guard.",
        )
        fake_result = PipelineResult(
            error_id="err-lite-1",
            status="fixed",
            root_cause=RootCauseResult(
                error_id="err-lite-1",
                immediate_cause="x == 0",
                root_cause="Zero divisor unguarded",
                confidence=0.95,
                evidence_quality="high",
                reasoning_trace="trace",
                suggested_strategy="template_based",
                files_to_change=["calc.py"],
            ),
            fix=fake_fix,
            validation=fake_val,
            review=fake_rev,
            stage_reached="fixed",
            sandbox_iterations=1,
            blast_risk="low",
            verification_summary={
                "commit_sha": "b" * 64,
                "language": "python",
                "sandbox_image": "dara-sandbox:latest",
                "test_lock": "verified",
                "used_docker": True,
                "repro_verified": True,
                "tests_passed": 4,
                "test_count": 4,
                "blast_risk": "low",
                "llm_provider": "groq",
                "duration_s": 5.1,
                "cost_usd": 0.0005,
            },
        )

        captured_orch_kwargs: dict = {}

        class _FakeOrch:
            def __init__(self, *args, **kwargs):
                captured_orch_kwargs.update(kwargs)

            async def run(self, error_id: str) -> PipelineResult:
                return fake_result

        with (
            patch("cli.Orchestrator", _FakeOrch),
            patch("cli.LLMRouter", return_value=MagicMock()),
        ):
            code = cli.main(
                [
                    "verify",
                    "--repo",
                    str(repo_dir),
                    "--error-json",
                    str(err_file),
                    "--repro-test",
                    str(repro_file),
                    "--output-dir",
                    str(out_dir),
                    "--json",
                ]
            )

        assert code == 0
        # Zero DB dependencies wired
        assert captured_orch_kwargs["qdrant"] is None
        assert captured_orch_kwargs["neo4j"] is None
        assert captured_orch_kwargs["slack"] is None
        assert captured_orch_kwargs["github"] is None
        assert captured_orch_kwargs["enable_semantic_retrieval"] is False
        assert captured_orch_kwargs["enable_pattern_memory"] is False

        assert (out_dir / "verification_dossier.md").exists()
        assert (out_dir / "patch.diff").exists()
        assert (out_dir / "scorecard.json").exists()

        sc = json.loads((out_dir / "scorecard.json").read_text(encoding="utf-8"))
        assert sc["exit_code"] == 0
        assert sc["passed"] is True
        assert sc["sandbox_used_docker"] is True
        assert sc["repro_verified"] is True
        assert len(sc["diff_sha256"]) == 64
        assert "### Verification Dossier" in (out_dir / "verification_dossier.md").read_text(
            encoding="utf-8"
        )
        assert "def f(x):" in (out_dir / "patch.diff").read_text(encoding="utf-8")

    @pytest.mark.parametrize(
        "status,failure_log,expected_exit",
        [
            ("escalated", "test failed after 3 iterations", 2),
            ("security_blocked", "", 2),
            ("escalated", "sandbox_unavailable: Docker daemon is not reachable", 1),
            ("failed", "unexpected crash", 1),
        ],
    )
    def test_verify_exit_codes_2_on_escalation_and_1_on_infra_failure(
        self, tmp_path: Path, status: str, failure_log: str, expected_exit: int
    ):
        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        err_file = tmp_path / "err.json"
        err_file.write_text('{"error_class": "KeyError", "message": "x"}', encoding="utf-8")
        out_dir = tmp_path / "out"

        fake_val = ValidationReport(
            fix_id="f-1",
            passed=False,
            sandbox_passed=False,
            sandbox_failure_log=failure_log,
            blocking_issues=[failure_log] if failure_log else [],
        )
        fake_res = PipelineResult(
            error_id="e-1", status=status, validation=fake_val, stage_reached=status
        )

        class _FakeOrch:
            def __init__(self, *args, **kwargs):
                pass

            async def run(self, error_id: str) -> PipelineResult:
                return fake_res

        with patch("cli.Orchestrator", _FakeOrch), patch("cli.LLMRouter", return_value=MagicMock()):
            code = cli.main(
                [
                    "verify",
                    "--repo",
                    str(repo_dir),
                    "--error-json",
                    str(err_file),
                    "--output-dir",
                    str(out_dir),
                ]
            )

        assert code == expected_exit
        sc = json.loads((out_dir / "scorecard.json").read_text(encoding="utf-8"))
        assert sc["exit_code"] == expected_exit

    def test_peak_rss_mib_returns_positive_memory_measurement(self):
        rss = cli._get_peak_rss_mib()
        assert rss > 5.0
        assert rss < 2048.0

    def test_open_pr_without_github_repo_returns_1(self, tmp_path: Path):
        repo_dir = tmp_path / "repo"
        repo_dir.mkdir()
        err_file = tmp_path / "err.json"
        err_file.write_text('{"error_class": "KeyError", "message": "x"}', encoding="utf-8")

        code = cli.main(
            [
                "verify",
                "--repo",
                str(repo_dir),
                "--error-json",
                str(err_file),
                "--open-pr",
                "--output-dir",
                str(tmp_path / "out"),
            ]
        )
        assert code == 1


def test_dara_autofix_template_workflow_is_valid_yaml():
    wf_path = ROOT / ".github" / "workflows" / "dara-autofix-template.yml"
    data = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
    assert "jobs" in data
    job = data["jobs"]["dara-lite-verify"]
    steps_txt = "\n".join(str(s.get("run", "")) + str(s.get("uses", "")) for s in job["steps"])
    assert "dara-repair doctor" in steps_txt
    assert "dara-repair verify" in steps_txt
    assert "actions/upload-artifact" in steps_txt
    assert data["permissions"]["pull-requests"] == "write"
    assert cli.build_parser().prog == "dara-repair"
