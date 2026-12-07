"""Diagnostic usage sensors, driven through real Assist, AI Task, timers and restore state."""

from __future__ import annotations

import asyncio
import json
from datetime import timedelta

import httpx
import pytest
from codex_entries import codex_entry
from homeassistant.components import ai_task, conversation
from homeassistant.const import EntityCategory
from homeassistant.core import Context, State
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from test_single_entry import auth as auth

try:
    from pytest_homeassistant.common import (
        async_fire_time_changed,
        mock_restore_cache_with_extra_data,
    )
except ImportError:  # Home Assistant 2026.10 and older use the community plugin.
    from pytest_homeassistant_custom_component.common import (
        async_fire_time_changed,
        mock_restore_cache_with_extra_data,
    )

from custom_components.codex_assist import DOMAIN

RESET_AT = 1_767_225_600  # 2026-01-01T00:00:00Z
PRIVATE = ("person@example.invalid", "user-private-id", "account-private-id")
HEADERS = {
    "x-codex-primary-used-percent": "25.5",
    "x-codex-primary-window-minutes": "300",
    "x-codex-primary-reset-at": str(RESET_AT),
    "x-codex-secondary-used-percent": "60",
    "x-codex-secondary-window-minutes": "10080",
    "x-codex-secondary-reset-at": str(RESET_AT + 86400),
    "x-codex-plan-type": "plus",
}
RATE_LIMITS = {
    "type": "codex.rate_limits",
    "rate_limits": {"primary": {"used_percent": 30.0, "window_minutes": 300, "reset_at": RESET_AT}},
}
ANSWER = {"type": "response.output_text.delta", "delta": "Done."}
COMPLETED = {
    "type": "response.completed",
    "response": {
        "status": "completed",
        "usage": {
            "input_tokens": 6300,
            "input_tokens_details": {"cached_tokens": 6100},
            "output_tokens": 40,
            "output_tokens_details": {"reasoning_tokens": 16},
        },
    },
}
WHAM = {
    "user_id": PRIVATE[1],
    "account_id": PRIVATE[2],
    "email": PRIVATE[0],
    "plan_type": "pro",
    "rate_limit": {
        "allowed": True,
        "limit_reached": False,
        "primary_window": {"used_percent": 12, "limit_window_seconds": 18000, "reset_at": RESET_AT},
        "secondary_window": {
            "used_percent": 40, "limit_window_seconds": 604800, "reset_at": RESET_AT + 86400,
        },
    },
    "credits": {"has_credits": True, "unlimited": False, "balance": "12.5"},
    "rate_limit_reset_credits": {"available_count": 2},
    "rate_limit_upsell": {"email": PRIVATE[0]},
}
SENSORS = {
    "primary_usage": "sensor.codex_assist_5_hour_usage",
    "primary_reset": "sensor.codex_assist_5_hour_usage_reset",
    "secondary_usage": "sensor.codex_assist_weekly_usage",
    "secondary_reset": "sensor.codex_assist_weekly_usage_reset",
    "bonus_resets": "sensor.codex_assist_bonus_resets",
    "extra_credits": "sensor.codex_assist_extra_credits",
    "input_tokens": "sensor.codex_assist_input_tokens",
    "cached_input_tokens": "sensor.codex_assist_cached_input_tokens",
    "output_tokens": "sensor.codex_assist_output_tokens",
    "reasoning_tokens": "sensor.codex_assist_reasoning_tokens",
    "cache_hit_rate": "sensor.codex_assist_prompt_cache_hit_rate",
    "requests": "sensor.codex_assist_model_requests",
}


@pytest.fixture
async def backend(monkeypatch):
    """Answer the Codex endpoints; the test queues usage payloads and response statuses."""
    usage_payloads: list[dict] = []
    statuses: list[int] = []
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path == "/backend-api/wham/usage":
            return httpx.Response(200, json=usage_payloads.pop(0))
        assert request.url.path == "/backend-api/codex/responses"
        if statuses and statuses[0] == 429:
            statuses.pop(0)
            return httpx.Response(
                429,
                headers={**HEADERS, "x-codex-primary-used-percent": "100"},
                json={"detail": {"code": "usage_limit_reached", "message": "Limit reached"}},
            )
        events = [RATE_LIMITS, ANSWER, COMPLETED]
        return httpx.Response(
            200,
            headers=HEADERS,
            content="".join(f"data: {json.dumps(event)}\n\n" for event in events),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        for module in ("conversation", "ai_task", "usage_refresh"):
            monkeypatch.setattr(
                f"custom_components.codex_assist.{module}.get_async_client", lambda hass: client
            )
        yield usage_payloads, statuses, paths


async def _load(hass, *, enable_credits: bool = False):
    assert await async_setup_component(hass, "homeassistant", {})
    entry = codex_entry(
        # Non-expiring synthetic credential: real coordination, no auth HTTP.
        {"access_token": "test-access-token", "refresh_token": "test-refresh-token"}
    )
    entry.add_to_hass(hass)
    if enable_credits:
        er.async_get(hass).async_get_or_create(
            "sensor", DOMAIN, f"{entry.entry_id}_extra_credits", config_entry=entry,
            suggested_object_id="codex_assist_extra_credits",
        )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


@pytest.fixture
async def entry(hass):
    return await _load(hass)


def _state(hass, key):
    return hass.states.get(SENSORS[key]).state


async def _converse(hass, expected="Done."):
    result = await conversation.async_converse(
        hass, "Say done.", None, Context(), agent_id="conversation.codex_assist"
    )
    assert result.response.speech["plain"]["speech"] == expected


async def _poll(hass):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=5))
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_sensors_belong_to_one_diagnostic_account_device(hass, entry, backend):
    entity_registry = er.async_get(hass)
    rows = {
        row.unique_id: row
        for row in er.async_entries_for_config_entry(entity_registry, entry.entry_id)
        if row.domain == "sensor"
    }
    assert set(rows) == {f"{entry.entry_id}_{key}" for key in SENSORS}
    assert {row.entity_id for row in rows.values()} == set(SENSORS.values())
    assert {row.entity_category for row in rows.values()} == {EntityCategory.DIAGNOSTIC}
    (device_id,) = {row.device_id for row in rows.values()}
    device = dr.async_get(hass).async_get(device_id)
    assert device.identifiers == {(DOMAIN, entry.entry_id)}
    assert device.name == "Codex Assist"
    assert device.entry_type is dr.DeviceEntryType.SERVICE
    credits = rows[f"{entry.entry_id}_extra_credits"]
    assert credits.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    assert hass.states.get(SENSORS["extra_credits"]) is None
    assert _state(hass, "primary_usage") == "unknown"
    assert _state(hass, "input_tokens") == "0"
    assert _state(hass, "cache_hit_rate") == "unknown"
    _usage, _statuses, paths = backend
    assert paths == []


async def test_assist_and_ai_task_requests_update_quota_and_token_sensors(hass, entry, backend):
    await _converse(hass)
    result = await ai_task.async_generate_data(
        hass, task_name="Test", instructions="Say done.",
        entity_id="ai_task.codex_assist_ai_task",
    )
    assert result.data == "Done."

    assert _state(hass, "input_tokens") == "12600"
    assert _state(hass, "cached_input_tokens") == "12200"
    assert _state(hass, "output_tokens") == "80"
    assert _state(hass, "reasoning_tokens") == "32"
    assert _state(hass, "requests") == "2"
    assert float(_state(hass, "cache_hit_rate")) == 96.8
    # The stream's codex.rate_limits event follows, and overrides, the response headers.
    primary = hass.states.get(SENSORS["primary_usage"])
    assert float(primary.state) == 30.0
    assert primary.attributes["remaining_percent"] == 70.0
    assert primary.attributes["window_minutes"] == 300
    assert primary.attributes["plan_type"] == "plus"
    assert float(_state(hass, "secondary_usage")) == 60.0
    assert _state(hass, "primary_reset") == "2026-01-01T00:00:00+00:00"
    assert _state(hass, "secondary_reset") == "2026-01-02T00:00:00+00:00"
    assert _state(hass, "bonus_resets") == "unknown"


async def test_rate_limited_request_reports_the_exhausted_window(hass, entry, backend):
    _usage, statuses, _paths = backend
    statuses.append(429)
    await _converse(
        hass, "Codex Assist cannot process this request because of an account or usage limit."
    )
    assert float(_state(hass, "primary_usage")) == 100.0
    assert _state(hass, "primary_reset") == "2026-01-01T00:00:00+00:00"
    assert _state(hass, "requests") == "0"


async def test_polling_reports_account_quota_without_identity(hass, backend):
    usage_payloads, _statuses, paths = backend
    entry = await _load(hass, enable_credits=True)
    await _converse(hass)
    usage_payloads.append(WHAM)
    await _poll(hass)

    assert paths[-1] == "/backend-api/wham/usage"
    assert _state(hass, "bonus_resets") == "2"
    assert float(_state(hass, "secondary_usage")) == 40.0
    assert float(_state(hass, "primary_usage")) == 12.0
    primary = hass.states.get(SENSORS["primary_usage"])
    assert primary.attributes == {
        **primary.attributes,
        "allowed": True,
        "limit_reached": False,
        "plan_type": "pro",
    }
    credits = hass.states.get(SENSORS["extra_credits"])
    assert float(credits.state) == 12.5
    assert credits.attributes["has_credits"] is True
    assert credits.attributes["unlimited"] is False
    # Token totals are local; a poll does not change them.
    assert _state(hass, "input_tokens") == "6300"
    entity_ids = {
        row.entity_id
        for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    }
    for entity_id in entity_ids:
        state = hass.states.get(entity_id)
        assert not any(private in str(state.as_dict()) for private in PRIVATE)

    # The next poll is not due until the poll interval has passed.
    await _poll(hass)
    assert paths.count("/backend-api/wham/usage") == 1


async def test_counters_continue_after_restart_and_survive_reload_once(hass, backend):
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(SENSORS["input_tokens"], "1000"),
                {"native_value": 1000, "native_unit_of_measurement": "tokens"},
            ),
            (
                State(SENSORS["requests"], "4"),
                {"native_value": 4, "native_unit_of_measurement": "requests"},
            ),
        ],
    )
    entry = await _load(hass)
    assert _state(hass, "input_tokens") == "1000"
    assert _state(hass, "requests") == "4"
    await _converse(hass)
    assert _state(hass, "input_tokens") == "7300"
    assert _state(hass, "requests") == "5"

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _state(hass, "input_tokens") == "7300"
    assert _state(hass, "requests") == "5"
    assert _state(hass, "output_tokens") == "40"
    await _converse(hass)
    assert _state(hass, "input_tokens") == "13600"
    assert _state(hass, "requests") == "6"


async def test_reauth_clears_the_previous_accounts_quota_but_keeps_token_totals(
    hass, entry, backend, auth
):
    usage_payloads, _statuses, paths = backend
    await _converse(hass)
    usage_payloads.append(WHAM)
    await _poll(hass)
    assert _state(hass, "bonus_resets") == "2"

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "reauth", "entry_id": entry.entry_id}, data=entry.data
    )
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input={})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input={})
    await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"

    for key in ("primary_usage", "primary_reset", "secondary_usage", "bonus_resets"):
        assert _state(hass, key) == "unknown"
    assert _state(hass, "input_tokens") == "6300"
    assert _state(hass, "requests") == "1"

    # The new sign-in polls at the next check instead of waiting out the old interval.
    usage_payloads.append({**WHAM, "rate_limit_reset_credits": {"available_count": 0}})
    await _poll(hass)
    assert paths.count("/backend-api/wham/usage") == 2
    assert _state(hass, "bonus_resets") == "0"


async def test_in_flight_stream_does_not_repopulate_quota_after_reauth(
    hass, entry, monkeypatch, auth
):
    started = asyncio.Event()
    release = asyncio.Event()

    class _DelayedStream(httpx.AsyncByteStream):
        def __init__(self) -> None:
            self._chunks = iter(
                f"data: {json.dumps(event)}\n\n".encode()
                for event in (RATE_LIMITS, ANSWER, COMPLETED)
            )
            self._released = False

        def __aiter__(self):
            return self

        async def __anext__(self) -> bytes:
            if not self._released:
                started.set()
                await asyncio.wait_for(release.wait(), timeout=5)
                self._released = True
            try:
                return next(self._chunks)
            except StopIteration:
                raise StopAsyncIteration from None

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/backend-api/codex/responses"
        return httpx.Response(200, headers=HEADERS, stream=_DelayedStream())

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        monkeypatch.setattr(
            "custom_components.codex_assist.conversation.get_async_client", lambda hass: client
        )
        in_flight = asyncio.create_task(_converse(hass))
        await asyncio.wait_for(started.wait(), timeout=5)

        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "reauth", "entry_id": entry.entry_id}, data=entry.data
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input={})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], user_input={})
        await hass.async_block_till_done()
        assert result["reason"] == "reauth_successful"

        release.set()
        await in_flight
        await hass.async_block_till_done()

    assert _state(hass, "primary_usage") == "unknown"
    assert _state(hass, "primary_reset") == "unknown"
    assert _state(hass, "secondary_usage") == "unknown"
    assert _state(hass, "input_tokens") == "6300"
    assert _state(hass, "requests") == "1"


async def test_cache_hit_rate_restores_when_cached_input_counter_is_disabled(hass, backend):
    assert await async_setup_component(hass, "homeassistant", {})
    entry = codex_entry(
        {"access_token": "test-access-token", "refresh_token": "test-refresh-token"}
    )
    entry.add_to_hass(hass)
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        f"{entry.entry_id}_cached_input_tokens",
        config_entry=entry,
        suggested_object_id="codex_assist_cached_input_tokens",
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    mock_restore_cache_with_extra_data(
        hass,
        [
            (
                State(SENSORS["input_tokens"], "6300"),
                {"native_value": 6300, "native_unit_of_measurement": "tokens"},
            ),
            (
                State(SENSORS["cache_hit_rate"], "96.8"),
                {"input_tokens": 6300, "cached_tokens": 6100},
            ),
        ],
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert hass.states.get(SENSORS["cached_input_tokens"]) is None
    assert float(_state(hass, "cache_hit_rate")) == 96.8

    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _state(hass, "input_tokens") == "6300"
    assert float(_state(hass, "cache_hit_rate")) == 96.8
