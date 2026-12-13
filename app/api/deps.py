from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Annotated

from fastapi import Depends, Header, HTTPException, Request
from redis.asyncio import Redis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.core.config import Settings
from app.core.redis import get_redis
from app.core.security import API_KEY_PREFIX_TAG, verify_api_key_hash
from app.db.session import get_db_session
from app.models import ApiKey, Tenant
from app.schemas.chat import ChatRequest
from app.services.budget_service import BudgetService
from app.services.rate_limiter import RateLimitResult, SlidingWindowRateLimiter


@dataclass(frozen=True)
class AuthContext:
    tenant: Tenant
    api_key: ApiKey


@dataclass(frozen=True)
class GuardContext:
    auth: AuthContext
    rate_limit: RateLimitResult
    spent_microdollars: int


def get_settings_dep(request: Request) -> Settings:
    return request.app.state.settings


async def get_redis_dep(request: Request) -> Redis:
    redis: Redis | None = getattr(request.app.state, "redis", None)
    if redis is not None:
        return redis
    return await get_redis()


async def authenticate_api_key(
    authorization: Annotated[str | None, Header()] = None,
    session: AsyncSession = Depends(get_db_session),
    settings: Settings = Depends(get_settings_dep),
) -> AuthContext:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="Missing or invalid Authorization header",
            headers={"WWW-Authenticate": "Bearer"},
        )

    raw_key = authorization.removeprefix("Bearer ").strip()
    if not raw_key.startswith(API_KEY_PREFIX_TAG) or len(raw_key) < 20:
        raise HTTPException(
            status_code=401,
            detail="Invalid API key format",
            headers={"WWW-Authenticate": "Bearer"},
        )

    key_prefix = raw_key[:16]
    stmt = (
        select(ApiKey)
        .options(selectinload(ApiKey.tenant))
        .where(ApiKey.key_prefix == key_prefix)
    )
    api_key = (await session.execute(stmt)).scalar_one_or_none()

    pepper = settings.api_key_pepper.get_secret_value()
    if api_key is None or not verify_api_key_hash(raw_key, api_key.key_hash, pepper):
        raise HTTPException(
            status_code=401,
            detail="Invalid API key",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not api_key.is_active:
        raise HTTPException(status_code=401, detail="API key has been revoked")

    now = datetime.now(timezone.utc)
    if api_key.expires_at is not None and api_key.expires_at <= now:
        raise HTTPException(status_code=401, detail="API key has expired")

    if api_key.tenant is None or not api_key.tenant.is_active:
        raise HTTPException(status_code=403, detail="Tenant account is inactive")

    api_key.last_used_at = now
    await session.commit()

    return AuthContext(tenant=api_key.tenant, api_key=api_key)


def estimate_request_tokens(payload: ChatRequest, default_max_tokens: int) -> int:
    # Rough ~4 chars/token estimate for prompt + requested max completion tokens
    prompt_chars = sum(len(str(m.content)) for m in payload.messages)
    est_prompt = max(1, prompt_chars // 4)
    est_completion = payload.max_tokens or default_max_tokens
    return est_prompt + est_completion


async def enforce_tenant_guards(
    payload: ChatRequest,
    auth: AuthContext = Depends(authenticate_api_key),
    session: AsyncSession = Depends(get_db_session),
    redis: Redis = Depends(get_redis_dep),
    settings: Settings = Depends(get_settings_dep),
) -> GuardContext:
    tenant = auth.tenant

    # 1. Monthly budget check
    budget_svc = BudgetService(redis=redis)
    within_budget, spent = await budget_svc.check_budget(
        tenant_id=tenant.id,
        monthly_budget_microdollars=tenant.monthly_budget_microdollars,
        session=session,
    )
    if not within_budget:
        raise HTTPException(
            status_code=402,
            detail="Monthly tenant budget exceeded",
            headers={
                "X-Tenant-ID": str(tenant.id),
                "X-Budget-Limit-Microdollars": str(tenant.monthly_budget_microdollars),
                "X-Budget-Spent-Microdollars": str(spent),
            },
        )

    # 2. Sliding-window RPM & TPM rate limit check
    est_tokens = estimate_request_tokens(
        payload, default_max_tokens=settings.default_max_completion_tokens
    )
    limiter = SlidingWindowRateLimiter(redis=redis, window_seconds=60)
    rl = await limiter.check_and_consume(
        tenant_id=str(tenant.id),
        rpm_limit=tenant.rpm_limit,
        tpm_limit=tenant.tpm_limit,
        estimated_tokens=est_tokens,
    )
    if not rl.allowed:
        raise HTTPException(
            status_code=429,
            detail=f"Rate limit exceeded ({rl.limit_type.upper()})",
            headers={
                "Retry-After": str(rl.retry_after_seconds),
                "X-RateLimit-Limit-RPM": str(rl.rpm_limit),
                "X-RateLimit-Remaining-RPM": str(max(0, rl.rpm_limit - rl.rpm_used)),
                "X-RateLimit-Limit-TPM": str(rl.tpm_limit),
                "X-RateLimit-Remaining-TPM": str(max(0, rl.tpm_limit - rl.tpm_used)),
            },
        )

    return GuardContext(auth=auth, rate_limit=rl, spent_microdollars=spent)