import uuid
from fastapi import APIRouter, HTTPException, Response
from app.core.config import settings
from app.providers.base import ProviderError
from app.providers.mock import MockProvider
from app.schemas.chat import ChatRequest, ChatResponse

router = APIRouter(prefix="/v1", tags=["chat"])

_mock_provider = MockProvider(
    latency_ms=settings.mock_latency_ms,
    fail_rate=settings.mock_fail_rate,
)


@router.post("/chat/completions", response_model=ChatResponse)
async def create_chat_completion(payload: ChatRequest, response: Response) -> ChatResponse:
    request_id = f"req_{uuid.uuid4().hex[:12]}"
    try:
        result = await _mock_provider.complete(payload, request_id=request_id)
    except ProviderError as exc:
        raise HTTPException(status_code=502, detail=exc.message) from exc

    response.headers["X-Request-ID"] = request_id
    response.headers["X-Gateway-Provider"] = result.provider or "mock"
    response.headers["X-Gateway-Fallback"] = "false"
    return result