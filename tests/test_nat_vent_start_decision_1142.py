"""Issue #1142 D1 (#1140) + D2 (#1138): ONE nat-vent start decision, in the nat-vent FSM.

Owner decisions (2026-11-01):
- D1: with no working fan (fan_mode disabled, or the fan command SUPPRESSED) an open window pauses HVAC
  like any other (household rule 3) instead of starting windows-only nat-vent; the Activity Report must
  not claim a fan transition that never happened.
- D2: the forecast-peak and thermal-floor guards are part of the start decision and hold on every site that
  can start nat-vent (window-open handler, paused-by-door reactivation, idle-open re-entry, grace-expiry
  re-check), re-evaluated every tick. Startup adoption of an already-running fan is excluded.

REAL ``AutomationEngine`` + the state-following fake thermostat (``tests.test_restore_resolved_band``).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import patch

import pytest

from custom_components.climate_advisor.automation import AutomationEngine, FanCommandResult
from custom_components.climate_advisor.const import (
    CONF_FAN_MODE,
    FAN_MODE_BOTH,
    FAN_MODE_WHOLE_HOUSE,
)
from custom_components.climate_advisor.nat_vent_cycling import nat_vent_band
from custom_components.climate_advisor.nat_vent_fsm import (
    NatVentFsmEvent,
    NatVentFsmEventKind,
    NatVentFsmInputs,
    transition,
)
from custom_components.climate_advisor.nat_vent_gate import (
    FLOOR_IMMINENT,
    FORECAST_PEAK_ABOVE_THRESHOLD,
    NO_WORKING_FAN,
    NatVentStartVetoInputs,
    decide_nat_vent_start_veto,
)
from custom_components.climate_advisor.nat_vent_lifecycle import NatVentLifecycleState
from tests.test_door_pause_recorded_1132 import (
    _AUTOMATION,
    _DAY,
    _close,
    _engine,
    _floor_imminent,
    _forecast_peak_ahead,
    _open,
    _paused_engine,
    _run,
)
from tests.test_restore_resolved_band import _classification, _make_engine

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _no_fan_engine(*, mode: str = "cool", indoor: float = 72.0, outdoor: float = 65.0) -> AutomationEngine:
    """Same mild-day set-up as ``_engine()`` but with NO fan configured (fan_mode defaults to disabled)."""
    engine = _make_engine(indoor=indoor, mode=mode)
    engine._last_outdoor_temp = outdoor
    engine.inputs.hourly_forecast = []
    engine._current_classification = _classification("mild")
    engine._sensor_check_callback = lambda: True
    engine._sensor_debounce_pending_callback = lambda: False
    return engine


def _record(engine: AutomationEngine) -> list[tuple[str, dict]]:
    events: list[tuple[str, dict]] = []
    engine._emit_event_callback = lambda name, data: events.append((name, data))
    return events


def _tick(engine: AutomationEngine, at: datetime = _DAY) -> None:
    with (
        patch(f"{_AUTOMATION}.dt_util.now", return_value=at),
        patch(f"{_AUTOMATION}.dt_util.parse_datetime", side_effect=datetime.fromisoformat),
    ):
        _run(engine.natural_vent.check_natural_vent_conditions())


def _re_check(engine: AutomationEngine) -> None:
    with (
        patch(f"{_AUTOMATION}.dt_util.now", return_value=_DAY),
        patch(f"{_AUTOMATION}.dt_util.parse_datetime", side_effect=datetime.fromisoformat),
    ):
        _run(engine._re_pause_for_open_sensor())


def _fan_result(engine: AutomationEngine, result: FanCommandResult) -> None:
    """Make the fan command come back as ``result`` (the refusal happens at run time)."""

    async def _fake(**_kwargs):
        return result

    engine.fan_owner.activate = _fake


def _nv_results(events) -> list[str]:
    return [d.get("result") for n, d in events if n == "sensor_opened"]


# ---------------------------------------------------------------------------
# D1 -- no working fan: the window pauses HVAC instead
# ---------------------------------------------------------------------------


class TestNoWorkingFanPausesInstead:
    @pytest.mark.parametrize("mode", ["heat", "cool"])
    def test_disabled_fan_window_open_pauses_hvac(self, mode):
        engine = _no_fan_engine(mode=mode)
        events = _record(engine)
        _open(engine)
        assert engine._test_state.state == "off", "rule 3: HVAC stays off while the window is open"
        assert engine._paused_by_door is True
        assert engine._pre_pause_mode == mode
        assert engine.natural_vent.active is False
        assert "natural_ventilation" not in _nv_results(events)

    @pytest.mark.parametrize("mode", ["heat", "cool"])
    def test_disabled_fan_pause_is_restored_on_close(self, mode):
        engine = _no_fan_engine(mode=mode)
        _open(engine)
        _close(engine)
        assert engine._paused_by_door is False
        assert engine._test_state.state == mode

    @pytest.mark.parametrize("fan_mode", [FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH])
    def test_with_a_fan_the_same_window_still_starts_nat_vent(self, fan_mode):
        """Mirror / control: only the missing fan changed the answer."""
        engine = _engine(mode="cool")
        engine.config[CONF_FAN_MODE] = fan_mode
        engine.config["fan_entity"] = "fan.whf"
        _open(engine)
        assert engine.natural_vent.active is True
        assert engine._paused_by_door is False

    @pytest.mark.parametrize("mode", ["heat", "cool"])
    def test_suppressed_fan_command_pauses_instead(self, mode):
        """A configured fan that refuses the command (read-back gave up, #835, #893) is no working fan."""
        engine = _engine(mode=mode)
        _fan_result(engine, FanCommandResult.SUPPRESSED)
        events = _record(engine)
        _open(engine)
        assert engine.natural_vent.active is False
        assert engine._paused_by_door is True
        assert engine._test_state.state == "off"
        assert engine._pre_pause_mode == mode
        assert "natural_ventilation" not in _nv_results(events)

    def test_suppressed_fan_command_keeps_pause_at_paused_reactivation(self):
        """Reactivation site (paused-by-door): a refused command must not clear the pause."""
        engine = _paused_engine()
        _fan_result(engine, FanCommandResult.SUPPRESSED)
        events = _record(engine)
        _tick(engine)
        assert engine._paused_by_door is True
        assert engine.natural_vent.active is False
        assert "nat_vent_reactivated_while_paused" not in [n for n, _ in events]

    def test_suppressed_fan_command_idle_open_reports_nothing(self):
        """Idle-open site: no session and no 'natural_ventilation' report for a fan that never started."""
        engine = _engine(mode="off")
        _fan_result(engine, FanCommandResult.SUPPRESSED)
        events = _record(engine)
        _tick(engine)
        assert engine.natural_vent.active is False
        assert "natural_ventilation" not in _nv_results(events)

    def test_disabled_fan_idle_open_starts_nothing(self):
        engine = _no_fan_engine(mode="off")
        events = _record(engine)
        _tick(engine)
        assert engine.natural_vent.active is False
        assert "natural_ventilation" not in _nv_results(events)

    def test_disabled_fan_paused_reactivation_keeps_the_pause(self):
        engine = _paused_engine()
        engine.config.pop(CONF_FAN_MODE)
        _tick(engine)
        assert engine.natural_vent.active is False
        assert engine._paused_by_door is True

    def test_disabled_fan_grace_expiry_recheck_repauses(self):
        engine = _no_fan_engine(mode="cool")
        _re_check(engine)
        assert engine.natural_vent.active is False
        assert engine._paused_by_door is True
        assert engine._test_state.state == "off"


# ---------------------------------------------------------------------------
# A second window opening while a session is already live must not tear it down
# ---------------------------------------------------------------------------


def _live_session_engine(mode: str = "cool") -> AutomationEngine:
    """WHF install, first window opened and nat-vent running with the fan on."""
    engine = _engine(mode=mode)
    _open(engine)
    assert engine.natural_vent.active is True
    assert engine.fan_owner.active is True
    return engine


def _fan_cycled_off(engine: AutomationEngine) -> None:
    """Cycling turned the fan off mid-session; the session (and its HVAC suppression) stays live."""
    engine.fan_owner.active = False


def _assert_second_window_keeps_the_session(engine: AutomationEngine, mode: str) -> None:
    """While the second window is open: session intact, rule 2 (no WHF + HVAC together), rule 3 (HVAC off)."""
    assert engine.natural_vent.active is True, "a second window must not end a live session"
    assert engine._test_state.state == "off", "rule 3: HVAC stays off while a window is open"
    assert not (engine.fan_owner.active and engine._test_state.state != "off"), "rule 2: WHF and HVAC never together"
    assert engine.fan_owner.pre_fan_hvac_mode == mode, (
        "the WHF suppression record must survive for the close to release"
    )
    assert engine.fan_owner.owns_hvac() is True


def _assert_closing_restores_hvac(engine: AutomationEngine, mode: str) -> None:
    _close(engine)
    assert engine._test_state.state == mode, "HVAC must not be left stuck off after every window closed"
    assert engine.fan_owner.owns_hvac() is False, "no stale WHF suppression after every window closed"
    assert engine.fan_owner.pre_fan_hvac_mode is None
    assert engine.natural_vent.active is False
    assert engine._paused_by_door is False


class TestSecondWindowKeepsALiveSession:
    @pytest.mark.parametrize("mode", ["heat", "cool"])
    def test_second_window_with_a_working_fan_control(self, mode):
        engine = _live_session_engine(mode)
        _open(engine)
        assert engine.fan_owner.active is True
        assert engine.natural_vent.active is True
        assert engine._test_state.state == "off"
        assert engine.fan_owner.owns_hvac() is True
        _assert_closing_restores_hvac(engine, mode)

    @pytest.mark.parametrize("mode", ["heat", "cool"])
    def test_second_window_after_the_readback_gave_up(self, mode):
        """The reviewer's scenario: cycling turned the fan off, the read-back gave up (#1050)."""
        engine = _live_session_engine(mode)
        _fan_cycled_off(engine)
        engine.fan_owner._fan_readback_gave_up = True
        _open(engine)
        assert engine.fan_owner.active is False
        _assert_second_window_keeps_the_session(engine, mode)
        _assert_closing_restores_hvac(engine, mode)

    @pytest.mark.parametrize(
        "result",
        [
            FanCommandResult.SUPPRESSED,
            FanCommandResult.RATE_LIMITED_NEW,
            FanCommandResult.RATE_LIMITED_DUP,
            FanCommandResult.OVERRIDDEN,
        ],
    )
    @pytest.mark.parametrize("mode", ["heat", "cool"])
    def test_second_window_with_a_fan_command_that_did_not_apply(self, mode, result):
        engine = _live_session_engine(mode)
        _fan_cycled_off(engine)
        _fan_result(engine, result)
        _open(engine)
        _assert_second_window_keeps_the_session(engine, mode)
        _assert_closing_restores_hvac(engine, mode)

    def test_first_window_without_a_live_session_still_pauses_instead(self):
        """Symmetric control: with NO live session the same refusal is still 'no working fan -> pause'."""
        engine = _engine(mode="cool")
        _fan_result(engine, FanCommandResult.SUPPRESSED)
        _open(engine)
        assert engine.natural_vent.active is False
        assert engine._paused_by_door is True
        assert engine._test_state.state == "off"
        _close(engine)
        assert engine._test_state.state == "cool"
        assert engine.fan_owner.owns_hvac() is False


class TestFanClaimOnlyWhenTheFanRan:
    def test_executed_reports_the_fan_transition(self):
        engine = _engine(mode="cool")
        events = _record(engine)
        _open(engine)
        payload = next(d for n, d in events if n == "sensor_opened" and d.get("result") == "natural_ventilation")
        assert payload["fan_mode_change"]

    def test_already_on_does_not_claim_a_transition(self):
        engine = _engine(mode="cool")
        _fan_result(engine, FanCommandResult.ALREADY_IN_STATE)
        events = _record(engine)
        _open(engine)
        payload = next(d for n, d in events if n == "sensor_opened" and d.get("result") == "natural_ventilation")
        assert "fan_mode_change" not in payload


# ---------------------------------------------------------------------------
# D2 -- the guards hold on every start site and are re-evaluated every tick
# ---------------------------------------------------------------------------


def _fan_started(engine) -> bool:
    return engine.natural_vent.active is True


class TestGuardsHoldOnEveryStartSite:
    @pytest.mark.parametrize("guard", [_forecast_peak_ahead, _floor_imminent], ids=["forecast", "floor"])
    @pytest.mark.parametrize("mode", ["heat", "cool"])
    def test_window_open_handler(self, guard, mode):
        engine = _engine(mode=mode)
        guard(engine)
        _open(engine)
        assert not _fan_started(engine)
        assert engine._paused_by_door is True

    @pytest.mark.parametrize("guard", [_forecast_peak_ahead, _floor_imminent], ids=["forecast", "floor"])
    def test_paused_reactivation_site_waits_then_starts_when_the_guard_clears(self, guard):
        engine = _paused_engine()
        guard(engine)
        events = _record(engine)
        _tick(engine)
        assert not _fan_started(engine), "guard vetoes the paused-by-door reactivation"
        assert engine._paused_by_door is True
        assert "nat_vent_reactivated_while_paused" not in [n for n, _ in events]
        # re-evaluated every tick: the forecast peak ages out / the estimate moves -> next tick starts
        engine.inputs.hourly_forecast = []
        engine.inputs.thermal = {}
        _tick(engine)
        assert _fan_started(engine)
        assert engine._paused_by_door is False

    @pytest.mark.parametrize("guard", [_forecast_peak_ahead, _floor_imminent], ids=["forecast", "floor"])
    def test_idle_open_site_waits_then_starts_when_the_guard_clears(self, guard):
        engine = _engine(mode="off")
        guard(engine)
        _tick(engine)
        assert not _fan_started(engine)
        engine.inputs.hourly_forecast = []
        engine.inputs.thermal = {}
        _tick(engine)
        assert _fan_started(engine)

    @pytest.mark.parametrize("guard", [_forecast_peak_ahead, _floor_imminent], ids=["forecast", "floor"])
    def test_grace_expiry_recheck_repauses_instead_of_starting(self, guard):
        engine = _paused_engine()
        guard(engine)
        _re_check(engine)
        assert not _fan_started(engine)
        assert engine._paused_by_door is True
        assert engine._test_state.state == "off"

    @pytest.mark.parametrize(
        ("guard", "reason"),
        [(_forecast_peak_ahead, FORECAST_PEAK_ABOVE_THRESHOLD), (_floor_imminent, FLOOR_IMMINENT)],
        ids=["forecast", "floor"],
    )
    def test_grace_expiry_recheck_logs_the_veto(self, guard, reason, caplog):
        """The grace-expiry site used to drop the veto silently (the other start sites log it)."""
        engine = _engine(mode="cool")
        guard(engine)
        with caplog.at_level("DEBUG", logger="custom_components.climate_advisor.natural_ventilation"):
            _re_check(engine)
        assert any("not engaged" in r.getMessage() and reason in r.getMessage() for r in caplog.records)

    def test_grace_expiry_recheck_starts_when_no_guard_applies(self):
        """Control for the previous test: same engine, no guard -> nat-vent takes the window."""
        engine = _paused_engine()
        _re_check(engine)
        assert _fan_started(engine)
        assert engine._paused_by_door is False


class TestGuardsAreOnlyOnStarts:
    def test_running_session_is_not_ended_by_a_forecast_peak(self):
        """The guards are start rules, not exit rules: a session already running keeps running."""
        engine = _engine(mode="off")
        _tick(engine)
        assert _fan_started(engine)
        _forecast_peak_ahead(engine)
        _tick(engine, _DAY + timedelta(minutes=1))
        assert _fan_started(engine)

    def test_startup_adoption_inputs_carry_no_guards(self):
        """Startup adoption (``reconcile_fan_on_startup``) builds its FSM inputs without start guards."""
        engine = _engine(mode="off")
        _forecast_peak_ahead(engine)
        with patch(f"{_AUTOMATION}.dt_util.parse_datetime", side_effect=datetime.fromisoformat):
            default = engine.natural_vent.build_nat_vent_fsm_inputs(now=_DAY, indoor=72.0, outdoor=65.0)
            guarded = engine.natural_vent.build_nat_vent_fsm_inputs(
                now=_DAY, indoor=72.0, outdoor=65.0, start_guards=True
            )
        assert default.start_veto is None
        assert guarded.start_veto is not None
        assert guarded.start_veto.forecast_peak_2h == 95.0

    def test_startup_adoption_keeps_a_running_fan_despite_a_forecast_peak(self):
        """The real ``reconcile_fan_on_startup`` adopts a running fan even when a start guard would veto a start.

        A start guard decides whether to START nat-vent; it must not turn off a fan that is already running
        when HA restarts (owner decision D2 excludes startup adoption).
        """
        engine = _engine(mode="off")
        _forecast_peak_ahead(engine)
        with (
            patch(f"{_AUTOMATION}.dt_util.now", return_value=_DAY),
            patch(f"{_AUTOMATION}.dt_util.parse_datetime", side_effect=datetime.fromisoformat),
        ):
            _run(
                engine.fan_owner.reconcile(indoor=72.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=True)
            )
        assert engine.natural_vent.active is True


# ---------------------------------------------------------------------------
# pure pieces
# ---------------------------------------------------------------------------


def _veto_inputs(**kw) -> NatVentStartVetoInputs:
    base = {
        "outdoor": 65.0,
        "indoor": 72.0,
        "comfort_heat": 68.0,
        "comfort_cool": 74.0,
        "nat_vent_delta": 3.0,
        "forecast_peak_2h": None,
    }
    base.update(kw)
    return NatVentStartVetoInputs(**base)


class TestPureVeto:
    def test_forecast_peak_above_threshold(self):
        v = decide_nat_vent_start_veto(_veto_inputs(forecast_peak_2h=78.0))
        assert v is not None and v.reason == FORECAST_PEAK_ABOVE_THRESHOLD and v.threshold == 77.0

    def test_forecast_peak_at_threshold_is_not_a_veto(self):
        assert decide_nat_vent_start_veto(_veto_inputs(forecast_peak_2h=77.0)) is None

    def test_floor_imminent_reads_the_fan_rate_at_any_confidence(self):
        """Issue #1872 (deliberate update; this pinned the old gap): the floor guard used to run only on a
        medium/high-confidence ``k_passive``, so the 2026-12-10 'low' fit silenced it. It now reads the resolved
        venting rate (no confidence input at all), when there is no cooling need and a full forecast exists:
        68/74 day band, indoor 70.4 above the 70 cycle-off point, 0.3/h fan rate -> the 68 hard exit in 0.42 h."""
        band = nat_vent_band(
            comfort_heat_raw=68.0, comfort_cool=74.0, sleep_heat=66.0, in_sleep_window=False, hysteresis=1
        )
        v = decide_nat_vent_start_veto(
            _veto_inputs(
                indoor=70.4,
                outdoor=50.0,
                comfort_heat=70.0,
                heat_side_guards=True,
                band=band,
                forecast_high_24h=73.0,
                forecast_24h_full=True,
                vent_rate_per_h=0.3,
                vent_rate_source="k_vent_fan",
            )
        )
        assert v is not None and v.reason == FLOOR_IMMINENT and v.floor == 68.0

    def test_forecast_guard_wins_when_both_hold(self):
        v = decide_nat_vent_start_veto(
            _veto_inputs(forecast_peak_2h=90.0, outdoor=40.0, indoor=69.0, comfort_heat=70.0, heat_side_guards=True)
        )
        assert v.reason == FORECAST_PEAK_ABOVE_THRESHOLD


def _fsm_inputs(**kw) -> NatVentFsmInputs:
    base = {
        "indoor": 72.0,
        "outdoor": 65.0,
        "comfort_heat_raw": 68.0,
        "sleep_heat": 66.0,
        "in_sleep_window": False,
        "comfort_cool": 74.0,
        "nat_vent_delta": 3.0,
        "hysteresis": 0.0,
        "fan_mode": FAN_MODE_WHOLE_HOUSE,
        "aggressive_savings": False,
        "occupancy_mode": "home",
        "outdoor_today_peak": None,
        "outdoor_sample_count": 0,
        "peak_decline_margin": 3.0,
        "paused_by_door": False,
        "outdoor_exit_time": None,
        "lockout_seconds": 300.0,
        "now": _DAY,
    }
    base.update(kw)
    return NatVentFsmInputs(**base)


def _start(**kw):
    return transition(NatVentLifecycleState.INACTIVE, NatVentFsmEvent(NatVentFsmEventKind.TICK, _fsm_inputs(**kw)))


class TestFsmStartDecision:
    def test_start_with_a_fan(self):
        t = _start()
        assert t.to_state == NatVentLifecycleState.ACTIVE_FULL_GATE and t.veto is None

    def test_no_fan_is_a_veto_not_a_failed_gate(self):
        t = _start(fan_mode="disabled")
        assert t.to_state == NatVentLifecycleState.INACTIVE
        assert t.veto is not None and t.veto.reason == NO_WORKING_FAN
        assert t.vetoed_state == NatVentLifecycleState.ACTIVE_FULL_GATE

    def test_conditions_not_met_is_not_a_veto(self):
        t = _start(outdoor=90.0)
        assert t.to_state == NatVentLifecycleState.INACTIVE and t.veto is None

    def test_guards_only_when_the_caller_supplies_them(self):
        guard = _veto_inputs(forecast_peak_2h=95.0)
        assert _start().veto is None
        assert _start(start_veto=guard).veto.reason == FORECAST_PEAK_ABOVE_THRESHOLD
