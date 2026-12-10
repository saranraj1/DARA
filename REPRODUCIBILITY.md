# DARA-v2 Reproducibility & Verification Guide

This document provides step-by-step instructions for reproducing the test results, benchmark evaluations, and pipeline validation of DARA-v2.

---

## 1. System Requirements & Environment

### Hardware & Operating System
- **Operating System**: Linux (Ubuntu 22.04+), macOS (13+), or Windows 11 (PowerShell / WSL2)
- **CPU**: 4+ cores (recommended for parallel test isolation)
- **RAM**: 8 GB minimum (16 GB recommended for Docker stack)
- **Python**: 3.11+ (CPython 3.11.5 tested)

### Required External Software
- **Docker Desktop / Docker Engine**: 24.0+ with Docker Compose v2
- **Poetry**: 1.8+ / 2.0+ (`poetry install`)

---

## 2. Installation & Environment Setup

### 2.1. Clone & Install Dependencies
```bash
# Clone the repository
git clone https://github.com/saranraj1/DARA.git
cd DARA

# Install all Python dependencies via Poetry
poetry install --all-extras
```

### 2.2. Configure Environment Variables
```bash
# POSIX (Linux / macOS / WSL / Git Bash):
cp .env.example .env

# Windows PowerShell:
Copy-Item .env.example .env
```
For standalone and unit test evaluation, mock credentials are automatically used. For live LLM execution, set:
```env
GROQ_API_KEY=your_groq_api_key
```

### 2.3. Start Infrastructure Stack (Optional for Live Database Tests)
```bash
# Start PostgreSQL (TimescaleDB), Redis, Qdrant, and Neo4j
docker compose -f docker-compose.dev.yml up -d

# Apply database migrations
poetry run python -m alembic upgrade head
```

---

## 3. Reproduction Modes & Commands

DARA-v2 supports four distinct execution and evaluation modes:

### Mode 1: Local Test Mode (Unit, Integration & Static Suites)
Executes the comprehensive pytest suite verifying agent schemas, AST chunking, validation gates, security rules, and ORM persistence:
```bash
poetry run pytest tests/ -v --cov=.
```
**Expected Output**:
- `371 passed, 2 skipped` (373 tests total collected; 2 skipped require external live daemons)
- Statement code coverage: **53.60%** (3,129 / 5,838 statements covered on core suite, exceeding the 50% project baseline in `pyproject.toml`)

### Mode 2: Deterministic Benchmark Mode (Canonical 8-Case Evaluation)
Executes the standardized 8-case benchmark harness and exports structured JSON and CSV telemetry:
```bash
poetry run python run_benchmarks.py --output metrics_results/benchmark_results.json --csv metrics_results/confidence_vs_outcome.csv
```
**Expected Output**:
- Subsystem smoke benchmarks: B1–B6 `PASS`
- Benchmark evaluation: 8 canonical defect scenarios executed
- Observed outcomes: 5 resolved, 3 escalated/blocked (62.5% resolution rate)
- Strategy agreement with ground truth: 8/8 (100.0%)
- Auto-approve observation: 0 observed false-positive auto-merges in 5 observed auto-approvals
- In-memory harness simulation latency: **64.2 ms** (excluding external network/LLM overhead)
- Generated files: `metrics_results/benchmark_results.json` and `metrics_results/confidence_vs_outcome.csv`

### Mode 3: Live Orchestrator Mode (End-to-End Execution)
Executes the live end-to-end ingestion $\to$ diagnosis $\to$ patch generation $\to$ validation $\to$ review lifecycle on a sample error using live LLM inference and Docker sandbox:
```bash
# Requires GROQ_API_KEY or GOOGLE_API_KEY in .env and running infrastructure
poetry run python run_e2e.py
```
**Observed Live Latency Range**: 1.8 s – 52.5 s across recorded live test executions (observed empirical range depending on LLM API response time and container spin-up; not a universal performance guarantee).

### Mode 4: Demonstration UI Mode (HITL Admin Console)
Launches the human-in-the-loop React/Vite administration console located in `artisan-admin/`:
```bash
# Terminal 1: FastAPI Backend
poetry run uvicorn api.main:app --host 0.0.0.0 --port 8000

# Terminal 2: React Dashboard
cd artisan-admin
npm run dev
```
**Access Points**:
- Frontend UI: `http://localhost:8082` (or `http://localhost:5173`)
- Backend Health: `http://localhost:8000/health`
- Swagger API Docs: `http://localhost:8000/docs`

---

## 4. Ablation Experiment Reproduction

You can evaluate DARA under various component ablations by overriding environment flags:

```bash
# Example 1: Disable Pattern Memory (forces all fixes through neural generation)
ENABLE_PATTERN_MEMORY=false poetry run python run_benchmarks.py

# Example 2: Disable Iterative Self-Healing in Sandbox
ENABLE_SELF_HEALING=false poetry run python run_benchmarks.py

# Example 3: Disable Security Static Analysis (measure raw LLM security)
ENABLE_SECURITY_VALIDATION=false poetry run python run_benchmarks.py

# Example 4: Disable Semantic Retrieval (local AST/Git context only)
ENABLE_SEMANTIC_RETRIEVAL=false poetry run python run_benchmarks.py

# Example 5: Disable Reviewer Gate
ENABLE_REVIEWER_GATE=false poetry run python run_benchmarks.py
```

---

## 5. Troubleshooting & Known Environment Caveats

1. **Windows Console Encoding**:
   - On Windows PowerShell with code page 1252, all benchmark CLI outputs use clean ASCII markers (`[OK]`, `[PASS]`, `*`) to avoid `charmap` codec encoding errors.
2. **Docker Daemon Fallback**:
   - If Docker is stopped or unavailable, `SandboxRunner` automatically falls back to the file-system based `TestRunner` without crashing.
3. **Poetry Dependency Isolation**:
   - `pyproject.toml` uses standard `[tool.poetry.group.dev.dependencies]` for compatibility with Poetry 1.x and 2.x.

