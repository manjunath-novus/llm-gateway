import pytest

from scripts.benchmark_gateway import benchmark, percentile


def test_nearest_rank_percentiles() -> None:
    assert percentile([], 0.95) is None
    assert percentile([3.0, 1.0, 2.0, 4.0], 0.50) == 2.0
    assert percentile([3.0, 1.0, 2.0, 4.0], 0.95) == 4.0


@pytest.mark.asyncio
async def test_benchmark_records_successful_requests() -> None:
    result = await benchmark(requests=4, concurrency=2, latency_ms=0)
    assert result["correct"]
    assert result["success"] == result["logged_successes"] == 4
    assert result["errors"] == 0
    assert result["p95_ms"] is not None


@pytest.mark.parametrize("cache", [True, False])
async def test_benchmark_controls_cache_mode(cache, monkeypatch):
    monkeypatch.setenv("RESPONSE_CACHE_ENABLED", str(not cache))
    result = await benchmark(6, 3, 0, cache=cache)
    assert result["expected_cache_state"] == ("HIT" if cache else "BYPASS")
    assert result["correct"]
    assert result["success"] == result["logged_successes"] == 6
