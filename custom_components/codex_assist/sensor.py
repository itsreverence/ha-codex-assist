"""Diagnostic sensors for the signed-in account's quota and this instance's token use."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.restore_state import ExtraStoredData, RestoreEntity

from . import DOMAIN
from .codex_runtime import runtime_token_coordinator
from .codex_usage import CodexRateLimitWindow, CounterField, UsageTracker

if TYPE_CHECKING:
    from homeassistant.config_entries import ConfigEntry
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback


@dataclass(frozen=True, kw_only=True)
class CodexUsageSensorDescription(SensorEntityDescription):
    value_fn: Callable[[UsageTracker], float | int | datetime | None]
    attrs_fn: Callable[[UsageTracker], dict[str, Any]] | None = None
    restore_counter_field: CounterField | None = None


def _window(tracker: UsageTracker, name: str) -> CodexRateLimitWindow | None:
    return getattr(tracker.quota, name)


def _used_percent(name: str) -> Callable[[UsageTracker], float | None]:
    def value(tracker: UsageTracker) -> float | None:
        window = _window(tracker, name)
        return window.used_percent if window else None

    return value


def _reset_time(name: str) -> Callable[[UsageTracker], datetime | None]:
    def value(tracker: UsageTracker) -> datetime | None:
        window = _window(tracker, name)
        return window.resets_at_datetime if window else None

    return value


def _window_attributes(name: str) -> Callable[[UsageTracker], dict[str, Any]]:
    def attributes(tracker: UsageTracker) -> dict[str, Any]:
        quota = tracker.quota
        window = _window(tracker, name)
        values = {
            "remaining_percent": window.remaining_percent if window else None,
            "window_minutes": window.window_minutes if window else None,
            "limit_reached": quota.limit_reached,
            "allowed": quota.allowed,
            "plan_type": quota.plan_type,
        }
        return {key: value for key, value in values.items() if value is not None}

    return attributes


def _credit_attributes(tracker: UsageTracker) -> dict[str, Any]:
    credits = tracker.quota.credits
    if credits is None:
        return {}
    return {"has_credits": credits.has_credits, "unlimited": credits.unlimited}


def _counter(key: str, field: CounterField, unit: str) -> CodexUsageSensorDescription:
    return CodexUsageSensorDescription(
        key=key,
        translation_key=key,
        native_unit_of_measurement=unit,
        state_class=SensorStateClass.TOTAL_INCREASING,
        value_fn=lambda tracker: getattr(tracker.tokens, field),
        restore_counter_field=field,
    )


SENSORS = (
    CodexUsageSensorDescription(
        key="primary_usage",
        translation_key="primary_usage",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=_used_percent("primary"),
        attrs_fn=_window_attributes("primary"),
    ),
    CodexUsageSensorDescription(
        key="primary_reset",
        translation_key="primary_reset",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_reset_time("primary"),
    ),
    CodexUsageSensorDescription(
        key="secondary_usage",
        translation_key="secondary_usage",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=_used_percent("secondary"),
        attrs_fn=_window_attributes("secondary"),
    ),
    CodexUsageSensorDescription(
        key="secondary_reset",
        translation_key="secondary_reset",
        device_class=SensorDeviceClass.TIMESTAMP,
        value_fn=_reset_time("secondary"),
    ),
    CodexUsageSensorDescription(
        key="bonus_resets",
        translation_key="bonus_resets",
        native_unit_of_measurement="resets",
        state_class=SensorStateClass.MEASUREMENT,
        value_fn=lambda tracker: (
            tracker.quota.reset_credits.available_count if tracker.quota.reset_credits else None
        ),
    ),
    CodexUsageSensorDescription(
        key="extra_credits",
        translation_key="extra_credits",
        native_unit_of_measurement="credits",
        state_class=SensorStateClass.MEASUREMENT,
        entity_registry_enabled_default=False,
        value_fn=lambda tracker: (
            tracker.quota.credits.balance if tracker.quota.credits else None
        ),
        attrs_fn=_credit_attributes,
    ),
    _counter("input_tokens", "input_tokens", "tokens"),
    _counter("cached_input_tokens", "cached_tokens", "tokens"),
    _counter("output_tokens", "output_tokens", "tokens"),
    _counter("reasoning_tokens", "reasoning_tokens", "tokens"),
    CodexUsageSensorDescription(
        key="cache_hit_rate",
        translation_key="cache_hit_rate",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        value_fn=lambda tracker: tracker.tokens.cache_hit_rate,
    ),
    _counter("requests", "requests", "requests"),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    del hass
    tracker = runtime_token_coordinator(entry).usage_tracker
    async_add_entities(
        _sensor_class(description)(entry, tracker, description) for description in SENSORS
    )


def _sensor_class(description: CodexUsageSensorDescription) -> type[CodexUsageSensor]:
    if description.restore_counter_field:
        return CodexCounterSensor
    if description.key == "cache_hit_rate":
        return CodexCacheHitRateSensor
    return CodexUsageSensor


class CodexUsageSensor(SensorEntity):
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    entity_description: CodexUsageSensorDescription

    def __init__(
        self,
        entry: ConfigEntry,
        tracker: UsageTracker,
        description: CodexUsageSensorDescription,
    ) -> None:
        self.entity_description = description
        self._tracker = tracker
        self._attr_unique_id = f"{entry.entry_id}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            name=entry.title,
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._tracker.add_listener(self.async_write_ha_state))

    @property
    def native_value(self) -> float | int | datetime | None:
        return self.entity_description.value_fn(self._tracker)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        attrs_fn = self.entity_description.attrs_fn
        return attrs_fn(self._tracker) if attrs_fn else None


class CodexCounterSensor(CodexUsageSensor, RestoreSensor):
    """A running total that continues from its last state after a restart."""

    async def async_added_to_hass(self) -> None:
        last = await self.async_get_last_sensor_data()
        restored = _restored_count(last.native_value) if last else None
        # Seed even without a stored value, so a reload cannot restore the live total again.
        self._tracker.seed_counter(self.entity_description.restore_counter_field, restored or 0)
        await super().async_added_to_hass()


@dataclass(frozen=True)
class _CacheHitRateExtraData(ExtraStoredData):
    input_tokens: int
    cached_tokens: int

    def as_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "cached_tokens": self.cached_tokens,
        }


class CodexCacheHitRateSensor(CodexUsageSensor, RestoreEntity):
    """Persist input/cached totals so hit rate survives restarts even if a counter is disabled."""

    @property
    def extra_restore_state_data(self) -> ExtraStoredData:
        return _CacheHitRateExtraData(
            input_tokens=self._tracker.tokens.input_tokens,
            cached_tokens=self._tracker.tokens.cached_tokens,
        )

    async def async_added_to_hass(self) -> None:
        last = await self.async_get_last_extra_data()
        data = last.as_dict() if last else None
        restored_input = (
            _restored_count(data.get("input_tokens")) if isinstance(data, dict) else None
        )
        restored_cached = (
            _restored_count(data.get("cached_tokens")) if isinstance(data, dict) else None
        )
        self._tracker.seed_cache_hit_rate(restored_input, restored_cached)
        await super().async_added_to_hass()


def _restored_count(value: Any) -> int | None:
    try:
        count = Decimal(str(value))
    except InvalidOperation:
        return None
    if not count.is_finite() or count < 0 or count != count.to_integral_value():
        return None
    return int(count)
