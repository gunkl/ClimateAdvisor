"""Tests for the emitter-heating predictor (Issue #1775, phase 0).

A synthetic house heated through an emitter with a KNOWN time constant is simulated by an independent implementation
(1-minute integration of the continuous physics and a hysteretic thermostat, in this file, not the module under
test); the fitter must recover ``tau_e`` and the house, and beat v4 (which has no emitter state) on the same data.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import math
import random
import sys
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from custom_components.climate_advisor import predictor_emitter as pe
from custom_components.climate_advisor import predictor_v4 as p4
from custom_components.climate_advisor.predictor_v4 import V4Input, V4Sample

TZ = ZoneInfo("America/Los_Angeles")
ROOM = "sensor.room"
START = datetime(2026, 1, 5, 0, 0, tzinfo=UTC)
TRUE = {"a_o": 0.04, "c_hm": 0.5, "c_mh": 0.15, "s": 0.5, "phase": 3.0, "q_h": 7.0}


def _sun(hour: float, phase: float) -> float:
    e = hour - phase
    return math.sin((e - 8.0) * math.pi / 10.0) if 8.0 <= e < 18.0 else 0.0


def _outdoor(t_min: float, wave: float) -> float:
    hr = (t_min % 1440) / 60.0
    return (
        38.0
        + 9.0 * math.sin((hr - 9.0) / 24.0 * 2 * math.pi)
        + 6.0 * math.sin(t_min / 1440.0 * 2 * math.pi / 3.7 + wave)
    )


def simulate(
    tau_e: float,
    *,
    days: int = 30,
    seed: int = 1,
    noise_c: float = 0.05,
    round_c: float = 0.1,
    on_below: float = 0.5,
    off_above: float = 0.0,
    forced_air: bool = False,
    fixed_run: int | None = None,
    sensor_lag: float = 0.0,
    transitions: list[tuple[datetime, bool, float, float]] | None = None,
) -> list[V4Sample]:
    """The plant: continuous physics at 1-minute resolution, readings on the 15-minute grid.

    Closed loop by default (setpoint 70 F 06:00-22:00, 64 F at night; hysteretic thermostat on the rounded reading).
    ``fixed_run`` instead runs the heater once a day from 06:00 for that many minutes (an open-loop schedule).
    ``sensor_lag`` (hours) puts a first-order lag between the air and the sensor the thermostat AND the log read.
    ``forced_air`` (or ``tau_e <= 0``) makes the heat act on the air at once. ``transitions`` collects every heater
    on / off change as ``(time, now_on, room F, outdoor F)`` (a chart_log writes a row at each action change)."""
    rng = random.Random(seed)
    wave = rng.uniform(0.0, 6.28)
    h = m = sensed = 66.0
    e = 0.0
    alpha = 0.0 if (forced_air or tau_e <= 0) else math.exp(-(1 / 60.0) / tau_e)
    on = False
    was_on = False
    out: list[V4Sample] = []
    for k in range(days * 96 + 1):
        ts = START + timedelta(minutes=15 * k)
        loc = ts.astimezone(TZ)
        sp = 70.0 if 6 <= loc.hour + loc.minute / 60.0 < 22 else 64.0
        heat_min = 0
        if k > 0:
            for mi in range(15):
                t_min = 15 * (k - 1) + mi
                tl = (START + timedelta(minutes=t_min)).astimezone(TZ)
                hh = tl.hour + tl.minute / 60.0
                sp_m = 70.0 if 6 <= hh < 22 else 64.0
                if fixed_run is not None:
                    mins = tl.hour * 60 + tl.minute
                    on = 360 <= mins < 360 + fixed_run
                else:
                    reading = round((sensed - 32) / 1.8 / round_c) * round_c * 1.8 + 32
                    if on and reading >= sp_m + off_above - 1e-9:
                        on = False
                    elif not on and reading <= sp_m - on_below + 1e-9:
                        on = True
                if transitions is not None and on != was_on:
                    transitions.append((START + timedelta(minutes=t_min), on, sensed, _outdoor(t_min, wave)))
                was_on = on
                heat_min += 1 if on else 0
                e = alpha * e + (1 - alpha) * TRUE["q_h"] * (1.0 if on else 0.0)
                dh = (
                    TRUE["a_o"] * (_outdoor(t_min, wave) - h)
                    + TRUE["c_hm"] * (m - h)
                    + TRUE["s"] * _sun(hh, TRUE["phase"])
                    + e
                )
                h += dh / 60.0
                m += TRUE["c_mh"] * (h - m) / 60.0
                sensed = h if sensor_lag <= 0 else sensed + (h - sensed) / 60.0 / sensor_lag
        rd_c = (sensed - 32) / 1.8 + rng.gauss(0.0, noise_c)
        rd_c = round(rd_c / round_c) * round_c
        out_f = _outdoor(15 * k, wave)
        out.append(
            V4Sample(
                ts=ts,
                outdoor_f=out_f,
                forecast_outdoor_f=out_f,
                hvac_action="heating" if (k > 0 and on) else "idle",
                fan_running=False,
                windows_open=False,
                heat_sp_f=sp,
                cool_sp_f=None,
                readings={ROOM: rd_c * 1.8 + 32},
                heat_duty=heat_min / 15.0,
                cool_duty=0.0,
            )
        )
    return out


@cache
def _data(tau_e: float, **kw: object) -> tuple[V4Sample, ...]:
    return tuple(simulate(tau_e, **kw))  # type: ignore[arg-type]


@cache
def _emit(tau_e: float, slow: bool = False, **kw: object) -> pe.EmitterModel:
    s = list(_data(tau_e, **kw))
    return pe.fit(s, primary=ROOM, tz=TZ, now=s[-1].ts, tau_bounds=pe.TAU_E_BOUNDS_SLOW if slow else pe.TAU_E_BOUNDS)


@cache
def _v4(tau_e: float, **kw: object) -> p4.V4Model:
    s = list(_data(tau_e, **kw))
    return p4.fit(s, primary=ROOM, sensors=[ROOM], tz=TZ, now=s[-1].ts)


# ---------------------------------------------------------------------------- nesting: tau_e = 0 is v4
def _random_inputs(n: int, seed: int = 3) -> dict[str, list[float]]:
    rng = random.Random(seed)
    return {
        "out": [35 + 10 * math.sin(k / 9.0) + rng.uniform(-1, 1) for k in range(n)],
        "win": [1.0 if 20 <= k < 30 else 0.0 for k in range(n)],
        "fan": [1.0 if 50 <= k < 60 else 0.0 for k in range(n)],
        "hours": [(k * 0.25 + 5.0) % 24.0 for k in range(n)],
        "uh": [rng.choice([0.0, 0.0, 0.3, 1.0]) for _ in range(n)],
        "uc": [rng.choice([0.0, 0.0, 0.0, 0.5]) for _ in range(n)],
    }


@pytest.mark.parametrize("tau_e", [0.0, 1e-12])
def test_tau_zero_replay_matches_v4_rollout_exactly(tau_e: float) -> None:
    house = [p4.HOUSE_START[k] for k in p4.HOUSE_KEYS]
    x = _random_inputs(120)
    v4 = p4.rollout(
        house,
        [],
        h0=66.0,
        m0=65.0,
        b0=[],
        out=x["out"],
        win=x["win"],
        fan=x["fan"],
        hours=x["hours"],
        heat_u=x["uh"],
        cool_u=x["uc"],
    )
    em = pe.rollout(
        house,
        tau_e,
        h0=66.0,
        m0=65.0,
        e0=0.0,
        out=x["out"],
        win=x["win"],
        fan=x["fan"],
        hours=x["hours"],
        heat_u=x["uh"],
        cool_u=x["uc"],
    )
    assert em.primary == pytest.approx(v4.primary, abs=1e-12)
    assert em.mass_end == pytest.approx(v4.mass_end, abs=1e-12)


@pytest.mark.parametrize("tau_e", [0.0, 0.3, 2.0])
def test_fit_hot_loop_matches_the_public_rollout(tau_e: float) -> None:
    """``_roll_replay`` (the fit's lean loop) is the public replay rollout, step for step."""
    house = [p4.HOUSE_START[k] for k in p4.HOUSE_KEYS]
    x = _random_inputs(120)
    kw = {"out": x["out"], "win": x["win"], "fan": x["fan"], "hours": x["hours"]}
    pub = pe.rollout(house, tau_e, h0=66.0, m0=65.0, e0=3.0, heat_u=x["uh"], cool_u=x["uc"], **kw)
    lean = pe._roll_replay(house, tau_e, 66.0, 65.0, 3.0, x["out"], x["win"], x["fan"], x["hours"], x["uh"], x["uc"])
    assert lean == pytest.approx(pub.primary, abs=1e-9)


def test_tau_zero_cooling_emulation_matches_v4() -> None:
    """Cooling is direct into the air in both models, so a cooling-only emulated rollout is v4's."""
    house = [p4.HOUSE_START[k] for k in p4.HOUSE_KEYS]
    x = _random_inputs(96)
    th = p4.thermostat_default()
    csp: list[float | None] = [72.0] * 96
    out = [85.0] * 96
    kw = {
        "out": out,
        "win": [0.0] * 96,
        "fan": [0.0] * 96,
        "hours": x["hours"],
        "thermostat": th,
        "cool_sp": csp,
        "heat_sp": [None] * 96,
    }
    v4 = p4.rollout(house, [], h0=75.0, m0=74.0, b0=[], **kw)
    em = pe.rollout(house, 0.0, h0=75.0, m0=74.0, e0=0.0, **kw)
    assert em.primary == pytest.approx(v4.primary, abs=1e-12)
    assert em.cool_duty == pytest.approx(v4.cool_duty, abs=1e-12)


def test_slow_emitter_lags_and_keeps_heating_after_off() -> None:
    house = [p4.HOUSE_START[k] for k in p4.HOUSE_KEYS]
    n = 24
    kw = {"out": [40.0] * n, "win": [0.0] * n, "fan": [0.0] * n, "hours": [0.0] * n}
    uh = [1.0] * 8 + [0.0] * 16
    fast = pe.rollout(house, 0.0, h0=66.0, m0=66.0, e0=0.0, heat_u=uh, **kw)
    slow = pe.rollout(house, 1.5, h0=66.0, m0=66.0, e0=0.0, heat_u=uh, **kw)
    assert slow.primary[3] < fast.primary[3] - 0.5  # slower to warm
    # after the heat goes off the slow house still rises (fast: already falling)
    assert slow.primary[9] > slow.primary[7]
    assert fast.primary[9] < fast.primary[7]


def test_exact_discretisation_is_stable_for_any_tau() -> None:
    house = [p4.HOUSE_START[k] for k in p4.HOUSE_KEYS]
    n = 200
    kw = {"out": [40.0] * n, "win": [0.0] * n, "fan": [0.0] * n, "hours": [0.0] * n, "heat_u": [1.0] * n}
    for tau in (1e-3, 0.05, 1.0, 8.0, 500.0):
        r = pe.rollout(house, tau, h0=66.0, m0=66.0, e0=0.0, **kw)
        assert all(math.isfinite(v) and 0.0 < v < 200.0 for v in r.primary)
        assert 0.0 <= pe.emitter_alpha(tau) <= 1.0
        assert 0.0 <= pe.beta_mean(tau) <= 1.0


# ---------------------------------------------------------------------------- emulator
def test_emulated_thermostat_overshoots_after_stop_only_with_an_emitter() -> None:
    house = [p4.HOUSE_START[k] for k in p4.HOUSE_KEYS]
    n = 48
    th = dataclasses.replace(p4.thermostat_default(), on_below_f=0.5, off_above_f=0.0)
    kw = {
        "out": [45.0] * n,
        "win": [0.0] * n,
        "fan": [0.0] * n,
        "hours": [0.0] * n,
        "thermostat": th,
        "heat_sp": [70.0] * n,
        "cool_sp": [None] * n,
    }
    sp = 70.0

    def post_stop_peak(tau: float) -> tuple[float, float]:
        r = pe.rollout(house, tau, h0=66.0, m0=66.0, e0=0.0, **kw)
        stop = next(k for k in range(1, n) if r.heat_duty[k - 1] > 0 and r.heat_duty[k] == 0)
        # the reading that ended the run, and the highest it climbs in the next hour
        return r.primary[stop - 1], max(r.primary[stop : stop + 4])

    at_stop0, peak0 = post_stop_peak(0.0)
    at_stop1, peak1 = post_stop_peak(1.0)
    assert at_stop0 >= sp - 0.05  # no emitter: the run ends on the stop point
    assert peak0 <= at_stop0 + 0.1  # and the room turns down as soon as the heat stops
    # emitter: the run ends early on the heat the emitter holds, which then carries the room up to the stop point
    assert at_stop1 < sp - 0.05
    assert peak1 >= sp + 0.3  # and the room overshoots the stop point (the heat stored in the emitter is real)


@pytest.mark.parametrize("tau_e", [0.0, 0.05, 0.06])
def test_emulated_heating_with_no_emitter_is_v4s_emulator_exactly(tau_e: float) -> None:
    """tau_e at or below TAU_NEGLIGIBLE_H: the emulated heating path (not only the replay) is v4's, step for step."""
    house = [p4.HOUSE_START[k] for k in p4.HOUSE_KEYS]
    n = 96
    x = _random_inputs(n)
    th = dataclasses.replace(
        p4.thermostat_default(), on_below_f=0.5, off_above_f=0.3, min_run_heat_min=15.0, max_run_heat_min=60.0
    )
    sp: list[float | None] = [68.0 + (2.0 if 30 < k < 60 else 0.0) for k in range(n)]
    kw = {
        "out": [40.0] * n,
        "win": x["win"],
        "fan": x["fan"],
        "hours": x["hours"],
        "thermostat": th,
        "heat_sp": sp,
        "cool_sp": [None] * n,
    }
    v4 = p4.rollout(house, [], h0=65.0, m0=65.0, b0=[], **kw)
    em = pe.rollout(house, tau_e, h0=65.0, m0=65.0, e0=0.0, **kw)
    assert em.primary == pytest.approx(v4.primary, abs=1e-12)
    assert em.heat_duty == pytest.approx(v4.heat_duty, abs=1e-12)
    assert any(0.0 < u < 1.0 for u in v4.heat_duty) and max(v4.heat_duty) == 1.0  # a real mix of full and partial steps


def test_emulated_heating_honours_the_longest_run() -> None:
    house = [p4.HOUSE_START[k] for k in p4.HOUSE_KEYS]
    n = 24
    capped = dataclasses.replace(p4.thermostat_default(), on_below_f=0.5, max_run_heat_min=30.0, min_run_heat_min=15.0)
    kw = {
        "out": [20.0] * n,
        "win": [0.0] * n,
        "fan": [0.0] * n,
        "hours": [0.0] * n,
        "heat_sp": [75.0] * n,
        "cool_sp": [None] * n,
    }
    r = pe.rollout(house, 1.0, h0=60.0, m0=60.0, e0=0.0, thermostat=capped, **kw)
    run = 0
    for u in r.heat_duty:  # a far-off setpoint: every run ends at the cap and the next step starts another
        run = run + 1 if u > 0 else 0
        assert run <= 2 or u <= 1.0
    assert r.heat_duty[1] <= 1.0 and sum(r.heat_duty[:2]) <= 2.0
    uncapped = pe.rollout(
        house, 1.0, h0=60.0, m0=60.0, e0=0.0, thermostat=dataclasses.replace(capped, max_run_heat_min=None), **kw
    )
    assert uncapped.heat_duty == [1.0] * n  # without the cap the heat never lets go on a cold day


def test_stored_emitter_heat_ends_the_run_early() -> None:
    """With a full emitter the room reaches the stop point on stored heat: less duty than a cold emitter needs."""
    house = [p4.HOUSE_START[k] for k in p4.HOUSE_KEYS]
    th = dataclasses.replace(p4.thermostat_default(), on_below_f=0.5, off_above_f=0.0, min_run_heat_min=0.0)
    kw = {
        "out": [45.0] * 8,
        "win": [0.0] * 8,
        "fan": [0.0] * 8,
        "hours": [0.0] * 8,
        "thermostat": th,
        "heat_sp": [70.0] * 8,
        "cool_sp": [None] * 8,
    }
    cold = pe.rollout(house, 1.0, h0=69.0, m0=69.0, e0=0.0, **kw)
    hot = pe.rollout(house, 1.0, h0=69.0, m0=69.0, e0=house[7], **kw)
    assert sum(hot.heat_duty[:2]) < sum(cold.heat_duty[:2])


# ---------------------------------------------------------------------------- fitting: recovery
@pytest.mark.parametrize("tau", [0.25, 0.5, 1.0, 2.0])
def test_recovers_tau_and_a_o_on_a_closed_loop_plant(tau: float) -> None:
    m = _emit(tau)
    assert m.confidence in ("low", "ok")
    assert m.house["tau_e"] == pytest.approx(tau, rel=0.25)
    assert m.house["a_o"] == pytest.approx(TRUE["a_o"], rel=0.2)
    assert pe.emitter_diagnostics(m)["cost_cut"] > 0.3


@pytest.mark.parametrize("tau", [0.5, 1.0])
def test_v4_underestimates_a_o_where_the_emitter_model_does_not(tau: float) -> None:
    v4 = _v4(tau)
    assert v4.house["a_o"] < TRUE["a_o"] * 0.75  # v4 reads the emitter lag as a better-insulated house
    assert _emit(tau).house["a_o"] > v4.house["a_o"] * 1.3


def test_fixed_schedule_noiseless_reproduces_the_prior_evidence() -> None:
    """One 473-minute run a day, no noise, readings rounded to 0.1 C (the #1775 idealised evidence)."""
    kw = {"noise_c": 0.0, "fixed_run": 473, "days": 20}
    for tau in (0.5, 1.0):
        v4, em = _v4(tau, **kw), _emit(tau, **kw)
        assert v4.house["a_o"] < TRUE["a_o"] * 0.7  # v4 under-estimates a_o by 30 % or more
        assert em.house["a_o"] > TRUE["a_o"] * 0.8
        assert em.house["tau_e"] == pytest.approx(tau, rel=0.2)
        # first-hour warm-up from the start of the run, replaying the recorded duty
        s = list(_data(tau, **kw))
        i = next(
            k for k in range(1, len(s)) if s[k].heat_duty and s[k].heat_duty > 0 and not s[k - 1].heat_duty and k > 960
        )
        actual = s[i + 3].readings[ROOM] - s[i - 1].readings[ROOM]
        v4_rise = _replay_rise_v4(v4, s, i - 1, 4) - s[i - 1].readings[ROOM]
        em_rise = _replay_rise_emitter(em, s, i - 1, 4) - s[i - 1].readings[ROOM]
        assert v4_rise - actual > 0.2  # v4 warms up too fast in the first hour
        assert abs(em_rise - actual) < abs(v4_rise - actual) / 2


def _inputs_of(s: list[V4Sample], i: int, n: int) -> dict[str, list[float]]:
    sl = s[i + 1 : i + 1 + n]
    return {
        "out": [x.outdoor_f or 0.0 for x in sl],
        "win": [0.0] * n,
        "fan": [0.0] * n,
        "hours": [p4._local_hour(x.ts, TZ) for x in sl],
        "uh": [p4._heat_u(x) for x in sl],
        "uc": [0.0] * n,
    }


def _replay_rise_v4(m: p4.V4Model, s: list[V4Sample], i: int, n: int) -> float:
    x = _inputs_of(s, i, n)
    mass = _mass_at(s, i, m.house["c_mh"])
    house = [m.house[k] for k in p4.HOUSE_KEYS]
    return p4.rollout(
        house,
        [],
        h0=s[i].readings[ROOM],
        m0=mass,
        b0=[],
        out=x["out"],
        win=x["win"],
        fan=x["fan"],
        hours=x["hours"],
        heat_u=x["uh"],
        cool_u=x["uc"],
    ).primary[n - 1]


def _replay_rise_emitter(m: pe.EmitterModel, s: list[V4Sample], i: int, n: int) -> float:
    x = _inputs_of(s, i, n)
    mass = _mass_at(s, i, m.house["c_mh"])
    e = 0.0
    for sm in s[max(0, i - 96) : i + 1]:
        e = pe.step_emitter(m, emitter_f=e, sample=sm)
    house = [m.house[k] for k in p4.HOUSE_KEYS]
    return pe.rollout(
        house,
        m.house["tau_e"],
        h0=s[i].readings[ROOM],
        m0=mass,
        e0=e,
        out=x["out"],
        win=x["win"],
        fan=x["fan"],
        hours=x["hours"],
        heat_u=x["uh"],
        cool_u=x["uc"],
    ).primary[n - 1]


def _mass_at(s: list[V4Sample], i: int, c_mh: float) -> float:
    mass: float | None = None
    for sm in s[max(0, i - 192) : i + 1]:
        r = sm.readings[ROOM]
        mass = r if mass is None else mass + c_mh * 0.25 * (r - mass)
    assert mass is not None
    return mass


def test_underfloor_time_constant_needs_the_slow_bounds() -> None:
    slow = _emit(4.0, slow=True)
    assert slow.tau_bounds == pe.TAU_E_BOUNDS_SLOW
    assert slow.house["tau_e"] == pytest.approx(4.0, rel=0.25)
    capped = _emit(4.0)
    assert capped.house["tau_e"] <= pe.TAU_E_BOUNDS[1] + 1e-9


def test_forced_air_plant_collapses_tau_and_the_diagnostics_show_no_lag() -> None:
    m = _emit(1.0, forced_air=True)
    d = pe.emitter_diagnostics(m)
    assert m.house["tau_e"] < 0.15  # toward the 0.05 h lower bound
    assert d["cost_cut"] < 0.05
    assert d["post_stop_rise_min"] is not None and d["post_stop_rise_min"] <= 15.0
    assert set(d) == {"tau_e_h", "confidence", "cost_cut", "post_stop_rise_min", "post_stop_runs"}
    assert "suggest" not in d


def test_a_slow_sensor_inflates_tau_e_on_a_forced_air_house() -> None:
    """Known limitation (spec, Selection): a sensor's own lag fits like an emitter, which is why the user chooses."""
    plain = _emit(1.0, forced_air=True)
    lagged = _emit(1.0, forced_air=True, sensor_lag=0.5)
    assert plain.house["tau_e"] < 0.15
    assert lagged.house["tau_e"] > 0.3
    assert pe.emitter_diagnostics(lagged)["cost_cut"] > 0.5


def test_no_integration_module_imports_the_emitter_model() -> None:
    root = Path(pe.__file__).parent
    for f in root.glob("*.py"):
        # emitter_shadow.py (Issue #1775 phase 2) is the pure caller the coordinator reaches the model through
        # (test_emitter_shadow_1775.py); prediction_engines.py (phase 3) registers it as an engine and reads its control
        # rates through the engine interface. emitter_runs.py (Issue #1956) is the pure run observer: it asks the model
        # what a stop's coast should be, to score it. No decision module may import it.
        if f.name in ("predictor_emitter.py", "emitter_shadow.py", "prediction_engines.py", "emitter_runs.py"):
            continue
        assert "predictor_emitter" not in f.read_text(encoding="utf-8"), f.name


@cache
def _walk_forward(tau: float, forced_air: bool = False, seed: int = 1) -> dict[str, dict[int, float]]:
    """Fit on the first 24 days, predict hourly anchors of the last 6 with the emulated thermostat: MAE by lead."""
    s = list(_data(tau, forced_air=forced_air, seed=seed))
    cut = 24 * 96
    train = s[:cut]
    me = pe.fit(train, primary=ROOM, tz=TZ, now=train[-1].ts)
    m4 = p4.fit(train, primary=ROOM, sensors=[ROOM], tz=TZ, now=train[-1].ts)
    errs: dict[str, dict[int, list[float]]] = {"em": {1: [], 4: [], 12: []}, "v4": {1: [], 4: [], 12: []}}
    mass_e: float | None = None
    mass_4: float | None = None
    e: float | None = None
    for i in range(cut, len(s) - 49):
        sm = s[i]
        rd = sm.readings[ROOM]
        mass_e = pe.step_mass(me, mass_f=mass_e, reading=rd)
        mass_4 = p4.step_mass(m4, mass_f=mass_4, readings=sm.readings)
        e = pe.step_emitter(me, emitter_f=e, sample=sm)
        if (i - cut) % 4 or i - cut < 96:
            continue
        inputs = [
            V4Input(ts=s[i + k].ts, outdoor_f=s[i + k].outdoor_f or 0.0, heat_sp_f=s[i + k].heat_sp_f, cool_sp_f=None)
            for k in range(1, 49)
        ]
        act = "heating" if p4._heat_u(sm) > 0 else None
        run = p4.run_state_at(s, i)
        kw = {
            "now": sm.ts,
            "inputs": inputs,
            "tz": TZ,
            "hvac_action_now": act,
            "run_elapsed_min": None if run is None else run[1],
        }
        pr_e = pe.predict(me, reading=rd, mass_f=mass_e, emitter_f=e, **kw)
        pr_4 = p4.predict(m4, readings={ROOM: rd}, mass_f=mass_4, **kw)
        assert pr_e is not None and pr_4 is not None
        for lead in (1, 4, 12):
            actual = s[i + lead * 4].readings[ROOM]
            errs["em"][lead].append(abs(pr_e[lead * 4 - 1][1] - actual))
            errs["v4"][lead].append(abs(pr_4[ROOM][lead * 4 - 1][1] - actual))
    return {k: {lead: sum(v) / len(v) for lead, v in d.items()} for k, d in errs.items()}


SEEDS = (1, 2, 3, 4, 5)  # fixed in advance, not chosen to pass


def _mean_delta(tau: float, forced: bool) -> dict[int, float]:
    """Mean over SEEDS of (emitter MAE - v4 MAE) per lead, F. One seed is one noise draw and one weather wave: the
    per-seed delta has a spread of 0.01-0.09 F (measured, see the spec), so only the mean is asserted."""
    runs = [_walk_forward(tau, forced, sd) for sd in SEEDS]
    return {lead: sum(r["em"][lead] - r["v4"][lead] for r in runs) / len(runs) for lead in (1, 4, 12)}


@pytest.mark.parametrize(
    ("tau", "forced", "better_1h", "better_4h", "max_12h"),
    [
        # measured 5-seed means (em - v4): tau 0.5 -0.036 / -0.067 / +0.012; tau 1 -0.063 / -0.051 / -0.002;
        # tau 2 -0.171 / -0.165 / -0.060; forced air +0.003 / -0.013 / +0.008. The bounds keep a margin over the
        # standard error of a 5-seed mean (about 0.02-0.04 F); at 12 h no better-than-v4 claim is made.
        (0.5, False, 0.0, -0.03, 0.05),
        (1.0, False, -0.03, -0.03, 0.05),
        (2.0, False, -0.08, -0.08, 0.05),
        (1.0, True, None, None, 0.03),
    ],
)
def test_walk_forward_mean_against_v4_over_seeds(
    tau: float, forced: bool, better_1h: float | None, better_4h: float | None, max_12h: float
) -> None:
    d = _mean_delta(tau, forced)
    if forced:  # no emitter: within noise of v4 at every lead
        assert all(abs(v) <= 0.03 for v in d.values()), d
    else:
        assert better_1h is not None and better_4h is not None
        assert d[1] <= better_1h and d[4] <= better_4h, d
    assert d[12] <= max_12h, d


# ---------------------------------------------------------------------------- degenerate input, schema, determinism
def test_thin_data_returns_confidence_none_without_raising() -> None:
    s = list(_data(1.0))
    assert pe.fit(s[:10], primary=ROOM, tz=TZ, now=s[10].ts).confidence == "none"
    short = pe.fit(s[: 2 * 96], primary=ROOM, tz=TZ, now=s[2 * 96].ts)
    assert short.confidence == "none"
    assert pe.predict(short, now=s[0].ts, reading=66.0, mass_f=None, emitter_f=None, inputs=[], tz=TZ) is None


def test_to_dict_from_dict_round_trip() -> None:
    m = _emit(1.0)
    d = pe.to_dict(m)
    back = pe.from_dict(json.loads(json.dumps(d)))
    assert back is not None
    assert pe.to_dict(back) == d
    assert back.house == m.house and back.thermostat == m.thermostat and back.tau_bounds == m.tau_bounds
    assert d["schema_version"] == pe.EMITTER_SCHEMA_VERSION == 1


def test_from_dict_rejects_malformed() -> None:
    d = pe.to_dict(_emit(1.0))
    assert pe.from_dict(None) is None
    assert pe.from_dict({**d, "schema_version": 2}) is None
    assert pe.from_dict({**d, "house": {**d["house"], "tau_e": 9.0}}) is None  # above the stored bounds
    assert pe.from_dict({**d, "house": {**d["house"], "q_h": float("nan")}}) is None
    broken = dict(d)
    del broken["house"]
    assert pe.from_dict(broken) is None
    assert pe.from_dict({**d, "confidence": "great"}) is None


def test_fit_is_deterministic() -> None:
    s = list(_data(0.5, days=8))
    a = pe.fit(s, primary=ROOM, tz=TZ, now=s[-1].ts)
    b = pe.fit(s, primary=ROOM, tz=TZ, now=s[-1].ts)
    assert pe.to_dict(a) == pe.to_dict(b)


def test_engine_constants() -> None:
    assert pe.EMITTER_ENGINE_ID == "emitter"
    assert pe.EMITTER_ENGINE_LABEL == "Radiator / underfloor model"


def test_post_stop_rise_minutes_forced_air_vs_emitter() -> None:
    fa, _ = pe.post_stop_rise_minutes(list(_data(1.0, forced_air=True)), primary=ROOM)
    em, n = pe.post_stop_rise_minutes(list(_data(1.0)), primary=ROOM)
    assert fa is not None and em is not None and n >= 5
    assert fa <= 15.0
    assert em >= 15.0 and em > fa


# ---------------------------------------------------------------------------- edges and malformed input
def test_step_mass_edges() -> None:
    m = _emit(1.0)
    assert pe.step_mass(m, mass_f=60.0, reading=None) == 60.0
    assert math.isnan(pe.step_mass(m, mass_f=None, reading=None))
    assert pe.step_mass(m, mass_f=None, reading=65.0) == 65.0
    assert pe.step_mass(m, mass_f=float("nan"), reading=65.0) == 65.0
    assert pe.step_mass(m, mass_f=60.0, reading=70.0) == pytest.approx(60.0 + m.house["c_mh"] * 0.25 * 10.0)


def test_no_heating_recorded_freezes_tau_and_never_raises() -> None:
    s = list(_data(1.0, days=10, on_below=100.0))  # the heater never starts
    m = pe.fit(s, primary=ROOM, tz=TZ, now=s[-1].ts)
    assert m.fit["heat_seen"] is False
    assert "tau_e" in m.fit["frozen"]
    assert m.confidence in ("none", "low")


@pytest.mark.parametrize(
    "mutate",
    [
        lambda d: d.update(primary=3),
        lambda d: d.update(fitted_at=3),
        lambda d: d.update(tau_bounds=[0.0, 3.0]),
        lambda d: d.update(tau_bounds=[1.0, 0.5]),
        lambda d: d["thermostat"].update(burst_minutes=0.0),
        lambda d: d["thermostat"].update(on_below_f=float("inf")),
        lambda d: d["thermostat"].update(min_run_heat_min=-1.0),
        lambda d: d["forecast"].update(hourly_bias_f=[0.0] * 23),
        lambda d: d["forecast"].update(nowcast_tau_h=0.0),
        lambda d: d.update(openness={"window_by_hour": [0.0] * 24, "fan_by_hour": [2.0] * 24, "days": 1.0}),
        lambda d: d["house"].update(a_o=5.0),
        lambda d: d.update(fit=[1, 2]),
    ],
)
def test_from_dict_rejects_each_malformed_field(mutate) -> None:
    d = json.loads(json.dumps(pe.to_dict(_emit(1.0))))
    mutate(d)
    assert pe.from_dict(d) is None


def test_to_dict_keeps_a_non_finite_or_odd_fit_value_serialisable() -> None:
    m = dataclasses.replace(_emit(1.0), fit={"x": float("nan"), "y": {"z": (1, 2)}, "w": object.__name__, "s": {1}})
    d = json.loads(json.dumps(pe.to_dict(m)))
    assert d["fit"]["x"] is None and d["fit"]["y"]["z"] == [1, 2]
    assert isinstance(d["fit"]["s"], str)


def test_predict_edges_and_cooling_run_in_progress() -> None:
    m = _emit(1.0)
    s = list(_data(1.0))
    inputs = [
        V4Input(ts=s[0].ts + timedelta(minutes=15 * (k + 1)), outdoor_f=60.0, heat_sp_f=None, cool_sp_f=72.0)
        for k in range(8)
    ]
    kw = {"now": s[0].ts, "mass_f": None, "emitter_f": None, "inputs": inputs, "tz": TZ}
    assert pe.predict(m, reading=None, **kw) is None
    assert pe.predict(m, reading=float("nan"), **kw) is None
    hot = pe.predict(m, reading=78.0, hvac_action_now="cooling", run_elapsed_min=5.0, **kw)
    assert hot is not None and hot[-1][1] < 78.0  # cooling is in progress and pulls the room down
    heating = pe.predict(
        m,
        reading=60.0,
        hvac_action_now="heating",
        **{**kw, "inputs": [dataclasses.replace(i, heat_sp_f=70.0, cool_sp_f=None) for i in inputs]},
    )
    assert heating is not None and heating[-1][1] > 60.0


def test_post_stop_rise_ignores_runs_cut_short_or_across_gaps() -> None:
    s = list(_data(1.0, days=6))
    cut = s[:200] + s[210:]  # a gap breaks continuity inside a stretch
    med, n = pe.post_stop_rise_minutes(cut, primary=ROOM)
    assert n < pe.post_stop_rise_minutes(s, primary=ROOM)[1]
    assert med is None or med >= 0.0
    assert pe.post_stop_rise_minutes(s[:30], primary=ROOM)[0] is None  # under 5 runs
    no_reading = [dataclasses.replace(x, readings={ROOM: None}) for x in s]
    assert pe.post_stop_rise_minutes(no_reading, primary=ROOM)[0] is None


def test_calibration_skips_a_mode_with_too_few_points() -> None:
    s = list(_data(1.0, days=6))
    prob = p4._Problem(s, primary=ROOM, extra=[], tz=TZ, horizon_steps=48, max_anchors=160)
    hp = [p4.HOUSE_START[k] for k in p4.HOUSE_KEYS]
    th, info = pe._calibrate(prob, s, hp, 1.0, p4.thermostat_default(), heat=False, cool=True)
    assert info["cool"] == {"calibrated": False, "reason": "too few scored points"}  # no cooling setpoints in the data
    assert th == p4.thermostat_default()


def test_cooling_only_data_ties_the_heating_gain_to_cooling() -> None:
    """With no heating recorded and cooling recorded, q_h follows q_c (the production ratio), as v4."""
    s = list(_data(1.0, days=6))
    cool = [
        dataclasses.replace(
            x,
            heat_duty=0.0,
            cool_duty=1.0 if 40 < i % 96 < 60 else 0.0,
            hvac_action=None,
            cool_sp_f=72.0,
            heat_sp_f=None,
        )
        for i, x in enumerate(s)
    ]
    m = pe.fit(cool, primary=ROOM, tz=TZ, now=cool[-1].ts)
    assert m.fit["cool_seen"] is True and m.fit["heat_seen"] is False
    assert m.house["q_h"] == pytest.approx(m.house["q_c"] / p4._COOL_HEAT_RATIO, rel=1e-6) or m.confidence == "none"


# ---------------------------------------------------------------------------- backtest: --engine emitter
_TOOLS = Path(__file__).parent.parent / "tools"
sys.path.insert(0, str(_TOOLS))
_spec = importlib.util.spec_from_file_location("predict_backtest_emitter_tests", _TOOLS / "predict_backtest.py")
pb = importlib.util.module_from_spec(_spec)
sys.modules["predict_backtest_emitter_tests"] = pb
_spec.loader.exec_module(pb)


def _chart_rows(tau_e: float, *, days: int = 26, forced_air: bool = False) -> list[dict]:
    """chart_log rows of the plant: one per 15 minutes plus one at every heater on / off change (as the real log)."""
    trans: list[tuple[datetime, bool, float, float]] = []
    samples = simulate(tau_e, days=days, forced_air=forced_air, transitions=trans)

    def row(ts: datetime, heating: bool, indoor: float, outdoor: float) -> dict:
        loc = ts.astimezone(TZ)
        sp = 70.0 if 6 <= loc.hour + loc.minute / 60.0 < 22 else 64.0
        return {
            "ts": ts.isoformat(),
            "hvac": "heating" if heating else "idle",
            "fan": False,
            "fan_running": False,
            "indoor": indoor,
            "outdoor": outdoor,
            "pred_outdoor": outdoor,
            "windows_open": False,
            "windows_recommended": False,
            "lower": sp,
            "upper": sp + 8.0,
            "setpoint": sp,
        }

    rows = [row(x.ts, x.hvac_action == "heating", x.readings[ROOM], x.outdoor_f or 0.0) for x in samples]
    rows += [row(ts, on, h, out) for ts, on, h, out in trans]
    return sorted(rows, key=lambda r: r["ts"])


def _backtest(rows: list[dict], *extra: str) -> dict:
    old = pb._PREDICTOR
    pb._PREDICTOR = p4
    try:
        args = pb.build_parser().parse_args(
            ["--no-v3", "--no-diagnostic", "--train-days", "30", "--max-weeks", "1", *extra]
        )
        return pb.run_backtest(rows, args, tz=TZ, zone="emitter-test")
    finally:
        pb._PREDICTOR = old


@pytest.fixture(scope="module")
def emitter_report() -> dict:
    return _backtest(_chart_rows(1.0), "--engine", "emitter", "--anchor-step-hours", "1")


def test_backtest_engine_emitter_scores_emitter_v4_and_flat_on_the_same_anchors(emitter_report: dict) -> None:
    assert emitter_report["run"]["engine"] == "emitter"
    ca = emitter_report["stats"]["_ca"]
    for lead in ("1h", "4h", "12h"):
        st = ca[lead]["heating"]
        assert st["emitter_n"] >= 20
        assert st["cmp_emitter_mae"] < st["cmp_flat_mae"]
        # one seed: 1 h and 4 h are clearly better; 12 h has no better-than-v4 claim (seed spread 0.04-0.09 F)
        slack = 0.0 if lead != "12h" else 0.05
        assert st["cmp_emitter_mae"] < st["cmp_v4_mae"] + slack, (lead, st)
    week = next(w for w in emitter_report["weeks"] if w.get("emitter"))
    # the chart_log path (rows, action-change rows, 15-minute resampling) recovers the true tau 1.0 as the duty-based
    # fits do; the run's timezone must be the plant's (an 8 h offset shifts the sun term and drags tau to ~0.6)
    assert 0.8 <= week["emitter"]["tau_e_h"] <= 1.3
    assert week["emitter"]["diagnostics"]["cost_cut"] > 0.3


def test_backtest_text_report_has_the_emitter_table(emitter_report: dict) -> None:
    text = pb.format_report(emitter_report)
    assert "Emitter model (predictor_emitter" in text
    assert "emitter fit by week" in text and "tau_e=" in text


def test_backtest_default_engine_is_unchanged() -> None:
    rep = _backtest(_chart_rows(1.0, days=22), "--anchor-step-hours", "6")
    assert rep["run"]["engine"] == "v4"
    assert "emitter_n" not in rep["stats"]["_ca"]["4h"]["heating"]
    assert "emitter_none" not in rep["run"]["skipped"]
    assert "Emitter model" not in pb.format_report(rep)


def test_real_fits_with_no_window_or_fan_data_export_no_vent_rates() -> None:
    """The leak rates of a window / fan the fit never saw are start values, not measurements, for BOTH engines.

    v4 writes ``fit["frozen"]`` node-prefixed (``h/a_w``), the emitter model bare (``a_w``); ``rates_from_house`` read
    only the bare form, so v4 handed those start values to the decisions.
    """
    m4 = _v4(1.0, days=10)
    me = _emit(1.0, days=10)
    assert {"h/a_w", "h/a_f"} <= set(m4.fit["frozen"])  # v4's real encoding
    assert {"a_w", "a_f"} <= set(me.fit["frozen"])  # the emitter's
    assert m4.confidence != "none" and me.confidence != "none"
    for rates in (p4.control_rates(m4), pe.control_rates(me)):
        assert rates["k_vent_window"] is None and rates["k_vent_fan"] is None
        assert rates["confidence_k_vent"] == "none"
