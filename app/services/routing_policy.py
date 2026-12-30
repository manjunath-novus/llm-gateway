from dataclasses import dataclass

from app.core.config import Settings

# Virtual model aliases -> ordered provider fallback chains
_MODEL_FALLBACK_CHAINS: dict[str, tuple[str, ...]] = {
    "gateway-fast": ("gemini", "openai", "mock"),
    "gateway-smart": ("anthropic", "openai", "gemini", "mock"),
    "gateway-local": ("ollama", "mock"),
}

_RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({408, 429, 500, 502, 503, 504})


@dataclass(frozen=True)
class RoutingPlan:
    primary_provider: str
    candidates: list[str]
    override_used: bool = False


def is_retryable_status(status_code: int) -> bool:
    return status_code in _RETRYABLE_STATUS_CODES


def build_routing_plan(
    model: str,
    settings: Settings,
    available_providers: list[str],
    provider_override: str | None = None,
) -> RoutingPlan:
    normalized_model = model.strip().lower()
    available_set = {p.strip().lower() for p in available_providers}
    if not settings.is_local_environment:
        available_set.discard("mock")

    # Explicit override bypasses fallback chain (single deterministic provider)
    if provider_override is not None:
        chosen = provider_override.strip().lower()
        allowed = (
            settings.is_local_environment
            and settings.allow_provider_override
            and chosen in available_set
        )
        return RoutingPlan(
            primary_provider=chosen if allowed else "unknown",
            candidates=[chosen] if allowed else [],
            override_used=True,
        )

    # 1. Virtual model alias -> configured fallback chain
    if normalized_model in _MODEL_FALLBACK_CHAINS:
        chain = [
            p for p in _MODEL_FALLBACK_CHAINS[normalized_model] if p in available_set
        ]
        # In development when default_provider == "mock" and no external keys are set,
        # prioritize mock first unless external API keys are configured.
        if (
            "mock" in chain
            and settings.default_provider == "mock"
            and not _has_external_keys(settings)
        ):
            chain = ["mock"] + [p for p in chain if p != "mock"]
        return RoutingPlan(
            primary_provider=chain[0] if chain else "unknown", candidates=chain
        )

    # 2. Direct vendor model prefixes -> primary vendor + sensible fallbacks
    if normalized_model.startswith(("gpt-", "o1", "o3", "o4")):
        raw = ("openai", "gemini", "anthropic", "mock")
    elif normalized_model.startswith("gemini-"):
        raw = ("gemini", "openai", "anthropic", "mock")
    elif normalized_model.startswith("claude-"):
        raw = ("anthropic", "openai", "gemini", "mock")
    elif normalized_model.startswith(("llama", "mistral", "qwen", "phi", "gemma")):
        raw = ("ollama", "mock")
    else:
        raw = (settings.default_provider, "mock")

    chain = [p for p in dict.fromkeys(raw) if p in available_set]
    return RoutingPlan(
        primary_provider=chain[0] if chain else "unknown", candidates=chain
    )


def _has_external_keys(settings: Settings) -> bool:
    return any(
        [
            settings.openai_api_key
            and settings.openai_api_key.get_secret_value().strip(),
            settings.gemini_api_key
            and settings.gemini_api_key.get_secret_value().strip(),
            settings.anthropic_api_key
            and settings.anthropic_api_key.get_secret_value().strip(),
        ]
    )
