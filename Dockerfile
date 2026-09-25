# tailgate — self-hosted pre-order engine
FROM python:3.13-slim AS base

# no .pyc, unbuffered logs, uv for fast installs
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_COMPILE_BYTECODE=1

COPY --from=ghcr.io/astral-sh/uv:latest /uv /uvx /bin/

WORKDIR /app

# install dependencies first (layer cache)
COPY pyproject.toml README.md uv.lock ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-install-project

# install the app itself
COPY src ./src
RUN uv sync --frozen --no-dev

EXPOSE 8000

CMD ["uv", "run", "--no-sync", "python", "-m", "tailgate.main", "--host", "0.0.0.0", "--port", "8000"]
