import asyncio
import time

import fakeredis.aioredis
import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.providers.base import ProviderError
from app.providers.mock import MockProvider
from app.providers.registry import ProviderRegistry
from app.schemas.chat import ChatRequest
from app.services.circuit_breaker import CircuitState, ProviderCircuitBreaker
from app.services.gateway_router import AllProvidersFailedError, GatewayRouter
from app.services.routing_policy import RoutingPlan


class HangingProvider:
    def __init__(self):
        self.calls = 0
        self.started = asyncio.Event()
        self.cancelled = asyncio.Event()

    async def complete(self, request, request_id):
        self.calls += 1
        self.started.set()
        try:
            await asyncio.Event().wait()
        finally:
            self.cancelled.set()


class FailingProvider:
    def __init__(self, status=503):
        self.calls = 0
        self.status = status

    async def complete(self, request, request_id):
        self.calls += 1
        raise ProviderError("gemini", self.status, "simulated error")


class StalledRedis(fakeredis.aioredis.FakeRedis):
    async def execute_command(self, *args, **kwargs):
        await asyncio.Event().wait()


@pytest.fixture
async def redis():
    async with fakeredis.aioredis.FakeRedis(decode_responses=True) as connection:
        yield connection


def build_router(redis, providers, **options):
    registry = ProviderRegistry()
    for name, provider in providers.items():
        registry.register(name, provider)
    return GatewayRouter(registry, ProviderCircuitBreaker(redis), **options)


async def route(router, candidates):
    return await router.complete_with_resilience(
        plan=RoutingPlan(
            primary_provider=candidates[0] if candidates else "unknown",
            candidates=candidates,
        ),
        payload=ChatRequest(
            model="gateway-fast", messages=[{"role": "user", "content": "test"}]
        ),
        request_id="req_deadline",
    )


@pytest.mark.parametrize("value", [0, -1, float("inf"), float("nan")])
def test_routing_timeout_requires_finite_positive_setting(value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, routing_timeout_seconds=value)


def test_routing_timeout_environment_setting(monkeypatch):
    monkeypatch.setenv("ROUTING_TIMEOUT_SECONDS", "12.5")
    assert Settings(_env_file=None).routing_timeout_seconds == 12.5


async def test_deadline_cancels_hanging_provider_without_retry_or_fallback(redis):
    hanging = HangingProvider()
    backup = FailingProvider()
    router = build_router(
        redis, {"gemini": hanging, "openai": backup}, routing_timeout_seconds=0.2
    )
    with pytest.raises(AllProvidersFailedError) as caught:
        await asyncio.wait_for(route(router, ["gemini", "openai"]), timeout=3)
    error = caught.value
    assert error.status_code == 504
    assert error.attempts == 1
    assert error.fallback_chain == ["gemini"]
    assert not error.fallback_used
    assert error.attempt_records[-1].outcome == "deadline_exceeded"
    assert hanging.cancelled.is_set()
    assert hanging.calls == 1 and backup.calls == 0
    assert await router.circuit_breaker.get_state("gemini") == CircuitState.CLOSED
    assert await redis.get("cb:gemini:failures") is None


async def test_shared_budget_expires_during_backoff_without_phantom_attempt(redis):
    failing = FailingProvider()
    backup = FailingProvider()
    router = build_router(
        redis,
        {"gemini": failing, "openai": backup},
        base_backoff_seconds=10,
        routing_timeout_seconds=0.2,
    )
    with pytest.raises(AllProvidersFailedError) as caught:
        await asyncio.wait_for(route(router, ["gemini", "openai"]), timeout=3)
    error = caught.value
    assert error.status_code == 504
    assert error.attempts == 1 and failing.calls == 1 and backup.calls == 0
    assert error.fallback_chain == ["gemini"]
    assert [r.outcome for r in error.attempt_records] == ["retryable_error"]


async def test_deadline_keeps_actual_fallback_and_skipped_circuit_metadata(redis):
    await redis.mset(
        {"cb:gemini:state": "open", "cb:gemini:opened_at": str(time.time())}
    )
    hanging = HangingProvider()
    router = build_router(
        redis,
        {"gemini": FailingProvider(), "openai": hanging},
        routing_timeout_seconds=0.2,
    )
    with pytest.raises(AllProvidersFailedError) as caught:
        await asyncio.wait_for(route(router, ["gemini", "openai"]), timeout=3)
    error = caught.value
    assert error.status_code == 504
    assert error.attempts == 1
    assert error.fallback_used
    assert error.fallback_chain == ["openai"]
    assert error.skipped_circuits == ["gemini"]
    assert error.last_provider == "openai"


async def test_deadline_covers_circuit_admission_before_any_provider_call():
    async with StalledRedis(decode_responses=True) as redis:
        provider = HangingProvider()
        router = build_router(redis, {"gemini": provider}, routing_timeout_seconds=0.2)
        with pytest.raises(AllProvidersFailedError) as caught:
            await asyncio.wait_for(route(router, ["gemini"]), timeout=3)
        assert caught.value.status_code == 504
        assert caught.value.attempts == 0
        assert caught.value.fallback_chain == []
        assert caught.value.attempt_records == []
        assert provider.calls == 0


async def test_caller_cancellation_is_not_converted_to_gateway_timeout(redis):
    hanging = HangingProvider()
    router = build_router(redis, {"gemini": hanging}, routing_timeout_seconds=90)
    task = asyncio.create_task(route(router, ["gemini"]))
    await asyncio.wait_for(hanging.started.wait(), timeout=3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert hanging.cancelled.is_set()


async def test_success_and_nonretryable_errors_under_deadline_are_unchanged(redis):
    router = build_router(
        redis, {"mock": MockProvider(latency_ms=0)}, routing_timeout_seconds=3
    )
    result = await route(router, ["mock"])
    assert result.attempts == 1 and not result.fallback_used
    failing = FailingProvider(status=400)
    router = build_router(redis, {"gemini": failing}, routing_timeout_seconds=3)
    with pytest.raises(AllProvidersFailedError) as caught:
        await route(router, ["gemini"])
    assert caught.value.status_code == 400 and caught.value.attempts == 1


async def test_shared_deadline_is_not_reset_for_next_provider(redis):
    primary = FailingProvider()
    backup = HangingProvider()
    router = build_router(
        redis,
        {"gemini": primary, "openai": backup},
        routing_timeout_seconds=1.2,
        base_backoff_seconds=0.8,
    )
    with pytest.raises(AllProvidersFailedError) as caught:
        await asyncio.wait_for(route(router, ["gemini", "openai"]), timeout=3)
    error = caught.value
    assert error.status_code == 504
    assert error.attempts == 3
    assert error.fallback_chain == ["gemini", "openai"]
    assert error.fallback_used
    assert backup.cancelled.is_set()
    # Deadline is shared: it starts before the primary's backoff, not at fallback.
    assert 1100 <= error.latency_ms < 1800
