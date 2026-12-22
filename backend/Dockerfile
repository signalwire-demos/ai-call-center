# Flask Backend Dockerfile
FROM python:3.11-slim

# Set working directory
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y \
    gcc \
    postgresql-client \
    curl \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better caching
COPY requirements.txt .

# Install Python dependencies.
#
# setuptools is upgraded past PYSEC-2026-3447 / CVE-2026-59890 (fixed in
# 83.0.0); python:3.11-slim ships 79.0.1. The flaw (sdist builds on macOS)
# can't affect this image, but the upgrade keeps pip-audit's report clean.
RUN pip install --no-cache-dir --upgrade pip wheel "setuptools>=83" \
    && pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY . .

# Create non-root user
RUN useradd -m -u 1000 appuser && chown -R appuser:appuser /app
USER appuser

# Expose port
EXPOSE 5000

# Health check endpoint
HEALTHCHECK --interval=30s --timeout=10s --start-period=5s --retries=3 \
    CMD curl -f http://localhost:5000/health || exit 1

# Default command. Both compose files override this with the same shape
# (entrypoint.sh + threaded gunicorn); it is kept identical so a bare
# `docker run` of this image behaves like the composed service instead of
# silently serving on a different worker class.
ENTRYPOINT ["sh", "/app/entrypoint.sh"]
CMD ["gunicorn", "--workers", "4", "--threads", "100", "--bind", "0.0.0.0:5000", "--timeout", "120", "wsgi:app"]