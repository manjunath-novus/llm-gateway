from functools import lru_cache
from typing import Literal

from pydantic import AnyHttpUrl, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.core.deployment import validate_deployment

ProviderName = Literal[
    "mock",
    "openai",
    "gemini",
    "anthropic",
    "ollama",
]


class Settings(BaseSettings):
    # Application
    app_name: str = "LLM Gateway"
    environment: str = "development"
    default_provider: ProviderName = "mock"

    # OpenTelemetry tracing: no exporter runs unless explicitly enabled.
    tracing_enabled: bool = False
    tracing_exporter: Literal["console", "otlp"] = "console"
    tracing_sample_ratio: float = Field(default=1.0, ge=0, le=1, allow_inf_nan=False)
    tracing_otlp_endpoint: AnyHttpUrl = Field(
        default=AnyHttpUrl("http://127.0.0.1:4318/v1/traces"), repr=False
    )

    dedup_window_seconds: int = Field(default=120, ge=1, le=3600)

    # Mock provider
    mock_latency_ms: int = Field(default=100, ge=0)
    mock_fail_rate: float = Field(default=0.0, ge=0.0, le=1.0)

    # OpenAI
    openai_api_key: SecretStr | None = None
    openai_base_url: str = Field(default="https://api.openai.com", repr=False)
    openai_model: str = "gpt-4o-mini"

    # Google Gemini
    gemini_api_key: SecretStr | None = None
    gemini_base_url: str = Field(
        default="https://generativelanguage.googleapis.com", repr=False
    )
    gemini_model: str = "gemini-2.5-flash"

    # Anthropic
    anthropic_api_key: SecretStr | None = None
    anthropic_base_url: str = Field(default="https://api.anthropic.com", repr=False)
    anthropic_model: str = "claude-sonnet-4-6"
    anthropic_version: str = "2023-06-01"

    # Ollama
    ollama_enabled: bool = True
    ollama_base_url: str = Field(default="http://localhost:11434", repr=False)
    ollama_model: str = "llama3.2:3b"

    # Total routing deadline (all candidates and retry backoff)
    routing_timeout_seconds: float = Field(default=90.0, gt=0, allow_inf_nan=False)

    # HTTP timeout configuration
    request_timeout_seconds: float = Field(default=60.0, gt=0)
    connect_timeout_seconds: float = Field(default=5.0, gt=0)
    pool_timeout_seconds: float = Field(default=5.0, gt=0)

    # HTTP connection pool
    http_max_connections: int = Field(default=100, ge=1)
    http_max_keepalive_connections: int = Field(default=20, ge=0)
    http_keepalive_expiry_seconds: float = Field(default=30.0, gt=0)

    # Exact response reuse requires server and caller opt-in.
    response_cache_enabled: bool = False
    response_cache_ttl_seconds: int = Field(default=60, ge=1, le=3600)
    response_cache_namespace: str = Field(
        default="default", min_length=1, max_length=64
    )

    # Local development
    allow_provider_override: bool = True

    # Opt-in monitoring endpoint (serve only on trusted networks)
    metrics_enabled: bool = False

    # Phase 2: PostgreSQL & Redis
    database_url: str = Field(
        default="postgresql+asyncpg://gateway:gateway_dev_password@localhost:5432/llm_gateway",
        repr=False,
    )
    redis_url: str = Field(default="redis://localhost:6379/0", repr=False)

    # Phase 2: API Key Security & Traffic Control
    api_key_pepper: SecretStr = SecretStr("dev-insecure-pepper-change-me")
    default_max_completion_tokens: int = Field(default=1024, ge=1)
    reservation_ttl_seconds: int = Field(default=300, ge=30)

    @property
    def is_local_environment(self) -> bool:
        return self.environment.strip().lower() in {
            "development",
            "dev",
            "local",
            "test",
        }

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
        hide_input_in_errors=True,
    )


@lru_cache
def get_settings() -> Settings:
    configured = Settings()
    validate_deployment(configured)
    return configured


settings = get_settings()
