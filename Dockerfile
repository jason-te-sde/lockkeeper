# One image for every role: API, worker, mock Jira, load generator and cluster audit.
FROM python:3.12.16-slim-bookworm AS builder
RUN apt-get update \
    && apt-get install -y --no-install-recommends git ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.13.15 /uv /usr/local/bin/uv
WORKDIR /app
# Compile bytecode at build time: the runtime user cannot write it, so without it every process,
# including the tool server each task run starts, compiles every module it imports.
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never UV_COMPILE_BYTECODE=1
COPY pyproject.toml uv.lock ./
COPY src ./src
RUN uv sync --frozen --no-dev --no-editable

FROM python:3.12.16-slim-bookworm
RUN apt-get update \
    && apt-get install -y --no-install-recommends tini \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 10001 --create-home --shell /usr/sbin/nologin lockkeeper
WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY eval/fixtures/ /app/fixtures/
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1
USER 10001
ENTRYPOINT ["/usr/bin/tini", "--", "lockkeeper"]
