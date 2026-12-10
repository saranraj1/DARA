# DARA — Confidence Threshold Calibration

## What `AUTO_MERGE_CONFIDENCE_THRESHOLD=0.88` Means

The auto-merge threshold is the minimum model-reported confidence score a fix must have — evaluated alongside 4 additional deterministic safety conditions — to be auto-approved without manual human intervention:

```python
auto_approve = (
    review.overall_recommendation == "approve"         # ReviewerAgent recommendation
    and fix.confidence_retained >= 0.88                # Model-reported confidence baseline
    and fix.regression_risk == "low"                   # Blast radius / regression risk assessment
    and validation.passed                              # Static analysis (Ruff S*/E9*) & sandbox passed
    and validation.sandbox_passed                      # Container/testrunner pytest passed
)
```

> [!IMPORTANT]
> A threshold of `0.88` requires the model-reported confidence score to be at least `0.88` before the confidence component of the auto-approve gate is satisfied. This is a conservative operating baseline, not a statistically calibrated probability or percentile.

---

## Operating Baseline Rationale

The baseline value `0.88` is an initial conservative operating threshold selected according to two core design principles:

1. **False-Positive Cost Asymmetry**: An unverified or broken auto-merged fix incurs significant operational risk (service outage, database rollback, developer firefighting). In contrast, routing a valid fix to human review incurs only minimal review latency. The threshold is therefore deliberately biased high.

2. **Model-Reported Confidence Distribution**: During development, model-reported confidence on well-specified, localized single-file fixes (`AttributeError`, `KeyError`, `IndexError`, `ZeroDivisionError`) typically fell in the 0.88–0.95 range. The 0.88 baseline ensures that only high-confidence candidates are eligible for the auto-approve predicate.

---

## Operating Profiles & Tuning Guidelines

| Profile Mode | Configured Value | Operational Intent |
|---|---|---|
| **Conservative** (risk-averse) | `0.90–0.95` | Maximizes human review; auto-approves only fixes with near-maximal model confidence. |
| **Balanced** (default baseline) | `0.88` | Standard operational baseline; requires high model confidence, low risk, clean static analysis, and passing sandbox tests. |
| **Experimental** (exploratory hypothesis) | `0.80–0.85` | Exploratory candidate for research evaluation in non-critical dev environments; requires dedicated human oversight (unproven for production). |

### Updating the Threshold
```bash
# In .env
AUTO_MERGE_CONFIDENCE_THRESHOLD=0.90  # Tighten for strict human-in-the-loop oversight
AUTO_MERGE_CONFIDENCE_THRESHOLD=0.88  # Default conservative baseline
```

---

## Calibration Status & Future Work

Formal statistical calibration (e.g., empirical ROC curve derivation, Brier score calibration, expected calibration error) requires a large, longitudinally observed, and independently labeled production dataset ($N \gg 100$). In the current release:

- **Current Status**: Evaluated against the canonical $N = 8$ benchmark suite.
- **Future Work**: Long-term production deployment logging will capture continuous human feedback (`accepted`, `rejected`, `changes_requested`) to compute empirical ROC curves and optimize threshold boundaries systematically.

---

## How the Human Feedback Loop Helps

As DARA accumulates feedback (human approve/reject signals via Slack or the HITL admin console), `StrategyMonitor.compute_strategy_win_rates()` tracks per-strategy empirical acceptance rates using Wilson score intervals. The `StrategyEvaluator` reads these rates and biases strategy selection toward patterns with historically proven acceptance.

Over time, this empirical feedback loop improves the quality of candidate patches generated for auto-merge evaluation, while the deterministic safety gates (sandbox execution, static analysis, blast radius, security auditing) enforce strict boundary defenses.

---

## Canonical Benchmark Results ($N = 8$ Scenarios)

The canonical benchmark harness (`evaluation/benchmark_harness.py`, `run_benchmarks.py`) yielded the following observed auto-merge outcomes:

| Error Class | Benchmark Fixture | Retained Confidence | Auto-Approved? | Observed Safety Status |
|---|---|---|---|---|
| `AttributeError` | `BM-001` | 0.91 | YES | Validated Against Benchmark Tests |
| `KeyError` | `BM-002` | 0.91 | YES | Validated Against Benchmark Tests |
| `IndexError` | `BM-003` | 0.91 | YES | Validated Against Benchmark Tests |
| `ZeroDivisionError` | `BM-004` | 0.91 | YES | Validated Against Benchmark Tests |
| `ValueError` (SQL Injection) | `BM-005` | 0.45 | NO | Intercepted by SecurityAuditor |
| `InterfaceError` (Pool) | `BM-006` | 0.78 | NO | Intercepted by BlastRadiusAnalyzer |
| `UnresolvableSystemState` | `BM-007` | 0.25 | NO | Blocked by Confidence Gate (< 0.35) |
| `TypeError` (Stale Arg) | `BM-008` | 0.91 | YES | Validated Against Benchmark Tests |

### Empirical Sample Summary
- **Total Auto-Approved**: 5 / 8 (62.5%)
- **Escalated / Blocked**: 3 / 8 (37.5%)
- **Observed False-Positive Auto-Merges**: **0 observed false-positive auto-merges in 5 observed auto-approvals** across the 8-case canonical benchmark sample.
- *Statistical Note*: This is an empirical sample observation on the canonical benchmark suite and is not a mathematical guarantee for unseen production cases.
