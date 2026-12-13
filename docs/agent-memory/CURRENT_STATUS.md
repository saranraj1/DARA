# CURRENT STATUS — DARA (`ADAA`)

**Milestone:** P0–P4 Production Readiness, Containerized Sandbox & Live Stack Verification (`feat/production-readiness-p0-p2`) — **COMPLETE (Code, Tests, Live Stack & Live Browser QA Verified)**
**Date:** 2026-12-10

## Verified Results
- **Backend Lint & Format:** `poetry run ruff check . --output-format=concise` (`0` errors) and `poetry run ruff format --check .` (`149 files already formatted`, enabled in `.github/workflows/ci.yml`).
- **Backend Tests & Coverage:** `poetry run pytest tests/ --cov=. --cov-config=.coveragerc --tb=short -q` -> **411 passed, 0 failed**, **58.71% total coverage** (including `tests/test_github_pr.py` Stage 12 PR creation & validation-gate suite, offline smoke isolation from Neo4j).
- **Frontend Lint, Typecheck, Tests & Build:** `npm run lint` (`0` errors, 9 pre-existing Fast Refresh warnings), `npx tsc --noEmit` (`0` errors), `npm test -- --run` (`6/6` passed across 2 test files, including expired-JWT session clearing), `npm run build` (`vite build` succeeded; route-level `React.lazy()` reduced main entry JS bundle from `1,005.93 kB` to `306.05 kB` / `98.83 kB` gzip).
- **Docker Images Built:** `dara-api:latest` (`3.04 GB` with CPU-only PyTorch, down from `9.12 GB` CUDA bloat), `dara-sandbox:latest` (`396 MB` with optional `INSTALL_POLYGLOT` build arg), `dara-admin-ui:latest` (`75.2 MB`).
- **Live `--profile app` Stack & Observability:** All 12 containers (`postgres`, `redis`, `qdrant`, `neo4j`, `minio`, `prometheus`, `grafana`, `jaeger`, `api`, `celery_worker`, `celery_beat`, `artisan-admin`) running healthy; `migrate` exited `0` (`alembic current` = `006 (head)`); Prometheus targets `[('dara_api', 'up'), ('prometheus', 'up')]`; Grafana dashboards `dara-overview` (`11` panels) & `dara-phase3-reflexive` (`13` panels) serving live Prometheus queries (`up{job="dara_api"} == 1`).
- **Sibling-Container Sandbox & Pipeline E2E:** Verified Fail-to-Pass inside live `dara_celery_worker` spawning sibling `dara-sandbox:latest` (`used_docker=True, repro=True, tests_passed=2`), live Nginx `:8082` proxy -> JWT `/login`, `/admin/stats`, `/admin/policies`, `/admin/fixes`, `/admin/errors`, `/events/stream` SSE, live Groq `openai/gpt-oss-120b` + `ReviewerAgent` + Postgres fix persistence (`status=escalated`), and Stage 12 `GitHubPRCreator` Draft PR payload (`draft=True`, Verification Dossier, stubbed via `httpx.MockTransport` without mutating external GitHub repos).

- **Live Browser UI QA (`http://localhost:8082`):** Verified via Chromium (`browser` subagent `cd0034f7`, `BROWSER_HOST_FACTS`): unauthenticated `/` -> `/login` redirect without `/api/v1/admin/*` or `401` calls; live JWT login (`dara`) -> Dashboard KPIs (`40` errors, `17` fixed / `43% resolution`, `16` pending, `2` escalated, `56%` avg confidence, `100/100` api health), `/errors` (`40 of 40`, showing `dara-e2e-local` / `logic_error`), `/fixes` (`19` fixes), and `/strategy` (`18` variants, `repo repair policies`) with `0` console errors and `0` HTTP `>= 400` responses; expired-JWT `localStorage` cleanup verified in Vitest (`admin-flows.test.tsx`, `6/6`).
- **Stopped Non-DARA Containers:** `adapterra_postgres`, `adapterra_minio`, `pcos-production-*`, `dara_elasticsearch`, and `dara_kibana` remain stopped so Docker Desktop fits within its `1.86 GiB` VM RAM limit.


## Phase `EW-0` — Baseline Freeze, Measurement Harness & Target Repo Bootstrap (`2026-12-13`)
- **Disposable Target Repo (`saranraj1/dara-sandbox-target`):** Seeded with pure-stdlib Python + `pytest` suite (`12` files, `10/10` local tests passing). Discovered GitHub repo uses `object-format=sha256` (`db0e262c9bcf`); updated `.github/workflows/ci.yml` on target repo (`3d541ad`) to check out via `git clone` and verified `Target CI` (`completed` / `success`).
- **DARA CI Triggers:** Updated [`.github/workflows/ci.yml`](../../.github/workflows/ci.yml) to run on `push` to `feat/**` and `workflow_dispatch`.
- **Baseline Harness (`scripts/measure_baseline.py` + `tests/test_measure_baseline.py`):** Captured [`artifacts/measurements/baseline_ew0.json`](../../artifacts/measurements/baseline_ew0.json):
  - Tests: `414 passed, 0 failed` (`261.65s`), `58.27%` total coverage (`github_pr.py` `53.4%`, `sandbox_runner.py` `55.31%`, `webhooks.py` `22.86%`, `admin.py` `23.44%`, `storage/postgres.py` `28.21%`).
  - Frontend (`artisan-admin`): `ui_entry_kb = 298.88` (`index-DkfNebt1.js`), `15` JS chunks (`986.19 kB` total JS, `68.46 kB` CSS).
