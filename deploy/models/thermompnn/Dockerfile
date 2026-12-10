# Phonos self-hosted thermompnn. Build from deploy/models:
#   docker build -f thermompnn/Dockerfile --build-arg DEVICE=cpu -t phonos/model-thermompnn .
FROM python:3.11-slim
ARG DEVICE=cpu
# cu124 by default; Phonos passes cu128 for Blackwell GPUs (compute capability 10+)
ARG TORCH_CUDA=cu124
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates git && rm -rf /var/lib/apt/lists/*
RUN if [ "$DEVICE" = "cuda" ]; then IDX=https://download.pytorch.org/whl/${TORCH_CUDA}; else IDX=https://download.pytorch.org/whl/cpu; fi && \
    pip install torch --index-url "$IDX"
RUN pip install "numpy>=1.26" "omegaconf>=2.3" "biopython>=1.83" "fastapi>=0.110" "uvicorn[standard]>=0.29"
RUN git clone --depth 1 https://github.com/Kuhlman-Lab/ThermoMPNN.git /opt/ThermoMPNN
WORKDIR /app
COPY common/phonos_server.py thermompnn/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: ThermoMPNN" \
      org.opencontainers.image.description="Structure-based protein stability (ddG) & site-saturation mutagenesis" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="MIT AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="thermompnn" \
      io.phonos.model.upstream="https://github.com/Kuhlman-Lab/ThermoMPNN" \
      io.phonos.license.code="MIT" \
      io.phonos.license.weights="MIT (weights ship inside the MIT repository)" \
      io.phonos.license.commercial-use="yes" \
      io.phonos.license.terms-url="https://github.com/Kuhlman-Lab/ThermoMPNN/blob/main/LICENSE" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=30s --timeout=5s --start-period=10m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
