import asyncio

import fakeredis.aioredis
import pytest

from app.providers.base import ProviderError
from app.providers.mock import MockProvider
from app.providers.registry import ProviderRegistry
from app.schemas.chat import ChatRequest
from app.services.circuit_breaker import CircuitState, ProviderCircuitBreaker
from app.services.gateway_router import AllProvidersFailedError, GatewayRouter
from app.services.routing_policy import RoutingPlan


class FailingProvider:
    def __init__(self, status=503):
        self.calls = 0
        self.status = status

    async def complete(self, request, request_id):
        self.calls += 1
        raise ProviderError("gemini", self.status, "simulated error")


class PausedProvider:
    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.calls = 0

    async def complete(self, request, request_id):
        self.calls += 1
        self.started.set()
        await self.release.wait()
        return await MockProvider(latency_ms=0).complete(request, request_id)


@pytest.fixture
async def redis():
    async with fakeredis.aioredis.FakeRedis(decode_responses=True) as connection:
        yield connection


def router_for(breaker, primary):
    registry = ProviderRegistry()
    registry.register("gemini", primary)
    registry.register("mock", MockProvider(latency_ms=0))
    return GatewayRouter(registry, breaker, base_backoff_seconds=0)


async def route(router):
    return await router.complete_with_resilience(
        plan=RoutingPlan(primary_provider="gemini", candidates=["gemini", "mock"]),
        payload=ChatRequest(
            model="gateway-fast", messages=[{"role": "user", "content": "test"}]
        ),
        request_id="req_probe",
    )


async def prepare_half_open(redis):
    breaker = ProviderCircuitBreaker(redis, failure_threshold=1)
    await breaker.record_failure(await breaker.acquire_lease("gemini"))
    seconds, _ = await redis.time()
    await redis.set("cb:gemini:opened_at", str(seconds - 31))
    return ProviderCircuitBreaker(redis)


async def test_failed_half_open_probe_is_not_retried(redis):
    breaker = await prepare_half_open(redis)
    provider = FailingProvider()
    result = await route(router_for(breaker, provider))
    assert provider.calls == 1
    assert result.provider == "mock" and result.attempts == 2
    assert result.fallback_used
    assert await breaker.get_state("gemini") == CircuitState.OPEN


async def test_opened_circuit_is_not_retried(redis):
    breaker = ProviderCircuitBreaker(redis, failure_threshold=1)
    provider = FailingProvider()
    result = await route(router_for(breaker, provider))
    assert provider.calls == 1
    assert result.attempts == 2 and result.provider == "mock"
    assert await breaker.get_state("gemini") == CircuitState.OPEN


async def test_concurrent_route_skips_busy_half_open_probe(redis):
    breaker = await prepare_half_open(redis)
    primary = PausedProvider()
    first = asyncio.create_task(route(router_for(breaker, primary)))
    try:
        await asyncio.wait_for(primary.started.wait(), timeout=3)
        second = await route(router_for(ProviderCircuitBreaker(redis), primary))
        assert second.provider == "mock"
        assert second.skipped_circuits == ["gemini"]
        assert second.fallback_used and second.attempts == 1
        assert primary.calls == 1
        primary.release.set()
        result = await asyncio.wait_for(first, timeout=3)
        assert result.provider == "gemini" and result.attempts == 1
        assert await breaker.get_state("gemini") == CircuitState.CLOSED
    finally:
        primary.release.set()
        if not first.done():
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)


async def test_nonretryable_client_error_releases_probe_for_next_request(redis):
    breaker = await prepare_half_open(redis)
    with pytest.raises(AllProvidersFailedError) as caught:
        await route(router_for(breaker, FailingProvider(status=400)))
    assert caught.value.status_code == 400 and caught.value.attempts == 1
    assert await breaker.get_state("gemini") == CircuitState.HALF_OPEN
    assert (await breaker.acquire_lease("gemini")).allowed


async def test_retry_rechecks_circuit_after_concurrent_failure(redis):
    other = ProviderCircuitBreaker(redis, failure_threshold=2)

    class ConcurrentFailureBreaker(ProviderCircuitBreaker):
        async def record_failure(self, lease):
            state = await super().record_failure(lease)
            # Another in-flight failure arrives between this result and retry.
            if lease.provider == "gemini":
                await other.record_failure(await other.acquire_lease("gemini"))
            return state

    breaker = ConcurrentFailureBreaker(redis, failure_threshold=2)
    provider = FailingProvider()
    result = await route(router_for(breaker, provider))
    assert provider.calls == 1 and result.attempts == 2
    assert result.provider == "mock" and result.skipped_circuits == ["gemini"]


async def test_cancelled_probe_expires_without_closing_circuit(redis):
    breaker = await prepare_half_open(redis)
    primary = PausedProvider()
    task = asyncio.create_task(route(router_for(breaker, primary)))
    await asyncio.wait_for(primary.started.wait(), timeout=3)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    result = await route(router_for(ProviderCircuitBreaker(redis), primary))
    assert result.provider == "mock" and primary.calls == 1
    assert await breaker.get_state("gemini") == CircuitState.HALF_OPEN
    await redis.pexpire("cb:gemini:probe_lease", 1)
    await asyncio.sleep(0.05)
    assert (await breaker.acquire_lease("gemini")).allowed
