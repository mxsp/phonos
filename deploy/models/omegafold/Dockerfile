# Phonos self-hosted OmegaFold. Build from deploy/models:
#   docker build -f omegafold/Dockerfile --build-arg DEVICE=cpu -t phonos/model-omegafold .
FROM python:3.11-slim
ARG DEVICE=cpu
# cu124 by default; Phonos passes cu128 for Blackwell GPUs (compute capability 10+)
ARG TORCH_CUDA=cu124
# Upstream checkpoints predate PyTorch 2.6's weights_only=True default.
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD=1
RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates && rm -rf /var/lib/apt/lists/*
RUN if [ "$DEVICE" = "cuda" ]; then IDX=https://download.pytorch.org/whl/${TORCH_CUDA}; else IDX=https://download.pytorch.org/whl/cpu; fi && \
    pip install torch --index-url "$IDX"
# Its setup.py pins torch wheels for Python <= 3.10 and refuses 3.11, so run main.py from a clone instead.
RUN git clone --depth 1 https://github.com/HeliXonProtein/OmegaFold.git /opt/OmegaFold
RUN pip install "fastapi>=0.110" "uvicorn[standard]>=0.29" biopython ml_collections numpy
# OmegaFold downloads its weights to $HOME/.cache on first use; keep them in the /cache volume.
ENV HOME=/cache
WORKDIR /app
COPY common/phonos_server.py omegafold/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: OmegaFold" \
      org.opencontainers.image.description="Protein structure from a single sequence (no MSA)" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="Apache-2.0 AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="omegafold" \
      io.phonos.model.upstream="https://github.com/HeliXonProtein/OmegaFold" \
      io.phonos.license.code="Apache-2.0" \
      io.phonos.license.weights="not stated by upstream (downloaded from helixon.s3.amazonaws.com)" \
      io.phonos.license.commercial-use="unknown" \
      io.phonos.license.terms-url="https://github.com/HeliXonProtein/OmegaFold/blob/main/LICENSE" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=30s --timeout=5s --start-period=20m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
