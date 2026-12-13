from typing import Any

import httpx

from app.core.config import Settings
from app.providers.base import BaseProvider
from app.providers.http_utils import (
    build_chat_response,
    normalize_errors,
    post_json,
    require_api_key,
)
from app.schemas.chat import ChatRequest, ChatResponse


class OpenAIProvider(BaseProvider):
    name = "openai"

    def __init__(
        self,
        client: httpx.AsyncClient,
        settings: Settings,
    ) -> None:
        self.client = client
        self.settings = settings

    @normalize_errors("openai")
    async def complete(
        self,
        request: ChatRequest,
        request_id: str,
    ) -> ChatResponse:
        api_key = require_api_key(
            self.name,
            self.settings.openai_api_key,
        )

        url = f"{self.settings.openai_base_url.rstrip('/')}/v1/chat/completions"

        headers = {
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        }

        payload: dict[str, Any] = {
            "model": self.settings.openai_model,
            "messages": [
                {
                    "role": message.role,
                    "content": message.content,
                }
                for message in request.messages
            ],
            "stream": False,
            "n": 1,
        }

        if request.temperature is not None:
            payload["temperature"] = request.temperature

        if request.max_tokens is not None:
            payload["max_completion_tokens"] = request.max_tokens

        data = await post_json(
            client=self.client,
            provider=self.name,
            url=url,
            payload=payload,
            headers=headers,
        )

        choice = data["choices"][0]
        usage = data["usage"]

        return build_chat_response(
            request=request,
            request_id=request_id,
            provider=self.name,
            content=choice["message"]["content"] or "",
            prompt_tokens=usage["prompt_tokens"],
            completion_tokens=usage["completion_tokens"],
            total_tokens=usage["total_tokens"],
            finish_reason=choice.get("finish_reason") or "stop",
        )
