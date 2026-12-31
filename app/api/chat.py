import logging
import time
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import GuardContext, get_redis_dep
from app.api.models import resolve_default_provider
from app.cache import responses
from app.core.config import Settings
from app.db.session import get_db_session
from app.providers.registry import ProviderRegistry
from app.schemas.chat import ChatRequest, ChatResponse
from app.services.budget_service import BudgetService
from app.services.circuit_breaker import ProviderCircuitBreaker
from app.services.deduplication import guard_operation
from app.services.gateway_router import AllProvidersFailedError, GatewayRouter
from app.services.rate_limiter import SlidingWindowRateLimiter
from app.services.routing_policy import build_routing_plan
from app.services.usage_service import calculate_cost_microdollars, record_usage_log
from app.telemetry.tracing import new_request_id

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
    guard: GuardContext = Depends(guard_operation, scope="function"),
    session: AsyncSession = Depends(get_db_session),
    redis: Redis = Depends(get_redis_dep),
    provider_override: Annotated[
        str | None,
        Header(alias="X-Provider-Override"),
    ] = None,
) -> ChatResponse:
    request_id = getattr(request.state, "request_id", None) or new_request_id()
    tenant = guard.auth.tenant
    api_key = guard.auth.api_key

    settings: Settings = request.app.state.settings
    registry: ProviderRegistry = request.app.state.provider_registry

    base_headers = {
        "X-Request-ID": request_id,
        "X-Tenant-ID": str(tenant.id),
        "X-RateLimit-Limit-RPM": str(guard.rate_limit.rpm_limit),
        "X-RateLimit-Remaining-RPM": str(
            max(0, guard.rate_limit.rpm_limit - guard.rate_limit.rpm_used)
        ),
        "X-RateLimit-Limit-TPM": str(guard.rate_limit.tpm_limit),
        "X-RateLimit-Remaining-TPM": str(
            max(0, guard.rate_limit.tpm_limit - guard.rate_limit.tpm_used)
        ),
    }

    # Validate model resolution upfront (preserves 400 contract)
    try:
        resolve_default_provider(model=payload.model, settings=settings)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail=str(exc),
            headers=base_headers,
        ) from exc

    effective_override: str | None = None
    if provider_override is not None:
        if not settings.allow_provider_override or not settings.is_local_environment:
            raise HTTPException(
                status_code=403,
                detail="Provider override is disabled",
                headers=base_headers,
            )
        effective_override = provider_override.strip().lower()
        if not registry.contains(effective_override):
            raise HTTPException(
                status_code=400,
                detail=(
                    f"Unsupported provider '{effective_override}'. "
                    f"Available providers: {', '.join(registry.list_providers())}"
                ),
                headers=base_headers,
            )

    plan = build_routing_plan(
        model=payload.model,
        settings=settings,
        available_providers=registry.list_providers(),
        provider_override=effective_override,
    )

    cache_key = None
    base_headers["X-Gateway-Cache"] = "BYPASS"
    base_headers["Cache-Control"] = "private, no-store"
    if (
        settings.response_cache_enabled
        and request.headers.getlist("X-Gateway-Cache") == ["use"]
        and payload.temperature == 0
        and plan.candidates
        and not any(
            directive.strip().lower() in {"no-cache", "no-store"}
            for value in request.headers.getlist("Cache-Control")
            for directive in value.split(",")
        )
    ):
        started = time.perf_counter()
        cache_key = responses.cache_key(settings, tenant.id, api_key.id, payload, plan)
        cached = await responses.lookup(redis, cache_key)
        if cached is not None:
            await SlidingWindowRateLimiter(
                redis=redis, window_seconds=60
            ).reconcile_tokens(
                tenant_id=str(tenant.id),
                member_id=guard.rate_limit.member_id,
                actual_tokens=0,
            )
            await record_usage_log(
                session,
                request_id=request_id,
                tenant_id=tenant.id,
                api_key_id=api_key.id,
                provider=plan.primary_provider,
                model=payload.model,
                status_code=200,
                latency_ms=int((time.perf_counter() - started) * 1000),
            )
            response.headers.update(
                {
                    **base_headers,
                    "X-Gateway-Cache": "HIT",
                    "X-Gateway-Provider": plan.primary_provider,
                    "X-Gateway-Attempts": "0",
                    "X-Gateway-Fallback": "false",
                    "X-Gateway-Fallback-Chain": "",
                }
            )
            return cached.response(request_id, payload.model)
        base_headers["X-Gateway-Cache"] = "MISS"

    circuit_breaker = ProviderCircuitBreaker(redis=redis)
    gateway_router = GatewayRouter(
        registry=registry,
        circuit_breaker=circuit_breaker,
        routing_timeout_seconds=settings.routing_timeout_seconds,
    )

    metrics = getattr(request.app.state, "gateway_metrics", None)
    try:
        route_result = await gateway_router.complete_with_resilience(
            plan=plan,
            payload=payload,
            request_id=request_id,
        )
    except AllProvidersFailedError as exc:
        if metrics is not None:
            metrics.observe_routing(exc)
        error_headers = {
            **base_headers,
            "X-Gateway-Provider": exc.last_provider,
            "X-Gateway-Fallback": "true" if exc.fallback_used else "false",
            "X-Gateway-Attempts": str(exc.attempts),
            "X-Gateway-Fallback-Chain": " -> ".join(exc.fallback_chain),
        }
        if exc.skipped_circuits:
            error_headers["X-Gateway-Skipped-Circuits"] = ",".join(exc.skipped_circuits)

        await record_usage_log(
            session,
            request_id=request_id,
            tenant_id=tenant.id,
            api_key_id=api_key.id,
            provider=exc.last_provider,
            model=payload.model,
            status_code=exc.status_code,
            latency_ms=exc.latency_ms,
        )
        raise HTTPException(
            status_code=exc.status_code,
            detail=str(exc),
            headers=error_headers,
        ) from exc

    if metrics is not None:
        metrics.observe_routing(route_result)
    result = route_result.response
    prompt_tokens = result.usage.prompt_tokens
    completion_tokens = result.usage.completion_tokens
    total_tokens = result.usage.total_tokens

    cost_microdollars = calculate_cost_microdollars(
        provider=route_result.provider,
        model=payload.model,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
    )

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
        provider=route_result.provider,
        model=payload.model,
        status_code=200,
        latency_ms=route_result.latency_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cost_microdollars=cost_microdollars,
    )

    if (
        cache_key
        and not route_result.fallback_used
        and route_result.provider == plan.primary_provider
    ):
        await responses.store(
            redis, cache_key, result, settings.response_cache_ttl_seconds
        )

    response.headers.update(
        {
            **base_headers,
            "X-Gateway-Provider": route_result.provider,
            "X-Gateway-Fallback": "true" if route_result.fallback_used else "false",
            "X-Gateway-Attempts": str(route_result.attempts),
            "X-Gateway-Fallback-Chain": " -> ".join(route_result.fallback_chain),
        }
    )
    if route_result.skipped_circuits:
        response.headers["X-Gateway-Skipped-Circuits"] = ",".join(
            route_result.skipped_circuits
        )

    return result
