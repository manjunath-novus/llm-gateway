"""Register adapters whose required configuration is present."""

import httpx
from pydantic import SecretStr

from app.core.config import Settings
from app.providers.anthropic import AnthropicProvider
from app.providers.gemini import GeminiProvider
from app.providers.ollama import OllamaProvider
from app.providers.openai import OpenAIProvider
from app.providers.registry import ProviderRegistry


def _configured(key: SecretStr | None, base_url: str, model: str) -> bool:
    return bool(
        key and key.get_secret_value().strip() and base_url.strip() and model.strip()
    )


def register_configured_providers(
    registry: ProviderRegistry, client: httpx.AsyncClient, settings: Settings
) -> None:
    if _configured(
        settings.openai_api_key, settings.openai_base_url, settings.openai_model
    ):
        registry.register("openai", OpenAIProvider(client=client, settings=settings))
    if _configured(
        settings.gemini_api_key, settings.gemini_base_url, settings.gemini_model
    ):
        registry.register("gemini", GeminiProvider(client=client, settings=settings))
    if _configured(
        settings.anthropic_api_key,
        settings.anthropic_base_url,
        settings.anthropic_model,
    ):
        registry.register(
            "anthropic", AnthropicProvider(client=client, settings=settings)
        )
    if (
        settings.ollama_enabled
        and settings.ollama_base_url.strip()
        and settings.ollama_model.strip()
    ):
        registry.register("ollama", OllamaProvider(client=client, settings=settings))
