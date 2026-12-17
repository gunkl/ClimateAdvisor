"""Outdoor-air ventilation recommended (Issue #1914, part C): when bringing outdoor air in would help, as a state.

Occupant view: a house with an ERV or HRV that has a bypass (or a fresh-air damper, a supply fan) can bring outdoor air
in with the house closed. The home's own automation runs it; Climate Advisor never commands it. This signal says when
doing so would help: ``on`` while the plan finds that outdoor air through the ventilator saves real heating or cooling
time now, with the time it expects to save, so the automation can use it as one input and keep its own vetoes.

The decision is the windows' (``operation_timeline.evaluate_ventilation``): the plan simulated with and without the
outdoor air, with the rate learned for the bypass from this house, the house closed and the thermostat holding its
band. Read here with the same live vetoes the windows' answer applies (``timeline_surfaces.windows_recommendation``):
the "Outdoor air not suitable" entity, the humid-air guard and the live direction rule. Until the bypass rate is learned
well enough (``VENTILATION_READY_GRADES``) the answer is off with the reason ``learning``.

Pure: no Home Assistant, no clock.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .const import CONF_VENTILATION_OUTDOOR_AIR_ENTITY
from .operation_timeline import VentilationPeriod, VentilationPlan
from .timeline_surfaces import CardLive

# The entity's key: unique id ``<entry_id>_ventilation_recommended`` (owner-approved, permanent; Issue #1914).
VENTILATION_RECOMMENDED_KEY = "ventilation_recommended"

# ``reason`` codes (machine-stable; the texts are in strings.json,
# ``entity.binary_sensor.ventilation_recommended.state_attributes.reason.state``).
VENTILATION_REASON_COOLER = "cooler_outside"  # inside a period: cooler outdoor air saves cooling
VENTILATION_REASON_FREE_HEATING = "free_heating"  # inside a period: warmer outdoor air saves heating
VENTILATION_REASON_HUMID = "humid_outside"  # the humid-air guard keeps outdoor air out
VENTILATION_REASON_OUTDOOR_AIR = "outdoor_air"  # the "Outdoor air not suitable" entity is on
VENTILATION_REASON_WARMING = "warming_outside"  # outdoor air would warm a house that needs cooling now
VENTILATION_REASON_TOO_COOL = "too_cool"  # outdoor air would cool a house the heat is holding
VENTILATION_REASON_LEARNING = "learning"  # the bypass's effect is not learned well enough yet
VENTILATION_REASON_NONE = "none"  # no period where outdoor air saves heating or cooling right now
VENTILATION_REASONS = (
    VENTILATION_REASON_COOLER,
    VENTILATION_REASON_FREE_HEATING,
    VENTILATION_REASON_HUMID,
    VENTILATION_REASON_OUTDOOR_AIR,
    VENTILATION_REASON_WARMING,
    VENTILATION_REASON_TOO_COOL,
    VENTILATION_REASON_LEARNING,
    VENTILATION_REASON_NONE,
)


def outdoor_air_ventilation_entity(config: Mapping[str, Any]) -> str | None:
    """The zone's outdoor-air ventilation entity (bypass / fresh-air mode), or None when the setting is not used.

    The signal exists only in a zone with this setting (it says when to use that mode)."""
    entity = config.get(CONF_VENTILATION_OUTDOOR_AIR_ENTITY)
    return entity if isinstance(entity, str) and entity else None


@dataclass(frozen=True)
class VentilationRecommendation:
    """The answer right now: ``on``, why, the next start and stop, and what the period expects to save."""

    on: bool
    reason: str
    next_start: datetime | None
    next_stop: datetime | None
    # heating / cooling minutes the current period (when on) or the next one expects to save; None without one
    heating_minutes_saved: float | None
    cooling_minutes_saved: float | None
    refresh_at: datetime | None = None  # when the answer next changes by the plan's own times (the entity's timer)


def ventilation_recommendation(
    plan: VentilationPlan, now: datetime, live: CardLive | None
) -> VentilationRecommendation:
    """Whether outdoor-air ventilation would help now, from the plan and the live readings.

    Off with ``learning`` until the bypass's rate is learned. Otherwise on inside a recommended period unless a live
    veto holds it off (the "Outdoor air not suitable" entity, then humid air, then the direction rule on the readings),
    the same order the Windows recommended sensor uses. ``live`` None (readings not available) applies no veto."""
    if not plan.ready:
        return VentilationRecommendation(False, VENTILATION_REASON_LEARNING, None, None, None, None)
    current = plan.period_at(now)
    upcoming = [p for p in plan.periods if p.start > now]
    nxt = min(upcoming, key=lambda p: p.start, default=None)
    next_start = nxt.start if nxt is not None else None
    next_stop = current.end if current is not None else (nxt.end if nxt is not None else None)
    shown: VentilationPeriod | None = current if current is not None else nxt
    heat = round(shown.heat_saved_min, 1) if shown is not None else None
    cool = round(shown.cool_saved_min, 1) if shown is not None else None
    due = [t for t in (next_start, current.end if current is not None else None) if t is not None]
    refresh_at = min(due, default=None)

    def answer(on: bool, reason: str) -> VentilationRecommendation:
        return VentilationRecommendation(on, reason, next_start, next_stop, heat, cool, refresh_at)

    if live is not None and live.outdoor_air_blocked:
        return answer(False, VENTILATION_REASON_OUTDOOR_AIR)
    if live is not None and live.humid_dp_f is not None:
        return answer(False, VENTILATION_REASON_HUMID)
    if current is None:
        return answer(False, VENTILATION_REASON_NONE)
    if live is not None and live.outdoor is not None and live.indoor is not None:
        if not live.direction_ok:
            return answer(False, VENTILATION_REASON_TOO_COOL if live.heat_side_veto else VENTILATION_REASON_WARMING)
        warmer = live.outdoor > live.indoor
    else:
        warmer = current.kind == "free_heating"
    return answer(True, VENTILATION_REASON_FREE_HEATING if warmer else VENTILATION_REASON_COOLER)
