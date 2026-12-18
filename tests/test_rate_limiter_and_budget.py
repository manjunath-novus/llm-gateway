import uuid

import fakeredis.aioredis
import pytest

from app.services.budget_service import BudgetService
from app.services.rate_limiter import SlidingWindowRateLimiter


@pytest.mark.asyncio
async def test_rpm_and_tpm_sliding_window():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    limiter = SlidingWindowRateLimiter(redis=redis, window_seconds=60)
    tenant_id = str(uuid.uuid4())

    # Allow 2 requests within RPM=2, TPM=100
    r1 = await limiter.check_and_consume(tenant_id, rpm_limit=2, tpm_limit=100, estimated_tokens=40)
    assert r1.allowed is True
    assert r1.rpm_used == 1
    assert r1.tpm_used == 40

    r2 = await limiter.check_and_consume(tenant_id, rpm_limit=2, tpm_limit=100, estimated_tokens=40)
    assert r2.allowed is True
    assert r2.rpm_used == 2
    assert r2.tpm_used == 80

    # 3rd request hits RPM limit
    r3 = await limiter.check_and_consume(tenant_id, rpm_limit=2, tpm_limit=100, estimated_tokens=10)
    assert r3.allowed is False
    assert r3.limit_type == "rpm"
    assert r3.retry_after_seconds >= 1

    # Reconcile r2 from 40 -> 90 tokens, then verify TPM limit triggers on a second tenant/window
    await limiter.reconcile_tokens(tenant_id, r2.member_id, actual_tokens=90)
    t2 = str(uuid.uuid4())
    ok = await limiter.check_and_consume(t2, rpm_limit=10, tpm_limit=100, estimated_tokens=60)
    assert ok.allowed is True
    blocked_tpm = await limiter.check_and_consume(t2, rpm_limit=10, tpm_limit=100, estimated_tokens=50)
    assert blocked_tpm.allowed is False
    assert blocked_tpm.limit_type == "tpm"

    await redis.aclose()


@pytest.mark.asyncio
async def test_budget_spend_increment():
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    svc = BudgetService(redis=redis)
    tenant_id = uuid.uuid4()

    total1 = await svc.record_spend(tenant_id, 500_000)  # $0.50
    total2 = await svc.record_spend(tenant_id, 750_000)  # $0.75
    assert total1 == 500_000
    assert total2 == 1_250_000

    await redis.aclose()