"""The Away / Vacation hours of the chart's target band, drawn as the thermostat holds them (display only, pure).

Occupant view: the chart's band during Away and Vacation is what the house is really kept to. Three things move it, and
they are applied in the order ``comfort_band.select_comfort_band()`` applies them:

1. a high-cost period widens the day's edge by the Away/Vacation expansion (Issue #1404 mirror),
2. "When away: Off" (Issue #1985) and a period set to Off (Issue #1984) hold an edge at the safe temperature,
3. the lowest / highest safe temperatures bound the result (Issue #1983).

Widening last drew 55 F where the thermostat held 58 F. No Home Assistant import and no decision reads this.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from .const import OCCUPANCY_AWAY, OCCUPANCY_VACATION
from .safety_hold import HOLD_AWAY_OFF, SafetyHold, held_edges
from .scheduler import TouPeak
from .setpoint_combinations import clamp_to_safety, safety_limits


@dataclass(frozen=True)
class SetbackHours:
    """What decides an Away / Vacation hour of the chart."""

    now: datetime
    occupancy_mode: str
    config: dict
    day_mode: str | None = None  # the classification's hvac_mode
    expansion_f: float = 0.0
    widen_start: datetime | None = None  # the high-cost period, [start, end)
    widen_end: datetime | None = None
    bank_start: datetime | None = None  # the planned pre-heat / pre-cool hours, [start, end)
    bank_end: datetime | None = None
    away_pending: bool = False  # the away timer runs: the hour in force is still the home band
    bank_owns_now: bool = False
    hold_now: SafetyHold | None = None
    hold_at: Callable[[datetime], SafetyHold | None] = lambda _at: None
    periods: Sequence[TouPeak] = ()  # the Lower / Off high-cost periods ``band`` already carries


def _within(start: datetime | None, at: datetime, end: datetime | None) -> bool:
    return start is not None and end is not None and start <= at < end


def linked_band(
    band: list[dict], now: datetime, live: SafetyHold | None, ahead: SafetyHold | None, config: dict
) -> list[dict]:
    """``band`` as the thermostat holds it while a linked zone heats or cools in this zone's place (Issue #1986).

    The hour in force follows ``live``; later hours ``ahead``, None when it is not known to last. Unlike the Away hours
    below this is part of the band schedule itself, so the forecast knows this zone's own equipment stays off."""
    limits = safety_limits(config)
    out: list[dict] = []
    for e in band:
        ts = datetime.fromisoformat(str(e.get("ts")))
        hold = live if ts <= now < ts + timedelta(hours=1) else ahead if ts > now else None
        if hold is None or not hold.any or e.get("lower") is None or e.get("upper") is None:
            out.append(e)
            continue
        lower, upper = held_edges(float(e["lower"]), float(e["upper"]), hold, (limits.low_f, limits.high_f))
        lower, upper = clamp_to_safety(lower, upper, config)
        out.append({**e, "lower": round(lower, 1), "upper": round(upper, 1)})
    return out


def setback_band(band: list[dict], hours: SetbackHours, plain: Callable[[], list[dict]]) -> list[dict]:
    """``band`` with its Away / Vacation hours as the thermostat holds them.

    ``plain`` builds the same hours without any time-of-use adjustment; it is called only when an hour needs it. The
    Away band covers today, the Vacation band every day, as the band schedule draws them. The hour in force follows
    ``now`` and the live hold. Raises on a malformed entry (the caller keeps its band)."""
    if hours.occupancy_mode not in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
        return band
    base: dict[str, dict] | None = None
    out: list[dict] = []
    for e in band:
        ts = datetime.fromisoformat(str(e.get("ts")))
        in_force = ts <= hours.now < ts + timedelta(hours=1)
        at = hours.now if in_force else ts
        set_back = hours.occupancy_mode == OCCUPANCY_VACATION or ts.date() == hours.now.date()
        if (
            not set_back
            or e.get("lower") is None
            or e.get("upper") is None
            or (in_force and (hours.away_pending or hours.bank_owns_now))
        ):
            out.append(e)
            continue
        hold = hours.hold_now if in_force else hours.hold_at(at)
        held = hold is not None and hold.any
        # A planned pre-heat / pre-cool hour keeps its target, unless the zone is off while away (it never banks).
        away_off = hold is not None and held and HOLD_AWAY_OFF in hold.reasons
        banked = not in_force and not away_off and _within(hours.bank_start, ts, hours.bank_end)
        widen = hours.expansion_f if _within(hours.widen_start, at, hours.widen_end) else 0.0
        if banked or not (held or widen):
            out.append(e)
            continue
        p = e
        if held or any(period.covers(at) for period in hours.periods):  # else the hour is still the plain setback
            if base is None:
                base = {str(b.get("ts")): b for b in plain()}
            p = base.get(str(e.get("ts")), e)
        lower, upper = float(p["lower"]), float(p["upper"])
        if hours.day_mode == "cool":
            upper += widen
        elif hours.day_mode == "heat":
            lower -= widen
        if hold is not None and held:
            hold = replace(hold, back_heat_f=0.0, back_cool_f=0.0)  # Issue #1986: ``linked_band`` already moved it
            limits = safety_limits(hours.config)
            lower, upper = held_edges(lower, upper, hold, (limits.low_f, limits.high_f))
        lower, upper = clamp_to_safety(lower, upper, hours.config)
        out.append({**e, "lower": round(lower, 1), "upper": round(upper, 1)})
    return out
