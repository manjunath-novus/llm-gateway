import logging

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app.api.chat import router as chat_router
from app.api.models import router as models_router
from app.core.config import get_settings
from app.core.lifespan import lifespan

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)

settings = get_settings()

app = FastAPI(
    title=settings.app_name,
    description=(
        "Multi-provider LLM API gateway with unified "
        "chat completions and provider abstraction."
    ),
    version="0.1.0",
    lifespan=lifespan,
)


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

    if (
        not ready
        or client is None
        or client.is_closed
        or registry is None
        or len(registry) == 0
    ):
        return JSONResponse(
            status_code=503,
            content={"status": "not_ready"},
        )

    return JSONResponse(
        status_code=200,
        content={
            "status": "ready",
            "providers": registry.list_providers(),
        },
    )


app.include_router(chat_router)
app.include_router(models_router)
