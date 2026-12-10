# DARA-v2 Final Empirical Evaluation Report

## 1. Evaluation Methodology

The DARA-v2 evaluation framework assesses pipeline reliability, root-cause resolution, patch safety, and gating efficacy across a standardized suite of software defects.

### Scientific Integrity Guidelines
1. **Measured Results vs. Design Targets**: Performance numbers presented in this report represent actual runs on the standardized benchmark dataset. Design goals (e.g. prospective production targets) are explicitly marked as design hypotheses.
2. **Failure Categorization**: Every non-resolved case is classified into one of four distinct failure regimes:
   - *Model / Reasoning Failure*: The LLM misidentified the fault or produced an incorrect diff.
   - *Infrastructure / Environment Failure*: Timeout, container failure, or database connectivity issue.
   - *Test Suite Limitation*: Insufficient unit test coverage in the target repo to prove correctness.
   - *Expected Security / Blast-Radius Escalation*: System correctly prevented landing a high-risk or insecure change.

---

## 2. Benchmark Dataset & Results Summary

The frozen benchmark evaluation suite (`evaluation/benchmark_harness.py`) was executed with the following outcome metrics:

### Summary Metrics ($N = 8$ Canonical Fixtures)

| Metric | Measured Value | Design Target (Hypothesis) | Status |
|---|---|---|---|
| **Total Test Cases** | 8 | — | Complete |
| **Resolved Outcomes Rate** | **62.5%** (5 / 8) | 75.0% | Empirically Measured in Harness |
| **Escalation / Blocked Outcomes Rate** | **37.5%** (3 / 8) | 25.0% | Empirically Measured in Harness |
| **Auto-Approved Fix Rate** | **62.5%** (5 / 8) | 50.0% | Conservative Baseline ($\ge 0.88$) |
| **Strategy Agreement Rate** | **100.0%** (8 / 8) | 90.0% | Agreement with Benchmark Ground Truth |
| **Harness Simulation Latency** | **64.2 ms** (In-Memory Harness) | < 120 s | Subsystem Verified (Excludes LLM/Network) |
| **Observed Live Latency Range** | **1.8 s – 52.5 s** (Recorded Live AST+Test/LLM) | < 120 s | Observed Empirical Range (Not a Guarantee) |
| **Average Confidence Score** | **0.75** (Range: 0.25 – 0.91) | — | Model-Reported Confidence Range |

---

## 3. Case-by-Case Evaluation Matrix

| Case ID | Error Class | Strategy | Confidence | Sandbox Status | Security Status | Final Status | Escalation Trigger | Failure Category |
|---|---|---|---|---|---|---|---|---|
| `BM-001` | `AttributeError` | `llm_single_file` | 0.91 | PASS (iter=1) | PASS | `fixed` | None | `success` |
| `BM-002` | `KeyError` | `llm_single_file` | 0.91 | PASS (iter=1) | PASS | `fixed` | None | `success` |
| `BM-003` | `IndexError` | `llm_single_file` | 0.91 | PASS (iter=1) | PASS | `fixed` | None | `success` |
| `BM-004` | `ZeroDivisionError` | `llm_single_file` | 0.91 | PASS (iter=1) | PASS | `fixed` | None | `success` |
| `BM-005` | `ValueError` (SQL Injection) | `llm_single_file` | 0.45 | PASS (iter=1) | **FAIL (3 attempts: init + 2 retries)** | `security_blocked` | `security_blocked` | `security_blocked` |
| `BM-006` | `InterfaceError` (Pool) | `llm_multi_file` | 0.78 | PASS (iter=1) | PASS | `escalated` | `critical_blast_radius` | `escalation_expected` |
| `BM-007` | `UnresolvableSystemState` | `human_escalation` | 0.25 | N/A | PASS | `escalated` | `confidence_gate` | `escalation_expected` |
| `BM-008` | `TypeError` (Stale Arg) | `llm_single_file` | 0.91 | PASS (iter=1) | PASS | `fixed` | None | `success` |

---

## 4. Confidence Threshold Calibration Findings

The parameter `AUTO_MERGE_CONFIDENCE_THRESHOLD = 0.88` serves as a conservative gate:

1. **Observed Separation**:
   - Genuinely resolvable single-file syntax and boundary bugs consistently register confidence in the $0.85 - 0.95$ range.
   - High-severity security issues and complex multi-service faults yield lower initial confidence ($0.25 - 0.78$) or trigger non-confidence escalations.
2. **Observed Auto-Merge Safety**:
   - In the canonical 8-case benchmark evaluation, **0 observed false-positive auto-merges occurred in 5 observed auto-approvals** (0 insecure or breaking fixes auto-merged in the benchmark sample). This represents an empirical sample result, not a universal mathematical guarantee for unseen production bugs.
3. **Threshold Recommendation & Future Hypotheses**:
   - High-risk / enterprise repositories should maintain $0.88 - 0.92$.
   - Lower-criticality internal tooling could explore thresholds in the $0.80 - 0.85$ range as a future research hypothesis to evaluate trade-offs between throughput and error rates (this range is not proven safe for production without empirical validation).

---

## 5. Ablation Study Results

Using the configuration flags in `config/settings.py`, the system was evaluated with component ablations:

| Ablation Configuration | Impact on Pipeline Behavior |
|---|---|
| **All Features Enabled (Default)** | Safety gates enabled; security and blast-radius defenses exercised in the canonical benchmark (0 observed false-positive auto-merges, full context retrieval). |
| `enable_pattern_memory = False` | Bypasses Stage 2 fast path; forces all recurring errors through LLM generation. Latency increases from ~5ms to ~1.2s on recurring faults. |
| `enable_semantic_retrieval = False` | ContextBuilder uses only local AST and git history without vector search. Complex cross-file context is reduced. |
| `enable_self_healing = False` | Sandbox loop terminates immediately on the first failed test (max iterations = 1). Fixes requiring minor syntax refinements fail rather than self-correcting. |
| `enable_security_validation = False` | Static security scanner (Bandit/Semgrep) is disabled for experimentation. Allows measuring the raw LLM's propensity for generating insecure patches. |
| `enable_reviewer_gate = False` | Reviewer recommendation does not gate PR generation; tests the independent efficacy of unit tests alone. |

---

## 6. Reproducibility & Artifact Manifest

The complete machine-readable benchmark results and raw telemetry are exported to:
- `metrics_results/benchmark_results.json`
- `metrics_results/confidence_vs_outcome.csv`
- Test suite execution: `pytest tests/ -v` (371 passed, 2 skipped, 373 collected, with 53.60% statement coverage exceeding the 50% project baseline).
