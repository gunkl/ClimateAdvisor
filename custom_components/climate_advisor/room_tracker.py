"""Per-room demand tracker: reads each room's sensor, decides, keeps the latch (Issue #1353, R3a PR 3).

Occupant view: every room a zone lists gets two sensors, "<room> comfort demand" (heat needed / cool needed /
satisfied) and "<room> comfort delta" (how far outside the comfort band the room is). This module is what makes
them: it reads the room's temperature sensor, asks the pure rule in ``room_demand.py`` and remembers the answer.
Climate Advisor only publishes the result; it never moves a damper or a register. Spec: ``docs/rooms-spec.md``.

One ``RoomDemandTracker`` per loaded zone, built by the sensor platform and released with the config entry. It
re-decides a room

* when the room's sensor changes state (``async_track_state_change_event``) or reports the same value again
  (``async_track_state_report_event``: a steady sensor that was silent comes back the moment it speaks), and
* when a minimum hold ends (a one-shot timer per room, armed only while a state is being held), so a steady
  room is released ten minutes after it is allowed to be, not at the next cycle, and
* whenever the zone's coordinator updates (each cycle and every refresh request, which is what a change of the
  occupancy mode, the classification or the schedule band causes): the room entities call ``refresh`` from their
  coordinator update, so the band in force is re-read at once, and a sensor that went silent is noticed.

The room entities are told only when the result changed (``RoomReading`` is a frozen dataclass: equality is the
test), so nothing is written to the state machine for a refresh that changed nothing.

The latch (the held state and when it was entered) lives in memory only. After a restart or a reload the first
reading starts a room fresh, with no minimum hold: the room shows the plain answer for the band in force. Persisting
it would add a stored format for ten minutes of hysteresis; the unit tests pin that the rule itself behaves the same
from a cold start.

A room is never re-validated here: its sensor may later have become the zone's main sensor, the outdoor sensor or a
thermostat companion, or lost its temperature class (the options form only checks when a room is saved). Such a room
evaluates normally, or shows unavailable when its sensor does not read; the overlap is logged once. Nothing here
raises into Home Assistant: a failed evaluation logs once and shows the room unavailable.

Room readings do not enter control, learning, the sleep offset loop or recalibration.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.const import UnitOfTemperature
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_state_report_event,
)
from homeassistant.util import dt as dt_util

from .const import (
    CONF_TEMP_UNIT,
    ROOM_MIN_HOLD_MINUTES,
    ROOM_STALE_MINUTES,
    TEMP_SOURCE_INPUT_NUMBER,
    TEMP_SOURCE_SENSOR,
)
from .room_demand import (
    STATE_UNAVAILABLE,
    band_edges,
    decide_room_demand,
    offset_from_main,
)
from .temperature import CELSIUS, FAHRENHEIT, is_timestamp_stale, read_sensor_state_f

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

KIND_DEMAND = "demand"
KIND_DELTA = "delta"
ROOM_ENTITY_KINDS = (KIND_DEMAND, KIND_DELTA)

# 0 K in degrees F is -459.67; reading a Kelvin number as if it were Celsius adds 273.15 * 9 / 5 = 491.67 F.
_KELVIN_AS_CELSIUS_OFFSET_F = 273.15 * 9.0 / 5.0


def room_unique_id(entry_id: str, room_id: str, kind: str) -> str:
    """The unique id of a room's entity: ``<entry_id>_room_<room id>_<demand|delta>`` (never changes with the name)."""
    return f"{entry_id}_room_{room_id}_{kind}"


def room_id_of_unique_id(entry_id: str, unique_id: str) -> str | None:
    """The room id inside a unique id built by ``room_unique_id`` for this entry, or None for any other unique id."""
    match = re.fullmatch(rf"{re.escape(entry_id)}_room_(.+)_({'|'.join(ROOM_ENTITY_KINDS)})", unique_id)
    return match.group(1) if match else None


@callback
def remove_stale_room_entities(hass: HomeAssistant, entry_id: str, keep_room_ids: Iterable[str]) -> list[str]:
    """Remove the entity registry entries of this zone's rooms that are not in ``keep_room_ids``.

    Run when a room is deleted (the options flow) and whenever the sensor platform is set up, so a room removed by
    any route leaves no orphaned entity behind. Returns the removed entity ids.
    """
    keep = set(keep_room_ids)
    registry = er.async_get(hass)
    removed: list[str] = []
    for entry in list(er.async_entries_for_config_entry(registry, entry_id)):
        room_id = room_id_of_unique_id(entry_id, entry.unique_id)
        if room_id is not None and room_id not in keep:
            registry.async_remove(entry.entity_id)
            removed.append(entry.entity_id)
    if removed:
        _LOGGER.info("Room entities removed: count=%d", len(removed))
    return removed


def read_room_temp_f(state: Any, default_unit: str) -> tuple[float | None, str | None]:
    """A room sensor's state as internal degrees F: ``(value_f, None)`` or ``(None, reason)``.

    Parsing, unavailable and non-finite handling are ``temperature.read_sensor_state_f``'s. The unit is the sensor's
    own ``unit_of_measurement`` when it is degrees F, degrees C or Kelvin (Home Assistant converts a temperature
    sensor to its unit system and says so there), else the zone's display unit ``default_unit``.
    """
    attributes = getattr(state, "attributes", None)
    unit_attr = attributes.get("unit_of_measurement") if isinstance(attributes, Mapping) else None
    if unit_attr == UnitOfTemperature.KELVIN:
        value_f, reason = read_sensor_state_f(state, CELSIUS)  # the number read as Celsius ...
        return (None if value_f is None else value_f - _KELVIN_AS_CELSIUS_OFFSET_F), reason  # ... then moved to Kelvin
    units: dict[Any, str] = {UnitOfTemperature.FAHRENHEIT: FAHRENHEIT, UnitOfTemperature.CELSIUS: CELSIUS}
    unit = units.get(unit_attr, default_unit)
    return read_sensor_state_f(state, unit)


def state_last_seen(state: Any) -> datetime | None:
    """When the sensor last reported: ``last_reported``, else ``last_updated`` (as ``temperature.is_sensor_stale``)."""
    seen = getattr(state, "last_reported", None) or getattr(state, "last_updated", None)
    return seen if isinstance(seen, datetime) else None


def read_room_temps_f(
    hass: HomeAssistant, rooms: Sequence[Mapping[str, Any]], default_unit: str, now: datetime
) -> dict[str, float | None]:
    """``{room id: internal F (2 dp) or None}`` for chart_log's ``room_temps`` field.

    A room that reads nothing (missing, unavailable, non-numeric) or whose sensor has been silent for more than
    ``ROOM_STALE_MINUTES`` is None: the same moments the room's output is unavailable.
    """
    out: dict[str, float | None] = {}
    for room in rooms:
        state = hass.states.get(str(room.get("sensor") or ""))
        value_f, _reason = read_room_temp_f(state, default_unit)
        if value_f is not None and is_timestamp_stale(state_last_seen(state), ROOM_STALE_MINUTES / 60, now):
            value_f = None
        out[str(room["id"])] = None if value_f is None else round(value_f, 2)
    return out


@dataclass(frozen=True)
class RoomReading:
    """One room's published result: the decision plus the facts the entities show. Internal degrees F throughout."""

    state: str
    temp_f: float | None
    delta_f: float | None
    target_low_f: float | None
    target_high_f: float | None
    band_context: str | None
    offset_f: float | None
    zone_hvac_action: str | None
    automation_enabled: bool

    @property
    def available(self) -> bool:
        """False while the room reads nothing usable (the entities then show Home Assistant's own "Unavailable")."""
        return self.state != STATE_UNAVAILABLE


class RoomDemandTracker:
    """The rooms of one loaded zone: their latest ``RoomReading`` and the in-memory latch behind it."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: ClimateAdvisorCoordinator,
        rooms: Sequence[Mapping[str, Any]],
        band: Callable[[], Mapping[str, Any] | None],
    ) -> None:
        """``rooms``: the stored room dicts (``rooms.stored_rooms``); ``band``: returns ``active_thresholds_for()``."""
        self._hass = hass
        self._coordinator = coordinator
        self._rooms: dict[str, Mapping[str, Any]] = {str(room["id"]): room for room in rooms}
        self._band = band
        self._latch: dict[str, tuple[str | None, datetime | None]] = {}
        self._readings: dict[str, RoomReading] = {}
        self._listeners: dict[str, list[Callable[[], None]]] = {}
        self._warned: set[tuple[str, str]] = set()
        self._hold_timers: dict[str, Callable[[], None]] = {}

    # --- Lifecycle -------------------------------------------------------------------------------------------
    @callback
    def async_start(self) -> Callable[[], None]:
        """Follow every room sensor, decide every room once, and return the function that stops it all."""
        self._log_overlaps()
        sensors = sorted({self._sensor_of(room) for room in self._rooms.values()} - {""})
        unsubs = (
            [
                async_track_state_change_event(self._hass, sensors, self._async_sensor_changed),
                async_track_state_report_event(self._hass, sensors, self._async_sensor_changed),
            ]
            if sensors
            else []
        )
        for room_id in self._rooms:
            self.refresh(room_id)

        @callback
        def _stop() -> None:
            for unsub in unsubs:
                unsub()
            for cancel in self._hold_timers.values():
                cancel()
            self._hold_timers.clear()
            self._listeners.clear()

        return _stop

    @callback
    def _async_sensor_changed(self, event: Event[Any]) -> None:
        """A change or a repeated report of a room sensor's state."""
        entity_id = event.data["entity_id"]
        for room_id, room in self._rooms.items():
            if self._sensor_of(room) == entity_id:
                self.refresh(room_id)

    # --- Reading ---------------------------------------------------------------------------------------------
    def reading(self, room_id: str) -> RoomReading | None:
        """The room's latest result, or None for an unknown room."""
        return self._readings.get(room_id)

    @callback
    def async_add_listener(self, room_id: str, listener: Callable[[], None]) -> Callable[[], None]:
        """Call ``listener`` whenever the room's result changes; returns the function that removes it."""
        listeners = self._listeners.setdefault(room_id, [])
        listeners.append(listener)

        @callback
        def _remove() -> None:
            if listener in listeners:
                listeners.remove(listener)

        return _remove

    @callback
    def refresh(self, room_id: str) -> RoomReading | None:
        """Decide the room now; tell its listeners only when the result changed. Never raises."""
        room = self._rooms.get(room_id)
        if room is None:
            return None
        try:
            new = self._evaluate(room_id, room)
        except Exception:  # noqa: BLE001 - a room must never break the sensor platform or the coordinator update
            self._warn_once(
                room_id, "evaluate", "Room evaluation failed: room=%s (shown as unavailable)", exc_info=True
            )
            self._latch.pop(room_id, None)
            new = RoomReading(STATE_UNAVAILABLE, None, None, None, None, None, None, None, False)
        self._arm_hold_timer(room_id)
        if new != self._readings.get(room_id):
            self._readings[room_id] = new
            for listener in list(self._listeners.get(room_id, ())):
                listener()
        return new

    def _arm_hold_timer(self, room_id: str) -> None:
        """While a state is inside its minimum hold, re-decide the room the moment the hold ends."""
        cancel = self._hold_timers.pop(room_id, None)
        if cancel is not None:
            cancel()
        since = self._latch.get(room_id, (None, None))[1]
        if since is None:
            return
        remaining = timedelta(minutes=ROOM_MIN_HOLD_MINUTES) - (dt_util.utcnow() - since)
        if remaining <= timedelta(0):
            return

        @callback
        def _hold_ended(_now: datetime) -> None:
            self._hold_timers.pop(room_id, None)
            self.refresh(room_id)

        self._hold_timers[room_id] = async_call_later(self._hass, remaining.total_seconds() + 1.0, _hold_ended)

    # --- Evaluation ------------------------------------------------------------------------------------------
    @staticmethod
    def _sensor_of(room: Mapping[str, Any]) -> str:
        return str(room.get("sensor") or "")

    def _evaluate(self, room_id: str, room: Mapping[str, Any]) -> RoomReading:
        coordinator = self._coordinator
        unit = coordinator.config.get(CONF_TEMP_UNIT, FAHRENHEIT)
        state = self._hass.states.get(self._sensor_of(room))
        temp_f, _reason = read_room_temp_f(state, unit)
        band = self._band()
        latch_state, latch_since = self._latch.get(room_id, (None, None))
        decision = decide_room_demand(
            temp_f=temp_f,
            band=band,
            latch_state=latch_state,
            latch_since=latch_since,
            last_seen=state_last_seen(state),
            available=temp_f is not None,
            now=dt_util.utcnow(),
        )
        self._latch[room_id] = (decision.latch_state, decision.latch_since)
        edges = band_edges(band)
        context = band.get("context") if band else None
        return RoomReading(
            state=decision.state,
            temp_f=temp_f,
            delta_f=decision.delta_f,
            target_low_f=edges[0] if edges else None,
            target_high_f=edges[1] if edges else None,
            band_context=context if isinstance(context, str) else None,
            offset_f=offset_from_main(temp_f, self._main_temp_f()),
            zone_hvac_action=coordinator._read_chart_hvac_action() or None,
            automation_enabled=bool(coordinator.automation_enabled),
        )

    def _main_temp_f(self) -> float | None:
        """The zone's always-primary indoor reading (never the sleep-window swap), None when it cannot be read."""
        try:
            return self._coordinator._get_indoor_temp_with_provenance().primary_value
        except Exception:  # noqa: BLE001 - the offset attribute must not take the room's decision down with it
            self._warn_once("zone", "main", "Main indoor reading failed for room offsets: scope=%s", exc_info=True)
            return None

    # --- Logging ---------------------------------------------------------------------------------------------
    def _warn_once(self, room_id: str, kind: str, message: str, *, exc_info: bool = False) -> None:
        if (room_id, kind) in self._warned:
            return
        self._warned.add((room_id, kind))
        _LOGGER.warning(message, room_id, exc_info=exc_info)

    def _log_overlaps(self) -> None:
        """Once per room: its sensor now also feeds the zone (main, outdoor or thermostat companion)."""
        coordinator = self._coordinator
        config = coordinator.config
        roles: dict[str, str] = {}
        if config.get("indoor_temp_source") in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
            roles[str(config.get("indoor_temp_entity"))] = "main indoor sensor"
        if config.get("outdoor_temp_source") in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
            roles[str(config.get("outdoor_temp_entity"))] = "outdoor sensor"
        for companion in coordinator._companion_temp_sensors():
            roles[companion] = "thermostat companion sensor"
        for room_id, room in self._rooms.items():
            role = roles.get(self._sensor_of(room))
            if role is not None:
                _LOGGER.info("Room sensor also feeds the zone: room=%s role=%s (evaluated as usual)", room_id, role)
