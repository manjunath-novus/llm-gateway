from abc import ABC, abstractmethod
from app.schemas.chat import ChatRequest, ChatResponse


class ProviderError(Exception):
    def __init__(self, provider: str, status_code: int, message: str) -> None:
        self.provider = provider
        self.status_code = status_code
        self.message = message
        super().__init__(f"[{provider}] HTTP {status_code}: {message}")


class BaseProvider(ABC):
    name: str

    @abstractmethod
    async def complete(self, request: ChatRequest, request_id: str) -> ChatResponse:
        ...