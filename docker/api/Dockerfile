FROM docker:27-cli AS dockercli

FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    POETRY_VIRTUALENVS_CREATE=false \
    POETRY_NO_INTERACTION=1

WORKDIR /app

COPY --from=dockercli /usr/local/bin/docker /usr/local/bin/docker

RUN apt-get update && apt-get install -y --no-install-recommends \
    git \
    curl \
    patch \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir "poetry>=1.8.0" "poetry-plugin-export>=1.8.0"

COPY pyproject.toml poetry.lock* ./
RUN poetry config virtualenvs.create false \
    && poetry export --only main --without-hashes -f requirements.txt -o /tmp/requirements.txt \
    && TORCH_REQ=$(grep -E '^torch==' /tmp/requirements.txt | grep -v 'darwin' | head -n1 | cut -d';' -f1 | tr -d ' ') \
    && grep -vE '^(nvidia-|cuda-|triton|torch==)' /tmp/requirements.txt > /tmp/requirements-cpu.txt \
    && pip install --no-cache-dir --index-url https://download.pytorch.org/whl/cpu "${TORCH_REQ:-torch>=2.7.0}" \
    && pip install --no-cache-dir -r /tmp/requirements-cpu.txt \
    && rm -rf /tmp/requirements.txt /tmp/requirements-cpu.txt /root/.cache/pypoetry /root/.cache/pip

COPY . .

ENV PYTHONPATH=/app \
    HF_HOME=/home/dara/.cache/huggingface \
    TOKENIZERS_PARALLELISM=false

RUN useradd -m -u 10001 dara \
    && mkdir -p /var/lib/dara/repos /var/lib/dara/sandbox /app/logs /app/exports /home/dara/.cache/huggingface \
    && chown -R dara:dara /app /var/lib/dara /home/dara/.cache

USER dara

EXPOSE 8000

CMD ["uvicorn", "api.main:app", "--host", "0.0.0.0", "--port", "8000"]
