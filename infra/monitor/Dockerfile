FROM python:3.13-slim
WORKDIR /app
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock README.md ./
RUN uv sync --frozen --no-dev --no-install-project
COPY scripts/scheduler_outcome.py scripts/scheduler_watchdog.py scripts/
ENV PYTHONDONTWRITEBYTECODE=1
USER 65534:65534
CMD ["/app/.venv/bin/uvicorn","scripts.scheduler_watchdog:app","--host","0.0.0.0","--port","8080","--no-access-log"]
