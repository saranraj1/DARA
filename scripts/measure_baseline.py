"""
scripts/measure_baseline.py
===========================
DARA Engineering Wedge Quantitative Baseline Collector (Phase EW-0).

Collects repository, test/coverage, frontend bundle, Docker image, and optional
live API/container runtime metrics into a versioned JSON scorecard.

Usage:
    poetry run python scripts/measure_baseline.py
    poetry run python scripts/measure_baseline.py --live
    poetry run python scripts/measure_baseline.py --skip-pytest --output artifacts/measurements/quick.json
"""

from __future__ import annotations

import argparse
import json
import math
import re
import subprocess
import sys
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUTPUT = REPO_ROOT / "artifacts" / "measurements" / "baseline_ew0.json"
UI_DIST_ASSETS = REPO_ROOT / "artisan-admin" / "dist" / "assets"
TARGET_IMAGES = ("dara-api:latest", "dara-sandbox:latest", "dara-admin-ui:latest")


def _run(
    cmd: list[str], cwd: Path = REPO_ROOT, timeout: int = 600
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def collect_git_metadata() -> dict[str, Any]:
    """Return current branch, commit SHA, and clean-tree boolean."""
    sha_res = _run(["git", "rev-parse", "HEAD"], timeout=15)
    branch_res = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], timeout=15)
    status_res = _run(["git", "status", "--short"], timeout=15)
    dirty_lines = [ln for ln in status_res.stdout.splitlines() if ln.strip()]
    return {
        "git_sha": sha_res.stdout.strip() if sha_res.returncode == 0 else None,
        "git_branch": branch_res.stdout.strip() if branch_res.returncode == 0 else None,
        "dirty_files_count": len(dirty_lines),
        "working_tree_clean": len(dirty_lines) == 0,
    }


def collect_pytest_baseline(skip: bool = False) -> dict[str, Any]:
    """Run pytest with JSON + coverage reports and return structured metrics."""
    if skip:
        return {"skipped": True}

    with tempfile.TemporaryDirectory(prefix="dara_ew0_cov_") as tmp:
        cov_json = Path(tmp) / "coverage.json"
        report_json = Path(tmp) / "pytest_report.json"
        cmd = [
            sys.executable,
            "-m",
            "pytest",
            "tests/",
            "--cov=.",
            "--cov-config=.coveragerc",
            f"--cov-report=json:{cov_json}",
            "--json-report",
            f"--json-report-file={report_json}",
            "--tb=short",
            "-q",
        ]
        started = time.perf_counter()
        proc = _run(cmd, timeout=900)
        elapsed_s = round(time.perf_counter() - started, 2)

        passed = failed = errors = skipped = 0
        if report_json.exists():
            rep = json.loads(report_json.read_text(encoding="utf-8"))
            summary = rep.get("summary", {})
            passed = int(summary.get("passed", 0))
            failed = int(summary.get("failed", 0))
            errors = int(summary.get("error", 0))
            skipped = int(summary.get("skipped", 0))
        else:
            m = re.search(r"(\d+)\s+passed", proc.stdout)
            if m:
                passed = int(m.group(1))

        cov_pct: float | None = None
        module_cov: dict[str, float] = {}
        if cov_json.exists():
            cov_data = json.loads(cov_json.read_text(encoding="utf-8"))
            totals = cov_data.get("totals", {})
            raw_pct = totals.get("percent_covered")
            if isinstance(raw_pct, (int, float)):
                cov_pct = round(float(raw_pct), 2)
            files = cov_data.get("files", {})
            for key in (
                "output/github_pr.py",
                "validation/sandbox_runner.py",
                "validation/static_analyzer.py",
                "validation/engine.py",
                "monitoring/metrics.py",
                "api/routers/webhooks.py",
                "api/routers/admin.py",
                "storage/postgres.py",
            ):
                norm_key = key.replace("/", "\\")
                entry = files.get(key) or files.get(norm_key)
                if entry and isinstance(
                    entry.get("summary", {}).get("percent_covered"), (int, float)
                ):
                    module_cov[key] = round(float(entry["summary"]["percent_covered"]), 2)

        return {
            "skipped": False,
            "exit_code": proc.returncode,
            "duration_s": elapsed_s,
            "passed": passed,
            "failed": failed,
            "errors": errors,
            "skipped_tests": skipped,
            "coverage_pct": cov_pct,
            "key_module_coverage_pct": module_cov,
        }


def collect_frontend_bundle(build_if_missing: bool = False) -> dict[str, Any]:
    """Measure built Vite asset sizes in artisan-admin/dist/assets."""
    if build_if_missing or not UI_DIST_ASSETS.exists():
        npm_bin = "npm.cmd" if sys.platform.startswith("win") else "npm"
        build_res = _run([npm_bin, "run", "build"], cwd=REPO_ROOT / "artisan-admin", timeout=300)
        if build_res.returncode != 0:
            return {
                "dist_present": False,
                "build_exit_code": build_res.returncode,
                "error": (build_res.stderr or build_res.stdout)[-400:],
            }

    js_files = sorted(UI_DIST_ASSETS.glob("*.js")) if UI_DIST_ASSETS.exists() else []
    css_files = sorted(UI_DIST_ASSETS.glob("*.css")) if UI_DIST_ASSETS.exists() else []
    if not js_files:
        return {"dist_present": False, "ui_chunk_count": 0, "ui_entry_kb": None}

    entry_candidates = [f for f in js_files if f.name.startswith("index-")]
    entry_file = (
        entry_candidates[0] if entry_candidates else max(js_files, key=lambda p: p.stat().st_size)
    )
    total_js_bytes = sum(f.stat().st_size for f in js_files)
    total_css_bytes = sum(f.stat().st_size for f in css_files)

    return {
        "dist_present": True,
        "ui_entry_file": entry_file.name,
        "ui_entry_kb": round(entry_file.stat().st_size / 1024, 2),
        "ui_chunk_count": len(js_files),
        "ui_total_js_kb": round(total_js_bytes / 1024, 2),
        "ui_total_css_kb": round(total_css_bytes / 1024, 2),
    }


def collect_docker_images() -> dict[str, Any]:
    """Inspect local DARA Docker image tags and sizes."""
    res = _run(["docker", "images", "--format", "{{json .}}"], timeout=20)
    if res.returncode != 0:
        return {"docker_available": False, "images": {}}

    found: dict[str, str] = {}
    for line in res.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        ref = f"{row.get('Repository')}:{row.get('Tag')}"
        if ref in TARGET_IMAGES or row.get("Repository", "").startswith("dara-"):
            found[ref] = str(row.get("Size", ""))

    return {"docker_available": True, "image_sizes": found}


def _percentile_ms(samples: list[float], pct: float) -> float:
    if not samples:
        return 0.0
    ordered = sorted(samples)
    rank = max(0, min(math.ceil((pct / 100.0) * len(ordered)) - 1, len(ordered) - 1))
    return round(ordered[rank], 2)


def collect_live_runtime(api_base: str, iterations: int = 5) -> dict[str, Any]:
    """Measure live Docker RSS and API endpoint p50/p95 latencies."""
    stats_res = _run(["docker", "stats", "--no-stream", "--format", "{{json .}}"], timeout=30)
    containers: list[dict[str, str]] = []
    if stats_res.returncode == 0:
        for line in stats_res.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError:
                continue
            name = str(row.get("Name", ""))
            if name.startswith("dara"):
                containers.append(
                    {
                        "name": name,
                        "cpu": str(row.get("CPUPerc", "")),
                        "mem_usage": str(row.get("MemUsage", "")),
                        "mem_pct": str(row.get("MemPerc", "")),
                    }
                )

    headers: dict[str, str] = {}
    try:
        sys.path.insert(0, str(REPO_ROOT))
        from config.settings import get_settings

        admin_key = (getattr(get_settings(), "admin_api_key", "") or "").strip()
        if admin_key:
            headers["X-Admin-Token"] = admin_key
    except Exception:
        pass

    endpoints = ["/health", "/api/v1/admin/stats", "/api/v1/admin/errors?limit=20"]
    api_latencies: dict[str, Any] = {}
    try:
        with httpx.Client(base_url=api_base.rstrip("/"), timeout=15.0, trust_env=False) as client:
            for ep in endpoints:
                samples: list[float] = []
                statuses: list[int] = []
                for _ in range(iterations):
                    t0 = time.perf_counter()
                    resp = client.get(ep, headers=headers)
                    samples.append((time.perf_counter() - t0) * 1000.0)
                    statuses.append(resp.status_code)
                api_latencies[ep] = {
                    "statuses": sorted(set(statuses)),
                    "p50_ms": _percentile_ms(samples, 50),
                    "p95_ms": _percentile_ms(samples, 95),
                }
    except Exception as exc:
        api_latencies["error"] = f"Live API unreachable ({type(exc).__name__})"

    return {
        "live_checked": True,
        "dara_containers": containers,
        "api_latency_ms": api_latencies,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Capture DARA Phase EW quantitative scorecard.")
    parser.add_argument(
        "--phase", default="EW-0", help="Phase identifier for scorecard (e.g. EW-0, EW-1)"
    )
    parser.add_argument("--output", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--skip-pytest", action="store_true", help="Skip running full pytest suite")
    parser.add_argument(
        "--build-ui", action="store_true", help="Rebuild artisan-admin bundle first"
    )
    parser.add_argument(
        "--live", action="store_true", help="Also probe live Docker containers and API"
    )
    parser.add_argument("--api-base", default="http://localhost:8000")
    args = parser.parse_args(argv)

    scorecard: dict[str, Any] = {
        "phase": args.phase,
        "captured_at_utc": datetime.now(UTC).isoformat(),
        "git": collect_git_metadata(),
        "tests": collect_pytest_baseline(skip=args.skip_pytest),
        "frontend": collect_frontend_bundle(build_if_missing=args.build_ui),
        "docker": collect_docker_images(),
        "live": collect_live_runtime(args.api_base) if args.live else {"live_checked": False},
    }

    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(scorecard, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote baseline scorecard to {args.output}")
    print(json.dumps(scorecard, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
