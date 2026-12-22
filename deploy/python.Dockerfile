# One image for api, worker, beat and mock_marketplace (different commands in compose).
FROM python:3.12-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 UV_PROJECT_ENVIRONMENT=/opt/venv PATH="/opt/venv/bin:$PATH" \
    PYTHONPATH=/app/apps/api:/app/apps
COPY --from=ghcr.io/astral-sh/uv:0.5 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY alembic.ini ./
COPY config ./config
COPY apps/api ./apps/api
COPY apps/mock_marketplace ./apps/mock_marketplace
COPY scripts ./scripts
RUN useradd --system --uid 10001 --home /app shoppilot && chown -R shoppilot /app
USER shoppilot
EXPOSE 8000
STOPSIGNAL SIGTERM
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--timeout-graceful-shutdown", "20"]
