"""Self-check for TokenCache. Run: python test_token_cache.py

No test framework on purpose: plain asserts, stdlib only, so anyone can run
it without installing anything.
"""

import asyncio
import time

from token_cache import RetryableError, TokenCache


class FakeIdP:
    """Counts exchanges so tests can assert how many actually happened."""

    def __init__(self, *, latency=0.0, fail_times=0, error=RetryableError):
        self.calls: dict[str, int] = {}
        self.latency = latency
        self.fail_times = fail_times
        self.error = error
        self._issued = 0

    async def fetch(self, tenant: str) -> tuple[str, int]:
        self.calls[tenant] = self.calls.get(tenant, 0) + 1
        if self.latency:
            await asyncio.sleep(self.latency)
        if self.fail_times > 0:
            self.fail_times -= 1
            raise self.error("simulated failure")
        self._issued += 1
        return f"token-{tenant}-{self._issued}", 3600


async def test_concurrent_callers_trigger_one_exchange():
    idp = FakeIdP(latency=0.1)
    cache = TokenCache(idp.fetch)

    started = time.monotonic()
    tokens = await asyncio.gather(*(cache.get_token("acme") for _ in range(50)))
    elapsed = time.monotonic() - started

    assert idp.calls["acme"] == 1, f"expected 1 exchange, got {idp.calls['acme']}"
    assert len(set(tokens)) == 1, "all callers must receive the same token"
    # 50 serialized calls would take ~5s; collapsing them keeps it near one.
    assert elapsed < 0.5, f"callers were serialized: {elapsed:.2f}s"
    return f"50 concurrent callers -> {idp.calls['acme']} exchange, {elapsed*1000:.0f}ms"


async def test_tokens_are_isolated_per_tenant():
    idp = FakeIdP()
    cache = TokenCache(idp.fetch)

    a = await cache.get_token("tenant-a")
    b = await cache.get_token("tenant-b")

    assert a != b, "tenants must never share a token"
    assert idp.calls == {"tenant-a": 1, "tenant-b": 1}
    assert await cache.get_token("tenant-a") == a, "second call must hit the cache"
    assert idp.calls["tenant-a"] == 1
    return "two tenants -> separate tokens, one exchange each"


async def test_token_is_refreshed_before_it_expires():
    idp = FakeIdP()
    # skew larger than the token lifetime => every read is already stale.
    cache = TokenCache(idp.fetch, skew_seconds=3700)

    first = await cache.get_token("acme")
    second = await cache.get_token("acme")

    assert first != second, "a token inside the skew window must be replaced"
    assert idp.calls["acme"] == 2
    return "token inside skew window -> refreshed, not served"


async def test_transient_failures_are_retried():
    idp = FakeIdP(fail_times=2)
    cache = TokenCache(idp.fetch, base_delay=0.01)

    token = await cache.get_token("acme")

    assert token, "should recover after transient failures"
    assert idp.calls["acme"] == 3, f"expected 3 attempts, got {idp.calls['acme']}"
    return "2 transient failures -> recovered on attempt 3"


async def test_permanent_failures_are_not_retried():
    idp = FakeIdP(fail_times=1, error=ValueError)
    cache = TokenCache(idp.fetch, base_delay=0.01)

    try:
        await cache.get_token("acme")
    except ValueError:
        pass
    else:
        raise AssertionError("a non-retryable error must propagate")

    assert idp.calls["acme"] == 1, "bad credentials must not be retried"
    return "non-retryable error -> surfaced after 1 attempt"


async def test_retries_stop_at_the_limit():
    idp = FakeIdP(fail_times=99)
    cache = TokenCache(idp.fetch, max_retries=2, base_delay=0.01)

    try:
        await cache.get_token("acme")
    except RetryableError:
        pass
    else:
        raise AssertionError("should give up once retries are exhausted")

    assert idp.calls["acme"] == 3, f"expected 1 try + 2 retries, got {idp.calls['acme']}"
    return "exhausted retries -> raises after 1 try + 2 retries"


async def test_server_supplied_delay_overrides_our_backoff():
    attempts = 0

    async def fetch(tenant):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RetryableError("throttled", retry_after=0.15)
        return "token", 3600

    # base_delay is tiny, so jitter alone would retry almost immediately.
    # Waiting ~150ms is only explainable by the server's Retry-After.
    cache = TokenCache(fetch, base_delay=0.001, max_delay=5)

    started = time.monotonic()
    await cache.get_token("acme")
    elapsed = time.monotonic() - started

    assert elapsed >= 0.15, f"Retry-After ignored, waited only {elapsed*1000:.0f}ms"
    assert attempts == 2
    return f"Retry-After 150ms -> honoured ({elapsed*1000:.0f}ms), not jittered"


async def test_a_long_throttle_is_surfaced_instead_of_retried_early():
    attempts = 0

    async def always_throttled(tenant):
        nonlocal attempts
        attempts += 1
        raise RetryableError("throttled for a minute", retry_after=60)

    cache = TokenCache(always_throttled, max_retries=3, max_delay=5)

    started = time.monotonic()
    try:
        await cache.get_token("acme")
    except RetryableError:
        pass
    else:
        raise AssertionError("should surface a throttle longer than max_delay")
    elapsed = time.monotonic() - started

    assert elapsed < 0.05, f"should not have slept at all, slept {elapsed:.2f}s"
    assert attempts == 1, "must not retry earlier than the IdP asked"
    return "Retry-After 60s > max_delay -> raised immediately, no early retry"


async def test_one_failing_tenant_does_not_block_another():
    async def fetch(tenant):
        if tenant == "broken":
            await asyncio.sleep(0.3)
            raise RetryableError("IdP down for this tenant")
        return f"token-{tenant}", 3600

    cache = TokenCache(fetch, max_retries=0)
    started = time.monotonic()

    async def healthy_with_timing():
        # Timed inside the task: gather() only returns once the slow tenant is
        # done too, so an elapsed time measured around gather() would prove
        # nothing about isolation.
        token = await cache.get_token("healthy")
        return token, time.monotonic() - started

    broken, healthy = await asyncio.gather(
        cache.get_token("broken"),
        healthy_with_timing(),
        return_exceptions=True,
    )

    assert isinstance(broken, RetryableError), "failing tenant should raise"
    healthy_token, healthy_elapsed = healthy
    assert healthy_token == "token-healthy", "healthy tenant should be unaffected"
    assert healthy_elapsed < 0.1, f"healthy tenant waited on the broken one: {healthy_elapsed:.2f}s"
    return f"failing tenant -> isolated, healthy tenant served in {healthy_elapsed*1000:.0f}ms"


async def test_invalidate_forces_a_new_exchange():
    idp = FakeIdP()
    cache = TokenCache(idp.fetch)

    first = await cache.get_token("acme")
    cache.invalidate("acme")
    second = await cache.get_token("acme")

    assert first != second, "invalidated token must not be served again"
    assert idp.calls["acme"] == 2
    return "rejected token -> invalidate forces a fresh exchange"


async def main():
    tests = [
        test_concurrent_callers_trigger_one_exchange,
        test_tokens_are_isolated_per_tenant,
        test_token_is_refreshed_before_it_expires,
        test_transient_failures_are_retried,
        test_permanent_failures_are_not_retried,
        test_retries_stop_at_the_limit,
        test_server_supplied_delay_overrides_our_backoff,
        test_a_long_throttle_is_surfaced_instead_of_retried_early,
        test_one_failing_tenant_does_not_block_another,
        test_invalidate_forces_a_new_exchange,
    ]
    for test in tests:
        print(f"  PASS  {await test()}")
    print(f"\n{len(tests)} checks passed.")


if __name__ == "__main__":
    asyncio.run(main())
