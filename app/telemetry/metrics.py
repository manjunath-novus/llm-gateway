"""Opt-in, process-local Prometheus instrumentation with bounded labels."""

import asyncio
import time

from fastapi import FastAPI, HTTPException, Request, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.services.gateway_router import AllProvidersFailedError, GatewayRouteResult

_PROVIDERS = frozenset({"mock", "openai", "gemini", "anthropic", "ollama"})
_OUTCOMES = frozenset(
    {"success", "retryable_error", "non_retryable_error", "deadline_exceeded"}
)
_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 90, 120)


def _provider(name: str) -> str:
    return name if name in _PROVIDERS else "other"


def _status(code: int) -> str:
    return str(code) if 100 <= code <= 599 else "other"


class GatewayMetrics:
    """Each application instance owns its registry; no global collectors."""

    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        self.http_requests = Counter(
            "llm_gateway_http_requests_total",
            "HTTP requests by route template, method and status (cancelled before response if applicable).",
            ("method", "route", "status"),
            registry=self.registry,
        )
        self.http_duration = Histogram(
            "llm_gateway_http_request_duration_seconds",
            "HTTP request processing duration.",
            ("method", "route"),
            buckets=_BUCKETS,
            registry=self.registry,
        )
        self.in_flight = Gauge(
            "llm_gateway_http_requests_in_flight",
            "HTTP requests currently in flight in this process.",
            registry=self.registry,
        )
        self.routing_results = Counter(
            "llm_gateway_routing_results_total",
            "Completed routing results by final provider, routing status and fallback use.",
            ("provider", "status", "fallback"),
            registry=self.registry,
        )
        self.routing_duration = Histogram(
            "llm_gateway_routing_duration_seconds",
            "Completed routing duration, including retry backoff and circuit checks.",
            ("provider",),
            buckets=_BUCKETS,
            registry=self.registry,
        )
        self.provider_attempts = Counter(
            "llm_gateway_provider_attempts_total",
            "Recorded upstream attempts by provider and outcome.",
            ("provider", "outcome"),
            registry=self.registry,
        )
        self.provider_retries = Counter(
            "llm_gateway_provider_retries_total",
            "Recorded upstream attempts after the first attempt to the same provider.",
            ("provider",),
            registry=self.registry,
        )
        self.circuit_skips = Counter(
            "llm_gateway_circuit_skips_total",
            "Recorded dispatches denied by circuit admission.",
            ("provider",),
            registry=self.registry,
        )
        self.tokens = Counter(
            "llm_gateway_reported_tokens_total",
            "Provider-reported prompt and completion tokens from successful routing results (not billing).",
            ("provider", "kind"),
            registry=self.registry,
        )

    def observe_routing(
        self, result: GatewayRouteResult | AllProvidersFailedError
    ) -> None:
        success = isinstance(result, GatewayRouteResult)
        provider = _provider(result.provider if success else result.last_provider)
        status = "200" if success else _status(result.status_code)
        self.routing_results.labels(
            provider, status, str(result.fallback_used).lower()
        ).inc()
        self.routing_duration.labels(provider).observe(max(0, result.latency_ms) / 1000)
        for attempt in result.attempt_records:
            name = _provider(attempt.provider)
            if attempt.outcome == "circuit_open":
                self.circuit_skips.labels(name).inc()
            elif attempt.attempt > 0:
                outcome = attempt.outcome if attempt.outcome in _OUTCOMES else "other"
                self.provider_attempts.labels(name, outcome).inc()
                if attempt.attempt > 1:
                    self.provider_retries.labels(name).inc()
        if success:
            usage = result.response.usage
            for kind, count in (
                ("prompt", usage.prompt_tokens),
                ("completion", usage.completion_tokens),
            ):
                # Prometheus samples are floating point; malformed negative or huge
                # provider counts must not turn a successful request into an error.
                if 0 <= count <= 2**53:
                    self.tokens.labels(provider, kind).inc(count)


class MetricsMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope.get("path", "").removeprefix(scope.get("root_path", ""))
        metrics: GatewayMetrics | None = getattr(
            scope["app"].state, "gateway_metrics", None
        )
        if metrics is None or path == "/metrics":
            await self.app(scope, receive, send)
            return

        started = time.perf_counter()
        status: str | None = None

        async def observed_send(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = _status(message["status"])
            await send(message)

        metrics.in_flight.inc()
        try:
            await self.app(scope, receive, observed_send)
        except asyncio.CancelledError:
            if status is None:
                status = "cancelled"
            raise
        finally:
            metrics.in_flight.dec()
            method = scope["method"] if scope["method"] in _METHODS else "OTHER"
            # FastAPI populates route after matching. Never use raw paths or query strings.
            route = getattr(scope.get("route"), "path", "unmatched") or "unmatched"
            metrics.http_requests.labels(method, route, status or "500").inc()
            metrics.http_duration.labels(method, route).observe(
                time.perf_counter() - started
            )


def install_metrics(app: FastAPI, *, enabled: bool) -> None:
    app.state.gateway_metrics = GatewayMetrics() if enabled else None
    app.add_middleware(MetricsMiddleware)

    @app.get("/metrics", include_in_schema=False)
    async def metrics_endpoint(request: Request) -> Response:
        metrics: GatewayMetrics | None = getattr(
            request.app.state, "gateway_metrics", None
        )
        if metrics is None:
            raise HTTPException(status_code=404, detail="Not Found")
        return Response(
            content=generate_latest(metrics.registry),
            headers={"Content-Type": CONTENT_TYPE_LATEST, "Cache-Control": "no-store"},
        )
