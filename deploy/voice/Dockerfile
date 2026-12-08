# Phonos Voice: local speech output for Copilot ("Read aloud", Live voice).
#
# Kokoro-82M (Apache-2.0) speaks English, Spanish, French, Italian, Portuguese and Hindi; Piper voices
# speak German (Thorsten, CC0) and stand in for English (LJ Speech, public domain) on CPUs too slow for
# Kokoro. The server measures each engine once and picks the natural voice only where it keeps up.
#
# A sidecar, never part of the Phonos web process: onnxruntime and espeak-ng have no wheels for every
# platform Phonos runs on (Alpine/musl, new Pythons), and their GPL parts (espeak-ng, phonemizer,
# piper-tts) stay in their own process behind HTTP. Phonos builds it only when an admin presses
# Copilot -> Settings -> Prepare voice, starts it on first use (127.0.0.1 only, no capabilities,
# read-only root, memory limit, random token) and stops it when Phonos exits. Weights are baked in
# and checked against SHA-256 (fetch_models.py): the container needs no network at runtime.
#
#   docker build -t phonos/voice:dev deploy/voice
FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_ROOT_USER_ACTION=ignore
RUN pip install "kokoro-onnx==0.6.1" "piper-tts==1.9.0" "onnxruntime==1.32.0"

COPY fetch_models.py /opt/phonos/fetch_models.py
RUN python /opt/phonos/fetch_models.py /opt/phonos/models

# ("voice" is a Debian system group, hence the user name.)
RUN useradd --uid 1000 --user-group --no-create-home --home-dir /tmp --shell /usr/sbin/nologin phonos
COPY server.py /opt/phonos/server.py

USER phonos
ENV HOME=/tmp PHONOS_VOICE_PORT=8791 PHONOS_VOICE_MODELS=/opt/phonos/models
EXPOSE 8791
LABEL phonos.voice.image="1" \
      org.opencontainers.image.title="Phonos Voice" \
      org.opencontainers.image.description="Local speech output for Phonos Copilot (Kokoro-82M, Piper)" \
      org.opencontainers.image.licenses="Apache-2.0 AND MIT AND GPL-3.0-or-later AND LicenseRef-Phonos-NC-1.0" \
      io.phonos.license.weights="Kokoro-82M Apache-2.0; Piper voices MIT (Thorsten-Voice CC0, LJ Speech public domain)" \
      io.phonos.notice="Phonos server code: LicenseRef-Phonos-NC-1.0. espeak-ng, phonemizer and piper-tts are GPL-3.0 and run only inside this container."
CMD ["python", "/opt/phonos/server.py"]
