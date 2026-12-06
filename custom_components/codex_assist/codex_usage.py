"""Codex account quota and local token usage, parsed from backend responses.

Parsers read only the fields they name. Account identifiers and emails in the
same payloads are never read, so they cannot reach entity state.
"""

from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, fields, replace
from datetime import UTC, datetime
from typing import Any, Literal

LOGGER = logging.getLogger(__name__)

USAGE_POLL_INTERVAL_SECONDS = 15 * 60
USAGE_RETRY_SECONDS = 5 * 60
USAGE_RATE_LIMIT_RETRY_SECONDS = 15 * 60
# The entry asks this often whether a poll is due. Deadlines are tracked here.
USAGE_CHECK_INTERVAL_SECONDS = USAGE_RETRY_SECONDS
_FAILURE_RETRY_SECONDS = {
    "rate_limited": USAGE_RATE_LIMIT_RETRY_SECONDS,
    # A rejected sign-in stays rejected until reauthentication, which clears the backoff.
    "authentication": USAGE_POLL_INTERVAL_SECONDS,
}
# 9999-12-31T23:59:59Z, the last second a datetime can hold.
_MAX_TIMESTAMP = 253_402_300_799
_PLAN_TYPE = re.compile(r"[a-z0-9][a-z0-9_.-]{0,63}")
# Single-window accounts (such as Team/Pro) place their weekly cap in the primary slot.
_LONG_WINDOW_MIN_MINUTES = 24 * 60

UsageFetchReason = Literal["authentication", "rate_limited", "unavailable", "invalid_response"]
CounterField = Literal[
    "input_tokens", "cached_tokens", "output_tokens", "reasoning_tokens", "requests"
]


class UsageFetchError(Exception):
    """A sanitized quota poll failure; never includes response bodies or credentials."""

    def __init__(self, reason: UsageFetchReason = "unavailable") -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class CodexRateLimitWindow:
    used_percent: float
    window_minutes: int | None = None
    resets_at: int | None = None

    @property
    def remaining_percent(self) -> float:
        return round(min(max(100.0 - self.used_percent, 0.0), 100.0), 1)

    @property
    def resets_at_datetime(self) -> datetime | None:
        if self.resets_at is None or self.resets_at <= 0:
            return None
        return datetime.fromtimestamp(self.resets_at, UTC)


@dataclass(frozen=True)
class CodexCreditsSnapshot:
    has_credits: bool
    unlimited: bool
    balance: float | None = None


@dataclass(frozen=True)
class CodexResetCreditsSnapshot:
    available_count: int


@dataclass(frozen=True)
class CodexQuotaSnapshot:
    plan_type: str | None = None
    allowed: bool | None = None
    limit_reached: bool | None = None
    primary: CodexRateLimitWindow | None = None
    secondary: CodexRateLimitWindow | None = None
    credits: CodexCreditsSnapshot | None = None
    reset_credits: CodexResetCreditsSnapshot | None = None


@dataclass(frozen=True)
class CodexTurnUsage:
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0


@dataclass(frozen=True)
class CodexTokenTotals:
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    reasoning_tokens: int = 0
    requests: int = 0

    def add(self, turn: CodexTurnUsage) -> CodexTokenTotals:
        return CodexTokenTotals(
            input_tokens=self.input_tokens + turn.input_tokens,
            cached_tokens=self.cached_tokens + turn.cached_tokens,
            output_tokens=self.output_tokens + turn.output_tokens,
            reasoning_tokens=self.reasoning_tokens + turn.reasoning_tokens,
            requests=self.requests + 1,
        )

    @property
    def cache_hit_rate(self) -> float | None:
        if self.input_tokens <= 0:
            return None
        return round(min(self.cached_tokens, self.input_tokens) / self.input_tokens * 100.0, 1)


def parse_rate_limit_headers(headers: Mapping[str, str]) -> CodexQuotaSnapshot | None:
    """Read the ``x-codex-*`` response headers the way Codex CLI's ``rate_limits.rs`` does."""
    values = {str(key).lower(): value for key, value in headers.items()}

    def header(name: str) -> str | None:
        value = values.get(f"x-codex-{name}")
        return value if isinstance(value, str) else None

    def window(name: str) -> CodexRateLimitWindow | None:
        parsed = _window(
            header(f"{name}-used-percent"),
            header(f"{name}-window-minutes"),
            header(f"{name}-reset-at"),
        )
        # The backend sends zeros for a window it does not apply.
        if parsed is None or not (
            parsed.used_percent or parsed.window_minutes or parsed.resets_at is not None
        ):
            return None
        return parsed

    primary, secondary = _classify_windows(window("primary"), window("secondary"))
    return _non_empty(
        CodexQuotaSnapshot(
            plan_type=_plan_type(header("plan-type")),
            primary=primary,
            secondary=secondary,
            credits=_credits(
                header("credits-has-credits"),
                header("credits-unlimited"),
                header("credits-balance"),
            ),
        )
    )


def parse_rate_limit_event(event: Mapping[str, Any]) -> CodexQuotaSnapshot | None:
    """Read a default-account ``codex.rate_limits`` stream event; ignore others."""
    if event.get("type") != "codex.rate_limits":
        return None
    if not _is_default_limit(event):
        return None
    rate_limits = _mapping(event.get("rate_limits"))
    credits = _mapping(event.get("credits"))
    primary, secondary = _classify_windows(
        _event_window(rate_limits.get("primary")),
        _event_window(rate_limits.get("secondary")),
    )
    return _non_empty(
        CodexQuotaSnapshot(
            plan_type=_plan_type(event.get("plan_type")),
            primary=primary,
            secondary=secondary,
            credits=_credits(
                credits.get("has_credits"), credits.get("unlimited"), credits.get("balance")
            ),
        )
    )


def parse_wham_usage_payload(payload: Any) -> CodexQuotaSnapshot:
    """Read the account usage endpoint's JSON, or raise ``invalid_response``."""
    if not isinstance(payload, Mapping):
        raise UsageFetchError("invalid_response")
    rate_limit = _mapping(payload.get("rate_limit"))
    credits = _mapping(payload.get("credits"))
    reset_count = _mapping(payload.get("rate_limit_reset_credits")).get("available_count")
    primary, secondary = _classify_windows(
        _wham_window(rate_limit.get("primary_window")),
        _wham_window(rate_limit.get("secondary_window")),
    )
    snapshot = _non_empty(
        CodexQuotaSnapshot(
            plan_type=_plan_type(payload.get("plan_type")),
            allowed=_flag(rate_limit.get("allowed")),
            limit_reached=_flag(rate_limit.get("limit_reached")),
            primary=primary,
            secondary=secondary,
            credits=_credits(
                credits.get("has_credits"), credits.get("unlimited"), credits.get("balance")
            ),
            reset_credits=(
                CodexResetCreditsSnapshot(count)
                if (count := _integer(reset_count)) is not None and count >= 0
                else None
            ),
        )
    )
    if snapshot is None:
        raise UsageFetchError("invalid_response")
    return snapshot


def parse_turn_usage_event(event: Mapping[str, Any]) -> CodexTurnUsage | None:
    """Read token usage from ``response.completed``; other events return None."""
    if event.get("type") != "response.completed":
        return None
    usage = _mapping(_mapping(event.get("response")).get("usage"))
    counts = {
        "input_tokens": _token_count(usage.get("input_tokens")),
        "cached_tokens": _token_count(
            _mapping(usage.get("input_tokens_details")).get("cached_tokens")
        ),
        "output_tokens": _token_count(usage.get("output_tokens")),
        "reasoning_tokens": _token_count(
            _mapping(usage.get("output_tokens_details")).get("reasoning_tokens")
        ),
    }
    if all(count is None for count in counts.values()):
        return None
    return CodexTurnUsage(**{key: count or 0 for key, count in counts.items()})


def merge_quota_snapshot(
    current: CodexQuotaSnapshot, update: CodexQuotaSnapshot, *, authoritative: bool
) -> CodexQuotaSnapshot:
    """Replace the quota with a full poll, or overlay the fields a response carried."""
    if authoritative:
        return update
    updates = {
        field.name: value
        for field in fields(update)
        if field.name not in {"primary", "secondary"}
        and (value := getattr(update, field.name)) is not None
    }
    updates["primary"] = _merge_window(current.primary, update.primary)
    updates["secondary"] = _merge_window(current.secondary, update.secondary)
    return replace(current, **updates)


class UsageTracker:
    """One entry's account quota and local token totals, shared by its sensors."""

    quota: CodexQuotaSnapshot
    tokens: CodexTokenTotals

    def __init__(self, *, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._lock = asyncio.Lock()
        self._generation = 0
        self._listeners: set[Callable[[], None]] = set()
        self._seeded_counters: set[CounterField] = set()
        self._cache_hit_rate_seeded = False
        self.tokens = CodexTokenTotals()
        self.clear_quota()

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    def _notify(self) -> None:
        for listener in tuple(self._listeners):
            try:
                listener()
            except Exception as err:
                LOGGER.debug("Codex usage listener failed (%s)", type(err).__name__)

    def record_turn_usage(self, turn: CodexTurnUsage) -> None:
        self.tokens = self.tokens.add(turn)
        self._notify()

    def seed_counter(self, field: CounterField, count: int) -> None:
        """Add a restored counter once per tracker, which outlives entry reloads."""
        if field in self._seeded_counters:
            return
        self._seeded_counters.add(field)
        self.tokens = replace(self.tokens, **{field: getattr(self.tokens, field) + count})
        self._notify()

    def seed_cache_hit_rate(
        self, input_tokens: int | None, cached_tokens: int | None
    ) -> None:
        """Seed input/cached counters once from cache_hit_rate's restore state."""
        if self._cache_hit_rate_seeded:
            return
        self._cache_hit_rate_seeded = True
        if input_tokens is not None:
            self.seed_counter("input_tokens", input_tokens)
        if cached_tokens is not None:
            self.seed_counter("cached_tokens", cached_tokens)

    def passive_quota_recorder(self) -> Callable[[CodexQuotaSnapshot], None]:
        """Bind passive quota updates to the current sign-in generation."""
        generation = self._generation
        return lambda snapshot: self.record_passive_quota(snapshot, generation=generation)

    def record_passive_quota(
        self, snapshot: CodexQuotaSnapshot, *, generation: int | None = None
    ) -> None:
        if generation is not None and generation != self._generation:
            return
        self.quota = merge_quota_snapshot(self.quota, snapshot, authoritative=False)
        self._notify()

    def clear_quota(self) -> None:
        """Forget account quota when a new sign-in replaces credentials; keep token totals."""
        self._generation += 1
        self.quota = CodexQuotaSnapshot()
        self._next_poll = -math.inf
        self._notify()

    async def async_refresh_quota(
        self, fetch: Callable[[], Awaitable[CodexQuotaSnapshot]]
    ) -> CodexQuotaSnapshot:
        """Poll when due and return the current quota. Failures only delay the next poll."""
        async with self._lock:
            started = self._clock()
            if started < self._next_poll:
                return self.quota
            generation = self._generation
            try:
                snapshot = await fetch()
            except UsageFetchError as err:
                if generation == self._generation:
                    self._next_poll = started + _FAILURE_RETRY_SECONDS.get(
                        err.reason, USAGE_RETRY_SECONDS
                    )
                return self.quota
            # Reauthentication may have happened while the poll was in flight.
            if generation != self._generation:
                return self.quota
            self.quota = merge_quota_snapshot(self.quota, snapshot, authoritative=True)
            self._next_poll = started + USAGE_POLL_INTERVAL_SECONDS
        self._notify()
        return self.quota


def _non_empty(snapshot: CodexQuotaSnapshot) -> CodexQuotaSnapshot | None:
    return None if snapshot == CodexQuotaSnapshot() else snapshot


def _is_default_limit(event: Mapping[str, Any]) -> bool:
    limit_name = event.get("metered_limit_name")
    if limit_name is None:
        limit_name = event.get("limit_name")
    if limit_name is None:
        return True
    if not isinstance(limit_name, str):
        return False
    normalized = limit_name.strip().lower().replace("-", "_")
    return not normalized or normalized == "codex"


def _classify_windows(
    primary: CodexRateLimitWindow | None,
    secondary: CodexRateLimitWindow | None,
) -> tuple[CodexRateLimitWindow | None, CodexRateLimitWindow | None]:
    if primary is not None and secondary is None:
        if (
            primary.window_minutes is not None
            and primary.window_minutes >= _LONG_WINDOW_MIN_MINUTES
        ):
            return None, primary
        return primary, None
    if (
        primary is not None
        and secondary is not None
        and primary.window_minutes is not None
        and secondary.window_minutes is not None
        and primary.window_minutes > secondary.window_minutes
    ):
        return secondary, primary
    return primary, secondary


def _merge_window(
    current: CodexRateLimitWindow | None,
    update: CodexRateLimitWindow | None,
) -> CodexRateLimitWindow | None:
    if update is None:
        return current
    if current is None:
        return update
    if (
        update.window_minutes is not None
        and current.window_minutes is not None
        and update.window_minutes != current.window_minutes
    ):
        return update
    return CodexRateLimitWindow(
        used_percent=update.used_percent,
        window_minutes=(
            update.window_minutes if update.window_minutes is not None else current.window_minutes
        ),
        resets_at=update.resets_at if update.resets_at is not None else current.resets_at,
    )


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _event_window(value: Any) -> CodexRateLimitWindow | None:
    window = _mapping(value)
    if not window:
        return None
    return _window(window.get("used_percent"), window.get("window_minutes"), window.get("reset_at"))


def _wham_window(value: Any) -> CodexRateLimitWindow | None:
    window = _mapping(value)
    if not window:
        return None
    seconds = _integer(window.get("limit_window_seconds"))
    return _window(
        window.get("used_percent"),
        seconds // 60 if seconds is not None and seconds > 0 else None,
        window.get("reset_at"),
    )


def _window(used: Any, minutes: Any, reset: Any) -> CodexRateLimitWindow | None:
    used_percent = _finite(used)
    if used_percent is None or used_percent < 0:
        return None
    window_minutes = _integer(minutes)
    resets_at = _integer(reset)
    return CodexRateLimitWindow(
        used_percent=used_percent,
        window_minutes=window_minutes if window_minutes is not None and window_minutes >= 0
        else None,
        resets_at=resets_at if resets_at is not None and 0 < resets_at <= _MAX_TIMESTAMP
        else None,
    )


def _credits(has_credits: Any, unlimited: Any, balance: Any) -> CodexCreditsSnapshot | None:
    has = _flag(has_credits)
    unlimited_flag = _flag(unlimited)
    if has is None or unlimited_flag is None:
        return None
    return CodexCreditsSnapshot(has, unlimited_flag, _finite(balance))


def _plan_type(value: Any) -> str | None:
    if not isinstance(value, str):
        return None
    plan = value.strip().lower()
    return plan if _PLAN_TYPE.fullmatch(plan) else None


def _flag(value: Any) -> bool | None:
    """A JSON boolean, or a header's ``true``/``false``/``1``/``0``."""
    if isinstance(value, bool):
        return value
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    return {"true": True, "1": True, "false": False, "0": False}.get(text)


def _finite(value: Any) -> float | None:
    """A finite float from a JSON number or a numeric string; booleans are not numbers."""
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _integer(value: Any) -> int | None:
    """An int from a JSON integer or an integer string; booleans are not numbers."""
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return value if type(value) is int else None


def _token_count(value: Any) -> int | None:
    return value if type(value) is int and value >= 0 else None
