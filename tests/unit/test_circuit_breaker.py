import asyncio
import os
from uuid import uuid4

import fakeredis.aioredis
import pytest
from redis.asyncio import Redis

from app.services.circuit_breaker import CircuitState, ProviderCircuitBreaker


@pytest.fixture
async def connections():
    url = os.getenv("GATEWAY_TEST_REDIS_URL")
    if url:
        clients = [Redis.from_url(url, decode_responses=True) for _ in range(2)]
    else:
        server = fakeredis.FakeServer()
        clients = [
            fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
            for _ in range(2)
        ]
    try:
        yield clients
    finally:
        for client in clients:
            await client.aclose()


@pytest.fixture
async def circuit(connections):
    first, second = connections
    provider = f"test-{uuid4().hex}"
    worker_a = ProviderCircuitBreaker(first, failure_threshold=2)
    worker_b = ProviderCircuitBreaker(second, failure_threshold=2)
    try:
        yield worker_a, worker_b, provider
    finally:
        await first.delete(*worker_a._keys(provider))
        await first.delete(*worker_a._keys(provider + "-other"))


async def fail(cb, provider):
    lease = await cb.acquire_lease(provider)
    assert lease.allowed
    return await cb.record_failure(lease)


async def open_circuit(cb, provider):
    for _ in range(cb.failure_threshold):
        state = await fail(cb, provider)
    assert state == CircuitState.OPEN


async def age_cooldown(cb, provider):
    seconds, _ = await cb.redis.time()
    await cb.redis.set(
        cb._keys(provider)[2], str(seconds - cb.recovery_timeout_seconds - 1)
    )


async def test_circuit_breaker_closed_to_open_and_half_open_recovery(circuit):
    cb, _, provider = circuit
    assert await cb.get_state(provider) == CircuitState.CLOSED
    assert await fail(cb, provider) == CircuitState.CLOSED
    assert await fail(cb, provider) == CircuitState.OPEN
    assert not (await cb.acquire_lease(provider)).allowed

    await age_cooldown(cb, provider)
    assert await cb.get_state(provider) == CircuitState.HALF_OPEN
    # Observing state must not consume a probe.
    assert await cb.redis.get(cb._keys(provider)[4]) is None
    probe = await cb.acquire_lease(provider)
    assert probe.allowed and probe.probe_token
    assert await cb.record_failure(probe) == CircuitState.OPEN
    assert not (await cb.acquire_lease(provider)).allowed

    await age_cooldown(cb, provider)
    probe = await cb.acquire_lease(provider)
    await cb.record_success(probe)
    assert await cb.get_state(provider) == CircuitState.CLOSED
    assert (await cb.acquire_lease(provider)).allowed
    assert await cb.redis.exists(*[cb._keys(provider)[i] for i in (1, 2, 4)]) == 0


async def test_only_one_recovery_lease_across_workers(circuit):
    first, second, provider = circuit
    await open_circuit(first, provider)
    await age_cooldown(first, provider)
    leases = await asyncio.gather(
        *[(first if i % 2 else second).acquire_lease(provider) for i in range(40)]
    )
    winners = [lease for lease in leases if lease.allowed]
    assert len(winners) == 1
    assert all(lease.state == CircuitState.HALF_OPEN for lease in leases)
    assert winners[0].probe_token
    assert await first.redis.get(first._keys(provider)[4]) == winners[0].probe_token
    assert (await second.acquire_lease(provider + "-other")).allowed
    await second.record_success(winners[0])
    assert (await first.acquire_lease(provider)).state == CircuitState.CLOSED


async def test_old_closed_outcomes_cannot_change_open_or_recovered_circuit(circuit):
    first, second, provider = circuit
    stale_success = await first.acquire_lease(provider)
    stale_failure = await first.acquire_lease(provider)

    await open_circuit(second, provider)
    await first.record_success(stale_success)
    assert await first.record_failure(stale_failure) == CircuitState.OPEN
    assert await second.get_state(provider) == CircuitState.OPEN

    await age_cooldown(second, provider)
    probe = await second.acquire_lease(provider)
    await second.record_success(probe)
    await first.record_success(stale_success)
    assert await first.record_failure(stale_failure) == CircuitState.CLOSED
    assert await first.redis.get(first._keys(provider)[1]) is None


async def test_expired_probe_is_fenced_from_replacement(circuit):
    first, second, provider = circuit
    await open_circuit(first, provider)
    await age_cooldown(first, provider)
    old = await first.acquire_lease(provider)
    probe_key = first._keys(provider)[4]
    ttl = await first.redis.pttl(probe_key)
    assert 0 < ttl <= first.probe_lease_ms
    # Simulate a worker disappearing until the Redis lease naturally expires.
    await first.redis.pexpire(probe_key, 1)
    await asyncio.sleep(0.05)
    replacement = await second.acquire_lease(provider)
    assert replacement.allowed and replacement.probe_token != old.probe_token
    await first.record_success(old)
    assert await first.record_failure(old) == CircuitState.HALF_OPEN
    await first.release_probe(old)
    assert await second.redis.get(probe_key) == replacement.probe_token
    assert not (await first.acquire_lease(provider)).allowed
    await second.record_success(replacement)
    assert await first.get_state(provider) == CircuitState.CLOSED


async def test_concurrent_failures_open_exactly_once(circuit):
    first, second, provider = circuit
    leases = await asyncio.gather(*[first.acquire_lease(provider) for _ in range(32)])
    states = await asyncio.gather(
        *[
            (first if i % 2 else second).record_failure(lease)
            for i, lease in enumerate(leases)
        ]
    )
    assert states.count(CircuitState.CLOSED) == first.failure_threshold - 1
    assert await first.get_state(provider) == CircuitState.OPEN
    gen_key = first._keys(provider)[3]
    assert int(await first.redis.get(gen_key)) == 1
    assert await first.redis.get(first._keys(provider)[1]) is None


async def test_nonretryable_outcome_releases_only_owned_probe(circuit):
    first, second, provider = circuit
    await open_circuit(first, provider)
    await age_cooldown(first, provider)
    old = await first.acquire_lease(provider)
    await first.release_probe(old)
    assert await first.get_state(provider) == CircuitState.HALF_OPEN
    replacement = await second.acquire_lease(provider)
    assert replacement.allowed
    await first.release_probe(old)
    assert not (await first.acquire_lease(provider)).allowed
    await second.record_success(replacement)


async def test_closed_success_resets_consecutive_failure_counter(circuit):
    first, second, provider = circuit
    assert await fail(first, provider) == CircuitState.CLOSED
    await second.record_success(await second.acquire_lease(provider.upper()))
    assert await fail(first, provider) == CircuitState.CLOSED


async def test_denied_lease_cannot_report_success_or_failure(circuit):
    first, _, provider = circuit
    await open_circuit(first, provider)
    denied = await first.acquire_lease(provider)
    with pytest.raises(ValueError, match="denied"):
        await first.record_success(denied)
    with pytest.raises(ValueError, match="denied"):
        await first.record_failure(denied)
    assert await first.get_state(provider) == CircuitState.OPEN
