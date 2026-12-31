import json
import logging

import pytest
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from sqlalchemy import select

from app.core.config import Settings
from app.main import app
from app.models import UsageLog
from app.services.circuit_breaker import ProviderCircuitBreaker
from app.telemetry.tracing import build_trace_provider
from tests.integration.test_phase3_failover import failover_env as failover_env  # noqa: PLC0414
from tests.unit.test_request_observability import EventCapture


@pytest.fixture
def telemetry():
    exporter = InMemorySpanExporter()
    provider = build_trace_provider(
        Settings(_env_file=None, tracing_enabled=True), exporter=exporter
    )
    old = getattr(app.state, "gateway_tracer", None)
    app.state.gateway_tracer = provider.get_tracer("test")
    logger = logging.getLogger("llm_gateway.events")
    handler = EventCapture()
    logger.addHandler(handler)
    try:
        yield provider, exporter, handler.events
    finally:
        app.state.gateway_tracer = old
        logger.removeHandler(handler)
        provider.shutdown()


PAYLOAD = {
    "model": "gateway-fast",
    "messages": [{"role": "user", "content": "private test prompt"}],
}


async def test_trace_hierarchy_and_usage_id_on_retries_and_fallback(
    failover_env, telemetry
):
    client, sessions, key, _, registry = failover_env
    provider, exporter, events = telemetry
    registry.get("gemini").message = "private upstream error"
    response = await client.post(
        "/v1/chat/completions?secret=private-query",
        json=PAYLOAD,
        headers={
            "Authorization": f"Bearer {key}",
            "X-Request-ID": "untrusted-request-id",
        },
    )
    assert response.status_code == 200
    rid = response.headers["x-request-id"]
    assert rid == response.json()["id"]
    async with sessions() as session:
        usage = (await session.execute(select(UsageLog))).scalar_one()
        assert usage.request_id == rid
    assert provider.force_flush()
    spans = exporter.get_finished_spans()
    assert len(spans) == 6
    (server,) = [span for span in spans if span.kind == SpanKind.SERVER]
    (routing,) = [span for span in spans if span.name == "gateway.routing"]
    attempts = [span for span in spans if span.name == "gateway.provider.attempt"]
    assert server.name == "POST /v1/chat/completions"
    assert routing.parent.span_id == server.context.span_id
    assert routing.attributes["gateway.attempts"] == 4
    assert routing.attributes["gateway.fallback"] is True
    assert [s.attributes["gateway.provider"] for s in attempts] == [
        "gemini",
        "gemini",
        "openai",
        "openai",
    ]
    assert [s.attributes["gateway.attempt"] for s in attempts] == [1, 2, 1, 2]
    assert all(s.parent.span_id == routing.context.span_id for s in attempts)
    assert all(s.context.trace_id == server.context.trace_id for s in spans)
    assert [s.status.status_code for s in attempts[:3]] == [StatusCode.ERROR] * 3
    assert attempts[-1].attributes["gateway.attempt.outcome"] == "success"
    assert all(not s.events for s in spans)
    assert {event["event"] for event in events} == {"http_request", "routing_completed"}
    assert all(event["request_id"] == rid for event in events)
    assert all(
        event["trace_id"] == f"{server.context.trace_id:032x}" for event in events
    )
    output = json.dumps(events) + "".join(span.to_json() for span in spans)
    for secret in [
        key,
        "private test prompt",
        "private upstream error",
        "private-query",
        "untrusted-request-id",
        response.headers["x-tenant-id"],
    ]:
        assert secret not in output


async def test_auth_and_validation_errors_have_ids_but_no_provider_spans(
    failover_env, telemetry
):
    client, _, key, _, _ = failover_env
    provider, exporter, events = telemetry
    unauthorized = await client.post("/v1/chat/completions", json=PAYLOAD)
    invalid = await client.post(
        "/v1/chat/completions",
        json={"bad": "payload"},
        headers={"Authorization": f"Bearer {key}"},
    )
    assert unauthorized.status_code == 401
    assert invalid.status_code == 422
    assert unauthorized.headers["x-request-id"] != invalid.headers["x-request-id"]
    assert provider.force_flush()
    spans = exporter.get_finished_spans()
    assert len(spans) == 2
    assert all(span.kind == SpanKind.SERVER for span in spans)
    assert {event["status_code"] for event in events} == {401, 422}


async def test_circuit_skip_is_not_a_phantom_provider_span(failover_env, telemetry):
    client, _, key, redis, _ = failover_env
    provider, exporter, _ = telemetry
    breaker = ProviderCircuitBreaker(redis, failure_threshold=1)
    await breaker.record_failure(await breaker.acquire_lease("gemini"))
    response = await client.post(
        "/v1/chat/completions", json=PAYLOAD, headers={"Authorization": f"Bearer {key}"}
    )
    assert response.status_code == 200
    assert provider.force_flush()
    spans = exporter.get_finished_spans()
    (route,) = [span for span in spans if span.name == "gateway.routing"]
    assert route.attributes["gateway.circuit_skips"] == 1
    assert [
        s.attributes["gateway.provider"]
        for s in spans
        if s.name == "gateway.provider.attempt"
    ] == ["openai", "openai"]


async def test_deadline_marks_routing_error_and_attempt_cancellation(
    failover_env, telemetry, monkeypatch
):
    client, _, key, _, registry = failover_env
    provider, exporter, events = telemetry
    monkeypatch.setattr(registry.get("mock"), "latency_ms", 10_000)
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
    assert provider.force_flush()
    spans = exporter.get_finished_spans()
    assert len(spans) == 3
    (attempt,) = [span for span in spans if span.name == "gateway.provider.attempt"]
    (route,) = [span for span in spans if span.name == "gateway.routing"]
    assert attempt.attributes["gateway.cancelled"] is True
    assert route.status.status_code == StatusCode.ERROR
    assert route.attributes["gateway.status_code"] == 504
    assert all(event["status_code"] == 504 for event in events)
