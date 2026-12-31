"""Sensor platform for Climate Advisor.

Exposes the day classification, briefing, learning metrics, and next
recommended action as Home Assistant sensors for use in dashboards
and other automations.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, cast

from homeassistant.components.sensor import RestoreSensor, SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import PERCENTAGE, UnitOfTemperature, UnitOfTime
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from . import emitter_limiter as el
from . import i18n
from .automation import active_thresholds_for
from .const import (
    ATTR_AI_STATUS,
    ATTR_AUTOMATION_STATUS,
    ATTR_BRIEFING,
    ATTR_BRIEFING_SHORT,
    ATTR_COMPLIANCE_SCORE,
    ATTR_CONTACT_STATUS,
    ATTR_COOL_THRESHOLD,
    ATTR_DAY_TYPE,
    ATTR_EFFECTIVE_TARGET_TEMP,
    ATTR_FAN_OVERRIDE_SINCE,
    ATTR_FAN_RUNNING,
    ATTR_FAN_RUNTIME,
    ATTR_FAN_STATUS,
    ATTR_FORECAST_BIAS_CONFIDENCE,
    ATTR_FORECAST_HIGH,
    ATTR_FORECAST_HIGH_BIAS,
    ATTR_FORECAST_LOW,
    ATTR_FORECAST_LOW_BIAS,
    ATTR_HEAT_THRESHOLD,
    ATTR_INDOOR_TEMP,
    ATTR_LAST_ACTION_REASON,
    ATTR_LAST_ACTION_TIME,
    ATTR_LEARNING_SUGGESTION_MSGS,
    ATTR_LEARNING_SUGGESTIONS,
    ATTR_NEXT_ACTION,
    ATTR_NEXT_AUTOMATION_ACTION,
    ATTR_NEXT_AUTOMATION_TIME,
    ATTR_OCCUPANCY_MODE,
    ATTR_OUTDOOR_TEMP,
    ATTR_THERMAL_CONFIDENCE,
    ATTR_THERMAL_COOLING_RATE,
    ATTR_THERMAL_HEATING_RATE,
    ATTR_TREND,
    ATTR_TREND_MAGNITUDE,
    CONF_HEATING_SYSTEM,
    DAY_TYPE_COLD,
    DAY_TYPE_COOL,
    DAY_TYPE_HOT,
    DAY_TYPE_MILD,
    DAY_TYPE_WARM,
    DEFAULT_HEATING_SYSTEM,
    HEATING_SYSTEM_OPTIONS,
    OCCUPANCY_AWAY,
    OCCUPANCY_GUEST,
    OCCUPANCY_HOME,
    OCCUPANCY_VACATION,
    TEMP_SOURCE_INPUT_NUMBER,
    TEMP_SOURCE_SENSOR,
)
from .coordinator import ClimateAdvisorCoordinator
from .entity import ClimateAdvisorEntity
from .heating_demand import HEATING_DEMAND_KEY, REASON_HELD_FIRE, REASON_HELD_WINDOW, HeatingDemand
from .heating_demand_live import heating_demand_now, zone_can_heat
from .room_demand import STATE_COOL_NEEDED, STATE_HEAT_NEEDED, STATE_SATISFIED
from .room_steering import PRIORITY_OPTIONS, uses_room_steering
from .room_steering_live import (
    KEY_COMFORT_TARGET,
    KEY_PRIORITY,
    RoomSteeringPublisher,
    SteeringSnapshot,
    publisher_for,
    remove_stale_steering_entities,
)
from .room_tracker import (
    ATTR_MINUTES_OUTSIDE_TARGET,
    ATTR_TARGET,
    KIND_DELTA,
    KIND_DEMAND,
    RoomDemandTracker,
    RoomReading,
    remove_stale_room_entities,
    room_unique_id,
)
from .rooms import stored_rooms
from .runtime_today import KEY_COOLING, KEY_FAN, KEY_HEATING, RuntimeToday, runtime_day
from .temperature import CELSIUS, FAHRENHEIT, convert_delta, display_delta, display_temp
from .zone_registry import ClimateAdvisorConfigEntry

_LOGGER = logging.getLogger(__name__)

# Coordinator-driven: entities never poll on their own, so no limit on parallel updates (quality scale, #1637).
PARALLEL_UPDATES = 0

# Home Assistant's ``STATE_UNAVAILABLE``, spelled out so the lightweight test stubs (a mocked ``homeassistant.const``)
# compare against the real value.
_STATE_UNAVAILABLE = "unavailable"


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ClimateAdvisorConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Climate Advisor sensors from a config entry."""
    coordinator: ClimateAdvisorCoordinator = entry.runtime_data

    entities: list[SensorEntity] = [
        ClimateAdvisorDayTypeSensor(coordinator, entry),
        ClimateAdvisorTrendSensor(coordinator, entry),
        ClimateAdvisorNextActionSensor(coordinator, entry),
        ClimateAdvisorBriefingSensor(coordinator, entry),
        ClimateAdvisorComplianceSensor(coordinator, entry),
        ClimateAdvisorStatusSensor(coordinator, entry),
        ClimateAdvisorNextAutomationSensor(coordinator, entry),
        ClimateAdvisorNextAutomationTimeSensor(coordinator, entry),
        ClimateAdvisorOccupancySensor(coordinator, entry),
        ClimateAdvisorLastActionTimeSensor(coordinator, entry),
        ClimateAdvisorLastActionReasonSensor(coordinator, entry),
        ClimateAdvisorFanStatusSensor(coordinator, entry),
        ClimateAdvisorContactStatusSensor(coordinator, entry),
        ClimateAdvisorAIStatusSensor(coordinator, entry),
        ClimateAdvisorIndoorTempSensor(coordinator, entry),
        ClimateAdvisorOutdoorTempSensor(coordinator, entry),
        ClimateAdvisorForecastHighSensor(coordinator, entry),
        ClimateAdvisorForecastLowSensor(coordinator, entry),
        ClimateAdvisorEffectiveTargetTempSensor(coordinator, entry),
        ClimateAdvisorHeatThresholdSensor(coordinator, entry),
        ClimateAdvisorCoolThresholdSensor(coordinator, entry),
    ]
    if zone_can_heat(coordinator):  # Issue #1987: not for a cool-only zone
        entities.append(ClimateAdvisorHeatingDemandSensor(coordinator, entry))

    # Issue #2066: how long the equipment ran today, for the home's own energy and cost sums.
    runtime = RuntimeToday(hass, coordinator)
    coordinator.runtime_today = runtime
    entry.async_on_unload(lambda: setattr(coordinator, "runtime_today", None))
    entry.async_on_unload(runtime.async_start())
    entities.extend(
        ClimateAdvisorRuntimeTodaySensor(coordinator, entry, runtime, key)
        for key in (KEY_HEATING, KEY_COOLING, KEY_FAN)
    )

    # Issue #1353 (R3a PR 3): two sensors per room of the zone, fed by one tracker that lives as long as the entry.
    # A room deleted by any route leaves no entity behind (also removed when the options flow deletes it).
    zone_rooms = stored_rooms(coordinator.config)
    remove_stale_room_entities(hass, entry.entry_id, [str(room["id"]) for room in zone_rooms])
    if zone_rooms:
        tracker = RoomDemandTracker(hass, coordinator, zone_rooms, lambda: active_thresholds_for(coordinator))
        entry.async_on_unload(tracker.async_start())
        # The Rooms panel's endpoint reads each room's live state from the tracker (read only; Issue #1353 PR 5).
        coordinator.room_tracker = tracker
        entry.async_on_unload(lambda: setattr(coordinator, "room_tracker", None))
        for room in zone_rooms:
            entities.append(ClimateAdvisorRoomDemandSensor(coordinator, entry, tracker, room))
            entities.append(ClimateAdvisorRoomDeltaSensor(coordinator, entry, tracker, room))

    # Issue #1353 step 4: a zone whose rooms steer gets the steering priority and the normal comfort target.
    steering = uses_room_steering(zone_rooms)
    remove_stale_steering_entities(hass, entry.entry_id, keep=steering)
    if steering:
        publisher = publisher_for(hass, coordinator, lambda: active_thresholds_for(coordinator), entry.async_on_unload)
        entities.append(ClimateAdvisorSteeringPrioritySensor(coordinator, entry, publisher))
        entities.append(ClimateAdvisorSteeringComfortTargetSensor(coordinator, entry, publisher))

    async_add_entities(entities)
    _LOGGER.debug("Registered %d Climate Advisor sensor entities (rooms=%d)", len(entities), len(zone_rooms))


class ClimateAdvisorBaseSensor(ClimateAdvisorEntity, SensorEntity):
    """Base class for Climate Advisor sensors."""

    # Narrows CoordinatorEntity's generic coordinator to the zone's concrete coordinator (type-only, no runtime effect).
    coordinator: ClimateAdvisorCoordinator

    _empty_data_warned: bool = False
    _truncation_warned: bool = False
    _off_list_warned: bool = False

    def __init__(
        self,
        coordinator: ClimateAdvisorCoordinator,
        entry: ConfigEntry,
        key: str,
    ) -> None:
        """Initialize the sensor (unique id, translated name and zone device come from ClimateAdvisorEntity)."""
        super().__init__(coordinator, entry, key)
        self._key = key

    # --- Availability (quality scale entity-unavailable, Issue #1642) ---------------------------------------------
    # Every sensor is unavailable while the coordinator's last update failed (CoordinatorEntity). A sensor that shows
    # a reading of the house (Indoor / Outdoor Temperature, Forecast High / Low) is also unavailable while the source
    # behind that reading is gone, instead of showing the last value as if it were current. Plan and status sensors
    # stay available: Climate Advisor keeps deciding on its fallbacks, and Status names the outage.
    _source_check_failed_warned: bool = False

    def _source_entities(self) -> list[str | None]:
        """The configured entities this sensor's reading comes from; a change of one re-checks availability."""
        return []

    def _source_lost(self) -> bool:
        """True while the source behind this sensor's reading is gone (never, for a plan or status sensor)."""
        return False

    @property
    def available(self) -> bool:
        """Unavailable while the coordinator's last update failed or this sensor's source is gone (Issue #1642)."""
        if not super().available:
            return False
        try:
            return not self._source_lost()
        except Exception:  # noqa: BLE001 - an availability check must never break the state write
            if not self._source_check_failed_warned:
                _LOGGER.warning("Source check failed: sensor=%s (shown as available)", self._key, exc_info=True)
                self._source_check_failed_warned = True
            return True

    async def async_added_to_hass(self) -> None:
        """Also follow the source entities, so a lost or recovered source shows at once (Issue #1642)."""
        await super().async_added_to_hass()
        sources = sorted({entity_id for entity_id in self._source_entities() if entity_id})
        if sources:
            self.async_on_remove(async_track_state_change_event(self.hass, sources, self._async_source_changed))

    @callback
    def _async_source_changed(self, _event: Any) -> None:
        """Write the state only when the availability flips; the value itself follows the coordinator's cycle."""
        current = self.hass.states.get(self.entity_id) if self.entity_id else None
        if current is None:
            return
        if (current.state == _STATE_UNAVAILABLE) == self.available:
            self.async_write_ha_state()

    def _lang(self) -> str:
        """The language HA uses for entity names (D2): a shipped language, ``en`` when unreadable."""
        return i18n.hass_language(getattr(self, "hass", None))

    def _prose(self, value: Any) -> Any:
        """Render a coordinator value for display (Issue #1341, D6).

        A ``Msg``/``Code`` the coordinator provides, or a ``str`` carrier of one (``CodedText``, ``CardText``,
        ``MsgText``), is rendered in HA's language; plain prose (or anything else) passes through unchanged, so a
        value can migrate to a message without a change here.
        """
        if isinstance(value, i18n.Code):
            return i18n.render(value, self._lang())
        msg = i18n.msg_of(value)
        if msg is not None:
            return i18n.render(msg, self._lang())
        return value

    @staticmethod
    def _code_attrs(value: Any) -> dict[str, Any]:
        """Stable ``code``/``params`` attributes for automations: the status code (else the message key) and the
        message's wire params, for a ``Msg``/``Code`` or any ``str`` carrier of one.

        ``code`` is None (and ``params`` empty) while the coordinator still hands over plain prose.
        """
        if isinstance(value, i18n.Code):
            value = i18n.Msg(value.key)
        msg = i18n.msg_of(value)
        if msg is not None:
            return {"code": i18n.code_of(value) or msg.key, "params": msg.to_wire()["params"]}
        code = i18n.code_of(value)
        return {"code": code, "params": {}}

    def _raw(self, key: str | None = None) -> Any:
        """The coordinator's value for ``key`` (this sensor's own by default), before rendering."""
        return self.coordinator.data.get(key or self._key) if self.coordinator.data else None

    @property
    def native_value(self) -> Any:
        """Return the sensor value."""
        if self.coordinator.data:
            value = self._prose(self.coordinator.data.get(self._key))
            # ENUM sensors (#1637): Home Assistant rejects a state outside ``options``, which would break the
            # entity. A value outside the list (it should never happen) reads as unknown instead, logged once.
            options = getattr(self, "_attr_options", None)
            if options is not None and value is not None and value not in options:
                if not self._off_list_warned:
                    _LOGGER.warning(
                        "Sensor %s: value %r is not one of %s; reporting unknown", self._key, value, options
                    )
                    self._off_list_warned = True
                return None
            return value
        if not self._empty_data_warned:
            _LOGGER.debug(
                "Coordinator data empty for sensor %s — returning None",
                self._key,
            )
            self._empty_data_warned = True
        return None

    def _capped_state(self, text: str, *, limit: int = 250, level: int = logging.DEBUG) -> str:
        """Truncate text to HA's 255-char sensor state limit, logging once if triggered.

        This is a safety net, not the primary fix (Issue #555) — callers should shrink
        their source data so this rarely/never actually triggers.
        """
        if len(text) <= limit:
            return text
        if not self._truncation_warned:
            _LOGGER.log(
                level,
                "%s state truncated — %d chars exceeds %d-char limit",
                getattr(self, "name", None) or self._key,
                len(text),
                limit,
            )
            self._truncation_warned = True
        return text[: limit - 3] + "..."


class _ProseSensor(ClimateAdvisorBaseSensor):
    """A sensor whose state is occupant-facing prose (Issue #1341, D6).

    The state is rendered in HA's language when the coordinator hands over a message; ``code``/``params`` are the
    stable, language-independent form of the same value for automations (``code`` is None for legacy plain prose).
    """

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The message key and parameters behind the state."""
        return self._code_attrs(self._raw())


class ClimateAdvisorDayTypeSensor(ClimateAdvisorBaseSensor):
    """Sensor showing today's day type classification."""

    # Quality scale entity-device-class (#1637): a fixed set of values (the state names are in strings.json).
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [DAY_TYPE_HOT, DAY_TYPE_WARM, DAY_TYPE_MILD, DAY_TYPE_COOL, DAY_TYPE_COLD, "unknown"]

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, ATTR_DAY_TYPE)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Include trend info as attributes."""
        data = self.coordinator.data or {}
        unit = self.coordinator.config.get("temp_unit", FAHRENHEIT)
        return {
            "trend_direction": data.get(ATTR_TREND, "unknown"),
            # Issue #1048: internal degF delta -> the user's unit (scale only).
            "trend_magnitude": display_delta(data.get(ATTR_TREND_MAGNITUDE, 0), unit),
        }


class ClimateAdvisorTrendSensor(ClimateAdvisorBaseSensor):
    """Sensor showing the temperature trend.

    Disabled by default on new installs (quality scale ``entity-disabled-by-default``, #1637): the same
    direction and magnitude are attributes of the Day Type sensor. Existing installs keep it as it is.
    """

    _attr_entity_registry_enabled_default = False

    # Quality scale entity-device-class (#1637): a fixed set of values. The icon per state is in icons.json.
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["warming", "cooling", "stable", "unknown"]

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, ATTR_TREND)


class ClimateAdvisorNextActionSensor(_ProseSensor):
    """Sensor showing the next recommended human action."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, ATTR_NEXT_ACTION)


class ClimateAdvisorNextAutomationSensor(_ProseSensor):
    """Sensor showing the next scheduled automation action."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            ATTR_NEXT_AUTOMATION_ACTION,
        )


def _aware_datetime(value: Any) -> datetime | None:
    """A timezone-aware datetime for a TIMESTAMP sensor (Issue #1648), or None.

    Accepts a datetime or an ISO string; a naive one is read as Home Assistant's local time. Anything else is None.
    """
    if isinstance(value, str) and value:
        value = dt_util.parse_datetime(value)
    if not isinstance(value, datetime):
        return None
    return dt_util.as_local(value) if value.tzinfo is None else value


class ClimateAdvisorNextAutomationTimeSensor(ClimateAdvisorBaseSensor):
    """Sensor showing when the next automation action will execute.

    TIMESTAMP (quality scale entity-device-class, Issue #1648): the state is the moment itself, so a card shows it in
    the viewer's language and zone ("in 2 hours"), and an automation can trigger on it. The coordinator's value is the
    clock label (``status.clock``) the dashboard shows; its ``t`` parameter carries the datetime. No next action
    (``none``) reads as unknown.
    """

    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            entry,
            ATTR_NEXT_AUTOMATION_TIME,
        )

    @property
    def native_value(self) -> datetime | None:
        """The next automation action's time, timezone-aware."""
        msg = i18n.msg_of(self._raw())
        param = msg.params.get("t") if msg is not None else None
        return _aware_datetime(param.dt if isinstance(param, i18n.Time) else None)


class ClimateAdvisorBriefingSensor(ClimateAdvisorBaseSensor):
    """Sensor holding the full daily briefing text."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, ATTR_BRIEFING)

    @property
    def native_value(self) -> str | None:
        """Return the short TLDR briefing as the sensor state."""
        if not self.coordinator.data:
            return ""
        short = self.coordinator.data.get(ATTR_BRIEFING_SHORT, "")
        text = self._prose(short or self.coordinator.data.get(ATTR_BRIEFING, ""))
        return self._capped_state(text, level=logging.WARNING)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Store the full briefing text and untruncated TLDR, plus the state message's code/params."""
        data = self.coordinator.data or {}
        short = data.get(ATTR_BRIEFING_SHORT, "")
        return {
            "full_briefing": self._prose(data.get(ATTR_BRIEFING, "")),
            "tldr": self._prose(short),
            **self._code_attrs(short or data.get(ATTR_BRIEFING, "")),
        }


class ClimateAdvisorComplianceSensor(ClimateAdvisorBaseSensor):
    """Sensor showing the comfort compliance score."""

    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, ATTR_COMPLIANCE_SCORE)

    @property
    def native_value(self) -> float | None:
        """Return compliance as a percentage."""
        value = super().native_value
        if value is not None:
            return cast("float", round(value * 100, 1))
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Include learning suggestions count, comfort range context, and thermal model data."""
        data = self.coordinator.data or {}
        suggestions = data.get(ATTR_LEARNING_SUGGESTIONS, [])
        suggestion_msgs = [m for m in (data.get(ATTR_LEARNING_SUGGESTION_MSGS) or []) if isinstance(m, i18n.Msg)]
        today = self.coordinator.day_record.record
        unit = self.coordinator.config.get("temp_unit", FAHRENHEIT)
        attrs: dict[str, Any] = {
            "pending_suggestions": len(suggestions),
            # Issue #1341 (D6): the suggestion text in HA's language, with its stable key and params for automations.
            "suggestions": [self._prose(m) for m in suggestion_msgs],
            "suggestion_codes": [self._code_attrs(m) for m in suggestion_msgs],
            "comfort_violations_minutes_today": today.comfort_violations_minutes if today else 0.0,
            # Issue #1048: config comfort settings are internal degF; show them in the user's unit.
            "comfort_range_low": display_temp(self.coordinator.config.get("comfort_heat", 70), unit),
            "comfort_range_high": display_temp(self.coordinator.config.get("comfort_cool", 75), unit),
        }
        health = self.coordinator.observations.learning_health()
        thermal = self.coordinator.learning.get_thermal_model(learning_health=health)
        heat_rate_f = thermal.get("heating_rate_f_per_hour")
        cool_rate_f = thermal.get("cooling_rate_f_per_hour")
        attrs[ATTR_THERMAL_HEATING_RATE] = convert_delta(heat_rate_f, unit) if heat_rate_f is not None else None
        attrs[ATTR_THERMAL_COOLING_RATE] = convert_delta(cool_rate_f, unit) if cool_rate_f is not None else None
        attrs[ATTR_THERMAL_CONFIDENCE] = thermal.get("confidence", "none")
        # Issue #1512: the evidence behind the heat + cool rates (older evidence gives way as new cycles replace it,
        # never with time alone), not a cumulative counter.
        attrs["thermal_observation_count"] = thermal.get("observation_count_heat", 0) + thermal.get(
            "observation_count_cool", 0
        )
        health = thermal.get("learning_health", {})
        attrs["thermal_learning_health"] = (
            {
                obs_type: {
                    "attempts": h.get("attempts", 0),
                    "committed": h.get("committed", 0),
                    "rejections": h.get("rejections", {}),
                    "last_rejection_reason": (h["last_rejection"]["reason_code"] if h.get("last_rejection") else None),
                    # Issues #1512/#1516: why the latest heating/cooling run was not used (None when not recorded).
                    "last_rejection_signal_f": (
                        h["last_rejection"].get("signal_f") if h.get("last_rejection") else None
                    ),
                    "last_rejection_minutes": (h["last_rejection"].get("minutes") if h.get("last_rejection") else None),
                    "last_rejection_k_passive_source": (
                        h["last_rejection"].get("k_passive_source") if h.get("last_rejection") else None
                    ),
                }
                for obs_type, h in health.items()
                if isinstance(h, dict)
            }
            if health
            else {}
        )
        weather_bias = self.coordinator.learning.get_weather_bias()
        attrs[ATTR_FORECAST_HIGH_BIAS] = convert_delta(weather_bias.get("high_bias", 0.0), unit)
        attrs[ATTR_FORECAST_LOW_BIAS] = convert_delta(weather_bias.get("low_bias", 0.0), unit)
        attrs[ATTR_FORECAST_BIAS_CONFIDENCE] = weather_bias.get("confidence", "none")
        return attrs


class ClimateAdvisorStatusSensor(_ProseSensor):
    """Sensor showing the overall automation status."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, ATTR_AUTOMATION_STATUS)


class ClimateAdvisorOccupancySensor(ClimateAdvisorBaseSensor):
    """Sensor showing the current occupancy mode."""

    # Quality scale entity-device-class (#1637): a fixed set of values (the state names are in strings.json).
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [OCCUPANCY_HOME, OCCUPANCY_AWAY, OCCUPANCY_VACATION, OCCUPANCY_GUEST]

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        """Initialize the occupancy mode sensor."""
        super().__init__(coordinator, entry, ATTR_OCCUPANCY_MODE)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The arrival window (Issue #1981), or None when there is none."""
        arrival = getattr(self.coordinator, "arrival", None)
        return {"arrival_window": arrival.describe() if arrival is not None else None}


class ClimateAdvisorLastActionTimeSensor(ClimateAdvisorBaseSensor):
    """Sensor showing when the last HVAC action was taken (diagnostic: about Climate Advisor itself, #1637).

    TIMESTAMP (quality scale entity-device-class, Issue #1648): the engine records an ISO string (also what the
    dashboard and the saved state hold, unchanged); the sensor hands Home Assistant the aware datetime.
    """

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = SensorDeviceClass.TIMESTAMP

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, ATTR_LAST_ACTION_TIME)

    @property
    def native_value(self) -> datetime | None:
        """The last action's time, timezone-aware (None before the first action)."""
        return _aware_datetime(self._raw())


class ClimateAdvisorLastActionReasonSensor(ClimateAdvisorBaseSensor):
    """Sensor showing the reason for the last HVAC action (diagnostic: about Climate Advisor itself, #1637)."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, ATTR_LAST_ACTION_REASON)

    @property
    def native_value(self) -> str | None:
        """Return a truncated version for the state (HA 255 char limit)."""
        full = self._prose(self._raw() or "")
        if not full:
            return None
        return self._capped_state(full)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Store the full reason text as an attribute, with the stable code/params of its message."""
        raw = self._raw() or ""
        return {"full_reason": self._prose(raw), **self._code_attrs(raw)}


class ClimateAdvisorFanStatusSensor(_ProseSensor):
    """Sensor showing the current fan status (active/inactive/override/disabled).

    An ENUM-like state: the documented "Fan Status Values" tokens are what users' automations compare, so the
    state stays the raw English token in every language (never rendered through the catalog). The display name of
    the slug tokens comes from ``entity.sensor.fan_status.state.*`` (HA's own method); the stable ``code``/``params``
    are exposed as attributes.
    """

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, ATTR_FAN_STATUS)

    @property
    def native_value(self) -> Any:
        """The raw English fan-status token."""
        raw = self._raw()
        return str(raw) if raw is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose fan runtime and economizer phase as attributes."""
        if not self.coordinator.data:
            return {}
        return {
            "fan_runtime_minutes": round(self.coordinator.data.get(ATTR_FAN_RUNTIME, 0.0), 1),
            "fan_override_since": self.coordinator.data.get(ATTR_FAN_OVERRIDE_SINCE),
            "fan_running": self.coordinator.data.get(ATTR_FAN_RUNNING, False),
            **self._code_attrs(self._raw()),
            # Issue #1587 step 4: does the furnace blower on its own even out the rooms (per situation); only for a
            # zone with rooms and a forced-air thermostat
            **(
                {"blower_balance": self.coordinator.data["blower_balance"]}
                if self.coordinator.data.get("blower_balance") is not None
                else {}
            ),
        }


class ClimateAdvisorContactStatusSensor(_ProseSensor):
    """Sensor showing the current door/window contact sensor status."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, ATTR_CONTACT_STATUS)

    @property
    def icon(self) -> str:
        """Dynamic icon based on contact status."""
        # Issue #1341: decided from the sensors themselves, never from the (translated) summary text. Any open or
        # unreadable sensor shows the open door; no sensors, or all closed, shows the closed door.
        details = self.coordinator.status.contact_details()
        if any(d["open"] or d["unreadable"] for d in details):
            return "mdi:door-open"
        return "mdi:door-closed"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose per-sensor details as attributes."""
        details = self.coordinator.status.contact_details()
        open_count = sum(1 for d in details if d["open"])
        return {
            "sensor_count": len(details),
            "open_count": open_count,
            "paused_by_door": self.coordinator.automation_engine.is_paused_by_door,
            "natural_vent_active": self.coordinator.automation_engine.natural_vent_active,
            "sensors": details,
            **self._code_attrs(self._raw()),
        }


class ClimateAdvisorAIStatusSensor(ClimateAdvisorBaseSensor):
    """Sensor showing the AI integration status (diagnostic: about Climate Advisor itself, #1637)."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    # Quality scale entity-device-class (#1648): the fixed set ``AIClient.get_status()`` reports (the state
    # names are in strings.json). The states are unchanged.
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["active", "inactive", "error", "disabled", "circuit_open"]

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        """Initialize the AI status sensor."""
        super().__init__(coordinator, entry, ATTR_AI_STATUS)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return AI status details."""
        if self.coordinator.ai_client:
            status = self.coordinator.ai_client.get_status()
            return {
                "last_request_time": status.get("last_request_time"),
                "error_count": status.get("error_count", 0),
                "total_requests": status.get("total_requests", 0),
                # Issue #1336: the AI Task entity that writes the reports ("" = HA's preferred one)
                "ai_task_entity": status.get("ai_task_entity", ""),
                "circuit_breaker": status.get("circuit_breaker_state", "closed"),
                "auto_requests_today": status.get("auto_requests_today", 0),
                "manual_requests_today": status.get("manual_requests_today", 0),
            }
        return {"status": "disabled"}


class ClimateAdvisorIndoorTempSensor(ClimateAdvisorBaseSensor):
    """Current indoor temperature sensor, tracked by HA Recorder for long-term history.

    Reports in °F. HA automatically converts to °C for users with metric preferences.
    """

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        """Initialize the indoor temperature sensor."""
        super().__init__(coordinator, entry, ATTR_INDOOR_TEMP)

    def _source_entities(self) -> list[str | None]:
        config = self.coordinator.config
        return [config.get("climate_entity"), config.get("indoor_temp_entity"), config.get("sleep_indoor_temp_entity")]

    def _source_lost(self) -> bool:
        """No indoor reading: neither the configured sensor nor the thermostat answers now (Issue #1642).

        A dedicated sensor that fails while the thermostat still reads the room is not a loss: the thermostat's
        reading is a real one, and it is what Climate Advisor controls on.
        """
        return self._raw() is None or self.coordinator.readings.indoor_temp() is None


class ClimateAdvisorOutdoorTempSensor(ClimateAdvisorBaseSensor):
    """Current outdoor temperature sensor, tracked by HA Recorder for long-term history."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        """Initialize the outdoor temperature sensor."""
        super().__init__(coordinator, entry, ATTR_OUTDOOR_TEMP)

    def _source_entities(self) -> list[str | None]:
        config = self.coordinator.config
        dedicated = config.get("outdoor_temp_source") in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER)
        return [config.get("weather_entity"), config.get("outdoor_temp_entity") if dedicated else None]

    def _source_lost(self) -> bool:
        """No live outdoor reading (Issue #1642).

        With the weather service down, Climate Advisor keeps going on the kept forecast's value (Issue #1337); that
        is a forecast, not a reading, so this sensor shows unavailable unless a dedicated outdoor sensor still reads.
        A dedicated sensor that fails while the weather service is up falls back to the service: still a reading.
        """
        if self._raw() is None:
            return True
        if not self.coordinator.readings.weather_attrs_and_down()[1]:
            return False
        return self.coordinator.readings.live_dedicated_outdoor_temp() is None


class ClimateAdvisorEffectiveTargetTempSensor(ClimateAdvisorBaseSensor):
    """Always-populated "what is the house aiming for right now" temperature
    (Issue #998), regardless of which mechanism is responsible.

    Never goes unavailable during normal operation — see
    coordinator._compute_effective_target_now()'s docstring for the 3-tier
    priority (HVAC setpoint -> fan cycling target -> passive comfort-band edge).
    """

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        """Initialize the effective target temperature sensor."""
        super().__init__(
            coordinator,
            entry,
            ATTR_EFFECTIVE_TARGET_TEMP,
        )

    @property
    def native_value(self) -> Any:
        """The house's aim; while Radiant overshoot control lets the heating coast (Issue #1956), the lowered heat
        target, read live (also observe-only) so hardware Climate Advisor does not drive can follow it."""
        coast = el.coast_view_of(self.coordinator)
        if coast is not None:
            return float(coast["heat_f"])
        return super().native_value

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """``coast_adjusted`` {reason, lowered_by_f, until} while Radiant overshoot control lets the heating coast
        (Issue #1956); no attributes otherwise."""
        coast = el.coast_adjusted_attr(el.coast_view_of(self.coordinator))
        return {"coast_adjusted": coast} if coast else None


class _ClimateAdvisorThresholdSensor(ClimateAdvisorBaseSensor):
    """One edge of the comfort band Climate Advisor holds the house to right now (Issue #1345).

    Heat Threshold = the band floor (CA heats below it), Cool Threshold = the band ceiling (CA
    cools above it). Both read ONE ``automation.active_thresholds_for()`` result -- the same
    assembly as the status API's ``ca_target_heat`` / ``ca_target_cool`` -- so the sensors, the
    API and the thermostat arming can never disagree, and the two edges always come from the
    same band. Unlike Target Temperature they never mirror the thermostat's live setpoint, so
    an observe-only install sees what CA would hold, not what its own controller set.

    Native °F like the other temperature sensors; HA converts to the system unit.
    """

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _edge: str  # "heat" | "cool"
    _resolve_failed_warned: bool = False

    def _thresholds(self) -> dict[str, Any] | None:
        try:
            return active_thresholds_for(self.coordinator)
        except Exception:  # noqa: BLE001 - a resolver fault must not break the state write
            if not self._resolve_failed_warned:
                _LOGGER.warning("Threshold unavailable: sensor=%s", self._key, exc_info=True)
                self._resolve_failed_warned = True
            return None

    @property
    def native_value(self) -> float | None:
        """The threshold in °F, or None when it cannot be resolved."""
        thresholds = self._thresholds()
        if thresholds is None or thresholds[self._edge] is None:
            return None
        return float(thresholds[self._edge])

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Which band is in force (comfort / prefer_savings / sleep / away / vacation / tou_expansion).

        ``provisional`` is True right after a restart, before the first classification: the
        value is then a clock-only placeholder that nothing is armed with yet. ``at_safety_limit`` (Issue #1983) is
        True, and only present, while the zone's lowest (heat) / highest (cool) safe temperature sets this edge.
        """
        thresholds = self._thresholds()
        if thresholds is None:
            return {"context": None, "provisional": None}
        out = {"context": thresholds["context"], "provisional": thresholds["provisional"]}
        if self._edge == "heat" and thresholds.get("coast_adjusted"):
            out["coast_adjusted"] = thresholds["coast_adjusted"]  # Issue #1956: only while the heating coasts
        if thresholds.get(f"{self._edge}_at_safety"):
            out["at_safety_limit"] = True  # Issue #1983: only while the lowest / highest safe temperature holds it
        return out


class ClimateAdvisorHeatThresholdSensor(_ClimateAdvisorThresholdSensor):
    """Heat threshold in force: the comfort band floor (Issue #1345)."""

    _edge = "heat"

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        """Initialize the heat threshold sensor."""
        super().__init__(coordinator, entry, ATTR_HEAT_THRESHOLD)


class ClimateAdvisorCoolThresholdSensor(_ClimateAdvisorThresholdSensor):
    """Cool threshold in force: the comfort band ceiling (Issue #1345)."""

    _edge = "cool"

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        """Initialize the cool threshold sensor."""
        super().__init__(coordinator, entry, ATTR_COOL_THRESHOLD)


class ClimateAdvisorHeatingDemandSensor(ClimateAdvisorBaseSensor):
    """How much of its full output the zone's heating should give now, 0-100 % (Issue #1987, ``heating_demand``).

    Information only, for the user's own automation; empty until learned. Asked once per write, so the state and its
    attributes show one moment; re-read with every zone update and on the coordinator's 5-minute tick (the
    windows-recommendation listeners) and written there only when it changed. Attributes: ``learning``, ``reason`` (a
    plain code, ``heating_demand.REASONS``) and ``recent_error`` (points, whole days).
    """

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = PERCENTAGE
    _attr_suggested_display_precision = 0

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        """Initialize the heating demand sensor."""
        super().__init__(coordinator, entry, HEATING_DEMAND_KEY)
        self._answer: HeatingDemand | None = None
        self._last: int | None = None  # the last computed number, kept while a window is open or a fire burns

    def _recompute(self) -> HeatingDemand:
        answer = heating_demand_now(self.coordinator, self._last)
        if answer.reason not in (REASON_HELD_WINDOW, REASON_HELD_FIRE):
            self._last = answer.percent
        self._answer = answer
        return answer

    @property
    def native_value(self) -> int | None:
        """The demand in percent; None (unknown) while learning or without a reading."""
        return (self._answer or self._recompute()).percent

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """``learning``, ``reason`` and ``recent_error``."""
        return (self._answer or self._recompute()).attributes()

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self.coordinator.async_add_windows_recommendation_listener(self._refresh))

    @callback
    def _handle_coordinator_update(self) -> None:
        self._recompute()
        super()._handle_coordinator_update()

    @callback
    def _refresh(self) -> None:
        """Re-read between cycles and write only when it changed."""
        before = self._answer
        if self._recompute() != before:
            self.async_write_ha_state()


class ClimateAdvisorRuntimeTodaySensor(ClimateAdvisorBaseSensor, RestoreSensor):
    """Hours the zone's heating, cooling or fan ran today (Issue #2066, ``runtime_today``), from zero every night.

    After a crash today's record can be older than the last state written. The value then waits at that state until the
    record passes it: a value that drops during the day reads as a new day to Home Assistant's statistics, which would
    count the whole day again.
    """

    _attr_device_class = SensorDeviceClass.DURATION
    _attr_state_class = SensorStateClass.TOTAL_INCREASING
    _attr_native_unit_of_measurement = UnitOfTime.HOURS
    _attr_suggested_display_precision = 2

    def __init__(
        self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry, runtime: RuntimeToday, key: str
    ) -> None:
        """Initialize one runtime sensor."""
        super().__init__(coordinator, entry, key)
        self._runtime = runtime
        self._key = key
        self._restored: tuple[str, float] | None = None  # (day, hours) of the last state before the start

    @property
    def native_value(self) -> float | None:
        """Hours so far today; unknown while the thermostat has never reported heating or cooling."""
        hours = self._runtime.hours(self._key)
        if hours is None or self._restored is None:
            return hours
        day, restored = self._restored
        if day != runtime_day(dt_util.now()) or hours >= restored:
            self._restored = None
            return hours
        return restored

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        state, data = await self.async_get_last_state(), await self.async_get_last_sensor_data()
        if state is not None and data is not None and isinstance(data.native_value, int | float):
            self._restored = (runtime_day(state.last_updated), float(data.native_value))
        self.async_on_remove(self._runtime.async_add_listener(self._refresh))
        self.async_on_remove(self.coordinator.async_add_windows_recommendation_listener(self._refresh))

    @callback
    def _refresh(self) -> None:
        """The equipment changed, or the 5-minute tick."""
        self.async_write_ha_state()


class _ForecastTempSensor(ClimateAdvisorBaseSensor):
    """Today's forecast high or low (Issue #1642: unavailable while the weather service is missing or unavailable).

    Climate Advisor still plans on the kept forecast, and Day Type and the plan sensors keep showing that plan.
    """

    def _source_entities(self) -> list[str | None]:
        return [self.coordinator.config.get("weather_entity")]

    def _source_lost(self) -> bool:
        return self._raw() is None or self.coordinator.readings.weather_attrs_and_down()[1]


class ClimateAdvisorForecastHighSensor(_ForecastTempSensor):
    """Today's forecast high temperature, tracked by HA Recorder for long-term history."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        """Initialize the forecast high temperature sensor."""
        super().__init__(coordinator, entry, ATTR_FORECAST_HIGH)


class ClimateAdvisorForecastLowSensor(_ForecastTempSensor):
    """Today's forecast low temperature, tracked by HA Recorder for long-term history."""

    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        """Initialize the forecast low temperature sensor."""
        super().__init__(coordinator, entry, ATTR_FORECAST_LOW)


class _ClimateAdvisorRoomSensor(ClimateAdvisorEntity, SensorEntity):
    """Base of a room's two outputs (Issue #1353): follows one room of the zone through the shared tracker.

    Unique id ``<entry_id>_room_<room id>_<demand|delta>``; the name is the room's own name in the translated
    "{room} comfort demand" / "{room} comfort delta" (``translation_placeholders``). The room's result comes from the
    tracker, which decides on a sensor change and on every coordinator update; this entity writes its state only
    when what it would show changed (value, attributes or availability), never on a refresh that changed nothing.
    Unavailable (Home Assistant's own state) while the room's sensor reads nothing usable, or the zone's last
    coordinator update failed.
    """

    # Narrows CoordinatorEntity's generic coordinator to the zone's concrete coordinator (type-only, no runtime effect).
    coordinator: ClimateAdvisorCoordinator

    _kind: str
    _room_translation_key: str

    def __init__(
        self,
        coordinator: ClimateAdvisorCoordinator,
        entry: ConfigEntry,
        tracker: RoomDemandTracker,
        room: dict[str, Any],
    ) -> None:
        """Initialize the room's entity (the room's stored id keeps the unique id when it is renamed)."""
        self._room_id = str(room["id"])
        super().__init__(coordinator, entry, f"room_{self._room_id}_{self._kind}")
        self._attr_unique_id = room_unique_id(entry.entry_id, self._room_id, self._kind)
        self._attr_translation_key = self._room_translation_key
        self._attr_translation_placeholders = {"room": str(room.get("name") or self._room_id)}
        self._tracker = tracker
        self._source = str(room.get("sensor") or "")
        self._written: tuple[Any, ...] | None = None

    @property
    def _reading(self) -> RoomReading | None:
        return self._tracker.reading(self._room_id)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """No attributes by default (the demand sensor shows the numbers behind its state)."""
        return None

    @property
    def _unit(self) -> str:
        """The zone's display unit (``temp_unit``): the room's numbers are shown in it."""
        return str(self.coordinator.config.get("temp_unit", FAHRENHEIT))

    @property
    def _heating_system(self) -> str:
        """The zone's own ``heating_system`` setting (forced_air / radiators / underfloor); never detected.

        A value outside the three, or no stored option, reads as forced air, as everywhere else.
        """
        value = str(self.coordinator.config.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM))
        return value if value in HEATING_SYSTEM_OPTIONS else DEFAULT_HEATING_SYSTEM

    @property
    def available(self) -> bool:
        """Unavailable while the zone's last update failed or the room's sensor reads nothing usable."""
        reading = self._reading
        return super().available and reading is not None and reading.available

    def _snapshot(self) -> tuple[Any, ...]:
        return (self.available, self.native_value, self.extra_state_attributes)

    async def async_added_to_hass(self) -> None:
        """Follow the tracker: a changed result is written at once, not at the next cycle."""
        await super().async_added_to_hass()
        self.async_on_remove(self._tracker.async_add_listener(self._room_id, self._async_room_changed))
        self._written = self._snapshot()

    @callback
    def _async_room_changed(self) -> None:
        self._write_if_changed()

    @callback
    def _handle_coordinator_update(self) -> None:
        """A coordinator update re-reads the band in force, then writes only if something shown changed."""
        self._tracker.refresh(self._room_id)
        self._write_if_changed()

    def _write_if_changed(self) -> None:
        snapshot = self._snapshot()
        if snapshot != self._written:
            self._written = snapshot
            self.async_write_ha_state()


class ClimateAdvisorRoomDemandSensor(_ClimateAdvisorRoomSensor):
    """A room's comfort demand: ``heat_needed`` / ``cool_needed`` / ``satisfied`` against its own target (#1353, #1587).

    "Needed" = the room is outside its own target now: the comfort band in force (the same edges as the Heat / Cool
    Threshold sensors) moved by the room's target offset, widened by the Empty Room Margin while the room is not in use,
    and the zone's setback band itself while away or on vacation (Issue #1587, step 2), by more than the entry margin
    and with the hysteresis and minimum hold of ``room_demand.py``. Observe-only keeps publishing:
    ``automation_enabled`` says whether Climate Advisor is controlling. ``heating_system`` is the zone's own setting
    (forced_air / radiators / underfloor) so one automation can branch. It never moves a damper or valve.
    """

    _kind = KIND_DEMAND
    _room_translation_key = "room_comfort_demand"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = [STATE_HEAT_NEEDED, STATE_COOL_NEEDED, STATE_SATISFIED]

    @property
    def native_value(self) -> str | None:
        """The demand state, None while unavailable."""
        reading = self._reading
        return reading.state if reading is not None and reading.available else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The numbers behind the state in the zone's display unit (delta and offset are scale-only)."""
        reading = self._reading
        if reading is None:
            return {}
        unit = self._unit
        return {
            "source_entity": self._source,
            "temperature": display_temp(reading.temp_f, unit),
            "target_low": display_temp(reading.target_low_f, unit),
            "target_high": display_temp(reading.target_high_f, unit),
            "delta": display_delta(reading.delta_f, unit),
            "offset_from_main": display_delta(reading.offset_f, unit),
            "band_context": reading.band_context,
            "zone_hvac_action": reading.zone_hvac_action,
            "automation_enabled": reading.automation_enabled,
            "heating_system": self._heating_system,
            # Issue #1587 (step 2): the room's own target (the zone's range plus its offset; None while away or on
            # vacation, when only the setback applies) and its comfort score, minutes outside that target today.
            ATTR_TARGET: (
                {"low": display_temp(reading.own_low_f, unit), "high": display_temp(reading.own_high_f, unit)}
                if reading.own_low_f is not None and reading.own_high_f is not None
                else None
            ),
            ATTR_MINUTES_OUTSIDE_TARGET: reading.minutes_outside,
        }


class ClimateAdvisorRoomDeltaSensor(_ClimateAdvisorRoomSensor):
    """How far outside the comfort band a room is, signed, in the zone's display unit; 0 inside the band (#1353).

    Negative below the band's low edge, positive above its high edge. Disabled by default (the demand sensor carries
    the same number as its ``delta`` attribute). Its device class is ``temperature_delta`` (a difference of
    temperatures), NOT ``temperature``: Home Assistant converts a temperature-class value between units with the
    +32 / -32 offset, which is wrong for a difference, while ``temperature_delta`` converts by scale only, so a
    unit change (entity settings, or statistics) never turns a 2 degree gap into 35.6. The unit is set explicitly and
    the native value is the delta in the zone's display unit (``display_delta``, scale only). The class exists in
    every Home Assistant this integration supports (it is in 2025.11 and later; hacs.json asks for 2026.3).
    """

    _kind = KIND_DELTA
    _room_translation_key = "room_comfort_delta"
    _attr_entity_registry_enabled_default = False
    _attr_device_class = SensorDeviceClass.TEMPERATURE_DELTA
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_unit_of_measurement(self) -> str:
        """Degrees C when the zone displays Celsius, else degrees F."""
        return UnitOfTemperature.CELSIUS if self._unit == CELSIUS else UnitOfTemperature.FAHRENHEIT

    @property
    def native_value(self) -> float | None:
        """The signed delta, None while unavailable."""
        reading = self._reading
        return display_delta(reading.delta_f, self._unit) if reading is not None and reading.available else None


class _ClimateAdvisorSteeringSensor(ClimateAdvisorEntity, SensorEntity):
    """Base of the zone's room-steering sensors (Issue #1353 step 4): reads the zone's ``RoomSteeringPublisher``."""

    coordinator: ClimateAdvisorCoordinator

    def __init__(
        self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry, publisher: RoomSteeringPublisher, key: str
    ) -> None:
        super().__init__(coordinator, entry, key)
        self._publisher = publisher
        self._written: tuple[Any, ...] | None = None

    @property
    def _snap(self) -> SteeringSnapshot | None:
        return self._publisher.snapshot()

    def _shown(self) -> tuple[Any, ...]:
        return (self.available, self.native_value, self.extra_state_attributes)

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._publisher.async_add_listener(self._write_if_changed))
        self._written = self._shown()

    @callback
    def _handle_coordinator_update(self) -> None:
        # The publisher re-reads once per zone update (its own listener) and tells us; only availability is ours.
        self._write_if_changed()

    @callback
    def _write_if_changed(self) -> None:
        shown = self._shown()
        if shown != self._written:
            self._written = shown
            self.async_write_ha_state()


class ClimateAdvisorSteeringPrioritySensor(_ClimateAdvisorSteeringSensor):
    """Which steering group the thermostat is being steered for: ``none`` / ``heating`` / ``cooling``."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(PRIORITY_OPTIONS)

    def __init__(
        self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry, publisher: RoomSteeringPublisher
    ) -> None:
        super().__init__(coordinator, entry, publisher, KEY_PRIORITY)

    @property
    def native_value(self) -> str:
        snap = self._snap
        return snap.priority if snap is not None else PRIORITY_OPTIONS[0]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The rooms of the group steering now (empty when none is)."""
        snap = self._snap
        if snap is None or not snap.active:
            return {"rooms": []}
        group = snap.heating if snap.mode == "heat" else snap.cooling
        return {"rooms": list(group.used_ids)}


class ClimateAdvisorSteeringComfortTargetSensor(_ClimateAdvisorSteeringSensor):
    """The normal comfort target: what the thermostat would hold without the steering offset (°F, HA converts)."""

    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.FAHRENHEIT
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry, publisher: RoomSteeringPublisher
    ) -> None:
        super().__init__(coordinator, entry, publisher, KEY_COMFORT_TARGET)

    @property
    def native_value(self) -> float | None:
        snap = self._snap
        return None if snap is None or snap.comfort_target_f is None else round(snap.comfort_target_f, 1)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The heat and cool edges in force, in the zone's display unit (attributes are never converted by Home
        Assistant), and the mode the target belongs to."""
        snap = self._snap
        if snap is None:
            return {}
        unit = str(self.coordinator.config.get("temp_unit", FAHRENHEIT))
        return {
            "mode": snap.mode,
            "target_heat": display_temp(snap.target_heat_f, unit),
            "target_cool": display_temp(snap.target_cool_f, unit),
        }
