# Reactive token refresh, and why workflows break an hour in

A note on a specific design trade-off in OAuth2 client-credentials handling, the
failure modes it produces, and what the alternative costs. Written from the n8n
side because that is where it is best documented, but the trade-off is not
specific to n8n, since most workflow platforms make the same choice.

---

## The symptom

A workflow authenticates against a corporate API. It runs. It keeps running.
Roughly an hour later it starts failing, and the error is rarely "your token
expired". It is a 401, or a 403, or a 422 that mentions nothing about auth.
Re-saving the credential fixes it. For an hour.

This is reported often enough to be a genre. A few examples, all now closed:

- [#16857](https://github.com/n8n-io/n8n/issues/16857): generic OAuth2 client
  credentials in the HTTP Request node returning a misleading HTTP 422, while
  the same call with a manually fetched token succeeds
- [#17450](https://github.com/n8n-io/n8n/issues/17450): token expires after
  ~1 hour on n8n Cloud, the expired token keeps being sent, API answers 403
  (closed as a duplicate of the above)
- [#18517](https://github.com/n8n-io/n8n/issues/18517): refresh never fires
  because the API signals expiry with 403 instead of 401

Reading closed issues tells you what people reported, not what the platform does
today. So I measured it.

## Two ways to refresh a token

**Reactive.** Send the token. If the response says unauthorized, fetch a new
token and retry. The refresh is triggered by a failure.

**Proactive.** Record when the token expires, using the `expires_in` the
identity provider returned. Before using it, check the clock. If it is close to
expiry, refresh first. The failure never happens.

Reactive is the simpler design and it has a real argument behind it: it needs no
clock, no bookkeeping, and it is correct even when the provider revokes a token
early. That last property matters, because proactive refresh alone cannot detect a
token that stopped working before its stated lifetime.

## What n8n actually does, measured

Test rig: n8n 2.35.7 in Docker, a community credential using `preAuthentication`
with an `expirable` token, and an instrumented fake identity provider issuing
60-second tokens and logging every request.

Three findings, one of which contradicts what the issue list suggests.

**Refresh is reactive, confirmed.** Across four expiry cycles n8n never read
`expires_in`. It sent the stale token, took the rejection, then refreshed. In one
cycle the token had been expired for 8.7 seconds and in another for 125 seconds;
the behaviour was identical. The token's stated lifetime plays no part in the
decision.

**The retry is transparent.** This is the part the issue reports do not convey:

```
[t+1023.2s] API    tok-1 EXPIRED  -> 401
[t+1023.2s] TOKEN  #2 issued, expires_in=60
[t+1023.3s] API    tok-2 valid    -> 200
```

One hundred milliseconds from rejection to success. n8n refreshed and replayed
the request on its own. From the workflow's point of view, nothing failed. Any
claim that reactive refresh causes a visible failure on every expiry does not
survive contact with the current version.

**403 is handled.** On 2.35.7 a 403 triggers refresh exactly as a 401 does.
[#18517](https://github.com/n8n-io/n8n/issues/18517) was closed as *not planned*,
but the behaviour it asked for is present. Treat that issue as historical.

So the honest position is narrower than the issue list implies: reactive refresh
in n8n is not broken, and for a single sequential caller it is nearly free. The
cost shows up elsewhere.

## 1. A wasted round trip, and an untested path

Every expiry cycle spends one guaranteed rejection before recovering. On a
workflow that runs every few minutes, that is invisible. On a high-frequency one
it is a steady trickle of failed calls against an API that may well be counting
them, and some providers rate-limit on error volume.

The larger cost is that the recovery path is the least-exercised code involved.
It runs once per token lifetime, in production, and often for the first time long
after the workflow was signed off. If the replay itself fails, for a network blip
or a slow provider, there is no second line of defence, because nothing was
tracking expiry to begin with.

## 2. The status code is a poor classifier

`403` can mean "your token expired" or "your token is fine, you just cannot do
that". Opposite conditions, same number. A refresh keyed on status codes fires on
both: harmless in the first case, a pointless extra token request in the second.

The reliable signal is the provider's own error body, which is why that decision
belongs wherever the provider's semantics are known rather than in generic
transport code. Tracking expiry sidesteps the question for the common case, since
the refresh happens before any status code is involved.

## 3. Concurrency, measured: there is no single-flight

Same rig, one HTTP Request node fed seven items, 20-second tokens.

**Cold cache, no expiry involved.** Seven items, seven separate token requests
inside the same tenth of a second:

```
[t+382.3s] TOKEN #1 issued, expires_in=20
[t+382.3s] TOKEN #2 issued, expires_in=20
   ... #3 #4 #5 #6 ...
[t+382.3s] TOKEN #7 issued, expires_in=20
[t+382.4s] API tok-1 valid -> 200
   ... each item using its own token ...
```

This is the part worth sitting with. No token had expired. The node simply
started with an empty cache and asked the identity provider seven times. The
stampede is not an hourly expiry event, it is every cold start, scaled by item
count.

**Six of those seven tokens were orphaned immediately.** On the next execution
all seven items send `tok-7`:

```
[t+438.3s] API tok-7 EXPIRED 36.0s ago -> 401   (all seven items)
```

The seven concurrent `preAuthentication` results were written to one stored
credential and the last writer won. Tokens 1 through 6 were issued, paid for in
latency and provider quota, and discarded. That is not only a missing
single-flight, it is a write race on the credential store.

**After expiry, the storm repeats.** Seven rejections produced eight token
requests in under 200 ms. (Seven items, eight tokens: the extra one is
unexplained, and I would rather record that than tidy it away.)

Against a fake provider this is free. Against Entra ID it is eight token requests
from one client in a fifth of a second, which is what `429` with `Retry-After`
exists for, and a client that answers a throttle by retrying on its own schedule
extends the throttle it is already under.

The guard is **single-flight**: the first caller to notice the missing or stale
token takes a lock, fetches once, and everyone else waits and reads the result.
Seven callers, one token request.

The subtlety is that a waiter must re-check the cache after acquiring the lock. A
waiter that fetches as soon as the lock frees turns one stampede into seven
*sequential* refreshes, strictly worse than having no lock at all.

## 4. Multi-tenant multiplies the credentials

One workflow serving forty client tenants needs forty tokens. Modeled as forty
stored credentials, everything above happens forty times, and the blast radius
of a slow identity provider is every tenant at once rather than the one affected.

Token state keyed by tenant, behind one credential, gives you per-tenant locks
for free: tenant A's identity provider hanging does not stall tenant B.

## What proactive refresh actually requires

Less than it sounds like. The state is a token, an expiry timestamp, and a lock,
per tenant.

Three details are worth getting right:

**Refresh early, not on time.** A token with two seconds left is useless for a
call that takes three. A safety margin (30 seconds is a reasonable default)
covers the round trip of the call the token is for, the exchange latency itself,
and drift between your clock and the provider's.

**Use a monotonic clock.** Expiry tracked against wall-clock time can be moved by
an NTP correction or a VM resume, and an expired token can look valid again.
Monotonic time only ever moves forward.

**Honour `Retry-After` over your own backoff.** When the provider says it is
throttling you for seventeen seconds, guessing shorter extends the throttle. And
when it asks for longer than you are willing to hold a caller, the right move is
to surface the error, not to retry early.

```python
def _is_stale(self, entry: _Entry) -> bool:
    # Refresh early. A token with 2s left is useless for a call that takes
    # 3s, and the IdP's clock is not exactly ours. monotonic() is used so
    # an NTP correction or a VM resume cannot make a token look valid again.
    return time.monotonic() >= entry.expires_at - self._skew
```

## What this does not fix

Proactive refresh removes the scheduled failure. It does not remove every
failure, and a design that claims otherwise is hiding something:

- **Early revocation still happens.** Credentials get rotated, tenants get
  disabled, admins revoke consent. The token is inside its stated lifetime and
  no longer works. You still need a path that invalidates a cached token when
  the resource server rejects it. Proactive refresh and reactive invalidation
  are complements, not alternatives.
- **Per-process state does not survive scale-out.** Ten replicas mean ten token
  exchanges rather than one. A shared cache fixes that and introduces a network
  hop, a serialization format, and its own failure mode. Often not worth it.
- **A cache with no eviction is a leak.** Fine for a fixed tenant list; a system
  that mints short-lived tenants will grow memory until restart.
- **None of this makes a badly scoped token work.** On Entra ID's v2.0 endpoint,
  client credentials require the `/.default` scope; a delegated scope fails with
  `invalid_scope` no matter how well you cache the result.

## A working reference

The behaviour described here is implemented and tested in
[tenant-token-cache](https://github.com/DylanId4/tenant-token-cache): around
100 lines of standard library, with the concurrency, clock-skew, throttling and
tenant-isolation cases covered by runnable checks. The README is explicit about
what it does not do.

---

*Dylan Torres. Integrations and enterprise authentication.*
