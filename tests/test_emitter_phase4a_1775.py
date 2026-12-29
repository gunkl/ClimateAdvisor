"""Radiator / underfloor model, phase 4a (Issue #1775): emitter-type priors, the emitter-aware ``HouseStepper`` and the
pre-heat lead that steps the emitter.

Occupant view: a home on the Radiator / underfloor model starts its time-of-use pre-heating earlier, to allow for the
radiators warming up (the bank holds its setpoint until the room reaches the target, so nothing stops the heating
early). A forced-air home (v3 / v4)
gets exactly the lead it got before. An underfloor home's model starts looking for a slow heater in the hours range.
"""

from __future__ import annotations

import dataclasses
import json
import math
from datetime import datetime, timedelta
from functools import cache
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor import emitter_shadow
from custom_components.climate_advisor import prediction_engines as pe
from custom_components.climate_advisor import predictor_emitter as pem
from custom_components.climate_advisor import predictor_v4 as p4
from custom_components.climate_advisor.prediction_engines import HouseStepper
from custom_components.climate_advisor.thermal_lead_time import (
    compute_lead_minutes_from_rate,
    emitter_hold_state,
    emitter_reach_minutes,
    emitter_run_and_coast_minutes,
    stepper_lead_minutes,
    stepper_lead_minutes_before,
)
from tests.test_predictor_emitter import ROOM, TZ, _chart_rows, _data, _emit
from tools.sim_harness.scenario_model import v4_model_from_spec

RADIATORS = {"primary_engine": "emitter", "heating_system": "radiators"}
UNDERFLOOR = {"primary_engine": "emitter", "heating_system": "underfloor"}
V4_CFG = {"primary_engine": "v4"}
# Night on the household's clock (Home Assistant's zone, which the steppers read the hour of the sun on): no sun term
# in the way in any zone of the timezone matrix (Issue #1982).
_AT = datetime(2026, 1, 15, 3, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)
_OUT = 38.0

pytestmark = pytest.mark.tz_sensitive  # Issue #1982: the hours are the household's clock


# ---------------------------------------------------------------------------------------------- priors per type
def test_the_prior_is_chosen_by_heating_system_and_sits_inside_the_bounds() -> None:
    assert emitter_shadow.tau_starts("radiators") == pem.TAU_E_STARTS == (0.5, 2.0)
    assert emitter_shadow.tau_starts(None) == (0.5, 2.0)
    assert emitter_shadow.tau_starts("forced_air") == (0.5, 2.0)
    assert emitter_shadow.tau_starts("underfloor") == pem.TAU_E_STARTS_SLOW == (2.0, 5.0)
    for system in ("radiators", "underfloor"):
        lo, hi = emitter_shadow.tau_bounds(system)
        assert all(lo <= s <= hi for s in emitter_shadow.tau_starts(system)), system


@cache
def _radiator_fit(**kw: Any) -> pem.EmitterModel:
    s = list(_data(1.0))
    return pem.fit(s, primary=ROOM, tz=TZ, now=s[-1].ts, **kw)


def test_a_radiator_fit_is_what_it_was_before_the_prior_existed() -> None:
    """Byte-identity: passing the radiator prior is passing nothing; the fitted numbers are pinned (values from the
    fit before phase 4a), and the only new key in the model is the prior that was used."""
    implicit = _radiator_fit()
    explicit = _radiator_fit(tau_bounds=pem.TAU_E_BOUNDS, tau_starts=pem.TAU_E_STARTS)
    assert pem.to_dict(implicit) == pem.to_dict(explicit)
    assert implicit.fit["tau_starts"] == [0.5, 2.0] and implicit.fit["tau_bounds"] == [0.05, 3.0]
    assert implicit.house == _PINNED_RADIATOR_HOUSE
    assert implicit.fit["cost"] == _PINNED_RADIATOR_COST and implicit.confidence == "ok"
    assert pem.to_dict(implicit)["house"] == _PINNED_RADIATOR_HOUSE


# the radiator fit of the tau_e = 1 h plant (seed 1, 30 days), taken from main at 0.9.133
_PINNED_RADIATOR_HOUSE: dict[str, float] = {
    "a_o": 0.03740818939168276,
    "a_w": 0.1,
    "a_f": 0.3,
    "c_hm": 0.4462088939344702,
    "c_mh": 0.14334944028340318,
    "s": 0.46283700082936363,
    "phase": 2.9901843520856937,
    "q_h": 6.553641281318377,
    "q_c": 7.238526316122821,
    "tau_e": 0.9610693797880907,
}
_PINNED_RADIATOR_COST = 17.0141


def test_the_shadow_fit_passes_the_types_bounds_and_prior() -> None:
    rows = _chart_rows(4.0, days=26)
    now = datetime.fromisoformat(rows[-1]["ts"]).astimezone(TZ)
    seen: dict[str, tuple[float, float]] = {}
    real = pem.fit

    def spy(*a: Any, **kw: Any) -> pem.EmitterModel:
        seen["bounds"], seen["starts"] = kw["tau_bounds"], kw["tau_starts"]
        return real(*a, **kw)

    out: dict[str, Any] = {}
    for system, bounds, starts in (
        ("radiators", pem.TAU_E_BOUNDS, (0.5, 2.0)),
        ("underfloor", pem.TAU_E_BOUNDS_SLOW, (2.0, 5.0)),
    ):
        payload = emitter_shadow.fit_job_payload(
            chart_entries=rows, snapshots_fn=lambda *_a, **_k: [], tz=TZ, now=now, heating_system=system
        )
        pem.fit = spy  # type: ignore[assignment]
        try:
            model, _s, _line = emitter_shadow.run_fit_job(json.loads(json.dumps(payload)))
        finally:
            pem.fit = real  # type: ignore[assignment]
        assert seen == {"bounds": bounds, "starts": starts}, system
        assert model["tau_bounds"] == list(bounds) and model["fit"]["tau_starts"] == list(starts)
        out[system] = model
    # the 4 h floor is out of a radiator's reach and inside an underfloor's
    assert out["radiators"]["house"]["tau_e"] <= 3.0 + 1e-9
    assert out["underfloor"]["house"]["tau_e"] == pytest.approx(4.0, rel=0.3)


def test_the_registered_engines_fit_passes_the_types_bounds_and_prior() -> None:
    """``EmitterEngine.fit`` (the primary's nightly fit) goes through the same ``run_fit`` as the shadow."""
    rows = _chart_rows(4.0, days=26)
    now = datetime.fromisoformat(rows[-1]["ts"]).astimezone(TZ)
    engine = pe.ENGINES["emitter"]
    for system, bounds, starts in (
        ("radiators", pem.TAU_E_BOUNDS, (0.5, 2.0)),
        ("underfloor", pem.TAU_E_BOUNDS_SLOW, (2.0, 5.0)),
    ):
        history = {
            "chart_entries": rows,
            "snapshots_fn": lambda *_a, **_k: [],
            "tz": TZ,
            "now": now,
            "heating_system": system,
        }
        model = engine.fit(history)
        assert model["tau_bounds"] == list(bounds), system
        assert model["fit"]["tau_starts"] == list(starts), system


def test_an_underfloor_prior_finds_the_same_slow_heater_in_fewer_iterations() -> None:
    """Measured on the 4 h plant (seed 2, 30 days): the prior does not change what is found (the two-start fit already
    reached it from the radiator starts), it gets there in fewer Levenberg-Marquardt iterations and a not-yet-fitted
    zone starts at 2 h instead of 0.5 h."""
    s = list(_data(4.0, seed=2))
    kw: dict[str, Any] = {"primary": ROOM, "tz": TZ, "now": s[-1].ts, "tau_bounds": pem.TAU_E_BOUNDS_SLOW}
    without = pem.fit(s, **kw)
    with_prior = pem.fit(s, **kw, tau_starts=pem.TAU_E_STARTS_SLOW)
    assert with_prior.house["tau_e"] == pytest.approx(without.house["tau_e"], rel=1e-2)
    assert with_prior.house["tau_e"] == pytest.approx(4.0, rel=0.15)
    assert with_prior.fit["cost"] <= without.fit["cost"] * (1 + 1e-6)
    assert with_prior.fit["iterations"] < without.fit["iterations"]


def test_a_zone_with_no_fit_yet_starts_at_the_priors_first_value() -> None:
    thin = list(_data(1.0))[:8]
    rad = pem.fit(thin, primary=ROOM, tz=TZ, now=thin[-1].ts, tau_bounds=pem.TAU_E_BOUNDS_SLOW)
    floor = pem.fit(
        thin, primary=ROOM, tz=TZ, now=thin[-1].ts, tau_bounds=pem.TAU_E_BOUNDS_SLOW, tau_starts=pem.TAU_E_STARTS_SLOW
    )
    assert rad.confidence == floor.confidence == "none"
    assert (rad.house["tau_e"], floor.house["tau_e"]) == (0.5, 2.0)


# ---------------------------------------------------------------------------------------------- the stepper
def _emitter_source(tau_e: float | None = None) -> Any:
    model = pem.to_dict(_emit(1.0))
    model["confidence"] = "ok"
    if tau_e is not None:
        model["house"] = {**model["house"], "tau_e": tau_e}
    return SimpleNamespace(emitter=SimpleNamespace(store=SimpleNamespace(model=model)))


def _v4_source() -> Any:
    model = v4_model_from_spec({"confidence": "ok", "house": {"a_o": 0.06, "q_h": 7.0, "q_c": 7.0, "c_mh": 0.15}})
    return SimpleNamespace(v4=SimpleNamespace(store=SimpleNamespace(v4_model=model)))


def test_v4s_stepper_is_exactly_what_it_was() -> None:
    stepper = pe.control_stepper(_v4_source(), V4_CFG)
    assert stepper is not None
    assert (stepper.step_heat, stepper.coast, stepper.e_start) == (None, None, None)
    assert stepper.coast_minutes(68.0, 68.0, 0.0, 30.0, 0.0, 0.0, 12.0) is None
    house = tuple(float(p4.from_dict(_v4_source().v4.store.v4_model).house[k]) for k in p4.HOUSE_KEYS)  # type: ignore[union-attr]
    for t, m, out, win, fan, hour in ((68.0, 66.0, 30.0, 0.0, 0.0, 3.0), (60.0, 64.0, 55.0, 1.0, 1.0, 13.5)):
        assert stepper.step(t, m, out, win, fan, hour) == p4.free_step(
            house, t, m, out=out, win=win, fan=fan, hour=hour
        )
    assert (stepper.heat_gain, stepper.cool_gain) == (max(house[7], 0.0), max(house[8], 0.0))
    # the three-argument constructor every consumer and test used still works, with the new fields off
    plain = HouseStepper(lambda *a: (a[0], a[1]), 4.0, 4.0)
    assert (plain.step_heat, plain.coast, plain.e_start) == (None, None, None)


def test_an_emitter_primary_with_a_lag_carries_the_emitter_fields() -> None:
    stepper = pe.control_stepper(_emitter_source(), RADIATORS)
    assert stepper is not None
    assert stepper.step_heat is not None and stepper.coast is not None and stepper.e_start == 0.0
    # the equipment-off step and the gains are the ones phase 3 shipped
    em = pem.from_dict(_emitter_source().emitter.store.model)
    assert em is not None
    house = tuple(float(em.house[k]) for k in p4.HOUSE_KEYS)
    assert stepper.step(68.0, 66.0, 30.0, 0.0, 0.0, 3.0) == p4.free_step(
        house, 68.0, 66.0, out=30.0, win=0.0, fan=0.0, hour=3.0
    )
    assert stepper.heat_gain == max(house[7], 0.0)


@pytest.mark.parametrize("tau_e", [0.05, pem.TAU_NEGLIGIBLE_H])
def test_an_emitter_fit_with_no_lag_has_no_emitter_fields(tau_e: float) -> None:
    """The lower bound (a forced-air-like fit) is v4's physics: the stepper is the plain one, the lead the old one."""
    stepper = pe.control_stepper(_emitter_source(tau_e), RADIATORS)
    assert stepper is not None and (stepper.step_heat, stepper.coast, stepper.e_start) == (None, None, None)


def test_a_forced_air_home_with_the_emitter_choice_stored_has_no_stepper() -> None:
    assert pe.control_stepper(_emitter_source(), {"primary_engine": "emitter", "heating_system": "forced_air"}) is None


@pytest.mark.parametrize("tau_e", [0.3, 1.0, 4.0])
@pytest.mark.parametrize("u", [0.0, 0.4, 1.0])
def test_step_heat_equals_the_models_own_rollout_step(tau_e: float, u: float) -> None:
    house = [float(_emit(1.0).house[k]) for k in p4.HOUSE_KEYS]
    for h, m, e, out, win, fan, hour in (
        (66.0, 64.0, 0.0, 38.0, 0.0, 0.0, 3.0),
        (69.5, 71.0, 2.5, 52.0, 1.0, 0.0, 13.25),
        (71.0, 70.0, 6.0, 20.0, 0.0, 1.0, 16.0),
    ):
        roll = pem.rollout(
            house, tau_e, h0=h, m0=m, e0=e, out=[out], win=[win], fan=[fan], hours=[hour], heat_u=[u], cool_u=[0.0]
        )
        got = pem.step_heat(house, tau_e, h, m, e, u, out=out, win=win, fan=fan, hour=hour)
        assert got[0] == pytest.approx(roll.primary[0], abs=1e-12)
        assert got[1] == pytest.approx(roll.mass_end, abs=1e-12)
        assert got[2] == pytest.approx(roll.emitter_end, abs=1e-12)


def test_the_steppers_step_heat_is_the_same_step() -> None:
    stepper = pe.control_stepper(_emitter_source(), RADIATORS)
    assert stepper is not None and stepper.step_heat is not None
    em = pem.from_dict(_emitter_source().emitter.store.model)
    assert em is not None
    house = [float(em.house[k]) for k in p4.HOUSE_KEYS]
    want = pem.step_heat(house, em.house["tau_e"], 67.0, 66.0, 1.5, 0.7, out=40.0, win=0.0, fan=0.0, hour=14.0)
    assert stepper.step_heat(67.0, 66.0, 1.5, 0.7, 40.0, 0.0, 0.0, 14.0) == want


def test_coast_minutes_of_a_charged_emitter_against_a_cold_one() -> None:
    stepper = pe.control_stepper(_emitter_source(1.0), RADIATORS)
    assert stepper is not None and stepper.coast is not None
    q_h = pem.from_dict(_emitter_source(1.0).emitter.store.model).house["q_h"]  # type: ignore[union-attr]
    # settled room, mild outside: a cold emitter has nothing to give; a charged one keeps warming the room
    cold = stepper.coast_minutes(70.0, 70.0, 0.0, 70.0, 0.0, 0.0, 3.0)
    charged = stepper.coast_minutes(70.0, 70.0, q_h, 70.0, 0.0, 0.0, 3.0)
    assert cold == 0.0
    assert charged is not None and charged >= 60.0 and charged % 15.0 == 0.0
    peak = stepper.coast(70.0, 70.0, q_h, 70.0, 0.0, 0.0, 3.0)[1]
    assert peak > 70.5
    # a slower emitter coasts longer
    slow = pe.control_stepper(_emitter_source(3.0), RADIATORS)
    assert slow is not None and slow.coast_minutes(70.0, 70.0, q_h, 70.0, 0.0, 0.0, 3.0) > charged  # type: ignore[operator]


# ---------------------------------------------------------------------------------------------- the lead
def _lead(stepper: Any, start: float = 64.0, target: float = 70.0, out: float = _OUT, **kw: Any) -> float | None:
    return stepper_lead_minutes(
        stepper, start_temp=start, target_temp=target, cooling=False, outdoor_at=lambda _w: out, start_ts=_AT, **kw
    )


def _instant(stepper: HouseStepper) -> HouseStepper:
    """The same house, heating treated as instant: what the lead was before phase 4a."""
    return dataclasses.replace(stepper, step_heat=None, coast=None, e_start=None)


def _minutes_until_room_reaches(stepper: HouseStepper, start: float, target: float, e0: float = 0.0) -> float:
    """The heating left on, the emitter stepped from ``e0``: minutes until the room's own reading reaches ``target``."""
    assert stepper.step_heat is not None
    t = mass = start
    e = e0
    for i in range(1, 200):
        t, mass, e = stepper.step_heat(t, mass, e, 1.0, _OUT, 0.0, 0.0, 3.0 + 0.25 * i)
        if t >= target:
            return i * 15.0
    raise AssertionError("never reached")


_OUTDOOR = lambda _w: _OUT  # noqa: E731


def test_with_the_emitter_the_lead_starts_earlier_and_never_exceeds_the_left_on_reach() -> None:
    stepper = pe.control_stepper(_emitter_source(1.0), RADIATORS)
    assert stepper is not None
    kw = {"min_minutes": 0.0, "max_minutes": 600.0, "safety_multiplier": 1.0}
    with_e = _lead(stepper, **kw)
    instant = _lead(_instant(stepper), **kw)
    assert with_e is not None and instant is not None
    assert with_e > instant + 15.0, (with_e, instant)  # the warm-up lag: start earlier
    reach = emitter_reach_minutes(stepper, 64.0, 70.0, _OUTDOOR, _AT, 600.0)
    run, coast_min = emitter_run_and_coast_minutes(stepper, 64.0, 70.0, _OUTDOOR, _AT, 600.0)  # type: ignore[misc]
    assert reach is not None and coast_min >= 15.0  # the room does keep rising after a stop
    # the bank holds the setpoint until the room is there: the lead is capped by the left-on reach, whatever the coast
    assert with_e == pytest.approx(min(run + coast_min, reach)) and with_e <= reach + 1e-9
    # and the reach is the stepped reach from the warm emitter that holds the room (one 15-minute step of slack)
    hold = emitter_hold_state(stepper, 64.0, _OUTDOOR, _AT)
    assert hold is not None and hold > 0.5
    assert reach == pytest.approx(_minutes_until_room_reaches(stepper, 64.0, 70.0, hold), abs=15.0)


def test_the_cap_binds_when_coast_would_carry_the_lead_past_the_reach() -> None:
    """A slow floor in a warm, sunny-enough house: run + coast is longer than the room takes with the heat left on
    (the free rise counts as coast), so the lead is the reach."""
    stepper = pe.control_stepper(_emitter_source(2.0), RADIATORS)
    assert stepper is not None
    run, coast_min = emitter_run_and_coast_minutes(stepper, 64.0, 70.0, _OUTDOOR, _AT, 600.0)  # type: ignore[misc]
    reach = emitter_reach_minutes(stepper, 64.0, 70.0, _OUTDOOR, _AT, 600.0)
    assert reach is not None and run + coast_min > reach + 5.0
    assert _lead(stepper, min_minutes=0.0, max_minutes=600.0, safety_multiplier=1.0) == pytest.approx(reach)


def test_the_emitter_starts_warm_when_the_house_needs_heat_to_hold_and_cold_when_it_does_not() -> None:
    stepper = pe.control_stepper(_emitter_source(1.0), RADIATORS)
    assert stepper is not None
    cold_out = emitter_hold_state(stepper, 66.0, lambda _w: 20.0, _AT)
    mild_out = emitter_hold_state(stepper, 66.0, lambda _w: 50.0, _AT)
    warm_out = emitter_hold_state(stepper, 66.0, lambda _w: 90.0, _AT)
    assert cold_out is not None and mild_out is not None and warm_out is not None
    assert cold_out > mild_out > 0.0 and warm_out == 0.0  # nothing to hold against: cold
    assert cold_out <= stepper.heat_gain
    # a warm start reaches the target sooner than a cold one
    warm = emitter_reach_minutes(stepper, 64.0, 70.0, _OUTDOOR, _AT, 600.0)
    assert warm is not None and warm < _minutes_until_room_reaches(stepper, 64.0, 70.0, 0.0)
    assert emitter_hold_state(stepper, 66.0, lambda _w: None, _AT) is None
    assert emitter_reach_minutes(stepper, 66.0, 70.0, lambda _w: None, _AT, 60.0) is None


def test_a_slower_emitter_starts_earlier_still() -> None:
    kw = {"min_minutes": 0.0, "max_minutes": 600.0, "safety_multiplier": 1.0}
    fast = _lead(pe.control_stepper(_emitter_source(0.5), RADIATORS), **kw)  # type: ignore[arg-type]
    slow = _lead(pe.control_stepper(_emitter_source(2.0), RADIATORS), **kw)  # type: ignore[arg-type]
    assert fast is not None and slow is not None and slow > fast


def test_with_no_lag_the_lead_is_exactly_the_old_one() -> None:
    """tau_e at the lower bound: no emitter fields, so the lead is the instant-heat stepper's, bit for bit (and the
    fields stripped off a lagging stepper give that same function)."""
    flat = pe.control_stepper(_emitter_source(0.05), RADIATORS)
    lagging = pe.control_stepper(_emitter_source(1.0), RADIATORS)
    assert flat is not None and lagging is not None
    for start, target, out in ((64.0, 70.0, 38.0), (66.5, 68.0, 20.0), (60.0, 71.0, 50.0)):
        assert _lead(flat, start, target, out) == _lead(_instant(flat), start, target, out)
    old_formula = _lead(_instant(lagging))
    assert old_formula is not None and old_formula != _lead(lagging)
    # the clamp and the margin are the same ones
    assert _lead(lagging, min_minutes=500.0) == 500.0
    assert _lead(lagging, max_minutes=45.0) == 45.0


def test_the_cooling_lead_never_reads_the_emitter() -> None:
    stepper = pe.control_stepper(_emitter_source(1.0), RADIATORS)
    assert stepper is not None
    kw: dict[str, Any] = {"start_temp": 80.0, "target_temp": 74.0, "cooling": True}
    got = stepper_lead_minutes(stepper, outdoor_at=lambda _w: 95.0, start_ts=_AT, **kw)
    old = stepper_lead_minutes(_instant(stepper), outdoor_at=lambda _w: 95.0, start_ts=_AT, **kw)
    assert got == old


def test_the_emitter_lead_edges() -> None:
    stepper = pe.control_stepper(_emitter_source(1.0), RADIATORS)
    assert stepper is not None
    assert _lead(stepper, 70.0, 69.0) == 30.0  # already there: the minimum
    assert (
        stepper_lead_minutes(  # no outdoor forecast at all: cannot compute
            stepper, start_temp=64.0, target_temp=70.0, cooling=False, outdoor_at=lambda _w: None, start_ts=_AT
        )
        is None
    )
    # out of reach inside the cap: the maximum (a 60 F day, 30 F target is a long way up for a 7 F/h heater)
    assert _lead(stepper, 40.0, 95.0, out=0.0, max_minutes=60.0) == 60.0
    assert emitter_run_and_coast_minutes(stepper, 40.0, 95.0, lambda _w: 0.0, _AT, 60.0) == (math.inf, 0.0)
    # the outdoor temperature may be missing after the first step: the last one is held
    got = stepper_lead_minutes(
        stepper,
        start_temp=64.0,
        target_temp=70.0,
        cooling=False,
        outdoor_at=lambda w: 40.0 if w <= _AT + timedelta(minutes=15) else None,
        start_ts=_AT,
    )
    assert got is not None


def test_the_lead_before_an_event_settles_with_the_emitter() -> None:
    stepper = pe.control_stepper(_emitter_source(1.0), RADIATORS)
    assert stepper is not None
    event = _AT + timedelta(hours=8)
    kw: dict[str, Any] = {
        "event_ts": event,
        "start_temp": 64.0,
        "target_temp": 70.0,
        "cooling": False,
        "outdoor_at": lambda _w: _OUT,
    }
    with_e = stepper_lead_minutes_before(stepper, **kw)
    instant = stepper_lead_minutes_before(_instant(stepper), **kw)
    assert with_e is not None and instant is not None and with_e > instant


def test_the_shared_lead_function_gives_the_emitter_lead_at_medium_confidence_only() -> None:
    """``compute_lead_minutes_from_rate`` (the heating time-of-use bank's lead; the ceiling guard and the nat-vent
    plan are cooling-only): a medium / high confidence emitter model starts earlier, a low one gets the plain
    formula."""
    stepper = pe.control_stepper(_emitter_source(1.0), RADIATORS)
    assert stepper is not None
    event = _AT + timedelta(hours=8)

    def lead(confidence: str, st: HouseStepper) -> float:
        return compute_lead_minutes_from_rate(
            6.0,
            4.0,
            min_minutes=30.0,
            max_minutes=240.0,
            safety_multiplier=1.3,
            fallback_minutes=45.0,
            start_temp=64.0,
            target_temp=70.0,
            outdoor_temp=_OUT,
            k_passive=-0.05,
            house_stepper=st,
            outdoor_at=lambda _w: _OUT,
            event_ts=event,
            confidence=confidence,
        )

    assert lead("medium", stepper) > lead("medium", _instant(stepper)) + 15.0
    assert lead("low", stepper) == lead("low", _instant(stepper))  # the gate is unchanged
    assert lead("none", stepper) == pytest.approx(6.0 / 4.0 * 60.0 * 1.3)


def test_the_out_of_reach_warning_follows_the_left_on_reach_not_the_coast(monkeypatch: pytest.MonkeyPatch) -> None:
    """With the lead capped at 240 min a slow floor must not log "looks out of reach" when the room does reach the
    target inside the cap (only the coast used to push the lead past it); it still does when the reach itself is out."""
    from custom_components.climate_advisor import thermal_lead_time as tlt  # noqa: PLC0415

    warned: list[str] = []
    monkeypatch.setattr(tlt, "_warn_out_of_reach", lambda label, *a, **k: warned.append(label))
    stepper = pe.control_stepper(_emitter_source(1.0), RADIATORS)
    assert stepper is not None
    reach = emitter_reach_minutes(stepper, 64.0, 70.0, _OUTDOOR, _AT, 600.0)
    assert reach is not None and 130.0 < reach < 200.0

    def lead(cap: float) -> float:
        return compute_lead_minutes_from_rate(
            6.0, 4.0, min_minutes=30.0, max_minutes=cap, safety_multiplier=1.3, fallback_minutes=45.0,
            start_temp=64.0, target_temp=70.0, outdoor_temp=_OUT, k_passive=-0.05, house_stepper=stepper,
            outdoor_at=_OUTDOOR, event_ts=_AT + timedelta(hours=8), confidence="medium", warn_label="Time-of-use bank",
        )  # fmt: skip

    assert lead(reach + 10.0) == reach + 10.0 and warned == []  # pinned at the cap by the margin: reachable, no warning
    assert lead(reach - 20.0) == reach - 20.0 and warned == ["Time-of-use bank"]  # the reach itself is out


def test_the_coast_search_stops_at_the_six_hour_cap() -> None:
    house = [float(_emit(1.0).house[k]) for k in p4.HOUSE_KEYS]
    minutes, peak = pem.coast(house, 8.0, 70.0, 70.0, 6.0, out=70.0, win=0.0, fan=0.0, hour=3.0)
    assert minutes == pem.COAST_MAX_STEPS * 15.0 == 360.0 and peak > 70.0
