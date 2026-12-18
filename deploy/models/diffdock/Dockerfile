# Phonos self-hosted DiffDock-L, built on the official image. Build from deploy/models:
#   docker build -f diffdock/Dockerfile -t phonos/model-diffdock .
FROM rbgcsail/diffdock:latest
ARG DEVICE=cpu
# cu124 by default; Phonos passes cu128 for Blackwell GPUs (compute capability 10+)
ARG TORCH_CUDA=cu124
USER root
ENV PYTHONUNBUFFERED=1 HF_HOME=/cache/huggingface TORCH_HOME=/cache/torch
ENV TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD=1
# The upstream image carries PyTorch 1.13/CUDA 11.7 and matching PyG extension wheels. Replace both
# torch and its PyG extensions (torch-scatter/sparse/cluster/spline-conv) with a matched set for the
# requested CUDA build; upgrading torch alone leaves the old extensions linked to the old libtorch ABI.
RUN set -eux; \
    if [ "$DEVICE" = "cuda" ]; then \
        case "$TORCH_CUDA" in \
            cu128) TORCH_VERSION=2.8.0; PYG_TAG=cu128 ;; \
            *) TORCH_VERSION=2.6.0; TORCH_CUDA=cu124; PYG_TAG=cu124 ;; \
        esac; \
        INDEX_URL="https://download.pytorch.org/whl/${TORCH_CUDA}"; \
    else \
        TORCH_VERSION=2.8.0; PYG_TAG=cpu; INDEX_URL="https://download.pytorch.org/whl/cpu"; \
    fi; \
    micromamba run -n diffdock python -m pip install --no-cache-dir --upgrade "torch==${TORCH_VERSION}" --index-url "$INDEX_URL"; \
    micromamba run -n diffdock python -m pip install --no-cache-dir --force-reinstall --no-deps --only-binary=:all: \
        torch-scatter torch-sparse torch-cluster torch-spline-conv \
        -f "https://data.pyg.org/whl/torch-${TORCH_VERSION}+${PYG_TAG}.html"; \
    micromamba run -n diffdock python -c "import torch, torch_scatter, torch_sparse, torch_cluster, torch_spline_conv, torch_geometric; from torch_geometric.loader import DataLoader; print('DiffDock deps OK:', torch.__version__, torch_sparse.__version__, torch_geometric.__version__)"
RUN micromamba run -n diffdock pip install --no-cache-dir "fastapi>=0.110" "uvicorn>=0.29"
WORKDIR /app
COPY common/phonos_server.py diffdock/server.py diffdock/patch_sampling.py /app/
RUN micromamba run -n diffdock python /app/patch_sampling.py && rm -f /app/patch_sampling.py
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: DiffDock-L" \
      org.opencontainers.image.description="Molecular docking (ligand poses)" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="MIT AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="diffdock" \
      io.phonos.model.upstream="https://github.com/gcorso/DiffDock" \
      io.phonos.license.code="MIT" \
      io.phonos.license.weights="MIT" \
      io.phonos.license.commercial-use="yes" \
      io.phonos.license.terms-url="https://github.com/gcorso/DiffDock#license" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=60s --timeout=5s --start-period=60m CMD micromamba run -n diffdock python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/v1/health/ready', timeout=4)" || exit 1
ENTRYPOINT []
CMD ["micromamba", "run", "-n", "diffdock", "python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000", "--app-dir", "/app"]
