# DARA — Docker Sandbox Dockerfile
# Minimal Python image for isolated test execution.
# No network, non-root user, restricted resources.

FROM python:3.11-slim

# Install git/patch for clean diff application and minimal test/security tooling
RUN apt-get update && apt-get install -y --no-install-recommends git patch \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir \
       pytest>=8.0.0 \
       pytest-timeout>=2.3.0 \
       pytest-cov>=5.0.0 \
       pytest-json-report>=1.5.0 \
       ruff>=0.4.0 \
       bandit>=1.7.9

# Security: run as non-root
RUN groupadd -r dara && useradd -r -g dara -m dara

WORKDIR /app

USER dara

CMD ["python", "-m", "pytest", "tests/", "-x", "--tb=short", "--json-report", "--json-report-file=/app/pytest_report.json", "--timeout=30", "-q"]
