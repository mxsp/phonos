# Phonos self-hosted admet-ai. Build from deploy/models:
#   docker build -f admet-ai/Dockerfile --build-arg DEVICE=cpu -t phonos/model-admet-ai .
FROM python:3.11-slim
ARG DEVICE=cpu
# cu124 by default; Phonos passes cu128 for Blackwell GPUs (compute capability 10+)
ARG TORCH_CUDA=cu124
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates libxrender1 libxext6 && rm -rf /var/lib/apt/lists/*
# cu124 stopped at PyTorch 2.6 while admet-ai>=2.0.0 requires torch>=2.8.0; upgrade cu124 -> cu126 (CUDA 12).
RUN if [ "$DEVICE" = "cuda" ]; then \
      CUDA_IDX="$TORCH_CUDA"; \
      if [ "$CUDA_IDX" = "cu124" ]; then CUDA_IDX="cu126"; fi; \
      IDX="https://download.pytorch.org/whl/${CUDA_IDX}"; \
    else \
      IDX="https://download.pytorch.org/whl/cpu"; \
    fi && \
    pip install "torch>=2.8.0" --index-url "$IDX"
RUN pip install "admet-ai>=2.0.0,<3" "fastapi>=0.110" "uvicorn[standard]>=0.29"
WORKDIR /app
COPY common/phonos_server.py admet-ai/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: ADMET-AI" \
      org.opencontainers.image.description="Predict 41 ADMET & 11 physicochemical properties with DrugBank percentiles" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="MIT AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="admet-ai" \
      io.phonos.model.upstream="https://github.com/swansonk14/admet_ai" \
      io.phonos.license.code="MIT" \
      io.phonos.license.weights="MIT (Chemprop v2 ensembles and DrugBank reference bundled in package)" \
      io.phonos.license.commercial-use="yes" \
      io.phonos.license.terms-url="https://github.com/swansonk14/admet_ai/blob/main/LICENSE.txt" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=30s --timeout=5s --start-period=10m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
