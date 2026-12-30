from collections.abc import AsyncIterator
from uuid import uuid4

import fakeredis.aioredis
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
from app.providers.base import ProviderError
from app.providers.mock import MockProvider
from app.providers.registry import ProviderRegistry
from app.schemas.chat import (
    ChatRequest,
    ChatResponse,
    ChoiceMessage,
    UsageInfo,
)
from app.services.circuit_breaker import CircuitState, ProviderCircuitBreaker


class _FailingProvider:
    def __init__(self, name: str, status_code: int, message: str) -> None:
        self.name = name
        self.status_code = status_code
        self.message = message
        self.calls = 0

    async def complete(self, request: ChatRequest, request_id: str) -> ChatResponse:
        self.calls += 1
        raise ProviderError(self.name, self.status_code, self.message)


class _FlakyProvider:
    def __init__(
        self, name: str, failures_before_ok: int, status_code: int = 429
    ) -> None:
        self.name = name
        self.failures_before_ok = failures_before_ok
        self.status_code = status_code
        self.calls = 0

    async def complete(self, request: ChatRequest, request_id: str) -> ChatResponse:
        self.calls += 1
        if self.calls <= self.failures_before_ok:
            raise ProviderError(
                self.name,
                self.status_code,
                f"{self.name} transient {self.status_code}",
            )
        return ChatResponse(
            id=request_id,
            model=request.model,
            choices=[
                {
                    "index": 0,
                    "message": ChoiceMessage(role="assistant", content="recovered"),
                    "finish_reason": "stop",
                }
            ],
            usage=UsageInfo(prompt_tokens=5, completion_tokens=3, total_tokens=8),
        )


@pytest.fixture
async def failover_env() -> AsyncIterator[
    tuple[
        AsyncClient,
        async_sessionmaker[AsyncSession],
        str,
        fakeredis.aioredis.FakeRedis,
        ProviderRegistry,
    ]
]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(
        bind=engine, class_=AsyncSession, expire_on_commit=False
    )
    fake_redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    settings = get_settings().model_copy(
        update={
            "default_provider": "gemini",
            "environment": "test",
            "allow_provider_override": True,
        }
    )

    generated = generate_api_key(settings.api_key_pepper.get_secret_value())
    async with session_factory() as session:
        tenant = Tenant(
            id=uuid4(),
            name="failover-tenant",
            rpm_limit=100,
            tpm_limit=500_000,
            monthly_budget_microdollars=10_000_000,
        )
        session.add(tenant)
        await session.flush()
        session.add(
            ApiKey(
                tenant_id=tenant.id,
                name="failover-key",
                key_prefix=generated.key_prefix,
                key_hash=generated.key_hash,
            )
        )
        await session.commit()

    registry = ProviderRegistry()
    registry.register("gemini", _FailingProvider("gemini", 503, "gemini unavailable"))
    registry.register(
        "openai", _FlakyProvider("openai", failures_before_ok=1, status_code=429)
    )
    registry.register("anthropic", _FailingProvider("anthropic", 503, "anthropic down"))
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
        yield client, session_factory, generated.plaintext_key, fake_redis, registry

    app.dependency_overrides.clear()
    await fake_redis.aclose()
    await engine.dispose()


@pytest.mark.asyncio
async def test_phase3_retry_429_and_fallback_across_candidates(failover_env) -> None:
    client, session_factory, api_key, _, registry = failover_env
    headers = {"Authorization": f"Bearer {api_key}"}
    payload = {
        "model": "gateway-fast",
        "messages": [{"role": "user", "content": "Failover test"}],
    }

    res = await client.post("/v1/chat/completions", json=payload, headers=headers)
    assert res.status_code == 200
    assert res.headers["X-Gateway-Provider"] == "openai"
    assert res.headers["X-Gateway-Fallback"] == "true"
    assert "gemini -> openai" in res.headers["X-Gateway-Fallback-Chain"]
    assert res.headers["X-Gateway-Attempts"] == "4"
    assert registry.get("openai").calls == 2  # type: ignore[attr-defined]

    async with session_factory() as session:
        logs = (await session.execute(select(UsageLog))).scalars().all()
        assert len(logs) == 1
        assert logs[0].provider == "openai"
        assert logs[0].status_code == 200


@pytest.mark.asyncio
async def test_phase3_skips_open_circuit_provider(failover_env) -> None:
    client, _, api_key, fake_redis, registry = failover_env
    cb = ProviderCircuitBreaker(
        redis=fake_redis, failure_threshold=1, recovery_timeout_seconds=60
    )
    await cb.record_failure(await cb.acquire_lease("gemini"))
    assert await cb.get_state("gemini") == CircuitState.OPEN

    gemini_before = registry.get("gemini").calls  # type: ignore[attr-defined]
    headers = {"Authorization": f"Bearer {api_key}"}
    payload = {
        "model": "gateway-fast",
        "messages": [{"role": "user", "content": "Skip open circuit"}],
    }

    res = await client.post("/v1/chat/completions", json=payload, headers=headers)
    assert res.status_code == 200
    assert registry.get("gemini").calls == gemini_before  # type: ignore[attr-defined]
    assert "gemini" in res.headers.get("X-Gateway-Skipped-Circuits", "")
    assert res.headers["X-Gateway-Provider"] == "openai"
    assert res.headers["X-Gateway-Fallback"] == "true"
    assert res.headers["X-Gateway-Fallback-Chain"] == "openai"
    assert res.headers["X-Gateway-Attempts"] == "2"


@pytest.mark.parametrize("status", [400, 503])
async def test_failed_fallback_after_skipping_primary(failover_env, status):
    client, _, api_key, redis, registry = failover_env
    breaker = ProviderCircuitBreaker(redis, failure_threshold=1)
    await breaker.record_failure(await breaker.acquire_lease("gemini"))
    await breaker.record_failure(await breaker.acquire_lease("mock"))
    registry.get("openai").failures_before_ok = 10
    registry.get("openai").status_code = status

    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": "gateway-fast",
            "messages": [{"role": "user", "content": "test"}],
        },
    )
    assert response.status_code == status
    assert response.headers["X-Gateway-Fallback"] == "true"
    assert response.headers["X-Gateway-Fallback-Chain"] == "openai"
    assert response.headers["X-Gateway-Attempts"] == ("1" if status == 400 else "2")


async def test_no_fallback_when_all_circuits_are_open(failover_env):
    client, _, api_key, redis, _ = failover_env
    breaker = ProviderCircuitBreaker(redis, failure_threshold=1)
    for provider in ("gemini", "openai", "mock"):
        await breaker.record_failure(await breaker.acquire_lease(provider))

    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": "gateway-fast",
            "messages": [{"role": "user", "content": "test"}],
        },
    )
    assert response.status_code == 503
    assert response.headers["X-Gateway-Fallback"] == "false"
    assert response.headers["X-Gateway-Attempts"] == "0"
    assert response.headers["X-Gateway-Skipped-Circuits"] == "gemini,openai,mock"


async def test_single_provider_retry_is_not_a_fallback(failover_env):
    client, _, api_key, _, _ = failover_env
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "X-Provider-Override": "openai"},
        json={
            "model": "gateway-fast",
            "messages": [{"role": "user", "content": "test"}],
        },
    )
    assert response.status_code == 200
    assert response.headers["X-Gateway-Attempts"] == "2"
    assert response.headers["X-Gateway-Fallback"] == "false"


@pytest.mark.parametrize("environment", ["production", "staging"])
async def test_nonlocal_outage_returns_error_instead_of_mock(
    failover_env, monkeypatch, environment
):
    client, sessions, api_key, _, registry = failover_env
    monkeypatch.setattr(
        app.state,
        "settings",
        app.state.settings.model_copy(update={"environment": environment}),
    )
    registry.get("openai").failures_before_ok = 10
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": "gateway-fast",
            "messages": [{"role": "user", "content": "test"}],
        },
    )
    assert response.status_code == 429
    assert response.headers["X-Gateway-Provider"] == "openai"
    assert response.headers["X-Gateway-Attempts"] == "4"
    assert response.headers["X-Gateway-Fallback-Chain"] == "gemini -> openai"
    async with sessions() as session:
        logs = (await session.execute(select(UsageLog))).scalars().all()
        assert len(logs) == 1
        assert logs[0].status_code == 429


async def test_production_with_only_mock_returns_503_without_attempts(
    failover_env, monkeypatch
):
    client, _, api_key, _, _ = failover_env
    registry = ProviderRegistry()
    registry.register("mock", MockProvider(latency_ms=0, fail_rate=0.0))
    monkeypatch.setattr(app.state, "provider_registry", registry)
    monkeypatch.setattr(
        app.state,
        "settings",
        app.state.settings.model_copy(
            update={"environment": "production", "default_provider": "mock"}
        ),
    )
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": "gateway-fast",
            "messages": [{"role": "user", "content": "test"}],
        },
    )
    assert response.status_code == 503
    assert response.json()["detail"] == "No eligible providers for this model"
    assert response.headers["X-Gateway-Provider"] == "unknown"
    assert response.headers["X-Gateway-Attempts"] == "0"


async def test_production_rejects_explicit_mock_override(failover_env, monkeypatch):
    client, _, api_key, _, _ = failover_env
    monkeypatch.setattr(
        app.state,
        "settings",
        app.state.settings.model_copy(
            update={"environment": "production", "allow_provider_override": True}
        ),
    )
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "X-Provider-Override": "mock"},
        json={
            "model": "gateway-fast",
            "messages": [{"role": "user", "content": "test"}],
        },
    )
    assert response.status_code == 403


async def test_routing_deadline_returns_504_and_records_failed_usage(
    failover_env, monkeypatch
):
    client, sessions, api_key, _, registry = failover_env
    monkeypatch.setattr(registry.get("mock"), "latency_ms", 10_000)
    monkeypatch.setattr(
        app.state,
        "settings",
        app.state.settings.model_copy(update={"routing_timeout_seconds": 0.2}),
    )
    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}", "X-Provider-Override": "mock"},
        json={
            "model": "gateway-fast",
            "messages": [{"role": "user", "content": "test timeout"}],
        },
    )
    assert response.status_code == 504
    assert response.json()["detail"] == "Routing deadline exceeded"
    assert response.headers["X-Gateway-Provider"] == "mock"
    assert response.headers["X-Gateway-Attempts"] == "1"
    assert response.headers["X-Gateway-Fallback"] == "false"
    assert response.headers["X-Gateway-Fallback-Chain"] == "mock"
    async with sessions() as session:
        logs = (await session.execute(select(UsageLog))).scalars().all()
        assert len(logs) == 1
        assert logs[0].status_code == 504
        assert logs[0].provider == "mock"
        assert logs[0].request_id == response.headers["X-Request-ID"]
