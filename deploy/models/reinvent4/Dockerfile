# Phonos self-hosted reinvent4. Build from deploy/models:
#   docker build -f reinvent4/Dockerfile --build-arg DEVICE=cpu -t phonos/model-reinvent4 .
FROM python:3.11-slim
ARG DEVICE=cpu
# cu124 by default; Phonos passes cu128 for Blackwell GPUs (compute capability 10+)
ARG TORCH_CUDA=cu124
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PHONOS_REINVENT4_CACHE=/cache/priors
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates git libxrender1 libxext6 && rm -rf /var/lib/apt/lists/*
RUN if [ "$DEVICE" = "cuda" ]; then IDX=https://download.pytorch.org/whl/${TORCH_CUDA}; else IDX=https://download.pytorch.org/whl/cpu; fi && \
    pip install torch torchvision --index-url "$IDX"
RUN pip install \
    "rdkit>=2025.9.1" "numpy>=2,<3" "scipy>=1.13" "pandas>=2.2" "polars<2" "pydantic>=2,<3" \
    "PyYAML>=6.0" "molvs>=0.1.1,<0.2" "xxhash>=3,<4" "python-dotenv>=1.0,<2" \
    "tensorboard>=2,<3" "matplotlib>=3.7,<4" "Pillow>=11" "apted>=1.0.3,<2" "mmpdb>=2.1,<3" \
    "tqdm>=4.64" "psutil>=6" "requests>=2.28" \
    "fastapi>=0.110" "uvicorn[standard]>=0.29"
RUN git clone --depth 1 https://github.com/MolecularAI/REINVENT4.git /opt/REINVENT4 && \
    pip install --no-deps /opt/REINVENT4
WORKDIR /app
COPY common/phonos_server.py reinvent4/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: REINVENT 4" \
      org.opencontainers.image.description="De novo molecule generation, Mol2Mol optimization, R-group & linker design" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="Apache-2.0 AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="reinvent4" \
      io.phonos.model.upstream="https://github.com/MolecularAI/REINVENT4" \
      io.phonos.license.code="Apache-2.0" \
      io.phonos.license.weights="Apache-2.0 (Zenodo record 15641296 public priors)" \
      io.phonos.license.commercial-use="yes" \
      io.phonos.license.terms-url="https://github.com/MolecularAI/REINVENT4/blob/main/LICENSE" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=30s --timeout=5s --start-period=10m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
