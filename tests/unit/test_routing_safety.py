import pytest

from app.core.config import Settings
from app.services.routing_policy import build_routing_plan


@pytest.mark.parametrize("environment", ["production", "staging", "prod", "unknown"])
@pytest.mark.parametrize(
    "model", ["gateway-fast", "gateway-smart", "gateway-local", "gpt-4o", "other"]
)
def test_nonlocal_never_synthesizes_mock_candidate(environment, model):
    settings = Settings(
        _env_file=None, environment=environment, default_provider="mock"
    )
    plan = build_routing_plan(model, settings, ["mock"])
    assert plan.candidates == []
    assert plan.primary_provider == "unknown"


@pytest.mark.parametrize("environment", ["development", "DEV", "local", "test"])
def test_local_mock_demo_still_works(environment):
    settings = Settings(
        _env_file=None,
        environment=environment,
        default_provider="mock",
        openai_api_key=None,
        gemini_api_key=None,
        anthropic_api_key=None,
    )
    plan = build_routing_plan("gateway-fast", settings, ["mock"])
    assert plan.primary_provider == "mock"
    assert plan.candidates == ["mock"]


def test_mock_primary_is_not_invented_if_unregistered():
    settings = Settings(
        _env_file=None,
        environment="development",
        default_provider="mock",
        openai_api_key=None,
        gemini_api_key=None,
        anthropic_api_key=None,
    )
    assert build_routing_plan("gateway-fast", settings, ["openai"]).candidates == [
        "openai"
    ]
    assert build_routing_plan("gateway-fast", settings, ["ollama"]).candidates == []


@pytest.mark.parametrize(
    ("environment", "enabled", "available", "expected"),
    [
        ("production", True, ["mock", "openai"], []),
        ("development", False, ["mock"], []),
        ("development", True, ["openai"], []),
        ("development", True, ["mock"], ["mock"]),
    ],
)
def test_only_available_local_provider_overrides(
    environment, enabled, available, expected
):
    settings = Settings(
        _env_file=None, environment=environment, allow_provider_override=enabled
    )
    plan = build_routing_plan(
        "gateway-fast", settings, available, provider_override="mock"
    )
    assert plan.candidates == expected
    assert plan.override_used


def test_cloud_and_local_model_chains_preserve_order_in_production():
    settings = Settings(_env_file=None, environment="production")
    available = ["anthropic", "openai", "gemini", "ollama", "mock"]
    assert build_routing_plan("gateway-fast", settings, available).candidates == [
        "gemini",
        "openai",
    ]
    assert build_routing_plan("gateway-smart", settings, available).candidates == [
        "anthropic",
        "openai",
        "gemini",
    ]
    assert build_routing_plan("gateway-local", settings, available).candidates == [
        "ollama"
    ]
