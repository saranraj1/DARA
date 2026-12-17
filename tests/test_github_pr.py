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


@pytest.mark.asyncio
async def test_create_pr_proof_carrying_dossier_and_attached_repro_test():
    with patch("output.github_pr.get_settings", return_value=_fake_settings()):
        creator = GitHubPRCreator()

    reqs: list[tuple[str, str, dict | None]] = []
    orig_b64 = base64.b64encode(b"def get_val(d, k):\n    return d[k]\n").decode()

    def _handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        reqs.append((request.method, request.url.path, body))
        p = request.url.path
        if p == "/repos/saranraj1/dara-sandbox-target" and request.method == "GET":
            return httpx.Response(200, json={"default_branch": "main"})
        if "/git/refs/heads/" in p and request.method == "GET":
            return httpx.Response(200, json={"object": {"sha": "a" * 64}})
        if "/git/commits/" in p and request.method == "GET":
            return httpx.Response(200, json={"tree": {"sha": "b" * 64}})
        if "/contents/" in p and request.method == "GET":
            return httpx.Response(200, json={"content": orig_b64})
        if p.endswith("/git/blobs") and request.method == "POST":
            return httpx.Response(201, json={"sha": f"blob_{len(reqs)}"})
        if p.endswith("/pulls") and request.method == "POST":
            return httpx.Response(
                201,
                json={
                    "number": 7,
                    "html_url": "https://github.com/saranraj1/dara-sandbox-target/pull/7",
                    "draft": True,
                },
            )
        return httpx.Response(201, json={"sha": "c" * 64})

    transport = httpx.MockTransport(_handler)
    real_async_client = httpx.AsyncClient
    diff = (
        "--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n"
        " def get_val(d, k):\n-    return d[k]\n+    return d.get(k)\n"
    )
    with patch(
        "httpx.AsyncClient", side_effect=lambda **kw: real_async_client(transport=transport, **kw)
    ):
        out = await creator.create_pr(
            repo_full_name="saranraj1/dara-sandbox-target",
            fix_id="deadbeef-1111-2222-3333-444455556666",
            error_class="KeyError",
            patches=[{"file_path": "app.py", "unified_diff": diff}],
            fix_explanation="Use dict.get to avoid KeyError",
            draft=True,
            verification_summary={
                "commit_sha": "f" * 64,
                "language": "python",
                "sandbox_image": "dara-sandbox:latest",
                "test_lock": "verified",
                "used_docker": True,
                "repro_verified": True,
                "tests_passed": 4,
                "test_count": 4,
                "blast_risk": "low",
                "llm_provider": "groq",
                "duration_s": 12.34,
                "cost_usd": 0.000125,
            },
            repro_test_code="def test_repro_keyerror():\n    assert True\n",
            attach_repro_test=True,
        )

    assert out is not None and out["pr_number"] == 7
    tree_req = next(b for m, u, b in reqs if m == "POST" and u.endswith("/git/trees"))
    assert tree_req is not None
    tree_paths = [item["path"] for item in tree_req["tree"]]
    assert "app.py" in tree_paths
    assert "tests/regressions/test_dara_deadbeef.py" in tree_paths

    pr_payload = next(b for m, u, b in reqs if m == "POST" and u.endswith("/pulls"))
    assert pr_payload is not None
    for expected in (
        f"**Base Commit SHA:** `{'f' * 64}`",
        "**Patch Diff SHA-256:**",
        "**Sandbox Image:** `dara-sandbox:latest`",
        "**Immutable Test Lock:** `verified`",
        "**Fail-to-Pass Verified:** `True`",
        "**LLM Provider:** `groq`",
        "**Pipeline Duration:** `12.34s`",
        "**Attributed Cost:** `$0.000125`",
        "**Attached Regression Test:** `tests/regressions/test_dara_deadbeef.py`",
    ):
        assert expected in pr_payload["body"]


@pytest.mark.asyncio
async def test_installation_token_rs256_jwt_exchange_and_distributed_pr(tmp_path):
    import jwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem_bytes = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    pem_file = tmp_path / "test_app.pem"
    pem_file.write_bytes(pem_bytes)
    public_key = private_key.public_key()

    captured_auth_headers: list[str] = []

    def _token_handler(request: httpx.Request) -> httpx.Response:
        captured_auth_headers.append(request.headers.get("Authorization", ""))
        if request.url.path.endswith("/access_tokens"):
            return httpx.Response(201, json={"token": "ghs_ephemeral_install_tok"})
        return httpx.Response(404, json={"message": "unexpected"})

    transport = httpx.MockTransport(_token_handler)
    real_async_client = httpx.AsyncClient
    fake_settings = _fake_settings(
        github_pat="",
        github_app_id="3400001",
        github_installation_id="1244001",
        resolved_pem_path=str(pem_file),
    )

    with (
        patch("output.github_pr.get_settings", return_value=fake_settings),
        patch(
            "httpx.AsyncClient",
            side_effect=lambda **kw: real_async_client(transport=transport, **kw),
        ),
    ):
        creator = GitHubPRCreator()
        tok = await creator._get_token()

    assert tok == "ghs_ephemeral_install_tok"
    assert len(captured_auth_headers) == 1
    bearer_jwt = captured_auth_headers[0].removeprefix("Bearer ")
    decoded = jwt.decode(bearer_jwt, public_key, algorithms=["RS256"])
    assert decoded["iss"] == "3400001"

    # Also test create_pr fail-closed guards (unsafe repo, missing token) + distributed cross-comments
    assert await creator.create_pr("../bad", "id1", "ValueError", [], "x") is None
    with patch(
        "output.github_pr.get_settings",
        return_value=_fake_settings(github_pat="", resolved_pem_path=""),
    ):
        creator_notok = GitHubPRCreator()
        assert await creator_notok.create_pr("org/repo", "id1", "ValueError", [], "x") is None

    cascade = SimpleNamespace(
        trace_id="trace-12345678", root_error_class="TimeoutError", root_service="api"
    )
    with (
        patch("output.github_pr.get_settings", return_value=_fake_settings()),
        patch.object(
            creator,
            "create_pr",
            AsyncMock(
                side_effect=[
                    {
                        "pr_url": "https://github.com/org/a/pull/1",
                        "pr_number": 1,
                        "branch": "b1",
                        "draft": True,
                    },
                    {
                        "pr_url": "https://github.com/org/b/pull/2",
                        "pr_number": 2,
                        "branch": "b2",
                        "draft": True,
                    },
                ]
            ),
        ),
        patch(
            "httpx.AsyncClient",
            side_effect=lambda **kw: real_async_client(
                transport=httpx.MockTransport(lambda _r: httpx.Response(201, json={"id": 99})), **kw
            ),
        ),
    ):
        prs = await creator.create_distributed_pr(
            cascade,
            {
                "api": {"repo_full_name": "org/a", "patches": []},
                "worker": {"repo_full_name": "org/b", "patches": []},
            },
        )
    assert len(prs) == 2
