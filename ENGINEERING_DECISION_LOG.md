# Engineering Decision Log — DARA / ADAA

**Document Role:** Architecture Decision Records (ADRs), Trade-Off Analysis & Rejected Alternatives  
**Baseline Assessed:** `main` (`5ce3a69`), [CODEBASE_AUDIT_REPORT.md](CODEBASE_AUDIT_REPORT.md), [ARCHITECTURE_EVOLUTION.md](ARCHITECTURE_EVOLUTION.md)

---

## ADR-001: Modular Monolith with Tiered Core vs. Optional Infrastructure
- **Context:** `[FACT]` The current repository ships Compose definitions for 9 stateful/observability services (`postgres`, `redis`, `qdrant`, `neo4j`, `minio`, `elasticsearch`, `kibana`, `prometheus`, `grafana`, `jaeger`) plus unused `prefect` and `pyan3` dependencies in `pyproject.toml`, while `api`, `workers`, and `artisan-admin` lack Dockerfiles/Compose services and core inter-module contracts fail.
- **Decision:** Keep DARA as a **Modular Monolith (FastAPI + Celery)** with **2 mandatory core stores (PostgreSQL + Redis)** and **cleanly feature-flagged optional services** (Qdrant, Neo4j, MinIO, Elasticsearch/Kibana) via Compose profiles and graceful capability checks.
- **Alternatives Considered:**
  1. *Decompose into microservices* (Ingestion Service, Context Service, Sandbox Service, Feedback Service) — **Rejected:** Adds network hops, distributed failure modes, schema versioning overhead, and deployment complexity with zero current scale justification.
  2. *Keep all 9 stores mandatory* — **Rejected:** High RAM footprint (~10+ GB in prod Compose), brittle local/CI setup, and blocks adoption for teams that only want triage + verified draft PRs.
  3. *Replace Qdrant with `pgvector` immediately* — **Deferred/Optional:** Qdrant is already implemented (`storage/qdrant_client.py`); making it optional first preserves existing work without premature DB migration, while keeping `pgvector` open as a future simplification if Qdrant maintenance proves unnecessary.
- **Trade-Offs:** Requires explicit `if settings.enable_*` gating and graceful degradation paths, in exchange for 5-minute core setup and clean CI reproducibility.

---

## ADR-002: Default to Draft PRs & Fail-to-Pass Verification Over Confidence-Threshold Auto-Merge
- **Context:** `[FACT]` `Orchestrator` currently evaluates `auto_approve` using LLM self-reported `confidence_retained >= 0.88`, `regression_risk == "low"`, `validation.passed`, and `validation.sandbox_passed`. Meanwhile `SandboxRunner`/`TestRunner` mark `passed=True` even when `pytest_report.json` is absent or `0` tests ran (`tests/test_validation_engine.py:371,385`), and `critical_blast_radius` fails to block `auto_approve`.
- **Decision:** Default all generated fixes to **GitHub Draft PRs** (HITL merge) and require **Fail-to-Pass reproduction verification** (`test_count >= 1` + reproduction test observed failing pre-patch and passing post-patch) plus deterministic gates (`critical_blast_radius` hard-block, `StaticAnalyzer` + `SecurityAuditor` on the final post-healing patch) before a repo can graduate to opt-in `auto_merge`.
- **Alternatives Considered:**
  1. *Retain `0.88` confidence auto-merge as default* — **Rejected:** Uncalibrated neural confidence (`FAILURE_MODES.md` Mode 1) combined with incomplete test suites makes unreviewed auto-merge unacceptable in production repositories.
  2. *Remove auto-merge completely* — **Rejected:** Graduated per-repo policy preserves DARA's automation value for genuinely repetitive, well-tested classes once historical PR acceptance (`>= 90%`) is empirically proven.
- **Trade-Offs:** Lower initial autonomous merge count in exchange for zero silent regressions and real user trust.

---

## ADR-003: Single Celery Queue Topology & Atomic DB State Machine
- **Context:** `[FACT]` `api/routers/errors.py`, `webhooks.py`, and `fixes.py` push JSON messages to custom Redis lists (`"dara:ingestion"`, `"dara:output"`) that have zero consumers, while Celery workers consume `"dara:analysis"` / `"dara:indexing"` and `workers/main.py` never imports `workers/beat.py`. Additionally, `admin_analyse_error` has a TOCTOU race between reading `error.status` and updating it to `"analyzing"`.
- **Decision:** Eliminate custom `"dara:ingestion"` / `"dara:output"` Redis lists. Persist deduplicated errors in PostgreSQL, dispatch directly via Celery (`analyze_error.apply_async`), import `workers.beat` inside `workers/main.py`, and guard execution via an atomic PostgreSQL conditional `UPDATE ... WHERE status IN ('pending', 'failed') RETURNING id`.
- **Alternatives Considered:**
  1. *Build a separate daemon consumer polling `BRPOP dara:ingestion`* — **Rejected:** Reinvents Celery's task serialization, retries, dead-lettering, and Flower observability with another process to monitor.
  2. *Replace Celery with Prefect* (currently unused in `pyproject.toml`) — **Rejected:** Unnecessary rewrite; Celery + Redis is already integrated and standard for Python/FastAPI background tasks.
- **Trade-Offs:** Couples API ingestion dispatch directly to Celery broker availability (mitigated by persisting the `Error` row in PostgreSQL first so a periodic sweeper can re-enqueue stuck `"pending"` rows if Redis briefly blips).

---

## ADR-004: Fail-Closed Docker Sandbox (`docker/sandbox/Dockerfile`) with Zero Host Fallback
- **Context:** `[FACT]` `validation/sandbox_runner.py` catches any Docker/testcontainers exception (including `NotFound` caused by its own `auto_remove=True` + `get_logs()` order) and silently falls back to `TestRunner` on the host OS, inheriting `os.environ` secrets (`GROQ_API_KEY`, `POSTGRES_URL`, `JWT_SECRET`) and allowing `../` path traversal. `docker/sandbox/Dockerfile` also fails to build (`"""` comments) and lacks `pytest-json-report`.
- **Decision:** Repair `docker/sandbox/Dockerfile`, build a dedicated non-root sandbox image, **delete the host fallback in `SandboxRunner`**, remove `auto_remove=True` until after `wait(timeout=...)` + `get_logs()`, pass an empty sanitized environment, and fail closed (`sandbox_passed=False`, escalate to human) whenever Docker is unavailable or `test_count == 0`.
- **Alternatives Considered:**
  1. *Keep host `TestRunner` fallback for local dev without Docker* — **Rejected:** Executing untrusted AI patches on the API/worker host with full credentials is a Critical RCE vulnerability. Local dev without Docker should explicitly run in `dry_run` / `static_only` mode that forces human review and blocks auto-approve.
  2. *Use Firecracker / gVisor microVMs* — **Deferred:** Worth considering for multi-tenant SaaS later, but hardened Docker (`network=none`, `cap_drop=ALL`, `no-new-privileges`, `read_only`, `pids_limit`, non-root) satisfies single-tenant/VPC deployments without new host kernel dependencies.
- **Trade-Offs:** Requires Docker socket access on validation workers and disables sandbox execution in environments lacking Docker (safely escalating instead of running on host).

---

## ADR-005: Managed `RepoWorkspaceManager` & Git Data API PRs Over CWD Paths & `PUT /contents`
- **Context:** `[FACT]` `ContextBuilder`, `FixerAgent`, `PatchApplier`, and `TestRunner` resolve `Path(file_path)` against the DARA process's CWD; `FixerAgent` asks for `"COMPLETE fixed file"` from a 1,500-char snippet; `PatchApplier._manual_apply` appends `+` lines to EOF; `Orchestrator` passes `unified_diff` where `GitHubPRCreator` requires `fixed_content` (causing empty PRs); and `api/routers/fixes.py` passes raw diff text as `fixed_content` (corrupting target files).
- **Decision:** Introduce `RepoWorkspaceManager` managing allowlisted bare Git mirrors + ephemeral worktrees checked out at exact `error.commit_sha` with strict `.resolve().is_relative_to(worktree)` checks. Apply unified diffs strictly via `git apply --check` / `git apply` (removing EOF-appender fallbacks), and create PRs via GitHub's Git Data API (or worktree commit) from the verified diff.
- **Alternatives Considered:**
  1. *Keep reconstructing `fixed_content` and calling `PUT /contents/{fp}`* — **Rejected:** `PUT /contents/{fp}` creates one commit per file, fails on multi-file atomic changes, and silently drops or corrupts files when unified diffs vs full contents drift.
  2. *Require users to mount every service repo into DARA's container* — **Rejected:** Does not scale beyond 1 repo and pins everything to a single `HEAD` commit rather than `error.commit_sha`.
- **Trade-Offs:** Adds disk storage for bare Git mirrors and shallow clone/fetch latency (mitigated by local mirror caching and `commit_sha` worktree reuse).

---

## ADR-006: Redis Pub/Sub Bridge for Cross-Process SSE Streaming
- **Context:** `[FACT]` `api/events/broadcaster.py` holds an in-memory `set[asyncio.Queue]` inside the FastAPI process. Celery workers run in separate processes and cannot emit events to it, multi-worker Uvicorn drops subscribers across workers, and `artisan-admin` falls back to `setInterval` polling + `mock.ts`.
- **Decision:** Back `EventBroadcaster` with Redis Pub/Sub (`dara:events` channel), filter SSE streams by authenticated `org_id`, and close slow subscribers cleanly on queue overflow instead of silently dropping events.
- **Alternatives Considered:**
  1. *Use WebSockets instead of SSE* — **Rejected:** Events are unidirectional server-to-client progress updates; SSE already exists (`api/routers/events.py`), works cleanly over standard HTTP/2 proxies, and supports automatic browser reconnection.
  2. *Keep polling-only UI* — **Rejected:** Wastes DB/API queries (`admin_throughput` runs 24 queries per poll) and hides live pipeline stage transitions during incidents.
- **Trade-Offs:** Redis Pub/Sub is fire-and-forget (acceptable because durable state always lives in PostgreSQL `pipeline_runs`, and SSE clients fetch initial state on connect/reconnect).

---

## ADR-007: Fail-Closed API Authentication, Corrected Middleware Order & Explicit Demo Mode
- **Context:** `[FACT]` `api/middleware/auth.py:58` (`verify_token`) is never wired into `api/main.py`; `RateLimitMiddleware` is registered *last* (running *outside* `CORSMiddleware` and `LoggingMiddleware`), leaks a Redis pool per request, and skips limits for `DEV_TOKENS` in production; `artisan-admin` hardcodes `'dara-admin-secret'` and blends `mock.ts` into live views.
- **Decision:** Wire `verify_token` on all non-health/non-webhook/non-auth routes, reverse middleware registration order (`RateLimitMiddleware` first, `CORSMiddleware` second, `LoggingMiddleware` last), reuse a single shared `RedisClient`, bind `org_id` and `reviewer` exclusively from verified JWT claims, enforce fail-closed webhook HMAC verification, and move `artisan-admin` `mock.ts` behind an explicit `?demo=true` flag.
- **Alternatives Considered:**
  1. *Delegate auth to an external reverse proxy (Nginx/Envoy) only* — **Rejected:** Leaves local/Docker deployments and internal service calls unauthenticated and breaks JWT `org_id` / `reviewer` enforcement in FastAPI.
- **Trade-Offs:** Requires initial JWT login in `artisan-admin` and proper secret configuration in `.env` (no silent `"dara-admin-secret"` fallback).

---

## ADR-008: Contract-Verified Testing (`create_autospec` + Testcontainers) Over Un-Specced Mocks
- **Context:** `[FACT]` `tests/test_e2e_smoke.py` used un-specced `MagicMock`/`AsyncMock` for `PostgresClient`, `RedisClient`, and `GitHubPRCreator`, allowing signature mismatches (`update_fix_validation`), SQL `CheckConstraint` failures (`"auto_accepted"`), and wrong PR payloads to report "371 passed" while failing in reality. Meanwhile `.coveragerc` omitted `workers/`, `validation/`, `monitoring/`, `output/`, and `pyproject.toml` ignored `tests/test_context.py`.
- **Decision:** Require `create_autospec(..., instance=True)` for any unit mock, eliminate `.coveragerc` omissions and `--ignore=tests/test_context.py`, convert remaining `asyncio.get_event_loop()` tests to `async def`, add HTTP `TestClient` tests for all routers, and run at least one unmocked **Testcontainers (PostgreSQL + Redis + Docker Sandbox)** end-to-end integration suite in CI.
- **Alternatives Considered:**
  1. *Keep mocked unit-only CI* — **Rejected:** Proven empirically by this audit to produce false confidence while critical DB, queue, and PR contracts are broken.
- **Trade-Offs:** Slightly longer CI runtime for the integration job, offset by catching real SQL, Alembic, Redis, and Docker regressions before merge.
