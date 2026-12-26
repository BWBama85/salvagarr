FROM python:3.15-slim

LABEL org.opencontainers.image.title="Salvagarr"
LABEL org.opencontainers.image.description="Storage maintenance for a download and Plex host: cleans up after qBittorrent, extracts RAR releases, and reports Plex duplicates."
LABEL org.opencontainers.image.source="https://github.com/BWBama85/salvagarr"
LABEL org.opencontainers.image.url="https://github.com/BWBama85/salvagarr"
LABEL org.opencontainers.image.documentation="https://github.com/BWBama85/salvagarr/blob/main/docs/unraid.md"
LABEL org.opencontainers.image.licenses="MIT"

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

# `unar`/`lsar` (Debian `main`, free-licensed) power the opt-in RAR extraction
# feature; they read RAR v5 and multi-volume sets. The Python stdlib has no RAR
# support, so extraction shells out to this binary. Kept off unless
# EXTRACT_ENABLED=true, but installed so the image is ready.
RUN apt-get update \
    && apt-get install -y --no-install-recommends unar \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY pyproject.toml README.md /app/
COPY src /app/src

RUN pip install --no-cache-dir .

# The base image holds no compiled files of Python's library, and PYTHONDONTWRITEBYTECODE keeps it so: every
# start compiles what it imports. The health check below is a start a minute, so what the command imports is
# compiled here, once.
RUN PYTHONDONTWRITEBYTECODE= python -c "import salvagarr.cli"

VOLUME ["/config", "/data"]

# Plex duplicate report web UI (#34): read-only viewer by default, plus an opt-in
# action layer (WEB_ENABLE_ACTIONS=true) to reclaim duplicates. Served by the `web`
# subcommand, or by `service` when WEB_ENABLED=true. Matches the WEB_PORT default;
# the port is only bound when the UI is actually run. A filesystem delete of an
# untracked copy also needs the Plex media volume mounted (WEB_MEDIA_PATH_MAP);
# that mount is operator-configured, so no fixed media VOLUME is declared here.
EXPOSE 8080

# The container's own health state, judged from the files the cleaner writes and not over HTTP, so
# it holds without the web UI. The start period leaves a first cycle on a large tree time to finish.
# The start interval is set because Docker 25+ would otherwise run the check every 5 s until then.
HEALTHCHECK --interval=60s --timeout=10s --start-period=600s --start-interval=60s --retries=3 \
    CMD ["salvagarr", "healthcheck"]

ENTRYPOINT ["salvagarr"]
CMD ["service"]
