# Phonos self-hosted SegmentNT. Build from deploy/models:
#   docker build -f segmentnt/Dockerfile --build-arg DEVICE=cpu -t phonos/model-segmentnt .
FROM python:3.11-slim
ARG DEVICE=cpu
# cu124 by default; Phonos passes cu128 for Blackwell GPUs (compute capability 10+)
ARG TORCH_CUDA=cu124
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 HF_HOME=/cache/huggingface
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/*
RUN if [ "$DEVICE" = "cuda" ]; then IDX=https://download.pytorch.org/whl/${TORCH_CUDA}; else IDX=https://download.pytorch.org/whl/cpu; fi && \
    pip install torch --index-url "$IDX"
# SegmentNT's remote model code imports helpers that transformers 4.47+ removed from modeling_utils.
RUN pip install "transformers>=4.44,<4.47" "fastapi>=0.110" "uvicorn[standard]>=0.29"
WORKDIR /app
COPY common/phonos_server.py segmentnt/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: SegmentNT" \
      org.opencontainers.image.description="Per-nucleotide annotation of genes, UTRs, exons, splice sites, promoters and enhancers" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="CC-BY-NC-SA-4.0 AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="segmentnt" \
      io.phonos.model.upstream="https://github.com/instadeepai/nucleotide-transformer" \
      io.phonos.license.code="CC-BY-NC-SA-4.0" \
      io.phonos.license.weights="CC-BY-NC-SA-4.0" \
      io.phonos.license.commercial-use="no" \
      io.phonos.license.terms-url="https://creativecommons.org/licenses/by-nc-sa/4.0/legalcode" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=30s --timeout=5s --start-period=15m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
