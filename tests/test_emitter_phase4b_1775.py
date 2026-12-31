"""Radiator / underfloor model, phase 4b (Issue #1775): the operation timeline steps the emitter, and the heating
setpoint drops ahead of bedtime because the radiators keep the room warm.

Occupant view: on a home using the Radiator / underfloor model the plan no longer pretends the radiators heat the room
the instant the boiler starts and stop the instant it stops, and the bedtime setback starts that many minutes early
(never so early that the room would be left cold) so the house is as warm at bedtime as it would have been. A forced-air
home (v3 / v4) gets exactly the plan and the bedtime it got before.
"""

from __future__ import annotations

import asyncio
import dataclasses
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, PropertyMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor import operation_timeline as ot
from custom_components.climate_advisor import prediction_engines as pe
from custom_components.climate_advisor.automation import AutomationEngine
from custom_components.climate_advisor.comfort_band import band_resolver_for, resolve_active_band, select_comfort_band
from custom_components.climate_advisor.operation_timeline import build_timeline
from custom_components.climate_advisor.prediction_engines import HouseStepper
from custom_components.climate_advisor.thermal_lead_time import STOP_EARLY_MAX_MINUTES, emitter_stop_early_minutes
from tests import test_timeline_speedup_1727 as speedup
from tests.test_emitter_phase4a_1775 import RADIATORS, _emitter_source, _instant
from tests.timeline_fixtures import CONFIG, TZ, classification, make_snapshot

_NIGHT = datetime(2026, 11, 4, 1, 0, tzinfo=TZ)  # no sun term in the way


def _emitter_stepper(tau_e: float = 1.0) -> HouseStepper:
    stepper = pe.control_stepper(_emitter_source(tau_e), RADIATORS)
    assert stepper is not None and stepper.step_heat is not None
    return stepper


def _cold_snap(stepper: HouseStepper | None, indoor: float = 64.0) -> Any:
    snap = make_snapshot("cold", now=_NIGHT, indoor=indoor)
    return replace(snap, house_stepper=stepper)


def _sim(snap: Any, hours: float = 12.0) -> ot._Simulator:
    end = snap.now + timedelta(hours=hours)
    return ot._Simulator(snap, ot.model_rates(snap.thermal_model), ot._SegmentIndex(ot.build_segments(snap, end)), end)


# ------------------------------------------------------------------------- the timeline steps the emitter
def test_a_room_held_at_the_floor_starts_the_plan_with_warm_radiators() -> None:
    """Phase 4a's warm start: a room the thermostat is holding at its floor keeps its heat in the first step, where
    a cold room (64 F against the 66 F floor, not held) has the warm-up lag."""
    stepper = _emitter_stepper()
    held = _sim(_cold_snap(stepper, indoor=66.0)).run([])
    cold = _sim(_cold_snap(stepper, indoor=64.0)).run([])
    assert held is not None and cold is not None
    assert held.steps[0].temp >= 66.0 - 0.01  # held: the radiators already give what the room loses
    assert held.steps[0].hvac_min < ot.SIM_STEP_MINUTES  # a part of a step, not a full step of catch-up
    assert cold.steps[0].temp < 64.0  # a cold start still falls behind in its first step
    assert cold.steps[0].hvac_min == pytest.approx(ot.SIM_STEP_MINUTES)


def test_the_plan_with_an_emitter_warms_up_slowly_and_keeps_rising_after_the_heating_stops() -> None:
    """From 64 F against a 66 F night floor: the instant model gains at once and never exceeds the floor; the
    emitter model needs the warm-up and, once the heating stops, the room keeps rising above the floor."""
    stepper = _emitter_stepper()
    emitter_run = _sim(_cold_snap(stepper)).run([])
    instant_run = _sim(_cold_snap(_instant(stepper))).run([])
    assert emitter_run is not None and instant_run is not None
    floor = emitter_run.steps[0].seg.floor
    assert floor == 66.0
    # the warm-up lag: after the first 15 minutes the emitter plan is still under the floor with the heating on full
    assert emitter_run.steps[0].temp < instant_run.steps[0].temp - 1.0
    assert emitter_run.steps[0].temp < 64.0 + 0.1  # the radiators are still cold: the room has not gained yet
    assert emitter_run.steps[0].hvac_min == pytest.approx(ot.SIM_STEP_MINUTES)
    # the coast: a step with the heating off that is warmer than the step before it, both in the plan
    coasts = [
        (a, b)
        for a, b in zip(emitter_run.steps, emitter_run.steps[1:], strict=False)
        if a.hvac_min > 0 and b.hvac_min == 0 and b.temp > a.temp + 0.05
    ]
    assert coasts, "the room never kept rising after the heating stopped"
    assert max(s.temp for s in emitter_run.steps[:16]) > floor + 0.2
    assert max(s.temp for s in instant_run.steps[:16]) <= floor + 1e-9
    # a held step is a fraction of a step when the room only needs part of it
    assert any(0.0 < s.hvac_min < ot.SIM_STEP_MINUTES for s in emitter_run.steps)


def test_a_held_step_lands_the_room_on_the_floor() -> None:
    run = _sim(_cold_snap(_emitter_stepper())).run([])
    assert run is not None
    partial = [s for s in run.steps if 0.0 < s.hvac_min < ot.SIM_STEP_MINUTES]
    assert partial
    for step in partial:
        assert step.temp == pytest.approx(step.seg.floor, abs=1e-3)


def test_with_no_emitter_fields_the_timeline_is_byte_identical_to_the_instant_rule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pin: the plan of a stepper without the emitter fields (v4, v3, an emitter fit at the lower bound) is what the
    simulator produced before phase 4b, whichever model the stepper came from."""
    for stepper in (_instant(_emitter_stepper()), _instant(_emitter_stepper(3.0)), speedup._stepper(), None):
        snap = _cold_snap(stepper)
        new = repr(build_timeline(snap))
        monkeypatch.setattr(ot._Simulator, "run", speedup._reference_run)
        ref = repr(build_timeline(snap))
        monkeypatch.undo()
        assert new == ref


def test_the_emitter_plan_differs_from_the_instant_plan_only_when_the_stepper_has_the_fields() -> None:
    stepper = _emitter_stepper()
    with_e = repr(build_timeline(_cold_snap(stepper)))
    without = repr(build_timeline(_cold_snap(_instant(stepper))))
    assert with_e != without


def test_the_cached_base_trajectory_carries_the_emitter_state() -> None:
    """A window run reuses the base run's prefix; it must resume with the emitter heat the base run had there, so the
    reused plan equals a plan simulated from scratch."""
    stepper = _emitter_stepper()
    snap = _cold_snap(stepper)
    spans = [(snap.now + timedelta(hours=5), snap.now + timedelta(hours=7))]
    warm = _sim(snap)
    base = warm.run([])
    assert base is not None and warm._base is not None
    assert all(len(point) == 5 for point in warm._base[2])
    assert any(point[4] > 0.0 for point in warm._base[2]), "the base trajectory never held emitter heat"
    reused = warm.run(spans)
    scratch = _sim(snap).run(spans)
    assert reused is not None and scratch is not None
    assert repr(reused) == repr(scratch)
    assert warm.steps_simulated < 2 * len(base.steps)  # the second run did not start from step 0


def test_the_emitter_plan_with_a_window_open_still_loses_heat_through_the_window() -> None:
    stepper = _emitter_stepper()
    snap = _cold_snap(stepper, indoor=68.0)
    start = snap.now + timedelta(hours=1)
    run = _sim(snap).run([(start, start + timedelta(hours=1))])
    assert run is not None
    shut = _sim(snap).run([])
    assert shut is not None
    opened = [s for s in run.steps if s.window_open]
    assert opened and all(s.hvac_min == 0.0 for s in opened)  # an open window is never held by the heating
    assert min(s.temp for s in run.steps) < min(s.temp for s in shut.steps)


def test_cooling_acts_on_the_air_at_once_while_the_emitter_state_decays() -> None:
    """A hot afternoon on an emitter stepper: the cooling hold is the old arithmetic (rate against the ceiling), and
    no heat is added."""
    snap = replace(
        make_snapshot("hot", now=datetime(2026, 7, 4, 12, 0, tzinfo=TZ), indoor=75.0), house_stepper=_emitter_stepper()
    )
    run = _sim(snap).run([])
    assert run is not None
    cooling = [s for s in run.steps if s.hvac_mode == "cool"]
    assert cooling and all(s.hvac_min > 0 for s in cooling)
    assert not [s for s in run.steps if s.hvac_mode == "heat"]


# ------------------------------------------------------------------------------- how early the heating may stop
# 21:00 on the household's clock (Home Assistant's zone): the stop's coast is stepped at that hour of the sun, the
# hour _edge_coast_minutes uses, in every zone of the timezone matrix (Issue #1982).
_AT = datetime(2026, 1, 15, 21, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)


def _early(
    stepper: Any,
    *,
    indoor: float = 70.0,
    floor: float = 70.0,
    tol: float = 1.0,
    to_drop: float = 90.0,
    out: float = 38.0,
    **kw: Any,
) -> float:
    return emitter_stop_early_minutes(
        stepper,
        indoor=indoor,
        comfort_floor=floor,
        tolerance_f=tol,
        outdoor_at=lambda _w: out,
        now=_AT,
        minutes_to_drop=to_drop,
        **kw,
    )


def _edge_coast_minutes(stepper: HouseStepper, *, indoor: float = 70.0, tol: float = 1.0, out: float = 38.0) -> float:
    """The coast the stop is sized by, worked out here from the stepper alone: the heating runs from the bottom of the
    swing back to the floor from the emitter's average state, then stops."""
    assert stepper.step_heat is not None
    free = stepper.step_heat(indoor, indoor, 0.0, 0.0, out, 0.0, 0.0, 21.0)[0]
    e = (indoor - free) * 4.0
    t, mass = indoor - tol, indoor
    while t < indoor:
        t, mass, e = stepper.step_heat(t, mass, e, 1.0, out, 0.0, 0.0, 21.0)
    minutes = stepper.coast_minutes(t, mass, e, out, 0.0, 0.0, 21.0)
    assert minutes is not None
    return minutes


@pytest.mark.tz_sensitive  # Issue #1982: the coast is stepped at 21:00 on the household's clock
def test_the_stop_comes_a_coast_before_the_drop() -> None:
    stepper = _emitter_stepper(1.0)
    early = _early(stepper)
    assert 15.0 <= early < STOP_EARLY_MAX_MINUTES
    assert early == pytest.approx(_edge_coast_minutes(stepper))
    # a slower emitter coasts longer, so it stops earlier; a faster one stops later
    assert _early(_emitter_stepper(2.0)) > early > _early(_emitter_stepper(0.4))
    # a wider swing means a longer on-phase and more charge, so a longer coast
    assert _early(stepper, tol=1.5) >= early


def test_the_stop_is_never_more_than_ninety_minutes_early() -> None:
    slow = _emitter_stepper(3.0)  # the slowest a radiator fit goes
    assert _edge_coast_minutes(slow) >= 60.0
    assert _early(slow, max_early=45.0) == 45.0
    # a floor that would coast for five hours is still stopped no more than the bound before the drop
    floor = SimpleNamespace(
        step_heat=lambda t, m, e, u, out, win, fan, hour: (t + 0.6 * u, m, e),
        coast=lambda t, m, e, out, win, fan, hour: (300.0, t + 2.0),
    )
    assert _early(floor) == STOP_EARLY_MAX_MINUTES == 90.0


@pytest.mark.parametrize("stepper", [None, "instant", "v4"])
def test_a_forced_air_stepper_never_stops_early(stepper: Any) -> None:
    chosen = {None: None, "instant": _instant(_emitter_stepper()), "v4": speedup._stepper()}[stepper]
    assert _early(chosen) == 0.0


def test_a_room_already_under_the_comfort_band_is_not_stopped_early() -> None:
    stepper = _emitter_stepper()
    assert _early(stepper, indoor=70.0) > 0.0
    assert _early(stepper, indoor=68.9, floor=70.0, tol=1.0) == 0.0  # more than the swing under the band floor
    assert _early(stepper, indoor=69.5, floor=70.0, tol=1.0) > 0.0  # inside the swing: still holding the band


def test_a_room_that_would_fall_under_the_band_before_the_drop_shortens_or_cancels_the_stop() -> None:
    """The guard steps the stop forward to the drop with the emitter only at its average: a room that falls under the
    band before then is stopped later (or never)."""

    def step_heat(t: float, m: float, e: float, u: float, out: float, win: float, fan: float, hour: float):
        if u > 0:  # the on-phase: 0.6 F a step up
            return t + 0.6, m, e + 1.0
        if e == 0.0:  # the probe for the heat that holds the room
            return t - 0.1, m, e
        return t - 0.6, m, e  # the stop worked forward: the room falls 0.6 F a step

    def coast(t: float, m: float, e: float, out: float, win: float, fan: float, hour: float):
        return 60.0, t + 0.5

    fake = SimpleNamespace(step_heat=step_heat, coast=coast)
    assert _early(fake, tol=1.0, to_drop=60.0) == 15.0  # the second step is 1.2 F down: one whole step is safe
    assert _early(fake, tol=0.3, to_drop=60.0) == 0.0  # the very first step already falls too far
    assert _early(fake, tol=1.0, to_drop=10.0) == 60.0  # the drop is closer than the fall: nothing to refuse


def test_no_outdoor_reading_means_no_early_stop() -> None:
    stepper = _emitter_stepper()
    assert (
        emitter_stop_early_minutes(
            stepper,
            indoor=70.0,
            comfort_floor=70.0,
            tolerance_f=1.0,
            outdoor_at=lambda _w: None,
            now=_AT,
            minutes_to_drop=60.0,
        )
        == 0.0
    )


# ------------------------------------------------------------------------- the engine arms the sleep band early
_BEDTIME_CFG = {**CONFIG, "sleep_time": "22:30", "wake_time": "06:30", "primary_engine": "emitter"}


def _engine(
    stepper: Any,
    *,
    cfg: dict[str, Any] | None = None,
    indoor: float | None = 70.0,
    mode: str = "heat",
    **attrs: Any,
) -> tuple[Any, list[Any]]:
    """An engine with just what ``maybe_stop_heating_early`` reads; returns it with the bands it armed."""
    armed: list[Any] = []

    async def _apply(band: Any, *, reason: Any, mode_reason: str = "selector") -> None:
        armed.append(band)

    config = {**_BEDTIME_CFG, **(cfg or {})}
    fake = SimpleNamespace(
        config=config,
        _current_classification=classification(
            "cold", comfort_heat=config["comfort_heat"], comfort_cool=config["comfort_cool"]
        ),
        _occupancy_mode="home",
        _manual_override_active=False,
        _paused_by_door=False,
        _natural_vent_active=False,
        fan_owner=SimpleNamespace(owns_hvac=lambda: False),
        _tou_precondition_active=lambda _now: False,
        _control_stepper=lambda: stepper,
        _control_model=lambda: {"swing_heat_f": 1.0},
        _get_indoor_temp_f=lambda: indoor,
        _last_outdoor_temp=38.0,
        _apply_comfort_band=_apply,
        _band_num=lambda v: str(v),
        _stop_early_until=None,
        _override_confirm_pending=False,
        _deferred_while_pending=False,
        _override_confirm_mode=None,
        _override_confirm_time=None,
        resume_restore_pending=False,
        _sync_paused_by_door_with_live_sensors=AsyncMock(),
        hass=SimpleNamespace(states=SimpleNamespace(get=lambda _e: None)),
        climate_entity="climate.thermostat",
        _temp_unit="fahrenheit",
    )
    fake._scheduled_routine_waits_for_pending_override = lambda r: (
        AutomationEngine._scheduled_routine_waits_for_pending_override(fake, r)
    )
    for key, value in attrs.items():
        setattr(fake, key, value)
    fake.stop_early_active = lambda now: AutomationEngine.stop_early_active(fake, now)
    # Issue #1956: the early stop's share of the coast, cap and comfort tolerance, and the alpha's model source
    fake.dry_run = False
    for name in ("_early_stop_stepper", "_early_stop_fraction", "_early_stop_minutes", "_alpha_hooks"):
        setattr(fake, name, getattr(AutomationEngine, name).__get__(fake))
    fake.emitter_alpha_enabled = lambda: AutomationEngine.emitter_alpha_enabled(fake)
    fake._record_ca_stop = lambda now, reason, **kw: AutomationEngine._record_ca_stop(fake, now, reason, **kw)
    fake._next_bedtime = lambda now: AutomationEngine._next_bedtime(fake, now)
    fake._current_classification = fake._current_classification if mode == "heat" else classification("hot")
    return fake, armed


def _run(fake: Any, now: datetime) -> bool:
    return asyncio.run(AutomationEngine.maybe_stop_heating_early(fake, now, lambda _w: 38.0))


def test_the_sleep_band_is_armed_a_coast_before_bedtime_and_not_before() -> None:
    stepper = _emitter_stepper(1.0)
    bed = datetime(2026, 1, 15, 22, 30, tzinfo=TZ)
    fake, armed = _engine(stepper, indoor=68.0)
    comfort = fake.config["comfort_heat"]
    early = emitter_stop_early_minutes(
        stepper,
        indoor=68.0,
        comfort_floor=comfort,
        tolerance_f=1.0,
        outdoor_at=lambda _w: 38.0,
        now=bed - timedelta(minutes=60),
        minutes_to_drop=60.0,
        max_early=90.0,  # radiators (Issue #1956)
        fraction=0.75,  # three quarters of the coast (Issue #1956)
    )
    assert 15.0 <= early < 90.0
    assert _run(fake, bed - timedelta(minutes=early + 20)) is False and armed == []
    assert _run(fake, bed - timedelta(minutes=early - 5)) is True
    assert len(armed) == 1 and armed[0].context == "sleep" and armed[0].floor == fake.config["sleep_heat"]
    assert fake._stop_early_until == bed
    assert fake.stop_early_active(bed - timedelta(minutes=1)) and not fake.stop_early_active(bed)
    # once stopped it is not stopped again
    assert _run(fake, bed - timedelta(minutes=early - 10)) is False and len(armed) == 1


@pytest.mark.parametrize(
    ("label", "kwargs"),
    [
        ("forced air: no emitter fields", {"stepper": "instant"}),
        ("no stepper (still learning)", {"stepper": None}),
        ("a cooling day", {"mode": "cool"}),
        ("no reading", {"indoor": None}),
        ("the room is cold already", {"indoor": 65.0}),
        ("no setback: sleep heat is not lower", {"cfg": {"sleep_heat": 68.0}}),
        ("a manual override", {"_manual_override_active": True}),
        ("away", {"_occupancy_mode": "away"}),
        ("paused by a door", {"_paused_by_door": True}),
        ("a time-of-use bank holds the setpoint", {"_tou_precondition_active": lambda _n: True}),
    ],
)
def test_the_early_stop_does_not_apply(label: str, kwargs: dict[str, Any]) -> None:
    kw = dict(kwargs)
    chosen = kw.pop("stepper", "emitter")
    stepper = {"emitter": _emitter_stepper(1.0), "instant": _instant(_emitter_stepper(1.0)), None: None}[chosen]
    fake, armed = _engine(stepper, **kw)
    assert _run(fake, datetime(2026, 1, 15, 22, 25, tzinfo=TZ)) is False, label
    assert armed == [], label
    assert fake._stop_early_until is None, label


def test_it_never_applies_inside_the_sleep_window_or_far_from_bedtime() -> None:
    fake, armed = _engine(_emitter_stepper(1.0))
    assert _run(fake, datetime(2026, 1, 15, 23, 0, tzinfo=TZ)) is False  # already asleep
    assert _run(fake, datetime(2026, 1, 15, 15, 0, tzinfo=TZ)) is False  # seven hours before bedtime
    assert armed == []


def test_the_sleep_band_is_what_every_reader_sees_between_the_early_stop_and_bedtime() -> None:
    c = classification("cold", comfort_heat=68.0, comfort_cool=74.0)
    at = datetime(2026, 1, 15, 22, 0, tzinfo=TZ)
    day = resolve_active_band(c, _BEDTIME_CFG, occupancy_mode="home", now=at)
    early = resolve_active_band(c, _BEDTIME_CFG, occupancy_mode="home", now=at, stopped_early=True)
    sleep = select_comfort_band(c, _BEDTIME_CFG, occupancy_mode="home", in_sleep_window=True, aggressive_savings=False)
    assert day.context == "comfort" and day.floor == 68.0
    assert early == sleep and early.floor == 66.0


def test_an_engine_that_never_stopped_early_reports_not_active() -> None:
    bare = AutomationEngine.__new__(AutomationEngine)  # tests build engines this way: the attribute may be missing
    assert bare.stop_early_active(datetime(2026, 1, 15, 22, 0, tzinfo=TZ)) is False


def test_the_stepper_dataclass_is_not_changed_by_phase_4b() -> None:
    """The phase 4a fields are all there is; 4b adds none (consumers branch on the same three)."""
    assert [f.name for f in dataclasses.fields(HouseStepper)] == [
        "step",
        "heat_gain",
        "cool_gain",
        "step_heat",
        "coast",
        "e_start",
    ]


# ------------------------------------------------------------------------------- the edges of the early stop
def test_a_heater_that_cannot_lift_the_room_or_a_model_that_fails_gives_no_early_stop() -> None:
    flat = SimpleNamespace(step_heat=lambda t, m, e, u, *a: (t, m, e), coast=lambda *a: (60.0, 70.0))
    assert _early(flat) == 0.0  # the on-phase never gets the room back up to the floor
    no_rise = SimpleNamespace(step_heat=lambda t, m, e, u, *a: (t + 0.6 * u, m, e), coast=lambda *a: (0.0, 70.0))
    assert _early(no_rise) == 0.0  # nothing carries the room after the stop

    def broken(*_a: Any) -> Any:
        raise ValueError("a model that cannot be stepped")

    assert _early(SimpleNamespace(step_heat=broken, coast=broken)) == 0.0


@pytest.mark.parametrize("sleep_time", ["", None, "late", "ab:cd"])
def test_without_a_readable_bedtime_there_is_no_early_stop(sleep_time: Any) -> None:
    fake, armed = _engine(_emitter_stepper(1.0), cfg={"sleep_time": sleep_time})
    assert _run(fake, datetime(2026, 1, 15, 22, 25, tzinfo=TZ)) is False
    assert armed == []


def test_a_bedtime_after_midnight_counts_from_the_evening_before() -> None:
    fake, armed = _engine(_emitter_stepper(1.0), cfg={"sleep_time": "00:30", "wake_time": "07:30"})
    assert _run(fake, datetime(2026, 1, 15, 23, 55, tzinfo=TZ)) is True  # 35 minutes to 00:30 tomorrow
    assert fake._stop_early_until == datetime(2026, 1, 16, 0, 30, tzinfo=TZ) and len(armed) == 1


# ----------------------------------------------------------------- the coordinator's 5-minute check calls it
def _coordinator(monkeypatch: pytest.MonkeyPatch, **attrs: Any) -> tuple[Any, list[Any]]:
    from custom_components.climate_advisor import coordinator as coordinator_module  # noqa: PLC0415
    from custom_components.climate_advisor import zone_part  # noqa: PLC0415

    calls: list[Any] = []

    async def _decide(_coordinator: Any, method: Any, *args: Any) -> Any:
        calls.append((method, args))
        return await method(*args)

    monkeypatch.setattr(zone_part, "decide", _decide)
    coord = object.__new__(coordinator_module.ClimateAdvisorCoordinator)  # tests build coordinators this way
    coord.weather.outdoor_at = lambda _when: 38.0  # type: ignore[method-assign]
    coord._suppress_during_startup_coalescing = lambda _what: False  # type: ignore[method-assign]
    for key, value in attrs.items():
        setattr(coord, key, value)
    return coord, calls


def test_the_five_minute_check_asks_the_engine_to_stop_early(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[Any] = []

    async def _maybe(now: Any, outdoor_at: Any) -> bool:
        asked.append((now, outdoor_at))
        return True

    engine = SimpleNamespace(maybe_stop_heating_early=_maybe)
    coord, calls = _coordinator(monkeypatch, automation_engine=engine, _current_classification=object())
    asyncio.run(coord.emitter.check_early_stop())
    assert len(calls) == 1 and asked and asked[0][1] == coord.emitter.host.outdoor_at


@pytest.mark.parametrize(
    "attrs",
    [
        {"_current_classification": None},  # nothing classified yet
        {"automation_engine": None},  # no engine
        {},  # a bare coordinator with neither
    ],
)
def test_the_five_minute_check_does_nothing_without_an_engine_or_a_classification(
    monkeypatch: pytest.MonkeyPatch, attrs: dict[str, Any]
) -> None:
    engine = SimpleNamespace(maybe_stop_heating_early=lambda *a: pytest.fail("asked"))
    coord, calls = _coordinator(monkeypatch, **{"automation_engine": engine, **attrs})
    asyncio.run(coord.emitter.check_early_stop())
    assert calls == []


def test_the_five_minute_check_waits_while_the_restart_coalesces_and_never_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _boom(*_a: Any) -> bool:
        raise RuntimeError("the engine failed")

    engine = SimpleNamespace(maybe_stop_heating_early=_boom)
    coord, calls = _coordinator(monkeypatch, automation_engine=engine, _current_classification=object())
    coord._suppress_during_startup_coalescing = lambda _what: True  # type: ignore[method-assign]
    asyncio.run(coord.emitter.check_early_stop())
    assert calls == []  # held back while the restart settles
    coord._suppress_during_startup_coalescing = lambda _what: False  # type: ignore[method-assign]
    asyncio.run(coord.emitter.check_early_stop())  # a failing engine is logged, not raised: bedtime still acts
    assert len(calls) == 1


# ----------------------------------------------------------- review fixes: a real engine, not a stub
def _real_engine(stepper: Any, *, indoor: float = 68.0, climate_target: float | None = None) -> tuple[Any, list[Any]]:
    """A real ``AutomationEngine`` (MagicMock hass) with an emitter stepper, indoor reading and thermostat setpoint."""
    hass = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.async_create_task = MagicMock(side_effect=lambda coro: coro.close())
    state = (
        SimpleNamespace(state="heat", attributes={"temperature": climate_target})
        if climate_target is not None
        else None
    )
    hass.states.get = MagicMock(return_value=state)
    eng = AutomationEngine(
        hass=hass,
        climate_entity="climate.thermostat",
        weather_entity="weather.forecast_home",
        door_window_sensors=[],
        notify_service="notify.notify",
        config=dict(_BEDTIME_CFG),
    )
    eng._current_classification = classification("cold", comfort_heat=68.0, comfort_cool=74.0)
    eng._control_stepper = lambda: stepper  # type: ignore[method-assign]
    eng._get_indoor_temp_f = lambda: indoor  # type: ignore[method-assign]
    eng._last_outdoor_temp = 38.0
    eng._sync_paused_by_door_with_live_sensors = AsyncMock()  # type: ignore[method-assign]
    armed: list[Any] = []

    async def _apply(band: Any, *, reason: Any, mode_reason: str = "selector") -> None:
        armed.append(band)

    eng._apply_comfort_band = _apply  # type: ignore[method-assign]
    return eng, armed


# 30 minutes before the 22:30 bedtime: inside three quarters of the 45-minute coast (Issue #1956: 33.75 min)
_EARLY_AT = datetime(2026, 1, 15, 22, 0, tzinfo=TZ)


def test_a_real_engine_stops_early_when_nothing_gets_in_the_way() -> None:
    eng, armed = _real_engine(_emitter_stepper(1.0))
    assert asyncio.run(eng.maybe_stop_heating_early(_EARLY_AT, lambda _w: 38.0)) is True
    assert len(armed) == 1 and eng.stop_early_active(_EARLY_AT)


def test_an_unconfirmed_manual_change_is_not_overwritten_by_the_early_stop() -> None:
    """The occupant turned it up a moment ago: the confirm timer decides, the early stop waits (#1119)."""
    eng, armed = _real_engine(_emitter_stepper(1.0))
    eng._override_confirm_pending = True
    assert asyncio.run(eng.maybe_stop_heating_early(_EARLY_AT, lambda _w: 38.0)) is False
    assert armed == [] and eng._stop_early_until is None and eng._deferred_while_pending is True
    eng._override_confirm_pending = False
    assert asyncio.run(eng.maybe_stop_heating_early(_EARLY_AT, lambda _w: 38.0)) is True  # once confirmed it goes on


def test_a_dashboard_resume_restore_in_flight_holds_the_early_stop() -> None:
    eng, armed = _real_engine(_emitter_stepper(1.0))
    with patch.object(AutomationEngine, "resume_restore_pending", new_callable=PropertyMock, return_value=True):
        assert asyncio.run(eng.maybe_stop_heating_early(_EARLY_AT, lambda _w: 38.0)) is False
    assert armed == []


def test_the_door_pause_is_reconciled_with_the_live_sensors_before_the_gate() -> None:
    eng, _armed = _real_engine(_emitter_stepper(1.0))

    async def _pause() -> None:
        eng._paused_by_door = True

    eng._sync_paused_by_door_with_live_sensors = _pause  # type: ignore[method-assign]
    assert asyncio.run(eng.maybe_stop_heating_early(_EARLY_AT, lambda _w: 38.0)) is False


@pytest.mark.parametrize("attr", ["_natural_vent_active", "_whf_owns"])
def test_natural_ventilation_and_the_whole_house_fan_hold_the_early_stop(attr: str) -> None:
    eng, armed = _real_engine(_emitter_stepper(1.0))
    if attr == "_natural_vent_active":
        eng._natural_vent_active = True
    else:
        eng.fan_owner.owns_hvac = lambda: True  # type: ignore[method-assign]
    assert asyncio.run(eng.maybe_stop_heating_early(_EARLY_AT, lambda _w: 38.0)) is False
    assert armed == []


def test_a_thermostat_already_reading_the_sleep_setpoint_does_not_arm_by_itself() -> None:
    """A restart inside the window loses the flag and keeps comfort until bedtime (the safe direction): a thermostat
    that reads the sleep setpoint is no reason to arm; only the normal stop rule, with its comfort-fall guard, is."""
    eng, armed = _real_engine(_emitter_stepper(1.0), indoor=64.5, climate_target=66.0)  # the room is already cold
    assert asyncio.run(eng.maybe_stop_heating_early(_EARLY_AT, lambda _w: 38.0)) is False
    assert armed == [] and eng._stop_early_until is None and not eng.stop_early_active(_EARLY_AT)


def test_the_cycle_arms_the_sleep_band_while_an_early_stop_is_in_force() -> None:
    """apply_classification resolves the sleep band between the early stop and bedtime (not the day band)."""
    eng, _armed = _real_engine(_emitter_stepper(1.0))
    c = eng._current_classification
    now = datetime(2026, 1, 15, 22, 0, tzinfo=TZ)
    eng._stop_early_until = datetime(2026, 1, 15, 22, 30, tzinfo=TZ)
    bands: list[Any] = []

    async def _capture(band: Any, *, reason: Any, mode_reason: str = "selector") -> None:
        bands.append(band)

    eng._apply_comfort_band = _capture  # type: ignore[method-assign]
    with patch("custom_components.climate_advisor.automation.dt_util.now", return_value=now):
        asyncio.run(eng.apply_classification(c))
        assert [b.floor for b in bands] and bands[-1].floor == 66.0
        bands.clear()
        eng._stop_early_until = None  # the same cycle without it arms the day band
        asyncio.run(eng.apply_classification(c))
    assert bands and bands[-1].floor == 68.0


def test_the_plan_reads_the_sleep_band_until_bedtime_while_the_early_stop_is_in_force() -> None:
    c = classification("cold", comfort_heat=68.0, comfort_cool=74.0)
    at = datetime(2026, 1, 15, 22, 0, tzinfo=TZ)
    bed = datetime(2026, 1, 15, 22, 30, tzinfo=TZ)
    plain = band_resolver_for(c, _BEDTIME_CFG)
    early = band_resolver_for(c, _BEDTIME_CFG, lambda: bed)
    off = band_resolver_for(c, _BEDTIME_CFG, lambda: None)
    assert plain(at, "home").floor == 68.0 and off(at, "home").floor == 68.0
    assert early(at, "home").floor == 66.0 and early(bed - timedelta(seconds=1), "home").floor == 66.0
    assert early(bed, "home") == plain(bed, "home")  # at bedtime the schedule's own sleep band
    assert early(bed - timedelta(hours=3), "home").floor == 66.0  # only ever asked from now on


@pytest.mark.parametrize("indoor", [70.0, 74.0])
def test_a_room_well_above_the_floor_plans_exactly_as_a_cold_start(
    indoor: float, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The warm start needs a room held at the floor (within one swing of it); a warm room is not being heated."""
    stepper = _emitter_stepper()
    warm = _sim(_cold_snap(stepper, indoor=indoor)).run([])
    monkeypatch.setattr(ot, "emitter_hold_state", lambda *a, **k: None)  # the old cold start, always
    cold = _sim(_cold_snap(stepper, indoor=indoor)).run([])
    assert warm is not None and cold is not None and repr(warm.steps) == repr(cold.steps)


def test_a_room_held_at_the_floor_does_start_warm(monkeypatch: pytest.MonkeyPatch) -> None:
    stepper = _emitter_stepper()
    warm = _sim(_cold_snap(stepper, indoor=66.5)).run([])
    monkeypatch.setattr(ot, "emitter_hold_state", lambda *a, **k: None)
    cold = _sim(_cold_snap(stepper, indoor=66.5)).run([])
    assert warm is not None and cold is not None and repr(warm.steps) != repr(cold.steps)


def test_the_chart_and_plan_read_the_early_stop_through_the_coordinator() -> None:
    from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator

    bed = datetime(2026, 1, 15, 22, 30, tzinfo=TZ)
    coord = ClimateAdvisorCoordinator.__new__(ClimateAdvisorCoordinator)
    assert coord.emitter.early_stop_until() is None  # no engine yet
    eng = SimpleNamespace(stop_early_active=lambda _n: True, _stop_early_until=bed)
    coord.automation_engine = eng  # type: ignore[assignment]
    assert coord.emitter.early_stop_until() == bed
    eng.stop_early_active = lambda _n: False
    assert coord.emitter.early_stop_until() is None
