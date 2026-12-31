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
  only, no room active or reading (the fireplace room is left out while the fire burns, Issue #1920), a stand-down
  (occupant change, fireplace, away, door/window, fan ...), the sleep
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
import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event, async_track_time_interval
from homeassistant.util import dt as dt_util

from .chart_log import _parse_ts
from .const import (
    CONF_FIREPLACE_ROOM_SENSOR,
    CONF_SECOND_CLIMATE_ENTITY,
    REMOTE_CONTEXT_SLEEP,
    REMOTE_OFFSET_CHECK_INTERVAL_S,
)
from .engine_inputs import decide_sync
from .room_balance import LiveRoom
from .room_demand import STATE_COOL_NEEDED, STATE_HEAT_NEEDED, RoomLatch, decide_room_demand, latch_after
from .room_demand import latch_for_decision as _latch_for_decision
from .room_steering import (
    GROUP_COOLING,
    GROUP_HEATING,
    GROUP_NONE,
    GROUP_OF_MODE,
    MODE_COOL,
    MODE_HEAT,
    GroupReading,
    RoomSteeringView,
    steering_rooms,
)
from .room_targets import room_in_use_entity
from .rooms import fire_room, main_indoor_entity, stored_rooms
from .temperature import display_delta, display_temp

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
    # Issue #1903 (display only, for the Rooms card's "why"): the loop's context now, the steered thermostat's mode and
    # observe only.
    context: str | None = None
    thermostat_mode: str | None = None
    observe_only: bool = False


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
        view: RoomSteeringView = decide_sync(coordinator, coordinator.automation_engine.steering.room_steering_view)
        band = self._band()
        heat_on, self._latch[MODE_HEAT] = demand_from(view.heating, band, self._latch[MODE_HEAT], now)
        cool_on, self._latch[MODE_COOL] = demand_from(view.cooling, band, self._latch[MODE_COOL], now)
        # Issue #1985: a side whose every thermostat is completely off while nobody is home asks for nothing, so the
        # user's own hardware that follows these sensors stays off too.
        lost = coordinator.automation_engine.full_off_families()
        if isinstance(lost, frozenset):
            heat_on, cool_on = heat_on and MODE_HEAT not in lost, cool_on and MODE_COOL not in lost
        # The thermostat the loop steers: with a second thermostat, the source in use (Issue #1546), not the zone's own.
        climate = coordinator.automation_engine.steering.steering_thermostat()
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
            context=view.context,
            thermostat_mode=str(thermostat_mode) if thermostat_mode is not None else None,
            observe_only=getattr(coordinator.automation_engine, "dry_run", False) is True,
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


# ---------------------------------------------------------------------------
# Issue #1903: the Steering section of the dashboard's Rooms card (display only)
# ---------------------------------------------------------------------------

# How far back the card's line of the thermostat push reaches.
STEERING_HISTORY_HOURS = 24
# The step-1 loop's stand-down reasons (``SetpointSteering._remote_offset_gate_and_reason``) the card names one by one;
# any other gate reason reads as ``stand_down``.
_GATE_REASONS = frozenset(
    {"occupant_change", "override", "away", "door_window_pause", "fan", "window_open", "debounce", "fireplace"}
)
# Why steering is off now (``steering_reason``): the payload's ``reason`` codes, each a catalog message on the card.
STEERING_REASONS = (
    "automation_off",
    "observe_only",
    "thermostat_mode",
    *sorted(_GATE_REASONS),
    "stand_down",
    "no_reading",
    "ending",
    "bedroom_sensor",
    "fireplace_room",
    "no_room_now",
    "no_room_counts",
    "starting",
)


@dataclass(frozen=True)
class SteeringCardInputs:
    """What the Rooms card's Steering section needs, read on the event loop (the history is added in the executor)."""

    snapshot: SteeringSnapshot
    rooms: tuple[tuple[str, str], ...]  # the steering rooms, in list order: (id, drives)


def steering_card_inputs(coordinator: Any) -> SteeringCardInputs | None:
    """The zone's steering snapshot for the Rooms card, or None (no steering room, or the entities are not loaded).

    Read on the event loop: the zone's one ``RoomSteeringPublisher`` is asked to re-read (its entities are told only
    when something changed), so the card and the five entities always show the same answer.
    """
    rooms = steering_rooms(stored_rooms(getattr(coordinator, "config", None) or {}))
    publisher = coordinator.__dict__.get(_PUBLISHER_ATTR)
    if not rooms or not isinstance(publisher, RoomSteeringPublisher):
        return None
    snapshot = publisher.refresh()
    if snapshot is None:
        return None
    return SteeringCardInputs(
        snapshot=snapshot,
        rooms=tuple((str(room.get("id")), str(room.get("drives"))) for room in rooms),
    )


def room_balance_inputs(coordinator: Any) -> dict[str, Any]:
    """Everything the Rooms panel's endpoint needs from this zone, read on the event loop (Issue #1353, PR 5).

    The endpoint builds its payload in the executor from these (``room_balance.build_room_balance`` keywords, the
    chart log's window readers and the clock), so no coordinator attribute is read off the loop. Read-only: nothing
    here changes zone state, and nothing here (or in the panel) moves a register or damper.
    """
    tracker = coordinator.room_tracker
    zone_rooms = stored_rooms(coordinator.config)
    fire = fire_room(zone_rooms, coordinator.config.get(CONF_FIREPLACE_ROOM_SENSOR))
    live: dict[str, LiveRoom] = {}
    for room in zone_rooms:
        reading = tracker.reading(str(room["id"])) if tracker is not None else None
        if reading is not None:
            live[str(room["id"])] = LiveRoom(
                state=reading.state,
                temp_f=reading.temp_f,
                target_low_f=reading.own_low_f,
                target_high_f=reading.own_high_f,
                in_use=reading.in_use,
                minutes_outside_target=reading.minutes_outside,
            )
    return {
        "rooms": zone_rooms,
        "main_entity": main_indoor_entity(coordinator.config),
        "live": live,
        "unit": coordinator.config.get("temp_unit", "fahrenheit"),
        "zone_hvac_action": coordinator.chart.hvac_action() or None,
        "now": dt_util.now(),
        # Issue #1920: the fireplace room (its samples while the fire burned are not counted in its advice)
        "fire_room_id": str(fire["id"]) if fire is not None else None,
        "window_fn": coordinator.chart.history.rows_between,
        "raw_fn": coordinator.chart.history.raw_entries,
    }


def _group_in_view(snap: SteeringSnapshot) -> str | None:
    """The group steering now; standing down, the group of the loop's mode (None before the loop has one)."""
    if snap.active and snap.priority != GROUP_NONE:
        return snap.priority
    return GROUP_OF_MODE.get(str(snap.mode or ""))


def group_reading_now(snap: SteeringSnapshot) -> tuple[float | None, float | None]:
    """``(combined reading, target edge)`` of the group in view (``_group_in_view``; heating when there is none), F.

    The Rooms payload's ``steering_now`` (Issue #1930) names these while the rooms steer.
    """
    if _group_in_view(snap) == GROUP_COOLING:
        return snap.cooling.average_f, snap.target_cool_f
    return snap.heating.average_f, snap.target_heat_f


def steering_reason(snap: SteeringSnapshot) -> str | None:
    """Why the rooms are not steering now (a ``STEERING_REASONS`` code), or None while they are.

    Checked in the order a person would look: Climate Advisor's own switches first, then the thermostat, then the
    loop's stand-downs (its own words), then the rooms themselves.
    """
    if snap.active:
        return None
    if not snap.automation_enabled:
        return "automation_off"
    if snap.observe_only:
        return "observe_only"
    if snap.thermostat_mode not in (MODE_HEAT, MODE_COOL):
        return "thermostat_mode"
    if snap.loop_state in ("gated", "frozen"):
        reason = snap.gate_reason
        return reason if reason in _GATE_REASONS else "stand_down"
    if snap.loop_state == "stale":
        return "no_reading"
    if snap.loop_state == "clearing":
        return "ending"
    if snap.context == REMOTE_CONTEXT_SLEEP:
        return "bedroom_sensor"
    group = _group_in_view(snap)
    groups = [snap.heating if group == GROUP_HEATING else snap.cooling] if group else [snap.heating, snap.cooling]
    if not any(g.used_ids for g in groups) and any(g.excluded_ids for g in groups):
        # Issue #1920: the fireplace room is left out while the fire burns, and no other room counts
        return "fireplace_room"
    if not any(g.active_ids for g in groups):
        return "no_room_now"
    if not any(g.used_ids for g in groups):
        return "no_room_counts"
    return "starting"


def _group_block(group: GroupReading, target_f: float | None, unit: str) -> dict[str, Any]:
    return {
        "average": display_temp(group.average_f, unit),
        "target": display_temp(target_f, unit),
        "active_ids": list(group.active_ids),
        "used_ids": list(group.used_ids),
        "excluded_ids": list(group.excluded_ids),  # Issue #1920: the fireplace room while it is left out
    }


def _number(value: object) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def push_history(rows: Sequence[Mapping[str, Any]], now: datetime, unit: str) -> list[dict[str, Any]]:
    """The thermostat setting and the rooms' push over the last ``STEERING_HISTORY_HOURS``, from chart-log rows,
    oldest first.

    A row's ``setpoint`` is what Climate Advisor last told the thermostat (target plus any offset). Its ``steer_f``
    is the rooms' own steering offset then (0 while they held none), so the push line shows only the rooms' steering,
    never the bedroom sensor at night, a remote main sensor or the humid-day lowering. A row written before
    ``steer_f`` was recorded has ``push`` None (unknown, a gap in the line; never read as 0). A row without a setpoint
    (the thermostat off, an older log) is left out. Temperatures in ``unit``; the push is a difference.
    """
    end = now.timestamp()
    lo = end - STEERING_HISTORY_HOURS * 3600.0
    timed: list[tuple[float, float, float | None]] = []
    for row in rows:
        parsed = _parse_ts(str(row.get("ts", "")))
        setpoint = _number(row.get("setpoint"))
        if parsed is None or setpoint is None:
            continue
        t = parsed.timestamp()
        if not lo <= t <= end:
            continue
        timed.append((t, setpoint, _number(row.get("steer_f"))))
    timed.sort(key=lambda item: item[0])
    return [
        {
            "ts": datetime.fromtimestamp(t, tz=UTC).isoformat(),
            "setpoint": display_temp(setpoint, unit),
            "push": display_delta(push, unit),
        }
        for t, setpoint, push in timed
    ]


def steering_card(
    inputs: SteeringCardInputs, rows: Sequence[Mapping[str, Any]], now: datetime, unit: str
) -> dict[str, Any]:
    """The Rooms payload's ``steering`` section (Issue #1903): the one place its shape is defined.

    ``{active, reason, loop_state, group, comfort_target, setpoint, offset, groups: {heating, cooling}, rooms,
    history: {hours, start, end, points}}``; temperatures in ``unit``, ``offset`` and each point's ``push`` are
    differences (a point's ``push`` is None where the rooms' offset was not recorded yet). ``setpoint`` is the
    comfort target plus the offset the rooms hold (the comfort target itself while they hold none). ``rooms``: the
    steering rooms ``[{id, drives}]``; each one's name, priority, in-use state and target offset are in the payload's
    ``rooms`` list.
    """
    snap = inputs.snapshot
    comfort = snap.comfort_target_f
    end = now.timestamp()
    return {
        "active": snap.active,
        "reason": steering_reason(snap),
        "loop_state": snap.loop_state,
        "group": _group_in_view(snap),
        "comfort_target": display_temp(comfort, unit),
        "setpoint": display_temp(comfort + snap.offset_f, unit) if comfort is not None else None,
        "offset": display_delta(snap.offset_f, unit),
        "groups": {
            GROUP_HEATING: _group_block(snap.heating, snap.target_heat_f, unit),
            GROUP_COOLING: _group_block(snap.cooling, snap.target_cool_f, unit),
        },
        "rooms": [{"id": room_id, "drives": drives} for room_id, drives in inputs.rooms],
        "history": {
            "hours": STEERING_HISTORY_HOURS,
            "start": datetime.fromtimestamp(end - STEERING_HISTORY_HOURS * 3600.0, tz=UTC).isoformat(),
            "end": datetime.fromtimestamp(end, tz=UTC).isoformat(),
            "points": push_history(rows, now, unit),
        },
    }
