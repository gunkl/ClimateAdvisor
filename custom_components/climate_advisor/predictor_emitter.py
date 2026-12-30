"""Emitter-based heating predictor for Climate Advisor (Issue #1775).

A pure, headless module (no ``hass`` import, no numpy/scipy), like ``predictor_v4``. Phase 0 built it for offline
fitting and scoring (``tools/predict_backtest.py --engine emitter``), phase 2 ran it in shadow, and since phase 3
(0.9.130) ``prediction_engines.EmitterEngine`` registers it as the "Radiator / underfloor model" engine: a user whose
``heating_system`` is radiators or underfloor can choose it as the primary or comparison prediction engine. This module
itself imports nothing from the integration. Spec: ``docs/predictor-emitter-spec.md``.

Why a separate model: the v4 house treats the heater as a heat source acting on the room air at once. Hot-water
radiators, underfloor heating and storage / oil-filled heaters release heat through a body that warms up and cools
down slowly, so the room keeps warming after the thermostat stops and warms slowly after it starts. A forced-air
fit of such a house mis-reads that lag as a better-insulated house (a LOWER ``a_o``: heat that arrives late looks
like heat that was never lost), predicts warm-up too fast and stops late.

Model (internal degrees F and hours, 15-minute steps, ``dt`` in hours)::

    alpha = exp(-dt / tau_e)                                 # exact discretisation: stable for any tau_e
    beta  = (tau_e / dt) * (1 - alpha)                       # weight of E in the step's MEAN emitter output
    Ebar  = beta * E + (1 - beta) * q_h * u_heat             # mean emitter output over the step (F/h)
    E'    = alpha * E + (1 - alpha) * q_h * u_heat           # emitter output at the end of the step
    dH    = leak*(out - H) + c_hm*(M - H) + s*sun + Ebar - q_c*u_cool
    dM    = c_mh*(H - M)                                     # hidden thermal-mass node, as v4

``E`` is the state the heater is releasing; cooling stays direct into the air. The room is warmed by the step's MEAN
emitter output (exact for a constant duty within the step), not its end value: with the end value ``tau_e`` fitted
1.4-2x too long on a 1-minute plant (the heat arrives half a step early), with the mean it is within 10 %. With
``tau_e -> 0`` ``alpha`` and ``beta`` -> 0 and the model IS v4's (nested: the same arithmetic, step for step). The
house parameters are v4's; ``tau_e`` is the one addition, fitted on a log scale inside the Levenberg-Marquardt loop.

The thermostat emulator is v4's (start / stop offsets, minimum and longest run, reading quantisation, a run ending
inside the step that lands the room on its stop point) with one change: the landing duty counts the heat the emitter
still holds. A stored share can carry the room to the stop point with no more heat, and the room then keeps rising
past it as the emitter cools: the real overshoot, which a model without ``E`` cannot make. With no emitter
(``tau_e`` <= ``TAU_NEGLIGIBLE_H``) the emulated path is v4's exactly. The offsets are recalibrated on this model's own
rollouts.

Reused from ``predictor_v4`` (imported, not copied): the sample / input / thermostat / forecast / openness types,
thermostat learning, forecast and openness learning, the anchor problem (``_Problem``) and the chart_log sample
builder. The Levenberg-Marquardt loop below is a deliberate copy of ``predictor_v4._fit_problem``'s core (HOUSE_KEYS
is hard-coded there): when the emitter model is promoted, fold the two loops into one parametrised routine.

Phase 0 scope: the primary node only (no extra sensor nodes, no display nodes), no season carry, no warm start.
"""

from __future__ import annotations

import copy
import dataclasses
import math
import statistics
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, tzinfo
from typing import Any

from . import real_sun
from .predictor_v4 import (
    _ACTIVE_COOL,
    _ACTIVE_HEAT,
    _CAL_MAX_ANCHORS,
    _CAL_MIN_POINTS,
    _CAL_MSE_TOLERANCE,
    _CAL_ON_GRID,
    _COOL_HEAT_RATIO,
    _DT_H,
    CONFIDENCE_VALUES,
    GATE_MIN_ACCEPTED_STARTS,
    GATE_MIN_ANCHORS,
    GATE_MIN_DAYS_NONE,
    GATE_MIN_DAYS_OK,
    GATE_MIN_MODE_STEPS,
    GATE_MIN_SKILL,
    HOUSE_BOUNDS,
    HOUSE_KEYS,
    HOUSE_START,
    REASON_UNDER_MIN_DAYS,
    THERMOSTAT_DEFAULT_OFF_F,
    THERMOSTAT_DEFAULT_ON_F,
    V4_STEP_MINUTES,
    SleepLoop,
    V4Input,
    V4Openness,
    V4Sample,
    V4Thermostat,
    _contiguous,
    _corrected_outdoor,
    _finite,
    _heat_on,
    _heat_u,
    _local_hour,
    _mae,
    _min_run,
    _no_data_params,
    _Problem,
    _run_duty,
    _solve,
    _sun_hours,
    _ThermostatStats,
    in_sleep_window,
    learn_forecast_correction,
    learn_openness,
    learn_thermostat_detail,
    rates_from_house,
    run_state_at,
)
from .predictor_v4 import V4ForecastCorrection as EmitterForecast

EMITTER_SCHEMA_VERSION = 1
EMITTER_ENGINE_ID = "emitter"
EMITTER_ENGINE_LABEL = "Radiator / underfloor model"

#: v4's house parameters plus the emitter time constant (hours).
EMITTER_KEYS = (*HOUSE_KEYS, "tau_e")
#: Default bounds of ``tau_e`` (hours): a hydronic radiator. Underfloor / storage heaters pass ``TAU_E_BOUNDS_SLOW``
#: (phase 4 adds per-emitter-type priors).
TAU_E_BOUNDS: tuple[float, float] = (0.05, 3.0)
TAU_E_BOUNDS_SLOW: tuple[float, float] = (0.05, 8.0)
TAU_E_STARTS: tuple[float, float] = (0.5, 2.0)  # the two LM starts (hours): the radiator prior
TAU_E_STARTS_SLOW: tuple[float, float] = (2.0, 5.0)  # underfloor / storage prior (inside ``TAU_E_BOUNDS_SLOW``)
_TAU_ZERO_REF_ITERATIONS = 40  # the tau_e = 0 reference fit starts from the emitter optimum: it converges quickly

# stop-offset grid of the heating calibration (F): wide on both sides, because the emulated run lands on the stop
# point only to the extent the stored emitter heat is modelled right
_CAL_OFF_GRID_HEAT = (-1.0, -0.5, 0.0, 0.5, 1.0, 1.5, 2.0)
_CAL_OFF_GRID_COOL = (-0.5, 0.0, 0.5, 1.0, 1.5, 2.0)
_POST_STOP_WINDOW_STEPS = 8  # 2 h after a heating run ends
_POST_STOP_MIN_RISE_F = 0.1
_POST_STOP_MIN_RUNS = 5

_HOURS_PER_STEP_MIN = float(V4_STEP_MINUTES)


# --------------------------------------------------------------------------------------- data types
@dataclass(frozen=True)
class EmitterModel:
    """A fitted emitter model for one zone (primary node only in phase 0)."""

    schema_version: int
    fitted_at: str
    primary: str
    #: ``EMITTER_KEYS`` -> value (v4's nine house parameters and ``tau_e`` in hours)
    house: Mapping[str, float]
    thermostat: V4Thermostat
    forecast: EmitterForecast
    fit: Mapping[str, Any]
    confidence: str
    openness: V4Openness | None = None
    tau_bounds: tuple[float, float] = TAU_E_BOUNDS


@dataclass
class EmitterRoll:
    """Result of :func:`rollout`."""

    primary: list[float]
    heat_duty: list[float]
    cool_duty: list[float]
    emitter_end: float
    mass_end: float


# --------------------------------------------------------------------------------------- the rollout
#: A time constant at or below this (hours, 3.6 minutes) is treated as no emitter state at all: ``alpha = beta = 0`` and
#: the model is v4's step for step, replay and emulation. A forced-air fit collapses to the 0.05 h lower bound, so it
#: runs exactly v4's physics instead of a 20 % lag it does not have.
#: This is a deliberate snap of beta to 0, not a smooth limit: it puts a small step in the cost surface at 0.06 h
#: (just above it alpha is exp(-0.25/0.06) ~ 0.016), and the bound's lower edge (0.05 h) sits inside the snapped region.
TAU_NEGLIGIBLE_H = 0.06


def emitter_alpha(tau_e: float) -> float:
    """Per-step carry of the emitter state: ``exp(-dt / tau_e)``; 0 for ``tau_e <= 0`` (the v4 limit)."""
    return 0.0 if tau_e <= TAU_NEGLIGIBLE_H else math.exp(-_DT_H / tau_e)


def beta_mean(tau_e: float) -> float:
    """Weight of the step-start emitter state in the step's MEAN emitter output (``tau/dt * (1 - alpha)``).

    Over one step the emitter output moves exponentially from ``E`` toward ``q_h * u``; the room is warmed by its
    mean over the step, ``beta*E + (1 - beta)*q_h*u``, not by the end value. 0 for ``tau_e <= 0`` (the v4 limit,
    where the mean IS ``q_h * u``), tends to 1 for a very slow emitter."""
    return 0.0 if tau_e <= TAU_NEGLIGIBLE_H else (tau_e / _DT_H) * (1.0 - math.exp(-_DT_H / tau_e))


def rollout(
    house: Sequence[float],
    tau_e: float,
    *,
    h0: float,
    m0: float,
    e0: float,
    out: Sequence[float],
    win: Sequence[float],
    fan: Sequence[float],
    hours: Sequence[float],
    heat_u: Sequence[float] | None = None,
    cool_u: Sequence[float] | None = None,
    thermostat: V4Thermostat | None = None,
    heat_sp: Sequence[float | None] | None = None,
    cool_sp: Sequence[float | None] | None = None,
    init_run: tuple[int, float] | None = None,
) -> EmitterRoll:
    """Integrate the room node, the hidden mass and the emitter state over ``len(out)`` 15-minute steps.

    ``house`` is v4's nine ``HOUSE_KEYS`` values. Inputs are the step *ending* at each point, as v4's ``rollout``.
    With ``thermostat=None`` the recorded ``heat_u`` / ``cool_u`` are replayed (fitting); otherwise the thermostat is
    emulated (predicting). ``e0`` is the emitter output (F/h) at the start.
    """
    hs, uh, uc, e_end, m_end = _roll(
        tuple(house), tau_e, h0, m0, e0, out, win, fan, hours, heat_u, cool_u, thermostat, heat_sp, cool_sp, init_run
    )
    return EmitterRoll(primary=hs, heat_duty=uh, cool_duty=uc, emitter_end=e_end, mass_end=m_end)


def _rollout_with_sleep_loop(
    house: Sequence[float],
    tau_e: float,
    *,
    thermostat: V4Thermostat | None,
    h0: float,
    m0: float,
    e0: float,
    out: Sequence[float],
    win: Sequence[float],
    fan: Sequence[float],
    hours: Sequence[float],
    heat_sp: Sequence[float | None],
    cool_sp: Sequence[float | None],
    init_run: tuple[int, float] | None,
    loop: SleepLoop,
    in_window: Sequence[bool],
) -> EmitterRoll:
    """:func:`rollout` one 15-minute step at a time so ``loop`` can move the setpoints between steps (Issue #1775).

    The emitter counterpart of ``predictor_v4._rollout_with_sleep_loop`` (Issue #1553): the run in progress is carried
    from step to step the same way (a full-duty step continues the run, a partial step is the run landing on its stop
    point), and the emitter state ``E`` is carried with the room and the hidden mass. This model has no sleep-sensor
    node, so the loop's ``target_f`` (the sleep sensor's reading in v4) is the room reading itself: the emulated loop
    moves the setpoints from the reading the model does have. With the setpoints unchanged this reproduces the single
    rollout exactly.
    """
    h, m, e = h0, m0, e0
    run_mode, run_min = init_run if init_run else (0, 0.0)
    prim: list[float] = []
    uh_all: list[float] = []
    uc_all: list[float] = []
    for k in range(len(out)):
        hsp, csp = loop.setpoints(
            in_window=in_window[k], target_f=h, heat_sp=heat_sp[k], cool_sp=cool_sp[k], running=run_mode
        )
        roll = rollout(
            house,
            tau_e,
            h0=h,
            m0=m,
            e0=e,
            out=[out[k]],
            win=[win[k]],
            fan=[fan[k]],
            hours=[hours[k]],
            thermostat=thermostat,
            heat_sp=[hsp],
            cool_sp=[csp],
            init_run=(run_mode, run_min) if run_mode else None,
        )
        uh, uc = roll.heat_duty[0], roll.cool_duty[0]
        if uh >= 1.0 - 1e-9:
            run_min = (run_min if run_mode == 1 else 0.0) + V4_STEP_MINUTES
            run_mode = 1
        elif uc >= 1.0 - 1e-9:
            run_min = (run_min if run_mode == -1 else 0.0) + V4_STEP_MINUTES
            run_mode = -1
        else:
            run_mode, run_min = 0, 0.0
        h, m, e = roll.primary[0], roll.mass_end, roll.emitter_end
        prim.append(h)
        uh_all.append(uh)
        uc_all.append(uc)
    return EmitterRoll(primary=prim, heat_duty=uh_all, cool_duty=uc_all, emitter_end=e, mass_end=m)


def _roll_replay(
    hp: Sequence[float],
    tau_e: float,
    h0: float,
    m0: float,
    e0: float,
    out: Sequence[float],
    win: Sequence[float],
    fan: Sequence[float],
    hours: Sequence[float],
    uh: Sequence[float],
    uc: Sequence[float],
) -> list[float]:
    """The recorded-duty path of :func:`_roll` alone (the fit's hot loop): same arithmetic, no emulator branches."""
    a_o, a_w, a_f, c_hm, c_mh, s_h, ph, q_h, q_c = hp
    h, m, e = h0, m0, e0
    hs: list[float] = []
    put = hs.append
    dt = _DT_H
    alpha = emitter_alpha(tau_e)
    gain = (1.0 - alpha) * q_h
    beta = beta_mean(tau_e)
    one_beta = 1.0 - beta
    for o, w, f, sol, u_h, u_c in zip(out, win, fan, real_sun.sun_terms(hours, ph), uh, uc, strict=True):
        e_mean = beta * e + one_beta * q_h * u_h
        e = alpha * e + gain * u_h
        dh = (a_o + a_w * w + a_f * f) * (o - h) + c_hm * (m - h) + s_h * sol + e_mean - q_c * u_c
        m += c_mh * (h - m) * dt
        h += dh * dt
        put(h)
    return hs


def _roll(
    hp: Sequence[float],
    tau_e: float,
    h0: float,
    m0: float,
    e0: float,
    out: Sequence[float],
    win: Sequence[float],
    fan: Sequence[float],
    hours: Sequence[float],
    heat_u: Sequence[float] | None,
    cool_u: Sequence[float] | None,
    therm: V4Thermostat | None,
    hsp: Sequence[float | None] | None,
    csp: Sequence[float | None] | None,
    init_run: tuple[int, float] | None = None,
) -> tuple[list[float], list[float], list[float], float, float]:
    a_o, a_w, a_f, c_hm, c_mh, s_h, ph, q_h, q_c = hp
    n = len(out)
    h = h0
    m = m0
    e = e0
    hs = [0.0] * n
    sun = real_sun.sun_terms(hours, ph)
    dt = _DT_H
    alpha = emitter_alpha(tau_e)
    gain = 1.0 - alpha
    beta = beta_mean(tau_e)
    emulate = therm is not None
    if emulate:
        assert therm is not None  # for type checkers
        on_below = therm.on_below_f
        on_above = therm.on_above_f
        off_above = therm.off_above_f
        off_below = therm.off_below_f
        min_h = _min_run(therm, heat=True)
        min_c = _min_run(therm, heat=False)
        max_h = therm.max_run_heat_min if therm.max_run_heat_min is not None else 1e9
        max_c = therm.max_run_cool_min if therm.max_run_cool_min is not None else 1e9
        rstep = therm.reading_step_f if therm.reading_step_f >= 0.05 else 0.0
        uh_l = [0.0] * n
        uc_l = [0.0] * n
        mode = 0
        elapsed = 0.0
        if init_run is not None and init_run[0] in (1, -1):
            mode, elapsed = init_run[0], max(0.0, float(init_run[1]))
        step_min = _HOURS_PER_STEP_MIN
        floor = math.floor
    else:
        uh_l = list(heat_u) if heat_u is not None else [0.0] * n
        uc_l = list(cool_u) if cool_u is not None else [0.0] * n
    for k in range(n):
        leak = a_o + a_w * win[k] + a_f * fan[k]
        base = leak * (out[k] - h) + c_hm * (m - h) + s_h * sun[k]
        u_h = uh_l[k]
        u_c = uc_l[k]
        if emulate:
            sp_h = hsp[k] if hsp is not None else None
            sp_c = csp[k] if csp is not None else None
            rd = h if rstep <= 0.0 else floor(h / rstep + 0.5) * rstep
            # a run ends when the reading reaches its stop point (after the minimum run) or its setpoint is gone
            if mode == 1:
                if sp_h is None or (
                    elapsed >= min_h and (rd >= sp_h + off_above - 1e-6 or h >= sp_h + off_above - 1e-3)
                ):
                    mode = 0
            elif mode == -1 and (
                sp_c is None or (elapsed >= min_c and (rd <= sp_c - off_below + 1e-6 or h <= sp_c - off_below + 1e-3))
            ):
                mode = 0
            if mode == 0:
                elapsed = 0.0
                if sp_h is not None and rd <= sp_h - on_below + 1e-6:
                    mode = 1
                elif sp_c is not None and rd >= sp_c + on_above - 1e-6:
                    mode = -1
            if mode == 1:
                assert sp_h is not None
                # The duty that lands the room on the stop point by the end of the step, counting the heat the emitter
                # still holds (``beta * e``): a stored share can reach the stop point with no more heat (duty 0 but for
                # the minimum run), and the room then keeps rising past it as the emitter cools - the real overshoot.
                # With ``beta = 0`` this is v4's rule exactly. Never less than what is left of the minimum run
                # (#1593), never past the longest run (#1594); a step short of 1 is the run's end.
                need = (sp_h + off_above - (h + dt * (base + beta * e))) / ((1.0 - beta) * q_h * dt)
                u = min(_run_duty(need, (min_h - elapsed) / step_min), max(0.0, (max_h - elapsed) / step_min))
                if u < 1.0:
                    mode = 0
                elapsed += step_min * u
                u_h = u
                uh_l[k] = u
            elif mode == -1:
                assert sp_c is not None
                # cooling is direct into the air: land the room on the stop point (v4's rule), counting the heat the
                # emitter is still releasing
                need = ((h + dt * (base + beta * e)) - (sp_c - off_below)) / (q_c * dt)
                u = min(_run_duty(need, (min_c - elapsed) / step_min), max(0.0, (max_c - elapsed) / step_min))
                if u < 1.0:
                    mode = 0
                elapsed += step_min * u
                u_c = u
                uc_l[k] = u
            else:
                u_h = u_c = 0.0
        target = q_h * u_h
        e_mean = beta * e + (1.0 - beta) * target  # the step's mean emitter output: what warms the room
        e = alpha * e + gain * target
        dh = base + e_mean - q_c * u_c
        dm = c_mh * (h - m)
        h += dh * dt
        m += dm * dt
        hs[k] = h
    return hs, uh_l, uc_l, e, m


def _e_series(uh: Sequence[float], cont: Sequence[bool], alpha: float, q_h: float) -> list[float]:
    """The emitter state after every sample of the recorded series (the fit's anchor initial condition).

    Mirrors the mass filter: a gap in the series restarts it cold (a house with no heating recorded)."""
    e = 0.0
    gain = (1.0 - alpha) * q_h
    res = [0.0] * len(uh)
    for k in range(len(uh)):
        if not cont[k]:
            e = 0.0
        e = alpha * e + gain * uh[k]
        res[k] = e
    return res


def step_emitter(model: EmitterModel, *, emitter_f: float | None, sample: V4Sample) -> float:
    """Advance the emitter state one 15-minute step from a recorded sample's heating duty (live use / backtest).

    ``emitter_f`` None -> start cold. The same filter the fit's anchors use."""
    alpha = emitter_alpha(model.house["tau_e"])
    e = emitter_f if emitter_f is not None and math.isfinite(emitter_f) else 0.0
    return float(alpha * e + (1.0 - alpha) * model.house["q_h"] * _heat_u(sample))


#: The coast search stops after this many 15-minute steps (6 h): a floor slower than that is not going to peak inside
#: any lead the decisions look at (their longest is 4 h).
COAST_MAX_STEPS = 24


def step_heat(
    house: Sequence[float],
    tau_e: float,
    h: float,
    m: float,
    e: float,
    u: float,
    *,
    out: float,
    win: float,
    fan: float,
    hour: float,
) -> tuple[float, float, float]:
    """One 15-minute step of the room, the hidden mass and the emitter state with the heating at duty ``u``:
    ``(h_next, m_next, e_next)``. ``house`` is v4's nine ``HOUSE_KEYS`` values.

    The same arithmetic as one step of the fit's rollout (``_roll`` with a recorded duty; the tests pin it to 1e-12),
    so a consumer that steps the model sees what the fit and the forecast see. ``hour`` is the local clock hour
    (fractional) at the END of the step, as ``rollout``'s ``hours``. Heating only: cooling acts on the air at once and
    a consumer adds it as ``v4`` does."""
    a_o, a_w, a_f, c_hm, c_mh, s_h, ph, q_h, _q_c = house
    base = (a_o + a_w * win + a_f * fan) * (out - h) + c_hm * (m - h) + s_h * real_sun.sun_term(hour, ph)
    alpha = emitter_alpha(tau_e)
    beta = beta_mean(tau_e)
    target = q_h * u
    e_mean = beta * e + (1.0 - beta) * target
    e_next = alpha * e + (1.0 - alpha) * target
    dh = base + e_mean  # no cooling in this step: the rollout's ``- q_c * 0.0`` is exact
    return h + dh * _DT_H, m + c_mh * (h - m) * _DT_H, e_next


def coast(
    house: Sequence[float],
    tau_e: float,
    h: float,
    m: float,
    e: float,
    *,
    out: float,
    win: float,
    fan: float,
    hour: float,
) -> tuple[float, float]:
    """What the room does after the heating stops with the emitter at ``e``: ``(minutes, peak)``, the minutes (whole
    15-minute steps) it keeps rising and the temperature of that first peak. ``(0.0, h)`` when it does not rise.

    ``hour`` is the local hour at the stop; the outdoor temperature, windows and fan are held at the given values."""
    peak = h
    steps = 0
    for k in range(1, COAST_MAX_STEPS + 1):
        nh, m, e = step_heat(
            house, tau_e, peak, m, e, 0.0, out=out, win=win, fan=fan, hour=real_sun.later(hour, 0.25 * k)
        )
        if nh <= peak + 1e-9:
            break
        peak = nh
        steps = k
    return steps * _HOURS_PER_STEP_MIN, peak


def step_mass(model: EmitterModel, *, mass_f: float | None, reading: float | None) -> float:
    """The hidden-mass filter step (v4's ``step_mass`` for an emitter model)."""
    if reading is None:
        return float(mass_f) if mass_f is not None else float("nan")
    if mass_f is None or not math.isfinite(mass_f):
        return float(reading)
    return float(mass_f + model.house["c_mh"] * _DT_H * (reading - mass_f))


# ------------------------------------------------------------------------------- the fit
def _tau_to_z(tau: float, bounds: tuple[float, float]) -> float:
    lo, hi = bounds
    return (math.log(min(hi, max(lo, tau))) - math.log(lo)) / (math.log(hi) - math.log(lo))


def _z_to_tau(z: float, bounds: tuple[float, float]) -> float:
    lo, hi = bounds
    return float(math.exp(math.log(lo) + min(1.0, max(0.0, z)) * (math.log(hi) - math.log(lo))))


def _residuals(prob: _Problem, hp: Sequence[float], tau_e: float) -> list[float]:
    mass = prob.mass_series(hp[4])
    es = _e_series(prob.uh, prob.cont, emitter_alpha(tau_e), hp[7])
    res: list[float] = []
    for a in prob.anchors:
        hs = _roll_replay(hp, tau_e, a.h0, mass[a.i], es[a.i], a.out, a.win, a.fan, a.hours, a.uh, a.uc)
        for k, v, w in a.targets[0]:
            res.append((hs[k] - v) * w)
    return res


def _lead_errors(
    prob: _Problem, hp: Sequence[float], tau_e: float
) -> tuple[dict[int, list[float]], dict[int, list[float]]]:
    """Absolute errors by lead step: (model, persistence)."""
    mass = prob.mass_series(hp[4])
    es = _e_series(prob.uh, prob.cont, emitter_alpha(tau_e), hp[7])
    prim: dict[int, list[float]] = {}
    flat: dict[int, list[float]] = {}
    for a in prob.anchors:
        hs = _roll_replay(hp, tau_e, a.h0, mass[a.i], es[a.i], a.out, a.win, a.fan, a.hours, a.uh, a.uc)
        for k, v, _ in a.targets[0]:
            prim.setdefault(k + 1, []).append(abs(hs[k] - v))
            flat.setdefault(k + 1, []).append(abs(a.h0 - v))
    return prim, flat


@dataclass
class _LmResult:
    values: dict[str, float]
    cost: float
    cost0: float
    iterations: int
    converged: bool


def _lm(
    prob: _Problem,
    start: Mapping[str, float],
    free: Sequence[str],
    *,
    tau_bounds: tuple[float, float],
    tie_cool: bool,
    tie_heat: bool,
    max_it: int,
) -> _LmResult | None:
    """Bounded Levenberg-Marquardt over ``free`` keys of ``EMITTER_KEYS`` (bound-scaled coordinates, ``tau_e`` on a
    log scale). A copy of the core of ``predictor_v4._fit_problem`` for the primary node (see the module docstring).
    ``None`` on a non-finite start cost."""
    vals = dict(start)

    def bounds(key: str) -> tuple[float, float]:
        return tau_bounds if key == "tau_e" else HOUSE_BOUNDS[key]

    def to_z(key: str, v: float) -> float:
        if key == "tau_e":
            return _tau_to_z(v, tau_bounds)
        lo, hi = bounds(key)
        return (v - lo) / (hi - lo)

    def from_z(key: str, z: float) -> float:
        if key == "tau_e":
            return _z_to_tau(z, tau_bounds)
        lo, hi = bounds(key)
        return lo + min(1.0, max(0.0, z)) * (hi - lo)

    def apply(z: Sequence[float]) -> tuple[list[float], float]:
        d = dict(vals)
        for key, zi in zip(free, z, strict=True):
            d[key] = from_z(key, zi)
        if tie_cool:  # cooling never observed: its gain follows the heating gain by the production ratio
            d["q_c"] = min(HOUSE_BOUNDS["q_c"][1], d["q_h"] * _COOL_HEAT_RATIO)
        elif tie_heat:
            lo_h, hi_h = HOUSE_BOUNDS["q_h"]
            d["q_h"] = min(hi_h, max(lo_h, d["q_c"] / _COOL_HEAT_RATIO))
        return [d[k] for k in HOUSE_KEYS], d["tau_e"]

    z = [min(1.0, max(0.0, to_z(k, vals[k]))) for k in free]
    hp, tau = apply(z)
    r = _residuals(prob, hp, tau)
    cost = 0.5 * math.sumprod(r, r)
    if not math.isfinite(cost):
        return None
    cost0 = cost
    lam = 1e-2
    n_free = len(free)
    delta_z = 1e-3
    stale = 0
    converged = False
    iterations = 0
    for iterations in range(1, max_it + 1):  # noqa: B007
        cols: list[list[float]] = []
        for idx in range(n_free):
            step = delta_z if z[idx] + delta_z <= 1.0 else -delta_z
            zz = list(z)
            zz[idx] = z[idx] + step
            hp_p, tau_p = apply(zz)
            r_p = _residuals(prob, hp_p, tau_p)
            cols.append([(a - b) / step for a, b in zip(r_p, r, strict=True)])
        jtj = [[0.0] * n_free for _ in range(n_free)]
        for a in range(n_free):
            for b in range(a, n_free):
                jtj[a][b] = jtj[b][a] = math.sumprod(cols[a], cols[b])
        jtr = [math.sumprod(cols[a], r) for a in range(n_free)]
        accepted = False
        for _ in range(8):
            mat = [row[:] for row in jtj]
            for d_i in range(n_free):
                mat[d_i][d_i] += lam * (jtj[d_i][d_i] + 1e-9) + 1e-12
            step_z = _solve(mat, [-g for g in jtr])
            if step_z is None:
                lam *= 10.0
                continue
            zn = [min(1.0, max(0.0, zi + si)) for zi, si in zip(z, step_z, strict=True)]
            hp_n, tau_n = apply(zn)
            r_n = _residuals(prob, hp_n, tau_n)
            cost_n = 0.5 * math.sumprod(r_n, r_n)
            if math.isfinite(cost_n) and cost_n < cost:
                rel = (cost - cost_n) / max(cost, 1e-12)
                moved = max(abs(a - b) for a, b in zip(zn, z, strict=True))
                z, hp, tau, r, cost = zn, hp_n, tau_n, r_n, cost_n
                lam = max(lam / 3.0, 1e-7)
                accepted = True
                stale = stale + 1 if rel < 1e-4 else 0
                if moved < 1e-5:
                    stale = 2
                break
            lam *= 4.0
        if not accepted or stale >= 2:
            converged = True
            break
    out = dict(zip(HOUSE_KEYS, hp, strict=True))
    out["tau_e"] = tau
    return _LmResult(out, cost, cost0, iterations, converged)


def _calibrate(
    prob: _Problem,
    samples: Sequence[V4Sample],
    hp: Sequence[float],
    tau_e: float,
    th: V4Thermostat,
    *,
    heat: bool,
    cool: bool,
) -> tuple[V4Thermostat, dict[str, Any]]:
    """Choose each requested mode's (on, off) offsets by closed-loop rollout error on the training anchors.

    Like ``predictor_v4._calibrate_thermostat`` but on this model's own grid and by coordinate search (stop offset
    first, then the start offset): the emulator is rolled from every anchor with the setpoint the sample carries.
    Among the candidates within ``_CAL_MSE_TOLERANCE`` of the lowest squared error the least biased one is kept."""
    mass = prob.mass_series(hp[4])
    es = _e_series(prob.uh, prob.cont, emitter_alpha(tau_e), hp[7])
    anchors = prob.anchors
    if len(anchors) > _CAL_MAX_ANCHORS:
        stride = len(anchors) / _CAL_MAX_ANCHORS
        anchors = [anchors[int(j * stride)] for j in range(_CAL_MAX_ANCHORS)]
    prepared = []
    for a in anchors:
        ss = samples[a.i + 1 : a.i + 1 + a.length]
        prepared.append(
            (a, [x.heat_sp_f for x in ss], [x.cool_sp_f for x in ss], mass[a.i], es[a.i], run_state_at(samples, a.i))
        )
    info: dict[str, Any] = {}
    cur = th
    for is_heat, wanted in ((True, heat), (False, cool)):
        if not wanted:
            continue
        key = "heat" if is_heat else "cool"
        rel = [p for p in prepared if all(v is not None for v in (p[1] if is_heat else p[2]))]
        if sum(len(p[0].targets[0]) for p in rel) < _CAL_MIN_POINTS:
            info[key] = {"calibrated": False, "reason": "too few scored points"}
            continue

        def score(
            on: float, off: float, rel: list[Any] = rel, is_heat: bool = is_heat, cur: V4Thermostat = cur
        ) -> tuple[float, float]:
            t = (
                dataclasses.replace(cur, on_below_f=on, off_above_f=off)
                if is_heat
                else dataclasses.replace(cur, on_above_f=on, off_below_f=off)
            )
            sse = sbias = wsum = 0.0
            for a, hsp, csp, m0, e0, run in rel:
                init = run if (run is not None and run[0] == (1 if is_heat else -1)) else None
                hs, _, _, _, _ = _roll(
                    hp, tau_e, a.h0, m0, e0, a.out, a.win, a.fan, a.hours, None, None, t,
                    hsp if is_heat else None, None if is_heat else csp, init,
                )  # fmt: skip
                for k, v, w in a.targets[0]:
                    d = hs[k] - v
                    sse += w * d * d
                    sbias += w * d
                    wsum += w
            return (sse / wsum, sbias / wsum) if wsum > 0 else (float("inf"), 0.0)

        def pick(cands: list[tuple[float, float, float, float]]) -> tuple[float, float, float, float]:
            """(mse, bias, on, off): lowest mse within tolerance, then least biased."""
            floor_mse = min(c[0] for c in cands)
            near = [c for c in cands if c[0] <= floor_mse * (1.0 + _CAL_MSE_TOLERANCE) + 1e-9]
            return min(near, key=lambda c: abs(c[1]))

        d_on = THERMOSTAT_DEFAULT_ON_F
        off_grid = sorted(
            _CAL_OFF_GRID_HEAT if is_heat else _CAL_OFF_GRID_COOL, key=lambda v: (abs(v - THERMOSTAT_DEFAULT_OFF_F), v)
        )
        base_mse = score(d_on, THERMOSTAT_DEFAULT_OFF_F)[0]
        best = pick([(*score(d_on, off), d_on, off) for off in off_grid])
        off = best[3]
        on_grid = sorted(_CAL_ON_GRID, key=lambda v: (abs(v - d_on), v))
        best = pick([(*score(on, off), on, off) for on in on_grid])
        sc, on, off = best[0], best[2], best[3]
        cur = (
            dataclasses.replace(cur, on_below_f=on, off_above_f=off, calibrated=True)
            if is_heat
            else dataclasses.replace(cur, on_above_f=on, off_below_f=off, calibrated=True)
        )
        info[key] = {
            "calibrated": True,
            "on_f": on,
            "off_f": off,
            "rmse_f": round(math.sqrt(sc), 3) if math.isfinite(sc) else None,
            "rmse_default_f": round(math.sqrt(base_mse), 3) if math.isfinite(base_mse) else None,
            "anchors": len(rel),
        }
    return cur, info


def first_peak(ts: Sequence[float], temps: Sequence[float], min_rise: float) -> tuple[float, float] | None:
    """``(t, peak)`` of the first highest value of ``temps`` (a later value counts only when it is higher by more than
    1e-9), or None when that peak is less than ``min_rise`` above ``temps[0]`` (or there are no values).

    Shared by :func:`post_stop_rise_minutes` (15-minute samples, nightly) and the live run observer
    (``emitter_runs``, 10-minute means; Issue #1956)."""
    if not temps or len(ts) != len(temps):
        return None
    best, best_t = temps[0], ts[0]
    for t, v in zip(ts, temps, strict=True):
        if v > best + 1e-9:
            best, best_t = v, t
    return (best_t, best) if best - temps[0] >= min_rise else None


def post_stop_rise_minutes(samples: Sequence[V4Sample], *, primary: str) -> tuple[float | None, int]:
    """Median minutes the room keeps warming after heating stops, and the number of runs it rests on.

    For each heating run that ends inside a contiguous stretch, the reading is followed for 2 h: the rise is the
    time to its first peak when that peak is at least 0.1 F above the reading at the run's last heated sample, else
    0. ``None`` with fewer than 5 runs. A forced-air house peaks within a step or two of the stop; a radiator house
    keeps rising for an hour or more."""
    rises: list[float] = []
    n = len(samples)
    for j in range(1, n):
        if not (_heat_on(samples[j - 1]) > 0.0 and _heat_on(samples[j]) <= 0.0):
            continue
        if not _contiguous(samples[j - 1].ts, samples[j].ts):
            continue
        r0 = samples[j - 1].readings.get(primary)
        if r0 is None:
            continue
        mins: list[float] = [0.0]
        temps: list[float] = [r0]
        ok = True
        for m in range(1, _POST_STOP_WINDOW_STEPS + 1):
            if j - 1 + m >= n or not _contiguous(samples[j - 2 + m].ts, samples[j - 1 + m].ts):
                ok = m > 2
                break
            if _heat_on(samples[j - 1 + m]) > 0.0:  # the next run started: the rise is cut short
                ok = m > 2
                break
            r = samples[j - 1 + m].readings.get(primary)
            if r is None:
                ok = m > 2
                break
            mins.append(m * _HOURS_PER_STEP_MIN)
            temps.append(r)
        if not ok:
            continue
        peak = first_peak(mins, temps, _POST_STOP_MIN_RISE_F)
        rises.append(peak[0] if peak is not None else 0.0)
    if len(rises) < _POST_STOP_MIN_RUNS:
        return None, len(rises)
    return statistics.median(rises), len(rises)


def _default_model(
    primary: str,
    fitted_at: str,
    thermostat: V4Thermostat,
    forecast: EmitterForecast,
    info: Mapping[str, Any],
    openness: V4Openness | None,
    tau_bounds: tuple[float, float],
    tau_starts: tuple[float, float] = TAU_E_STARTS,
) -> EmitterModel:
    house = {**{k: HOUSE_START[k] for k in HOUSE_KEYS}, "tau_e": min(tau_bounds[1], max(tau_bounds[0], tau_starts[0]))}
    return EmitterModel(
        schema_version=EMITTER_SCHEMA_VERSION,
        fitted_at=fitted_at,
        primary=primary,
        house=house,
        thermostat=thermostat,
        forecast=forecast,
        fit=dict(info),
        confidence="none",
        openness=openness,
        tau_bounds=tau_bounds,
    )


def fit(
    samples: Sequence[V4Sample],
    *,
    primary: str,
    tz: tzinfo,
    now: datetime,
    horizon_h: int = 12,
    max_iterations: int = 100,
    max_anchors: int = 160,
    tau_bounds: tuple[float, float] = TAU_E_BOUNDS,
    tau_starts: tuple[float, float] = TAU_E_STARTS,
    previous_fit: Any = None,
) -> EmitterModel:
    """Fit the emitter model by bounded Levenberg-Marquardt on multi-step rollout residuals.

    Same residuals, anchors, weights and gates as ``predictor_v4.fit`` for the primary node. ``tau_e`` is fitted
    from two starts (``tau_starts``, the emitter type's prior: 0.5 h and 2 h for radiators; the lower cost wins),
    then a reference fit with ``tau_e`` held at 0 (v4's house in this model's arithmetic) starts from the optimum so
    ``fit["cost_tau0"]`` shows what the emitter state buys (see :func:`emitter_diagnostics`). Deterministic. Never
    raises on thin or degenerate data: it returns a model with ``confidence == "none"``.
    """

    def fit_with(sun: Mapping[str, str], start: EmitterModel | None) -> EmitterModel:
        return _fit_with_sun(
            samples,
            primary=primary,
            tz=tz,
            now=now,
            horizon_h=horizon_h,
            max_iterations=max_iterations,
            max_anchors=max_anchors,
            tau_bounds=tau_bounds,
            tau_starts=tau_starts,
            sun=sun,
            start=start,
        )

    best: EmitterModel = real_sun.fit_best(fit_with, previous_fit, (s.ts for s in samples))
    return best


def _fit_with_sun(
    samples: Sequence[V4Sample],
    *,
    primary: str,
    tz: tzinfo,
    now: datetime,
    horizon_h: int,
    max_iterations: int,
    max_anchors: int,
    tau_bounds: tuple[float, float],
    tau_starts: tuple[float, float],
    sun: Mapping[str, str],
    start: EmitterModel | None = None,
) -> EmitterModel:
    """:func:`fit` with one sun (Issue #2134; ``sun`` starts the ``fit`` record)."""
    fitted_at = now.isoformat()
    thermostat, tstats = learn_thermostat_detail(samples, primary=primary)
    forecast = learn_forecast_correction(samples, tz=tz)
    openness = learn_openness(samples, tz=tz)
    n_primary = sum(1 for sm in samples if _finite(sm.readings.get(primary)))
    sample_days = n_primary * _DT_H / 24.0
    span_days = (samples[-1].ts.timestamp() - samples[0].ts.timestamp()) / 86400.0 if len(samples) >= 2 else 0.0
    info: dict[str, Any] = {
        "engine": EMITTER_ENGINE_ID,
        "n_anchors": 0,
        "span_days": round(span_days, 2),
        "sample_days": round(sample_days, 2),
        "primary_samples": n_primary,
        "mae_by_lead": {},
        "flat_mae_by_lead": {},
        "iterations": 0,
        "horizon_h": horizon_h,
        "heat_seen": False,
        "cool_seen": False,
        "frozen": [],
        "reason": "",
        "starts_accepted": {"heat": tstats.heat_accepted, "cool": tstats.cool_accepted},
        "thermostat_calibration": {},
        "tau_bounds": list(tau_bounds),
        "tau_starts": list(tau_starts),
        **sun,
    }
    base = _default_model(primary, fitted_at, thermostat, forecast, info, openness, tau_bounds, tau_starts)
    if len(samples) < 16:
        return _with_reason(base, "too few samples")
    horizon_steps = max(4, int(horizon_h * 60 / V4_STEP_MINUTES))
    try:
        prob = _Problem(
            samples, primary=primary, extra=[], tz=tz, horizon_steps=horizon_steps, max_anchors=max_anchors, fit=sun
        )
        info["n_anchors"] = len(prob.anchors)
        if len(prob.anchors) < GATE_MIN_ANCHORS:
            return _with_reason(
                dataclasses.replace(base, fit={**base.fit, "n_anchors": len(prob.anchors)}), "too few anchors"
            )
        if sample_days < GATE_MIN_DAYS_NONE:
            return _with_reason(
                dataclasses.replace(base, fit={**base.fit, "n_anchors": len(prob.anchors)}), REASON_UNDER_MIN_DAYS
            )
        return _fit_problem(
            prob,
            base,
            samples,
            tstats=tstats,
            info=info,
            sample_days=sample_days,
            primary=primary,
            tau_bounds=tau_bounds,
            tau_starts=tau_starts,
            warm=start,
            max_iterations=max_iterations,
        )
    except (ArithmeticError, ValueError, TypeError, IndexError, OverflowError) as exc:  # pragma: no cover
        return _with_reason(base, f"fit failed: {type(exc).__name__}")


def _with_reason(model: EmitterModel, reason: str) -> EmitterModel:
    return dataclasses.replace(model, fit={**model.fit, "reason": reason})


def _fit_problem(
    prob: _Problem,
    base: EmitterModel,
    samples: Sequence[V4Sample],
    *,
    tstats: _ThermostatStats,
    info: dict[str, Any],
    sample_days: float,
    primary: str,
    tau_bounds: tuple[float, float],
    tau_starts: tuple[float, float],
    max_iterations: int,
    warm: EmitterModel | None = None,
) -> EmitterModel:
    heat_seen = prob.heat_steps >= GATE_MIN_MODE_STEPS
    cool_seen = prob.cool_steps >= GATE_MIN_MODE_STEPS
    info["heat_seen"], info["cool_seen"] = heat_seen, cool_seen
    frozen_v4 = _no_data_params(prob, 0, heat_seen, cool_seen)
    # v4's ventilation terms (Issue #1914) are not this model's parameters
    frozen = {p[1] for p in frozen_v4 if p[0] == "h" and p[1] in EMITTER_KEYS}
    if not heat_seen:
        frozen.add("tau_e")  # no heating recorded: nothing shows how the emitter behaves
    info["frozen"] = sorted(frozen)
    free = [k for k in EMITTER_KEYS if k not in frozen]
    tie_cool = not cool_seen
    tie_heat = not heat_seen and cool_seen

    cold = HOUSE_START if warm is None else warm.house
    cold = {k: cold[k] for k in HOUSE_KEYS}
    best: _LmResult | None = None
    restarts = 0
    # Issue #2134: the same history under another sun starts where the first sun's fit ended, once
    for tau0 in tau_starts if warm is None else (warm.house["tau_e"],):
        # the first start is cold; the second keeps the house the first found and only moves tau_e to the other basin
        # (a cold second search would double the cost for the same answer)
        start = {
            **(cold if best is None else best.values),
            "tau_e": min(tau_bounds[1], max(tau_bounds[0], tau0)),
        }
        cand = _lm(
            prob, start, free, tau_bounds=tau_bounds, tie_cool=tie_cool, tie_heat=tie_heat, max_it=max_iterations
        )
        restarts += 1
        if cand is not None and (best is None or cand.cost < best.cost):
            best = cand
        if "tau_e" in frozen:
            break  # both starts would be the same fit
    if best is None:
        return _with_reason(dataclasses.replace(base, fit={**base.fit, **info}), "non-finite initial cost")
    info["iterations"] = best.iterations
    info["converged"] = best.converged
    info["restarts"] = restarts
    values = best.values
    hp = [values[k] for k in HOUSE_KEYS]
    tau_e = values["tau_e"]

    # reference: the same model with the emitter state switched off (v4's physics), started from the optimum. Both
    # sides are scored on every second anchor: the reference is a whole extra search, and half the anchors give the
    # same verdict at half its cost.
    thin = copy.copy(prob)
    thin.anchors = prob.anchors[::2]
    cost_emit = 0.5 * math.sumprod(*(2 * (_residuals(thin, hp, tau_e),)))
    cost_tau0 = cost_emit
    if "tau_e" not in frozen:
        ref = _lm(
            thin,
            {**values, "tau_e": 0.0},
            [k for k in free if k != "tau_e"],
            tau_bounds=tau_bounds,
            tie_cool=tie_cool,
            tie_heat=tie_heat,
            max_it=min(max_iterations, _TAU_ZERO_REF_ITERATIONS),
        )
        if ref is not None:
            # the nested model cannot fit better than the emitter one: guard search noise
            cost_tau0 = max(ref.cost, cost_emit)
            info["tau0_house"] = {k: round(v, 5) for k, v in ref.values.items() if k != "tau_e"}
    info["cost"] = round(best.cost, 4)
    info["cost_tau0"] = round(cost_tau0, 4)
    info["cost_cut"] = round((cost_tau0 - cost_emit) / cost_tau0, 4) if cost_tau0 > 1e-12 else 0.0

    window_ok = {
        "heat": heat_seen and tstats.heat_accepted >= GATE_MIN_ACCEPTED_STARTS,
        "cool": cool_seen and tstats.cool_accepted >= GATE_MIN_ACCEPTED_STARTS,
    }
    thermostat = base.thermostat
    if not window_ok["heat"]:
        thermostat = dataclasses.replace(
            thermostat, on_below_f=THERMOSTAT_DEFAULT_ON_F, off_above_f=THERMOSTAT_DEFAULT_OFF_F
        )
    if not window_ok["cool"]:
        thermostat = dataclasses.replace(
            thermostat, on_above_f=THERMOSTAT_DEFAULT_ON_F, off_below_f=THERMOSTAT_DEFAULT_OFF_F
        )
    thermostat, cal_info = _calibrate(
        prob, samples, hp, tau_e, thermostat, heat=window_ok["heat"], cool=window_ok["cool"]
    )
    info["thermostat_calibration"] = cal_info

    prim, flat = _lead_errors(prob, hp, tau_e)
    leads = {"1h": 4, "4h": 16, "12h": 48}
    mae_by: dict[str, float] = {}
    flat_by: dict[str, float] = {}
    for name, step in leads.items():
        if step <= prob.horizon:
            m, f = _mae(prim.get(step)), _mae(flat.get(step))
            if m is not None and f is not None:
                mae_by[name], flat_by[name] = round(m, 3), round(f, 3)
    info["mae_by_lead"], info["flat_mae_by_lead"] = mae_by, flat_by
    rise, n_rise = post_stop_rise_minutes(samples, primary=primary)
    info["post_stop_rise_min"] = rise
    info["post_stop_runs"] = n_rise

    ref_lead = "4h" if "4h" in mae_by else (max(mae_by, key=lambda k: leads[k]) if mae_by else None)
    skill_ok = (
        ref_lead is not None
        and flat_by[ref_lead] > 0
        and mae_by[ref_lead] <= (1.0 - GATE_MIN_SKILL) * flat_by[ref_lead]
    )
    if ref_lead is not None:
        info["skill_vs_flat"] = round(1.0 - mae_by[ref_lead] / flat_by[ref_lead], 3) if flat_by[ref_lead] > 0 else 0.0
    values_ok = all(math.isfinite(v) for v in values.values())
    if sample_days < GATE_MIN_DAYS_NONE:
        confidence, info["reason"] = "none", REASON_UNDER_MIN_DAYS
    elif not values_ok or not math.isfinite(best.cost):
        confidence, info["reason"] = "none", "fit diverged"
    elif not skill_ok:
        confidence, info["reason"] = "none", "does not beat no-change at 4 h by 10 %"
    elif sample_days < GATE_MIN_DAYS_OK:
        confidence, info["reason"] = "low", "under 10 days of samples"
    elif not heat_seen:
        confidence, info["reason"] = "low", "heating not yet observed"
    elif not window_ok["heat"]:
        confidence, info["reason"] = "low", "too few accepted thermostat starts in heating"
    else:
        confidence, info["reason"] = "ok", ""
    return EmitterModel(
        schema_version=EMITTER_SCHEMA_VERSION,
        fitted_at=base.fitted_at,
        primary=primary,
        house={k: float(values[k]) for k in EMITTER_KEYS},
        thermostat=thermostat,
        forecast=base.forecast,
        fit=info,
        confidence=confidence,
        openness=base.openness,
        tau_bounds=tau_bounds,
    )


# ------------------------------------------------------------------------------- diagnostics
def emitter_diagnostics(model: EmitterModel) -> dict[str, Any]:
    """Plain fit statistics for reports (nothing acts on them: the user chooses the emitter model, never detected).

    ``tau_e_h`` the fitted time constant; ``cost_cut`` the share of the fit cost the emitter state removes against
    the model's own ``tau_e = 0`` fit; ``post_stop_rise_min`` the median minutes the room keeps warming after heating
    stops (``None`` with too few runs). A slow air sensor lags like an emitter, so ``tau_e_h`` can be inflated on a
    forced-air home; that is why the model is selected by the user, not inferred.
    """
    fit_info = model.fit
    cut = fit_info.get("cost_cut")
    cut_f = float(cut) if isinstance(cut, (int, float)) and math.isfinite(cut) else 0.0
    rise = fit_info.get("post_stop_rise_min")
    return {
        "tau_e_h": round(float(model.house["tau_e"]), 3),
        "confidence": model.confidence,
        "cost_cut": round(cut_f, 4),
        "post_stop_rise_min": rise if isinstance(rise, (int, float)) else None,
        "post_stop_runs": int(fit_info.get("post_stop_runs", 0) or 0),
    }


# ------------------------------------------------------------------------------- predict
def predict(
    model: EmitterModel,
    *,
    now: datetime,
    reading: float | None,
    mass_f: float | None,
    emitter_f: float | None,
    inputs: Sequence[V4Input],
    tz: tzinfo,
    outdoor_now_f: float | None = None,
    forecast_now_f: float | None = None,
    hvac_action_now: str | None = None,
    run_elapsed_min: float | None = None,
    openness_prior: bool = True,
    ca_sleep_time: str | None = None,
    ca_wake_time: str | None = None,
    sleep_loop: SleepLoop | None = None,
) -> list[tuple[datetime, float]] | None:
    """Predict the primary reading at each ``inputs[k].ts`` (consecutive 15-minute grid points after ``now``).

    ``mass_f`` / ``emitter_f`` are the filtered hidden-mass and emitter states at ``now`` (:func:`step_mass`,
    :func:`step_emitter`); ``None`` starts the mass at the reading and the emitter at what a run in progress implies
    (``q_h`` if heating now, else 0). ``None`` result when confidence is "none", the reading is missing or there are
    no inputs. Same forecast correction, openness prior and in-progress-run handling as ``predictor_v4.predict``.

    ``sleep_loop`` (with ``ca_sleep_time`` / ``ca_wake_time``, display only) emulates the live remote-sensor
    outer loop (#1194) inside the sleep window exactly as ``predictor_v4.predict`` does (Issue #1553): the thermostat
    still regulates the room, its setpoints are the band edges moved by the loop step by step. This model has no sleep
    node, so the loop reads the room's own predicted reading (see ``_rollout_with_sleep_loop``). Without it, or with no
    step in the window, the result is exactly the single rollout, unchanged.
    """
    if model.confidence == "none" or not inputs:
        return None
    if reading is None or not math.isfinite(reading):
        return None
    h0 = float(reading)
    m0 = float(mass_f) if (mass_f is not None and math.isfinite(mass_f)) else h0
    act = (hvac_action_now or "").lower()
    heating_now = act == _ACTIVE_HEAT
    e0 = (
        float(emitter_f)
        if (emitter_f is not None and math.isfinite(emitter_f))
        else (model.house["q_h"] if heating_now else 0.0)
    )
    house = [model.house[k] for k in HOUSE_KEYS]
    hours = _sun_hours((i.ts for i in inputs), tz, model.fit)
    lead_h = [(i.ts.timestamp() - now.timestamp()) / 3600.0 for i in inputs]
    out = _corrected_outdoor(
        model.forecast,
        raw=[i.outdoor_f for i in inputs],
        hours=hours,
        lead_h=lead_h,
        now_hour=_local_hour(now, tz),
        outdoor_now=outdoor_now_f,
        forecast_now=forecast_now_f,
    )
    op = model.openness if openness_prior else None
    win = [1.0 if i.windows_open else 0.0 for i in inputs]
    fan = [1.0 if i.fan_running else 0.0 for i in inputs]
    if op is not None:
        for k in range(len(inputs)):
            hr = int((hours[k] - 0.125) % 24.0)
            if win[k] < 1.0:
                win[k] = op.window_by_hour[hr]
            if fan[k] < 1.0:
                fan[k] = op.fan_by_hour[hr]
    init_run: tuple[int, float] | None = None
    if act in (_ACTIVE_HEAT, _ACTIVE_COOL):
        init_run = (1 if heating_now else -1, float(run_elapsed_min) if run_elapsed_min is not None else 0.0)
    heat_sp = [i.heat_sp_f for i in inputs]
    cool_sp = [i.cool_sp_f for i in inputs]
    in_window = (
        [in_sleep_window(i.ts.astimezone(tz), ca_sleep_time, ca_wake_time) for i in inputs]
        if sleep_loop is not None
        else []
    )
    if sleep_loop is not None and any(in_window):
        roll = _rollout_with_sleep_loop(
            house,
            model.house["tau_e"],
            thermostat=model.thermostat,
            h0=h0,
            m0=m0,
            e0=e0,
            out=out,
            win=win,
            fan=fan,
            hours=hours,
            heat_sp=heat_sp,
            cool_sp=cool_sp,
            init_run=init_run,
            loop=sleep_loop,
            in_window=in_window,
        )
    else:
        roll = rollout(
            house,
            model.house["tau_e"],
            h0=h0,
            m0=m0,
            e0=e0,
            out=out,
            win=win,
            fan=fan,
            hours=hours,
            thermostat=model.thermostat,
            heat_sp=heat_sp,
            cool_sp=cool_sp,
            init_run=init_run,
        )
    return [(inp.ts, roll.primary[k]) for k, inp in enumerate(inputs)]


def control_rates(model: EmitterModel) -> dict[str, Any]:
    """The thermal-model scalars the rate decisions read (``predictor_v4.control_rates`` keys), from a fitted model.

    Phase 3 is selection and parity: the emitter's decisions read v4's scalars computed from the emitter model's own
    fitted house (the nine v4 parameters; ``tau_e`` is not used), by the same arithmetic. The lag-aware pre-heat lead
    (phase 4a) does not read these scalars: it steps the model through ``HouseStepper.step_heat`` (``step_heat`` here).
    ``{}`` while confidence is "none".
    """
    return rates_from_house(model.house, model.confidence, model.fit)


# ------------------------------------------------------------------------------ serialisation
def to_dict(model: EmitterModel) -> dict[str, Any]:
    th = model.thermostat
    return {
        "schema_version": model.schema_version,
        "engine": EMITTER_ENGINE_ID,
        "fitted_at": model.fitted_at,
        "primary": model.primary,
        "house": {k: float(model.house[k]) for k in EMITTER_KEYS},
        "tau_bounds": [float(model.tau_bounds[0]), float(model.tau_bounds[1])],
        "thermostat": {
            "on_below_f": th.on_below_f,
            "on_above_f": th.on_above_f,
            "burst_minutes": th.burst_minutes,
            "reading_step_f": th.reading_step_f,
            "burst_cool_minutes": th.burst_cool_minutes,
            "off_above_f": th.off_above_f,
            "off_below_f": th.off_below_f,
            "min_run_heat_min": th.min_run_heat_min,
            "min_run_cool_min": th.min_run_cool_min,
            "max_run_heat_min": th.max_run_heat_min,
            "max_run_cool_min": th.max_run_cool_min,
            "calibrated": th.calibrated,
        },
        "openness": (
            None
            if model.openness is None
            else {
                "window_by_hour": [float(v) for v in model.openness.window_by_hour],
                "fan_by_hour": [float(v) for v in model.openness.fan_by_hour],
                "days": float(model.openness.days),
            }
        ),
        "forecast": {
            "hourly_bias_f": [float(v) for v in model.forecast.hourly_bias_f],
            "nowcast_tau_h": float(model.forecast.nowcast_tau_h),
        },
        "fit": _jsonable(model.fit),
        "confidence": model.confidence,
    }


def _jsonable(v: Any) -> Any:
    if isinstance(v, Mapping):
        return {str(k): _jsonable(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, bool) or v is None or isinstance(v, str):
        return v
    if isinstance(v, (int, float)):
        return v if math.isfinite(v) else None
    return str(v)


def _opt_pos(v: Any) -> float | None:
    return None if v is None else float(v)


def from_dict(d: Any) -> EmitterModel | None:
    """Rebuild a model from :func:`to_dict` output; ``None`` on an unknown schema or any malformed field."""
    try:
        if not isinstance(d, Mapping) or d.get("schema_version") != EMITTER_SCHEMA_VERSION:
            return None
        primary = d["primary"]
        if not isinstance(primary, str):
            return None
        tb_raw = d.get("tau_bounds", list(TAU_E_BOUNDS))
        tau_bounds = (float(tb_raw[0]), float(tb_raw[1]))
        if not (_finite(tau_bounds[0]) and _finite(tau_bounds[1]) and 0.0 < tau_bounds[0] < tau_bounds[1]):
            return None
        house_raw = d["house"]
        house = {k: float(house_raw[k]) for k in EMITTER_KEYS}
        if not all(_finite(v) for v in house.values()):
            return None
        house["c_mh"] = max(HOUSE_BOUNDS["c_mh"][0], house["c_mh"])
        for k in HOUSE_KEYS:  # v4's nine: this model has no ventilation terms (Issue #1914)
            lo, hi = HOUSE_BOUNDS[k]
            if not lo - 1e-9 <= house[k] <= hi + 1e-9:
                return None
        if not tau_bounds[0] - 1e-9 <= house["tau_e"] <= tau_bounds[1] + 1e-9:
            return None
        th = d["thermostat"]
        thermostat = V4Thermostat(
            on_below_f=float(th["on_below_f"]),
            on_above_f=float(th["on_above_f"]),
            burst_minutes=float(th["burst_minutes"]),
            reading_step_f=float(th["reading_step_f"]),
            burst_cool_minutes=_opt_pos(th.get("burst_cool_minutes")),
            off_above_f=float(th.get("off_above_f", 0.0)),
            off_below_f=float(th.get("off_below_f", 0.0)),
            min_run_heat_min=_opt_pos(th.get("min_run_heat_min")),
            min_run_cool_min=_opt_pos(th.get("min_run_cool_min")),
            max_run_heat_min=_opt_pos(th.get("max_run_heat_min")),
            max_run_cool_min=_opt_pos(th.get("max_run_cool_min")),
            calibrated=bool(th.get("calibrated", False)),
        )
        if not all(
            _finite(v)
            for v in (
                thermostat.on_below_f,
                thermostat.on_above_f,
                thermostat.burst_minutes,
                thermostat.off_above_f,
                thermostat.off_below_f,
                thermostat.reading_step_f,
            )
        ):
            return None
        optional = (
            thermostat.min_run_heat_min,
            thermostat.min_run_cool_min,
            thermostat.max_run_heat_min,
            thermostat.max_run_cool_min,
            thermostat.burst_cool_minutes,
        )
        if any(v is not None and (not _finite(v) or v <= 0) for v in optional) or thermostat.burst_minutes <= 0:
            return None
        fc = d["forecast"]
        bias = tuple(float(v) for v in fc["hourly_bias_f"])
        tau_fc = float(fc["nowcast_tau_h"])
        if len(bias) != 24 or not all(math.isfinite(v) for v in bias) or not math.isfinite(tau_fc) or tau_fc <= 0:
            return None
        fit_info = d.get("fit", {})
        conf = d["confidence"]
        fitted_at = d["fitted_at"]
        if not isinstance(fit_info, Mapping) or conf not in CONFIDENCE_VALUES or not isinstance(fitted_at, str):
            return None
        openness: V4Openness | None = None
        op_raw = d.get("openness")
        if op_raw is not None:
            wbh = tuple(float(v) for v in op_raw["window_by_hour"])
            fbh = tuple(float(v) for v in op_raw["fan_by_hour"])
            if len(wbh) != 24 or len(fbh) != 24 or not all(math.isfinite(v) and 0.0 <= v <= 1.0 for v in (*wbh, *fbh)):
                return None
            openness = V4Openness(wbh, fbh, float(op_raw.get("days", 0.0)))
        return EmitterModel(
            schema_version=EMITTER_SCHEMA_VERSION,
            fitted_at=fitted_at,
            primary=primary,
            house=house,
            thermostat=thermostat,
            forecast=EmitterForecast(hourly_bias_f=bias, nowcast_tau_h=tau_fc),
            fit=dict(fit_info),
            confidence=conf,
            openness=openness,
            tau_bounds=tau_bounds,
        )
    except KeyError, TypeError, ValueError, AttributeError, IndexError:
        return None
