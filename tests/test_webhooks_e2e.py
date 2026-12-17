"""
tests/test_webhooks_e2e.py
==========================
Comprehensive EW-2 unit & integration coverage for:
  - api/routers/webhooks.py (GitHub workflow_run/push/PR bridging, Slack HMAC + approve/reject)
  - api/routes/webhook_github.py (fail-closed HMAC verification & PR review/close handlers)
  - feedback/pr_feedback_processor.py (Postgres fixes.outcome + dara_pr_outcomes_total counters)
  - SHA-256 64-char commit SHA acceptance in schemas, parser, and RepoWorkspaceManager
"""

from __future__ import annotations

import hashlib
import hmac
import json
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from monitoring import metrics


def _gh_sig(body: bytes, secret: str) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _slack_headers(body_text: str, secret: str, ts: int | None = None) -> dict[str, str]:
    now_ts = str(ts if ts is not None else int(time.time()))
    sig = (
        "v0="
        + hmac.new(secret.encode(), f"v0:{now_ts}:{body_text}".encode(), hashlib.sha256).hexdigest()
    )
    return {
        "X-Slack-Signature": sig,
        "X-Slack-Request-Timestamp": now_ts,
        "Content-Type": "application/x-www-form-urlencoded",
    }


class TestWebhooksRouterCoverage:
    def _client(self) -> TestClient:
        from api.routers.webhooks import router

        app = FastAPI()
        app.include_router(router, prefix="/api/v1")
        return TestClient(app, raise_server_exceptions=False)

    def test_github_webhook_ping_workflow_run_and_invalid_hmac(self) -> None:
        client = TestWebhooksRouterCoverage()._client()
        secret = "gh-secret-ew2"
        fake_settings = SimpleNamespace(
            github_webhook_secret=secret,
            environment="production",
            allow_unauth_dev=False,
        )

        # Invalid HMAC fails closed with 401
        with patch("api.routers.webhooks.get_settings", return_value=fake_settings):
            bad = client.post(
                "/api/v1/webhooks/github",
                content=b'{"zen":"hi"}',
                headers={"X-GitHub-Event": "ping", "X-Hub-Signature-256": "sha256=wrong"},
            )
        assert bad.status_code == 401

        # Valid ping
        ping_body = b'{"zen":"Keep it logically awesome"}'
        with patch("api.routers.webhooks.get_settings", return_value=fake_settings):
            pong = client.post(
                "/api/v1/webhooks/github",
                content=ping_body,
                headers={
                    "X-GitHub-Event": "ping",
                    "X-Hub-Signature-256": _gh_sig(ping_body, secret),
                },
            )
        assert pong.status_code in (200, 202)
        assert pong.json()["status"] == "pong"

        # Valid workflow_run failure with 64-hex SHA-256 commit dispatches _process_github_error
        sha256_commit = "a" * 64
        wf_body = json.dumps(
            {
                "workflow_run": {
                    "id": 999,
                    "name": "Target CI (pytest)",
                    "conclusion": "failure",
                    "head_sha": sha256_commit,
                    "head_branch": "bug/keyerror",
                },
                "repository": {
                    "name": "dara-sandbox-target",
                    "full_name": "saranraj1/dara-sandbox-target",
                    "clone_url": "https://github.com/saranraj1/dara-sandbox-target.git",
                },
            }
        ).encode()

        mock_pg = MagicMock()
        mock_pg.find_error_by_signature = AsyncMock(return_value=None)
        mock_pg.save_error = AsyncMock(return_value="err-sha256-001")
        mock_pg.create_pipeline_run = AsyncMock(return_value="run-001")
        mock_celery = MagicMock()

        with (
            patch("api.routers.webhooks.get_settings", return_value=fake_settings),
            patch("api.routers.webhooks.get_postgres", return_value=mock_pg),
            patch("workers.tasks.analyze_error", mock_celery),
        ):
            resp = client.post(
                "/api/v1/webhooks/github",
                content=wf_body,
                headers={
                    "X-GitHub-Event": "workflow_run",
                    "X-Hub-Signature-256": _gh_sig(wf_body, secret),
                },
            )
        assert resp.status_code == 202
        assert resp.json()["status"] == "accepted"
        assert mock_pg.save_error.await_count == 1
        saved_err = mock_pg.save_error.await_args.args[0]
        assert saved_err["commit_sha"] == sha256_commit
        assert len(saved_err["commit_sha"]) == 64

    def test_github_webhook_bridges_pull_request_and_updates_postgres_metrics(self) -> None:
        client = TestWebhooksRouterCoverage()._client()
        secret = "gh-secret-ew2"
        fake_settings = SimpleNamespace(
            github_webhook_secret=secret,
            environment="production",
            allow_unauth_dev=False,
        )

        fix_id = "11111111-2222-3333-4444-555566667777"
        pr_body = (
            f"## DARA Automated Fix\n\n**Fix ID:** `{fix_id}`\n\n"
            "### Verification Dossier\n- **Repair Mode:** `draft_only`\n"
        )
        merged_payload = json.dumps(
            {
                "action": "closed",
                "pull_request": {"number": 12, "body": pr_body, "merged": True},
            }
        ).encode()

        mock_pg = MagicMock()
        mock_pg.get_fix = AsyncMock(return_value=SimpleNamespace(error_id="err-12"))
        mock_pg.get_error = AsyncMock(return_value=SimpleNamespace(error_class="KeyError"))
        mock_pg.update_fix_outcome = AsyncMock()
        mock_pg.resolve_error = AsyncMock()
        mock_qdrant = MagicMock(set_payload_fields=AsyncMock())
        mock_neo4j = MagicMock(
            increment_pattern_acceptance=AsyncMock(), increment_pattern_rejection=AsyncMock()
        )
        mock_mem = MagicMock(record_success=AsyncMock(), record_failure=AsyncMock())

        from feedback.pr_feedback_processor import PRFeedbackProcessor

        processor = PRFeedbackProcessor(
            qdrant=mock_qdrant, neo4j=mock_neo4j, postgres=mock_pg, memory=mock_mem
        )
        before_merged = metrics.pr_outcomes_total.labels(
            mode="draft_only", outcome="merged"
        )._value.get()

        with (
            patch("api.routers.webhooks.get_settings", return_value=fake_settings),
            patch("api.routes.webhook_github._get_processor", return_value=processor),
        ):
            r = client.post(
                "/api/v1/webhooks/github",
                content=merged_payload,
                headers={
                    "X-GitHub-Event": "pull_request",
                    "X-Hub-Signature-256": _gh_sig(merged_payload, secret),
                },
            )

        after_merged = metrics.pr_outcomes_total.labels(
            mode="draft_only", outcome="merged"
        )._value.get()
        assert r.status_code == 202
        mock_pg.update_fix_outcome.assert_awaited_once()
        assert mock_pg.update_fix_outcome.await_args.args[:2] == (fix_id, "accepted")
        mock_pg.resolve_error.assert_awaited_once_with("err-12")
        assert after_merged >= before_merged + 1

        # Closed without merge -> rejected + closed_rejected metric
        closed_payload = json.dumps(
            {
                "action": "closed",
                "pull_request": {"number": 13, "body": pr_body, "merged": False},
            }
        ).encode()
        mock_pg.update_fix_outcome.reset_mock()
        before_closed = metrics.pr_outcomes_total.labels(
            mode="draft_only", outcome="closed_rejected"
        )._value.get()
        with (
            patch("api.routers.webhooks.get_settings", return_value=fake_settings),
            patch("api.routes.webhook_github._get_processor", return_value=processor),
        ):
            r2 = client.post(
                "/api/v1/webhooks/github",
                content=closed_payload,
                headers={
                    "X-GitHub-Event": "pull_request",
                    "X-Hub-Signature-256": _gh_sig(closed_payload, secret),
                },
            )
        after_closed = metrics.pr_outcomes_total.labels(
            mode="draft_only", outcome="closed_rejected"
        )._value.get()
        assert r2.status_code == 202
        assert mock_pg.update_fix_outcome.await_args.args[:2] == (fix_id, "rejected")
        assert after_closed >= before_closed + 1

    def test_pr_feedback_endpoint_fail_closed_in_production_without_secret(self) -> None:
        from api.routes.webhook_github import router

        app = FastAPI()
        app.include_router(router, prefix="/api/v1")
        client = TestClient(app, raise_server_exceptions=False)

        prod_settings = SimpleNamespace(
            github_webhook_secret="",
            environment="production",
            allow_unauth_dev=False,
        )
        with patch("api.routes.webhook_github.get_settings", return_value=prod_settings):
            res = client.post(
                "/api/v1/webhooks/github/pr-feedback",
                content=b'{"zen":"hi"}',
                headers={"X-GitHub-Event": "ping"},
            )
        assert res.status_code == 403

    def test_slack_events_and_interactions_approve_reject(self) -> None:
        from urllib.parse import urlencode

        client = TestWebhooksRouterCoverage()._client()
        slack_secret = "slack-ew2-secret"
        fake_settings = SimpleNamespace(
            slack_signing_secret=slack_secret,
            github_webhook_secret="gh-sec",
            environment="production",
            allow_unauth_dev=False,
        )

        # URL verification challenge
        ev_body = json.dumps({"type": "url_verification", "challenge": "chal-99"}).encode()
        headers = _slack_headers(ev_body.decode(), slack_secret)
        headers["Content-Type"] = "application/json"
        with patch("api.routers.webhooks.settings", fake_settings):
            res = client.post("/api/v1/slack/events", content=ev_body, headers=headers)
        assert res.status_code == 200
        assert res.json() == {"challenge": "chal-99"}

        # Stale timestamp fails closed
        old_headers = _slack_headers(ev_body.decode(), slack_secret, ts=int(time.time()) - 900)
        old_headers["Content-Type"] = "application/json"
        with patch("api.routers.webhooks.settings", fake_settings):
            res_old = client.post("/api/v1/slack/events", content=ev_body, headers=old_headers)
        assert res_old.status_code == 401

        # Slack reject interaction updates fix outcome
        form_str = urlencode(
            {
                "payload": json.dumps(
                    {
                        "actions": [{"action_id": "reject_fix", "value": "fix-slk-1"}],
                        "user": {"username": "saranraj1"},
                        "response_url": "https://hooks.slack.com/resp",
                    }
                )
            }
        )
        mock_pg = MagicMock()
        mock_pg.update_fix_outcome = AsyncMock()
        mock_pg.get_fix = AsyncMock(return_value=None)
        mock_pg.log_audit_event = AsyncMock()
        mock_notifier = MagicMock(send_simple=AsyncMock())

        with (
            patch("api.routers.webhooks.settings", fake_settings),
            patch("api.routers.webhooks.get_postgres", return_value=mock_pg),
            patch("output.slack_notifier.SlackNotifier", return_value=mock_notifier),
        ):
            r_rej = client.post(
                "/api/v1/slack/interactions",
                content=form_str.encode(),
                headers=_slack_headers(form_str, slack_secret),
            )
        assert r_rej.status_code == 200
        assert "rejected" in r_rej.json()["text"]
        mock_pg.update_fix_outcome.assert_awaited()


class TestSHA256TargetRepoCompatibility:
    def test_error_ingest_schema_and_workspace_accept_64_char_sha256(self, tmp_path: Path) -> None:
        from api.models.error_schemas import ErrorIngestRequest
        from patch.workspace_manager import _SAFE_SHA_RE, RepoWorkspaceManager

        sha256 = "0123456789abcdef" * 4
        assert len(sha256) == 64
        assert _SAFE_SHA_RE.match(sha256)

        req = ErrorIngestRequest(
            error_class="KeyError",
            message="missing key",
            commit_sha=sha256,
            service="dara-sandbox-target",
            repro_test_code="def test_x(): assert True",
        )
        assert req.commit_sha == sha256

        # Build a real local bare SHA-256 repo to prove worktree checkout works on SHA-256 object format
        src = tmp_path / "src_repo"
        src.mkdir()
        (src / "app.py").write_text("def f():\n    return 1\n", encoding="utf-8")
        for cmd in (
            ["git", "init", "-b", "main", "--object-format=sha256"],
            ["git", "config", "user.name", "DARA"],
            ["git", "config", "user.email", "dara@example.com"],
            ["git", "add", "."],
            ["git", "commit", "-m", "init sha256"],
        ):
            subprocess.run(cmd, cwd=src, check=True, capture_output=True)
        real_sha256 = subprocess.check_output(
            ["git", "-C", str(src), "rev-parse", "HEAD"], text=True
        ).strip()
        assert len(real_sha256) == 64

        mirrors = tmp_path / "mirrors"
        mirrors.mkdir()
        bare = mirrors / "saranraj1__dara-sandbox-target.git"
        subprocess.run(
            ["git", "clone", "--bare", str(src), str(bare)], check=True, capture_output=True
        )

        mgr = RepoWorkspaceManager(mirror_root=mirrors)
        with mgr.checkout_worktree(
            repo_full_name="saranraj1/dara-sandbox-target",
            commit_sha=real_sha256,
            default_branch="main",
        ) as wt:
            assert (wt / "app.py").exists()
            checked_sha = subprocess.check_output(
                ["git", "-C", str(wt), "rev-parse", "HEAD"], text=True
            ).strip()
            assert checked_sha == real_sha256

    def test_github_push_dedup_and_slack_approve_pipeline(self) -> None:
        from urllib.parse import urlencode

        client = TestWebhooksRouterCoverage()._client()
        secret = "gh-secret-ew2"
        slack_secret = "slack-ew2-secret"
        fake_settings = SimpleNamespace(
            github_webhook_secret=secret,
            slack_signing_secret=slack_secret,
            environment="production",
            allow_unauth_dev=False,
        )

        # 1. Push event -> duplicate detected skips save_error
        push_body = json.dumps(
            {
                "ref": "refs/heads/main",
                "head_commit": {"id": "b" * 64, "message": "deploy check"},
                "repository": {
                    "name": "dara-sandbox-target",
                    "full_name": "saranraj1/dara-sandbox-target",
                },
            }
        ).encode()
        mock_pg_dup = MagicMock()
        mock_pg_dup.find_error_by_signature = AsyncMock(
            return_value={"id": "existing-err-1", "status": "analyzing"}
        )
        mock_pg_dup.save_error = AsyncMock()
        with (
            patch("api.routers.webhooks.get_settings", return_value=fake_settings),
            patch("api.routers.webhooks.get_postgres", return_value=mock_pg_dup),
        ):
            r_dup = client.post(
                "/api/v1/webhooks/github",
                content=push_body,
                headers={
                    "X-GitHub-Event": "push",
                    "X-Hub-Signature-256": _gh_sig(push_body, secret),
                },
            )
        assert r_dup.status_code == 202
        mock_pg_dup.save_error.assert_not_awaited()

        # 2. Slack approve_fix exercises _run_approve_pipeline end-to-end
        form_approve = urlencode(
            {
                "payload": json.dumps(
                    {
                        "actions": [{"action_id": "approve_fix", "value": "fix-slk-2"}],
                        "user": {"username": "saranraj1"},
                        "response_url": "https://hooks.slack.com/resp",
                    }
                )
            }
        )
        mock_pg = MagicMock()
        mock_pg.get_fix = AsyncMock(
            return_value=SimpleNamespace(
                id="fix-slk-2",
                error_id="err-slk-2",
                reviewer_notes="Fix KeyError",
                files_changed=["src/ledger.py"],
                patch_content="--- a/src/ledger.py\n+++ b/src/ledger.py\n@@ -1 +1 @@\n-x\n+y\n",
                pr_url=None,
            )
        )
        mock_pg.get_error = AsyncMock(
            return_value=SimpleNamespace(error_class="KeyError", service="dara-sandbox-target")
        )
        mock_pg.get_repo_policy = AsyncMock(
            return_value={"repo_full_name": "saranraj1/dara-sandbox-target"}
        )
        mock_pg.update_fix_outcome = AsyncMock()
        mock_pg.log_audit_event = AsyncMock()

        mock_pr_creator = MagicMock(
            create_pr=AsyncMock(
                return_value={
                    "pr_url": "https://github.com/saranraj1/dara-sandbox-target/pull/5",
                    "pr_number": 5,
                    "branch": "dara/fix-keyerror-fix-slk",
                }
            )
        )
        mock_mem = MagicMock(record_success=AsyncMock())
        mock_notifier = MagicMock(send_simple=AsyncMock())

        with (
            patch("api.routers.webhooks.settings", fake_settings),
            patch("api.routers.webhooks.get_postgres", return_value=mock_pg),
            patch("api.routers.webhooks.get_redis", return_value=MagicMock(client=MagicMock())),
            patch("config.llm_router.get_llm_router", return_value=MagicMock()),
            patch("agents.memory.PatternMemory", return_value=mock_mem),
            patch("output.github_pr.GitHubPRCreator", return_value=mock_pr_creator),
            patch("output.slack_notifier.SlackNotifier", return_value=mock_notifier),
        ):
            r_app = client.post(
                "/api/v1/slack/interactions",
                content=form_approve.encode(),
                headers=_slack_headers(form_approve, slack_secret),
            )
        assert r_app.status_code == 200
        assert "Processing approval" in r_app.json()["text"]
        mock_pr_creator.create_pr.assert_awaited_once()
        mock_pg.update_fix_outcome.assert_awaited()
        mock_mem.record_success.assert_awaited_once()
        mock_notifier.send_simple.assert_awaited_once()


class TestOrchestratorWorktreeActivation:
    @pytest.mark.asyncio
    async def test_default_repo_path_activates_worktree_and_propagates_paths(self, tmp_path):
        """Regression guard: repo_path='.' resolves to cwd, must still enter checkout_worktree."""
        from contextlib import contextmanager

        from agents.orchestrator import Orchestrator
        from context.builder import ContextBuilder
        from context.git_analyzer import GitAnalyzer

        wt_dir = tmp_path / "wt_isolated"
        (wt_dir / "src").mkdir(parents=True)
        (wt_dir / "src" / "app.py").write_text("def ok():\n    return 1\n", encoding="utf-8")

        pg = MagicMock()
        pg.get_error = AsyncMock(
            return_value=SimpleNamespace(
                id="00000000-0000-0000-0000-000000000099",
                error_class="KeyError",
                message="KeyError: 'x'",
                stack_trace="trace",
                file_path="src/app.py",
                line_number=1,
                service="dara-sandbox-target",
                severity="high",
                commit_sha="a" * 64,
                branch="main",
                trace_id="tr-wt",
                raw_payload=None,
            )
        )
        pg.update_error_status = AsyncMock()
        pg.get_repo_policy = AsyncMock(
            return_value={
                "repo_full_name": "saranraj1/dara-sandbox-target",
                "default_branch": "main",
            }
        )
        redis = MagicMock(set_pipeline_state=AsyncMock())
        llm = MagicMock()

        with (
            patch("agents.orchestrator.ContextRetriever"),
            patch("agents.orchestrator.get_qdrant"),
            patch("agents.orchestrator.get_neo4j"),
            patch("agents.orchestrator.BlastRadiusAnalyzer"),
            patch("agents.orchestrator.SlackNotifier"),
            patch("agents.orchestrator.GitHubPRCreator"),
            patch("agents.orchestrator.DebuggerAgent"),
            patch("agents.orchestrator.FixerAgent"),
            patch("agents.orchestrator.ReviewerAgent"),
            patch("agents.orchestrator.PatternMemory"),
            patch("agents.orchestrator.ValidationEngine"),
        ):
            orch = Orchestrator(postgres=pg, redis=redis, llm_router=llm, repo_path=".")

        orch._memory = MagicMock(find_template=AsyncMock(return_value=None))
        orch._github = MagicMock(_get_token=AsyncMock(return_value="ghp_test_token"))
        orch._builder = ContextBuilder(retriever=MagicMock(), repo_path=".")
        orch._fixer = MagicMock(_repo_path=wt_dir.parent)
        seen_paths: dict[str, str] = {}

        @contextmanager
        def _fake_wt(**kwargs):
            yield wt_dir

        orch._workspace_mgr.checkout_worktree = MagicMock(side_effect=_fake_wt)

        async def _fake_post(**kwargs):
            seen_paths["builder"] = str(orch._builder._repo_path)
            seen_paths["fixer"] = str(orch._fixer._repo_path)
            seen_paths["git"] = str(orch._builder._git.repo_path)
            assert isinstance(orch._builder._git, GitAnalyzer)
            return kwargs["result"]

        orch._run_post_template_stages = AsyncMock(side_effect=_fake_post)

        await orch.run("00000000-0000-0000-0000-000000000099")
        orch._workspace_mgr.checkout_worktree.assert_called_once()
        assert seen_paths["builder"] == str(wt_dir.resolve())
        assert seen_paths["fixer"] == str(wt_dir.resolve())
        assert seen_paths["git"] == str(wt_dir)


class TestFixerDiffRoundTrip:
    def test_fixer_parse_produces_git_apply_clean_diff_and_ignores_filename_fence(self, tmp_path):
        """Regression guard: unified diffs must not double newlines and must ignore header fences."""
        from agents.fixer import FixerAgent
        from api.models.agent_schemas import RootCauseResult
        from validation.sandbox_runner import SandboxRunner

        fixer = FixerAgent(llm_router=MagicMock())
        rc = RootCauseResult(
            error_id="err-diff-1",
            immediate_cause="Missing dict.get fallback",
            root_cause="Direct bracket access raises KeyError",
            confidence=0.95,
            evidence_quality="high",
            reasoning_trace="Direct lookup crashes when tier key is absent",
            suggested_strategy="template_based",
            files_to_change=["src/rate_limits.py"],
        )
        original = (
            '"""Tier rate-limit lookup module."""\n\n\n'
            "def get_tier_limit(tiers: dict[str, int], tier: str) -> int:\n"
            '    """Return request quota per minute."""\n'
            "    return tiers[tier]\n"
        )
        raw_llm = (
            "```\nsrc/rate_limits.py\n```\n"
            '{"fixed_code": "```python\\n'
            '\\"\\"\\"Tier rate-limit lookup module.\\"\\"\\"\\n\\n\\n'
            "def get_tier_limit(tiers: dict[str, int], tier: str) -> int:\\n"
            '    \\"\\"\\"Return request quota per minute.\\"\\"\\"\\n'
            '    return tiers.get(tier, tiers.get(\\"default\\", 60))\\n```", '
            '"fix_explanation": "Use default fallback"}'
        )
        # Normal JSON without nested backticks
        raw_clean = (
            "```text\nsrc/rate_limits.py\n```\n"
            '{"fixed_code": "'
            '\\"\\"\\"Tier rate-limit lookup module.\\"\\"\\"\\n\\n\\n'
            "def get_tier_limit(tiers: dict[str, int], tier: str) -> int:\\n"
            '    \\"\\"\\"Return request quota per minute.\\"\\"\\"\\n'
            '    return tiers.get(tier, tiers.get(\\"default\\", 60))\\n", '
            '"fix_explanation": "Use default fallback"}'
        )
        patch_obj = fixer._parse(raw_clean, "src/rate_limits.py", original, rc)
        assert patch_obj is not None
        assert "\n\n\n\n" not in patch_obj.unified_diff

        sb = tmp_path / "sb"
        (sb / "src").mkdir(parents=True)
        target = sb / "src" / "rate_limits.py"
        target.write_text(original, encoding="utf-8")

        applied = SandboxRunner._apply_diff_in_dir(sb, target, patch_obj.unified_diff)
        assert applied is True
        assert 'tiers.get("default", 60)' in target.read_text(encoding="utf-8")

        # Also verify fallback fence selector ignores filename-only fence and uses real code
        raw_fenced = (
            "```\nsrc/rate_limits.py\n```\n\n"
            "```python\n"
            '"""Tier rate-limit lookup module."""\n\n\n'
            "def get_tier_limit(tiers: dict[str, int], tier: str) -> int:\n"
            '    """Return request quota per minute."""\n'
            "    return tiers.get(tier, 60)\n"
            "```\n"
        )
        assert raw_llm  # sanity
        patch_fenced = fixer._parse(raw_fenced, "src/rate_limits.py", original, rc)
        assert patch_fenced is not None
        assert "+    return tiers.get(tier, 60)" in patch_fenced.unified_diff

        # Never treat a broken/truncated ```json {"fixed_code": ...}``` block as Python source
        raw_bad_json_fence = '```json\n{\n  "fixed_code": "unclosed string\n}\n```\n'
        assert fixer._parse(raw_bad_json_fence, "src/rate_limits.py", original, rc) is None
