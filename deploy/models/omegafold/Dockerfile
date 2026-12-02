# Phonos self-hosted OmegaFold. Build from deploy/models:
#   docker build -f omegafold/Dockerfile --build-arg DEVICE=cpu -t phonos/model-omegafold .
FROM python:3.11-slim
ARG DEVICE=cpu
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates && rm -rf /var/lib/apt/lists/*
RUN if [ "$DEVICE" = "cuda" ]; then IDX=https://download.pytorch.org/whl/cu124; else IDX=https://download.pytorch.org/whl/cpu; fi && \
    pip install torch --index-url "$IDX"
RUN pip install "fastapi>=0.110" "uvicorn[standard]>=0.29" "git+https://github.com/HeliXonProtein/OmegaFold.git"
# OmegaFold downloads its weights to $HOME/.cache on first use; keep them in the /cache volume.
ENV HOME=/cache
WORKDIR /app
COPY common/phonos_server.py omegafold/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
