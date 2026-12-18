import time
from enum import StrEnum

from redis.asyncio import Redis


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class ProviderCircuitBreaker:
    def __init__(
        self,
        redis: Redis,
        failure_threshold: int = 3,
        recovery_timeout_seconds: int = 30,
    ) -> None:
        self.redis = redis
        self.failure_threshold = failure_threshold
        self.recovery_timeout_seconds = recovery_timeout_seconds

    def _keys(self, provider: str) -> tuple[str, str, str]:
        base = f"cb:{provider.lower()}"
        return f"{base}:state", f"{base}:failures", f"{base}:opened_at"

    async def get_state(self, provider: str) -> CircuitState:
        state_key, _, opened_key = self._keys(provider)
        raw_state = await self.redis.get(state_key)
        if raw_state != CircuitState.OPEN:
            return CircuitState(raw_state) if raw_state else CircuitState.CLOSED

        opened_at_raw = await self.redis.get(opened_key)
        opened_at = float(opened_at_raw) if opened_at_raw else 0.0
        if time.time() - opened_at >= self.recovery_timeout_seconds:
            await self.redis.set(state_key, CircuitState.HALF_OPEN)
            return CircuitState.HALF_OPEN

        return CircuitState.OPEN

    async def allow_request(self, provider: str) -> bool:
        state = await self.get_state(provider)
        return state in {CircuitState.CLOSED, CircuitState.HALF_OPEN}

    async def record_success(self, provider: str) -> None:
        state_key, failures_key, opened_key = self._keys(provider)
        pipe = self.redis.pipeline()
        pipe.set(state_key, CircuitState.CLOSED)
        pipe.delete(failures_key, opened_key)
        await pipe.execute()

    async def record_failure(self, provider: str) -> CircuitState:
        state_key, failures_key, opened_key = self._keys(provider)
        current_state = await self.get_state(provider)

        # Any failure during HALF_OPEN immediately trips back to OPEN
        if current_state == CircuitState.HALF_OPEN:
            pipe = self.redis.pipeline()
            pipe.set(state_key, CircuitState.OPEN)
            pipe.set(opened_key, str(time.time()))
            await pipe.execute()
            return CircuitState.OPEN

        failures = await self.redis.incr(failures_key)
        await self.redis.expire(failures_key, self.recovery_timeout_seconds * 4)

        if int(failures) >= self.failure_threshold:
            pipe = self.redis.pipeline()
            pipe.set(state_key, CircuitState.OPEN)
            pipe.set(opened_key, str(time.time()))
            await pipe.execute()
            return CircuitState.OPEN

        return CircuitState.CLOSED