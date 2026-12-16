# Phonos self-hosted LigandMPNN. Build from deploy/models:
#   docker build -f ligandmpnn/Dockerfile --build-arg DEVICE=cpu -t phonos/model-ligandmpnn .
FROM python:3.11-slim
ARG DEVICE=cpu
# cu124 by default; Phonos passes cu128 for Blackwell GPUs (compute capability 10+)
ARG TORCH_CUDA=cu124
# The upstream checkpoints are plain tensors and dicts; newer PyTorch refuses non-"weights only" files by default.
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 TORCH_FORCE_NO_WEIGHTS_ONLY_LOAD=1
# ProDy ships as an sdist with C/C++ extensions (rtbtools, tnt); build-essential provides gcc/g++.
RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates build-essential && rm -rf /var/lib/apt/lists/*
RUN if [ "$DEVICE" = "cuda" ]; then IDX=https://download.pytorch.org/whl/${TORCH_CUDA}; else IDX=https://download.pytorch.org/whl/cpu; fi && \
    pip install torch --index-url "$IDX"
# Upstream pins numpy 1.23 / ProDy 2.4; stay on numpy 1.x so ProDy's compiled parts load.
RUN pip install "numpy<2" scipy biopython ProDy ml-collections dm-tree "fastapi>=0.110" "uvicorn[standard]>=0.29"
RUN git clone --depth 1 https://github.com/dauparas/LigandMPNN.git /opt/LigandMPNN && \
    python -c 'import pathlib, re; [p.write_text(re.sub(r"\bnp\.(int|bool|object|float)\b", r"\1", p.read_text())) for p in pathlib.Path("/opt/LigandMPNN/openfold").rglob("*.py")]'
WORKDIR /app
COPY common/phonos_server.py ligandmpnn/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: LigandMPNN" \
      org.opencontainers.image.description="Sequence design that is aware of ligands, metals and nucleic acids" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="MIT AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="ligandmpnn" \
      io.phonos.model.upstream="https://github.com/dauparas/LigandMPNN" \
      io.phonos.license.code="MIT" \
      io.phonos.license.weights="MIT" \
      io.phonos.license.commercial-use="yes" \
      io.phonos.license.terms-url="https://github.com/dauparas/LigandMPNN/blob/main/LICENSE" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=30s --timeout=5s --start-period=5m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
