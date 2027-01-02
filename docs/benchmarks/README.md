# Local gateway benchmark

[January 2027 cache comparison](cache-comparison.md) · [December 2026 baseline](#december-2026-baseline)

## December 2026 baseline

Measured on 18 December 2026 against source revision `de48afa` plus the benchmark harness. This is a controlled in-process experiment with temporary local storage and a synthetic provider. It is useful for validating the request path and observing how increasing concurrency affects latency.

## Reproduce

From the repository root:

```powershell
uv sync --locked
uv run --locked python -m scripts.benchmark_gateway --requests 60 --concurrency 1 5 10 --repeats 3
```

The script creates isolated temporary data and a development tenant/key, and exits nonzero if a response or usage-record correctness check fails. No existing database, Redis instance, cloud account or provider key is required.

## Methodology

- Linux x86-64 workspace, Python 3.12.16, 9 visible logical CPUs (dedicated CPU allocation and hardware model unknown).
- FastAPI chat route and its production dependency functions, called directly using HTTPX ASGITransport in one process. HTTP networking and application startup are excluded.
- SQLite in a fresh temporary file with WAL enabled, simulated Redis via fakeredis, and a mock provider with 20 ms configured latency and zero injected failures.
- Three trials per concurrency level, each with 10 sequential warm-up requests excluded from measurements and 60 measured requests.
- A semaphore bounds the number of simultaneous requests. Per-request latency starts after acquiring the semaphore. Throughput includes the complete measured batch.
- Percentiles use nearest rank over successful requests. The table reports the median of the three per-trial metric values. Raw results include every trial and status count.

## Results

| Concurrency | Measured requests | Successful | Successful req/s (median) | p50 ms (median) | p95 ms (median) | p99 ms (median) |
|---:|---:|---:|---:|---:|---:|---:|
| 1 | 180 | 180 | 14.86 | 62.83 | 101.21 | 131.97 |
| 5 | 180 | 180 | 34.33 | 101.46 | 262.28 | 443.90 |
| 10 | 180 | 180 | 25.03 | 231.85 | 1,522.28 | 1,723.06 |

Across 540 measured requests, all returned HTTP 200 from the mock provider. All 540 had corresponding successful usage records. [Raw measurements](workspace-2026-12-18.json).

## Interpretation

Among the tested concurrency levels, five concurrent requests had the highest median successful throughput. At ten concurrent requests, median throughput declined and tail latency increased. The benchmark includes database writes and local Redis emulation; profiling would be necessary to identify the particular bottleneck.

These figures vary with host load and runtime versions. An initial exploratory run overlapped with the test suite and produced variable results; [its raw output is retained separately](workspace-overlap-2026-12-18.json). The table uses the subsequent run without overlapping test execution.

## Limitations

This is a small-sample, single-process benchmark. It does not test actual PostgreSQL, Redis network round trips, external model API reliability, network latency, multi-worker scaling or production capacity. It does not establish an optimal production concurrency setting. Use the script to reproduce measurements on a dedicated machine before comparing configurations.
