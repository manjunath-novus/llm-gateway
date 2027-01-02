# LLM Gateway

[![Gateway CI](https://github.com/manjunath-novus/llm-gateway/actions/workflows/ci.yml/badge.svg)](https://github.com/manjunath-novus/llm-gateway/actions/workflows/ci.yml)

An asynchronous FastAPI gateway that gives clients one chat endpoint across OpenAI, Gemini, Anthropic, Ollama and a local mock. It checks tenant limits before routing each request and reports which provider answered, how many attempts ran and whether a fallback was used.

[Run the local demo](#run-the-local-demo) · [Trace a request](#trace-a-request) · [Test failover](#test-failover)

[Architecture](docs/architecture.md) · [Benchmark results](docs/benchmarks/README.md) · [Release checklist](docs/release.md) · [Container demo](docs/containers.md)

## Trace a request

What happens when a provider returns HTTP 429? The gateway can retry that provider, move to another registered candidate and temporarily skip providers that keep failing. The client keeps the same request format.

```mermaid
flowchart TD
    Client --> API["POST /v1/chat/completions"]
    API --> Guard["Authenticate and check tenant limits"]
    Guard --> PG[("PostgreSQL")]
    Guard --> Redis[("Redis")]
    Guard --> Claim["Check optional operation key"]
    Claim --> Cache{"Eligible cache hit?"}
    Cache -->|Yes| Hit["Reconcile zero tokens and log usage"]
    Hit --> PG
    Cache -->|No| Router["Select candidates and check circuits"]
    Router --> Redis
    Router --> Adapter["Provider adapter"]
    Adapter --> Result["Record usage and return routing headers"]
    Result --> PG
```

| Decision | Implementation |
|---|---|
| Who is calling? | [API dependencies](app/api/deps.py) resolve a bearer key to a tenant and check monthly spending. |
| Can this request proceed? | A [Redis Lua script](app/services/rate_limiter.py) checks and records requests and estimated tokens in a sliding window. |
| Which provider should answer? | The [routing policy](app/services/routing_policy.py) filters the model’s ordered candidates to registered providers. |
| What if a provider fails? | The [router](app/services/gateway_router.py) retries eligible errors once per provider by default. The [circuit breaker](app/services/circuit_breaker.py) shares provider state through Redis. |

## Run the local demo

Prefer a containerized API? See [the Docker deployment guide](docs/containers.md).

Use Python 3.12, uv, Git and Docker with Compose v2. These commands use PowerShell. The API runs on the host. Docker runs PostgreSQL and Redis. The mock does not require a paid model account.

### 1. Prepare a fresh checkout

```powershell
git clone https://github.com/manjunath-novus/llm-gateway.git
Set-Location llm-gateway
uv sync --frozen
if (!(Test-Path .env)) { Copy-Item .env.example .env }
```

In your local `.env`, set these values once. Use the local development database credentials from [Compose](docker-compose.yml). Leave external provider keys blank.

```dotenv
DEFAULT_PROVIDER=mock
ALLOW_PROVIDER_OVERRIDE=true
DATABASE_URL=postgresql+asyncpg://gateway:gateway_dev_password@127.0.0.1:5433/llm_gateway
REDIS_URL=redis://127.0.0.1:6380/0
```

Compose publishes **5433** and **6380** on the host. The application defaults to **5432** and **6379**, so skipping these settings can make migrations or chat requests fail.

### 2. Start dependencies and create a local tenant key

```powershell
docker compose up -d --wait
uv run --frozen alembic upgrade head
uv run --frozen python -m scripts.seed_dev_key
uv run --frozen uvicorn app.main:app --reload
```

The seed command creates a new key every time it runs. Keep the printed API key private. Leave this terminal running and open [API docs](http://127.0.0.1:8000/docs).

### 3. Send a mock chat request

In a second PowerShell terminal, enter the **API Key** from the seed command when prompted. Use the full value, not the prefix.

```powershell
$base = "http://127.0.0.1:8000"
Invoke-RestMethod "$base/health/ready"
$key = Read-Host "Local gateway API key"
$headers = @{
    Authorization = "Bearer $key"
    "X-Provider-Override" = "mock"
}
$body = @{
    model = "gateway-fast"
    messages = @(@{ role = "user"; content = "Hello gateway" })
} | ConvertTo-Json -Depth 5

$result = Invoke-WebRequest -UseBasicParsing -Method Post -Uri "$base/v1/chat/completions" -Headers $headers -ContentType "application/json" -Body $body
($result.Content | ConvertFrom-Json).choices[0].message.content
$result.Headers["X-Gateway-Provider"]
$result.Headers["X-Gateway-Attempts"]
$result.Headers["X-Gateway-Fallback"]
```

Expected on a clean run with the default mock settings:

```text
[mock:gateway-fast] Echo -> Hello gateway
mock
1
false
```

The override selects a single provider. Remove it to exercise the routing policy. The authenticated request exercises tenant checks and metering.

### Health checks

- `GET /health/live` checks the API process without contacting storage.
- `GET /health/ready` checks startup state, the HTTP client and provider registry, then runs PostgreSQL `SELECT 1` and Redis `PING` with a shared two-second timeout. It returns HTTP 503 if a check fails. A later probe can succeed after recovery.

Readiness checks connectivity only. Use the mock chat request above to verify migrations and tenant configuration. No health check calls a model provider.

Stop the API with Ctrl+C, then run `docker compose down` in the repository root. Named volumes retain local data.

## Test failover

From the repository root:

```powershell
uv run --frozen python -m pytest -q tests/integration/test_phase3_failover.py
uv run --frozen python -m pytest -q
```

The [failover tests](tests/integration/test_phase3_failover.py) simulate a rate-limited provider and an open circuit using test doubles. They exercise `gateway-fast` through the same model validation as a client request.

`X-Gateway-Fallback` is `true` when the gateway calls a backup, even if the primary circuit was already open or the backup fails. Retrying the same provider does not count as a fallback. `X-Gateway-Fallback-Chain` lists providers actually called, while `X-Gateway-Skipped-Circuits` lists providers whose initial dispatch or retry was denied by circuit admission (open or recovery busy).

| Logical model | Candidate order before availability filtering |
|---|---|
| `gateway-fast` | Gemini → OpenAI → Mock |
| `gateway-smart` | Anthropic → OpenAI → Gemini → Mock |
| `gateway-local` | Ollama → Mock |

With the mock default and no external keys, the routing policy prioritizes the mock. After three recorded failures, the default circuit opens. After 30 seconds, a single worker can acquire an expiring half-open recovery lease. Other callers skip that provider until recovery succeeds, fails, or the lease expires.

### Shared routing deadline

`ROUTING_TIMEOUT_SECONDS` defaults to 90 seconds and bounds the entire
routing operation, including Redis circuit checks, provider calls, retries,
and exponential backoff. It is separate from the HTTP client's per-operation
timeouts (such as `REQUEST_TIMEOUT_SECONDS`). When the shared budget expires,
the gateway cancels the in-progress routing work, returns HTTP 504, preserves
attempt/fallback headers, and records a failed usage log. No more attempts are
started. A shared-budget timeout alone does not count as a provider failure.

The deadline starts after authentication, tenant guards and model resolution;
usage logging and other post-routing work are outside it. Cancellation is
cooperative and does not guarantee that an upstream stops processing or billing
a request it already received.

### Production routing safeguards

The mock adapter and provider override are limited to the explicit local
environments `development`, `dev`, `local`, and `test`. All other environment
names exclude mock from routing, including when `DEFAULT_PROVIDER=mock` is
left unchanged. For deployments set `ENVIRONMENT=production` and
`ALLOW_PROVIDER_OVERRIDE=false`, and configure a real provider compatible with
each logical model you intend to serve.

If no eligible provider remains, the gateway returns HTTP 503 with zero
upstream attempts. A real provider outage follows the retry and fallback policy
but can never become a successful mock echo outside local environments.

## Prometheus metrics

Metrics are opt-in (`METRICS_ENABLED=false` by default). For the local
demo set `METRICS_ENABLED=true` in your existing `.env`, restart the API
and open [http://127.0.0.1:8000/metrics](http://127.0.0.1:8000/metrics).
Send a few authenticated chat requests first. The endpoint uses standard
Prometheus exposition format and is not included in OpenAPI.

| Metric | Meaning |
|---|---|
| `llm_gateway_http_requests_total` | HTTP requests by method, route template and status |
| `llm_gateway_http_request_duration_seconds` | HTTP request latency histogram |
| `llm_gateway_http_requests_in_flight` | Current HTTP requests |
| `llm_gateway_routing_results_total` | Completed routing results by final provider, status and fallback use |
| `llm_gateway_routing_duration_seconds` | Routing latency histogram, including backoff |
| `llm_gateway_provider_attempts_total` | Recorded attempts by provider and outcome |
| `llm_gateway_provider_retries_total` | Recorded retries |
| `llm_gateway_circuit_skips_total` | Dispatches denied by circuit admission |
| `llm_gateway_reported_tokens_total` | Prompt/completion tokens reported by successful routing results |

Example PromQL: request throughput
`sum(rate(llm_gateway_http_requests_total[5m]))`; HTTP p95 latency
`histogram_quantile(0.95, sum by (le) (rate(llm_gateway_http_request_duration_seconds_bucket[5m])))`.

HTTP metrics include authentication and rate-limit errors; the scrape itself is
excluded. Routing metrics count completed routing results, including handled
failures/deadlines, not interrupted routes with no result. They are not a billing
ledger. Labels never include prompts, keys, tenant/request IDs or raw URL paths.
Unknown providers and methods are mapped to fixed labels.

Each process exposes its own registry; scrape each worker separately or use
one worker per replica. There is no cross-process aggregation in this project.
The endpoint is unauthenticated when enabled: restrict access using a private
monitoring network or authenticated ingress, and leave it disabled otherwise.

## Exact response cache

The cache defaults to off. For a local demo set `RESPONSE_CACHE_ENABLED=true`
and restart the gateway. In the second PowerShell terminal from the demo, run

```powershell
$headers["X-Gateway-Cache"] = "use"
$cacheBody = @{model="gateway-fast"; temperature=0; messages=@(@{role="user";content="Hello gateway"})} | ConvertTo-Json -Depth 5
1..2 | ForEach-Object {
    $r = Invoke-WebRequest -UseBasicParsing -Method Post -Uri "$base/v1/chat/completions" -Headers $headers -ContentType "application/json" -Body $cacheBody
    $r.Headers["X-Gateway-Cache"]
}
```

A fresh primary success gives `MISS` then `HIT`. The TTL defaults to 60 seconds
(1–3600). Calls without the explicit header, nonzero temperatures, empty plans,
and requests with Cache-Control no-cache or no-store use `BYPASS`. Failures,
fallback replies and entries over 256 KiB are never written. A cache I/O failure
allows ordinary routing. Existing mandatory Redis guards still apply.

The key binds tenant, API key ID, request fields, environment, provider plan,
override mode, primary endpoint/model and namespace. Change
`RESPONSE_CACHE_NAMESPACE` on provider account, policy or model revision
changes. Use a private Redis with suitable retention controls and a secret
`API_KEY_PEPPER`. Redis values contain generated text, which may echo prompts.
Temperature zero can still produce different results without caching.

Guards run before lookup. Hits retain the RPM charge, clear the token reservation,
log zero new tokens and spend, and return a fresh request ID with zero attempts.
HTTP metrics include hits. No upstream routing event is emitted on a hit.
Concurrent misses can both run, so this feature alone gives no duplicate guarantee.

## Performance benchmark

Run an isolated, credential-free benchmark of the chat route with a mock provider,
a temporary SQLite database and simulated Redis. The harness exercises API-key
authentication, tenant guards, routing, token reconciliation and usage logging.

```powershell
uv run --locked python -m scripts.benchmark_gateway --requests 60 --concurrency 1 5 10 --repeats 3
```

See [benchmark methodology and results](docs/benchmarks/README.md). The results
describe this controlled in-process test only, excluding external model latency,
network overhead and production PostgreSQL/Redis deployments.

## Structured logs and distributed traces

The gateway emits JSON `http_request` and `routing_completed` events with
a server-generated request ID. The same ID is returned in `X-Request-ID`
(including auth failures, validation errors and unexpected 500 responses),
passed to providers and used in usage logs for routed chat requests.
Client-supplied request IDs are not trusted. Route templates, statuses,
durations, provider names, attempt and fallback counts are logged; not prompts,
responses, API keys, tenant IDs, URL query strings or exception messages.
These JSON events use a separate logger; Uvicorn and dependency logs keep
their own formats. Use `--no-access-log` if you do not want Uvicorn's raw
access logs in your deployment.

Tracing is disabled by default. In your local `.env`, enable the SDK and
console exporter, then restart the gateway:

```dotenv
TRACING_ENABLED=true
TRACING_EXPORTER=console
TRACING_SAMPLE_RATIO=1.0
```

Send an authenticated chat request. The console exporter prints the server
span, a `gateway.routing` child and one `gateway.provider.attempt` child
per actual upstream attempt. Skips do not create fictitious provider spans.
JSON events include matching trace and span IDs when tracing is active.
A valid incoming W3C `traceparent` is honored; baggage, raw request headers,
content and query strings are not collected. Trace context is not forwarded
to third-party model providers.

For an existing OTLP HTTP collector use:

```dotenv
TRACING_ENABLED=true
TRACING_EXPORTER=otlp
TRACING_OTLP_ENDPOINT=http://127.0.0.1:4318/v1/traces
TRACING_SAMPLE_RATIO=0.1
```

The SDK uses parent-based sampling, a bounded batch queue and shutdown
flushing. Configure the collector and secure its transport/access separately.
No collector is required for normal gateway operation, and there is no
collector or dashboard deployment in this change.

## Duplicate chat operations

To protect a single logical operation against duplicate submissions, send a
fresh opaque `X-Gateway-Dedup-Key` (1–128 ASCII letters, digits or `._:-`).
Reuse it only for that operation. The example below assumes the local demo
variables and an authenticated client.

```powershell
$headers["X-Gateway-Dedup-Key"] = [guid]::NewGuid().ToString()
Invoke-RestMethod "$base/v1/chat/completions" -Method Post -Headers $headers -ContentType "application/json" -Body $body
# Repeating this POST with the same key during the window returns HTTP 409.
$headers.Remove("X-Gateway-Dedup-Key")
```

Redis atomically reserves the key per environment, tenant and API key ID.
The stored value contains a request fingerprint and owner token or completion
marker. It contains no raw operation key, prompt or response. A duplicate
gets HTTP 409 with `X-Gateway-Dedup` set to `in_progress`, `completed` or
`mismatch` (different payload or override). This API suppresses duplicates
without replaying a response. Requests without this header work as before.

Authentication, budget and traffic checks run first. A rejected duplicate
keeps its RPM charge and releases the estimated tokens when Redis is reachable.
An unavailable claim returns 503. Successful operations suppress repeats for
`DEDUP_WINDOW_SECONDS` (default 120, range 1–3600). Pre-dispatch HTTP
rejections release the key. After a dispatched failure, cancellation or crash,
the key can stay reserved for the rest of the initial lease (routing deadline
rounded up plus 30 seconds). An in-progress Retry-After describes this lease,
not a guarantee that retrying is safe. Check the original outcome before
resubmitting. Redis eviction, loss, lease expiry or a failed completion write
can permit duplicates. There is no exactly-once guarantee across systems.

## Provider configuration

On startup, the gateway registers cloud adapters only when their API key, base
URL, and model are non-blank. Missing credentials therefore do not consume
routing attempts or trip a provider circuit. Set `OLLAMA_ENABLED=false` if
Ollama is not installed or configured. Ollama is enabled by default for the
local workflow. Restart the API after changing provider settings.

Registration checks configuration presence, not credential validity or upstream
reachability. The readiness response lists registered adapters. Provider errors
and circuit breakers still handle failures at request time.

## Production configuration

Read the [deployment settings checklist](docs/production-settings.md) before
switching environments. Non-local startup rejects development credentials,
unsafe provider endpoints and an empty provider registry. The development
seed script and public OpenAPI documentation are restricted to local modes.

## Distributed circuit recovery

Admission and outcome updates run atomically in Redis Lua, using Redis server
time for the 30-second cooldown. Every upstream dispatch, including retries,
requires a fresh admission. A failed half-open probe immediately reopens the
circuit; it is never retried directly. A successful probe closes it. Nonretryable
errors release the recovery slot without claiming recovery.

Generation checks fence stale in-flight results, and a unique half-open token
prevents an expired probe from modifying a replacement probe's state. The
lease expires after 120 seconds by default, allowing recovery after a crashed
worker or cancelled coroutine. The lease guarantees one current owner, not
that an upstream operation has stopped at expiry; its late result is ignored
for circuit state. This implementation targets the existing single Redis
instance, not Redis Cluster. Restart all gateway workers together on upgrade;
the earlier circuit implementation does not participate in lease fencing.

The circuit suite runs against fakeredis by default. You can set
`GATEWAY_TEST_REDIS_URL` to a dedicated test Redis and run
`uv run --locked python -m pytest -q tests/unit/test_circuit_breaker.py`
to verify Lua and lease concurrency on an actual Redis server.

## Scope and limitations

- The mock echoes input. Check `X-Gateway-Provider` before treating a successful response as model output.
- The chat endpoint accepts the three logical names listed by `GET /v1/models`. Use these aliases even when targeting a specific provider.
- The monthly spend check reads recorded usage. It does not guarantee a hard spending cap across simultaneous in-flight requests.
- Local tests with simulated providers do not measure live provider reliability or production throughput.
