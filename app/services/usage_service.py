from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from app.models import UsageLog

# Per-1M-token rates in USD (converted to microdollars per token)
_MODEL_PRICING_PER_1M_USD: dict[str, tuple[float, float]] = {
    "gpt-4o-mini": (0.15, 0.60),
    "gpt-4o": (2.50, 10.00),
    "gemini-2.5-flash": (0.15, 0.60),
    "gemini-2.5-pro": (1.25, 10.00),
    "claude-sonnet-4-6": (3.00, 15.00),
    "claude-haiku-4-5": (0.80, 4.00),
    "gateway-fast": (0.15, 0.60),
    "gateway-smart": (3.00, 15.00),
}
_DEFAULT_PRICING_PER_1M_USD = (0.50, 1.50)


def calculate_cost_microdollars(
    provider: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
) -> int:
    if provider == "mock" or provider == "ollama":
        return 0

    in_rate, out_rate = _MODEL_PRICING_PER_1M_USD.get(
        model, _DEFAULT_PRICING_PER_1M_USD
    )
    # 1 USD = 1_000_000 microdollars -> rate per 1M tokens == microdollars per token
    cost = (prompt_tokens * in_rate) + (completion_tokens * out_rate)
    return max(0, round(cost))


async def record_usage_log(
    session: AsyncSession,
    *,
    request_id: str,
    tenant_id: UUID,
    api_key_id: UUID | None,
    provider: str,
    model: str,
    status_code: int,
    latency_ms: int,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
    total_tokens: int = 0,
    cost_microdollars: int = 0,
) -> UsageLog:
    log = UsageLog(
        request_id=request_id,
        tenant_id=tenant_id,
        api_key_id=api_key_id,
        provider=provider,
        model=model,
        status_code=status_code,
        latency_ms=latency_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cost_microdollars=cost_microdollars,
    )
    session.add(log)
    await session.commit()
    return log