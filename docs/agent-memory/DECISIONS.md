# ARCHITECTURAL DECISIONS — DARA (`ADAA`)

## ADR-001: Sibling-Container Sandbox Execution (`SANDBOX_SHARED_DIR`)
- **Context:** Running `testcontainers` inside `dara_celery_worker` failed on Ryuk reaper socket connections and could not bind-mount container-local `tempfile.mkdtemp()` paths into sibling `dara-sandbox:latest` containers.
- **Decision:** Use direct `docker.from_env().containers.create(...)` in `validation/sandbox_runner.py` with `SANDBOX_SHARED_DIR=/var/lib/dara/sandbox` backed by `./.dara_sandbox`, resolving the host bind `Source` via `sandbox_host_dir` or `docker inspect`, with Docker archive streaming (`put_archive`/`get_archive`) as fallback while preserving `network_mode="none"`, `cap_drop=["ALL"]`, and `no-new-privileges:true`.

## ADR-002: CPU-Only PyTorch Image & Bounded Worker Concurrency
- **Context:** `poetry install --only main` inside `docker/api/Dockerfile` pulled CUDA 13 `torch` + 14 `nvidia-*` libraries (`9.12 GB` image), causing swap thrashing across default 4 Celery prefork processes inside a `1.86 GiB` VM when loading `SentenceTransformer`.
- **Decision:** Export main requirements without `nvidia-*`/`cuda-*`/`triton`, install CPU-only `torch` from `https://download.pytorch.org/whl/cpu`, persist `HF_HOME=/home/dara/.cache/huggingface` via `hf_cache`, and set `--concurrency=${CELERY_CONCURRENCY:-1}` in dev (`2` in prod). Image shrunk to `3.04 GB`.

## ADR-003: `google-genai` SDK Migration & Live Model Defaults
- **Context:** `google-generativeai` was deprecated (`FutureWarning`), and legacy defaults (`llama-3.3-70b-versatile`, `gemini-1.5-flash`, `gemini-1.5-pro`) returned `404` from live Groq and Gemini endpoints.
- **Decision:** Migrated `config/llm_router.py` to `google-genai` (`genai.Client`) and updated defaults in `config/settings.py` to verified live models (`openai/gpt-oss-120b` for Groq, `gemini-3.5-flash-lite` / `gemini-3.5-flash` for Gemini).

## ADR-004: Nginx Dynamic Docker DNS Resolution
- **Context:** Recreating `dara_api` caused `502 Bad Gateway` in `dara_admin_ui` because static `proxy_pass http://api:8000;` cached the old container IP at Nginx startup.
- **Decision:** Added `resolver 127.0.0.11 valid=10s ipv6=off;` and variable-based `proxy_pass http://$api_upstream;` in `artisan-admin/nginx.conf`.

## ADR-005: Defensive `ReviewResult.issues` Coercion
- **Context:** Live `openai/gpt-oss-120b` `ReviewerAgent` responses emitted structured `{"type": ..., "description": ...}` dicts inside `issues`, failing strict `list[str]` validation.
- **Decision:** Added `@field_validator("issues", mode="before")` on `ReviewResult` (`api/models/agent_schemas.py`) and string normalization in `agents/reviewer.py`.

## ADR-006: Stage 12 PR Validation Gate & Stale-JWT Guard
- **Context:** Stage 12 (`agents/orchestrator.py`) previously checked only `review.overall_recommendation` and could open a GitHub PR / reset `fix.outcome` when `validation.passed=False`; `Orchestrator` also omitted `await` on `self._github._get_token()`; `output/github_pr.py` failed on new-file diffs and `422` existing open PRs; and `artisan-admin` `isAuthenticated()` rendered an empty shell and fired 401 calls for stale expired localStorage JWTs.
- **Decision:** Required `bool(validation.passed)` in `should_create_pr`, awaited `_get_token()`, handled `file_exists=False`/`-p0`/`patch`/existing-`422`-PR reuse in `GitHubPRCreator`, and added local JWT `exp` validation to `isAuthenticated()`.

## ADR-007: Binary Unified-Diff Stdin & Target Line-Ending Matching
- **Context:** Real-usage testing on Windows showed `SandboxRunner._apply_diff_in_dir` passing `text=True` to `subprocess.run(["git", "apply", ...])`, which caused Windows Python to translate `\n` to `\r\n` on stdin and fail against LF-encoded repository files.
- **Decision:** Pass raw `bytes` (`text=False`) to `git apply` and `patch`, normalize diff newlines to match the target file's existing line endings (`\r\n` vs `\n`), and include a `--ignore-whitespace` fallback.

## ADR-008: Controlled Phase `R-1` Ablation Parameterization
- **Context:** `cli.py:run_verify_async` previously hardcoded `enable_semantic_retrieval=False` and `enable_pattern_memory=False`, and `SandboxRunner.run` read `enable_self_healing` only from global settings.
- **Decision:** Introduce `AblationConfig` / `ABLATION_ARMS` (`A0`, `A1`, `A2`, `K1`, `K3`) in `evaluation/benchmark_harness.py`, thread `max_iterations` / `max_sandbox_iterations` through `Orchestrator` -> `ValidationEngine` -> `SandboxRunner`, and wire optional live `Qdrant`/`Neo4j` store toggles in `cli.py` without mutating global settings.
