import asyncio
import logging

from asyncpg import PostgresError
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

import app.telemetry.tracing as request_observability
from app.api.chat import router as chat_router
from app.api.models import router as models_router
from app.core.config import get_settings
from app.core.lifespan import lifespan
from app.db.session import engine
from app.telemetry.metrics import install_metrics

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)

logger = logging.getLogger(__name__)
READINESS_TIMEOUT_SECONDS = 2.0

settings = get_settings()

app = FastAPI(
    title=settings.app_name,
    openapi_url="/openapi.json" if settings.is_local_environment else None,
    description=(
        "Multi-provider LLM API gateway with unified "
        "chat completions and provider abstraction."
    ),
    version="0.1.0",
    lifespan=lifespan,
)


request_observability.install_observability(app)


@app.get(
    "/health/live",
    tags=["Health"],
)
async def health_live() -> dict[str, str]:
    return {
        "status": "ok",
        "service": settings.app_name,
    }


@app.get(
    "/health/ready",
    tags=["Health"],
)
async def health_ready(
    request: Request,
) -> JSONResponse:
    ready = getattr(request.app.state, "ready", False)
    client = getattr(request.app.state, "http_client", None)
    registry = getattr(request.app.state, "provider_registry", None)

    redis = getattr(request.app.state, "redis", None)
    if (
        not ready
        or redis is None
        or client is None
        or client.is_closed
        or registry is None
        or len(registry) == 0
    ):
        return JSONResponse(status_code=503, content={"status": "not_ready"})

    dependency = "database"
    try:
        async with asyncio.timeout(READINESS_TIMEOUT_SECONDS):
            async with engine.connect() as connection:
                await connection.execute(text("SELECT 1"))
            dependency = "redis"
            if not await redis.ping():
                return JSONResponse(status_code=503, content={"status": "not_ready"})
    except (OSError, PostgresError, RedisError, SQLAlchemyError) as exc:
        # Driver exceptions may include credentials or connection details.
        logger.warning(
            "Readiness check failed for %s (%s)", dependency, type(exc).__name__
        )
        return JSONResponse(status_code=503, content={"status": "not_ready"})

    return JSONResponse(
        status_code=200,
        content={
            "status": "ready",
            "providers": registry.list_providers(),
        },
    )


app.include_router(chat_router)
app.include_router(models_router)

install_metrics(app, enabled=settings.metrics_enabled)
