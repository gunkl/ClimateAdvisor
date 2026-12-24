"""Start early: when must heating or cooling start so the zone is at a temperature at a set time? (Issues #2004, #2008)

Occupant view: a scheduled time (a comfort period's start, the wake-up time) normally means "start
being comfortable now". With "Start early" switched on for that schedule it means "be comfortable by now": Climate
Advisor starts ahead of the time, by as long as this house needs at this outdoor temperature.

Pure: no Home Assistant state, no timers, no settings. The caller names the target band, the band held until then, the
room, the learned model and, when something forbids an early start (nobody home, a manual change, an open window, a
fire, a high-cost period), the reason. Rules that live here:

* **The lead** is ``thermal_lead_time.compute_lead_minutes_from_rate``, the one shared formula (the house model with its
  mass, sun and radiator / underfloor warm-up; else the leak-aware or plain rate; its confidence gate and out-of-reach
  warning), with the time-of-use bank's own bounds: 30 to 240 minutes.
* **Nothing learned yet** (no rate): a fixed lead, 45 minutes as the time-of-use bank uses, but 120 for radiators and
  a single room heater and 180 for underfloor heating (``EARLY_FALLBACK_BY_SYSTEM``), whose warm-up the 45 minutes do
  not cover. A rate that is
  only weakly known gives the plain formula, never the leak or house-model lead; on those systems
  that formula knows nothing of the warm-up, so the fixed lead is its minimum. ``EarlyStart.learning`` and
  ``fixed_lead_minutes`` say so, so the household can be told. For an arrival (``for_arrival``) it grows with the
  degrees to make up (``arrival_lead_minutes``).
* **The start is planned from where the room will be**, not from where it is: it drifts toward outdoors until then,
  but not past the band held meanwhile.
* **Only the edge that needs work moves** (``EarlyStart.band``): warming up early never lets cooling start early.
* **Latched**: once started it stays started until the set time, however fast the room warms, so the thermostat is not
  switched back and forth. A changed time or direction is a new start. ``blocked`` suspends it without unlatching.
* **Real minutes**: leads are counted and instants compared in UTC, so a night the clocks change gets its full lead.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from .const import (
    HEATING_SYSTEM_FORCED_AIR,
    HEATING_SYSTEM_RADIATORS,
    HEATING_SYSTEM_ROOM_HEATER,
    HEATING_SYSTEM_UNDERFLOOR,
)
from .scheduler import TOU_LEAD_BOUNDS
from .thermal_lead_time import LEAD_MODEL_CONFIDENCES, compute_lead_minutes_from_rate

EARLY_MIN_MINUTES, EARLY_MAX_MINUTES, EARLY_FALLBACK_MINUTES, EARLY_SAFETY_MULTIPLIER = TOU_LEAD_BOUNDS
MODE_HEAT = "heat"
MODE_COOL = "cool"
SOURCE_WAKE = "wake"  # ``EarlyTarget.source`` of a wake-up; a comfort period's is its id

# Simulated homes with nothing learned (3 powers, 2 leaks, 10-55 F outdoors): ready within 15 minutes of the set time
# in 42 % of radiator homes with 45 minutes against 96 % with 120; underfloor 12 % against 94 % with 180.
# A single room heater (electric, gas, pellet and heavy stoves; heater's room or an average of rooms; 2-4 F to gain):
# 34 % with 45 minutes, 73 % with 120, never more than two hours early; 150 begins to be (10 % of homes).
EARLY_FALLBACK_BY_SYSTEM = {
    HEATING_SYSTEM_FORCED_AIR: EARLY_FALLBACK_MINUTES,
    HEATING_SYSTEM_RADIATORS: 120.0,
    HEATING_SYSTEM_UNDERFLOOR: 180.0,
    HEATING_SYSTEM_ROOM_HEATER: 120.0,
}


# Getting an empty house ready for an arrival (Issue #1981) has far more degrees to make up than an overnight step, so
# there the fixed lead grows with them: (minutes, minutes per deg F), never below the fixed lead above. Simulated homes
# with nothing learned, 60 to 68 F, ready within 15 minutes: forced air 42 -> 88 %, radiators 62 -> 96 %, underfloor
# 67 -> 92 %; cooling 82 to 75 F 29 -> 79 %. "Start early" keeps the fixed lead: a 2-3 F night step gains nothing.
ARRIVAL_LEAD_BY_SYSTEM = {
    HEATING_SYSTEM_FORCED_AIR: (0.0, 15.0),
    HEATING_SYSTEM_RADIATORS: (60.0, 20.0),
    HEATING_SYSTEM_UNDERFLOOR: (120.0, 20.0),
    HEATING_SYSTEM_ROOM_HEATER: (60.0, 20.0),
}
ARRIVAL_LEAD_COOLING = (0.0, 18.0)


def arrival_lead_minutes(heating_system: str | None, mode: str, move: float, *, running: bool = False) -> float:
    """The fixed lead to make up ``move`` deg F for an arrival, not capped. ``running``: it is on already, so only
    the degrees still missing count, not the time a radiator or a floor needs to get warm."""
    base, per_degree = (
        ARRIVAL_LEAD_COOLING
        if mode == MODE_COOL
        else ARRIVAL_LEAD_BY_SYSTEM.get(heating_system or "", ARRIVAL_LEAD_BY_SYSTEM[HEATING_SYSTEM_FORCED_AIR])
    )
    if running:
        return per_degree * move
    return max(_slow_lead(heating_system, mode) or EARLY_FALLBACK_MINUTES, base + per_degree * move)


def _slow_lead(heating_system: str | None, mode: str) -> float | None:
    """The fixed lead of a heating system that warms up slowly, or None (forced air, unknown, any cooling)."""
    lead = EARLY_FALLBACK_BY_SYSTEM.get(heating_system or "", EARLY_FALLBACK_MINUTES)
    return lead if mode == MODE_HEAT and lead > EARLY_FALLBACK_MINUTES else None


# A room this close to the edge it must reach (deg F) needs no early start.
EARLY_MIN_MOVE_F = 0.5

STATE_NONE = "none"  # nothing to do early: the room will be there, or no change of temperature is coming
STATE_PLANNED = "planned"  # will start at ``start_at``
STATE_RUNNING = "running"
STATE_BLOCKED = "blocked"  # would run now, but ``blocked`` forbids it

_RATE_KEYS = {MODE_HEAT: "heating_rate_f_per_hour", MODE_COOL: "cooling_rate_f_per_hour"}


@dataclass(frozen=True)
class EarlyTarget:
    """A band (deg F) the zone should be inside at ``ready_at`` (aware). ``source`` says which schedule asks."""

    source: str
    ready_at: datetime
    floor: float
    ceiling: float


@dataclass(frozen=True)
class EarlyStart:
    """The decision for one ``EarlyTarget`` at one moment."""

    state: str
    target: EarlyTarget
    mode: str | None = None
    start_at: datetime | None = None
    blocked: str | None = None
    capped: bool = False  # the lead is the 240-minute maximum: the zone may still be on its way at the set time
    learning: bool = False  # this house is not learned well enough yet: a fixed lead (``fixed_lead_minutes``)

    @property
    def key(self) -> tuple[str, str, str] | None:
        """What the caller keeps while it runs (and may save): passed back as ``latch``."""
        if self.mode is None or self.state not in (STATE_RUNNING, STATE_BLOCKED):
            return None
        return (self.target.source, self.target.ready_at.isoformat(), self.mode)

    @property
    def goal(self) -> float:
        """The temperature it works toward."""
        return self.target.ceiling if self.mode == MODE_COOL else self.target.floor

    def band(self, held_floor: float, held_ceiling: float) -> tuple[float, float]:
        """The band to hold now: the held one, with the one edge that needs work moved while running."""
        return self.moved(held_floor, held_ceiling) if self.state == STATE_RUNNING else (held_floor, held_ceiling)

    def moved(self, held_floor: float, held_ceiling: float) -> tuple[float, float]:
        """The held band with the one edge that needs work moved to the target."""
        if self.mode == MODE_HEAT:
            return max(held_floor, self.target.floor), max(held_ceiling, self.target.ceiling)
        return min(held_floor, self.target.floor), min(held_ceiling, self.target.ceiling)


# A refresh can land in the instant before the schedule helper reports "on": without this the thermostat would be told
# the normal temperature and then the period's again.
HANDOVER = timedelta(minutes=1)


@dataclass(frozen=True)
class EarlyStarts:
    """A zone's early starts, planned and running: what the band, the plan and the chart read (``edges``)."""

    starts: tuple[EarlyStart, ...]
    clock: Callable[[], datetime]
    done: EarlyStart | None = None  # the last one that reached its set time: the handover, the chart's morning ramp

    @property
    def running(self) -> EarlyStart | None:
        return next((s for s in self.starts if s.state == STATE_RUNNING), None)

    @property
    def planned(self) -> tuple[EarlyStart, ...]:
        return tuple(s for s in self.starts if s.state == STATE_PLANNED)

    def edges(
        self, at: datetime, floor: float, ceiling: float, *, ramp: timedelta = timedelta(0)
    ) -> tuple[float, float]:
        """The band at ``at``: moved from a start until its set time. A planned one counts only for instants ahead, so
        the thermostat follows the decision to start, not the clock. ``ramp``: how long after a wake-up the chart
        still draws the band opening; a zone warmed up early is drawn open from the wake-up on. A comfort period's
        start holds on for ``HANDOVER``, until the schedule helper has switched on."""
        now, at = self.clock().astimezone(UTC), at.astimezone(UTC)
        for start in (*self.starts, *((self.done,) if self.done is not None else ())):
            if start.start_at is None or start.state not in (STATE_PLANNED, STATE_RUNNING):
                continue
            if start.state == STATE_PLANNED and at <= now:
                continue
            ready_at, start_at = start.target.ready_at.astimezone(UTC), start.start_at.astimezone(UTC)
            if start.target.source == SOURCE_WAKE:
                until = ready_at + ramp
            else:
                until = ready_at + (HANDOVER if start.state == STATE_RUNNING else timedelta(0))
            if start_at <= at < until:
                floor, ceiling = start.moved(floor, ceiling)
        return floor, ceiling


def _drifted(room: float, hours: float, outdoor: float | None, k_passive: float | None, lo: float, hi: float) -> float:
    """Where the room will be after ``hours`` with nothing running, not past the held edge it drifts toward."""
    if hours <= 0 or outdoor is None or k_passive is None or k_passive >= 0:
        return room
    free = outdoor + (room - outdoor) * math.exp(k_passive * hours)
    # The held band stops the drift at its edge; a room already past that edge is taken as it is.
    return max(free, min(room, lo)) if free < room else min(free, max(room, hi))


def fixed_lead_minutes(
    thermal_model: Mapping[str, Any] | None, house_stepper: Any, heating_system: str | None, mode: str = MODE_HEAT
) -> float | None:
    """The fixed lead in use (the shortest one, on a slow heating system) while this house is not learned well
    enough, or None once it is: what Settings and Status tell the household."""
    model = thermal_model or {}
    trusted = model.get("confidence_k_passive", model.get("confidence", "none")) in LEAD_MODEL_CONFIDENCES
    slow = _slow_lead(heating_system, mode)
    if trusted and house_stepper is not None:
        return None
    if slow is not None:
        return slow
    return None if model.get(_RATE_KEYS[mode]) else EARLY_FALLBACK_MINUTES


def resolve_early_start(
    target: EarlyTarget,
    *,
    now: datetime,
    indoor: float | None,
    held_floor: float,
    held_ceiling: float,
    thermal_model: Mapping[str, Any] | None,
    outdoor_at: Callable[[datetime], float | None] | None = None,
    house_stepper: Any = None,
    latch: tuple[str, str, str] | None = None,
    blocked: str | None = None,
    heating_system: str | None = None,
    for_arrival: bool = False,
) -> EarlyStart:
    """Whether to start now for ``target``, or when. ``latch`` is the running start's ``key`` from the last call.
    ``for_arrival``: the fixed lead of a home not learned yet grows with the degrees to make up."""
    idle = EarlyStart(STATE_NONE, target)
    zone, now, ready_at = target.ready_at.tzinfo, now.astimezone(UTC), target.ready_at.astimezone(UTC)
    if indoor is None or now >= ready_at:
        return idle
    active = STATE_RUNNING if blocked is None else STATE_BLOCKED
    if latch is not None and latch[:2] == (target.source, target.ready_at.isoformat()):
        unlearned = fixed_lead_minutes(thermal_model, house_stepper, heating_system, latch[2]) is not None
        return EarlyStart(
            active, target, mode=latch[2], start_at=now.astimezone(zone), blocked=blocked, learning=unlearned
        )

    model = thermal_model or {}
    confidence = model.get("confidence_k_passive", model.get("confidence", "none"))
    k_raw = model.get("k_passive")
    k_passive = float(k_raw) if k_raw is not None and confidence in LEAD_MODEL_CONFIDENCES else None
    room = float(indoor)

    def _outdoor(at: datetime) -> float | None:
        return outdoor_at(at) if outdoor_at is not None else None

    def _room_at(at: datetime) -> float:
        hours = (at - now).total_seconds() / 3600.0
        return _drifted(room, hours, _outdoor(at), k_passive, held_floor, held_ceiling)

    at_time = _room_at(ready_at)
    # Only an edge that the schedule itself moves: a room outside the held band is already being heated or cooled.
    if target.floor > held_floor and at_time < target.floor - EARLY_MIN_MOVE_F:
        mode, goal = MODE_HEAT, target.floor
    elif target.ceiling < held_ceiling and at_time > target.ceiling + EARLY_MIN_MOVE_F:
        mode, goal = MODE_COOL, target.ceiling
    else:
        return idle

    fixed = fixed_lead_minutes(model, house_stepper, heating_system, mode)
    # A weakly known rate says nothing of a radiator's or a floor's warm-up: never start later than the fixed lead.
    slow = fixed is not None and _slow_lead(heating_system, mode) is not None

    def _lead(at: datetime) -> float:
        start = _room_at(at)
        move = goal - start if mode == MODE_HEAT else start - goal
        if move <= 0:
            return 0.0
        fallback = arrival_lead_minutes(heating_system, mode, move) if for_arrival else fixed or EARLY_FALLBACK_MINUTES
        lead = compute_lead_minutes_from_rate(
            delta_t=move,
            rate=model.get(_RATE_KEYS[mode]),
            min_minutes=EARLY_MIN_MINUTES,
            max_minutes=EARLY_MAX_MINUTES,
            safety_multiplier=EARLY_SAFETY_MULTIPLIER,
            fallback_minutes=fallback,
            start_temp=start,
            target_temp=goal,
            outdoor_temp=_outdoor(ready_at),
            k_passive=k_passive,
            cooling=mode == MODE_COOL,
            house_stepper=house_stepper,
            outdoor_at=outdoor_at,
            event_ts=ready_at,
            confidence=confidence,
            warn_label="Start early" if at <= now else None,
        )
        return max(lead, min(fallback, EARLY_MAX_MINUTES)) if slow else lead

    def _decision(state: str, at: datetime) -> EarlyStart:
        capped = _lead(at) >= EARLY_MAX_MINUTES
        why = blocked if state in (STATE_RUNNING, STATE_BLOCKED) else None
        at = at.astimezone(zone)
        return EarlyStart(state, target, mode=mode, start_at=at, blocked=why, capped=capped, learning=fixed is not None)

    def _due(at: datetime) -> bool:
        return at + timedelta(minutes=_lead(at)) >= ready_at

    if _due(now):
        return _decision(active, now)
    # Later start = colder (warmer) room = longer lead, so "due" flips once: bisect to the 5-minute check.
    lo, hi = max(now, ready_at - timedelta(minutes=EARLY_MAX_MINUTES)), ready_at
    if _due(lo):
        return _decision(STATE_PLANNED, lo)
    while hi - lo > timedelta(minutes=5):
        mid = lo + (hi - lo) / 2
        if _due(mid):
            hi = mid
        else:
            lo = mid
    return _decision(STATE_PLANNED, hi)
