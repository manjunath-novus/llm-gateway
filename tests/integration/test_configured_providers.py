from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI

from app.core.config import Settings
from app.core.lifespan import lifespan
from app.providers.registry import ProviderRegistry
from app.services.routing_policy import build_routing_plan


@pytest.fixture
def isolated_settings(monkeypatch):
    # Suppress both the user's .env and any external credentials in the test environment.
    for name in ("OPENAI_API_KEY", "GEMINI_API_KEY", "ANTHROPIC_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("app.core.lifespan.get_redis", AsyncMock())
    monkeypatch.setattr("app.core.lifespan.close_redis", AsyncMock())
    monkeypatch.setattr("app.core.lifespan.engine", Mock(dispose=AsyncMock()))
    return Settings(
        _env_file=None,
        environment="test",
        default_provider="mock",
        openai_api_key=None,
        gemini_api_key=None,
        anthropic_api_key=None,
        ollama_enabled=True,
    )


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({}, ["mock", "ollama"]),
        (
            {"openai_api_key": "", "gemini_api_key": "  ", "anthropic_api_key": ""},
            ["mock", "ollama"],
        ),
        ({"openai_api_key": "test-key"}, ["mock", "ollama", "openai"]),
        (
            {"gemini_api_key": "test-key", "anthropic_api_key": "test-key"},
            ["anthropic", "gemini", "mock", "ollama"],
        ),
        ({"openai_api_key": "test-key", "openai_model": ""}, ["mock", "ollama"]),
        ({"gemini_api_key": "test-key", "gemini_base_url": " "}, ["mock", "ollama"]),
        ({"ollama_enabled": False}, ["mock"]),
        ({"ollama_base_url": ""}, ["mock"]),
    ],
)
async def test_startup_registers_only_configured_adapters(
    isolated_settings, monkeypatch, overrides, expected
):
    values = isolated_settings.model_dump()
    values.update(overrides)
    settings = Settings(_env_file=None, **values)
    monkeypatch.setattr("app.core.lifespan.get_settings", lambda: settings)
    gateway = FastAPI(lifespan=lifespan)
    async with lifespan(gateway):
        registry: ProviderRegistry = gateway.state.provider_registry
        assert registry.list_providers() == expected
        assert not gateway.state.http_client.is_closed
    assert gateway.state.http_client.is_closed


async def test_configured_secondary_becomes_primary(isolated_settings, monkeypatch):
    settings = Settings(
        _env_file=None,
        **{**isolated_settings.model_dump(), "openai_api_key": "test-key"},
    )
    monkeypatch.setattr("app.core.lifespan.get_settings", lambda: settings)
    gateway = FastAPI(lifespan=lifespan)
    async with lifespan(gateway):
        registry = gateway.state.provider_registry
        plan = build_routing_plan("gateway-fast", settings, registry.list_providers())
        assert plan.primary_provider == "openai"
        assert plan.candidates == ["openai", "mock"]
        assert not registry.contains("gemini")
