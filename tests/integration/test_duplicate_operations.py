import asyncio
from uuid import uuid4

import pytest
from redis.exceptions import RedisError
from sqlalchemy import select

from app.main import app
from app.models import UsageLog
from app.schemas.chat import ChatRequest
from app.services import deduplication as dedup
from tests.integration.test_phase3_failover import failover_env as failover_env  # noqa: PLC0414

BODY = {
    "model": "gateway-fast",
    "messages": [{"role": "user", "content": "secret message"}],
}
URL = "/v1/chat/completions"
KEY = "X-Gateway-Dedup-Key"


@pytest.fixture
def demo(failover_env):
    client, sessions, key, redis, registry = failover_env
    provider = registry.get("openai")
    provider.failures_before_ok = 0
    headers = {
        "Authorization": f"Bearer {key}",
        "X-Provider-Override": "openai",
        KEY: "private-key",
    }
    return client, sessions, headers, redis, provider


async def test_one_dispatch_and_one_charge_while_concurrent_and_after_success(
    demo, monkeypatch
):
    client, sessions, headers, redis, provider = demo
    started, release = asyncio.Event(), asyncio.Event()
    original = provider.complete

    async def paused(**kwargs):
        started.set()
        await release.wait()
        return await original(**kwargs)

    monkeypatch.setattr(provider, "complete", paused)
    task = asyncio.create_task(client.post(URL, headers=headers, json=BODY))
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        duplicate = await asyncio.wait_for(
            client.post(URL, headers=headers, json=BODY), timeout=3
        )
        assert duplicate.status_code == 409
        assert duplicate.headers["x-gateway-dedup"] == "in_progress"
        assert int(duplicate.headers["retry-after"]) > 0
    finally:
        release.set()
        response = await task
    assert response.status_code == 200
    repeat = await client.post(URL, headers=headers, json=BODY)
    assert (
        repeat.status_code == 409 and repeat.headers["x-gateway-dedup"] == "completed"
    )
    assert provider.calls == 1
    async with sessions() as session:
        log = (await session.execute(select(UsageLog))).scalar_one()
        assert log.request_id == response.headers["x-request-id"]
        assert await redis.zcard(f"rl:{log.tenant_id}:tpm") == 1
        assert await redis.zcard(f"rl:{log.tenant_id}:rpm") == 3
    (key,) = await redis.keys("chat-dedup:*")
    raw = key + await redis.get(key)
    assert "private-key" not in raw and "secret message" not in raw
    assert 0 < await redis.ttl(key) <= app.state.settings.dedup_window_seconds
    # Use a timestamp strictly in the past, even on coarse clocks.
    assert await redis.expireat(key, 1)
    assert not await redis.exists(key)
    assert (await client.post(URL, headers=headers, json=BODY)).status_code == 200
    assert provider.calls == 2


async def test_different_operation_or_no_key_runs_normally(demo):
    client, _, headers, _, provider = demo
    for key in ["first", "second", None, None]:
        current = dict(headers)
        if key:
            current[KEY] = key
        else:
            current.pop(KEY)
        assert (await client.post(URL, headers=current, json=BODY)).status_code == 200
    assert provider.calls == 4


async def test_mismatch_and_auth_first(demo):
    client, _, headers, _, provider = demo
    assert (await client.post(URL, headers=headers, json=BODY)).status_code == 200
    for h, b in [
        (headers, BODY | {"temperature": 0}),
        (headers | {"X-Provider-Override": "mock"}, BODY),
    ]:
        r = await client.post(URL, headers=h, json=b)
        assert r.status_code == 409 and r.headers["x-gateway-dedup"] == "mismatch"
    assert (
        await client.post(URL, headers={KEY: "private-key"}, json=BODY)
    ).status_code == 401
    assert provider.calls == 1


@pytest.mark.parametrize("bad", ["", "bad key", "a" * 129, "bad,key"])
async def test_invalid_operation_key(demo, bad):
    client, _, headers, _, provider = demo
    r = await client.post(URL, headers=headers | {KEY: bad}, json=BODY)
    assert r.status_code == 400 and provider.calls == 0


async def test_invalid_model_releases_claim(demo):
    client, _, headers, redis, _ = demo
    assert (
        await client.post(URL, headers=headers, json=BODY | {"model": "invalid"})
    ).status_code == 400
    assert not await redis.keys("chat-dedup:*")
    assert (await client.post(URL, headers=headers, json=BODY)).status_code == 200


async def test_dispatched_failure_retains_claim(demo):
    client, _, headers, _, provider = demo
    provider.failures_before_ok = 5
    assert (await client.post(URL, headers=headers, json=BODY)).status_code == 429
    assert (await client.post(URL, headers=headers, json=BODY)).status_code == 409
    assert provider.calls == 2


async def test_claim_failure_does_not_dispatch(demo, monkeypatch):
    client, _, headers, _, provider = demo

    async def unavailable(*args):
        raise RedisError("private")

    monkeypatch.setattr(dedup, "claim", unavailable)
    response = await client.post(URL, headers=headers, json=BODY)
    assert response.status_code == 503 and "private" not in response.text
    assert provider.calls == 0


async def test_finish_failure_keeps_success(demo, monkeypatch):
    client, _, headers, _, provider = demo

    async def unavailable(*args):
        raise RedisError("private")

    monkeypatch.setattr(dedup, "finish", unavailable)
    assert (await client.post(URL, headers=headers, json=BODY)).status_code == 200
    assert (await client.post(URL, headers=headers, json=BODY)).status_code == 409
    assert provider.calls == 1


def test_tenant_key_and_environment_are_isolated():
    tenant, api_key = uuid4(), uuid4()

    def name(t=tenant, k=api_key, env="test"):
        return dedup.identity(
            t, k, "same", ChatRequest.model_validate(BODY), None, env
        )[0]

    assert len({name(), name(t=uuid4()), name(k=uuid4()), name(env="prod")}) == 4
