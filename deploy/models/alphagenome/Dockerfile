# Phonos self-hosted AlphaGenome (google-deepmind/alphagenome_research + google/alphagenome-all-folds).
# Build from deploy/models:
#   docker build -f alphagenome/Dockerfile --build-arg DEVICE=cuda -t phonos/model-alphagenome .
#
# Weights are gated on Hugging Face (https://huggingface.co/google/alphagenome-all-folds) under
# Google DeepMind's AlphaGenome Model Terms of Use (non-commercial research only). Pass HF_TOKEN at
# container runtime after accepting the terms on Hugging Face; weights are never baked into this image.
FROM python:3.11-slim
ARG DEVICE=cuda
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 HF_HOME=/cache/huggingface JAX_COMPILATION_CACHE_DIR=/cache/jax
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates git && rm -rf /var/lib/apt/lists/*
RUN if [ "$DEVICE" = "cuda" ]; then \
        pip install --upgrade "jax[cuda12]"; \
    else \
        pip install --upgrade jax; \
    fi
RUN pip install "alphagenome" "git+https://github.com/google-deepmind/alphagenome_research.git" \
    "huggingface_hub>=0.25" "numpy>=1.26" "fastapi>=0.110" "uvicorn[standard]>=0.29"
WORKDIR /app
COPY common/phonos_server.py alphagenome/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: AlphaGenome" \
      org.opencontainers.image.description="Regulatory genomics tracks & variant effect prediction up to 1 Mb DNA" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="Apache-2.0 AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="alphagenome" \
      io.phonos.model.upstream="https://github.com/google-deepmind/alphagenome_research" \
      io.phonos.license.code="Apache-2.0" \
      io.phonos.license.weights="AlphaGenome Model Terms of Use (non-commercial, HF gated)" \
      io.phonos.license.commercial-use="no" \
      io.phonos.license.terms-url="https://deepmind.google.com/science/alphagenome/model-terms" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=30s --timeout=5s --start-period=20m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
