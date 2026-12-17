# DARA Operational Runbook (`EW-4` Production & Staging Operations)

**Verified As Of:** `2026-12-17` (`feat/production-readiness-p0-p2`)  
**Alembic Schema Head:** `007 (head)` (`migrations/versions/007_sha256_and_attach_repro.py`)  
**Docker Compose Specs:** `docker-compose.dev.yml` (local 12-container `--profile app`) and `docker-compose.prod.yml` (validated via `docker compose -f docker-compose.prod.yml --env-file .env config --quiet` -> exit `0`)

---

## 1. Non-Negotiable Safety Invariants
1. **Fail-Closed Sandbox Execution:** `SandboxRunner` (`validation/sandbox_runner.py`) enforces `cap_drop=["ALL"]`, `network_mode="none"`, `no-new-privileges:true`, CPU/memory cgroup limits, and `enable_immutable_test_lock=True`. Never fall back to host test execution or disable the SHA-256 test lock.
2. **Conservative Merge Posture:** Keep `repair_mode="draft_only"` by default (`RepoPolicy.repair_mode`). Do not enable `auto_merge` on a service until live PR history achieves `>= 90%` acceptance across `>= 20` PRs with `0` reverts.
3. **Default-Deny Auth & Webhooks:** Always configure `JWT_SECRET`, `ADMIN_API_KEY`, `GITHUB_WEBHOOK_SECRET`, and `SLACK_SIGNING_SECRET` with high-entropy non-default values outside `allow_unauth_dev`. Never use `"dara_admin_2024"` or default JWT secrets in staging/production.

---

## 2. Production Secrets & Environment Checklist
Before booting `docker-compose.prod.yml`, populate `.env` (or secret manager injection) with:
- **Databases & Broker:** `POSTGRES_PASSWORD`, `REDIS_PASSWORD`
- **API & Auth:** `ADMIN_API_KEY`, `ADMIN_USERNAME`, `ADMIN_PASSWORD`, `JWT_SECRET` (32+ random bytes)
- **Webhooks & PR Integration:** `GITHUB_WEBHOOK_SECRET`, `GITHUB_TOKEN` (or `GITHUB_APP_ID`, `GITHUB_APP_PRIVATE_KEY`, `GITHUB_APP_INSTALLATION_ID`), `SLACK_SIGNING_SECRET`, `SLACK_BOT_TOKEN`
- **LLM Providers:** `GROQ_API_KEY`, `GEMINI_API_KEY` (or Azure/Ollama endpoints)
- **Sandbox & Shared Volume:** `SANDBOX_SHARED_DIR=/var/lib/dara/sandbox`, `SANDBOX_IMAGE=dara-sandbox:latest`, `SANDBOX_NODE_IMAGE=node:20-alpine`, `SANDBOX_GO_IMAGE=golang:1.22-alpine`
- **UI & Monitoring:** `GRAFANA_ADMIN_PASSWORD`, `CORS_ORIGINS=["https://admin.example.com"]`

---

## 3. Bring-Up, Migration & Health Verification

### Build Images
```bash
docker compose -f docker-compose.prod.yml build api artisan-admin
docker build -t dara-sandbox:latest -f docker/sandbox/Dockerfile .
docker build -t dara-sandbox-golang:latest -f docker/sandbox/Dockerfile.go .
```

### Migrate & Boot Stack
```bash
docker compose -f docker-compose.prod.yml up -d postgres redis qdrant neo4j minio
docker compose -f docker-compose.prod.yml run --rm migrate
docker compose -f docker-compose.prod.yml up -d
```

### Verify Runtime Probes
```bash
# 1. Database schema head must equal 007 (head)
poetry run alembic heads

# 2. Liveness + dependency readiness (Postgres, Redis, Qdrant, Neo4j)
curl -sf http://localhost:8000/health
curl -sf http://localhost:8000/health/ready

# 3. Prometheus scrape target (dara_api=up, prometheus=up)
curl -sf http://localhost:9090/api/v1/targets

# 4. Admin UI behind reverse proxy / TLS
curl -sf -I http://localhost:8082/
```

---

## 4. Resource Budgeting & Docker Desktop VM Limits
- Observed 12-container dev stack footprint on `1.861 GiB` Docker Desktop VM:
  - `dara_neo4j`: ~`235–364 MiB` (keep `HEAP_MAX_SIZE` bounded if RAM `< 4 GiB`)
  - `dara_celery_worker`: ~`105–194 MiB` (keep `--concurrency=1` or `2` on low-RAM hosts)
  - `dara_api`: ~`85 MiB`
  - `dara_minio`, `dara_grafana`, `dara_prometheus`, `dara_postgres`, `dara_jaeger`, `dara_redis`, `dara_qdrant`, `dara_celery_beat`, `dara_admin_ui`: ~`240 MiB` combined
- Stop unrelated stacks (e.g., Elasticsearch/Kibana) when running on `< 4 GiB` VMs.
- Always run `dara doctor --language all --offline --json` on the worker host after image updates to verify Docker daemon socket permissions and all three language sandbox images (`dara-sandbox:latest`, `node:20-alpine`, `golang:1.22-alpine`).

---

## 5. Data Retention Cleanup (`scripts/retention_cleanup.py`)
`scripts/retention_cleanup.py` prunes aged `errors` / `pipeline_runs` / cascading `fixes` in PostgreSQL AND synchronizes deletion in Qdrant's `error_embeddings` collection (`ERROR_COLLECTION`) using payload `created_at` timestamps and deleted Postgres IDs.

```bash
# Always preview first
poetry run python scripts/retention_cleanup.py --dry-run --days 30

# Live cleanup (30-day default retention window)
poetry run python scripts/retention_cleanup.py --days 30
```
*Verified on live stack (`2026-12-17`): `--dry-run --days 30` queried Postgres and `POST /collections/error_embeddings/points/scroll` -> `200 OK` (`34` matched Postgres rows and `34` matched Qdrant vectors, zero errors).*

---

## 6. Headless Lite CLI Operations (`dara`)
For DB-free CI workflows (`.github/workflows/dara-autofix-template.yml`), run:
```bash
dara doctor --language python --json
dara verify --repo . --error-json error.json --repro-test repro_test.py --output-dir .dara-output
```
Exit codes: `0` (verified pass), `1` (infra/input failure), `2` (rejected, escalated, or guard-blocked).

---

## 7. Incident Response & Rollback
1. **Suspected False-Positive or Unsafe PRs:** Set affected service policy to `repair_mode="draft_only"` and `is_active=false` via `PUT /api/v1/admin/policies/{service}` (or Admin UI `/strategy` / `/policies`), then revoke compromised tokens with `POST /api/v1/auth/logout`.
2. **Database Migration Rollback:** Check `alembic current`; downgrade one revision only if needed via `poetry run alembic downgrade -1`. Note all `EW-1`–`EW-4` CLI/harness/UI enhancements are additive and revert cleanly per git commit without touching DB schema (`007`).
3. **LLM Provider Exhaustion / Rate Limiting:** Check `LLMRouter` logs (`Rate limit hit, trying next provider`) and Prometheus counters (`dara_llm_tokens_total`, `dara_llm_estimated_cost_usd_total`). Ensure secondary key (`GEMINI_API_KEY`) or local Ollama model is available when running high-volume batches.
