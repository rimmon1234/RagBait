# Production FastAPI & Worker Container Image (Context: apps/api)
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    PATH="/app/.venv/bin:$PATH"

# Install minimal runtime certificates and OpenMP/C++ libs required by ONNX Runtime / httpx / boto3
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Pinned uv binary for deterministic lockfile resolution
COPY --from=ghcr.io/astral-sh/uv:0.6.14 /uv /uvx /usr/local/bin/

# Non-root runtime user
RUN groupadd --gid 10001 appgroup \
    && useradd --uid 10001 --gid 10001 --create-home --shell /usr/sbin/nologin appuser

WORKDIR /app

# 1. Install locked third-party dependencies cleanly (without dev tools or project yet)
COPY pyproject.toml uv.lock .python-version README.md ./
RUN uv sync --frozen --no-dev --no-install-project \
    && rm -rf /root/.cache/uv

# 2. Copy application source & install package
COPY app ./app
RUN uv sync --frozen --no-dev --no-editable \
    && rm -rf /root/.cache/uv

# 3. Provision and cryptographically verify local multilingual-e5-small model & standalone tokenizer
RUN uv run --no-dev --no-sync python -m app.cli.provision_embedding_model \
    && cp -f app/modules/knowledge_base/assets/models/multilingual-e5-small/tokenizer.json \
             app/modules/knowledge_base/assets/tokenizer.json \
    && uv run --no-dev --no-sync python -m app.cli.provision_embedding_model --verify-only \
    && uv run --no-dev --no-sync python -c "from app.modules.knowledge_base.chunking.tokenizer import get_tokenizer; tok = get_tokenizer(); assert tok is not None" \
    && rm -rf /root/.cache \
    && chown -R 10001:10001 /app

USER 10001:10001

# Render injects dynamic $PORT; keep single worker unless RAM telemetry warrants scaling
CMD ["sh", "-c", "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --workers 1"]
