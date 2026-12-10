# CURRENT STATUS — DARA (`ADAA`)

**Milestone:** P0–P4 Production Readiness, Containerized Sandbox & Live Stack Verification (`feat/production-readiness-p0-p2`) — **COMPLETE (Code, Tests & Live Stack Verified; Post-Login Browser QA Partial due to Flash Quota)**
**Date:** 2026-12-10

## Verified Results
- **Backend Lint & Format:** `poetry run ruff check . --output-format=concise` (`0` errors) and `poetry run ruff format --check .` (`149 files already formatted`, enabled in `.github/workflows/ci.yml`).
- **Backend Tests & Coverage:** `poetry run pytest tests/ --cov=. --cov-config=.coveragerc --tb=short -q` -> **411 passed, 0 failed**, **58.71% total coverage** (including `tests/test_github_pr.py` Stage 12 PR creation & validation-gate suite, offline smoke isolation from Neo4j).
- **Frontend Lint, Typecheck, Tests & Build:** `npm run lint` (`0` errors, 9 pre-existing Fast Refresh warnings), `npx tsc --noEmit` (`0` errors), `npm test -- --run` (`6/6` passed across 2 test files, including expired-JWT session clearing), `npm run build` (`vite build` succeeded; route-level `React.lazy()` reduced main entry JS bundle from `1,005.93 kB` to `306.05 kB` / `98.83 kB` gzip).
- **Docker Images Built:** `dara-api:latest` (`3.04 GB` with CPU-only PyTorch, down from `9.12 GB` CUDA bloat), `dara-sandbox:latest` (`396 MB` with optional `INSTALL_POLYGLOT` build arg), `dara-admin-ui:latest` (`75.2 MB`).
- **Live `--profile app` Stack & Observability:** All 12 containers (`postgres`, `redis`, `qdrant`, `neo4j`, `minio`, `prometheus`, `grafana`, `jaeger`, `api`, `celery_worker`, `celery_beat`, `artisan-admin`) running healthy; `migrate` exited `0` (`alembic current` = `006 (head)`); Prometheus targets `[('dara_api', 'up'), ('prometheus', 'up')]`; Grafana dashboards `dara-overview` (`11` panels) & `dara-phase3-reflexive` (`13` panels) serving live Prometheus queries (`up{job="dara_api"} == 1`).
- **Sibling-Container Sandbox & Pipeline E2E:** Verified Fail-to-Pass inside live `dara_celery_worker` spawning sibling `dara-sandbox:latest` (`used_docker=True, repro=True, tests_passed=2`), live Nginx `:8082` proxy -> JWT `/login`, `/admin/stats`, `/admin/policies`, `/admin/fixes`, `/admin/errors`, `/events/stream` SSE, live Groq `openai/gpt-oss-120b` + `ReviewerAgent` + Postgres fix persistence (`status=escalated`), and Stage 12 `GitHubPRCreator` Draft PR payload (`draft=True`, Verification Dossier, stubbed via `httpx.MockTransport` without mutating external GitHub repos).

## Remaining / Environment Notes
- **Browser UI Post-Login QA (`:8082`):** Unauthenticated `/` -> `/login` redirect was verified against `BROWSER_HOST_FACTS`, while live post-login interactive browser traversal hit `waitForLoadState('networkidle')` timeout on the persistent SSE stream and retry subagent hit `flash` quota exhaustion (`HTTP 429`).
- **Stopped Non-DARA Containers:** `adapterra_postgres`, `adapterra_minio`, `pcos-production-*`, `dara_elasticsearch`, and `dara_kibana` remain stopped so Docker Desktop fits within its `1.86 GiB` VM RAM limit.
