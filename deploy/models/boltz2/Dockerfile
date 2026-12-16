# Phonos self-hosted Boltz-2. Build from deploy/models:
#   docker build -f boltz2/Dockerfile --build-arg DEVICE=cuda -t phonos/model-boltz2 .
FROM python:3.11-slim
ARG DEVICE=cpu
# cu124 by default; Phonos passes cu128 for Blackwell GPUs (compute capability 10+)
ARG TORCH_CUDA=cu124
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 HF_HOME=/cache/huggingface
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates build-essential && rm -rf /var/lib/apt/lists/*
# boltz[cuda] pulls cuequivariance-ops-torch-cu12 (torch>=2.11); cu124 stops at 2.6, so upgrade cu124 -> cu126
# so pip does not overwrite torch with a CUDA 13 wheel from PyPI.
RUN if [ "$DEVICE" = "cuda" ]; then \
      CUDA_IDX="$TORCH_CUDA"; \
      if [ "$CUDA_IDX" = "cu124" ]; then CUDA_IDX="cu126"; fi; \
      IDX="https://download.pytorch.org/whl/${CUDA_IDX}"; \
    else \
      IDX="https://download.pytorch.org/whl/cpu"; \
    fi && \
    pip install torch --index-url "$IDX"
RUN if [ "$DEVICE" = "cuda" ]; then pip install "boltz[cuda]"; else pip install boltz; fi
RUN pip install "fastapi>=0.110" "uvicorn[standard]>=0.29"
WORKDIR /app
COPY common/phonos_server.py boltz2/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: Boltz-2" \
      org.opencontainers.image.description="Protein–ligand complex structure + binding affinity" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="MIT AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="boltz2" \
      io.phonos.model.upstream="https://github.com/jwohlwend/boltz" \
      io.phonos.license.code="MIT" \
      io.phonos.license.weights="MIT" \
      io.phonos.license.commercial-use="yes" \
      io.phonos.license.terms-url="https://github.com/jwohlwend/boltz#license" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=60s --timeout=5s --start-period=60m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
