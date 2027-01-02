# How the gateway handles a chat request

One client contract, POST /v1/chat/completions, lets a tenant select a model
alias while the gateway controls which adapters can serve it. The
[registry](../app/providers/configured.py) is built at startup. A registered
adapter can still fail when the gateway makes its first upstream call.

## Example — a repeated request

```mermaid
sequenceDiagram
    participant C as Client
    participant G as FastAPI
    participant P as PostgreSQL
    participant R as Redis
    participant M as Model provider
    C->>G: Chat with bearer key
    G->>P: Resolve key and tenant
    G->>R: Check spend and reserve request and token limits
    opt Operation key supplied
        G->>R: Claim operation
        break Duplicate or conflicting operation
            G-->>C: HTTP 409
        end
    end
    G->>G: Build routing plan
    opt Eligible for caching
        G->>R: Look up scoped reply
    end
    alt Cache hit
        G->>R: Reconcile to zero tokens
        G->>P: Log successful request
    else Miss or bypass
        G->>R: Check provider circuit
        G->>M: Dispatch admitted attempt
        M-->>G: Successful completion
        G->>R: Record outcome, tokens and spend
        G->>P: Log usage
        opt Eligible primary success
            G->>R: Store reply with expiry
        end
    end
    G-->>C: Completion and routing headers
```

The diagram follows a successful provider attempt. The
[router](../app/services/gateway_router.py) also handles retries, open
circuits and fallback within a shared deadline. Inspect X-Gateway-Attempts
and X-Gateway-Fallback together. An open primary can produce a fallback
with just one actual attempt.

## Three different coordination problems

| Question | Mechanism | Boundary |
|---|---|---|
| Has the client submitted this operation? | [Operation claims](../app/services/deduplication.py) use expiring ownership and compare before finalizing. | A duplicate gets 409. Expiry can allow another dispatch after an uncertain outcome. |
| Can we reuse a response? | [Response caching](../app/cache/responses.py) scopes the key to the tenant, API key, payload and routing context. | Requires server enablement, client opt-in and temperature zero. A hit still consumes request capacity. |
| Has a provider recovered? | [Circuit leases](../app/services/circuit_breaker.py) coordinate half-open probes across workers. | Other workers can skip the provider during a probe. |

## Failure boundaries

- A cache read timeout becomes a miss. A Redis error while claiming a
  protected operation returns 503 because dispatch could duplicate work.
- The [chat handler](../app/api/chat.py) reconciles tokens and records spend
  before persisting successful usage. Concurrent calls may pass the budget
  check before earlier calls report their cost.
- Provider execution, Redis updates and SQL writes have no shared transaction.
  After a timeout, correlate the request ID with usage logs and upstream
  records before retrying a costly operation.
- Redis may hold generated text. Restrict access and keep caching disabled
  for sensitive workloads unless retention has been reviewed.
