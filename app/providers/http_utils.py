from collections.abc import Mapping
from functools import wraps
from typing import Any

import httpx
from pydantic import SecretStr

from app.providers.base import ProviderError
from app.schemas.chat import (
    ChatChoice,
    ChatRequest,
    ChatResponse,
    ChoiceMessage,
    UsageInfo,
)


def require_api_key(
    provider: str,
    api_key: SecretStr | None,
) -> str:
    if api_key is None or not api_key.get_secret_value().strip():
        raise ProviderError(
            provider,
            503,
            f"{provider} API key is not configured",
        )

    return api_key.get_secret_value()


async def post_json(
    client: httpx.AsyncClient,
    provider: str,
    url: str,
    payload: dict[str, Any],
    headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    try:
        response = await client.post(
            url,
            json=payload,
            headers=headers,
        )
        response.raise_for_status()

    except httpx.TimeoutException as exc:
        raise ProviderError(
            provider,
            504,
            "Upstream provider request timed out",
        ) from exc

    except httpx.HTTPStatusError as exc:
        status_code = exc.response.status_code
        raise ProviderError(
            provider,
            status_code,
            f"Upstream provider returned HTTP {status_code}",
        ) from exc

    except httpx.RequestError as exc:
        raise ProviderError(
            provider,
            503,
            "Unable to communicate with upstream provider",
        ) from exc

    try:
        data = response.json()
    except ValueError as exc:
        raise ProviderError(
            provider,
            502,
            "Upstream provider returned invalid JSON",
        ) from exc

    if not isinstance(data, dict):
        raise ProviderError(
            provider,
            502,
            "Upstream provider returned an unexpected response",
        )

    return data


def normalize_errors(provider: str):
    def decorator(func):
        @wraps(func)
        async def wrapper(*args, **kwargs):
            try:
                return await func(*args, **kwargs)
            except ProviderError:
                raise
            except (
                KeyError,
                IndexError,
                TypeError,
                ValueError,
                AttributeError,
            ) as exc:
                raise ProviderError(
                    provider,
                    502,
                    "Invalid upstream response structure",
                ) from exc

        return wrapper

    return decorator


def split_system_messages(
    request: ChatRequest,
    provider: str,
) -> tuple[str, list[dict[str, str]]]:
    system_messages: list[str] = []
    conversation: list[dict[str, str]] = []

    for message in request.messages:
        if message.role == "system":
            system_messages.append(message.content)
        elif message.role in ("user", "assistant"):
            conversation.append(
                {
                    "role": message.role,
                    "content": message.content,
                }
            )
        else:
            raise ProviderError(
                provider,
                400,
                "Unsupported message role",
            )

    if not conversation:
        raise ProviderError(
            provider,
            400,
            "At least one conversation message is required",
        )

    return "\n\n".join(system_messages), conversation


def build_chat_response(
    *,
    request: ChatRequest,
    request_id: str,
    provider: str,
    content: str,
    prompt_tokens: int,
    completion_tokens: int,
    finish_reason: str = "stop",
    total_tokens: int | None = None,
) -> ChatResponse:
    if total_tokens is None:
        total_tokens = prompt_tokens + completion_tokens

    return ChatResponse(
        id=request_id,
        object="chat.completion",
        model=request.model,
        choices=[
            ChatChoice(
                index=0,
                message=ChoiceMessage(
                    role="assistant",
                    content=content,
                ),
                finish_reason=finish_reason,
            )
        ],
        usage=UsageInfo(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=total_tokens,
        ),
        provider=provider,
    )
