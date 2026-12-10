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
    acceptance_expr = next(p["targets"][0]["expr"] for p in overview["panels"] if p.get("id") == 5)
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


def test_polyglot_sandbox_and_sibling_mount_resolution(tmp_path: Path):
    from types import SimpleNamespace
    from unittest.mock import patch

    from validation.sandbox_runner import SandboxRunner, normalize_language

    assert normalize_language("py") == "python"
    assert normalize_language("js") == "node"
    assert normalize_language("typescript") == "typescript"
    assert normalize_language("golang") == "go"

    runner = SandboxRunner(repo_path=str(tmp_path))
    img_py, cmd_py, json_py, repro_py, _ = runner._build_execution_plan("python")
    assert "dara-sandbox" in img_py
    assert json_py is True
    assert repro_py == "_dara_repro_test.py"
    assert "pytest" in " ".join(cmd_py)

    img_ts, cmd_ts, json_ts, repro_ts, _ = runner._build_execution_plan("typescript")
    assert "node" in img_ts
    assert json_ts is False
    assert repro_ts == "_dara_repro.test.mjs"
    assert "tsc --noEmit" in " ".join(cmd_ts)

    img_go, cmd_go, json_go, repro_go, _ = runner._build_execution_plan("go")
    assert "golang" in img_go
    assert json_go is False
    assert repro_go == "_dara_repro_test.go"
    assert "go test" in " ".join(cmd_go)

    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    sub_dir = shared_dir / "dara_docker_sandbox_abc"
    sub_dir.mkdir()
    fake_settings = SimpleNamespace(
        sandbox_shared_dir=str(shared_dir),
        sandbox_host_dir="/host/project/.dara_sandbox",
    )
    with patch("validation.sandbox_runner.get_settings", return_value=fake_settings):
        host_bind, can_bind = runner._resolve_host_bind_path(str(sub_dir))
    assert can_bind is True
    assert host_bind == "/host/project/.dara_sandbox/dara_docker_sandbox_abc"

    fake_settings_no_mount = SimpleNamespace(
        sandbox_shared_dir=str(shared_dir),
        sandbox_host_dir="",
    )
    with (
        patch("validation.sandbox_runner.get_settings", return_value=fake_settings_no_mount),
        patch("docker.from_env", side_effect=RuntimeError("no container socket match")),
    ):
        host_bind2, can_bind2 = runner._resolve_host_bind_path(str(sub_dir))
    assert can_bind2 is False
    assert host_bind2 is None


def test_compose_workers_mount_docker_socket_and_shared_sandbox():
    for compose_name in ("docker-compose.dev.yml", "docker-compose.prod.yml"):
        data = yaml.safe_load((ROOT / compose_name).read_text(encoding="utf-8"))
        for svc_name in ("api", "celery_worker"):
            svc = data["services"][svc_name]
            vols = " ".join(str(v) for v in svc.get("volumes", []))
            assert "/var/run/docker.sock:/var/run/docker.sock" in vols
            assert "/var/lib/dara/sandbox" in vols
            assert svc["environment"]["SANDBOX_SHARED_DIR"] == "/var/lib/dara/sandbox"


@pytest.mark.asyncio
async def test_llm_router_uses_google_genai_without_deprecated_sdk():
    from types import SimpleNamespace
    from unittest.mock import MagicMock, patch

    from config.llm_router import LLMRouter

    fake_settings = SimpleNamespace(
        groq_api_key="gsk_test",
        groq_model="llama-3.3-70b-versatile",
        google_api_key="AIza_test_key",
        gemini_flash_model="gemini-1.5-flash",
        gemini_pro_model="gemini-1.5-pro",
        ollama_base_url="http://localhost:11434",
        ollama_model="deepseek-coder-v2:16b",
        llm_mode="groq",
        llm_cache_ttl_seconds=0,
    )
    fake_client = MagicMock()
    fake_client.models.generate_content.return_value = SimpleNamespace(text="gemini-ok")

    with patch("config.llm_router.genai.Client", return_value=fake_client):
        router = LLMRouter(settings=fake_settings)
        out = await router._call_provider("gemini_flash", "fix bug", "sys", 0.1, 128)
    assert out == "gemini-ok"
    fake_client.models.generate_content.assert_called_once()


def test_nginx_uses_docker_embedded_dns_resolver():
    nginx_cfg = (ROOT / "artisan-admin" / "nginx.conf").read_text(encoding="utf-8")
    assert "resolver 127.0.0.11" in nginx_cfg
    assert 'set $api_upstream "api:8000";' in nginx_cfg
    assert "proxy_pass http://$api_upstream;" in nginx_cfg
    assert "proxy_pass http://api:8000;" not in nginx_cfg


def test_api_dockerfile_uses_cpu_torch_and_hf_cache():
    dockerfile = (ROOT / "docker" / "api" / "Dockerfile").read_text(encoding="utf-8")
    assert "https://download.pytorch.org/whl/cpu" in dockerfile
    assert "HF_HOME=/home/dara/.cache/huggingface" in dockerfile


def test_compose_worker_concurrency_and_hf_cache():
    for compose_name in ("docker-compose.dev.yml", "docker-compose.prod.yml"):
        data = yaml.safe_load((ROOT / compose_name).read_text(encoding="utf-8"))
        worker = data["services"]["celery_worker"]
        cmd = " ".join(str(x) for x in worker["command"])
        assert "--concurrency=" in cmd
        assert "hf_cache" in data.get("volumes", {})


def test_review_result_coerces_structured_issue_dicts():
    from api.models.agent_schemas import ReviewResult

    res = ReviewResult(
        quality_score=0.75,
        correctness_passes=True,
        security_passes=True,
        overall_recommendation="approve_with_comments",
        rejection_reason=None,
        reviewer_notes="ok",
        issues=[
            {"type": "correctness", "description": "Edge case missing"},
            {"message": "Add unit test"},
            "plain string issue",
        ],
    )
    assert res.issues == [
        "[correctness] Edge case missing",
        "Add unit test",
        "plain string issue",
    ]
