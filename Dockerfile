FROM python:3.12-slim-bookworm AS build
WORKDIR /srv/gateway
RUN python -m pip install --no-cache-dir uv==0.13.15
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project --no-python-downloads

FROM python:3.12-slim-bookworm AS runtime
ENV PATH="/srv/gateway/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 \
    ENVIRONMENT=production ALLOW_PROVIDER_OVERRIDE=false OLLAMA_ENABLED=false
WORKDIR /srv/gateway
RUN groupadd --gid 10001 gateway && useradd --no-create-home --uid 10001 --gid gateway gateway
COPY --from=build /srv/gateway/.venv ./.venv
COPY app ./app
COPY alembic ./alembic
COPY alembic.ini ./
USER 10001:10001
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=4s --start-period=15s --retries=5 \
    CMD ["python", "-c", "from urllib.request import urlopen; urlopen('http://127.0.0.1:8000/health/ready', timeout=3).close()"]
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--no-proxy-headers"]
