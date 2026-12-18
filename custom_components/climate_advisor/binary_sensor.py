"""Binary sensor platform for Climate Advisor: Windows recommended (Issue #1749).

Occupant view: Home Assistant can only read Climate Advisor's window advice as text (Your Next Action, the briefing,
the dashboard's Next 24 hours). This sensor is the same advice as a state an automation can use: ``on`` when the plan
says the windows should be open now, ``off`` when they should be closed or kept closed (humid air, warming outside, too
cool, no window period), unavailable while there is no plan yet (startup before the first plan, no forecast).

It reads the one plan the other surfaces read (``coordinator.windows_recommendation()`` ->
``timeline_surfaces.windows_recommendation``: the chart strip's "Win plan" row, with the Next Action card's live rule on
top); nothing is planned or decided here, and it is the plan's recommendation, not the door/window contact sensors'
state (Contact Sensors says what is open; this says what the plan wants).

Outdoor-air ventilation recommended (Issue #1914): ``on`` while bringing outdoor air in through the ventilator's bypass
or fresh-air mode would save heating or cooling now (``ventilation_signal``), with the plan's next start and stop and
the minutes it expects to save. Created only for a zone with the outdoor-air ventilation setting; off with the reason
``learning`` until Climate Advisor has learned what the bypass does in this house. Climate Advisor never runs it.

Blower would help balance (Issue #1587 step 5): ``on`` while running the furnace blower on its own would even out the
rooms now (someone is home, Climate Advisor's blower learning says it helps in this situation, the in-use rooms are at
least the zone's start spread apart and no fan rule keeps the blower off). It follows the learning, not the **Blower
Balancing Runs** switch, so a zone with Climate Advisor's runs off keeps the signal for its own automations. Created
for a zone with rooms and a forced-air thermostat; unavailable while the learning is off or the thermostat cannot run
its blower on its own.

Whole-house fan recommended (Issue #1940): ``on`` while Climate Advisor's own fan decision says the whole-house fan
should run now to cool the house with outdoor air, whoever runs it (Climate Advisor, the occupant, the home's own
automation), with the Automation switch on or off (``whf_signal``). Created for a zone whose fan mode is the
whole-house fan.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any, cast

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_point_in_time

from .automation import active_thresholds_for
from .blower_learning import (
    ATTR_BALANCING,
    ATTR_BLOCKED_BY,
    ATTR_CONTEXT,
    ATTR_SPREAD,
    ATTR_START_SPREAD,
    ATTR_VERDICT,
    WOULD_HELP_KEY,
    WouldHelp,
)
from .const import CONF_FAN_MODE, DOMAIN, FAN_MODE_WHOLE_HOUSE
from .coordinator import ClimateAdvisorCoordinator
from .entity import ClimateAdvisorEntity
from .indoor_temp import forced_air_thermostats
from .room_steering import uses_room_steering
from .room_steering_live import (
    KEY_ACTIVE,
    KEY_COOL_DEMAND,
    KEY_HEAT_DEMAND,
    RoomSteeringPublisher,
    SteeringSnapshot,
    publisher_for,
    remove_stale_steering_entities,
)
from .rooms import stored_rooms
from .temperature import FAHRENHEIT, display_delta, display_temp
from .timeline_surfaces import WindowsRecommendation
from .ventilation_signal import VENTILATION_RECOMMENDED_KEY, VentilationRecommendation, outdoor_air_ventilation_entity
from .whf_signal import WHF_RECOMMENDED_KEY, WhfSignal
from .zone_registry import ClimateAdvisorConfigEntry

_LOGGER = logging.getLogger(__name__)

# Coordinator-driven: entities never poll on their own, so no limit on parallel updates (quality scale, #1637).
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ClimateAdvisorConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Climate Advisor binary sensors from a config entry."""
    coordinator: ClimateAdvisorCoordinator = entry.runtime_data
    entities: list[BinarySensorEntity] = [ClimateAdvisorWindowsRecommendedBinarySensor(coordinator, entry)]
    # Issue #1353 step 4: a zone whose rooms steer gets its steering signals (demand per group, steering active).
    steering = uses_room_steering(stored_rooms(coordinator.config))
    remove_stale_steering_entities(hass, entry.entry_id, keep=steering)
    if steering:
        publisher = publisher_for(hass, coordinator, lambda: active_thresholds_for(coordinator), entry.async_on_unload)
        entities.extend(
            [
                ClimateAdvisorSteeringDemandBinarySensor(coordinator, entry, publisher, KEY_HEAT_DEMAND),
                ClimateAdvisorSteeringDemandBinarySensor(coordinator, entry, publisher, KEY_COOL_DEMAND),
                ClimateAdvisorSteeringActiveBinarySensor(coordinator, entry, publisher),
            ]
        )
    # Issue #1587 step 5: "blower would help balance", for a zone with rooms and a forced-air thermostat
    blower = bool(stored_rooms(coordinator.config)) and bool(forced_air_thermostats(coordinator.config))
    remove_stale_would_help_entity(hass, entry.entry_id, keep=blower)
    if blower:
        entities.append(ClimateAdvisorBlowerWouldHelpBinarySensor(coordinator, entry))
    # Issue #1914: "outdoor-air ventilation recommended", for a zone with an outdoor-air ventilation entity
    ventilation = outdoor_air_ventilation_entity(coordinator.config) is not None
    remove_stale_ventilation_entity(hass, entry.entry_id, keep=ventilation)
    if ventilation:
        entities.append(ClimateAdvisorVentilationRecommendedBinarySensor(coordinator, entry))
    # Issue #1940: "whole-house fan recommended", for a zone whose fan mode is the whole-house fan
    whf = coordinator.config.get(CONF_FAN_MODE) == FAN_MODE_WHOLE_HOUSE
    remove_stale_entity(hass, entry.entry_id, WHF_RECOMMENDED_KEY, keep=whf)
    if whf:
        entities.append(ClimateAdvisorWholeHouseFanRecommendedBinarySensor(coordinator, entry))
    async_add_entities(entities)


def remove_stale_entity(hass: HomeAssistant, entry_id: str, key: str, *, keep: bool) -> bool:
    """Remove the zone's binary sensor ``key`` from the registry when the zone no longer gets it (its setting was
    removed). True when one was removed."""
    if keep:
        return False
    registry = er.async_get(hass)
    entity_id = registry.async_get_entity_id("binary_sensor", DOMAIN, f"{entry_id}_{key}")
    if entity_id is None:
        return False
    registry.async_remove(entity_id)
    return True


def remove_stale_would_help_entity(hass: HomeAssistant, entry_id: str, *, keep: bool) -> bool:
    """Remove the zone's "blower would help balance" entity from the registry when the zone no longer has rooms or a
    forced-air thermostat (Issue #1587 step 5). True when one was removed."""
    return remove_stale_entity(hass, entry_id, WOULD_HELP_KEY, keep=keep)


def remove_stale_ventilation_entity(hass: HomeAssistant, entry_id: str, *, keep: bool) -> bool:
    """Remove the zone's "outdoor-air ventilation recommended" entity from the registry when the zone no longer has an
    outdoor-air ventilation entity (Issue #1914). True when one was removed."""
    return remove_stale_entity(hass, entry_id, VENTILATION_RECOMMENDED_KEY, keep=keep)


class ClimateAdvisorWindowsRecommendedBinarySensor(ClimateAdvisorEntity, BinarySensorEntity):
    """``on`` while the plan says the windows should be open now (Issue #1749).

    Attributes: ``next_open`` / ``next_close`` (ISO timestamps or None: the plan's next window-open and window-close
    steps), ``reason`` (a stable code, see ``timeline_surfaces.WINDOWS_REASONS``; translated by Home Assistant from
    ``state_attributes.reason``) and ``planned_today`` (another window period still starts later today).

    No ``device_class`` on purpose: the window class reads as the contact sensors' open/closed (on = open window),
    this says what the plan wants, and its states are translated by this integration ("Open now" / "Keep closed").
    """

    def __init__(
        self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry, key: str = "windows_recommended"
    ) -> None:
        """Initialize the sensor (unique id ``<entry_id>_windows_recommended``, name from strings.json)."""
        super().__init__(coordinator, entry, key)
        self._boundary_cancel: Callable[[], None] | None = None
        self._shown: tuple[Any, ...] | None = None
        self._cached: Any = None
        self._computed = False  # None is a real answer (no plan), so a flag says whether one was computed

    def _answer(self) -> Any:
        """The plan's answer as of the last write or refresh (computed once per write, with one ``now``): a
        ``WindowsRecommendation``, or the ventilation subclass's ``VentilationRecommendation``.

        Home Assistant reads ``available``, ``is_on`` and the attributes in one state write; they must show the same
        moment, and the plan is read once, not five times."""
        if not self._computed:
            self._recompute()
        return self._cached

    @property
    def _ca(self) -> ClimateAdvisorCoordinator:
        return cast(ClimateAdvisorCoordinator, self.coordinator)

    def _recompute(self) -> None:
        self._cached = self._ca.windows_recommendation()
        self._computed = True

    @property
    def available(self) -> bool:
        """Unavailable until the first plan exists (startup, no forecast), and while an update failed."""
        return bool(super().available) and self._answer() is not None

    @property
    def is_on(self) -> bool | None:
        """True when the plan says the windows should be open now; None (unknown) without a plan."""
        answer = self._answer()
        return None if answer is None else answer.on

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The plan's next open and close, the reason code and whether another period is planned later today."""
        answer: WindowsRecommendation | None = self._answer()
        if answer is None:
            return {}
        return {
            "next_open": answer.next_open.isoformat() if answer.next_open is not None else None,
            "next_close": answer.next_close.isoformat() if answer.next_close is not None else None,
            "reason": answer.reason,
            "planned_today": answer.planned_today,
        }

    # --- Fresh between cycles ---------------------------------------------------------------------------------------
    # The cycle writes the state with every other entity. Between cycles two things move the answer: the plan's own
    # steps (a window step can fall at any minute, 7:14 PM) and the live readings the card judges them against. One
    # timer at the next open or close step moves the state on time; the coordinator's 5-minute tick and its
    # out-of-cycle planning steps ask the entity to re-read, and it writes only when its answer changed.

    def _signature(self) -> tuple[Any, ...] | None:
        """What the entity shows now, to tell a changed answer from an unchanged one."""
        answer = self._answer()
        return (
            None
            if answer is None
            else (answer.on, answer.reason, answer.next_open, answer.next_close, answer.planned_today)
        )

    @callback
    def _handle_coordinator_update(self) -> None:
        """The cycle's write: also remember what was shown and arm the timer for the plan's next step."""
        self._recompute()
        self._shown = self._signature()
        super()._handle_coordinator_update()
        self._arm_boundary()

    @callback
    def _refresh(self) -> None:
        """Re-read the answer between cycles and write only when it changed."""
        self._recompute()
        signature = self._signature()
        if signature != self._shown:
            self._shown = signature
            self.async_write_ha_state()
        self._arm_boundary()

    async def async_added_to_hass(self) -> None:
        """Follow the coordinator's between-cycle refreshes and arm the first timer (the cycle may have run)."""
        await super().async_added_to_hass()
        self.async_on_remove(self._ca.async_add_windows_recommendation_listener(self._refresh))
        self._recompute()
        self._shown = self._signature()
        self._arm_boundary()

    async def async_will_remove_from_hass(self) -> None:
        """Cancel the boundary timer when the zone unloads."""
        self._cancel_boundary()
        await super().async_will_remove_from_hass()

    def _cancel_boundary(self) -> None:
        if self._boundary_cancel is not None:
            self._boundary_cancel()
            self._boundary_cancel = None

    def _arm_boundary(self) -> None:
        self._cancel_boundary()
        answer = self._answer()
        if answer is None:
            return
        if answer.refresh_at is not None:  # the next open or close step, or the close of a period the live rule holds
            self._boundary_cancel = async_track_point_in_time(self.hass, self._boundary_reached, answer.refresh_at)

    @callback
    def _boundary_reached(self, _now: Any) -> None:
        """The plan's next open or close step is due: re-read, write the flip and arm the next timer."""
        self._boundary_cancel = None
        self._refresh()


class ClimateAdvisorVentilationRecommendedBinarySensor(ClimateAdvisorWindowsRecommendedBinarySensor):
    """``on`` while outdoor-air ventilation (bypass / fresh-air mode) would save heating or cooling now (Issue #1914).

    Attributes: ``reason`` (a stable code, ``ventilation_signal.VENTILATION_REASONS``; ``learning`` until the bypass's
    effect is learned), ``next_start`` / ``next_stop`` (ISO timestamps or None: the plan's next period start and the
    end of the current or next period) and ``heating_minutes_saved`` / ``cooling_minutes_saved`` (what the current
    period, or else the next one, is expected to save; None without one). Refreshed like Windows recommended: every
    cycle, between cycles with it, and by a timer at the plan's next start or stop. No ``device_class``.
    """

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        """Initialize the sensor (unique id ``<entry_id>_ventilation_recommended``, name from strings.json)."""
        super().__init__(coordinator, entry, VENTILATION_RECOMMENDED_KEY)

    def _recompute(self) -> None:
        self._cached = self._ca.ventilation_recommendation()
        self._computed = True

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The reason code, the next start and stop and the minutes the period is expected to save."""
        answer: VentilationRecommendation | None = self._answer()
        if answer is None:
            return {}

        def minutes(value: float | None) -> int | None:
            return None if value is None else int(round(value))

        return {
            "reason": answer.reason,
            "next_start": answer.next_start.isoformat() if answer.next_start is not None else None,
            "next_stop": answer.next_stop.isoformat() if answer.next_stop is not None else None,
            "heating_minutes_saved": minutes(answer.heating_minutes_saved),
            "cooling_minutes_saved": minutes(answer.cooling_minutes_saved),
        }

    def _signature(self) -> tuple[Any, ...] | None:
        answer: VentilationRecommendation | None = self._answer()
        return None if answer is None else (answer.on, tuple(self.extra_state_attributes.items()))


class _ClimateAdvisorSteeringBinarySensor(ClimateAdvisorEntity, BinarySensorEntity):
    """Base of the zone's room-steering signals (Issue #1353 step 4): reads the zone's ``RoomSteeringPublisher``.

    Never "unavailable" for missing inputs (off then, with the reason in the attributes); only a failed zone update
    makes it unavailable. Writes only when what it shows changed.
    """

    def __init__(
        self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry, publisher: RoomSteeringPublisher, key: str
    ) -> None:
        super().__init__(coordinator, entry, key)
        self._publisher = publisher
        self._written: tuple[Any, ...] | None = None

    @property
    def _snap(self) -> SteeringSnapshot | None:
        return self._publisher.snapshot()

    @property
    def _unit(self) -> str:
        return str(cast(ClimateAdvisorCoordinator, self.coordinator).config.get("temp_unit", FAHRENHEIT))

    def _shown(self) -> tuple[Any, ...]:
        return (self.available, self.is_on, self.extra_state_attributes)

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


class ClimateAdvisorSteeringDemandBinarySensor(_ClimateAdvisorSteeringBinarySensor):
    """``on`` while the heating (or cooling) group's average needs heat (or cooling) by the per-room rule."""

    @property
    def is_on(self) -> bool:
        snap = self._snap
        if snap is None:
            return False
        return snap.heat_demand if self._attr_translation_key == KEY_HEAT_DEMAND else snap.cool_demand

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The group's average, its active rooms and those that read, and the edge it is judged against."""
        snap = self._snap
        if snap is None:
            return {}
        heating = self._attr_translation_key == KEY_HEAT_DEMAND
        group = snap.heating if heating else snap.cooling
        unit = self._unit
        return {
            "temperature": display_temp(group.average_f, unit),
            "target": display_temp(snap.target_heat_f if heating else snap.target_cool_f, unit),
            "active_rooms": list(group.active_ids),
            "reading_rooms": list(group.used_ids),
            "priority": snap.priority,
        }


class ClimateAdvisorSteeringActiveBinarySensor(_ClimateAdvisorSteeringBinarySensor):
    """``on`` while Climate Advisor is steering the thermostat on the rooms; off = the dampers' normal policy."""

    def __init__(
        self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry, publisher: RoomSteeringPublisher
    ) -> None:
        super().__init__(coordinator, entry, publisher, KEY_ACTIVE)

    @property
    def is_on(self) -> bool:
        snap = self._snap
        return bool(snap is not None and snap.active)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The group steering, the offset in force, the loop's state and why it stands down (if it does)."""
        snap = self._snap
        if snap is None:
            return {}
        return {
            "priority": snap.priority,
            "offset": display_delta(snap.offset_f, self._unit),
            "loop_state": snap.loop_state,
            "gate_reason": snap.gate_reason,
            "automation_enabled": snap.automation_enabled,
        }


class ClimateAdvisorBlowerWouldHelpBinarySensor(ClimateAdvisorEntity, BinarySensorEntity):
    """``on`` while running the furnace blower on its own would even out the rooms now (Issue #1587 step 5).

    Reads ``coordinator.blower_would_help()`` (``blower_learning.would_help``); re-read after every step of the zone's
    blower balancing (its 5-minute tick and every thermostat change) and with every zone update, written only when what
    it shows changed. Attributes: ``context`` and ``verdict`` (the situation now and what the learning says about it),
    ``spread`` and ``start_spread`` (the in-use rooms' spread and the zone's start spread, in the zone's unit),
    ``blocked_by`` (a rule keeping the blower off: ``fireplace``, ``humid_air_guard``, ``outdoor_air``,
    ``fan_restriction``, or None) and ``balancing`` (Climate Advisor is running the blower to balance the rooms now).
    """

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        """Initialize the sensor (unique id ``<entry_id>_blower_would_help_balance``, name from strings.json)."""
        super().__init__(coordinator, entry, WOULD_HELP_KEY)
        self._written: tuple[Any, ...] | None = None

    @property
    def _ca(self) -> ClimateAdvisorCoordinator:
        return cast(ClimateAdvisorCoordinator, self.coordinator)

    def _answer(self) -> WouldHelp | None:
        return self._ca.blower_would_help()

    @property
    def available(self) -> bool:
        """Unavailable while the learning does not apply or the blower cannot run on its own, and after a failed
        update."""
        return bool(super().available) and self._answer() is not None

    @property
    def is_on(self) -> bool | None:
        answer = self._answer()
        return None if answer is None else answer.on

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        answer = self._answer()
        if answer is None:
            return {}
        unit = str(self._ca.config.get("temp_unit", FAHRENHEIT))
        return {
            ATTR_CONTEXT: answer.context,
            ATTR_VERDICT: answer.verdict,
            ATTR_SPREAD: display_delta(answer.spread_f, unit),
            ATTR_START_SPREAD: display_delta(answer.start_spread_f, unit),
            ATTR_BLOCKED_BY: answer.blocked_by,
            ATTR_BALANCING: answer.running,
        }

    def _shown(self) -> tuple[Any, ...]:
        return (self.available, self.is_on, tuple(sorted(self.extra_state_attributes.items())))

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._ca.async_add_blower_would_help_listener(self._write_if_changed))
        self._written = self._shown()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._written = self._shown()
        super()._handle_coordinator_update()

    @callback
    def _write_if_changed(self) -> None:
        shown = self._shown()
        if shown != self._written:
            self._written = shown
            self.async_write_ha_state()


class ClimateAdvisorWholeHouseFanRecommendedBinarySensor(ClimateAdvisorEntity, BinarySensorEntity):
    """``on`` while Climate Advisor's own fan decision says the whole-house fan should run now (Issue #1940).

    Reads ``coordinator.whole_house_fan_recommendation()`` (``whf_signal.decide_whf_signal``), once per write so the
    state and its attributes show one moment; re-read with every zone update and on the coordinator's 5-minute tick
    (the windows-recommendation listeners), written only when what it shows changed. Attributes: ``reason`` (a plain
    code, ``whf_signal.REASONS``, translated from ``state_attributes.reason``), ``detail`` (the deciding rule's raw
    code, or None) and ``fan_running``. No ``device_class``: this is advice, not the fan's state.
    """

    def __init__(self, coordinator: ClimateAdvisorCoordinator, entry: ConfigEntry) -> None:
        """Initialize the sensor (unique id ``<entry_id>_whole_house_fan_recommended``, name from strings.json)."""
        super().__init__(coordinator, entry, WHF_RECOMMENDED_KEY)
        self._cached: WhfSignal | None = None
        self._computed = False
        self._written: tuple[Any, ...] | None = None

    @property
    def _ca(self) -> ClimateAdvisorCoordinator:
        return cast(ClimateAdvisorCoordinator, self.coordinator)

    def _recompute(self) -> None:
        self._cached = self._ca.whole_house_fan_recommendation()
        self._computed = True

    def _answer(self) -> WhfSignal | None:
        if not self._computed:
            self._recompute()
        return self._cached

    @property
    def available(self) -> bool:
        """Unavailable until the signal can be read, and after a failed update."""
        return bool(super().available) and self._answer() is not None

    @property
    def is_on(self) -> bool | None:
        answer = self._answer()
        return None if answer is None else answer.on

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        answer = self._answer()
        return {} if answer is None else answer.attributes()

    def _shown(self) -> tuple[Any, ...]:
        return (self.available, self.is_on, tuple(sorted(self.extra_state_attributes.items())))

    def _log_flip(self, shown: tuple[Any, ...]) -> None:
        if self._written is not None and shown[1] != self._written[1] and shown[1] is not None:
            attrs = self.extra_state_attributes
            _LOGGER.info(
                "Whole-house fan recommended: %s reason=%s detail=%s fan_running=%s",
                "on" if shown[1] else "off",
                attrs.get("reason"),
                attrs.get("detail"),
                attrs.get("fan_running"),
            )

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._ca.async_add_windows_recommendation_listener(self._refresh))
        self._recompute()
        self._written = self._shown()

    @callback
    def _handle_coordinator_update(self) -> None:
        self._recompute()
        shown = self._shown()
        self._log_flip(shown)
        self._written = shown
        super()._handle_coordinator_update()

    @callback
    def _refresh(self) -> None:
        """Re-read between cycles and write only when what it shows changed."""
        self._recompute()
        shown = self._shown()
        if shown != self._written:
            self._log_flip(shown)
            self._written = shown
            self.async_write_ha_state()
