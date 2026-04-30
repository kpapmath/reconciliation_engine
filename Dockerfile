# ────────────────────────────────────────────────────────────────────
# Stage 1 – dependency builder
# ────────────────────────────────────────────────────────────────────
FROM python:3.11-slim AS builder

WORKDIR /build

# Install only what is needed to compile wheels
RUN apt-get update && apt-get install -y --no-install-recommends gcc && \
    rm -rf /var/lib/apt/lists/*

COPY requirements.txt .
RUN pip install --upgrade pip && \
    pip install --prefix=/install --no-cache-dir -r requirements.txt


# ────────────────────────────────────────────────────────────────────
# Stage 2 – runtime image
# ────────────────────────────────────────────────────────────────────
FROM python:3.11-slim AS runtime

LABEL org.opencontainers.image.title="Broker Trades Reconciliation Engine" \
      org.opencontainers.image.description="Reconciles internal trades against broker confirmations" \
      org.opencontainers.image.version="1.0.0"

# Non-root user for security
RUN useradd --create-home --shell /bin/bash recon
WORKDIR /app

# Copy installed packages from builder
COPY --from=builder /install /usr/local

# Copy application source
COPY main.py .
COPY src/ ./src/

# Data files are mounted at runtime via docker-compose volumes.
# We create placeholder directories so the paths always exist.
RUN mkdir -p /data /app/output && chown -R recon:recon /app /data

USER recon

# Output directory is a Docker volume so logs survive container restarts
VOLUME ["/app/output"]

# Default command — can be overridden via docker-compose or docker run
ENTRYPOINT ["python", "main.py"]
CMD ["--trades", "/data/internal_trades.xlsx", \
     "--confirmations", "/data/external_confirmations.xlsx"]

