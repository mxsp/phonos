# Phonos self-hosted P2Rank pocket prediction (Java). Build from deploy/models:
#   docker build -f p2rank/Dockerfile -t phonos/model-p2rank .
FROM python:3.11-slim
ARG DEVICE=cpu
ARG P2RANK_VERSION=2.4.2
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 P2RANK_DIR=/opt/p2rank
RUN apt-get update && apt-get install -y --no-install-recommends default-jre-headless curl ca-certificates && rm -rf /var/lib/apt/lists/*
RUN mkdir -p /opt/p2rank && curl -fsSL "https://github.com/rdk/p2rank/releases/download/${P2RANK_VERSION}/p2rank_${P2RANK_VERSION}.tar.gz" \
    | tar xz -C /opt/p2rank --strip-components=1
RUN pip install "fastapi>=0.110" "uvicorn[standard]>=0.29"
WORKDIR /app
COPY common/phonos_server.py p2rank/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: P2Rank" \
      org.opencontainers.image.description="Ligand-binding pocket prediction from a structure" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="MIT AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="p2rank" \
      io.phonos.model.upstream="https://github.com/rdk/p2rank" \
      io.phonos.license.code="MIT" \
      io.phonos.license.weights="MIT (bundled models; not itemised)" \
      io.phonos.license.commercial-use="yes" \
      io.phonos.license.terms-url="https://github.com/rdk/p2rank/blob/develop/LICENSE.txt" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=30s --timeout=5s --start-period=2m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
