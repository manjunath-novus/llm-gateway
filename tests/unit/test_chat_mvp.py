from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import fakeredis.aioredis
import pytest
from httpx import ASGITransport, AsyncClient

from app.api.deps import AuthContext, GuardContext, enforce_tenant_guards, get_redis_dep
from app.core.phase1_lifespan import lifespan
from app.db.session import get_db_session
from app.main import app
from app.models import ApiKey, Tenant
from app.services.rate_limiter import RateLimitResult


def _mock_guard_context() -> GuardContext:
    tenant = Tenant(
        id=uuid4(),
        name="unit-test-tenant",
        rpm_limit=60,
        tpm_limit=100_000,
        monthly_budget_microdollars=50_000_000,
    )
    api_key = ApiKey(
        id=uuid4(),
        tenant_id=tenant.id,
        name="unit-test-key",
        key_prefix="gw_live_unittest",
        key_hash="0" * 64,
    )
    rl = RateLimitResult(
        allowed=True,
        limit_type="ok",
        rpm_used=1,
        rpm_limit=60,
        tpm_used=100,
        tpm_limit=100_000,
        retry_after_seconds=0,
        member_id="unit_test_member",
    )
    return GuardContext(
        auth=AuthContext(tenant=tenant, api_key=api_key),
        rate_limit=rl,
        spent_microdollars=0,
    )


@pytest.mark.asyncio
async def test_health_live() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.get("/health/live")
    assert res.status_code == 200
    assert res.json() == {"status": "ok", "service": "LLM Gateway"}


@pytest.mark.asyncio
async def test_chat_completions_mock() -> None:
    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    mock_session = AsyncMock()
    mock_session.add = Mock()

    async def _override_db() -> AsyncIterator[AsyncMock]:
        yield mock_session

    async def _override_redis():
        return fake_redis

    app.dependency_overrides[enforce_tenant_guards] = _mock_guard_context
    app.dependency_overrides[get_db_session] = _override_db
    app.dependency_overrides[get_redis_dep] = _override_redis

    try:
        async with lifespan(app):
            transport = ASGITransport(app=app)
            payload = {
                "model": "gateway-fast",
                "messages": [{"role": "user", "content": "Explain database indexing"}],
            }
            async with AsyncClient(transport=transport, base_url="http://test") as client:
                res = await client.post("/v1/chat/completions", json=payload)
    finally:
        app.dependency_overrides.clear()
        await fake_redis.aclose()

    assert res.status_code == 200
    body = res.json()
    assert body["id"].startswith("req_")
    assert body["model"] == "gateway-fast"
    assert "Explain database indexing" in body["choices"][0]["message"]["content"]
    assert res.headers["X-Gateway-Provider"] == "mock"
    assert res.headers["X-Gateway-Fallback"] == "false"