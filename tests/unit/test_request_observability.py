import asyncio
import json
import logging
from uuid import UUID

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from pydantic import ValidationError

from app.core.config import Settings
from app.telemetry.tracing import (
    build_trace_provider,
    install_observability,
    tracing_lifespan,
)

TRACE_ID = "ab" * 16
PARENT_ID = "cd" * 8


class EventCapture(logging.Handler):
    def __init__(self):
        super().__init__()
        self.events = []

    def emit(self, record):
        self.events.append(json.loads(record.getMessage()))


@pytest.fixture
def events():
    logger = logging.getLogger("llm_gateway.events")
    handler = EventCapture()
    logger.addHandler(handler)
    try:
        yield handler.events
    finally:
        logger.removeHandler(handler)


@pytest.fixture
def traced_app():
    app = FastAPI()

    @app.get("/items/{item_id}")
    async def item(item_id: str):
        return {"item": item_id}

    @app.get("/failure")
    async def fail():
        raise RuntimeError("private exception details")

    install_observability(app)
    exporter = InMemorySpanExporter()
    provider = build_trace_provider(
        Settings(_env_file=None, tracing_enabled=True), exporter=exporter
    )
    app.state.gateway_tracer = provider.get_tracer("test")
    try:
        yield app, exporter, provider
    finally:
        provider.shutdown()


@pytest.mark.parametrize("value", [-0.1, 1.1, float("nan"), float("inf")])
def test_trace_sample_ratio_validated(value):
    with pytest.raises(ValidationError):
        Settings(_env_file=None, tracing_sample_ratio=value)


async def test_inbound_traceparent_and_safe_request_event(traced_app, events):
    app, exporter, provider = traced_app
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get(
            "/items/private-item?token=private-query",
            headers={
                "traceparent": f"00-{TRACE_ID}-{PARENT_ID}-01",
                "authorization": "Bearer private-api-key",
                "x-request-id": "client-supplied-id",
                "baggage": "secret=private-baggage",
            },
        )
        assert response.status_code == 200
        rid = response.headers["x-request-id"]
        assert rid.startswith("req_")
        UUID(rid.removeprefix("req_"))
        assert rid != "client-supplied-id"

    assert provider.force_flush()
    spans = exporter.get_finished_spans()
    assert len(spans) == 1
    span = spans[0]
    assert span.kind == SpanKind.SERVER
    assert span.name == "GET /items/{item_id}"
    assert span.context.trace_id == int(TRACE_ID, 16)
    assert span.parent.span_id == int(PARENT_ID, 16)
    assert span.attributes["gateway.request_id"] == rid
    event = events[-1]
    assert event["event"] == "http_request"
    assert event["request_id"] == rid and event["trace_id"] == TRACE_ID
    assert event["span_id"] == f"{span.context.span_id:016x}"
    assert event["route"] == "/items/{item_id}" and event["status_code"] == 200
    assert event["duration_ms"] >= 0
    for secret in [
        "private-item",
        "private-query",
        "private-api-key",
        "client-supplied-id",
        "private-baggage",
    ]:
        assert secret not in span.to_json()
        assert secret not in json.dumps(events)


async def test_unexpected_500_keeps_id_without_exporting_exception_details(
    traced_app, events
):
    app, exporter, provider = traced_app
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        response = await client.get("/failure")
    assert response.status_code == 500
    assert response.text == "Internal Server Error"
    assert provider.force_flush()
    (span,) = exporter.get_finished_spans()
    assert span.status.status_code == StatusCode.ERROR
    assert span.attributes["http.response.status_code"] == 500
    assert span.attributes["gateway.request_id"] == response.headers["x-request-id"]
    assert events[-1]["status_code"] == 500 and events[-1]["outcome"] == "error"
    assert "private exception details" not in span.to_json()
    assert "private exception details" not in json.dumps(events)
    assert not span.events


async def test_concurrent_requests_have_separate_ids_and_trace_contexts(
    traced_app, events
):
    app, exporter, provider = traced_app
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        responses = await asyncio.gather(
            *[
                client.get(
                    f"/items/{i}",
                    headers={"traceparent": f"00-{i:032x}-{PARENT_ID}-01"},
                )
                for i in range(1, 11)
            ]
        )
        bad = await client.get(
            "/unknown/private-path", headers={"traceparent": "invalid"}
        )
    assert provider.force_flush()
    spans = exporter.get_finished_spans()
    assert len(spans) == 11
    by_id = {span.attributes["gateway.request_id"]: span for span in spans}
    assert len(by_id) == 11
    for i, response in enumerate(responses, 1):
        assert by_id[response.headers["x-request-id"]].context.trace_id == i
    assert by_id[bad.headers["x-request-id"]].parent is None
    assert by_id[bad.headers["x-request-id"]].name == "GET unmatched"
    assert "private-path" not in json.dumps(events)


async def test_tracing_disabled_retains_request_correlation_and_ignores_scrapes(
    events, monkeypatch
):
    app = FastAPI()
    install_observability(app)

    @app.get("/ok")
    async def ok():
        return {"status": "ok"}

    def unexpected_exporter(*args, **kwargs):
        raise AssertionError("disabled tracing must not construct an exporter")

    monkeypatch.setattr(
        "app.telemetry.tracing.build_trace_provider", unexpected_exporter
    )
    async with tracing_lifespan(app, Settings(_env_file=None, tracing_enabled=False)):
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test"
        ) as client:
            response = await client.get("/ok")
            await client.get("/metrics")
        assert app.state.gateway_tracer is None
    assert len(events) == 1
    assert events[0]["request_id"] == response.headers["x-request-id"]
    assert "trace_id" not in events[0]


async def test_batch_exporter_is_flushed_during_lifespan_shutdown(monkeypatch):
    class RecordingExporter(InMemorySpanExporter):
        def shutdown(self):
            self.before_shutdown = self.get_finished_spans()
            super().shutdown()

    app = FastAPI()
    install_observability(app)
    exporter = RecordingExporter()
    settings = Settings(_env_file=None, tracing_enabled=True)
    provider = build_trace_provider(settings, exporter=exporter)
    monkeypatch.setattr(
        "app.telemetry.tracing.build_trace_provider", lambda _: provider
    )

    @app.get("/ok")
    async def ok():
        return {"status": "ok"}

    async with (
        tracing_lifespan(app, settings),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client,
    ):
        response = await client.get("/ok")
    assert response.status_code == 200
    assert app.state.gateway_tracer is None
    assert len(exporter.before_shutdown) == 1


async def test_otlp_http_export_to_local_receiver_on_shutdown(monkeypatch):
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import (
        ExportTraceServiceRequest,
    )

    received = asyncio.Queue()

    async def collector(reader, writer):
        try:
            request_line = (await reader.readline()).decode("ascii").strip()
            headers = {}
            while line := await reader.readline():
                if line == b"\r\n":
                    break
                key, value = line.decode("latin-1").split(":", 1)
                headers[key.lower()] = value.strip()
            body = await reader.readexactly(int(headers["content-length"]))
            payload = ExportTraceServiceRequest.FromString(body)
            await received.put((request_line, headers["content-type"], payload))
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    # Never route a loopback-only test through a configured external proxy.
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_TRACES_COMPRESSION", "none")
    server = await asyncio.start_server(collector, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    app = FastAPI()
    install_observability(app)

    @app.get("/ok")
    async def ok():
        return {"status": "ok"}

    settings = Settings(
        _env_file=None,
        tracing_enabled=True,
        tracing_exporter="otlp",
        tracing_otlp_endpoint=f"http://127.0.0.1:{port}/v1/traces",
    )
    async with server:
        async with (
            tracing_lifespan(app, settings),
            AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            assert (await client.get("/ok")).status_code == 200
        request_line, content_type, payload = await asyncio.wait_for(
            received.get(), timeout=3
        )
        assert request_line.startswith("POST /v1/traces ")
        assert content_type == "application/x-protobuf"
        spans = [
            span
            for resource in payload.resource_spans
            for scope in resource.scope_spans
            for span in scope.spans
        ]
        assert [span.name for span in spans] == ["GET /ok"]
