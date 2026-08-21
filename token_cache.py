"""Multi-tenant OAuth2 client-credentials token cache.

Stdlib only. The HTTP call is injected, so the cache logic can be tested
without a network and works with whatever client the host app already uses.
"""

import asyncio
import random
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

# A fetcher performs one client-credentials exchange for a tenant and returns
# (access_token, expires_in_seconds).
Fetcher = Callable[[str], Awaitable[tuple[str, int]]]


class RetryableError(Exception):
    """Transient failure (5xx, timeout, 429). Anything else is not retried.

    Deciding this in the fetcher keeps HTTP status semantics out of the cache:
    retrying a 401 just burns time and can lock the client credentials.

    `retry_after` carries a delay the server asked for (the Retry-After header
    on a 429). It wins over our own backoff: the IdP knows how long it intends
    to throttle us, and coming back earlier only extends it.
    """

    def __init__(self, *args, retry_after: float | None = None):
        super().__init__(*args)
        self.retry_after = retry_after


@dataclass
class _Entry:
    token: str
    expires_at: float  # monotonic clock, not wall clock


class TokenCache:
    def __init__(
        self,
        fetcher: Fetcher,
        *,
        skew_seconds: float = 30.0,
        max_retries: int = 3,
        base_delay: float = 0.5,
        max_delay: float = 8.0,
    ):
        self._fetch = fetcher
        self._skew = skew_seconds
        self._max_retries = max_retries
        self._base_delay = base_delay
        self._max_delay = max_delay
        self._entries: dict[str, _Entry] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    async def get_token(self, tenant: str) -> str:
        entry = self._entries.get(tenant)
        if entry and not self._is_stale(entry):
            return entry.token

        # Per-tenant lock, not a global one: a slow or dead IdP for tenant A
        # must not stall tenant B. Creating the lock needs no guard of its own
        # because there is no await between the lookup and the insert, so the
        # event loop cannot interleave another coroutine here.
        lock = self._locks.get(tenant)
        if lock is None:
            lock = self._locks[tenant] = asyncio.Lock()

        async with lock:
            # Re-check under the lock: while we waited, whoever held it has
            # almost certainly refreshed already. This is what collapses N
            # concurrent callers into a single token request.
            entry = self._entries.get(tenant)
            if entry and not self._is_stale(entry):
                return entry.token

            token, expires_in = await self._fetch_with_retry(tenant)
            self._entries[tenant] = _Entry(token, time.monotonic() + expires_in)
            return token

    def invalidate(self, tenant: str) -> None:
        """Drop a cached token that the resource server rejected.

        A token can stop working before it expires (revoked, credentials
        rotated, tenant disabled). Without this the cache keeps serving it
        until expiry and every call 401s.
        """
        self._entries.pop(tenant, None)

    def _is_stale(self, entry: _Entry) -> bool:
        # Refresh early. A token with 2s left is useless for a call that takes
        # 3s, and the IdP's clock is not exactly ours. monotonic() is used so
        # an NTP correction or a VM resume cannot make a token look valid again.
        return time.monotonic() >= entry.expires_at - self._skew

    async def _fetch_with_retry(self, tenant: str) -> tuple[str, int]:
        delay = self._base_delay
        for remaining in range(self._max_retries, -1, -1):
            try:
                return await self._fetch(tenant)
            except RetryableError as exc:
                if not remaining:
                    raise
                if exc.retry_after is None:
                    # Full jitter: N clients that failed together would
                    # otherwise retry together and knock over an IdP that is
                    # coming back up.
                    wait = random.uniform(0, min(delay, self._max_delay))
                elif exc.retry_after > self._max_delay:
                    # Longer than we are willing to hold a caller. Retrying
                    # sooner than asked would just extend the throttle, so
                    # surface it and let the caller decide.
                    raise
                else:
                    wait = exc.retry_after
                await asyncio.sleep(wait)
                delay *= 2
