"""Heating demand: how much of its full output the zone's heating should give right now, in percent (Issue #1987).

Occupant view: ``sensor.<zone>_heating_demand`` is a number from 0 to 100 that an automation can map to a water
temperature, a valve opening or a stage, for heating that can be turned up and down and not only on and off. It is
information only: Climate Advisor never writes it to a device.

Two parts, added and kept within 0..100:

* **what holds the target**: the house's own heat loss at the target, less the usual sun, as a share of what the heating
  can give, ``(a_o * (target - outdoor) - s * sun) / q_h``, from the zone's nightly-fitted house model;
* **a room correction**: ``ROOM_GAIN_PCT_PER_F`` per °F the room is below (or above) the target, for everything the
  first part cannot see (clouds, guests, cooking, a setback to recover from).

It calibrates itself: the house model is refitted every night, and :func:`energy_check` then compares, over the recent
whole days, the output the model says the house needed with the output the heating really gave. The sensor stays empty
(``learning`` with a reason) while that error is above ``ERROR_LIMIT_PTS``, or while the history cannot tell the
heating's real output. The numbers behind the constants: ``tools/sim_harness/heating_demand_sweep.py``.

Pure: no Home Assistant imports. Temperatures in °F, rates per hour.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import tzinfo
from typing import Any

from . import real_sun
from .predictor_v4 import CA_NODE, HOUSE_BOUNDS, V4Sample, _heat_u

HEATING_DEMAND_KEY = "heating_demand"
#: The additive key of a stored model dict that holds :func:`energy_check`'s result for that fit.
CHECK_KEY = "heating_demand_check"

#: Room correction, points of output per °F the room is off the target.
ROOM_GAIN_PCT_PER_F = 20.0
#: Largest whole-day error (points) at which the number is still published.
ERROR_LIMIT_PTS = 6.0
#: Whole days with heating the check needs, and the most recent ones it uses.
MIN_CHECK_DAYS = 3
MAX_CHECK_DAYS = 7
#: A day counts when at most this share of it is missing, and as a heating day from this average output.
MAX_DAY_GAP_SHARE = 0.1
MIN_DAY_OUTPUT = 0.02
#: ... and when windows or the whole-house fan were open / on for at most this share of it.
MAX_DAY_OPEN_SHARE = 0.05
#: q_h this close to either end of its range (relative) was not measured, only bounded.
_BOUND_MARGIN = 0.02
_SAMPLES_PER_DAY = 96
#: "Flat out": full output for this many hours in a row while the room moved less than this many °F. Heating that
#: switches on and off hardly ever does it; one that turns down without Climate Advisor seeing it does it all day. Above
#: this share of the heating time the recorded output is not the real one, and the number would be far too low or high.
_FLAT_OUT_HOURS = 4
_FLAT_OUT_ROOM_F = 1.0
FLAT_OUT_LIMIT = 0.2

# Reasons (the ``reason`` attribute; translated in ``entity.sensor.heating_demand``).
REASON_OK = "learned"
REASON_MODEL_OFF = "standard_model_off"
REASON_NO_MODEL = "house_not_learned"
REASON_NO_OUTPUT = "output_not_learned"
REASON_FEW_DAYS = "few_heating_days"
REASON_ERROR = "error_too_large"
REASON_NO_READING = "temperature_unknown"
REASON_HEATING_OFF = "heating_off"
REASON_HELD_WINDOW = "held_window_open"
REASON_HELD_FIRE = "held_fireplace"

REASONS: tuple[str, ...] = (
    REASON_OK,
    REASON_MODEL_OFF,
    REASON_NO_MODEL,
    REASON_NO_OUTPUT,
    REASON_FEW_DAYS,
    REASON_ERROR,
    REASON_NO_READING,
    REASON_HEATING_OFF,
    REASON_HELD_WINDOW,
    REASON_HELD_FIRE,
)
#: The reasons that mean "still learning".
LEARNING_REASONS = frozenset({REASON_MODEL_OFF, REASON_NO_MODEL, REASON_NO_OUTPUT, REASON_FEW_DAYS, REASON_ERROR})


@dataclass(frozen=True)
class HeatingDemand:
    """One answer: ``percent`` (None = empty), why, and the recent whole-day error in points (None = not measured)."""

    percent: int | None
    reason: str
    error_pts: float | None = None

    def attributes(self) -> dict[str, Any]:
        return {
            "learning": self.reason in LEARNING_REASONS,
            "reason": self.reason,
            "recent_error": self.error_pts,
        }


def steady_share(house: Mapping[str, float], target: float, outdoor: float, hour: float) -> float:
    """The share of full output that holds ``target`` (not clamped: below 0 when the sun alone is more than enough)."""
    loss = house["a_o"] * (target - outdoor) - house["s"] * real_sun.sun_term(hour, house["phase"])
    return loss / house["q_h"]


def demand_percent(
    house: Mapping[str, float],
    *,
    target: float,
    indoor: float,
    outdoor: float,
    hour: float,
    gain: float = ROOM_GAIN_PCT_PER_F,
) -> float:
    """The published number before rounding: what holds the target plus the room correction, 0..100."""
    raw = 100.0 * steady_share(house, target, outdoor, hour) + gain * (target - indoor)
    return min(100.0, max(0.0, raw))


def output_measured(house: Mapping[str, float]) -> bool:
    """False when the fit left the heating's output at an end of its range: then only the bound is known, and the share
    would be a share of nothing real (a modulating device that never switches off shows no start to measure it by)."""
    lo, hi = HOUSE_BOUNDS["q_h"]
    return lo * (1.0 + _BOUND_MARGIN) < house["q_h"] < hi * (1.0 - _BOUND_MARGIN)


def _room(s: V4Sample, primary: str) -> float | None:
    """The room reading the model was fitted on, else the one Climate Advisor used."""
    room = s.readings.get(primary)
    return room if room is not None else s.readings.get(CA_NODE)


def _day_error(
    house: Mapping[str, float], day: Sequence[V4Sample], primary: str, tz: tzinfo, fit: Any = None
) -> float | None:
    """Predicted minus actual average output of one day, in points; None when the day cannot be compared."""
    rows: list[tuple[float, float, float, float]] = []  # room, outdoor, hour, output
    open_rows = 0
    for s in day:
        room = _room(s, primary)
        if s.windows_open or s.whf_running:
            open_rows += 1
        if room is None or s.outdoor_f is None or (s.heat_duty is None and s.hvac_action is None):
            continue
        local = s.ts.astimezone(tz)
        hour = real_sun.for_model(real_sun.with_sun(local.hour + local.minute / 60.0, local), fit)
        rows.append((float(room), float(s.outdoor_f), hour, _heat_u(s)))
    if len(rows) < _SAMPLES_PER_DAY * (1.0 - MAX_DAY_GAP_SHARE) or open_rows > _SAMPLES_PER_DAY * MAX_DAY_OPEN_SHARE:
        return None
    actual = sum(r[3] for r in rows) / len(rows)
    if actual < MIN_DAY_OUTPUT:
        return None
    needed = sum(steady_share(house, room, outdoor, hour) for room, outdoor, hour, _u in rows) / len(rows)
    needed += (rows[-1][0] - rows[0][0]) / 24.0 / house["q_h"]  # heat left in, or taken from, the room's air
    return 100.0 * (min(1.0, max(0.0, needed)) - actual)


def flat_out_share(samples: Sequence[V4Sample], primary: str) -> float:
    """Share of the heating time at the end of ``_FLAT_OUT_HOURS`` of unbroken full output with a steady room."""
    n = _FLAT_OUT_HOURS * _SAMPLES_PER_DAY // 24
    heating = flat = run = 0
    for i, s in enumerate(samples):
        out = _heat_u(s)
        run = run + 1 if out >= 0.99 else 0
        if out <= 0.0:
            continue
        heating += 1
        if run < n or i < n or (s.ts - samples[i - n].ts).total_seconds() != _FLAT_OUT_HOURS * 3600:
            continue
        now, before = _room(s, primary), _room(samples[i - n], primary)
        if now is not None and before is not None and abs(now - before) < _FLAT_OUT_ROOM_F:
            flat += 1
    return flat / heating if heating else 0.0


def energy_check(
    samples: Iterable[V4Sample], house: Mapping[str, float], *, primary: str, tz: tzinfo, fit: Any = None
) -> dict[str, Any]:
    """``{"days", "error_pts", "flat_out_share"}``: the whole-day comparison over the last ``MAX_CHECK_DAYS`` comparable
    heating days, and :func:`flat_out_share` over the last ``MAX_CHECK_DAYS`` days.

    ``error_pts`` is the usual size of a day's error (the mean of the absolute errors); None below ``MIN_CHECK_DAYS``.
    Absolute, not signed: a device that turns down without telling reads as "full output" on mild and cold days alike,
    and its errors then cancel out in a signed average. Runs with the nightly fit, off the event loop."""
    rows = list(samples)
    by_day: dict[Any, list[V4Sample]] = {}
    for s in rows:
        by_day.setdefault(s.ts.astimezone(tz).date(), []).append(s)
    errors: list[float] = []
    if output_measured(house):
        for _date, day in sorted(by_day.items(), reverse=True):
            err = _day_error(house, day, primary, tz, fit)
            if err is not None:
                errors.append(err)
                if len(errors) == MAX_CHECK_DAYS:
                    break
    enough = len(errors) >= MIN_CHECK_DAYS
    return {
        "days": len(errors),
        "error_pts": round(sum(map(abs, errors)) / len(errors), 1) if enough else None,
        "flat_out_share": round(flat_out_share(rows[-MAX_CHECK_DAYS * _SAMPLES_PER_DAY :], primary), 2),
    }


def not_learned_reason(house: Mapping[str, float], check: Mapping[str, Any] | None) -> str | None:
    """Why this fit's number is not published yet, or None. ``check`` is :func:`energy_check`'s stored result."""
    check = check or {}
    if not output_measured(house) or check.get("flat_out_share", 0.0) > FLAT_OUT_LIMIT:
        return REASON_NO_OUTPUT
    error = check.get("error_pts")
    if error is None:
        return REASON_FEW_DAYS
    return REASON_ERROR if error > ERROR_LIMIT_PTS else None
