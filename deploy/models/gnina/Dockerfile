# Phonos self-hosted GNINA docking, built on the official image. Build from deploy/models:
#   docker build -f gnina/Dockerfile --build-arg DEVICE=cuda -t phonos/model-gnina .
FROM gnina/gnina:latest
ARG DEVICE=cpu
USER root
ENV PYTHONUNBUFFERED=1 DEBIAN_FRONTEND=noninteractive
RUN apt-get update && apt-get install -y --no-install-recommends python3 python3-venv curl ca-certificates && rm -rf /var/lib/apt/lists/*
RUN python3 -m venv /opt/venv && /opt/venv/bin/pip install --no-cache-dir "fastapi>=0.110" "uvicorn[standard]>=0.29"
WORKDIR /app
COPY common/phonos_server.py gnina/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: GNINA" \
      org.opencontainers.image.description="Docking with CNN scoring" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="(Apache-2.0 OR GPL-2.0-only) AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="gnina" \
      io.phonos.model.upstream="https://github.com/gnina/gnina" \
      io.phonos.license.code="Apache-2.0 OR GPL-2.0-only" \
      io.phonos.license.weights="not stated by upstream (gnina/models repository is Apache-2.0)" \
      io.phonos.license.commercial-use="unknown" \
      io.phonos.license.terms-url="https://github.com/gnina/models/blob/master/LICENSE" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=30s --timeout=5s --start-period=2m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
ENTRYPOINT []
CMD ["/opt/venv/bin/python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
