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

The last one is the interesting one, and not because it is a bug. It was closed
as **not planned**, which makes it a documented, deliberate boundary of the
platform rather than something to wait out.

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

The cost shows up in four places.

## 1. The expiry signal is not always 401

RFC 6750 says an expired token should produce `401` with
`WWW-Authenticate: Bearer error="invalid_token"`. Real providers do not all
agree. Microsoft Fabric and Avito are both documented in
[#18517](https://github.com/n8n-io/n8n/issues/18517) as answering **403** for an
expired token.

A refresh triggered only by 401 never fires against those APIs. The workflow
does not recover; it fails until someone touches the credential by hand. And
because the platform does not read `expires_in`, there is no second mechanism to
fall back on.

This is why the status code alone is a bad classifier. `403` can mean "token
expired" or "this token is fine, you just cannot do that": opposite responses,
same number. The reliable signal is the provider's own error body, which is why
that decision belongs wherever the provider's semantics are known, not in
generic transport code.

## 2. The refresh happens after a user-visible failure

Reactive refresh means the *first* call after expiry always fails. In a retried
step that is invisible. In a step that writes something, or a webhook with a
timeout, or a customer-facing action, it is not.

Worse, the recovery path is the least-tested code in the system. It runs once an
hour, in production, usually under load, and often for the first time long after
the workflow was signed off.

## 3. Concurrency multiplies it

Ten parallel branches share one expired token. All ten get rejected. All ten
independently ask the identity provider for a new one.

The provider sees an 10x spike from one client, precisely when that client is
already in a bad state. Entra ID answers `429` with `Retry-After`. If the client
ignores that header and retries on its own backoff schedule, it extends its own
throttling. A refresh storm reliably turns a one-second hiccup into a multi-minute
outage.

The fix is not more retries. It is **single-flight**: the first caller to notice
the stale token takes a lock, fetches once, and everyone else waits and reads the
result. Ten callers, one token request.

The subtlety is that a waiter must re-check the cache after acquiring the lock.
A waiter that fetches as soon as the lock frees turns one stampede into ten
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
