# One image for every hosted-NIM worker; pick the worker with --build-arg.
# Build context is the repository root (the workers share the backend modules in production/):
#   docker build -f services/workers/nim/Dockerfile --build-arg WORKER=boltz2_worker \
#       -t phonos/boltz2-worker .
FROM python:3.12-slim

WORKDIR /app
COPY services/workers/nim/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt

# Same layout as the repository, so the workers find production/ without extra configuration.
COPY production/*.py /app/production/
COPY services/__init__.py /app/services/__init__.py
COPY services/workers/__init__.py /app/services/workers/__init__.py
COPY services/workers/nim/ /app/services/workers/nim/
RUN rm -f /app/services/workers/nim/Dockerfile /app/services/workers/nim/requirements.txt

ARG WORKER=boltz2_worker
ENV WORKER_SCRIPT=/app/services/workers/nim/${WORKER}.py \
    PYTHONUNBUFFERED=1
WORKDIR /app/services/workers/nim
RUN test -f "${WORKER_SCRIPT}"

CMD ["sh", "-c", "exec python \"$WORKER_SCRIPT\""]
