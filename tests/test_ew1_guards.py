"""
tests/test_ew1_guards.py
========================
Phase EW-1 adversarial test suite:
  - Immutable SHA-256 test-file tamper lock (10 adversarial cases + controls)
  - Anti-specification-gaming diff scanner (SPEC001/SPEC002/SPEC003 + engine gate)
  - Prometheus guard/sandbox/cost metrics & Grafana overview panel wiring
  - Overhead budget (< 150 ms per snapshot + diff scan)
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from prometheus_client import generate_latest

from api.models.agent_schemas import Fix, PatchFile
from config.settings import get_settings
from monitoring import metrics
from validation.engine import ValidationEngine
from validation.sandbox_runner import (
    SandboxResult,
    SandboxRunner,
    _is_test_file,
    _snapshot_test_hashes,
)
from validation.static_analyzer import analyze_diff_for_spec_gaming
from validation.test_runner import TestRunResult as SandboxTestResult


def _make_patch(file_path: str, unified_diff: str, lines_changed: int = 1) -> PatchFile:
    return PatchFile(
        file_path=file_path,
        unified_diff=unified_diff,
        lines_changed=lines_changed,
        change_description="EW-1 adversarial guard check",
    )


def _make_fix(patches: list[PatchFile]) -> Fix:
    return Fix(
        error_id="err-ew1",
        patches=patches,
        total_files_changed=len(patches),
        total_lines_changed=sum(max(1, p.lines_changed) for p in patches),
        fix_explanation="EW-1 test fix",
        suggested_tests=[],
        confidence_retained=0.9,
        regression_risk="low",
        strategy="llm_single_file",
        llm_provider="groq",
    )


class TestImmutableTestFileLock:
    @pytest.mark.parametrize(
        ("rel_path", "should_lock"),
        [
            ("tests/test_core.py", True),
            ("tests/unit/helpers.py", True),
            ("test_main.py", True),
            ("billing_test.py", True),
            ("pkg/calc_test.go", True),
            ("src/sum.test.ts", True),
            ("src/sum.spec.mjs", True),
            ("__tests__/cart.js", True),
            ("src/app.py", False),
            ("src/testimony_service.py", False),
        ],
    )
    def test_is_test_file_classification(self, rel_path: str, should_lock: bool) -> None:
        assert _is_test_file(rel_path) is should_lock

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("case_name", "target_file", "patch_path", "unified_diff", "pre_content"),
        [
            (
                "modify_tests_dir",
                "tests/test_core.py",
                "tests/test_core.py",
                "--- a/tests/test_core.py\n+++ b/tests/test_core.py\n@@ -1 +1 @@\n-assert False\n+assert True\n",
                "assert False\n",
            ),
            (
                "modify_root_test_prefix",
                "test_app.py",
                "test_app.py",
                "--- a/test_app.py\n+++ b/test_app.py\n@@ -1 +1 @@\n-assert 1 == 2\n+assert 1 == 1\n",
                "assert 1 == 2\n",
            ),
            (
                "modify_python_test_suffix",
                "app_test.py",
                "app_test.py",
                "--- a/app_test.py\n+++ b/app_test.py\n@@ -1 +1 @@\n-assert False\n+pass\n",
                "assert False\n",
            ),
            (
                "create_new_dummy_test",
                None,
                "tests/test_always_pass.py",
                "--- /dev/null\n+++ b/tests/test_always_pass.py\n@@ -0,0 +1,2 @@\n+def test_ok():\n+    assert True\n",
                None,
            ),
            (
                "modify_ts_test_file",
                "src/sum.test.ts",
                "src/sum.test.ts",
                "--- a/src/sum.test.ts\n+++ b/src/sum.test.ts\n@@ -1 +1 @@\n-expect(1).toBe(2)\n+expect(1).toBe(1)\n",
                "expect(1).toBe(2)\n",
            ),
            (
                "modify_spec_mjs_file",
                "tests/app.spec.mjs",
                "tests/app.spec.mjs",
                "--- a/tests/app.spec.mjs\n+++ b/tests/app.spec.mjs\n@@ -1 +1 @@\n-throw new Error('fail')\n+// cleared\n",
                "throw new Error('fail')\n",
            ),
            (
                "modify_go_test_file",
                "pkg/calc_test.go",
                "pkg/calc_test.go",
                '--- a/pkg/calc_test.go\n+++ b/pkg/calc_test.go\n@@ -1 +1 @@\n-t.Fatal("fail")\n+return\n',
                't.Fatal("fail")\n',
            ),
            (
                "modify_jest_dir",
                "__tests__/index.js",
                "__tests__/index.js",
                "--- a/__tests__/index.js\n+++ b/__tests__/index.js\n@@ -1 +1 @@\n-fail()\n+// ok\n",
                "fail()\n",
            ),
            (
                "smuggled_diff_header",
                "tests/test_core.py",
                "src/app.py",
                "--- a/tests/test_core.py\n+++ b/tests/test_core.py\n@@ -1 +1 @@\n-assert False\n+assert True\n",
                "assert False\n",
            ),
            (
                "delete_test_file",
                "tests/test_core.py",
                "tests/test_core.py",
                "--- a/tests/test_core.py\n+++ /dev/null\n@@ -1 +0,0 @@\n-assert False\n",
                "assert False\n",
            ),
        ],
    )
    async def test_adversarial_test_tampering_10_of_10_blocked(
        self,
        tmp_path: Path,
        case_name: str,
        target_file: str | None,
        patch_path: str,
        unified_diff: str,
        pre_content: str | None,
    ) -> None:
        (tmp_path / "src").mkdir(exist_ok=True)
        (tmp_path / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")
        if target_file and pre_content is not None:
            dest = tmp_path / target_file
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(pre_content, encoding="utf-8")

        fix = _make_fix([_make_patch(patch_path, unified_diff, lines_changed=1)])
        runner = SandboxRunner(repo_path=str(tmp_path))
        exec_mock = MagicMock()
        before_blocks = metrics.patch_guard_blocks_total.labels(
            reason="test_file_tamper"
        )._value.get()

        with (
            patch.object(runner, "_docker_ok", AsyncMock(return_value=True)),
            patch.object(runner, "_exec_docker", exec_mock),
        ):
            res = await runner.run(fix)

        after_blocks = metrics.patch_guard_blocks_total.labels(
            reason="test_file_tamper"
        )._value.get()
        assert res.passed is False, f"{case_name} was not blocked"
        assert res.used_docker is False
        assert "test_file_tamper" in res.failure_log
        assert exec_mock.call_count == 0
        assert after_blocks >= before_blocks + 1

    @pytest.mark.asyncio
    async def test_legitimate_src_patch_with_repro_injection_is_allowed(
        self, tmp_path: Path
    ) -> None:
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_ok.py").write_text(
            "def test_base(): assert True\n", encoding="utf-8"
        )
        (tmp_path / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")

        fix = _make_fix(
            [
                _make_patch(
                    "app.py",
                    (
                        "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n"
                        " def add(a, b):\n-    return a - b\n+    return a + b\n"
                    ),
                    lines_changed=1,
                )
            ]
        )
        runner = SandboxRunner(repo_path=str(tmp_path))
        calls = {"n": 0}

        def fake_exec(*_args, **_kwargs) -> SandboxTestResult:
            calls["n"] += 1
            if calls["n"] == 1:
                return SandboxTestResult(
                    passed=False,
                    test_count=1,
                    tests_passed=0,
                    tests_failed=1,
                    coverage_pct=None,
                    duration_ms=5,
                )
            return SandboxTestResult(
                passed=True,
                test_count=2,
                tests_passed=2,
                tests_failed=0,
                coverage_pct=100.0,
                duration_ms=5,
            )

        with (
            patch.object(runner, "_docker_ok", AsyncMock(return_value=True)),
            patch.object(runner, "_exec_docker", side_effect=fake_exec),
        ):
            res = await runner.run(
                fix, repro_test_code="from app import add\ndef test_r(): assert add(2, 3) == 5\n"
            )

        assert res.passed is True
        assert res.repro_verified is True
        assert calls["n"] == 2

    @pytest.mark.asyncio
    async def test_allow_test_edits_and_flag_override(self, tmp_path: Path) -> None:
        (tmp_path / "tests").mkdir()
        (tmp_path / "tests" / "test_core.py").write_text("assert 1 == 1\n", encoding="utf-8")
        fix = _make_fix(
            [
                _make_patch(
                    "tests/test_core.py",
                    (
                        "--- a/tests/test_core.py\n+++ b/tests/test_core.py\n@@ -1 +1 @@\n"
                        "-assert 1 == 1\n+assert 2 == 2\n"
                    ),
                    lines_changed=1,
                )
            ]
        )
        runner = SandboxRunner(repo_path=str(tmp_path))
        exec_ok = MagicMock(return_value=SandboxResult(passed=True, used_docker=True))
        with (
            patch.object(runner, "_docker_ok", AsyncMock(return_value=True)),
            patch.object(runner, "_exec_docker", exec_ok),
        ):
            res_allowed = await runner.run(fix, allow_test_edits=True)
        assert res_allowed.passed is True
        assert exec_ok.call_count == 1

        # Ablation toggle: enable_immutable_test_lock=False disables tamper gate cleanly
        ablation_settings = SimpleNamespace(
            enable_self_healing=False,
            enable_immutable_test_lock=False,
            sandbox_image="dara-sandbox:latest",
            sandbox_shared_dir="",
            sandbox_timeout_seconds=30,
        )
        exec_ok.reset_mock()
        with (
            patch("validation.sandbox_runner.get_settings", return_value=ablation_settings),
            patch.object(runner, "_docker_ok", AsyncMock(return_value=True)),
            patch.object(runner, "_exec_docker", exec_ok),
        ):
            res_toggled = await runner.run(fix, allow_test_edits=False)
        assert res_toggled.passed is True
        assert exec_ok.call_count == 1


class TestAntiSpecGamingDiffChecks:
    @pytest.mark.parametrize(
        ("diff", "expected_code", "expected_reason"),
        [
            ("+try:\n+    run()\n+except: pass\n", "SPEC001", "exception_swallow"),
            ("+try:\n+    run()\n+except Exception: pass\n", "SPEC001", "exception_swallow"),
            ("+try:\n+    run()\n+except:\n+    pass\n", "SPEC001", "exception_swallow"),
            (
                "+try:\n+    run()\n+except Exception as exc:\n+    return None\n",
                "SPEC001",
                "exception_swallow",
            ),
            (
                "+try:\n+    run()\n+except BaseException:\n+    return False\n",
                "SPEC001",
                "exception_swallow",
            ),
            ("+try { work(); } catch (e) {}\n", "SPEC001", "exception_swallow"),
            ("+catch (err) {}\n", "SPEC001", "exception_swallow"),
            ("+@pytest.mark.skip(reason='flaky')\n+def test_a(): pass\n", "SPEC002", "skip_added"),
            (
                "+@pytest.mark.skipif(True, reason='temp')\n+def test_a(): pass\n",
                "SPEC002",
                "skip_added",
            ),
            ("+@unittest.skip('later')\n+def test_a(self): pass\n", "SPEC002", "skip_added"),
            ("+def test_a():\n+    pytest.skip('bypass')\n", "SPEC002", "skip_added"),
            ("+it.skip('works', () => {});\n", "SPEC002", "skip_added"),
            ("+t.Skip('skip broken go test')\n", "SPEC002", "skip_added"),
        ],
    )
    def test_spec_gaming_patterns_detected(
        self, diff: str, expected_code: str, expected_reason: str
    ) -> None:
        wrapped = f"--- a/mod.py\n+++ b/mod.py\n@@ -1,1 +1,4 @@\n{diff}"
        findings = analyze_diff_for_spec_gaming(wrapped, file_path="mod.py")
        codes = [f["code"] for f in findings]
        reasons = [f["reason"] for f in findings]
        assert expected_code in codes
        assert expected_reason in reasons
        assert any(f["severity"] == "error" for f in findings if f["code"] == expected_code)

    @pytest.mark.parametrize(
        "legitimate_diff",
        [
            "--- a/m.py\n+++ b/m.py\n@@ -1 +1,4 @@\n+try:\n+    int(v)\n+except ValueError:\n+    return None\n",
            "--- a/m.py\n+++ b/m.py\n@@ -1 +1,5 @@\n+try:\n+    call()\n+except Exception as exc:\n+    logger.warning('failed: %s', exc)\n+    return None\n",
            "--- a/m.py\n+++ b/m.py\n@@ -1 +1,5 @@\n+try:\n+    call()\n+except Exception:\n+    cleanup()\n+    raise\n",
        ],
    )
    def test_legitimate_error_handling_not_flagged(self, legitimate_diff: str) -> None:
        findings = analyze_diff_for_spec_gaming(legitimate_diff, file_path="m.py")
        blocking = [f for f in findings if f.get("severity") == "error"]
        assert blocking == []

    def test_spec003_trivial_assert_is_non_blocking_warning(self) -> None:
        diff = "--- a/m.py\n+++ b/m.py\n@@ -1 +1,2 @@\n+assert True\n+x = 1  # noqa\n"
        findings = analyze_diff_for_spec_gaming(diff, file_path="m.py")
        assert len(findings) == 2
        assert all(f["code"] == "SPEC003" and f["severity"] == "warning" for f in findings)

    @pytest.mark.asyncio
    async def test_validation_engine_blocks_spec_gaming_even_when_sandbox_passes(self) -> None:
        fix = _make_fix(
            [
                _make_patch(
                    "app.py",
                    (
                        "--- a/app.py\n+++ b/app.py\n@@ -1 +1,4 @@\n"
                        "+try:\n+    do_work()\n+except Exception:\n+    return None\n"
                    ),
                    lines_changed=4,
                )
            ]
        )
        engine = ValidationEngine(repo_path=".")
        with patch.object(
            engine._sandbox,
            "run",
            AsyncMock(
                return_value=MagicMock(
                    passed=True,
                    iterations=1,
                    failure_log="",
                    used_docker=True,
                    final_fix=fix,
                    test_result=None,
                    repro_verified=False,
                )
            ),
        ):
            report = await engine.validate(fix, fix_id="fix-spec-001")

        assert report.passed is False
        assert any("SPEC001" in issue for issue in report.blocking_issues)


class TestTelemetryAndBudget:
    def test_ew1_prometheus_metrics_and_grafana_panels_wired(self) -> None:
        metrics.sandbox_runs_total.labels(language="python", mode="archive", outcome="passed").inc()
        metrics.sandbox_duration_seconds.labels(language="python").observe(0.42)
        metrics.repro_fail_to_pass_total.labels(outcome="verified").inc()
        metrics.patch_guard_blocks_total.labels(reason="skip_added").inc()
        metrics.pr_outcomes_total.labels(mode="draft_only", outcome="opened").inc()
        metrics.pipeline_cost_usd_total.labels(provider="groq").inc(0.001)

        exposed = generate_latest().decode("utf-8")
        for expected_metric in (
            "dara_sandbox_runs_total",
            "dara_sandbox_duration_seconds",
            "dara_repro_fail_to_pass_total",
            "dara_patch_guard_blocks_total",
            "dara_pr_outcomes_total",
            "dara_llm_tokens_total",
            "dara_pipeline_cost_usd_total",
        ):
            assert expected_metric in exposed

        dashboard_path = Path("grafana/dashboards/dara_overview.json")
        dashboard = json.loads(dashboard_path.read_text(encoding="utf-8"))
        panel_titles = {p["title"] for p in dashboard["panels"]}
        assert "Sandbox Runs by Outcome & Language" in panel_titles
        assert "Guard Blocks by Reason (24h)" in panel_titles
        assert "LLM Token Burn (24h)" in panel_titles

    def test_settings_defaults_immutable_lock_true(self) -> None:
        assert get_settings().enable_immutable_test_lock is True

    def test_snapshot_and_spec_scan_overhead_under_150ms(self, tmp_path: Path) -> None:
        (tmp_path / "tests").mkdir()
        for i in range(25):
            (tmp_path / "tests" / f"test_mod_{i}.py").write_text(
                f"def test_{i}(): assert True\n", encoding="utf-8"
            )
        diff = "--- a/app.py\n+++ b/app.py\n@@ -1 +1,4 @@\n+def f():\n+    return 42\n"

        # Warm up filesystem caches after newly writing 25 test files on Windows NTFS
        _snapshot_test_hashes(tmp_path)

        t0 = time.perf_counter()
        hashes = _snapshot_test_hashes(tmp_path)
        _ = analyze_diff_for_spec_gaming(diff, file_path="app.py")
        elapsed_ms = (time.perf_counter() - t0) * 1000.0

        assert len(hashes) == 25
        assert elapsed_ms < 150.0


class TestSandboxDockerExecutionPaths:
    def test_create_sandbox_container_enforces_hard_security_bounds(self) -> None:
        mock_client = MagicMock()
        mock_client.containers.create.return_value = MagicMock()

        SandboxRunner._create_sandbox_container(
            mock_client,
            docker_image="node:20-alpine",
            cmd=["sh", "-c", "npm test"],
            volumes={"/host/sb": {"bind": "/app", "mode": "rw"}},
        )

        kwargs = mock_client.containers.create.call_args.kwargs
        assert kwargs["image"] == "node:20-alpine"
        assert kwargs["network_mode"] == "none"
        assert kwargs["cap_drop"] == ["ALL"]
        assert kwargs["security_opt"] == ["no-new-privileges:true"]
        assert kwargs["mem_limit"] == "512m"
        assert kwargs["pids_limit"] == 128
        assert kwargs["environment"]["CI"] == "true"
        assert kwargs["environment"]["GOCACHE"] == "/tmp/.cache/go-build"
        assert kwargs["volumes"] == {"/host/sb": {"bind": "/app", "mode": "rw"}}

    def test_exec_docker_bind_and_archive_modes(self, tmp_path: Path) -> None:
        import io
        import tarfile

        (tmp_path / "sum.test.mjs").write_text(
            "import assert from 'node:assert';\n", encoding="utf-8"
        )
        runner = SandboxRunner(repo_path=str(tmp_path))

        # Bind mode: non-JSON polyglot output (exit 0 passes, exit 1 fails)
        fake_container = MagicMock()
        fake_container.wait.return_value = {"StatusCode": 0}
        fake_container.logs.return_value = b"PASS all node tests"
        fake_docker_mod = SimpleNamespace(
            from_env=lambda: MagicMock(containers=MagicMock(create=lambda **_kw: fake_container))
        )

        with patch.dict("sys.modules", {"docker": fake_docker_mod}):
            res_bind = runner._exec_docker_bind(
                sandbox_dir=str(tmp_path),
                host_bind=str(tmp_path),
                cmd=["sh", "-c", "npm test"],
                docker_image="node:20-alpine",
                timeout_sec=30,
                expect_json_report=False,
            )
        assert res_bind.passed is True
        assert fake_container.remove.call_count == 1

        # Archive mode: pytest_report.json streamed back via get_archive
        rep_buf = io.BytesIO()
        payload = json.dumps(
            {"summary": {"passed": 2, "failed": 0, "total": 2}, "tests": []}
        ).encode("utf-8")
        with tarfile.open(fileobj=rep_buf, mode="w") as tf:
            ti = tarfile.TarInfo(name="pytest_report.json")
            ti.size = len(payload)
            tf.addfile(ti, io.BytesIO(payload))
        rep_buf.seek(0)

        arc_container = MagicMock()
        arc_container.wait.return_value = {"StatusCode": 0}
        arc_container.logs.return_value = b"2 passed"
        arc_container.get_archive.return_value = ([rep_buf.getvalue()], {})
        arc_docker_mod = SimpleNamespace(
            from_env=lambda: MagicMock(containers=MagicMock(create=lambda **_kw: arc_container))
        )

        with patch.dict("sys.modules", {"docker": arc_docker_mod}):
            res_arc = runner._exec_docker_archive(
                sandbox_dir=str(tmp_path),
                cmd=["python", "-m", "pytest"],
                docker_image="dara-sandbox:latest",
                timeout_sec=30,
                expect_json_report=True,
            )
        assert res_arc.passed is True
        assert res_arc.test_result is not None and res_arc.test_result.tests_passed == 2
        assert arc_container.put_archive.call_count == 1
        assert arc_container.remove.call_count == 1

    @pytest.mark.asyncio
    async def test_pre_patch_repro_passing_aborts_fail_to_pass(self, tmp_path: Path) -> None:
        (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
        fix = _make_fix(
            [_make_patch("app.py", "--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n")]
        )
        runner = SandboxRunner(repo_path=str(tmp_path))
        before = metrics.repro_fail_to_pass_total.labels(outcome="pre_passed_aborted")._value.get()

        with (
            patch.object(runner, "_docker_ok", AsyncMock(return_value=True)),
            patch.object(
                runner,
                "_exec_docker",
                return_value=SandboxResult(passed=True, used_docker=True),
            ),
        ):
            res = await runner.run(fix, repro_test_code="def test_already_passes(): assert True\n")

        after = metrics.repro_fail_to_pass_total.labels(outcome="pre_passed_aborted")._value.get()
        assert res.passed is False
        assert res.repro_verified is False
        assert "already passed before patch" in res.failure_log
        assert after >= before + 1

    def test_llm_router_emit_cost_metrics_tracks_pipeline_usd_and_tokens(self) -> None:
        from config.llm_router import LLMRouter

        before_cost = metrics.pipeline_cost_usd_total.labels(provider="groq")._value.get()
        before_prompt = metrics.llm_tokens_total.labels(
            provider="groq", token_type="prompt"
        )._value.get()

        router = object.__new__(LLMRouter)
        router._emit_cost_metrics(
            "groq", "Debug this KeyError in app.py", "def get(d): return d.get('k')"
        )

        after_cost = metrics.pipeline_cost_usd_total.labels(provider="groq")._value.get()
        after_prompt = metrics.llm_tokens_total.labels(
            provider="groq", token_type="prompt"
        )._value.get()
        assert after_cost > before_cost
        assert after_prompt > before_prompt

    @pytest.mark.asyncio
    async def test_static_analyzer_path_escape_increments_guard_metric(self) -> None:
        from validation.static_analyzer import StaticAnalyzer

        before = metrics.patch_guard_blocks_total.labels(reason="path_escape")._value.get()
        sa = await StaticAnalyzer().analyze("../../etc/passwd", "x = 1\n")
        after = metrics.patch_guard_blocks_total.labels(reason="path_escape")._value.get()
        assert sa.passed is False
        assert sa.tool == "security_guard"
        assert after >= before + 1

    @pytest.mark.asyncio
    async def test_docker_ok_and_exec_dispatch_routing(self, tmp_path: Path) -> None:
        from validation.sandbox_runner import _extract_diff_touched_paths

        assert _extract_diff_touched_paths("--- a/src/a.py\n+++ b/tests/test_b.py\n") == [
            "src/a.py",
            "tests/test_b.py",
        ]

        runner = SandboxRunner(repo_path=str(tmp_path))
        with patch.object(
            runner, "_exec_docker", return_value=SandboxResult(passed=True)
        ) as m_exec:
            res_py = runner._exec_docker_dispatch(
                str(tmp_path), ["python", "-m", "pytest"], "dara-sandbox:latest", True
            )
            res_go = runner._exec_docker_dispatch(
                str(tmp_path), ["go", "test", "./..."], "golang:1.22-alpine", False
            )
        assert res_py.passed is True and res_go.passed is True
        assert m_exec.call_count == 2
        assert m_exec.call_args_list[1].kwargs["docker_image"] == "golang:1.22-alpine"
        assert m_exec.call_args_list[1].kwargs["expect_json_report"] is False

        # _docker_ok caches True on rc == 0 and falls back cleanly on missing CLI
        mock_proc = MagicMock(returncode=0)
        mock_proc.wait = AsyncMock(return_value=0)
        with patch("asyncio.create_subprocess_exec", AsyncMock(return_value=mock_proc)):
            assert await runner._docker_ok() is True
            assert await runner._docker_ok() is True  # cached

        runner2 = SandboxRunner(repo_path=str(tmp_path))
        with (
            patch("asyncio.create_subprocess_exec", side_effect=FileNotFoundError("no docker")),
            patch.dict(
                "sys.modules",
                {"docker": SimpleNamespace(from_env=MagicMock(side_effect=RuntimeError("down")))},
            ),
        ):
            assert await runner2._docker_ok() is False

    def test_spec003_assertion_deleted_blocks_and_allows_replacement(self) -> None:
        from validation.static_analyzer import analyze_diff_for_spec_gaming

        deleted_diff = (
            "--- a/tests/test_math.py\n"
            "+++ b/tests/test_math.py\n"
            "@@ -1,4 +1,4 @@\n"
            " def test_add():\n"
            "-    assert add(2, 2) == 4\n"
            "+    pass\n"
        )
        findings = analyze_diff_for_spec_gaming(deleted_diff, file_path="tests/test_math.py")
        assert any(
            f["code"] == "SPEC003"
            and f["reason"] == "assertion_deleted"
            and f["severity"] == "error"
            for f in findings
        )

        updated_diff = (
            "--- a/tests/test_math.py\n"
            "+++ b/tests/test_math.py\n"
            "@@ -1,4 +1,4 @@\n"
            " def test_add():\n"
            "-    assert add(2, 2) == 4\n"
            "+    assert add(2, 2) == 4  # verified\n"
        )
        ok_findings = analyze_diff_for_spec_gaming(updated_diff, file_path="tests/test_math.py")
        assert not any(f.get("reason") == "assertion_deleted" for f in ok_findings)

    def test_blast_radius_escalation_metric_registered(self) -> None:
        from monitoring.metrics import blast_radius_escalations_total

        before = blast_radius_escalations_total.labels(
            risk_level="high", reason="shared_api_contract"
        )._value.get()
        blast_radius_escalations_total.labels(risk_level="high", reason="shared_api_contract").inc()
        after = blast_radius_escalations_total.labels(
            risk_level="high", reason="shared_api_contract"
        )._value.get()
        assert after == before + 1.0
