"""
Integration tests for FastAPI routers, JWT lifecycle + revocation,
HITL fix approval/rejection validation, RepoWorkspaceManager path safety,
and SandboxRunner Fail-to-Pass verification.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient


class _InMemoryRedis:
    """Async in-memory Redis fake supporting set/get/setex/exists/publish/scan_iter/pipeline."""

    def __init__(self) -> None:
        self.kv: dict[str, str] = {}
        self.published: list[tuple[str, str]] = []

    @property
    def client(self):
        return self

    async def get(self, key: str):
        return self.kv.get(key)

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False):
        if nx and key in self.kv:
            return False
        self.kv[key] = value
        return True

    async def setex(self, key: str, ttl: int, value: str):
        self.kv[key] = value
        return True

    async def exists(self, key: str) -> int:
        return 1 if key in self.kv else 0

    async def ttl(self, key: str) -> int:
        return 60 if key in self.kv else -2

    async def publish(self, channel: str, payload) -> int:
        raw = json.dumps(payload) if isinstance(payload, dict) else str(payload)
        self.published.append((channel, raw))
        return 1

    async def scan_iter(self, match: str = "*", count: int = 100):
        prefix = match.rstrip("*")
        for k in list(self.kv.keys()):
            if k.startswith(prefix):
                yield k

    def pipeline(self, transaction: bool = False):
        redis_ref = self

        class _Pipe:
            def __init__(self) -> None:
                self._ops: list[tuple[str, tuple]] = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, *_args):
                return False

            def incr(self, key: str):
                self._ops.append(("incr", (key,)))

            def expire(self, key: str, ttl: int, nx: bool = False):
                self._ops.append(("expire", (key, ttl, nx)))

            def get(self, key: str):
                self._ops.append(("get", (key,)))

            def ttl(self, key: str):
                self._ops.append(("ttl", (key,)))

            async def execute(self):
                out = []
                for op, args in self._ops:
                    if op == "incr":
                        cur = int(redis_ref.kv.get(args[0], 0)) + 1
                        redis_ref.kv[args[0]] = str(cur)
                        out.append(cur)
                    elif op == "expire":
                        out.append(True)
                    elif op == "get":
                        out.append(redis_ref.kv.get(args[0]))
                    elif op == "ttl":
                        out.append(60 if args[0] in redis_ref.kv else -2)
                return out

        return _Pipe()


class _FakeSession:
    def __init__(self, scalar_val=0, rows=None) -> None:
        self._scalar_val = scalar_val
        self._rows = rows or []
        self.added: list[object] = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        return False

    async def scalar(self, *_args, **_kwargs):
        return self._scalar_val

    async def execute(self, *_args, **_kwargs):
        rows = self._rows

        class _Res:
            def scalars(self):
                class _S:
                    def all(self):
                        return rows

                return _S()

            def all(self):
                return rows

            def one(self):
                return SimpleNamespace(
                    total=0, active_raw=0, promo_raw=0, avg_success_rate=0.0, avg_times_used=0.0
                )

        return _Res()

    def add(self, obj):
        self.added.append(obj)

    async def rollback(self):
        return None


def _make_fake_postgres():
    pg = MagicMock()
    pg.get_pipeline_stats = AsyncMock(
        return_value={
            "total_errors": 2,
            "fixed": 1,
            "pending": 1,
            "escalated": 0,
            "avg_confidence": 0.9,
        }
    )
    pg.list_repo_policies = AsyncMock(return_value=[])
    pg.upsert_repo_policy = AsyncMock(side_effect=lambda p: {"id": str(uuid.uuid4()), **p})
    pg.session = lambda: _FakeSession()
    return pg


class TestAuthLifecycleAndAdminMiddleware:
    """Tests full JWT login -> /me -> /refresh -> /logout revocation through api.main.app."""

    def test_jwt_login_refresh_logout_revocation(self):
        from api.main import app
        from config.settings import get_settings

        settings = get_settings()
        fake_redis = _InMemoryRedis()
        fake_pg = _make_fake_postgres()

        with (
            patch("api.middleware.auth.get_settings", return_value=settings),
            patch("api.routers.auth.get_settings", return_value=settings),
            patch("api.routers.admin.get_settings", return_value=settings),
            patch("storage.redis_client.get_redis", return_value=fake_redis),
            patch("api.routers.admin.get_redis", return_value=fake_redis),
            patch("api.routers.admin.get_postgres", return_value=fake_pg),
            patch(
                "api.middleware.rate_limit.RateLimitMiddleware._get_redis",
                AsyncMock(return_value=fake_redis),
            ),
        ):
            client = TestClient(app, raise_server_exceptions=False)

            # Unauthenticated protected admin route fails closed
            unauth = client.get("/api/v1/admin/stats")
            assert unauth.status_code == 401

            # Login issues access + refresh tokens
            login_resp = client.post(
                "/api/v1/auth/login",
                json={"username": settings.admin_username, "password": settings.admin_password},
            )
            assert login_resp.status_code == 200
            tokens = login_resp.json()
            access_tok = tokens["access_token"]
            refresh_tok = tokens["refresh_token"]
            assert access_tok and refresh_tok

            # Refresh token cannot be used as API access token
            bad_use = client.get(
                "/api/v1/admin/stats",
                headers={"Authorization": f"Bearer {refresh_tok}"},
            )
            assert bad_use.status_code == 401

            # Valid access token accesses /me and /admin/stats
            me_resp = client.get(
                "/api/v1/auth/me", headers={"Authorization": f"Bearer {access_tok}"}
            )
            assert me_resp.status_code == 200
            assert me_resp.json()["username"] == settings.admin_username

            stats_resp = client.get(
                "/api/v1/admin/stats", headers={"Authorization": f"Bearer {access_tok}"}
            )
            assert stats_resp.status_code == 200
            assert stats_resp.json()["total_errors"] == 2

            # Refresh exchanges refresh_token -> new access_token
            ref_resp = client.post(
                "/api/v1/auth/refresh", headers={"Authorization": f"Bearer {refresh_tok}"}
            )
            assert ref_resp.status_code == 200
            new_access = ref_resp.json()["access_token"]
            assert new_access != access_tok

            # Logout revokes current access token JTI in Redis
            out_resp = client.post(
                "/api/v1/auth/logout", headers={"Authorization": f"Bearer {new_access}"}
            )
            assert out_resp.status_code == 200
            assert out_resp.json()["ok"] is True

            revoked_check = client.get(
                "/api/v1/admin/stats",
                headers={"Authorization": f"Bearer {new_access}"},
            )
            assert revoked_check.status_code == 401

    def test_malformed_uuid_returns_422_and_policies_crud(self):
        from api.main import app
        from config.settings import get_settings

        settings = get_settings()
        fake_redis = _InMemoryRedis()
        fake_pg = _make_fake_postgres()

        with (
            patch("api.routers.admin.get_postgres", return_value=fake_pg),
            patch("api.routers.admin.get_redis", return_value=fake_redis),
            patch(
                "api.middleware.rate_limit.RateLimitMiddleware._get_redis",
                AsyncMock(return_value=fake_redis),
            ),
        ):
            client = TestClient(app)
            hdrs = {"X-Admin-Token": settings.admin_api_key}

            r_err = client.get("/api/v1/admin/errors/not-a-uuid", headers=hdrs)
            assert r_err.status_code == 422

            r_fix = client.get("/api/v1/admin/fixes/not-a-uuid", headers=hdrs)
            assert r_fix.status_code == 422

            r_tr = client.post(
                "/api/v1/admin/reindex?service=dara&repo_path=../../etc", headers=hdrs
            )
            assert r_tr.status_code == 400

            r_pol = client.put(
                "/api/v1/admin/policies/payment-svc",
                headers=hdrs,
                json={"repo_full_name": "acme/payments", "repair_mode": "draft_only"},
            )
            assert r_pol.status_code == 200
            assert r_pol.json()["policy"]["repair_mode"] == "draft_only"


class TestFixApprovalAndWebhookSecurity:
    """Tests HITL idempotency, required rejection reason, and fail-closed webhooks."""

    def test_fix_reject_requires_reason_and_duplicate_approve_409(self):
        from api.main import app
        from config.settings import get_settings

        settings = get_settings()
        fix_id = str(uuid.uuid4())
        err_id = str(uuid.uuid4())
        fix_obj = SimpleNamespace(
            id=uuid.UUID(fix_id),
            error_id=uuid.UUID(err_id),
            outcome="pending",
            confidence=0.92,
            strategy="llm_single_file",
            patch_content="--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n",
            files_changed=["app.py"],
            fix_explanation="Fix off by one",
            pr_url=None,
        )
        err_obj = SimpleNamespace(
            id=uuid.UUID(err_id),
            error_class="ValueError",
            service="orders-svc",
        )
        fake_pg = _make_fake_postgres()
        fake_pg.get_fix = AsyncMock(return_value=fix_obj)
        fake_pg.get_error = AsyncMock(return_value=err_obj)
        fake_pg.update_fix_outcome = AsyncMock()
        fake_pg.update_error_status = AsyncMock()
        fake_pg.log_audit_event = AsyncMock(return_value="audit-1")

        fake_redis = _InMemoryRedis()
        with (
            patch("api.routers.fixes.get_postgres", return_value=fake_pg),
            patch(
                "api.events.broadcaster.get_broadcaster",
                return_value=MagicMock(publish=AsyncMock()),
            ),
            patch("storage.postgres.get_postgres", return_value=fake_pg),
            patch(
                "api.middleware.rate_limit.RateLimitMiddleware._get_redis",
                AsyncMock(return_value=fake_redis),
            ),
        ):
            client = TestClient(app)
            hdrs = {"X-Admin-Token": settings.admin_api_key}

            # Blank reason rejected by Pydantic min_length=1
            empty_rej = client.post(
                f"/api/v1/fixes/{fix_id}/reject", headers=hdrs, json={"reason": ""}
            )
            assert empty_rej.status_code == 422

            # Approve succeeds first time (202 Accepted)
            app1 = client.post(
                f"/api/v1/fixes/{fix_id}/approve",
                headers=hdrs,
                json={"reviewer_notes": "LGTM", "create_pr": False},
            )
            assert app1.status_code in (200, 202)
            assert app1.json()["status"] == "accepted"

            # Simulate persisted accepted outcome -> duplicate approve returns 409
            fix_obj.outcome = "accepted"
            app2 = client.post(
                f"/api/v1/fixes/{fix_id}/approve",
                headers=hdrs,
                json={"reviewer_notes": "LGTM again", "create_pr": False},
            )
            assert app2.status_code == 409

    def test_slack_events_webhook_fails_closed_without_secret(self):
        from api.main import app

        fake_redis = _InMemoryRedis()
        with (
            patch(
                "api.middleware.rate_limit.RateLimitMiddleware._get_redis",
                AsyncMock(return_value=fake_redis),
            ),
            patch("api.routers.webhooks.settings") as mock_settings,
        ):
            mock_settings.slack_signing_secret = ""
            mock_settings.environment = "development"
            client = TestClient(app)
            resp = client.post(
                "/api/v1/slack/events",
                json={"type": "url_verification", "challenge": "abc"},
            )
            assert resp.status_code == 401


class TestWorkspaceSafetyAndSandboxFailToPass:
    """Tests safe_join containment, RepoWorkspaceManager worktree isolation, and Fail-to-Pass."""

    def test_safe_join_blocks_traversal_and_absolute(self, tmp_path: Path):
        from patch.workspace_manager import safe_join

        assert safe_join(tmp_path, "src/app.py") == (tmp_path / "src/app.py").resolve()
        with pytest.raises(ValueError):
            safe_join(tmp_path, "../../etc/passwd")
        with pytest.raises(ValueError):
            safe_join(tmp_path, "/etc/passwd")
        with pytest.raises(ValueError):
            safe_join(tmp_path, "src/\x00app.py")

    def test_workspace_manager_checks_out_local_repo_copy(self, tmp_path: Path):
        from patch.workspace_manager import RepoWorkspaceManager

        src_repo = tmp_path / "service-repo"
        src_repo.mkdir()
        (src_repo / "app.py").write_text("x = 1\n", encoding="utf-8")

        mgr = RepoWorkspaceManager(mirror_root=tmp_path / "mirrors", fallback_local_repo=src_repo)
        wt_path: Path | None = None
        with mgr.checkout_worktree() as wt:
            wt_path = wt
            assert (wt / "app.py").read_text(encoding="utf-8") == "x = 1\n"
            # Modify ephemeral worktree — must never mutate source repo
            (wt / "app.py").write_text("x = 2\n", encoding="utf-8")

        assert (src_repo / "app.py").read_text(encoding="utf-8") == "x = 1\n"
        assert wt_path is not None and not wt_path.exists()

    @pytest.mark.asyncio
    async def test_sandbox_fail_to_pass_pre_and_post_verification(self, tmp_path: Path):
        from api.models.agent_schemas import Fix, PatchFile
        from validation.sandbox_runner import SandboxRunner
        from validation.test_runner import TestRunResult

        (tmp_path / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        fix = Fix(
            error_id="err-1",
            patches=[
                PatchFile(
                    file_path="app.py",
                    unified_diff="--- a/app.py\n+++ b/app.py\n@@ -1,2 +1,2 @@\n def add(a, b):\n-    return a - b\n+    return a + b\n",
                    lines_changed=1,
                    change_description="Fix addition bug",
                )
            ],
            total_files_changed=1,
            total_lines_changed=1,
            fix_explanation="Use + instead of -",
            suggested_tests=["def test_add(): assert add(2, 3) == 5"],
            confidence_retained=0.95,
            regression_risk="low",
            strategy="llm_single_file",
            llm_provider="groq",
        )

        runner = SandboxRunner(repo_path=str(tmp_path))
        exec_calls: list[list[str]] = []

        def fake_exec(sandbox_dir: str, pytest_cmd: list[str], **_kwargs) -> TestRunResult:
            exec_calls.append(pytest_cmd)
            if len(exec_calls) == 1:
                # Pre-patch repro test MUST fail
                return TestRunResult(
                    passed=False,
                    test_count=1,
                    tests_passed=0,
                    tests_failed=1,
                    coverage_pct=None,
                    duration_ms=10,
                )
            # Post-patch run MUST pass
            return TestRunResult(
                passed=True,
                test_count=1,
                tests_passed=1,
                tests_failed=0,
                coverage_pct=100.0,
                duration_ms=20,
            )

        with (
            patch.object(runner, "_docker_ok", AsyncMock(return_value=True)),
            patch.object(runner, "_exec_docker", side_effect=fake_exec),
        ):
            res = await runner.run(fix, repro_test_code="def test_add(): assert add(2, 3) == 5")

        assert res.passed is True
        assert res.used_docker is True
        assert res.repro_verified is True
        assert len(exec_calls) == 2
        assert "_dara_repro_test.py" in exec_calls[0]
