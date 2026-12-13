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


class GeminiProvider(BaseProvider):
    name = "gemini"

    def __init__(
        self,
        client: httpx.AsyncClient,
        settings: Settings,
    ) -> None:
        self.client = client
        self.settings = settings

    @normalize_errors("gemini")
    async def complete(
        self,
        request: ChatRequest,
        request_id: str,
    ) -> ChatResponse:
        api_key = require_api_key(
            self.name,
            self.settings.gemini_api_key,
        )

        model = self.settings.gemini_model.removeprefix("models/")

        url = (
            f"{self.settings.gemini_base_url.rstrip('/')}"
            f"/v1beta/models/{model}:generateContent"
        )

        headers = {
            "x-goog-api-key": api_key,
            "Content-Type": "application/json",
        }

        system_prompt, conversation = split_system_messages(
            request,
            self.name,
        )

        contents: list[dict[str, Any]] = []

        for message in conversation:
            role = "model" if message["role"] == "assistant" else "user"

            part = {"text": message["content"]}

            if contents and contents[-1]["role"] == role:
                contents[-1]["parts"].append(part)
            else:
                contents.append(
                    {
                        "role": role,
                        "parts": [part],
                    }
                )

        generation_config: dict[str, Any] = {
            "candidateCount": 1,
        }

        if request.temperature is not None:
            generation_config["temperature"] = request.temperature

        if request.max_tokens is not None:
            generation_config["maxOutputTokens"] = request.max_tokens

        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": generation_config,
        }

        if system_prompt:
            payload["systemInstruction"] = {"parts": [{"text": system_prompt}]}

        data = await post_json(
            client=self.client,
            provider=self.name,
            url=url,
            payload=payload,
            headers=headers,
        )

        candidates = data.get("candidates", [])

        if not candidates:
            feedback = data.get("promptFeedback", {})

            if feedback.get("blockReason"):
                raise ProviderError(
                    self.name,
                    400,
                    "Gemini blocked the supplied prompt",
                )

            raise ProviderError(
                self.name,
                502,
                "Gemini returned no completion candidates",
            )

        candidate = candidates[0]
        parts = candidate.get("content", {}).get("parts", [])

        content = "".join(
            part.get("text", "") for part in parts if not part.get("thought", False)
        )

        usage = data["usageMetadata"]
        prompt_tokens = usage["promptTokenCount"]
        completion_tokens = usage.get("candidatesTokenCount", 0) + usage.get(
            "thoughtsTokenCount", 0
        )
        total_tokens = usage.get(
            "totalTokenCount",
            prompt_tokens + completion_tokens,
        )

        upstream_reason = candidate.get("finishReason", "STOP")

        finish_reason = {
            "STOP": "stop",
            "MAX_TOKENS": "length",
            "SAFETY": "content_filter",
            "RECITATION": "content_filter",
            "BLOCKLIST": "content_filter",
            "PROHIBITED_CONTENT": "content_filter",
            "SPII": "content_filter",
        }.get(upstream_reason, "stop")

        return build_chat_response(
            request=request,
            request_id=request_id,
            provider=self.name,
            content=content,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
            finish_reason=finish_reason,
        )
