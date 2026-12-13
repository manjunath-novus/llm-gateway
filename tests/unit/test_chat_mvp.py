import pytest
from httpx import ASGITransport, AsyncClient

from app.core.lifespan import lifespan
from app.main import app


@pytest.mark.asyncio
async def test_health_live() -> None:
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        res = await client.get("/health/live")
    assert res.status_code == 200
    assert res.json() == {"status": "ok", "service": "LLM Gateway"}


@pytest.mark.asyncio
async def test_chat_completions_mock() -> None:
    async with lifespan(app):
        transport = ASGITransport(app=app)
        payload = {
            "model": "gateway-fast",
            "messages": [{"role": "user", "content": "Explain database indexing"}],
        }
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            res = await client.post("/v1/chat/completions", json=payload)

    assert res.status_code == 200
    body = res.json()
    assert body["id"].startswith("req_")
    assert body["model"] == "gateway-fast"
    assert "Explain database indexing" in body["choices"][0]["message"]["content"]
    assert res.headers["X-Gateway-Provider"] == "mock"
    assert res.headers["X-Gateway-Fallback"] == "false"
