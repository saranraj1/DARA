# Architecture Evolution — DARA / ADAA

**Document Role:** Principal Systems Architecture Blueprint  
**Baseline Assessed:** `main` (`5ce3a69`) & [CODEBASE_AUDIT_REPORT.md](CODEBASE_AUDIT_REPORT.md)  
**Epistemic Legend:** `[FACT]` (observed in code/tests), `[ASSUMPTION]` (operational/workload premise), `[RECOMMENDATION]` (proposed architecture).

---

## 1. Existing Architecture Assessment

### 1.1 Architectural Strengths Worth Preserving
- `[FACT]` **Deterministic Harness Around Probabilistic LLMs:** The core design pattern in `agents/orchestrator.py`—wrapping `DebuggerAgent`, `FixerAgent`, and `ReviewerAgent` inside deterministic validation (`StaticAnalyzer`, `SecurityAuditor`, `SandboxRunner`), blast-radius analysis, and multi-predicate approval gates—is fundamentally sound and avoids naive agent loops.
- `[FACT]` **Clean Separation of Domain Packages:** Ingestion (`ingestion/`), context (`context/`), graph (`graph/`), agents (`agents/`), validation (`validation/`), patch (`patch/`), output (`output/`), and storage (`storage/`) already form clean modular boundaries with Pydantic contracts (`api/models/`).
- `[FACT]` **Asynchronous SQLAlchemy 2.0 + Alembic + Structlog + Prometheus Primitives:** Modern async foundations exist and can be hardened without rewriting the stack.

### 1.2 Structural & Architectural Flaws Identified
1. **`[FACT]` Split-Brain Queueing & Unwired Scheduler:**
   - API routers (`api/routers/errors.py:88-90`, `webhooks.py:95-98`, `fixes.py:174`) push JSON payloads to Redis lists (`"dara:ingestion"`, `"dara:output"`), while Celery workers (`workers/main.py:29-32`) listen on `"dara:analysis"` and `"dara:indexing"`. Neither `"dara:ingestion"` nor `"dara:output"` has a consumer.
   - `workers/main.py` never imports `workers/beat.py`, leaving `beat_schedule={}`.
2. **`[FACT]` Broken Contract Boundaries Masked by Un-specced Mocks:**
   - `Orchestrator` vs `PostgresClient` (`update_fix_validation` arity mismatch; `"auto_accepted"` violating `chk_fixes_outcome`).
   - `Orchestrator` & `api/routers/fixes.py` vs `GitHubPRCreator` (unified diff vs whole-file `fixed_content` mismatch).
   - `LLMRouter` vs `RedisClient` (`get`/`setex` + `.decode()` vs `get_cached`/`set_cached` with `decode_responses=True`).
   - `StrategyMonitor`/`StrategyGenerator`/`StrategyEvaluator`/`FineTuningExporter` vs `PipelineRun` ORM (querying non-existent columns).
3. **`[FACT]` Unsafe Host/CWD Assumptions & Fail-Open Fallbacks:**
   - `ContextBuilder`, `FixerAgent`, `PatchApplier`, `SandboxRunner`, and `TestRunner` assume target repositories live at local CWD without workspace isolation or path-traversal containment.
   - `SandboxRunner` falls back to host `TestRunner` on Docker errors (`auto_remove=True` + `get_logs()` race), leaks host `os.environ` secrets, and treats missing `pytest_report.json` as `passed=True`.
4. **`[FACT]` Premature Infrastructure Sprawl vs. Single-Node State:**
   - `docker-compose.dev.yml` / `docker-compose.prod.yml` spin up 9 infrastructure services (`postgres`, `redis`, `qdrant`, `neo4j`, `minio`, `elasticsearch`, `kibana`, `prometheus`, `grafana`, `jaeger`)—with `prefect` and `pyan3` also in `pyproject.toml`—yet `api`, `celery_worker`, `celery_beat`, and `artisan-admin` are absent from Compose, and `EventBroadcaster` (`api/events/broadcaster.py:33`) uses an in-memory `set[asyncio.Queue]` that cannot receive events from Celery worker processes.
5. **`[FACT]` Unwired Auth & Inverted Middleware Stack:**
   - `verify_token` (`api/middleware/auth.py:58`) is dead code; `RateLimitMiddleware` runs *outside* `CORSMiddleware` and `LoggingMiddleware` and leaks a new Redis connection pool on every HTTP request.

---

## 2. Target Architecture & Component Interactions

The evolved architecture keeps DARA as a **well-structured Modular Monolith (FastAPI + Celery)**—adding **zero** new microservices—while fixing queue topology, introducing a managed Git workspace/worktree abstraction, enforcing fail-closed security boundaries, consolidating event streaming via Redis Pub/Sub, and separating mandatory core stores from optional capability profiles.

```mermaid
flowchart TB
    subgraph Clients ["External & HITL Clients"]
        IngestSrc["OTel / GitHub Webhooks / Slack / CI"]
        UI["artisan-admin (React + JWT + SSE)"]
    end

    subgraph Edge ["FastAPI Edge Layer (Stateless, Multi-Worker Safe)"]
        MW["Middleware Stack: Logging -> CORS -> Auth -> RateLimit (Shared Redis)"]
        Routers["Versioned API /api/v1 (errors, fixes, traces, admin, auth, webhooks, events)"]
        PubSubBridge["SSE EventBridge (Subscribes to Redis Pub/Sub 'dara:events')"]
    end

    subgraph CoreInfra ["Mandatory Core Infrastructure"]
        PG[("PostgreSQL 16 (+ TimescaleDB optional)")]
        Redis[("Redis 7 (Celery Broker + Cache + RateLimit + Pub/Sub)")]
    end

    subgraph Workers ["Celery Workers + Beat (workers/main.py imports beat.py)"]
        IngestTask["Idempotent Orchestration Task (SELECT FOR UPDATE SKIP LOCKED)"]
        Orch["Orchestrator Pipeline Harness"]
        RepoMgr["RepoWorkspaceManager (Bare Mirror Cache + Ephemeral Worktrees at commit_sha)"]
        Agents["LLM Agents (Debugger / Fixer / Reviewer) via Async LLMRouter"]
        Sandbox["Fail-Closed SandboxRunner (Custom Sandbox Image, network=none, ro root, no host fallback)"]
        PR["GitHubPRCreator (Git Data API Tree/Commit/Ref -> Draft or Ready PR)"]
        Beat["Periodic Beat Tasks (AnomalyDetector, StrategyMonitor, Consolidation, Retention)"]
    end

    subgraph OptionalInfra ["Optional Profiled Engines (Feature-Flagged)"]
        Qdrant[("Qdrant (Semantic Code & Error Search)")]
        Neo4j[("Neo4j (Cross-Service Blast Radius Graph)")]
        MinIO[("MinIO (Fine-Tuning JSONL Archive)")]
    end

    IngestSrc --> MW --> Routers
    UI <--> MW
    UI <-- "SSE" --> PubSubBridge

    Routers --> PG
    Routers -- ".delay(error_id)" --> Redis
    Redis --> IngestTask --> Orch
    Orch <--> PG
    Orch <--> RepoMgr
    Orch <--> Agents
    Orch --> Sandbox
    Orch --> PR
    Orch -- "Publish stage events" --> Redis
    Redis -- "Pub/Sub" --> PubSubBridge

    Orch -. "if enabled" .-> Qdrant
    Orch -. "if enabled" .-> Neo4j
    Beat --> PG
    Beat -. "if enabled" .-> MinIO
```

### 2.1 Core Architectural Changes

1. **Unified Ingestion-to-Worker Execution Flow (`Single Queue Topology`)**
   - `[RECOMMENDATION]` Remove the dead `"dara:ingestion"` and `"dara:output"` custom Redis list pushes.
   - `POST /api/v1/errors/ingest` and verified webhook handlers persist the normalized/deduplicated `Error` row in PostgreSQL and immediately enqueue `analyze_error.apply_async(args=[error_id], task_id=f"analyze:{error_id}")` (when `auto_fix_eligible` or policy allows), or expose explicit dispatch.
   - `workers/main.py` explicitly imports `workers.beat` so Beat schedules load reliably.
   - **Idempotency & Concurrency Guard:** `analyze_error` acquires a row-level lock (`SELECT ... FOR UPDATE SKIP LOCKED`) or transitions `errors.status` atomically (`UPDATE errors SET status='analyzing' WHERE id=:id AND status='pending' RETURNING id`) before running `Orchestrator`, eliminating the TOCTOU race present in `admin_analyse_error` (`api/routers/admin.py:817-834`).

2. **Cross-Process Event Streaming (`Redis Pub/Sub -> SSE`)**
   - `[RECOMMENDATION]` Replace the in-process `EventBroadcaster` (`api/events/broadcaster.py`) with a thin Redis Pub/Sub bridge (`dara:events` channel).
   - Both API handlers (e.g., error ingested, fix approved/rejected) and Celery workers (stage transitions, sandbox results, anomalies) publish typed JSON envelopes (`{"type": "...", "org_id": "...", "error_id": "...", "payload": {...}}`).
   - FastAPI's SSE endpoint (`/api/v1/events/stream`) subscribes per client (filtered by authenticated `org_id`) with bounded queues (`asyncio.Queue(maxsize=128)`); on `QueueFull`, close/terminate the slow consumer cleanly with an explicit `"overflow"` event instead of silently dropping events while keeping heartbeats open.

3. **Managed `RepoWorkspaceManager` & Clean Unified-Diff Patch Contract**
   - `[RECOMMENDATION]` Replace local-CWD `Path(file_path)` reads across `ContextBuilder`, `FixerAgent`, `PatchApplier`, `TestRunner`, and `SandboxRunner` with a `RepoWorkspaceManager`:
     - Resolves `service -> repo_url` strictly from an explicit allowlisted registry (`ServiceRegistry` / validated config map, fixing `known_github_repos` shadowing in `config/settings.py`).
     - Maintains bare Git mirrors under a dedicated workspace volume and checks out ephemeral detached worktrees at exact `error.commit_sha` (or default branch HEAD).
     - Enforces canonical path containment (`target.resolve().is_relative_to(worktree.resolve())`) on every file read, patch application, and static check.
   - **Patch Application Contract:**
     - `FixerAgent` prompts receive line-numbered target file content (or explicit bounded window + AST imports) and produce a patch verified with `git apply --check` inside the worktree. Delete `PatchApplier._manual_apply`'s EOF line-appender and `TestRunner._apply_patch`'s hunk-dropping fallback—if `git apply` fails, feed the apply error back to `FixerAgent` or fail closed.
     - `GitHubPRCreator` commits the verified worktree diff or uses GitHub's Git Data API (`GET ref` -> `POST blob` -> `POST tree` -> `POST commit` -> `POST ref` -> `POST pulls`) so **both** `Orchestrator` and `api/routers/fixes.py` operate on the exact same `PatchFile` unified diff contract without ever overwriting full files via `PUT /contents/{fp}` with diff text.

4. **Fail-Closed Container Sandbox & Reproduction-First Verification**
   - `[RECOMMENDATION]`
     - Fix `docker/sandbox/Dockerfile` (valid `#` comments, non-root `sandbox` user, preinstalled `pytest`, `pytest-timeout`, `pytest-json-report`, `ruff`, `bandit`) and build/tag it as DARA's dedicated sandbox image (`DARA_SANDBOX_IMAGE`).
     - **Delete the silent host fallback** (`SandboxRunner._run_file_based`). If Docker is unavailable or container execution fails, return `sandbox_passed=False, blocking_issues=["sandbox_unavailable"]` and route to human review—never execute untrusted AI patches on the host.
     - Remove `auto_remove=True` from the `DockerContainer` context manager; read `container.get_wrapped_container().wait(timeout=...)`, check `StatusCode == 0`, read logs (`stdout`/`stderr`), then remove the container in `finally`.
     - Run with `network_mode="none"`, `read_only=True` + writable `/tmp` & mounted ephemeral worktree, `cap_drop=["ALL"]`, `security_opt=["no-new-privileges:true"]`, `pids_limit=128`, `mem_limit="512m"`, `nano_cpus=500_000_000`, and a sanitized environment (`env={"PYTHONDONTWRITEBYTECODE": "1"}`—zero host `os.environ` secrets).
     - **Honest Verification Semantics:** Missing `pytest_report.json` or `test_count == 0` must never set `sandbox_passed = True`. Require `exit_code == 0` and `test_count >= 1` (ideally including a synthesized reproduction test verified **Fail-to-Pass**: fails pre-patch, passes post-patch). Re-run `StaticAnalyzer` and `SecurityAuditor` on the **final** post-self-healing patch before `ReviewerAgent`.

5. **Database & Storage Consolidation**
   - `[RECOMMENDATION]`
     - Fix `storage/models.py` vs migrations (`PipelineRun.run_metadata = mapped_column("metadata", JSONB)`, `AnomalyAlert.metadata_json = mapped_column("metadata", JSONB)`, add `example_fix` migration on `pattern_library`, set `target_metadata = Base.metadata` in `migrations/env.py`, add missing FKs + `ON DELETE CASCADE` + indexes).
     - Fix `distributed_traces` PK to `(id, started_at)` so TimescaleDB hypertable creation succeeds cleanly (with an explicit fallback/non-Timescale mode when running on standard PostgreSQL).
     - Fix `PostgresClient`, `RedisClient`, `QdrantStore`, `Neo4jClient` lifecycle management: bind async clients to app/worker lifespan (not stale module singletons across closed Celery event loops), fix `RedisClient.increment_rate_counter` (sync pipeline queueing), fix `LLMRouter` cache methods (`get_cached`/`set_cached`), fix `Neo4jClient.execute_write` / duplicate `link_fix_to_pattern` / `$hops` Cypher / label allowlisting.
     - Make Qdrant, Neo4j, and MinIO **cleanly optional** via startup health checks and `enable_*` feature flags—degrading gracefully with structured status rather than crashing core pipeline execution. Drop unused `prefect`, `pyan3`, and deprecated `google-generativeai` (migrate to `google-genai`), and keep Elasticsearch/Kibana strictly behind `--profile logging`.

6. **Security & Trust-Boundary Architecture**
   - `[RECOMMENDATION]`
     - **Middleware Order in `api/main.py`:** Register `RateLimitMiddleware` -> `AuthMiddleware`/router dependencies -> `CORSMiddleware` -> `LoggingMiddleware` (remembering Starlette wraps **last-added outermost**, so register `RateLimitMiddleware` *first*, `CORSMiddleware` *after* it, and `LoggingMiddleware` *last*). Add `X-API-Key` and `X-Reviewer` to `CORSMiddleware.allow_headers`.
     - **Mandatory Auth Everywhere:** Attach `verify_token` to all `/api/v1/{errors,fixes,traces,events,admin}` routers. Remove the `"development"` auth bypass default (require explicit `DARA_ALLOW_UNAUTH_DEV=true` + `environment == "development"`), remove hardcoded `"dara-admin-secret"` fallbacks, bind `org_id` and `reviewer` strictly from verified JWT claims (not spoofable headers), separate `access` vs `refresh` JWT `typ` claims, and implement Redis-backed JTI revocation on `/logout`.
     - **Fail-Closed Webhooks:** Enforce HMAC-SHA256 verification on `/api/v1/slack/events`, `/api/v1/slack/interactions`, `/api/v1/webhooks/github`, and `/webhooks/github/pr-feedback` (consolidate the two GitHub webhook routers under `/api/v1/webhooks/github`), rejecting requests when secrets are unconfigured unless explicitly in local test mode.

---

## 3. Design Principles & Technology Decisions

| Principle | Concrete Application in DARA |
|---|---|
| **Fail Closed on Safety & Security** | Sandbox failures, missing tests, critical blast radius, and unset webhook/JWT secrets block automation and escalate—never pass or fall back to host execution. |
| **Single Source of Truth per Concern** | One queue mechanism (Celery), one GitHub webhook router, one `ContextBundle`/`CodeChunk` schema, one PR creation mechanism (Git Data API / worktree commit from unified diff). |
| **Core Minimalism, Optional Extensions** | PostgreSQL + Redis are the only mandatory stateful dependencies; Qdrant, Neo4j, MinIO, Prometheus/Grafana/Jaeger are cleanly decoupled optional layers. |
| **Async Purity & Event-Loop Hygiene** | All blocking subprocess/file/sync-SDK calls (`git`, `ruff`, `bandit`, `semgrep`, `SentenceTransformer`, `Minio`, Gemini sync SDK) execute via `asyncio.to_thread` or dedicated worker pools with explicit timeouts. |
| **Contract-Tested Boundaries** | Integration tests use `create_autospec` (not bare `MagicMock`) and Testcontainers PostgreSQL/Redis so ORM constraints, SQL queries, and Celery tasks cannot drift silently. |

---

## 4. Scalability, Concurrency & Reliability Considerations

- `[ASSUMPTION]` Target production load is **10–500 error events/minute** across 5–50 microservices, with bursty incident spikes (e.g., 1,000 duplicate exceptions during a bad deploy).
- **Ingestion Burst Handling:**
  - `ErrorDeduplicator` must run **before** Celery dispatch on *all* ingestion paths (REST, GitHub webhook, Slack, OTel) using an atomic PostgreSQL `INSERT ... ON CONFLICT (signature) DO UPDATE` (or unique partial index on active statuses) so concurrent duplicate errors never spawn duplicate LLM runs.
  - Batch OTel span ingestion (`SpanIngester.ingest`) into a single bulk `INSERT` transaction rather than committing per span.
- **Worker Concurrency & Backpressure:**
  - Rate-limit LLM provider calls across concurrent Celery workers using a Redis token-bucket/sliding-window reservation *before* calling the provider (fixing `config/llm_router.py:148`, which calls `record_request()` after completion).
  - Run CPU/IO-heavy `SandboxRunner` containers in a bounded worker concurrency pool (`CELERY_CONCURRENCY`, per-container `mem_limit=512m`, `nano_cpus=0.5`) so burst incidents queue cleanly in Celery instead of OOM-killing the host.
- **Horizontal API Scaling:**
  - Moving `RateLimitMiddleware` to a shared Redis client, `EventBroadcaster` to Redis Pub/Sub, and JWT revocation to Redis allows multiple stateless FastAPI/Uvicorn workers behind a load balancer without cross-worker state drift.
- **Database Reliability:**
  - Fixing `admin_throughput` (single `GROUP BY date_trunc` query instead of 24 sequential queries), adding indexes on `fixes.pipeline_run_id`, `ab_test_results.case_id`, and `distributed_traces(trace_id, span_id)`, and repairing `scripts/retention_cleanup.py` prevent unbounded table growth and query latency degradation.
