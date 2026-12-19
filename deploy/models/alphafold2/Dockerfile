# Phonos self-hosted AlphaFold2 through ColabFold. Build from deploy/models:
#   docker build -f alphafold2/Dockerfile --build-arg DEVICE=cpu -t phonos/model-alphafold2 .
# or simply ./phonos-model up alphafold2 (picks CPU/GPU for you; see README.md)
FROM python:3.11-slim
ARG DEVICE=cpu
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 XLA_PYTHON_CLIENT_PREALLOCATE=false TF_FORCE_UNIFIED_MEMORY=1
RUN apt-get update && apt-get install -y --no-install-recommends git curl ca-certificates && rm -rf /var/lib/apt/lists/*
# The openmm extra (openmm + pdbfixer) is needed even with --num-relax 0: colabfold_batch imports alphafold.relax at
# start-up and fails with "cannot import amber_minimize/cleanup" (HTTP 500 on the first request) without it.
# Everything that moves is pinned (2026-12-18): ColabFold has no tagged releases for the AF2 stack, so it is a commit, and
# jax[cuda12] follows jax. Bump both together, rebuild, run ./phonos-model test alphafold2 --msa colabfold. The final
# import check makes a broken build fail here (cheap) and not on the first request of a rented GPU.
ARG COLABFOLD_REF=1b5ff19cd16515b6e7d888d0ebeb3f4872ea66d9
ARG JAX_VERSION=0.10.2
RUN pip install "colabfold[alphafold,openmm] @ git+https://github.com/sokrypton/ColabFold@${COLABFOLD_REF}" "jax==${JAX_VERSION}" "fastapi>=0.110" "uvicorn[standard]>=0.29" && \
    if [ "$DEVICE" = "cuda" ]; then pip install --upgrade "jax[cuda12]==${JAX_VERSION}"; fi && \
    python -c "import jax; from colabfold.batch import run; from alphafold.relax import amber_minimize, cleanup; print('colabfold ok, jax', jax.__version__)"
# ColabFold keeps the AlphaFold2 parameters (~3.5 GB) under $HOME/.cache/colabfold; keep them in the volume.
ENV HOME=/cache
WORKDIR /app
COPY common/phonos_server.py alphafold2/server.py /app/
VOLUME ["/cache"]
EXPOSE 8000
# OCI + Phonos license metadata (generated from phonos_app/helpers/model_licenses.py; keep in sync, tests check it)
LABEL org.opencontainers.image.title="Phonos model server: AlphaFold2 (ColabFold)" \
      org.opencontainers.image.description="Protein structure with MSAs" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="MIT AND Apache-2.0 AND LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      org.opencontainers.image.documentation="https://github.com/mxsp/phonos/blob/main/deploy/models/README.md" \
      io.phonos.model.id="alphafold2" \
      io.phonos.model.upstream="https://github.com/sokrypton/ColabFold" \
      io.phonos.license.code="MIT AND Apache-2.0" \
      io.phonos.license.weights="CC-BY-4.0 (AlphaFold2 parameters)" \
      io.phonos.license.commercial-use="yes" \
      io.phonos.license.terms-url="https://github.com/google-deepmind/alphafold#model-parameters-license" \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0). Model code and weights keep their upstream licenses; see io.phonos.license.*"
HEALTHCHECK --interval=30s --timeout=5s --start-period=40m CMD curl -fsS http://127.0.0.1:8000/v1/health/ready || exit 1
CMD ["python", "-m", "uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"]
