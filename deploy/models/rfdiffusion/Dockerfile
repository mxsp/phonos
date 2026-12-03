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
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: RFdiffusion" \
      org.opencontainers.image.description="De novo protein backbone design" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="BSD-3-Clause AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="rfdiffusion" \
      io.phonos.model.upstream="https://github.com/RosettaCommons/RFdiffusion" \
      io.phonos.license.code="BSD-3-Clause" \
      io.phonos.license.weights="BSD-3-Clause (per upstream; checkpoints have no separate license text)" \
      io.phonos.license.commercial-use="yes" \
      io.phonos.license.terms-url="https://github.com/RosettaCommons/RFdiffusion/blob/main/LICENSE" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=30s --timeout=5s --start-period=30m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
