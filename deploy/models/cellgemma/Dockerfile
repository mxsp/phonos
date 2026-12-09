# Phonos self-hosted CellGemma. Build from deploy/models:
#   docker build -f cellgemma/Dockerfile --build-arg DEVICE=cuda -t phonos/model-cellgemma .
FROM python:3.12-slim
ARG DEVICE=cuda
# cu124 by default; Phonos passes cu128 for Blackwell GPUs (compute capability 10+)
ARG TORCH_CUDA=cu124
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 HF_HOME=/cache/huggingface MALLOC_ARENA_MAX=2 CELLGEMMA_CPU_DTYPE=bfloat16
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/*
RUN if [ "$DEVICE" = "cuda" ]; then IDX=https://download.pytorch.org/whl/${TORCH_CUDA}; else IDX=https://download.pytorch.org/whl/cpu; fi && \
    pip install "torch>=2.5" --index-url "$IDX"
# Gemma 4 (Gemma4ForCausalLM) needs transformers 5.20 or newer, as in the upstream Space.
RUN pip install "transformers>=5.20.0" "accelerate>=1.2.0" "safetensors>=0.5.0" "huggingface-hub>=1.0.0" \
    "fastapi>=0.110" "uvicorn[standard]>=0.29"
WORKDIR /app
COPY common/phonos_server.py cellgemma/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: CellGemma" \
      org.opencontainers.image.description="Predict single-cell transcriptional responses to drugs, knockdowns and cytokines" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="Apache-2.0 AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="cellgemma" \
      io.phonos.model.upstream="https://huggingface.co/google/cellgemma-e4b" \
      io.phonos.license.code="Apache-2.0" \
      io.phonos.license.weights="Apache-2.0" \
      io.phonos.license.commercial-use="yes" \
      io.phonos.license.terms-url="https://ai.google.dev/gemma/apache_2" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=30s --timeout=5s --start-period=30m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
