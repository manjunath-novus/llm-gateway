import time
import uuid
from dataclasses import dataclass

from redis.asyncio import Redis

# Atomic sliding-window check-and-record for RPM and TPM
_SLIDING_WINDOW_LUA = """
local rpm_key = KEYS[1]
local tpm_key = KEYS[2]

local now_ms = tonumber(ARGV[1])
local window_ms = tonumber(ARGV[2])
local rpm_limit = tonumber(ARGV[3])
local tpm_limit = tonumber(ARGV[4])
local est_tokens = tonumber(ARGV[5])
local member_id = ARGV[6]

local cutoff = now_ms - window_ms

-- Evict expired entries
redis.call('ZREMRANGEBYSCORE', rpm_key, '-inf', cutoff)
redis.call('ZREMRANGEBYSCORE', tpm_key, '-inf', cutoff)

-- Count current RPM
local current_rpm = redis.call('ZCARD', rpm_key)
if current_rpm + 1 > rpm_limit then
    local oldest = redis.call('ZRANGE', rpm_key, 0, 0, 'WITHSCORES')
    local retry_ms = window_ms
    if #oldest >= 2 then
        retry_ms = math.max(1, (tonumber(oldest[2]) + window_ms) - now_ms)
    end
    return {0, 'rpm', current_rpm, rpm_limit, retry_ms}
end

-- Sum current TPM (members stored as "<member_id>:<tokens>")
local tpm_members = redis.call('ZRANGE', tpm_key, 0, -1)
local current_tpm = 0
for _, entry in ipairs(tpm_members) do
    local sep = string.find(entry, ':', 1, true)
    if sep then
        current_tpm = current_tpm + (tonumber(string.sub(entry, sep + 1)) or 0)
    end
end

if current_tpm + est_tokens > tpm_limit then
    local oldest = redis.call('ZRANGE', tpm_key, 0, 0, 'WITHSCORES')
    local retry_ms = window_ms
    if #oldest >= 2 then
        retry_ms = math.max(1, (tonumber(oldest[2]) + window_ms) - now_ms)
    end
    return {0, 'tpm', current_tpm, tpm_limit, retry_ms}
end

-- Record usage in both windows
local ttl_sec = math.ceil(window_ms / 1000) + 5
redis.call('ZADD', rpm_key, now_ms, member_id)
redis.call('EXPIRE', rpm_key, ttl_sec)

if est_tokens > 0 then
    redis.call('ZADD', tpm_key, now_ms, member_id .. ':' .. tostring(est_tokens))
    redis.call('EXPIRE', tpm_key, ttl_sec)
end

return {1, 'ok', current_rpm + 1, current_tpm + est_tokens, 0}
"""


@dataclass(frozen=True)
class RateLimitResult:
    allowed: bool
    limit_type: str  # "ok" | "rpm" | "tpm"
    rpm_used: int
    rpm_limit: int
    tpm_used: int
    tpm_limit: int
    retry_after_seconds: int
    member_id: str


class SlidingWindowRateLimiter:
    def __init__(self, redis: Redis, window_seconds: int = 60) -> None:
        self.redis = redis
        self.window_ms = window_seconds * 1000

    async def check_and_consume(
        self,
        tenant_id: str,
        rpm_limit: int,
        tpm_limit: int,
        estimated_tokens: int,
    ) -> RateLimitResult:
        now_ms = int(time.time() * 1000)
        member_id = uuid.uuid4().hex
        rpm_key = f"rl:{tenant_id}:rpm"
        tpm_key = f"rl:{tenant_id}:tpm"

        raw = await self.redis.eval(
            _SLIDING_WINDOW_LUA,
            2,
            rpm_key,
            tpm_key,
            now_ms,
            self.window_ms,
            rpm_limit,
            tpm_limit,
            max(0, estimated_tokens),
            member_id,
        )

        allowed = int(raw[0]) == 1
        limit_type = str(raw[1])

        if allowed:
            return RateLimitResult(
                allowed=True,
                limit_type="ok",
                rpm_used=int(raw[2]),
                rpm_limit=rpm_limit,
                tpm_used=int(raw[3]),
                tpm_limit=tpm_limit,
                retry_after_seconds=0,
                member_id=member_id,
            )

        retry_ms = int(raw[4])
        retry_after = max(1, (retry_ms + 999) // 1000)
        return RateLimitResult(
            allowed=False,
            limit_type=limit_type,
            rpm_used=int(raw[2]) if limit_type == "rpm" else 0,
            rpm_limit=rpm_limit,
            tpm_used=int(raw[2]) if limit_type == "tpm" else 0,
            tpm_limit=tpm_limit,
            retry_after_seconds=retry_after,
            member_id=member_id,
        )

    async def reconcile_tokens(
        self,
        tenant_id: str,
        member_id: str,
        actual_tokens: int,
    ) -> None:
        """Replace pre-request estimated tokens with actual post-response token count."""
        tpm_key = f"rl:{tenant_id}:tpm"
        entries = await self.redis.zrange(tpm_key, 0, -1, withscores=True)
        prefix = f"{member_id}:"
        for entry, score in entries:
            if str(entry).startswith(prefix):
                pipe = self.redis.pipeline()
                pipe.zrem(tpm_key, entry)
                if actual_tokens > 0:
                    pipe.zadd(tpm_key, {f"{member_id}:{actual_tokens}": score})
                await pipe.execute()
                return