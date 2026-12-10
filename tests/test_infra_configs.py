"""
Regression tests for Dockerfiles, Compose profiles, Prometheus/Grafana dashboards,
and GitHub Actions CI workflow.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent


def test_dockerignore_protects_secrets_and_native_deps():
    root_di = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    ui_di = (ROOT / "artisan-admin" / ".dockerignore").read_text(encoding="utf-8").splitlines()

    assert ".env" in root_di
    assert ".venv" in root_di
    assert ".git" in root_di
    assert "artisan-admin/node_modules" in root_di

    assert "node_modules" in ui_di
    assert "dist" in ui_di


def test_sandbox_dockerfile_quotes_version_specifiers():
    content = (ROOT / "docker" / "sandbox" / "Dockerfile").read_text(encoding="utf-8")
    # Every pip package constraint >= must be inside quotes so /bin/sh never redirects stdout
    unquoted = re.findall(r"(?m)^\s*[A-Za-z0-9_.-]+>=[0-9.]+\s*\\?$", content)
    assert unquoted == [], f"Unquoted '>=' shell redirection risk in Dockerfile: {unquoted}"


@pytest.mark.parametrize("compose_name", ["docker-compose.dev.yml", "docker-compose.prod.yml"])
def test_compose_services_healthchecks_and_migrations(compose_name: str):
    data = yaml.safe_load((ROOT / compose_name).read_text(encoding="utf-8"))
    services = data["services"]

    # Qdrant image has no curl; healthcheck must not rely on curl
    qdrant_hc = " ".join(str(x) for x in services["qdrant"]["healthcheck"]["test"])
    assert "curl" not in qdrant_hc
    assert "/dev/tcp/" in qdrant_hc

    # Neo4j uses Neo4j 5 server.memory settings and adequate startup grace
    neo_env = services["neo4j"]["environment"]
    assert not any(k.startswith("NEO4J_dbms_memory_") for k in neo_env)
    assert "NEO4J_server_memory_heap_max__size" in neo_env
    start_sec = int(str(services["neo4j"]["healthcheck"]["start_period"]).rstrip("s"))
    assert start_sec >= 60

    # Migrate & sandbox services wired cleanly
    assert "migrate" in services
    assert "alembic" in " ".join(services["migrate"]["command"])
    assert "sandbox" in services
    assert "sandbox" in services["sandbox"]["profiles"]

    # API & Celery worker wait on migration completion
    assert services["api"]["depends_on"]["migrate"]["condition"] == "service_completed_successfully"
    assert (
        services["celery_worker"]["depends_on"]["migrate"]["condition"]
        == "service_completed_successfully"
    )

    if compose_name == "docker-compose.prod.yml":
        for svc in ("migrate", "api", "celery_worker", "celery_beat"):
            env = services[svc]["environment"]
            assert "ADMIN_PASSWORD" in env
            assert "ADMIN_API_KEY" in env
            assert "JWT_SECRET" in env


def test_prometheus_and_grafana_configs_aligned():
    for prom_path in (ROOT / "prometheus.yml", ROOT / "docker" / "prometheus" / "prometheus.yml"):
        prom = yaml.safe_load(prom_path.read_text(encoding="utf-8"))
        jobs = {j["job_name"]: j for j in prom["scrape_configs"]}
        assert "dara_api" in jobs
        assert jobs["dara_api"]["metrics_path"] == "/api/v1/metrics"
        assert "api:8000" in jobs["dara_api"]["static_configs"][0]["targets"]
        # Redis RESP port must not be scraped as Prometheus HTTP target
        assert "redis" not in jobs

    for ds_path in (
        ROOT / "grafana" / "provisioning" / "datasources" / "prometheus.yml",
        ROOT / "docker" / "grafana" / "datasources" / "prometheus.yml",
    ):
        ds = yaml.safe_load(ds_path.read_text(encoding="utf-8"))
        assert ds["datasources"][0]["uid"] == "prometheus"
        assert ds["datasources"][0]["url"] == "http://prometheus:9090"


def test_grafana_dashboards_promql_and_metric_names():
    from prometheus_client import generate_latest

    import monitoring.metrics  # noqa: F401 — ensure all DARA metrics are registered

    exported_text = generate_latest().decode("utf-8")

    for dash_path in (ROOT / "grafana" / "dashboards").glob("*.json"):
        dash = json.loads(dash_path.read_text(encoding="utf-8"))
        for panel in dash["panels"]:
            if panel.get("type") == "row":
                continue
            assert panel.get("datasource", {}).get("uid") == "prometheus", (
                f"{dash_path.name} panel {panel.get('id')} missing prometheus datasource uid"
            )
            for target in panel.get("targets", []):
                expr = target.get("expr", "")
                for metric in re.findall(r"\bdara_[a-z0-9_]+\b", expr):
                    # Histogram _bucket suffix maps to base metric name in HELP lines
                    base_metric = metric[:-7] if metric.endswith("_bucket") else metric
                    assert base_metric in exported_text, (
                        f"{dash_path.name} references unknown metric '{metric}'"
                    )

    overview = json.loads(
        (ROOT / "grafana" / "dashboards" / "dara_overview.json").read_text(encoding="utf-8")
    )
    acceptance_expr = next(
        p["targets"][0]["expr"] for p in overview["panels"] if p.get("id") == 5
    )
    assert 'sum(increase(dara_hitl_decisions_total{action="approve"}' in acceptance_expr
    assert "clamp_min" in acceptance_expr


def test_ci_workflow_has_fork_safe_envs_and_all_compose_profiles():
    ci = yaml.safe_load((ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8"))
    jobs = ci["jobs"]

    # Unit tests & env validation must provide stub keys without requiring secrets
    assert jobs["unit-tests"]["env"]["GROQ_API_KEY"]
    assert "secrets." not in str(jobs["unit-tests"]["env"]["GROQ_API_KEY"])
    assert jobs["env-validation"]["env"]["GROQ_API_KEY"]
    assert "secrets." not in str(jobs["env-validation"]["env"]["GROQ_API_KEY"])

    # Codecov upload runs inside unit-tests where coverage.xml is generated
    ut_steps = [s.get("uses", "") for s in jobs["unit-tests"]["steps"]]
    assert any("codecov/codecov-action" in u for u in ut_steps)

    infra_steps_text = "\n".join(str(s.get("run", "")) for s in jobs["infra-validation"]["steps"])
    assert "--profile app" in infra_steps_text
    assert "--profile logging" in infra_steps_text
    assert "--profile sandbox" in infra_steps_text
    assert "docker buildx build --check" in infra_steps_text


def test_alembic_env_registers_models_in_sys_modules():
    env_text = (ROOT / "migrations" / "env.py").read_text(encoding="utf-8")
    assert "sys.modules[_models_mod.__name__]" in env_text
