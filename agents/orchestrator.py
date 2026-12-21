"""
agents/orchestrator.py
=======================
Single-entry-point coordinator for the full DARA debug pipeline.

Pipeline stages:
  1.  Load error from DB
  2.  Check pattern library (fast path)
  3.  Build context bundle
  4.  DebuggerAgent → RootCauseResult
  5.  Gate: confidence check + strategy check
  6.  FixerAgent → Fix (unified diff patches)
  7.  ValidationEngine → SandboxRunner (Docker / file-system fallback)
        └─ Internal loop: DebuggerAgent → FixerAgent on failure (≤3 iter)
  7b. Static analysis (Ruff S*/E9* codes)
  8.  ReviewerAgent
        └─ SecurityAuditor pre-check (Bandit + Semgrep on diff)
             HIGH severity → reject + FixerAgent security-retry (≤2 retries)
  9.  Persist fix to DB
  10. Gate: auto-approve if eligible
  11. Slack notification
  12. GitHub PR creation

Decisions:
  ~ Sandbox runs BEFORE ReviewerAgent (reviewer sees real test results)
  ~ Security rejection triggers FixerAgent rewrite (max MAX_SECURITY_RETRIES)
  ~ After all retries exhausted, fix is escalated to Slack as "security_blocked"
  ~ Auto-approve only if: rec=approve AND confidence≥threshold AND risk=low
                          AND sandbox passed AND static passed
  ~ All stages are try/excepted — partial results returned on failure
  ~ Redis tracks pipeline progress for real-time status
"""

from __future__ import annotations

import inspect
import logging
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from agents.debugger import DebuggerAgent
from agents.fixer import FixerAgent
from agents.memory import PatternMemory
from agents.reviewer import ReviewerAgent
from api.models.agent_schemas import Fix, ReviewResult, RootCauseResult
from config.settings import get_settings
from context.builder import ContextBuilder
from context.retriever import ContextRetriever
from graph.blast_radius import BlastRadiusAnalyzer
from monitoring import metrics
from output.github_pr import GitHubPRCreator
from output.slack_notifier import SlackNotifier
from patch.workspace_manager import RepoWorkspaceManager
from storage.neo4j_client import get_neo4j
from storage.postgres import PostgresClient
from storage.qdrant_client import get_qdrant
from storage.redis_client import RedisClient
from validation.engine import ValidationEngine, ValidationReport
from validation.security_auditor import SecurityAuditResult

logger = logging.getLogger(__name__)

MAX_SECURITY_RETRIES = 2  # max FixerAgent reruns on security rejection
_UNSET = object()


@dataclass
class PipelineResult:
    error_id: str
    status: str
    root_cause: RootCauseResult | None = None
    fix: Fix | None = None
    validation: ValidationReport | None = None
    review: ReviewResult | None = None
    fix_id: str | None = None
    pr_url: str | None = None
    slack_sent: bool = False
    stage_reached: str = "start"
    failure_reason: str | None = None
    # New fields
    sandbox_iterations: int = 0
    security_retries: int = 0
    security_findings: list[str] = field(default_factory=list)
    blast_risk: str = "low"
    blast_downstream_count: int = 0
    escalation_trigger: str | None = None
    stages_completed: list[str] = field(default_factory=list)
    verification_summary: dict[str, Any] | None = None


class Orchestrator:
    def __init__(
        self,
        postgres: PostgresClient,
        redis: RedisClient | None,
        llm_router,
        repo_path: str = ".",
        *,
        qdrant: Any = _UNSET,
        neo4j: Any = _UNSET,
        slack: Any = _UNSET,
        github: Any = _UNSET,
        memory: Any = _UNSET,
        enable_semantic_retrieval: bool | None = None,
        enable_pattern_memory: bool | None = None,
        max_sandbox_iterations: int | None = None,
    ) -> None:
        self._pg = postgres
        self._redis = redis
        self._llm = llm_router
        self._settings = get_settings()
        self._max_sandbox_iterations = max_sandbox_iterations
        self._enable_pattern_memory = (
            self._settings.enable_pattern_memory
            if enable_pattern_memory is None
            else bool(enable_pattern_memory)
        )
        qdrant_client = get_qdrant() if qdrant is _UNSET else qdrant
        neo4j_client = get_neo4j() if neo4j is _UNSET else neo4j
        retriever = ContextRetriever(qdrant=qdrant_client, llm_router=llm_router)
        try:
            self._builder = ContextBuilder(
                retriever=retriever,
                repo_path=repo_path,
                enable_semantic_retrieval=enable_semantic_retrieval,
            )
        except TypeError:
            self._builder = ContextBuilder(retriever=retriever, repo_path=repo_path)
        self._debugger = DebuggerAgent(llm_router=llm_router)
        self._fixer = FixerAgent(llm_router=llm_router, repo_path=repo_path)
        self._reviewer = ReviewerAgent(llm_router=llm_router)
        self._memory = PatternMemory() if memory is _UNSET else memory
        self._validator = ValidationEngine(repo_path=repo_path)
        self._blast = BlastRadiusAnalyzer(neo4j=neo4j_client, repo_path=repo_path)
        self._slack = SlackNotifier() if slack is _UNSET else slack
        self._github = GitHubPRCreator() if github is _UNSET else github
        self._workspace_mgr = RepoWorkspaceManager(
            fallback_local_repo=repo_path if repo_path else "."
        )
        self._repo_path = repo_path

        # Wire sandbox iteration agents into ValidationEngine
        self._validator.wire_agents(
            debugger=self._debugger,
            fixer=self._fixer,
        )

    # ──────────────────────────────────────────────────────────────────────────
    # Public entry point
    # ──────────────────────────────────────────────────────────────────────────

    @staticmethod
    def _total_pipeline_cost_usd() -> float:
        try:
            return sum(
                float(sample.value)
                for mf in metrics.pipeline_cost_usd_total.collect()
                for sample in mf.samples
                if sample.name == "dara_pipeline_cost_usd_total"
            )
        except Exception:
            return 0.0

    async def run(self, error_id: str) -> PipelineResult:
        result = PipelineResult(error_id=error_id, status="started")
        _t0 = time.perf_counter()
        self._run_t0 = _t0
        self._run_cost_start = self._total_pipeline_cost_usd()
        metrics.active_pipelines.inc()
        try:
            r = await self._run_pipeline(result)
            metrics.pipelines_total.labels(status=r.status).inc()
            metrics.pipeline_duration.observe(time.perf_counter() - _t0)
            await self._persist_run_metrics(r)
            return r
        except Exception as e:
            logger.error("Orchestrator fatal error for %s: %s", error_id, e, exc_info=True)
            result.status = "failed"
            result.failure_reason = str(e)
            try:
                await self._pg.update_error_status(error_id, "failed")
            except Exception:
                pass
            await self._set_state(error_id, "failed")
            metrics.pipelines_total.labels(status="failed").inc()
            metrics.pipeline_duration.observe(time.perf_counter() - _t0)
            await self._persist_run_metrics(result)
            return result
        finally:
            metrics.active_pipelines.dec()

    async def _persist_run_metrics(self, result: PipelineResult) -> None:
        try:
            await self._pg.record_pipeline_run_completion(
                error_id=result.error_id,
                status=result.status,
                stage_reached=result.stage_reached,
                stages_completed=result.stages_completed,
                sandbox_iterations=result.sandbox_iterations,
                security_retries=result.security_retries,
                escalation_trigger=result.escalation_trigger,
                error_message=result.failure_reason,
            )
        except Exception as err:
            logger.warning(
                "Failed to persist pipeline run metrics for %s: %s", result.error_id, err
            )

    # ──────────────────────────────────────────────────────────────────────────
    # Core pipeline
    # ──────────────────────────────────────────────────────────────────────────

    async def _run_pipeline(self, result: PipelineResult) -> PipelineResult:
        error_id = result.error_id

        # ── Stage 1: Load error ────────────────────────────────────────────
        error_row = await self._pg.get_error(error_id)
        if not error_row:
            result.status = "error_not_found"
            return result
        raw_payload = getattr(error_row, "raw_payload", None)
        repro_from_payload = (
            raw_payload.get("repro_test_code") if isinstance(raw_payload, dict) else None
        )
        error = {
            "id": str(error_row.id),
            "error_class": error_row.error_class,
            "message": error_row.message,
            "stack_trace": error_row.stack_trace,
            "file_path": error_row.file_path,
            "line_number": error_row.line_number,
            "service": error_row.service,
            "severity": error_row.severity,
            "commit_sha": error_row.commit_sha,
            "branch": error_row.branch,
            "trace_id": error_row.trace_id,
            "repro_test_code": repro_from_payload,
        }
        result.stage_reached = "loaded"
        result.stages_completed.append("loaded")
        await self._pg.update_error_status(error_id, "analyzing")
        await self._set_state(error_id, "analyzing")

        # Resolve per-service RepoPolicy (default: draft_only)
        policy: dict | None = None
        get_policy_fn = getattr(self._pg, "get_repo_policy", None)
        if callable(get_policy_fn):
            try:
                maybe_policy = await get_policy_fn(error.get("service") or "")
                if isinstance(maybe_policy, dict):
                    policy = maybe_policy
            except Exception as exc:
                logger.debug("RepoPolicy lookup failed (using draft_only default): %s", exc)
        repair_mode = (policy or {}).get("repair_mode", "draft_only")

        # ── Stage 2: Pattern library fast path ────────────────────────────
        enable_mem = getattr(self, "_enable_pattern_memory", self._settings.enable_pattern_memory)
        if enable_mem and getattr(self, "_memory", None) is not None:
            template = await self._memory.find_template(error)
            if template and template.get("success_rate", 0) >= 0.85:
                logger.info("Orchestrator: template hit for %s", error_id)
                result.stages_completed.append("template_hit")
                await self._pg.update_error_status(error_id, "fixed")
                await self._memory.record_success(
                    error=error,
                    fix=None,
                    root_cause=None,
                    outcome="template_hit",
                    fix_id=template.get("template_id", ""),
                )
                result.status = "template_hit"
                result.stage_reached = "template"
                return result

        # Checkout isolated worktree when a service repo mirror is available or explicitly enabled
        workspace_mgr = getattr(self, "_workspace_mgr", None)
        orig_repo_path = getattr(self, "_repo_path", ".")
        svc_name = error.get("service") or ""
        explicit_repo = (policy or {}).get("repo_full_name") or (
            self._settings.known_repos_map.get(svc_name)
            if isinstance(getattr(self._settings, "known_repos_map", None), dict)
            else None
        )
        has_mirror = False
        if explicit_repo and workspace_mgr is not None:
            try:
                has_mirror = (workspace_mgr._mirror_path(explicit_repo) / "HEAD").exists()
            except Exception:
                has_mirror = False

        default_resolved = Path(".").resolve()
        is_default_repo = workspace_mgr is not None and workspace_mgr._fallback_local in (
            None,
            Path("."),
            default_resolved,
        )
        if (
            workspace_mgr is not None
            and explicit_repo
            and (has_mirror or policy is not None)
            and is_default_repo
        ):
            maybe_tok = (
                self._github._get_token()
                if hasattr(getattr(self, "_github", None), "_get_token")
                else None
            )
            raw_tok = await maybe_tok if inspect.isawaitable(maybe_tok) else maybe_tok
            token = raw_tok.strip() if isinstance(raw_tok, str) and raw_tok.strip() else None
            # Only attempt remote bare clone when a mirror already exists or a token is present
            if has_mirror or token:
                try:
                    workspace_mgr._fallback_local = None
                    with workspace_mgr.checkout_worktree(
                        repo_full_name=explicit_repo,
                        commit_sha=error.get("commit_sha"),
                        default_branch=(policy or {}).get("default_branch", "main"),
                        token=token,
                    ) as wt_dir:
                        self._set_active_repo_path(str(wt_dir))
                        return await self._run_post_template_stages(
                            result=result,
                            error=error,
                            error_id=error_id,
                            policy=policy,
                            repair_mode=repair_mode,
                        )
                except Exception as wt_err:
                    logger.warning(
                        "Worktree checkout failed for %s (%s); falling back to %s",
                        explicit_repo,
                        wt_err,
                        orig_repo_path,
                    )
                finally:
                    workspace_mgr._fallback_local = (
                        Path(orig_repo_path).resolve() if orig_repo_path else None
                    )
                    self._set_active_repo_path(orig_repo_path)

        return await self._run_post_template_stages(
            result=result,
            error=error,
            error_id=error_id,
            policy=policy,
            repair_mode=repair_mode,
        )

    def _set_active_repo_path(self, repo_path: str) -> None:
        """Update active repository path across context, blast-radius, and sandbox helpers."""
        from context.git_analyzer import GitAnalyzer

        self._repo_path = repo_path
        if hasattr(self._builder, "_repo_path"):
            self._builder._repo_path = (
                Path(repo_path).resolve()
                if isinstance(getattr(self._builder, "_repo_path", None), Path)
                else repo_path
            )
        if hasattr(self._builder, "_git") and isinstance(
            getattr(self._builder, "_git", None), GitAnalyzer
        ):
            self._builder._git = GitAnalyzer(repo_path)
        if hasattr(self._fixer, "_repo_path"):
            self._fixer._repo_path = Path(repo_path).resolve()
        sandbox = getattr(self._validator, "_sandbox", None)
        if sandbox is not None:
            if hasattr(sandbox, "repo_path"):
                sandbox.repo_path = Path(repo_path).resolve()
            if hasattr(sandbox, "_repo_path"):
                sandbox._repo_path = repo_path
            if hasattr(sandbox, "_runner") and hasattr(sandbox._runner, "_repo_path"):
                sandbox._runner._repo_path = repo_path
        if hasattr(self._blast, "_repo_path"):
            self._blast._repo_path = Path(repo_path)

    async def _run_post_template_stages(
        self,
        *,
        result: PipelineResult,
        error: dict,
        error_id: str,
        policy: dict | None,
        repair_mode: str,
    ) -> PipelineResult:

        stage_durations: dict[str, int] = {}

        # ── Stage 3: Build context ─────────────────────────────────────────
        _st = time.perf_counter()
        bundle = await self._builder.build(error)
        stage_durations["context_ms"] = int((time.perf_counter() - _st) * 1000)
        result.stage_reached = "analyzing"
        result.stages_completed.append("context")
        await self._set_state(error_id, "analyzing")
        logger.info("Context: %s", bundle.summary())

        # ── Stage 4: DebuggerAgent ─────────────────────────────────────────
        _st = time.perf_counter()
        root_cause = await self._debugger.analyze(bundle, error)
        stage_durations["debug_ms"] = int((time.perf_counter() - _st) * 1000)
        result.root_cause = root_cause
        result.stage_reached = "analyzing"
        result.stages_completed.append("debugging")
        await self._set_state(error_id, "analyzing")
        logger.info(
            "Root cause: confidence=%.2f strategy=%s",
            root_cause.confidence,
            root_cause.suggested_strategy,
        )

        # ── Stage 5: Escalation gate ───────────────────────────────────────
        if root_cause.suggested_strategy == "human_escalation" or root_cause.confidence < 0.35:
            if root_cause.confidence < 0.35:
                result.escalation_trigger = "confidence_gate"
            else:
                result.escalation_trigger = "strategy_escalation"
            result.stages_completed.append("escalated")
            await self._pg.update_error_status(error_id, "escalated")
            if getattr(self, "_slack", None) is not None:
                await self._slack.notify_escalation(
                    error_id=error_id,
                    error_class=error["error_class"],
                    service=error.get("service"),
                    reason=root_cause.root_cause[:300],
                )
            result.status = "escalated"
            result.stage_reached = "escalated"
            return result

        # ── Stage 6: FixerAgent ────────────────────────────────────────────────
        _st = time.perf_counter()
        fix = await self._fixer.generate(root_cause, bundle, error)
        stage_durations["fix_ms"] = int((time.perf_counter() - _st) * 1000)
        result.fix = fix
        result.stage_reached = "fixing"
        result.stages_completed.append("fixing")
        await self._set_state(error_id, "fixing")
        metrics.fixes_generated.labels(strategy=fix.strategy or "unknown").inc()

        # ── Stage 6b: Blast Radius Analysis ───────────────────────────────────
        _st = time.perf_counter()
        blast_report = await self._blast.analyze(fix, service_name=error.get("service", ""))
        stage_durations["blast_ms"] = int((time.perf_counter() - _st) * 1000)
        bundle.blast_radius = blast_report
        result.blast_risk = blast_report.risk_level
        result.blast_downstream_count = blast_report.downstream_count
        logger.info("BlastRadius: %s", blast_report.summary())

        # Critical blast radius or shared API contract change: escalate & prohibit auto-merge
        contracts = getattr(blast_report, "shared_api_contracts", None)
        blast_contract_changed = isinstance(contracts, (list, tuple, set)) and len(contracts) > 0
        blast_gated = blast_report.risk_level == "critical" or blast_contract_changed
        if blast_gated:
            blast_reason = (
                "critical_blast_radius"
                if blast_report.risk_level == "critical"
                else "shared_api_contract"
            )
            result.escalation_trigger = blast_reason
            metrics.blast_radius_escalations_total.labels(
                risk_level=blast_report.risk_level,
                reason=blast_reason,
            ).inc()
            logger.warning(
                "Orchestrator: %s blast gate triggered (risk=%s, contracts=%d) for error=%s",
                blast_reason,
                blast_report.risk_level,
                len(blast_report.shared_api_contracts),
                error_id,
            )
            if getattr(self, "_slack", None) is not None:
                await self._slack.notify_escalation(
                    error_id=error_id,
                    error_class=error["error_class"],
                    service=error.get("service"),
                    reason=(
                        f"Blast radius gate ({blast_reason}): {blast_report.warning_message}. "
                        f"Downstream: {blast_report.downstream_count} services, "
                        f"API contracts: {blast_report.shared_api_contracts[:3]}"
                    ),
                )
            # Still generate a fix and review — but force approve_with_comments
            # so it goes to human review rather than auto-approve

        # ── Stage 7: Sandbox validation ────────────────────────────────────
        tmp_fix_id = f"{error_id[:8]}-prelim"
        repro_snippets = [
            t
            for t in (getattr(fix, "suggested_tests", None) or [])
            if isinstance(t, str) and ("def test_" in t or "test(" in t or "func Test" in t)
        ]
        repro_test_code = (
            "\n\n".join(repro_snippets) if repro_snippets else error.get("repro_test_code")
        )
        repo_language = (policy or {}).get("language", "python")
        repo_test_cmd = (policy or {}).get("test_command")
        _st = time.perf_counter()
        validation = await self._validator.validate(
            fix=fix,
            fix_id=tmp_fix_id,
            bundle=bundle,
            error=error,
            repro_test_code=repro_test_code,
            language=repo_language,
            test_command=repo_test_cmd,
            max_iterations=getattr(self, "_max_sandbox_iterations", None),
        )
        stage_durations["validation_ms"] = int((time.perf_counter() - _st) * 1000)
        result.validation = validation
        result.sandbox_iterations = validation.sandbox_iterations
        result.stage_reached = "validating"
        result.stages_completed.append("validating")
        await self._set_state(error_id, "validating")
        logger.info(
            "Validation: passed=%s sandbox_passed=%s sandbox_iter=%d issues=%d duration=%dms",
            validation.passed,
            validation.sandbox_passed,
            validation.sandbox_iterations,
            len(validation.blocking_issues),
            validation.total_duration_ms,
        )

        # Use refined fix if sandbox iterated to one
        if validation.final_fix is not None and validation.final_fix is not fix:
            logger.info(
                "Orchestrator: using sandbox-refined fix (iteration=%d)",
                validation.sandbox_iterations,
            )
            fix = validation.final_fix
            result.fix = fix

        # ── Stage 8: ReviewerAgent + Security retry loop ───────────────────
        _st = time.perf_counter()
        fix, review, security_retries = await self._review_with_security_retry(
            fix=fix,
            root_cause=root_cause,
            error=error,
            bundle=bundle,
        )
        stage_durations["review_ms"] = int((time.perf_counter() - _st) * 1000)
        result.review = review
        result.security_retries = security_retries
        result.stage_reached = "reviewing"
        result.stages_completed.append("reviewing")
        await self._set_state(error_id, "validating")

        # Collect security findings for PipelineResult
        audit: SecurityAuditResult | None = getattr(review, "security_audit", None)
        if audit:
            result.security_findings = [str(f) for f in audit.findings[:10]]

        # Security permanently blocked?
        if review.overall_recommendation == "reject" and security_retries >= MAX_SECURITY_RETRIES:
            if audit and audit.has_high_severity:
                metrics.fixes_reviewed.labels(recommendation="reject").inc()
                logger.error(
                    "Orchestrator: fix SECURITY BLOCKED after %d retries for error=%s",
                    security_retries,
                    error_id,
                )
                if getattr(self, "_slack", None) is not None:
                    await self._slack.notify_escalation(
                        error_id=error_id,
                        error_class=error["error_class"],
                        service=error.get("service"),
                        reason=f"Security audit blocked fix after {security_retries} retries: "
                        f"{review.rejection_reason}",
                    )
                result.status = "security_blocked"
                result.stage_reached = "security_blocked"
                result.escalation_trigger = "security_blocked"
                await self._pg.update_error_status(error_id, "escalated")
                return result

        # Gate: block if validation failed
        if not validation.passed:
            if self._settings.enable_reviewer_gate:
                review.overall_recommendation = "reject"
            if not result.escalation_trigger:
                result.escalation_trigger = "sandbox_failure"
            if not review.rejection_reason:
                review.rejection_reason = (
                    f"Validation failed: {', '.join(validation.blocking_issues[:2])}"
                )
        elif review.overall_recommendation == "reject" and not result.escalation_trigger:
            result.escalation_trigger = "review_rejected"

        # Gate: critical blast radius or shared API contract modification prohibits auto-approve
        if blast_gated and review.overall_recommendation == "approve":
            review.overall_recommendation = "approve_with_comments"

        logger.info(
            "Review: score=%.2f rec=%s security_retries=%d",
            review.quality_score,
            review.overall_recommendation,
            security_retries,
        )
        metrics.fixes_reviewed.labels(recommendation=review.overall_recommendation).inc()

        # ── Stage 9: Persist fix ───────────────────────────────────────────
        fix_id = await self._pg.save_fix(
            {
                "error_id": error_id,
                "patch_content": "\n\n---\n\n".join(p.unified_diff for p in fix.patches),
                "files_changed": [p.file_path for p in fix.patches],
                "lines_changed": fix.total_lines_changed,
                "confidence": fix.confidence_retained,
                "strategy": fix.strategy,
                "fix_explanation": fix.fix_explanation,
            }
        )
        result.fix_id = fix_id
        result.stages_completed.append("persisted")

        # ── Stage 10: Policy & Auto-approve gate ───────────────────────────
        min_conf = float(
            (policy or {}).get(
                "auto_merge_min_confidence", self._settings.auto_merge_confidence_threshold
            )
        )
        require_repro = bool((policy or {}).get("require_repro_test", False))
        repro_ok = (not require_repro) or bool(getattr(validation, "repro_verified", False))

        auto_approve = (
            repair_mode == "auto_merge"
            and not blast_gated
            and result.escalation_trigger is None
            and review.overall_recommendation == "approve"
            and fix.confidence_retained >= min_conf
            and fix.regression_risk == "low"
            and validation.passed
            and validation.sandbox_passed
            and repro_ok
        )

        raw_test_dict = (
            validation.test_results.as_dict()
            if hasattr(validation.test_results, "as_dict")
            else (validation.as_dict().get("tests", {}) if hasattr(validation, "as_dict") else {})
        )
        test_dict = dict(raw_test_dict) if isinstance(raw_test_dict, dict) else {}
        stage_durations["total_ms"] = int(
            max(0.0, (time.perf_counter() - getattr(self, "_run_t0", time.perf_counter())) * 1000)
        )
        test_dict["sandbox"] = {
            "passed": bool(getattr(validation, "sandbox_passed", False)),
            "iterations": int(getattr(validation, "sandbox_iterations", 0) or 0),
            "used_docker": bool(getattr(validation, "sandbox_used_docker", False)),
            "repro_verified": bool(getattr(validation, "repro_verified", False)),
            "failure_log": (getattr(validation, "sandbox_failure_log", "") or "")[:500],
        }
        test_dict["stage_durations"] = stage_durations
        sa_obj = getattr(validation, "static_analysis", None)
        sa_findings = list(getattr(sa_obj, "findings", []) or []) if sa_obj else []
        spec_guard_findings = [
            f for f in sa_findings if str(f.get("code", "")).startswith(("SPEC", "S", "E9"))
        ][:10]
        semgrep_dict = {
            "findings": result.security_findings,
            "guard_findings": spec_guard_findings,
            "security_retries": security_retries,
        }
        try:
            await self._pg.update_fix_validation(
                fix_id,
                validation.passed,
                test_dict,
                semgrep_dict,
                None,
            )
        except Exception as val_err:
            logger.warning("update_fix_validation failed (non-fatal): %s", val_err)

        pr_created = False
        repo_full_name = self._resolve_github_repo(error.get("service", ""), policy=policy)
        from validation.sandbox_runner import normalize_language

        resolved_lang = normalize_language(repo_language)
        if resolved_lang in ("node", "typescript"):
            sandbox_image = getattr(self._settings, "sandbox_node_image", "node:20-alpine")
        elif resolved_lang == "go":
            sandbox_image = getattr(self._settings, "sandbox_go_image", "golang:1.22-alpine")
        else:
            sandbox_image = getattr(self._settings, "sandbox_image", "dara-sandbox:latest")

        test_lock_status = (
            "verified"
            if getattr(self._settings, "enable_immutable_test_lock", True)
            else "disabled"
        )
        duration_s = round(
            max(0.0, time.perf_counter() - getattr(self, "_run_t0", time.perf_counter())), 2
        )
        cost_usd = round(
            max(0.0, self._total_pipeline_cost_usd() - getattr(self, "_run_cost_start", 0.0)), 6
        )
        attach_repro = bool((policy or {}).get("attach_repro_test", True))

        verification_summary = {
            "commit_sha": error.get("commit_sha") or "",
            "language": resolved_lang,
            "sandbox_image": sandbox_image,
            "test_lock": test_lock_status,
            "used_docker": getattr(validation, "sandbox_used_docker", False),
            "repro_verified": getattr(validation, "repro_verified", False),
            "tests_passed": getattr(validation.test_results, "tests_passed", 0)
            if validation.test_results
            else 0,
            "test_count": getattr(validation.test_results, "test_count", 0)
            if validation.test_results
            else 0,
            "blast_risk": result.blast_risk,
            "llm_provider": getattr(fix, "llm_provider", "unknown"),
            "duration_s": duration_s,
            "cost_usd": cost_usd,
            "stage_durations": stage_durations,
            "sandbox_iterations": int(getattr(validation, "sandbox_iterations", 0) or 0),
            "guard_findings": spec_guard_findings,
        }

        result.verification_summary = verification_summary

        if auto_approve:
            await self._pg.update_fix_outcome(
                fix_id,
                "auto_merged",
                "Auto-merged: policy enabled, confidence/repro/sandbox/security gates passed",
            )
            if (
                getattr(self, "_enable_pattern_memory", self._settings.enable_pattern_memory)
                and getattr(self, "_memory", None) is not None
            ):
                await self._memory.record_success(error, fix, root_cause, "accepted")
            await self._pg.update_error_status(error_id, "fixed")
            result.status = "fixed"
            result.stage_reached = "fixed"
            result.stages_completed.append("auto_merged")
            logger.info("Orchestrator: AUTO-APPROVED fix=%s for error=%s", fix_id, error_id)

            if getattr(self, "_github", None) is not None:
                try:
                    pr_info = await self._github.create_pr(
                        repo_full_name=repo_full_name,
                        fix_id=fix_id,
                        error_class=error["error_class"],
                        patches=[
                            {"file_path": p.file_path, "unified_diff": p.unified_diff}
                            for p in fix.patches
                        ],
                        fix_explanation=f"[AUTO-APPROVED] {fix.fix_explanation}",
                        draft=False,
                        verification_summary=verification_summary,
                        repro_test_code=repro_test_code,
                        attach_repro_test=attach_repro,
                    )
                    pr_created = True
                    if pr_info:
                        result.pr_url = pr_info.get("pr_url")
                        await self._pg.update_fix_outcome(
                            fix_id,
                            "auto_merged",
                            pr_url=pr_info.get("pr_url"),
                            pr_number=pr_info.get("pr_number"),
                        )
                except Exception as pr_err:
                    logger.warning("Auto-approve PR creation failed (non-blocking): %s", pr_err)
        elif review.overall_recommendation == "reject" or not validation.passed:
            await self._pg.update_fix_outcome(
                fix_id,
                "rejected",
                review.rejection_reason or "Validation or review rejected",
            )
            await self._pg.update_error_status(error_id, "escalated")
            result.status = "escalated"
            result.stage_reached = "escalated"
            result.stages_completed.append("escalated")
        else:
            await self._pg.update_error_status(error_id, "fixed")
            result.status = "fixed"
            result.stage_reached = "fixed"
            result.stages_completed.append("awaiting_hitl")

        # ── Stage 11: Slack notification ───────────────────────────────────
        slack_sent = False
        if getattr(self, "_slack", None) is not None:
            slack_sent = await self._slack.notify_fix_ready(
                error_id=error_id,
                fix_id=fix_id,
                error_class=error["error_class"],
                message=error["message"],
                service=error.get("service"),
                confidence=fix.confidence_retained,
                recommendation=review.overall_recommendation,
                quality_score=review.quality_score,
                files_changed=[p.file_path for p in fix.patches],
            )
        result.slack_sent = slack_sent

        # ── Stage 12: GitHub Draft/Review PR (only if not already created in Stage 10) ─
        pr_repro_ok = (not require_repro and not repro_test_code) or bool(
            getattr(validation, "repro_verified", False)
        )
        should_create_pr = (
            getattr(self, "_github", None) is not None
            and not pr_created
            and bool(validation.passed)
            and pr_repro_ok
            and (
                (review.overall_recommendation in ("approve", "approve_with_comments"))
                if self._settings.enable_reviewer_gate
                else True
            )
        )
        if should_create_pr:
            try:
                pr_info = await self._github.create_pr(
                    repo_full_name=repo_full_name,
                    fix_id=fix_id,
                    error_class=error["error_class"],
                    patches=[
                        {"file_path": p.file_path, "unified_diff": p.unified_diff}
                        for p in fix.patches
                    ],
                    fix_explanation=fix.fix_explanation,
                    draft=(repair_mode == "draft_only"),
                    verification_summary=verification_summary,
                    repro_test_code=repro_test_code,
                    attach_repro_test=attach_repro,
                )
                if pr_info:
                    result.pr_url = pr_info.get("pr_url")
                    await self._pg.update_fix_outcome(
                        fix_id,
                        "pending",
                        pr_url=pr_info.get("pr_url"),
                        pr_number=pr_info.get("pr_number"),
                    )
            except Exception as pr_err:
                logger.warning("GitHub Draft PR creation failed (non-blocking): %s", pr_err)

        return result

    # ──────────────────────────────────────────────────────────────────────────
    # Security retry loop
    # ──────────────────────────────────────────────────────────────────────────

    async def _review_with_security_retry(
        self,
        fix: Fix,
        root_cause: RootCauseResult,
        error: dict,
        bundle,
    ) -> tuple[Fix, ReviewResult, int]:
        """
        Run ReviewerAgent. On security rejection, regenerate the fix with
        security constraints injected into the prompt (up to MAX_SECURITY_RETRIES).

        Returns (final_fix, final_review, retry_count).
        """
        current_fix = fix
        for attempt in range(MAX_SECURITY_RETRIES + 1):
            review = await self._reviewer.review(current_fix, root_cause, error)
            audit: SecurityAuditResult | None = getattr(review, "security_audit", None)

            if review.overall_recommendation != "reject":
                return current_fix, review, attempt

            if not (audit and audit.has_high_severity):
                # Non-security rejection — don't retry
                return current_fix, review, attempt

            if attempt == MAX_SECURITY_RETRIES:
                logger.warning(
                    "Orchestrator: security retry limit (%d) reached for error=%s",
                    MAX_SECURITY_RETRIES,
                    error.get("id", "?"),
                )
                return current_fix, review, attempt

            logger.info(
                "Orchestrator: security retry %d/%d — regenerating fix with constraints",
                attempt + 1,
                MAX_SECURITY_RETRIES,
            )
            constrained_error = self._inject_security_constraints(error, audit)
            try:
                current_fix = await self._fixer.generate(root_cause, bundle, constrained_error)
            except Exception as exc:
                logger.error("Orchestrator: security retry fixer failed: %s", exc, exc_info=True)
                return current_fix, review, attempt + 1

        return current_fix, review, MAX_SECURITY_RETRIES

    @staticmethod
    def _inject_security_constraints(error: dict, audit: SecurityAuditResult) -> dict:
        """
        Augment the error dict so the FixerAgent prompt includes security constraints.
        The FixerAgent uses error['message'] in its prompt template.
        """
        constraints = "\n".join(
            f"  - MUST NOT use {f.rule_id} ({f.message})" for f in audit.high_findings[:5]
        )
        augmented = dict(error)
        augmented["security_constraints"] = (
            "[SECURITY REWRITE REQUIRED]\n"
            "The previous fix was rejected due to HIGH severity security findings.\n"
            f"You MUST avoid these patterns in the new fix:\n{constraints}"
        )
        return augmented

    def _resolve_github_repo(self, service_name: str, policy: dict | None = None) -> str:
        """
        SEV-6: Validate service name against an allowlist before using it
        to construct a GitHub repo path.
        """
        if policy and policy.get("repo_full_name"):
            return str(policy["repo_full_name"]).strip()

        import re

        raw_known = getattr(self._settings, "known_repos_map", None)
        known_val = (
            raw_known
            if isinstance(raw_known, dict)
            else getattr(self._settings, "known_github_repos", None)
        )
        known: dict[str, str] = known_val if isinstance(known_val, dict) else {}
        if service_name in known:
            return known[service_name]

        github_org = getattr(self._settings, "github_org", "") or "your-org"
        safe_name = re.sub(r"[^a-zA-Z0-9_\-]", "", service_name)[:64]
        if not safe_name:
            logger.warning(
                "Orchestrator: empty/invalid service name '%s' — using fallback repo",
                service_name,
            )
            return f"{github_org}/unknown-service"
        return f"{github_org}/{safe_name}"

    async def _set_state(self, error_id: str, state: str) -> None:
        if getattr(self, "_redis", None) is None:
            return
        try:
            await self._redis.set_pipeline_state(error_id, "status", state)
            await self._redis.publish(
                "dara:events",
                {"type": "pipeline.stage", "error_id": error_id, "stage": state},
            )
        except Exception:
            pass
