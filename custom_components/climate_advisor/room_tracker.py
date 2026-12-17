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
  room is released ten minutes after it is allowed to be, not at the next cycle,
* when a room's sensor reaches ``ROOM_STALE_MINUTES`` of silence (a one-shot timer per room armed at
  ``last seen + ROOM_STALE_MINUTES`` and re-armed on every report), so a silent sensor shows unavailable at 120
  minutes, not at some later cycle,
* when the thermostat's state changes (its ``hvac_action`` is shown on every room as ``zone_hvac_action``), and
* whenever the zone's coordinator updates (each cycle and every refresh request, which is what a change of the
  occupancy mode, the classification or the schedule band causes): the room entities call ``refresh`` from their
  coordinator update, so the band in force is re-read at once, and a sensor that went silent is noticed.

The room entities are told only when the result changed (``RoomReading`` is a frozen dataclass: equality is the
test), so nothing is written to the state machine for a refresh that changed nothing.

The latch (the held state and when it was entered) lives in memory only. After a restart or a reload the first
reading starts a room fresh, with no minimum hold: the room shows the plain answer for the band in force. Persisting
it would add a stored format for ten minutes of hysteresis; the unit tests pin that the rule itself behaves the same
from a cold start. While running, the latch survives a short dropout: a room whose sensor is unavailable or silent for
up to ``ROOM_DROPOUT_GRACE_MINUTES`` keeps its last held state and entry time (the entity shows unavailable meanwhile)
and decides with them when the sensor returns; the hold clock keeps running through the gap. A longer outage starts
the room fresh (pure helpers ``room_demand.latch_for_decision`` / ``latch_after``).

A room is never re-validated here: its sensor may later have become the zone's main sensor, the outdoor sensor or a
thermostat companion, or lost its temperature class (the options form only checks when a room is saved). Such a room
evaluates normally, or shows unavailable when its sensor does not read; the overlap is logged once. Nothing here
raises into Home Assistant: a failed evaluation logs once and shows the room unavailable.

Issue #1587 (Release 5, step 2): each room is judged against its own target, the zone's band in force moved by the
room's target offset, widened by the zone's Empty Room Margin while the room's in-use entity says it is not in use
(``room_targets``). While the zone is away or on vacation, rooms are ignored for comfort and only the setback applies:
the room is judged against the zone's setback band itself. Each room also keeps a comfort score for today, the minutes
its reading was outside its own target (Issue #1930: the reading, not the demand state's latch), counted from
midnight; the coordinator keeps today's minutes in the state file (``room_comfort``), so a restart continues the
count (the time it was not running is not counted).

Room readings do not enter learning, the sleep offset loop or recalibration; only steering rooms steer
(``room_steering``).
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
    CONF_SECOND_CLIMATE_ENTITY,
    CONF_TEMP_UNIT,
    INDOOR_SENSOR_STALE_HOURS,
    ROOM_MIN_HOLD_MINUTES,
    ROOM_STALE_MINUTES,
    TEMP_SOURCE_INPUT_NUMBER,
    TEMP_SOURCE_SENSOR,
)
from .indoor_temp import plausible_indoor_f
from .room_demand import (
    STATE_UNAVAILABLE,
    RoomLatch,
    band_delta_f,
    band_edges,
    decide_room_demand,
    latch_after,
    latch_for_decision,
    offset_from_main,
)
from .room_targets import (
    Band,
    ComfortTally,
    room_band,
    room_idle_margin_f,
    room_in_use,
    room_in_use_entity,
    room_target_band,
    room_target_offset_f,
    rooms_ignored,
    tally_after,
)
from .rooms import main_indoor_entity
from .source_router import second_source_of
from .temperature import (
    CELSIUS,
    FAHRENHEIT,
    is_sensor_stale,
    is_timestamp_stale,
    read_attribute_temp_f,
    read_sensor_state_f,
    stale_check_applies,
    state_last_seen,
)

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

# Issue #1587 (step 2): the demand sensor's attributes for the room's own target (approved name) and its comfort
# score (minutes outside its own target today). One constant each: the sensor, the docs and the tests read these.
ATTR_TARGET = "target"
ATTR_MINUTES_OUTSIDE_TARGET = "minutes_outside_target"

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
    # Issue #1587 (step 2): the room's own target (the zone band in force plus its offset; None while away or on
    # vacation, when rooms are ignored and only the setback applies), whether it is in use (None while ignored), and
    # its comfort score: whole minutes outside its own target today. ``target_low_f`` / ``target_high_f`` above are the
    # edges it is judged against now (its own target, widened by the Empty Room Margin while not in use).
    own_low_f: float | None = None
    own_high_f: float | None = None
    in_use: bool | None = None
    minutes_outside: int = 0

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
        self._latch: dict[str, RoomLatch] = {}
        self._readings: dict[str, RoomReading] = {}
        self._listeners: dict[str, list[Callable[[], None]]] = {}
        self._warned: set[tuple[str, str]] = set()
        self._hold_timers: dict[str, Callable[[], None]] = {}
        # room id -> (the sensor timestamp the timer was armed for, cancel): re-armed only when the timestamp moves.
        self._stale_timers: dict[str, tuple[datetime, Callable[[], None]]] = {}
        self._last_seen: dict[str, datetime | None] = {}
        # Issue #1587: today's comfort minutes start from what the coordinator read back from the state file.
        restored = getattr(coordinator, "_restored_room_comfort", None) or {}
        self._tally: dict[str, ComfortTally] = {
            room_id: tally for room_id, tally in restored.items() if room_id in self._rooms
        }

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
        # The thermostat's hvac_action is shown on every room (zone_hvac_action) and drives nothing else here: follow
        # its state changes only (a repeated report changes nothing shown). Issue #1546: both thermostats of a zone
        # with a second one, so the zone action shown follows whichever runs.
        thermostats = self._thermostats()
        if thermostats:
            unsubs.append(async_track_state_change_event(self._hass, list(thermostats), self._async_sensor_changed))
        # Issue #1587 (step 2): a room's in-use entity decides its band (its own target, or widened while not in use).
        in_use = sorted({room_in_use_entity(room) or "" for room in self._rooms.values()} - {""})
        if in_use:
            unsubs.append(async_track_state_change_event(self._hass, in_use, self._async_sensor_changed))
        for room_id in self._rooms:
            self.refresh(room_id)

        @callback
        def _stop() -> None:
            for unsub in unsubs:
                unsub()
            for cancel in self._hold_timers.values():
                cancel()
            self._hold_timers.clear()
            for _seen, cancel_stale in self._stale_timers.values():
                cancel_stale()
            self._stale_timers.clear()
            self._listeners.clear()

        return _stop

    def _thermostats(self) -> tuple[str, ...]:
        """The zone's thermostats: the main one, and the second one when one is saved (Issue #1546)."""
        config = self._coordinator.config
        main = str(config.get("climate_entity") or "")
        second = second_source_of(config, main, CONF_SECOND_CLIMATE_ENTITY)
        return tuple(e for e in (main, second) if e)

    @callback
    def _async_sensor_changed(self, event: Event[Any]) -> None:
        """A change or a repeated report of a room sensor's state, or a change of the thermostat's state."""
        entity_id = event.data["entity_id"]
        thermostat = entity_id in self._thermostats()
        for room_id, room in self._rooms.items():
            if thermostat or entity_id in (self._sensor_of(room), room_in_use_entity(room)):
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
            self._last_seen[room_id] = None
            tally = self._tally.get(room_id, ComfortTally())
            new = RoomReading(
                STATE_UNAVAILABLE, None, None, None, None, None, None, None, False, minutes_outside=int(tally.minutes)
            )
        self._arm_hold_timer(room_id)
        self._arm_stale_timer(room_id)
        if new != self._readings.get(room_id):
            self._readings[room_id] = new
            for listener in list(self._listeners.get(room_id, ())):
                listener()
        return new

    def comfort_tallies(self) -> dict[str, ComfortTally]:
        """Each room's comfort tally (a copy), for the state file (Issue #1587)."""
        return {room_id: tally for room_id, tally in self._tally.items() if room_id in self._rooms}

    def _arm_hold_timer(self, room_id: str) -> None:
        """While a state is inside its minimum hold, re-decide the room the moment the hold ends."""
        cancel = self._hold_timers.pop(room_id, None)
        if cancel is not None:
            cancel()
        since = self._latch.get(room_id, RoomLatch()).since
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

    def _arm_stale_timer(self, room_id: str) -> None:
        """Re-decide the room the moment its sensor has been silent for ``ROOM_STALE_MINUTES``.

        One one-shot per room at ``last seen + ROOM_STALE_MINUTES`` (one second after, as the rule is "more than"),
        kept while the sensor's last-seen time is unchanged and re-armed when it moves, so a silent sensor shows
        unavailable at 120 minutes and not at the next coordinator cycle that happens to follow.
        """
        seen = self._last_seen.get(room_id)
        armed = self._stale_timers.get(room_id)
        if armed is not None and armed[0] == seen:
            return
        if armed is not None:
            armed[1]()
            del self._stale_timers[room_id]
        if seen is None:
            return
        try:
            remaining = timedelta(minutes=ROOM_STALE_MINUTES) - (dt_util.utcnow() - seen)
        except TypeError:  # naive against aware: the rule treats such a time as fresh forever, so no timer
            return
        if remaining < timedelta(0):
            return  # already stale: the room is unavailable now, a report re-arms

        @callback
        def _went_silent(_now: datetime) -> None:
            self._stale_timers.pop(room_id, None)
            self.refresh(room_id)

        self._stale_timers[room_id] = (
            seen,
            async_call_later(self._hass, remaining.total_seconds() + 1.0, _went_silent),
        )

    # --- Evaluation ------------------------------------------------------------------------------------------
    @staticmethod
    def _sensor_of(room: Mapping[str, Any]) -> str:
        return str(room.get("sensor") or "")

    def _evaluate(self, room_id: str, room: Mapping[str, Any]) -> RoomReading:
        coordinator = self._coordinator
        unit = coordinator.config.get(CONF_TEMP_UNIT, FAHRENHEIT)
        state = self._hass.states.get(self._sensor_of(room))
        temp_f, _reason = read_room_temp_f(state, unit)
        zone_band = self._band()
        band, own, in_use = self._room_band(room, zone_band)
        now = dt_util.utcnow()
        held = self._latch.get(room_id, RoomLatch())
        latch_state, latch_since = latch_for_decision(held, now)
        last_seen = state_last_seen(state)
        self._last_seen[room_id] = last_seen
        decision = decide_room_demand(
            temp_f=temp_f,
            band=band,
            latch_state=latch_state,
            latch_since=latch_since,
            last_seen=last_seen,
            available=temp_f is not None,
            now=now,
        )
        self._latch[room_id] = latch_after(held, decision, now)
        edges = band_edges(band)
        # Issue #1587 (step 2): the comfort score counts the time the room is outside its own target (the band it is
        # judged against); nothing counts while the zone is away or on vacation (``own`` is None then: rooms are
        # ignored) or while the room reads nothing usable. Issue #1930: the reading itself decides, not the demand
        # state, whose hysteresis and minimum hold keep "heat needed" on after the room is back inside its target.
        outside = (
            own is not None
            and decision.state != STATE_UNAVAILABLE
            and temp_f is not None
            and edges is not None
            and band_delta_f(temp_f, *edges) != 0.0
        )
        tally = self._tally_after(room_id, now, outside)
        context = zone_band.get("context") if zone_band else None
        return RoomReading(
            state=decision.state,
            temp_f=temp_f,
            delta_f=decision.delta_f,
            target_low_f=edges[0] if edges else None,
            target_high_f=edges[1] if edges else None,
            band_context=context if isinstance(context, str) else None,
            offset_f=offset_from_main(temp_f, self._safe_main_temp_f(room_id)),
            zone_hvac_action=coordinator._read_chart_hvac_action() or None,
            automation_enabled=bool(coordinator.automation_enabled),
            own_low_f=own.low_f if own is not None else None,
            own_high_f=own.high_f if own is not None else None,
            in_use=in_use,
            minutes_outside=int(tally.minutes),
        )

    def _room_band(
        self, room: Mapping[str, Any], zone_band: Mapping[str, Any] | None
    ) -> tuple[Mapping[str, Any] | None, Band | None, bool | None]:
        """``(band judged against, the room's own target, in use)`` for the zone's band in force (Issue #1587).

        The room's own target is the zone's band moved by its target offset; while the room is not in use it is
        judged against that target widened by the zone's Empty Room Margin. While the zone is away or on vacation,
        rooms are ignored for comfort: the room is judged against the zone's setback band itself, and the target and
        in use are None. No usable zone band: the zone's (unusable) band, so the room shows unavailable as before.
        """
        edges = band_edges(zone_band)
        if edges is None or zone_band is None or rooms_ignored(getattr(self._coordinator, "_occupancy_mode", None)):
            return zone_band, None, None
        zone = Band(*edges)
        entity_id = room_in_use_entity(room)
        live = self._hass.states.get(entity_id) if entity_id else None
        in_use = room_in_use(room, getattr(live, "state", None) if live is not None else None)
        own = room_target_band(zone, room_target_offset_f(room))
        judged = room_band(zone, room, in_use=in_use, idle_margin_f=room_idle_margin_f(self._coordinator.config))
        return {**zone_band, "heat": judged.low_f, "cool": judged.high_f}, own, in_use

    def _tally_after(self, room_id: str, now: datetime, outside: bool) -> ComfortTally:
        """The room's comfort tally after this judgement; today is the local day (Home Assistant's time zone)."""
        local = dt_util.as_local(now)
        day_start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        tally = tally_after(
            self._tally.get(room_id, ComfortTally()), now=now, day=local.date(), day_start=day_start, outside=outside
        )
        self._tally[room_id] = tally
        return tally

    def _safe_main_temp_f(self, room_id: str) -> float | None:
        """The main reading for the offset, or None when it cannot be read or is implausible; never raises.

        The offset is a side fact of the room: a failing or glitching main sensor blanks ``offset_from_main`` only (the
        failure logged once at debug) and never makes the room unavailable. A reading outside the plausible indoor
        range (the one the indoor resolver applies, ``indoor_temp.MIN/MAX_PLAUSIBLE_INDOOR_F``) is treated as no
        reading, so a thermostat glitch cannot produce a huge offset.
        """
        try:
            main_f = self._main_temp_f()
        except Exception:  # noqa: BLE001 - the offset must never take the room down with it
            if (room_id, "main_offset") not in self._warned:
                self._warned.add((room_id, "main_offset"))
                _LOGGER.debug("Main indoor reading for the room offset failed: room=%s", room_id, exc_info=True)
            return None
        if main_f is not None and not plausible_indoor_f(main_f):
            return None
        return main_f

    def _main_temp_f(self) -> float | None:
        """The zone's main indoor reading in F for the offset, read without the indoor resolver's side effects.

        The resolver (``_get_indoor_temp_with_provenance``) keeps companion and recalibration state, so it must not run
        on every room event. This reads the same entity it would call primary: the configured indoor sensor (or
        ``input_number``) when that is the source, else the thermostat's ``current_temperature``. The sensor is read
        exactly like the resolver reads it (the zone's unit, ``read_sensor_state_f``), the same reading the Rooms
        balance panel gets from chart_log's ``indoor_sensors``, and a silent sensor (``INDOOR_SENSOR_STALE_HOURS``;
        not an ``input_number``) reads nothing, so the offset is None. Not the sleep-window swap, and not the finer
        companion sensor a thermostat may have (a display difference of a fraction of a degree).
        """
        config = self._coordinator.config
        unit = config.get(CONF_TEMP_UNIT, FAHRENHEIT)
        source = config.get("indoor_temp_source")
        if source in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
            entity_id = main_indoor_entity(config)
            state = self._hass.states.get(entity_id)
            value_f, _reason = read_sensor_state_f(state, unit)
            if (
                value_f is not None
                and stale_check_applies(entity_id, source)
                and is_sensor_stale(state, INDOOR_SENSOR_STALE_HOURS, dt_util.utcnow())
            ):
                return None
            return value_f
        thermostat = self._hass.states.get(main_indoor_entity(config))
        return read_attribute_temp_f(thermostat, "current_temperature", unit)[0]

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
            roles[main_indoor_entity(config)] = "main indoor sensor"
        if config.get("outdoor_temp_source") in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
            roles[str(config.get("outdoor_temp_entity"))] = "outdoor sensor"
        for companion in coordinator._companion_temp_sensors():
            roles[companion] = "thermostat companion sensor"
        for room_id, room in self._rooms.items():
            role = roles.get(self._sensor_of(room))
            if role is not None:
                _LOGGER.info("Room sensor also feeds the zone: room=%s role=%s (evaluated as usual)", room_id, role)
