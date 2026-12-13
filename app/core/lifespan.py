import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI

from app.core.config import get_settings
from app.providers.anthropic import AnthropicProvider
from app.providers.gemini import GeminiProvider
from app.providers.mock import MockProvider
from app.providers.ollama import OllamaProvider
from app.providers.openai import OpenAIProvider
from app.providers.registry import ProviderRegistry

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    settings = get_settings()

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

        registry.register(
            "mock",
            MockProvider(
                latency_ms=settings.mock_latency_ms,
                fail_rate=settings.mock_fail_rate,
            ),
        )
        registry.register(
            "openai",
            OpenAIProvider(client=client, settings=settings),
        )
        registry.register(
            "gemini",
            GeminiProvider(client=client, settings=settings),
        )
        registry.register(
            "anthropic",
            AnthropicProvider(client=client, settings=settings),
        )
        registry.register(
            "ollama",
            OllamaProvider(client=client, settings=settings),
        )

        app.state.settings = settings
        app.state.http_client = client
        app.state.provider_registry = registry
        app.state.ready = True

        logger.info(
            "Gateway started. Registered providers: %s",
            ", ".join(registry.list_providers()),
        )

        try:
            yield
        finally:
            app.state.ready = False
            logger.info("Gateway shutting down; closing HTTP connection pool")
