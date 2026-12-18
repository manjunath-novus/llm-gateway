import asyncio
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import fakeredis
import fakeredis.aioredis
import pytest

from app.services.budget_service import BudgetService
from app.services.rate_limiter import SlidingWindowRateLimiter


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("rpm_limit", "tpm_limit", "expected_limit"),
    [(10, 10_000, "rpm"), (100, 100, "tpm")],
)
async def test_concurrent_requests_respect_tenant_limits(
    rpm_limit: int, tpm_limit: int, expected_limit: str
) -> None:
    server = fakeredis.FakeServer()
    async with (
        fakeredis.aioredis.FakeRedis(server=server, decode_responses=True) as first,
        fakeredis.aioredis.FakeRedis(server=server, decode_responses=True) as second,
    ):
        limiters = [SlidingWindowRateLimiter(first), SlidingWindowRateLimiter(second)]
        tenant_id = str(uuid4())
        results = await asyncio.gather(
            *(
                limiters[i % 2].check_and_consume(tenant_id, rpm_limit, tpm_limit, 10)
                for i in range(100)
            )
        )

        allowed = [result for result in results if result.allowed]
        rejected = [result for result in results if not result.allowed]

        assert len(allowed) == 10
        assert len(rejected) == 90
        assert all(result.limit_type == expected_limit for result in rejected)
        assert all(result.retry_after_seconds >= 1 for result in rejected)
        assert await second.zcard(f"rl:{tenant_id}:rpm") == 10
        assert await second.zcard(f"rl:{tenant_id}:tpm") == 10

        other_tenant = await limiters[1].check_and_consume(
            str(uuid4()), rpm_limit, tpm_limit, 10
        )
        assert other_tenant.allowed


@pytest.mark.asyncio
async def test_concurrent_reconciliation_updates_distinct_requests() -> None:
    async with fakeredis.aioredis.FakeRedis(decode_responses=True) as redis:
        limiter = SlidingWindowRateLimiter(redis)
        tenant_id = str(uuid4())
        first, second = await asyncio.gather(
            limiter.check_and_consume(tenant_id, 10, 100, 30),
            limiter.check_and_consume(tenant_id, 10, 100, 30),
        )
        assert first.allowed and second.allowed

        await asyncio.gather(
            limiter.reconcile_tokens(tenant_id, first.member_id, 20),
            limiter.reconcile_tokens(tenant_id, second.member_id, 50),
        )
        next_request = await limiter.check_and_consume(tenant_id, 10, 100, 30)
        assert next_request.allowed
        assert next_request.tpm_used == 100
        blocked = await limiter.check_and_consume(tenant_id, 10, 100, 1)
        assert not blocked.allowed
        assert blocked.limit_type == "tpm"


@pytest.mark.asyncio
async def test_concurrent_spending_increments_keep_every_update() -> None:
    server = fakeredis.FakeServer()
    async with (
        fakeredis.aioredis.FakeRedis(server=server, decode_responses=True) as first,
        fakeredis.aioredis.FakeRedis(server=server, decode_responses=True) as second,
    ):
        services = [BudgetService(first), BudgetService(second)]
        tenant_id = uuid4()
        session = AsyncMock()
        session.execute.return_value = Mock(scalar_one=Mock(return_value=1_000))

        assert await services[0].get_monthly_spend(tenant_id, session) == 1_000
        totals = await asyncio.gather(
            *(services[i % 2].record_spend(tenant_id, 20) for i in range(50))
        )
        assert sorted(totals) == list(range(1_020, 2_001, 20))
        assert await services[1].check_budget(tenant_id, 2_000, session) == (
            False,
            2_000,
        )
        session.execute.assert_awaited_once()


@pytest.mark.asyncio
async def test_slow_cache_initialization_does_not_overwrite_new_spending() -> None:
    server = fakeredis.FakeServer()
    async with (
        fakeredis.aioredis.FakeRedis(server=server, decode_responses=True) as first,
        fakeredis.aioredis.FakeRedis(server=server, decode_responses=True) as second,
    ):
        slow_service = BudgetService(first)
        fast_service = BudgetService(second)
        tenant_id = uuid4()
        started = asyncio.Event()
        release = asyncio.Event()
        result = Mock(scalar_one=Mock(return_value=100))

        async def slow_query(_statement):
            started.set()
            await release.wait()
            return result

        slow_session = AsyncMock()
        slow_session.execute.side_effect = slow_query
        fast_session = AsyncMock()
        fast_session.execute.return_value = result

        slow_read = asyncio.create_task(
            slow_service.get_monthly_spend(tenant_id, slow_session)
        )
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
            assert await fast_service.get_monthly_spend(tenant_id, fast_session) == 100
            assert await fast_service.record_spend(tenant_id, 50) == 150
        finally:
            release.set()
            observed_total = await slow_read

        assert observed_total == 150
        assert await fast_service.get_monthly_spend(tenant_id, fast_session) == 150
