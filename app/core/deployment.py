"""Deployment checks that report field names without exposing configured values."""

from typing import TYPE_CHECKING
from urllib.parse import unquote, urlsplit

from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

if TYPE_CHECKING:
    from app.core.config import Settings


def _valid_database(value: str) -> bool:
    try:
        url = make_url(value)
        return bool(
            url.drivername == "postgresql+asyncpg"
            and url.host
            and url.database
            and url.username
            and (url.password or "").strip()
            and url.password != "gateway_dev_password"
            and not set(url.query).intersection(
                {"user", "password", "host", "database"}
            )
        )
    except (ArgumentError, ValueError):
        return False


def _valid_redis(value: str) -> bool:
    try:
        url = urlsplit(value)
        return bool(
            url.scheme in {"redis", "rediss"}
            and url.hostname
            and unquote(url.password or "").strip()
            and not url.query
            and not url.fragment
            and (url.port is None or url.port > 0)
        )
    except ValueError:
        return False


def _valid_endpoint(value: str, *, local_http: bool = False) -> bool:
    try:
        url = urlsplit(value)
        return bool(
            url.hostname
            and url.username is None
            and url.password is None
            and not url.query
            and not url.fragment
            and (url.port is None or url.port > 0)
            and (
                url.scheme == "https"
                or (
                    local_http
                    and url.scheme == "http"
                    and url.hostname in {"localhost", "127.0.0.1", "::1"}
                )
            )
        )
    except ValueError:
        return False


def validate_deployment(settings: "Settings") -> None:
    if settings.is_local_environment:
        return

    invalid = []
    pepper = settings.api_key_pepper.get_secret_value()
    if len(pepper.strip()) < 32 or pepper.strip().startswith("dev-insecure-pepper"):
        invalid.append("API_KEY_PEPPER")
    if settings.allow_provider_override:
        invalid.append("ALLOW_PROVIDER_OVERRIDE")
    if not _valid_database(settings.database_url):
        invalid.append("DATABASE_URL")
    if not _valid_redis(settings.redis_url):
        invalid.append("REDIS_URL")
    for provider in ("openai", "gemini", "anthropic"):
        key = getattr(settings, f"{provider}_api_key")
        if (
            key
            and key.get_secret_value().strip()
            and not _valid_endpoint(getattr(settings, f"{provider}_base_url"))
        ):
            invalid.append(f"{provider.upper()}_BASE_URL")
    if settings.ollama_enabled and not _valid_endpoint(
        settings.ollama_base_url, local_http=True
    ):
        invalid.append("OLLAMA_BASE_URL")
    if (
        settings.tracing_enabled
        and settings.tracing_exporter == "otlp"
        and not _valid_endpoint(str(settings.tracing_otlp_endpoint), local_http=True)
    ):
        invalid.append("TRACING_OTLP_ENDPOINT")
    if invalid:
        raise ValueError("Unsafe deployment configuration for " + ", ".join(invalid))
