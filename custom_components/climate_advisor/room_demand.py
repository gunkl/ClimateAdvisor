"""Per-room demand decision: does a room need heat, need cooling, or is it satisfied (Issue #1353, R3a PR 2).

Occupant view: each room sensor of a zone will say "heat needed", "cool needed" or "satisfied", measured against
the zone's comfort band in force right now, so a person (or their own automation) can open or close a register.
Climate Advisor only publishes this; it never moves a damper. Spec: ``docs/rooms-spec.md``.

Pure, strict-typed and deterministic: no Home Assistant imports, no I/O, time is passed in. The coordinator
(PR 3) owns the latch (the previous state and when it was entered) and feeds it back in on the next call.

Units: everything here is internal degrees Fahrenheit, like the rest of the integration. A Celsius sensor is
converted to F by the caller (``temperature.to_fahrenheit``) before it gets here, and the margins below are F
deltas: 0.5 F is about 0.28 C, which the design rounds to 0.3 C for display only. No Celsius maths happens here,
so a C room and an F room with the same real temperature always get the same answer.

Rules (the band edges are the ones the Heat / Cool Threshold sensors show, ``current_hold.active_thresholds_for``):

* enter ``heat_needed`` when the room is more than ``ROOM_ENTER_MARGIN_F`` below the heat edge; enter
  ``cool_needed`` when it is more than that above the cool edge;
* a latched state is released to ``satisfied`` only once the room is ``ROOM_RELEASE_MARGIN_F`` back inside the
  edge (at or past it); a room that crosses the whole band flips directly to the other state;
* after a state is entered it is held for ``ROOM_MIN_HOLD_MINUTES`` before any change (a direct flip too);
* a sensor that is unavailable, non-numeric, or not reported for more than ``ROOM_STALE_MINUTES`` is
  ``unavailable`` (``decide_room_demand`` itself returns no latch). Exactly ``ROOM_STALE_MINUTES`` is still fresh.
* the CALLER keeps the room's latch through a short dropout (``RoomLatch`` / ``latch_after``): the last held state
  and its entry time are remembered for up to ``ROOM_DROPOUT_GRACE_MINUTES`` of unavailability and fed back when the
  sensor returns, so hysteresis and the minimum hold carry on as if there had been no gap (the entry time is not
  moved, so the hold clock keeps running through the gap). After a longer outage the room starts fresh, with no dwell.
  The entity still shows unavailable during the dropout.

``last_seen`` is when the sensor last reported. The caller (PR 3) passes HA's ``state.last_reported`` falling back
to ``state.last_updated``, as ``temperature.is_sensor_stale`` does: HA does not move ``last_updated`` when the value
is unchanged, so a steady room would otherwise go unavailable overnight. A missing or incomparable ``last_seen``
(not a datetime, naive against aware) counts as fresh, like ``is_sensor_stale``; ``available`` carries a sensor that
is really gone.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .const import (
    ROOM_DROPOUT_GRACE_MINUTES,
    ROOM_ENTER_MARGIN_F,
    ROOM_MIN_HOLD_MINUTES,
    ROOM_RELEASE_MARGIN_F,
    ROOM_STALE_MINUTES,
)
from .temperature import is_timestamp_stale

STATE_HEAT_NEEDED = "heat_needed"
STATE_COOL_NEEDED = "cool_needed"
STATE_SATISFIED = "satisfied"
STATE_UNAVAILABLE = "unavailable"

# The states a latch can hold (``unavailable`` is never latched: it resets the latch).
LATCHABLE_STATES = frozenset({STATE_HEAT_NEEDED, STATE_COOL_NEEDED, STATE_SATISFIED})


@dataclass(frozen=True)
class RoomDemand:
    """One decision: the state, the signed distance outside the band, and the latch to feed back next time."""

    state: str
    # F outside the band: negative below the heat edge, positive above the cool edge, 0.0 inside; unrounded
    # (consumers round for display). None when the state is unavailable.
    delta_f: float | None
    # The latch to store for the next call: the held state and when it was entered (both None after a reset).
    latch_state: str | None
    latch_since: datetime | None


def numeric_temperature_f(value: object) -> float | None:
    """A finite float from a reading, or None for anything else (None, text, bool, NaN, infinity)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def band_edges(band: Mapping[str, Any] | None) -> tuple[float, float] | None:
    """``(low, high)`` in F from an ``active_thresholds_for()`` result (keys ``heat`` and ``cool``), or None."""
    if not band:
        return None
    low = numeric_temperature_f(band.get("heat"))
    high = numeric_temperature_f(band.get("cool"))
    if low is None or high is None:
        return None
    return low, high


def band_delta_f(temp_f: float, low: float, high: float) -> float:
    """Signed distance outside the band: negative below ``low``, positive above ``high``, 0.0 inside. Unrounded."""
    if temp_f < low:
        return temp_f - low
    if temp_f > high:
        return temp_f - high
    return 0.0


def _wanted_state(temp_f: float, low: float, high: float, latched: str | None) -> str:
    """The state the hysteresis rules want, ignoring the minimum hold."""
    if latched == STATE_HEAT_NEEDED:
        if temp_f > high + ROOM_ENTER_MARGIN_F:
            return STATE_COOL_NEEDED
        return STATE_HEAT_NEEDED if temp_f < low + ROOM_RELEASE_MARGIN_F else STATE_SATISFIED
    if latched == STATE_COOL_NEEDED:
        if temp_f < low - ROOM_ENTER_MARGIN_F:
            return STATE_HEAT_NEEDED
        return STATE_COOL_NEEDED if temp_f > high - ROOM_RELEASE_MARGIN_F else STATE_SATISFIED
    if temp_f < low - ROOM_ENTER_MARGIN_F:
        return STATE_HEAT_NEEDED
    if temp_f > high + ROOM_ENTER_MARGIN_F:
        return STATE_COOL_NEEDED
    return STATE_SATISFIED


def _hold_active(latch_since: datetime | None, now: datetime) -> bool:
    """True while a state entered at ``latch_since`` is still inside the minimum hold.

    Not held (the hold counts as expired) when there is no entry time, when it is in the future (the clock moved
    back), or when it cannot be compared with ``now`` (naive against aware): never freeze a room on bad time.
    """
    if latch_since is None:
        return False
    try:
        age = now - latch_since
    except TypeError:
        return False
    return timedelta(0) <= age < timedelta(minutes=ROOM_MIN_HOLD_MINUTES)


def decide_room_demand(
    *,
    temp_f: object,
    band: Mapping[str, Any] | None,
    latch_state: str | None,
    latch_since: datetime | None,
    last_seen: datetime | None,
    available: bool,
    now: datetime,
) -> RoomDemand:
    """Decide one room's demand state.

    ``temp_f`` is the room reading in F (anything non-numeric makes the room unavailable); ``band`` is the
    ``active_thresholds_for()`` dict for the zone; ``latch_state`` / ``latch_since`` are the previous result's
    latch (None, None at start); ``last_seen`` and ``available`` describe the room sensor.
    """
    temp = numeric_temperature_f(temp_f)
    edges = band_edges(band)
    if not available or temp is None or edges is None or is_timestamp_stale(last_seen, ROOM_STALE_MINUTES / 60, now):
        return RoomDemand(STATE_UNAVAILABLE, None, None, None)
    low, high = edges
    delta = band_delta_f(temp, low, high)
    latched = latch_state if latch_state in LATCHABLE_STATES else None
    wanted = _wanted_state(temp, low, high, latched)
    if latched is None:
        return RoomDemand(wanted, delta, wanted, now)
    if wanted == latched:
        return RoomDemand(latched, delta, latched, latch_since)
    # A change is wanted: hold the current state until it has been in force for the minimum hold. A latch with
    # no usable entry time has nothing to measure from, so it may change at once.
    if _hold_active(latch_since, now):
        return RoomDemand(latched, delta, latched, latch_since)
    return RoomDemand(wanted, delta, wanted, now)


@dataclass(frozen=True)
class RoomLatch:
    """What the caller remembers for one room between decisions.

    ``state`` / ``since``: the held state and when it was entered (None, None at start). ``gap_since``: when the
    current unavailable period began (None while the room reads).
    """

    state: str | None = None
    since: datetime | None = None
    gap_since: datetime | None = None


def _gap_over(gap_since: datetime | None, now: datetime) -> bool:
    """True when the unavailable period that began at ``gap_since`` has outlasted ``ROOM_DROPOUT_GRACE_MINUTES``.

    Exactly the grace is still remembered. A start in the future (the clock moved back) or one that cannot be
    compared with ``now`` counts as over: never carry a latch across bad time.
    """
    if gap_since is None:
        return False
    try:
        age = now - gap_since
    except TypeError:
        return True
    return not timedelta(0) <= age <= timedelta(minutes=ROOM_DROPOUT_GRACE_MINUTES)


def latch_for_decision(latch: RoomLatch, now: datetime) -> tuple[str | None, datetime | None]:
    """The ``(latch_state, latch_since)`` to feed ``decide_room_demand``: the remembered latch, unless the room has
    been unavailable for longer than ``ROOM_DROPOUT_GRACE_MINUTES`` (then ``(None, None)``: start fresh)."""
    if _gap_over(latch.gap_since, now):
        return None, None
    return latch.state, latch.since


def latch_after(previous: RoomLatch, decision: RoomDemand, now: datetime) -> RoomLatch:
    """The latch to remember after ``decision``.

    A reading room remembers the decision's latch (no gap). An unavailable room keeps the previous latch and starts
    (or continues) its gap; once the gap outlasts ``ROOM_DROPOUT_GRACE_MINUTES`` the latch is dropped, so a long
    outage is a fresh start.
    """
    if decision.state != STATE_UNAVAILABLE:
        return RoomLatch(decision.latch_state, decision.latch_since, None)
    gap_since = previous.gap_since if previous.gap_since is not None else now
    if _gap_over(gap_since, now):
        return RoomLatch()
    return RoomLatch(previous.state, previous.since, gap_since)


def offset_from_main(room_f: object, main_f: object) -> float | None:
    """Room minus main-sensor temperature in F (positive = room warmer), or None if either is not a number."""
    room = numeric_temperature_f(room_f)
    main = numeric_temperature_f(main_f)
    if room is None or main is None:
        return None
    return room - main


def state_translation_key(state: str) -> str | None:
    """The ``strings.json`` state key for an ENUM sensor state, or None for ``unavailable`` / anything unknown.

    The three real states use their own name as the key; an unavailable entity shows HA's own "Unavailable".
    """
    return state if state in LATCHABLE_STATES else None
