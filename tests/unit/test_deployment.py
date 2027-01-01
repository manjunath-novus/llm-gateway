from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import FastAPI
from pydantic import ValidationError

from app.core.config import Settings
from app.core.deployment import validate_deployment
from app.core.lifespan import lifespan
from scripts import seed_dev_key


def configured(**changes):
    values = {
        "environment": "production",
        "api_key_pepper": "sensitive" * 5,
        "database_url": "postgresql+asyncpg://gateway:sensitive%40pwd@db/gateway",
        "redis_url": "rediss://:sensitive@redis:6379/0",
        "allow_provider_override": False,
        "ollama_enabled": False,
        "openai_api_key": None,
        "anthropic_api_key": None,
        "gemini_api_key": None,
        "tracing_enabled": False,
    }
    return Settings(_env_file=None, **(values | changes))


@pytest.mark.parametrize("env", ["dev", "local", "test", " Development "])
def test_local_defaults(env):
    validate_deployment(
        configured(environment=env, api_key_pepper="dev", allow_provider_override=True)
    )


@pytest.mark.parametrize("env", ["prod", "production", "staging", "unknown"])
def test_nonlocal_secret_checks(env):
    with pytest.raises(ValueError, match="API_KEY_PEPPER") as error:
        validate_deployment(
            configured(
                environment=env, api_key_pepper="sensitive", redis_url="redis://redis"
            )
        )
    assert "REDIS_URL" in str(error.value)
    assert "sensitive" not in str(error.value)


@pytest.mark.parametrize(
    "field,changes",
    [
        ("database_url", {"database_url": url})
        for url in [
            "postgresql+asyncpg://u:gateway_dev_password@db/db",
            "sqlite:///db",
            "invalid",
            "postgresql+asyncpg://u@db/db",
        ]
    ]
    + [
        ("redis_url", {"redis_url": url})
        for url in [
            "redis://redis",
            "redis://:pwd@host:bad",
            "redis://:pwd@host?password=",
        ]
    ]
    + [
        ("api_key_pepper", {"api_key_pepper": "dev-insecure-pepper" * 3}),
        ("allow_provider_override", {"allow_provider_override": True}),
        (
            "openai_base_url",
            {"openai_api_key": "key", "openai_base_url": "http://remote"},
        ),
        (
            "gemini_base_url",
            {"gemini_api_key": "key", "gemini_base_url": "https://user:pwd@remote"},
        ),
        (
            "anthropic_base_url",
            {
                "anthropic_api_key": "key",
                "anthropic_base_url": "https://remote?token=x",
            },
        ),
        (
            "ollama_base_url",
            {"ollama_enabled": True, "ollama_base_url": "http://remote"},
        ),
        (
            "tracing_otlp_endpoint",
            {
                "tracing_enabled": True,
                "tracing_exporter": "otlp",
                "tracing_otlp_endpoint": "http://remote",
            },
        ),
    ],
)
def test_reject_unsafe_settings(field, changes):
    with pytest.raises(ValueError, match=field.upper()):
        validate_deployment(configured(**changes))


def test_safe_settings_and_redaction():
    settings = configured(
        ollama_enabled=True,
        ollama_base_url="http://[::1]:11434",
        openai_api_key="sensitive",
        openai_base_url="https://remote",
    )
    validate_deployment(settings)
    assert "sensitive" not in repr(settings)
    with pytest.raises(ValidationError) as exc:
        configured(tracing_otlp_endpoint="sensitive")
    assert "sensitive" not in str(exc.value)


async def test_empty_registry(monkeypatch):
    redis = AsyncMock()
    monkeypatch.setattr("app.core.lifespan.get_settings", configured)
    monkeypatch.setattr("app.core.lifespan.get_redis", redis)
    with pytest.raises(RuntimeError, match="real model provider"):
        async with lifespan(FastAPI()):
            pytest.fail("unexpected startup")
    redis.assert_not_awaited()


async def test_seed_blocked_before_session(monkeypatch):
    session = Mock()
    monkeypatch.setattr(seed_dev_key, "settings", configured())
    monkeypatch.setattr(seed_dev_key, "AsyncSessionLocal", session)
    with pytest.raises(RuntimeError, match="disabled"):
        await seed_dev_key.main()
    session.assert_not_called()
