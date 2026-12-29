import asyncio
from unittest.mock import AsyncMock, Mock

import fakeredis.aioredis
import pytest
from httpx import ASGITransport, AsyncClient
from redis.exceptions import RedisError
from sqlalchemy.ext.asyncio import create_async_engine
from starlette.datastructures import State

from app import main
from app.providers.mock import MockProvider
from app.providers.registry import ProviderRegistry


@pytest.fixture
async def health_env(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    monkeypatch.setattr(main, "engine", engine)
    registry = ProviderRegistry()
    registry.register("mock", MockProvider(latency_ms=0, fail_rate=0))
    redis = fakeredis.aioredis.FakeRedis()
    state = State()
    monkeypatch.setattr(main.app, "state", state)
    state.ready = True
    state.provider_registry = registry
    state.redis = redis
    try:
        async with AsyncClient(
            transport=ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            state.http_client = client
            yield client, state
    finally:
        await redis.aclose()
        await engine.dispose()


async def test_ready_with_reachable_storage(health_env):
    client, _ = health_env
    response = await client.get("/health/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready", "providers": ["mock"]}


@pytest.mark.parametrize("dependency", ["database", "redis"])
async def test_outage_keeps_liveness_and_recovers(health_env, dependency, monkeypatch):
    client, state = health_env
    with monkeypatch.context() as patch:
        failure = (ConnectionError if dependency == "database" else RedisError)(
            "private connection details"
        )
        if dependency == "database":
            patch.setattr(main.engine.sync_engine, "connect", Mock(side_effect=failure))
        else:
            patch.setattr(state.redis, "ping", AsyncMock(side_effect=failure))

        response = await client.get("/health/ready")
        assert response.status_code == 503
        assert response.json() == {"status": "not_ready"}
        assert (await client.get("/health/live")).status_code == 200

    assert (await client.get("/health/ready")).status_code == 200


async def test_readiness_times_out(health_env, monkeypatch):
    client, state = health_env
    monkeypatch.setattr(main, "READINESS_TIMEOUT_SECONDS", 0.1)
    monkeypatch.setattr(state.redis, "ping", asyncio.Event().wait)
    async with asyncio.timeout(2):
        response = await client.get("/health/ready")
    assert response.status_code == 503


@pytest.mark.parametrize(
    "field", ["ready", "http_client", "provider_registry", "redis"]
)
async def test_incomplete_startup_skips_io(health_env, field, monkeypatch):
    client, state = health_env
    connect = Mock()
    monkeypatch.setattr(main.engine.sync_engine, "connect", connect)
    delattr(state, field)
    assert (await client.get("/health/ready")).status_code == 503
    connect.assert_not_called()


async def test_negative_redis_ping_fails_readiness(health_env, monkeypatch):
    client, state = health_env
    monkeypatch.setattr(state.redis, "ping", AsyncMock(return_value=False))
    assert (await client.get("/health/ready")).status_code == 503
