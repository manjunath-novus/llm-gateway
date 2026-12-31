import asyncio
import os
from uuid import uuid4

import fakeredis.aioredis
from redis.asyncio import Redis

from app.schemas.chat import ChatRequest
from app.services.deduplication import claim, finish, identity


async def test_concurrent_ownership_and_expired_worker_fencing():
    url = os.getenv("GATEWAY_TEST_REDIS_URL")
    if url:
        clients = [
            Redis.from_url(url, decode_responses=decode) for decode in (False, True)
        ]
    else:
        server = fakeredis.FakeServer()
        clients = [
            fakeredis.aioredis.FakeRedis(server=server, decode_responses=decode)
            for decode in (False, True)
        ]
    args = (
        uuid4(),
        uuid4(),
        "same",
        ChatRequest(messages=[{"role": "user", "content": "test"}]),
        None,
        "test",
    )
    name, replacement = identity(*args)
    owners = [identity(*args)[1] for _ in range(40)]
    try:
        results = await asyncio.gather(
            *(claim(clients[i % 2], name, owner, 30) for i, owner in enumerate(owners))
        )
        states = [state for state, _ in results]
        assert states.count("owner") == 1 and states.count("in_progress") == 39
        old = owners[states.index("owner")]
        # fakeredis uses a strict past-time check, even for same-tick reads.
        assert 0 < await clients[0].pttl(name) <= 30_000
        assert await clients[0].expireat(name, 1)
        assert not await clients[1].exists(name)
        assert (await claim(clients[1], name, replacement, 30))[0] == "owner"
        assert not await finish(clients[0], name, old, 60)
        assert not await finish(clients[0], name, old, 60, release=True)
        assert await clients[1].get(name) == replacement
        assert await finish(clients[1], name, replacement, 60)
        assert (await claim(clients[0], name, old, 30))[0] == "completed"
    finally:
        await clients[0].delete(name)
        for client in clients:
            await client.aclose()
