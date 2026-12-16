FROM python:3.15.3-slim-bookworm AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /uvx /bin/
WORKDIR /app
COPY server/pyproject.toml server/uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY server/app ./app
COPY server/config ./config
COPY server/alembic ./alembic
COPY server/alembic.ini ./
RUN uv sync --frozen --no-dev

FROM python:3.15.3-slim-bookworm
WORKDIR /app
COPY --from=builder /app/.venv /app/.venv
COPY --from=builder /app/app ./app
COPY --from=builder /app/config ./config
COPY --from=builder /app/alembic ./alembic
COPY --from=builder /app/alembic.ini ./
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
USER 33:33
