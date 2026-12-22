"""Issue #1956: the radiator / underfloor defaults, pinned against the minute-step plant.

Occupant view: with the default overshoot limiter (act at setpoint + 0.5 F, lower the target 1.0 F) a radiator or
underfloor home overshoots about half a degree, never a full degree, without getting colder or cycling more; the
bedtime early stop at three quarters of the coast (at most 90 minutes for radiators, 60 for a floor) saves heat while
the room at bedtime is no more than about a degree under the day setpoint; the learned overshoot correction settles
on a noisy sensor only when the rise is read on smoothed levels; and the correction must not lengthen the early stop.

The plant and the rules live in ``tools/sim_harness/emitter_sweep.py`` (production coast / step / early-stop functions
through a production ``HouseStepper``). This is a small grid; the full one is
``python -m tools.sim_harness.emitter_sweep --check`` (docs/sim-harness-spec.md).
"""

from __future__ import annotations

from typing import Any

import pytest

from tools.sim_harness import emitter_sweep as es

# Issue #1982: the plant's sun and production's hour of the sun both run on the household's clock (es.clock0); run in
# every zone of the timezone matrix.
pytestmark = pytest.mark.tz_sensitive

LIM_TAUS = (0.25, 1.0, 3.0, 4.0, 6.0)
EARLY_TAUS = (0.5, 2.0, 4.0, 6.0)
OUTS = (20.0, 50.0)
PHASES = tuple(range(0, 180, 30))


@pytest.fixture(scope="module")
def limiter() -> dict[str, es.LimiterSummary]:
    return {th: es.limiter_grid(taus=LIM_TAUS, thermostats=(th,), outdoors=OUTS) for th in es.THERMOSTATS}


@pytest.fixture(scope="module")
def early() -> dict[str, es.EarlyStopSummary]:
    return {
        th: es.early_stop_grid(taus=EARLY_TAUS, thermostats=(th,), outdoors=OUTS, phases=PHASES)
        for th in es.THERMOSTATS
    }


def test_defaults_are_the_plan() -> None:
    lim, stop = es.LimiterRule(), es.EarlyStopRule()
    assert (lim.margin_f, lim.lower_f, lim.restore_below_f, lim.max_hold_min) == (0.5, 1.0, 0.5, 240)
    assert (lim.min_run_radiator_min, lim.min_run_underfloor_min) == (10, 15)
    assert (stop.fraction, stop.cap(2.0), stop.cap(4.0), stop.apply_k) == (0.75, 90.0, 60.0, False)


@pytest.mark.parametrize("thermostat", list(es.THERMOSTATS))
def test_limiter_keeps_overshoot_comfort_and_starts(limiter: dict[str, es.LimiterSummary], thermostat: str) -> None:
    s = limiter[thermostat]
    assert s.over_mean <= 0.62, s  # about half a degree (0.49-0.59 across the full grid)
    assert s.over_mean < s.base_over_mean  # it does something: the thermostat alone overshoots more
    assert s.over_worst <= 1.0, s  # never a full degree (0.93 worst on the full grid)
    assert s.comfort_loss_band_pp_worst <= 2.5, s  # minutes under the thermostat's own start point
    if es.THERMOSTATS[thermostat].on_below <= 0.5:
        assert s.comfort_loss_pp_worst <= 2.5, s  # the same as minutes 0.5 F under the setpoint here
    assert s.starts_h_worst <= 1.0, s
    assert s.starts_h_extra_worst <= 0.15, s


@pytest.mark.parametrize("thermostat", list(es.THERMOSTATS))
def test_early_stop_saves_heat_and_keeps_bedtime_warm(early: dict[str, es.EarlyStopSummary], thermostat: str) -> None:
    e = early[thermostat]
    assert e.stopped > 0.8 * e.events and e.heat_saved_min_mean > 3.0, e
    # vs the thermostat's own start point: -1 F under the setpoint for a 0.5 F thermostat
    assert e.at_drop_band_worst >= -0.6, e
    assert e.below_band_extra_min_worst <= 16, e
    assert e.at_drop_worst >= e.base_at_drop_worst - 0.35, e
    if es.THERMOSTATS[thermostat].on_below <= 0.5:
        assert e.at_drop_worst >= -1.1 and e.below10_extra_min_worst <= 16, e


def test_three_quarters_of_the_coast_beats_the_full_coast() -> None:
    kw: dict[str, Any] = dict(taus=EARLY_TAUS, outdoors=OUTS, phases=PHASES)
    full = es.early_stop_grid(rule=es.EarlyStopRule(fraction=1.0), **kw)
    default = es.early_stop_grid(**kw)
    assert full.at_drop_worst < default.at_drop_worst - 0.1
    assert full.below10_extra_min_worst > default.below10_extra_min_worst + 8


@pytest.mark.parametrize("tau", [2.0, 4.0])
def test_smoothed_observer_converges_under_noise_naive_does_not(tau: float) -> None:
    ref = es.learn_k(tau, days=30)  # clean sensor, smoothed observer
    assert 0.9 <= ref <= 1.15  # the model is right: k near 1
    for seed in (7, 8):
        smoothed = es.learn_k(tau, observer="smoothed", noisy=True, days=30, seed=seed)
        naive = es.learn_k(tau, observer="naive", noisy=True, days=30, seed=seed)
        assert abs(smoothed - ref) <= 0.1, (seed, smoothed, ref)
        assert naive <= ref - 0.15, (seed, naive, ref)


def test_naive_observer_misses_an_under_predicting_model() -> None:
    """The model's time constant 1.5x too long under-predicts the rise: k must rise above 1."""
    assert es.learn_k(4.0, tau_err=0.5, days=30) >= 1.4
    assert es.learn_k(4.0, tau_err=0.5, observer="smoothed", noisy=True, days=30) >= 1.15
    assert es.learn_k(4.0, tau_err=0.5, observer="naive", noisy=True, days=30) <= 1.05


@pytest.mark.parametrize("tau", [1.0, 2.0])
def test_k_must_not_lengthen_the_early_stop(tau: float) -> None:
    k = es.learn_k(tau, tau_err=0.5, days=30)
    assert k >= 1.25  # the model under-predicts the rise and the learner sees it
    kw: dict[str, Any] = dict(taus=(tau,), outdoors=OUTS, phases=PHASES, tau_err=0.5, k=k)
    plain = es.early_stop_grid(**kw)
    with_k = es.early_stop_grid(rule=es.EarlyStopRule(apply_k=True), **kw)
    assert plain.at_drop_worst >= -1.2, plain
    assert with_k.at_drop_worst <= plain.at_drop_worst - 0.25, (with_k, plain)
    assert with_k.below10_extra_min_worst > plain.below10_extra_min_worst, (with_k, plain)


def test_runs_are_deterministic() -> None:
    a = es.hold_run(
        es.HOUSES["leaky"],
        1.0,
        es.THERMOSTATS["standard"],
        out=20.0,
        limiter=es.LimiterRule(),
        learner=es.Learner(),
        noise_c=0.05,
        doors_per_day=4.0,
        seed=3,
    )
    b = es.hold_run(
        es.HOUSES["leaky"],
        1.0,
        es.THERMOSTATS["standard"],
        out=20.0,
        limiter=es.LimiterRule(),
        learner=es.Learner(),
        noise_c=0.05,
        doors_per_day=4.0,
        seed=3,
    )
    assert a == b


def test_fraction_one_is_the_production_early_stop() -> None:
    """At fraction 1 the harness asks production exactly what production asks itself (no scaling)."""
    _engines, _pe, _p4, tl = es._production()
    house = es.HOUSES["tight"]
    stepper = es.house_stepper(house.model(), 2.0)
    scaled = es.house_stepper(house.model(), 2.0, coast_scale=0.75)
    now = es.clock0().replace(hour=21)
    kw: dict[str, Any] = dict(
        indoor=69.8, comfort_floor=70.0, tolerance_f=1.0, outdoor_at=lambda _t: 35.0, now=now, minutes_to_drop=90.0
    )
    full = tl.emitter_stop_early_minutes(stepper, **kw)
    part = tl.emitter_stop_early_minutes(scaled, **kw)
    assert full > 0 and part == pytest.approx(min(0.75 * full, 90.0))


def test_full_grid_check_reports_breaks() -> None:
    bad = es.limiter_grid(taus=(1.0,), thermostats=("symmetric",), outdoors=(35.0,), rule=es.LimiterRule(margin_f=5.0))
    worse = es.early_stop_grid(
        taus=(2.0,), outdoors=(20.0,), phases=(0, 60), rule=es.EarlyStopRule(fraction=3.0, cap_radiator_min=240)
    )
    msgs = es.check([bad], [worse])
    assert any("overshoot" in m for m in msgs)
    assert any("early stop" in m for m in msgs)
    assert es.check([], []) == []
