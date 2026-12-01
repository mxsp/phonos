# Phonos self-hosted Evo 2 (light 7B install, per the upstream README). NVIDIA GPU only.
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
HEALTHCHECK --interval=60s --timeout=5s --start-period=60m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
