"""Bounded, opt-in Redis cache for exact primary-provider responses."""

import asyncio
import hashlib
import hmac
import json
from uuid import UUID

from pydantic import BaseModel, ValidationError
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.config import Settings
from app.schemas.chat import ChatChoice, ChatRequest, ChatResponse, UsageInfo
from app.services.routing_policy import RoutingPlan

_MAX_BYTES = 256 * 1024


class CachedReply(BaseModel):
    choices: list[ChatChoice]
    digest: str

    def response(self, request_id: str, model: str) -> ChatResponse:
        return ChatResponse(
            id=request_id,
            model=model,
            choices=self.choices,
            usage=UsageInfo(prompt_tokens=0, completion_tokens=0, total_tokens=0),
        )


def cache_key(
    settings: Settings,
    tenant_id: UUID,
    api_key_id: UUID,
    payload: ChatRequest,
    plan: RoutingPlan,
) -> str:
    provider = plan.primary_provider
    identity = [
        settings.environment,
        settings.response_cache_namespace,
        str(tenant_id),
        str(api_key_id),
        payload.model_dump(mode="json"),
        plan.candidates,
        plan.override_used,
        getattr(settings, f"{provider}_base_url", None),
        getattr(settings, f"{provider}_model", None),
        settings.anthropic_version if provider == "anthropic" else None,
    ]
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":")).encode()
    digest = hmac.new(
        settings.api_key_pepper.get_secret_value().encode(),
        b"response-cache:v1:" + encoded,
        hashlib.sha256,
    ).hexdigest()
    return f"response:v1:{digest}"


async def lookup(redis: Redis, key: str) -> CachedReply | None:
    try:
        async with asyncio.timeout(0.25):
            raw = await redis.get(key)
        if not raw or len(raw) > _MAX_BYTES:
            return None
        reply = CachedReply.model_validate_json(raw)
        if reply.digest != key or not reply.choices:
            return None
        return reply
    except (RedisError, TimeoutError, ValidationError, UnicodeError):
        return None


async def store(redis: Redis, key: str, result: ChatResponse, ttl: int) -> None:
    if not result.choices:
        return
    raw = CachedReply(choices=result.choices, digest=key).model_dump_json().encode()
    if len(raw) > _MAX_BYTES:
        return
    try:
        async with asyncio.timeout(0.25):
            await redis.set(key, raw, ex=ttl)
    except (RedisError, TimeoutError):
        # A cache write must not undo a completed, metered request.
        return
