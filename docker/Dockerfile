# Stage 1: Build Angular frontend
FROM node:26-alpine@sha256:5f34ae846dc28d3666d2929d94301a3cf79ca946c36f467525ee869dfb171e33 AS frontend-build
WORKDIR /app/frontend
COPY frontend/package*.json ./
RUN npm_config_allow_remote=root npm ci
COPY frontend/ ./
RUN npm run build

# Stage 2: Python backend + serve Angular dist
FROM python:3.15-slim-trixie@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d
WORKDIR /app

# Apply Debian security updates published since the pinned base image was built.
RUN apt-get update && \
    apt-get upgrade -y --with-new-pkgs --no-install-recommends && \
    apt-get install -y --no-install-recommends ca-certificates gosu && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*

# Create app user/group
RUN addgroup --gid 1000 appgroup && \
    adduser --uid 1000 --ingroup appgroup --gecos "" --shell /bin/false appuser

ENV PUID=1000
ENV PGID=1000

ARG APP_COMMIT=dev
ARG APP_VERSION=
ARG APP_CHANNEL=custom
ARG APP_BUILD_SOURCE=local
ENV APP_COMMIT=${APP_COMMIT}
ENV APP_VERSION=${APP_VERSION}
ENV APP_CHANNEL=${APP_CHANNEL}
ENV APP_BUILD_SOURCE=${APP_BUILD_SOURCE}
ENV APP_INSTALL_TYPE=docker
# Limit heap retained by glibc after concurrent scans on memory-constrained NAS devices.
ENV MALLOC_ARENA_MAX=2
LABEL io.gaps.updater.protocol="1"
LABEL io.gaps.web-access="1"


COPY backend/requirements.txt ./
# Keep packaging tools out of the runtime after installing and checking dependencies.
RUN python -m pip install --no-cache-dir -r requirements.txt && \
    python -m pip check && \
    python -m pip uninstall -y setuptools wheel pip

COPY backend/ ./

# Copy Angular build output
COPY --from=frontend-build /app/frontend/dist/gaps-2 /app/frontend/dist/gaps-2

# Create data directory for persistent config
RUN mkdir -p /app/data

EXPOSE 4277

# Copy entrypoint
COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

ENTRYPOINT ["/entrypoint.sh"]

# Single worker is intentional: services hold in-memory state (movie caches,
# Plex server connections, scan progress, tokens). Multiple worker processes
# would each have their own copy, breaking scan progress polling and causing
# inconsistent auth state between requests. If the worker crashes, gunicorn's
# master auto-respawns it; Docker's restart policy handles master-level failures.
CMD ["gunicorn", "--bind", "0.0.0.0:4277", "--workers", "1", "--threads", "4", "wsgi:app"]
