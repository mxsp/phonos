# Phonos local databases: downloads public databases and answers searches without internet.
# Phonos builds it from Model Library -> Database. By hand, from this folder:
#   docker build -t phonos/localdb .
#
# Python standard library only. No data is part of the image: every database is downloaded on request,
# from its original source, into the volume at /data, and keeps its own licence (see catalog.json).
FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
RUN useradd --uid 10001 --user-group --no-create-home phonos && install -d -o 10001 -g 10001 /data
WORKDIR /app
COPY catalog.json indexers.py server.py /app/
USER 10001:10001
VOLUME ["/data"]
EXPOSE 8000
LABEL org.opencontainers.image.title="Phonos local databases" \
      org.opencontainers.image.vendor="FyreFlySystems GbR" \
      org.opencontainers.image.url="https://fyreflysystems.de" \
      org.opencontainers.image.licenses="LicenseRef-Phonos-NC-1.0" \
      org.opencontainers.image.source="https://github.com/mxsp/phonos" \
      io.phonos.license.data="None included. Each database is downloaded from its source under its own licence, shown in Model Library." \
      io.phonos.notice="Phonos server code: Phonos Non-Commercial Source License v1.0 (LicenseRef-Phonos-NC-1.0)."
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s CMD ["python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8000/health', timeout=4)"]
CMD ["python", "/app/server.py"]
