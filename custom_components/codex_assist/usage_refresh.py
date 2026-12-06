"""Account quota polling with an entry's owned credentials. It never starts reauth."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Protocol

import httpx
from homeassistant.helpers.httpx_client import get_async_client

from .codex_auth import CodexAuthClient, CodexAuthTemporaryError, CodexReauthRequiredError
from .codex_client import codex_headers
from .codex_runtime import runtime_token_coordinator
from .codex_usage import CodexQuotaSnapshot, UsageFetchError, parse_wham_usage_payload

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant

CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"


class AsyncGetClient(Protocol):
    async def get(self, url: str, **kwargs: Any) -> Any: ...


async def fetch_codex_usage(
    *, http_client: AsyncGetClient, access_token: str
) -> CodexQuotaSnapshot:
    """Return the account's quota, or raise a classified ``UsageFetchError``."""
    try:
        response = await http_client.get(
            CODEX_USAGE_URL,
            headers={**codex_headers(access_token), "Accept": "application/json"},
            timeout=10,
        )
    except httpx.HTTPError as err:
        raise UsageFetchError("unavailable") from err
    if response.status_code == 401:
        raise UsageFetchError("authentication")
    if response.status_code == 429:
        raise UsageFetchError("rate_limited")
    if response.status_code != 200:
        raise UsageFetchError("unavailable")
    try:
        payload = response.json()
    except ValueError as err:
        raise UsageFetchError("invalid_response") from err
    return parse_wham_usage_payload(payload)


async def async_refresh_entry_usage(
    hass: HomeAssistant, entry: ConfigEntry
) -> CodexQuotaSnapshot:
    coordinator = runtime_token_coordinator(entry)
    http_client = get_async_client(hass)
    auth_client = CodexAuthClient(http_client=http_client)

    def update(data: dict) -> None:
        hass.config_entries.async_update_entry(entry, data=data)

    async def fetch() -> CodexQuotaSnapshot:
        try:
            tokens = await coordinator.resolve(
                lambda: entry.data,
                auth_client=auth_client,
                async_update_entry_data=update,
            )
            try:
                return await fetch_codex_usage(
                    http_client=http_client, access_token=tokens.access_token
                )
            except UsageFetchError as err:
                if err.reason != "authentication":
                    raise
            tokens = await coordinator.refresh_after_rejection(
                lambda: entry.data,
                rejected_tokens=tokens,
                auth_client=auth_client,
                async_update_entry_data=update,
            )
            return await fetch_codex_usage(
                http_client=http_client, access_token=tokens.access_token
            )
        except CodexReauthRequiredError as err:
            raise UsageFetchError("authentication") from err
        except CodexAuthTemporaryError as err:
            raise UsageFetchError("unavailable") from err

    return await coordinator.usage_tracker.async_refresh_quota(fetch)
