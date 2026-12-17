"""Rooms with their own targets: the stored per-room fields and the pure rules later steps use (Issue #1587, step 1).

Occupant view: in Configure -> Rooms each room can have a **target offset** (for example the bedroom 2 °F cooler than
the zone's comfort range), a **priority** (High, Normal, Low), one **in use** on/off entity (motion, presence or a
helper the home's own automations set; none means always in use) and **balancing** (a setting plus an optional on/off
entity). Configure -> Rooms -> Room settings holds the zone's **empty room margin** and the blower balancing switches.
Release 5, step 1 (1.0.40) only stores these; the rules below are what steps 2 to 5 act on. Spec:
``docs/rooms-spec.md`` ("Release 5 (#1587)").

Storage (one-way, names approved by the owner 2026-12-15): optional fields on a stored room (``entry.data["rooms"]``):

* ``target_offset``: a float, degrees F (a difference: a Celsius form converts by scale only). Absent = 0.
* ``in_use_entity``: a ``binary_sensor`` / ``input_boolean`` / ``switch``. Absent = always in use.
* ``priority``: ``high`` / ``normal`` / ``low``. Absent or unknown = ``normal``.
* ``balance``: a bool. Absent = on (new rooms and rooms saved before 1.0.40 alike); only a stored ``False`` is off.
* ``balance_entity``: a ``binary_sensor`` / ``input_boolean`` / ``switch``. Absent = not used.

The form stores a field only when it differs from its default (as ``room_steering`` stores ``when`` only when it
limits the room), so a room saved with every default looks exactly as before. ``rooms.build_room`` keeps unknown
fields, so an older release keeps these when it saves a room, and ignores them otherwise.

**One in-use entity per room** (owner decision 2026-12-15): the steering "while in use" option and every later use
(the idle band, priority, balancing, the comfort score) read the same entity, ``room_in_use_entity``. Rooms saved before
1.0.40 hold it as the steering field ``occupancy_entity``; it is read from there (no migration at setup, nothing is
rewritten). The Rooms form writes ``in_use_entity`` and, for a room that steers "while in use", ``occupancy_entity``
with the same entity, so an older release (1.0.17 to 1.0.39) keeps steering on it after a downgrade.

Pure and hass-free: no Home Assistant imports, no I/O; entity states and the zone band are passed in. Internal degF.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from .const import (
    CONF_BLOWER_BALANCE_LEARNING,
    CONF_BLOWER_BALANCE_RUNS,
    CONF_BLOWER_BALANCE_START_SPREAD_F,
    CONF_BLOWER_TRIALS_WHEN_HOME,
    CONF_ROOM_IDLE_MARGIN_F,
    DEFAULT_BLOWER_BALANCE_LEARNING,
    DEFAULT_BLOWER_BALANCE_RUNS,
    DEFAULT_BLOWER_BALANCE_START_SPREAD_F,
    DEFAULT_BLOWER_TRIALS_WHEN_HOME,
    DEFAULT_ROOM_IDLE_MARGIN_F,
    OCCUPANCY_AWAY,
    OCCUPANCY_VACATION,
)
from .room_steering import CONF_OCCUPANCY_ENTITY, MODE_COOL, MODE_HEAT, UNREADABLE_STATES
from .time_utils import seconds_since

CONF_TARGET_OFFSET = "target_offset"
CONF_IN_USE_ENTITY = "in_use_entity"
CONF_PRIORITY = "priority"
CONF_BALANCE = "balance"
CONF_BALANCE_ENTITY = "balance_entity"
# The stored fields this module owns (the Rooms form writes them; each only when it differs from its default).
ROOM_TARGET_FIELDS = (CONF_TARGET_OFFSET, CONF_IN_USE_ENTITY, CONF_PRIORITY, CONF_BALANCE, CONF_BALANCE_ENTITY)

PRIORITY_HIGH = "high"
PRIORITY_NORMAL = "normal"
PRIORITY_LOW = "low"
PRIORITY_OPTIONS = (PRIORITY_HIGH, PRIORITY_NORMAL, PRIORITY_LOW)
DEFAULT_PRIORITY = PRIORITY_NORMAL
# Order: a higher rank wins when in-use rooms disagree (step 3).
PRIORITY_RANK = {PRIORITY_HIGH: 2, PRIORITY_NORMAL: 1, PRIORITY_LOW: 0}
# Weights in the blower balancing spread (step 4): each step up counts twice as much. Two-way; tuned in simulation.
PRIORITY_WEIGHT = {PRIORITY_HIGH: 2.0, PRIORITY_NORMAL: 1.0, PRIORITY_LOW: 0.5}

DEFAULT_BALANCE = True
# The entity domains the in-use and balance pickers offer (on/off entities).
ON_OFF_DOMAINS = ("binary_sensor", "input_boolean", "switch")
# The states an on/off entity has when it cannot be read: ``UNREADABLE_STATES`` (imported from ``room_steering``, whose
# "while in use" option follows the same rule since steps 2-3).
ON_STATES = frozenset({"on"})

# Settings warns (warn once, Submit again keeps it) from this offset on, in the zone's unit: one thermostat serves
# every room, so a large offset makes other rooms too warm or too cold. No limit is enforced (owner decision).
OFFSET_WARN_F = 4.0
OFFSET_WARN_C = 2.0
_CELSIUS = "celsius"


# ---------------------------------------------------------------------------
# Reading the stored fields
# ---------------------------------------------------------------------------


def _finite_number(value: object) -> float | None:
    """A real, finite number as a float; None for anything else (a bool is not a number here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _entity(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def room_target_offset_f(room: Mapping[str, Any]) -> float:
    """The room's target offset in degF (a difference); 0 when absent or not a finite number."""
    return _finite_number(room.get(CONF_TARGET_OFFSET)) or 0.0


def room_priority(room: Mapping[str, Any]) -> str:
    """The room's priority; ``normal`` when absent or unknown."""
    value = room.get(CONF_PRIORITY)
    return value if isinstance(value, str) and value in PRIORITY_OPTIONS else DEFAULT_PRIORITY


def room_balance_setting(room: Mapping[str, Any]) -> bool:
    """The room's balance setting: on unless a ``False`` is stored (absent, for every room saved before, is on)."""
    return room.get(CONF_BALANCE) is not False


def room_balance_entity(room: Mapping[str, Any]) -> str | None:
    """The room's balance on/off entity, or None (not used)."""
    return _entity(room.get(CONF_BALANCE_ENTITY))


def room_in_use_entity(room: Mapping[str, Any]) -> str | None:
    """The room's one in-use entity, or None (always in use). The steering "while in use" option reads it too.

    The steering field ``occupancy_entity`` is read first: only the Rooms form of this release or later writes
    ``in_use_entity``, and it writes ``occupancy_entity`` with the same entity whenever it stores one (a room steering
    "while in use"), so the two differ only when an older release changed the steering sensor after a downgrade; then
    that newer choice wins. A room saved before 1.0.40 has only ``occupancy_entity`` (the read-time migration).
    """
    return _entity(room.get(CONF_OCCUPANCY_ENTITY)) or _entity(room.get(CONF_IN_USE_ENTITY))


def entity_reads_on(state: str | None) -> bool | None:
    """An on/off entity's state as on (True) / off (False), or None when it cannot be read (missing, unknown,
    unavailable)."""
    if state is None or state in UNREADABLE_STATES:
        return None
    return state in ON_STATES


def room_in_use(room: Mapping[str, Any], state: str | None) -> bool:
    """Whether the room is in use now. ``state``: its in-use entity's state (None when it has none or it is missing).

    No entity: always in use. An entity that cannot be read counts as in use: the worst a wrong "in use" does is keep
    the room at its own target instead of the wider idle band, while a wrong "not in use" would let an occupied room
    (a bedroom with a flat motion-sensor battery) drift by the whole idle margin. Since steps 2-3 the steering "while
    in use" option follows the same rule (``room_steering.room_when_active``).
    """
    if room_in_use_entity(room) is None:
        return True
    reading = entity_reads_on(state)
    return True if reading is None else reading


def balance_active(room: Mapping[str, Any], entity_state: str | None) -> bool:
    """Whether the room takes part in balancing now: its setting AND its balance entity (when it has one).

    ``entity_state``: the balance entity's state (None when it has none or it is missing). An entity that cannot be
    read counts as on (owner decision 2026-12-15), so a dead helper never silently drops a room from balancing.
    """
    if not room_balance_setting(room):
        return False
    if room_balance_entity(room) is None:
        return True
    reading = entity_reads_on(entity_state)
    return True if reading is None else reading


# ---------------------------------------------------------------------------
# The Rooms form: what to store, unit conversion of the offset, the large-offset warning
# ---------------------------------------------------------------------------


def target_fields(
    *,
    offset_f: float,
    in_use_entity: object,
    priority: object,
    balance: object,
    balance_entity: object,
) -> dict[str, Any]:
    """The fields to store for the Rooms form's answers: each only when it differs from its default."""
    out: dict[str, Any] = {}
    offset = _finite_number(offset_f)
    if offset:
        out[CONF_TARGET_OFFSET] = offset
    if entity := _entity(in_use_entity):
        out[CONF_IN_USE_ENTITY] = entity
    if isinstance(priority, str) and priority in PRIORITY_OPTIONS and priority != DEFAULT_PRIORITY:
        out[CONF_PRIORITY] = priority
    if balance is False:
        out[CONF_BALANCE] = False
    if entity := _entity(balance_entity):
        out[CONF_BALANCE_ENTITY] = entity
    return out


def offset_display(offset_f: float, unit: str) -> float:
    """The offset as the form shows it in ``unit``: degF as stored, degC by scale only (a difference), 0.1 steps."""
    if unit == _CELSIUS:
        return round(offset_f * 5.0 / 9.0, 1)
    return round(offset_f, 2)


def offset_from_form(submitted: object, stored_f: float, unit: str) -> float:
    """The offset to store (degF) for the form's ``submitted`` value in ``unit``.

    No drift: a value equal to what the form showed for the stored offset keeps the stored degF exactly (an untouched
    Celsius field never turns 2.0 F into 1.98 F). Otherwise degC converts by scale only. Missing or not a finite number
    (the field cleared) is 0.
    """
    value = _finite_number(submitted)
    if value is None:
        return 0.0
    if value == offset_display(stored_f, unit):
        return stored_f
    return round(value * 9.0 / 5.0, 2) if unit == _CELSIUS else value


def offset_is_large(offset_f: float, unit: str) -> bool:
    """Whether Settings warns about the offset: 4 degF or more, or 2 degC or more in a Celsius zone (as shown)."""
    if unit == _CELSIUS:
        return abs(offset_display(offset_f, unit)) >= OFFSET_WARN_C
    return abs(offset_f) >= OFFSET_WARN_F


def room_settings_view(room: Mapping[str, Any], unit: str) -> dict[str, Any]:
    """The room's Release 5 settings for the Rooms panel payload (read-only), the offset in ``unit`` (a difference)."""
    return {
        "target_offset": offset_display(room_target_offset_f(room), unit),
        "priority": room_priority(room),
        "in_use_entity": room_in_use_entity(room),
        "balance": room_balance_setting(room),
        "balance_entity": room_balance_entity(room),
    }


# ---------------------------------------------------------------------------
# Zone settings (Configure -> Rooms -> Room settings)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BlowerSettings:
    """The zone's blower balancing settings (step 4 learns, step 5 runs). Degrees F."""

    learning: bool
    runs: bool
    start_spread_f: float
    trials_when_home: bool


def _positive_f(config: Mapping[str, Any], key: str, default: float) -> float:
    value = _finite_number(config.get(key))
    return value if value is not None and value > 0 else default


def room_idle_margin_f(config: Mapping[str, Any]) -> float:
    """The zone's empty room margin in degF; the default (2 degF) when absent or not a positive number."""
    return _positive_f(config, CONF_ROOM_IDLE_MARGIN_F, DEFAULT_ROOM_IDLE_MARGIN_F)


def blower_settings(config: Mapping[str, Any]) -> BlowerSettings:
    """The zone's blower balancing settings, defaults for anything absent (each switch is a stored bool)."""

    def _flag(key: str, default: bool) -> bool:
        value = config.get(key, default)
        return value if isinstance(value, bool) else default

    return BlowerSettings(
        learning=_flag(CONF_BLOWER_BALANCE_LEARNING, DEFAULT_BLOWER_BALANCE_LEARNING),
        runs=_flag(CONF_BLOWER_BALANCE_RUNS, DEFAULT_BLOWER_BALANCE_RUNS),
        start_spread_f=_positive_f(config, CONF_BLOWER_BALANCE_START_SPREAD_F, DEFAULT_BLOWER_BALANCE_START_SPREAD_F),
        trials_when_home=_flag(CONF_BLOWER_TRIALS_WHEN_HOME, DEFAULT_BLOWER_TRIALS_WHEN_HOME),
    )


# ---------------------------------------------------------------------------
# Target bands, priority and the balancing spread (steps 2 to 5)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Band:
    """A comfort band in degF: the room is comfortable from ``low_f`` to ``high_f``, both included."""

    low_f: float
    high_f: float


def room_target_band(zone_band: Band, offset_f: float) -> Band:
    """The room's own target: the zone's band in force now (schedule, sleep, away, time-of-use) moved by the offset.

    The whole band moves, so the room follows every change of the zone's band by itself."""
    return Band(zone_band.low_f + offset_f, zone_band.high_f + offset_f)


def idle_band(band: Band, margin_f: float) -> Band:
    """``band`` widened by ``margin_f`` on both sides: how far a room that is not in use may drift."""
    margin = max(0.0, margin_f)
    return Band(band.low_f - margin, band.high_f + margin)


def room_band(zone_band: Band, room: Mapping[str, Any], *, in_use: bool, idle_margin_f: float) -> Band:
    """The band the room is judged against now: its own target, widened by the idle margin while not in use."""
    target = room_target_band(zone_band, room_target_offset_f(room))
    return target if in_use else idle_band(target, idle_margin_f)


def distance_from_band(temp_f: float, band: Band) -> float:
    """How far ``temp_f`` is outside ``band`` (degF, never negative); 0 inside it, edges included."""
    if temp_f < band.low_f:
        return band.low_f - temp_f
    if temp_f > band.high_f:
        return temp_f - band.high_f
    return 0.0


def priority_rank(priority: str) -> int:
    """The priority's rank (high 2, normal 1, low 0); an unknown value ranks as normal."""
    return PRIORITY_RANK.get(priority, PRIORITY_RANK[DEFAULT_PRIORITY])


def top_priority[T](items: Iterable[T], priority_of: Callable[[T], str]) -> list[T]:
    """The items of the highest priority present, in their order (step 3: higher priority wins, equal ones are
    averaged by the caller). Empty for no items."""
    listed = list(items)
    if not listed:
        return []
    best = max(priority_rank(priority_of(item)) for item in listed)
    return [item for item in listed if priority_rank(priority_of(item)) == best]


def priority_average(values: Sequence[tuple[float, str]]) -> float | None:
    """The average of the highest-priority ``(value, priority)`` pairs; non-finite values are left out first.

    None when no finite value is left."""
    finite = [(value, priority) for value, priority in values if math.isfinite(value)]
    top = top_priority(finite, lambda pair: pair[1])
    return sum(value for value, _ in top) / len(top) if top else None


@dataclass(frozen=True)
class SpreadSample:
    """One balancing room for the spread: its reading, the band it is judged against and its priority."""

    temp_f: float
    band: Band
    priority: str


def balance_spread_f(samples: Iterable[SpreadSample]) -> float | None:
    """The rooms' spread for blower balancing: the priority-weighted mean of each room's distance from its own band
    (0 inside it), degF. None when no room reads (non-finite readings are left out)."""
    total = 0.0
    weights = 0.0
    for sample in samples:
        if not math.isfinite(sample.temp_f):
            continue
        weight = PRIORITY_WEIGHT.get(sample.priority, PRIORITY_WEIGHT[DEFAULT_PRIORITY])
        total += weight * distance_from_band(sample.temp_f, sample.band)
        weights += weight
    return total / weights if weights else None


# ---------------------------------------------------------------------------
# Steps 2 and 3: away and vacation, steering values, and the per-room comfort tally
# ---------------------------------------------------------------------------

# While the zone is away or on vacation, rooms are ignored for comfort (owner decision 2026-12-15): only the zone's
# setback applies. A room is then judged against the zone's setback band itself (no offset, no idle margin), its
# comfort minutes stop counting, and steering stands down (the step-1 loop's "away" stand-down).
ROOMS_IGNORED_OCCUPANCY = frozenset({OCCUPANCY_AWAY, OCCUPANCY_VACATION})


def rooms_ignored(occupancy_mode: object) -> bool:
    """True while the zone is away or on vacation: rooms are ignored for comfort and only the setback applies."""
    return occupancy_mode in ROOMS_IGNORED_OCCUPANCY


def steering_value_f(room: Mapping[str, Any], temp_f: float) -> float:
    """The value a steering room steers with: its reading less its target offset, on the zone's scale.

    A bedroom kept 2 F cooler (offset -2) reading 66 F when the zone aims at 68 F is on target, so it steers as 68 F.
    """
    return temp_f - room_target_offset_f(room)


def steering_counts(*, in_use: bool, value_f: float, mode: str, target_f: float | None, idle_margin_f: float) -> bool:
    """Whether a steering room counts now (step 3). ``value_f``: ``steering_value_f``; ``target_f``: the loop's comfort
    target for ``mode`` (None before Climate Advisor's first write).

    A room in use always counts. A room not in use counts only once it has drifted more than the idle margin past the
    target on the side the mode defends (heat: colder, cool: warmer), so an empty guest room is not chased, but it
    never freezes or bakes. With no target yet an idle room does not count.
    """
    if in_use:
        return True
    if target_f is None:
        return False
    margin = max(0.0, idle_margin_f)
    if mode == MODE_HEAT:
        return value_f < target_f - margin
    if mode == MODE_COOL:
        return value_f > target_f + margin
    return False


def pick_by_priority(
    candidates: Sequence[tuple[Mapping[str, Any], float]],
) -> list[tuple[Mapping[str, Any], float]]:
    """Step 3: of the ``(room, value)`` pairs that count, the highest priority present wins (equal ones are averaged by
    the caller)."""
    return top_priority(candidates, lambda pair: room_priority(pair[0]))


# How much time one judgement may carry at most (minutes): the tracker judges a room at least on every zone update
# (30 minutes) and on every sensor report, so a longer gap is a restart or an outage and is not counted.
COMFORT_MAX_STEP_MINUTES = 30.0


@dataclass(frozen=True)
class ComfortTally:
    """A room's comfort score for today: minutes outside its own target (step 2), and the last judgement.

    ``day``: the local day the minutes belong to; ``since``: when the room was last judged; ``outside``: whether that
    judgement was outside its target (the reading itself outside it, rooms not ignored; Issue #1930). Today's
    minutes are kept across a restart in the zone's state file (``room_comfort_to_state`` /
    ``room_comfort_from_state``); the time the integration was not running is not counted.
    """

    day: date | None = None
    minutes: float = 0.0
    since: datetime | None = None
    outside: bool = False


def tally_after(tally: ComfortTally, *, now: datetime, day: date, day_start: datetime, outside: bool) -> ComfortTally:
    """The tally after judging the room at ``now`` (local ``day``, which started at ``day_start``).

    The time since the last judgement is counted when that judgement was outside (piecewise constant, like the zone's
    comfort score), at most ``COMFORT_MAX_STEP_MINUTES``; a new day starts from 0 and counts only from its start. A
    clock that moved back, or times that cannot be compared, count nothing.
    """
    minutes = tally.minutes if tally.day == day else 0.0
    if tally.since is not None and tally.outside:
        try:
            start = tally.since if tally.day == day else max(tally.since, day_start)
            elapsed = seconds_since(start, now=now) / 60.0
        except TypeError:
            elapsed = 0.0
        if elapsed > 0:
            minutes += min(elapsed, COMFORT_MAX_STEP_MINUTES)
    return ComfortTally(day=day, minutes=minutes, since=now, outside=outside)


# The ``room_comfort`` entry of the zone's state file (owner decision on #1587): today's comfort minutes per room, so a
# restart keeps them. Additive: older releases ignore it; a file without it starts every room at 0.
ROOM_COMFORT_VERSION = 1


def room_comfort_to_state(tallies: Mapping[str, ComfortTally], today: date) -> dict[str, Any]:
    """``{"version": 1, "day": "YYYY-MM-DD", "minutes": {room id: minutes}}`` for today's tallies (local ``today``).

    A tally of an earlier day is left out (its minutes no longer count).
    """
    minutes = {str(room_id): round(float(tally.minutes), 3) for room_id, tally in tallies.items() if tally.day == today}
    return {"version": ROOM_COMFORT_VERSION, "day": today.isoformat(), "minutes": minutes}


def room_comfort_from_state(raw: Any, *, today: date, room_ids: Iterable[str]) -> dict[str, float]:
    """Today's saved comfort minutes per room, read back from ``room_comfort_to_state``'s shape.

    Empty when the entry is missing, malformed, from another version or another day; rooms that no longer exist and
    values that are not a finite, non-negative number are dropped. Never raises.
    """
    if (
        not isinstance(raw, Mapping)
        or raw.get("version") != ROOM_COMFORT_VERSION
        or raw.get("day") != today.isoformat()
    ):
        return {}
    saved = raw.get("minutes")
    if not isinstance(saved, Mapping):
        return {}
    known = {str(room_id) for room_id in room_ids}
    restored: dict[str, float] = {}
    for room_id, value in saved.items():
        if room_id not in known or isinstance(value, bool) or not isinstance(value, int | float):
            continue
        minutes = float(value)
        if math.isfinite(minutes) and minutes >= 0:
            restored[room_id] = minutes
    return restored


def restored_tally(minutes: float, today: date) -> ComfortTally:
    """The tally a room starts with after a restart: today's saved minutes, and no judgement yet (the time the
    integration was not running is not counted)."""
    return ComfortTally(day=today, minutes=minutes)
