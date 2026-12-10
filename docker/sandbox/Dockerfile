# DARA — Docker Sandbox Dockerfile
# Minimal Python image by default for isolated test execution;
# pass --build-arg INSTALL_POLYGLOT=true to also include Node.js and Go runtimes.
# No network, non-root user, restricted resources.

FROM python:3.11-slim

ARG INSTALL_POLYGLOT=false

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

# Install git/patch for clean diff application and minimal test/security tooling.
# Version specifiers MUST be quoted so POSIX /bin/sh does not treat '>=' as redirection.
RUN apt-get update && apt-get install -y --no-install-recommends git patch \
    && if [ "${INSTALL_POLYGLOT}" = "true" ]; then \
         apt-get install -y --no-install-recommends nodejs npm golang-go; \
       fi \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir \
       "pytest>=8.0.0" \
       "pytest-timeout>=2.3.0" \
       "pytest-cov>=5.0.0" \
       "pytest-json-report>=1.5.0" \
       "ruff>=0.4.0" \
       "bandit>=1.7.9"

# Security: run as non-root with writable /app workspace for reports
RUN groupadd -r dara && useradd -r -g dara -m dara \
    && mkdir -p /app && chown -R dara:dara /app

WORKDIR /app

USER dara

CMD ["python", "-m", "pytest", "tests/", "-x", "--tb=short", "--json-report", "--json-report-file=/app/pytest_report.json", "--timeout=30", "-q"]
