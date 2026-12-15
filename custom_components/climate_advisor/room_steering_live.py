"""The zone's room-steering entities: what they show and when they change (Issue #1353, step 4).

Occupant view: a zone whose rooms steer gets five entities a damper automation can follow (brodybuster, #1353):

* **Heating group demand** / **Cooling group demand** (on/off): the group's value (the average of the rooms that count,
  each reading less its own target offset, the highest priority present; Issue #1587) is outside the comfort band in
  force, on its side, by the per-room demand rule (``room_demand``: 0.5 F past the edge to turn on, 0.5 F back inside
  to turn off, 10-minute minimum hold). Off while the group has no active room that reads.
* **Steering priority** (none / heating / cooling): the group the thermostat is being steered for right now.
* **Normal comfort target**: what the thermostat would hold without the steering offset (separate from the raised or
  lowered setpoint the thermostat shows).
* **Room steering active** (on/off): Climate Advisor is steering on the rooms now. Off whenever it is not: observe
  only, no room active or reading, a stand-down (occupant change, fireplace, away, door/window, fan ...), the sleep
  window with a bedroom sensor, or after a restart until the loop has the rooms in hand. One safe-state signal: off =
  let the dampers go back to their normal policy.

Defined values: after a restart or a reload every entity starts from a fresh answer (no demand latch is stored: ten
minutes of hysteresis is not worth a stored format, as for the per-room demand); demand is off and priority is
``none`` while the inputs are unavailable, never "unavailable" themselves (only a failed zone update makes them
unavailable). Nothing here decides control: the engine's ``room_steering_view`` is a pure read of the step-1 loop.

One ``RoomSteeringPublisher`` per loaded zone that uses room steering, shared by the sensor and binary-sensor
platforms, re-read once on every coordinator update, on a 1-minute timer (the loop's own check interval) and whenever
a room sensor, an occupancy entity or either thermostat changes. Entities are told only when the snapshot changed.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util

from .const import CONF_SECOND_CLIMATE_ENTITY, REMOTE_OFFSET_CHECK_INTERVAL_S
from .engine_inputs import decide_sync
from .room_demand import STATE_COOL_NEEDED, STATE_HEAT_NEEDED, RoomLatch, decide_room_demand, latch_after
from .room_demand import latch_for_decision as _latch_for_decision
from .room_steering import (
    GROUP_NONE,
    MODE_COOL,
    MODE_HEAT,
    GroupReading,
    RoomSteeringView,
    steering_rooms,
)
from .room_targets import room_in_use_entity
from .rooms import stored_rooms

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

# The keys of the zone's steering entities (unique id ``<entry_id>_<key>``, translation key = key).
KEY_HEAT_DEMAND = "steering_heat_demand"
KEY_COOL_DEMAND = "steering_cool_demand"
KEY_ACTIVE = "steering_active"
KEY_PRIORITY = "steering_priority"
KEY_COMFORT_TARGET = "steering_comfort_target"
STEERING_ENTITY_KEYS = (KEY_HEAT_DEMAND, KEY_COOL_DEMAND, KEY_ACTIVE, KEY_PRIORITY, KEY_COMFORT_TARGET)

_PUBLISHER_ATTR = "room_steering_publisher"


@dataclass(frozen=True)
class SteeringSnapshot:
    """What the steering entities show (internal F; the entities convert)."""

    heat_demand: bool
    cool_demand: bool
    heating: GroupReading
    cooling: GroupReading
    priority: str
    active: bool
    mode: str | None
    loop_state: str | None
    gate_reason: str | None
    comfort_target_f: float | None
    target_heat_f: float | None
    target_cool_f: float | None
    offset_f: float
    automation_enabled: bool


def comfort_target_f(
    view_target_f: float | None, thermostat_mode: str | None, band: Mapping[str, Any] | None
) -> float | None:
    """The normal comfort target: the loop's last heat/cool target, else the band edge of the thermostat's mode.

    After a restart the loop has no target until Climate Advisor's first write; the band edge of the mode the
    thermostat is in (heat: the floor, cool: the ceiling) is what that write will hold. None with the thermostat in
    any other mode (off, heat_cool, fan only) and no target yet.
    """
    if view_target_f is not None:
        return view_target_f
    if not band:
        return None
    edge = {MODE_HEAT: "heat", MODE_COOL: "cool"}.get(str(thermostat_mode or ""))
    value = band.get(edge) if edge is not None else None
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def demand_from(
    group: GroupReading, band: Mapping[str, Any] | None, latch: RoomLatch, now: datetime
) -> tuple[bool, RoomLatch]:
    """``(on, latch to keep)`` for one group's demand: the per-room rule on the group's average, on the group's side
    (heating: ``heat_needed``; cooling: ``cool_needed``). Off with no reading."""
    latch_state, latch_since = _latch_for_decision(latch, now)
    decision = decide_room_demand(
        temp_f=group.average_f,
        band=band,
        latch_state=latch_state,
        latch_since=latch_since,
        last_seen=None,
        available=group.average_f is not None,
        now=now,
    )
    wanted = STATE_HEAT_NEEDED if group.mode == MODE_HEAT else STATE_COOL_NEEDED
    return decision.state == wanted, latch_after(latch, decision, now)


def steering_unique_id(entry_id: str, key: str) -> str:
    return f"{entry_id}_{key}"


@callback
def remove_stale_steering_entities(hass: HomeAssistant, entry_id: str, *, keep: bool) -> list[str]:
    """Remove the zone's steering entities from the registry when the zone no longer uses room steering."""
    if keep:
        return []
    registry = er.async_get(hass)
    wanted = {steering_unique_id(entry_id, key) for key in STEERING_ENTITY_KEYS}
    removed: list[str] = []
    for entry in list(er.async_entries_for_config_entry(registry, entry_id)):
        if entry.unique_id in wanted:
            registry.async_remove(entry.entity_id)
            removed.append(entry.entity_id)
    if removed:
        _LOGGER.info("Room steering entities removed: count=%d", len(removed))
    return removed


class RoomSteeringPublisher:
    """The steering snapshot of one loaded zone, re-read on change, and the entities listening to it."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: ClimateAdvisorCoordinator,
        band: Callable[[], Mapping[str, Any] | None],
    ) -> None:
        self._hass = hass
        self._coordinator = coordinator
        self._band = band
        self._latch: dict[str, RoomLatch] = {MODE_HEAT: RoomLatch(), MODE_COOL: RoomLatch()}
        self._snapshot: SteeringSnapshot | None = None
        self._listeners: list[Callable[[], None]] = []
        self._failed_warned = False

    @callback
    def async_start(self) -> Callable[[], None]:
        """Follow the rooms' sensors, their occupancy entities and the thermostat, plus a 1-minute re-read."""
        config = self._coordinator.config
        watched: set[str] = set()
        for room in steering_rooms(stored_rooms(config)):
            # Issue #1587: every steering room's one in-use entity (also a room saved before 1.0.40, which holds it as
            # occupancy_entity): "while in use" follows it, and since steps 2-3 an idle room counts only once it drifts.
            for value in (room.get("sensor"), room_in_use_entity(room)):
                if isinstance(value, str) and value:
                    watched.add(value)
        for key in ("climate_entity", CONF_SECOND_CLIMATE_ENTITY):  # either thermostat can be the one steered
            climate = config.get(key)
            if isinstance(climate, str) and climate:
                watched.add(climate)
        unsubs = [
            async_track_time_interval(self._hass, self._tick, timedelta(seconds=REMOTE_OFFSET_CHECK_INTERVAL_S)),
            # One re-read per zone update, shared by the five entities.
            self._coordinator.async_add_listener(self._updated),
        ]
        if watched:
            unsubs.append(async_track_state_change_event(self._hass, sorted(watched), self._changed))
        self.refresh()

        @callback
        def _stop() -> None:
            for unsub in unsubs:
                unsub()
            self._listeners.clear()

        return _stop

    @callback
    def _updated(self) -> None:
        self.refresh()

    @callback
    def _tick(self, _now: datetime) -> None:
        self.refresh()

    @callback
    def _changed(self, _event: Event[Any]) -> None:
        self.refresh()

    def snapshot(self) -> SteeringSnapshot | None:
        return self._snapshot

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.append(listener)

        @callback
        def _remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return _remove

    @callback
    def refresh(self) -> SteeringSnapshot | None:
        """Re-read the snapshot; tell the listeners only when it changed. Never raises (a failure keeps the last)."""
        try:
            new = self._build(dt_util.utcnow())
        except Exception:  # noqa: BLE001 - a display read must never break the coordinator or the platform
            if not self._failed_warned:
                self._failed_warned = True
                _LOGGER.warning("Room steering snapshot failed (entities keep their last values)", exc_info=True)
            return self._snapshot
        if new != self._snapshot:
            self._snapshot = new
            for listener in list(self._listeners):
                listener()
        return new

    def _build(self, now: datetime) -> SteeringSnapshot:
        coordinator = self._coordinator
        # The view reads the loop's gate, which reaches coordinator-owned facts: pass them in (#1443).
        view: RoomSteeringView = decide_sync(coordinator, coordinator.automation_engine.room_steering_view)
        band = self._band()
        heat_on, self._latch[MODE_HEAT] = demand_from(view.heating, band, self._latch[MODE_HEAT], now)
        cool_on, self._latch[MODE_COOL] = demand_from(view.cooling, band, self._latch[MODE_COOL], now)
        # The thermostat the loop steers: with a second thermostat, the source in use (Issue #1546), not the zone's own.
        climate = coordinator.automation_engine._steering_thermostat()
        live = self._hass.states.get(climate) if isinstance(climate, str) and climate else None
        thermostat_mode = getattr(live, "state", None) if live is not None else None
        heat_edge = band.get("heat") if band else None
        cool_edge = band.get("cool") if band else None
        return SteeringSnapshot(
            heat_demand=heat_on,
            cool_demand=cool_on,
            heating=view.heating,
            cooling=view.cooling,
            priority=view.priority if view.active else GROUP_NONE,
            active=view.active,
            mode=view.mode,
            loop_state=view.loop_state,
            gate_reason=view.gate_reason,
            comfort_target_f=comfort_target_f(view.comfort_target_f, thermostat_mode, band),
            target_heat_f=float(heat_edge) if isinstance(heat_edge, (int, float)) else None,
            target_cool_f=float(cool_edge) if isinstance(cool_edge, (int, float)) else None,
            offset_f=view.offset_f,
            automation_enabled=bool(coordinator.automation_enabled),
        )


def publisher_for(
    hass: HomeAssistant,
    coordinator: ClimateAdvisorCoordinator,
    band: Callable[[], Mapping[str, Any] | None],
    on_unload: Callable[[Callable[[], None]], None],
) -> RoomSteeringPublisher:
    """The zone's one publisher, made and started by whichever platform asks first; stopped with the entry."""
    existing = coordinator.__dict__.get(_PUBLISHER_ATTR)
    if isinstance(existing, RoomSteeringPublisher):
        return existing
    publisher = RoomSteeringPublisher(hass, coordinator, band)
    coordinator.__dict__[_PUBLISHER_ATTR] = publisher
    on_unload(publisher.async_start())

    def _forget() -> None:
        coordinator.__dict__.pop(_PUBLISHER_ATTR, None)

    on_unload(_forget)
    return publisher
