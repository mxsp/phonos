# Phonos self-hosted ESMFold. Build from services/models:
#   docker build -f esmfold/Dockerfile --build-arg DEVICE=cpu -t phonos/model-esmfold .
FROM python:3.11-slim
ARG DEVICE=cpu
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 HF_HOME=/cache/huggingface
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/*
RUN if [ "$DEVICE" = "cuda" ]; then IDX=https://download.pytorch.org/whl/cu124; else IDX=https://download.pytorch.org/whl/cpu; fi && \
    pip install torch --index-url "$IDX"
RUN pip install "transformers>=4.44,<5" accelerate "fastapi>=0.110" "uvicorn[standard]>=0.29"
WORKDIR /app
COPY common/phonos_server.py esmfold/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
