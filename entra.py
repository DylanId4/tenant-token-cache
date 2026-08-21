"""Entra ID (Azure AD) client-credentials fetcher for TokenCache.

This is *an* example of a fetcher, not the only shape one can take. It needs
httpx; the cache in token_cache.py deliberately does not.

    tenants = {"acme": TenantConfig(tenant_id="...", client_id="...", client_secret="...")}
    async with httpx.AsyncClient(timeout=10) as client:
        cache = TokenCache(EntraFetcher(tenants, client))
        token = await cache.get_token("acme")
"""

import httpx
from dataclasses import dataclass
from typing import Mapping

from token_cache import RetryableError

AUTHORITY = "https://login.microsoftonline.com"

# OAuth2 error codes that mean "try again", regardless of the status code
# Entra pairs them with. Everything else is a configuration or credential
# problem that will fail identically on the next attempt.
_RETRYABLE_CODES = frozenset({"temporarily_unavailable", "server_error"})


class EntraAuthError(Exception):
    """Permanent failure: bad credentials, wrong scope, missing consent."""


@dataclass(frozen=True)
class TenantConfig:
    tenant_id: str
    client_id: str
    client_secret: str
    # /.default is required for client credentials on the v2.0 endpoint: Entra
    # issues the application permissions already consented for the app, and
    # rejects per-call delegated scopes with invalid_scope.
    scope: str = "https://graph.microsoft.com/.default"


class EntraFetcher:
    def __init__(
        self,
        tenants: Mapping[str, TenantConfig],
        client: httpx.AsyncClient,
        *,
        authority: str = AUTHORITY,
    ):
        self._tenants = tenants
        self._client = client
        self._authority = authority.rstrip("/")

    async def __call__(self, tenant: str) -> tuple[str, int]:
        config = self._tenants[tenant]
        url = f"{self._authority}/{config.tenant_id}/oauth2/v2.0/token"
        form = {
            "grant_type": "client_credentials",
            "client_id": config.client_id,
            "client_secret": config.client_secret,
            "scope": config.scope,
        }

        try:
            response = await self._client.post(url, data=form)
        except httpx.TransportError as exc:
            # Covers timeouts, connection resets and DNS failures. The request
            # body is never included in httpx's message, so the secret cannot
            # reach a log through this path.
            raise RetryableError(f"token endpoint unreachable for {tenant!r}") from exc

        if response.status_code == 429:
            raise RetryableError(
                f"throttled by Entra for {tenant!r}",
                retry_after=_retry_after_seconds(response),
            )
        if response.status_code >= 500:
            raise RetryableError(
                f"Entra returned {response.status_code} for {tenant!r}"
            )

        if response.status_code >= 400:
            code, description = _error_detail(response)
            if code in _RETRYABLE_CODES:
                raise RetryableError(f"Entra is unavailable for {tenant!r}: {code}")
            # Deliberately reports the tenant key and Entra's own description,
            # never the request that produced it.
            raise EntraAuthError(f"{tenant!r}: {code}: {description}")

        payload = response.json()
        return payload["access_token"], int(payload["expires_in"])


def _retry_after_seconds(response: httpx.Response) -> float | None:
    """Entra sends Retry-After in whole seconds. The HTTP-date form is legal
    but unused here, so anything unparseable falls back to our own backoff."""
    raw = response.headers.get("Retry-After")
    try:
        return float(raw)
    except (TypeError, ValueError):
        return None


def _error_detail(response: httpx.Response) -> tuple[str, str]:
    try:
        payload = response.json()
    except ValueError:
        return f"http_{response.status_code}", response.text[:200]
    # Entra's error_description is multi-line (message, timestamp, trace and
    # correlation ids). Only the first line is useful in an exception; the rest
    # belongs in a log if the caller wants it.
    description = payload.get("error_description") or ""
    first_line = description.splitlines()[0] if description.strip() else ""
    return (
        payload.get("error") or f"http_{response.status_code}",
        first_line[:200],
    )
