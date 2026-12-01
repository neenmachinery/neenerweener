FROM node:22.23.5-slim AS frontend
WORKDIR /app/frontend
RUN corepack enable
COPY frontend/package.json frontend/pnpm-lock.yaml ./
RUN pnpm install --frozen-lockfile
COPY frontend/ ./
RUN pnpm build

FROM python:3.13.18-slim
RUN apt-get update \
    && apt-get install -y --no-install-recommends openssh-client tzdata \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.12.17 /uv /uvx /usr/local/bin/
# No uv cache in the image; write .pyc files now, since the runtime user cannot write under /app.
ENV UV_NO_CACHE=1 UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy
WORKDIR /app/backend
# Dependencies first, so a backend code change reuses this layer. The project has no
# [build-system], so uv never installs it: this one sync is the whole environment.
COPY backend/pyproject.toml backend/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
# The site shows Toronto time; fail the build, not the first request, if the zone data is missing.
RUN /app/backend/.venv/bin/python -c 'from zoneinfo import ZoneInfo; ZoneInfo("America/Toronto")'
COPY backend/ /app/backend/
RUN /app/backend/.venv/bin/python -m compileall -q /app/backend/*.py /app/backend/migrations
COPY posts/ /app/posts/
COPY code/ /app/code/
COPY --from=frontend /app/frontend/dist/ /app/frontend/dist/
# /app stays root-owned: the app user can read the code but not change it. The app writes only
# to temporary directories (ssh-keygen verify in machine_auth.py), which use /tmp.
RUN useradd --create-home app
USER app
# shortcut: startup migrations assume one replica; add a PostgreSQL advisory lock before scaling out.
CMD ["sh", "-c", "cd /app/backend && /app/backend/.venv/bin/alembic upgrade head && /app/backend/.venv/bin/python -c 'import app; app.require_post_catalog_ready()' && exec /app/backend/.venv/bin/uvicorn app:app --host 0.0.0.0 --port ${PORT:-8000} --no-access-log --no-proxy-headers"]
