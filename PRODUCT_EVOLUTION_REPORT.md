# Product Evolution Report — DARA / ADAA

**Document Role:** Product & Systems Strategy Assessment (`/office-hours` + Principal Engineering Review)  
**Baseline Assessed:** `main` (`5ce3a69`) & [CODEBASE_AUDIT_REPORT.md](CODEBASE_AUDIT_REPORT.md)  
**Epistemic Legend:** Claims are tagged as `[FACT]` (directly observed in repository files or executed tests/tools), `[ASSUMPTION]` (engineering/product premise about target users and operational environments), or `[RECOMMENDATION]` (proposed product or system evolution).

---

## 1. Product Purpose, Target Users & Reality Check

### 1.1 Intended Purpose & Users
- `[FACT]` DARA (*Distributed Architecture Root-cause Agent*) aims to act as an autonomous software-repair pipeline that ingests production errors/traces (OTel, GitHub Actions, Slack, REST), diagnoses root causes, generates validated code patches, checks cross-service blast radius, opens GitHub PRs, and routes low-risk fixes through an auto-approval gate while escalating ambiguous/risky fixes to humans via Slack and `artisan-admin`.
- `[ASSUMPTION]` Primary target users are **on-call platform/backend engineers** and **engineering leads** maintaining Python/TypeScript/Go services who spend disproportionate MTTR (Mean Time to Resolution) triaging repetitive runtime exceptions (`KeyError`, `AttributeError`, `IndexError`, `ZeroDivisionError`, stale API arguments) and writing boilerplate defensive fixes.

### 1.2 Demand Reality & Status Quo Premise Challenge
- `[ASSUMPTION]` Engineering teams do **not** trust autonomous AI bots to auto-merge straight to `main` on day one—especially without cryptographic proof that a failing regression test now passes. Even when teams want automated repair, their real pain is **triage latency and context assembly** (reconstructing the exact commit, stack frame, and callers at 03:00 AM), followed by **verified draft PR synthesis** where a human clicks "Merge" after reading a 5-line diff and passing CI.
- `[FACT]` Today, DARA optimizes heavily for an expansive feature surface (9 infrastructure containers, A/B strategy evolution, Neo4j fault cascades, fine-tuning dataset export, and auto-merge gates) while the **core end-to-end happy path fails silently**:
  - Errors ingested via `/api/v1/errors/ingest` or `/api/v1/webhooks/github` sit in Redis `"dara:ingestion"` with no worker consuming them.
  - Auto-approved fixes crash on `PostgresClient.update_fix_validation` (`TypeError`), violate `chk_fixes_outcome` (`"auto_accepted"`), open duplicate empty PRs, or—on manual approval via `/api/v1/fixes/{fix_id}/approve`—overwrite target source files with raw unified diff text.
  - `SandboxRunner` treats missing `pytest_report.json` (`0` tests run) as `passed=True` and falls back to executing untrusted patches directly on the host.
  - `artisan-admin` blends hardcoded mock rows (`mock.ts`) with real database rows and displays `0` for fixed/pending/escalated KPIs.

---

## 2. Current Capabilities vs. Actual Limitations

| Capability Area | What Exists Today `[FACT]` | Key Limitation / Gap `[FACT]` |
|---|---|---|
| **Error Ingestion** | REST (`/api/v1/errors/ingest`), GitHub webhook (`workflow_run`, `push`), OTel trace receiver (`OTLP` + simplified JSON), SHA-256 deduplication (`ErrorDeduplicator`). | Ingestion pushes to `"dara:ingestion"` with no consumer; GitHub webhook skips `ErrorDeduplicator`; OTel receiver crashes on omitted `started_at` and opens 1 DB commit per span; `ingestion/sources/direct.py` and `opentelemetry.py` are unused. |
| **Context & RCA** | `ContextBuilder` combines `ASTChunker` (Tree-sitter), `ContextRetriever` (Qdrant), `GitAnalyzer` (git log/blame); `DebuggerAgent` outputs structured `RootCauseResult`. | `DebuggerAgent` checks `bundle.blame_result` and `bundle.cross_service_bundle` that are never attached by `ContextBuilder`; `ContextBuilder` checks `Path(fp).exists()` against CWD rather than target repo root; Qdrant chunking relies on manual `/admin/reindex`. |
| **Patch Synthesis** | `FixerAgent` + `StrategyRouter` select specialist prompts by error class (`null_reference`, `concurrency`, `db_error`, etc.) and produce `Fix` + `PatchFile` unified diffs. | Prompts send a 1,500-char snippet while demanding `"COMPLETE fixed file"`; `FixerAgent` diffs against CWD `Path(file_path)` (risking whole-file truncation); `prompts/fix_generator_v1.txt` is dead code; security rewrite constraints are truncated by `[:300]` slicing. |
| **Validation & Security** | `ValidationEngine` orchestrates `StaticAnalyzer` (Ruff `S`/`E9`), `SandboxRunner` (`testcontainers`), `TestRunner`, and `SecurityAuditor` (Bandit + Semgrep). | `SandboxRunner` falls back to host execution on Docker errors, leaks host `os.environ` secrets, ignores `exit_code`, and passes when 0 tests exist (`pytest_report.json` absent); post-self-healing fixes skip `StaticAnalyzer`. |
| **Blast Radius & Topology** | `BlastRadiusAnalyzer`, `FaultPropagation`, and `ServiceTopology` model downstream callers in Neo4j and scan diffs for API contract changes. | `Neo4jClient` has invalid Cypher (`[:CALLS*1..$hops]`), broken `execute_write`, and duplicate `link_fix_to_pattern`; `critical_blast_radius` does not actually block `auto_approve`. |
| **PR Output & HITL** | `GitHubPRCreator`, `SlackNotifier`, `api/routers/fixes.py`, and `artisan-admin` console (Dashboard, Errors, Fixes, Patterns, Strategy, Topology, Audit). | `Orchestrator` passes `unified_diff` (empty PRs) and calls `create_pr` twice; `fixes.py` passes `patch_content` as `fixed_content` (corrupting files); `artisan-admin` lacks JWT login, sends empty reject reasons (HTTP 422), and masks failures with `mock.ts`. |
| **Feedback & Reflexive Learning** | `PatternMemory`, `MemoryConsolidationAgent`, `StrategyMonitor`, `StrategyGenerator`, `StrategyEvaluator`, `PRFeedbackProcessor`, `FineTuningExporter`. | `record_failure` **increases** `success_rate`; 4 reflexive modules query nonexistent `pipeline_runs` columns; `PRFeedbackProcessor` calls nonexistent `get_fix_by_id`; Celery Beat never loads `workers/beat.py`. |

---

## 3. Product Gaps & High-Value Opportunities

### 3.1 Narrowest High-Trust Wedge: Verified Triage + Fail-to-Pass Draft PRs
- `[RECOMMENDATION]` Reposition the default autonomous workflow from *"auto-merge on `confidence >= 0.88`"* to **"Verified Triage + Fail-to-Pass Draft PR Synthesis"**:
  1. **Reproduction-First Verification (Fail-to-Pass):** Currently DARA passes any patch if existing tests pass (or even if no tests exist). A genuinely trustworthy repair agent should first synthesize or run a minimal reproduction test derived from the stack trace/error payload, verify it **fails** on the unpatched commit (`commit_sha`), apply the patch cleanly, and verify the reproduction test + existing suite **pass**.
  2. **Draft PRs with Verification Dossier:** Every generated PR should default to a **GitHub Draft PR** (unless a repository explicitly opts into auto-merge after earning trust) containing: root-cause summary, blame commit link, unified diff, exact pytest output (`N passed, 0 failed`), Bandit/Semgrep/Ruff summary, and blast-radius report.
  3. **Confidence Calibration Grounded in Empirical Signals:** Replace purely self-reported LLM confidence (`0.88`) with a composite score combining deterministic signals: reproduction test reproduced & flipped (`+`), clean `git apply` (`+`), zero new lint/security findings (`+`), patch size (`lines_changed`), and historical win rate for that `(error_class, strategy)` pair.

### 3.2 Multi-Repository Workspace Management (Currently Broken in Local-CWD Assumptions)
- `[FACT]` `FixerAgent`, `ContextBuilder`, `SandboxRunner`, and `TestRunner` assume the target buggy source file exists in the DARA server's own working directory (`Path(file_path)`).
- `[RECOMMENDATION]` Add a managed **Workspace / Repo Cache** (`service -> repo_url` + bare/worktree mirror checked out at exact `commit_sha`) so DARA can diagnose and patch *external* target repositories rather than only files inside its own repository. Without this, DARA cannot be adopted by real multi-service teams.

### 3.3 Actionable Human-in-the-Loop (HITL) Console
- `[FACT]` `artisan-admin` currently has dead action buttons (`edit` on Patterns, `promote`/`retire` on Strategy, `sync` in PageHeader), no real-time SSE connection, no login flow, and hardcoded `mock.ts` seeding.
- `[RECOMMENDATION]` Transform `artisan-admin` into an honest operational command center:
  - **Real Authentication & RBAC:** JWT login screen backed by `/api/v1/auth/login`, reviewer attribution from JWT identity (eliminating spoofable `X-Reviewer`), and explicit org scoping.
  - **Diff + Test Proof Review Queue:** Side-by-side diff viewer showing the actual unified diff, reproduction test diff, sandbox stdout/stderr logs, security audit findings, and one-click **Approve & Open PR** / **Reject with Required Reason** / **Re-run Analysis** (`/admin/errors/{id}/analyse`).
  - **Zero Silent Mock Blending:** Remove `mock.ts` from production builds (or restrict to an explicit `?demo=true` mode with a clear banner) so operators see real empty states and real error banners immediately.

### 3.4 Real-Time Pipeline Visibility (SSE + Error Analysis Timeline)
- `[FACT]` `/api/v1/events/stream` exists on the backend, and `/api/v1/errors/{id}/analysis` exists, yet `artisan-admin` polls on timers and never shows live stage transitions (`ingested -> context -> debugging -> fixing -> validating -> reviewing -> pr_opened`).
- `[RECOMMENDATION]` Stream Celery worker stage events through Redis Pub/Sub to SSE so engineers watching an active incident see live stage progress, latency per stage, and exact failure reasons if a pipeline escalates.

### 3.5 Right-Sizing Operational Footprint (Developer & Operator Experience)
- `[FACT]` DARA requires 9 Docker infrastructure services (`postgres`, `redis`, `qdrant`, `neo4j`, `minio`, `elasticsearch`, `kibana`, `prometheus`, `grafana`, `jaeger`) before processing a single bug, while `api`, `workers`, and `artisan-admin` aren't even containerized yet.
- `[RECOMMENDATION]` Introduce a **Core vs. Optional Capability Tiering**:
  - **Core Stack (Required):** PostgreSQL (or pgvector) + Redis + API + Celery Worker + Sandbox Docker socket + Frontend.
  - **Optional Modules (Feature-flagged / Compose Profiles):** Qdrant (semantic code search), Neo4j (cross-service blast radius), MinIO (fine-tuning archive), Prometheus/Grafana/Jaeger (observability). Teams should be able to deploy and derive value from Core DARA in under 5 minutes without maintaining Neo4j, Elasticsearch, and MinIO on day one.

---

## 4. Proposed Enhanced Scope (Evolution Tiers)

| Priority | Product Capability | Problem Solved | Measurable Outcome |
|---|---|---|---|
| **P0** | End-to-end working core loop (Ingest -> Celery -> Orchestrator -> Sandbox -> PR) | Pipeline currently drops queued errors, crashes on DB persistence, and creates empty/corrupted PRs | 100% of ingested eligible errors trigger orchestration, persist cleanly, and open valid non-empty PRs |
| **P0** | Mandatory Fail-Closed Sandbox & Auth Boundaries | Host RCE/secret exposure on Docker errors; unauthenticated `/fixes/*/approve` & `/errors/*` | Zero host fallback executions; 100% protected routes require valid JWT or scoped API key |
| **P1** | Repo Mirror & `commit_sha` Worktree Checkout | Agents currently read CWD files instead of the failing service's actual commit | Can diagnose and patch external target Git repos checked out at exact `error.commit_sha` |
| **P1** | Honest HITL Admin Console (`artisan-admin`) | UI shows fake `mock.ts` data, `0` KPIs, `"unknown_class"`, and fails on inline reject (422) | Zero mock data in live mode; accurate KPIs, side-by-side diffs, working approve/reject/re-analyze |
| **P1** | Real-Time Pipeline Stage Streaming (Redis Pub/Sub -> SSE) | Operators cannot see why a queued bug is stuck or where an active run failed | Sub-second stage transition updates in UI from Celery workers |
| **P2** | Reproduction-First (Fail-to-Pass) Verification | Existing tests passing (or 0 tests) does not prove the bug was fixed | Fixes include a test verified to fail before patch and pass after patch before auto-approve eligibility |
| **P2** | Working Reflexive Learning & PR Feedback Loop | `record_failure` increases win rate; reflexive queries fail on nonexistent columns | PR merges/rejections accurately update strategy & pattern win rates and close the feedback loop |
| **P3** | Policy-Driven Auto-Merge Graduation | Fixed global `0.88` threshold ignores repo criticality and historical accuracy | Per-service/per-repo policy (`draft_only`, `auto_pr`, `auto_merge` gated on track record) |
| **P3** | Multi-Language Sandbox Images (Python, TypeScript/Node, Go) | `ASTChunker` supports Python/TS/Go, but sandbox only runs `pytest` on `python:3.11-slim` | Language-routed sandbox runners (`pytest`, `vitest`/`jest`, `go test`) |

---

## 5. Expected Real-World Value

- **For On-Call & Platform Engineers:** Cuts incident triage time by delivering a root-cause summary, exact blaming commit, reproduction test, and validated draft PR within minutes of an error spike—without ever risking silent corruption of source files or unverified merges to `main`.
- **For Engineering Leadership & Security Teams:** Enforces deterministic, auditable safety gates (fail-closed Docker isolation, Bandit/Semgrep/Ruff verification, RBAC + immutable audit trail) so AI-assisted remediation satisfies enterprise security posture rather than creating a new attack surface.
- **For System Maintainers:** Reduces operational complexity from 9 mandatory stateful services to 2 core dependencies (PostgreSQL + Redis) with clean optional extensions, making DARA deployable, debuggable, and testable in standard CI/CD environments.
