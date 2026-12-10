FROM python:3.13-slim-bookworm AS build
ENV PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN apt-get update && apt-get install -y --no-install-recommends build-essential libffi-dev && rm -rf /var/lib/apt/lists/*
RUN python -m venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH
WORKDIR /src
COPY pyproject.toml README.md ./
COPY tgdrive ./tgdrive
RUN pip install .

FROM python:3.13-slim-bookworm
LABEL org.opencontainers.image.title="Telegram Drive Server" \
      org.opencontainers.image.description="Self-hosted Telegram-backed cloud drive with a browser UI, WebDAV and REST API"
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg libarchive13 ca-certificates tini \
 && rm -rf /var/lib/apt/lists/* \
 && groupadd --gid 1000 tgdrive && useradd --uid 1000 --gid 1000 --home-dir /data --no-create-home tgdrive \
 && mkdir -p /data /sync && chown tgdrive:tgdrive /data /sync
COPY --from=build /opt/venv /opt/venv
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    TGDRIVE_DATA_DIR=/data \
    TGDRIVE_SYNC_ROOT=/sync \
    TGDRIVE_HOST=0.0.0.0 \
    TGDRIVE_PORT=8080
USER tgdrive
VOLUME ["/data", "/sync"]
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"TGDRIVE_PORT\",\"8080\")}/healthz', timeout=4)" || exit 1
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["tgdrive"]
