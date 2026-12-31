import asyncio

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.telemetry.metrics import install_metrics


def make_app(enabled=True):
    app = FastAPI()

    @app.get("/items/{item_id}")
    async def read_item(item_id: str):
        return {"item": item_id}

    @app.get("/failure")
    async def fail():
        raise RuntimeError("server failure")

    install_metrics(app, enabled=enabled)
    return app


async def test_metrics_opt_in_and_registry_isolation():
    disabled = make_app(enabled=False)
    first, second = make_app(), make_app()
    async with AsyncClient(
        transport=ASGITransport(app=disabled), base_url="http://test"
    ) as client:
        assert (await client.get("/metrics")).status_code == 404
        assert disabled.state.gateway_metrics is None
    async with AsyncClient(
        transport=ASGITransport(app=first), base_url="http://test"
    ) as client:
        await client.get("/items/one")
        response = await client.get("/metrics")
        assert response.status_code == 200
        assert "text/plain" in response.headers["content-type"]
    registry = second.state.gateway_metrics.registry
    assert (
        registry.get_sample_value(
            "llm_gateway_http_requests_total",
            {"method": "GET", "route": "/items/{item_id}", "status": "200"},
        )
        is None
    )


async def test_http_labels_use_templates_and_scrapes_are_excluded():
    app = make_app()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        await client.get(
            "/items/private-item?key=private-query",
            headers={"Authorization": "Bearer private-key"},
        )
        await client.get("/missing/private-path")
        await client.request("CUSTOM", "/items/one")
        response = await client.get("/metrics")
        await client.get("/metrics")
        for secret in [
            "private-item",
            "private-query",
            "private-path",
            "private-key",
            "CUSTOM",
        ]:
            assert secret not in response.text
        registry = app.state.gateway_metrics.registry
        assert (
            registry.get_sample_value(
                "llm_gateway_http_requests_total",
                {"method": "GET", "route": "/items/{item_id}", "status": "200"},
            )
            == 1
        )
        assert (
            registry.get_sample_value(
                "llm_gateway_http_requests_total",
                {"method": "GET", "route": "unmatched", "status": "404"},
            )
            == 1
        )
        assert (
            registry.get_sample_value(
                "llm_gateway_http_requests_total",
                {"method": "OTHER", "route": "/items/{item_id}", "status": "405"},
            )
            == 1
        )
        assert (
            registry.get_sample_value(
                "llm_gateway_http_requests_total",
                {"method": "GET", "route": "/metrics", "status": "200"},
            )
            is None
        )
        assert (
            registry.get_sample_value(
                "llm_gateway_http_request_duration_seconds_count",
                {"method": "GET", "route": "/items/{item_id}"},
            )
            == 1
        )
        assert registry.get_sample_value("llm_gateway_http_requests_in_flight") == 0


async def test_http_500_counted_and_inflight_released():
    app = make_app()
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        assert (await client.get("/failure")).status_code == 500
    registry = app.state.gateway_metrics.registry
    assert (
        registry.get_sample_value(
            "llm_gateway_http_requests_total",
            {"method": "GET", "route": "/failure", "status": "500"},
        )
        == 1
    )
    assert registry.get_sample_value("llm_gateway_http_requests_in_flight") == 0


async def test_inflight_tracks_concurrency_and_cancellation():
    app = FastAPI()
    started = asyncio.Event()
    release = asyncio.Event()

    @app.get("/slow")
    async def slow():
        started.set()
        await release.wait()
        return {"done": True}

    install_metrics(app, enabled=True)
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        task = asyncio.create_task(client.get("/slow"))
        await asyncio.wait_for(started.wait(), timeout=2)
        registry = app.state.gateway_metrics.registry
        assert registry.get_sample_value("llm_gateway_http_requests_in_flight") == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert registry.get_sample_value("llm_gateway_http_requests_in_flight") == 0
        assert (
            registry.get_sample_value(
                "llm_gateway_http_requests_total",
                {"method": "GET", "route": "/slow", "status": "cancelled"},
            )
            == 1
        )
