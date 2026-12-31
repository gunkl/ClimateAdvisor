"""Pure decision core for the nat-vent reactivation gate (architecture-reset Step 2).

This is the first proof slice of the functional-core approach: a pure
reimplementation of the exact boolean gate already unified across 5 production
call sites in ``automation.py`` (formerly ``_nat_vent_may_reactivate()``, deleted in
Issue #1142 -- see ``_nat_vent_start_decision()``; plus ``_ceiling_threshold()``,
``_nat_vent_reactivation_floor()`` — consolidated by
Issues #411/#417 after the site-drift bug class documented in project memory).

Scope: this module answers exactly one question — "given current conditions,
should nat-vent (re)activate right now?" — as a pure function of an explicit
``NatVentGateInputs`` value. It does NOT model the surrounding session state
machine (grace periods, reactivation lockout timers, physical fan drift
reconciliation) — those stay in ``automation.py`` for now; expanding the pure
core to cover them is a later step (see the architecture-reset plan's Step 3).

Every field on ``NatVentGateInputs`` corresponds to a value the real
gate's production call chain reads (directly, or via
``self.config``/``dt_util.now()``) — nothing is hidden or implicit. In
particular ``in_sleep_window`` replaces the real code's internal
``dt_util.now()`` read: the caller resolves wall-clock time once, the pure core
never touches it.

The savings margin is imported from ``const.py`` (``CEILING_ESCALATION_SAVINGS_MARGIN_F``), the single
source -- ``const.py`` is a leaf (it imports only ``typing``), so this module stays free of any
engine/coordinator import while no longer carrying its own copy of the number (Issue #1093 review).

Validated (historically) via differential replay against the production method that
Issue #1142 later deleted; the replay tool is gone and the FSM now calls this module directly.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from .const import (
    CEILING_ESCALATION_SAVINGS_MARGIN_F,
    DEFAULT_NAT_VENT_RATE_PER_H,
    DEFAULT_OPEN_WINDOW_RATE_PER_H,
    MIN_VIABLE_NAT_VENT_HOURS,
    NAT_VENT_COOLING_NEED_HIGH_MARGIN_F,
    NAT_VENT_NO_COOLING_DAY_MARGIN_F,
    NAT_VENT_NO_COOLING_DAY_OUTDOOR_BELOW_FLOOR_F,
    NAT_VENT_RECENT_HEAT_MIN_MINUTES,
)
from .humidity_facts import humid_air_verdict

if TYPE_CHECKING:
    from .nat_vent_cycling import NatVentBand

FAN_MODE_DISABLED = "disabled"
FAN_MODE_WHOLE_HOUSE = "whole_house_fan"
FAN_MODE_HVAC = "hvac_fan"
FAN_MODE_BOTH = "both"


@dataclass(frozen=True)
class NatVentGateInputs:
    """Every input the reactivation gate may read — explicit, nothing hidden.

    Field-by-field correspondence to the real code:
      outdoor, indoor          -> the old _nat_vent_may_reactivate(outdoor=, indoor=)
      comfort_heat_raw         -> the caller's raw config comfort_heat (before sleep adjustment)
      sleep_heat               -> config CONF_SLEEP_HEAT, falls back to comfort_heat_raw
      in_sleep_window          -> replaces _in_sleep_window(dt_util.now(), config) — resolved
                                   by the caller, never read from the wall clock in here
      comfort_cool             -> the old _nat_vent_may_reactivate(comfort_cool=) / _ceiling_threshold(comfort_cool)
      nat_vent_delta           -> used to compute threshold = comfort_cool + nat_vent_delta
                                   (every real call site computes this identically)
      hysteresis               -> the old _nat_vent_may_reactivate(hysteresis=) — 0.0 at 2 call sites
                                   (handle_door_window_open, _re_pause_for_open_sensor),
                                   the configured value at the other 3
      fan_mode                 -> _ceiling_threshold()'s archetype branch
      aggressive_savings       -> _ceiling_threshold()'s savings-margin branch
    """

    outdoor: float | None
    indoor: float | None
    comfort_heat_raw: float
    sleep_heat: float
    in_sleep_window: bool
    comfort_cool: float
    nat_vent_delta: float
    hysteresis: float
    fan_mode: str
    aggressive_savings: bool


def resolve_comfort_heat(comfort_heat_raw: float, sleep_heat: float, in_sleep_window: bool) -> float:
    """Pure reimplementation of natural_vent.nat_vent_reactivation_floor() (Issue #417).

    Standalone (not NatVentGateInputs-shaped) so callers that only need the
    comfort-floor resolution — not the full activation gate — can use it
    without constructing a NatVentGateInputs (Issue #535).
    """
    return sleep_heat if in_sleep_window else comfort_heat_raw


def _resolve_comfort_heat(inputs: NatVentGateInputs) -> float:
    return resolve_comfort_heat(inputs.comfort_heat_raw, inputs.sleep_heat, inputs.in_sleep_window)


def resolve_comfort_cool(comfort_cool_raw: float, sleep_cool: float, in_sleep_window: bool) -> float:
    """Cool-side counterpart to :func:`resolve_comfort_heat` (Issue #786).

    Standalone for the same reason: callers that only need the comfort-ceiling resolution
    (e.g. the TOU scheduler's pre-conditioning heat-banking target) can use it without
    constructing a NatVentGateInputs.
    """
    return sleep_cool if in_sleep_window else comfort_cool_raw


def _resolve_ceiling_threshold(inputs: NatVentGateInputs) -> float | None:
    """Pure reimplementation of _ceiling_threshold()."""
    if inputs.fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
        return None
    if inputs.aggressive_savings:
        return inputs.comfort_cool + CEILING_ESCALATION_SAVINGS_MARGIN_F
    return inputs.comfort_cool


def explain_nat_vent_gate(inputs: NatVentGateInputs) -> list[str]:
    """Return why the reactivation gate rejects these inputs (empty list = gate passes).

    The single implementation of the 4-part gate (Issue #1095): ``decide_nat_vent_gate()``
    is defined as ``not explain_nat_vent_gate()``, so a logged rejection reason can never
    drift from the real decision. Reason slugs mirror the exit side's ``NatVentExitReason``
    style (short snake_case). Same boundary semantics as production (strict '<', '<=' on
    the ceiling check).
    """
    if inputs.outdoor is None or inputs.indoor is None:
        return ["temperature_unavailable"]

    comfort_heat = _resolve_comfort_heat(inputs)
    threshold = inputs.comfort_cool + inputs.nat_vent_delta
    ceiling_threshold = _resolve_ceiling_threshold(inputs)

    failures: list[str] = []
    if not inputs.outdoor < inputs.indoor - inputs.hysteresis:
        failures.append("outdoor_not_cooler_than_indoor")
    if not inputs.indoor > comfort_heat:
        failures.append("indoor_at_or_below_comfort_floor")
    if not inputs.outdoor < threshold:
        failures.append("outdoor_above_threshold")
    if ceiling_threshold is not None and not inputs.indoor <= ceiling_threshold:
        failures.append("indoor_above_ceiling")
    return failures


def decide_nat_vent_gate(inputs: NatVentGateInputs) -> bool:
    """Pure 4-part nat-vent gate (Issue #411 Pass 4; replaced the deleted _nat_vent_may_reactivate()).

    Same 4-part gate, same boundary semantics (strict '<', '<=' on the ceiling
    check) as the original production method; no new behavior. Implemented as
    ``not explain_nat_vent_gate()`` (Issue #1095) so there is one definition.
    """
    return not explain_nat_vent_gate(inputs)


# Minimum number of same-day outdoor-temp samples required before trusting
# "today's peak" (Issue #540). Below this, _outdoor_temp_history may be thin
# after a restart that crossed local midnight (see coordinator.py's
# async_restore_state day-boundary gate) — failing closed avoids a false
# "already past peak" read from 0-1 samples.
_MIN_PEAK_SAMPLE_COUNT = 3


@dataclass(frozen=True)
class NatVentSoftStartGateInputs:
    """Inputs for the nat-vent soft-start sub-gate (Issue #540, scoped from #533).

    Distinct from, and does not modify, ``NatVentGateInputs``/``decide_nat_vent_gate()``.
    Soft-start is a separate WHF-purge/comfort entry path that fires only in the gap
    before the full bulk-cooling gate would already apply.

    Field-by-field correspondence to the real code:
      outdoor, indoor          -> same live reads as NatVentGateInputs
      comfort_heat             -> already sleep-resolved by the caller (mirrors
                                   NatVentGateInputs.comfort_heat_raw/sleep_heat resolution)
      comfort_cool             -> raw config comfort_cool
      fan_mode                 -> config CONF_FAN_MODE; soft-start is WHF-only
                                   (whole_house_fan/both) — the attic-purge claim doesn't
                                   apply to HVAC-only fan archetypes
      outdoor_today_peak       -> max of coordinator._outdoor_temp_history for today,
                                   read by the caller via the engine's read-only inputs
                                   facts the coordinator passes in (EngineFacts, #1443)
      outdoor_sample_count     -> len(coordinator._outdoor_temp_history) for today, read
                                   in the same passed-in facts
      peak_decline_margin      -> PEAK_DECLINE_MARGIN_F (const.py), degrees below today's
                                   observed peak required before calling it "declining"
      full_gate_active         -> the caller's own decide_nat_vent_gate(...) result for the
                                   same inputs — soft-start stands down once the full gate
                                   would already apply, so the two gates never compete for
                                   the same activation
    """

    outdoor: float | None
    indoor: float | None
    comfort_heat: float
    comfort_cool: float
    fan_mode: str
    outdoor_today_peak: float | None
    outdoor_sample_count: int
    peak_decline_margin: float
    full_gate_active: bool


def explain_nat_vent_soft_start_gate(inputs: NatVentSoftStartGateInputs) -> list[str]:
    """Return why the soft-start sub-gate rejects these inputs (empty list = passes).

    Single implementation (Issue #1095); ``decide_nat_vent_soft_start_gate()`` is
    ``not explain_nat_vent_soft_start_gate()``. Early-exit preconditions return one reason,
    mirroring the original short-circuit order.
    """
    if inputs.outdoor is None or inputs.indoor is None:
        return ["temperature_unavailable"]
    if inputs.full_gate_active:
        return ["full_gate_already_applies"]
    if inputs.fan_mode not in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
        return ["fan_mode_not_whole_house"]
    if inputs.outdoor_sample_count < _MIN_PEAK_SAMPLE_COUNT or inputs.outdoor_today_peak is None:
        return ["insufficient_peak_samples"]

    past_peak = inputs.outdoor < inputs.outdoor_today_peak - inputs.peak_decline_margin

    failures: list[str] = []
    if not past_peak:
        failures.append("outdoor_not_past_peak")
    if not inputs.indoor > inputs.comfort_heat:
        failures.append("indoor_at_or_below_comfort_floor")
    if not inputs.indoor > inputs.comfort_cool:
        failures.append("indoor_at_or_below_comfort_ceiling")
    if not inputs.outdoor <= inputs.indoor:
        failures.append("outdoor_warmer_than_indoor")
    return failures


def decide_nat_vent_soft_start_gate(inputs: NatVentSoftStartGateInputs) -> bool:
    """Should nat-vent soft-start (purge/comfort sub-mode) activate right now?

    Unlike ``decide_nat_vent_gate()``, this does not require outdoor to be below
    indoor by any margin — only that outdoor has reached parity (``<=``) with
    indoor, and that today's outdoor temperature is confirmed past its peak and
    declining. See Issue #540 (scoped from #533's soft-start hypothesis).
    """
    return not explain_nat_vent_soft_start_gate(inputs)


# ---------------------------------------------------------------------------
# Start-decision rules shared by every site that can START nat-vent (Issue #1142)
# ---------------------------------------------------------------------------

NO_WORKING_FAN = "no_working_fan"
FORECAST_PEAK_ABOVE_THRESHOLD = "forecast_peak_above_threshold"
FLOOR_IMMINENT = "floor_imminent"
HUMID_AIR = "humid_air"  # Issue #1691 (#1507 H1): the outdoor air is too humid to bring in
OUTDOOR_AIR = "outdoor_air"  # Issue #1867: the user's "Outdoor air not suitable" entity is on
NO_COOLING_DAY = "no_cooling_day"  # Issue #1872: no cooling need in the next 24 h and cold outside
RECENT_HEATING = "recent_heating"  # Issue #1872: the house was being heated in the last hours
# Issue #1872: the reasons the heat-side guards give (asked only when there is no cooling need)
HEAT_SIDE_VETO_REASONS = frozenset({NO_COOLING_DAY, RECENT_HEATING, FLOOR_IMMINENT})


def fan_available_for_nat_vent(fan_mode: str) -> bool:
    """Whether Climate Advisor has a fan to run for nat-vent at all (Issue #1140).

    Owner decision (#1142 D1): with no working fan an open window is just an open window --
    HVAC is paused like any other (household rule 3). A disabled ``fan_mode`` owns no fan, so
    nat-vent may not start. (A configured fan that refuses the command at run time is the
    ``SUPPRESSED`` result, handled by the caller.)
    """
    return fan_mode != FAN_MODE_DISABLED


VENT_RATE_SOURCE_FAN = "k_vent_fan"
VENT_RATE_SOURCE_WINDOW = "k_vent_window"
VENT_RATE_SOURCE_DEFAULT = "default"
VENT_MODE_FAN = "fan"
VENT_MODE_WINDOW = "window"

# Issue #1872: the one table of venting-rate lookups. Per mode: the learned rates to try, in order, and the default
# when none is learned (both deliberately slow: a slow rate predicts a longer time to the floor, so an unlearned
# zone is vetoed or warned less, never more).
_VENT_RATE_TABLE: dict[str, tuple[tuple[tuple[str, str], ...], float]] = {
    VENT_MODE_FAN: (
        (("k_vent_fan", VENT_RATE_SOURCE_FAN), ("k_vent_window", VENT_RATE_SOURCE_WINDOW)),
        DEFAULT_NAT_VENT_RATE_PER_H,
    ),
    VENT_MODE_WINDOW: ((("k_vent_window", VENT_RATE_SOURCE_WINDOW),), DEFAULT_OPEN_WINDOW_RATE_PER_H),
}


@dataclass(frozen=True)
class VentRate:
    """The venting rate a time-to-floor estimate uses: ``per_h`` > 0 (1/h, Newton cooling toward outdoor) and where it
    came from (``VENT_RATE_SOURCE_*``), so a log line or Activity row can say whether it was learned."""

    per_h: float
    source: str


def learned_vent_rate(model: Mapping[str, Any] | None, key: str) -> float | None:
    """A learned venting rate as stored (negative, 1/h), or None when it is not learned (Issue #1872).

    The one validity rule for ``k_vent_fan`` / ``k_vent_window``: a negative number that is not a bool. Missing,
    None, zero, positive or a bool reads as not learned."""
    value = model.get(key) if model else None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value < 0:
        return float(value)
    return None


def resolve_vent_rate(model: Mapping[str, Any] | None, mode: str = VENT_MODE_FAN) -> VentRate:
    """The one venting-rate lookup for nat-vent physics (Issue #1872).

    ``mode="fan"`` (the whole-house fan or blower running): the learned fan rate, else the learned windows-only rate,
    else ``DEFAULT_NAT_VENT_RATE_PER_H``. ``mode="window"`` (windows open, no fan): the learned windows-only rate, else
    ``DEFAULT_OPEN_WINDOW_RATE_PER_H``. Read at any confidence grade: a learned rate, even a young one, describes this
    house better than the default.
    """
    keys, default = _VENT_RATE_TABLE[mode]
    for key, source in keys:
        learned = learned_vent_rate(model, key)
        if learned is not None:
            return VentRate(per_h=-learned, source=source)
    return VentRate(per_h=default, source=VENT_RATE_SOURCE_DEFAULT)


def hours_to_threshold(*, indoor: float, outdoor: float, threshold: float, rate_per_h: float) -> float:
    """Hours for indoor to fall to ``threshold`` while venting toward ``outdoor`` (Issue #1872; the one copy of the
    time-to-floor arithmetic the start gate's physics check reads).

    Newton cooling, ``T(t) = outdoor + (indoor - outdoor) * exp(-rate * t)``, solved for ``T = threshold``.
    ``0.0`` when indoor is already at or below the threshold; ``math.inf`` when it never gets there (outdoor at or
    above the threshold, so venting cannot pull the house that low) or the rate is not positive.
    """
    if indoor <= threshold:
        return 0.0
    if outdoor >= threshold or rate_per_h <= 0:
        return math.inf
    return math.log((indoor - outdoor) / (threshold - outdoor)) / rate_per_h


@dataclass(frozen=True)
class NatVentStartVetoInputs:
    """Inputs for the start guards (Issue #1138, moved out of ``handle_door_window_open()``'s inline code so every
    start site shares one definition).

      comfort_heat       -> the band's cycle-off point in force (the start floor; ``NatVentBand.off``)
      forecast_peak_2h   -> highest hourly-forecast temperature in the next 2 hours (None = no
                            forecast data; the caller resolves the clock and the parsing)

    Issue #1872, the heat-side guards (``heat_side_guards`` True at every live start site; False = not asked, the
    default for a caller that builds these inputs by hand). Each abstains on missing data:
      band                 -> the ``NatVentBand`` in force (mid-band for the cooling need, the comfort floor, the hard
                            exit for physics)
      forecast_high_24h    -> the highest hourly-forecast temperature over the next 24 h (any coverage: may permit)
      forecast_24h_full    -> that forecast covers at least ``FORECAST_BLOCK_MIN_COVERAGE_H`` (only then may it block)
      day_high_max         -> the day classification's high, a permit-only fallback (None when the forecast is full)
      heating_minutes_recent -> minutes of hvac_action heating in the last ``NAT_VENT_RECENT_HEAT_WINDOW_H`` (None =
                            unknown)
      occupant_heat_recent -> the occupant's own heat change is in force or was made in that window
      vent_rate_per_h / vent_rate_source -> ``resolve_vent_rate()`` (None = physics not asked)

    Issue #1691 (#1507 H1), the humid-air guard: the decision's dew points and the humid latches from the facts
    (``EngineFacts``), and the configured ceiling (``humidity_facts.humid_air_ceiling_from_config``). The defaults
    (no dew point, ceiling None = guard not asked) are today's behaviour: the "Next Automation" prediction profile
    leaves them so (future hours have no humidity).
    """

    outdoor: float | None
    indoor: float | None
    comfort_heat: float
    comfort_cool: float
    nat_vent_delta: float
    forecast_peak_2h: float | None
    indoor_dew_point_f: float | None = None
    outdoor_dew_point_f: float | None = None
    humid_latches: frozenset[str] = frozenset()
    humid_ceiling_f: float | None = None
    # Issue #1867: the zone's "Outdoor air not suitable" entity reads on (False = unset, off or unreadable).
    outdoor_air_blocked: bool = False
    heat_side_guards: bool = False
    # The cool edge the cooling need and the no-cooling-day guard compare against (None = ``comfort_cool``); the
    # armed setback ceiling while away / on vacation (review C N4). Guard 1 keeps ``comfort_cool``.
    heat_guard_cool: float | None = None
    band: NatVentBand | None = None
    forecast_high_24h: float | None = None
    forecast_24h_full: bool = False
    day_high_max: float | None = None
    heating_minutes_recent: float | None = None
    occupant_heat_recent: bool = False
    vent_rate_per_h: float | None = None
    vent_rate_source: str | None = None


@dataclass(frozen=True)
class NatVentStartVeto:
    """Why a start was vetoed, with the numbers the Activity Report events carry."""

    reason: str
    forecast_peak: float | None = None
    threshold: float | None = None
    time_to_floor_hr: float | None = None
    indoor: float | None = None
    comfort_heat: float | None = None
    # Issue #1691: the humid-air guard's numbers (HUMID_AIR only)
    humid_reason: str | None = None  # humidity_facts.HUMID_AIR_REASON_CEILING / _WETTER
    indoor_dew_point_f: float | None = None
    outdoor_dew_point_f: float | None = None
    humid_ceiling_f: float | None = None
    # Issue #1872: the heat-side guards' numbers
    outdoor: float | None = None
    floor: float | None = None  # the floor the guard compared against
    forecast_high_24h: float | None = None
    heating_minutes: float | None = None
    occupant_heat: bool = False
    vent_rate_per_h: float | None = None
    vent_rate_source: str | None = None


def nat_vent_cooling_need(
    *,
    indoor: float | None,
    band: NatVentBand | None,
    comfort_cool: float,
    forecast_high_24h: float | None,
    day_high_max: float | None,
    high_margin_f: float = NAT_VENT_COOLING_NEED_HIGH_MARGIN_F,
) -> bool:
    """Whether there is a positive reason to vent (Issue #1872; the ONE cooling-need predicate, shared by the start
    gate and the bedtime window advice).

    Indoor above the band's middle (``band.mid``), or a forecast high at or above ``comfort_cool + high_margin_f``:
    the hourly 24 h high, or the day classification's high (``day_high_max``, which the facts carry only when the
    hourly forecast does not cover the next 24 h). Unknown inputs are no reason.
    """
    if indoor is not None and band is not None and indoor > band.mid:
        return True
    highs = [h for h in (forecast_high_24h, day_high_max) if h is not None]
    return bool(highs) and max(highs) >= comfort_cool + high_margin_f


def _heat_guard_cool(inputs: NatVentStartVetoInputs) -> float:
    return inputs.heat_guard_cool if inputs.heat_guard_cool is not None else inputs.comfort_cool


def _cooling_need(inputs: NatVentStartVetoInputs) -> bool:
    return nat_vent_cooling_need(
        indoor=inputs.indoor,
        band=inputs.band,
        comfort_cool=_heat_guard_cool(inputs),
        forecast_high_24h=inputs.forecast_high_24h,
        day_high_max=inputs.day_high_max,
    )


def _heat_veto(
    reason: str,
    inputs: NatVentStartVetoInputs,
    floor: float,
    *,
    threshold: float | None = None,
    time_to_floor_hr: float | None = None,
    comfort_heat: float | None = None,
    vent_rate: bool = False,
) -> NatVentStartVeto:
    """One heat-side refusal with the numbers its log line and Activity row carry (Issue #1872)."""
    return NatVentStartVeto(
        reason,
        threshold=threshold,
        time_to_floor_hr=time_to_floor_hr,
        indoor=inputs.indoor,
        comfort_heat=comfort_heat,
        outdoor=inputs.outdoor,
        floor=floor,
        forecast_high_24h=inputs.forecast_high_24h,
        heating_minutes=inputs.heating_minutes_recent,
        occupant_heat=inputs.occupant_heat_recent,
        vent_rate_per_h=inputs.vent_rate_per_h if vent_rate else None,
        vent_rate_source=inputs.vent_rate_source if vent_rate else None,
    )


def _heat_side_veto(inputs: NatVentStartVetoInputs) -> NatVentStartVeto | None:
    """The heat-side guards (Issue #1872), asked only when there is no cooling need. First refusal wins."""
    indoor, outdoor = inputs.indoor, inputs.outdoor
    floor = inputs.band.comfort_floor if inputs.band is not None else inputs.comfort_heat
    # A forecast may block only when it covers the next ~24 h (a short or expiring one misses tomorrow's heat).
    blocking_high = inputs.forecast_high_24h if inputs.forecast_24h_full else None
    # 1. No cooling today or tomorrow, and cold outside: venting only removes heat. Abstains without a full forecast.
    if (
        blocking_high is not None
        and outdoor is not None
        and blocking_high < _heat_guard_cool(inputs) - NAT_VENT_NO_COOLING_DAY_MARGIN_F
        and outdoor < floor - NAT_VENT_NO_COOLING_DAY_OUTDOOR_BELOW_FLOOR_F
    ):
        return _heat_veto(NO_COOLING_DAY, inputs, floor, threshold=_heat_guard_cool(inputs))
    # 2. The house was being heated (hvac_action only), or the occupant asked for heat and it ran. Abstains unknown.
    minutes = inputs.heating_minutes_recent
    if (
        minutes is not None
        and outdoor is not None
        and outdoor < floor
        and (minutes >= NAT_VENT_RECENT_HEAT_MIN_MINUTES or (inputs.occupant_heat_recent and minutes > 0))
    ):
        return _heat_veto(RECENT_HEATING, inputs, floor)
    # 3. Physics. Fix B: indoor already at or below the cycle-off point (a session would stop the fan at once; no
    # rate needed). Else the fan would take the house to the session's hard exit within MIN_VIABLE_NAT_VENT_HOURS;
    # abstains without a full forecast (it cannot tell a pre-cool from a harmful start without one) or no rate.
    if indoor is not None and indoor <= inputs.comfort_heat:
        return _heat_veto(
            FLOOR_IMMINENT, inputs, inputs.comfort_heat, time_to_floor_hr=0.0, comfort_heat=inputs.comfort_heat
        )
    if blocking_high is not None and inputs.vent_rate_per_h is not None and indoor is not None and outdoor is not None:
        # The session would end within the hour: time to its hard exit (comfort_heat by day, sleep_heat - h at night).
        exit_floor = inputs.band.hard_exit if inputs.band is not None else floor
        hours = hours_to_threshold(
            indoor=indoor, outdoor=outdoor, threshold=exit_floor, rate_per_h=inputs.vent_rate_per_h
        )
        if hours < MIN_VIABLE_NAT_VENT_HOURS:
            return _heat_veto(
                FLOOR_IMMINENT, inputs, exit_floor, time_to_floor_hr=hours, comfort_heat=exit_floor, vent_rate=True
            )
    return None


def decide_nat_vent_start_veto(inputs: NatVentStartVetoInputs) -> NatVentStartVeto | None:
    """Pure start guards (the former inline Phase 2 guards, extended by Issue #1872).

    Guard 1: a hourly-forecast peak within 2 h above ``comfort_cool + nat_vent_delta`` means the
    window of useful outdoor air is about to close. Guard 2 (Issue #1872, replacing the former
    medium/high-confidence ``k_passive`` floor estimate): when there is no cooling need
    (``nat_vent_cooling_need``), the heat-side guards in order -- no cooling day, recent heating, and
    physics (indoor at or below the cycle-off point, or the fan reaching the comfort floor within
    ``MIN_VIABLE_NAT_VENT_HOURS`` at the resolved venting rate).
    Guard 3 (Issue #1691, #1507 H1): the outdoor air is too humid
    (``humidity_facts.humid_air_verdict``: dew point at or above the ceiling, or humid and at least 2 °F wetter than
    the house), so a session would pull moisture in. Earlier guards win when several hold. None = no veto.
    Guard 0 (Issue #1867), ahead of the others: the user's "Outdoor air not suitable" entity is on, so no session
    brings outdoor air in.
    """
    if inputs.outdoor_air_blocked:
        return NatVentStartVeto(OUTDOOR_AIR)
    threshold = inputs.comfort_cool + inputs.nat_vent_delta
    if inputs.forecast_peak_2h is not None and inputs.forecast_peak_2h > threshold:
        return NatVentStartVeto(
            FORECAST_PEAK_ABOVE_THRESHOLD, forecast_peak=inputs.forecast_peak_2h, threshold=threshold
        )
    if inputs.heat_side_guards and not _cooling_need(inputs):
        heat_veto = _heat_side_veto(inputs)
        if heat_veto is not None:
            return heat_veto
    if inputs.humid_ceiling_f is not None:
        humid = humid_air_verdict(
            inputs.indoor_dew_point_f,
            inputs.outdoor_dew_point_f,
            ceiling_f=inputs.humid_ceiling_f,
            latched=inputs.humid_latches,
        )
        if humid.blocks:
            return NatVentStartVeto(
                HUMID_AIR,
                humid_reason=humid.reason,
                indoor_dew_point_f=humid.indoor_dp_f,
                outdoor_dew_point_f=humid.outdoor_dp_f,
                humid_ceiling_f=humid.ceiling_f,
            )
    return None
