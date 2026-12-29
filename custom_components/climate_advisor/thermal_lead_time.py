"""Shared lead-time-from-thermal-rate calculation (Issue #786).

Consolidates a formula that was independently duplicated three times before this module
existed: ``automation.py``'s adaptive pre-heat lead time (``_schedule_pre_condition()``),
``ode_ceiling_guard.py``'s ODE ceiling-guard escalation lead time, and ``briefing.py``'s
warm-day pre-cool lead time (``nat_vent_plan.compute_nat_vent_plan()``, moved from
``briefing.py``'s ``_derive_warm_day_events()`` in Issue #817). Each independently computed
``delta_t / rate * 60 * safety_multiplier``, clamped to its own ``[min, max]``, falling back
to its own fixed constant when the learned rate is unavailable or non-positive — same shape,
three separate implementations and three separate constant sets (one of which,
``briefing.py``'s ``_CEILING_PRECOOL_FALLBACK_MIN``, was a locally-redefined copy of
``const.py``'s ``CEILING_PRECOOL_FALLBACK_MIN`` diverging only by name).

This module is the one source of truth for the formula's *shape*. Callers keep their own
constants — min/max/safety/fallback genuinely differ per use (heat vs. cool, different
confidence gating) — and pass them in; nothing here is a policy decision.

Issue #1517: the leak-aware lead. The plain formula treats the equipment as working against
nothing; the house is in fact drifting toward the outdoor temperature (``k_passive``, per hour,
negative) the whole time it runs, so a recovery takes longer than ``delta / rate`` (heating a cold
night) or, with a mild outdoor, shorter. When the caller supplies the start temperature, the
target, the outdoor temperature at the event and a closed-house ``k_passive``, the first-order
model ``T(t) = Ts + (T0 - Ts) * exp(k * t)`` with ``Ts = T_out - q / k`` is solved for the time to
reach the target (a target the equipment can never reach returns the ceiling). Without those
inputs the result is exactly the plain formula, so every caller keeps its old behavior until it
passes them.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

from . import real_sun

# Issue #1517: safety factor used INSTEAD of the caller's multiplier when the leak term is used. The leak model
# already covers what the fixed 1.3 was guarding against, so a smaller margin suffices.
_LOGGER = logging.getLogger(__name__)

LEAK_SAFETY_MULTIPLIER = 1.15
# A target that cannot be reached within the cap is logged once per (label, mode, target) in this window, so the
# 5-minute checks and the chart walk do not repeat it (owner decision 2026-11-11: keep the 240-minute cap, warn).
OUT_OF_REACH_WARN_INTERVAL_S = 6 * 3600.0
_out_of_reach_warned: dict[tuple[str, bool, float], float] = {}
# Issue #1517: with an uncertainty (sd) on the rate, plan on |q| - this many sd (a slower rate = an earlier start).
CAUTIOUS_RATE_SD_FRACTION = 0.5
# Issue #1517: the leak term and the house-model stepper are only trusted on a model graded at least this ("medium" is
# v4's "ok"): the same confidence_k_passive gate the away/vacation depth uses. Below it, today's plain formula applies.
LEAD_MODEL_CONFIDENCES = ("medium", "high")
# Never plan on less than this share of the learned rate, however large the stated uncertainty.
_MIN_RATE_SHARE = 0.25


def leak_aware_minutes(
    start_temp: float,
    target_temp: float,
    rate: float,
    k_passive: float,
    outdoor_temp: float,
    *,
    cooling: bool = False,
    rate_sd: float | None = None,
) -> float | None:
    """Minutes (before safety/clamps) for the equipment to move the house ``start_temp`` -> ``target_temp``
    while it leaks toward ``outdoor_temp``; ``None`` when the target is never reached.

    ``rate`` is the equipment's magnitude (degF/hr, sign ignored), ``k_passive`` the closed-house rate per hour
    (negative). Model ``dT/dt = k (T - T_out) + q`` (``q`` > 0 heating, < 0 cooling), solved in closed form:
    ``T(t) = Ts + (T0 - Ts) e^{k t}``, ``Ts = T_out - q / k``. A move already done returns 0.0.
    """
    move = (start_temp - target_temp) if cooling else (target_temp - start_temp)
    if move <= 0:
        return 0.0
    q = abs(rate)
    if rate_sd is not None and rate_sd > 0:
        q = max(q - CAUTIOUS_RATE_SD_FRACTION * rate_sd, _MIN_RATE_SHARE * q)
    if cooling:
        q = -q
    steady = outdoor_temp - q / k_passive  # the temperature the house settles at with the equipment running
    start_gap = start_temp - steady
    target_gap = target_temp - steady
    if start_gap == 0 or target_gap / start_gap <= 0:
        return None  # steady state is on the wrong side of the target: never gets there
    ratio = target_gap / start_gap
    if ratio >= 1:
        return None  # leak pulls away from the target faster than the equipment closes it
    return math.log(ratio) / k_passive * 60.0


# Issue #1517: the house-model lead steps in the same 15-minute grid the operation timeline simulates with.
STEPPER_STEP_MINUTES = 15
# Bisection steps for the duty of the last (partial) step of an emitter run: 2^-10 of a step is under a second.
_EMITTER_BISECT_ITERATIONS = 10
# How many times the "start time depends on the lead, the lead on the start time" loop is repeated.
_STEPPER_START_PASSES = 3
_STEPPER_FIRST_GUESS_MIN = 120.0


def _step_hour(local: datetime) -> float:
    """The home's clock hour of a step's end, with the real sun when the location is known (Issue #2134)."""
    return real_sun.with_sun(local.hour + local.minute / 60.0, local)


def stepper_lead_minutes(
    stepper: Any,
    *,
    start_temp: float,
    target_temp: float,
    cooling: bool,
    outdoor_at: Callable[[datetime], float | None],
    start_ts: datetime,
    min_minutes: float = 30.0,
    max_minutes: float = 240.0,
    safety_multiplier: float = LEAK_SAFETY_MULTIPLIER,
) -> float | None:
    """Minutes for the equipment, fully on, to move the house ``start_temp`` -> ``target_temp``, stepping the
    primary prediction engine's own house model (a ``prediction_engines.HouseStepper``); ``None`` when it cannot be
    computed (the caller then uses the leak-aware / plain formula).

    Occupant view: the pre-heat / pre-cool / bank starts early enough for a house with thermal mass and a sunny
    afternoon, which a single-rate formula underestimates (a heavy house keeps drawing the heat or cool back out of
    its walls after the air has reached the target).

    The house starts settled at ``start_temp`` (mass equal to the room). Every 15-minute step is the model's
    equipment-off step (outdoor temperature from ``outdoor_at(step end)``, the local hour of the step end, so the sun
    term is right) plus one step of full-duty ``heat_gain`` / ``cool_gain`` (the step is linear in duty), exactly as
    the operation timeline simulates it. The last step is interpolated. The result is times ``safety_multiplier``
    (the leak path's 1.15) clamped to ``[min_minutes, max_minutes]``; a target not reached within ``max_minutes``
    returns ``max_minutes``. ``start_ts`` should carry the home's local time zone (the hour of day comes from it).
    A heating lead on a radiator / underfloor primary (the stepper carries ``step_heat`` and ``coast``, Issue #1775
    phase 4a) steps the emitter state too: see ``_emitter_lead_minutes``. Never raises.
    """
    try:
        gain = float(stepper.cool_gain if cooling else stepper.heat_gain)
        if not gain > 0:
            return None  # the model has no equipment gain for this direction: nothing to step
        move = (start_temp - target_temp) if cooling else (target_temp - start_temp)
        if move <= 0:
            return min_minutes
        if (
            not cooling
            and getattr(stepper, "step_heat", None) is not None
            and getattr(stepper, "coast", None) is not None
        ):
            return _emitter_lead_minutes(
                stepper, start_temp, target_temp, outdoor_at, start_ts, min_minutes, max_minutes, safety_multiplier
            )
        dt_h = STEPPER_STEP_MINUTES / 60.0
        signed = -gain * dt_h if cooling else gain * dt_h
        t = float(start_temp)
        mass = t
        ts = start_ts
        out: float | None = None
        steps = int(math.ceil(max_minutes / STEPPER_STEP_MINUTES))
        for i in range(steps):
            ts = ts + timedelta(minutes=STEPPER_STEP_MINUTES)
            here = outdoor_at(ts)
            out = float(here) if here is not None else out
            if out is None:
                return None
            local = dt_util.as_local(ts)  # the sun term follows the home's clock, not the forecast's UTC
            hour = _step_hour(local)
            free, mass = stepper.step(t, mass, out, 0.0, 0.0, hour)
            nxt = free + signed
            if (nxt <= target_temp) if cooling else (nxt >= target_temp):
                frac = (target_temp - t) / (nxt - t) if nxt != t else 1.0
                raw = (i + max(0.0, min(1.0, frac))) * STEPPER_STEP_MINUTES
                return max(min_minutes, min(max_minutes, raw * safety_multiplier))
            t = nxt
        return max_minutes
    except Exception:  # noqa: BLE001 - a broken model must never break the decision: the caller falls back
        return None


def emitter_hold_state(
    stepper: Any,
    start_temp: float,
    outdoor_at: Callable[[datetime], float | None],
    start_ts: datetime,
) -> float | None:
    """The emitter state a lead starts from (F/h): what it takes to HOLD the room at ``start_temp`` there and then.

    Every real caller starts from a house the thermostat is holding at a heating setpoint, so the radiators are warm,
    not cold. The hold value is the heat that cancels the room's drift at ``start_temp`` (the equipment-off step with
    the mass settled at the room), clamped to ``[stepper.e_start, heat_gain]`` (``e_start`` is the cold floor, 0.0): a
    house the model says needs no heat to hold (warm outdoors, strong sun) starts cold. ``None`` without an outdoor."""
    here = outdoor_at(start_ts + timedelta(minutes=STEPPER_STEP_MINUTES))
    if here is None:
        return None
    local = dt_util.as_local(start_ts + timedelta(minutes=STEPPER_STEP_MINUTES))
    t = float(start_temp)
    free = stepper.step(t, t, float(here), 0.0, 0.0, _step_hour(local))[0]
    need = (t - free) / (STEPPER_STEP_MINUTES / 60.0)
    floor = float(stepper.e_start or 0.0)
    return float(max(floor, min(float(stepper.heat_gain), need)))


def emitter_reach_minutes(
    stepper: Any,
    start_temp: float,
    target_temp: float,
    outdoor_at: Callable[[datetime], float | None],
    start_ts: datetime,
    max_minutes: float,
) -> float | None:
    """Minutes for the room to reach ``target_temp`` with the heating LEFT ON, from the same warm emitter start as
    ``emitter_run_and_coast_minutes`` (the last step interpolated). ``inf`` when not reached within ``max_minutes``;
    ``None`` without an outdoor temperature. The lead never exceeds this: the bank holds its setpoint until the room
    reaches the target, so stopping early is not something a lead can count on."""
    e = emitter_hold_state(stepper, start_temp, outdoor_at, start_ts)
    if e is None:
        return None
    t = float(start_temp)
    mass = t
    ts = start_ts
    out: float | None = None
    for i in range(int(math.ceil(max_minutes / STEPPER_STEP_MINUTES))):
        ts = ts + timedelta(minutes=STEPPER_STEP_MINUTES)
        here = outdoor_at(ts)
        out = float(here) if here is not None else out
        assert out is not None  # narrowing: the first step reads the outdoor that emitter_hold_state already read
        local = dt_util.as_local(ts)
        t1, mass, e = stepper.step_heat(t, mass, e, 1.0, out, 0.0, 0.0, _step_hour(local))
        if t1 >= target_temp:
            frac = (target_temp - t) / (t1 - t) if t1 != t else 1.0
            return (i + max(0.0, min(1.0, frac))) * STEPPER_STEP_MINUTES
        t = t1
    return math.inf


def emitter_run_and_coast_minutes(
    stepper: Any,
    start_temp: float,
    target_temp: float,
    outdoor_at: Callable[[datetime], float | None],
    start_ts: datetime,
    max_minutes: float,
) -> tuple[float, float] | None:
    """``(run, coast)`` minutes of a heating run on a radiator / underfloor primary (Issue #1775, phase 4a): the
    heating runs ``run`` minutes from the emitter state that holds the room at ``start_temp``
    (``emitter_hold_state``), stops, and the room then keeps rising ``coast`` minutes to a peak that reaches
    ``target_temp``. The house starts settled at ``start_temp``.

    The emitter state is stepped, so the first part of the run is the warm-up lag; "reached" is the room's PEAK after
    the stop (``stepper.coast``). The last step is a partial run: its duty is found so the peak lands on the target.
    Any rise after the stop counts as coast, including a free rise from sun or a warm outdoor, which is why the lead
    is capped by ``emitter_reach_minutes``. ``(inf, 0.0)`` when the target is not reached within ``max_minutes`` of
    run; ``None`` when there is no outdoor temperature to step with."""
    step_heat = stepper.step_heat
    coast = stepper.coast
    t = float(start_temp)
    mass = t
    e0 = emitter_hold_state(stepper, start_temp, outdoor_at, start_ts)
    if e0 is None:
        return None
    e = e0
    ts = start_ts
    out: float | None = None
    for i in range(int(math.ceil(max_minutes / STEPPER_STEP_MINUTES))):
        ts = ts + timedelta(minutes=STEPPER_STEP_MINUTES)
        here = outdoor_at(ts)
        out = float(here) if here is not None else out
        assert out is not None  # narrowing: the first step reads the outdoor that emitter_hold_state already read
        local = dt_util.as_local(ts)  # the sun term follows the home's clock, not the forecast's UTC
        hour = _step_hour(local)
        t1, m1, e1 = step_heat(t, mass, e, 1.0, out, 0.0, 0.0, hour)
        if coast(t1, m1, e1, out, 0.0, 0.0, hour)[1] >= target_temp:
            # bisect the duty of this step so the peak after the stop lands on the target (the peak rises with duty)
            lo, hi = 0.0, 1.0
            for _ in range(_EMITTER_BISECT_ITERATIONS):
                mid = 0.5 * (lo + hi)
                tm, mm, em = step_heat(t, mass, e, mid, out, 0.0, 0.0, hour)
                if coast(tm, mm, em, out, 0.0, 0.0, hour)[1] >= target_temp:
                    hi = mid
                else:
                    lo = mid
            th, mh, eh = step_heat(t, mass, e, hi, out, 0.0, 0.0, hour)
            return (i + hi) * STEPPER_STEP_MINUTES, coast(th, mh, eh, out, 0.0, 0.0, hour)[0]
        t, mass, e = t1, m1, e1
    return math.inf, 0.0


def _emitter_lead_minutes(
    stepper: Any,
    start_temp: float,
    target_temp: float,
    outdoor_at: Callable[[datetime], float | None],
    start_ts: datetime,
    min_minutes: float,
    max_minutes: float,
    safety_multiplier: float,
) -> float | None:
    """The time-of-use pre-heat lead for a radiator / underfloor primary (Issue #1775, phase 4a):
    ``stepper_lead_minutes`` with the emitter state stepped, from the warm emitter that holds the room.

    The lead is the run plus the minutes the room then keeps rising to the target (``emitter_run_and_coast_minutes``),
    so it starts earlier than the instant-heat lead (the warm-up lag). It never exceeds the time the room takes to
    reach the target with the heating left on (``emitter_reach_minutes``): the bank holds its setpoint until the room
    is there and nothing stops the heating early. Same safety margin and clamps as the instant lead; a target not
    reached returns ``max_minutes``."""
    got = emitter_run_and_coast_minutes(stepper, start_temp, target_temp, outdoor_at, start_ts, max_minutes)
    reach = emitter_reach_minutes(stepper, start_temp, target_temp, outdoor_at, start_ts, max_minutes)
    if got is None or reach is None:
        return None
    run, coast_min = got
    return max(min_minutes, min(max_minutes, min(run + coast_min, reach) * safety_multiplier))


# The longest a stop may precede a scheduled setpoint drop (Issue #1775, phase 4b): a floor that keeps the room rising
# longer than this is still stopped no earlier than this before the drop.
STOP_EARLY_MAX_MINUTES = 90.0


def emitter_stop_early_minutes(
    stepper: Any,
    *,
    indoor: float,
    comfort_floor: float,
    tolerance_f: float,
    outdoor_at: Callable[[datetime], float | None],
    now: datetime,
    minutes_to_drop: float,
    max_early: float = STOP_EARLY_MAX_MINUTES,
    fraction: float = 1.0,
) -> float:
    """How many minutes before a scheduled heating-setpoint drop a radiator / underfloor primary may stop heating
    (Issue #1775, phase 4b); ``0.0`` when it should not stop early.

    Occupant view: radiators and a floor keep the room warm for a while after the boiler stops, so lowering the
    setpoint that many minutes before bedtime saves that heat and the room is still as warm at bedtime as it would
    have been. The answer is the coast: the minutes (whole 15-minute steps) the room keeps rising after the heating
    stops at the end of an on-phase of the hold, times ``fraction`` (Issue #1956: 0.75 by default, the simulations'
    best share of the coast), at most ``max_early``.

    The on-phase is modelled, not read: the house holds ``comfort_floor`` with the emitter giving, on average, what the
    house loses (the heat one equipment-off step takes off the room); a thermostat cycle then runs the heating from
    ``tolerance_f`` under the floor back up to it, which charges the emitter above that average, and the coast is
    what that charge carries the room on after the stop (``stepper.coast``).

    Never when it would cost comfort: ``0.0`` when the room is already more than ``tolerance_f`` under
    ``comfort_floor``, or when, with the emitter only at its average (the worst case, no charge), stepping the stop
    forward to the drop (``minutes_to_drop``, outdoor from ``outdoor_at``) the room falls more than ``tolerance_f``
    under the floor before it; a fall part way shortens the stop to the steps before it. A stepper without the emitter
    fields (v4, v3, forced air) returns ``0.0``. Never raises."""
    try:
        step_heat = getattr(stepper, "step_heat", None)
        coast = getattr(stepper, "coast", None)
        if step_heat is None or coast is None or minutes_to_drop <= 0 or indoor < comfort_floor - tolerance_f:
            return 0.0
        out = outdoor_at(now)
        if out is None:
            return 0.0
        local = dt_util.as_local(now)
        hour = _step_hour(local)
        free, _m, _e = step_heat(indoor, indoor, 0.0, 0.0, float(out), 0.0, 0.0, hour)
        hold_e = max(0.0, (indoor - free) * 60.0 / STEPPER_STEP_MINUTES)  # F/h the emitter gives to hold the room
        # one on-phase of the hold: from the bottom of the swing up to the floor with the heating on
        t, mass, e = comfort_floor - tolerance_f, indoor, hold_e
        for _ in range(int(STOP_EARLY_MAX_MINUTES * 4 / STEPPER_STEP_MINUTES)):
            if t >= comfort_floor:
                break
            t, mass, e = step_heat(t, mass, e, 1.0, float(out), 0.0, 0.0, hour)
        else:
            return 0.0  # the heating never gets the room back up to the floor: nothing to carry it
        minutes, _peak = coast(t, mass, e, float(out), 0.0, 0.0, hour)
        early = min(float(minutes) * max(0.0, float(fraction)), max_early)
        if early <= 0.0:
            return 0.0
        t, mass, e = indoor, indoor, hold_e
        ts = now
        for k in range(int(math.ceil(min(early, minutes_to_drop) / STEPPER_STEP_MINUTES))):
            ts = ts + timedelta(minutes=STEPPER_STEP_MINUTES)
            here = outdoor_at(ts)
            out = float(here) if here is not None else out
            local = dt_util.as_local(ts)
            t, mass, e = step_heat(t, mass, e, 0.0, float(out), 0.0, 0.0, _step_hour(local))
            if t < comfort_floor - tolerance_f:
                return k * float(STEPPER_STEP_MINUTES)
        return early
    except Exception:  # noqa: BLE001 - a broken model must never break the decision: no early stop
        return 0.0


def emitter_room_at_drop(
    stepper: Any,
    *,
    indoor: float,
    outdoor_at: Callable[[datetime], float | None],
    now: datetime,
    minutes_to_drop: float,
) -> float | None:
    """Issue #1956: the room the emitter model expects at the setback time when the heating stops now (the same
    coast ``emitter_stop_early_minutes`` walks), the prediction a bedtime early stop is learned against. None without
    the emitter fields or an outdoor reading. Never raises."""
    try:
        step_heat = getattr(stepper, "step_heat", None)
        out = outdoor_at(now)
        if step_heat is None or out is None or minutes_to_drop < 0:
            return None
        local = dt_util.as_local(now)
        free, _m, _e = step_heat(indoor, indoor, 0.0, 0.0, float(out), 0.0, 0.0, _step_hour(local))
        t, mass, e = indoor, indoor, max(0.0, (indoor - free) * 60.0 / STEPPER_STEP_MINUTES)
        ts = now
        for _ in range(int(math.ceil(minutes_to_drop / STEPPER_STEP_MINUTES))):
            ts = ts + timedelta(minutes=STEPPER_STEP_MINUTES)
            here = outdoor_at(ts)
            out = float(here) if here is not None else out
            local = dt_util.as_local(ts)
            t, mass, e = step_heat(t, mass, e, 0.0, float(out), 0.0, 0.0, _step_hour(local))
        return float(t)
    except Exception:  # noqa: BLE001 - no prediction: the stop is recorded without one
        return None


def stepper_lead_minutes_before(
    stepper: Any,
    *,
    event_ts: datetime,
    start_temp: float,
    target_temp: float,
    cooling: bool,
    outdoor_at: Callable[[datetime], float | None],
    min_minutes: float = 30.0,
    max_minutes: float = 240.0,
    safety_multiplier: float = LEAK_SAFETY_MULTIPLIER,
) -> float | None:
    """``stepper_lead_minutes`` for a run that must END at ``event_ts``: the run starts ``lead`` minutes earlier and
    the sun / outdoor it meets depend on when it starts, so the start is settled in a few passes (each pass starts
    ``event_ts`` minus the previous pass's lead). ``None`` when it cannot be computed."""
    lead = _STEPPER_FIRST_GUESS_MIN
    for _ in range(_STEPPER_START_PASSES):
        got = stepper_lead_minutes(
            stepper,
            start_temp=start_temp,
            target_temp=target_temp,
            cooling=cooling,
            outdoor_at=outdoor_at,
            start_ts=event_ts - timedelta(minutes=lead),
            min_minutes=min_minutes,
            max_minutes=max_minutes,
            safety_multiplier=safety_multiplier,
        )
        if got is None:
            return None
        if abs(got - lead) < 1.0:
            return got
        lead = got
    return lead


def compute_lead_minutes_from_rate(
    delta_t: float,
    rate: float | None,
    *,
    min_minutes: float,
    max_minutes: float,
    safety_multiplier: float,
    fallback_minutes: float,
    start_temp: float | None = None,
    target_temp: float | None = None,
    outdoor_temp: float | None = None,
    k_passive: float | None = None,
    cooling: bool = False,
    rate_sd: float | None = None,
    leak_safety_multiplier: float = LEAK_SAFETY_MULTIPLIER,
    house_stepper: Any = None,
    outdoor_at: Callable[[datetime], float | None] | None = None,
    event_ts: datetime | None = None,
    confidence: str | None = None,
    warn_label: str | None = None,
) -> float:
    """Minutes needed to close ``delta_t`` degrees at the learned ``rate`` (degF/hr).

    Returns ``fallback_minutes`` (clamped) when ``rate`` is ``None`` or non-positive — no
    confident thermal-model rate to compute from. Otherwise returns
    ``(delta_t / abs(rate)) * 60 * safety_multiplier``, clamped to ``[min_minutes, max_minutes]``.

    Leak-aware (Issue #1517): when ``start_temp``, ``target_temp``, ``outdoor_temp`` and a negative
    ``k_passive`` are all given (``cooling`` says which way the equipment pushes), the time comes from
    ``leak_aware_minutes()`` times ``leak_safety_multiplier`` instead; a target the equipment cannot reach
    returns ``max_minutes``. ``rate_sd`` (optional) makes the rate cautious: ``|q| - 0.5 sd``.

    House-model lead (Issue #1517): when ``house_stepper`` (the primary engine's own house model, engine-neutral),
    ``outdoor_at`` (forecast outdoor at a time), ``event_ts`` (when the target must be reached), ``start_temp`` and
    ``target_temp`` are all given, the time comes from stepping that model (``stepper_lead_minutes_before``) instead
    of either formula above, with its own thermal mass and sun; if that cannot be computed the formulas apply.

    Confidence gate (Issue #1517): ``confidence`` is the decision's ``confidence_k_passive`` (the same value the
    away/vacation depth gates on). Only ``"medium"`` / ``"high"`` (v4's ``ok``) lets the leak term and the house-model
    stepper run; ``None``, ``"none"`` or ``"low"`` gives exactly the plain formula, so a noisy leak rate or a weak fit
    can never stretch a lead time on a mild day. This is the one place every consumer (time-of-use bank, ceiling
    guard, nat-vent plan) takes the rule from.

    Out of reach (2026-11-11): with ``warn_label`` set, a target that is not reached within ``max_minutes`` even
    without the safety margin logs one warning (rate-limited by ``OUT_OF_REACH_WARN_INTERVAL_S``); the lead is still
    ``max_minutes``. A lead that only reaches the cap because of the safety margin is reachable and is not logged.
    """
    if confidence not in LEAD_MODEL_CONFIDENCES:
        house_stepper = None
        k_passive = None
    if (
        house_stepper is not None
        and outdoor_at is not None
        and event_ts is not None
        and start_temp is not None
        and target_temp is not None
    ):
        stepped = stepper_lead_minutes_before(
            house_stepper,
            event_ts=event_ts,
            start_temp=start_temp,
            target_temp=target_temp,
            cooling=cooling,
            outdoor_at=outdoor_at,
            min_minutes=min_minutes,
            max_minutes=max_minutes,
            safety_multiplier=leak_safety_multiplier,
        )
        if stepped is not None:
            if warn_label is not None and stepped >= max_minutes:
                bare = stepper_lead_minutes_before(
                    house_stepper,
                    event_ts=event_ts,
                    start_temp=start_temp,
                    target_temp=target_temp,
                    cooling=cooling,
                    outdoor_at=outdoor_at,
                    min_minutes=min_minutes,
                    max_minutes=max_minutes,
                    safety_multiplier=1.0,
                )
                if bare is not None and bare >= max_minutes:
                    _warn_out_of_reach(warn_label, cooling, start_temp, target_temp, max_minutes, "house model")
            return stepped
    if (
        rate is not None
        and abs(rate) > 0
        and start_temp is not None
        and target_temp is not None
        and outdoor_temp is not None
        and k_passive is not None
        and k_passive < 0
    ):
        raw = leak_aware_minutes(
            start_temp, target_temp, rate, k_passive, outdoor_temp, cooling=cooling, rate_sd=rate_sd
        )
        if warn_label is not None and (raw is None or raw >= max_minutes):
            _warn_out_of_reach(warn_label, cooling, start_temp, target_temp, max_minutes, "leak-aware rate")
        minutes = max_minutes if raw is None else raw * leak_safety_multiplier
        return max(min_minutes, min(max_minutes, minutes))
    if rate is None or abs(rate) <= 0:
        minutes = fallback_minutes
    else:
        bare_minutes = (delta_t / abs(rate)) * 60.0
        if warn_label is not None and bare_minutes >= max_minutes:
            _warn_out_of_reach(warn_label, cooling, start_temp, target_temp, max_minutes, "learned rate")
        minutes = bare_minutes * safety_multiplier
    return max(min_minutes, min(max_minutes, minutes))


def _warn_out_of_reach(
    label: str,
    cooling: bool,
    start_temp: float | None,
    target_temp: float | None,
    max_minutes: float,
    basis: str,
) -> None:
    """Log once per ``OUT_OF_REACH_WARN_INTERVAL_S`` that ``label``'s target looks out of reach within the cap."""
    key = (label, cooling, round(float(target_temp), 1) if target_temp is not None else float("nan"))
    now = time.monotonic()
    last = _out_of_reach_warned.get(key)
    if last is not None and now - last < OUT_OF_REACH_WARN_INTERVAL_S:
        return
    _out_of_reach_warned[key] = now
    _LOGGER.warning(
        "%s: %s to %s looks out of reach within %.0f minutes (%s); starting at the %.0f-minute maximum, "
        "the house may not reach the target by the window start",
        label,
        "cooling" if cooling else "heating",
        f"{target_temp:.1f}" if target_temp is not None else "the target",
        max_minutes,
        basis,
        max_minutes,
    )
