"""Unit tests for scripts/measure_baseline.py."""

from __future__ import annotations

import json
from pathlib import Path

from scripts import measure_baseline


def test_percentile_ms_calculates_nearest_rank() -> None:
    assert measure_baseline._percentile_ms([], 95) == 0.0
    assert measure_baseline._percentile_ms([10.0, 20.0, 30.0, 40.0, 50.0], 50) == 30.0
    assert measure_baseline._percentile_ms([10.0, 20.0, 30.0, 40.0, 50.0], 95) == 50.0


def test_collect_frontend_bundle_from_tmp_assets(tmp_path: Path, monkeypatch) -> None:
    assets_dir = tmp_path / "assets"
    assets_dir.mkdir(parents=True)
    (assets_dir / "index-abc123.js").write_bytes(b"x" * 2048)
    (assets_dir / "chunk-def456.js").write_bytes(b"y" * 1024)
    (assets_dir / "index-abc123.css").write_bytes(b"z" * 512)

    monkeypatch.setattr(measure_baseline, "UI_DIST_ASSETS", assets_dir)
    res = measure_baseline.collect_frontend_bundle(build_if_missing=False)
    assert res["dist_present"] is True
    assert res["ui_entry_file"] == "index-abc123.js"
    assert res["ui_entry_kb"] == 2.0
    assert res["ui_chunk_count"] == 2
    assert res["ui_total_js_kb"] == 3.0
    assert res["ui_total_css_kb"] == 0.5


def test_measure_baseline_main_writes_scorecard(tmp_path: Path, monkeypatch) -> None:
    out_file = tmp_path / "measurements" / "baseline_ew0.json"
    monkeypatch.setattr(
        measure_baseline,
        "collect_docker_images",
        lambda: {"docker_available": False, "image_sizes": {}},
    )
    monkeypatch.setattr(
        measure_baseline,
        "collect_frontend_bundle",
        lambda build_if_missing=False: {
            "dist_present": True,
            "ui_entry_kb": 306.05,
            "ui_chunk_count": 6,
        },
    )
    rc = measure_baseline.main(["--skip-pytest", "--output", str(out_file)])
    assert rc == 0
    payload = json.loads(out_file.read_text(encoding="utf-8"))
    assert payload["phase"] == "EW-0"
    assert payload["tests"]["skipped"] is True
    assert payload["frontend"]["ui_entry_kb"] == 306.05
    assert payload["live"]["live_checked"] is False
