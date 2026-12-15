# The x402 API as one container (README, "Run it in a container").
#
#   docker build -t x402-api .
#   docker run --env-file .env -v "$PWD/data:/app/data" -p 127.0.0.1:4021:4021 x402-api
#
# All config comes from the environment (SPEC.md §6, .env.example); nothing secret is baked in,
# and .dockerignore keeps every *.env file out of the build. data/ holds the sales ledger, so
# mount it: without a volume the ledger goes with the container.

# Base images pinned by digest, as CI pins its actions. uv matches the version CI uses.
FROM ghcr.io/astral-sh/uv:0.13.10@sha256:a3ea1357342c1a4bf9a0c53a3deb1b55379aefa037338d8113d5771efa01774f AS uv
FROM python:3.12-slim-trixie@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159 AS base

# ---------- build: the locked dependencies, into /app/.venv ----------

FROM base AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_LOCKED=1 UV_NO_DEV=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    uv sync

# ---------- runtime: no uv, no build cache, a non-root user ----------

FROM base
RUN groupadd --system --gid 10001 x402 \
    && useradd --system --uid 10001 --gid x402 --no-create-home --shell /usr/sbin/nologin x402
WORKDIR /app
COPY --from=build /app/.venv .venv
# Paths in .env.example are relative to the repo root, which is /app here, so the same .env works.
COPY app app
COPY openapi.yaml API.md ./
COPY fixtures/snapshots fixtures/snapshots
# The ledger's folder, owned by the app user, so a new named volume mounted here inherits it.
RUN mkdir data && chown x402:x402 data

USER x402
ENV PATH=/app/.venv/bin:$PATH PYTHONUNBUFFERED=1 \
    UVICORN_HOST=0.0.0.0 UVICORN_PORT=4021 \
    # Trust X-Forwarded-For and X-Forwarded-Proto from any address, so behind a TLS proxy the x402
    # `resource` URL in a 402 is https. Safe only if nothing but your proxy reaches this port:
    # otherwise set FORWARDED_ALLOW_IPS to the proxy's address.
    FORWARDED_ALLOW_IPS=*
EXPOSE 4021

HEALTHCHECK --interval=30s --timeout=5s --start-period=30s --start-interval=2s --retries=3 \
    CMD python -c "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ[\"UVICORN_PORT\"]}/health', timeout=4)"

CMD ["uvicorn", "app.main:create_app", "--factory", "--proxy-headers"]
