# Phonos self-hosted AlphaFold 3 (github.com/google-deepmind/alphafold3). Build from deploy/models:
#   docker build -f alphafold3/Dockerfile -t phonos/model-alphafold3 .
#
# Follows the upstream docker/Dockerfile. The model weights are NOT baked into this image:
# request authorization from Google DeepMind (https://forms.gle/svvpY4u2jsHEwWYS6; their
# non-commercial terms apply), then either mount the folder that holds af3.bin(.zst) at
# /root/models (Containers) or configure runtime download into /cache/models (Model Library).
# Mount the genetic databases from fetch_databases.sh at /root/public_databases (optional:
# without them, requests must carry their own MSAs, or run MSA-free).
FROM nvidia/cuda:12.9.2-base-ubuntu24.04
ARG AF3_REF=main
ARG DEVICE=cuda
ENV DEBIAN_FRONTEND=noninteractive PYTHONUNBUFFERED=1
RUN apt-get update --quiet && \
    apt-get install --yes --quiet python3.12 python3.12-dev git wget gcc g++ make patch zlib1g-dev zstd curl ca-certificates && \
    rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.13.6 /uv /uvx /bin/
ENV UV_COMPILE_BYTECODE=1 UV_PROJECT_ENVIRONMENT=/alphafold3_venv
RUN uv venv $UV_PROJECT_ENVIRONMENT
ENV PATH="/hmmer/bin:/alphafold3_venv/bin:$PATH"

RUN git clone --depth 1 --branch "$AF3_REF" https://github.com/google-deepmind/alphafold3.git /app/alphafold

# HMMER 3.4 with the upstream patches (same steps as docker/Dockerfile).
RUN mkdir /hmmer_build /hmmer && \
    wget http://eddylab.org/software/hmmer/hmmer-3.4.tar.gz --directory-prefix /hmmer_build && \
    (cd /hmmer_build && echo "ca70d94fd0cf271bd7063423aabb116d42de533117343a9b27a65c17ff06fbf3 hmmer-3.4.tar.gz" | sha256sum --check) && \
    (cd /hmmer_build && tar zxf hmmer-3.4.tar.gz && rm hmmer-3.4.tar.gz) && \
    cp /app/alphafold/docker/*.patch /hmmer_build/ && \
    (cd /hmmer_build && for p in jackhmmer_seq_limit.patch easel_fast_fasta_parsing.patch jackhmmer_parallel_fasta.patch; do \
        if [ -f "$p" ]; then patch -p0 < "$p"; fi; done) && \
    (cd /hmmer_build/hmmer-3.4 && ./configure --prefix /hmmer && make -j && make install && cd easel && make install) && \
    rm -R /hmmer_build

WORKDIR /app/alphafold
RUN uv sync --frozen --all-groups --no-editable && uv run build_data
RUN uv pip install --python /alphafold3_venv/bin/python "fastapi>=0.110" "uvicorn[standard]>=0.29" "huggingface_hub>=0.25"

ENV XLA_FLAGS="--xla_gpu_enable_triton_gemm=false" XLA_PYTHON_CLIENT_PREALLOCATE=true XLA_CLIENT_MEM_FRACTION=0.95 \
    HF_HOME=/cache/huggingface PHONOS_AF3_DIR=/app/alphafold PHONOS_AF3_MODELS=/root/models \
    PHONOS_AF3_CACHE_MODELS=/cache/models PHONOS_AF3_DB=/root/public_databases
COPY common/phonos_server.py alphafold3/server.py /srv/phonos/
WORKDIR /srv/phonos
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: AlphaFold 3" \
      org.opencontainers.image.description="Biomolecular complex structure (proteins, nucleic acids, ligands)" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="CC-BY-NC-SA-4.0 AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="alphafold3" \
      io.phonos.model.upstream="https://github.com/google-deepmind/alphafold3" \
      io.phonos.license.code="CC-BY-NC-SA-4.0" \
      io.phonos.license.weights="AlphaFold 3 Model Parameters Terms of Use (non-commercial, request required)" \
      io.phonos.license.commercial-use="no" \
      io.phonos.license.terms-url="https://github.com/google-deepmind/alphafold3/blob/main/OUTPUT_TERMS_OF_USE.md" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=30s --timeout=5s --start-period=5m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["/alphafold3_venv/bin/python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
