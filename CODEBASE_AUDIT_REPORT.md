# Codebase Audit Report — DARA / ADAA

**Audit Scope:** Full-repository static, architectural, security, database, frontend, testing, and DevOps audit (`main.py`, `api/`, `agents/`, `context/`, `graph/`, `ingestion/`, `patch/`, `output/`, `feedback/`, `export/`, `validation/`, `workers/`, `storage/`, `migrations/`, `config/`, `monitoring/`, `evaluation/`, `scripts/`, `prompts/`, `tests/`, `artisan-admin/`, `docker/`, `grafana/`, `.github/workflows/`, and root runners).  
**Target State:** Branch `main` at HEAD `5ce3a69` (with uncommitted local edits in `.github/workflows/ci.yml`, `README.md`, `FINAL_ARCHITECTURE.md`, `FINAL_EVALUATION.md`, `FREEZE_MANIFEST.md`, `FAILURE_MODES.md`, `CHANGELOG.md`, `REPRODUCIBILITY.md`, `docs/confidence_threshold.md`, and untracked `BM001_WORKING_EXAMPLE.md`, `FINAL_CONSISTENCY_REPORT.md`).  
**Mode:** Read-only investigation and reporting. No source files were modified.

---

## 1. Executive Summary & Overall Health Assessment

**Overall Verdict: `UNHEALTHY FOR PRODUCTION / REQUIRES P0 REMEDIATION`**

While individual unit modules (such as `ErrorNormalizer`, `ASTChunker`, `SecurityAuditor` wrappers, `DebuggerAgent` JSON parsing, and UI layout components) are thoughtfully structured on paper, the **end-to-end system is broken across multiple subsystem boundaries** and diverges sharply from the claims in `README.md`, `FINAL_ARCHITECTURE.md`, and `FINAL_AUDIT_REPORT.md`.

### Key Empirical Measurements (Observed Directly)
| Check | Command | Observed Result |
|---|---|---|
| Backend test suite | `poetry run pytest tests/ -v --tb=short` | **371 passed, 2 failed** (`tests/test_rate_limiting.py::TestRateLimitMiddleware::test_check_and_increment_uses_pipeline`, `tests/test_trace_ingestion.py::TestOtelParser::test_unknown_payload_returns_error`); `tests/test_context.py` excluded via `pyproject.toml` |
| Ignored context tests | `poetry run pytest tests/test_context.py -v --no-cov` | **12 passed** |
| Statement coverage | `pytest-cov` (`--cov=. --cov-config=.coveragerc`) | **54.20%** (3,164 / 5,838 measured statements), but `api/routers/{auth,errors,events,fixes,health}.py`, `api/main.py`, `api/middleware/{auth,logging}.py`, and `main.py` are at **0%**, while `workers/*`, `validation/*`, `monitoring/*`, and `output/*` are omitted in `.coveragerc` |
| Backend linter | `poetry run ruff check .` | **304 errors** (966 errors with `--select F,E9,B,S`, including `F821` undefined name `Any` in `validation/test_runner.py:142` and 27 `S110` swallowed exceptions) |
| Frontend tests | `cd artisan-admin && npm test -- --run` | **1 passed** (`src/test/example.test.ts`: `expect(true).toBe(true)`) |
| Frontend typecheck & build | `npx tsc --noEmit` & `npm run build` | **0 TS errors; Vite build succeeds** (single unsplit **971.59 kB** JS bundle) |
| Frontend linter | `npm run lint` (`eslint .`) | **Failed: 42 problems (33 errors, 9 warnings)** |

### Top Systemic Risks
1. **Broken Core Pipeline Integration:** Un-specced `MagicMock`/`AsyncMock` unit tests masked fatal runtime contract breaks in `Orchestrator._run_pipeline` (`TypeError` calling `PostgresClient.update_fix_validation`, `CheckConstraint` violation on `"auto_accepted"`, duplicate GitHub PR creation, empty PRs from `unified_diff` vs `fixed_content` mismatch, rejected fixes marked `"fixed"`, and `critical_blast_radius` failing to block auto-merge).
2. **Disconnected Ingestion & Worker Queues:** API ingestion pushes jobs into Redis list `"dara:ingestion"` and fix approval pushes into `"dara:output"`, neither of which has any consumer; Celery listens on `"dara:analysis"` / `"dara:indexing"`, and Celery Beat starts with an empty `beat_schedule={}` because `workers/main.py` never imports `workers/beat.py`.
3. **Authentication & Sandbox Security Gaps:** `verify_token` middleware (`api/middleware/auth.py:58`) is never wired into FastAPI; all `/api/v1/errors`, `/api/v1/fixes`, `/api/v1/traces`, and `/api/v1/events` routes are unauthenticated; `RateLimitMiddleware` leaks a Redis connection pool on every HTTP request and bypasses CORS/Logging due to inverted middleware ordering; `SandboxRunner` silently falls back to executing untrusted AI-patched code directly on the host with host secrets in `os.environ` and no path-traversal containment.
4. **Database Schema vs. ORM Drift:** `PipelineRun.run_metadata` and `AnomalyAlert.metadata_json` do not match the `"metadata"` column names in migrations `001` and `004`; `PostgresClient.upsert_pattern` reads/writes a nonexistent `example_fix` column; four modules query nonexistent columns on `pipeline_runs`; TimescaleDB `create_hypertable` silently fails and rolls back because `distributed_traces` PK omits `started_at`.
5. **Frontend Masking & Schema Mismatch:** `artisan-admin` hardcodes fallback `dara-admin-secret`, sends no JWT or `X-Org-Id`, misreads `/admin/stats` keys (showing `0` for fixed/pending/escalated), causes 422 errors on inline reject (`reason=""`), and permanently blends/resets to `mock.ts` fixtures on errors or empty results.

---

## 2. Project Understanding, Architecture & Module Responsibilities

### 2.1 Purpose & Intended Workflows
DARA (Distributed Architecture Root-cause Agent) is designed as a 12-stage autonomous software-repair system that ingests runtime errors/traces, diagnoses root causes via LLMs + vector/AST/git context, synthesizes unified-diff patches, evaluates cross-service blast radius via Neo4j, validates patches via Ruff + Docker sandboxed `pytest`, audits security via Bandit/Semgrep + `ReviewerAgent`, opens GitHub PRs, notifies Slack for HITL approval/escalation, and learns from PR feedback via `PatternMemory`, `StrategyEvaluator`, and `FineTuningExporter`. A React console (`artisan-admin`) provides HITL review and monitoring.

```
[OTel / GitHub / Slack / REST]
        │
        ▼ (intended: queue -> Celery -> Orchestrator)
  [api/routers/errors, webhooks] ──X──▶ Redis "dara:ingestion" (NO CONSUMER)
                                          (manual trigger only via /admin/errors/{id}/analyse)
        │
        ▼
  Orchestrator.run() [agents/orchestrator.py]
   ├── Stage 1-2: Postgres load + PatternMemory fast-path
   ├── Stage 3:   ContextBuilder (ASTChunker + Qdrant ContextRetriever + GitAnalyzer)
   ├── Stage 4-5: DebuggerAgent (LLM) -> confidence < 0.35 escalation gate
   ├── Stage 6:   FixerAgent + StrategyRouter (LLM) -> unified diffs
   ├── Stage 6b:  BlastRadiusAnalyzer (Neo4j)
   ├── Stage 7:   ValidationEngine (StaticAnalyzer + SandboxRunner/TestRunner <=3 self-heal iters)
   ├── Stage 8:   ReviewerAgent + SecurityAuditor (Bandit/Semgrep <=2 security retries)
   ├── Stage 9-10:Postgres persist + Auto-Approve gate
   └── Stage 11-12: SlackNotifier + GitHubPRCreator
```

### 2.2 Modules & Responsibilities
| Directory / Module | Responsibility | Key Files |
|---|---|---|
| `main.py`, `api/` | FastAPI app factory, lifespan, middleware, JWT auth, REST/SSE/webhook routers | `api/main.py`, `api/middleware/{auth,logging,rate_limit}.py`, `api/routers/{admin,auth,errors,events,fixes,health,metrics,traces,webhooks}.py`, `api/routes/webhook_github.py`, `api/events/broadcaster.py` |
| `agents/` | 12-stage orchestrator, LLM agents (Debugger/Fixer/Reviewer), strategy routing/generation/A-B evaluation/monitoring, pattern memory & Neo4j consolidation | `agents/{orchestrator,debugger,fixer,reviewer,memory,memory_consolidation,strategy_evaluator,strategy_generator,strategy_monitor}.py`, `agents/strategies/router.py` |
| `ingestion/` | Error normalization, regex/LLM classification, SHA-256 deduplication, OTel/GitHub parsers | `ingestion/{normalizer,classifier,deduplicator,otel_receiver}.py`, `ingestion/sources/{direct,github,opentelemetry}.py` |
| `context/` | Tree-sitter polyglot AST chunking, Qdrant semantic search, git log/blame, cross-service context, token-budget bundling | `context/{ast_chunker,blame_attribution,builder,cross_service,git_analyzer,retriever}.py` |
| `graph/` | Neo4j service topology sync, fault propagation pathfinding, blast-radius risk analysis | `graph/{topology,fault_propagation,blast_radius,queries}.py` |
| `validation/` | Validation orchestration, Docker (`testcontainers`) & tempdir `pytest` runners, Ruff/py_compile analyzer, Bandit/Semgrep security auditor | `validation/{engine,sandbox_runner,test_runner,static_analyzer,security_auditor}.py` |
| `patch/`, `output/` | Unified diff application, git branch/commit/push, GitHub App PR creation, Slack Block Kit alerts | `patch/{applier,git_committer}.py`, `output/{github_pr,slack_notifier}.py` |
| `feedback/`, `export/`, `evaluation/` | GitHub PR feedback RLHF processor, MinIO JSONL fine-tuning exporter, 8-case benchmark harness | `feedback/pr_feedback_processor.py`, `export/fine_tuning_exporter.py`, `evaluation/benchmark_harness.py` |
| `storage/`, `migrations/` | SQLAlchemy 2.0 async ORM models, Postgres/Redis/Qdrant/Neo4j clients, audit logger, Alembic migrations `001`–`005` | `storage/{models,postgres,redis_client,qdrant_client,neo4j_client,audit}.py`, `migrations/versions/001..005*.py` |
| `workers/` | Celery app configuration, async task wrappers, periodic Beat schedule | `workers/{main,tasks,beat}.py` |
| `config/`, `monitoring/`, `prompts/` | Pydantic settings, multi-provider LLM router + embeddings + cache, Prometheus metrics, anomaly detector, prompt templates | `config/{settings,llm_router}.py`, `monitoring/{metrics,anomaly_detector}.py`, `prompts/*.txt` |
| `artisan-admin/` | React 18 + Vite + TypeScript + Tailwind/shadcn HITL admin console | `artisan-admin/src/lib/{api,mock}.ts`, `src/hooks/useLiveTail.ts`, `src/pages/*.tsx` |
| `docker/`, `grafana/`, `.github/`, `scripts/` | Dev/prod Compose stacks, sandbox Dockerfile, Prometheus/Grafana provisioning, CI workflow, operational & benchmark scripts | `docker-compose.{dev,prod}.yml`, `docker/sandbox/Dockerfile`, `.github/workflows/ci.yml`, `scripts/*.py`, `run_*.py` |

---

## 3. Identified Issues (Evidence-Backed)

### 3.1 Critical Issues

#### CRIT-01: Ingestion & Approval Queues Have No Consumer (Broken End-to-End Pipeline Wiring)
- **Category:** Architecture / API & Integration
- **Location:** `api/routers/errors.py:88-90`, `api/routers/webhooks.py:95-98`, `api/routers/fixes.py:174`, `workers/main.py:29-32`
- **Evidence:** `ingest_error` (`errors.py:88-90`) and `_process_github_error` (`webhooks.py:95-98`) call `await redis.push_task("dara:ingestion", ...)`, and `approve_fix` (`fixes.py:174`) calls `await redis.push_task("dara:output", ...)`. Searching the entire repository confirms `pop_task` / `brpop` are never called anywhere, and `workers/main.py:29-32` routes Celery tasks exclusively to `"dara:analysis"` and `"dara:indexing"`.
- **Reproduction:** `POST /api/v1/errors/ingest` with a valid error payload -> returns `202` and queues item in `"dara:ingestion"` -> Celery worker runs indefinitely without ever picking up the error.
- **Root Cause:** Dual queueing design mismatch: API routers write raw JSON payloads to custom Redis lists (`RedisClient.push_task`) while workers use Celery `.delay()` task envelopes on separate queues.
- **Impact:** Automated error-to-fix pipeline never triggers upon error ingestion or webhook receipt; only manual `POST /api/v1/admin/errors/{error_id}/analyse` runs orchestration.

#### CRIT-02: `Orchestrator._run_pipeline` Crashes on Auto-Approve (`TypeError` + `CheckConstraint` Violation + Duplicate/Empty PRs)
- **Category:** Bugs / Database / Integration
- **Location:** `agents/orchestrator.py:357-426`, `storage/postgres.py:193-200`, `storage/models.py:135`, `output/github_pr.py:73-77`
- **Evidence:**
  1. `agents/orchestrator.py:363-368` calls `await self._pg.update_fix_validation(fix_id, {"validation_pass": ...})` (2 positional args), whereas `storage/postgres.py:193-200` defines `update_fix_validation(self, fix_id: str, validation_pass: bool, test_results: dict, semgrep_results: dict, coverage_delta: float | None = None)` (4+ required args) -> raises `TypeError`.
  2. `agents/orchestrator.py:358,385` writes `outcome="auto_accepted"`, and line `424` writes `"approve"`/`"reject"`. `storage/models.py:135` enforces `CheckConstraint("outcome IN ('accepted','rejected','reverted','pending','auto_merged')", name="chk_fixes_outcome")` -> PostgreSQL `IntegrityError`.
  3. When `auto_approve` is `True`, `self._github.create_pr(...)` is invoked at line `375` AND invoked a **second time** at line `414` (`should_create_pr` is `True` for `"approve"`).
  4. Lines `378-379` and `417-418` pass `patches=[{"file_path": p.file_path, "unified_diff": p.unified_diff}]`, but `output/github_pr.py:75-77` reads `fixed = patch.get("fixed_content", "")` and executes `if not fp or not fixed: continue`, skipping every patch and opening empty PRs.
- **Reproduction:** Run `Orchestrator.run(error_id)` against a real `PostgresClient` and `GitHubPRCreator` on an auto-approvable bug.
- **Root Cause:** `tests/test_e2e_smoke.py:96-97` mocked `PostgresClient` with un-specced `AsyncMock()`, masking signature and DB constraint errors, and `GitHubPRCreator` expects full file contents while `Orchestrator` supplies unified diffs.
- **Impact:** Every auto-approved fix crashes before PR creation against real PostgreSQL, fails DB constraints, and if mocked/bypassed, opens duplicate empty PRs.

#### CRIT-03: Critical Blast Radius Fails to Block Auto-Approval & Rejected Fixes Are Marked `"fixed"`
- **Category:** Bugs / Security / Architecture
- **Location:** `agents/orchestrator.py:240-256, 349-355, 390-394`
- **Evidence:**
  - Lines `254-255`: `# Still generate a fix and review — but force approve_with_comments so it goes to human review rather than auto-approve`. However, `review.overall_recommendation` is never forced to `"approve_with_comments"`, and `auto_approve` (`349-355`) never checks `result.blast_risk != "critical"` or `result.escalation_trigger is None`.
  - Lines `390-393`: In the `else:` branch of `if auto_approve:`, even if `review.overall_recommendation == "reject"` or `not validation.passed`, `Orchestrator` unconditionally executes `await self._pg.update_error_status(error_id, "fixed")`, sets `result.status = "fixed"`, and sends `"DARA Fix Ready"` to Slack (`line 396`).
- **Root Cause:** Missing predicate guard in `auto_approve` and missing branch differentiation between `"escalated"` / `"rejected"` vs `"fixed"` in Stage 10.
- **Impact:** Violates the core `FINAL_ARCHITECTURE.md:141` safety guarantee (fixes with critical cross-service blast radius can auto-merge) and corrupts error lifecycle tracking by marking unfixed/rejected errors as `"fixed"`.

#### CRIT-04: Authentication Middleware Completely Unwired; Core Endpoints & Admin Routes Vulnerable
- **Category:** Security
- **Location:** `api/middleware/auth.py:58-112`, `api/main.py:101-135`, `api/routers/errors.py`, `api/routers/fixes.py`, `api/routers/traces.py`, `api/routers/events.py`, `api/routers/admin.py:43-68`
- **Evidence:**
  - `verify_token` (`api/middleware/auth.py:58`) is never imported or registered in `api/main.py` or any router.
  - `errors.py`, `fixes.py`, `traces.py`, and `events.py` have **zero** `Depends(...)` auth checks. Any unauthenticated client can call `POST /api/v1/fixes/{fix_id}/approve` or `/reject` and spoof `X-Reviewer` (`fixes.py:151,232`).
  - Even if `verify_token` were wired, `api/middleware/auth.py:76-77` returns immediately (`return  # open access in dev`) when `settings.environment == "development"` (default), and lines `97,103` fall back to `"dara-admin-secret"`.
  - `admin.py:43,65` reads `request.state.jwt_user` / `request.state.jwt_org` (which are never populated because `verify_token` doesn't run), and `_get_org_id` (`admin.py:61`) trusts unauthenticated `X-Org-Id` header ahead of `jwt_org`.
- **Root Cause:** Auth middleware was written as a standalone dependency (`verify_token`) without attaching it to `APIRouter(dependencies=...)` or `app`, while `admin.py` implemented a separate `_require_admin` check.
- **Impact:** Complete authentication bypass across ingestion, HITL fix approval/PR creation, traces, and SSE streams; JWT login from `/api/v1/auth/login` does not work on `/api/v1/admin/*`.

#### CRIT-05: Sandbox Validation Silently Falls Back to Host Code Execution + Arbitrary File Overwrite + Secret Exposure
- **Category:** Security / Validation
- **Location:** `validation/sandbox_runner.py:99-102, 162-165, 179-205, 250-259`, `validation/test_runner.py:46-67, 108, 117-120, 151-166`
- **Evidence:**
  - `SandboxRunner.run` (`99-102`) and `_run_in_docker` (`162-165`) catch *any* exception (missing `testcontainers`, Docker daemon error, or `NotFound`) and silently invoke `_run_file_based(fix)` (`TestRunner`), executing LLM-generated code directly on the host OS without container isolation.
  - `_exec_docker` (`179-199`) runs stock `python:3.11-slim` (`line 40`, not `docker/sandbox/Dockerfile`, which itself has invalid `"""` syntax at lines 1-5 and lacks `pytest-json-report`), sets `auto_remove=True` (`195`) inside a `with` block followed by `container.get_logs()` (`199`, racing with container deletion -> `NotFound` -> triggers host fallback), calls `.wait()` with no timeout (`197`), and ignores `exit_code` (`198`).
  - Both `SandboxRunner._prepare_sandbox` (`250-259`) and `TestRunner._apply_patch` (`151-166`) join `patch.file_path` directly (`sb / patch.file_path`) with zero `.resolve().is_relative_to(...)` check, enabling arbitrary host file overwrite/creation via `../` paths.
  - `TestRunner._run_in_sandbox` (`108`) passes `{**os.environ, "PYTHONPATH": str(sb)}` into `pytest`, exposing `GROQ_API_KEY`, `POSTGRES_URL`, `JWT_SECRET`, and GitHub/Slack secrets to untrusted patches, and returns `passed=True` when `pytest` is missing (`46-50`), times out (`62-67`), or fails to produce `pytest_report.json` (`117-120`).
- **Root Cause:** Defensive "graceful degradation" fallbacks invert security invariants by turning isolation failures and test crashes into `passed=True` host execution.
- **Impact:** Remote code execution / secret exfiltration on the API/worker host from crafted error traces or prompt-injected LLM patches, plus false-positive `sandbox_passed=True` allowing unsafe auto-merges.

#### CRIT-06: `api/routers/fixes.py` Overwrites Repository Source Files With Raw Unified Diff Text on Manual Approval
- **Category:** Bugs / Integration
- **Location:** `api/routers/fixes.py:81-88`, `output/github_pr.py:73-87`
- **Evidence:** `_create_pr` (`fixes.py:81-88`) passes `patches = [{"file_path": fp, "fixed_content": patch} for fp in files[:3]]` where `patch` is `fix.patch_content` (a unified diff string). `GitHubPRCreator.create_pr` (`output/github_pr.py:74-87`) base64-encodes `fixed_content` and `PUT`s it directly to GitHub `/contents/{fp}` as the **entire file contents**, without checking the HTTP response status (`line 87`).
- **Root Cause:** `Fix` ORM (`storage/models.py`) stores only `patch_content` (unified diff), while `GitHubPRCreator` requires full reconstructed `fixed_content`.
- **Impact:** Manual approvals in the HITL Admin UI corrupt target source files in GitHub PRs by replacing them with diff text.

---

### 3.2 High Severity Issues

#### HIGH-01: Inverted Middleware Order & Per-Request Redis Pool Leak in `RateLimitMiddleware`
- **Category:** Performance / Security / Bugs
- **Location:** `api/main.py:99-113`, `api/middleware/rate_limit.py:30, 48-61, 64, 93-112`, `storage/redis_client.py:117-120`
- **Evidence:**
  - `api/main.py:101-113` adds `LoggingMiddleware`, then `CORSMiddleware`, then `RateLimitMiddleware`. In Starlette, the **last** added middleware is **outermost**, so `RateLimitMiddleware` runs *before* `CORSMiddleware` and `LoggingMiddleware` (contradicting comment `line 109`). Preflight `OPTIONS` requests are rate-limited and `429` responses lack CORS headers and `X-Request-ID`. Also `CORSMiddleware` (`line 107`) omits `X-API-Key` and `X-Reviewer`.
  - `RateLimitMiddleware._get_redis` (`rate_limit.py:93-102`) calls `aioredis.from_url(...)` on **every HTTP request** and never calls `aclose()`, leaking connection pools and sockets.
  - `DEV_TOKENS = {"dara-dev-token", "dara-test-token"}` (`line 30`) bypasses rate limiting in **production** (`48-50`), and arbitrary `X-API-Key` values create unbounded distinct buckets (`56-57`).
  - Separately, `RedisClient.increment_rate_counter` (`storage/redis_client.py:117-120`) executes `await pipe.incr(key)` / `await pipe.expire(key, window_seconds)` — in `redis.asyncio`, pipeline queuing methods are synchronous and not awaitable (`TypeError`).
- **Root Cause:** Misunderstanding of Starlette middleware stack ordering, missing shared Redis client reuse, and `await` on synchronous `Pipeline` command queueing.

#### HIGH-02: ORM vs. Alembic Schema Mismatches Break `PipelineRun`, `AnomalyAlert`, and `PatternLibrary` Persistence
- **Category:** Database / Bugs
- **Location:** `storage/models.py:159, 182-205, 458`, `migrations/versions/001_initial_schema.py:107`, `migrations/versions/004_timescale_and_strategy.py:258`, `storage/postgres.py:322,328,333`, `monitoring/anomaly_detector.py:395`
- **Evidence:**
  - `migrations/001:107` and `migrations/004:258` define DB columns named `"metadata"`, while `storage/models.py:159` defines `run_metadata` (without `"metadata"` column name) and `models.py:458` defines `metadata_json` (without `"metadata"` column name). `AnomalyDetector._persist_alert` (`anomaly_detector.py:395`) writes `metadata_json=...` and catches exceptions silently.
  - `storage/postgres.py:322,328` reads and sets `example_fix` on `PatternLibrary`, which does not exist in `storage/models.py:182-205` or `migrations/001:117-130`, and calls `await sess.commit()` (`line 333`) inside `async with self.session()` (double commit).
  - `migrations/env.py:27` sets `target_metadata = None`, disabling Alembic drift detection.
- **Root Cause:** Column renames in ORM (`metadata` -> `run_metadata` / `metadata_json` to avoid SQLAlchemy `Base.metadata` clash) omitted explicit `mapped_column("metadata", JSONB)` mapping; `PatternLibrary` evolved in `postgres.py` without an Alembic migration.

#### HIGH-03: TimescaleDB Hypertable Creation Silently Fails & Rolls Back on Migration
- **Category:** Database / DevOps
- **Location:** `migrations/versions/003_distributed_traces.py:33,57`, `migrations/versions/004_timescale_and_strategy.py:39-44, 341-349`, `docker/postgres/init.sql:5-9`
- **Evidence:** `003_distributed_traces.py:57` sets `sa.PrimaryKeyConstraint("id")` without the partitioning column `started_at`. In `004_timescale_and_strategy.py:341-349`, `SELECT create_hypertable('distributed_traces', 'started_at', ...)` fails TimescaleDB's requirement that all unique/PK indexes include the partitioning column, and the `SAVEPOINT` `except Exception` silently rolls back without logging.
- **Impact:** `distributed_traces` remains an unpartitioned PostgreSQL heap table; time-series retention and hypertable compression never take effect.

#### HIGH-04: Four Reflexive/Export Modules Query Non-Existent Columns on `pipeline_runs`
- **Category:** Bugs / Database
- **Location:** `agents/strategy_monitor.py:166-188, 432-453`, `agents/strategy_generator.py:305-334`, `agents/strategy_evaluator.py:600-613`, `export/fine_tuning_exporter.py:205-228`, `storage/models.py:145-180`
- **Evidence:** Raw SQL queries across all four modules select `pr.outcome`, `pr.strategy`, `pr.fix_explanation`, `pr.fix_confidence`, `pr.fix_id`, and `pr.root_cause` from `pipeline_runs`. None of those columns exist in `PipelineRun` (`storage/models.py:145-180`, where those attributes live on `fixes` or are not stored at all). All four wrap execution in `try/except` returning `[]`.
- **Impact:** Strategy monitoring, LLM strategy generation, A/B win-rate evaluation, and fine-tuning triple export silently produce empty results in production.

#### HIGH-05: `Slack` Interactive Webhook Crashes on `Fix` ORM Object & `PatternMemory` Arg Mismatch; `/slack/events` Unverified
- **Category:** Bugs / Security / Integration
- **Location:** `api/routers/webhooks.py:121-126, 150, 163-166, 197-278, 332-345`, `agents/memory.py:78-95`
- **Evidence:**
  - `POST /api/v1/slack/events` (`webhooks.py:121-126`) performs **no HMAC signature check** before reflecting `body["challenge"]`, and lines `106-108, 376-378` skip GitHub/Slack signature verification whenever the secret setting is empty.
  - `_handle_approve_fix` and `_handle_reject_fix` (`197-278, 332-345`) call `fix_row = await postgres.get_fix(fix_id)` (which returns a `Fix` ORM instance) and then call `fix_row.get("patches", [])`, `fix_row.get("error_class")`, `fix_row.get("fix_explanation")` -> `AttributeError`.
  - Line `275` calls `PatternMemory.record_success(..., root_cause=fix_row.get(...))` passing a string to `root_cause: RootCauseResult | None` instead of `root_cause_str`.
  - Line `164` sets `rejection_reason = action.get("value", ...)` where `value` is `fix_id`.

#### HIGH-06: Inverted Pattern Failure Learning & Inconsistent Signature Hashing Between Memory & PR Feedback
- **Category:** Bugs / Architecture
- **Location:** `agents/memory.py:137-156`, `storage/postgres.py:309-334`, `agents/memory_consolidation.py:220-247`, `feedback/pr_feedback_processor.py:261, 274`
- **Evidence:**
  - `PatternMemory.record_failure` calls `pg.upsert_pattern(...)` (`memory.py:148`), which ignores `confidence_threshold=0.0` and executes `row.success_rate = min(1.0, float(row.success_rate or 0.5) * 0.9 + 0.1)` (`postgres.py:321`) — **increasing** `success_rate` on failure.
  - `MemoryConsolidationAgent._compute_signature_hash` (`220-247`) uses `sha256(f"{error_class}|{rc_str}")[:32]`, whereas `PRFeedbackProcessor._load_fix_context` (`274`) uses `sha256(error_class.encode()).hexdigest()[:16]` — Neo4j nodes never match across the two.
  - `PRFeedbackProcessor._load_fix_context` (`261`) calls nonexistent `self._postgres.get_fix_by_id(fix_id)` (`PostgresClient` defines `get_fix`).

#### HIGH-07: Security Constraints Stripped by `[:300]` Slicing & Self-Healed Patches Skip `StaticAnalyzer`
- **Category:** Security / Bugs
- **Location:** `agents/orchestrator.py:489-495`, `agents/strategies/router.py:47`, `agents/fixer.py:85`, `validation/engine.py:120-157`
- **Evidence:**
  - `_inject_security_constraints` appends `[SECURITY REWRITE REQUIRED]` to the end of `error["message"]`, but `BaseFixStrategy._base_context` (`router.py:47`) and `FixerAgent._fix_file` (`fixer.py:85`) truncate `error.get('message', '')[:300]`, discarding security constraints on any error message >=300 chars.
  - In `ValidationEngine.validate` (`engine.py:120-157`), Step 1 (`StaticAnalyzer`) runs on the initial patches (overwriting `report.static_analysis` on each patch), and when Step 2 (`SandboxRunner`) refines `final_fix` via self-healing, `StaticAnalyzer` is **not** re-run on `final_fix`.

#### HIGH-08: `Neo4jClient` Async Transaction Misuse, Duplicate Method, Cypher Injection & Syntax Errors
- **Category:** Bugs / Security / Database
- **Location:** `storage/neo4j_client.py:61-65, 72-76, 162, 251-268, 332-351`, `graph/queries.py:41, 53, 296-311`
- **Evidence:**
  - `execute_write` (`61-65`) passes `lambda tx: tx.run(cypher, params or {})` (returning an unawaited coroutine) to `AsyncSession.execute_write` and awaits `result.fetch(-1)` outside the managed transaction callback.
  - `link_fix_to_pattern` is defined twice with different signatures (`251-268` and `332-351`); the second overwrites the first.
  - `batch_create_nodes` (`72-76`) interpolates `{label}` directly into `MERGE (n:{label} ...)` (Cypher label injection).
  - `get_callers` (`162`) and `graph/queries.py:41,53` use `[:CALLS*1..$hops]` (parameterized upper bound is invalid Cypher syntax in Neo4j).

#### HIGH-09: `LLMRouter` Cache Crash, Missing `embedding_batch_size`, Blocking Sync Gemini/SentenceTransformer Calls, & Ignored `llm_mode`
- **Category:** Bugs / Performance / Architecture
- **Location:** `config/llm_router.py:67, 78-82, 148, 151, 159, 197, 207, 260-264, 298-341`, `config/settings.py:32-33`
- **Evidence:**
  - `_get_cache` (`326-333`) calls `self._cache.get(key)` and `value.decode()`, and `_set_cache` (`335-341`) calls `self._cache.setex(...)`. `RedisClient` (`storage/redis_client.py:28, 67-71`) uses `decode_responses=True` (returns `str`, so `.decode()` raises `AttributeError`) and exposes `get_cached`/`set_cached`, not `get`/`setex`.
  - `embed_batch` (`207`) accesses `self._settings.embedding_batch_size`, which does not exist in `config/settings.py` (`AttributeError`).
  - `_call_provider` (`298-318`) calls blocking synchronous `generate_content(...)` without checking if `_gemini_flash` / `_gemini_pro` is `None`; `embed`/`embed_batch` run synchronous `SentenceTransformer.encode` on the event loop; `settings.llm_mode` / `llm_model_name` are never read (`"high"`/`"normal"` always route to Groq first); `str(settings.ollama_base_url) + "/v1"` produces `"http://localhost:11434//v1"`.

#### HIGH-10: Celery Beat Schedule Never Loaded (`workers/main.py` Does Not Import `workers/beat.py`) & Async Loop / Singleton Conflicts
- **Category:** Architecture / Bugs
- **Location:** `workers/main.py:17, 29-33`, `workers/beat.py:19, 38-101`, `workers/tasks.py:12-25`
- **Evidence:** `workers/main.py` initializes `beat_schedule={}` (`line 33`) and never imports `workers/beat.py`. Yet `workers/beat.py:19` instructs `celery -A workers.main beat`, which runs with an empty schedule. Meanwhile `workers/tasks.py:12-25` reuses/recreates event loops per task while `get_postgres()` and `get_redis()` cache global singletons bound to the first loop (`RuntimeError: Event loop is closed` or cross-loop pool errors).

#### HIGH-11: Broken SQL Transaction Handling, Invalid `.cast(None)`, & Unhandled UUID `ValueError` in `api/routers/`
- **Category:** Bugs / API & Integration
- **Location:** `api/routers/admin.py:175, 261, 620-666, 707-753, 813, 1267`, `api/routers/errors.py:108, 132`, `api/routers/fixes.py:287`
- **Evidence:**
  - `admin.py:1267` executes `PatternLibrary.is_active.cast(type_=None)` inside `async with postgres.session()` outside `try/except`, returning 500 on `GET /api/v1/admin/patterns/stats`.
  - `admin.py:648` (`admin_anomalies`) and `admin.py:733` (`admin_confidence_trend`) catch SQL errors without calling `await sess.rollback()`, then execute fallback queries on the aborted PostgreSQL transaction (`InFailedSQLTransactionError`).
  - Passing non-UUID strings to `admin.py:175,261,813`, `errors.py:108,132`, or `fixes.py:287` raises unhandled `ValueError` (HTTP 500).

#### HIGH-12: Arbitrary Local Directory Indexing & Path Traversal Across Patch/Git/GitHub Modules
- **Category:** Security
- **Location:** `api/routers/admin.py:374-384`, `workers/tasks.py:113`, `patch/applier.py:144-147, 170-185, 256-258`, `patch/git_committer.py:80, 125-130`, `output/github_pr.py:47, 50, 74, 79, 87`
- **Evidence:**
  - `POST /api/v1/admin/reindex` passes unvalidated `repo_path` query parameter directly to `Path(repo_path).rglob(...)` (`workers/tasks.py:113`).
  - `PatchApplier` and `GitCommitter` join `rel_path` from unified diffs without `.resolve().is_relative_to(...)` bounds; `git_committer.py:80` runs `git add <fp>` without `--` (option injection).
  - `GitHubPRCreator` interpolates `repo_full_name`, `fp`, `error_class`, and `service_name` directly into GitHub REST API URLs.

#### HIGH-13: Frontend (`artisan-admin`) Schema Mismatches, 422 Reject Bug, Hardcoded Secret, & Mock Masking
- **Category:** Frontend/UI / API & Integration
- **Location:** `artisan-admin/src/lib/api.ts:2-8, 68`, `artisan-admin/src/pages/Dashboard.tsx:41-50, 99`, `artisan-admin/src/pages/Errors.tsx:39-62`, `artisan-admin/src/pages/Fixes.tsx:34-54, 84-104, 181`, `artisan-admin/src/hooks/useLiveTail.ts:138-176`
- **Evidence:**
  - `api.ts:2-8` defaults `ADMIN_TOKEN` to `'dara-admin-secret'`, omits JWT login/Bearer auth, `X-Org-Id`, and `X-Reviewer`.
  - `Dashboard.tsx:43-47` reads `rawStats.fixed`, `pending`, `escalated` (absent from `/api/v1/admin/stats`, which returns `total_errors, total_fixes, accepted_fixes, avg_confidence, active_patterns`), showing `0` and `NaN%` at `line 99` when `total === 0`.
  - `Fixes.tsx:181` sends `reason: ""` on inline reject, failing backend `FixRejectionRequest` (`min_length=1` in `api/models/fix_schemas.py:29`) with **HTTP 422**, and lines `85-103` never revert optimistic `overrides` on error.
  - `Fixes.tsx:42` shows `"unknown_class"` for all list items because `GET /api/v1/admin/fixes` omits `error_class`.
  - `useLiveTail.ts:138-144` permanently merges mock `seed` rows (`mock.ts`) with real API responses; `Patterns.tsx`, `Strategy.tsx`, `Audit.tsx`, and `Topology.tsx` revert to mock arrays whenever `res.items.length === 0`.

#### HIGH-14: Production Observability & Compose Stack Misconfigurations
- **Category:** DevOps
- **Location:** `docker-compose.dev.yml`, `docker-compose.prod.yml:178-180, 206`, `docker/sandbox/Dockerfile:1-5`, `prometheus.yml:14-15`, `docker/prometheus/prometheus.yml:10, 17-19`, `grafana/provisioning/datasources/prometheus.yml:7`, `grafana/provisioning/dashboards/dashboards.yml:12`, `grafana/dashboards/phase3_reflexive_memory.json:185,197`
- **Evidence:**
  - Neither `docker-compose.dev.yml` nor `docker-compose.prod.yml` defines `api`, `celery_worker`, `celery_beat`, or `artisan-admin` services; no Dockerfiles exist for them, and `docker/sandbox/Dockerfile:1-5` starts with invalid `"""` Python docstring lines.
  - `docker-compose.prod.yml:178` binds Prometheus to `127.0.0.1:9090` inside the container, blocking both host port mapping and Grafana container access.
  - `grafana/provisioning/datasources/prometheus.yml:7` points to `http://dara_prometheus:9090` (fails in prod where container is `dara_prod_prometheus`).
  - `grafana/provisioning/dashboards/dashboards.yml:12` reads `/etc/grafana/provisioning/dashboards`, while compose mounts dashboards at `/etc/grafana/dashboards`.
  - `phase3_reflexive_memory.json:185,197` queries `dara_fine_tuning_triples_exported_total`, whereas `monitoring/metrics.py:155` emits `dara_fine_tuning_triples_total`.
  - `prometheus.yml:14-15` scrapes `dara_api:8000/api/v1/metrics`, which is NOT in `api/middleware/auth.py:26-30` `BYPASS_PATHS` (`"/metrics"` only).

#### HIGH-15: `known_github_repos` Shadowed in `Settings`, Breaking Repo Resolution
- **Category:** Configuration / Bugs
- **Location:** `config/settings.py:78, 89-96, 265`
- **Evidence:** `GitHubSettings.known_github_repos` (`str = "{}"`) is parsed by `known_repos_map` via `_json.loads(self.known_github_repos)`. `Settings` (`line 265`) overrides `known_github_repos: dict[str, str] = Field(default_factory=dict)`, causing `_json.loads(dict)` to raise `TypeError` (caught at `line 95`), so `known_repos_map` always returns `{}`.

---

### 3.3 Medium Severity Issues

#### MED-01: Whole-File vs. Snippet Contract Mismatch in `FixerAgent` & `PatchApplier`
- **Category:** Bugs / Architecture
- **Location:** `agents/fixer.py:26, 66-78, 109`, `agents/strategies/router.py:53`, `prompts/fix_generator_v1.txt:25-35`, `patch/applier.py:243-279`, `validation/test_runner.py:184-208`
- **Evidence:** `BaseFixStrategy._base_context` sends only `(bundle.erroring_code or 'N/A')[:1500]` (a snippet) yet instructs the LLM to `"Output the COMPLETE fixed file"`, and `FixerAgent._parse` diffs `Path(file_path).read_text()` (resolved against CWD, not `repo_path`) against `fixed_code` — deleting lines outside the snippet if the LLM outputs only the snippet. Meanwhile `prompts/fix_generator_v1.txt` is dead code (`StrategyRouter` always returns a specialist). Additionally, `PatchApplier._manual_apply` (`applier.py:267-272`) appends all `+` lines to EOF ignoring hunk headers, and `TestRunner._apply_patch` (`test_runner.py:184-208`) drops lines outside hunks and fails with `F821` (`Any` undefined at `line 142`).

#### MED-02: Missing Indexes, Foreign Keys, Cascades & Check Constraints in Database Schema
- **Category:** Database
- **Location:** `storage/models.py:67, 103-104, 152, 193-195, 226-230, 312, 322, 383, 407-410`, `migrations/versions/001_initial_schema.py:44, 67, 90, 110, 124-126`, `migrations/versions/003_distributed_traces.py:34-35, 116`, `migrations/versions/004_timescale_and_strategy.py:105-110, 134-152`
- **Evidence:**
  - `fixes.pipeline_run_id`, `strategy_variants.superseded_by_id`, and `ab_test_results.{variant_a_id, variant_b_id, case_id}` lack `ForeignKeyConstraint`s (despite comments claiming FKs).
  - `fk_fixes_error_id` and `fk_pipeline_runs_error_id` omit `ondelete="CASCADE"`, causing FK violations in cleanup scripts (`scripts/retention_cleanup.py:75-83`).
  - `distributed_traces` lacks uniqueness/index on `(trace_id, span_id)`; `fixes.pipeline_run_id` and `ab_test_results.case_id` are unindexed.
  - ORM omits `ForeignKey` on `Fix.error_id` and `PipelineRun.error_id` and omits `server_default` on `errors.auto_fix_eligible` and `pattern_library.*`.

#### MED-03: Statistical & Persistence Flaws in `AnomalyDetector` and `StrategyMonitor`
- **Category:** Bugs / Monitoring
- **Location:** `monitoring/anomaly_detector.py:56, 162-172, 233-351, 395-399`, `agents/strategy_monitor.py:170, 180, 436`
- **Evidence:**
  - `AnomalyDetector._baseline("error_rate")` computes `STDDEV` of per-span Bernoulli `0/1` instead of per-window error rates; `call_volume` skips zero-span minutes in baseline while dividing by total window minutes in current; `stddev=float(row[1] or 0.001)` (`line 331`) bypasses `BaselineStats.is_usable` (`stddev > 0`), firing false Z-score spikes on constant baselines; `_current_error_rate` and `_current_call_volume` pass identical SQL as primary and fallback queries (`277, 287`).
  - `StrategyMonitor` interpolates `INTERVAL '{lookback_days} days'` (`180`) directly into SQL and uses inconsistent outcome sets between `compute_strategy_win_rates` (`'accepted','auto_accepted','modified'`) and `_scan_postgres` (`'accepted'`).

#### MED-04: Ingestion & Normalizer Edge-Case Crashes + Missing GitHub Deduplication
- **Category:** Bugs / Ingestion
- **Location:** `ingestion/otel_receiver.py:209-213`, `ingestion/normalizer.py:54, 95`, `ingestion/sources/github.py:82`, `ingestion/classifier.py:73`, `api/routers/webhooks.py:86-101`
- **Evidence:**
  - `SpanIngester._parse_simplified` (`otel_receiver.py:209-213`) defaults missing `started_at` to `""`, then runs `datetime.fromisoformat("")` (`ValueError`).
  - `normalizer.py:54` and `github.py:82` call `raw.get("ref", "").replace(...)`, crashing with `AttributeError` when JSON contains `"ref": null`.
  - `classifier.py:73` ANDs `auto_fix` with `error.get("auto_fix_eligible", False)`, blocking rule-classified errors unless `ErrorNormalizer` already recognized `error_class`.
  - `_process_github_error` (`webhooks.py:86-101`) bypasses `ErrorDeduplicator`, storing 16-char signatures instead of 64-char signatures and ingesting duplicate webhook errors.

#### MED-05: Unwired Context/Graph Modules & Crashes in `ContextBuilder` / `BlameAttribution` / `FaultPropagation`
- **Category:** Architecture / Bugs
- **Location:** `context/ast_chunker.py:362`, `context/builder.py:64, 78-87`, `context/blame_attribution.py:136, 164, 267`, `graph/fault_propagation.py:214`
- **Evidence:**
  - `context/blame_attribution.py`, `context/cross_service.py`, `graph/fault_propagation.py`, and `graph/topology.py` are not wired into `ContextBuilder` or `Orchestrator` (despite `DebuggerAgent._build_prompt` checking `bundle.blame_result` and `bundle.cross_service_bundle`, which don't exist on `ContextBundle`).
  - `ast_chunker.py:362` swaps `(svc, lang)` arguments calling `_file_chunk(fp, source, lang, svc)`.
  - `builder.py:64` checks `Path(fp).exists()` against CWD instead of `repo_path`, and `total_tokens` ignores `similar_past_bugs`, `recent_commits`, and `blame_info`.
  - `blame_attribution.py:136` and `fault_propagation.py:214` mix naive (`datetime.min`) and timezone-aware datetimes (`TypeError`).

#### MED-06: Synchronous Blocking I/O Inside `async` Functions & Sequential N+1 Loops
- **Category:** Performance
- **Location:** `agents/fixer.py:40-43, 67-68`, `context/builder.py:64-86`, `patch/applier.py:57-319`, `patch/git_committer.py:40-154`, `export/fine_tuning_exporter.py:348-372`, `api/routers/admin.py:551-572, 1052-1080`, `ingestion/otel_receiver.py:114-118`, `storage/postgres.py:406-423`
- **Evidence:** Multiple `async def` handlers and orchestrator helpers execute blocking `subprocess.run` (`git apply`, `git push` without timeout, `ruff`), `shutil.copy2`, `Minio` HTTP calls, and `SentenceTransformer.encode` directly on the event loop. `admin_throughput` runs 24 sequential SQL `COUNT` queries per request; `admin_rate_limits` calls blocking Redis `KEYS` + N+1 `GET`/`TTL`; `SpanIngester.ingest` opens and commits a Postgres transaction per span.

#### MED-07: Frontend Dead Controls, Broken Live-Tail Flush, Polling-Only Sync, & Accessibility/Mobile Gaps
- **Category:** Frontend/UI
- **Location:** `artisan-admin/src/components/LiveTailToggle.tsx:13, 89-94`, `artisan-admin/src/components/PageHeader.tsx:20-23, 51-70`, `artisan-admin/src/components/Sidebar.tsx:24, 78, 82`, `artisan-admin/src/pages/{Patterns,Strategy,Topology,Errors}.tsx`, `artisan-admin/src/App.tsx:15`
- **Evidence:**
  - `LiveTailToggle` declares `onFlush` but never destructures/wires it (clicking `+{buffered}` toggles pause instead of flushing).
  - `PageHeader` `sync` button only spins an icon locally; `[?]`, `[/]`, `[g]` shortcuts have no listeners; `api: connected` and `uptime 14d 06h` are hardcoded; Sidebar `swagger / openapi.json` links to `#`.
  - `Patterns.tsx` (`edit`), `Strategy.tsx` (`promote →`, `retire`) have buttons with no `onClick` handlers.
  - `@tanstack/react-query` `QueryClientProvider` is mounted in `App.tsx`, and `/api/v1/events/stream` SSE exists on the backend, yet pages use raw `useEffect` + `setInterval` polling.
  - `Topology.tsx:35-37` never aggregates edge stats onto target nodes, leaving leaf services with fabricated `call_count: 10`, and `trace` rows render synthetic bars instead of fetching `/api/v1/traces/{id}`.
  - `Sidebar.tsx` has fixed `w-[240px]` with no mobile drawer; clickable `<tr>` elements lack keyboard/ARIA roles; `eslint` fails with 33 errors (`@typescript-eslint/no-explicit-any`, `no-empty`, `no-require-imports`).

#### MED-08: `scripts/retention_cleanup.py`, `run_demo.py`, & Operational Scripts Broken or Drifted
- **Category:** DevOps / Code Quality
- **Location:** `scripts/retention_cleanup.py:48, 117, 161`, `run_demo.py:167-173`, `scripts/validate_env.py:44, 53-54`, `start_dara.ps1:55, 74-133`, `.env.example` vs `config/settings.py`
- **Evidence:**
  - `retention_cleanup.py` imports non-existent `ErrorEvent`, calls `PostgresClient()` without `database_url`, deletes errors without deleting `fixes` (FK violation), and queries wrong Qdrant collection `"error_contexts"`.
  - `run_demo.py` full-stack mode imports non-existent `QdrantClientWrapper` and instantiates `PostgresClient()`/`RedisClient()` without required URLs, silently falling back to light mode.
  - `.env.example:38` uses `redis://localhost:6379/0` (no password), while `docker-compose.dev.yml:53` requires `dara_dev`; `config/settings.py:243` sets `cors_origins=["http://localhost:3000"]` instead of Vite port `8082`.
  - `start_dara.ps1` swallows Docker Compose errors, omits `alembic upgrade head` and Celery workers, and defaults frontend URL to `5173` instead of `8082`.

#### MED-09: `FineTuningExporter` Quality Filter & MinIO Config Bugs
- **Category:** Bugs / Integration
- **Location:** `export/fine_tuning_exporter.py:250-252, 323-325`
- **Evidence:** Quality filtering checks `min_fix_lines` against `fix_explanation.splitlines()` instead of diff lines, and MinIO initialization reads `minio_endpoint`/`minio_access_key`/`minio_secret_key` (`None` by default) instead of `DatabaseSettings.minio_url`/`minio_root_user`/`minio_root_password`.

#### MED-10: Cross-Service / Multi-Process SSE Blindness & Unbounded Metric Cardinality
- **Category:** Architecture / Performance
- **Location:** `api/events/broadcaster.py:33, 36-47`, `monitoring/metrics.py:36, 66, 127, 133, 145, 151`
- **Evidence:** `EventBroadcaster` stores subscribers in an in-process `set[asyncio.Queue]`, so Celery worker events never reach SSE clients and multi-worker Uvicorn drops events; full queues drop subscribers silently while keeping their HTTP stream alive on heartbeats. Prometheus metrics use unbounded `service`/`error_class` labels and never clear the `anomaly_score` gauge.

---

### 3.4 Low Severity Issues

#### LOW-01: Deprecated Dependencies & Tool Config Warnings
- **Category:** DevOps / Code Quality
- **Location:** `config/llm_router.py:15`, `pyproject.toml:96, 110-123`
- **Evidence:** `google.generativeai` emits `FutureWarning` (`All support for the google.generativeai package has ended`); `pyproject.toml` uses deprecated `[tool.poetry.dev-dependencies]` and top-level `[tool.ruff]` `select`/`ignore`, and suppresses `coroutine.*was never awaited` warnings globally.

#### LOW-02: Swallowed Exceptions, Dead Code, Duplicate Helpers, & Unhygienic Root Runners
- **Category:** Code Quality
- **Location:** Multiple (`agents/strategy_evaluator.py`, `agents/strategy_generator.py`, `agents/fixer.py`, `agents/reviewer.py`, `storage/audit.py`, `storage/neo4j_client.py`, `artisan-admin/src/components/ui/*`, `run_*.py`, `ingest_*.py`, `verify_server.py`)
- **Evidence:** 27 `S110` (`try/except/pass`) occurrences flagged by `ruff`; duplicated `_wilson_interval`, `_extract_patched_content`, `ContextBundle`/`CodeChunk`; ~45 unused shadcn UI files, unused `App.css`/`NavLink.tsx`, and 3 lockfiles (`bun.lock`, `bun.lockb`, `package-lock.json`) in `artisan-admin/`; root scripts (`ingest_demo.py`, `ingest_test.py`, `run_w4_benchmarks.py`, `run_e2e.py`, `run_live_pipeline.py`, `run_phase1_integration.py`) execute at import time without `if __name__ == "__main__":` guards, leak DB/Redis/Qdrant clients, or contain obsolete stubs (`verify_server.py`, `run_w4_benchmarks.py` empty `B1` timer).

#### LOW-03: Non-Constant-Time Admin Token Check, Unrevoked JWTs, & Raw Exception Leakage
- **Category:** Security
- **Location:** `api/routers/admin.py:48, 387, 793, 948, 1094`, `api/routers/auth.py:117-156`
- **Evidence:** `_require_admin` uses `!=` instead of `hmac.compare_digest`; `/auth/login` accepts arbitrary `org_id` without verification; `/auth/refresh` accepts access tokens; `/auth/logout` performs no token revocation; several `admin.py` endpoints return `str(exc)` in error responses.

---

## 4. Testing, Coverage Gaps & Verification Integrity

1. **Two Failing Tests in Current Suite:**
   - `tests/test_rate_limiting.py::TestRateLimitMiddleware::test_check_and_increment_uses_pipeline` (`line 106`) and `tests/test_trace_ingestion.py::TestOtelParser::test_unknown_payload_returns_error` (`line 141`) fail with `RuntimeError: There is no current event loop in thread 'MainThread'` because synchronous `def test_...` methods call `asyncio.get_event_loop().run_until_complete(...)` under Python 3.11 / `pytest-asyncio 1.4.0`.
   - Note: `test_check_and_increment_uses_pipeline` mocks `mock_pipeline.incr = MagicMock()`, hiding the real `await pipe.incr(key)` `TypeError` in `storage/redis_client.py:118`!
2. **Artificially Excluded Code & Coverage Masking:**
   - `pyproject.toml:119` and `.github/workflows/ci.yml:94` pass `--ignore=tests/test_context.py` (even though all 12 tests in `test_context.py` pass).
   - `.coveragerc:2-13` omits `workers/*`, `validation/*`, `monitoring/*`, `output/*`, and excludes `except Exception:` / `pass` blocks from missed lines.
   - Zero test coverage (**0%**) on `api/main.py`, `api/middleware/auth.py`, `api/middleware/logging.py`, `api/routers/auth.py`, `api/routers/errors.py`, `api/routers/events.py`, `api/routers/fixes.py`, `api/routers/health.py`, and `main.py` (`tests/phase4_validation.py` is not named `test_*.py`, so pytest never runs it).
3. **Mocking Masks Real Bugs:**
   - `tests/test_e2e_smoke.py:76-97` uses un-specced `MagicMock`/`AsyncMock` for `PostgresClient`, `RedisClient`, and `GitHubPRCreator`, allowing `Orchestrator` signature mismatches, `CheckConstraint` violations, and empty PR payloads to pass CI.
   - `evaluation/benchmark_harness.py:302-379` runs synthetic fixture simulation (`run_benchmarks.py:91` passes no `orchestrator`) and checks `auto_approved` without `regression_risk == "low"` or `validation.passed`.
4. **Frontend & CI Gaps:**
   - `artisan-admin` has only **1 trivial test** (`expect(true).toBe(true)`) and is not included in `.github/workflows/ci.yml`.
   - CI `lint` job (`ruff check .` + `ruff format --check .`) currently **fails** (304 `ruff check` errors), blocking downstream CI jobs (`needs: lint`).

---

## 5. Technical Debt & Architectural Risks

- **Split Control Planes & Incomplete Consolidation:** Duplicate webhook routers (`api/routers/webhooks.py` vs `api/routes/webhook_github.py`), duplicate models (`ContextBundle`, `CodeChunk`), duplicate Prometheus/Grafana configs (`docker/` vs root), and leftover `scripts/fix_builder.py` / `verify_server.py` indicate rapid iterative patching without structural cleanup.
- **Documentation vs. Reality Divergence:** `FINAL_AUDIT_REPORT.md` declares commit `789d4e7` (`DARA-v2-FROZEN`) verified with 0 failures, `53.60%` coverage, and verified contracts, yet the current repository fails `ruff`, fails 2 `pytest` cases, has 33 frontend ESLint errors, and contains breaking runtime mismatches between `Orchestrator`, `PostgresClient`, `GitHubPRCreator`, `RedisClient`, `LLMRouter`, and `artisan-admin`.
- **Single-Node State Assumptions:** In-memory `EventBroadcaster`, singleton DB/Redis clients bound to a single event loop, and local filesystem `Path(file_path)` assumptions prevent horizontal scaling or containerized API/worker separation.

---

## 6. Prioritized Remediation Roadmap

### Phase 0 — Critical Security & Runtime Blockers (P0)
1. **Enforce Fail-Closed Sandbox Isolation:** Remove silent fallback to host `TestRunner` on Docker errors (`validation/sandbox_runner.py`); fix `docker/sandbox/Dockerfile` (`#` comments, non-root user, preinstalled `pytest-json-report`); stop using `auto_remove=True` before `get_logs()`; add `.wait(timeout=...)` and verify `exit_code == 0`; strip host secrets from `env`; enforce `.resolve().is_relative_to(...)` path checks in `SandboxRunner`, `TestRunner`, `PatchApplier`, and `GitCommitter`.
2. **Wire Authentication & Fix Middleware Order:** Attach `verify_token` globally or per-router in `api/main.py`; remove `"development"` auth bypass default or gate strictly behind explicit opt-in flag; remove hardcoded `"dara-admin-secret"` fallbacks; reverse middleware registration order in `api/main.py` so `CORSMiddleware` wraps `RateLimitMiddleware`; reuse the shared `RedisClient` in `RateLimitMiddleware` instead of creating a pool per request; enforce Slack signature verification on `/slack/events` and fail closed when webhook secrets are unset.
3. **Fix Pipeline Auto-Approve, PR Payload, & Queue Wiring:**
   - Fix `Orchestrator` calls to `update_fix_validation` (pass all required args), `outcome` values (`"auto_merged"`/`"accepted"`/`"rejected"` matching `chk_fixes_outcome`), critical blast-radius blocking in `auto_approve`, and Stage 10 `else` status (`"escalated"` / `"review_rejected"` instead of `"fixed"`).
   - Remove duplicate `create_pr` call in Stage 10/12; reconstruct full `fixed_content` (or teach `GitHubPRCreator` to apply patches via Git Trees/blobs) in both `Orchestrator` and `api/routers/fixes.py`; check HTTP status on GitHub `PUT /contents`.
   - Route `/api/v1/errors/ingest` and `/api/v1/webhooks/github` directly to Celery (`analyze_error.delay(...)`) and `workers/main.py` to import `workers/beat.py`.

### Phase 1 — Database, Storage Clients, & Core Contracts (P1)
4. **Reconcile ORM & Migrations:** Map `PipelineRun.run_metadata` and `AnomalyAlert.metadata_json` to DB column `"metadata"` (or migrate columns); add `example_fix` migration for `pattern_library`; add missing FKs, `ON DELETE CASCADE`, and indexes; set `target_metadata = Base.metadata` in `migrations/env.py`; fix `distributed_traces` PK `(id, started_at)` so TimescaleDB hypertable creation succeeds; add `pipeline_runs` columns or rewrite `StrategyMonitor`/`StrategyGenerator`/`StrategyEvaluator`/`FineTuningExporter` to join `fixes` and `errors`.
5. **Fix Storage & LLM Client Bugs:** Fix `RedisClient.increment_rate_counter` (remove `await` on sync pipeline methods); align `LLMRouter` cache methods with `RedisClient.get_cached`/`set_cached`; add `embedding_batch_size` to `Settings`; fix `Settings.known_github_repos` shadowing; fix `Neo4jClient.execute_write`, duplicate `link_fix_to_pattern`, `$hops` Cypher syntax, and `{label}` allowlisting; wrap `asyncio.to_thread` around blocking `git`/`ruff`/Gemini/`SentenceTransformer`/`Minio` calls; invert `PatternMemory.record_failure` logic so failures decrement `success_rate`.
6. **Fix API Router Runtime Bugs:** Fix `webhooks.py` Slack handlers treating `Fix` ORM models as dicts; fix `admin.py` `.cast(type_=None)` and add `await sess.rollback()` before fallback queries; validate UUID path params with `400`/`422`; remove `repo_path` traversal on `/admin/reindex`.

### Phase 2 — Frontend Alignment, Observability, & DevOps (P2)
7. **Align `artisan-admin` with Backend Contracts:** Implement JWT `/api/v1/auth/login` flow (removing hardcoded `dara-admin-secret` fallback) and pass `X-Org-Id` / `X-Reviewer`; align `Dashboard` KPIs, `Errors` filter query params, and `Fixes` details (`error_class`, non-empty reject `reason`, rollback optimistic state on error); remove permanent `mock.ts` blending/resets; wire `LiveTailToggle.onFlush`, SSE (`/api/v1/events/stream` backed by Redis Pub/Sub for multi-worker), and dead buttons; fix ESLint errors and add React Testing Library tests.
8. **Repair Docker, Prometheus, Grafana & Env Parity:** Add `api`, `celery_worker`, `celery_beat`, and `artisan-admin` services/Dockerfiles; bind prod Prometheus to `0.0.0.0:9090`; unify Prometheus/Grafana configs and dashboard mount paths; fix `dara_fine_tuning_triples_total` metric name and `/api/v1/metrics` auth bypass; sync `.env.example` with `config/settings.py`.

### Phase 3 — Testing Rigor, Lint Hygiene & Code Cleanup (P3)
9. **Fix Failing Tests & Eliminate Coverage Blind Spots:** Replace `asyncio.get_event_loop()` in `test_rate_limiting.py` and `test_trace_ingestion.py` with `async def` tests; remove `--ignore=tests/test_context.py` and `.coveragerc` exclusions for `workers/`, `validation/`, `monitoring/`, `output/`; use `create_autospec(PostgresClient)` in `test_e2e_smoke.py`; add HTTP integration tests for all `api/routers/*` and `api/middleware/auth.py` against a real test database/Redis (Testcontainers).
10. **CI & Code Hygiene:** Fix all 304 `ruff check` errors and `ruff format` drift; add frontend lint/test/build + `docker compose config` + Alembic migration checks to `.github/workflows/ci.yml`; consolidate duplicate webhook/model/config files; remove dead code (`prompts/fix_generator_v1.txt` or wire it cleanly), obsolete scripts (`verify_server.py`, `fix_builder.py`), and unused `artisan-admin` lockfiles/UI boilerplate; migrate `google.generativeai` to `google.genai`.
