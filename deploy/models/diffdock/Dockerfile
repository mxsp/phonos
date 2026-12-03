# Phonos self-hosted DiffDock-L, built on the official image. Build from deploy/models:
#   docker build -f diffdock/Dockerfile -t phonos/model-diffdock .
FROM rbgcsail/diffdock:latest
ARG DEVICE=cpu
USER root
ENV PYTHONUNBUFFERED=1 HF_HOME=/cache/huggingface TORCH_HOME=/cache/torch
RUN micromamba run -n diffdock pip install --no-cache-dir "fastapi>=0.110" "uvicorn>=0.29"
WORKDIR /app
COPY common/phonos_server.py diffdock/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: DiffDock-L" \
      org.opencontainers.image.description="Molecular docking (ligand poses)" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="MIT AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="diffdock" \
      io.phonos.model.upstream="https://github.com/gcorso/DiffDock" \
      io.phonos.license.code="MIT" \
      io.phonos.license.weights="MIT" \
      io.phonos.license.commercial-use="yes" \
      io.phonos.license.terms-url="https://github.com/gcorso/DiffDock#license" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=60s --timeout=5s --start-period=60m CMD micromamba run -n diffdock python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/v1/health/ready', timeout=4)" || exit 1
ENTRYPOINT []
CMD ["micromamba", "run", "-n", "diffdock", "python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000", "--app-dir", "/app"]
