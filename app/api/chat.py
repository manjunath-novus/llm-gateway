import logging
import time
from typing import Annotated
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import GuardContext, enforce_tenant_guards, get_redis_dep
from app.api.models import resolve_default_provider
from app.core.config import Settings
from app.db.session import get_db_session
from app.providers.base import ProviderError
from app.providers.registry import ProviderRegistry
from app.schemas.chat import ChatRequest, ChatResponse
from app.services.budget_service import BudgetService
from app.services.rate_limiter import SlidingWindowRateLimiter
from app.services.usage_service import calculate_cost_microdollars, record_usage_log

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/v1",
    tags=["Chat"],
)


@router.post(
    "/chat/completions",
    response_model=ChatResponse,
)
async def create_chat_completion(
    payload: ChatRequest,
    request: Request,
    response: Response,
    guard: GuardContext = Depends(enforce_tenant_guards),
    session: AsyncSession = Depends(get_db_session),
    redis: Redis = Depends(get_redis_dep),
    provider_override: Annotated[
        str | None,
        Header(alias="X-Provider-Override"),
    ] = None,
) -> ChatResponse:
    started = time.perf_counter()
    request_id = f"req_{uuid4().hex}"
    tenant = guard.auth.tenant
    api_key = guard.auth.api_key

    settings: Settings = request.app.state.settings
    registry: ProviderRegistry = request.app.state.provider_registry

    response_headers = {
        "X-Request-ID": request_id,
        "X-Tenant-ID": str(tenant.id),
        "X-Gateway-Fallback": "false",
        "X-RateLimit-Limit-RPM": str(guard.rate_limit.rpm_limit),
        "X-RateLimit-Remaining-RPM": str(
            max(0, guard.rate_limit.rpm_limit - guard.rate_limit.rpm_used)
        ),
        "X-RateLimit-Limit-TPM": str(guard.rate_limit.tpm_limit),
        "X-RateLimit-Remaining-TPM": str(
            max(0, guard.rate_limit.tpm_limit - guard.rate_limit.tpm_used)
        ),
    }

    try:
        provider_name = resolve_default_provider(
            model=payload.model,
            settings=settings,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
            headers=response_headers,
        ) from exc

    if provider_override is not None:
        if not settings.allow_provider_override or settings.environment.lower() not in {
            "development",
            "dev",
            "local",
            "test",
        }:
            raise HTTPException(
                status_code=403,
                detail="Provider override is disabled",
                headers=response_headers,
            )
        provider_name = provider_override.strip().lower()

    if not registry.contains(provider_name):
        raise HTTPException(
            status_code=400,
            detail=(
                f"Unsupported provider '{provider_name}'. "
                f"Available providers: {', '.join(registry.list_providers())}"
            ),
            headers=response_headers,
        )

    provider = registry.get(provider_name)
    response_headers["X-Gateway-Provider"] = provider_name

    try:
        result = await provider.complete(
            request=payload,
            request_id=request_id,
        )
    except ProviderError as exc:
        latency_ms = int((time.perf_counter() - started) * 1000)
        status_code = exc.status_code
        if status_code in {401, 403, 404} or not (400 <= status_code <= 599):
            status_code = 502

        await record_usage_log(
            session,
            request_id=request_id,
            tenant_id=tenant.id,
            api_key_id=api_key.id,
            provider=provider_name,
            model=payload.model,
            status_code=status_code,
            latency_ms=latency_ms,
        )
        raise HTTPException(
            status_code=status_code,
            detail=str(exc),
            headers=response_headers,
        ) from exc

    latency_ms = int((time.perf_counter() - started) * 1000)
    prompt_tokens = result.usage.prompt_tokens
    completion_tokens = result.usage.completion_tokens
    total_tokens = result.usage.total_tokens

    cost_microdollars = calculate_cost_microdollars(
        provider=provider_name,
        model=payload.model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )

    # Reconcile actual tokens in Redis TPM window & update monthly spend
    limiter = SlidingWindowRateLimiter(redis=redis, window_seconds=60)
    await limiter.reconcile_tokens(
        tenant_id=str(tenant.id),
        member_id=guard.rate_limit.member_id,
        actual_tokens=total_tokens,
    )
    budget_svc = BudgetService(redis=redis)
    await budget_svc.record_spend(
        tenant_id=tenant.id,
        cost_microdollars=cost_microdollars,
    )

    await record_usage_log(
        session,
        request_id=request_id,
        tenant_id=tenant.id,
        api_key_id=api_key.id,
        provider=provider_name,
        model=payload.model,
        status_code=200,
        latency_ms=latency_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cost_microdollars=cost_microdollars,
    )

    for name, value in response_headers.items():
        response.headers[name] = value

    return result