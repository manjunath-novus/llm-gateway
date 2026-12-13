from collections.abc import AsyncIterator
from uuid import uuid4

import fakeredis.aioredis
import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.api.deps import get_redis_dep
from app.core.config import get_settings
from app.core.security import generate_api_key
from app.db.base import Base
from app.db.session import get_db_session
from app.main import app
from app.models import ApiKey, Tenant, UsageLog
from app.providers.mock import MockProvider
from app.providers.registry import ProviderRegistry


@pytest.fixture
async def gateway_client() -> AsyncIterator[tuple[AsyncClient, async_sessionmaker[AsyncSession], str]]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False
    )
    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    settings = get_settings()

    # Seed tenant + API key
    generated = generate_api_key(settings.api_key_pepper.get_secret_value())
    async with session_factory() as session:
        tenant = Tenant(
            id=uuid4(),
            name="test-tenant",
            rpm_limit=2,
            tpm_limit=10_000,
            monthly_budget_microdollars=1_000_000,
        )
        session.add(tenant)
        await session.flush()

        api_key = ApiKey(
            tenant_id=tenant.id,
            name="test-key",
            key_prefix=generated.key_prefix,
            key_hash=generated.key_hash,
        )
        session.add(api_key)
        await session.commit()

    registry = ProviderRegistry()
    registry.register("mock", MockProvider(latency_ms=0, fail_rate=0.0))

    app.state.settings = settings
    app.state.redis = fake_redis
    app.state.provider_registry = registry
    app.state.ready = True

    async def _override_db() -> AsyncIterator[AsyncSession]:
        async with session_factory() as s:
            yield s

    async def _override_redis():
        return fake_redis

    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_redis_dep] = _override_redis

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        yield client, session_factory, generated.plaintext_key

    app.dependency_overrides.clear()
    await fake_redis.aclose()
    await engine.dispose()


@pytest.mark.asyncio
async def test_phase2_auth_rate_limit_and_usage_logging(gateway_client) -> None:
    client, session_factory, api_key = gateway_client
    payload = {
        "model": "gateway-fast",
        "messages": [{"role": "user", "content": "Test metering"}],
    }

    # 1. Missing key -> 401
    unauth = await client.post("/v1/chat/completions", json=payload)
    assert unauth.status_code == 401

    # 2. First 2 valid calls succeed (rpm_limit=2)
    headers = {"Authorization": f"Bearer {api_key}"}
    r1 = await client.post("/v1/chat/completions", json=payload, headers=headers)
    assert r1.status_code == 200
    assert r1.headers["X-RateLimit-Remaining-RPM"] == "1"

    r2 = await client.post("/v1/chat/completions", json=payload, headers=headers)
    assert r2.status_code == 200
    assert r2.headers["X-RateLimit-Remaining-RPM"] == "0"

    # 3. 3rd call within window -> 429
    r3 = await client.post("/v1/chat/completions", json=payload, headers=headers)
    assert r3.status_code == 429
    assert int(r3.headers["Retry-After"]) >= 1

    # 4. Verify 2 rows persisted in usage_logs
    async with session_factory() as session:
        logs = (await session.execute(select(UsageLog))).scalars().all()
        assert len(logs) == 2
        assert all(log.status_code == 200 and log.total_tokens > 0 for log in logs)