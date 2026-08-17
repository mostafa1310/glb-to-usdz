FROM python:3.12-slim

# Pinned so image builds stay reproducible.
ARG KTX_VERSION=4.4.2

# Install system dependencies & security upgrades
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    curl \
    build-essential \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install Node.js (v22 LTS) -- used to decompress Draco / meshopt geometry,
# which the Python toolchain cannot read.
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# KTX-Software provides the `ktx` CLI used to transcode KTX2/Basis textures
# (KHR_texture_basisu) into PNG; neither Pillow nor OpenUSD can read them.
# Without it those textures are dropped with a warning, not a failure.
RUN curl -fsSL -o /tmp/ktx.deb \
      "https://github.com/KhronosGroup/KTX-Software/releases/download/v${KTX_VERSION}/KTX-Software-${KTX_VERSION}-Linux-x86_64.deb" \
    && apt-get update \
    && apt-get install -y --no-install-recommends /tmp/ktx.deb \
    && rm -f /tmp/ktx.deb \
    && rm -rf /var/lib/apt/lists/* \
    && ktx --version

WORKDIR /app

# Node tooling for Draco / meshopt decompression. Installed inside the package
# (not -g) so converter/node/gltf_decompress.mjs resolves its imports from the
# node_modules sitting next to it.
WORKDIR /app/converter/node
COPY converter/node/package.json converter/node/package-lock.json* ./
RUN npm install --omit=dev --no-audit --no-fund \
    && npm cache clean --force
WORKDIR /app

# Install Python dependencies then remove build tools to reduce attack surface
# and image size. requirements.txt pulls in converter/requirements.txt.
COPY requirements.txt ./
COPY converter/requirements.txt ./converter/
RUN pip install --no-cache-dir -r requirements.txt \
    && apt-get purge -y --auto-remove build-essential \
    && rm -rf /var/lib/apt/lists/*

# Copy application files (excluding those in .dockerignore)
COPY . .

# Fail the build here rather than at runtime if the toolchain cannot load.
RUN node converter/node/gltf_decompress.mjs --selftest \
    && python -c "import server.main, converter.worker, converter.preflight, converter.preprocess"

# Create non-root user for security
RUN groupadd -r appuser && useradd -r -g appuser -d /app -s /sbin/nologin appuser \
    && chown -R appuser:appuser /app
USER appuser

# Expose port (Cloud Run and most PaaS set the PORT env var)
ENV PYTHONUNBUFFERED=1
ENV PORT=8080
EXPOSE 8080

# Healthcheck for container orchestrators
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8080/api/health || exit 1

# Run Gunicorn: conversion is CPU-bound, so workers scale with cores rather than
# threads. Keep --threads 1: each request runs its job in a forked child, and
# forking a multi-threaded process risks inheriting locks held by OpenUSD's own
# thread pools -- the worker detects that and falls back to spawning a fresh
# interpreter, which is correct but noticeably slower.
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "4", "--threads", "1", \
     "--timeout", "600", "--max-requests", "200", "--max-requests-jitter", "50", \
     "--preload", "server.main:flask_app"]
