# Phonos self-hosted bioemu2. Build from deploy/models:
#   docker build -f bioemu2/Dockerfile --build-arg DEVICE=cuda -t phonos/model-bioemu2 .
FROM python:3.12-slim
ARG DEVICE=cuda
# cu124/cu126 selects BioEmu2's CUDA 12 extra (CC 7.0+); cu128/cu130 selects the CUDA 13 extra (CC 7.5+ / Blackwell)
ARG TORCH_CUDA=cu124
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 HF_HOME=/cache/huggingface BIOEMU2_MSA_CACHE=/cache/bioemu2/colabfold_msa
RUN apt-get update && apt-get install -y --no-install-recommends \
    curl ca-certificates git gcc g++ libc6-dev libxrender1 libxext6 \
    && rm -rf /var/lib/apt/lists/*
RUN git clone --depth 1 https://github.com/microsoft/bioemu2.git /opt/bioemu2
RUN if [ "$DEVICE" = "cuda" ]; then \
      if [ "$TORCH_CUDA" = "cu124" ] || [ "$TORCH_CUDA" = "cu126" ]; then \
        pip install "/opt/bioemu2[cuda12]" --extra-index-url https://download.pytorch.org/whl/cu126; \
      else \
        pip install "/opt/bioemu2[cuda]"; \
      fi; \
    else \
      pip install "torch>=2.11,<2.14" --index-url https://download.pytorch.org/whl/cpu && \
      pip install /opt/bioemu2; \
    fi
RUN pip install "fastapi>=0.110" "uvicorn[standard]>=0.29"
ENV BIOEMU2_EMBEDS_CACHE=/cache/bioemu2/embeds
WORKDIR /app
COPY common/phonos_server.py bioemu2/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: BioEmu-2" \
      org.opencontainers.image.description="All-atom biomolecular conformational ensembles & co-folding (proteins, complexes, ligands, nucleic acids)" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="MIT AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="bioemu2" \
      io.phonos.model.upstream="https://github.com/microsoft/bioemu2" \
      io.phonos.license.code="MIT" \
      io.phonos.license.weights="MIT" \
      io.phonos.license.commercial-use="yes" \
      io.phonos.license.terms-url="https://huggingface.co/microsoft/bioemu2" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=30s --timeout=5s --start-period=15m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
