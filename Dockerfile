# Relay — production image
#
# Two stages so the runtime image carries no Node toolchain and no build
# artefacts other than the compiled frontend bundle.

# ---------- stage 1: build the frontend ----------
FROM node:22-alpine AS frontend

WORKDIR /build
# Lockfile first so dependency layers are reused when only sources change.
COPY frontend/package.json frontend/package-lock.json* ./
RUN npm ci

COPY frontend/ ./
# esbuild needs a writable temp dir; the default /tmp is fine in the container.
RUN npm run build


# ---------- stage 2: python runtime ----------
FROM python:3.13-slim AS runtime

# dws is invoked as a subprocess by the DingTalk adapter, so it must exist in
# the image. It is a static Go binary, so no libc extras are needed beyond
# ca-certificates (TLS to login.dingtalk.com / mcp.dingtalk.com).
#
# tini is installed as the image's own PID-1 reaper as well as compose's
# ``init: true``. The compose switch is the primary fix, but anyone starting
# this image with plain ``docker run`` (or a manifest without an init) would
# otherwise get uvicorn as PID 1 again — and uvicorn never reaps reparented
# grandchildren (the ~4k dws telemetry zombies that filled the pids cgroup).
# ``-s`` makes tini a child subreaper too, so it still reaps when a runtime
# already runs an init ahead of it (compose ``init: true``).
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl tini \
    && rm -rf /var/lib/apt/lists/*

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

COPY backend/requirements.txt backend/requirements.txt
RUN pip install --no-cache-dir -r backend/requirements.txt

COPY backend/ backend/
COPY alembic.ini ./

# The compiled bundle from stage 1. FRONTEND_DIST defaults to ./frontend/dist.
COPY --from=frontend /build/dist frontend/dist

# dws CLI. The version is pinned because
# backend/app/services/dws_auth.py parses the device-flow stderr format.
#
# The binary is fetched from the project's Gitee mirror rather than GitHub:
# GitHub's API and release CDN are unreachable from mainland China build hosts,
# while Gitee serves the same signed artefacts. The SHA256 is verified against
# the release's own checksums.txt so a tampered mirror cannot slip in a binary.
#
# The base image must be glibc-based (Debian here): dws links against glibc
# baseline 2.17, so musl images such as Alpine cannot run it.
ARG DWS_VERSION=v1.0.72
ARG DWS_SHA256=1b28d34e5b0d5ab89c5b37d0ceef1b61182ecd3e280d4d8bd05cf018a220228e
RUN set -eux; \
    curl -fsSL "https://gitee.com/dingtalk-real-ai/dingtalk-workspace-cli/releases/download/${DWS_VERSION}/dws-linux-amd64.tar.gz" \
        -o /tmp/dws.tar.gz; \
    echo "${DWS_SHA256}  /tmp/dws.tar.gz" | sha256sum -c -; \
    tar -xzf /tmp/dws.tar.gz -C /usr/local/bin; \
    rm /tmp/dws.tar.gz; \
    chmod +x /usr/local/bin/dws; \
    /usr/local/bin/dws --version

# Persistent state lives on a volume: the SQLite DB (WAL mode — the -wal/-shm
# sidecars must sit next to the main file) and the dws profile directory.
# /app/.dws/home is the HOME for dws's encrypted OAuth token
# ($HOME/.local/share/dws-cli); keeping it inside the volume is what makes a
# container rebuild keep the CLI logged in.
RUN mkdir -p /app/data /app/data/files /app/.dws /app/.dws/home /app/.dws-im-downloads
VOLUME ["/app/data", "/app/.dws"]

# Never run as root: a compromise of the web process must not own the volume.
RUN useradd --create-home --uid 10001 relay \
    && chown -R relay:relay /app
USER relay

# dws spawns a short-lived telemetry worker on every call; without DO_NOT_TRACK
# it is orphaned to PID 1 on each CLI exit and (with no init reaper) leaves a
# zombie, eventually exhausting the container pids limit. Compose also sets it
# and enables `init: true` — both are deliberate belt and braces.
ENV HOST=0.0.0.0 \
    PORT=8000 \
    DATA_DIR=/app/data \
    FILE_DIR=/app/data/files \
    FRONTEND_DIST=/app/frontend/dist \
    DINGTALK_DWS_COMMAND=/usr/local/bin/dws \
    DINGTALK_DWS_CONFIG_DIR=/app/.dws \
    DO_NOT_TRACK=1

EXPOSE 8000

# /api/health is unauthenticated by design (see backend/app/api/health.py).
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD curl -fsS http://127.0.0.1:8000/api/health || exit 1

# Apply migrations, then serve. Migrations are idempotent, so a restart is safe.
# $HOME (dws's encrypted token store, see compose) lives inside the fresh
# /app/.dws volume on the first boot, so make sure the directory exists.
#
# tini runs as PID 1 (with -s it is also a child subreaper when the runtime
# already put docker-init ahead of it). PID 1 must be a reaper: Python never
# waits for reparented grandchildren, so every dws telemetry worker that got
# orphaned stayed a zombie until the pids cgroup (4206) filled up.
ENTRYPOINT ["/usr/bin/tini", "-s", "--"]
CMD ["sh", "-c", "mkdir -p /app/.dws/home && python -m backend.app.migrate && exec python -m uvicorn backend.app.main:app --host 0.0.0.0 --port 8000"]
