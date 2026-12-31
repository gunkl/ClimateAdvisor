"""The comfort range: which temperatures the thermostat is asked to keep the house between.

Occupant view: the lowest and highest temperature for this moment, from the day, whether somebody is home, the sleep
hours, Prefer Savings, an arrival window, a high-cost period and the lowest / highest safe temperatures. The engine
arms the thermostat with it; the chart, the plan, the briefing and the threshold sensors read the same answer.

Pure: everything comes in as arguments. How a thermostat is told the range is the engine's job.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from homeassistant.util import dt as dt_util

from .arrival_window import ArrivalSpan, arrival_span
from .classifier import DayClassification
from .code_words import band_w, day_w, edge_w
from .comfort_periods import comfort_setting, early_edges
from .const import (
    CEILING_ESCALATION_SAVINGS_MARGIN_F,
    CONF_SLEEP_COOL,
    CONF_SLEEP_HEAT,
    DEFAULT_COMFORT_COOL,
    DEFAULT_COMFORT_HEAT,
    DEFAULT_SETBACK_COOL,
    DEFAULT_SETBACK_HEAT,
    DEFAULT_SLEEP_COOL,
    DEFAULT_SLEEP_HEAT,
    OCCUPANCY_AWAY,
    OCCUPANCY_HOME,
    OCCUPANCY_VACATION,
)
from .engine_inputs import DURING_LOWER, DURING_OFF, TOU_PEAK_NONE, TouPeak
from .record_text import _R, _yn_flag
from .safety_hold import HOLD_LINKED, HOLD_PEAK_OFF, SafetyHold, held_active_edge, held_edges, peak_off_hold
from .schedule_times import _in_sleep_window
from .setpoint_combinations import clamp_to_safety, safety_limits, vacation_edges
from .temperature import display_delta, display_temp

# Issue #1345: values of ``ComfortBand.context`` -- the band in force, exposed as the ``context``
# attribute of the Heat/Cool Threshold sensors. "tou_expansion" is an away/vacation band widened
# for a time-of-use high-cost window; "prefer_savings" is the awake comfort band widened by
# Prefer Savings.
BAND_CONTEXT_COMFORT = "comfort"
BAND_CONTEXT_PREFER_SAVINGS = "prefer_savings"
BAND_CONTEXT_SLEEP = "sleep"
BAND_CONTEXT_AWAY = "away"
BAND_CONTEXT_VACATION = "vacation"
BAND_CONTEXT_TOU_EXPANSION = "tou_expansion"
# Issue #1985: an edge held at the zone's lowest / highest safe temperature instead of a thermostat being turned off
# (``safety_hold.py``: a thermostat set to Off while nobody is home, #1984's peak-hours Off).
BAND_CONTEXT_SAFETY_HOLD = "safety_hold"
# Issue #1984 (part B): a home / guest band lowered (heating) or raised (cooling) for a high-cost period whose schedule
# says "Lower". A Heat/Cool Threshold ``context`` value, so a one-way name (automations may read it).
BAND_CONTEXT_TOU_PEAK_LOWER = "tou_peak_lower"
# Issue #1984 (part C): a band held at the lowest (heating day) or highest (cooling day) safe temperature for a
# high-cost period whose schedule says "Off" (``safety_hold.HOLD_PEAK_OFF``). A one-way name, like the one above.
BAND_CONTEXT_TOU_PEAK_OFF = "tou_peak_off"
# Issue #1986: a band moved because another linked zone heats or cools (``linked_group.py``). A one-way name too.
BAND_CONTEXT_LINKED_ZONE = "linked_zone"
# Issues #2004 / #2008: a home / guest band already at the coming comfort temperature, ahead of a schedule's set time
# ("Start early"). A one-way name too.
BAND_CONTEXT_EARLY_START = "early_start"
# Issue #1981: nobody is home yet, but the house is at its occupied temperatures for an arrival window. One-way too.
BAND_CONTEXT_ARRIVAL = "arrival"
BAND_CONTEXTS: tuple[str, ...] = (
    BAND_CONTEXT_COMFORT,
    BAND_CONTEXT_PREFER_SAVINGS,
    BAND_CONTEXT_SLEEP,
    BAND_CONTEXT_AWAY,
    BAND_CONTEXT_VACATION,
    BAND_CONTEXT_TOU_EXPANSION,
    BAND_CONTEXT_SAFETY_HOLD,
    BAND_CONTEXT_TOU_PEAK_LOWER,
    BAND_CONTEXT_TOU_PEAK_OFF,
    BAND_CONTEXT_LINKED_ZONE,
    BAND_CONTEXT_EARLY_START,
    BAND_CONTEXT_ARRIVAL,
)
# Issue #1984: the contexts of a band a high-cost period changed (Lower, Off).
TOU_PEAK_BAND_CONTEXTS: frozenset[str] = frozenset({BAND_CONTEXT_TOU_PEAK_LOWER, BAND_CONTEXT_TOU_PEAK_OFF})


@dataclass(frozen=True)
class ComfortBand:
    """The comfort band the thermostat should hold (Issue #249 P3).

    Capability-free: the band expresses *what* we want (floor, ceiling, active edge) with no
    reference to thermostat modes. The actuation primitive :meth:`AutomationEngine._apply_comfort_band`
    reads capabilities and emits the appropriate command shape.

    ``active`` identifies the edge that the day primarily threatens:
    - ``"ceiling"`` — warm/hot day, afternoon; compressor defends the upper bound.
    - ``"floor"`` — cold/cool day, morning; heater defends the lower bound.
    ``active`` is used by single-mode actuation to pick which edge to arm; dual-setpoint devices
    always arm both.
    """

    floor: float
    ceiling: float
    active: str  # "ceiling" | "floor"
    reason: str
    # Issue #1345: which band is in force, as one of ``BAND_CONTEXTS`` ("" for bands built
    # outside select_comfort_band(), e.g. the pre-cool band or the resolver-fault fallback).
    context: str = ""
    # Issue #1983: True when the occupant's lowest (floor) / highest (ceiling) safe temperature moved this edge
    # (``clamp_band_to_safety``); the context label is unchanged.
    floor_at_safety: bool = False
    ceiling_at_safety: bool = False
    # Issue #1943: the night (sleep) range is what this band holds, as it is or moved by the overnight pre-cool, a
    # "Lower" high-cost period, a fire that only pauses cooling or a linked zone waiting for another. False when
    # something else took its place (an early start, an edge held at a safe temperature, the fire hold's Away range).
    # ``context`` alone cannot say it: a Lower period relabels the band. Display only, so two bands with the same
    # edges stay equal.
    night: bool = field(default=False, compare=False)


def clamp_band_to_safety(band: ComfortBand, config: Mapping[str, Any]) -> ComfortBand:
    """``band`` kept inside the lowest / highest safe temperatures the occupant SET (Issue #1983).

    The ONE band step for the safety limits (``setpoint_combinations.clamp_to_safety``), run at the end of
    ``select_comfort_band()`` and again at the single write point ``_apply_comfort_band()`` (after the fireplace band),
    so every band the thermostat is armed with, and every surface that reads one, stays inside them. Unset limits:
    ``band`` itself. Idempotent: an edge already at its limit keeps its flag.
    """
    floor, ceiling = clamp_to_safety(band.floor, band.ceiling, config)
    if floor == band.floor and ceiling == band.ceiling:
        return band
    return replace(
        band,
        floor=floor,
        ceiling=ceiling,
        floor_at_safety=band.floor_at_safety or floor != band.floor,
        ceiling_at_safety=band.ceiling_at_safety or ceiling != band.ceiling,
    )


def _band_num(value_f: float, unit: str) -> str:
    """Render an internal-°F band edge as a whole number in the user's unit (Issue #1048).

    Used for the ``[floor/ceiling]`` band text; Fahrenheit output is identical to the old
    ``f"{value:.0f}"``.
    """
    return f"{display_temp(value_f, unit, 0):.0f}"


def should_defer_to_occupancy_setback(occupancy_mode: str) -> bool:
    """Return True if `occupancy_mode` means comfort/setback logic should defer to
    the away/vacation setback handlers instead of running normally (Issue #460).

    Single source of truth for a gate previously phrased 3 different (but
    logically equivalent) ways across this module's setpoint paths — the same
    "sibling formulation drift" risk as #400/#402/#417/#456/#458. Equivalence
    relies on occupancy_mode always being one of exactly the 4 values in
    const.py (OCCUPANCY_HOME, OCCUPANCY_AWAY, OCCUPANCY_VACATION, OCCUPANCY_GUEST):
    `occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION)` is equivalent to
    `occupancy_mode not in (OCCUPANCY_HOME, OCCUPANCY_GUEST)`, the inverted form
    handle_morning_wakeup() used.
    """
    return occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION)


def awake_comfort_edges(config: dict, *, aggressive_savings: bool, at: datetime | None = None) -> tuple[float, float]:
    """The occupied-and-awake (home/guest) ``(floor, ceiling)`` the thermostat is armed with (Issue #1087).

    ``[comfort_heat, comfort_cool]``, widened on BOTH sides by ``CEILING_ESCALATION_SAVINGS_MARGIN_F``
    when aggressive savings is on. The ONE place the awake edges are derived: ``select_comfort_band()``
    arms them, and the chart's target band (which ramps to and from them) reads them here too, so
    neither can drift from the other.

    ``at`` (Issue #2004, default now): the instant asked about, so a comfort period's temperatures apply for
    exactly its hours (``comfort_periods.comfort_setting``).
    """
    margin = CEILING_ESCALATION_SAVINGS_MARGIN_F if aggressive_savings else 0.0
    comfort_heat = float(comfort_setting(config, "comfort_heat", DEFAULT_COMFORT_HEAT, at=at))
    comfort_cool = float(comfort_setting(config, "comfort_cool", DEFAULT_COMFORT_COOL, at=at))
    return comfort_heat - margin, comfort_cool + margin


def arrival_edges(config: dict, span: ArrivalSpan, at: datetime) -> tuple[float, float]:
    """The occupied ``(floor, ceiling)`` an arrival window keeps at ``at`` (Issue #1981), as the chart draws it: the
    edges ``select_comfort_band`` arms, before the high-cost periods and the safety clamp."""
    when = dt_util.as_local(span.band_time(at))
    if _in_sleep_window(when, config):
        return (
            float(config.get(CONF_SLEEP_HEAT, DEFAULT_SLEEP_HEAT)),
            float(config.get(CONF_SLEEP_COOL, DEFAULT_SLEEP_COOL)),
        )
    return awake_comfort_edges(config, aggressive_savings=bool(config.get("aggressive_savings", False)), at=when)


def tou_peak_off_hold(
    floor_f: float, ceiling_f: float, peak: TouPeak, *, day_mode: str | None, config: dict
) -> SafetyHold | None:
    """The hold a high-cost period set to Off puts on the band ``[floor_f, ceiling_f]`` (Issue #1984, part C; pure).

    Occupant view: during a period set to Off the thermostat is set to heat at the lowest safe temperature on a heating
    day (to cool at the highest on a cooling day), so heating (cooling) stays off unless the house gets that far, and
    the thermostat itself guards it even with Wi-Fi or Home Assistant down. Any occupancy: Away and Vacation are held
    too, but only when the safe temperature is further out than their (widened) edge; otherwise nothing changes.

    ``safety_hold.peak_off_hold`` names the edge (the day's direction only); this returns it only when it moves that
    edge (``held_edges`` never moves an edge inward, so Off never makes the house warmer, or cooler in summer, than it
    would be anyway). None: not an Off period, a day with no heating or cooling direction, or nothing to hold. The
    safe temperatures are ``setpoint_combinations.safety_limits()`` (the occupant's, else the Vacation temperatures).
    """
    if peak.during != DURING_OFF:
        return None
    hold = peak_off_hold(day_mode)
    if hold is None:
        return None
    limits = safety_limits(config)
    if held_edges(floor_f, ceiling_f, hold, (limits.low_f, limits.high_f)) == (float(floor_f), float(ceiling_f)):
        return None
    return hold


def apply_tou_peak(
    band: ComfortBand, peak: TouPeak, *, day_mode: str | None, occupancy_mode: str, config: dict
) -> ComfortBand:
    """``band`` adjusted for a high-cost period's "during the period" choice (Issue #1984, part B; pure).

    Occupant view: a schedule set to Lower heats the house ``peak.lower_by_f`` cooler (cools it that much warmer) for
    the whole high-cost period, never below the lowest safe temperature (above the highest), then the normal range
    returns at the period's end. Normal, Away / Vacation (their band is already widened for the period, Issue #899)
    and a day with no heating or cooling direction (``day_mode`` not heat / cool, as the bank) leave ``band`` as is.

    Monotone: the floor is never raised and the ceiling never lowered against ``band``, so a band already at or past
    the safety limit (or bad settings) makes this a no-op, never a comfort boost. The limit in force is
    ``setpoint_combinations.safety_limits()`` (the occupant's lowest / highest safe temperature, else the Vacation
    temperatures; never the Away ones); ``select_comfort_band()`` then runs the one safety clamp
    (``clamp_band_to_safety``) on the result, as on every band.

    Off (part C): the edge of the day's direction held at the safe temperature (``tou_peak_off_hold``), any occupancy,
    context ``tou_peak_off``. ``select_comfort_band()`` applies Off through its safety-hold branch (so it merges with a
    thermostat set to Off while nobody is home); this branch gives the chart the same numbers.
    """
    if peak.during == DURING_OFF:
        hold = tou_peak_off_hold(band.floor, band.ceiling, peak, day_mode=day_mode, config=config)
        if hold is None:
            return band
        _limits = safety_limits(config)
        floor, ceiling = held_edges(band.floor, band.ceiling, hold, (_limits.low_f, _limits.high_f))
        return replace(
            band,
            floor=floor,
            ceiling=ceiling,
            active=held_active_edge(hold, day_mode, band.active),
            reason=_tou_peak_off_reason(day_mode, floor, ceiling, config),
            context=BAND_CONTEXT_TOU_PEAK_OFF,
        )
    if (
        peak.during != DURING_LOWER
        or day_mode not in ("heat", "cool")
        or occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION)
    ):
        return band
    limits = safety_limits(config)
    lower_by = max(0.0, float(peak.lower_by_f))
    floor, ceiling = band.floor, band.ceiling
    if day_mode == "heat":
        floor = min(band.floor, max(band.floor - lower_by, limits.low_f))
        moved = band.floor - floor
    else:
        ceiling = max(band.ceiling, min(band.ceiling + lower_by, limits.high_f))
        moved = ceiling - band.ceiling
    if moved <= 0:
        return band
    _unit = config.get("temp_unit", "fahrenheit")
    reason = _R(
        "reason_tou_peak_lower",
        mode=day_mode,
        floor=_band_num(floor, _unit),
        ceiling=_band_num(ceiling, _unit),
        by=f"{display_delta(moved, _unit, 1):.1f}",
    )
    return replace(
        band,
        floor=floor,
        ceiling=ceiling,
        active="floor" if day_mode == "heat" else "ceiling",
        reason=reason,
        context=BAND_CONTEXT_TOU_PEAK_LOWER,
    )


def _tou_peak_off_reason(day_mode: str | None, floor: float, ceiling: float, config: dict) -> Any:
    """The band reason of a high-cost period set to Off (Issue #1984, part C)."""
    _unit = config.get("temp_unit", "fahrenheit")
    return _R(
        "reason_tou_peak_off",
        mode=str(day_mode or ""),
        floor=_band_num(floor, _unit),
        ceiling=_band_num(ceiling, _unit),
    )


def select_comfort_band(
    classification: DayClassification,
    config: dict,
    *,
    occupancy_mode: str,
    in_sleep_window: bool,
    aggressive_savings: bool,
    tou_expansion_f: float = 0.0,
    safety_hold: SafetyHold | None = None,
    tou_peak: TouPeak = TOU_PEAK_NONE,
    at: datetime | None = None,
) -> ComfortBand:
    """Compute the comfort band for the current plan — pure, no HA state access.

    ``at`` (Issue #2004, default now): the instant asked about, for the comfort period in force then. An early start
    (``early_start``) moves the band only when ``at`` is given: a band asked about without an instant is a comparison.

    Derives ``[floor, ceiling]`` and the active edge from the classification, occupancy,
    sleep-window state, and savings posture. **No capability mapping** — that is the
    actuation primitive's job.

    Band logic:
    - vacation: deep setback on both edges; active follows day type (Issue #2081).
    - away: standard setback on both edges; active follows day type (Issue #2081).
    - sleep: ``sleep_heat``/``sleep_cool`` band; active follows day type. Overnight pre-cool
      banking (below sleep_cool) is applied separately by ``handle_pre_cool()`` — see
      ``compute_pre_cool_target()`` — not by this function.
    - occupied + awake (home/guest), ANY day type: the "lazy" comfort band
      ``[comfort_heat, comfort_cool]`` — the thermostat pre-heats the morning to comfort_heat and
      cools the afternoon to comfort_cool. Suppression to a setback edge applies ONLY when
      away/asleep. ``active`` marks the day's dominant edge for single-mode devices (floor on a heat
      day, ceiling otherwise).
    ``aggressive_savings`` widens BOTH comfort edges by ``CEILING_ESCALATION_SAVINGS_MARGIN_F``
    (floor down, ceiling up) so the system runs less; setback/sleep bands are unaffected.

    ``tou_expansion_f`` (Issue #899, default ``0.0`` — a no-op for home/guest; the away/vacation
    live-commit site ``_apply_occupancy_away_vacation_decision()`` and, since Issue #1080, the
    read-only ``resolve_active_band()`` readers pass it):
    while a TOU high-cost window is active for an away/vacation occupancy, widens the ONE
    edge matching the day's anticipated HVAC direction — the ceiling on a cooling day, the
    floor on a heating day (``classification.hvac_mode``) — by this many degrees. Half of
    the same split-delta amount also becomes the precool/preheat depth commanded separately
    by ``scheduler.resolve_tou_away_vacation_phase()``/``apply_tou_away_vacation_precondition()``
    during the lead-time window before the TOU period starts; this parameter only ever
    matters for the duration of the TOU window itself. Ignored (no-op) for every other
    occupancy mode — Home/Guest's comfort band and the sleep band are untouched by this
    parameter regardless of its value.

    ``safety_hold`` (Issue #1985, default None -- byte-identical output): the edges held at the zone's safety limits
    (``setpoint_combinations.safety_limits``) instead of a thermostat being turned off. Applied last, after the
    occupancy branch and the TOU widening: a held floor becomes min(floor, lowest safe), a held ceiling
    max(ceiling, highest safe) (``safety_hold.held_edges``: never more heating or cooling than the band it replaces);
    the active edge is the ceiling on a cooling day, else the floor (``held_active_edge``), so the thermostat itself
    guards the lowest safe temperature during an outage; ``context`` is ``safety_hold``. Always an explicit input
    from the caller, never derived here (the fireplace's Away edges call this with someone home).

    ``tou_peak`` (Issue #1984, part B; default none): the high-cost period IN FORCE for the band asked about, with
    its schedule's "during the period" choice. Applied (``apply_tou_peak``) after the #899 widening and before the
    safety clamp; Home / Guest only, awake or asleep. The caller passes it only inside the period
    (``resolve_active_band`` checks ``TouPeak.covers``). Part C: a period set to Off becomes a safety hold of the
    day's edge (``tou_peak_off_hold``, any occupancy, only when it moves the edge), merged with ``safety_hold`` and
    applied by the same branch; a hold that is only the period's is labelled ``tou_peak_off``.

    Arrival window (Issue #1981): Away or Vacation at an instant (``at``) the zone's arrival span covers reads as home,
    with the band of the window's opening until it opens. ``tou_peak`` still counts at the instant itself.
    """
    arrival = (
        arrival_span(config, at) if at is not None and occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION) else None
    )
    if arrival is not None and at is not None:
        at = dt_util.as_local(arrival.band_time(at))
        occupancy_mode, in_sleep_window, tou_expansion_f = OCCUPANCY_HOME, _in_sleep_window(at, config), 0.0
    setback_heat = float(config.get("setback_heat", DEFAULT_SETBACK_HEAT))
    setback_cool = float(config.get("setback_cool", DEFAULT_SETBACK_COOL))
    sleep_heat = float(config.get(CONF_SLEEP_HEAT, DEFAULT_SLEEP_HEAT))
    sleep_cool = float(config.get(CONF_SLEEP_COOL, DEFAULT_SLEEP_COOL))

    # The day's dominant edge for a single-setpoint thermostat, in every occupancy mode (Issue #2081: Away and Vacation
    # were always "ceiling", so a thermostat switched Off in winter came back in cooling with nobody home).
    active = "floor" if classification.hvac_mode == "heat" else "ceiling"
    if occupancy_mode == OCCUPANCY_VACATION:
        floor, ceiling = vacation_edges(config)  # Issue #1347: optional vacation setpoints, else away -/+ 3
        ctx = "vacation"
    elif occupancy_mode == OCCUPANCY_AWAY:
        floor, ceiling, ctx = setback_heat, setback_cool, "away"
    elif in_sleep_window:
        floor, ceiling, ctx = sleep_heat, sleep_cool, "sleep"
    else:
        # Occupied + awake (home/guest): the "lazy" comfort band — hold BOTH edges at comfort so the
        # thermostat pre-heats the morning to comfort_heat and cools the afternoon to comfort_cool.
        # (Suppression to a setback edge happens only away/asleep.)
        floor, ceiling = awake_comfort_edges(config, aggressive_savings=aggressive_savings, at=at)
        ctx = "comfort"

    early = False
    if at is not None and occupancy_mode not in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
        _moved = early_edges(config, at, floor, ceiling)
        if _moved != (floor, ceiling):
            early = True
            active = "floor" if _moved[0] > floor else "ceiling"
            floor, ceiling = _moved

    # Issue #899: TOU away/vacation window expansion — widens only the edge matching the
    # day's anticipated HVAC direction, and only for away/vacation (tou_expansion_f is
    # always 0.0 for every other caller/occupancy mode, so this is a no-op elsewhere).
    if occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION) and tou_expansion_f:
        if classification.hvac_mode == "cool":
            ceiling += tou_expansion_f
        elif classification.hvac_mode == "heat":
            floor -= tou_expansion_f

    # Issue #1345: the band-in-force label the Heat/Cool Threshold sensors expose. Derived here,
    # from the same branch that picked the edges, so the label can never disagree with them.
    if ctx in ("away", "vacation") and tou_expansion_f and classification.hvac_mode in ("cool", "heat"):
        context = BAND_CONTEXT_TOU_EXPANSION
    elif arrival is not None:
        context = BAND_CONTEXT_ARRIVAL
    elif early:
        context = BAND_CONTEXT_EARLY_START
    elif ctx == "comfort" and aggressive_savings:
        context = BAND_CONTEXT_PREFER_SAVINGS
    else:
        context = ctx

    # Issue #1943: the branch taken, not the label (an arrival window relabels a night band, an early start ends it)
    night = ctx == "sleep" and not early
    _unit = config.get("temp_unit", "fahrenheit")
    # Issue #1984 (part C): a high-cost period set to Off holds the day's edge at the safe temperature, through the
    # same hold as a thermostat set to Off while nobody is home (merged with it when both are in force).
    _peak_hold = (
        tou_peak_off_hold(floor, ceiling, tou_peak, day_mode=classification.hvac_mode, config=config)
        if tou_peak.adjusts
        else None
    )
    if _peak_hold is not None:
        safety_hold = _peak_hold.merge(safety_hold)
    if safety_hold is not None and safety_hold.any:
        # Issue #1985: the hold replaces the (widened) edge; the reason names the held band.
        _limits = safety_limits(config)
        floor, ceiling = held_edges(floor, ceiling, safety_hold, (_limits.low_f, _limits.high_f))
        # Issue #1943: a linked zone standing back a little is still on its (moved) night range; one whose own heating
        # (cooling, on a cooling day) is left to another zone is held at the safe temperature instead.
        night = night and not (safety_hold.heat if active == "floor" else safety_hold.cool)
        active = held_active_edge(safety_hold, classification.hvac_mode, active)
        if safety_hold.reasons == (HOLD_PEAK_OFF,):
            # Issue #1984: only the high-cost period holds it
            return clamp_band_to_safety(
                ComfortBand(
                    floor=floor,
                    ceiling=ceiling,
                    active=active,
                    reason=_tou_peak_off_reason(classification.hvac_mode, floor, ceiling, config),
                    context=BAND_CONTEXT_TOU_PEAK_OFF,
                ),
                config,
            )
        _linked_only = safety_hold.reasons == (HOLD_LINKED,)
        return clamp_band_to_safety(
            ComfortBand(
                floor=floor,
                ceiling=ceiling,
                active=active,
                reason=_R(
                    "reason_band_linked_zone" if _linked_only else "reason_band_safety_hold",
                    floor=_band_num(floor, _unit),
                    ceiling=_band_num(ceiling, _unit),
                    active=edge_w(active),
                ),
                context=BAND_CONTEXT_LINKED_ZONE if _linked_only else BAND_CONTEXT_SAFETY_HOLD,
                night=night and _linked_only,
            ),
            config,
        )
    reason = _R(
        "reason_band_select",
        ctx=band_w(ctx),
        floor=_band_num(floor, _unit),
        ceiling=_band_num(ceiling, _unit),
        day_type=day_w(str(classification.day_type)),
        active=edge_w(active),
        aggressive=_yn_flag(aggressive_savings),
        has_tou=_yn_flag(tou_expansion_f),
        tou=f"{display_delta(tou_expansion_f, _unit, 1):.1f}" if tou_expansion_f else "",
    )
    band = ComfortBand(
        floor=floor,
        ceiling=ceiling,
        active=active,
        reason=reason,
        context=context,
        night=night,
    )
    if tou_peak.adjusts:
        # Issue #1984 (part B): a "Lower" high-cost period, after the widening (Away / Vacation are left as widened).
        band = apply_tou_peak(
            band, tou_peak, day_mode=classification.hvac_mode, occupancy_mode=occupancy_mode, config=config
        )
    # Issue #1983: the lowest / highest safe temperatures the occupant set bound every band (a no-op when unset). Last,
    # after the TOU widening, so a widened Away / Vacation edge never passes them; the reason names the band as chosen.
    return clamp_band_to_safety(band, config)


def resolve_active_band(
    classification: DayClassification,
    config: dict,
    *,
    occupancy_mode: str,
    now: datetime,
    tou_expansion_f: float = 0.0,
    stopped_early: bool = False,
    safety_hold: SafetyHold | None = None,
    tou_peak: TouPeak = TOU_PEAK_NONE,
) -> ComfortBand:
    """The comfort band the thermostat is armed with right now (Issue #1080).

    ``safety_hold`` (Issue #1985): the edges held at the safety limits (``AutomationEngine.safety_hold_now``),
    forwarded to ``select_comfort_band``; None for a band without one.

    ``tou_peak`` (Issue #1984, part B): the high-cost period and its "during the period" choice; applied only when it
    covers ``now`` (``TouPeak.covers``), so a reader asking about another instant never gets a period it is outside.

    ``stopped_early`` (Issue #1775, phase 4b): the radiator / underfloor primary has already lowered the heating
    setpoint ahead of bedtime (``AutomationEngine.stop_early_active``), so the sleep band is what is armed.

    The ONE place the per-cycle ``select_comfort_band()`` inputs are assembled -- sleep window,
    aggressive savings, and the TOU away/vacation expansion -- so the engine's restore resolver,
    the status API and the incident payloads all read the same numbers the setpoint-writing
    handlers write. ``tou_expansion_f`` matters only for away/vacation (``select_comfort_band``
    ignores it for home/guest); ``handle_occupancy_away/vacation`` arm the expanded band during a
    TOU window, so every read-only surface must pass it too.
    """
    return select_comfort_band(
        classification,
        config,
        occupancy_mode=occupancy_mode,
        in_sleep_window=stopped_early or _in_sleep_window(now, config),
        aggressive_savings=bool(config.get("aggressive_savings", False)),
        tou_expansion_f=tou_expansion_f,
        safety_hold=safety_hold,
        tou_peak=tou_peak if tou_peak.covers(now) else TOU_PEAK_NONE,
        at=now,
    )


def band_resolver_for(
    classification: DayClassification,
    config: dict,
    stopped_early_until: Callable[[], datetime | None] | None = None,
    hold_at: Callable[[datetime, str], SafetyHold | None] | None = None,
    peak_at: Callable[[datetime], TouPeak] | None = None,
) -> Callable[[datetime, str], ComfortBand]:
    """``(instant, occupancy_mode) -> ComfortBand`` for the operation timeline (Issue #1230 R3a).

    The same ``select_comfort_band()`` call ``resolve_active_band()`` makes, but asked about any instant and
    occupancy, so the timeline reads the engine's own band at every wake/sleep boundary instead of keeping a second
    copy of the band maths. Read-only: it commands nothing.

    ``stopped_early_until`` (Issue #1775, phase 4b): when it returns the bedtime of an early stop that is in force,
    every instant before that bedtime reads the sleep band, so the plan shows the setback the thermostat was told.

    ``hold_at`` (Issue #1985): ``(instant, occupancy_mode) -> SafetyHold | None``
    (``AutomationEngine.planned_safety_hold``), so Away and Vacation spans show the band held at the safety limits.

    ``peak_at`` (Issue #1984, part B): the high-cost period in force at an instant (``scheduler.peak_at`` over the
    schedules that apply), so the plan and the chart show a Lower period's band for exactly its hours.
    """

    def _band(at: datetime, occupancy_mode: str) -> ComfortBand:
        until = stopped_early_until() if stopped_early_until is not None else None
        peak = peak_at(at) if peak_at is not None else TOU_PEAK_NONE
        return select_comfort_band(
            classification,
            config,
            occupancy_mode=occupancy_mode,
            in_sleep_window=(until is not None and at < until) or _in_sleep_window(at, config),
            aggressive_savings=bool(config.get("aggressive_savings", False)),
            safety_hold=hold_at(at, occupancy_mode) if hold_at is not None else None,
            tou_peak=peak if peak.covers(at) else TOU_PEAK_NONE,
            at=at,
        )

    return _band


def fallback_edges_without_classification(now: datetime, config: dict) -> tuple[float | None, float | None]:
    """Display-only (heat, cool) edges before the first classification exists (Issue #1080).

    Right after an HA restart/unit change there is no classification, so ``select_comfort_band()``
    cannot run (and the engine arms nothing -- ``NO_CLASSIFICATION``). The status API and the
    incident resolver still need a number, so they share this sleep/day-only heuristic instead of
    each keeping a private copy. It ignores occupancy and savings on purpose: it is a placeholder,
    not a band anything is armed with.
    """
    if _in_sleep_window(now, config):
        return config.get("sleep_heat", config.get("comfort_heat")), config.get(
            "sleep_cool", config.get("comfort_cool")
        )
    return comfort_setting(config, "comfort_heat", at=now), comfort_setting(config, "comfort_cool", at=now)
