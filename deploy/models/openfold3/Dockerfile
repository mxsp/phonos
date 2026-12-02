# Phonos self-hosted OpenFold3. Needs an NVIDIA GPU (40+ GB VRAM) and a Hugging Face token whose account
# accepted the terms of huggingface.co/OpenFold/OpenFold3 (Phonos passes it in as HF_TOKEN at run time).
# Build from deploy/models:  docker build -f openfold3/Dockerfile --build-arg DEVICE=cuda -t phonos/model-openfold3 .
FROM python:3.11-slim
ARG DEVICE=cuda
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 HF_HOME=/cache/huggingface
RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates build-essential && rm -rf /var/lib/apt/lists/*
RUN pip install torch --index-url https://download.pytorch.org/whl/cu124 && \
    pip install "git+https://github.com/aqlaboratory/openfold-3.git" huggingface_hub "fastapi>=0.110" "uvicorn[standard]>=0.29"
WORKDIR /app
COPY common/phonos_server.py openfold3/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=60m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
