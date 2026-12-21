"""
validation/sandbox_runner.py
============================
Ephemeral fail-closed Docker sandbox for fix verification (Python, Node/TS, Go).

Supports both direct host execution and containerized sibling-container execution
via `SANDBOX_SHARED_DIR` (host mount auto-discovery or `SANDBOX_HOST_DIR`) with
Docker SDK archive-streaming fallback. Never falls back to host test execution.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import logging
import os
import re
import shutil
import socket
import subprocess
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from api.models.agent_schemas import Fix, RootCauseResult
from config.settings import get_settings
from monitoring.metrics import (
    patch_guard_blocks_total,
    repro_fail_to_pass_total,
    sandbox_duration_seconds,
    sandbox_runs_total,
)
from patch.workspace_manager import safe_join
from validation.test_runner import TestRunResult

logger = logging.getLogger(__name__)

MAX_ITERATIONS = 3
CONTAINER_WORKDIR = "/app"
PYTEST_CMD = [
    "python",
    "-m",
    "pytest",
    "tests/",
    "-x",
    "--tb=short",
    "--json-report",
    "--json-report-file=/app/pytest_report.json",
    "--timeout=30",
    "-q",
]

_LANGUAGE_SPECS: dict[str, dict[str, Any]] = {
    "python": {
        "image_attr": "sandbox_image",
        "default_image": "dara-sandbox:latest",
        "cmd": list(PYTEST_CMD),
        "repro_filename": "_dara_repro_test.py",
        "repro_cmd": ["python", "-m", "pytest", "_dara_repro_test.py", "-q", "--timeout=30"],
        "json_report": True,
    },
    "node": {
        "image_attr": "sandbox_node_image",
        "default_image": "node:20-alpine",
        "cmd": ["sh", "-c", "npm test"],
        "repro_filename": "_dara_repro.test.mjs",
        "repro_cmd": ["node", "--test", "_dara_repro.test.mjs"],
        "json_report": False,
    },
    "typescript": {
        "image_attr": "sandbox_node_image",
        "default_image": "node:20-alpine",
        "cmd": ["sh", "-c", "npx tsc --noEmit && npm test"],
        "repro_filename": "_dara_repro.test.mjs",
        "repro_cmd": ["node", "--test", "_dara_repro.test.mjs"],
        "json_report": False,
    },
    "go": {
        "image_attr": "sandbox_go_image",
        "default_image": "golang:1.22-alpine",
        "cmd": ["sh", "-c", "go vet ./... && go test ./..."],
        "repro_filename": "dara_repro_test.go",
        "repro_cmd": ["go", "test", "-v", "./..."],
        "json_report": False,
    },
}

_SKIP_SANDBOX_DIRS = {
    ".git",
    "__pycache__",
    ".venv",
    "node_modules",
    ".mypy_cache",
    "admin_ui",
    "artisan-admin",
    ".dara_sandbox",
}


class TamperBlockedError(RuntimeError):
    """Raised when a patch attempts to tamper with locked test files."""


def _is_test_file(rel_path: str) -> bool:
    """Return True if a workspace-relative path identifies a test file."""
    clean = (rel_path or "").replace("\\", "/").lstrip("/")
    if not clean:
        return False
    parts = [p for p in clean.split("/") if p]
    if not parts:
        return False
    if any(seg.lower() in {"tests", "test", "__tests__"} for seg in parts[:-1]):
        return True
    name = parts[-1].lower()
    if name.startswith("test_") and name.endswith(".py"):
        return True
    if name.endswith(("_test.py", "_test.go")):
        return True
    return ".test." in name or ".spec." in name


def _snapshot_test_hashes(
    sb_root: Path, exclude_rel_paths: set[str] | None = None
) -> dict[str, str]:
    """Compute SHA-256 digests for all test files under `sb_root`."""
    excludes = {p.replace("\\", "/").lstrip("/") for p in (exclude_rel_paths or set()) if p}
    hashes: dict[str, str] = {}
    if not sb_root.exists():
        return hashes
    for root_str, dirnames, filenames in os.walk(sb_root):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_SANDBOX_DIRS)
        root_path = Path(root_str)
        for fname in sorted(filenames):
            fpath = root_path / fname
            rel = fpath.relative_to(sb_root).as_posix()
            if rel in excludes:
                continue
            if _is_test_file(rel):
                hashes[rel] = hashlib.sha256(fpath.read_bytes()).hexdigest()
    return hashes


def _extract_diff_touched_paths(unified_diff: str) -> list[str]:
    """Extract target file paths from git/unified diff headers (`--- a/...`, `+++ b/...`)."""
    paths: list[str] = []
    for raw in (unified_diff or "").splitlines():
        m = re.match(r"^(?:---|\+\+\+)\s+(?:[ab]/)?(.+)$", raw)
        if not m:
            continue
        candidate = m.group(1).strip().split("\t", 1)[0]
        if candidate and candidate != "/dev/null":
            paths.append(candidate.replace("\\", "/").lstrip("/"))
    return paths


_LANGUAGE_ALIASES = {
    "py": "python",
    "javascript": "node",
    "js": "node",
    "ts": "typescript",
    "golang": "go",
}


def normalize_language(language: str | None) -> str:
    raw = (language or "python").strip().lower()
    canonical = _LANGUAGE_ALIASES.get(raw, raw)
    return canonical if canonical in _LANGUAGE_SPECS else "python"


@dataclass
class SandboxResult:
    passed: bool
    failure_log: str = ""
    iterations: int = 1
    used_docker: bool = False
    final_fix: Fix | None = None
    test_result: TestRunResult | None = None
    repro_verified: bool = False


class SandboxRunner:
    """
    Fail-closed ephemeral Docker sandbox.
    If Docker is unavailable or container execution fails, returns `passed=False`
    with `sandbox_unavailable` so the caller escalates to human review.
    """

    def __init__(self, repo_path: str = ".") -> None:
        self.repo_path = Path(repo_path).resolve()
        self._docker_available: bool | None = None

    async def run(
        self,
        fix: Fix,
        debugger=None,
        fixer=None,
        bundle=None,
        error: dict | None = None,
        repro_test_code: str | None = None,
        language: str = "python",
        test_command: str | None = None,
        allow_test_edits: bool = False,
        max_iterations: int | None = None,
    ) -> SandboxResult:
        """
        Run the sandbox loop. If `repro_test_code` is supplied, first confirms
        the test fails on the unpatched repo and then passes after patching (Fail-to-Pass).
        """
        error = error or {}
        current_fix = fix
        last_failure = ""
        last_used_docker = True
        last_test_result = None
        settings = get_settings()
        default_max = MAX_ITERATIONS if settings.enable_self_healing else 1
        max_iter = max(1, int(max_iterations)) if max_iterations is not None else default_max
        actual_iterations = 0
        lang = normalize_language(language)

        if not await self._docker_ok():
            return SandboxResult(
                passed=False,
                failure_log="sandbox_unavailable: Docker daemon is not reachable",
                iterations=0,
                used_docker=False,
                final_fix=current_fix,
                repro_verified=False,
            )

        for iteration in range(1, max_iter + 1):
            actual_iterations = iteration
            logger.info("SandboxRunner[%s]: iteration %d/%d", lang, iteration, max_iter)

            if allow_test_edits:
                result = await self._run_in_docker(
                    current_fix,
                    repro_test_code=repro_test_code,
                    language=lang,
                    test_command=test_command,
                    allow_test_edits=True,
                )
            else:
                result = await self._run_in_docker(
                    current_fix,
                    repro_test_code=repro_test_code,
                    language=lang,
                    test_command=test_command,
                )
            result.iterations = iteration

            if result.passed:
                result.final_fix = current_fix
                logger.info("SandboxRunner[%s]: PASSED on iteration %d", lang, iteration)
                return result

            last_failure = result.failure_log
            last_used_docker = result.used_docker
            last_test_result = result.test_result
            logger.warning(
                "SandboxRunner[%s]: iteration %d FAILED. log=%s",
                lang,
                iteration,
                last_failure[:300],
            )

            if not (debugger and fixer and bundle) or iteration == max_iter:
                break

            logger.info("SandboxRunner: triggering internal DebuggerAgent->FixerAgent cycle")
            try:
                refined_rc = await self._analyze_failure(
                    debugger, bundle, error, last_failure, current_fix
                )
                current_fix = await fixer.generate(refined_rc, bundle, error)
            except Exception as exc:
                logger.error("SandboxRunner: internal iteration failed: %s", exc, exc_info=True)
                break

        return SandboxResult(
            passed=False,
            failure_log=last_failure,
            iterations=actual_iterations,
            used_docker=last_used_docker,
            test_result=last_test_result,
            final_fix=current_fix,
            repro_verified=False,
        )

    def _build_execution_plan(
        self,
        language: str,
        test_command: str | None = None,
        repro_test_code: str | None = None,
    ) -> tuple[str, list[str], bool, str, list[str]]:
        """Resolve Docker image, test command, report expectation, and repro filename/cmd."""
        lang = normalize_language(language)
        spec = _LANGUAGE_SPECS[lang]
        settings = get_settings()
        docker_image = getattr(settings, spec["image_attr"], spec["default_image"])

        if test_command and test_command.strip():
            cmd = ["sh", "-c", test_command.strip()]
            expect_json = lang == "python" and "--json-report" in test_command
        elif lang == "python" and repro_test_code:
            cmd = [
                "python",
                "-m",
                "pytest",
                spec["repro_filename"],
                "tests/",
                "-x",
                "--tb=short",
                "--json-report",
                "--json-report-file=/app/pytest_report.json",
                "--timeout=30",
                "-q",
            ]
            expect_json = True
        else:
            cmd = list(spec["cmd"])
            expect_json = bool(spec["json_report"])

        return (
            docker_image,
            cmd,
            expect_json,
            spec["repro_filename"],
            list(spec["repro_cmd"]),
        )

    @staticmethod
    def _make_sandbox_dir() -> str:
        """
        Create an ephemeral workspace directory under SANDBOX_SHARED_DIR when running
        in a container so sibling containers can share files, otherwise use system tmp.
        """
        settings = get_settings()
        shared = (getattr(settings, "sandbox_shared_dir", "") or "").strip()
        if shared:
            shared_path = Path(shared)
            if shared_path.is_dir():
                sandbox_dir = tempfile.mkdtemp(prefix="dara_docker_sandbox_", dir=str(shared_path))
                try:
                    os.chmod(sandbox_dir, 0o777)  # noqa: S103 — scoped ephemeral sandbox dir
                except OSError:
                    pass
                return sandbox_dir
        return tempfile.mkdtemp(prefix="dara_docker_sandbox_")

    @staticmethod
    def _resolve_host_bind_path(sandbox_dir: str) -> tuple[str | None, bool]:
        """
        Resolve the host-side bind mount path corresponding to `sandbox_dir`.
        Returns `(host_path, is_bindable)`:
          - On host execution (`sandbox_shared_dir` unset), returns `(sandbox_dir, True)`.
          - In containerized workers with `sandbox_shared_dir` set, maps prefix to
            `sandbox_host_dir` or auto-discovers mount `Source` via `docker.from_env()`.
          - If no host mount backs `sandbox_dir`, returns `(None, False)` so caller uses
            Docker SDK archive streaming (`put_archive` / `get_archive`).
        """
        settings = get_settings()
        shared = (getattr(settings, "sandbox_shared_dir", "") or "").strip()
        if not shared:
            return sandbox_dir, True

        sb_path = Path(sandbox_dir).resolve()
        shared_path = Path(shared).resolve()
        try:
            rel = sb_path.relative_to(shared_path)
        except ValueError:
            return sandbox_dir, True

        explicit_host = (getattr(settings, "sandbox_host_dir", "") or "").strip()
        if explicit_host:
            return f"{explicit_host.rstrip('/')}/{rel.as_posix()}", True

        # Auto-discover host bind Source from our own container metadata
        try:
            import docker

            client = docker.from_env()
            cid = os.environ.get("HOSTNAME") or socket.gethostname()
            container = client.containers.get(cid)
            target_dest = shared_path.as_posix().rstrip("/")
            for mount in container.attrs.get("Mounts", []):
                dest = str(mount.get("Destination", "")).rstrip("/")
                if dest == target_dest and mount.get("Source"):
                    src = str(mount["Source"]).rstrip("/")
                    return f"{src}/{rel.as_posix()}", True
        except Exception as exc:
            logger.debug("Sibling mount source lookup skipped (will stream archive): %s", exc)

        return None, False

    async def _run_in_docker(
        self,
        fix: Fix,
        repro_test_code: str | None = None,
        language: str = "python",
        test_command: str | None = None,
        allow_test_edits: bool = False,
    ) -> SandboxResult:
        """Spin up an isolated container, verify Fail-to-Pass if requested, and run tests."""
        t0 = time.perf_counter()
        lang = normalize_language(language)
        docker_image, cmd, expect_json, repro_filename, repro_cmd = self._build_execution_plan(
            lang, test_command=test_command, repro_test_code=repro_test_code
        )
        sandbox_dir = self._make_sandbox_dir()
        _, can_bind = self._resolve_host_bind_path(sandbox_dir)
        mode_label = "bind" if can_bind else "archive"
        try:
            # Optional Fail-to-Pass pre-patch check
            repro_pre_failed = False
            if repro_test_code:
                await asyncio.to_thread(
                    self._prepare_sandbox,
                    sandbox_dir,
                    None,
                    repro_test_code,
                    repro_filename,
                    allow_test_edits=allow_test_edits,
                )
                pre_res = await asyncio.to_thread(
                    self._exec_docker_dispatch,
                    sandbox_dir,
                    repro_cmd,
                    docker_image,
                    False,
                )
                if pre_res.passed:
                    repro_fail_to_pass_total.labels(outcome="pre_passed_aborted").inc()
                    sandbox_runs_total.labels(
                        language=lang, mode=mode_label, outcome="failed"
                    ).inc()
                    sandbox_duration_seconds.labels(language=lang).observe(time.perf_counter() - t0)
                    return SandboxResult(
                        passed=False,
                        failure_log="Fail-to-Pass aborted: reproduction test already passed before patch",
                        used_docker=True,
                        repro_verified=False,
                    )
                repro_pre_failed = True
                shutil.rmtree(sandbox_dir, ignore_errors=True)
                sandbox_dir = self._make_sandbox_dir()

            await asyncio.to_thread(
                self._prepare_sandbox,
                sandbox_dir,
                fix,
                repro_test_code,
                repro_filename,
                allow_test_edits=allow_test_edits,
            )
            result = await asyncio.to_thread(
                self._exec_docker_dispatch,
                sandbox_dir,
                cmd,
                docker_image,
                expect_json,
            )
            result.used_docker = True
            if repro_test_code and repro_pre_failed:
                if result.passed:
                    result.repro_verified = True
                    repro_fail_to_pass_total.labels(outcome="verified").inc()
                else:
                    repro_fail_to_pass_total.labels(outcome="post_failed").inc()
            elapsed = time.perf_counter() - t0
            sandbox_duration_seconds.labels(language=lang).observe(elapsed)
            sandbox_runs_total.labels(
                language=lang,
                mode=mode_label,
                outcome="passed" if result.passed else "failed",
            ).inc()
            logger.info(
                "SandboxRunner[docker/%s]: passed=%s repro=%s duration=%.1fs",
                lang,
                result.passed,
                getattr(result, "repro_verified", False),
                elapsed,
            )
            return result
        except TamperBlockedError as exc:
            logger.warning("SandboxRunner[tamper_guard]: BLOCKED %s", exc)
            patch_guard_blocks_total.labels(reason="test_file_tamper").inc()
            sandbox_runs_total.labels(
                language=lang, mode=mode_label, outcome="tamper_blocked"
            ).inc()
            return SandboxResult(
                passed=False,
                failure_log=str(exc),
                used_docker=False,
                repro_verified=False,
            )
        except Exception as exc:
            logger.error("SandboxRunner[docker]: error (fail-closed): %s", exc, exc_info=True)
            sandbox_runs_total.labels(language=lang, mode=mode_label, outcome="error").inc()
            return SandboxResult(
                passed=False,
                failure_log=f"sandbox_execution_error: {exc}",
                used_docker=False,
                repro_verified=False,
            )
        finally:
            shutil.rmtree(sandbox_dir, ignore_errors=True)

    def _exec_docker_dispatch(
        self,
        sandbox_dir: str,
        cmd: list[str],
        docker_image: str,
        expect_json: bool,
    ) -> SandboxResult:
        """
        Dispatch to testcontainers `_exec_docker` when default Python args match
        (preserving test mocks cleanly), or forward polyglot/archive config.
        """
        settings = get_settings()
        default_img = getattr(settings, "sandbox_image", "dara-sandbox:latest")
        if expect_json and docker_image == default_img:
            return self._exec_docker(sandbox_dir, cmd)
        return self._exec_docker(
            sandbox_dir,
            cmd,
            docker_image=docker_image,
            expect_json_report=expect_json,
        )

    def _exec_docker(
        self,
        sandbox_dir: str,
        cmd: list[str] | None = None,
        *,
        docker_image: str | None = None,
        expect_json_report: bool = True,
    ) -> SandboxResult:
        """Synchronous isolated Docker run (host bind mount or tar archive stream)."""
        settings = get_settings()
        resolved_image = docker_image or getattr(settings, "sandbox_image", "dara-sandbox:latest")
        timeout_sec = getattr(settings, "sandbox_timeout_seconds", 120)
        if "golang" in resolved_image or resolved_image == getattr(
            settings, "sandbox_go_image", ""
        ):
            timeout_sec = max(timeout_sec, 240)
        run_cmd = cmd or PYTEST_CMD
        host_bind, can_bind = self._resolve_host_bind_path(sandbox_dir)

        if can_bind and host_bind:
            return self._exec_docker_bind(
                sandbox_dir=sandbox_dir,
                host_bind=host_bind,
                cmd=run_cmd,
                docker_image=resolved_image,
                timeout_sec=timeout_sec,
                expect_json_report=expect_json_report,
            )
        return self._exec_docker_archive(
            sandbox_dir=sandbox_dir,
            cmd=run_cmd,
            docker_image=resolved_image,
            timeout_sec=timeout_sec,
            expect_json_report=expect_json_report,
        )

    @staticmethod
    def _create_sandbox_container(
        client: Any,
        *,
        docker_image: str,
        cmd: list[str],
        volumes: dict[str, dict[str, str]] | None = None,
    ) -> Any:
        """Create an isolated non-privileged container with strict security bounds."""
        kwargs: dict[str, Any] = {
            "image": docker_image,
            "command": cmd,
            "working_dir": CONTAINER_WORKDIR,
            "environment": {
                "PYTHONPATH": CONTAINER_WORKDIR,
                "PYTHONDONTWRITEBYTECODE": "1",
                "CI": "true",
                "GOCACHE": "/tmp/.cache/go-build",
                "npm_config_cache": "/tmp/.npm",
            },
            "network_mode": "none",
            "mem_limit": "512m",
            "nano_cpus": 500_000_000,
            "pids_limit": 128,
            "cap_drop": ["ALL"],
            "security_opt": ["no-new-privileges:true"],
        }
        if volumes:
            kwargs["volumes"] = volumes
        return client.containers.create(**kwargs)

    def _exec_docker_bind(
        self,
        *,
        sandbox_dir: str,
        host_bind: str,
        cmd: list[str],
        docker_image: str,
        timeout_sec: int,
        expect_json_report: bool,
    ) -> SandboxResult:
        """
        Run isolated sibling container directly via `docker.from_env()` with a
        validated host-side volume bind mount (avoids Testcontainers Ryuk host-port
        mismatch inside containerized workers).
        """
        import docker

        client = docker.from_env()
        report_path = Path(sandbox_dir) / "pytest_report.json"
        container = self._create_sandbox_container(
            client,
            docker_image=docker_image,
            cmd=cmd,
            volumes={host_bind: {"bind": CONTAINER_WORKDIR, "mode": "rw"}},
        )

        try:
            container.start()
            exit_info = container.wait(timeout=timeout_sec)
            exit_code = int(exit_info.get("StatusCode", 1))
            full_log = container.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")[
                :4000
            ]
        finally:
            try:
                container.remove(force=True)
            except Exception:
                pass

        if expect_json_report:
            return self._parse_report(report_path, full_log, exit_code=exit_code)
        return self._parse_non_json_result(full_log, exit_code=exit_code)

    def _exec_docker_archive(
        self,
        *,
        sandbox_dir: str,
        cmd: list[str],
        docker_image: str,
        timeout_sec: int,
        expect_json_report: bool,
    ) -> SandboxResult:
        """
        Run isolated container via Docker SDK `put_archive` / `get_archive` so
        sandboxed verification works even without host-side path mapping.
        """
        import docker

        client = docker.from_env()
        tar_buf = io.BytesIO()
        sb_root = Path(sandbox_dir)
        with tarfile.open(fileobj=tar_buf, mode="w") as tf:
            for item in sb_root.iterdir():
                tf.add(str(item), arcname=item.name)
        tar_buf.seek(0)

        container = self._create_sandbox_container(
            client,
            docker_image=docker_image,
            cmd=cmd,
        )
        report_path = sb_root / "pytest_report.json"
        try:
            container.put_archive(CONTAINER_WORKDIR, tar_buf.getvalue())
            container.start()
            exit_info = container.wait(timeout=timeout_sec)
            exit_code = int(exit_info.get("StatusCode", 1))
            full_log = container.logs(stdout=True, stderr=True).decode("utf-8", errors="replace")[
                :4000
            ]

            if expect_json_report:
                try:
                    chunks, _ = container.get_archive(f"{CONTAINER_WORKDIR}/pytest_report.json")
                    out_buf = io.BytesIO(b"".join(chunks))
                    with tarfile.open(fileobj=out_buf, mode="r") as tf:
                        for member in tf.getmembers():
                            if member.isfile():
                                extracted = tf.extractfile(member)
                                if extracted:
                                    report_path.write_bytes(extracted.read())
                                break
                except Exception as exc:
                    logger.debug("SandboxRunner archive report fetch skipped: %s", exc)
        finally:
            try:
                container.remove(force=True)
            except Exception:
                pass

        if expect_json_report:
            return self._parse_report(report_path, full_log, exit_code=exit_code)
        return self._parse_non_json_result(full_log, exit_code=exit_code)

    def _prepare_sandbox(
        self,
        sandbox_dir: str,
        fix: Fix | None,
        repro_test_code: str | None = None,
        repro_filename: str = "_dara_repro_test.py",
        *,
        allow_test_edits: bool = False,
    ) -> None:
        """Copy repo into sandbox_dir, enforce immutable test lock, and apply patches."""
        sb = Path(sandbox_dir).resolve()
        for item in self.repo_path.iterdir():
            if item.name in _SKIP_SANDBOX_DIRS:
                continue
            dest = sb / item.name
            if item.is_dir():
                shutil.copytree(item, dest, ignore=shutil.ignore_patterns(*_SKIP_SANDBOX_DIRS))
            else:
                shutil.copy2(item, dest)

        target_repro_rel = repro_filename
        if repro_test_code and repro_filename.endswith(".go"):
            pkg_match = re.search(
                r"^\s*package\s+([A-Za-z_][A-Za-z0-9_]*)", repro_test_code, re.MULTILINE
            )
            if pkg_match:
                target_pkg = pkg_match.group(1)
                for go_file in sorted(sb.rglob("*.go")):
                    if go_file.name.endswith("_test.go"):
                        continue
                    head = go_file.read_text(encoding="utf-8", errors="replace")[:512]
                    if re.search(rf"^\s*package\s+{re.escape(target_pkg)}\b", head, re.MULTILINE):
                        target_repro_rel = str(
                            go_file.parent.relative_to(sb) / Path(repro_filename).name
                        ).replace("\\", "/")
                        break

        repro_excludes = {repro_filename, target_repro_rel}
        pre_hashes = _snapshot_test_hashes(sb, exclude_rel_paths=repro_excludes)

        if repro_test_code:
            safe_repro = safe_join(sb, target_repro_rel)
            safe_repro.parent.mkdir(parents=True, exist_ok=True)
            safe_repro.write_text(repro_test_code, encoding="utf-8")

        if fix is None:
            return

        lock_tests = (
            getattr(get_settings(), "enable_immutable_test_lock", True) and not allow_test_edits
        )

        if lock_tests:
            for patch in fix.patches:
                rel_fp = (patch.file_path or "").replace("\\", "/").lstrip("/")
                if rel_fp != repro_filename and _is_test_file(rel_fp):
                    raise TamperBlockedError(
                        f"test_file_tamper: patch modified locked test file {rel_fp}"
                    )
                for diff_path in _extract_diff_touched_paths(patch.unified_diff):
                    if diff_path != repro_filename and _is_test_file(diff_path):
                        raise TamperBlockedError(
                            f"test_file_tamper: patch modified locked test file {diff_path}"
                        )

        for patch in fix.patches:
            if not patch.unified_diff or not patch.unified_diff.strip():
                continue
            target = safe_join(sb, patch.file_path)
            if not target.exists():
                target.parent.mkdir(parents=True, exist_ok=True)
                target.touch()

            applied = self._apply_diff_in_dir(sb, target, patch.unified_diff)
            if not applied:
                raise RuntimeError(f"Failed to cleanly apply patch to {patch.file_path}")

        if lock_tests:
            post_hashes = _snapshot_test_hashes(sb, exclude_rel_paths=repro_excludes)
            if pre_hashes != post_hashes:
                all_keys = sorted(set(pre_hashes) | set(post_hashes))
                tampered = [k for k in all_keys if pre_hashes.get(k) != post_hashes.get(k)]
                first = tampered[0] if tampered else "unknown"
                raise TamperBlockedError(
                    f"test_file_tamper: patch modified locked test file {first}"
                )

    @staticmethod
    def _apply_diff_in_dir(sb_root: Path, target: Path, unified_diff: str) -> bool:
        """Apply a unified diff strictly via git apply or patch CLI (never append-to-EOF)."""
        diff_lf = unified_diff.replace("\r\n", "\n")
        if not diff_lf.endswith("\n"):
            diff_lf += "\n"

        # Match target line endings when target exists on disk (prevents Windows CRLF/LF mismatch).
        candidates: list[bytes] = [diff_lf.encode("utf-8")]
        try:
            raw_target = target.read_bytes()
            if b"\r\n" in raw_target:
                candidates.insert(0, diff_lf.replace("\n", "\r\n").encode("utf-8"))
        except OSError:
            pass

        if shutil.which("git"):
            for diff_bytes in candidates:
                for extra_flags in ([], ["--ignore-whitespace"]):
                    proc = subprocess.run(
                        ["git", "apply", *extra_flags, "--check", "-"],
                        input=diff_bytes,
                        capture_output=True,
                        cwd=str(sb_root),
                        timeout=10,
                    )
                    if proc.returncode == 0:
                        proc2 = subprocess.run(
                            ["git", "apply", *extra_flags, "-"],
                            input=diff_bytes,
                            capture_output=True,
                            cwd=str(sb_root),
                            timeout=10,
                        )
                        if proc2.returncode == 0:
                            return True

        if shutil.which("patch"):
            for diff_bytes in candidates:
                proc = subprocess.run(
                    ["patch", "-p1", "-N", "--batch"],
                    input=diff_bytes,
                    capture_output=True,
                    cwd=str(sb_root),
                    timeout=10,
                )
                if proc.returncode == 0:
                    return True
        return False

    @staticmethod
    def _parse_non_json_result(raw_log: str, exit_code: int = 0) -> SandboxResult:
        """Result parser for polyglot/custom commands (strict exit_code == 0 gate)."""
        passed = exit_code == 0
        tr = TestRunResult(
            passed=passed,
            test_count=1 if passed else 0,
            tests_passed=1 if passed else 0,
            tests_failed=0 if passed else 1,
            coverage_pct=None,
            duration_ms=0,
            failures=[] if passed else [{"nodeid": "sandbox_cmd", "message": raw_log[:300]}],
            raw_output=raw_log[:2000],
        )
        return SandboxResult(
            passed=passed,
            failure_log="" if passed else (raw_log[:2000] or f"Command exited {exit_code}"),
            test_result=tr,
        )

    def _parse_report(self, report_path: Path, raw_log: str, exit_code: int = 0) -> SandboxResult:
        if not report_path.exists():
            # Fail closed when no JSON report was generated
            return SandboxResult(
                passed=False,
                failure_log=raw_log[:2000] or f"Missing pytest_report.json (exit={exit_code})",
            )
        try:
            data = json.loads(report_path.read_text(encoding="utf-8"))
            summary = data.get("summary", {})
            passed_cnt = int(summary.get("passed", 0))
            failed_cnt = int(summary.get("failed", 0))
            total_cnt = int(summary.get("total", 0))
            failures = [
                {
                    "nodeid": t["nodeid"],
                    "message": str(t.get("call", {}).get("longrepr", ""))[:300],
                }
                for t in data.get("tests", [])
                if t.get("outcome") == "failed"
            ]
            failure_text = "\n".join(f"{f['nodeid']}: {f['message']}" for f in failures)[:3000]
            tr = TestRunResult(
                passed=(exit_code == 0 and failed_cnt == 0),
                test_count=total_cnt,
                tests_passed=passed_cnt,
                tests_failed=failed_cnt,
                coverage_pct=None,
                duration_ms=0,
                failures=failures,
                raw_output=raw_log[:2000],
            )
            return SandboxResult(
                passed=(exit_code == 0 and failed_cnt == 0),
                failure_log=failure_text or (raw_log[:1000] if exit_code != 0 else ""),
                test_result=tr,
            )
        except Exception as exc:
            logger.warning("SandboxRunner: could not parse report (fail-closed): %s", exc)
            return SandboxResult(
                passed=False,
                failure_log=f"Corrupt pytest_report.json: {exc}",
            )

    async def _docker_ok(self) -> bool:
        """Check if Docker daemon is reachable via CLI or Docker SDK ping."""
        if self._docker_available is not None:
            return self._docker_available
        try:
            proc = await asyncio.create_subprocess_exec(
                "docker",
                "info",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            await asyncio.wait_for(proc.wait(), timeout=5)
            self._docker_available = proc.returncode == 0
        except Exception:
            self._docker_available = False

        if not self._docker_available:
            try:
                import docker

                self._docker_available = bool(
                    await asyncio.to_thread(lambda: docker.from_env().ping())
                )
            except Exception:
                self._docker_available = False

        logger.info("SandboxRunner: docker_available=%s", self._docker_available)
        return self._docker_available

    async def _analyze_failure(
        self,
        debugger,
        bundle,
        error: dict,
        failure_log: str,
        current_fix: Fix,
    ) -> RootCauseResult:
        augmented_error = {
            **error,
            "message": f"[SANDBOX FAILURE] {failure_log[:500]}",
            "stack_trace": failure_log[:2000],
            "error_class": error.get("error_class", "test_failure"),
        }
        return await debugger.analyze(bundle, augmented_error)
