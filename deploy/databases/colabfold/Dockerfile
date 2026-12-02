# Phonos ColabFold / MMseqs2 reference-database container. Build from deploy/databases:
#   docker build -f colabfold/Dockerfile --build-arg DEVICE=cpu -t phonos/db-colabfold .
#
# Holds the ColabFold search databases (UniRef30, ColabFoldDB environmental, PDB100 templates)
# in /data and serves local MSA searches. Nothing is downloaded until an admin clicks
# "Initialise" in Server Settings -> Containers (POST /v1/init). Sizes: several hundred GB
# to ~2 TB depending on the selection and whether indexes are built.
FROM python:3.12-slim
ARG DEVICE=cpu
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1
RUN apt-get update && apt-get install -y --no-install-recommends wget curl rsync ca-certificates && rm -rf /var/lib/apt/lists/*
# MMseqs2 static build (GPU build needs an NVIDIA GPU and supports `GPU=1` index layout).
RUN if [ "$DEVICE" = "cuda" ]; then F=mmseqs-linux-gpu.tar.gz; else F=mmseqs-linux-avx2.tar.gz; fi && \
    wget -q "https://mmseqs.com/latest/$F" -O /tmp/mmseqs.tgz && tar xzf /tmp/mmseqs.tgz -C /opt && rm /tmp/mmseqs.tgz && \
    ln -s /opt/mmseqs/bin/mmseqs /usr/local/bin/mmseqs
RUN pip install colabfold "fastapi>=0.110" "uvicorn[standard]>=0.29"
WORKDIR /app
COPY colabfold/server.py /app/
VOLUME ["/data"]
EXPOSE 8000
HEALTHCHECK --interval=60s --timeout=5s --start-period=2m CMD curl -fsS http://127.0.0.1:8000/v1/health/live || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
