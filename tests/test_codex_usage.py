"""Account quota and token usage, from backend responses to the per-entry tracker."""

import asyncio
import base64
import importlib
import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from custom_components.codex_assist.codex_auth import CodexReauthRequiredError, CodexTokenSet
from custom_components.codex_assist.codex_client import CodexClient, CodexRateLimitError
from custom_components.codex_assist.codex_usage import (
    USAGE_POLL_INTERVAL_SECONDS,
    USAGE_RATE_LIMIT_RETRY_SECONDS,
    USAGE_RETRY_SECONDS,
    CodexCreditsSnapshot,
    CodexQuotaSnapshot,
    CodexRateLimitWindow,
    CodexResetCreditsSnapshot,
    CodexTokenTotals,
    CodexTurnUsage,
    UsageFetchError,
    UsageTracker,
    merge_quota_snapshot,
    parse_rate_limit_event,
    parse_rate_limit_headers,
    parse_turn_usage_event,
    parse_wham_usage_payload,
)
from tests.ha_fakes import FakeConfigEntry, install_homeassistant_fakes
from tests.test_codex_models import FakeHttpClient, FakeResponse

RESET_AT = 1_767_225_600  # 2026-01-01T00:00:00Z
PRIVATE = ("person@example.invalid", "user-private-id", "account-private-id")
WHAM_PAYLOAD = {
    "user_id": PRIVATE[1],
    "account_id": PRIVATE[2],
    "email": PRIVATE[0],
    "plan_type": "plus",
    "rate_limit": {
        "allowed": True,
        "limit_reached": False,
        "primary_window": {
            "used_percent": 12,
            "limit_window_seconds": 18000,
            "reset_after_seconds": 600,
            "reset_at": RESET_AT,
        },
        "secondary_window": {
            "used_percent": 40.5,
            "limit_window_seconds": 604800,
            "reset_after_seconds": 6000,
            "reset_at": RESET_AT + 86400,
        },
    },
    "credits": {"has_credits": True, "unlimited": False, "balance": "12.50"},
    "rate_limit_reset_credits": {"available_count": 2},
    "rate_limit_upsell": {"title": "Upgrade", "email": PRIVATE[0]},
}
WHAM_SNAPSHOT = CodexQuotaSnapshot(
    plan_type="plus",
    allowed=True,
    limit_reached=False,
    primary=CodexRateLimitWindow(12.0, 300, RESET_AT),
    secondary=CodexRateLimitWindow(40.5, 10080, RESET_AT + 86400),
    credits=CodexCreditsSnapshot(True, False, 12.5),
    reset_credits=CodexResetCreditsSnapshot(2),
)
HEADERS = {
    "X-Codex-Primary-Used-Percent": "25.5",
    "X-Codex-Primary-Window-Minutes": "300",
    "X-Codex-Primary-Reset-At": str(RESET_AT),
    "x-codex-secondary-used-percent": "60",
    "x-codex-secondary-window-minutes": "10080",
    "x-codex-secondary-reset-at": str(RESET_AT + 86400),
    "x-codex-credits-has-credits": "true",
    "x-codex-credits-unlimited": "0",
    "x-codex-credits-balance": "3.25",
    "x-codex-plan-type": "Pro",
}
HEADER_SNAPSHOT = CodexQuotaSnapshot(
    plan_type="pro",
    primary=CodexRateLimitWindow(25.5, 300, RESET_AT),
    secondary=CodexRateLimitWindow(60.0, 10080, RESET_AT + 86400),
    credits=CodexCreditsSnapshot(True, False, 3.25),
)
RATE_LIMIT_EVENT = {
    "type": "codex.rate_limits",
    "plan_type": "plus",
    "rate_limits": {
        "primary": {"used_percent": 30.0, "window_minutes": 300, "reset_at": RESET_AT},
        "secondary": None,
    },
    "credits": {"has_credits": False, "unlimited": False, "balance": None},
}
USAGE = {
    "input_tokens": 6300,
    "input_tokens_details": {"cached_tokens": 6100},
    "output_tokens": 40,
    "output_tokens_details": {"reasoning_tokens": 16},
}
COMPLETED = {"type": "response.completed", "response": {"status": "completed", "usage": USAGE}}
TURN = CodexTurnUsage(input_tokens=6300, cached_tokens=6100, output_tokens=40, reasoning_tokens=16)


def test_headers_parse_like_codex_cli_case_insensitively():
    assert parse_rate_limit_headers(HEADERS) == HEADER_SNAPSHOT
    assert parse_rate_limit_headers(httpx.Headers(HEADERS)) == HEADER_SNAPSHOT


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"content-type": "text/event-stream"},
        # Zeros mean the backend does not apply that window.
        {"x-codex-primary-used-percent": "0", "x-codex-primary-window-minutes": "0"},
        {"x-codex-primary-used-percent": "nan", "x-codex-primary-window-minutes": "300"},
        {"x-codex-primary-used-percent": "inf"},
        {"x-codex-primary-window-minutes": "300", "x-codex-primary-reset-at": str(RESET_AT)},
        # Credits need both flags.
        {"x-codex-credits-has-credits": "true", "x-codex-credits-balance": "5"},
        {"x-codex-plan-type": "   "},
    ],
)
def test_headers_without_usable_quota_are_ignored(headers):
    assert parse_rate_limit_headers(headers) is None


def test_header_window_keeps_valid_fields_and_drops_malformed_ones():
    snapshot = parse_rate_limit_headers(
        {
            "x-codex-primary-used-percent": "0",
            "x-codex-primary-window-minutes": "-5",
            "x-codex-primary-reset-at": str(RESET_AT),
            "x-codex-secondary-used-percent": "7",
            "x-codex-secondary-window-minutes": "soon",
            "x-codex-secondary-reset-at": "1e400",
        }
    )
    assert snapshot == CodexQuotaSnapshot(
        primary=CodexRateLimitWindow(0.0, None, RESET_AT),
        secondary=CodexRateLimitWindow(7.0),
    )


def test_rate_limit_event_parses_only_its_own_type():
    assert parse_rate_limit_event(RATE_LIMIT_EVENT) == CodexQuotaSnapshot(
        plan_type="plus",
        primary=CodexRateLimitWindow(30.0, 300, RESET_AT),
        credits=CodexCreditsSnapshot(False, False, None),
    )
    assert parse_rate_limit_event({**RATE_LIMIT_EVENT, "type": "response.created"}) is None
    assert parse_rate_limit_event({"type": "codex.rate_limits"}) is None
    assert parse_rate_limit_event(
        {"type": "codex.rate_limits", "rate_limits": {"primary": {"used_percent": True}}}
    ) is None


def test_wham_usage_reads_quota_bonus_resets_and_credits_but_no_identity():
    snapshot = parse_wham_usage_payload(WHAM_PAYLOAD)
    assert snapshot == WHAM_SNAPSHOT
    assert not any(value in repr(snapshot) for value in PRIVATE)
    assert snapshot.primary.remaining_percent == 88.0
    assert snapshot.primary.resets_at_datetime == datetime(2026, 1, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    "payload",
    [
        None,
        [],
        "usage",
        {},
        {"email": PRIVATE[0], "user_id": PRIVATE[1], "account_id": PRIVATE[2]},
        {"rate_limit": {"primary_window": {"used_percent": float("nan")}}},
        {"rate_limit": {"allowed": "yes"}, "rate_limit_reset_credits": {"available_count": True}},
        {"credits": {"has_credits": True, "unlimited": 1.5}},
    ],
)
def test_wham_usage_without_usable_quota_is_an_invalid_response(payload):
    with pytest.raises(UsageFetchError) as err:
        parse_wham_usage_payload(payload)
    assert err.value.reason == "invalid_response"


def test_wham_usage_rejects_booleans_and_negative_counts_per_field():
    snapshot = parse_wham_usage_payload(
        {
            "plan_type": "team",
            "rate_limit": {
                "allowed": 1,
                "primary_window": {"used_percent": True},
                "secondary_window": {"used_percent": 5, "limit_window_seconds": False},
            },
            "rate_limit_reset_credits": {"available_count": -1},
        }
    )
    assert snapshot == CodexQuotaSnapshot(
        plan_type="team", secondary=CodexRateLimitWindow(5.0)
    )


def test_turn_usage_comes_only_from_completed_responses():
    assert parse_turn_usage_event(COMPLETED) == TURN
    assert parse_turn_usage_event({**COMPLETED, "type": "response.in_progress"}) is None
    assert parse_turn_usage_event({"type": "response.completed", "response": {}}) is None
    assert parse_turn_usage_event(
        {"type": "response.completed", "response": {"usage": {"input_tokens": True}}}
    ) is None
    assert parse_turn_usage_event(
        {"type": "response.completed", "response": {"usage": {"output_tokens": 9}}}
    ) == CodexTurnUsage(output_tokens=9)


def test_token_totals_count_requests_and_cache_hit_rate():
    totals = CodexTokenTotals()
    assert totals.cache_hit_rate is None
    totals = totals.add(TURN).add(CodexTurnUsage(input_tokens=700, output_tokens=10))
    assert totals == CodexTokenTotals(7000, 6100, 50, 16, 2)
    assert totals.cache_hit_rate == 87.1
    assert CodexTokenTotals(input_tokens=10, cached_tokens=50).cache_hit_rate == 100.0


def test_window_remaining_and_reset_are_bounded():
    assert CodexRateLimitWindow(130.0).remaining_percent == 0.0
    assert CodexRateLimitWindow(33.33).remaining_percent == 66.7
    assert CodexRateLimitWindow(5.0).resets_at_datetime is None
    assert CodexRateLimitWindow(5.0, resets_at=0).resets_at_datetime is None


def test_passive_merge_keeps_poll_only_fields_and_poll_replaces_everything():
    passive = parse_rate_limit_event(RATE_LIMIT_EVENT)
    merged = merge_quota_snapshot(WHAM_SNAPSHOT, passive, authoritative=False)
    assert merged.primary == CodexRateLimitWindow(30.0, 300, RESET_AT)
    assert merged.credits == CodexCreditsSnapshot(False, False, None)
    assert merged.secondary == WHAM_SNAPSHOT.secondary
    assert merged.reset_credits == CodexResetCreditsSnapshot(2)
    assert (merged.allowed, merged.limit_reached) == (True, False)
    assert merge_quota_snapshot(merged, passive, authoritative=True) == passive
    assert merge_quota_snapshot(CodexQuotaSnapshot(), passive, authoritative=False) == passive


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def fetcher(*results):
    pending = list(results)
    calls = []

    async def fetch():
        calls.append(True)
        result = pending.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    return fetch, calls


async def test_tracker_polls_again_only_after_the_poll_interval():
    clock = Clock()
    tracker = UsageTracker(clock=clock)
    fetch, calls = fetcher(WHAM_SNAPSHOT, CodexQuotaSnapshot(plan_type="pro"))
    assert await tracker.async_refresh_quota(fetch) == WHAM_SNAPSHOT
    clock.now += USAGE_POLL_INTERVAL_SECONDS - 1
    assert await tracker.async_refresh_quota(fetch) == WHAM_SNAPSHOT
    assert len(calls) == 1
    clock.now += 1
    assert await tracker.async_refresh_quota(fetch) == CodexQuotaSnapshot(plan_type="pro")
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("reason", "wait"),
    [
        ("unavailable", USAGE_RETRY_SECONDS),
        ("invalid_response", USAGE_RETRY_SECONDS),
        ("rate_limited", USAGE_RATE_LIMIT_RETRY_SECONDS),
        ("authentication", USAGE_POLL_INTERVAL_SECONDS),
    ],
)
async def test_tracker_backs_off_after_a_failed_poll_and_keeps_the_last_quota(reason, wait):
    clock = Clock()
    tracker = UsageTracker(clock=clock)
    fetch, calls = fetcher(WHAM_SNAPSHOT, UsageFetchError(reason), WHAM_SNAPSHOT)
    await tracker.async_refresh_quota(fetch)
    clock.now += USAGE_POLL_INTERVAL_SECONDS
    assert await tracker.async_refresh_quota(fetch) == WHAM_SNAPSHOT
    clock.now += wait - 1
    await tracker.async_refresh_quota(fetch)
    assert len(calls) == 2
    clock.now += 1
    await tracker.async_refresh_quota(fetch)
    assert len(calls) == 3


async def test_reauth_during_a_poll_discards_the_previous_accounts_quota():
    tracker = UsageTracker(clock=Clock())
    tracker.record_turn_usage(TURN)
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_fetch():
        started.set()
        await release.wait()
        return WHAM_SNAPSHOT

    poll = asyncio.create_task(tracker.async_refresh_quota(slow_fetch))
    async with asyncio.timeout(5):
        await started.wait()
    tracker.clear_quota()
    release.set()
    assert await poll == CodexQuotaSnapshot()
    assert tracker.quota == CodexQuotaSnapshot()
    assert tracker.tokens == CodexTokenTotals().add(TURN)
    fetch, calls = fetcher(CodexQuotaSnapshot(plan_type="pro"))
    assert await tracker.async_refresh_quota(fetch) == CodexQuotaSnapshot(plan_type="pro")


async def test_reauth_lets_the_new_account_poll_before_the_old_interval_ends():
    tracker = UsageTracker(clock=Clock())
    fetch, calls = fetcher(WHAM_SNAPSHOT, UsageFetchError("authentication"), WHAM_SNAPSHOT)
    await tracker.async_refresh_quota(fetch)
    tracker.clear_quota()
    await tracker.async_refresh_quota(fetch)
    tracker.clear_quota()
    assert await tracker.async_refresh_quota(fetch) == WHAM_SNAPSHOT
    assert len(calls) == 3


def test_tracker_notifies_listeners_until_they_unsubscribe():
    tracker = UsageTracker()
    seen = []
    remove = tracker.add_listener(lambda: seen.append((tracker.quota, tracker.tokens.requests)))
    tracker.record_passive_quota(HEADER_SNAPSHOT)
    tracker.record_turn_usage(TURN)
    tracker.clear_quota()
    remove()
    tracker.record_turn_usage(TURN)
    assert seen == [(HEADER_SNAPSHOT, 0), (HEADER_SNAPSHOT, 1), (CodexQuotaSnapshot(), 1)]


def test_restored_counters_are_added_once_per_tracker():
    tracker = UsageTracker()
    tracker.record_turn_usage(TURN)
    tracker.seed_counter("input_tokens", 1000)
    tracker.seed_counter("requests", 4)
    tracker.seed_counter("output_tokens", 0)
    # A reload restores the live state again; it must not be counted twice.
    tracker.seed_counter("input_tokens", 7300)
    tracker.seed_counter("requests", 5)
    tracker.seed_counter("output_tokens", 40)
    assert tracker.tokens == CodexTokenTotals(7300, 6100, 40, 16, 5)


def sse_response(status, events=(), headers=None):
    body = "".join(f"data: {json.dumps(event)}\n\n" for event in events)
    return httpx.Response(status, headers=headers, content=body.encode())


def observed_client(handler):
    usage, quotas = [], []
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client = CodexClient(
        http_client=http,
        access_token="token-1",
        on_usage=usage.append,
        on_rate_limits=quotas.append,
    )
    return http, client, usage, quotas


async def test_stream_reports_header_and_event_quota_and_completed_usage():
    events = [
        RATE_LIMIT_EVENT,
        {"type": "response.output_text.delta", "delta": "Done."},
        COMPLETED,
    ]
    http, client, usage, quotas = observed_client(
        lambda request: sse_response(200, events, HEADERS)
    )
    async with http:
        client = client.with_access_token("token-2")
        deltas = [
            delta
            async for delta in client.stream_turn(model="gpt-5.4", instructions="", input_items=[])
        ]
    assert deltas[0].text == "Done."
    assert quotas == [HEADER_SNAPSHOT, parse_rate_limit_event(RATE_LIMIT_EVENT)]
    assert usage == [TURN]


async def test_rate_limited_response_still_reports_its_quota():
    exhausted = {**HEADERS, "X-Codex-Primary-Used-Percent": "100"}
    http, client, usage, quotas = observed_client(
        lambda request: httpx.Response(
            429, headers=exhausted, json={"detail": {"code": "usage_limit_reached"}}
        )
    )
    async with http:
        with pytest.raises(CodexRateLimitError):
            async for _ in client.stream_turn(model="gpt-5.4", instructions="", input_items=[]):
                pass
    assert quotas[0].primary == CodexRateLimitWindow(100.0, 300, RESET_AT)
    assert usage == []


async def test_image_generation_reports_quota_and_usage():
    image = {
        "type": "response.output_item.done",
        "item": {"type": "image_generation_call", "result": base64.b64encode(b"png").decode()},
    }
    http, client, usage, quotas = observed_client(
        lambda request: sse_response(200, [RATE_LIMIT_EVENT, image, COMPLETED], HEADERS)
    )
    async with http:
        result = await client.generate_image(prompt="lamp", chat_model="gpt-5.4")
    assert result.image_data == b"png"
    assert quotas == [HEADER_SNAPSHOT, parse_rate_limit_event(RATE_LIMIT_EVENT)]
    assert usage == [TURN]


@pytest.fixture
def usage_refresh(monkeypatch):
    install_homeassistant_fakes(monkeypatch)
    return importlib.reload(importlib.import_module("custom_components.codex_assist.usage_refresh"))


async def test_fetch_requests_the_usage_endpoint_as_json(usage_refresh):
    http = FakeHttpClient([FakeResponse(200, WHAM_PAYLOAD)])
    assert await usage_refresh.fetch_codex_usage(
        http_client=http, access_token="token-1"
    ) == WHAM_SNAPSHOT
    url, kwargs = http.calls[0]
    assert url == "https://chatgpt.com/backend-api/wham/usage"
    assert kwargs["headers"]["Authorization"] == "Bearer token-1"
    assert kwargs["headers"]["Accept"] == "application/json"
    assert kwargs["timeout"] == 10


@pytest.mark.parametrize(
    ("response", "reason"),
    [
        (FakeResponse(401, {}), "authentication"),
        (FakeResponse(429, {}), "rate_limited"),
        (FakeResponse(403, {}), "unavailable"),
        (FakeResponse(503, {}), "unavailable"),
        (httpx.ReadTimeout("private request details"), "unavailable"),
        (FakeResponse(200, ValueError("private response")), "invalid_response"),
        (FakeResponse(200, ["private"]), "invalid_response"),
    ],
)
async def test_fetch_classifies_failures_without_private_details(usage_refresh, response, reason):
    with pytest.raises(UsageFetchError) as err:
        await usage_refresh.fetch_codex_usage(
            http_client=FakeHttpClient([response]), access_token="token-1"
        )
    assert err.value.reason == reason
    assert str(err.value) == reason


def refresh_environment(usage_refresh, monkeypatch, responses, refresh):
    http = FakeHttpClient(responses)
    entry = FakeConfigEntry(
        data={"access_token": "original-access", "refresh_token": "owned-refresh"}
    )
    entry.async_start_reauth = AsyncMock()

    def update(target, *, data):
        assert target is entry
        entry.data = data

    hass = SimpleNamespace(
        http_client=http, config_entries=SimpleNamespace(async_update_entry=update)
    )
    auth = SimpleNamespace(refresh=refresh)
    monkeypatch.setattr(usage_refresh, "CodexAuthClient", lambda **kwargs: auth)
    return hass, entry, http


async def test_rejected_poll_refreshes_once_and_retries(usage_refresh, monkeypatch):
    refresh = AsyncMock(return_value=CodexTokenSet("fresh", "rotated"))
    hass, entry, http = refresh_environment(
        usage_refresh,
        monkeypatch,
        [FakeResponse(401, {}), FakeResponse(200, WHAM_PAYLOAD)],
        refresh,
    )
    assert await usage_refresh.async_refresh_entry_usage(hass, entry) == WHAM_SNAPSHOT
    refresh.assert_awaited_once()
    assert http.calls[1][1]["headers"]["Authorization"] == "Bearer fresh"
    assert entry.data == {"access_token": "fresh", "refresh_token": "rotated"}


@pytest.mark.parametrize(
    "refresh",
    [
        AsyncMock(return_value=CodexTokenSet("fresh", "rotated")),
        AsyncMock(side_effect=CodexReauthRequiredError("spent refresh token")),
    ],
    ids=["second-rejection", "reauth-required"],
)
async def test_unrecoverable_poll_leaves_quota_unknown_without_reauth(
    usage_refresh, monkeypatch, refresh
):
    hass, entry, http = refresh_environment(
        usage_refresh, monkeypatch, [FakeResponse(401, {}), FakeResponse(401, {})], refresh
    )
    assert await usage_refresh.async_refresh_entry_usage(hass, entry) == CodexQuotaSnapshot()
    refresh.assert_awaited_once()
    entry.async_start_reauth.assert_not_called()


def test_failing_listener_does_not_abort_usage_recording_or_other_listeners():
    tracker = UsageTracker()
    seen: list[int] = []

    def broken() -> None:
        raise RuntimeError("sensor write failed")

    tracker.add_listener(broken)
    tracker.add_listener(lambda: seen.append(tracker.tokens.requests))

    tracker.record_turn_usage(TURN)
    assert tracker.tokens.requests == 1
    assert seen == [1]


def test_weekly_only_window_is_classified_as_secondary():
    team_payload = {
        "plan_type": "team",
        "rate_limit": {
            "allowed": True,
            "limit_reached": False,
            "primary_window": {
                "used_percent": 9,
                "limit_window_seconds": 604800,
                "reset_after_seconds": 584279,
                "reset_at": RESET_AT,
            },
            "secondary_window": None,
        },
    }
    snapshot = parse_wham_usage_payload(team_payload)
    assert snapshot.primary is None
    assert snapshot.secondary == CodexRateLimitWindow(9.0, 10080, RESET_AT)

    header_snapshot = parse_rate_limit_headers(
        {
            "x-codex-primary-used-percent": "15",
            "x-codex-primary-window-minutes": "10080",
            "x-codex-primary-reset-at": str(RESET_AT),
        }
    )
    assert header_snapshot == CodexQuotaSnapshot(
        primary=None,
        secondary=CodexRateLimitWindow(15.0, 10080, RESET_AT),
    )


def test_named_model_rate_limit_event_is_ignored():
    assert parse_rate_limit_event({**RATE_LIMIT_EVENT, "metered_limit_name": "codex_spark"}) is None
    assert parse_rate_limit_event({**RATE_LIMIT_EVENT, "limit_name": "codex-bengalfox"}) is None
    assert parse_rate_limit_event({**RATE_LIMIT_EVENT, "metered_limit_name": 123}) is None
    default_event = parse_rate_limit_event({**RATE_LIMIT_EVENT, "metered_limit_name": "codex"})
    assert default_event is not None
    assert default_event.primary == CodexRateLimitWindow(30.0, 300, RESET_AT)


def test_partial_passive_window_preserves_existing_reset_time_and_duration():
    merged = merge_quota_snapshot(
        HEADER_SNAPSHOT,
        CodexQuotaSnapshot(primary=CodexRateLimitWindow(30.0, None, None)),
        authoritative=False,
    )
    assert merged.primary == CodexRateLimitWindow(30.0, 300, RESET_AT)
    assert merged.secondary == HEADER_SNAPSHOT.secondary

    different_window = merge_quota_snapshot(
        HEADER_SNAPSHOT,
        CodexQuotaSnapshot(primary=CodexRateLimitWindow(30.0, 60, None)),
        authoritative=False,
    )
    assert different_window.primary == CodexRateLimitWindow(30.0, 60, None)


def test_passive_quota_recorder_ignores_updates_after_reauth():
    tracker = UsageTracker()
    recorder = tracker.passive_quota_recorder()
    tracker.clear_quota()
    recorder(HEADER_SNAPSHOT)
    assert tracker.quota == CodexQuotaSnapshot()
