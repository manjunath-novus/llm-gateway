import pytest

from app.main import app
from app.services.circuit_breaker import ProviderCircuitBreaker
from app.telemetry.metrics import GatewayMetrics
from tests.integration.test_phase2_gateway import gateway_client as gateway_client  # noqa: PLC0414
from tests.integration.test_phase3_failover import failover_env as failover_env  # noqa: PLC0414


@pytest.fixture
def registry():
    metrics = GatewayMetrics()
    original = getattr(app.state, "gateway_metrics", None)
    app.state.gateway_metrics = metrics
    try:
        yield metrics.registry
    finally:
        app.state.gateway_metrics = original


def sample(registry, name, **labels):
    return registry.get_sample_value("llm_gateway_" + name, labels)


PAYLOAD = {
    "model": "gateway-fast",
    "messages": [{"role": "user", "content": "private prompt for metrics test"}],
}


async def test_metrics_record_retries_fallback_and_reported_tokens(
    failover_env, registry
):
    client, _, key, _, _ = failover_env
    response = await client.post(
        "/v1/chat/completions", json=PAYLOAD, headers={"Authorization": f"Bearer {key}"}
    )
    assert response.status_code == 200
    assert (
        sample(
            registry,
            "routing_results_total",
            provider="openai",
            status="200",
            fallback="true",
        )
        == 1
    )
    assert (
        sample(
            registry,
            "provider_attempts_total",
            provider="gemini",
            outcome="retryable_error",
        )
        == 2
    )
    assert (
        sample(
            registry,
            "provider_attempts_total",
            provider="openai",
            outcome="retryable_error",
        )
        == 1
    )
    assert (
        sample(
            registry, "provider_attempts_total", provider="openai", outcome="success"
        )
        == 1
    )
    assert sample(registry, "provider_retries_total", provider="gemini") == 1
    assert sample(registry, "provider_retries_total", provider="openai") == 1
    assert sample(registry, "routing_duration_seconds_count", provider="openai") == 1
    assert (
        sample(registry, "reported_tokens_total", provider="openai", kind="prompt") == 5
    )
    assert (
        sample(registry, "reported_tokens_total", provider="openai", kind="completion")
        == 3
    )
    scrape = await client.get("/metrics")
    for secret in [
        key,
        PAYLOAD["messages"][0]["content"],
        response.headers["x-request-id"],
        response.headers["x-tenant-id"],
    ]:
        assert secret not in scrape.text


async def test_metrics_distinguish_circuit_skip_from_attempt(failover_env, registry):
    client, _, key, redis, _ = failover_env
    breaker = ProviderCircuitBreaker(redis, failure_threshold=1)
    await breaker.record_failure(await breaker.acquire_lease("gemini"))
    response = await client.post(
        "/v1/chat/completions", json=PAYLOAD, headers={"Authorization": f"Bearer {key}"}
    )
    assert response.status_code == 200
    assert sample(registry, "circuit_skips_total", provider="gemini") == 1
    assert (
        sample(
            registry,
            "provider_attempts_total",
            provider="gemini",
            outcome="retryable_error",
        )
        is None
    )
    assert (
        sample(
            registry,
            "routing_results_total",
            provider="openai",
            status="200",
            fallback="true",
        )
        == 1
    )


async def test_metrics_record_deadline_outcome(failover_env, registry, monkeypatch):
    client, _, key, _, providers = failover_env
    monkeypatch.setattr(providers.get("mock"), "latency_ms", 10_000)
    monkeypatch.setattr(
        app.state,
        "settings",
        app.state.settings.model_copy(update={"routing_timeout_seconds": 0.2}),
    )
    response = await client.post(
        "/v1/chat/completions",
        json=PAYLOAD,
        headers={"Authorization": f"Bearer {key}", "X-Provider-Override": "mock"},
    )
    assert response.status_code == 504
    assert (
        sample(
            registry,
            "routing_results_total",
            provider="mock",
            status="504",
            fallback="false",
        )
        == 1
    )
    assert (
        sample(
            registry,
            "provider_attempts_total",
            provider="mock",
            outcome="deadline_exceeded",
        )
        == 1
    )
    assert (
        sample(
            registry,
            "http_requests_total",
            method="POST",
            route="/v1/chat/completions",
            status="504",
        )
        == 1
    )
    assert (
        sample(registry, "reported_tokens_total", provider="mock", kind="prompt")
        is None
    )


async def test_http_metrics_include_guard_rejections_not_routing(
    gateway_client, registry
):
    client, _, key = gateway_client
    assert (await client.post("/v1/chat/completions", json=PAYLOAD)).status_code == 401
    for expected in [200, 200, 429]:
        response = await client.post(
            "/v1/chat/completions",
            json=PAYLOAD,
            headers={"Authorization": f"Bearer {key}", "X-Provider-Override": "mock"},
        )
        assert response.status_code == expected
    for status, count in [("401", 1), ("200", 2), ("429", 1)]:
        assert (
            sample(
                registry,
                "http_requests_total",
                method="POST",
                route="/v1/chat/completions",
                status=status,
            )
            == count
        )
    assert (
        sample(
            registry,
            "routing_results_total",
            provider="mock",
            status="200",
            fallback="false",
        )
        == 2
    )
