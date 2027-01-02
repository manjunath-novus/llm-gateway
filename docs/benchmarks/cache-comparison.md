# Repeated chat requests with and without caching

On 2 January 2027, all 1,080 measured requests returned HTTP 200 through
the mock adapter. The usage table contained the expected number of success
rows in every trial. The harness checks the cache and attempt headers too.

| Path | Concurrent requests | Successful requests/s | p50 ms | p95 ms | p99 ms |
|---|---:|---:|---:|---:|---:|
| Bypass | 1 | 26.06 | 37.723 | 43.350 | 51.469 |
| Warm hit | 1 | 69.94 | 13.502 | 19.405 | 24.712 |
| Bypass | 5 | 46.54 | 96.709 | 170.932 | 212.216 |
| Warm hit | 5 | 68.38 | 45.632 | 143.461 | 580.468 |
| Bypass | 10 | 51.62 | 122.248 | 586.443 | 918.211 |
| Warm hit | 10 | 58.32 | 80.607 | 563.344 | 1018.555 |

At concurrency one, skipping a simulated 20 ms provider call reduced median
latency by about 24 ms. At ten, warm hits still had a p95 above half a second.
Both paths perform admission checks and write usage records. These timings
alone cannot isolate the bottleneck. At 60 samples the nearest-rank p99 is
the maximum, so treat it as a noisy tail measurement.

## Repeat the experiment

Run from the repository root with local development settings and the locked dependencies.

```powershell
uv sync --locked
uv run --locked python -m scripts.benchmark_gateway --requests 60 --concurrency 1 5 10 --repeats 3
uv run --locked python -m scripts.benchmark_gateway --requests 60 --concurrency 1 5 10 --repeats 3 --cache
```

The application was at revision 9503e91 with this benchmark harness. Each trial
uses a fresh SQLite WAL file and fakeredis, one tenant and key, and the same
temperature-zero prompt. Ten sequential warmups are excluded. In cache mode
the first must miss and the rest must hit. Measured hits must report zero
attempts and bypasses one. The one-hour test TTL keeps the item warm.

Each cell is the median of three trial values. Latency excludes semaphore
queueing. Throughput covers the whole measured batch. The bypass trials ran
first. Workspace load may vary. In-process ASGI excludes network transport,
server startup and global middleware. Measure real traffic mix, PostgreSQL,
Redis and upstream latency separately before estimating production capacity.

Raw trials and environment details are in [bypass](2027-01-02-bypass.json)
and [warm hits](2027-01-02-hit.json).
