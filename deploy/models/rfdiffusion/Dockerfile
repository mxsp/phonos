# Phonos self-hosted RFdiffusion (modelled on the upstream docker/Dockerfile). Needs an NVIDIA GPU.
# Build from deploy/models:  docker build -f rfdiffusion/Dockerfile --build-arg DEVICE=cuda -t phonos/model-rfdiffusion .
FROM nvcr.io/nvidia/pytorch:23.01-py3
ARG DEVICE=cuda
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 https://github.com/RosettaCommons/RFdiffusion.git /opt/RFdiffusion
RUN pip install dgl -f https://data.dgl.ai/wheels/cu113/repo.html && \
    pip install hydra-core pyrsistent e3nn wandb pynvml decorator "fastapi>=0.110" "uvicorn[standard]>=0.29" && \
    pip install /opt/RFdiffusion/env/SE3Transformer && \
    pip install --no-deps /opt/RFdiffusion
WORKDIR /app
COPY common/phonos_server.py rfdiffusion/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
