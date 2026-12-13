import asyncio
import random

from app.providers.base import BaseProvider, ProviderError
from app.schemas.chat import (
    ChatChoice,
    ChatRequest,
    ChatResponse,
    ChoiceMessage,
    UsageInfo,
)


class MockProvider(BaseProvider):
    name = "mock"

    def __init__(self, latency_ms: int = 20, fail_rate: float = 0.0) -> None:
        self.latency_ms = latency_ms
        self.fail_rate = fail_rate

    async def complete(self, request: ChatRequest, request_id: str) -> ChatResponse:
        if self.latency_ms > 0:
            await asyncio.sleep(self.latency_ms / 1000.0)

        if self.fail_rate > 0 and random.random() < self.fail_rate:
            raise ProviderError(self.name, 503, "Simulated upstream provider outage")

        last_user_msg = next(
            (m.content for m in reversed(request.messages) if m.role == "user"),
            request.messages[-1].content,
        )
        reply_text = f"[mock:{request.model}] Echo -> {last_user_msg}"

        prompt_tokens = max(1, sum(len(m.content.split()) for m in request.messages))
        completion_tokens = max(1, len(reply_text.split()))

        return ChatResponse(
            id=request_id,
            model=request.model,
            choices=[ChatChoice(message=ChoiceMessage(content=reply_text))],
            usage=UsageInfo(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
            ),
            provider=self.name,
        )
