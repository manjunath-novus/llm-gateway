from typing import Any

import httpx

from app.core.config import Settings
from app.providers.base import BaseProvider
from app.providers.http_utils import (
    build_chat_response,
    normalize_errors,
    post_json,
)
from app.schemas.chat import ChatRequest, ChatResponse


class OllamaProvider(BaseProvider):
    name = "ollama"

    def __init__(
        self,
        client: httpx.AsyncClient,
        settings: Settings,
    ) -> None:
        self.client = client
        self.settings = settings

    @normalize_errors("ollama")
    async def complete(
        self,
        request: ChatRequest,
        request_id: str,
    ) -> ChatResponse:
        url = f"{self.settings.ollama_base_url.rstrip('/')}/api/chat"

        options: dict[str, Any] = {}

        if request.temperature is not None:
            options["temperature"] = request.temperature

        if request.max_tokens is not None:
            options["num_predict"] = request.max_tokens

        payload: dict[str, Any] = {
            "model": self.settings.ollama_model,
            "messages": [
                {
                    "role": message.role,
                    "content": message.content,
                }
                for message in request.messages
            ],
            "stream": False,
        }

        if options:
            payload["options"] = options

        data = await post_json(
            client=self.client,
            provider=self.name,
            url=url,
            payload=payload,
        )

        content = data["message"]["content"]

        prompt_tokens = data["prompt_eval_count"]
        completion_tokens = data["eval_count"]

        upstream_reason = data.get("done_reason", "stop")

        finish_reason = {
            "stop": "stop",
            "length": "length",
        }.get(upstream_reason, "stop")

        return build_chat_response(
            request=request,
            request_id=request_id,
            provider=self.name,
            content=content,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            finish_reason=finish_reason,
        )
