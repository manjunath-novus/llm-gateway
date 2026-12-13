import logging
from typing import Annotated
from uuid import uuid4

from fastapi import (
    APIRouter,
    Header,
    HTTPException,
    Request,
    Response,
)

from app.api.models import resolve_default_provider
from app.core.config import Settings
from app.providers.base import ProviderError
from app.providers.registry import ProviderRegistry
from app.schemas.chat import ChatRequest, ChatResponse

logger = logging.getLogger(__name__)


router = APIRouter(
    prefix="/v1",
    tags=["Chat"],
)


@router.post(
    "/chat/completions",
    response_model=ChatResponse,
)
async def create_chat_completion(
    payload: ChatRequest,
    request: Request,
    response: Response,
    provider_override: Annotated[
        str | None,
        Header(alias="X-Provider-Override"),
    ] = None,
) -> ChatResponse:
    request_id = f"req_{uuid4().hex}"

    settings: Settings = request.app.state.settings
    registry: ProviderRegistry = request.app.state.provider_registry

    response_headers = {
        "X-Request-ID": request_id,
        "X-Gateway-Fallback": "false",
    }

    try:
        provider_name = resolve_default_provider(
            model=payload.model,
            settings=settings,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
            headers=response_headers,
        ) from exc

    if provider_override is not None:
        if not settings.allow_provider_override or settings.environment.lower() not in {
            "development",
            "dev",
            "local",
            "test",
        }:
            raise HTTPException(
                status_code=403,
                detail="Provider override is disabled",
                headers=response_headers,
            )

        provider_name = provider_override.strip().lower()

    if not registry.contains(provider_name):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unsupported provider '{provider_name}'. "
                f"Available providers: "
                f"{', '.join(registry.list_providers())}"
            ),
            headers=response_headers,
        )

    provider = registry.get(provider_name)
    response_headers["X-Gateway-Provider"] = provider_name

    logger.info(
        "Chat request started: request_id=%s model=%s provider=%s",
        request_id,
        payload.model,
        provider_name,
    )

    try:
        result = await provider.complete(
            request=payload,
            request_id=request_id,
        )
    except ProviderError as exc:
        logger.warning(
            "Provider request failed: request_id=%s provider=%s status_code=%s",
            request_id,
            provider_name,
            exc.status_code,
        )

        status_code = exc.status_code

        if status_code in {401, 403, 404}:
            status_code = 502

        if not 400 <= status_code <= 599:
            status_code = 502

        raise HTTPException(
            status_code=status_code,
            detail=str(exc),
            headers=response_headers,
        ) from exc

    for name, value in response_headers.items():
        response.headers[name] = value

    logger.info(
        "Chat request completed: request_id=%s provider=%s total_tokens=%s",
        request_id,
        provider_name,
        result.usage.total_tokens,
    )

    return result
