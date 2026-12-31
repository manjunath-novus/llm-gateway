"""Application-owned OpenTelemetry tracing and privacy-conscious request events."""

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from datetime import UTC, datetime
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SpanExporter,
)
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import Span, SpanKind, StatusCode, Tracer
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from opentelemetry.util.types import Attributes
from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.core.config import Settings

_event_logger = logging.getLogger("llm_gateway.events")
_tracer: ContextVar[Tracer | None] = ContextVar("gateway_tracer", default=None)
_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})


def configure_event_logger() -> None:
    """Keep gateway JSON events separate from server and dependency log formats."""
    if not any(
        handler.get_name() == "gateway_json" for handler in _event_logger.handlers
    ):
        handler = logging.StreamHandler()
        handler.set_name("gateway_json")
        handler.setFormatter(logging.Formatter("%(message)s"))
        _event_logger.addHandler(handler)
    _event_logger.setLevel(logging.INFO)
    _event_logger.propagate = False


def log_event(event: str, **fields: object) -> None:
    # Call sites supply only explicitly selected operational fields.
    span_context = trace.get_current_span().get_span_context()
    entry = {
        "timestamp": datetime.now(UTC).isoformat(),
        "level": "INFO",
        "event": event,
        **fields,
    }
    if span_context.is_valid:
        entry["trace_id"] = f"{span_context.trace_id:032x}"
        entry["span_id"] = f"{span_context.span_id:016x}"
    _event_logger.info(json.dumps(entry, separators=(",", ":")))


def build_trace_provider(
    settings: Settings, *, exporter: SpanExporter | None = None
) -> TracerProvider:
    """Do not register a global SDK provider or instrument third-party traffic."""
    if exporter is None:
        if settings.tracing_exporter == "otlp":
            exporter = OTLPSpanExporter(
                endpoint=str(settings.tracing_otlp_endpoint), timeout=3
            )
        else:
            exporter = ConsoleSpanExporter()
    provider = TracerProvider(
        resource=Resource(
            {
                "service.name": "llm-gateway",
                "deployment.environment.name": settings.environment,
            }
        ),
        sampler=ParentBased(TraceIdRatioBased(settings.tracing_sample_ratio)),
        shutdown_on_exit=False,
    )
    provider.add_span_processor(
        BatchSpanProcessor(exporter, max_queue_size=2048, max_export_batch_size=256)
    )
    return provider


@asynccontextmanager
async def tracing_lifespan(app: FastAPI, settings: Settings) -> AsyncIterator[None]:
    provider = build_trace_provider(settings) if settings.tracing_enabled else None
    app.state.gateway_tracer = provider.get_tracer("llm_gateway") if provider else None
    try:
        yield
    finally:
        app.state.gateway_tracer = None
        if provider is not None:
            # Drain the batch exporter without blocking the asyncio event loop.
            await asyncio.to_thread(provider.shutdown)


@contextmanager
def operation_span(name: str, attributes: Attributes = None) -> Iterator[Span]:
    tracer = _tracer.get()
    if tracer is None:
        yield trace.INVALID_SPAN
        return
    with tracer.start_as_current_span(
        name,
        attributes=attributes,
        record_exception=False,
        set_status_on_exception=False,
    ) as span:
        try:
            yield span
        except asyncio.CancelledError:
            span.set_attribute("gateway.cancelled", True)
            raise
        except Exception:
            # Never export exception messages or stack frames from provider code.
            span.set_status(StatusCode.ERROR)
            raise


def new_request_id() -> str:
    return f"req_{uuid4().hex}"


class RequestObservabilityMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request_id = new_request_id()
        scope.setdefault("state", {})["request_id"] = request_id
        method = scope["method"] if scope["method"] in _METHODS else "OTHER"
        tracer: Tracer | None = getattr(scope["app"].state, "gateway_tracer", None)
        path = scope.get("path", "").removeprefix(scope.get("root_path", ""))
        # Trace and log traffic, not monitoring scrapes.
        observe = path != "/metrics"
        token = _tracer.set(tracer if observe else None)
        started = time.perf_counter()
        status: int | None = None
        outcome = "completed"

        async def observed_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                MutableHeaders(scope=message)["X-Request-ID"] = request_id
            await send(message)

        @contextmanager
        def server_span() -> Iterator[Span]:
            if tracer is None or not observe:
                yield trace.INVALID_SPAN
                return
            # Only W3C traceparent crosses the trust boundary. Do not import
            # arbitrary baggage, request headers, raw URLs or query strings.
            parents = [
                value.decode("latin-1")
                for key, value in scope.get("headers", [])
                if key.lower() == b"traceparent"
            ]
            carrier = {"traceparent": parents[0]} if len(parents) == 1 else {}
            parent = TraceContextTextMapPropagator().extract(carrier)
            with tracer.start_as_current_span(
                "http.request",
                context=parent,
                kind=SpanKind.SERVER,
                attributes={
                    "http.request.method": method,
                    "gateway.request_id": request_id,
                },
                record_exception=False,
                set_status_on_exception=False,
            ) as span:
                yield span

        try:
            with server_span() as span:
                try:
                    await self.app(scope, receive, observed_send)
                except asyncio.CancelledError:
                    outcome = "cancelled"
                    span.set_attribute("gateway.cancelled", True)
                    raise
                except Exception:
                    outcome = "error"
                    if status is None:
                        status = 500
                    span.set_status(StatusCode.ERROR)
                    raise
                finally:
                    route = (
                        getattr(scope.get("route"), "path", "unmatched") or "unmatched"
                    )
                    span.update_name(f"{method} {route}")
                    span.set_attribute("http.route", route)
                    if status is not None:
                        span.set_attribute("http.response.status_code", status)
                        if status >= 500:
                            span.set_status(StatusCode.ERROR)
                    if observe:
                        log_event(
                            "http_request",
                            request_id=request_id,
                            method=method,
                            route=route,
                            status_code=status,
                            duration_ms=round(
                                (time.perf_counter() - started) * 1000, 3
                            ),
                            outcome=outcome,
                        )
        finally:
            _tracer.reset(token)


def install_observability(app: FastAPI) -> None:
    configure_event_logger()
    app.add_middleware(RequestObservabilityMiddleware)

    @app.exception_handler(Exception)
    async def internal_error(request: Request, exc: Exception) -> PlainTextResponse:
        # Starlette generates unexpected 500s outside user middleware. Preserve
        # the correlation header there too, without exposing exception details.
        return PlainTextResponse(
            "Internal Server Error",
            status_code=500,
            headers={
                "X-Request-ID": getattr(request.state, "request_id", None)
                or new_request_id()
            },
        )
