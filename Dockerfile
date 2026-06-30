FROM python:3.12-slim

# Install system dependencies & security upgrades
RUN apt-get update && apt-get upgrade -y && apt-get install -y --no-install-recommends \
    curl \
    build-essential \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Install Node.js (v22 LTS)
RUN curl -fsSL https://deb.nodesource.com/setup_22.x | bash - \
    && apt-get install -y --no-install-recommends nodejs \
    && rm -rf /var/lib/apt/lists/*

# Install gltf-transform globally
RUN npm install -g @gltf-transform/cli @gltf-transform/core @gltf-transform/extensions @gltf-transform/functions \
    && npm cache clean --force

WORKDIR /app

# Install Python dependencies then remove build tools to reduce attack surface and image size
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt \
    && apt-get purge -y --auto-remove build-essential \
    && rm -rf /var/lib/apt/lists/*

# Copy application files (excluding those in .dockerignore)
COPY . .

# Create non-root user for security
RUN groupadd -r appuser && useradd -r -g appuser -d /app -s /sbin/nologin appuser \
    && chown -R appuser:appuser /app
USER appuser

# Expose port (Cloud Run sets PORT env var)
ENV PYTHONUNBUFFERED=1
ENV PORT=8080
EXPOSE 8080

# Healthcheck for container orchestrators
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD curl -f http://localhost:8080/api/health || exit 1

# Run Gunicorn: 4 workers (CPU-bound conversion), 1 thread per worker, 5-min timeout for large models
CMD ["gunicorn", "--bind", "0.0.0.0:8080", "--workers", "4", "--threads", "1", "--timeout", "300", "main:flask_app"]
