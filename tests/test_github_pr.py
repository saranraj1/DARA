"""Unit and Stage 12 integration tests for GitHubPRCreator and Orchestrator PR gating."""

from __future__ import annotations

import base64
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

from api.models.agent_schemas import Fix, PatchFile, ReviewResult, RootCauseResult
from output.github_pr import GitHubPRCreator


def _fake_settings(**overrides):
    base = {
        "github_pat": "ghp_test_token",
        "github_app_id": "123",
        "github_installation_id": "456",
        "resolved_pem_path": "",
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_apply_unified_diff_existing_prefixless_and_new_file():
    existing_diff = (
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1,2 +1,4 @@\n"
        " def div(a, b):\n"
        "+    if b == 0:\n"
        "+        return 0\n"
        "     return a / b\n"
    )
    out = GitHubPRCreator._apply_unified_diff_to_text(
        "def div(a, b):\n    return a / b\n",
        existing_diff,
        "calc.py",
        file_exists=True,
    )
    assert out is not None
    assert "if b == 0:" in out

    # Prefixless diff (-p0 fallback)
    prefixless_diff = (
        "--- calc.py\n"
        "+++ calc.py\n"
        "@@ -1,2 +1,4 @@\n"
        " def div(a, b):\n"
        "+    if b == 0:\n"
        "+        return 0\n"
        "     return a / b\n"
    )
    out_p0 = GitHubPRCreator._apply_unified_diff_to_text(
        "def div(a, b):\n    return a / b\n",
        prefixless_diff,
        "calc.py",
        file_exists=True,
    )
    assert out_p0 is not None
    assert "if b == 0:" in out_p0

    # Brand new file (404 remote / file_exists=False)
    new_diff = "--- /dev/null\n+++ b/pkg/helper.py\n@@ -0,0 +1,2 @@\n+def ok():\n+    return True\n"
    out_new = GitHubPRCreator._apply_unified_diff_to_text(
        "",
        new_diff,
        "pkg/helper.py",
        file_exists=False,
    )
    assert out_new is not None
    assert "def ok():" in out_new


@pytest.mark.asyncio
async def test_create_pr_draft_and_existing_422_reuse():
    with patch("output.github_pr.get_settings", return_value=_fake_settings()):
        creator = GitHubPRCreator()

    reqs: list[tuple[str, str, dict | None]] = []
    orig_b64 = base64.b64encode(b"def div(a, b):\n    return a / b\n").decode()

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        reqs.append((request.method, request.url.path, body))
        p = request.url.path
        if p == "/repos/org/repo" and request.method == "GET":
            return httpx.Response(200, json={"default_branch": "main"})
        if "/git/refs/heads/" in p and request.method == "GET":
            return httpx.Response(200, json={"object": {"sha": "base_sha"}})
        if "/git/commits/" in p and request.method == "GET":
            return httpx.Response(200, json={"tree": {"sha": "tree_sha"}})
        if "/contents/" in p and request.method == "GET":
            return httpx.Response(200, json={"content": orig_b64})
        if p.endswith("/pulls") and request.method == "POST":
            return httpx.Response(
                201,
                json={
                    "number": 42,
                    "html_url": "https://github.com/org/repo/pull/42",
                    "draft": True,
                },
            )
        return httpx.Response(201, json={"sha": "new_sha"})

    transport = httpx.MockTransport(_handler)
    real_async_client = httpx.AsyncClient
    diff = (
        "--- a/calc.py\n"
        "+++ b/calc.py\n"
        "@@ -1,2 +1,4 @@\n"
        " def div(a, b):\n"
        "+    if b == 0:\n"
        "+        return 0\n"
        "     return a / b\n"
    )
    with patch(
        "httpx.AsyncClient", side_effect=lambda **kw: real_async_client(transport=transport, **kw)
    ):
        out = await creator.create_pr(
            repo_full_name="org/repo",
            fix_id="abcdef12-0000-0000-0000-000000000000",
            error_class="ZeroDivisionError",
            patches=[{"file_path": "calc.py", "unified_diff": diff}],
            fix_explanation="Guard zero denominator",
            draft=True,
            verification_summary={
                "used_docker": True,
                "repro_verified": True,
                "tests_passed": 3,
                "test_count": 3,
                "blast_risk": "low",
            },
        )

    assert out == {
        "pr_url": "https://github.com/org/repo/pull/42",
        "pr_number": 42,
        "branch": "dara/fix-zerodivisionerror-abcdef12",
        "draft": True,
    }
    pr_payload = next(b for m, u, b in reqs if m == "POST" and u.endswith("/pulls"))
    assert pr_payload is not None
    assert pr_payload["draft"] is True
    assert "### Verification Dossier" in pr_payload["body"]
    assert "`3/3`" in pr_payload["body"]

    # Verify HTTP 422 reuses existing open PR cleanly
    def _handler_422(request: httpx.Request) -> httpx.Response:
        p = request.url.path
        if p == "/repos/org/repo" and request.method == "GET":
            return httpx.Response(200, json={"default_branch": "main"})
        if "/git/refs/heads/" in p and request.method == "GET":
            return httpx.Response(200, json={"object": {"sha": "base_sha"}})
        if "/git/commits/" in p and request.method == "GET":
            return httpx.Response(200, json={"tree": {"sha": "tree_sha"}})
        if "/contents/" in p and request.method == "GET":
            return httpx.Response(200, json={"content": orig_b64})
        if p.endswith("/pulls") and request.method == "POST":
            return httpx.Response(422, json={"message": "A pull request already exists"})
        if p.endswith("/pulls") and request.method == "GET":
            return httpx.Response(
                200,
                json=[
                    {"number": 42, "html_url": "https://github.com/org/repo/pull/42", "draft": True}
                ],
            )
        return httpx.Response(201, json={"sha": "new_sha"})

    tr_422 = httpx.MockTransport(_handler_422)
    with patch(
        "httpx.AsyncClient", side_effect=lambda **kw: real_async_client(transport=tr_422, **kw)
    ):
        out_422 = await creator.create_pr(
            repo_full_name="org/repo",
            fix_id="abcdef12-0000-0000-0000-000000000000",
            error_class="ZeroDivisionError",
            patches=[{"file_path": "calc.py", "unified_diff": diff}],
            fix_explanation="Guard zero denominator",
            draft=True,
        )
    assert out_422 is not None and out_422["pr_number"] == 42


@pytest.mark.asyncio
async def test_orchestrator_stage12_blocks_pr_when_validation_failed():
    from agents.orchestrator import Orchestrator
    from context.builder import ContextBundle
    from graph.blast_radius import BlastRadiusReport
    from validation.engine import ValidationReport

    pg = MagicMock()
    pg.get_error = AsyncMock(
        return_value=SimpleNamespace(
            id="err-12",
            error_class="ZeroDivisionError",
            message="div by zero",
            stack_trace="tb",
            file_path="app.py",
            line_number=1,
            service="svc",
            severity="high",
            commit_sha=None,
            branch=None,
            trace_id=None,
        )
    )
    pg.get_repo_policy = AsyncMock(return_value=None)
    pg.update_error_status = AsyncMock()
    pg.save_fix = AsyncMock(return_value="fix-12")
    pg.update_fix_validation = AsyncMock()
    pg.update_fix_outcome = AsyncMock()
    pg.record_pipeline_run_completion = AsyncMock()

    redis = MagicMock()
    redis.set_pipeline_state = AsyncMock()
    redis.publish = AsyncMock()

    with (
        patch("agents.orchestrator.get_qdrant", return_value=MagicMock()),
        patch("agents.orchestrator.get_neo4j", return_value=MagicMock()),
    ):
        orch = Orchestrator(postgres=pg, redis=redis, llm_router=MagicMock(), repo_path=".")

    orch._memory.find_template = AsyncMock(return_value=None)
    orch._memory.record_success = AsyncMock()
    orch._memory.record_failure = AsyncMock()
    orch._builder.build = AsyncMock(
        return_value=ContextBundle(
            error_id="err-12",
            erroring_file="app.py",
            erroring_function=None,
            erroring_code=None,
        )
    )
    orch._debugger.analyze = AsyncMock(
        return_value=RootCauseResult(
            immediate_cause="div by zero",
            root_cause="missing guard",
            confidence=0.9,
            evidence_quality="high",
            files_to_change=["app.py"],
            suggested_strategy="llm_single_file",
            reasoning_trace="trace",
        )
    )
    fix = Fix(
        error_id="err-12",
        patches=[
            PatchFile(
                file_path="app.py",
                unified_diff="--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x\n+y\n",
                lines_changed=1,
                change_description="guard",
            )
        ],
        total_files_changed=1,
        total_lines_changed=1,
        fix_explanation="guard",
        confidence_retained=0.9,
        regression_risk="low",
        strategy="llm_single_file",
        llm_provider="groq",
    )
    orch._fixer.generate = AsyncMock(return_value=fix)
    orch._blast.analyze = AsyncMock(
        return_value=BlastRadiusReport(
            service="svc",
            modified_files=["app.py"],
            risk_level="low",
        )
    )
    # Validation FAILED while Reviewer approved with comments
    orch._validator.validate = AsyncMock(
        return_value=ValidationReport(
            fix_id="fix-12",
            passed=False,
            sandbox_passed=False,
            repro_verified=False,
        )
    )
    orch._reviewer.review = AsyncMock(
        return_value=ReviewResult(
            quality_score=0.7,
            correctness_passes=True,
            security_passes=True,
            overall_recommendation="approve_with_comments",
            rejection_reason=None,
            reviewer_notes="looks plausible",
            issues=[],
        )
    )
    orch._slack.notify_fix_ready = AsyncMock(return_value=False)
    orch._github.create_pr = AsyncMock(return_value={"pr_url": "https://github.com/x/y/pull/1"})

    res = await orch.run("err-12")
    assert res.status == "escalated"
    assert res.pr_url is None
    orch._github.create_pr.assert_not_awaited()
