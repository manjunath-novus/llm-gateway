import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from app.core.config import get_settings
from app.core.redis import close_redis, get_redis
from app.db.session import engine
from app.providers.anthropic import AnthropicProvider
from app.providers.gemini import GeminiProvider
from app.providers.mock import MockProvider
from app.providers.ollama import OllamaProvider
from app.providers.openai import OpenAIProvider
from app.providers.registry import ProviderRegistry

logger = logging.getLogger(__name__)


def _register_local_mock(
    registry: ProviderRegistry, enabled: bool, provider: MockProvider
) -> None:
    if enabled:
        registry.register("mock", provider)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()
    redis = await get_redis()

    timeout = httpx.Timeout(
        timeout=settings.request_timeout_seconds,
        connect=settings.connect_timeout_seconds,
        pool=settings.pool_timeout_seconds,
    )
    limits = httpx.Limits(
        max_connections=settings.http_max_connections,
        max_keepalive_connections=settings.http_max_keepalive_connections,
        keepalive_expiry=settings.http_keepalive_expiry_seconds,
    )

    async with httpx.AsyncClient(
        timeout=timeout,
        limits=limits,
        follow_redirects=False,
    ) as client:
        registry = ProviderRegistry()
        _register_local_mock(
            registry,
            settings.is_local_environment,
            MockProvider(
                latency_ms=settings.mock_latency_ms,
                fail_rate=settings.mock_fail_rate,
            ),
        )
        registry.register("openai", OpenAIProvider(client=client, settings=settings))
        registry.register("gemini", GeminiProvider(client=client, settings=settings))
        registry.register("anthropic", AnthropicProvider(client=client, settings=settings))
        registry.register("ollama", OllamaProvider(client=client, settings=settings))

        app.state.settings = settings
        app.state.redis = redis
        app.state.http_client = client
        app.state.provider_registry = registry
        app.state.ready = True

        logger.info("Gateway v2 started with Redis + Postgres metering")

        try:
            yield
        finally:
            app.state.ready = False
            await close_redis()
            await engine.dispose()
