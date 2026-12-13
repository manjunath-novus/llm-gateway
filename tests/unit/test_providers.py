import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
import pytest_asyncio
import respx

from app.core.config import Settings
from app.providers.anthropic import AnthropicProvider
from app.providers.base import BaseProvider, ProviderError
from app.providers.gemini import GeminiProvider
from app.providers.ollama import OllamaProvider
from app.providers.openai import OpenAIProvider
from app.schemas.chat import ChatRequest

PROVIDER_CLASSES: dict[str, type[BaseProvider]] = {
    "openai": OpenAIProvider,
    "gemini": GeminiProvider,
    "anthropic": AnthropicProvider,
    "ollama": OllamaProvider,
}

PROVIDER_URLS = {
    "openai": "https://api.openai.com/v1/chat/completions",
    "gemini": (
        "https://generativelanguage.googleapis.com"
        "/v1beta/models/gemini-2.5-flash:generateContent"
    ),
    "anthropic": "https://api.anthropic.com/v1/messages",
    "ollama": "http://localhost:11434/api/chat",
}

SUCCESS_RESPONSES: dict[str, dict[str, Any]] = {
    "openai": {
        "id": "chatcmpl-test",
        "object": "chat.completion",
        "created": 1700000000,
        "model": "gpt-4o-mini",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "Hello from the provider!",
                },
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
        },
    },
    "gemini": {
        "candidates": [
            {
                "content": {
                    "role": "model",
                    "parts": [{"text": "Hello from the provider!"}],
                },
                "finishReason": "STOP",
                "index": 0,
            }
        ],
        "usageMetadata": {
            "promptTokenCount": 10,
            "candidatesTokenCount": 5,
            "totalTokenCount": 15,
        },
    },
    "anthropic": {
        "id": "msg_test",
        "type": "message",
        "role": "assistant",
        "model": "claude-sonnet-4-6",
        "content": [
            {
                "type": "text",
                "text": "Hello from the provider!",
            }
        ],
        "stop_reason": "end_turn",
        "stop_sequence": None,
        "usage": {
            "input_tokens": 10,
            "output_tokens": 5,
        },
    },
    "ollama": {
        "model": "llama3.2:3b",
        "created_at": "2026-01-01T00:00:00Z",
        "message": {
            "role": "assistant",
            "content": "Hello from the provider!",
        },
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 10,
        "eval_count": 5,
    },
}


@pytest.fixture
def settings() -> Settings:
    return Settings(
        _env_file=None,
        environment="test",
        default_provider="mock",
        openai_api_key="test-openai-key",
        openai_base_url="https://api.openai.com",
        openai_model="gpt-4o-mini",
        gemini_api_key="test-gemini-key",
        gemini_base_url="https://generativelanguage.googleapis.com",
        gemini_model="gemini-2.5-flash",
        anthropic_api_key="test-anthropic-key",
        anthropic_base_url="https://api.anthropic.com",
        anthropic_model="claude-sonnet-4-6",
        anthropic_version="2023-06-01",
        ollama_base_url="http://localhost:11434",
        ollama_model="llama3.2:3b",
    )


@pytest_asyncio.fixture
async def client() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(5.0),
    ) as http_client:
        yield http_client


@pytest.fixture
def chat_request() -> ChatRequest:
    return ChatRequest(
        model="gateway-fast",
        messages=[
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "Hello!"},
            {"role": "assistant", "content": "Hi there!"},
            {"role": "user", "content": "How are you?"},
        ],
        temperature=0.5,
        max_tokens=100,
    )


def make_provider(
    provider_name: str,
    client: httpx.AsyncClient,
    settings: Settings,
) -> BaseProvider:
    provider_class = PROVIDER_CLASSES[provider_name]
    return provider_class(client=client, settings=settings)


def assert_request_translation(
    provider_name: str,
    upstream_request: httpx.Request,
) -> None:
    payload = json.loads(upstream_request.content)

    if provider_name == "openai":
        assert upstream_request.headers["Authorization"] == "Bearer test-openai-key"
        assert payload["model"] == "gpt-4o-mini"
        assert payload["stream"] is False
        assert payload["max_completion_tokens"] == 100
        assert payload["temperature"] == 0.5
        assert payload["messages"][0] == {
            "role": "system",
            "content": "You are a helpful assistant.",
        }

    elif provider_name == "gemini":
        assert upstream_request.headers["x-goog-api-key"] == "test-gemini-key"
        assert payload["systemInstruction"] == {
            "parts": [{"text": "You are a helpful assistant."}]
        }
        assert payload["contents"][0] == {
            "role": "user",
            "parts": [{"text": "Hello!"}],
        }
        assert payload["contents"][1] == {
            "role": "model",
            "parts": [{"text": "Hi there!"}],
        }
        assert payload["generationConfig"]["maxOutputTokens"] == 100
        assert payload["generationConfig"]["temperature"] == 0.5

    elif provider_name == "anthropic":
        assert upstream_request.headers["x-api-key"] == "test-anthropic-key"
        assert upstream_request.headers["anthropic-version"] == "2023-06-01"
        assert payload["model"] == "claude-sonnet-4-6"
        assert payload["stream"] is False
        assert payload["max_tokens"] == 100
        assert payload["temperature"] == 0.5
        assert payload["system"] == "You are a helpful assistant."
        assert all(m["role"] != "system" for m in payload["messages"])
        assert payload["messages"][0] == {
            "role": "user",
            "content": "Hello!",
        }

    elif provider_name == "ollama":
        assert payload["model"] == "llama3.2:3b"
        assert payload["stream"] is False
        assert payload["options"]["temperature"] == 0.5
        assert payload["options"]["num_predict"] == 100
        assert payload["messages"][0]["role"] == "system"
        assert "Authorization" not in upstream_request.headers


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_name", list(PROVIDER_CLASSES))
async def test_provider_success(
    provider_name: str,
    client: httpx.AsyncClient,
    settings: Settings,
    chat_request: ChatRequest,
) -> None:
    provider = make_provider(provider_name, client, settings)

    with respx.mock(assert_all_called=True, assert_all_mocked=True) as mock:
        route = mock.post(PROVIDER_URLS[provider_name]).mock(
            return_value=httpx.Response(
                status_code=200,
                json=SUCCESS_RESPONSES[provider_name],
            )
        )

        result = await provider.complete(
            request=chat_request,
            request_id="req_test_123",
        )

        assert result.id == "req_test_123"
        assert result.object == "chat.completion"
        assert result.model == "gateway-fast"
        assert result.provider == provider_name
        assert len(result.choices) == 1
        assert result.choices[0].index == 0
        assert result.choices[0].message.role == "assistant"
        assert result.choices[0].message.content == "Hello from the provider!"
        assert result.choices[0].finish_reason == "stop"
        assert result.usage.prompt_tokens == 10
        assert result.usage.completion_tokens == 5
        assert result.usage.total_tokens == 15
        assert "provider" not in result.model_dump()
        assert route.called
        assert route.call_count == 1
        assert_request_translation(provider_name, route.calls.last.request)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_name", list(PROVIDER_CLASSES))
@pytest.mark.parametrize("status_code", [429, 503])
async def test_provider_http_errors(
    provider_name: str,
    status_code: int,
    client: httpx.AsyncClient,
    settings: Settings,
    chat_request: ChatRequest,
) -> None:
    provider = make_provider(provider_name, client, settings)

    with respx.mock(assert_all_called=True, assert_all_mocked=True) as mock:
        route = mock.post(PROVIDER_URLS[provider_name]).mock(
            return_value=httpx.Response(
                status_code=status_code,
                json={"error": {"message": "Simulated upstream failure"}},
            )
        )

        with pytest.raises(ProviderError) as error:
            await provider.complete(
                request=chat_request,
                request_id="req_http_error",
            )

        assert error.value.provider == provider_name
        assert error.value.status_code == status_code
        assert route.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_name", list(PROVIDER_CLASSES))
async def test_provider_timeout(
    provider_name: str,
    client: httpx.AsyncClient,
    settings: Settings,
    chat_request: ChatRequest,
) -> None:
    provider = make_provider(provider_name, client, settings)

    with respx.mock(assert_all_called=True, assert_all_mocked=True) as mock:
        route = mock.post(PROVIDER_URLS[provider_name]).mock(
            side_effect=httpx.ReadTimeout("Simulated upstream timeout")
        )

        with pytest.raises(ProviderError) as error:
            await provider.complete(
                request=chat_request,
                request_id="req_timeout",
            )

        assert error.value.provider == provider_name
        assert error.value.status_code == 504
        assert route.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_name", list(PROVIDER_CLASSES))
async def test_provider_connection_failure(
    provider_name: str,
    client: httpx.AsyncClient,
    settings: Settings,
    chat_request: ChatRequest,
) -> None:
    provider = make_provider(provider_name, client, settings)

    with respx.mock(assert_all_called=True, assert_all_mocked=True) as mock:
        route = mock.post(PROVIDER_URLS[provider_name]).mock(
            side_effect=httpx.ConnectError("Simulated connection failure")
        )

        with pytest.raises(ProviderError) as error:
            await provider.complete(
                request=chat_request,
                request_id="req_connection_error",
            )

        assert error.value.provider == provider_name
        assert error.value.status_code == 503
        assert route.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_name", list(PROVIDER_CLASSES))
async def test_provider_invalid_json(
    provider_name: str,
    client: httpx.AsyncClient,
    settings: Settings,
    chat_request: ChatRequest,
) -> None:
    provider = make_provider(provider_name, client, settings)

    with respx.mock(assert_all_called=True, assert_all_mocked=True) as mock:
        mock.post(PROVIDER_URLS[provider_name]).mock(
            return_value=httpx.Response(status_code=200, text="not-valid-json")
        )

        with pytest.raises(ProviderError) as error:
            await provider.complete(
                request=chat_request,
                request_id="req_invalid_json",
            )

        assert error.value.provider == provider_name
        assert error.value.status_code == 502


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_name", list(PROVIDER_CLASSES))
async def test_provider_malformed_response(
    provider_name: str,
    client: httpx.AsyncClient,
    settings: Settings,
    chat_request: ChatRequest,
) -> None:
    provider = make_provider(provider_name, client, settings)

    with respx.mock(assert_all_called=True, assert_all_mocked=True) as mock:
        mock.post(PROVIDER_URLS[provider_name]).mock(
            return_value=httpx.Response(status_code=200, json={})
        )

        with pytest.raises(ProviderError) as error:
            await provider.complete(
                request=chat_request,
                request_id="req_malformed_response",
            )

        assert error.value.provider == provider_name
        assert error.value.status_code == 502


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_name", ["openai", "gemini", "anthropic"])
async def test_provider_missing_api_key(
    provider_name: str,
    client: httpx.AsyncClient,
    settings: Settings,
    chat_request: ChatRequest,
) -> None:
    settings_without_key = settings.model_copy(
        update={f"{provider_name}_api_key": None}
    )
    provider = make_provider(provider_name, client, settings_without_key)

    with respx.mock(assert_all_mocked=True) as mock:
        with pytest.raises(ProviderError) as error:
            await provider.complete(
                request=chat_request,
                request_id="req_missing_key",
            )

        assert error.value.provider == provider_name
        assert error.value.status_code == 503
        assert len(mock.calls) == 0
