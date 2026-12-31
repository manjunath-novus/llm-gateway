"""Short-lived duplicate suppression for client-identified chat operations."""

import hashlib
import json
import math
import re
from collections.abc import AsyncIterator
from typing import NoReturn
from uuid import UUID, uuid4

from fastapi import Depends, HTTPException, Request
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.api.deps import GuardContext, enforce_tenant_guards, get_redis_dep
from app.schemas.chat import ChatRequest
from app.services.rate_limiter import SlidingWindowRateLimiter

_KEY = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_CLAIM = """
local value = redis.call('GET', KEYS[1])
if not value then
    redis.call('SET', KEYS[1], ARGV[1], 'EX', ARGV[2])
    return {'owner', 0}
end
local state = 'in_progress'
if string.sub(value, 1, 64) ~= string.sub(ARGV[1], 1, 64) then
    state = 'mismatch'
elseif string.sub(value, 66) == 'done' then
    state = 'completed'
end
return {state, redis.call('TTL', KEYS[1])}
"""
_FINISH = """
if redis.call('GET', KEYS[1]) ~= ARGV[1] then return 0 end
if ARGV[2] == 'release' then return redis.call('DEL', KEYS[1]) end
redis.call('SET', KEYS[1], string.sub(ARGV[1], 1, 64) .. ':done', 'EX', ARGV[3])
return 1
"""


def identity(
    tenant: UUID,
    api_key: UUID,
    key: str,
    payload: ChatRequest,
    override: str | None,
    environment: str,
) -> tuple[str, str]:
    scope = json.dumps([environment, str(tenant), str(api_key), key]).encode()
    name = "chat-dedup:v1:" + hashlib.sha256(scope).hexdigest()
    body = json.dumps(
        [payload.model_dump(mode="json"), override], sort_keys=True
    ).encode()
    fingerprint = hashlib.sha256(scope + body).hexdigest()
    return name, f"{fingerprint}:{uuid4().hex}"


async def claim(redis: Redis, name: str, owner: str, ttl: int) -> tuple[str, int]:
    state, seconds = await redis.eval(_CLAIM, 1, name, owner, ttl)
    return state.decode() if isinstance(state, bytes) else state, int(seconds)


async def finish(
    redis: Redis, name: str, owner: str, ttl: int, *, release: bool = False
) -> bool:
    return bool(
        await redis.eval(_FINISH, 1, name, owner, "release" if release else "done", ttl)
    )


async def guard_operation(
    request: Request,
    payload: ChatRequest,
    guard: GuardContext = Depends(enforce_tenant_guards),
    redis: Redis = Depends(get_redis_dep),
) -> AsyncIterator[GuardContext]:
    keys = request.headers.getlist("X-Gateway-Dedup-Key")
    if not keys:
        yield guard
        return

    async def reject(status: int, detail: str, headers: dict[str, str]) -> NoReturn:
        # Keep RPM protection, but this request made no provider call.
        try:
            await SlidingWindowRateLimiter(redis, window_seconds=60).reconcile_tokens(
                str(guard.auth.tenant.id), guard.rate_limit.member_id, 0
            )
        except RedisError:
            # The original reservation expires with the sliding window.
            pass
        raise HTTPException(status_code=status, detail=detail, headers=headers)

    if len(keys) != 1 or not _KEY.fullmatch(keys[0]):
        await reject(400, "Invalid X-Gateway-Dedup-Key", {})
    settings = request.app.state.settings
    name, owner = identity(
        guard.auth.tenant.id,
        guard.auth.api_key.id,
        keys[0],
        payload,
        request.headers.get("X-Provider-Override"),
        settings.environment,
    )
    # Allow headroom for accounting and cleanup beyond the routing deadline.
    lease = math.ceil(settings.routing_timeout_seconds) + 30
    try:
        state, seconds = await claim(redis, name, owner, lease)
    except RedisError:
        await reject(503, "Duplicate protection unavailable", {})
    if state != "owner":
        headers = {"X-Gateway-Dedup": state}
        if state == "in_progress":
            headers["Retry-After"] = str(max(1, seconds))
        await reject(409, "Duplicate operation key", headers)
    try:
        yield guard
    except HTTPException as exc:
        # Only known pre-dispatch failures can safely free the key immediately.
        attempts = (exc.headers or {}).get("X-Gateway-Attempts")
        if attempts == "0" or (attempts is None and exc.status_code in {400, 403}):
            try:
                await finish(redis, name, owner, 0, release=True)
            except RedisError:
                pass
        raise
    # Keep the lease on cancellation and uncertain failures. A late worker
    # must never release or overwrite the next owner's record.
    try:
        await finish(redis, name, owner, settings.dedup_window_seconds)
    except RedisError:
        # A committed, metered result must still reach the caller.
        pass
