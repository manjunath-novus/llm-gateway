from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI

from app.core.config import Settings
from app.core.lifespan import lifespan


@pytest.mark.parametrize(
    ("environment", "mock_registered"), [("production", False), ("test", True)]
)
async def test_startup_mock_registration(environment, mock_registered, monkeypatch):
    settings = Settings(
        _env_file=None,
        environment=environment,
        ollama_enabled=True,
        ollama_base_url="http://localhost:11434",
        ollama_model="test",
    )
    monkeypatch.setattr("app.core.lifespan.get_settings", lambda: settings)
    monkeypatch.setattr("app.core.lifespan.get_redis", AsyncMock())
    monkeypatch.setattr("app.core.lifespan.close_redis", AsyncMock())
    monkeypatch.setattr("app.core.lifespan.engine", Mock(dispose=AsyncMock()))
    gateway = FastAPI(lifespan=lifespan)
    async with lifespan(gateway):
        assert gateway.state.provider_registry.contains("mock") is mock_registered
