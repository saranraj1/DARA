# DARA-v2 Final Architecture Specification (Frozen)

## 1. Executive Overview

**DARA** (Distributed Architecture Root-cause Agent) is an autonomous software-repair pipeline that places nondeterministic LLM reasoning inside a deterministic control, validation, and safety-gating framework for automated fault triage, root-cause diagnosis, validated patch synthesis, and safe code landing.

DARA embeds specialized Large Language Model (LLM) reasoning agents within a rigid, deterministic multi-stage execution harness. This ensures that non-deterministic neural generation is bounded by static analysis, regression testing, security auditing, blast-radius analysis, and deterministic approval gates before an eligible patch is permitted to proceed through the configured auto-approval and PR landing path.

---

## 2. System Architecture & Component Inventory

```mermaid
flowchart TD
    subgraph Ingestion ["1. Ingestion Layer"]
        OTel[OTel Traces / Webhooks / API] --> Norm[ErrorNormalizer]
        Norm --> Class[ErrorClassifier]
        Class --> Dedup[ErrorDeduplicator]
    end

    subgraph Pipeline ["2. Deterministic Pipeline Harness"]
        Dedup --> DB[(Postgres Load Error)]
        DB --> Stage2{PatternMemory Hit?}
        Stage2 -- "Yes (Score >= 0.85)" --> FastPath[Fast Path Fix & Return]
        Stage2 -- "No" --> Ctx[ContextBuilder AST/Git/Qdrant]
        
        Ctx --> Debugger[DebuggerAgent]
        Debugger --> Gate1{Confidence >= 0.35?}
        Gate1 -- "No (<0.35) or Human Escalation" --> EscSlack[Immediate Slack Escalation]
        Gate1 -- "Yes" --> Fixer[FixerAgent Patch Generation]
        
        Fixer --> Blast[BlastRadiusAnalyzer Neo4j]
        Blast --> Valid[ValidationEngine Static Ruff + Docker Sandbox]
        
        Valid -- "Pytest Failure (<=3 iter)" --> SelfHeal[Sandbox Debugger -> Fixer Loop]
        SelfHeal --> Valid
        
        Valid -- "Validation Passed" --> Reviewer[ReviewerAgent + SecurityAuditor]
        Reviewer -- "High Sec Finding (<=2 retries)" --> SecRetry[Fixer Constraint Rewrite]
        SecRetry --> Reviewer
        
        Reviewer -- "Security Blocked (3 fails)" --> SecBlock[Security Blocked Escalation]
        Reviewer -- "Reviewed" --> Persist[Persist Fix to DB]
        
        Persist --> AutoMerge{Auto-Approve Gate}
        AutoMerge -- "Pass (Conf>=0.88, Low Risk, Approved)" --> AutoPR[Auto-Approved GitHub PR]
        AutoMerge -- "Requires Human Review" --> ReviewPR[Reviewed GitHub PR / Slack Queue]
        
        AutoPR --> Slack[Slack Notification]
        ReviewPR --> Slack
        SecBlock --> Slack
        EscSlack --> Slack
    end
```

### Component Classification Matrix

| Component | Layer | Nature | Implementation Status | Isolation Guarantee |
|---|---|---|---|---|
| `DebuggerAgent` | LLM Agent | Neural (Temp 0.1) | **IMPLEMENTED** | Structured JSON schema |
| `FixerAgent` | LLM Agent | Neural (Temp 0.2) | **IMPLEMENTED** | Unified diff contract |
| `ReviewerAgent` | LLM Agent | Neural + Static (Temp 0.0) | **IMPLEMENTED** | Security pre-filtering |
| `StrategyEvaluator` | Strategy Subsystem | Heuristic / Empirical | **IMPLEMENTED** | Multi-strategy evaluation & feedback-driven routing |
| `StrategyGenerator` | Strategy Subsystem | Neural LLM Proposal | **IMPLEMENTED** | Dynamic strategy synthesis |
| `StrategyMonitor` | Strategy Subsystem | Statistical (Wilson CI) | **IMPLEMENTED** | Continuous win-rate tracking |
| `Orchestrator` | Deterministic Subsystem | Pipeline Coordinator | **IMPLEMENTED** | Coordinates 12 logical stages with internal validation/retry sub-stages |
| `ErrorNormalizer` | Ingestion Subsystem | Deterministic | **IMPLEMENTED** | SHA-256 fingerprinting |
| `ErrorClassifier` | Ingestion Subsystem | Deterministic / Heuristic | **IMPLEMENTED** | Fixed error taxonomies |
| `ErrorDeduplicator` | Ingestion Subsystem | Deterministic | **IMPLEMENTED** | DB/Redis signature dedup |
| `ASTChunker` | Context Subsystem | Deterministic | **IMPLEMENTED** | Tree-sitter AST parsing |
| `GitAnalyzer` | Context Subsystem | Deterministic | **IMPLEMENTED** | Read-only git blame/log |
| `ContextRetriever` | Context Subsystem | Vector / Semantic | **IMPLEMENTED** | Qdrant cosine similarity |
| `ContextBuilder` | Context Subsystem | Deterministic | **IMPLEMENTED** | Token-budget packing |
| `ValidationEngine` | Validation Subsystem | Deterministic Gate | **IMPLEMENTED** | Enforces all safety gates |
| `SandboxRunner` | Validation Subsystem | Container Sandbox | **IMPLEMENTED** | Docker `network=none`, `cap_drop=ALL` |
| `TestRunner` | Validation Subsystem | File-system Sandbox | **IMPLEMENTED** | Ephemeral tempdir pytest |
| `SecurityAuditor` | Security Subsystem | Deterministic AST/Static | **IMPLEMENTED** | Bandit + Semgrep rules |
| `StaticAnalyzer` | Static Subsystem | Deterministic Linter | **IMPLEMENTED** | Ruff (E9, S) + py_compile |
| `BlastRadiusAnalyzer` | Graph Subsystem | Graph Traversal | **IMPLEMENTED** | Neo4j service dependency graph |
| `PatternMemory` | Storage Subsystem | Deterministic Template | **IMPLEMENTED** | Postgres exact/similar template matching |
| `PostgresClient` | Storage Subsystem | Async RDBMS | **IMPLEMENTED** | TimescaleDB / PostgreSQL 16 |
| `MetricsRegistry` | Telemetry Subsystem | Observability | **IMPLEMENTED** | Prometheus counters & histograms |

---

## 3. Data Contracts & Interfaces

### 3.1. Canonical Patch Representation (`PatchFile` & `Fix`)
```python
class PatchFile(BaseModel):
    file_path: str
    unified_diff: str
    lines_changed: int
    change_description: str

class Fix(BaseModel):
    error_id: str
    patches: list[PatchFile]
    total_files_changed: int
    total_lines_changed: int
    fix_explanation: str
    suggested_tests: list[str] = Field(default_factory=list)
    confidence_retained: float
    regression_risk: Literal["low", "medium", "high"]
    strategy: str
    llm_provider: str
```

### 3.2. Structured Pipeline Run Telemetry (`PipelineResult`)
```python
class PipelineResult(BaseModel):
    error_id: str
    status: str                         # "fixed" | "escalated" | "security_blocked" | "template_hit"
    stage_reached: str                  # "ingested" | "analyzing" | "fixing" | "validating" | "fixed" | "escalated"
    stages_completed: list[str]
    root_cause: RootCauseResult | None
    fix: Fix | None
    validation: ValidationReport | None
    review: ReviewResult | None
    fix_id: str | None
    pr_url: str | None
    slack_sent: bool
    blast_risk: str | None
    blast_downstream_count: int
    security_findings: list[str]
    sandbox_iterations: int = 0
    security_retries: int = 0
    escalation_trigger: str | None     # "confidence_gate" | "critical_blast_radius" | "security_blocked" | "sandbox_failure" | "strategy_escalation"
```

---

## 4. Autonomy & Escalation Gate Logic

DARA enforces a strict multi-layer autonomy filter:

1. **Confidence Gate (< 0.35)**:
   If `root_cause.confidence < 0.35` or `suggested_strategy == "human_escalation"`, the pipeline immediately halts, emits an alert to Slack, records `escalation_trigger="confidence_gate"` (or `"strategy_escalation"`), and returns `status="escalated"`.

2. **Critical Blast Radius Gate**:
   If Neo4j graph traversal discovers that a modified function or schema impacts critical downstream services or shared API contracts with high risk, auto-merge is prohibited, `escalation_trigger="critical_blast_radius"` is flagged, and a high-priority Slack notification is emitted.

3. **Validation & Sandbox Gate**:
   Every candidate patch is verified with Ruff static analysis and applied inside an isolated container or tempdir for pytest execution. If tests fail, an internal self-healing loop runs up to 3 iterations (`MAX_ITERATIONS = 3`), where `_analyze_failure` invokes `DebuggerAgent` to analyze the failure log followed by `FixerAgent` to regenerate the patch. If failures persist after 3 iterations, `escalation_trigger="sandbox_failure"` is marked and PR creation is blocked.

4. **Security Gate (Bandit / Semgrep)**:
   If any HIGH severity security issue (SQL injection, unsafe subprocess execution, command injection, path traversal) is detected, the patch is rejected. The FixerAgent is prompted with specific security violation feedback for an initial review + up to two regeneration retries (maximum three review attempts). If unresolved after `MAX_SECURITY_RETRIES = 2`, `escalation_trigger="security_blocked"` is committed and the error is escalated to Slack.

5. **Auto-Merge Decision (Threshold = 0.88 Baseline)**:
   Auto-merge is allowed ONLY if:
   - Reviewer recommendation is `approve`
   - Retained confidence $\ge 0.88$
   - Regression risk is `low`
   - Validation passed with 0 blocking issues (`validation.passed == True`)
   - Sandbox tests passed completely (`validation.sandbox_passed == True`)

---

## 5. Architectural Freeze Declaration

All core pipeline stages, data contracts, and safety gates described above are **FROZEN** as of `DARA-v2-FROZEN`.
No breaking interface changes or ad-hoc additions are permitted without formal RFC review.
