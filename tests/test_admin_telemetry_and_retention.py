"""
Regression tests for EW-4 verification telemetry, admin APIs, retention cleanup,
and audited backend bug fixes.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from api.models.agent_schemas import Fix, PatchFile, ReviewResult, RootCauseResult
from api.routers.admin import RepoPolicyRequest, _extract_fix_telemetry
from context.ast_chunker import ASTChunker
from graph.fault_propagation import FaultCascade
from ingestion.otel_receiver import NormalisedSpan, SpanIngester
from monitoring.anomaly_detector import AnomalyAlertData, AnomalyDetector
from output.github_pr import GitHubPRCreator
from scripts.retention_cleanup import purge_qdrant_vectors
from storage.qdrant_client import ERROR_COLLECTION, QdrantStore
from validation.sandbox_runner import SandboxRunner
from validation.test_runner import TestRunResult


def test_extract_fix_telemetry_maps_sandbox_and_guard_fields():
    fix = SimpleNamespace(
        test_results={
            "sandbox": {"used_docker": True, "repro_verified": True, "iterations": 2},
            "stage_durations": {"context_ms": 120, "total_ms": 980},
        },
        semgrep_results={"guard_findings": [{"code": "S602", "message": "shell=True"}]},
        pr_url="https://github.com/org/repo/pull/12",
    )
    run = SimpleNamespace(run_metadata={}, sandbox_iterations=1)
    telem = _extract_fix_telemetry(fix, run)
    assert telem["sandbox_used_docker"] is True
    assert telem["repro_verified"] is True
    assert telem["sandbox_iterations"] == 2
    assert len(telem["guard_findings"]) == 1
    assert telem["stage_durations"]["total_ms"] == 980
    assert telem["pr_url"] == "https://github.com/org/repo/pull/12"


def test_repo_policy_request_allows_auto_pr():
    req = RepoPolicyRequest(repo_full_name="org/repo", repair_mode="auto_pr")
    assert req.repair_mode == "auto_pr"


@pytest.mark.asyncio
async def test_retention_cleanup_prunes_error_embeddings_and_closes_client():
    mock_qdrant = MagicMock()
    mock_qdrant.get_collections = AsyncMock(
        return_value=SimpleNamespace(collections=[SimpleNamespace(name=ERROR_COLLECTION)])
    )
    mock_qdrant.scroll = AsyncMock(return_value=([SimpleNamespace(id="vec-1")], None))
    mock_qdrant.delete = AsyncMock()
    mock_qdrant.close = AsyncMock()

    with patch("qdrant_client.AsyncQdrantClient", return_value=mock_qdrant):
        deleted = await purge_qdrant_vectors(
            cutoff=datetime.now(UTC),
            dry_run=False,
            error_ids=["vec-2"],
        )

    assert deleted == 2
    mock_qdrant.delete.assert_awaited_once()
    assert mock_qdrant.delete.call_args.kwargs["collection_name"] == ERROR_COLLECTION
    mock_qdrant.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_qdrant_upsert_error_embedding_adds_created_at_timestamp():
    store = QdrantStore.__new__(QdrantStore)
    client = MagicMock()
    client.upsert = AsyncMock()
    store._client = client

    await store.upsert_error_embedding("err-1", [0.1, 0.2], {"error_class": "KeyError"})
    points = client.upsert.call_args.kwargs["points"]
    assert len(points) == 1
    assert "created_at" in points[0].payload
    assert isinstance(points[0].payload["created_at"], float)


@pytest.mark.asyncio
async def test_otel_ingester_handles_batch_list_ids_and_fallback():
    ingester = SpanIngester()
    spans = [
        NormalisedSpan(
            trace_id="t1",
            span_id="s1",
            parent_span_id=None,
            service_name="svc-a",
            operation_name="GET /x",
            started_at=datetime.now(UTC),
            duration_ms=1,
            status_code="OK",
        ),
        NormalisedSpan(
            trace_id="t1",
            span_id="s2",
            parent_span_id="s1",
            service_name="svc-b",
            operation_name="GET /y",
            started_at=datetime.now(UTC),
            duration_ms=1,
            status_code="ERROR",
        ),
    ]

    class _FakePg:
        def __init__(self, batch_fn=None, span_fn=None):
            self._batch_fn = batch_fn
            self._span_fn = span_fn
            self.edges = []

        async def save_spans_batch(self, spans_arg):
            return await self._batch_fn(spans_arg)

        async def save_span(self, span_arg):
            return await self._span_fn(span_arg)

        async def upsert_topology_edge(self, *args, **kwargs):
            self.edges.append((args, kwargs))

    batch_pg = _FakePg(batch_fn=AsyncMock(return_value=["id-1", "id-2"]))
    with (
        patch.object(ingester, "_get_pg", return_value=batch_pg),
        patch.object(ingester, "_parse_simplified", return_value=(spans, [])),
    ):
        res = await ingester.ingest({"spans": []})
    assert res["ingested"] == 2

    # Force batch failure and verify per-span fallback executes
    span_mock = AsyncMock(return_value="ok")
    fallback_pg = _FakePg(
        batch_fn=AsyncMock(side_effect=RuntimeError("batch down")),
        span_fn=span_mock,
    )
    with (
        patch.object(ingester, "_get_pg", return_value=fallback_pg),
        patch.object(ingester, "_parse_simplified", return_value=(spans, [])),
    ):
        fallback_res = await ingester.ingest({"spans": []})
    assert fallback_res["ingested"] == 2
    assert span_mock.await_count == 2


@pytest.mark.asyncio
async def test_distributed_pr_handles_fault_cascade_without_root_error_class():
    creator = GitHubPRCreator()
    cascade = FaultCascade(
        trace_id="trace-12345678",
        root_service="svc-a",
        root_span_id="span-1",
        root_operation="GET /items",
        propagation_path=["svc-a"],
        affected_services=["svc-a"],
        non_error_services=[],
        total_span_count=2,
        error_span_count=1,
        root_error_message="boom",
        root_file_path="app.py",
        root_function="get_items",
        blame_confidence=0.9,
    )
    with patch.object(
        creator, "create_pr", new=AsyncMock(return_value={"pr_number": 1, "pr_url": "https://x"})
    ) as cp:
        res = await creator.create_distributed_pr(
            cascade,
            {"svc-a": {"repo_full_name": "org/repo", "patches": [], "fix_explanation": "fix"}},
        )
    assert len(res) == 1
    assert res[0]["service"] == "svc-a"
    assert res[0]["pr_number"] == 1
    assert cp.call_args.kwargs["error_class"] == "GET /items"


def test_ast_chunker_fallback_empty_source_preserves_lang_and_service():
    chunker = ASTChunker()
    chunks = chunker._fallback("src/main.rs", "", "rust", "billing-svc")
    assert len(chunks) == 1
    assert chunks[0].language == "rust"
    assert chunks[0].service == "billing-svc"


@pytest.mark.asyncio
async def test_anomaly_detector_notify_slack_uses_send_simple():
    detector = AnomalyDetector()
    alert = AnomalyAlertData(
        service_name="api",
        alert_type="error_spike",
        metric_name="error_rate",
        severity="critical",
        current_value=20.0,
        baseline_value=2.0,
        z_score=4.5,
        threshold=3.0,
        triggered_at=datetime.now(UTC),
    )
    mock_slack = MagicMock()
    mock_slack.send_simple = AsyncMock()
    detector._slack = mock_slack
    await detector._notify_slack(alert)
    mock_slack.send_simple.assert_awaited_once()


@pytest.mark.asyncio
async def test_sandbox_runner_preserves_last_test_result_on_failure():
    runner = SandboxRunner(repo_path=".")
    runner._max_iterations = 1
    tr = TestRunResult(
        passed=False,
        test_count=4,
        tests_passed=3,
        tests_failed=1,
        coverage_pct=80.0,
        duration_ms=120,
    )
    fix = Fix(
        error_id="e1",
        patches=[
            PatchFile(
                file_path="src/a.py",
                unified_diff="--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-a\n+b\n",
                lines_changed=1,
                change_description="x",
            )
        ],
        total_files_changed=1,
        total_lines_changed=1,
        fix_explanation="x",
        confidence_retained=0.8,
        regression_risk="low",
        strategy="llm_single_file",
        llm_provider="groq",
    )
    failed_res = SimpleNamespace(
        passed=False,
        failure_log="1 failed",
        iterations=1,
        used_docker=True,
        test_result=tr,
    )
    with (
        patch.object(runner, "_docker_ok", AsyncMock(return_value=True)),
        patch.object(runner, "_run_in_docker", AsyncMock(return_value=failed_res)),
    ):
        res = await runner.run(fix, language="python")
    assert res.passed is False
    assert res.test_result is tr


@pytest.mark.asyncio
async def test_orchestrator_post_template_stages_populates_verification_summary():
    from agents.orchestrator import Orchestrator, PipelineResult
    from validation.engine import ValidationReport

    mock_pg = MagicMock()
    mock_pg.update_fix_validation = AsyncMock()
    mock_pg.update_fix_outcome = AsyncMock()
    mock_pg.update_error_status = AsyncMock()
    mock_pg.save_fix = AsyncMock(return_value="fix-1")
    orch = Orchestrator(postgres=mock_pg, redis=None, llm_router=MagicMock(), repo_path=".")
    orch._run_t0 = 0.0
    orch._run_cost_start = 0.0

    fix = Fix(
        error_id="e1",
        patches=[
            PatchFile(
                file_path="src/a.py",
                unified_diff="--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-a\n+b\n",
                lines_changed=1,
                change_description="fix",
            )
        ],
        total_files_changed=1,
        total_lines_changed=1,
        fix_explanation="fixed",
        confidence_retained=0.95,
        regression_risk="low",
        strategy="llm_single_file",
        llm_provider="groq",
    )
    rc = RootCauseResult(
        immediate_cause="err",
        root_cause="root",
        confidence=0.95,
        evidence_quality="high",
        files_to_change=["src/a.py"],
        suggested_strategy="llm_single_file",
        reasoning_trace="ok",
    )
    val_report = ValidationReport(
        fix_id="fix-1",
        passed=True,
        sandbox_passed=True,
        sandbox_iterations=1,
        sandbox_used_docker=True,
        repro_verified=True,
        test_results=TestRunResult(
            passed=True,
            test_count=3,
            tests_passed=3,
            tests_failed=0,
            coverage_pct=90.0,
            duration_ms=50,
        ),
    )
    rev_res = ReviewResult(
        quality_score=0.95,
        correctness_passes=True,
        security_passes=True,
        overall_recommendation="approve",
        rejection_reason=None,
        reviewer_notes="clean",
    )
    orch._builder = MagicMock()
    orch._builder.build = AsyncMock(
        return_value=SimpleNamespace(
            erroring_file="src/a.py",
            erroring_code="pass",
            summary=lambda: "src/a.py",
        )
    )
    orch._debugger = MagicMock()
    orch._debugger.analyze = AsyncMock(return_value=rc)
    orch._fixer = MagicMock()
    orch._fixer.generate = AsyncMock(return_value=fix)
    orch._blast = MagicMock()
    orch._blast.analyze = AsyncMock(
        return_value=SimpleNamespace(
            risk_level="low",
            downstream_count=0,
            impacted_files=["src/a.py"],
            summary=lambda: "low (0 downstream)",
        )
    )
    orch._validator = MagicMock()
    orch._validator.validate = AsyncMock(return_value=val_report)
    orch._reviewer = MagicMock()
    orch._reviewer.review = AsyncMock(return_value=rev_res)
    orch._validate_with_security_retry = AsyncMock(return_value=(fix, val_report, [], 0))

    p_res = PipelineResult(error_id="e1", status="pending", stage_reached="start")
    out = await orch._run_post_template_stages(
        result=p_res,
        error={"id": "e1", "error_class": "KeyError", "message": "missing key", "service": "svc"},
        error_id="e1",
        policy={"repair_mode": "draft_only", "auto_merge_min_confidence": 0.99},
        repair_mode="draft_only",
    )
    assert out.verification_summary is not None
    assert out.verification_summary["used_docker"] is True
    assert out.verification_summary["repro_verified"] is True
    assert "stage_durations" in out.verification_summary


def test_admin_errors_fixes_and_policies_endpoints():
    import uuid

    from fastapi.testclient import TestClient

    from api.main import app
    from config.settings import get_settings

    settings = get_settings()
    err_id = uuid.uuid4()
    fix_id = uuid.uuid4()
    now = datetime.now(UTC)

    err_row = SimpleNamespace(
        id=err_id,
        error_class="KeyError",
        message="missing key",
        service="billing-api",
        severity="high",
        status="fixed",
        created_at=now,
        signature="sig-1",
        file_path="src/app.py",
        line_number=10,
        stack_trace="Traceback",
        environment="dev",
        source="manual",
        commit_sha="abc123",
        branch="main",
        deploy_id=None,
    )
    fix_row = SimpleNamespace(
        id=fix_id,
        error_id=err_id,
        strategy="llm_single_file",
        confidence=0.92,
        outcome="pending",
        files_changed=["src/app.py"],
        created_at=now,
        approved_at=None,
        lines_changed=2,
        validation_pass=True,
        reviewer_notes="clean diff",
        llm_provider_used="groq",
        coverage_delta=0.0,
        patch_content="--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n-x\n+y\n",
        test_results={
            "sandbox": {"used_docker": True, "repro_verified": True, "iterations": 1},
            "stage_durations": {"total_ms": 420},
        },
        semgrep_results={"guard_findings": []},
        pr_url="https://github.com/org/repo/pull/5",
    )
    run_row = SimpleNamespace(
        error_id=err_id, started_at=now, run_metadata={}, sandbox_iterations=1
    )
    audit_row = SimpleNamespace(
        action="fix_approved", actor="dara", extra_data={"comment": "ok"}, created_at=now
    )

    class _Res:
        def __init__(self, rows=None, single=None):
            self._rows = rows or []
            self._single = single

        def scalars(self):
            r = MagicMock()
            r.all.return_value = self._rows
            return r

        def all(self):
            return self._rows

        def scalar_one_or_none(self):
            return self._single

    class _FakeSess:
        def __init__(self, scalars_q, exec_q, get_map):
            self._scalars = list(scalars_q)
            self._execs = list(exec_q)
            self._get_map = get_map

        async def scalar(self, *_a, **_kw):
            return self._scalars.pop(0) if self._scalars else 0

        async def execute(self, *_a, **_kw):
            return self._execs.pop(0) if self._execs else _Res()

        async def get(self, model, _pk):
            return self._get_map.get(getattr(model, "__name__", ""))

    def _make_pg(scalars_q=None, exec_q=None, get_map=None):
        sess = _FakeSess(scalars_q or [], exec_q or [], get_map or {})
        ctx = MagicMock()
        ctx.__aenter__ = AsyncMock(return_value=sess)
        ctx.__aexit__ = AsyncMock(return_value=None)
        pg = MagicMock()
        pg.session.return_value = ctx
        pg.list_repo_policies = AsyncMock(return_value=[{"service_name": "billing-api"}])
        pg.upsert_repo_policy = AsyncMock(
            return_value={"service_name": "billing-api", "repair_mode": "auto_pr"}
        )
        return pg

    headers = {"X-Admin-Token": settings.admin_api_key}
    client = TestClient(app, raise_server_exceptions=False)

    # /admin/errors
    pg_errs = _make_pg(
        scalars_q=[1],
        exec_q=[_Res([err_row]), _Res([fix_row]), _Res([run_row])],
    )
    with patch("api.routers.admin.get_postgres", return_value=pg_errs):
        r1 = client.get("/api/v1/admin/errors", headers=headers)
    assert r1.status_code == 200
    assert r1.json()["items"][0]["sandbox_used_docker"] is True
    assert r1.json()["items"][0]["repro_verified"] is True

    # /admin/errors/{id}
    pg_err_det = _make_pg(
        scalars_q=[1],
        exec_q=[_Res([fix_row]), _Res(single=run_row)],
        get_map={"Error": err_row},
    )
    with patch("api.routers.admin.get_postgres", return_value=pg_err_det):
        r2 = client.get(f"/api/v1/admin/errors/{err_id}", headers=headers)
    assert r2.status_code == 200
    assert r2.json()["pr_url"] == "https://github.com/org/repo/pull/5"

    # /admin/fixes
    pg_fixes = _make_pg(
        scalars_q=[1],
        exec_q=[_Res([(fix_row, "KeyError", "billing-api")]), _Res([run_row])],
    )
    with patch("api.routers.admin.get_postgres", return_value=pg_fixes):
        r3 = client.get("/api/v1/admin/fixes", headers=headers)
    assert r3.status_code == 200
    assert r3.json()["items"][0]["stage_durations"]["total_ms"] == 420

    # /admin/fixes/{id}
    pg_fix_det = _make_pg(
        exec_q=[_Res(single=run_row), _Res([audit_row])],
        get_map={"Fix": fix_row, "Error": err_row},
    )
    with patch("api.routers.admin.get_postgres", return_value=pg_fix_det):
        r4 = client.get(f"/api/v1/admin/fixes/{fix_id}", headers=headers)
    assert r4.status_code == 200
    assert r4.json()["sandbox_iterations"] == 1

    # /admin/policies GET + PUT auto_pr
    pg_pol = _make_pg()
    with patch("api.routers.admin.get_postgres", return_value=pg_pol):
        r5 = client.get("/api/v1/admin/policies", headers=headers)
        r6 = client.put(
            "/api/v1/admin/policies/billing-api",
            headers=headers,
            json={"repo_full_name": "org/repo", "repair_mode": "auto_pr"},
        )
    assert r5.status_code == 200 and r5.json()["count"] == 1
    assert r6.status_code == 200


def test_fixes_approve_splits_multifile_diff_and_records_pattern_memory():
    import uuid

    from fastapi.testclient import TestClient

    from api.main import app
    from config.settings import get_settings

    settings = get_settings()
    fix_id = str(uuid.uuid4())
    err_id = str(uuid.uuid4())
    fix_row = SimpleNamespace(
        id=fix_id,
        error_id=err_id,
        outcome="pending",
        confidence=0.91,
        strategy="llm_multi_file",
        files_changed=["src/a.py", "src/b.py"],
        patch_content=(
            "--- a/src/a.py\n+++ b/src/a.py\n@@ -1 +1 @@\n-a\n+b\n\n---\n\n"
            "--- a/src/b.py\n+++ b/src/b.py\n@@ -1 +1 @@\n-c\n+d\n"
        ),
        pr_url=None,
    )
    err_row = SimpleNamespace(id=err_id, error_class="ValueError", service="svc")
    sess = MagicMock()
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=sess)
    ctx.__aexit__ = AsyncMock(return_value=None)
    pg = MagicMock()
    pg.session.return_value = ctx
    pg.get_fix = AsyncMock(return_value=fix_row)
    pg.get_error = AsyncMock(return_value=err_row)
    pg.update_fix_outcome = AsyncMock()

    mock_creator = MagicMock()
    mock_creator.create_pr = AsyncMock(
        return_value={"pr_url": "https://github.com/org/repo/pull/9", "pr_number": 9}
    )
    mock_mem = MagicMock()
    mock_mem.record_success = AsyncMock()

    with (
        patch("api.routers.fixes.get_postgres", return_value=pg),
        patch("api.routers.fixes._resolve_repo", AsyncMock(return_value="org/repo")),
        patch("output.github_pr.GitHubPRCreator", return_value=mock_creator),
        patch("agents.memory.PatternMemory", return_value=mock_mem),
    ):
        client = TestClient(app, raise_server_exceptions=False)
        resp = client.post(
            f"/api/v1/fixes/{fix_id}/approve",
            headers={"X-Admin-Token": settings.admin_api_key},
            json={"create_pr": True, "reviewer_notes": "looks good"},
        )
    assert resp.status_code == 202
    sent_patches = mock_creator.create_pr.call_args.kwargs["patches"]
    assert [p["file_path"] for p in sent_patches] == ["src/a.py", "src/b.py"]
    mock_mem.record_success.assert_awaited_once()


def test_go_repro_test_placed_in_matching_package_and_excluded_from_tamper_lock(tmp_path):
    repo = tmp_path / "gorepo"
    pkg_dir = repo / "pkg" / "mathutil"
    pkg_dir.mkdir(parents=True)
    (repo / "go.mod").write_text("module example.com/app\n\ngo 1.22\n", encoding="utf-8")
    (pkg_dir / "avg.go").write_text(
        "package mathutil\n\nfunc FirstValue(nums []int) int {\n\treturn nums[0]\n}\n",
        encoding="utf-8",
    )
    runner = SandboxRunner(repo_path=str(repo))
    sb_dir = tmp_path / "sb"
    sb_dir.mkdir()
    fix = Fix(
        error_id="go-1",
        patches=[
            PatchFile(
                file_path="pkg/mathutil/avg.go",
                unified_diff=(
                    "--- a/pkg/mathutil/avg.go\n"
                    "+++ b/pkg/mathutil/avg.go\n"
                    "@@ -1,5 +1,8 @@\n"
                    " package mathutil\n \n"
                    " func FirstValue(nums []int) int {\n"
                    "+\tif len(nums) == 0 {\n"
                    "+\t\treturn 0\n"
                    "+\t}\n"
                    " \treturn nums[0]\n }\n"
                ),
                lines_changed=3,
                change_description="guard empty slice",
            )
        ],
        total_files_changed=1,
        total_lines_changed=3,
        fix_explanation="guard empty slice",
        confidence_retained=0.9,
        regression_risk="low",
        strategy="null_reference",
        llm_provider="groq",
    )
    repro_go = 'package mathutil\n\nimport "testing"\n\nfunc TestFirst(t *testing.T) {}\n'
    runner._prepare_sandbox(
        str(sb_dir), fix, repro_test_code=repro_go, repro_filename="dara_repro_test.go"
    )
    assert (sb_dir / "pkg" / "mathutil" / "dara_repro_test.go").exists()
    assert not (sb_dir / "dara_repro_test.go").exists()


@pytest.mark.asyncio
async def test_audit_logger_record_and_background():
    from storage.audit import AuditLogger

    pg = MagicMock()
    pg.log_audit_event = AsyncMock(return_value="audit-1")

    al = AuditLogger(postgres=pg)
    rid = await al.record(action="policy_updated", actor="dara", resource_type="policy")
    al.record_background(action="bg_event", actor="dara")
    await asyncio.sleep(0)
    assert rid == "audit-1"
    pg.log_audit_event.assert_awaited()
