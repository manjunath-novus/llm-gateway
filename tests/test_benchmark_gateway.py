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
