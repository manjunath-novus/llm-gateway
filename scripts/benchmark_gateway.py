"""Reproducible in-process benchmark of the chat API with isolated local test doubles."""

import argparse
import asyncio
import json
import math
import os
import platform
import secrets
import time
from collections import Counter
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

import fakeredis.aioredis
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import URL, func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.api.chat import router
from app.core.config import Settings
from app.core.security import generate_api_key
from app.db.base import Base
from app.db.session import get_db_session
from app.models import ApiKey, Tenant, UsageLog
from app.providers.mock import MockProvider
from app.providers.registry import ProviderRegistry


def percentile(values: list[float], fraction: float) -> float | None:
    """Nearest-rank percentile in milliseconds; empty samples have no latency."""
    if not values:
        return None
    return round(sorted(values)[math.ceil(len(values) * fraction) - 1], 3)


async def benchmark(requests: int, concurrency: int, latency_ms: int, *, cache: bool = False) -> dict:
    with TemporaryDirectory(prefix="gateway-benchmark-") as directory:
        url = URL.create("sqlite+aiosqlite", database=str(Path(directory) / "bench.db"))
        engine = create_async_engine(url, connect_args={"timeout": 30})
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        settings = Settings(
            _env_file=None,
            environment="test",
            response_cache_enabled=cache,
            response_cache_ttl_seconds=3600,
            default_provider="mock",
            allow_provider_override=True,
            api_key_pepper=secrets.token_hex(32),
            openai_api_key=None,
            gemini_api_key=None,
            anthropic_api_key=None,
        )
        generated = generate_api_key(settings.api_key_pepper.get_secret_value())
        tenant_id = uuid4()
        warmup = 10
        try:
            async with engine.begin() as connection:
                await connection.exec_driver_sql("PRAGMA journal_mode=WAL")
                await connection.run_sync(Base.metadata.create_all)

            async with sessions() as session:
                session.add(
                    Tenant(
                        id=tenant_id,
                        name="benchmark",
                        rpm_limit=requests + warmup + 1,
                        tpm_limit=(requests + warmup + 1) * 1_000,
                        monthly_budget_microdollars=1_000_000,
                    )
                )
                await session.flush()
                session.add(
                    ApiKey(
                        tenant_id=tenant_id,
                        name="benchmark",
                        key_prefix=generated.key_prefix,
                        key_hash=generated.key_hash,
                    )
                )
                await session.commit()

            async with fakeredis.aioredis.FakeRedis(decode_responses=True) as redis:
                app = FastAPI()
                app.include_router(router)
                registry = ProviderRegistry()
                registry.register("mock", MockProvider(latency_ms=latency_ms, fail_rate=0))
                app.state.settings = settings
                app.state.redis = redis
                app.state.provider_registry = registry

                async def override_db():
                    async with sessions() as session:
                        yield session

                app.dependency_overrides[get_db_session] = override_db

                headers = {
                    "Authorization": f"Bearer {generated.plaintext_key}",
                    "X-Provider-Override": "mock",
                }
                payload = {
                    "model": "gateway-fast",
                    "messages": [{"role": "user", "content": "Benchmark request"}],
                    "max_tokens": 32,
                }
                if cache:
                    headers["X-Gateway-Cache"] = "use"
                payload["temperature"] = 0
                expected = "HIT" if cache else "BYPASS"
                transport = ASGITransport(app=app, raise_app_exceptions=False)
                async with AsyncClient(transport=transport, base_url="http://bench") as client:
                    for index in range(warmup):
                        response = await client.post(
                            "/v1/chat/completions", json=payload, headers=headers
                        )
                        if response.status_code != 200:
                            raise RuntimeError(f"Warm-up failed: HTTP {response.status_code}")

                        state = "MISS" if cache and index == 0 else expected
                        if response.headers.get("X-Gateway-Cache") != state:
                            raise RuntimeError(f"Warm-up expected cache state {state}")

                    sem = asyncio.Semaphore(concurrency)

                    async def send() -> tuple[int, float, bool]:
                        async with sem:
                            start = time.perf_counter()
                            response = await client.post(
                                "/v1/chat/completions", json=payload, headers=headers
                            )
                            elapsed = (time.perf_counter() - start) * 1000
                            valid = (
                                response.status_code == 200
                                and response.headers.get("X-Gateway-Provider") == "mock"
                                and response.headers.get("X-Gateway-Cache") == expected
                                and response.headers.get("X-Gateway-Attempts") == ("0" if cache else "1")
                            )
                            return response.status_code, elapsed, valid

                    start = time.perf_counter()
                    outcomes = await asyncio.gather(*(send() for _ in range(requests)))
                    seconds = time.perf_counter() - start

                async with sessions() as session:
                    logged = (
                        await session.scalar(
                            select(func.count())
                            .select_from(UsageLog)
                            .where(UsageLog.tenant_id == tenant_id, UsageLog.status_code == 200)
                        )
                    ) or 0

            latencies = [elapsed for _, elapsed, valid in outcomes if valid]
            statuses = Counter(status for status, _, _ in outcomes)
            return {
                "expected_cache_state": expected,
                "concurrency": concurrency,
                "requests": requests,
                "success": len(latencies),
                "errors": requests - len(latencies),
                "status_counts": dict(sorted(statuses.items())),
                "logged_successes": logged - warmup,
                "elapsed_seconds": round(seconds, 3),
                "successful_requests_per_second": round(len(latencies) / seconds, 2),
                "p50_ms": percentile(latencies, 0.50),
                "p95_ms": percentile(latencies, 0.95),
                "p99_ms": percentile(latencies, 0.99),
                "correct": len(latencies) == requests and logged == requests + warmup,
            }
        finally:
            await engine.dispose()


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--concurrency", type=int, nargs="+", default=[1, 5, 10])
    parser.add_argument("--mock-latency-ms", type=int, default=20)
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--cache", action="store_true", help="Measure repeated warm cache hits")
    args = parser.parse_args()
    if (
        args.requests < 1
        or args.repeats < 1
        or args.mock_latency_ms < 0
        or any(c < 1 for c in args.concurrency)
    ):
        parser.error("Requests, concurrency and repeats must be positive; latency must be nonnegative")

    results = []
    for concurrency in args.concurrency:
        for trial in range(1, args.repeats + 1):
            results.append(
                {"trial": trial, **await benchmark(args.requests, concurrency, args.mock_latency_ms, cache=args.cache)}
            )

    print(json.dumps({
        "environment": {
            "platform": platform.platform(),
            "python": platform.python_version(),
            "visible_logical_cpus": os.cpu_count(),
            "database": "temporary SQLite file (WAL)",
            "redis": "fakeredis",
            "transport": "in-process HTTPX ASGITransport",
            "provider": "mock",
            "mock_latency_ms": args.mock_latency_ms,
            "warmup_requests_per_trial": 10,
        },
        "results": results,
    }, indent=2))
    return 0 if all(result["correct"] for result in results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
