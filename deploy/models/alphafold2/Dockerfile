# Phonos self-hosted AlphaFold2 through ColabFold. Build from deploy/models:
#   docker build -f alphafold2/Dockerfile --build-arg DEVICE=cpu -t phonos/model-alphafold2 .
FROM python:3.11-slim
ARG DEVICE=cpu
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 XLA_PYTHON_CLIENT_PREALLOCATE=false TF_FORCE_UNIFIED_MEMORY=1
RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates && rm -rf /var/lib/apt/lists/*
RUN pip install "colabfold[alphafold] @ git+https://github.com/sokrypton/ColabFold" "fastapi>=0.110" "uvicorn[standard]>=0.29" && \
    if [ "$DEVICE" = "cuda" ]; then pip install --upgrade "jax[cuda12]"; fi
# ColabFold keeps the AlphaFold2 parameters (~3.5 GB) under $HOME/.cache/colabfold; keep them in the volume.
ENV HOME=/cache
WORKDIR /app
COPY common/phonos_server.py alphafold2/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=40m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
