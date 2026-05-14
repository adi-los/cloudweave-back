# ── Stage 0: Helm provider ───────────────────────────────────────────────────
FROM alpine/helm:3.14.4 AS helm-provider

# ── Stage 1: dependency builder ──────────────────────────────────────────────
FROM python:3.12-slim AS builder

WORKDIR /build

# Install build tools needed for psycopg2-binary, cryptography, etc.
RUN apt-get update && apt-get install -y --no-install-recommends \
    gcc libpq-dev \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements and install into an isolated prefix
COPY requirements.txt .
RUN pip install --no-cache-dir --prefix=/install -r requirements.txt


# ── Stage 2: runtime ─────────────────────────────────────────────────────────
FROM python:3.12-slim AS runtime

WORKDIR /app

# Runtime libs only (psycopg2-binary needs libpq)
RUN apt-get update && apt-get install -y --no-install-recommends \
    libpq5 curl wget git \
    && rm -rf /var/lib/apt/lists/*

# Install Helm from the provider stage (fastest and most reliable)
COPY --from=helm-provider /usr/bin/helm /usr/local/bin/helm

# Copy installed packages from builder
COPY --from=builder /install /usr/local

# Copy application source (exclude .venv, __pycache__, .env)
COPY alerts/     ./alerts/
COPY api/        ./api/
COPY app/        ./app/
COPY core/       ./core/
COPY models/     ./models/
COPY services/   ./services/
COPY main.py     ./main.py

# Non-root user for security
RUN useradd -m -u 1001 appuser && chown -R appuser:appuser /app
USER appuser

# Data directory for cluster JSON store
RUN mkdir -p /app/data

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8000/health || exit 1

CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8000"]
