from dataclasses import dataclass
from enum import StrEnum
from uuid import uuid4

from redis.asyncio import Redis


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass(frozen=True)
class CircuitLease:
    provider: str
    allowed: bool
    state: CircuitState
    generation: int
    probe_token: str | None = None


# Redis owns the clock and serializes admission and completion. Existing state,
# failures and opened_at keys are preserved; a generation fences old in-flight
# calls, and a unique expiring token fences replaced half-open probes.
_TRANSITION_LUA = """
local state_key, failures_key, opened_key, gen_key, probe_key = unpack(KEYS)
local action = ARGV[1]
local threshold = tonumber(ARGV[2])
local recovery_seconds = tonumber(ARGV[3])
local lease_ms = tonumber(ARGV[4])
local token = ARGV[5]
local expected_gen = tonumber(ARGV[6])
local state = redis.call("GET", state_key) or "closed"
local gen = tonumber(redis.call("GET", gen_key) or "0")
local clock = redis.call("TIME")
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000

local function eligible_for_recovery()
    local opened_at = tonumber(redis.call("GET", opened_key) or "0")
    return now - opened_at >= recovery_seconds
end

local function open_circuit()
    redis.call("INCR", gen_key)
    redis.call("SET", state_key, "open")
    redis.call("SET", opened_key, string.format("%.6f", now))
    redis.call("DEL", failures_key, probe_key)
    return "open"
end

if action == "inspect" then
    if state == "open" and eligible_for_recovery() then
        return "half_open"
    end
    return state
end

if action == "acquire" then
    if state == "closed" then
        return {1, state, gen}
    end
    if state == "open" then
        if not eligible_for_recovery() then
            return {0, state, gen}
        end
        gen = redis.call("INCR", gen_key)
        state = "half_open"
        redis.call("SET", state_key, state)
        redis.call("DEL", probe_key)
    end
    if redis.call("SET", probe_key, token, "PX", lease_ms, "NX") then
        return {1, state, gen}
    end
    return {0, state, gen}
end

-- A result may only mutate the generation and (for probes) lease it acquired.
-- Never let an old CLOSED call reset an opened circuit or a replaced probe
-- delete another worker's token.
if gen ~= expected_gen or state == "open" then
    return state
end
if state == "half_open" then
    if token == "" or redis.call("GET", probe_key) ~= token then
        return state
    end
elseif token ~= "" then
    return state
end

if action == "release" then
    if state == "half_open" then
        redis.call("DEL", probe_key)
    end
    return state
end

if action == "success" then
    if state == "half_open" then
        redis.call("INCR", gen_key)
    end
    redis.call("SET", state_key, "closed")
    redis.call("DEL", failures_key, opened_key, probe_key)
    return "closed"
end

if action == "failure" then
    if state == "half_open" then
        return open_circuit()
    end
    local failures = redis.call("INCR", failures_key)
    redis.call("EXPIRE", failures_key, recovery_seconds * 4)
    if failures >= threshold then
        return open_circuit()
    end
    return state
end

return redis.error_reply("Unknown circuit breaker action")
"""


def _state(raw: str | bytes) -> CircuitState:
    return CircuitState(raw.decode() if isinstance(raw, bytes) else raw)


class ProviderCircuitBreaker:
    def __init__(
        self,
        redis: Redis,
        failure_threshold: int = 3,
        recovery_timeout_seconds: int = 30,
        probe_lease_ms: int = 120_000,
    ) -> None:
        if min(failure_threshold, recovery_timeout_seconds, probe_lease_ms) < 1:
            raise ValueError("Circuit breaker limits must be positive")
        self.redis = redis
        self.failure_threshold = failure_threshold
        self.recovery_timeout_seconds = recovery_timeout_seconds
        self.probe_lease_ms = probe_lease_ms

    def _keys(self, provider: str) -> tuple[str, str, str, str, str]:
        base = f"cb:{provider.strip().lower()}"
        return (
            f"{base}:state",
            f"{base}:failures",
            f"{base}:opened_at",
            f"{base}:gen",
            f"{base}:probe_lease",
        )

    async def _transition(
        self, provider: str, action: str, token: str = "", generation: int = -1
    ):
        keys = self._keys(provider)
        return await self.redis.eval(
            _TRANSITION_LUA,
            len(keys),
            *keys,
            action,
            self.failure_threshold,
            self.recovery_timeout_seconds,
            self.probe_lease_ms,
            token,
            generation,
        )

    async def get_state(self, provider: str) -> CircuitState:
        """Observe logical state without reserving the recovery probe."""
        return _state(await self._transition(provider, "inspect"))

    async def acquire_lease(self, provider: str) -> CircuitLease:
        token = uuid4().hex
        allowed, raw_state, generation = await self._transition(
            provider, "acquire", token
        )
        state = _state(raw_state)
        return CircuitLease(
            provider=provider,
            allowed=bool(allowed),
            state=state,
            generation=int(generation),
            probe_token=token if allowed and state == CircuitState.HALF_OPEN else None,
        )

    async def _finish(self, lease: CircuitLease, action: str) -> CircuitState:
        if not lease.allowed:
            raise ValueError("Cannot complete a denied circuit lease")
        return _state(
            await self._transition(
                lease.provider, action, lease.probe_token or "", lease.generation
            )
        )

    async def record_success(self, lease: CircuitLease) -> None:
        await self._finish(lease, "success")

    async def record_failure(self, lease: CircuitLease) -> CircuitState:
        return await self._finish(lease, "failure")

    async def release_probe(self, lease: CircuitLease) -> None:
        """An inconclusive local/client error must not strand a recovery slot."""
        if lease.probe_token is not None:
            await self._finish(lease, "release")
