from app.providers.base import BaseProvider


class ProviderRegistry:
    def __init__(self) -> None:
        self._providers: dict[str, BaseProvider] = {}

    def register(
        self,
        name: str,
        provider: BaseProvider,
    ) -> None:
        normalized_name = name.strip().lower()

        if not normalized_name:
            raise ValueError("Provider name cannot be empty")

        if normalized_name in self._providers:
            raise ValueError(f"Provider '{normalized_name}' is already registered")

        self._providers[normalized_name] = provider

    def get(self, name: str) -> BaseProvider:
        normalized_name = name.strip().lower()

        if normalized_name not in self._providers:
            raise KeyError(f"Provider '{normalized_name}' is not registered")

        return self._providers[normalized_name]

    def contains(self, name: str) -> bool:
        return name.strip().lower() in self._providers

    def list_providers(self) -> list[str]:
        return sorted(self._providers.keys())

    def __len__(self) -> int:
        return len(self._providers)
