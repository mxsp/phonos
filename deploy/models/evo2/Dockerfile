# Phonos self-hosted Arc Evo 2 (1B / 7B / 40B, per the upstream README). NVIDIA GPU only.
#   docker build -f evo2/Dockerfile --build-arg DEVICE=cuda -t phonos/model-evo2 .
FROM pytorch/pytorch:2.7.1-cuda12.8-cudnn9-devel
ARG DEVICE=cuda
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 HF_HOME=/cache/huggingface
RUN apt-get update && apt-get install -y --no-install-recommends curl ca-certificates && rm -rf /var/lib/apt/lists/*
RUN pip install flash-attn==2.8.0.post2 --no-build-isolation
RUN pip install evo2 "fastapi>=0.110" "uvicorn[standard]>=0.29"
WORKDIR /app
COPY common/phonos_server.py evo2/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: Arc Evo 2" \
      org.opencontainers.image.description="DNA/RNA sequence generation (1B / 7B / 40B)" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="Apache-2.0 AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="evo2" \
      io.phonos.model.upstream="https://github.com/ArcInstitute/evo2" \
      io.phonos.license.code="Apache-2.0" \
      io.phonos.license.weights="Apache-2.0" \
      io.phonos.license.commercial-use="yes" \
      io.phonos.license.terms-url="https://huggingface.co/arcinstitute/evo2_7b" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=60s --timeout=5s --start-period=60m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
