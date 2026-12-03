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
  advice next to it always agree.

Pure and strict typed: no Home Assistant imports, no I/O; time and the live readings are passed in. Internal degrees F;
the payload is in the zone's display unit.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .const import (
    ROOM_BALANCE_LIMIT_C,
    ROOM_BALANCE_LIMIT_F,
    ROOM_BALANCE_MAX_GAP_MINUTES,
    ROOM_BALANCE_MIN_HOURS,
    ROOM_BALANCE_TREND_STEP_MINUTES,
    ROOM_BALANCE_WINDOW_DAYS,
    TEMP_SOURCE_INPUT_NUMBER,
    TEMP_SOURCE_SENSOR,
)
from .room_demand import STATE_UNAVAILABLE
from .temperature import CELSIUS, display_delta, display_temp

SEASON_HEATING = "heating"
SEASON_COOLING = "cooling"
SEASONS = (SEASON_HEATING, SEASON_COOLING)

ADVICE_OPEN_MORE = "open_more"
ADVICE_CLOSE_A_BIT = "close_a_bit"
ADVICE_BALANCED = "balanced"
ADVICE_LEARNING = "learning"

# Float noise guard for the limit comparison: 1.44 F is 0.8 C to the last printed digit, and it must read as 0.8.


@dataclass(frozen=True)
class LiveRoom:
    """A room's reading right now (the live tracker's result): the demand state and the temperature in internal F."""

    state: str
    temp_f: float | None


@dataclass
class _Season:
    """Running totals of one room in one season."""

    seconds: float = 0.0
    weighted_offset_f: float = 0.0


def main_entity_id(config: Mapping[str, Any]) -> str:
    """The entity whose reading in a chart row's ``indoor_sensors`` is the zone's main indoor temperature.

    The same choice ``room_tracker`` makes for ``offset_from_main``: the configured indoor sensor (or ``input_number``)
    when that is the source, else the thermostat. Never the sleep-window swap: ``indoor_sensors`` is read on every row
    whichever source is in use.
    """
    if config.get("indoor_temp_source") in (TEMP_SOURCE_SENSOR, TEMP_SOURCE_INPUT_NUMBER):
        return str(config.get("indoor_temp_entity") or "")
    return str(config.get("climate_entity") or "")


def limit_for_unit(unit: str) -> float:
    """The advice limit in the zone's display unit (1.5 F or 0.8 C)."""
    return ROOM_BALANCE_LIMIT_C if unit == CELSIUS else ROOM_BALANCE_LIMIT_F


def advice_for(season: str, seconds: float, mean_offset_f: float | None, unit: str) -> str:
    """The register advice for one room and season: ``learning``, ``open_more``, ``close_a_bit`` or ``balanced``.

    ``seconds`` is the observed time in the season, ``mean_offset_f`` the time-weighted mean offset from the main
    sensor in internal F (a difference, never an absolute temperature).
    """
    if seconds < ROOM_BALANCE_MIN_HOURS * 3600 or mean_offset_f is None:
        return ADVICE_LEARNING
    offset = display_delta(mean_offset_f, unit)  # the rounded number the panel shows, so the advice agrees with it
    assert offset is not None  # narrowing: mean_offset_f is not None here
    limit = limit_for_unit(unit)
    # Cooling is heating with the sign flipped: a room that runs warm while the system cools needs more air.
    signed = offset if season == SEASON_HEATING else -offset
    if signed <= -limit:
        return ADVICE_OPEN_MORE
    if signed >= limit:
        return ADVICE_CLOSE_A_BIT
    return ADVICE_BALANCED


def _number(value: object) -> float | None:
    """A finite real number (not a bool, not NaN or infinity), else None."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value):
        return None
    return float(value)


def _epoch(row: Mapping[str, Any]) -> float | None:
    """A chart row's ``ts`` as epoch seconds (a naive one is UTC, like chart_log), or None when unreadable."""
    ts = row.get("ts")
    if not isinstance(ts, str):
        return None
    try:
        parsed = datetime.fromisoformat(ts)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _mapping(value: object) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _season_of(row: Mapping[str, Any]) -> str | None:
    """The season a row's thermostat state counts for (``heating`` / ``cooling``), else None."""
    action = str(row.get("hvac") or "").lower()
    return action if action in SEASONS else None


def _season_block(seasons: Mapping[str, _Season], season: str, unit: str) -> dict[str, Any] | None:
    """One season's numbers for the payload, or None when the room was never observed in it."""
    total = seasons.get(season)
    if total is None or total.seconds <= 0:
        return None
    mean_f = total.weighted_offset_f / total.seconds
    return {
        "hours": round(total.seconds / 3600, 1),
        "offset": display_delta(mean_f, unit),
        "advice": advice_for(season, total.seconds, mean_f, unit),
    }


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


def window_rows(
    window_fn: Callable[[float, float], list[dict[str, Any]] | None],
    raw_fn: Callable[[], list[dict[str, Any]]],
    now: datetime,
) -> list[dict[str, Any]]:
    """The chart rows of the advice window: found by bisection when the log is time sorted, else every row.

    ``window_fn`` is ``ChartStateLog.rows_between`` (a superset of the window, or None when the log is out of order);
    ``raw_fn`` is ``ChartStateLog.raw_entries``. ``build_room_balance`` applies the exact window itself.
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
) -> dict[str, Any]:
    """The Rooms panel's payload for one zone, in the zone's display unit.

    ``rows``: chart_log rows (any order; rows outside the window are ignored). ``rooms``: the zone's stored rooms
    (``rooms.stored_rooms``: ``id``, ``name``, ``sensor``), in the order to show. ``main_entity``: ``main_entity_id``.
    ``live``: each room's current state and temperature by room id; a room missing from it reads as unavailable.
    ``now``: an aware datetime.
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

    room_ids = [str(room["id"]) for room in rooms]
    seasons: dict[str, dict[str, _Season]] = {room_id: {} for room_id in room_ids}
    points: dict[str, list[tuple[float, float]]] = {room_id: [] for room_id in room_ids}
    for (t, row), stop in zip(timed, stops, strict=True):
        room_temps = _mapping(row.get("room_temps"))
        if not room_temps:
            continue
        main_f = _number(_mapping(row.get("indoor_sensors")).get(main_entity))
        season = _season_of(row)
        duration = stop - t
        # What this row observes: the season and the main reading, only for a counted stretch (no gap, main readable).
        observed = (season, main_f) if season is not None and main_f is not None and 0 < duration <= max_gap_s else None
        for room_id in room_ids:
            temp_f = _number(room_temps.get(room_id))
            if temp_f is None:
                continue
            points[room_id].append((t, temp_f))
            if observed is not None:
                total = seasons[room_id].setdefault(observed[0], _Season())
                total.seconds += duration
                total.weighted_offset_f += (temp_f - observed[1]) * duration

    out_rooms: list[dict[str, Any]] = []
    for room in rooms:
        room_id = str(room["id"])
        reading = live.get(room_id)
        state = reading.state if reading is not None else STATE_UNAVAILABLE
        out_rooms.append(
            {
                "id": room_id,
                "name": str(room.get("name") or room_id),
                "state": state,
                "temperature": display_temp(reading.temp_f, unit) if reading is not None else None,
                SEASON_HEATING: _season_block(seasons[room_id], SEASON_HEATING, unit),
                SEASON_COOLING: _season_block(seasons[room_id], SEASON_COOLING, unit),
                "trend": _trend(points[room_id], lo, buckets, step_s, unit),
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
    }
