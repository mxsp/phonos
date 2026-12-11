# Phonos Ollama engine: runs open language models on this server, without a separate Ollama install.
# Phonos builds it from Model Library -> Ollama. By hand, from this folder:
#   docker build --build-arg DEVICE=cpu -t phonos/ollama .
#
# It unpacks the official Ollama release (MIT) while downloading it and checks the published SHA-256.
# 2.6 GB of that 2.7 GB archive are NVIDIA libraries: with DEVICE=cpu they are never written to disk,
# which leaves about 80 MB. Models are downloaded later, one by one, into the volume at /models.
FROM debian:bookworm-slim
ARG DEVICE=cpu
ARG OLLAMA_VERSION=0.40.21
# From https://github.com/ollama/ollama/releases/download/v0.40.21/sha256sum.txt
ARG SHA256_AMD64=cd138f8e33433ad7d5c227859e7dc04f6333e69fb1ad1729da5d972602064d7b
ARG SHA256_ARM64=3c1ea88ea926ff2996ded5d2062a4fca3cccde198b2b3997603b10d121a8be67
SHELL ["/bin/bash", "-euo", "pipefail", "-c"]
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl zstd && rm -rf /var/lib/apt/lists/*
# One layer: download, hash and unpack in a single pass. A wrong checksum fails the build, so nothing unverified is kept.
RUN arch="$(dpkg --print-architecture)"; \
    case "$arch" in amd64) want="$SHA256_AMD64" ;; arm64) want="$SHA256_ARM64" ;; *) echo "Unsupported CPU: $arch" >&2; exit 1 ;; esac; \
    skip=(); if [ "$DEVICE" != "cuda" ]; then skip=(--exclude='*cuda_*' --exclude='*vulkan*'); fi; \
    mkfifo /tmp/hash.in; sha256sum < /tmp/hash.in > /tmp/hash.out & hasher=$!; \
    curl -fsSL --retry 3 "https://github.com/ollama/ollama/releases/download/v${OLLAMA_VERSION}/ollama-linux-${arch}.tar.zst" \
      | tee /tmp/hash.in | zstd -dc | tar -xf - -C /usr "${skip[@]}"; \
    wait "$hasher"; got="$(cut -d' ' -f1 /tmp/hash.out)"; rm -f /tmp/hash.in /tmp/hash.out; \
    if [ "$got" != "$want" ]; then echo "Checksum of the Ollama release does not match: $got" >&2; exit 1; fi; \
    /usr/bin/ollama --version
RUN useradd --uid 10001 --user-group --no-create-home --home-dir /models phonos && install -d -o 10001 -g 10001 /models
USER 10001:10001
ENV HOME=/models OLLAMA_MODELS=/models OLLAMA_HOST=0.0.0.0:11434
VOLUME ["/models"]
EXPOSE 11434
LABEL org.opencontainers.image.title="Phonos Ollama engine" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="MIT" \
      io.phonos.license.code="Ollama MIT (unmodified official release)" \
      io.phonos.license.weights="None included. Each model has its own licence, shown in Model Library before the download."
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD curl -fsS http://127.0.0.1:11434/api/version || exit 1
ENTRYPOINT ["/usr/bin/ollama"]
CMD ["serve"]
