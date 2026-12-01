# Phonos self-hosted Boltz-2. Build from services/models:
#   docker build -f boltz2/Dockerfile --build-arg DEVICE=cuda -t phonos/model-boltz2 .
FROM python:3.11-slim
ARG DEVICE=cpu
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 HF_HOME=/cache/huggingface
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates build-essential && rm -rf /var/lib/apt/lists/*
RUN if [ "$DEVICE" = "cuda" ]; then IDX=https://download.pytorch.org/whl/cu124; else IDX=https://download.pytorch.org/whl/cpu; fi && \
    pip install torch --index-url "$IDX"
RUN if [ "$DEVICE" = "cuda" ]; then pip install "boltz[cuda]"; else pip install boltz; fi
RUN pip install "fastapi>=0.110" "uvicorn[standard]>=0.29"
WORKDIR /app
COPY common/phonos_server.py boltz2/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=5s --start-period=60m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
