from typing import Any

import httpx

from app.core.config import Settings
from app.providers.base import BaseProvider, ProviderError
from app.providers.http_utils import (
    build_chat_response,
    normalize_errors,
    post_json,
    require_api_key,
    split_system_messages,
)
from app.schemas.chat import ChatRequest, ChatResponse


class AnthropicProvider(BaseProvider):
    name = "anthropic"

    def __init__(
        self,
        client: httpx.AsyncClient,
        settings: Settings,
    ) -> None:
        self.client = client
        self.settings = settings

    @normalize_errors("anthropic")
    async def complete(
        self,
        request: ChatRequest,
        request_id: str,
    ) -> ChatResponse:
        api_key = require_api_key(
            self.name,
            self.settings.anthropic_api_key,
        )

        url = f"{self.settings.anthropic_base_url.rstrip('/')}/v1/messages"

        headers = {
            "x-api-key": api_key,
            "anthropic-version": self.settings.anthropic_version,
            "Content-Type": "application/json",
        }

        system_prompt, conversation = split_system_messages(
            request,
            self.name,
        )

        if request.temperature is not None and not 0 <= request.temperature <= 1:
            raise ProviderError(
                self.name,
                400,
                "Anthropic temperature must be between 0 and 1",
            )

        payload: dict[str, Any] = {
            "model": self.settings.anthropic_model,
            "messages": conversation,
            "max_tokens": (
                request.max_tokens if request.max_tokens is not None else 1024
            ),
            "stream": False,
        }

        if system_prompt:
            payload["system"] = system_prompt

        if request.temperature is not None:
            payload["temperature"] = request.temperature

        data = await post_json(
            client=self.client,
            provider=self.name,
            url=url,
            payload=payload,
            headers=headers,
        )

        content = "".join(
            block["text"] for block in data["content"] if block.get("type") == "text"
        )

        usage = data["usage"]

        prompt_tokens = (
            usage["input_tokens"]
            + (usage.get("cache_creation_input_tokens") or 0)
            + (usage.get("cache_read_input_tokens") or 0)
        )

        completion_tokens = usage["output_tokens"]

        upstream_reason = data.get("stop_reason")

        finish_reason = {
            "end_turn": "stop",
            "stop_sequence": "stop",
            "max_tokens": "length",
            "model_context_window_exceeded": "length",
            "tool_use": "tool_calls",
            "refusal": "content_filter",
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
