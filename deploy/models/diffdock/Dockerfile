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
HEALTHCHECK --interval=60s --timeout=5s --start-period=60m CMD micromamba run -n diffdock python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/v1/health/ready', timeout=4)" || exit 1
ENTRYPOINT []
CMD ["micromamba", "run", "-n", "diffdock", "python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000", "--app-dir", "/app"]
