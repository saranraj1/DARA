# Production Readiness Roadmap — DARA / ADAA

**Document Role:** Phased Execution Plan, Task Registry & Verification Gates  
**Baseline Assessed:** `main` (`5ce3a69`), [CODEBASE_AUDIT_REPORT.md](CODEBASE_AUDIT_REPORT.md), [PRODUCT_EVOLUTION_REPORT.md](PRODUCT_EVOLUTION_REPORT.md), [ARCHITECTURE_EVOLUTION.md](ARCHITECTURE_EVOLUTION.md)  
**Priority Scale:** `P0` Critical (security/data integrity/core failure) · `P1` Essential (production release blocker) · `P2` High Value · `P3` Strategic · `P4` Optional.

---

## 1. Prioritized Engineering Task Matrix

### Phase 0 — Security, Isolation & Critical Runtime Blockers (`P0`)
| ID | Task | Effort | Impact | Risk | Dependencies | Acceptance Criteria |
|---|---|---|---|---|---|---|
| **P0-1** | **Fail-closed Docker sandbox & path containment** | 3–4d | Eliminates host RCE, secret leaks, and false `passed=True` | Med | Docker daemon | Fix `docker/sandbox/Dockerfile` (`#` comments, non-root user, `pytest-json-report`). Remove host fallback in `SandboxRunner`; remove `auto_remove=True` race; add `.wait(timeout=...)` & `exit_code == 0` check; strip `os.environ` secrets; return `passed=False` when `test_count == 0` or JSON report missing; enforce `.resolve().is_relative_to(...)` in `SandboxRunner`, `TestRunner`, `PatchApplier`, `GitCommitter`. |
| **P0-2** | **Wire mandatory API authentication & fix middleware order** | 2–3d | Closes unauthenticated `/fixes/*/approve`, `/errors/*`, `/traces/*` & Redis leak | Low | None | Attach `verify_token` across all protected routers (`errors`, `fixes`, `traces`, `events`, `admin`). Require explicit `DARA_ALLOW_UNAUTH_DEV=true` for dev bypass; remove `"dara-admin-secret"` fallbacks; bind `org_id` and `reviewer` from verified JWT claims; separate `access`/`refresh` JWT `typ`; reverse `api/main.py` middleware order (`RateLimit` inside `CORS` inside `Logging`); reuse shared `RedisClient` in `RateLimitMiddleware` (0 leaked pools); remove prod `DEV_TOKENS` bypass; enforce HMAC verification on `/slack/events` and fail closed when webhook secrets are unset. |
| **P0-3** | **Fix `Orchestrator` auto-approve, DB persistence, & PR payload contracts** | 2–3d | Stops crashes, constraint violations, empty/duplicate PRs, and unsafe merges | Med | P0-1 | Pass all 5 args to `PostgresClient.update_fix_validation`; emit valid `chk_fixes_outcome` values (`auto_merged`/`accepted`/`rejected`); block `auto_approve` when `blast_risk == "critical"` or `escalation_trigger is not None`; set Stage 10 `else` status to `"escalated"` / `"review_rejected"` (never `"fixed"` on rejection); remove duplicate Stage 12 `create_pr`; fix `fixes.py` & `Orchestrator` PR patch contract (never overwrite files with raw diff text); verify HTTP status on GitHub `PUT`/`POST`. |
| **P0-4** | **Unify ingestion -> Celery queue & load Beat schedule** | 1–2d | Makes ingested errors actually trigger pipeline & scheduled jobs | Low | P0-3 | Replace `redis.push_task("dara:ingestion", ...)` / `"dara:output"` with atomic DB state transition + `analyze_error.delay(...)`; invoke `ErrorDeduplicator` in `_process_github_error`; import `workers.beat` in `workers/main.py`; manage async clients per worker loop without stale closed-loop singletons. |
| **P0-5** | **Fix `RedisClient.increment_rate_counter` & `LLMRouter` cache/settings crashes** | 1–2d | Eliminates `TypeError`/`AttributeError` in rate limiting, LLM caching & embeddings | Low | None | Remove `await` on sync `pipe.incr`/`pipe.expire`; align `LLMRouter` `_get_cache`/`_set_cache` with `RedisClient.get_cached`/`set_cached`; add `embedding_batch_size` to `Settings`; fix `Settings.known_github_repos` shadowing (`known_repos_map`); move `provider.record_request()` before `_call_provider`; offload sync Gemini & `SentenceTransformer` calls to `asyncio.to_thread`; honor `settings.llm_mode`. |

### Phase 1 — Database Integrity, API Contracts & Honest HITL UI (`P1`)
| ID | Task | Effort | Impact | Risk | Dependencies | Acceptance Criteria |
|---|---|---|---|---|---|---|
| **P1-1** | **Reconcile SQLAlchemy ORM with Alembic migrations & TimescaleDB** | 2–3d | Fixes silent persistence failures across `PipelineRun`, `AnomalyAlert`, `PatternLibrary` | Med | None | Map `PipelineRun.run_metadata` and `AnomalyAlert.metadata_json` to DB column `"metadata"`; add Alembic `006` migration for `pattern_library.example_fix`, missing FKs (`pipeline_run_id`, `superseded_by_id`, `ab_test_results.*`), `ON DELETE CASCADE`, and indexes; set `target_metadata = Base.metadata` in `migrations/env.py` and add autogenerate CI check; fix `distributed_traces` PK `(id, started_at)` so `create_hypertable` succeeds cleanly. |
| **P1-2** | **Fix `api/routers/admin.py`, `webhooks.py`, `errors.py`, `fixes.py` runtime bugs** | 2d | Eliminates 500s on `/patterns/stats`, `/anomalies`, Slack buttons & bad UUIDs | Low | P1-1 | Fix `admin.py:1267` `.cast(type_=None)`; add `await sess.rollback()` before fallback queries in `admin_anomalies` and `admin_confidence_trend`; validate UUID path params (422/400); validate `repo_path` against allowlist on `/admin/reindex`; update `webhooks.py` Slack handlers to read `Fix` ORM attributes; pass `root_cause_str` to `PatternMemory.record_success`; enforce idempotency guard on `approve_fix`; consolidate duplicate GitHub webhook routers. |
| **P1-3** | **Fix security retry truncation & post-healing static analysis** | 1d | Ensures security constraints reach `FixerAgent` & healed code is re-audited | Low | None | Pass security rewrite constraints in a dedicated field/section instead of appending past `error["message"][:300]`; re-run `StaticAnalyzer` on `validation.final_fix` after `SandboxRunner` self-healing; fix `Neo4jClient.execute_write`, duplicate `link_fix_to_pattern`, `$hops` Cypher, and `{label}` allowlisting. |
| **P1-4** | **Build `RepoWorkspaceManager` (bare mirror + `commit_sha` worktree)** | 4–5d | Unlocks multi-repo production usage outside DARA's own CWD | Med | P0-1, P0-3 | Configure `service -> repo_url` allowlist; checkout ephemeral worktree at `commit_sha`; route `ContextBuilder`, `FixerAgent`, `PatchApplier`, `SandboxRunner`, and `GitHubPRCreator` (Git Data API / worktree commit) through `RepoWorkspaceManager`; remove `PatchApplier._manual_apply` EOF-appender and `TestRunner` hunk-dropper. |
| **P1-5** | **Align `artisan-admin` with real API, JWT auth, & remove mock masking** | 3–4d | Turns Admin Console into a trustworthy HITL tool | Low | P0-2, P1-2 | Implement JWT `/api/v1/auth/login` flow & remove hardcoded `dara-admin-secret`; align `Dashboard` KPIs with `/admin/stats` (fix `0`/`NaN%`); include `error_class` in `/admin/fixes` list; require non-empty reject `reason` in UI (prevent 422) and revert optimistic state on API error; remove permanent `mock.ts` blending/resets (gate behind explicit `?demo=true`); wire `LiveTailToggle.onFlush`, `Patterns`/`Strategy` action buttons, and `/api/v1/events/stream`; resolve all 33 ESLint errors. |
| **P1-6** | **Containerize `api`, `worker`, `beat`, `frontend` & fix Compose/Grafana/Prometheus** | 2–3d | Enables reproducible staging/prod deployment | Low | P0-2, P0-4 | Add multi-stage Dockerfiles for backend and `artisan-admin`; add `api`, `celery_worker`, `celery_beat`, `artisan-admin` to `docker-compose.{dev,prod}.yml`; bind prod Prometheus to `0.0.0.0:9090` (internal network); align Grafana datasource/dashboard paths and `dara_fine_tuning_triples_total` metric; add `/api/v1/metrics` to auth bypass or scrape token; sync `.env.example` with `config/settings.py`. |
| **P1-7** | **Eliminate failing tests, coverage blind spots & broken CI** | 2–3d | Restores honest CI quality gates | Low | P0-1..P1-3 | Convert `test_rate_limiting.py:106` and `test_trace_ingestion.py:141` to `async def`; remove `--ignore=tests/test_context.py` and `.coveragerc` omissions (`workers/`, `validation/`, `monitoring/`, `output/`); replace un-specced mocks in `test_e2e_smoke.py` with `create_autospec`; add HTTP integration tests for all `api/routers/*` & `auth.py` + Testcontainers Postgres/Redis suite; fix all 304 `ruff check` errors; add frontend lint/test/build + `alembic check` to `.github/workflows/ci.yml`. |

### Phase 2 — High-Value Reliability, Verification & Learning (`P2`)
| ID | Task | Effort | Impact | Risk | Dependencies | Acceptance Criteria |
|---|---|---|---|---|---|---|
| **P2-1** | **Redis Pub/Sub SSE Bridge for cross-process live streaming** | 2d | Live pipeline progress from Celery workers in UI | Low | P0-4, P1-5 | Replace in-memory `EventBroadcaster` with Redis Pub/Sub `dara:events`; emit typed stage events from `Orchestrator`; close slow SSE subscribers cleanly on overflow; add org-scoping filter on `/events/stream`. |
| **P2-2** | **Reproduction-First (Fail-to-Pass) verification gate** | 4–5d | Dramatically lowers false-positive auto-merges | Med | P1-4, P0-1 | Require synthesized or targeted regression test to **fail** on unpatched `commit_sha` worktree and **pass** after patch application before `auto_approve` eligibility. |
| **P2-3** | **Repair reflexive learning, `PatternMemory`, `StrategyMonitor`, & `FineTuningExporter`** | 3d | Fixes inverted failure learning & broken SQL queries | Low | P1-1, P0-4 | Decrement `success_rate` on `record_failure`; unify SHA-256 signature hashing between `MemoryConsolidationAgent` and `PRFeedbackProcessor`; fix `get_fix_by_id` -> `get_fix`; rewrite `StrategyMonitor`/`StrategyGenerator`/`StrategyEvaluator`/`FineTuningExporter` SQL to join `fixes` + `errors`; fix `FineTuningExporter` line-count filter and `minio_*` settings keys; wire `AnomalyDetector` to valid `metadata` column and fix Z-score/rate math. |
| **P2-4** | **Ingestion hardening & async I/O cleanup** | 2d | Eliminates ingestion crashes & event-loop stalls | Low | P1-4 | Fix `otel_receiver.py` empty `started_at`, `normalizer.py`/`github.py` `"ref": null`, and `classifier.py` `auto_fix_eligible` ANDing; batch OTel span inserts; convert `admin_throughput` to single `GROUP BY date_trunc` query; wrap blocking `git`/`Minio`/`ruff` calls in `asyncio.to_thread`. |

### Phase 3 — Strategic Differentiation & Extensibility (`P3`)
| ID | Task | Effort | Impact | Risk | Dependencies | Acceptance Criteria |
|---|---|---|---|---|---|---|
| **P3-1** | **Per-repository repair policy & graduated auto-merge** | 3d | Safe enterprise rollout (`draft_only` -> `auto_pr` -> `auto_merge`) | Low | P2-2, P2-3 | Add repo policy model; default new repos to `draft_only`; unlock `auto_merge` only after meeting configurable acceptance rate & zero-revert history. |
| **P3-2** | **Polyglot sandbox runners (Node/TypeScript & Go)** | 4–5d | Extends sandbox verification beyond Python | Med | P1-4, P0-1 | Route sandbox image + test/lint command by language (`pytest`+`ruff`, `vitest`/`jest`+`eslint`, `go test`+`go vet`). |
| **P3-3** | **Core vs. Optional profile decoupling & dependency pruning** | 2d | Cuts base infra footprint from 9 services to 2 | Low | P1-6 | Remove unused `prefect`, `pyan3`, and deprecated `google-generativeai` (migrate to `google-genai`); make Qdrant, Neo4j, MinIO cleanly optional at startup and in Compose profiles; fix `scripts/retention_cleanup.py`. |

### Phase 4 — Optional Polish (`P4`)
| ID | Task | Effort | Impact | Risk | Dependencies | Acceptance Criteria |
|---|---|---|---|---|---|---|
| **P4-1** | **Frontend bundle splitting, keyboard shortcuts, & UI cleanup** | 2d | Faster UI load (~300 KB vs 972 KB) & UX polish | Low | P1-5 | Route-level `React.lazy()` splitting; implement `[?]`, `[/]`, `[g]` shortcuts; remove ~45 unused shadcn components, `App.css`, `NavLink.tsx`, and duplicate lockfiles (`bun.lock`/`bun.lockb` vs `package-lock.json`). |
| **P4-2** | **Root runner script hygiene & documentation sync** | 1d | Clean onboarding & accurate operator docs | Low | P1-6 | Remove obsolete `verify_server.py` / `scripts/fix_builder.py`; fix `run_demo.py` imports; add `__main__` guards and client `.close()` cleanup; align `README.md` / `FINAL_AUDIT_REPORT.md` with verified reality. |

---

## 2. Implementation Phases & Dependency Flow

```mermaid
flowchart LR
    M0["M0: Security & Core Unblock<br/>(P0-1..P0-5)"] --> M1["M1: Schema, API & Repo Worktrees<br/>(P1-1..P1-4)"]
    M1 --> M2["M2: Honest UI, Compose & CI Gates<br/>(P1-5..P1-7)"]
    M2 --> M3["M3: Fail-to-Pass, SSE & Learning<br/>(P2-1..P2-4)"]
    M3 --> M4["M4: Policies, Polyglot & Hardening<br/>(P3-1..P3-3, P4)"]
```

---

## 3. Production Deployment Milestones & Exit Criteria

1. **Milestone 1 — Internal Alpha (End of Phase 0 + P1-1..P1-4):**
   - *Exit Gate:* Live ingestion via `POST /api/v1/errors/ingest` enqueues Celery, executes `Orchestrator` against a Testcontainers PostgreSQL + Redis + Docker Sandbox + test Git repo, and opens a valid **Draft PR** containing a verified patch without touching host files or leaking secrets.
2. **Milestone 2 — Controlled Staging Burn-In (End of Phase 1):**
   - *Exit Gate:* CI passes **100%** (Ruff, mypy/tsc, ESLint, backend unit + Testcontainers integration tests, Alembic up/down + autogenerate check, Docker Compose build, Vite build). `artisan-admin` runs against live API with JWT auth and zero `mock.ts` fallback. Run 7-day staging soak against seeded synthetic & real staging errors with Prometheus/Grafana dashboards verified live.
3. **Milestone 3 — Production Canary (`draft_only` mode, End of Phase 2):**
   - *Exit Gate:* Deploy to production for 1–2 non-critical internal services in `draft_only` mode (auto-merge disabled). Verify `Fail-to-Pass` rate, zero sandbox escapes, SSE live updates, and PR acceptance feedback loop updating `PatternMemory` accurately.
4. **Milestone 4 — General Production Availability (Phase 3):**
   - *Exit Gate:* Enable policy-driven `auto_merge` selectively on repos meeting `>= 90%` PR acceptance over `>= 20` PRs with `0` reverts, backed by automated retention cleanup (`scripts/retention_cleanup.py`), runbooks, and alerting on `sandbox_unavailable` / error-surge anomalies.
