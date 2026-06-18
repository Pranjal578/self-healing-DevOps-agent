# ── Stage 1: Dependency builder ───────────────────────────────────────────────
FROM python:3.12-slim AS builder

WORKDIR /build

# System deps needed to compile some Python packages
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    curl \
    git \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt .

# Install all Python deps into /install.
# We pin to CPU-only PyTorch to keep the image manageable (~3 GB vs ~10 GB
# with CUDA). Remove --extra-index-url if you need GPU support.
RUN pip install --no-cache-dir --prefix=/install \
    --extra-index-url https://download.pytorch.org/whl/cpu \
    -r requirements.txt

# ── Stage 2: Runtime image ────────────────────────────────────────────────────
FROM python:3.12-slim

LABEL org.opencontainers.image.title="Self-Healing DevOps Agent" \
      org.opencontainers.image.description="AI-powered Kubernetes self-healing agent" \
      org.opencontainers.image.source="https://github.com/Pranjal578/self-healing-DevOps-agent"

WORKDIR /app

# Copy installed packages from builder stage
COPY --from=builder /install /usr/local

# Copy application source (no .venv, no data, no .env — see .dockerignore)
COPY app/ ./app/
COPY pyproject.toml requirements.txt ./

# Persistent data directory for ChromaDB vector store
RUN mkdir -p /data/knowledge_base

# Non-root user for security
RUN useradd --no-create-home --shell /bin/bash --uid 1001 agent \
    && chown -R agent:agent /app /data
USER agent

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=10s --start-period=20s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

# Single worker — scale via K8s replicas instead
CMD ["uvicorn", "app.main:app", \
     "--host", "0.0.0.0", \
     "--port", "8000", \
     "--workers", "1", \
     "--log-level", "info"]
