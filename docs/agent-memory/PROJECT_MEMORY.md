# PROJECT MEMORY — DARA (`ADAA`)

**Domain:** Autonomous Debugging, Root-Cause Analysis, and Policy-Gated Patch Verification Platform (`DARA` / `ADAA`).
**Stack:** Python 3.11 (FastAPI, SQLAlchemy 2 Async + Alembic, Celery + Beat, Pydantic v2, Redis, PostgreSQL + TimescaleDB, Qdrant, Neo4j, MinIO, Docker Sandbox, Prometheus/Grafana), React 18 + TypeScript + Vite (`artisan-admin`).
**Active Branch:** `feat/production-readiness-p0-p2`

## Architecture & Invariants (P0–P2 Hardened)
1. **Authentication & Security Boundaries:**
   - Default-deny `verify_token` and `_require_admin` (`hmac.compare_digest`, JWT `typ="access"` vs `"refresh"`, Redis `jwt:revoked:{jti}` revocation on logout, production startup guard rejecting placeholder secrets).
   - Fail-closed webhook HMAC verification (`github_webhook_secret`, `slack_signing_secret`) unless explicit `environment == "development" and allow_unauth_dev is True`.
2. **Managed Repository Execution & Sandbox Isolation:**
   - `patch/workspace_manager.py`: `safe_join()` canonical path containment + `RepoWorkspaceManager` bare Git mirrors and detached ephemeral worktrees at `error.commit_sha`.
   - `validation/sandbox_runner.py` + `validation/test_runner.py`: Fail-closed when Docker is unreachable (`sandbox_unavailable`, zero host `TestRunner` fallback), no `auto_remove=True` race, secret env-var stripping, and Fail-to-Pass pre/post reproduction test verification (`repro_verified`).
   - `output/github_pr.py`: Pure GitHub Git Data API (blobs/trees/commits) PR creation with Verification Dossier; default `draft=True` per `RepoPolicy.repair_mode="draft_only"` and policy-gated `auto_merge` (`GET /api/v1/admin/policies`, `PUT /api/v1/admin/policies/{service_name}`).
3. **Database, Workers & Reflexive Learning:**
   - Migration `006_production_alignment.py` + `storage/models.py`: Composite PK on `distributed_traces`, foreign keys with `ondelete="CASCADE"`, `RepoPolicy` table, `PatternLibrary.example_fix`, column metadata alignment.
   - `workers/main.py` + `workers/beat.py` unified on `dara:analysis`, `dara:indexing`, `dara:maintenance` queues.
   - `api/events/broadcaster.py` bridges Redis Pub/Sub `dara:events` to authenticated SSE consumers (`artisan-admin`).
   - `strategy_monitor.py`, `strategy_generator.py`, `strategy_evaluator.py`, `fine_tuning_exporter.py` fixed to query `fixes JOIN errors` instead of nonexistent `pipeline_runs` columns; `PRFeedbackProcessor` aligned to `get_fix()` + 32-char signature hashes.
