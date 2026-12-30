import asyncio
import logging
import time
from dataclasses import dataclass

from app.providers.base import ProviderError
from app.providers.registry import ProviderRegistry
from app.schemas.chat import ChatRequest, ChatResponse
from app.services.circuit_breaker import CircuitState, ProviderCircuitBreaker
from app.services.routing_policy import RoutingPlan, is_retryable_status

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class AttemptRecord:
    provider: str
    attempt: int
    outcome: str  # "success" | "retryable_error" | "non_retryable_error" | "circuit_open"
    status_code: int | None = None
    error: str | None = None


@dataclass(frozen=True)
class GatewayRouteResult:
    response: ChatResponse
    provider: str
    attempts: int
    fallback_used: bool
    fallback_chain: list[str]
    skipped_circuits: list[str]
    latency_ms: int
    attempt_records: list[AttemptRecord]


class AllProvidersFailedError(Exception):
    def __init__(
        self,
        message: str,
        *,
        status_code: int = 503,
        last_provider: str = "unknown",
        attempts: int = 0,
        fallback_used: bool = False,
        fallback_chain: list[str] | None = None,
        skipped_circuits: list[str] | None = None,
        latency_ms: int = 0,
        attempt_records: list[AttemptRecord] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.last_provider = last_provider
        self.attempts = attempts
        self.fallback_used = fallback_used
        self.fallback_chain = fallback_chain or []
        self.skipped_circuits = skipped_circuits or []
        self.latency_ms = latency_ms
        self.attempt_records = attempt_records or []


class GatewayRouter:
    def __init__(
        self,
        registry: ProviderRegistry,
        circuit_breaker: ProviderCircuitBreaker,
        *,
        max_retries_per_provider: int = 1,
        base_backoff_seconds: float = 0.15,
    ) -> None:
        self.registry = registry
        self.circuit_breaker = circuit_breaker
        self.max_retries_per_provider = max_retries_per_provider
        self.base_backoff_seconds = base_backoff_seconds

    async def complete_with_resilience(
        self,
        *,
        plan: RoutingPlan,
        payload: ChatRequest,
        request_id: str,
    ) -> GatewayRouteResult:
        started = time.perf_counter()
        records: list[AttemptRecord] = []
        skipped_circuits: list[str] = []
        tried_providers: list[str] = []
        total_attempts = 0
        fallback_used = False

        last_error_msg = (
            "All upstream providers failed"
            if plan.candidates
            else "No eligible providers for this model"
        )
        last_status_code = 503
        last_provider = plan.primary_provider

        for candidate in plan.candidates:
            if not self.registry.contains(candidate):
                continue

            lease = await self.circuit_breaker.acquire_lease(candidate)
            if not lease.allowed:
                skipped_circuits.append(candidate)
                records.append(
                    AttemptRecord(
                        provider=candidate,
                        attempt=0,
                        outcome="circuit_open",
                        status_code=503,
                        error="Circuit open or recovery probe busy",
                    )
                )
                logger.warning(
                    "Skipping provider due to circuit admission: request_id=%s provider=%s",
                    request_id,
                    candidate,
                )
                continue

            provider = self.registry.get(candidate)
            # An open primary circuit can make the first actual call a fallback.
            if not plan.override_used and candidate != plan.primary_provider:
                fallback_used = True
            tried_providers.append(candidate)
            last_provider = candidate

            for retry_idx in range(self.max_retries_per_provider + 1):
                total_attempts += 1
                attempt_num = retry_idx + 1
                try:
                    result = await provider.complete(
                        request=payload,
                        request_id=request_id,
                    )
                    await self.circuit_breaker.record_success(lease)
                    records.append(
                        AttemptRecord(
                            provider=candidate,
                            attempt=attempt_num,
                            outcome="success",
                            status_code=200,
                        )
                    )
                    latency_ms = int((time.perf_counter() - started) * 1000)
                    return GatewayRouteResult(
                        response=result,
                        provider=candidate,
                        attempts=total_attempts,
                        fallback_used=fallback_used,
                        fallback_chain=tried_providers,
                        skipped_circuits=skipped_circuits,
                        latency_ms=latency_ms,
                        attempt_records=records,
                    )
                except ProviderError as exc:
                    status = exc.status_code
                    if status in {401, 403, 404} or not (400 <= status <= 599):
                        mapped_status = 502
                    else:
                        mapped_status = status

                    last_error_msg = str(exc)
                    last_status_code = mapped_status

                    if is_retryable_status(status) or mapped_status in {502, 503, 504}:
                        state = await self.circuit_breaker.record_failure(lease)
                        records.append(
                            AttemptRecord(
                                provider=candidate,
                                attempt=attempt_num,
                                outcome="retryable_error",
                                status_code=mapped_status,
                                error=last_error_msg,
                            )
                        )
                        if (
                            retry_idx < self.max_retries_per_provider
                            and lease.probe_token is None
                            and state == CircuitState.CLOSED
                        ):
                            delay = self.base_backoff_seconds * (2**retry_idx)
                            await asyncio.sleep(delay)
                            # A concurrent request may have opened the circuit
                            # during backoff. Every dispatch needs fresh admission.
                            lease = await self.circuit_breaker.acquire_lease(candidate)
                            if lease.allowed:
                                continue
                            skipped_circuits.append(candidate)
                            records.append(
                                AttemptRecord(
                                    provider=candidate,
                                    attempt=0,
                                    outcome="circuit_open",
                                    status_code=503,
                                    error="Retry blocked by circuit admission",
                                )
                            )
                        # Move to next fallback candidate
                        break

                    # Non-retryable client/provider error: do not trip circuit or fail over
                    await self.circuit_breaker.release_probe(lease)
                    records.append(
                        AttemptRecord(
                            provider=candidate,
                            attempt=attempt_num,
                            outcome="non_retryable_error",
                            status_code=mapped_status,
                            error=last_error_msg,
                        )
                    )
                    latency_ms = int((time.perf_counter() - started) * 1000)
                    raise AllProvidersFailedError(
                        last_error_msg,
                        status_code=mapped_status,
                        last_provider=candidate,
                        attempts=total_attempts,
                        fallback_used=fallback_used,
                        fallback_chain=tried_providers,
                        skipped_circuits=skipped_circuits,
                        latency_ms=latency_ms,
                        attempt_records=records,
                    ) from exc

        latency_ms = int((time.perf_counter() - started) * 1000)
        raise AllProvidersFailedError(
            last_error_msg,
            status_code=last_status_code,
            last_provider=last_provider,
            attempts=total_attempts,
            fallback_used=fallback_used,
            fallback_chain=tried_providers,
            skipped_circuits=skipped_circuits,
            latency_ms=latency_ms,
            attempt_records=records,
        )
