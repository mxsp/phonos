# Phonos self-hosted RFdiffusion (PyTorch 2.4 + CUDA 12.4 + DGL 2.4.0). Needs an NVIDIA GPU (Ampere/Ada/Hopper).
# Build from deploy/models:  docker build -f rfdiffusion/Dockerfile --build-arg DEVICE=cuda -t phonos/model-rfdiffusion .
FROM python:3.11-slim
ARG DEVICE=cuda
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD=1
RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates bzip2 libgomp1 && rm -rf /var/lib/apt/lists/*
# DGL 2.4.0 CUDA 12.4 binaries are paired with PyTorch 2.4.x; data.dgl.ai is no longer reachable,
# so fetch the official relocatable dglteam conda package (SHA-256 verified) directly into site-packages.
RUN pip install "torch==2.4.1" --index-url https://download.pytorch.org/whl/cu124 && \
    pip install "numpy<2" scipy networkx psutil requests tqdm pydantic "torchdata==0.8.0" \
        pandas pyyaml \
        hydra-core pyrsistent "e3nn==0.5.1" wandb pynvml decorator \
        "fastapi>=0.110" "uvicorn[standard]>=0.29"
RUN curl -fsSL https://conda.anaconda.org/dglteam/label/th24_cu124/linux-64/dgl-2.4.0.th24.cu124-py311_0.tar.bz2 -o /tmp/dgl.tar.bz2 && \
    echo "59239b538a61cd85b7396b9ba7d902ec0d4a58d771fadfbb28c9166b3f5b11b4  /tmp/dgl.tar.bz2" | sha256sum -c - && \
    tar -xjf /tmp/dgl.tar.bz2 -C /usr/local --wildcards 'lib/python3.11/site-packages/*' && \
    rm -f /tmp/dgl.tar.bz2
RUN git clone --depth 1 https://github.com/RosettaCommons/RFdiffusion.git /opt/RFdiffusion && \
    pip install --no-deps /opt/RFdiffusion/env/SE3Transformer /opt/RFdiffusion
# The DGL conda package is unpacked without its dependencies: a missing one (pandas, 2026-12-18) only showed on the first
# request, after the GPU was already paid for. Fail the build instead.
RUN python -c "import pandas, yaml, pydantic, torchdata, networkx, scipy, hydra, e3nn; print('rfdiffusion python deps ok')" && \
    test -f /opt/RFdiffusion/examples/input_pdbs/1qys.pdb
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
