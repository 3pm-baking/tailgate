# syntax=docker/dockerfile:1
# tailgate — self-hosted pre-order engine
#
# Multi-stage: builder runs uv (wheel cache stays in a BuildKit cache
# mount, not in the image); runtime copies only the venv + source, so
# uv and the cache never ship to production.

FROM python:3.13-slim AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy

# pinned uv: same resolver everywhere, no surprise lockfile drift
COPY --from=ghcr.io/astral-sh/uv:0.8.22 /uv /uvx /bin/

WORKDIR /app

# install dependencies first (layer cache): only these files change when
# deps change, so code edits reuse the dependency layer
COPY pyproject.toml README.md uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project

# install the app itself
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev

FROM python:3.13-slim AS runtime

# no .pyc writes at runtime (bytecode is precompiled by uv in the venv);
# unbuffered logs; venv tools resolve first so `python` is the venv one
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH=/app/.venv/bin:$PATH

WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/src /app/src

EXPOSE 8000

CMD ["python", "-m", "tailgate.main", "--host", "0.0.0.0", "--port", "8000"]
