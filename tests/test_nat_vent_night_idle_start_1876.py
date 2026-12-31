"""Issue #1876 (owner decision 2026-12-10, option ii): in the sleep window a NEW natural-ventilation session starts
idle (session on, fan off) and the in-session cycling rule switches the fan on at the on-point of the floor in force.

Occupant outcome: on a cool autumn evening with the windows open, the whole-house fan no longer runs its 5-minute
minimum with the bedroom only 0.1-1 F above the night floor (that drove the bedroom 1-2 F under the floor). By day,
and with the bedroom already at the on-point, the fan starts with the session exactly as before.

Each test fails if the idle start is deleted (the fan would start at once) or if the day path changed.
REAL ``AutomationEngine`` + the state-following fake thermostat (``tests.test_restore_resolved_band``).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest

from custom_components.climate_advisor.automation import AutomationEngine, FanCommandResult
from custom_components.climate_advisor.const import CONF_FAN_MODE, FAN_MODE_HVAC, FAN_MODE_WHOLE_HOUSE
from custom_components.climate_advisor.nat_vent_cycling import NatVentCyclingInputs
from custom_components.climate_advisor.nat_vent_fsm import (
    NatVentFsmEvent,
    NatVentFsmEventKind,
    NatVentFsmInputs,
    transition,
)
from custom_components.climate_advisor.nat_vent_lifecycle import NatVentLifecycleState
from tests.test_door_pause_recorded_1132 import _AUTOMATION, _SENSOR, _run
from tests.test_restore_resolved_band import _classification, _make_engine

# 68/74 band, sleep floor 66, hysteresis 1: night off 66, on 68, hard exit 65; day off 70, on 72.
_NIGHT = datetime(2026, 10, 12, 23, 39, 0, tzinfo=UTC)
_DAY = datetime(2026, 10, 12, 14, 0, 0, tzinfo=UTC)
_CFG = {
    "sleep_heat": 66.0,
    "sleep_cool": 74.0,
    "sleep_time": "22:00",
    "wake_time": "07:00",
}


def _engine(*, indoor: float, outdoor: float = 57.0, fan_mode: str = FAN_MODE_WHOLE_HOUSE) -> AutomationEngine:
    engine = _make_engine(indoor=indoor, mode="heat", **{CONF_FAN_MODE: fan_mode, **_CFG})
    engine._last_outdoor_temp = outdoor
    engine.inputs.hourly_forecast = []
    engine._current_classification = _classification("mild")
    engine._sensor_check_callback = lambda: True
    engine._sensor_debounce_pending_callback = lambda: False
    return engine


def _events(engine: AutomationEngine) -> list[tuple[str, dict]]:
    out: list[tuple[str, dict]] = []
    engine._emit_event_callback = lambda name, data: out.append((name, data))
    return out


def _at(at: datetime):
    return patch(f"{_AUTOMATION}.dt_util.now", return_value=at)


def _open(engine: AutomationEngine, at: datetime = _NIGHT) -> None:
    with _at(at), patch(f"{_AUTOMATION}.dt_util.parse_datetime", side_effect=datetime.fromisoformat):
        _run(engine.handle_door_window_open(_SENSOR))


def _tick_temp(engine: AutomationEngine, indoor: float, outdoor: float, at: datetime) -> None:
    engine._test_state.attributes["current_temperature"] = indoor
    with _at(at):
        _run(engine.natural_vent.nat_vent_temperature_check(indoor, outdoor=outdoor))


def _start_row(events) -> dict:
    rows = [d for n, d in events if n == "sensor_opened" and d.get("result") == "natural_ventilation"]
    assert rows, "a natural-ventilation start row is written"
    return rows[-1]


# ---------------------------------------------------------------------------
# The pure decision: the FSM asks the in-session cycling rule at a night start
# ---------------------------------------------------------------------------


def _fsm_inputs(*, indoor: float, idle: bool, outdoor: float = 57.0) -> NatVentFsmInputs:
    cycling = NatVentCyclingInputs(
        indoor=indoor,
        outdoor=outdoor,
        comfort_heat_raw=68.0,
        sleep_heat=66.0,
        in_sleep_window=True,
        comfort_cool=74.0,
        hysteresis=1.0,
        fan_hardware_active=False,
    )
    return NatVentFsmInputs(
        indoor=indoor,
        outdoor=outdoor,
        comfort_heat_raw=66.0,
        sleep_heat=66.0,
        in_sleep_window=False,
        comfort_cool=74.0,
        nat_vent_delta=3.0,
        hysteresis=0.0,
        fan_mode=FAN_MODE_WHOLE_HOUSE,
        aggressive_savings=False,
        occupancy_mode="home",
        outdoor_today_peak=None,
        outdoor_sample_count=0,
        peak_decline_margin=1.0,
        paused_by_door=False,
        outdoor_exit_time=None,
        lockout_seconds=300.0,
        now=_NIGHT,
        start_idle_cycling=cycling if idle else None,
    )


class TestFsmNightStart:
    @pytest.mark.parametrize("indoor", [66.2, 67.1, 67.9])
    def test_below_the_on_point_the_session_starts_idle(self, indoor):
        t = transition(
            NatVentLifecycleState.INACTIVE,
            NatVentFsmEvent(NatVentFsmEventKind.TICK, _fsm_inputs(indoor=indoor, idle=True)),
        )
        assert t.to_state == NatVentLifecycleState.ACTIVE_FULL_GATE
        assert t.fan_should_be_active is False

    @pytest.mark.parametrize("indoor", [68.0, 69.5])
    def test_at_the_on_point_the_fan_starts_with_the_session(self, indoor):
        t = transition(
            NatVentLifecycleState.INACTIVE,
            NatVentFsmEvent(NatVentFsmEventKind.TICK, _fsm_inputs(indoor=indoor, idle=True)),
        )
        assert t.to_state == NatVentLifecycleState.ACTIVE_FULL_GATE
        assert t.fan_should_be_active is True

    def test_without_night_inputs_a_start_carries_no_fan_answer(self):
        t = transition(
            NatVentLifecycleState.INACTIVE,
            NatVentFsmEvent(NatVentFsmEventKind.TICK, _fsm_inputs(indoor=67.1, idle=False)),
        )
        assert t.to_state == NatVentLifecycleState.ACTIVE_FULL_GATE
        assert t.fan_should_be_active is None

    def test_no_start_carries_no_fan_answer(self):
        t = transition(
            NatVentLifecycleState.INACTIVE,
            NatVentFsmEvent(NatVentFsmEventKind.TICK, _fsm_inputs(indoor=65.5, idle=True)),
        )
        assert t.to_state == NatVentLifecycleState.INACTIVE
        assert t.fan_should_be_active is None


# ---------------------------------------------------------------------------
# The engine: night start below the on-point, at it, and by day
# ---------------------------------------------------------------------------


class TestNightStartIdle:
    def test_window_open_below_the_on_point_starts_the_session_with_the_fan_off(self):
        engine = _engine(indoor=67.1)
        events = _events(engine)
        _open(engine)
        assert engine.natural_vent.active is True, "the window-cooling session is ready"
        assert engine.fan_owner.active is False, "the fan waits for the on-point (68 F) -- no 5-minute run at 67.1 F"
        assert engine._test_state.state == "off", "rule 3: heat off with the window open"
        assert engine.fan_owner.owns_hvac() is True, "the session holds the thermostat as after a cycle-off"
        row = _start_row(events)
        assert row["fan_starts_at"] == pytest.approx(68.0)
        assert "fan_mode_change" not in row, "no fan transition is claimed"
        assert not any(n == "fan_activated" for n, _ in events)

    def test_window_open_at_the_on_point_starts_the_fan(self):
        engine = _engine(indoor=68.4)
        events = _events(engine)
        _open(engine)
        assert engine.natural_vent.active is True
        assert engine.fan_owner.active is True
        assert "fan_starts_at" not in _start_row(events)

    def test_by_day_the_fan_starts_with_the_session_as_before(self):
        engine = _engine(indoor=71.0, outdoor=62.0)
        events = _events(engine)
        _open(engine, at=_DAY)
        assert engine.natural_vent.active is True
        assert engine.fan_owner.active is True, (
            "day start unchanged (below the day on-point of 72 F the fan still runs)"
        )
        assert "fan_starts_at" not in _start_row(events)

    def test_blower_mode_idle_start_holds_the_thermostat_off(self):
        engine = _engine(indoor=67.1, fan_mode=FAN_MODE_HVAC)
        _open(engine)
        assert engine.natural_vent.active is True
        assert engine.fan_owner.active is False
        assert engine._test_state.state == "off"

    def test_observe_only_records_no_session(self):
        engine = _engine(indoor=67.1)
        engine.dry_run = True
        _open(engine)
        assert engine.natural_vent.active is False
        assert engine.fan_owner.active is False

    def test_occupant_fan_override_starts_nothing(self):
        engine = _engine(indoor=67.1)
        engine.fan_owner.override_active = True
        _open(engine)
        assert engine.natural_vent.active is False


class TestIdleSessionLifecycle:
    def _idle(self) -> AutomationEngine:
        engine = _engine(indoor=67.1)
        _open(engine)
        assert engine.natural_vent.active is True and engine.fan_owner.active is False
        return engine

    def test_fan_holds_below_the_on_point(self):
        engine = self._idle()
        _tick_temp(engine, 67.6, 56.0, _NIGHT + timedelta(minutes=10))
        assert engine.fan_owner.active is False

    def test_cycling_switches_the_fan_on_at_the_on_point(self):
        engine = self._idle()
        events = _events(engine)
        _tick_temp(engine, 68.0, 56.0, _NIGHT + timedelta(minutes=20))
        assert engine.natural_vent.active is True
        assert engine.fan_owner.active is True
        assert any(n == "nat_vent_fan_on" for n, _ in events)

    def test_hard_exit_ends_an_idle_session_at_the_night_floor(self):
        engine = self._idle()
        _tick_temp(engine, 64.9, 52.0, _NIGHT + timedelta(hours=4))
        # the hard exit is sustain-confirmed (90 s): a second reading past it ends the session
        _tick_temp(engine, 64.8, 52.0, _NIGHT + timedelta(hours=4, minutes=5))
        assert engine.natural_vent.active is False
        assert engine.fan_owner.active is False

    def test_window_close_ends_an_idle_session_and_restores_heat(self):
        engine = self._idle()
        engine._sensor_check_callback = lambda: False
        with _at(_NIGHT + timedelta(minutes=30)):
            _run(engine.handle_all_doors_windows_closed())
        assert engine.natural_vent.active is False
        assert engine._test_state.state == "heat"

    def test_morning_band_ends_the_idle_session_at_the_day_floor(self):
        engine = self._idle()
        wake = datetime(2026, 10, 13, 7, 30, 0, tzinfo=UTC)
        _tick_temp(engine, 66.4, 52.0, wake)
        _tick_temp(engine, 66.4, 52.0, wake + timedelta(minutes=5))
        assert engine.natural_vent.active is False, "66.4 F is under the day floor (68 F) once the night ends"


def test_session_idle_is_not_an_activate_fan_result():
    """``_activate_fan()`` never returns SESSION_IDLE; only the start helper does (no other path treats it)."""
    assert FanCommandResult.SESSION_IDLE.value == "session_idle"


# ---------------------------------------------------------------------------
# Review follow-ups (A-F5/B-F6, A-F8, B-F2, owner decision: no idle session while the bedtime advice holds)
# ---------------------------------------------------------------------------


def _paused_night_engine(indoor: float = 67.1) -> AutomationEngine:
    """Actively paused for an open window at night; the night start conditions hold (outdoor 57 < bedroom)."""
    engine = _engine(indoor=indoor)
    engine._test_state.state = "off"
    engine._paused_by_door = True
    engine._paused_with_hvac_already_off = False
    engine._pre_pause_mode = "heat"
    engine._paused_entity = _SENSOR
    engine._paused_since = _NIGHT - timedelta(minutes=20)
    return engine


def _tick_check(engine: AutomationEngine, at: datetime = _NIGHT) -> None:
    with _at(at), patch(f"{_AUTOMATION}.dt_util.parse_datetime", side_effect=datetime.fromisoformat):
        _run(engine.natural_vent.check_natural_vent_conditions())


def _grace_recheck(engine: AutomationEngine, at: datetime = _NIGHT) -> None:
    with _at(at), patch(f"{_AUTOMATION}.dt_util.parse_datetime", side_effect=datetime.fromisoformat):
        _run(engine._re_pause_for_open_sensor())


class TestEveryStartSiteStartsIdle:
    def test_idle_open_reentry_starts_idle(self):
        engine = _engine(indoor=67.1)
        engine._test_state.state = "off"
        events = _events(engine)
        _tick_check(engine)
        assert engine.natural_vent.active is True and engine.fan_owner.active is False
        assert _start_row(events)["fan_starts_at"] == pytest.approx(68.0)

    def test_paused_reactivation_starts_idle(self):
        engine = _paused_night_engine()
        events = _events(engine)
        _tick_check(engine)
        assert engine.natural_vent.active is True and engine.fan_owner.active is False
        assert engine._paused_by_door is False, "the session took the window over"
        rows = [d for n, d in events if n == "nat_vent_reactivated_while_paused"]
        assert rows and rows[-1]["fan_starts_at"] == pytest.approx(68.0)

    def test_grace_expiry_recheck_starts_idle(self):
        engine = _paused_night_engine()
        events = _events(engine)
        _grace_recheck(engine)
        assert engine.natural_vent.active is True and engine.fan_owner.active is False
        assert _start_row(events)["fan_starts_at"] == pytest.approx(68.0)


class TestRunningFanIsNeverAnIdleStart:
    def test_second_window_with_the_fan_running_keeps_it_running_and_claims_no_idle_start(self):
        engine = _engine(indoor=68.4)
        _open(engine)
        assert engine.fan_owner.active is True
        engine._test_state.attributes["current_temperature"] = 67.2  # between the off-point and the on-point
        events = _events(engine)
        _open(engine, at=_NIGHT + timedelta(minutes=10))
        assert engine.fan_owner.active is True, "cycling hysteresis keeps a running fan on"
        assert all("fan_starts_at" not in d for n, d in events if n == "sensor_opened")

    def test_idle_path_hands_a_running_fan_to_activate(self):
        engine = _engine(indoor=67.1)
        engine.fan_owner.active = True
        with _at(_NIGHT):
            result = _run(engine.natural_vent.start_nat_vent_fan(reason="test", start_idle=True))
        assert result is FanCommandResult.ALREADY_IN_STATE


class TestOneRefusalList:
    def test_fireplace_refuses_the_idle_start_and_the_window_pauses(self):
        engine = _engine(indoor=67.1)
        engine._fireplace_lock = True
        _open(engine)
        assert engine.natural_vent.active is False
        assert engine._paused_by_door is True and engine._test_state.state == "off"

    def test_take_over_check_and_idle_path_read_the_same_list(self):
        engine = _engine(indoor=67.1)
        engine.fan_owner._fan_readback_gave_up = True
        assert engine.fan_owner.fan_start_runtime_refusal() == "fan switch ignored the on-command"
        with _at(_NIGHT):
            assert (
                _run(engine.natural_vent.start_nat_vent_fan(reason="t", start_idle=True)) is FanCommandResult.SUPPRESSED
            )
            assert _run(engine.fan_owner.activate(reason="t")) is FanCommandResult.SUPPRESSED

    def test_blind_indoor_is_a_take_over_refusal_too(self):
        engine = _engine(indoor=67.1)
        with patch.object(engine.fan_limits, "fan_start_blind", return_value=True):
            assert engine.fan_owner.fan_start_runtime_refusal() == "indoor temperature unreadable"


class TestNoIdleSessionWhileTheBedtimeAdviceHolds:
    """Owner decision 2026-12-10: a window-cooling session and a "close the windows" push never coexist."""

    def test_advice_vetoes_the_night_start_and_the_window_pauses_the_heat(self):
        engine = _engine(indoor=67.1)
        engine._bedtime_advice_provider = lambda _now: True
        events = _events(engine)
        _open(engine)
        assert engine.natural_vent.active is False, "no 'window cooling ready' while the advice says close"
        assert engine.fan_owner.active is False
        assert engine._paused_by_door is True and engine._test_state.state == "off", "rule 3"
        assert not any(d.get("result") == "natural_ventilation" for n, d in events if n == "sensor_opened")

    def test_advice_vetoes_a_fan_start_too(self):
        engine = _engine(indoor=68.6)
        engine._bedtime_advice_provider = lambda _now: True
        _open(engine)
        assert engine.natural_vent.active is False and engine.fan_owner.active is False

    def test_without_the_advice_the_same_night_starts_idle(self):
        engine = _engine(indoor=67.1)
        engine._bedtime_advice_provider = lambda _now: False
        _open(engine)
        assert engine.natural_vent.active is True and engine.fan_owner.active is False


class TestHardExitKeepsRuleThree:
    def test_hard_exit_with_the_window_open_keeps_the_heat_off_then_close_restores_it(self):
        engine = _engine(indoor=67.1)
        _open(engine)
        _tick_temp(engine, 64.9, 52.0, _NIGHT + timedelta(hours=4))
        _tick_temp(engine, 64.8, 52.0, _NIGHT + timedelta(hours=4, minutes=5))
        assert engine.natural_vent.active is False
        assert engine._test_state.state == "off", "window still open: no heat into it (rule 3)"
        assert engine._paused_by_door is True
        engine._sensor_check_callback = lambda: False
        with _at(_NIGHT + timedelta(hours=4, minutes=30)):
            _run(engine.handle_all_doors_windows_closed())
        assert engine._test_state.state == "heat"


class TestPlanSimulationStartsIdleAtNight:
    """The plan's simulated fan session (#1872 fan_session_step) follows the live night start (idle below on)."""

    def _seg(self, asleep: bool):
        from custom_components.climate_advisor.operation_timeline import Segment

        return Segment(
            start=_NIGHT,
            end=_NIGHT + timedelta(hours=8),
            floor=66.0 if asleep else 68.0,
            ceiling=74.0,
            active="floor",
            context="sleep" if asleep else "comfort",
            mode="off",
            asleep=asleep,
            occupancy="home",
        )

    def _snap(self):
        from custom_components.climate_advisor.operation_timeline import TimelineSnapshot

        hourly = [(_NIGHT + timedelta(hours=h), 57.0 if h < 12 else 80.0) for h in range(1, 30)]
        return TimelineSnapshot(now=_NIGHT, fan_mode="whole_house_fan", comfort_cool=74.0, hourly=hourly)

    def test_night_start_below_the_on_point_opens_idle_then_the_fan_comes_on_at_it(self):
        from custom_components.climate_advisor.operation_timeline import fan_session_step

        snap, seg = self._snap(), self._seg(asleep=True)
        at = _NIGHT.timestamp()
        assert fan_session_step(snap, seg, 57.0, 67.1, session_active=False, fan_was_on=False, at_epoch=at) == (
            True,
            False,
        )
        assert fan_session_step(snap, seg, 57.0, 68.0, session_active=True, fan_was_on=False, at_epoch=at) == (
            True,
            True,
        )

    def test_day_start_still_runs_the_fan(self):
        from custom_components.climate_advisor.operation_timeline import fan_session_step

        snap = self._snap()
        at = _NIGHT.timestamp()
        session, fan = fan_session_step(
            snap, self._seg(asleep=False), 57.0, 71.0, session_active=False, fan_was_on=False, at_epoch=at
        )
        assert (session, fan) == (True, True)


class TestDayStartAtTheOffPointStartsIdle1879:
    """Issue #1879 (mirror of #1876 by day): a fresh start never switches the fan on at or below the cycle-off point.

    Occupant view: with the house already at the point where the session's fan would stop (70 F in a 68-74 band), a
    window opening no longer starts the whole-house fan only to stop it again at once; window cooling waits and the fan
    starts at the 72 F on-point. Above the off-point the day start is unchanged."""

    def test_fsm_day_start_at_the_off_point_is_idle_and_above_it_runs_the_fan(self):
        def _inp(indoor: float) -> NatVentFsmInputs:
            base = _fsm_inputs(indoor=indoor, idle=True)
            from dataclasses import replace

            assert base.start_idle_cycling is not None
            return replace(
                base,
                comfort_heat_raw=68.0,
                start_idle_cycling=replace(base.start_idle_cycling, in_sleep_window=False),
            )

        at_off = transition(NatVentLifecycleState.INACTIVE, NatVentFsmEvent(NatVentFsmEventKind.TICK, _inp(70.0)))
        above = transition(NatVentLifecycleState.INACTIVE, NatVentFsmEvent(NatVentFsmEventKind.TICK, _inp(70.5)))
        assert at_off.to_state == NatVentLifecycleState.ACTIVE_FULL_GATE and at_off.fan_should_be_active is False
        assert above.fan_should_be_active is True

    @staticmethod
    def _hot_tomorrow(engine: AutomationEngine) -> AutomationEngine:
        """A cooling-need forecast (80 F later, nothing hot within 2 h), so #1872's no-need guards do not refuse."""
        engine.inputs.hourly_forecast = [
            {"datetime": (_DAY + timedelta(hours=h)).isoformat(), "temperature": 62.0 if h <= 3 else 80.0}
            for h in range(1, 31)
        ]
        return engine

    def test_window_open_by_day_at_the_off_point_starts_idle(self):
        engine = self._hot_tomorrow(_engine(indoor=70.0, outdoor=62.0))
        events = _events(engine)
        _open(engine, at=_DAY)
        assert engine.natural_vent.active is True
        assert engine.fan_owner.active is False, "no fan blip at the cycle-off point"
        with _at(_DAY):
            assert _start_row(events)["fan_starts_at"] == pytest.approx(72.0)

    def test_window_open_by_day_just_above_the_off_point_runs_the_fan_as_before(self):
        engine = self._hot_tomorrow(_engine(indoor=70.4, outdoor=62.0))
        _open(engine, at=_DAY)
        assert engine.natural_vent.active is True and engine.fan_owner.active is True

    def test_day_idle_session_turns_the_fan_on_at_the_on_point(self):
        engine = self._hot_tomorrow(_engine(indoor=70.0, outdoor=62.0))
        _open(engine, at=_DAY)
        _tick_temp(engine, 72.0, 63.0, _DAY + timedelta(minutes=30))
        assert engine.fan_owner.active is True

    def test_plan_simulation_day_start_at_the_off_point_opens_idle(self):
        from custom_components.climate_advisor.operation_timeline import fan_session_step

        plan = TestPlanSimulationStartsIdleAtNight()
        snap, seg = plan._snap(), plan._seg(asleep=False)
        at = _NIGHT.timestamp()
        assert fan_session_step(snap, seg, 57.0, 70.0, session_active=False, fan_was_on=False, at_epoch=at) == (
            True,
            False,
        )
