# Phonos self-hosted Chai-1. Needs an NVIDIA GPU. Build from deploy/models:
#   docker build -f chai1/Dockerfile --build-arg DEVICE=cuda -t phonos/model-chai1 .
FROM python:3.11-slim
ARG DEVICE=cuda
# cu124 by default; Phonos passes cu128 for Blackwell GPUs (compute capability 10+)
ARG TORCH_CUDA=cu124
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 CHAI_DOWNLOADS_DIR=/cache/chai HF_HOME=/cache/huggingface
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates git && rm -rf /var/lib/apt/lists/*
# chai_lab brings torch (it pins torch<2.7, i.e. 2.6 = cu124 from PyPI). cu124/CPU: swap only the torch wheel.
# Newer CUDA (cu128 for Blackwell) has no torch<2.7 build, so install the oldest cu128 torch, 2.7.1, WITH its
# dependencies: a --no-deps swap to the latest torch left out its CUDA runtime wheels (libcufile.so.0 missing;
# torch 2.10+ moved them into cuda-toolkit[...]) — 2026-12-18 cloud deploy failure. pip only warns about the pin.
ARG CHAI_TORCH_VERSION=2.7.1
# chai_lab is pinned (2026-12-18) like the torch wheel: an unpinned install picked up whatever PyPI had that day. Bump it
# together with the torch pin, rebuild and run ./phonos-model test chai1. The last step imports the stack, so a broken
# build fails here and not on the first request of a rented GPU.
ARG CHAI_LAB_VERSION=0.6.1
RUN pip install "chai_lab==${CHAI_LAB_VERSION}" "fastapi>=0.110" "uvicorn[standard]>=0.29" && \
    if [ "$DEVICE" = "cuda" ]; then IDX=https://download.pytorch.org/whl/${TORCH_CUDA}; else IDX=https://download.pytorch.org/whl/cpu; fi && \
    if [ "$DEVICE" = "cuda" ] && [ "$TORCH_CUDA" != "cu124" ]; then \
      pip install "torch==${CHAI_TORCH_VERSION}+${TORCH_CUDA}" --index-url "$IDX" --extra-index-url https://pypi.org/simple; \
    else \
      pip install --force-reinstall --no-deps torch --index-url "$IDX"; \
    fi && \
    python -c "import torch, chai_lab; print('torch', torch.__version__, 'cuda', torch.version.cuda)"
WORKDIR /app
COPY common/phonos_server.py chai1/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: Chai-1" \
      org.opencontainers.image.description="Biomolecular complex structure (proteins, nucleic acids, ligands)" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="Apache-2.0 AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="chai1" \
      io.phonos.model.upstream="https://github.com/chaidiscovery/chai-lab" \
      io.phonos.license.code="Apache-2.0" \
      io.phonos.license.weights="Apache-2.0" \
      io.phonos.license.commercial-use="yes" \
      io.phonos.license.terms-url="https://github.com/chaidiscovery/chai-lab#license" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=30s --timeout=5s --start-period=40m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
