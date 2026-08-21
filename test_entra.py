"""Self-check for the Entra ID fetcher. Run: python test_entra.py

Uses httpx.MockTransport, so every HTTP behaviour below is exercised for real
by httpx -- request building, status handling, header parsing -- without a
tenant, a secret, or a network. What is NOT covered here is whether Entra
itself behaves as documented; that needs a sandbox tenant.
"""

import asyncio
from urllib.parse import parse_qs

import httpx

from entra import AUTHORITY, EntraAuthError, EntraFetcher, TenantConfig
from token_cache import RetryableError, TokenCache

TENANTS = {
    "acme": TenantConfig(
        tenant_id="11111111-2222-3333-4444-555555555555",
        client_id="app-id",
        client_secret="s3cr3t-do-not-log",
    )
}


def fetcher_for(handler) -> tuple[EntraFetcher, list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(recording))
    return EntraFetcher(TENANTS, client), seen


def ok(_request):
    return httpx.Response(200, json={"access_token": "at-1", "expires_in": 3599})


async def test_request_matches_the_v2_client_credentials_contract():
    fetch, seen = fetcher_for(ok)

    token, expires_in = await fetch("acme")

    assert (token, expires_in) == ("at-1", 3599)
    request = seen[0]
    assert str(request.url) == f"{AUTHORITY}/{TENANTS['acme'].tenant_id}/oauth2/v2.0/token"
    form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
    assert form["grant_type"] == "client_credentials"
    assert form["client_id"] == "app-id"
    # The /.default suffix is the whole reason client credentials work on v2.0.
    assert form["scope"].endswith("/.default")
    return "v2.0 token request -> correct URL, grant_type and /.default scope"


async def test_throttling_is_retryable_and_carries_retry_after():
    fetch, _ = fetcher_for(
        lambda r: httpx.Response(429, headers={"Retry-After": "17"}, json={"error": "throttled"})
    )

    try:
        await fetch("acme")
    except RetryableError as exc:
        assert exc.retry_after == 17.0, f"expected 17s, got {exc.retry_after}"
    else:
        raise AssertionError("429 must be retryable")
    return "429 -> retryable, Retry-After propagated as 17s"


async def test_server_errors_are_retryable():
    fetch, _ = fetcher_for(lambda r: httpx.Response(503))

    try:
        await fetch("acme")
    except RetryableError as exc:
        assert exc.retry_after is None, "no Retry-After header means our own backoff"
    else:
        raise AssertionError("503 must be retryable")
    return "503 -> retryable, falls back to local backoff"


async def test_bad_credentials_are_permanent():
    fetch, seen = fetcher_for(
        lambda r: httpx.Response(
            401,
            json={
                "error": "invalid_client",
                "error_description": "AADSTS7000215: Invalid client secret provided.\r\nTrace ID: abc",
            },
        )
    )

    try:
        await fetch("acme")
    except EntraAuthError as exc:
        message = str(exc)
        assert "invalid_client" in message
        assert "AADSTS7000215" in message, "the Entra code is what makes this diagnosable"
        assert "Trace ID" not in message, "only the first line belongs in the exception"
    else:
        raise AssertionError("invalid_client must not be retried")

    assert len(seen) == 1
    return "invalid_client -> permanent, first line of the AADSTS message kept"


async def test_temporarily_unavailable_is_retryable_despite_4xx():
    fetch, _ = fetcher_for(
        lambda r: httpx.Response(400, json={"error": "temporarily_unavailable"})
    )

    try:
        await fetch("acme")
    except RetryableError:
        pass
    else:
        raise AssertionError("temporarily_unavailable is transient even on a 400")
    return "400 temporarily_unavailable -> retryable (status alone is not enough)"


async def test_empty_error_description_does_not_crash():
    fetch, _ = fetcher_for(lambda r: httpx.Response(400, json={"error": "invalid_scope"}))

    try:
        await fetch("acme")
    except EntraAuthError as exc:
        assert "invalid_scope" in str(exc)
    else:
        raise AssertionError("should still raise")
    return "error payload without a description -> handled, no IndexError"


async def test_non_json_error_body_does_not_crash():
    fetch, _ = fetcher_for(lambda r: httpx.Response(403, text="<html>blocked by proxy</html>"))

    try:
        await fetch("acme")
    except EntraAuthError as exc:
        assert "http_403" in str(exc)
    else:
        raise AssertionError("should still raise")
    return "non-JSON error body (proxy page) -> handled, no ValueError"


async def test_transport_failures_are_retryable():
    def boom(_request):
        raise httpx.ConnectTimeout("connect timed out")

    fetch, _ = fetcher_for(boom)

    try:
        await fetch("acme")
    except RetryableError:
        pass
    else:
        raise AssertionError("a connect timeout must be retryable")
    return "connect timeout -> retryable"


async def test_the_secret_never_reaches_an_exception():
    secret = TENANTS["acme"].client_secret
    cases = [
        lambda r: httpx.Response(401, json={"error": "invalid_client", "error_description": "bad"}),
        lambda r: httpx.Response(503),
        lambda r: httpx.Response(429, headers={"Retry-After": "1"}),
    ]

    def boom(_request):
        raise httpx.ConnectError("no route to host")

    for handler in [*cases, boom]:
        fetch, _ = fetcher_for(handler)
        try:
            await fetch("acme")
        except Exception as exc:
            chain = []
            current: BaseException | None = exc
            while current is not None:
                chain.append(str(current))
                current = current.__cause__ or current.__context__
            assert secret not in " ".join(chain), f"secret leaked via {type(exc).__name__}"
    return "secret absent from every error path, including chained causes"


async def test_fetcher_composes_with_the_cache():
    calls = 0

    def counting(_request):
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"access_token": f"at-{calls}", "expires_in": 3599})

    fetch, _ = fetcher_for(counting)
    cache = TokenCache(fetch)

    tokens = await asyncio.gather(*(cache.get_token("acme") for _ in range(25)))

    assert calls == 1, f"single-flight broke when wired to the real fetcher: {calls} calls"
    assert set(tokens) == {"at-1"}
    return "25 concurrent callers through EntraFetcher -> 1 HTTP exchange"


async def main():
    tests = [
        test_request_matches_the_v2_client_credentials_contract,
        test_throttling_is_retryable_and_carries_retry_after,
        test_server_errors_are_retryable,
        test_bad_credentials_are_permanent,
        test_temporarily_unavailable_is_retryable_despite_4xx,
        test_empty_error_description_does_not_crash,
        test_non_json_error_body_does_not_crash,
        test_transport_failures_are_retryable,
        test_the_secret_never_reaches_an_exception,
        test_fetcher_composes_with_the_cache,
    ]
    for test in tests:
        print(f"  PASS  {await test()}")
    print(f"\n{len(tests)} checks passed.")


if __name__ == "__main__":
    asyncio.run(main())
