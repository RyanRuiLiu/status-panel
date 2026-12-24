# syntax=docker/dockerfile:1
# 基础镜像以 digest 固定，保留可读 tag；digest 保证内容不可变。由 Dependabot 创建 PR 更新，所需检查通过后合并
FROM python:3.15.3-slim-bookworm@sha256:d774b04182cb28e408cc2857045ca7de23fcd4e813e901ea7c7038c0f43c8017 AS builder

RUN --mount=type=cache,target=/root/.cache/pip \
    pip install --no-cache-dir uv==0.13.14

WORKDIR /app
COPY server/pyproject.toml server/uv.lock server/.python-version ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-project
COPY server/app ./app
COPY server/config ./config
COPY server/alembic ./alembic
COPY server/alembic.ini ./
RUN uv sync --frozen --no-dev

FROM python:3.15.3-slim-bookworm@sha256:d774b04182cb28e408cc2857045ca7de23fcd4e813e901ea7c7038c0f43c8017 AS runtime

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONFAULTHANDLER=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app

COPY --from=builder --chown=33:33 /app/.venv /app/.venv
COPY --from=builder --chown=33:33 /app/app ./app
COPY --from=builder --chown=33:33 /app/config ./config
COPY --from=builder --chown=33:33 /app/alembic ./alembic
COPY --from=builder --chown=33:33 /app/alembic.ini ./

USER 33:33

EXPOSE 8000

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
