"""Register balance advice per room: how each room compares with the main sensor, and what to adjust (Issue #1353).

Occupant view: the dashboard's Rooms panel shows, for every room of a zone, its temperature now, whether it needs heat
or cooling, and (once the system has run long enough) a hint for evening out the house by hand: "open the register
more", "close it a bit" or "balanced". **Climate Advisor never moves a register, vent or damper**; this is display
only and reads only what chart_log already holds (each row's ``room_temps``, the main sensor's reading in
``indoor_sensors`` and the thermostat's ``hvac``). Spec: ``docs/rooms-spec.md``; the same thresholds as the guide
``docs/balancing-manual-registers.md``.

Rules, per room and per season over the last ``ROOM_BALANCE_WINDOW_DAYS`` days:

* the offset is the room's temperature minus the main sensor's, sampled on every chart row while the thermostat's
  ``hvac`` reads ``heating`` (the heating season) or ``cooling`` (the cooling season), time weighted: a sample counts
  for the time until the next row, and a stretch longer than ``ROOM_BALANCE_MAX_GAP_MINUTES`` (a restart, an outage)
  counts for nothing;
* a season needs at least ``ROOM_BALANCE_MIN_HOURS`` of observed hours (a room added mid-window only counts from its
  first reading) or its advice is ``learning``;
* heating: a mean offset at or below minus the limit means the room gets less heat than the house, so ``open_more``;
  at or above the limit, ``close_a_bit``; between them ``balanced``. Cooling is the same with the advice reversed (a
  warm room while cooling needs more air);
* the limit is ``ROOM_BALANCE_LIMIT_F`` (1.5 F) in a Fahrenheit zone and ``ROOM_BALANCE_LIMIT_C`` (0.8 C, the same
  limit as shown in Celsius) in a Celsius zone, compared with the mean as the panel shows it: in the zone's display
  unit (scale only, never the 32 degree offset) and rounded to one decimal, so the number the person reads and the
  advice next to it always agree;
* (Issue #1353 step 4) each counted stretch belongs to a run (consecutive heating, or cooling, rows); a run of
  ``ROOM_BALANCE_LONG_RUN_MINUTES`` or more is a long run. The offset is also kept per run length (``regimes``), and
  ``offset_pattern`` says whether the gap grows on long runs (the room is far from, or very close to, the air handler)
  or stays the same (the register, or something blocking it). The advice above is unchanged: the mean over all runs
  is the stable number, the split only explains it;
* (Issue #1920) the fireplace room's samples on rows written while the fire burned or its heat faded are not counted:
  the fire, not the register, made it warm;
* (Issue #1930) the advice itself now comes from the time BETWEEN runs: each room's distance from the nearest edge of
  its own target (the row's band ``lower``/``upper`` moved by the room's target offset; 0 inside it, negative below,
  positive above), time weighted over the rows where the thermostat was idle (``between_runs``, 24 hours and 7 days).
  The 7-day mean decides: at or below minus ``ROOM_BALANCE_BETWEEN_LIMIT_F`` (0.3 C in a Celsius zone, as shown)
  ``open_more``, at or above it ``close_a_bit``, between them ``balanced``, under ``ROOM_BALANCE_MIN_HOURS`` observed
  ``learning``; the cooling season mirrors it (a room warm between cooling runs needs more air). The heating-time offset
  above stays in each season block and only adds ``caution`` (``overheat`` / ``overcool``) when the change would push
  the room further the wrong way while the system runs (its offset at or past the limit on that side);
* rows written while Away or on Vacation (``occupancy``), rows without a band, a room without a reading and stretches
  longer than ``ROOM_BALANCE_MAX_GAP_MINUTES`` are "unknown": never counted, drawn as unknown on the room's strip;
* (Issue #1930) the last ``ROOM_BALANCE_DAY_HOURS`` as a timeline: ``heating_runs``, each room's ``strip`` (below /
  in / above its own target, or unknown), its ``avg_24h`` and ``steered`` (from the rows' ``steer_by``: hours over
  24 hours and 7 days, and the 24-hour segments with the push);
* ``suggestions``: the rooms whose advice asks for a change, the farthest past the limit first, at most
  ``ROOM_BALANCE_MAX_SUGGESTIONS`` (never "fully close").

Pure and strict typed: no Home Assistant imports, no I/O; time and the live readings are passed in. Internal degrees F;
the payload is in the zone's display unit.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .chart_log import _parse_ts
from .const import (
    ROOM_BALANCE_BETWEEN_LIMIT_C,
    ROOM_BALANCE_BETWEEN_LIMIT_F,
    ROOM_BALANCE_BETWEEN_MIN_HOURS_24H,
    ROOM_BALANCE_DAY_HOURS,
    ROOM_BALANCE_GROWTH_RATIO,
    ROOM_BALANCE_LIMIT_C,
    ROOM_BALANCE_LIMIT_F,
    ROOM_BALANCE_LONG_RUN_MINUTES,
    ROOM_BALANCE_MAX_GAP_MINUTES,
    ROOM_BALANCE_MAX_SUGGESTIONS,
    ROOM_BALANCE_MIN_HOURS,
    ROOM_BALANCE_REGIME_MIN_HOURS,
    ROOM_BALANCE_TREND_STEP_MINUTES,
    ROOM_BALANCE_WINDOW_DAYS,
)
from .learning_exclusion import REASON_FIREPLACE
from .room_demand import STATE_UNAVAILABLE, numeric_temperature_f
from .room_targets import ROOMS_IGNORED_OCCUPANCY, room_settings_view, room_target_offset_f
from .temperature import CELSIUS, display_delta, display_temp

SEASON_HEATING = "heating"
SEASON_COOLING = "cooling"
SEASONS = (SEASON_HEATING, SEASON_COOLING)

ADVICE_OPEN_MORE = "open_more"
ADVICE_CLOSE_A_BIT = "close_a_bit"
ADVICE_BALANCED = "balanced"
ADVICE_LEARNING = "learning"
# Issue #2009: one heater without ducts has nothing to turn per room, so a room off its target while heating is
# explained (farther rooms stay cooler, the heater's own room gets warmer), never sent to a register or valve.
ADVICE_COOLER_NORMAL = "cooler_is_normal"
ADVICE_WARMER_NORMAL = "warmer_is_normal"
_ONE_HEATER_ADVICE = {"open_more": ADVICE_COOLER_NORMAL, "close_a_bit": ADVICE_WARMER_NORMAL}
# The advice that asks for a change (the ranked suggestions are made of these; never "fully close").
ACTION_ADVICE = frozenset({ADVICE_OPEN_MORE, ADVICE_CLOSE_A_BIT})
# The advice shown with the size of the room's gap.
GAP_ADVICE = ACTION_ADVICE | {ADVICE_COOLER_NORMAL, ADVICE_WARMER_NORMAL}

REGIME_SHORT = "short"
REGIME_LONG = "long"
REGIMES = (REGIME_SHORT, REGIME_LONG)
# Why a room is off (Issue #1353 step 4): its gap grows on long runs (distance / duct length), or it stays the same
# (the register, or something blocking it); None while either regime has too little time to tell.
PATTERN_GROWS = "grows_on_long_runs"
PATTERN_STEADY = "steady"

# Issue #1930: where a room sat against its own target on its 24-hour strip.
WHERE_BELOW = "below"
WHERE_IN = "in"
WHERE_ABOVE = "above"
WHERE_UNKNOWN = "unknown"
# A register change that would push the room further the wrong way while the system runs.
CAUTION_OVERHEAT = "overheat"
CAUTION_OVERCOOL = "overcool"
# The thermostat states that count as "between runs" (the system idle). ``""`` (the thermostat unavailable) and the
# running states (heating, cooling, preheating, defrosting, drying) do not.
IDLE_ACTIONS = frozenset({"idle", "off", "fan"})
# Who steers the thermostat now (``steering_now``): the rooms, the bedroom sensor at night, a remote main sensor, nobody
# while Away or on Vacation, or the main sensor (the thermostat's own, or the plain band).
WHO_ROOMS = "rooms"
WHO_BEDROOM = "bedroom"
WHO_REMOTE = "remote"
WHO_AWAY = "away"
WHO_MAIN = "main"


@dataclass(frozen=True)
class LiveRoom:
    """A room's reading right now (the live tracker's result): the demand state and the temperature in internal F."""

    state: str
    temp_f: float | None
    # Issue #1587 (step 2): the room's own target (None while away or on vacation), whether it is in use (None then
    # too) and its comfort score, whole minutes outside its own target today.
    target_low_f: float | None = None
    target_high_f: float | None = None
    in_use: bool | None = None
    minutes_outside_target: int | None = None


def _target_block(reading: LiveRoom | None, unit: str) -> dict[str, float | None] | None:
    """The room's own target in the display unit, or None (no reading, or rooms ignored while away)."""
    if reading is None or reading.target_low_f is None or reading.target_high_f is None:
        return None
    return {"low": display_temp(reading.target_low_f, unit), "high": display_temp(reading.target_high_f, unit)}


@dataclass
class _Season:
    """Running totals of one room in one season."""

    seconds: float = 0.0
    weighted_offset_f: float = 0.0


def limit_for_unit(unit: str) -> float:
    """The advice limit in the zone's display unit (1.5 F or 0.8 C)."""
    return ROOM_BALANCE_LIMIT_C if unit == CELSIUS else ROOM_BALANCE_LIMIT_F


def between_limit_for_unit(unit: str) -> float:
    """The between-runs advice limit in the zone's display unit (0.5 F or 0.3 C)."""
    return ROOM_BALANCE_BETWEEN_LIMIT_C if unit == CELSIUS else ROOM_BALANCE_BETWEEN_LIMIT_F


def between_advice(season: str, seconds: float, mean_gap_f: float | None, unit: str) -> str:
    """The register advice for one room and season from its 7-day between-runs gap (Issue #1930).

    ``seconds``: the observed between-runs time over the window; ``mean_gap_f``: the time-weighted mean distance from
    the nearest edge of the room's own target in internal F (negative below it, positive above, 0 inside). Heating: a
    room that sits below its target between runs needs more heat (``open_more``), one above it less
    (``close_a_bit``); cooling mirrors it. Compared as the panel shows the number (the display unit, one decimal).
    """
    if seconds < ROOM_BALANCE_MIN_HOURS * 3600 or mean_gap_f is None:
        return ADVICE_LEARNING
    gap = display_delta(mean_gap_f, unit)
    assert gap is not None  # narrowing: mean_gap_f is not None here
    limit = between_limit_for_unit(unit)
    signed = gap if season == SEASON_HEATING else -gap
    if signed <= -limit:
        return ADVICE_OPEN_MORE
    if signed >= limit:
        return ADVICE_CLOSE_A_BIT
    return ADVICE_BALANCED


def caution_for(season: str, advice: str, seconds: float, mean_offset_f: float | None, unit: str) -> str | None:
    """``overheat`` / ``overcool`` when the advice would push the room further the wrong way while the system runs.

    Opening a register while heating gives the room more heat: a room that already runs ``ROOM_BALANCE_LIMIT_F`` or
    more warmer than the main sensor while heating is likely to overheat. Closing one gives it less: one already that
    much cooler is likely to get too cold. Cooling mirrors it (more air cools). None for ``balanced`` / ``learning``,
    or while the season has under ``ROOM_BALANCE_MIN_HOURS`` (its offset is not known well enough).
    """
    if advice not in ACTION_ADVICE or mean_offset_f is None or seconds < ROOM_BALANCE_MIN_HOURS * 3600:
        return None
    offset = display_delta(mean_offset_f, unit)
    assert offset is not None  # narrowing: mean_offset_f is not None here
    limit = limit_for_unit(unit)
    more_air = advice == ADVICE_OPEN_MORE
    if season == SEASON_HEATING:
        if more_air and offset >= limit:
            return CAUTION_OVERHEAT
        if not more_air and offset <= -limit:
            return CAUTION_OVERCOOL
        return None
    if more_air and offset <= -limit:
        return CAUTION_OVERCOOL
    if not more_air and offset >= limit:
        return CAUTION_OVERHEAT
    return None


def _epoch(row: Mapping[str, Any]) -> float | None:
    """A chart row's ``ts`` as epoch seconds (a naive one is UTC, like chart_log), or None when unreadable."""
    parsed = _parse_ts(row.get("ts", ""))
    return None if parsed is None else parsed.timestamp()


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _fire_masked(row: Mapping[str, Any]) -> bool:
    """True for a row written while the fire burned or its heat faded (its ``learn_excl`` mask holds ``fireplace``)."""
    mask = row.get("learn_excl")
    return isinstance(mask, list) and REASON_FIREPLACE in mask


def _season_of(row: Mapping[str, Any]) -> str | None:
    """The season a row's thermostat state counts for (``heating`` / ``cooling``), else None."""
    action = str(row.get("hvac") or "").lower()
    return action if action in SEASONS else None


def _season_block(
    seasons: Mapping[str, _Season], season: str, unit: str, between_d7: _Season, *, one_heater: bool = False
) -> dict[str, Any] | None:
    """One season's numbers for the payload, or None when the room was never observed in it.

    ``hours`` and ``offset``: while the system ran, compared with the main sensor. ``advice`` (Issue #1930): from the
    7-day between-runs gap ``between_d7``; ``caution`` from the offset (``caution_for``). ``one_heater`` (Issue #2009):
    the heating advice only explains the gap; cooling is unchanged (its air may well come through ducts).
    """
    total = seasons.get(season)
    if total is None or total.seconds <= 0:
        return None
    mean_f = total.weighted_offset_f / total.seconds
    gap_f = between_d7.weighted_offset_f / between_d7.seconds if between_d7.seconds > 0 else None
    advice = between_advice(season, between_d7.seconds, gap_f, unit)
    if one_heater and season == SEASON_HEATING:
        advice = _ONE_HEATER_ADVICE.get(advice, advice)
    return {
        "hours": round(total.seconds / 3600, 1),
        "offset": display_delta(mean_f, unit),
        "advice": advice,
        "caution": caution_for(season, advice, total.seconds, mean_f, unit),
    }


def _regime_block(total: _Season | None, unit: str) -> dict[str, Any] | None:
    """One run regime's numbers (hours, mean offset in the display unit), or None when it was never observed."""
    if total is None or total.seconds <= 0:
        return None
    return {
        "hours": round(total.seconds / 3600, 1),
        "offset": display_delta(total.weighted_offset_f / total.seconds, unit),
    }


def offset_pattern(short: _Season | None, long: _Season | None) -> str | None:
    """``grows_on_long_runs`` / ``steady`` from the two regimes' means (internal F), or None when it cannot tell.

    Each regime needs ``ROOM_BALANCE_REGIME_MIN_HOURS``. "Grows" when the long-run offset is at least
    ``ROOM_BALANCE_GROWTH_RATIO`` times the short-run one on the same side (#1587's data: about twice for the rooms
    near or far from the air handler, the same for a room with a blocked register).
    """
    need = ROOM_BALANCE_REGIME_MIN_HOURS * 3600
    if short is None or long is None or short.seconds < need or long.seconds < need:
        return None
    short_f = short.weighted_offset_f / short.seconds
    long_f = long.weighted_offset_f / long.seconds
    if short_f * long_f > 0 and abs(long_f) >= ROOM_BALANCE_GROWTH_RATIO * abs(short_f):
        return PATTERN_GROWS
    return PATTERN_STEADY


def rank_suggestions(
    rooms: Sequence[Mapping[str, Any]], limit: float, current_season: str | None = None
) -> list[dict[str, Any]]:
    """The register changes to make first: one per room, the farthest past the limit first (ties: the room's order),
    at most ``ROOM_BALANCE_MAX_SUGGESTIONS``. Since Issue #1930 "farthest" is the room's 7-day between-runs gap
    (``between_runs.d7.gap``) and ``limit`` is the between-runs limit (``between_limit_for_unit``).

    A room whose heating and cooling advice both ask for a change (spring or fall, often opposite advice) is listed
    once: for ``current_season`` (the season the zone is running now) when that one asks for a change, else for the
    season the system ran longer in over the window (ties: heating). ``rooms`` are the payload's rooms (gaps in the
    display unit, ``limit`` in it too).
    """
    found: list[tuple[float, int, dict[str, Any]]] = []
    for index, room in enumerate(rooms):
        candidates: list[tuple[bool, float, int, dict[str, Any]]] = []
        gap = _mapping(_mapping(room.get("between_runs")).get("d7")).get("gap")
        for season_index, season in enumerate(SEASONS):
            block = room.get(season)
            if not isinstance(block, Mapping) or block.get("advice") not in ACTION_ADVICE:
                continue
            regimes = _mapping(_mapping(room.get("regimes")).get(season))
            hours = _finite(block.get("hours")) or 0.0
            candidates.append(
                (
                    season != current_season,
                    -hours,
                    season_index,
                    {
                        "room_id": room.get("id"),
                        "room": room.get("name"),
                        "season": season,
                        "advice": block.get("advice"),
                        "offset": block.get("offset"),
                        "gap": gap,
                        "caution": block.get("caution"),
                        "pattern": regimes.get("pattern"),
                    },
                )
            )
        if candidates:
            best = min(candidates, key=lambda item: item[:3])
            found.append((-(abs(float(gap or 0.0)) - limit), index, best[3]))
    found.sort(key=lambda item: item[:2])
    return [item[2] for item in found[:ROOM_BALANCE_MAX_SUGGESTIONS]]


def _trend(
    points: Sequence[tuple[float, float]], lo: float, buckets: int, step_s: float, unit: str
) -> list[float | None]:
    """The room's temperature as a small series: the mean of each ``step_s`` bucket from ``lo``, None where empty.

    An empty list when the room has no reading in the window at all (the panel then draws no sparkline).
    """
    sums = [0.0] * buckets
    counts = [0] * buckets
    for t, temp_f in points:
        index = min(buckets - 1, max(0, int((t - lo) // step_s)))
        sums[index] += temp_f
        counts[index] += 1
    if not any(counts):
        return []
    return [display_temp(sums[i] / counts[i], unit) if counts[i] else None for i in range(buckets)]


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, tz=UTC).isoformat()


def _finite(value: object) -> float | None:
    """A real, finite number as a float; None for anything else (a bool is not a number here)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    out = float(value)
    return out if math.isfinite(out) else None


def own_target_f(row: Mapping[str, Any], offset_f: float) -> tuple[float, float] | None:
    """The room's own target on a chart row: the row's band (``lower``/``upper``) moved by ``offset_f``.

    None on a row written while Away or on Vacation (rooms are ignored then: only the setback applies) and on a row
    without a usable band (an older or a partial row).
    """
    if row.get("occupancy") in ROOMS_IGNORED_OCCUPANCY:
        return None
    low, high = _finite(row.get("lower")), _finite(row.get("upper"))
    if low is None or high is None or low > high:
        return None
    return low + offset_f, high + offset_f


def signed_gap_f(temp_f: float, target: tuple[float, float]) -> float:
    """How far ``temp_f`` is from the nearest edge of ``target`` (F): negative below it, positive above, 0 inside."""
    if temp_f < target[0]:
        return temp_f - target[0]
    if temp_f > target[1]:
        return temp_f - target[1]
    return 0.0


def _where(gap_f: float) -> str:
    return WHERE_BELOW if gap_f < 0 else WHERE_ABOVE if gap_f > 0 else WHERE_IN


def _steer_ids(row: Mapping[str, Any]) -> tuple[frozenset[str], float | None] | None:
    """A row's ``steer_by`` as ``(ids, push_f)``, or None (nobody steered, an older row, or a malformed value)."""
    value = row.get("steer_by")
    if not isinstance(value, Mapping):
        return None
    ids = value.get("ids")
    if not isinstance(ids, list):
        return None
    return frozenset(str(i) for i in ids if isinstance(i, str)), _finite(value.get("push_f"))


def _append_segment(out: list[dict[str, Any]], start: float, stop: float, key: str, value: Any) -> None:
    """Add ``[start, stop)`` with ``{key: value}``, merged into the last segment when it touches it with the same
    value (so a strip of hundreds of rows becomes a handful of segments)."""
    if stop <= start:
        return
    if out and out[-1][key] == value and out[-1]["_to"] >= start - 1e-6:
        out[-1]["_to"] = stop
        return
    out.append({"_from": start, "_to": stop, key: value})


def _segments_iso(segments: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    return [{"from": _iso(seg["_from"]), "to": _iso(seg["_to"]), key: seg[key]} for seg in segments]


def _between_block(total: _Season, min_hours: float, unit: str) -> dict[str, Any]:
    """One between-runs window for the payload: the mean gap in the display unit, the hours, and ``learning``."""
    return {
        "gap": display_delta(total.weighted_offset_f / total.seconds, unit) if total.seconds > 0 else None,
        "hours": round(total.seconds / 3600, 1),
        "learning": total.seconds < min_hours * 3600,
    }


@dataclass
class _RoomDay:
    """One room's timeline numbers (Issue #1930), filled by one pass over the rows."""

    strip: list[dict[str, Any]]
    steer_segments: list[dict[str, Any]]
    between_24h: _Season
    between_7d: _Season
    avg_seconds: float = 0.0
    avg_weighted_f: float = 0.0
    steered_24h_s: float = 0.0
    steered_7d_s: float = 0.0


@dataclass(frozen=True)
class SteeringNowInputs:
    """What ``steering_now`` needs, read on the event loop (internal F). See ``steering_now``."""

    who: tuple[str, tuple[str, ...], float] | None = None
    occupancy: str | None = None
    loop_context: str | None = None
    loop_comfort_target_f: float | None = None
    loop_commanded_f: float | None = None
    loop_offset_f: float | None = None
    loop_reading_f: float | None = None
    rooms_reading_f: float | None = None
    rooms_target_f: float | None = None
    rooms_comfort_target_f: float | None = None
    rooms_reason: str | None = None
    wake_time: str | None = None


def steering_now(inputs: SteeringNowInputs, unit: str) -> dict[str, Any]:
    """Who steers the thermostat now, for the Rooms payload's ``steering_now`` (Issue #1930), in the display unit.

    ``who``: ``away`` while the zone is Away or on Vacation (rooms are ignored, only the setback applies), else
    ``rooms`` / ``bedroom`` / ``remote`` as the engine says (``AutomationEngine.steering_who_now``), else ``main``.
    ``room_ids``: the rooms steering (``rooms``), or the room holding the bedroom sensor (``bedroom``;
    ``bedroom_sensor`` when no room holds it). ``setting``: what the thermostat was told; ``target``: what the
    steering reading is held to (the group's band edge for the rooms, the comfort target for a sensor); ``push``: the
    offset (a difference, heat +, cool -); ``reading``: the steering value (the rooms' combined reading, or the
    sensor's); ``until``: the wake-up time while the bedroom sensor steers. ``reason``: why the rooms are not
    steering (the steering card's codes, ``room_steering_live.STEERING_REASONS``; ``away`` while Away), None while
    they are or without steering rooms.
    """
    out: dict[str, Any] = {
        "who": WHO_MAIN,
        "room_ids": [],
        "setting": None,
        "target": None,
        "push": None,
        "reading": None,
        "until": None,
        "reason": inputs.rooms_reason,
    }
    if inputs.occupancy in ROOMS_IGNORED_OCCUPANCY:
        out.update(who=WHO_AWAY, reason="away")
        return out
    who = inputs.who
    if who is None or who[0] not in (WHO_ROOMS, WHO_BEDROOM, WHO_REMOTE):
        return out  # nobody steers for a room (or a kind this release does not know: shown as the main sensor)
    kind, ids, push_f = who
    out.update(room_ids=list(ids), push=display_delta(push_f, unit))
    if kind == WHO_ROOMS:
        comfort = inputs.rooms_comfort_target_f
        out.update(
            who=WHO_ROOMS,
            setting=display_temp(comfort + push_f, unit) if comfort is not None else None,
            target=display_temp(inputs.rooms_target_f, unit),
            reading=display_temp(inputs.rooms_reading_f, unit),
            reason=None,
        )
        return out
    setting = inputs.loop_commanded_f
    if setting is None and inputs.loop_comfort_target_f is not None:
        setting = inputs.loop_comfort_target_f + push_f
    out.update(
        who=kind,
        setting=display_temp(setting, unit),
        target=display_temp(inputs.loop_comfort_target_f, unit),
        reading=display_temp(inputs.loop_reading_f, unit),
        until=inputs.wake_time if kind == WHO_BEDROOM else None,
    )
    return out


# Issue #1939: the Status tab's Room steering card. ``state`` says who steers now in the card's own words: the rooms,
# the bedroom sensor (sleep), the main sensor (the rooms do not count right now: no room is set for this time, none
# counts, the fireplace room is left out or the room sensors are not reporting), or paused (something else has the
# thermostat: automation off, observe only, the thermostat's mode, a window or door, an override, Away, ...).
STATUS_STEER_ROOMS = "rooms"
STATUS_STEER_BEDROOM = "bedroom"
STATUS_STEER_MAIN = "main"
STATUS_STEER_PAUSED = "paused"
_STATUS_MAIN_REASONS = frozenset({"no_room_now", "no_room_counts", "fireplace_room", "no_reading"})


def status_steering(now: Mapping[str, Any], names: Mapping[str, str], wake_time: str | None) -> dict[str, Any]:
    """The status payload's ``steering`` (Issue #1939), from ``steering_now`` (already in the display unit).

    ``{state, rooms, push, reading, target, until, reason}``: ``state`` one of ``STATUS_STEER_*``; ``rooms`` the names
    of the rooms steering (``rooms``), or of the room holding the bedroom sensor (``bedroom``; empty when no room holds
    it), else empty; ``push`` the thermostat's offset (a difference, + warmer, - cooler) while rooms or the bedroom
    steer; ``reading`` / ``target`` the steering reading against what it is held to; ``until`` the wake-up time
    (``"HH:MM:00"``) while the bedroom sensor steers; ``reason`` why the rooms are not steering
    (``room_steering_live.STEERING_REASONS`` or ``away``), None while they are.
    """
    who = now.get("who")
    reason = now.get("reason")
    if who == WHO_ROOMS:
        state = STATUS_STEER_ROOMS
    elif who == WHO_BEDROOM or reason == "bedroom_sensor":
        state = STATUS_STEER_BEDROOM
    elif who != WHO_AWAY and (reason is None or reason in _STATUS_MAIN_REASONS):
        state = STATUS_STEER_MAIN
    else:
        state = STATUS_STEER_PAUSED
    steering = state in (STATUS_STEER_ROOMS, STATUS_STEER_BEDROOM)
    ids = [str(i) for i in (now.get("room_ids") or [])] if steering else []
    return {
        "state": state,
        "rooms": [names[i] for i in ids if i in names],
        "push": now.get("push") if steering else None,
        "reading": now.get("reading") if steering else None,
        "target": now.get("target") if steering else None,
        "until": (now.get("until") or wake_time) if state == STATUS_STEER_BEDROOM else None,
        "reason": None if steering else (reason or None),
    }


def window_rows(
    window_fn: Callable[[float, float], list[dict[str, Any]] | None],
    raw_fn: Callable[[], list[dict[str, Any]]],
    now: datetime,
) -> list[dict[str, Any]]:
    """The chart rows of the advice window: found by bisection when the log is time sorted, else every row.

    ``window_fn`` is ``ChartStateLog.rows_between`` (a superset of the window, or None when the log is out of order);
    ``raw_fn`` is ``ChartStateLog.raw_entries``. ``build_room_balance`` applies the exact window itself. The raw rows
    are taken only when the bisected window is unavailable (``v4_shadow.window_chart_rows`` needs them up front).
    """
    end = now.timestamp()
    rows = window_fn(end - ROOM_BALANCE_WINDOW_DAYS * 86400.0, end)
    return raw_fn() if rows is None else rows


def build_room_balance(
    *,
    rows: Sequence[Mapping[str, Any]],
    rooms: Sequence[Mapping[str, Any]],
    main_entity: str,
    live: Mapping[str, LiveRoom],
    unit: str,
    now: datetime,
    zone_hvac_action: str | None,
    fire_room_id: str | None = None,
    one_heater: bool = False,
) -> dict[str, Any]:
    """The Rooms panel's payload for one zone, in the zone's display unit.

    ``rows``: chart_log rows (any order; rows outside the window are ignored). ``rooms``: the zone's stored rooms
    (``rooms.stored_rooms``: ``id``, ``name``, ``sensor``), in the order to show. ``main_entity``:
    ``rooms.main_indoor_entity``.
    ``live``: each room's current state and temperature by room id; a room missing from it reads as unavailable.
    ``now``: an aware datetime. ``fire_room_id`` (Issue #1920): the fireplace room; on a row written while the fire
    burned or its heat faded (``learn_excl`` holds ``fireplace``) that room's offset is not counted (its temperature
    still draws in the trend).
    """
    window_s = ROOM_BALANCE_WINDOW_DAYS * 86400.0
    end = now.timestamp()
    lo = end - window_s
    step_s = ROOM_BALANCE_TREND_STEP_MINUTES * 60.0
    buckets = math.ceil(window_s / step_s)
    max_gap_s = ROOM_BALANCE_MAX_GAP_MINUTES * 60.0

    timed: list[tuple[float, Mapping[str, Any]]] = []
    for row in rows:
        t = _epoch(row)
        if t is not None and lo <= t <= end:
            timed.append((t, row))
    timed.sort(key=lambda item: item[0])
    # The newest row counts until now, so a heating run in progress is observed up to the minute.
    stops = [*(t for t, _ in timed[1:]), end] if timed else []

    # Issue #1353 step 4: every counted stretch belongs to a run (consecutive counted rows of one season); a run's
    # total length decides whether its samples are short-run or long-run ones.
    long_run_s = ROOM_BALANCE_LONG_RUN_MINUTES * 60.0
    run_of: list[int | None] = []
    run_seconds: list[float] = []
    previous: str | None = None
    for (t, row), stop in zip(timed, stops, strict=True):
        season = _season_of(row)
        if season is None or not 0 < stop - t <= max_gap_s:
            run_of.append(None)
            previous = None
            continue
        if season != previous:
            run_seconds.append(0.0)
        run_seconds[-1] += stop - t
        run_of.append(len(run_seconds) - 1)
        previous = season

    room_ids = [str(room["id"]) for room in rooms]
    seasons: dict[str, dict[str, _Season]] = {room_id: {} for room_id in room_ids}
    regimes: dict[str, dict[tuple[str, str], _Season]] = {room_id: {} for room_id in room_ids}
    points: dict[str, list[tuple[float, float]]] = {room_id: [] for room_id in room_ids}
    for (t, row), stop, run in zip(timed, stops, run_of, strict=True):
        room_temps = _mapping(row.get("room_temps"))
        if not room_temps:
            continue
        main_f = numeric_temperature_f(_mapping(row.get("indoor_sensors")).get(main_entity))
        season = _season_of(row)
        duration = stop - t
        # What this row observes: the season and the main reading, only for a counted stretch (no gap, main readable).
        observed = (season, main_f) if season is not None and main_f is not None and 0 < duration <= max_gap_s else None
        fire_out = fire_room_id if _fire_masked(row) else None
        for room_id in room_ids:
            temp_f = numeric_temperature_f(room_temps.get(room_id))
            if temp_f is None:
                continue
            points[room_id].append((t, temp_f))
            if observed is not None and room_id != fire_out:
                total = seasons[room_id].setdefault(observed[0], _Season())
                total.seconds += duration
                total.weighted_offset_f += (temp_f - observed[1]) * duration
                assert run is not None  # narrowing: an observed row is a counted stretch, so it has a run
                regime = REGIME_LONG if run_seconds[run] >= long_run_s else REGIME_SHORT
                part = regimes[room_id].setdefault((observed[0], regime), _Season())
                part.seconds += duration
                part.weighted_offset_f += (temp_f - observed[1]) * duration

    # Issue #1930: the last 24 hours as a timeline, the between-runs gaps and who steered, in one pass over the rows.
    day_lo = end - ROOM_BALANCE_DAY_HOURS * 3600.0
    days = _timeline(timed, stops, rooms, day_lo, end, max_gap_s, fire_room_id)
    heating_runs: list[dict[str, Any]] = []
    for (t, row), stop in zip(timed, stops, strict=True):
        season = _season_of(row)
        if season is not None and 0 < stop - t <= max_gap_s:
            _append_segment(heating_runs, max(t, day_lo), stop, "season", season)
    steer_known = next((t for t, row in timed if _steer_ids(row) is not None), None)

    out_rooms: list[dict[str, Any]] = []
    for room in rooms:
        room_id = str(room["id"])
        reading = live.get(room_id)
        day = days[room_id]
        state = reading.state if reading is not None else STATE_UNAVAILABLE
        out_rooms.append(
            {
                "id": room_id,
                "name": str(room.get("name") or room_id),
                "state": state,
                "temperature": display_temp(reading.temp_f, unit) if reading is not None else None,
                # Issue #1587 (step 2): its own target, in use, and minutes outside its own target today.
                "target": _target_block(reading, unit),
                "in_use": reading.in_use if reading is not None else None,
                "minutes_outside_target": reading.minutes_outside_target if reading is not None else None,
                SEASON_HEATING: _season_block(
                    seasons[room_id], SEASON_HEATING, unit, day.between_7d, one_heater=one_heater
                ),
                SEASON_COOLING: _season_block(seasons[room_id], SEASON_COOLING, unit, day.between_7d),
                # Issue #1930: the room's last 24 hours against its own target, its 24-hour average, how far it sits
                # from its target between runs (24 hours and 7 days), and when it steered.
                "strip": _segments_iso(day.strip, "where"),
                "avg_24h": (display_temp(day.avg_weighted_f / day.avg_seconds, unit) if day.avg_seconds > 0 else None),
                "between_runs": {
                    "h24": _between_block(day.between_24h, ROOM_BALANCE_BETWEEN_MIN_HOURS_24H, unit),
                    "d7": _between_block(day.between_7d, ROOM_BALANCE_MIN_HOURS, unit),
                },
                "steered": {
                    "h24_hours": round(day.steered_24h_s / 3600, 1),
                    "d7_hours": round(day.steered_7d_s / 3600, 1),
                    "segments": [
                        {"from": _iso(seg["_from"]), "to": _iso(seg["_to"]), "push": display_delta(seg["push"], unit)}
                        for seg in day.steer_segments
                    ],
                },
                "trend": _trend(points[room_id], lo, buckets, step_s, unit),
                # Issue #1587 (step 1): the room's own target offset, priority, in-use and balancing settings, as
                # stored (read-only; later steps act on them).
                "settings": room_settings_view(room, unit),
                "regimes": {
                    season: {
                        REGIME_SHORT: _regime_block(regimes[room_id].get((season, REGIME_SHORT)), unit),
                        REGIME_LONG: _regime_block(regimes[room_id].get((season, REGIME_LONG)), unit),
                        "pattern": offset_pattern(
                            regimes[room_id].get((season, REGIME_SHORT)), regimes[room_id].get((season, REGIME_LONG))
                        ),
                    }
                    for season in SEASONS
                },
            }
        )
    return {
        "unit": unit,
        "window_days": ROOM_BALANCE_WINDOW_DAYS,
        "min_hours": ROOM_BALANCE_MIN_HOURS,
        "limit": limit_for_unit(unit),
        "trend_start": datetime.fromtimestamp(lo, tz=UTC).isoformat(),
        "trend_step_minutes": ROOM_BALANCE_TREND_STEP_MINUTES,
        "zone_hvac_action": zone_hvac_action,
        "rooms": out_rooms,
        "long_run_minutes": ROOM_BALANCE_LONG_RUN_MINUTES,
        # Issue #1930: the timeline's window, the heating (or cooling) runs in it, the between-runs limit and minimum
        # hours, and the first row that records who steered (null when none does: earlier steering is unknown).
        "day": {"start": _iso(day_lo), "end": _iso(end)},
        "heating_runs": _segments_iso(heating_runs, "season"),
        "between_limit": between_limit_for_unit(unit),
        "between_min_hours": {"h24": ROOM_BALANCE_BETWEEN_MIN_HOURS_24H, "d7": ROOM_BALANCE_MIN_HOURS},
        "steer_known_since": _iso(steer_known) if steer_known is not None else None,
        "suggestions": rank_suggestions(
            out_rooms,
            between_limit_for_unit(unit),
            zone_hvac_action if zone_hvac_action in SEASONS else None,
        ),
    }


def _timeline(
    timed: Sequence[tuple[float, Mapping[str, Any]]],
    stops: Sequence[float],
    rooms: Sequence[Mapping[str, Any]],
    day_lo: float,
    end: float,
    max_gap_s: float,
    fire_room_id: str | None,
) -> dict[str, _RoomDay]:
    """Each room's timeline numbers (Issue #1930) from the time-sorted rows and where each row's stretch stops.

    A row's stretch counts only up to ``max_gap_s`` long (a longer one is a restart or an outage: unknown). On each
    counted stretch the room is below / in / above its own target (``own_target_f``; unknown while Away or on
    Vacation, without a band or without a reading). The strip and the average cover the 24-hour window from
    ``day_lo``; the between-runs gaps count the stretches where the thermostat was idle (``IDLE_ACTIONS``), less the
    fireplace room's while the fire burned (Issue #1920); the steered hours count the stretches whose ``steer_by``
    names the room.
    """
    offsets = {str(room["id"]): room_target_offset_f(room) for room in rooms}
    days = {room_id: _RoomDay([], [], _Season(), _Season()) for room_id in offsets}
    first = timed[0][0] if timed else end
    for room_day in days.values():
        _append_segment(room_day.strip, day_lo, min(max(first, day_lo), end), "where", WHERE_UNKNOWN)
    for (t, row), stop in zip(timed, stops, strict=True):
        duration = stop - t
        counted = 0 < duration <= max_gap_s
        in_day = max(0.0, stop - max(t, day_lo))
        room_temps = _mapping(row.get("room_temps"))
        idle = str(row.get("hvac") or "").lower() in IDLE_ACTIONS
        fire_out = fire_room_id if _fire_masked(row) else None
        steer = _steer_ids(row) if counted else None
        for room_id, offset_f in offsets.items():
            day = days[room_id]
            temp_f = numeric_temperature_f(room_temps.get(room_id)) if counted else None
            target = own_target_f(row, offset_f) if temp_f is not None else None
            gap_f = signed_gap_f(temp_f, target) if temp_f is not None and target is not None else None
            if in_day > 0:
                where = _where(gap_f) if gap_f is not None else WHERE_UNKNOWN
                _append_segment(day.strip, max(t, day_lo), stop, "where", where)
                if gap_f is not None and temp_f is not None:
                    day.avg_seconds += in_day
                    day.avg_weighted_f += temp_f * in_day
            if gap_f is not None and idle and room_id != fire_out:
                day.between_7d.seconds += duration
                day.between_7d.weighted_offset_f += gap_f * duration
                if in_day > 0:
                    day.between_24h.seconds += in_day
                    day.between_24h.weighted_offset_f += gap_f * in_day
            if steer is not None and room_id in steer[0]:
                day.steered_7d_s += duration
                if in_day > 0:
                    day.steered_24h_s += in_day
                    _append_segment(day.steer_segments, max(t, day_lo), stop, "push", steer[1])
    return days
