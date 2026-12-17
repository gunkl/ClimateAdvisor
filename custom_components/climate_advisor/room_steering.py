"""Room steering: which rooms steer the thermostat, when, and the bedroom-sensor room (Issue #1353, step 4).

Occupant view: in Configure -> Rooms a room can be set to **drive** heating, cooling or both, and to do it **always**,
**on a schedule**, **during sleep** or **while its occupancy sensor says the room is in use**. A room without these
settings keeps giving advice only (its demand and delta sensors), exactly as before.

How the rooms steer (the engine side is ``AutomationEngine._room_steering_context``): the rooms that drive heating and
are active now form the **heating group**, the rooms that drive cooling form the **cooling group**, and each group's
readings are averaged. While Climate Advisor heats, the heating group steers; while it cools, the cooling group steers.
Which of the two that is never comes from the rooms: the zone's main sensor keeps making every comfort decision
(heat or cool, the band, every guard), so on a spring day with upstairs hot and downstairs cold the direction the
main sensor armed wins and the other group waits. The group steers through the step-1 remote-sensor loop (#1194 /
#1838): 2 F steps (1 C), at most +4 F (2 C) and never past the opposite band edge, hysteresis from the learned swing,
the same stand-downs (``_remote_offset_gate_and_reason``: occupant change, fireplace hold, away / vacation, override,
door/window pause, natural ventilation and the whole-house fan, an open window). While a fire burns, and until its
room is back near the main sensor, the fireplace room is left out of both groups (Issue #1920; ``excluded``), so the
other rooms steer; with no other room counting, the thermostat follows its normal target. With a remote main sensor
(#1838) the coldest of the heating group and the main sensor steers heating, the warmest steers cooling
(``combine_with_main``). In the sleep window a bedroom sensor that reads keeps steering exactly as before, and the
rooms wait.

The bedroom (sleep) sensor (owner decision 2026-12-08): the zone's single sleep sensor (``sleep_indoor_temp_entity``)
is shown as one Rooms entry, "drives both, during sleep" (``is_sleep_room``). That room is NOT room steering: it is
the bedroom sensor, with today's behaviour (during the sleep window it is the room's comfort reading and the loop
steers on it). The old key is still written whenever the bedroom room changes (``sleep_key_after_save``), so an older
release keeps the bedroom sensor; at setup the Rooms list is made to agree with the old key
(``reconcile_sleep_room``), which is also the migration for an entry saved before 1.0.17.

Storage (one-way, owner approved 2026-12-08): optional fields on a stored room: ``drives`` (``heat`` / ``cool`` /
``both``), ``when`` (``always`` / ``schedule`` / ``sleep`` / ``occupancy``), ``schedule_start`` / ``schedule_end``
(``HH:MM[:SS]`` local time) and ``occupancy_entity``. A room without a valid ``drives`` gives advice only. Older
releases keep these fields when a room is saved again (``rooms.build_room``) and ignore them otherwise.

Pure and hass-free: no Home Assistant imports, no I/O; times and states are passed in.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import time
from typing import Any

CONF_DRIVES = "drives"
CONF_WHEN = "when"
CONF_SCHEDULE_START = "schedule_start"
CONF_SCHEDULE_END = "schedule_end"
CONF_OCCUPANCY_ENTITY = "occupancy_entity"
# The stored fields this module owns (the Rooms form writes them; a room without ``drives`` stores none of them).
STEERING_FIELDS = (CONF_DRIVES, CONF_WHEN, CONF_SCHEDULE_START, CONF_SCHEDULE_END, CONF_OCCUPANCY_ENTITY)

DRIVES_NONE = "none"  # the form's "advice only" choice: never stored
DRIVES_HEAT = "heat"
DRIVES_COOL = "cool"
DRIVES_BOTH = "both"
DRIVES_OPTIONS = (DRIVES_NONE, DRIVES_HEAT, DRIVES_COOL, DRIVES_BOTH)
_DRIVES_STORED = frozenset({DRIVES_HEAT, DRIVES_COOL, DRIVES_BOTH})

WHEN_ALWAYS = "always"
WHEN_SCHEDULE = "schedule"
WHEN_SLEEP = "sleep"
WHEN_OCCUPANCY = "occupancy"
WHEN_OPTIONS = (WHEN_ALWAYS, WHEN_SCHEDULE, WHEN_SLEEP, WHEN_OCCUPANCY)

# The states an occupancy entity reads as "the room is in use" (a binary sensor or an input_boolean).
OCCUPIED_STATES = frozenset({"on"})
# The states an on/off entity has when it cannot be read (Issue #1587: such an in-use entity counts as in use).
UNREADABLE_STATES = frozenset({"unavailable", "unknown", ""})

MODE_HEAT = "heat"
MODE_COOL = "cool"

# The steering group a mode belongs to (the entities' and the docs' words).
GROUP_HEATING = "heating"
GROUP_COOLING = "cooling"
GROUP_NONE = "none"
PRIORITY_OPTIONS = (GROUP_NONE, GROUP_HEATING, GROUP_COOLING)
GROUP_OF_MODE = {MODE_HEAT: GROUP_HEATING, MODE_COOL: GROUP_COOLING}


def room_drives(room: Mapping[str, Any]) -> str | None:
    """The room's stored ``drives`` (``heat`` / ``cool`` / ``both``), or None (advice only; also for a bad value)."""
    value = room.get(CONF_DRIVES)
    return value if isinstance(value, str) and value in _DRIVES_STORED else None


def room_when(room: Mapping[str, Any]) -> str:
    """The room's stored ``when``; ``always`` when missing or unknown (a room that drives, with no limit set)."""
    value = room.get(CONF_WHEN)
    return value if isinstance(value, str) and value in WHEN_OPTIONS else WHEN_ALWAYS


def drives_mode(room: Mapping[str, Any], mode: str) -> bool:
    """True when the room drives ``mode`` (``heat`` / ``cool``)."""
    drives = room_drives(room)
    if drives is None:
        return False
    return drives in (DRIVES_BOTH, mode)


def is_sleep_room(room: Mapping[str, Any]) -> bool:
    """True for a room set to "drives both, during sleep": the bedroom sensor's shape."""
    return room_drives(room) == DRIVES_BOTH and room_when(room) == WHEN_SLEEP


def sleep_room_sensor(rooms: Sequence[Mapping[str, Any]]) -> str | None:
    """The sensor of the zone's bedroom room (the first room shaped ``is_sleep_room``), or None."""
    for room in rooms:
        if is_sleep_room(room):
            sensor = room.get("sensor")
            return sensor if isinstance(sensor, str) and sensor else None
    return None


def steering_rooms(rooms: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The rooms that steer: every room with a ``drives``, except the bedroom room (it is the sleep sensor)."""
    bedroom_seen = False
    out: list[Mapping[str, Any]] = []
    for room in rooms:
        if room_drives(room) is None:
            continue
        if is_sleep_room(room) and not bedroom_seen:
            bedroom_seen = True
            continue
        out.append(room)
    return out


def uses_room_steering(rooms: Sequence[Mapping[str, Any]]) -> bool:
    """True when the zone has at least one steering room (its steering entities exist only then)."""
    return bool(steering_rooms(rooms))


def parse_clock(value: object) -> time | None:
    """``HH:MM`` or ``HH:MM:SS`` as a time (seconds dropped), or None for anything else."""
    if not isinstance(value, str):
        return None
    parts = value.split(":")
    if len(parts) not in (2, 3):
        return None
    try:
        return time(int(parts[0]), int(parts[1]))
    except ValueError:
        return None


def schedule_active(start: time, end: time, now: time) -> bool:
    """True when ``now`` is in ``[start, end)``, crossing midnight when ``end`` is earlier; equal times are empty."""
    now = now.replace(second=0, microsecond=0)
    if start == end:
        return False
    if start < end:
        return start <= now < end
    return now >= start or now < end


def room_when_active(room: Mapping[str, Any], *, now: time, in_sleep_window: bool, occupancy_state: str | None) -> bool:
    """Whether the room's ``when`` lets it steer right now.

    ``now``: local wall-clock time; ``in_sleep_window``: the zone's sleep window by the clock; ``occupancy_state``: the
    room's in-use entity's state (None when it has none or it does not exist). A schedule without both times does not
    steer. "While in use" follows the one in-use rule of ``room_targets.room_in_use`` (Issue #1587, steps 2-3): the
    room steers while its entity is on, and also while the entity cannot be read (missing, unknown, unavailable), so a
    dead motion-sensor battery never stops an occupied room from being served. (1.0.17 to 1.0.41 did not steer on an
    unreadable entity.)
    """
    when = room_when(room)
    if when == WHEN_ALWAYS:
        return True
    if when == WHEN_SLEEP:
        return in_sleep_window
    if when == WHEN_OCCUPANCY:
        return occupancy_state is None or occupancy_state in UNREADABLE_STATES or occupancy_state in OCCUPIED_STATES
    start = parse_clock(room.get(CONF_SCHEDULE_START))
    end = parse_clock(room.get(CONF_SCHEDULE_END))
    if start is None or end is None:
        return False
    return schedule_active(start, end, now)


@dataclass(frozen=True)
class GroupReading:
    """One steering group right now: the rooms that are active and the average of those that count (internal F).

    ``active_ids``: rooms of the group whose ``when`` lets them steer now; ``used_ids``: those of them whose value the
    average is over (a fresh, plausible reading that counts now and is of the highest priority present, Issue #1587);
    ``average_f``: None when none is used. Each room's value is its reading less its own target offset, so the group
    is judged against the zone's band (a bedroom kept 2 F cooler counts as on target 2 F below the zone's target).
    ``excluded_ids`` (Issue #1920): rooms of the group whose ``when`` lets them steer now but that are left out (the
    fireplace room while the fire burns and its heat fades); never in ``active_ids`` or ``used_ids``.
    """

    mode: str
    active_ids: tuple[str, ...]
    used_ids: tuple[str, ...]
    average_f: float | None
    excluded_ids: tuple[str, ...] = ()

    @property
    def group(self) -> str:
        return GROUP_OF_MODE.get(self.mode, GROUP_NONE)


def _as_is(_room: Mapping[str, Any], value_f: float) -> float:
    return value_f


def _always(_room: Mapping[str, Any], _value_f: float) -> bool:
    return True


def _never(_room: Mapping[str, Any]) -> bool:
    return False


def _all(candidates: Sequence[tuple[Mapping[str, Any], float]]) -> Sequence[tuple[Mapping[str, Any], float]]:
    return candidates


def group_reading(
    rooms: Sequence[Mapping[str, Any]],
    mode: str,
    *,
    is_active: Callable[[Mapping[str, Any]], bool],
    read_f: Callable[[Mapping[str, Any]], float | None],
    value_of: Callable[[Mapping[str, Any], float], float] = _as_is,
    counts: Callable[[Mapping[str, Any], float], bool] = _always,
    pick: Callable[[Sequence[tuple[Mapping[str, Any], float]]], Sequence[tuple[Mapping[str, Any], float]]] = _all,
    excluded: Callable[[Mapping[str, Any]], bool] = _never,
) -> GroupReading:
    """The ``mode`` group of ``rooms`` (already ``steering_rooms``): active members and the average of those used.

    ``is_active(room)`` answers the room's ``when``; ``read_f(room)`` its fresh reading in F, or None.
    Issue #1587 (steps 2 and 3), each with a default that keeps the 1.0.17 rule: ``value_of(room, reading)`` is the
    value the room steers with (its reading less its target offset); ``counts(room, value)`` whether it counts now (a
    room in use always does; an idle room only once it drifted past its idle margin); ``pick(candidates)`` keeps the
    ``(room, value)`` pairs that win (the highest priority present; equal ones are averaged here).
    Issue #1920: ``excluded(room)`` leaves an active room out entirely (no reading, priority or average); it is listed
    in ``excluded_ids`` instead.
    """
    active: list[str] = []
    left_out: list[str] = []
    candidates: list[tuple[Mapping[str, Any], float]] = []
    for room in rooms:
        if not drives_mode(room, mode) or not is_active(room):
            continue
        if excluded(room):
            left_out.append(str(room.get("id")))
            continue
        active.append(str(room.get("id")))
        reading = read_f(room)
        if reading is None or not math.isfinite(reading):
            continue
        value = value_of(room, reading)
        if math.isfinite(value) and counts(room, value):
            candidates.append((room, value))
    used = list(pick(candidates)) if candidates else []
    average = sum(value for _room, value in used) / len(used) if used else None
    return GroupReading(
        mode, tuple(active), tuple(str(room.get("id")) for room, _value in used), average, tuple(left_out)
    )


def combine_with_main(mode: str, group_f: float, main_f: float | None) -> float:
    """The value that steers ``mode``: the coldest of the group and a remote main sensor for heat, the warmest for
    cool. ``main_f`` None (the main sensor is the thermostat's own, or reads nothing): the group alone."""
    if main_f is None:
        return group_f
    return min(group_f, main_f) if mode == MODE_HEAT else max(group_f, main_f)


# ---------------------------------------------------------------------------
# The bedroom room and the old sleep-sensor key (migration and downgrade)
# ---------------------------------------------------------------------------


def _advice_only(room: Mapping[str, Any]) -> dict[str, Any]:
    """The room without its steering fields."""
    return {k: v for k, v in room.items() if k not in STEERING_FIELDS}


def unique_room_name(base: str, rooms: Iterable[Mapping[str, Any]], max_length: int) -> str:
    """``base`` (cut to ``max_length``), or ``base 2``, ``base 3`` ... when the name is taken (ignoring case)."""
    taken = {str(r.get("name") or "").casefold() for r in rooms}
    base = base.strip()[:max_length] or "Bedroom"
    if base.casefold() not in taken:
        return base
    n = 2
    while True:
        suffix = f" {n}"
        candidate = base[: max_length - len(suffix)] + suffix
        if candidate.casefold() not in taken:
            return candidate
        n += 1


def reconcile_sleep_room(
    rooms: Sequence[Mapping[str, Any]],
    sleep_entity: object,
    *,
    new_id: Callable[[], str],
    name: str,
    max_rooms: int,
    max_name_length: int,
) -> list[dict[str, Any]] | None:
    """The Rooms list made to agree with the old sleep-sensor key, or None when it already does (nothing to write).

    The old key wins: it is what an older release, or the Temperature Sources step, wrote last; the Rooms form always
    writes both together (``sleep_key_after_save``), so after a Rooms save they already agree. It never discards a
    room setting the person chose:

    * a bedroom room ("drives both, during sleep") whose sensor is no longer the key goes back to advice only (its
      sensor stays a room): the key moved away from it;
    * a room that has the key's sensor and no steering settings of its own (advice only, as 1.0.9 and later let
      people add the bedroom sensor) becomes the bedroom room, full list or not: that discards nothing;
    * a room that has the key's sensor and its own ``drives`` keeps its settings (the night is the bedroom sensor's
      through the key either way);
    * with no room for the key's sensor, a bedroom room is added (named ``name``, made unique), unless the list is
      full, in which case the old key alone keeps the bedroom sensor working.
    """
    sensor = sleep_entity if isinstance(sleep_entity, str) and sleep_entity else None
    current = [dict(room) for room in rooms]
    out: list[dict[str, Any]] = []
    for room in current:
        if is_sleep_room(room) and room.get("sensor") != sensor:
            out.append(_advice_only(room))
        elif sensor is not None and room.get("sensor") == sensor and room_drives(room) is None:
            out.append({**_advice_only(room), CONF_DRIVES: DRIVES_BOTH, CONF_WHEN: WHEN_SLEEP})
        else:
            out.append(room)
    if sensor is not None and not any(room.get("sensor") == sensor for room in out) and len(out) < max_rooms:
        out.append(
            {
                "id": new_id(),
                "name": unique_room_name(name, out, max_name_length),
                "sensor": sensor,
                CONF_DRIVES: DRIVES_BOTH,
                CONF_WHEN: WHEN_SLEEP,
            }
        )
    return out if out != current else None


def sleep_key_after_save(
    before: Sequence[Mapping[str, Any]], after: Sequence[Mapping[str, Any]], current_key: object = None
) -> tuple[bool, str | None]:
    """``(write, value)`` for the old sleep-sensor key after the Rooms list changed from ``before`` to ``after``.

    ``write`` is False when the bedroom room did not change (the key is left exactly as stored, also when the list is
    full and holds no bedroom room). Otherwise ``value`` is the new bedroom sensor, or None to clear the key. The key
    is cleared only when it still names the bedroom room that went away (``current_key``): a key set elsewhere in the
    same settings session (Temperature Sources) is never cleared by removing an older bedroom room.
    """
    old = sleep_room_sensor(before)
    new = sleep_room_sensor(after)
    if old == new:
        return (False, new)
    if new is None and current_key != old:
        return (False, None)
    return (True, new)


def steering_form_error(
    *,
    drives: str,
    when: str,
    schedule_start: object,
    schedule_end: object,
    occupancy_entity: object,
    rooms: Sequence[Mapping[str, Any]],
    editing_id: str | None,
) -> tuple[str, str] | None:
    """``(field, strings.json error)`` for the Rooms form's steering fields, or None when they are acceptable.

    A schedule needs a start and an end that differ; "while in use" needs an occupancy entity; only one room may be
    the bedroom room ("drives both, during sleep"). Nothing is checked for an advice-only room.
    """
    if drives not in _DRIVES_STORED:
        return None
    if when == WHEN_SCHEDULE:
        start = parse_clock(schedule_start)
        end = parse_clock(schedule_end)
        if start is None or end is None or start == end:
            return CONF_SCHEDULE_START, "room_schedule_invalid"
    if when == WHEN_OCCUPANCY and not (isinstance(occupancy_entity, str) and occupancy_entity):
        return CONF_OCCUPANCY_ENTITY, "room_occupancy_required"
    if drives == DRIVES_BOTH and when == WHEN_SLEEP:
        others = [r for r in rooms if r.get("id") != editing_id]
        if sleep_room_sensor(others) is not None:
            return CONF_WHEN, "room_sleep_duplicate"
    return None


def steering_fields(
    *, drives: str, when: str, schedule_start: object, schedule_end: object, occupancy_entity: object
) -> dict[str, Any]:
    """The steering fields to store for the Rooms form's answers: none for advice only, else only what applies.

    ``when`` is stored only when it limits the room (``always`` is what a room with no ``when`` reads as)."""
    if drives not in _DRIVES_STORED:
        return {}
    out: dict[str, Any] = {CONF_DRIVES: drives}
    if when in WHEN_OPTIONS and when != WHEN_ALWAYS:
        out[CONF_WHEN] = when
    if when == WHEN_SCHEDULE:
        out[CONF_SCHEDULE_START] = schedule_start
        out[CONF_SCHEDULE_END] = schedule_end
    elif when == WHEN_OCCUPANCY:
        out[CONF_OCCUPANCY_ENTITY] = occupancy_entity
    return out


@dataclass(frozen=True)
class RoomSteeringView:
    """Room steering right now, for the zone's steering entities (internal F; built by the engine, a pure read).

    ``priority``: the group the thermostat is being steered for (``heating`` / ``cooling``), ``none`` when the rooms
    are not steering. ``active``: the loop is steering on the rooms now (automation on, the rooms' context in force and
    no stand-down). ``loop_state`` / ``gate_reason``: the step-1 loop's own words (``RemoteLoopState``, the gate
    reason) when the rooms' context is the one in force, else None. ``comfort_target_f``: the comfort target of the
    loop's last heat/cool write (what the thermostat would hold without the offset), None until the first write.
    ``offset_f``: the signed offset the thermostat holds for the rooms (heat +, cool -), 0 when not steering.
    ``context``: the context the loop steers on now (``rooms``, ``sleep`` for the bedroom sensor, ``main``), None when
    the thermostat's own sensor is in use; display only (Issue #1903: the Rooms card says why the rooms wait).
    """

    heating: GroupReading
    cooling: GroupReading
    priority: str
    active: bool
    mode: str | None
    loop_state: str | None
    gate_reason: str | None
    comfort_target_f: float | None
    offset_f: float
    context: str | None = None
