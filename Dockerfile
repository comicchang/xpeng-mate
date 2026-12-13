# Multi-stage container image for XPengMate.
#
# Build from the repository root:
#   docker build -t xpengmate:0.4.0 .
#   docker compose build
#
# Installs the crypto, mqtt, and postgres extras inside the container so
# credential decryption, XP-Authorization, MQTT publishing/subscription,
# and optional Grafana PostgreSQL sync all work out of the box.

FROM python:3.12-slim AS builder

ENV PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_ROOT_USER_ACTION=ignore

WORKDIR /build
COPY pyproject.toml LICENSE README.md ./
COPY src/ ./src/

RUN python -m pip wheel --wheel-dir /wheels ".[crypto,mqtt,postgres]"

FROM python:3.12-slim

LABEL org.opencontainers.image.title="XPengMate" \
      org.opencontainers.image.description="TeslaMate-style local telemetry collector for XPeng vehicles" \
      org.opencontainers.image.source="https://github.com/comicchang/xpeng-mate" \
      org.opencontainers.image.licenses="MIT"

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOME=/data \
    XPENG_DB=/data/xpengmate.db

COPY --from=builder /wheels /wheels
COPY scripts/grafana_pg_sync.py /app/scripts/grafana_pg_sync.py

RUN python -m pip install --no-index --find-links=/wheels "xpeng-mate[crypto,mqtt,postgres]" \
 && rm -rf /wheels \
 && python3 -c "import sys; from xpengmate.crypto import backend_name; sys.exit('AES backend: ' + backend_name()) if backend_name() != 'cryptography' else None" \
 && xpengmate --version

RUN groupadd --gid 10001 collector \
 && useradd --uid 10001 --gid 10001 \
      --home-dir /data --shell /usr/sbin/nologin --no-create-home collector \
 && mkdir -p /data \
 && chown collector:collector /data

WORKDIR /data
USER collector

VOLUME ["/data"]

HEALTHCHECK --interval=5m --timeout=10s --start-period=5s --retries=3 \
    CMD ["xpengmate", "--version"]

# Safe offline default: summarises the local database without touching the network.
# docker-compose.yml overrides this with `daemon` for continuous polling.
CMD ["xpengmate", "--db", "/data/xpengmate.db", "report"]
