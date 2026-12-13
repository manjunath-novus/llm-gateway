import asyncio

import fakeredis.aioredis
import pytest

from app.services.circuit_breaker import CircuitState, ProviderCircuitBreaker


@pytest.mark.asyncio
async def test_circuit_breaker_closed_to_open_and_half_open_recovery() -> None:
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    cb = ProviderCircuitBreaker(
        redis=redis,
        failure_threshold=2,
        recovery_timeout_seconds=1,
    )

    try:
        # Initially CLOSED and allows requests
        assert await cb.get_state("openai") == CircuitState.CLOSED
        assert await cb.allow_request("openai") is True

        # 1st failure -> stays CLOSED
        state_after_1 = await cb.record_failure("openai")
        assert state_after_1 == CircuitState.CLOSED
        assert await cb.allow_request("openai") is True

        # 2nd failure -> trips to OPEN and blocks requests
        state_after_2 = await cb.record_failure("openai")
        assert state_after_2 == CircuitState.OPEN
        assert await cb.get_state("openai") == CircuitState.OPEN
        assert await cb.allow_request("openai") is False

        # Wait past recovery timeout -> transitions to HALF_OPEN and allows probe
        await asyncio.sleep(1.1)
        assert await cb.get_state("openai") == CircuitState.HALF_OPEN
        assert await cb.allow_request("openai") is True

        # Probe failure immediately re-opens circuit
        reopened = await cb.record_failure("openai")
        assert reopened == CircuitState.OPEN
        assert await cb.allow_request("openai") is False

        # Wait again -> HALF_OPEN -> success resets to CLOSED
        await asyncio.sleep(1.1)
        assert await cb.get_state("openai") == CircuitState.HALF_OPEN
        await cb.record_success("openai")
        assert await cb.get_state("openai") == CircuitState.CLOSED
        assert await cb.allow_request("openai") is True
    finally:
        await redis.aclose()