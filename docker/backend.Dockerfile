# The simulation backend, and the step that prepares its database.  Build context: the
# root of the repository.  Every base image is pinned by the digest of its multi-platform
# index, so the same line works on arm64 and on x86-64.

# uv 0.12.3
FROM ghcr.io/astral-sh/uv:0.12.3@sha256:2d890623d310b57771ce840f0da5eed5fc6d657da05ffaa45d82797b53fa3abc AS uv

# Python 3.12.13, Debian 13 slim
FROM python:3.12.13-slim@sha256:229a2c5bfa27522db7815ea81f9bed70af17ccb9de9fc7ad142b1877b5830d36 AS base

FROM base AS build
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
WORKDIR /app
COPY .python-version .node-version pyproject.toml uv.lock ./
COPY frontend/package.json frontend/package.json
COPY scripts/check-versions.sh scripts/check-versions.sh
# A wrong Python or uv ends the build here.  The output is kept, because uv itself is not
# part of the finished image.
RUN PYTHON=/usr/local/bin/python scripts/check-versions.sh python uv > build-versions.txt \
    && cat build-versions.txt
RUN uv sync --frozen --no-dev --no-install-project
COPY backend/ota_sim backend/ota_sim
COPY backend/migrations backend/migrations
RUN .venv/bin/python -m compileall -q backend

FROM base
RUN useradd --system --uid 10001 --no-create-home --shell /usr/sbin/nologin ota
WORKDIR /app
COPY alembic.ini ./
COPY --from=build /app/build-versions.txt ./
COPY --from=build /app/.venv .venv
COPY --from=build /app/backend backend
COPY docker/prepare_database.py docker/prepare_database.py
ENV PATH=/app/.venv/bin:$PATH \
    PYTHONPATH=/app/backend \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
USER 10001
EXPOSE 8000
# 0.0.0.0 is the inside of the container.  Who can reach it is decided in compose.yaml,
# which publishes the port on 127.0.0.1 only.  One worker, always: the process owns the
# simulation, and WEB_CONCURRENCY must not change that.
CMD ["python", "-m", "uvicorn", "ota_sim.api.app:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
