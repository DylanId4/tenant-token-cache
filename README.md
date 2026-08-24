# tenant-token-cache

A multi-tenant OAuth2 client-credentials token cache for Python asyncio.
The cache is ~100 lines of stdlib. The HTTP exchange is yours to supply:

```python
from token_cache import TokenCache, RetryableError

async def fetch(tenant: str) -> tuple[str, int]:
    """Your client-credentials exchange. Raise RetryableError on 5xx/429/timeout."""
    ...  # returns (access_token, expires_in)

cache = TokenCache(fetch)
token = await cache.get_token("acme")
```

`entra.py` is one such fetcher, for Entra ID (Azure AD). It is the only file
that needs a dependency (`httpx`):

```python
from entra import EntraFetcher, TenantConfig

tenants = {"acme": TenantConfig(tenant_id=..., client_id=..., client_secret=...)}
async with httpx.AsyncClient(timeout=10) as http:
    cache = TokenCache(EntraFetcher(tenants, http))
    token = await cache.get_token("acme")
```

Run the checks: `python test_token_cache.py` (no dependencies) and
`python test_entra.py` (needs httpx). No test framework either way.

**Background:** [Reactive token refresh, and why workflows break an hour
in](REACTIVE-REFRESH.md): the failure modes this exists to avoid, and what
proactive refresh does not fix.

---

## The problem

A service calling a downstream API on behalf of many tenants needs a valid
access token per tenant. The naive cache, a dict of tokens refreshed when
expired, breaks in four ways that only show up under real traffic, and each
one looks like an intermittent bug rather than a design flaw.

## How it works

The whole point is the second arrow that never happens. Fifty callers arrive,
one token exchange leaves:

```mermaid
sequenceDiagram
    autonumber
    participant C1 as Caller 1
    participant CN as Callers 2..50
    participant Cache as TokenCache
    participant IdP

    C1->>Cache: get_token(acme)
    CN->>Cache: get_token(acme)
    Note over Cache: no entry for acme, both paths miss

    Cache->>Cache: Caller 1 acquires lock[acme]
    Note over CN,Cache: Callers 2..50 block on that lock.<br/>Locks for other tenants are untouched,<br/>so tenant B keeps being served.

    Cache->>IdP: POST /token (client_credentials)
    IdP-->>Cache: access_token, expires_in
    Cache->>Cache: store, expires_at = monotonic() + expires_in
    Cache-->>C1: token

    Note over CN,Cache: Lock released, waiters wake up one at a time.
    Cache->>Cache: each waiter re-checks the entry before fetching
    Cache-->>CN: same token, no second exchange
```

Step 8 is the part that is easy to get wrong. A waiter that fetches as soon as
it acquires the lock turns one stampede into fifty *sequential* exchanges,
strictly worse than having no lock at all. The re-check is what makes it one.

**The staleness window.** A token is treated as stale before the IdP would
reject it:

```
 issued                                expires_at - skew      expires_at
   |------------- serve from cache -----------|--- refresh ------|
  0s                                        3570s             3600s
                                              |<-- 30s safety -->|
```

The margin covers three things at once: the round trip of the call the token
is about to be used for, drift between our clock and the IdP's, and the
exchange latency itself. Tracked on `time.monotonic()`, so a wall-clock jump
cannot move the boundary.

## Constraints

- **No shared state.** Must work in a single process without Redis or a
  database, so it can drop into an existing service without new infrastructure.
- **No HTTP client dependency.** The host app already has one; forcing a
  second is a non-starter for the integration work this is meant for.
- **Must be verifiable without an identity provider.** Tests that need a live
  IdP do not get run.

## Decisions

- **Per-tenant locks, not a global one.** A global lock is simpler and would
  still collapse the stampede, but it couples tenants: one slow IdP stalls
  every other tenant's requests. Rejected.
- **Monotonic clock, and refresh early.** Expiry is tracked against
  `time.monotonic()`, not wall clock, so an NTP correction or a VM resume
  cannot make an expired token look valid. A configurable skew (default 30s)
  absorbs clock drift against the IdP and in-flight request time. A token
  with 2s left is useless for a call that takes 3s.
- **Retry classification lives in the fetcher.** The cache retries only
  `RetryableError`. Retrying a 401 wastes time and can lock the client
  credentials, so the decision belongs where the HTTP status is known.
  Backoff is exponential with full jitter: without jitter, clients that failed
  together retry together and knock over an IdP that is coming back up.
- **The server's Retry-After wins over our backoff.** On a 429 the IdP states
  how long it is throttling us; guessing shorter only extends it. If the delay
  it asks for exceeds `max_delay` the error is raised instead, since holding a
  caller for a minute is worse than letting it fail, and retrying earlier than
  asked is worse than both. Status codes alone are not enough to classify:
  Entra returns `temporarily_unavailable` on a 400, which is transient, while
  most 400s are not.

## Results

Measured by `test_token_cache.py` against a fake IdP with 100 ms latency:

| Behaviour | Result |
|---|---|
| 50 concurrent callers, cold cache | **1** token exchange, 116 ms total |
| Same, without single-flight | 50 concurrent exchanges, same wall time, 50× the load the IdP rate-limits on |
| Healthy tenant while another tenant's IdP hangs 300 ms | served in **0 ms** |
| Recovery from 2 transient failures | succeeds on attempt 3 |
| Non-retryable error (bad credentials) | surfaced after 1 attempt, not 4 |

The Entra fetcher is covered by 10 more checks, driven through
`httpx.MockTransport` so the real HTTP path runs without a tenant or a secret:

| Case | Expected |
|---|---|
| `429` + `Retry-After: 17` | retryable, 17 s propagated to the cache |
| `503`, connect timeout | retryable, local backoff |
| `401 invalid_client` | permanent: surfaced after 1 attempt, keeps the AADSTS code |
| `400 temporarily_unavailable` | retryable despite the 4xx |
| Non-JSON error body (proxy page) | handled, no crash |
| Any error path | client secret absent from the message *and* its cause chain |

20 checks total, covering single-flight, tenant isolation, early refresh,
retry limits and throttling, failure isolation, invalidation, and the Entra
request contract.

## What this does not do

- **It is per-process.** Ten replicas mean ten token exchanges, not one. A
  shared cache would fix that and would also introduce a network hop, a
  serialization format, and a failure mode of its own. Out of scope here,
  and the single-flight logic is where the subtle part lives either way.
- **Refresh is lazy, not proactive.** The first caller after the skew window
  pays the exchange latency. A background refresh task would hide it, at the
  cost of issuing tokens nobody asked for.
- **The dictionaries are unbounded.** Fine for a fixed tenant set; a system
  that mints short-lived tenants will grow memory until restart. No eviction
  policy is implemented.
- **The cache does not speak HTTP.** Token endpoint URLs, credential storage,
  and status-code handling are the fetcher's job by design.
- **The Entra fetcher has never run against Entra.** Its request contract and
  error handling are verified against a mock transport, which proves the code
  does what the documentation says Entra expects, not that Entra agrees. The
  first real tenant will find something; that is what the first run is for.
- **Secrets are held in memory as plain strings.** `TenantConfig` takes the
  client secret directly, so it is the host application's job to source it
  from a vault and to keep it out of tracebacks it prints itself. Certificate
  credentials (`client_assertion`) are not implemented.
