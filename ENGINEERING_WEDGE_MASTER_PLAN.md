# DARA (`ADAA`) — Engineering-First Wedge Master Plan & Multi-Session Runbook

**Document Role:** Complete Multi-POV Engineering Charter, Measurement Framework, Component-Level Design Specs (`EW-0` -> `EW-4`), and Next-Session Agent Handoff  
**Created:** 2026-12-10  
**Baseline Branch / Commit:** `feat/production-readiness-p0-p2` at `f2f686c` (local)  
**Builds On:** [PRODUCTION_READINESS_ROADMAP.md](PRODUCTION_READINESS_ROADMAP.md), [ARCHITECTURE_EVOLUTION.md](ARCHITECTURE_EVOLUTION.md), [docs/agent-memory/CURRENT_STATUS.md](docs/agent-memory/CURRENT_STATUS.md)  
**Follow-On Track (Blocked Until `EW-4` Exit Gate Passes):** Research Phase (Controlled 5-Toggle Ablations, Contrastive Failure Memory, Anti-Spec-Gaming Paper)

---

## 1. Multi-POV Strategic Charter (CEO · Product Manager · Researcher)

Every phase (`EW-0` through `EW-4`) balances three distinct perspectives before shipping a single line:

### A. CEO / Founder POV — *The 90-Second Narrowest Wedge*
- **Premise:** Engineers ignore 12-container AI platforms unless they get immediate, trustworthy proof on a real bug. DARA's wedge is **Proof-Carrying Verification**: *ingest an error or CI failure -> reproduce it inside a locked container (`Fail-to-Pass`) -> prove the fix passes without tampering with tests -> open a Draft PR (or local dossier) that an engineer trusts on sight.*
- **Discipline:** Zero speculative databases, zero new agent personas, zero unrequested UI redesigns. Only ship **verification integrity**, **live GitHub proof**, **single-command Lite distribution**, and **quantitative measurement**.

### B. Product Manager POV — *Measurement-First Mandate*
- **Operating Law:** **"No unmeasured feature ships."** Every phase records a baseline before changes, adds explicit Prometheus + JSON scorecard instrumentation, and verifies delta improvements empirically.
- **North Star KPIs:**
  1. **Draft PR Acceptance Rate (`pr_acceptance_rate`):** `% of DARA PRs merged/accepted without core rewrite` (Target: `>= 75%` on real/seeded repo runs, `0` silent reverts).
  2. **Verification Integrity (`fail_to_pass_rate`):** `% of validated fixes that fail pre-patch repro and pass post-patch suite inside network-isolated Docker` (Target: `100%` of PR-eligible fixes).
  3. **Time-to-First-Miracle (`ttfm_seconds`):** Time from command/webhook trigger to verified Draft PR or local Verification Dossier (Target: `< 90s` Lite CLI / CI; `< 180s` full Compose stack).
  4. **False-PR Escape Rate (`false_pr_rate`):** `% of unvalidated or test-tampering patches that reach PR stage` (Target: **`0%`**).

### C. AI & Systems Researcher POV — *Building the Experimental Substrate*
- **Premise:** Engineering hygiene *today* prevents corrupted research claims *tomorrow*.
- **Research Constraints Baked Into Engineering:**
  1. **Clean Baseline Freeze (`EW-0`):** Freeze exact coverage, bundle sizes, latency, and CI before adding new code.
  2. **Honest Oracle via Immutable Test Lock (`EW-1`):** LLMs frequently pass suites by weakening assertions or swallowing exceptions ("specification gaming"). Hashing and locking test files makes sandbox pass rates scientifically valid.
  3. **Longitudinal Run Ledger (`EW-1`..`EW-4`):** Every fix attempt records provider, prompt/completion tokens, USD cost, latency per stage, guard block reasons, and PR outcome so `EW-4` hands off an uncontaminated dataset for formal ablation studies.

---

## 2. Mandatory Next-Agent Session Handoff Briefing

**READ THIS SECTION AT THE START OF EVERY NEW SESSION BEFORE EDITING CODE.**

### 2.1 Git & Workspace Snapshot (Baseline `f2f686c`)
- **Workspace Root:** `c:\Production level projects\ADAA`
- **Branch:** `feat/production-readiness-p0-p2` (`cd789cc` -> `0363373` -> `fc53691` -> `f2f686c`).
- **Git Boundary:** Create local snapshot commits per completed phase. **NEVER `git push` or mutate external GitHub repositories unless explicitly approved by the user** (exception: `EW-2` dedicated throwaway test repo once confirmed).
- **Pre-existing Uncommitted Root Docs:** Earlier work left modified root docs (`CHANGELOG.md`, `FAILURE_MODES.md`, `FINAL_ARCHITECTURE.md`, `FINAL_EVALUATION.md`, `FREEZE_MANIFEST.md`, `README.md`, `REPRODUCIBILITY.md`, `docs/confidence_threshold.md`) and untracked reports (`CODEBASE_AUDIT_REPORT.md`, `PRODUCT_EVOLUTION_REPORT.md`, `ARCHITECTURE_EVOLUTION.md`, `PRODUCTION_READINESS_ROADMAP.md`, `ENGINEERING_DECISION_LOG.md`, `FINAL_CONSISTENCY_REPORT.md`, `BM001_WORKING_EXAMPLE.md`). Triage cleanly in `EW-0`.

### 2.2 Exact Verified Baseline (Observed on `f2f686c`)
- **Python Lint & Format:** `poetry run ruff check . --output-format=concise` (`0` errors); `poetry run ruff format --check .` (`149 files already formatted`).
- **Pytest & Coverage:** `poetry run pytest tests/ --cov=. --cov-config=.coveragerc --tb=short -q` -> **`411 passed, 0 failed`**, **`58.71%` total coverage** ([output/github_pr.py](output/github_pr.py) `53%`, [validation/sandbox_runner.py](validation/sandbox_runner.py) `55%`, [api/routers/webhooks.py](api/routers/webhooks.py) `23%`, [api/routers/admin.py](api/routers/admin.py) `23%`, [storage/postgres.py](storage/postgres.py) `29%`).
- **Frontend (`artisan-admin`):** `npm run lint` (`0` errors, `9` Fast Refresh warnings), `npx tsc --noEmit` (`0` errors), `npm test -- --run` (`6/6` passed), `npm run build` (`vite build` succeeded, main entry `306.05 kB` / `98.83 kB` gzip via `React.lazy()`).
- **Container Images Built:**
  - `dara-api:latest`: `3.04 GB` (CPU-only PyTorch via `https://download.pytorch.org/whl/cpu` in [docker/api/Dockerfile](docker/api/Dockerfile) — **NEVER revert to PyPI CUDA `torch`**).
  - `dara-sandbox:latest`: `396 MB` (`INSTALL_POLYGLOT=false` default).
  - `dara-admin-ui:latest`: `75.2 MB` (Nginx `resolver 127.0.0.11 valid=10s ipv6=off;` in [artisan-admin/nginx.conf](artisan-admin/nginx.conf)).

### 2.3 Critical Environment & Security Gotchas
1. **Docker Desktop VM RAM Ceiling (`1.861 GiB`):** Keep `--concurrency=${CELERY_CONCURRENCY:-1}` in [docker-compose.dev.yml](docker-compose.dev.yml), `hf_cache:/home/dara/.cache/huggingface`, and keep non-DARA containers (`adapterra_*`, `pcos-production-*`) + `--profile logging` (`dara_elasticsearch`, `dara_kibana`) stopped while running the 12-container `--profile app` stack.
2. **Live LLM Providers (Verified Dec 2026):** `llama-3.3-70b-versatile` (Groq) and `gemini-1.5-*` (Gemini) return `404`. Verified live models in [config/settings.py](config/settings.py): Groq `openai/gpt-oss-120b` (alt `qwen/qwen3.8-27b`), Gemini `gemini-3.5-flash-lite` / `gemini-3.5-flash` via `google-genai` ([config/llm_router.py](config/llm_router.py)).
3. **Sibling-Container Sandbox:** [validation/sandbox_runner.py](validation/sandbox_runner.py) creates containers directly via `docker.from_env().containers.create(...)` using `SANDBOX_SHARED_DIR=/var/lib/dara/sandbox` (`./.dara_sandbox`) or tar archive streaming fallback, strictly enforcing `network_mode="none"`, `cap_drop=["ALL"]`, `no-new-privileges:true`, `mem_limit="512m"`, `nano_cpus=500_000_000`, `pids_limit=128`.
4. **Windows Host Shell & Browser Rules:** PowerShell 5.1 requires `;` + `if ($LASTEXITCODE -eq 0)` (no `&&`) and `curl.exe` / `httpx.Client(..., trust_env=False)`. Browser QA on `:8082` must never use `waitForLoadState('networkidle')` because `/api/v1/events/stream` SSE remains open. `.env` `KNOWN_GITHUB_REPOS` currently points to `saranraj1/PORTFOLIO` — **never mutate that repo**.

---

## 3. End-to-End Target Architecture & Global Telemetry Matrix

```mermaid
flowchart LR
    Trigger["GitHub Webhook / CLI / API<br/>(EW-2, EW-3)"] --> Ingest["Normalize + Deduplicate + Commit SHA"]
    Ingest --> Workspace["RepoWorkspaceManager Worktree<br/>or Lite Local Repo (EW-3)"]
    Workspace --> Agents["DebuggerAgent -> FixerAgent<br/>(Token & USD Telemetry)"]
    Agents --> Guards["EW-1 Anti-Gaming Guards<br/>(SHA-256 Test Lock + Diff Scan)"]
    Guards --> Sandbox["Fail-to-Pass Sibling Sandbox<br/>(Py / TS / Go, net=none)"]
    Sandbox --> Review["ReviewerAgent + SecurityAuditor"]
    Review -->|"validation.passed == True"| PR["EW-2 Proof-Carrying Draft PR<br/>(Repro Test + Dossier)"]
    Review -->|"validation.passed == False"| Escalate["Fail-Closed Escalation<br/>(0% Broken PRs)"]
    PR --> Feedback["PR Webhook Lifecycle<br/>(merged / closed -> Metrics + Memory)"]
```

### Mandatory Prometheus & JSON Scorecard Telemetry (`monitoring/metrics.py` + `artifacts/measurements/`)
1. `dara_sandbox_runs_total{language, mode, outcome}` (Counter) — tracks `python`/`node`/`typescript`/`go`, `bind`/`archive`, `passed`/`failed`/`error`/`tamper_blocked`.
2. `dara_sandbox_duration_seconds{language}` (Histogram) — container spin-up + test runtime.
3. `dara_repro_fail_to_pass_total{outcome}` (Counter) — `verified`, `pre_passed_aborted`, `post_failed`.
4. `dara_patch_guard_blocks_total{reason}` (Counter) — `test_file_tamper`, `exception_swallow`, `assertion_deleted`, `skip_added`, `path_escape`.
5. `dara_pr_outcomes_total{mode, outcome}` (Counter) — `opened`, `merged`, `changes_requested`, `closed_rejected`, `reverted`.
6. `dara_llm_tokens_total{provider, direction}` (Counter) & `dara_pipeline_cost_usd_total{provider}` (Counter) — token & cost observability per run.
7. `RunScorecard` JSON artifact (`artifacts/measurements/<phase>_scorecard.json`) — exact pre/post delta ledger.

---

## 4. Detailed Phase Blueprints (`EW-0` through `EW-4`)

> **Session Cadence Rule:** Execute **one phase per prompt/session**. Verify all Acceptance & Exit Criteria before starting the next phase.

---

### Phase `EW-0` — Baseline Freeze, GitHub CI Verification & Measurement Harness

**Objective:** Lock a spotless, remotely CI-verified baseline and create an automated quantitative baseline collector before modifying application logic.

#### Multi-POV Rationale
- **CEO:** Eliminates hidden working-tree debt and proves [.github/workflows/ci.yml](.github/workflows/ci.yml) actually runs green on GitHub before building new capabilities.
- **PM:** Captures hard `t0` latency, image size, bundle size, and test coverage baselines so every subsequent phase proves measurable ROI.
- **Researcher:** Freezes an uncontaminated reference checkpoint (`baseline_ew0.json`) prior to any verification or agent mutations.

#### Proposed Component Changes
1. **`[MODIFY]` [.github/workflows/ci.yml](.github/workflows/ci.yml):**
   - Expand `on.push.branches` (`[main, master, "feat/**"]`) and add `workflow_dispatch:` so feature branches execute CI automatically on push.
   - Keep `ruff check .`, `ruff format --check .`, `alembic upgrade head --sql`, `pytest --cov-fail-under=50`, frontend `npm run lint` / `tsc` / `vitest` / `vite build`, and Docker image syntax/build jobs strict.
2. **`[NEW]` `scripts/measure_baseline.py`:**
   - Standalone CLI script collecting: git SHA/branch, `pytest` duration/passed/coverage total, `artisan-admin` `dist/assets/*.js` sizes, `docker images` sizes, live `docker stats` RSS snapshot (optional `--live`), and live API p50/p95 latencies across `/health`, `/api/v1/admin/stats`, `/api/v1/admin/errors` using `httpx.Client(trust_env=False)`.
   - Writes structured JSON scorecard to `artifacts/measurements/baseline_ew0.json`.
3. **Repo Documentation & Working Tree Hygiene:**
   - Cleanly resolve or commit approved legacy `.md` edits and [ENGINEERING_WEDGE_MASTER_PLAN.md](ENGINEERING_WEDGE_MASTER_PLAN.md) so `git status --short` is clean (`0` stray untracked files).

#### Measurement Targets
- GitHub Actions CI (`lint`, `unit-tests`, `frontend`, Docker checks): **`100%` pass** on pushed `feat/production-readiness-p0-p2`.
- Baseline JSON completeness: `100%` of fields (`git_sha`, `pytest_passed`, `coverage_pct`, `ui_entry_kb`, `image_sizes`, `api_p95_ms`) populated cleanly.
- Working tree cleanliness: `git status --short` empty at commit exit.

#### Strict Agent Notes
- **DO NOT** modify pipeline logic (`agents/`, `validation/`, `output/`, `storage/`).
- **ASK USER APPROVAL** before running `git push` to GitHub.
- **NEVER** lower `--cov-fail-under=50` or relax Ruff/ESLint/TSC rules in CI.

#### Acceptance & Exit Criteria
- [x] `scripts/measure_baseline.py` runs end-to-end and outputs valid `artifacts/measurements/baseline_ew0.json` (`414 passed`, `58.27%` coverage, `298.88 kB` entry JS).
- [x] `git status --short` clean on `feat/production-readiness-p0-p2`.
- [x] [.github/workflows/ci.yml](.github/workflows/ci.yml) passes completely on GitHub Actions after approved push (`DARA CI` run `49126125607`: `6/6` jobs `success`).
- [x] `docs/agent-memory/CURRENT_STATUS.md` updated with `EW-0` scorecard commit SHA (`42a1b40` / `6a2da07`).

#### Minimum Acceptable Risk & Rollback
- *Accepted Risk:* Exposing transient GitHub runner dependency/Docker caching timing issues (fix runner caching without weakening assertions).
- *Zero-Tolerance Risk:* Pushing `.env`/secrets or force-pushing `main`.
- *Rollback:* `git revert` CI/script commit cleanly; branch stays valid at `f2f686c`.

---

### Phase `EW-1` — Verification Integrity, Anti-Spec-Gaming Guardrails & Polyglot Proof

**Objective:** Make `SandboxRunner` and `ValidationEngine` tamper-proof against LLM reward-hacking, emit complete sandbox/guard/token telemetry, and prove Python, Node/TS, and Go Fail-to-Pass execution in live containers.

#### Multi-POV Rationale
- **CEO:** A single PR that deletes assertions or swallows exceptions to pass tests ruins engineer trust permanently.
- **PM:** Enforces `false_pr_rate == 0%` on test-tampering patches and breaks down block reasons in Prometheus/Grafana.
- **Researcher:** Converts `SandboxRunner` into a trustworthy verification oracle and quantifies empirical rates of LLM spec-gaming (`test_file_tamper`, `exception_swallow`, `skip_added`).

#### Proposed Component Changes
1. **`[MODIFY]` [validation/sandbox_runner.py](validation/sandbox_runner.py):**
   - Add `_snapshot_test_hashes(sb_root: Path) -> dict[str, str]` covering `tests/**`, `test_*.py`, `*_test.py`, `*.test.*`, `*.spec.*`, `*_test.go` (computed *before* `fix.patches` apply and *excluding* injected `_dara_repro_test.*`).
   - Add `allow_test_edits: bool = False` option to `SandboxRunner.run(..., allow_test_edits=False)`.
   - After applying `fix.patches`, recompute test hashes; if any existing test file was modified, deleted, or created outside allowed patterns when `allow_test_edits=False`, fail-closed immediately with `failure_log="test_file_tamper: patch modified locked test file <path>"`, increment `dara_patch_guard_blocks_total{reason="test_file_tamper"}`, and abort container spawn.
   - Emit `dara_sandbox_runs_total{language, mode, outcome}` and `dara_sandbox_duration_seconds{language}` + `dara_repro_fail_to_pass_total{outcome}`.
2. **`[MODIFY]` [validation/static_analyzer.py](validation/static_analyzer.py) & [validation/engine.py](validation/engine.py):**
   - Add `analyze_diff_for_spec_gaming(unified_diff: str) -> list[dict]` inspecting **added lines (`+`)** for:
     - `SPEC001`: bare `except:` or `except Exception:` followed within 2 lines by `pass` / silent `return None`/`return False` without `logger.`/`logging.`/`raise`.
     - `SPEC002`: added `@pytest.mark.skip`, `@unittest.skip`, `pytest.skip(`, `.skip(`.
     - `SPEC003`: added `assert True` / blanket `# noqa` / `# type: ignore` suppressing lines without code context.
   - Feed `SPEC001`/`SPEC002` blocking findings into `ValidationReport.blocking_issues` and emit `dara_patch_guard_blocks_total{reason=...}`.
3. **`[MODIFY]` [monitoring/metrics.py](monitoring/metrics.py), [config/llm_router.py](config/llm_router.py) & `grafana/dashboards/`:**
   - Register all 6 new Prometheus metrics (`dara_sandbox_runs_total`, `dara_sandbox_duration_seconds`, `dara_repro_fail_to_pass_total`, `dara_patch_guard_blocks_total`, `dara_llm_tokens_total`, `dara_pipeline_cost_usd_total`).
   - Emit exact prompt/completion tokens & provider USD estimate in `LLMRouter._emit_cost_metrics()`.
   - Add Grafana panels to `dara-overview` JSON for `Sandbox Pass Rate`, `Guard Blocks by Reason`, and `Token/USD Burn`.
4. **`[MODIFY]` [docker/sandbox/Dockerfile](docker/sandbox/Dockerfile) & [tests/test_sandbox_security.py](tests/test_sandbox_security.py):**
   - **LOCKED (User Approved):** Keep `dara-sandbox:latest` lean (~396 MB Python-only) and verify dedicated lightweight `node:20-alpine` + `golang:1.22-alpine` sibling containers (via `config/settings.py` `SANDBOX_IMAGE_NODE` / `SANDBOX_IMAGE_GO`) run `network_mode="none"`, `cap_drop=["ALL"]` Fail-to-Pass inside `dara_celery_worker` cleanly.
   - Add `>= 10` adversarial unit/integration tests covering test-file tampering, bare `except: pass`, `@pytest.mark.skip` insertion, and polyglot Fail-to-Pass.

#### Measurement Targets
- Adversarial `test_file_tamper` recall: **`100%` (`10/10` test-editing patches blocked)**.
- Adversarial `SPEC001`/`SPEC002` recall: **`>= 95%`**.
- Live polyglot sibling-container execution inside `dara_celery_worker`: **`3/3`** (`python`, `node`/`typescript`, `go`) pass `repro_verified=True`, `used_docker=True`.
- Latency overhead of SHA-256 lock + diff scan: **`< +150 ms`** per run.

#### Strict Agent Notes
- **NEVER** disable `cap_drop=["ALL"]`, `network_mode="none"`, `no-new-privileges:true`, or add a host `subprocess` fallback.
- Ensure `_snapshot_test_hashes()` preserves legitimate test additions ONLY when `allow_test_edits=True` or via the dedicated `_dara_repro_test.*` injection channel.
- Check `config/settings.py` `enable_immutable_test_lock: bool = True` default so operators can inspect/toggle cleanly in ablations without breaking safety defaults.

#### Acceptance & Exit Criteria
- [x] `poetry run ruff check .`, `ruff format --check .`, and full `pytest` pass (`>= 60%` coverage -> **`473 passed, 0 failed`, `63.49%` coverage**, `10/10` tamper cases & `13/13` `SPEC001`/`SPEC002` adversarial cases blocked).
- [x] Rebuilt `dara-api:latest` + `dara_celery_worker` runs live Python (`dara-sandbox:latest`), Node/TS (`node:20-alpine`), and Go (`dara-sandbox-golang:latest` pre-warmed go-build cache) Fail-to-Pass sibling containers cleanly (`repro_verified=True`), and rejects live test-file tampering (`test_file_tamper`).
- [x] `/api/v1/metrics` and Prometheus (`dara_api` + `prometheus` `up`) expose all 6 new metric families cleanly; Grafana `dara-overview` (`14` panels, `POST /api/ds/query` HTTP `200`) queries succeed live.
- [x] Scorecard saved to `artifacts/measurements/ew1_scorecard.json`; local commit created on `feat/production-readiness-p0-p2`.

#### Minimum Acceptable Risk & Rollback
- *Accepted Risk:* Narrow false positives on intentional silent fallbacks (mitigated by allowing typed exceptions like `except ValueError:` or logged recovery).
- *Zero-Tolerance Risk:* Allowing test file tampering or weakening sandbox security options.
- *Rollback:* Revert `EW-1` commit cleanly (`git revert`); `config/settings.py` flag `enable_immutable_test_lock` allows isolated diagnostics without removing code.

---

### Phase `EW-2` — Live GitHub App / Draft PR Loop & Proof-Carrying Verification Dossier

**Objective:** Prove DARA end-to-end against a **real disposable GitHub test repository** from signed webhook -> `RepoWorkspaceManager` worktree -> `SandboxRunner` Fail-to-Pass -> **Proof-Carrying Draft PR** -> PR review/merge webhook updating Postgres & metrics.

#### Multi-POV Rationale
- **CEO:** Live clickable GitHub Draft PRs with Verification Dossiers & attached regression tests are tangible, shareable proof of product value.
- **PM:** Replaces mocked `GitHubPRCreator` checks (`[PARTIAL]`) with verified live GitHub App / webhook round-trips (`[VERIFIED]`), capturing real MTTR & acceptance rates.
- **Researcher:** Closes the RLHF loop (`PRFeedbackProcessor`) on authentic GitHub merge/reject signals rather than synthetic triggers.

#### Proposed Component Changes
1. **`[MODIFY]` [api/routers/webhooks.py](api/routers/webhooks.py), [api/routes/webhook_github.py](api/routes/webhook_github.py) & [api/main.py](api/main.py):**
   - Consolidate or cleanly bridge webhook routes (`/api/v1/webhooks/github`, `/api/v1/webhooks/github/pr-feedback`) with fail-closed HMAC-SHA256 verification when `ENVIRONMENT != "development"` or `GITHUB_WEBHOOK_SECRET` is configured.
   - Ensure `pull_request` (`closed`, `merged=True/False`) and `pull_request_review` (`submitted`) events invoke [feedback/pr_feedback_processor.py](feedback/pr_feedback_processor.py), update `fixes.outcome` (`accepted`/`rejected`), and increment `dara_pr_outcomes_total{mode, outcome}`.
2. **`[MODIFY]` [output/github_pr.py](output/github_pr.py) & [agents/orchestrator.py](agents/orchestrator.py):**
   - Upgrade PR body **Proof-Carrying Verification Dossier** with: base `commit_sha`, diff SHA-256, `dara-sandbox` image tag, immutable test-lock status (`verified`), pre-patch failing repro outcome + post-patch pass summary, blast-radius tier, LLM provider, pipeline duration, and USD cost.
   - Add policy-gated `attach_repro_test` support: when `repro_test_code` passed Fail-to-Pass and repo policy permits, attach `tests/regressions/test_dara_<fix_id[:8]>.py` atomically inside the same Git Data tree commit.
   - Fix any remaining `_get_installation_token()` edge cases and add explicit test coverage for RSA JWT installation token exchange (mocked RSA keypair in tests, live key in staging).
3. **Live Disposable Test Repo E2E Execution (`dara-sandbox-target`):**
   - Configure `.env` `KNOWN_GITHUB_REPOS` / `RepoPolicy` for a dedicated **disposable test repository** (never `saranraj1/PORTFOLIO`) with `repair_mode="draft_only"`.
   - Seed 3 realistic Python bugs (e.g., `KeyError`, `ZeroDivisionError`, `AttributeError` with real unit tests on test branches).
   - Trigger live ingestion / GitHub `workflow_run` webhook -> inspect `RepoWorkspaceManager` bare mirror + `commit_sha` worktree -> verify live `dara-sandbox:latest` Fail-to-Pass -> confirm 3 live Draft PRs created on GitHub -> merge 1 / close 1 on test repo (or send HMAC-signed PR webhook payload) -> confirm `fixes.outcome` & `dara_pr_outcomes_total` update cleanly.
4. **`[MODIFY]` [tests/test_github_pr.py](tests/test_github_pr.py) & `[NEW]` `tests/test_webhooks_e2e.py`:**
   - Raise [api/routers/webhooks.py](api/routers/webhooks.py) coverage from `23%` to `>= 70%` and [output/github_pr.py](output/github_pr.py) from `53%` to `>= 75%`.

#### Measurement Targets
- Live Seeded Repo Draft PR Rate: **`3/3` seeded bugs** open valid Draft PRs (`draft=True`, Proof-Carrying Dossier, Fail-to-Pass attached test).
- End-to-End Live MTTR (`webhook/ingest -> Draft PR URL`): **`< 180s` P95**.
- PR Feedback Closure Latency (`webhook -> Postgres/Prometheus update`): **`< 2s`**, `0` HTTP 500s.
- Coverage: `api/routers/webhooks.py >= 70%`, `output/github_pr.py >= 75%`.

#### Strict Agent Notes
- **HARD REPO GUARD:** Before executing any live GitHub API call, print and assert `repo_full_name` matches the user-approved disposable test repo (`saranraj1/dara-sandbox-target`); **NEVER** run live writes against `saranraj1/PORTFOLIO`.
- **SHA-256 Git Object Format:** `saranraj1/dara-sandbox-target` uses `object-format=sha256` (`64`-hex commit SHAs on `main` starting at `db0e262c9bcf`); ensure all commit-SHA parsers/validators accept 40–64 hex characters (`[0-9a-f]{40,64}`).
- Keep `repair_mode="draft_only"` strictly enforced (`draft=True`).
- Never print `.pem` key contents, installation tokens, or `GITHUB_PAT` into logs, diffs, or PR comments.

#### Acceptance & Exit Criteria
- [x] Live Draft PRs (with Proof-Carrying Dossier & attached `tests/regressions/test_dara_*.py`) observed via real GitHub URLs on disposable test repo (`saranraj1/dara-sandbox-target` `#2`, `#3`, `#4`).
- [x] Signed PR feedback webhook updates `fixes.outcome` (`accepted` on `#2`, `rejected` on `#3` in `0.418s`) in Postgres and increments `dara_pr_outcomes_total` (`merged=1.0`, `closed_rejected=1.0`).
- [x] `ruff check`, `ruff format --check`, and `pytest` pass (**`473 passed, 0 failed`, `63.49%` coverage**, `webhooks.py` **`78.9%`** >= 70%, `github_pr.py` **`76.45%`** >= 75%).
- [x] Scorecard saved to `artifacts/measurements/ew2_scorecard.json` (+ live evidence `artifacts/measurements/ew2_live_summary.json`); local commit created on `feat/production-readiness-p0-p2`.

#### Minimum Acceptable Risk & Rollback
- *Accepted Risk:* Transient GitHub API rate limiting / branch collisions (handled cleanly via `422` existing PR lookup and exponential backoff).
- *Zero-Tolerance Risk:* Mutating non-test repositories, exposing tokens, or disabling webhook HMAC checks.
- *Rollback:* Close test Draft PRs, revoke test token if needed, `git revert` commit.

---

### Phase `EW-3` — Single-Command Lite CLI & GitHub Action Distribution Wedge

**Objective:** Enable any developer or CI workflow to run DARA's full verification loop (`Debugger -> Fixer -> Anti-Gaming Sandbox -> Reviewer -> Dossier`) in **one command / `< 90s`** without booting Postgres, Redis, Qdrant, Neo4j, or MinIO.

#### Multi-POV Rationale
- **CEO:** Cuts onboarding friction from 12 containers to 1 CLI command or 15-line GitHub Action (`workflow_run`), maximizing real developer adoption.
- **PM:** Tracks `ttfm_seconds` (`< 90s`) and peak memory (`< 450 MiB` RSS) in Lite mode, making CI/local usage practical on laptops and standard GitHub runners.
- **Researcher:** Creates the headless, DB-free runner needed to execute deterministic offline/online benchmark loops cleanly.

#### Proposed Component Changes
1. **`[NEW]` `cli.py` & `[MODIFY]` [pyproject.toml](pyproject.toml) (`[tool.poetry.scripts] dara = "cli:main"`):**
   - Subcommands (stdlib `argparse` — zero new runtime dependencies):
     - `dara doctor`: verifies Docker daemon, `dara-sandbox:latest`, `git`, active LLM provider key reachability, and host RAM/disk checks; exits non-zero with exact remediation hints on failure.
     - `dara verify --repo <dir> --error-json <file> [--language python|node|typescript|go] [--repro-test <file>] [--output-dir <dir>]`: executes `ContextBuilder` (local AST + git), `DebuggerAgent`, `FixerAgent`, `ValidationEngine` (real `SandboxRunner` + `StaticAnalyzer` + `EW-1` test lock), and `ReviewerAgent` (`SecurityAuditor`) in memory with **zero required DB/Redis/Qdrant/Neo4j**, writing `verification_dossier.md`, `patch.diff`, and `scorecard.json`.
     - Exit codes: `0` (verified pass), `2` (safely escalated / rejected), `1` (infra/execution failure).
2. **`[MODIFY]` [context/builder.py](context/builder.py), [config/llm_router.py](config/llm_router.py) & [graph/blast_radius.py](graph/blast_radius.py):**
   - Audit and ensure clean null-object / offline fallback when `redis_client=None`, `qdrant=None`, or `neo4j=None` (`enable_semantic_retrieval=False` fallback uses local AST + git blame/commits only; `BlastRadiusAnalyzer` falls back cleanly to local AST call-graph without raising Neo4j connection errors).
3. **`[NEW]` `.github/workflows/dara-autofix-template.yml` & `[NEW]` `tests/test_cli_lite.py`:**
   - Reusable GitHub Action workflow showing how a target repo runs `dara doctor` + `dara verify` on CI failure, uploads the Verification Dossier artifact, and optionally opens a Draft PR (`draft=True`).
   - Full unit + live Docker Lite E2E tests verifying `dara verify` against a broken repo with Postgres/Redis/Qdrant/Neo4j stopped.

#### Measurement Targets
- `dara verify` End-to-End Latency (`TTFM`): **`< 90s`** on a clean repo with all external DB containers stopped.
- Lite Process RSS Footprint: **`< 450 MiB`** peak (`dara` CLI + `dara-sandbox` container).
- Security Parity: **`100%`** (`SandboxRunner` `network_mode="none"`, `cap_drop=["ALL"]`, `StaticAnalyzer`, `SecurityAuditor`, and Immutable Test Lock all active).
- Optional-Store Independence: `dara verify` completes cleanly with exit `0` when Postgres, Redis, Qdrant, Neo4j, and MinIO are offline.

#### Strict Agent Notes
- **DO NOT** duplicate `Orchestrator`'s debugging/validation logic in `cli.py` — extract or reuse clean composable services (`ValidationEngine`, `DebuggerAgent`, `FixerAgent`, `ReviewerAgent`, `GitHubPRCreator`) with lightweight in-memory / null-object state adapters.
- **NEVER** add a `--no-sandbox` host execution bypass flag.
- **DO NOT** pull in bloated CLI dependencies (`click`/`rich`/`typer` not needed where `argparse` + JSON/Markdown output suffices).

#### Acceptance & Exit Criteria
- [x] `poetry run dara doctor` passes cleanly (`5/5` checks: Docker Engine, git, Groq HTTP 200, host resources, `dara-sandbox:latest`).
- [x] `poetry run dara verify` reproduces a real local bug, runs `dara-sandbox:latest` Fail-to-Pass (`11/11` passed), emits `verification_dossier.md` + `patch.diff` + `scorecard.json` in **`47.97s` (`63.48s` wall < `90s`)** at **`228.82 MiB` peak RSS (`< 450 MiB`)** with Postgres/Redis/Qdrant/Neo4j/MinIO stopped (`artifacts/measurements/ew3_live_verify.json`).
- [x] `pytest tests/test_cli_lite.py` (`15/15`) + full `ruff` (`156` files formatted, `0` errors) / `pytest` (**`488 passed, 0 failed`, `64.43%` coverage**) pass cleanly.
- [x] Scorecard saved to `artifacts/measurements/ew3_scorecard.json` (+ `ew3_live_verify.json`); local commit created on `feat/production-readiness-p0-p2`.

#### Minimum Acceptable Risk & Rollback
- *Accepted Risk:* Lower first-pass accuracy on multi-service bugs in Lite mode vs Full mode (because Qdrant historical memory and Neo4j cross-service topology are absent — measurable baseline for Research Phase ablations!).
- *Zero-Tolerance Risk:* Bypassing Docker isolation or weakening security gates in Lite mode.
- *Rollback:* Purely additive `cli.py` + template workflow; zero impact on existing FastAPI/Celery services.

---

### Phase `EW-4` — Real-Bug Calibration Suite, UI Measurement Inspector & Production Burn-In

**Objective:** Graduate evaluation from simulated regex stubs to `20+` executable Fail-to-Pass fixtures, expose empirical stage/guard telemetry in `artisan-admin`, validate `docker-compose.prod.yml` + data retention, and hand off an uncontaminated baseline to the Research Phase.

#### Multi-POV Rationale
- **CEO:** Gives external reviewers and interviewers undeniable empirical stats across `20+` real bugs plus a visual Pipeline Telemetry Inspector in `artisan-admin`.
- **PM:** Closes observability loops end-to-end (`PR acceptance`, `guard blocks`, `token cost`, `latency`), hardens production Compose & retention, and locks `>= 65%` backend test coverage.
- **Researcher:** Delivers the frozen, leakage-free **Calibration Dataset + `EW4_BASELINE_SCORECARD.json` + `RESEARCH_HANDOFF_READINESS.md`** ready for controlled Phase `R-1` ablation experiments.

#### Proposed Component Changes
1. **`[MODIFY]` [evaluation/benchmark_harness.py](evaluation/benchmark_harness.py) & `[NEW]` `evaluation/fixtures/`:**
   - Build `20–30` self-contained executable Python/TS/Go bug fixtures (minimal git repo + failing unit test per fixture covering `AttributeError`, `KeyError`, `ZeroDivisionError`, `TypeError`, async edge cases, multi-file imports, intentional security traps, and intentional unfixable escalation traps).
   - Wire `BenchmarkHarness` to execute fixtures through real `dara verify` / `SandboxRunner` (`dara-sandbox:latest`), removing reliance on line 323's simulated branch for real runs, and exporting structured `RunScorecard` JSON + CSV (`resolved_pct`, `repro_verified_pct`, `false_pr_rate`, `guard_blocks_by_reason`, `total_tokens`, `total_cost_usd`, `p50_ms`, `p95_ms`).
2. **`[MODIFY]` [api/routers/admin.py](api/routers/admin.py), `artisan-admin/src/pages/Errors.tsx`, & `artisan-admin/src/pages/Fixes.tsx`:**
   - Expose per-run verification metadata cleanly via existing/extended `/api/v1/admin/errors` / `/api/v1/admin/fixes` payloads (`sandbox_used_docker`, `repro_verified`, `sandbox_iterations`, `guard_findings`, `stage_durations`, `pr_url`).
   - Add a **Verification & Telemetry Drawer** in `artisan-admin` without exceeding `< 350 kB` main bundle size (`React.lazy()` preserved).
3. **`[MODIFY]` [docker-compose.prod.yml](docker-compose.prod.yml), [scripts/retention_cleanup.py](scripts/retention_cleanup.py) & `[NEW]` `OPERATIONAL_RUNBOOK.md`:**
   - Verify `docker-compose.prod.yml` with explicit non-dev env validation, run `scripts/retention_cleanup.py --dry-run` + verified cleanup test, execute multi-error burn-in check (`0` unhealthy restarts, clean memory ceiling), and document production deployment/TLS/rollback steps in `OPERATIONAL_RUNBOOK.md`.
4. **`[NEW]` `RESEARCH_HANDOFF_READINESS.md`:**
   - Synthesize empirical `EW-4` baseline (`ew4_scorecard.json`), failure taxonomy breakdown, and exact Phase `R-1` ablation protocol ready for execution.

#### Measurement Targets
- Executable Calibration Coverage: **`>= 20` real executable fixtures** run through live `dara-sandbox:latest`.
- False-PR / Spec-Gaming Escape Rate across traps: **`0%`**.
- Calibration Pass Rate baseline documented honestly (`target >= 60%` non-trap resolved; zero benchmark prompt hacking).
- Full Backend Test Coverage: **`>= 65%`** (`api/routers/*` and `storage/*` expanded).
- Frontend Bundle & QA: Main JS entry **`< 350 kB`**, `eslint` `0` errors, `tsc` `0` errors, Vitest passing, live Chromium QA `0` console/HTTP errors.

#### Strict Agent Notes
- **ZERO BENCHMARK CONTAMINATION:** Never tune agent prompts or add regex heuristics tailored to specific `evaluation/fixtures/` cases; report honest errors in the failure taxonomy.
- Respect the `1.86 GiB` local Docker VM limit when running prod burn-in checks (scale down non-DARA containers and test prod `--concurrency=2` briefly or measure memory ceiling explicitly).
- Keep `auto_merge` disabled (`draft_only`) until live repository history clears `>= 90%` PR acceptance across `>= 20` PRs with `0` reverts.

#### Acceptance & Exit Criteria
- [ ] `20+` executable fixtures complete via live `SandboxRunner` and generate `artifacts/measurements/ew4_scorecard.json`.
- [ ] `ruff check`, `ruff format --check`, `pytest --cov` (`>= 65%`), frontend lint/tsc/Vitest/Vite build, and live Chromium UI QA all pass after final edits.
- [ ] `docker-compose.prod.yml` config + staging/prod dry-run burn-in + `scripts/retention_cleanup.py` verified.
- [ ] `RESEARCH_HANDOFF_READINESS.md`, `OPERATIONAL_RUNBOOK.md`, `docs/agent-memory/*`, and `PROJECT_REGISTRY.md` synced and committed locally on `feat/production-readiness-p0-p2`.

#### Minimum Acceptable Risk & Rollback
- *Accepted Risk:* Full 20-fixture live calibration run takes 5–15 minutes (keep it separate from fast PR CI in `ci.yml`).
- *Zero-Tolerance Risk:* Reporting simulated `BenchmarkHarness` runs as real container execution, enabling uncalibrated `auto_merge`, or leaving `artisan-admin` console errors.
- *Rollback:* Additive fixtures, UI drawer, and runbooks revert cleanly per commit without schema migrations.

---

## 5. Quick Phase-by-Phase Execution Gate Table

| Phase | Target Outcomes | Primary Metric Proved | Risk Ceiling | Scope Boundary |
| :--- | :--- | :--- | :--- | :--- |
| **`EW-0`** | CI green + Baseline script + Repo hygiene | `baseline_ew0.json` + CI `0` errors | Zero app edits; approved push only | Hygiene & baseline only |
| **`EW-1`** | SHA-256 test lock + Anti-gaming scan + Metrics + Polyglot | `100%` tamper block + Py/TS/Go live | Zero host execution fallback | Verifier & telemetry only |
| **`EW-2`** | Webhook dedup + Proof-Carrying Dossier + Live Test Repo PRs | `3/3` live Draft PRs + feedback loop | Disposable test repo ONLY (`draft_only`) | GitHub App + webhooks only |
| **`EW-3`** | `dara` CLI (`doctor`/`verify`) + GitHub Action template | `< 90s` TTFM + `< 450 MiB` RSS | 100% security/sandbox parity | Lite CLI & CI template only |
| **`EW-4`** | `20+` live fixtures + UI Inspector + Prod burn-in + Handoff | `ew4_scorecard.json` + `>= 65%` cov | Zero benchmark overfitting | Calibration & handoff only |
