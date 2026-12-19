"""Issue #1956: Radiant overshoot control (alpha) -- the overshoot limiter and the bedtime early stop's share.

Occupant outcome: on a radiator or underfloor zone with the setting on (off by default), a heating run whose stored
heat would carry the room more than 0.5 F past the target gets the thermostat set 1 F lower until the room peaks,
falls 0.5 F under the target or 4 h pass; the bedtime setback starts three quarters of the coast early (at most 90
minutes for radiators, 60 for underfloor). Target Temperature, Heat Threshold and the heating group demand show the
lowered value while it acts, also observe-only. With the setting off nothing changes. These tests drive the pure
decision, the real engine's one setpoint path and the shared threshold assembly.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.climate_advisor import emitter_limiter as el
from custom_components.climate_advisor.const import (
    CONF_EMITTER_OVERSHOOT_CONTROL,
    CONFIG_METADATA,
    DEFAULT_EMITTER_OVERSHOOT_CONTROL,
)
from custom_components.climate_advisor.engine_inputs import StaticEngineInputs
from custom_components.climate_advisor.thermal_lead_time import emitter_room_at_drop, emitter_stop_early_minutes
from tools.sim_harness._loop import run_coro
from tools.sim_harness.build_engine import build_headless_engine
from tools.sim_harness.fake_hass import FakeState

T0 = datetime(2026, 1, 13, 14, 0, 0, tzinfo=UTC)  # mid-afternoon: outside the 22:30-06:30 sleep window
ENTITY = "climate.test_thermostat"


def _inp(now=T0, **kw):
    args = {
        "now": now,
        "enabled": True,
        "gate_open": True,
        "gate_reason": None,
        "heat_mode": True,
        "heating": True,
        "target_f": 68.0,
        "mean5_f": 68.0,
        "mean10_f": 68.0,
        "run_minutes": 20.0,
        "min_run_min": 10.0,
        "min_off_min": 10.0,
        "predicted_peak_f": 68.8,
        "coast_min": 45.0,
    }
    args.update(kw)
    return el.LimiterInputs(**args)


def _active(start=T0, **kw):
    args = {
        "active": True,
        "started_at": start,
        "target_f": 68.0,
        "lowered_by_f": 1.0,
        "max_mean_f": 68.0,
        "predicted_peak_f": 68.8,
        "until": start + timedelta(minutes=45),
    }
    args.update(kw)
    return el.LimiterState(**args)


# ── the pure decision ───────────────────────────────────────────────────────────────────────────────────────────────
class TestDecision:
    def test_starts_when_the_stored_heat_would_overshoot(self):
        d = el.decide_limiter(el.LimiterState(), _inp())
        assert (d.action, d.reason) == (el.ACTION_START, el.REASON_OVERSHOOT)
        assert d.state.active and d.state.lowered_by_f == el.LIMITER_LOWER_F == 1.0
        assert d.state.target_f == 68.0 and d.state.until == T0 + timedelta(minutes=45)

    @pytest.mark.parametrize(
        "kw",
        [
            {"predicted_peak_f": 68.4},  # under the 0.5 F margin
            {"run_minutes": 9.0},  # radiators: 10-minute minimum run
            {"heating": False},
            {"enabled": False},
            {"gate_open": False, "gate_reason": "sleep_window"},
            {"heat_mode": False},
            {"predicted_peak_f": None},
            {"run_minutes": None},
        ],
    )
    def test_holds_off(self, kw):
        d = el.decide_limiter(el.LimiterState(), _inp(**kw))
        assert d.action == el.ACTION_NONE and not d.state.active

    def test_learned_correction_scales_the_predicted_rise(self):
        assert el.decide_limiter(el.LimiterState(), _inp(predicted_peak_f=68.4, k=1.5)).action == el.ACTION_START
        assert el.decide_limiter(el.LimiterState(), _inp(predicted_peak_f=68.8, k=0.5)).action == el.ACTION_NONE

    def test_underfloor_needs_a_longer_run(self):
        run, off = el.run_minimums("underfloor")
        assert (run, off) == (15.0, 20.0) and el.run_minimums("radiators") == (10.0, 10.0)
        d = el.decide_limiter(el.LimiterState(), _inp(run_minutes=12.0, min_run_min=run, min_off_min=off))
        assert d.action == el.ACTION_NONE

    def test_releases_at_the_comfort_guard_at_once(self):
        d = el.decide_limiter(_active(), _inp(now=T0 + timedelta(minutes=5), mean5_f=67.5, mean10_f=67.6))
        assert (d.action, d.reason) == (el.ACTION_RELEASE, el.END_COMFORT) and not d.state.active

    def test_releases_once_peaked_after_the_minimum_hold(self):
        st = _active(max_mean_f=68.6)
        early = el.decide_limiter(st, _inp(now=T0 + timedelta(minutes=10), mean5_f=68.4, mean10_f=68.4))
        assert early.action == el.ACTION_NONE and early.state.active  # not judged in the first 15 minutes
        late = el.decide_limiter(st, _inp(now=T0 + timedelta(minutes=20), mean5_f=68.4, mean10_f=68.44))
        assert (late.action, late.reason) == (el.ACTION_RELEASE, el.END_PEAKED)

    def test_still_rising_is_held_and_tracks_the_highest_mean(self):
        d = el.decide_limiter(_active(), _inp(now=T0 + timedelta(minutes=20), mean5_f=68.7, mean10_f=68.7))
        assert d.action == el.ACTION_NONE and d.state.max_mean_f == 68.7

    def test_underfloor_minimum_off_delays_the_peak_release(self):
        st = _active(max_mean_f=68.6)
        d = el.decide_limiter(st, _inp(now=T0 + timedelta(minutes=17), mean10_f=68.4, min_off_min=20.0))
        assert d.action == el.ACTION_NONE

    def test_four_hours_at_most(self):
        d = el.decide_limiter(_active(), _inp(now=T0 + timedelta(hours=4), mean5_f=68.9, mean10_f=68.9))
        assert (d.action, d.reason) == (el.ACTION_RELEASE, el.END_MAX_TIME)

    @pytest.mark.parametrize(
        ("kw", "reason"),
        [
            ({"enabled": False}, el.END_DISABLED),
            ({"gate_open": False, "gate_reason": "door_window_pause"}, "gate:door_window_pause"),
            ({"heat_mode": False}, el.END_NOT_HEATING_MODE),
            ({"target_f": 64.0}, el.END_TARGET_CHANGED),
        ],
    )
    def test_releases_for_an_owner_or_a_new_target(self, kw, reason):
        d = el.decide_limiter(_active(), _inp(now=T0 + timedelta(minutes=5), mean5_f=68.6, **kw))
        assert (d.action, d.reason) == (el.ACTION_RELEASE, reason)


class TestTerm:
    def test_lowers_the_plain_target(self):
        assert el.limiter_term_f(target_f=68.0, remote_f=0.0, lowered_by_f=1.0, floor_f=68.0) == -1.0

    def test_cancels_the_remote_raise_too(self):
        assert el.limiter_term_f(target_f=68.0, remote_f=2.0, lowered_by_f=1.0, floor_f=68.0) == -3.0

    def test_own_floor_clamp(self):
        # never under floor - 1 F, whatever the request
        assert el.limiter_term_f(target_f=68.0, remote_f=0.0, lowered_by_f=3.0, floor_f=68.0) == -1.0
        assert el.limiter_term_f(target_f=70.0, remote_f=0.0, lowered_by_f=1.0, floor_f=68.0) == -1.0
        assert el.limiter_term_f(target_f=68.0, remote_f=0.0, lowered_by_f=0.0, floor_f=68.0) == 0.0


class TestNumbers:
    def test_early_stop_numbers(self):
        assert el.early_stop_cap_minutes("radiators") == 90.0
        assert el.early_stop_cap_minutes("underfloor") == 60.0
        assert el.early_stop_tolerance_f(0.6, 1.5) == 0.6
        assert el.early_stop_tolerance_f(2.0, 1.5) == 1.0
        assert el.early_stop_tolerance_f(None, 1.5) == 1.0
        assert el.clamp_fraction(None) == 0.75 and el.clamp_fraction(0.5) == 0.5 and el.clamp_fraction(9) == 0.75
        assert el.clamp_k(3.0) == 1.5 and el.clamp_k("x") == 1.0

    def test_live_emitter_state_charges_and_decays(self):
        assert el.live_emitter_f(0.0, q_h=5.0, tau_e_h=1.0, heating_since_state_min=0, off_since_state_min=0) == 0.0
        on = el.live_emitter_f(0.0, q_h=5.0, tau_e_h=1.0, heating_since_state_min=60, off_since_state_min=0)
        assert on == pytest.approx(5.0 * (1 - 2.718281828**-1), rel=1e-6)
        off = el.live_emitter_f(4.0, q_h=5.0, tau_e_h=1.0, heating_since_state_min=0, off_since_state_min=60)
        assert off == pytest.approx(4.0 / 2.718281828, rel=1e-6)

    def test_mean_since(self):
        s = [(T0 - timedelta(minutes=9), 68.0), (T0 - timedelta(minutes=4), 68.4), (T0, 68.6)]
        assert el.mean_since(s, T0, 300) == pytest.approx(68.5)
        assert el.mean_since(s, T0, 600) == pytest.approx((68.0 + 68.4 + 68.6) / 3)
        assert el.mean_since([], T0, 300) is None

    def test_coast_adjusted_attr(self):
        assert el.coast_adjusted_attr(None) is None
        view = {"reason": "overshoot", "lowered_by_f": 1.0, "until": "x", "heat_f": 67.0}
        assert el.coast_adjusted_attr(view) == {"reason": "overshoot", "lowered_by_f": 1.0, "until": "x"}


class _Stepper:
    """A stand-in emitter stepper: the room holds, the coast is fixed (minutes, peak)."""

    def __init__(self, coast_min: float):
        self._coast = coast_min

    def step_heat(self, t, mass, e, u, out, win, fan, hour):
        return (t + 0.4 * u, mass, e)

    def coast(self, t, mass, e, out, win, fan, hour):
        return (self._coast, t + 0.5)


class TestEarlyStopFraction:
    def _early(self, coast, **kw):
        args = {
            "indoor": 68.0,
            "comfort_floor": 68.0,
            "tolerance_f": 1.0,
            "outdoor_at": lambda _t: 30.0,
            "now": T0,
            "minutes_to_drop": 30.0,
        }
        args.update(kw)
        return emitter_stop_early_minutes(_Stepper(coast), **args)

    def test_full_coast_by_default(self):
        assert self._early(60.0) == 60.0

    def test_three_quarters(self):
        assert self._early(60.0, fraction=0.75) == 45.0

    def test_cap(self):
        assert self._early(120.0, fraction=0.75, max_early=60.0) == 60.0

    def test_room_at_the_drop_is_the_coast_walked_to_bedtime(self):
        at = emitter_room_at_drop(_Stepper(60.0), indoor=68.0, outdoor_at=lambda _t: 30.0, now=T0, minutes_to_drop=30)
        assert at == pytest.approx(68.0)  # the stand-in holds the room
        assert (
            emitter_room_at_drop(_Stepper(60.0), indoor=68.0, outdoor_at=lambda _t: None, now=T0, minutes_to_drop=30)
            is None
        )
        assert (
            emitter_room_at_drop(object(), indoor=68.0, outdoor_at=lambda _t: 30.0, now=T0, minutes_to_drop=30) is None
        )


# ── the setting ─────────────────────────────────────────────────────────────────────────────────────────────────────
def test_setting_is_advanced_and_off_by_default():
    meta = CONFIG_METADATA[CONF_EMITTER_OVERSHOOT_CONTROL]
    assert meta["label"] == "Radiant overshoot control, alpha" and meta["category"] == "advanced"
    assert DEFAULT_EMITTER_OVERSHOOT_CONTROL is False and meta["default"] is False
    assert "Early test feature" in meta["description"]


# ── the real engine: the one setpoint path ──────────────────────────────────────────────────────────────────────────
class Env:
    def __init__(
        self, *, enabled=True, heating_system="radiators", dry_run=False, peak=68.8, indoor=68.0, cfg=None, start=T0
    ):
        config = {
            "comfort_heat": 68.0,
            "comfort_cool": 76.0,
            "sleep_time": "22:30",
            "wake_time": "06:30",
            "heating_system": heating_system,
            CONF_EMITTER_OVERSHOOT_CONTROL: enabled,
            "fan_mode": "disabled",
            "thermostat_hvac_modes": ["off", "heat", "cool"],
            "thermostat_action": "scripted",
        }
        config.update(cfg or {})
        if enabled is None:
            config.pop(CONF_EMITTER_OVERSHOOT_CONTROL)  # a zone that never saw the setting
        self.engine, self.hass, self.sched, self.log = build_headless_engine(
            config=config,
            climate_entity=ENTITY,
            climate_state="heat",
            climate_attributes={"current_temperature": indoor, "temperature": 68.0, "hvac_action": "heating"},
            start_time=start,
            inputs=StaticEngineInputs(indoor_f=indoor),
            dry_run=dry_run,
        )
        self.peak = peak
        self.engine._emitter_alpha_hooks = el.EmitterAlphaHooks(
            coast=lambda reading, now: el.CoastView(peak_f=self.peak, coast_min=45.0, confidence="ok"),
            k=lambda: 1.0,
            fraction=lambda: 0.75,
            stepper=lambda: None,
        )
        self.engine.note_heating_state(True, start - timedelta(minutes=20))

    def set_room(self, indoor: float, action: str | None = None) -> None:
        cs = self.hass.states.get(ENTITY)
        attrs = dict(cs.attributes)
        attrs["current_temperature"] = indoor
        if action is not None:
            attrs["hvac_action"] = action
        self.hass.states.set(ENTITY, FakeState(state=cs.state, attributes=attrs))

    def run(self, coro):
        with self.sched.installed():
            return run_coro(coro)

    def advance(self, seconds: float) -> None:
        with self.sched.installed():
            self.sched.advance_by(seconds)

    def write(self, target=68.0):
        return self.run(self.engine._set_temperature(target, reason="band", mode="heat"))

    def check(self):
        return self.run(self.engine.overshoot_limit_check())

    def sp(self) -> list[float]:
        return [
            a["data"]["temperature"]
            for a in self.hass.action_log
            if a["domain"] == "climate" and a["service"] == "set_temperature"
        ]

    def events(self, name):
        return [p for (t, p, _ts) in self.log if t == name]


class TestEngine:
    def test_lowers_then_restores_through_the_one_path(self):
        env = Env()
        env.write()
        env.check()
        assert env.sp() == [68.0, 67.0]
        started = env.events(el.EVENT_STARTED)
        assert started and started[0]["lowered_by_f"] == 1.0 and started[0]["target"] == 68.0
        assert env.engine.ca_stop_mark()["reason"] == "ca_limiter"
        assert env.engine._pending_setpoint_target == 68.0  # the comfort target never moves
        assert env.engine.commanded_setpoint_for(68.0, "heat") == 67.0
        assert env.engine.remote_comfort_target_f() == 68.0  # the P7 deadband excuse judges the target
        env.write()  # any other writer (the 30-minute band) re-sends the target: the term is kept
        assert env.sp()[-1] == 67.0
        view = env.engine.coast_adjustment_view()
        assert view["reason"] == "overshoot" and view["heat_f"] == 67.0 and view["lowered_by_f"] == 1.0
        # the room rises from the stored heat, then turns down: released once peaked
        env.set_room(68.6, "idle")
        env.advance(300)
        env.check()
        env.advance(300)
        env.check()
        env.advance(600)
        env.set_room(68.2)
        env.check()
        env.advance(300)
        env.check()
        assert env.sp()[-1] == 68.0
        ended = env.events(el.EVENT_ENDED)
        assert ended and ended[0]["reason"] == el.END_PEAKED
        assert env.engine.coast_adjustment_view() is None

    def test_comfort_guard_restores_at_once(self):
        env = Env()
        env.write()
        env.check()
        env.set_room(67.4, "idle")
        env.advance(300)
        env.check()
        env.advance(300)
        env.check()
        assert env.sp()[-1] == 68.0
        assert env.events(el.EVENT_ENDED)[0]["reason"] == el.END_COMFORT

    def test_setting_off_is_identical(self):
        base, off = Env(enabled=None), Env(enabled=False)
        for env in (base, off):
            env.write()
            env.check()
            env.set_room(68.6, "idle")
            env.advance(600)
            env.check()
        assert off.sp() == [68.0]
        assert off.engine._command_adjustments(68.0, "heat") == (("remote", 0.0),)
        assert off.engine.coast_adjustment_view() is None
        assert not off.events(el.EVENT_STARTED) and off.engine.ca_stop_mark() is None
        assert base.sp() == off.sp() == [68.0]
        assert base.engine.coast_adjustment_view() is None and not base.events(el.EVENT_STARTED)
        assert base.engine.commanded_setpoint_for(68.0, "heat") == off.engine.commanded_setpoint_for(68.0, "heat")

    def test_forced_air_never_limits(self):
        env = Env(heating_system="forced_air")
        env.write()
        env.check()
        assert env.sp() == [68.0] and env.engine.coast_adjustment_view() is None

    def test_no_overshoot_predicted_no_write(self):
        env = Env(peak=68.3)
        env.write()
        env.check()
        assert env.sp() == [68.0] and not env.events(el.EVENT_STARTED)

    def test_minimum_run(self):
        env = Env()
        env.engine.note_heating_state(False, T0 - timedelta(minutes=6))
        env.engine.note_heating_state(True, T0 - timedelta(minutes=5))
        env.write()
        env.check()
        assert env.sp() == [68.0]

    def test_observe_only_decides_the_same_and_writes_nothing(self):
        env = Env(dry_run=True)
        env.write()
        env.check()
        assert env.sp() == []  # nothing is sent
        view = env.engine.coast_adjustment_view()
        assert view is not None and view["heat_f"] == 67.0
        assert env.events(el.EVENT_STARTED)[0]["observe_only"] is True
        assert env.engine.ca_stop_mark() is None  # an observe-only decision is not CA's stop

    @pytest.mark.parametrize("gate", ["sleep", "override", "paused"])
    def test_gates(self, gate):
        env = Env(start=T0.replace(hour=23) if gate == "sleep" else T0)
        env.write()
        if gate == "override":
            env.engine._manual_override_active = True
        if gate == "paused":
            env.engine._paused_by_door = True
        env.check()
        assert not env.events(el.EVENT_STARTED)

    def test_automation_off_release_carries_no_term(self):
        env = Env()
        env.write()
        env.check()
        assert env.sp()[-1] == 67.0
        env.run(env.engine.release_command_adjustments())
        assert env.sp()[-1] == 68.0
        assert env.events(el.EVENT_ENDED)[0]["reason"] == el.END_AUTOMATION_OFF


# ── the shared outputs: Heat Threshold, heating group demand, Target Temperature ──────────────────────────────────
def test_thresholds_follow_the_coast_and_only_with_the_alpha_on():
    from custom_components.climate_advisor.automation import active_thresholds_for
    from custom_components.climate_advisor.classifier import DayClassification

    def coordinator_for(env):
        c = DayClassification(
            day_type="cold",
            trend_direction="stable",
            trend_magnitude=0,
            today_high=35,
            today_low=20,
            tomorrow_high=35,
            tomorrow_low=20,
        )
        c.hvac_mode = "heat"
        return SimpleNamespace(
            config=env.engine.config,
            current_classification=c,
            _occupancy_mode="home",
            automation_engine=env.engine,
            current_hold=lambda _now: None,
        )

    on = Env()
    on.write()
    on.check()
    with on.sched.installed():
        th = active_thresholds_for(coordinator_for(on), T0)
    assert th["heat"] == 67.0 and th["coast_adjusted"]["reason"] == "overshoot"
    off = Env(enabled=False)
    off.write()
    off.check()
    with off.sched.installed():
        plain = active_thresholds_for(coordinator_for(off), T0)
    assert "coast_adjusted" not in plain and plain["heat"] == 68.0


# ── the bedtime early stop: both paths, and what the run records learn from ────────────────────────────────────────
def _hooks(stepper=None):
    return el.EmitterAlphaHooks(
        coast=lambda r, now: None,
        k=lambda: 1.0,
        fraction=lambda: 0.75,
        stepper=lambda: stepper,
    )


def test_the_shipped_path_records_the_stop_with_its_bedtime_and_prediction():
    import asyncio

    from tests import test_emitter_phase4b_1775 as p4b

    eng, armed = p4b._real_engine(p4b._emitter_stepper(1.0))
    eng.set_emitter_alpha_hooks(_hooks())
    assert asyncio.run(eng.maybe_stop_heating_early(p4b._EARLY_AT, lambda _w: 38.0)) is True
    mark = eng.ca_stop_mark()
    assert len(armed) == 1 and mark is not None
    assert mark["reason"] == "ca_early_stop" and mark["t"] == p4b._EARLY_AT.timestamp()
    assert mark["drop_at"] == eng._stop_early_until.timestamp() and isinstance(mark["pred_f"], float)


def test_the_alpha_adds_the_early_stop_to_a_zone_on_another_engine():
    import asyncio

    from tests import test_emitter_phase4b_1775 as p4b

    def build(alpha):
        eng, armed = p4b._real_engine(None)  # the primary engine has no emitter fields (v4 / v3)
        eng.config = {
            **eng.config,
            "primary_engine": "v4",
            "heating_system": "radiators",
            CONF_EMITTER_OVERSHOOT_CONTROL: alpha,
        }
        eng.set_emitter_alpha_hooks(_hooks(stepper=p4b._emitter_stepper(1.0)))
        return eng, armed

    off, off_armed = build(False)
    assert asyncio.run(off.maybe_stop_heating_early(p4b._EARLY_AT, lambda _w: 38.0)) is False and off_armed == []
    on, on_armed = build(True)
    assert asyncio.run(on.maybe_stop_heating_early(p4b._EARLY_AT, lambda _w: 38.0)) is True and len(on_armed) == 1


def test_underfloor_caps_the_early_stop_at_an_hour():
    assert el.early_stop_cap_minutes("underfloor") == 60.0


def test_live_emitter_without_a_time_constant_is_full_output_while_heating_and_zero_while_off() -> None:
    assert el.live_emitter_f(3.0, q_h=7.0, tau_e_h=0.0, heating_since_state_min=5.0, off_since_state_min=0.0) == 7.0
    assert el.live_emitter_f(3.0, q_h=7.0, tau_e_h=0.0, heating_since_state_min=0.0, off_since_state_min=5.0) == 0.0


def test_the_coast_view_reader_returns_none_without_an_engine_or_on_a_failed_read() -> None:
    assert el.coast_view_of(SimpleNamespace()) is None
    assert el.coast_view_of(SimpleNamespace(automation_engine=SimpleNamespace(coast_adjustment_view=None))) is None

    def _boom() -> dict[str, object]:
        raise RuntimeError("read failed")

    assert el.coast_view_of(SimpleNamespace(automation_engine=SimpleNamespace(coast_adjustment_view=_boom))) is None
    assert el.coast_view_of(SimpleNamespace(automation_engine=SimpleNamespace(coast_adjustment_view=lambda: 3))) is None
    view = {"reason": "overshoot", "lowered_by_f": 1.0, "until": None}
    assert (
        el.coast_view_of(SimpleNamespace(automation_engine=SimpleNamespace(coast_adjustment_view=lambda: view))) == view
    )
