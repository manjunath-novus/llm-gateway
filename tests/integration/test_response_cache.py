from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from redis.exceptions import RedisError
from sqlalchemy import select

from app.cache import responses
from app.core.config import Settings
from app.main import app
from app.models import UsageLog
from app.schemas.chat import ChatRequest
from app.services.routing_policy import RoutingPlan
from tests.integration.test_phase3_failover import failover_env as failover_env  # noqa: PLC0414

BODY = {
    "model": "gateway-fast",
    "temperature": 0,
    "messages": [{"role": "user", "content": "private prompt"}],
}
URL = "/v1/chat/completions"


@pytest.fixture
def demo(failover_env, monkeypatch):
    client, sessions, key, redis, registry = failover_env
    monkeypatch.setattr(app.state.settings, "response_cache_enabled", True)
    headers = {
        "Authorization": f"Bearer {key}",
        "X-Provider-Override": "openai",
        "X-Gateway-Cache": "use",
    }
    provider = registry.get("openai")
    provider.failures_before_ok = 0
    return client, sessions, headers, redis, provider


async def test_hit_has_fresh_identity_zero_cost_and_no_second_dispatch(demo):
    client, sessions, headers, redis, provider = demo
    first, second = [
        await client.post(URL, json=BODY, headers=headers) for _ in range(2)
    ]
    assert first.headers["x-gateway-cache"] == "MISS"
    assert second.headers["x-gateway-cache"] == "HIT"
    assert second.headers["x-gateway-attempts"] == "0"
    assert second.headers["x-gateway-fallback-chain"] == ""
    assert second.json()["choices"] == first.json()["choices"]
    assert first.json()["id"] != second.json()["id"] == second.headers["x-request-id"]
    assert second.json()["usage"] == {
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }
    assert provider.calls == 1
    async with sessions() as session:
        logs = (await session.execute(select(UsageLog))).scalars().all()
        assert len(logs) == 2
        assert sum(log.total_tokens for log in logs) == 8
        assert sum(log.cost_microdollars for log in logs) == 3
        hit = next(log for log in logs if log.request_id == second.json()["id"])
        assert hit.cost_microdollars == hit.total_tokens == 0
        assert await redis.zcard(f"rl:{hit.tenant_id}:rpm") == 2
        assert await redis.zcard(f"rl:{hit.tenant_id}:tpm") == 1
    (key,) = await redis.keys("response:v1:*")
    assert "private prompt" not in key and 0 < await redis.ttl(key) <= 60
    assert (await client.post(URL, json=BODY)).status_code == 401


@pytest.mark.parametrize(
    "case", ["disabled", "missing", "temperature", "no-store", "no-cache"]
)
async def test_bypass(demo, monkeypatch, case):
    client, _, headers, redis, provider = demo
    payload = dict(BODY)
    if case == "disabled":
        monkeypatch.setattr(app.state.settings, "response_cache_enabled", False)
    elif case == "missing":
        del headers["X-Gateway-Cache"]
    elif case == "temperature":
        payload["temperature"] = 0.7
    else:
        headers["Cache-Control"] = case
    for _ in range(2):
        response = await client.post(URL, json=payload, headers=headers)
        assert response.headers["x-gateway-cache"] == "BYPASS"
    assert provider.calls == 2
    assert not await redis.keys("response:*")


async def test_corrupt_entry_and_expiration_trigger_new_dispatch(demo):
    client, _, headers, redis, provider = demo
    await client.post(URL, json=BODY, headers=headers)
    (key,) = await redis.keys("response:*")
    await redis.set(key, "broken")
    assert (await client.post(URL, json=BODY, headers=headers)).headers[
        "x-gateway-cache"
    ] == "MISS"
    # Use a timestamp strictly in the past, even on coarse clocks.
    assert await redis.expireat(key, 1)
    assert not await redis.exists(key)
    assert (await client.post(URL, json=BODY, headers=headers)).headers[
        "x-gateway-cache"
    ] == "MISS"
    assert provider.calls == 3


async def test_fallback_and_failures_never_populate_cache(demo):
    client, _, headers, redis, _ = demo
    headers.pop("X-Provider-Override")
    result = await client.post(URL, json=BODY, headers=headers)
    assert result.headers["x-gateway-fallback"] == "true"
    headers["X-Provider-Override"] = "gemini"
    assert (await client.post(URL, json=BODY, headers=headers)).status_code == 503
    assert not await redis.keys("response:*")


async def test_cache_io_failure_is_optional(demo, monkeypatch):
    client, _, headers, redis, provider = demo
    for method in ["get", "set"]:
        original = getattr(redis, method)

        def wrapper(original):
            async def fail_cache_only(key, *args, **kwargs):
                if key.startswith("response:"):
                    raise RedisError("unavailable")
                return await original(key, *args, **kwargs)

            return fail_cache_only

        monkeypatch.setattr(redis, method, wrapper(original))
    assert (await client.post(URL, json=BODY, headers=headers)).status_code == 200
    assert provider.calls == 1


def test_key_is_scoped_to_identity_request_and_plan():
    settings = Settings(_env_file=None)
    tenant, key = uuid4(), uuid4()
    payload = ChatRequest.model_validate(BODY)
    plan = RoutingPlan("openai", ["openai"])

    def make(**changes):
        args = {
            "settings": settings,
            "tenant_id": tenant,
            "api_key_id": key,
            "payload": payload,
            "plan": plan,
        }
        return responses.cache_key(**(args | changes))

    assert (
        len(
            {
                make(),
                make(tenant_id=uuid4()),
                make(api_key_id=uuid4()),
                make(payload=payload.model_copy(update={"max_tokens": 1})),
                make(plan=RoutingPlan("openai", ["openai"], True)),
                make(plan=RoutingPlan("openai", ["openai", "mock"])),
                make(
                    settings=settings.model_copy(update={"openai_model": "different"})
                ),
                make(
                    settings=settings.model_copy(
                        update={"response_cache_namespace": "new"}
                    )
                ),
            }
        )
        == 8
    )


@pytest.mark.parametrize("ttl", [0, 3601])
def test_cache_ttl_bounds(ttl):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, response_cache_ttl_seconds=ttl)


async def test_oversized_reply_is_not_stored():
    redis = AsyncMock()
    reply = responses.CachedReply.model_validate(
        {"digest": "key", "choices": [{"message": {"content": "a" * 270000}}]}
    )
    await responses.store(redis, "key", reply.response("id", "gateway-fast"), 60)
    redis.set.assert_not_awaited()
