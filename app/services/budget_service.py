import uuid
from datetime import UTC, datetime

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import UsageLog


def _current_month_bucket(now: datetime | None = None) -> str:
    dt = now or datetime.now(UTC)
    return dt.strftime("%Y-%m")


class BudgetService:
    def __init__(self, redis: Redis) -> None:
        self.redis = redis

    def _spend_key(self, tenant_id: str, month_bucket: str | None = None) -> str:
        bucket = month_bucket or _current_month_bucket()
        return f"budget:{tenant_id}:{bucket}:spent_microdollars"

    async def get_monthly_spend(
        self,
        tenant_id: uuid.UUID,
        session: AsyncSession,
    ) -> int:
        key = self._spend_key(str(tenant_id))
        cached = await self.redis.get(key)
        if cached is not None:
            return int(cached)

        now = datetime.now(UTC)
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        stmt = select(func.coalesce(func.sum(UsageLog.cost_microdollars), 0)).where(
            UsageLog.tenant_id == tenant_id,
            UsageLog.created_at >= month_start,
        )
        total = int((await session.execute(stmt)).scalar_one())
        # Initialize only if another request has not populated the cache.
        # Redis 7+ returns the existing value with NX and GET in one command.
        previous = await self.redis.set(key, total, ex=35 * 86400, nx=True, get=True)
        return total if previous is None else int(previous)

    async def check_budget(
        self,
        tenant_id: uuid.UUID,
        monthly_budget_microdollars: int | None,
        session: AsyncSession,
    ) -> tuple[bool, int]:
        """Returns (within_budget, current_spend_microdollars)."""
        if monthly_budget_microdollars is None:
            return True, 0
        spent = await self.get_monthly_spend(tenant_id, session)
        return spent < monthly_budget_microdollars, spent

    async def record_spend(
        self,
        tenant_id: uuid.UUID,
        cost_microdollars: int,
    ) -> int:
        if cost_microdollars <= 0:
            key = self._spend_key(str(tenant_id))
            val = await self.redis.get(key)
            return int(val) if val is not None else 0

        key = self._spend_key(str(tenant_id))
        new_total = await self.redis.incrby(key, cost_microdollars)
        await self.redis.expire(key, 35 * 86400)
        return int(new_total)