FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Install system deps required for blake3 (rust extension) and general compilation
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential \
    gcc \
    libssl-dev \
    cargo \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first to leverage Docker layer caching
COPY pyproject.toml ./
RUN mkdir -p irb tests && \
    python -m pip install --upgrade pip && \
    python -m pip install --no-cache-dir -e ".[dev,metrics]"

# Remove build tools after pip install to reduce image size
RUN apt-get purge -y --auto-remove build-essential gcc cargo \
    && rm -rf /var/lib/apt/lists/* /tmp/* /var/tmp/*

# Copy application source
COPY . /app

# Create a non-root user for better security
RUN useradd -m appuser && chown -R appuser /app
USER appuser

# Expose metrics port (Prometheus)
EXPOSE 9090

# Default: run the ring bus
CMD ["python", "-m", "irb", "run", "--config", "/app/irb.yaml"]
