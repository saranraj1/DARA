"""
DARA Lite CLI (`dara doctor` & `dara verify`)
==========================================
Single-command, DB-free runner for DARA's full verification loop:
ContextBuilder (local AST/git) -> DebuggerAgent -> FixerAgent -> ValidationEngine
(fail-closed Docker Sandbox + Immutable Test Lock + StaticAnalyzer) ->
ReviewerAgent (Bandit + Semgrep) -> Verification Dossier & Scorecard.

Requires zero external DB containers (Postgres, Redis, Qdrant, Neo4j, MinIO).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from agents.orchestrator import Orchestrator, PipelineResult
from config.llm_router import LLMRouter
from config.settings import get_settings
from monitoring import metrics
from output.github_pr import _compute_diff_sha256, build_verification_dossier
from validation.sandbox_runner import normalize_language

_SANDBOX_IMAGE_DEFAULTS = {
    "python": ("sandbox_image", "dara-sandbox:latest"),
    "node": ("sandbox_node_image", "node:20-alpine"),
    "typescript": ("sandbox_node_image", "node:20-alpine"),
    "go": ("sandbox_go_image", "dara-sandbox-golang:latest"),
}


def _get_peak_rss_mib() -> float:
    """Return current/peak process resident set size in MiB across Windows & POSIX."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class _ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(counters)
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            handle = kernel32.GetCurrentProcess()
            get_mem = getattr(kernel32, "K32GetProcessMemoryInfo", None)
            if get_mem is None:
                psapi = ctypes.WinDLL("psapi", use_last_error=True)
                get_mem = psapi.GetProcessMemoryInfo
            get_mem.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(_ProcessMemoryCounters),
                wintypes.DWORD,
            ]
            get_mem.restype = wintypes.BOOL
            if get_mem(handle, ctypes.byref(counters), counters.cb):
                return round(counters.PeakWorkingSetSize / (1024 * 1024), 2)
        else:
            import resource

            ru = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            # macOS reports bytes, Linux reports KiB
            divisor = (1024 * 1024) if sys.platform == "darwin" else 1024
            return round(ru / divisor, 2)
    except Exception:
        pass
    return 0.0


def _get_system_ram_gib() -> float | None:
    """Return total host RAM in GiB when detectable."""
    try:
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            class _MemStatusEx(ctypes.Structure):
                _fields_ = [
                    ("dwLength", wintypes.DWORD),
                    ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
                ]

            ms = _MemStatusEx()
            ms.dwLength = ctypes.sizeof(ms)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(ms)):
                return round(ms.ullTotalPhys / (1024**3), 2)
        elif Path("/proc/meminfo").exists():
            for ln in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
                if ln.startswith("MemTotal:"):
                    kb = int(ln.split()[1])
                    return round(kb / (1024**2), 2)
    except Exception:
        pass
    return None


@dataclass
class _DoctorCheck:
    name: str
    ok: bool
    required: bool
    detail: str
    remediation: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "ok": self.ok,
            "required": self.required,
            "detail": self.detail,
            "remediation": self.remediation,
        }


def _check_docker_daemon() -> _DoctorCheck:
    if not shutil.which("docker"):
        return _DoctorCheck(
            name="docker_daemon",
            ok=False,
            required=True,
            detail="docker CLI not found in PATH",
            remediation="Install Docker Desktop / Docker Engine and ensure `docker` is on PATH.",
        )
    try:
        proc = subprocess.run(
            ["docker", "info", "--format", "{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return _DoctorCheck(
                name="docker_daemon",
                ok=True,
                required=True,
                detail=f"Docker Engine v{proc.stdout.strip()} reachable",
            )
        err = (proc.stderr or proc.stdout or "daemon unreachable").strip().splitlines()[0]
        return _DoctorCheck(
            name="docker_daemon",
            ok=False,
            required=True,
            detail=err,
            remediation="Start Docker Desktop / dockerd daemon before running `dara verify`.",
        )
    except Exception as exc:
        return _DoctorCheck(
            name="docker_daemon",
            ok=False,
            required=True,
            detail=str(exc),
            remediation="Ensure Docker daemon is running and accessible by current user.",
        )


def _check_sandbox_image(image: str, *, required: bool = True) -> _DoctorCheck:
    try:
        proc = subprocess.run(
            ["docker", "image", "inspect", image, "--format", "{{.Id}}"],
            capture_output=True,
            text=True,
            timeout=8,
        )
        if proc.returncode == 0:
            return _DoctorCheck(
                name=f"image:{image}",
                ok=True,
                required=required,
                detail=f"Image ready ({proc.stdout.strip()[:19]})",
            )
        hint = (
            "Build sandbox image: docker build -t dara-sandbox:latest -f docker/sandbox/Dockerfile ."
            if "dara-sandbox:latest" in image
            else f"Pull/build image `{image}` before running multi-language sandboxes."
        )
        return _DoctorCheck(
            name=f"image:{image}",
            ok=False,
            required=required,
            detail=f"Image `{image}` not found locally",
            remediation=hint,
        )
    except Exception as exc:
        return _DoctorCheck(
            name=f"image:{image}",
            ok=False,
            required=required,
            detail=str(exc),
            remediation="Verify Docker daemon is running cleanly.",
        )


def _check_git_cli() -> _DoctorCheck:
    git_bin = shutil.which("git")
    if not git_bin:
        return _DoctorCheck(
            name="git_cli",
            ok=False,
            required=True,
            detail="git executable not found",
            remediation="Install Git >= 2.30 and add it to PATH.",
        )
    try:
        proc = subprocess.run(["git", "--version"], capture_output=True, text=True, timeout=5)
        return _DoctorCheck(
            name="git_cli",
            ok=proc.returncode == 0,
            required=True,
            detail=proc.stdout.strip() or git_bin,
        )
    except Exception as exc:
        return _DoctorCheck(name="git_cli", ok=False, required=True, detail=str(exc))


def _check_llm_provider(*, offline: bool = False) -> _DoctorCheck:
    settings = get_settings()
    mode = (getattr(settings, "llm_mode", "groq") or "groq").strip().lower()

    if mode == "ollama":
        base = str(getattr(settings, "ollama_base_url", "http://localhost:11434")).rstrip("/")
        if offline:
            return _DoctorCheck(
                name=f"llm:{mode}",
                ok=True,
                required=True,
                detail=f"Configured for local Ollama ({base}; probe skipped --offline)",
            )
        try:
            import httpx

            r = httpx.get(f"{base}/api/tags", timeout=5.0, trust_env=False)
            ok = r.status_code == 200
            return _DoctorCheck(
                name=f"llm:{mode}",
                ok=ok,
                required=True,
                detail=f"Ollama {base} HTTP {r.status_code}",
                remediation="" if ok else f"Start Ollama or ensure {base} is reachable.",
            )
        except Exception as exc:
            return _DoctorCheck(
                name=f"llm:{mode}",
                ok=False,
                required=True,
                detail=f"Ollama unreachable ({exc})",
                remediation=f"Start Ollama at {base} or switch LLM_MODE=groq|gemini.",
            )

    if mode == "gemini":
        key = (getattr(settings, "google_api_key", "") or "").strip()
        if not key:
            return _DoctorCheck(
                name="llm:gemini",
                ok=False,
                required=True,
                detail="GOOGLE_API_KEY is not set",
                remediation="Set GOOGLE_API_KEY in .env or environment.",
            )
        if offline:
            return _DoctorCheck(
                name="llm:gemini",
                ok=True,
                required=True,
                detail="GOOGLE_API_KEY configured (probe skipped --offline)",
            )
        try:
            import httpx

            r = httpx.get(
                "https://generativelanguage.googleapis.com/v1beta/models",
                params={"key": key},
                timeout=6.0,
                trust_env=False,
            )
            ok = r.status_code == 200
            return _DoctorCheck(
                name="llm:gemini",
                ok=ok,
                required=True,
                detail=f"Gemini API HTTP {r.status_code}",
                remediation="" if ok else "Verify GOOGLE_API_KEY validity and outbound HTTPS.",
            )
        except Exception as exc:
            return _DoctorCheck(
                name="llm:gemini",
                ok=False,
                required=True,
                detail=f"Gemini API probe failed: {exc}",
                remediation="Check internet connectivity and GOOGLE_API_KEY.",
            )

    # Default / groq / auto
    key = (getattr(settings, "groq_api_key", "") or "").strip()
    if not key:
        return _DoctorCheck(
            name=f"llm:{mode}",
            ok=False,
            required=True,
            detail="GROQ_API_KEY is not set",
            remediation="Set GROQ_API_KEY in .env or environment (or set LLM_MODE=ollama|gemini).",
        )
    if offline:
        return _DoctorCheck(
            name=f"llm:{mode}",
            ok=True,
            required=True,
            detail="GROQ_API_KEY configured (probe skipped --offline)",
        )
    try:
        import httpx

        r = httpx.get(
            "https://api.groq.com/openai/v1/models",
            headers={"Authorization": f"Bearer {key}"},
            timeout=6.0,
            trust_env=False,
        )
        ok = r.status_code == 200
        return _DoctorCheck(
            name=f"llm:{mode}",
            ok=ok,
            required=True,
            detail=f"Groq API HTTP {r.status_code}",
            remediation="" if ok else "Check GROQ_API_KEY validity in .env / environment.",
        )
    except Exception as exc:
        return _DoctorCheck(
            name=f"llm:{mode}",
            ok=False,
            required=True,
            detail=f"Groq API probe failed: {exc}",
            remediation="Check outbound HTTPS access and GROQ_API_KEY.",
        )


def _check_host_resources() -> _DoctorCheck:
    free_gib = round(shutil.disk_usage(Path.cwd()).free / (1024**3), 2)
    ram_gib = _get_system_ram_gib()
    ok = free_gib >= 1.0 and (ram_gib is None or ram_gib >= 0.5)
    ram_txt = f"{ram_gib:.2f} GiB RAM" if ram_gib is not None else "RAM unknown"
    return _DoctorCheck(
        name="host_resources",
        ok=ok,
        required=True,
        detail=f"{free_gib:.2f} GiB disk free, {ram_txt}",
        remediation="" if ok else "Ensure at least 1 GiB free disk space and 512 MiB RAM.",
    )


def run_doctor(
    *, language: str = "python", offline: bool = False
) -> tuple[int, list[_DoctorCheck]]:
    """Run Lite environment readiness checks cleanly."""
    settings = get_settings()
    checks: list[_DoctorCheck] = [
        _check_docker_daemon(),
        _check_git_cli(),
        _check_llm_provider(offline=offline),
        _check_host_resources(),
    ]
    langs = ["python", "node", "go"] if language == "all" else [normalize_language(language)]
    seen_imgs: set[str] = set()
    for lang in langs:
        attr, default_img = _SANDBOX_IMAGE_DEFAULTS[lang]
        img = getattr(settings, attr, default_img)
        if img not in seen_imgs:
            seen_imgs.add(img)
            checks.append(_check_sandbox_image(img, required=(lang == langs[0])))
    all_ok = all(c.ok for c in checks if c.required)
    return (0 if all_ok else 1), checks


class _InMemoryPostgres:
    """Zero-DB PostgresClient adapter enabling Orchestrator to run completely headless."""

    def __init__(self, error_row: SimpleNamespace, policy: dict[str, Any] | None = None) -> None:
        self._error = error_row
        self._policy = policy
        self.fixes: dict[str, dict[str, Any]] = {}
        self.pipeline_runs: list[dict[str, Any]] = []

    async def get_error(self, error_id: str) -> SimpleNamespace | None:
        return self._error if str(self._error.id) == str(error_id) else None

    async def get_repo_policy(self, service_name: str) -> dict[str, Any] | None:
        return self._policy

    async def update_error_status(self, error_id: str, status: str) -> None:
        if str(self._error.id) == str(error_id):
            self._error.status = status

    async def save_fix(self, fix_data: dict[str, Any]) -> str:
        fix_id = str(uuid.uuid4())
        self.fixes[fix_id] = dict(fix_data)
        return fix_id

    async def update_fix_validation(
        self,
        fix_id: str,
        passed: bool,
        test_results: dict | None = None,
        semgrep_results: dict | None = None,
        bandit_results: dict | None = None,
    ) -> None:
        if fix_id in self.fixes:
            self.fixes[fix_id].update(
                {
                    "validation_passed": passed,
                    "test_results": test_results,
                    "semgrep_results": semgrep_results,
                }
            )

    async def update_fix_outcome(
        self,
        fix_id: str,
        outcome: str,
        reviewer_notes: str | None = None,
        pr_url: str | None = None,
        pr_number: int | None = None,
    ) -> None:
        if fix_id in self.fixes:
            self.fixes[fix_id]["outcome"] = outcome
            if reviewer_notes is not None:
                self.fixes[fix_id]["reviewer_notes"] = reviewer_notes
            if pr_url is not None:
                self.fixes[fix_id]["pr_url"] = pr_url
            if pr_number is not None:
                self.fixes[fix_id]["pr_number"] = pr_number

    async def record_pipeline_run_completion(self, **kwargs: Any) -> None:
        self.pipeline_runs.append(kwargs)


def _detect_git_head_sha(repo_dir: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return ""


def _read_error_payload(error_json_arg: str) -> dict[str, Any]:
    if error_json_arg == "-":
        raw = sys.stdin.read()
    else:
        p = Path(error_json_arg)
        if not p.exists():
            raise FileNotFoundError(f"Error JSON file not found: {p}")
        raw = p.read_text(encoding="utf-8")
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError("Error JSON payload must be a JSON object")
    return data


def _classify_verify_exit_code(result: PipelineResult) -> int:
    validation = result.validation
    review = result.review
    failure_log = getattr(validation, "sandbox_failure_log", "") if validation else ""
    if "sandbox_unavailable" in (failure_log or "") or result.status == "failed":
        return 1
    if (
        result.status == "fixed"
        and validation is not None
        and validation.passed
        and result.fix is not None
        and len(result.fix.patches) > 0
        and (
            review is None or review.overall_recommendation in ("approve", "approve_with_comments")
        )
    ):
        return 0
    return 2


def _write_verify_artifacts(
    *,
    output_dir: Path,
    result: PipelineResult,
    error_dict: dict[str, Any],
    language: str,
    duration_s: float,
    cost_usd: float,
    total_tokens: int = 0,
    peak_rss_mib: float,
    exit_code: int,
) -> dict[str, Any]:
    output_dir.mkdir(parents=True, exist_ok=True)
    patches_dicts = [
        {"file_path": p.file_path, "unified_diff": p.unified_diff}
        for p in (result.fix.patches if result.fix else [])
    ]
    diff_text = "\n".join(
        p["unified_diff"].rstrip("\n") for p in patches_dicts if p["unified_diff"]
    )
    if diff_text:
        diff_text += "\n"
    (output_dir / "patch.diff").write_text(diff_text, encoding="utf-8")

    summary = dict(result.verification_summary or {})
    if not summary:
        val = result.validation
        summary = {
            "commit_sha": error_dict.get("commit_sha") or "",
            "language": language,
            "sandbox_image": _SANDBOX_IMAGE_DEFAULTS.get(language, ("", "dara-sandbox:latest"))[1],
            "test_lock": (
                "verified"
                if getattr(get_settings(), "enable_immutable_test_lock", True)
                else "disabled"
            ),
            "used_docker": bool(getattr(val, "sandbox_used_docker", False)) if val else False,
            "repro_verified": bool(getattr(val, "repro_verified", False)) if val else False,
            "tests_passed": getattr(val.test_results, "tests_passed", 0)
            if (val and val.test_results)
            else 0,
            "test_count": getattr(val.test_results, "test_count", 0)
            if (val and val.test_results)
            else 0,
            "blast_risk": result.blast_risk,
            "llm_provider": getattr(result.fix, "llm_provider", "unknown")
            if result.fix
            else "none",
            "duration_s": round(duration_s, 2),
            "cost_usd": round(cost_usd, 6),
        }

    dossier_block = build_verification_dossier(
        patches=patches_dicts,
        verification_summary=summary,
        base_sha=error_dict.get("commit_sha") or "",
        draft=True,
    )
    explanation = (
        result.fix.fix_explanation
        if result.fix and result.fix.fix_explanation
        else (result.failure_reason or f"Pipeline status: {result.status}")
    )
    dossier_md = (
        f"# DARA Lite Verification Dossier\n\n"
        f"**Error ID:** `{result.error_id}`  \n"
        f"**Error Class:** `{error_dict.get('error_class', 'unknown')}`  \n"
        f"**Status:** `{result.status}` (exit `{exit_code}`)  \n\n"
        f"**Summary:** {explanation}\n"
        f"{dossier_block}\n"
    )
    if result.validation and result.validation.blocking_issues:
        dossier_md += (
            "### Blocking Issues\n"
            + "\n".join(f"- {issue}" for issue in result.validation.blocking_issues[:10])
            + "\n"
        )
    (output_dir / "verification_dossier.md").write_text(dossier_md, encoding="utf-8")

    val = result.validation
    rev = result.review
    scorecard: dict[str, Any] = {
        "mode": "lite",
        "exit_code": exit_code,
        "status": result.status,
        "stage_reached": result.stage_reached,
        "error_id": result.error_id,
        "error_class": error_dict.get("error_class"),
        "language": language,
        "passed": bool(val.passed) if val else False,
        "sandbox_used_docker": bool(val.sandbox_used_docker) if val else False,
        "repro_verified": bool(val.repro_verified) if val else False,
        "sandbox_iterations": result.sandbox_iterations,
        "tests_passed": summary.get("tests_passed", 0),
        "test_count": summary.get("test_count", 0),
        "quality_score": float(rev.quality_score) if rev else 0.0,
        "recommendation": rev.overall_recommendation if rev else None,
        "blast_risk": result.blast_risk,
        "escalation_trigger": result.escalation_trigger,
        "files_changed": [p["file_path"] for p in patches_dicts],
        "diff_sha256": _compute_diff_sha256(patches_dicts) if patches_dicts else "",
        "duration_s": round(duration_s, 2),
        "cost_usd": round(cost_usd, 6),
        "total_tokens": int(total_tokens),
        "peak_rss_mib": peak_rss_mib,
        "pr_url": result.pr_url,
        "blocking_issues": list(val.blocking_issues[:10]) if val else [],
    }
    (output_dir / "scorecard.json").write_text(
        json.dumps(scorecard, indent=2) + "\n", encoding="utf-8"
    )
    return scorecard


async def run_verify_async(args: argparse.Namespace) -> dict[str, Any]:
    """Execute headless Lite verification through Orchestrator without external DBs."""
    repo_dir = Path(args.repo).resolve()
    if not repo_dir.is_dir():
        raise FileNotFoundError(f"Repository directory does not exist: {repo_dir}")

    payload = _read_error_payload(args.error_json)
    repro_code = payload.get("repro_test_code")
    if args.repro_test:
        repro_path = Path(args.repro_test)
        if not repro_path.exists():
            raise FileNotFoundError(f"Repro test file not found: {repro_path}")
        repro_code = repro_path.read_text(encoding="utf-8")

    language = normalize_language(args.language or payload.get("language") or "python")
    commit_sha = str(payload.get("commit_sha") or _detect_git_head_sha(repo_dir) or "")
    service_name = str(args.service or payload.get("service") or repo_dir.name)
    error_id = str(payload.get("id") or uuid.uuid4())

    raw_payload = dict(payload.get("raw_payload") or {})
    if repro_code:
        raw_payload["repro_test_code"] = repro_code

    error_row = SimpleNamespace(
        id=error_id,
        error_class=str(payload.get("error_class") or "logic_error"),
        message=str(payload.get("message") or "Unspecified runtime error"),
        stack_trace=str(payload.get("stack_trace") or ""),
        file_path=payload.get("file_path"),
        line_number=payload.get("line_number"),
        service=service_name,
        severity=str(payload.get("severity") or "high"),
        commit_sha=commit_sha,
        branch=str(payload.get("branch") or "main"),
        trace_id=payload.get("trace_id"),
        raw_payload=raw_payload,
        status="pending",
    )

    policy: dict[str, Any] = {
        "service_name": service_name,
        "repo_full_name": args.github_repo or payload.get("repo_full_name"),
        "default_branch": str(payload.get("branch") or "main"),
        "language": language,
        "repair_mode": "draft_only",
        "test_command": args.test_command or payload.get("test_command"),
        "auto_merge_min_confidence": 0.99,
        "require_repro_test": bool(repro_code),
        "attach_repro_test": bool(repro_code),
    }

    settings = get_settings()
    mem_pg = _InMemoryPostgres(error_row=error_row, policy=policy)
    llm_router = LLMRouter(settings=settings, redis_client=None)

    github_client = None
    if getattr(args, "open_pr", False):
        if not policy["repo_full_name"]:
            raise ValueError("--github-repo <owner/repo> is required when --open-pr is enabled")
        from output.github_pr import GitHubPRCreator

        github_client = GitHubPRCreator()

    ablation_arm = str(getattr(args, "ablation_arm", None) or "A0")
    enable_sem = bool(getattr(args, "enable_semantic_retrieval", False))
    enable_mem = bool(getattr(args, "enable_pattern_memory", False))
    max_iters = getattr(args, "max_sandbox_iterations", None)
    use_live_stores = bool(getattr(args, "use_live_stores", False))

    qdrant_client = None
    neo4j_client = None
    memory_client = None
    if use_live_stores:
        if enable_sem:
            try:
                from storage.qdrant_client import get_qdrant

                qdrant_client = get_qdrant()
            except Exception:
                qdrant_client = None
        if enable_mem:
            try:
                from agents.memory import PatternMemory
                from storage.neo4j_client import get_neo4j

                neo4j_client = get_neo4j()
                memory_client = PatternMemory()
            except Exception:
                neo4j_client = None
                memory_client = None

    orch = Orchestrator(
        postgres=mem_pg,
        redis=None,
        llm_router=llm_router,
        repo_path=str(repo_dir),
        qdrant=qdrant_client,
        neo4j=neo4j_client,
        slack=None,
        github=github_client,
        memory=memory_client,
        enable_semantic_retrieval=enable_sem,
        enable_pattern_memory=enable_mem,
        max_sandbox_iterations=max_iters,
    )

    t0 = time.perf_counter()
    cost_start = sum(
        float(sample.value)
        for mf in metrics.pipeline_cost_usd_total.collect()
        for sample in mf.samples
        if sample.name == "dara_pipeline_cost_usd_total"
    )
    tokens_start = sum(
        int(sample.value)
        for mf in metrics.llm_tokens_total.collect()
        for sample in mf.samples
        if sample.name == "dara_llm_tokens_total"
    )
    result = await orch.run(error_id)
    duration_s = round(time.perf_counter() - t0, 2)
    cost_end = sum(
        float(sample.value)
        for mf in metrics.pipeline_cost_usd_total.collect()
        for sample in mf.samples
        if sample.name == "dara_pipeline_cost_usd_total"
    )
    tokens_end = sum(
        int(sample.value)
        for mf in metrics.llm_tokens_total.collect()
        for sample in mf.samples
        if sample.name == "dara_llm_tokens_total"
    )
    cost_usd = max(0.0, round(cost_end - cost_start, 6))
    total_tokens = max(0, tokens_end - tokens_start)
    peak_rss = _get_peak_rss_mib()
    exit_code = _classify_verify_exit_code(result)

    scorecard = _write_verify_artifacts(
        output_dir=Path(args.output_dir),
        result=result,
        error_dict={
            "error_class": error_row.error_class,
            "commit_sha": commit_sha,
            "service": service_name,
        },
        language=language,
        duration_s=duration_s,
        cost_usd=cost_usd,
        total_tokens=total_tokens,
        peak_rss_mib=peak_rss,
        exit_code=exit_code,
    )
    scorecard["arm_id"] = ablation_arm
    return scorecard


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="dara-repair",
        description="DARA Lite CLI — single-command DB-free fix & sandbox verification",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    doc_p = sub.add_parser("doctor", help="Check Docker sandbox, git, LLM key, and host readiness")
    doc_p.add_argument(
        "--language",
        default="python",
        choices=("python", "node", "typescript", "go", "all"),
        help="Target sandbox language image to verify",
    )
    doc_p.add_argument(
        "--offline",
        action="store_true",
        help="Skip outbound HTTP probe against external LLM endpoints",
    )
    doc_p.add_argument("--json", action="store_true", help="Emit JSON output")

    ver_p = sub.add_parser(
        "verify",
        help="Run Debugger -> Fixer -> Docker Sandbox -> Security/Reviewer without external DBs",
    )
    ver_p.add_argument("--repo", default=".", help="Path to local target repository")
    ver_p.add_argument(
        "--error-json", required=True, help="Path to error JSON payload (or '-' for stdin)"
    )
    ver_p.add_argument(
        "--language",
        default=None,
        choices=("python", "node", "typescript", "go"),
        help="Repository language (default: python or payload.language)",
    )
    ver_p.add_argument("--test-command", default=None, help="Optional custom test command")
    ver_p.add_argument("--repro-test", default=None, help="Optional Fail-to-Pass repro test file")
    ver_p.add_argument(
        "--output-dir",
        default=".dara-output",
        help="Directory for verification_dossier.md, patch.diff, scorecard.json",
    )
    ver_p.add_argument("--service", default=None, help="Optional logical service name override")
    ver_p.add_argument(
        "--open-pr",
        action="store_true",
        help="Open a GitHub Draft PR if verification passes (requires token + --github-repo)",
    )
    ver_p.add_argument("--github-repo", default=None, help="Target GitHub repository <owner/repo>")
    ver_p.add_argument("--json", action="store_true", help="Print scorecard JSON to stdout")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "doctor":
        code, checks = run_doctor(language=args.language, offline=args.offline)
        payload = {"ok": code == 0, "checks": [c.as_dict() for c in checks]}
        if args.json:
            print(json.dumps(payload, indent=2))
        else:
            for c in checks:
                mark = "PASS" if c.ok else ("FAIL" if c.required else "WARN")
                print(f"[{mark}] {c.name}: {c.detail}")
                if not c.ok and c.remediation:
                    print(f"       -> {c.remediation}")
        return code

    if args.command == "verify":
        try:
            scorecard = asyncio.run(run_verify_async(args))
        except Exception as exc:
            err_payload = {"mode": "lite", "exit_code": 1, "status": "failed", "error": str(exc)}
            if args.json:
                print(json.dumps(err_payload, indent=2))
            else:
                print(f"[ERROR] dara verify failed: {exc}", file=sys.stderr)
            return 1

        if args.json:
            print(json.dumps(scorecard, indent=2))
        else:
            print(
                f"DARA verify [{scorecard['status']}] exit={scorecard['exit_code']} "
                f"passed={scorecard['passed']} repro={scorecard['repro_verified']} "
                f"duration={scorecard['duration_s']}s rss={scorecard['peak_rss_mib']}MiB"
            )
            print(f"Artifacts written to {Path(args.output_dir).resolve()}")
        return int(scorecard["exit_code"])

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
