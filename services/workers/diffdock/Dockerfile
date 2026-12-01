# DiffDock worker (Redis job consumer).
# Build context is services/:  docker build -f workers/diffdock/Dockerfile -t phonos/diffdock-worker .

FROM continuumio/miniconda3:latest

# Set working directory
WORKDIR /app

# Install system dependencies
RUN apt-get update && apt-get install -y \
    build-essential \
    git \
    wget \
    && rm -rf /var/lib/apt/lists/*

# Copy requirements first for better caching
COPY workers/diffdock/requirements.txt .

# Install Python dependencies
RUN pip install --no-cache-dir -r requirements.txt

# Copy application code
COPY common/ common/
COPY workers/diffdock/worker.py .

# Copy DiffDock setup script
COPY workers/diffdock/setup_diffdock.sh .
RUN chmod +x setup_diffdock.sh

# Create necessary directories
RUN mkdir -p /app/output /app/cache /opt/DiffDock

# Environment variables
ENV PYTHONUNBUFFERED=1
ENV WORKER_TYPE=type-3
ENV WORKER_ID=publisher-node-type-3
ENV DIFFDOCK_INSTALL_DIR=/opt/DiffDock
ENV DIFFDOCK_CONDA_ENV=diffdock

# Note: DiffDock installation should be done during deployment
# or in a derived image. Run setup_diffdock.sh to install DiffDock.

# Health check
HEALTHCHECK --interval=30s --timeout=10s --start-period=60s --retries=3 \
    CMD python -c "import redis; r=redis.Redis(host='${REDIS_HOST}', port=${REDIS_PORT}); r.ping()" || exit 1

# Run the worker
CMD ["python", "worker.py"]
