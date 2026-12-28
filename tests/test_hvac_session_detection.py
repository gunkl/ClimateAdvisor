"""Tests for HVAC session detection and state contradiction event fixes.

These tests call the REAL coordinator methods (bound via types.MethodType to a
stubbed coordinator instance) to verify the actual code paths changed, not a
replicated copy.

Fix 1a: Running detection falls back to hvac_mode when hvac_action is stuck at
"fan" on both old and new states.

Fix 1b: Session mode resolves from new_state.state when hvac_action is ambiguous.

Fix 2: _async_update_data emits a state_contradiction_warning event when
hvac_mode="off" but hvac_action is an active action ("fan"/"heating"/"cooling").
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# ── HA module stubs ──────────────────────────────────────────────────────────
if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()


def _frozen_now_value():
    return datetime(2026, 4, 8, 21, 0, 0)


def _get_coordinator_class():
    mod = importlib.import_module("custom_components.climate_advisor.coordinator")
    return mod.ClimateAdvisorCoordinator


def _consume_coroutine(coro):
    coro.close()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_state(state_value: str, hvac_action: str = "") -> MagicMock:
    s = MagicMock()
    s.state = state_value
    s.attributes = {"hvac_action": hvac_action, "temperature": 70.0, "fan_mode": "auto"}
    return s


def _make_thermostat_event(old_state: MagicMock, new_state: MagicMock) -> MagicMock:
    event = MagicMock()
    event.data = {"old_state": old_state, "new_state": new_state}
    return event


def _make_thermostat_coord(*, hvac_on_since=None):
    """Coordinator stub with real _async_thermostat_changed bound."""
    ClimateAdvisorCoordinator = _get_coordinator_class()
    coord = object.__new__(ClimateAdvisorCoordinator)

    hass = MagicMock()
    # Issue #543: _chart_log.save() is now awaited via the executor — must actually
    # invoke the wrapped function so coord._chart_log.save.assert_called() below works.
    hass.async_add_executor_job = AsyncMock(side_effect=lambda fn, *a: fn(*a))
    hass.async_create_task = MagicMock(side_effect=_consume_coroutine)

    coord.hass = hass
    coord.config = {
        "climate_entity": "climate.test",
        "weather_entity": "weather.test",
        "comfort_heat": 70,
        "comfort_cool": 75,
        "fan_mode": "hvac_fan",  # Issue #1103: fan-mode handlers run only when a fan is configured
    }

    ae = MagicMock()
    ae.is_paused_by_door = False
    ae._hvac_command_pending = False
    ae._manual_override_active = False
    ae._fan_command_pending = False
    ae._fan_override_active = False
    ae._fan_active = False
    ae._natural_vent_active = False
    ae._temp_command_pending = False
    ae.handle_manual_override_during_pause = AsyncMock()
    ae.handle_manual_override = MagicMock()
    ae.handle_fan_manual_override = MagicMock()
    ae.reconcile_fan_on_startup = AsyncMock()
    coord.automation_engine = ae
    # Issue #1054: the coordinator delegates band resolution to the engine; a MagicMock engine
    # would hand back MagicMock edges, so give it a concrete flat band from the coordinator config.
    from custom_components.climate_advisor.automation import ComfortBand as _ComfortBand

    ae._resolved_comfort_band = lambda _c, _coord=coord: _ComfortBand(
        floor=_coord.config.get("comfort_heat", 70.0),
        ceiling=_coord.config.get("comfort_cool", 75.0),
        active="ceiling",
        reason="test flat band",
    )

    from custom_components.climate_advisor.classifier import DayClassification

    c = object.__new__(DayClassification)
    c.__dict__.update(
        {
            "day_type": "warm",
            "trend_direction": "stable",
            "trend_magnitude": 0,
            "today_high": 78,
            "today_low": 58,
            "tomorrow_high": 79,
            "tomorrow_low": 59,
            "hvac_mode": "off",
            "pre_condition": False,
            "pre_condition_target": None,
            "windows_recommended": False,
            "window_open_time": None,
            "window_close_time": None,
            "setback_modifier": 0.0,
            "window_opportunity_morning": False,
            "window_opportunity_evening": False,
        }
    )
    coord._current_classification = c

    from custom_components.climate_advisor.learning import DailyRecord

    coord._today_record = DailyRecord(date="2026-04-08", day_type="warm", trend_direction="stable")
    coord._async_save_state = AsyncMock()
    coord._is_recent_hvac_command = MagicMock(return_value=False)
    coord._is_recent_fan_command = MagicMock(return_value=False)
    coord._emit_event = MagicMock()
    coord._hvac_on_since = hvac_on_since
    # Issue #912: new instance attrs read via getattr() by _runtime_today_for_mode()/
    # _flush_runtime_for_mode()/_glide_hvac_session_mode() — object.__new__() skips
    # __init__, so partial-instantiation stubs must set these explicitly.
    coord._thermostat_fan_only_on_since = None
    coord._hvac_session_mode = None
    coord._pending_thermal_event = None
    coord._flush_hvac_runtime = MagicMock()
    coord._start_hvac_observation = AsyncMock()
    coord._end_hvac_active_phase = MagicMock()
    coord._abandon_observation = AsyncMock()
    coord._get_indoor_temp = MagicMock(return_value=72.0)
    coord._get_outdoor_temp = MagicMock(return_value=65.0)
    coord._last_outdoor_temp = 65.0
    coord._any_sensor_open = MagicMock(return_value=False)
    coord._cancel_all_debounce_timers = MagicMock()
    coord._chart_log = MagicMock()
    coord._startup_coalesce_active = False  # Bug 1 (Issue #321)

    coord._async_thermostat_changed = types.MethodType(ClimateAdvisorCoordinator._async_thermostat_changed, coord)
    return coord


def _make_update_data_coord(*, hvac_mode: str, hvac_action: str, ca_fan_active: bool = False):
    """Coordinator stub with real _async_update_data bound.

    Stubs everything except the state contradiction check and _emit_event.
    """
    ClimateAdvisorCoordinator = _get_coordinator_class()
    coord = object.__new__(ClimateAdvisorCoordinator)

    hass = MagicMock()
    hass.async_add_executor_job = AsyncMock(return_value=None)
    climate_state = _make_state(hvac_mode, hvac_action)
    hass.states.get = MagicMock(return_value=climate_state)
    coord.hass = hass

    coord.config = {
        "climate_entity": "climate.test",
        "weather_entity": "weather.test",
        "comfort_heat": 70,
        "comfort_cool": 75,
        "fan_mode": "hvac_fan",  # Issue #1103: fan-mode handlers run only when a fan is configured
        "setback_heat": 60,
        "setback_cool": 80,
        "wake_time": "06:30",
        "sleep_time": "22:30",
        "learning_enabled": True,
        "briefing_time": "07:00",
        "ai_enabled": False,
        "ai_model": "claude-sonnet-4-6",
    }

    from custom_components.climate_advisor.learning import DailyRecord

    coord._today_record = DailyRecord(date="2026-04-08", day_type="warm", trend_direction="stable")
    coord._hvac_on_since = None
    # Issue #912: see _make_thermostat_coord's comment above — same requirement here
    # since _async_update_data_impl() now calls get_thermostat_fan_only_runtime_today().
    coord._thermostat_fan_only_on_since = None
    coord._hvac_session_mode = None

    ae = MagicMock()
    ae._fan_active = ca_fan_active
    ae._natural_vent_active = False
    ae._fan_override_active = False
    ae._last_action_time = None
    ae._last_action_reason = ""
    ae._fan_override_time = None
    ae._get_fan_runtime_minutes = MagicMock(return_value=0.0)
    # Issue #591: state_contradiction_warning's dedup now lives on the shared
    # AutomationEngine._recent_duplicate() helper — bind the real method so these
    # tests exercise actual dedup logic, not a MagicMock stand-in. `ae` is itself a
    # MagicMock, so its getattr() auto-vivifies unknown attributes as MagicMocks
    # instead of raising — pre-seed real dicts so _recent_duplicate()'s
    # getattr(self, "_dedup_signatures", None) finds them instead of a mock.
    from custom_components.climate_advisor.automation import AutomationEngine

    ae._dedup_signatures = {}
    ae._dedup_timestamps = {}
    ae._recent_duplicate = types.MethodType(AutomationEngine._recent_duplicate, ae)
    coord.automation_engine = ae
    # Issue #1054: the coordinator delegates band resolution to the engine; a MagicMock engine
    # would hand back MagicMock edges, so give it a concrete flat band from the coordinator config.
    from custom_components.climate_advisor.automation import ComfortBand as _ComfortBand

    ae._resolved_comfort_band = lambda _c, _coord=coord: _ComfortBand(
        floor=_coord.config.get("comfort_heat", 70.0),
        ceiling=_coord.config.get("comfort_cool", 75.0),
        active="ceiling",
        reason="test flat band",
    )

    coord._emit_event = MagicMock()
    coord._async_save_state = AsyncMock()
    coord.claude_client = None

    # Sensor resolution — needed at the very top of _async_update_data
    coord._resolved_sensors = []
    coord._resolve_monitored_sensors = MagicMock(return_value=[])
    coord._unsubscribe_door_window_listeners = MagicMock()
    coord._subscribe_door_window_listeners = MagicMock()
    coord._fan_remote_speed_sensor_eid = None  # Issue #524: read by _compute_fan_remote_status_fields()

    # Forecast — return None so the `if forecast:` block is skipped entirely,
    # which lets the method fall straight through to the data dict section.
    coord._get_forecast = AsyncMock(return_value=None)
    # Issue #1337: with no forecast the cycle now runs its weather-independent work; this fixture only
    # exercises the data-dict section below, so that step is stubbed as the forecast block is.
    coord._run_weather_independent_cycle = AsyncMock()
    coord._get_hourly_forecast_data = AsyncMock(return_value=MagicMock())
    coord._hourly_forecast_temps = MagicMock()
    coord._startup_retries_remaining = 0
    coord._startup_retry_delay = 30
    coord._briefing_sent_today = False
    coord._briefing_day_type = None
    coord.history_fits._first_run = False
    coord._occupancy_mode = "home"
    coord._last_violation_check = None
    coord._startup_coalesce_active = False  # Issue #627: gates the untracked-fan backstop

    # Unused stubs kept for completeness (no-ops due to forecast=None path)
    coord._update_forecast = MagicMock()
    coord._current_forecast = None
    coord._classify_day = MagicMock()

    from custom_components.climate_advisor.classifier import DayClassification

    c = object.__new__(DayClassification)
    c.__dict__.update(
        {
            "day_type": "warm",
            "trend_direction": "stable",
            "trend_magnitude": 0,
            "today_high": 78,
            "today_low": 58,
            "tomorrow_high": 79,
            "tomorrow_low": 59,
            "hvac_mode": "off",
            "pre_condition": False,
            "pre_condition_target": None,
            "windows_recommended": False,
            "window_open_time": None,
            "window_close_time": None,
            "setback_modifier": 0.0,
            "window_opportunity_morning": False,
            "window_opportunity_evening": False,
        }
    )
    coord._current_classification = c

    learning = MagicMock()
    learning.generate_suggestions = MagicMock(return_value=[])
    learning.get_compliance_summary = MagicMock(
        return_value={
            "comfort_score": 1.0,
            "window_compliance": None,
            "avg_daily_hvac_runtime_minutes": 0,
            "total_manual_overrides": 0,
            "pending_suggestions": 0,
        }
    )
    coord.learning = learning

    coord._indoor_temp_history = []
    coord._outdoor_temp_history = []
    coord._compute_next_automation_action = MagicMock(return_value=("No action", ""))
    coord._compute_next_action = MagicMock(return_value="No action")
    coord._compute_automation_status = MagicMock(return_value="active")
    # Must track ca_fan_active (Issue #458): the state-contradiction suppression
    # check now derives "is CA's fan explaining this reading" from
    # is_ca_fan_running(self._compute_fan_status()) rather than the ae._fan_active
    # flag directly, so this stub has to agree with the flag set on `ae` below.
    coord._compute_fan_status = MagicMock(return_value="active" if ca_fan_active else "inactive")
    coord._compute_contact_status = MagicMock(return_value="closed")
    coord._any_sensor_open = MagicMock(return_value=False)
    coord._last_briefing = ""
    coord._last_briefing_short = ""
    coord._get_indoor_temp = MagicMock(return_value=72.0)

    coord._chart_log = MagicMock()

    # Suppress violation tracking helper
    coord._last_violation_check = None
    coord._check_comfort_violations = MagicMock()
    coord._last_predicted_indoor = []
    coord._pred_archive = {}

    coord._startup_retries_remaining = 0
    coord._startup_hvac_initialized = False
    coord._pending_thermal_event = None
    coord._pending_observations = {}
    coord._sample_all_observations = MagicMock()

    coord._pre_cool_trigger_scheduled = False
    coord._pre_cool_trigger_cancel = None
    coord._pre_cool_status = None
    coord._event_log = []
    coord._last_commanded_fan_state = None
    coord.data = None  # Required by _detect_and_emit_incidents (called from _async_update_data)
    coord._async_update_data = types.MethodType(ClimateAdvisorCoordinator._async_update_data, coord)
    return coord


# ---------------------------------------------------------------------------
# Fix 1a+b: real _async_thermostat_changed session detection
# ---------------------------------------------------------------------------


class TestThermalSessionDetectionReal:
    """Call the REAL _async_thermostat_changed and verify session state."""

    def test_no_session_when_hvac_action_stuck_at_fan(self):
        """old=off/fan, new=heat/fan: NO session (was: the #93 mode fallback started one).

        Owner decision 2026-11-13 ("Never, remove it."): a heating or cooling run exists only when the thermostat
        reports hvac_action heating/cooling; the #93 mode fallback is gone, so the old expectation is now wrong."""
        coord = _make_thermostat_coord()
        old = _make_state("off", hvac_action="fan")
        new = _make_state("heat", hvac_action="fan")

        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 10, 0, 0)
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

        assert coord._hvac_on_since is None, "a fan in heat mode is not a run"
        coord._start_hvac_observation.assert_not_called()

    def test_no_heat_session_from_the_mode_when_hvac_action_is_fan(self):
        """hvac_action='fan' in heat mode: no heat session (was: resolved from new_state.state='heat').

        Owner decision 2026-11-13 ("Never, remove it."): a heating or cooling run exists only when the thermostat
        reports hvac_action heating/cooling; the #93 mode fallback is gone, so the old expectation is now wrong."""
        coord = _make_thermostat_coord()
        old = _make_state("off", hvac_action="")
        new = _make_state("heat", hvac_action="fan")

        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 10, 0, 0)
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

        coord._start_hvac_observation.assert_not_called()

    def test_no_cool_session_from_the_mode_when_hvac_action_is_fan(self):
        """hvac_action='fan' on a cool-mode turn-on: no cool session (was: session mode 'cool').

        Owner decision 2026-11-13 ("Never, remove it."): a heating or cooling run exists only when the thermostat
        reports hvac_action heating/cooling; the #93 mode fallback is gone, so the old expectation is now wrong."""
        coord = _make_thermostat_coord()
        old = _make_state("off", hvac_action="")
        new = _make_state("cool", hvac_action="fan")

        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 10, 0, 0)
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

        coord._start_hvac_observation.assert_not_called()

    def test_turn_off_detected_when_heating_turns_to_fan_with_mode_off(self):
        """old=heat/fan, new=off/fan: turn-off fires and _end_hvac_active_phase is called.

        Issue #912: the turn-off path now calls `_flush_runtime_for_mode(self._hvac_session_mode)`
        directly rather than the (now-unused-here) `_flush_hvac_runtime()` wrapper, so this
        asserts the real accumulation effect on `hvac_runtime_minutes` instead of a mock call —
        `_hvac_session_mode` must be pre-set to "heat" to mirror a session that was already
        started via the real turn-on path.
        """
        coord = _make_thermostat_coord(
            hvac_on_since=datetime(2026, 4, 8, 9, 0, 0),
        )
        coord._hvac_session_mode = "heat"
        # owner decision 2026-11-13: the run was reported as heating; it ends when heating stops (the old test began
        # from heat/fan, a run only the removed #93 fallback could have started)
        old = _make_state("heat", hvac_action="heating")
        new = _make_state("off", hvac_action="fan")

        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 10, 0, 0)
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

        assert coord._today_record.hvac_runtime_minutes == pytest.approx(60.0)
        assert coord._today_record.thermostat_fan_only_runtime_minutes == 0.0
        assert coord._hvac_session_mode is None
        assert coord._end_hvac_active_phase.call_count == 2

    def test_normal_heating_action_still_works(self):
        """Standard old=off/'' → new=heat/'heating' path still sets mode correctly."""
        coord = _make_thermostat_coord()
        old = _make_state("off", hvac_action="")
        new = _make_state("heat", hvac_action="heating")

        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 10, 0, 0)
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

        assert coord._hvac_on_since is not None
        coord._start_hvac_observation.assert_called_once_with("heat")

    def test_fan_only_mode_never_starts_thermal_observation(self):
        """fan_only mode + fan action → tracked under its own runtime timer, and
        Issue #912 fixes fan_only from being mislabeled as an OBS_TYPE_HVAC_COOL
        thermal observation — _start_hvac_observation must NOT be called."""
        coord = _make_thermostat_coord()
        old = _make_state("off", hvac_action="")
        new = _make_state("fan_only", hvac_action="fan")

        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 10, 0, 0)
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

        coord._start_hvac_observation.assert_not_called()
        assert coord._hvac_session_mode == "fan_only"
        assert coord._thermostat_fan_only_on_since == datetime(2026, 4, 8, 10, 0, 0)
        assert coord._hvac_on_since is None


# ---------------------------------------------------------------------------
# Issue #986 — CA's own fan-only ventilation must not be misread as a real
# heat/cool session by the state-based fallback
# ---------------------------------------------------------------------------
#
# Occupant framing: the user configured CA to run their thermostat's fan on its
# own hourly schedule (compressor off). Because hvac_action stayed "fan" the
# whole time while hvac_mode read "cool", the state-based fallback above (Fix
# 1a/1b, which exists so thermostats with an unreliable hvac_action still get
# real session detection) also fired for CA's own known ventilation — opening
# a fake OBS_TYPE_HVAC_COOL observation with no real cooling signature to
# measure, and starting the runtime timer for time the compressor never ran.
# That produced the exact reported symptom: hvac_runtime_minutes logged, zero
# thermal observations kept. These tests pin the fix: when CA's own fan control
# already explains the "fan" reading (ae._fan_active / ae._natural_vent_active —
# the same ground-truth flags the passive_decay/solar_gain observation guards
# already key off), the state-based fallback must not resolve it to a running
# heat/cool session — while a thermostat whose hvac_action is genuinely just
# unreliable (CA's fan is NOT what's running) still gets the original Fix
# 1a/1b behavior unchanged.


class TestIssue986CAFanNotMisreadAsHvacSession:
    def test_ca_fan_active_suppresses_false_cool_session(self):
        """hvac_action='fan' + state='cool', but CA's own fan control explains the
        reading — must NOT start an HVAC observation or runtime timer."""
        coord = _make_thermostat_coord()
        coord.automation_engine._fan_active = True
        old = _make_state("off", hvac_action="")
        new = _make_state("cool", hvac_action="fan")

        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 10, 0, 0)
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

        coord._start_hvac_observation.assert_not_called()
        assert coord._hvac_session_mode is None
        assert coord._hvac_on_since is None

    def test_ca_fan_active_suppresses_false_heat_session(self):
        """Mirror of the cool case above — heat mode must be protected identically."""
        coord = _make_thermostat_coord()
        coord.automation_engine._natural_vent_active = True
        old = _make_state("off", hvac_action="")
        new = _make_state("heat", hvac_action="fan")

        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 10, 0, 0)
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

        coord._start_hvac_observation.assert_not_called()
        assert coord._hvac_session_mode is None
        assert coord._hvac_on_since is None

    def test_ca_fan_inactive_still_starts_real_session_regression_guard(self):
        """Regression guard: with CA's fan NOT running, a reported cooling run starts a real session. (Was: a
        cool-mode 'fan' started one through the state-based fallback; owner decision 2026-11-13 removed that
        fallback, so the guard now uses a reported 'cooling'.)"""
        coord = _make_thermostat_coord()
        old = _make_state("off", hvac_action="")
        new = _make_state("cool", hvac_action="cooling")

        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 10, 0, 0)
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

        coord._start_hvac_observation.assert_called_once_with("cool")

    def test_ca_fan_active_does_not_affect_real_compressor_confirmed_transition(self):
        """Regression guard: a genuine hvac_action='cooling' transition must start a
        real session regardless of CA's fan status — this fix only touches the
        state-based fallback branch, never the hvac_action-confirmed branch."""
        coord = _make_thermostat_coord()
        coord.automation_engine._fan_active = True
        old = _make_state("off", hvac_action="")
        new = _make_state("cool", hvac_action="cooling")

        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 10, 0, 0)
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

        coord._start_hvac_observation.assert_called_once_with("cool")


# ---------------------------------------------------------------------------
# Fix 2: real _async_update_data state contradiction event
# ---------------------------------------------------------------------------


class TestStateContradictionEventReal:
    """Call the REAL _async_update_data and verify _emit_event is called."""

    def test_event_emitted_when_mode_off_action_fan(self):
        coord = _make_update_data_coord(hvac_mode="off", hvac_action="fan")
        with patch(
            "custom_components.climate_advisor.coordinator.dt_util.now", return_value=datetime(2026, 4, 8, 21, 0, 0)
        ):
            asyncio.run(coord._async_update_data())
        calls = [c[0][0] for c in coord._emit_event.call_args_list]
        assert "state_contradiction_warning" in calls, f"Expected state_contradiction_warning event; got: {calls}"

    def test_event_emitted_when_mode_off_action_heating(self):
        coord = _make_update_data_coord(hvac_mode="off", hvac_action="heating")
        with patch(
            "custom_components.climate_advisor.coordinator.dt_util.now", return_value=datetime(2026, 4, 8, 21, 0, 0)
        ):
            asyncio.run(coord._async_update_data())
        calls = [c[0][0] for c in coord._emit_event.call_args_list]
        assert "state_contradiction_warning" in calls

    def test_no_event_when_mode_matches_action(self):
        coord = _make_update_data_coord(hvac_mode="heat", hvac_action="heating")
        with patch(
            "custom_components.climate_advisor.coordinator.dt_util.now", return_value=datetime(2026, 4, 8, 21, 0, 0)
        ):
            asyncio.run(coord._async_update_data())
        calls = [c[0][0] for c in coord._emit_event.call_args_list]
        assert "state_contradiction_warning" not in calls

    def test_no_event_when_ca_fan_is_active(self):
        """hvac_mode=off + hvac_action=fan, but CA itself activated the fan — suppress."""
        coord = _make_update_data_coord(hvac_mode="off", hvac_action="fan", ca_fan_active=True)
        with patch(
            "custom_components.climate_advisor.coordinator.dt_util.now", return_value=datetime(2026, 4, 8, 21, 0, 0)
        ):
            asyncio.run(coord._async_update_data())
        calls = [c[0][0] for c in coord._emit_event.call_args_list]
        assert "state_contradiction_warning" not in calls

    def test_dedup_suppresses_second_call_within_30_min(self):
        coord = _make_update_data_coord(hvac_mode="off", hvac_action="fan")
        fixed_now = datetime(2026, 4, 8, 21, 0, 0)

        # Issue #591: the dedup check now lives in automation.py's shared
        # _recent_duplicate() helper (called via coord.automation_engine), not
        # coordinator.py directly — patch both modules' dt_util so the elapsed-time
        # comparison inside _recent_duplicate() sees the same fixed clock.
        with (
            patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt,
            patch("custom_components.climate_advisor.automation.dt_util") as mock_ae_dt,
        ):
            mock_dt.now.return_value = fixed_now
            mock_ae_dt.now.return_value = fixed_now

            # First call: emits event, sets the dedup record via _recent_duplicate()
            asyncio.run(coord._async_update_data())
            first_count = sum(1 for c in coord._emit_event.call_args_list if c[0][0] == "state_contradiction_warning")
            assert first_count == 1

            # Second call at the same time (0 min elapsed) — dedup should suppress
            asyncio.run(coord._async_update_data())
            second_count = sum(1 for c in coord._emit_event.call_args_list if c[0][0] == "state_contradiction_warning")
            assert second_count == 1, "Dedup should suppress the second emission within 30 min"


# ---------------------------------------------------------------------------
# Event-driven chart_log writes at hvac_action transitions (#110)
# ---------------------------------------------------------------------------


class TestChartLogEventDriven:
    """Verify chart_log is written immediately when hvac_action enters/exits heating/cooling.

    These tests catch the sampling-gap bug: a short heating cycle (e.g. 8 min) that
    starts and ends between consecutive 30-min chart_log polls is invisible unless an
    event-driven write is added at the transition boundaries.
    """

    def test_heating_start_writes_chart_log(self):
        """idle → heating transition writes hvac_action_change entry with hvac='heating'."""
        coord = _make_thermostat_coord()
        old = _make_state("heat", hvac_action="idle")
        new = _make_state("heat", hvac_action="heating")

        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 17, 14, 26, 17)
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

        append_calls = coord._chart_log.append.call_args_list
        event_calls = [c for c in append_calls if c.kwargs.get("event") == "hvac_action_change"]
        assert len(event_calls) == 1, f"Expected 1 hvac_action_change append, got: {append_calls}"
        assert event_calls[0].kwargs.get("hvac") == "heating"
        coord._chart_log.save.assert_called()

    def test_heating_end_writes_chart_log(self):
        """heating → idle transition writes hvac_action_change entry with hvac='idle'."""
        coord = _make_thermostat_coord(
            hvac_on_since=datetime(2026, 4, 17, 14, 26, 17),
        )
        old = _make_state("heat", hvac_action="heating")
        new = _make_state("heat", hvac_action="idle")

        asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

        append_calls = coord._chart_log.append.call_args_list
        event_calls = [c for c in append_calls if c.kwargs.get("event") == "hvac_action_change"]
        assert len(event_calls) == 1, f"Expected 1 hvac_action_change append, got: {append_calls}"
        assert event_calls[0].kwargs.get("hvac") == "idle"
        coord._chart_log.save.assert_called()

    def test_idle_to_idle_no_event_chart_write(self):
        """hvac_action staying idle → no event-driven chart_log write."""
        coord = _make_thermostat_coord()
        old = _make_state("heat", hvac_action="idle")
        new = _make_state("heat", hvac_action="idle")

        asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

        append_calls = coord._chart_log.append.call_args_list
        event_calls = [c for c in append_calls if c.kwargs.get("event") == "hvac_action_change"]
        assert len(event_calls) == 0, f"Expected no hvac_action_change writes for idle→idle, got: {event_calls}"


# ---------------------------------------------------------------------------
# Fix #110: override event must log real outdoor temp, not climate entity indoor
# ---------------------------------------------------------------------------


class TestChartLogOverrideEvent:
    """Verify the override chart_log entry uses _get_outdoor_temp(), not the
    climate entity's current_temperature attribute (which is indoor temp).

    Root cause: coordinator.py used _cs_attrs.attributes.get("current_temperature")
    on the climate/thermostat entity — that attribute stores the indoor temperature,
    not the outdoor weather temperature — creating a spike in the outdoor chart line
    at every manual override event.
    """

    def _trigger_override(self, coord):
        """Trigger the manual override branch: off → heat while classification wants off."""
        old = _make_state("off", hvac_action="")
        new = _make_state("heat", hvac_action="")
        asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

    def test_override_event_writes_chart_log_with_outdoor_temp(self):
        """Override event appends to chart_log with event='override' and correct outdoor value."""
        coord = _make_thermostat_coord()
        # _get_outdoor_temp is mocked to return 65.0 in _make_thermostat_coord
        self._trigger_override(coord)

        override_calls = [c for c in coord._chart_log.append.call_args_list if c.kwargs.get("event") == "override"]
        assert len(override_calls) == 1, f"Expected 1 override append; got: {coord._chart_log.append.call_args_list}"
        assert override_calls[0].kwargs.get("outdoor") == 65.0

    def test_override_event_outdoor_from_weather_not_climate_entity(self):
        """Override event uses _get_outdoor_temp(), not climate entity current_temperature."""
        coord = _make_thermostat_coord()
        coord._get_outdoor_temp = MagicMock(return_value=45.0)
        self._trigger_override(coord)

        override_calls = [c for c in coord._chart_log.append.call_args_list if c.kwargs.get("event") == "override"]
        assert len(override_calls) == 1
        assert override_calls[0].kwargs.get("outdoor") == 45.0, (
            "outdoor should come from _get_outdoor_temp (weather source), not the climate entity"
        )


class TestChartLogFanIsRunning:
    """Verify _fan_is_running() and that chart_log writes use it, not ae._fan_active.

    Issue #113: fan=bool(ae._fan_active) missed 'running (untracked)' state, causing
    the fan indicator to be absent in the chart even when the fan was visibly running.
    """

    def _make_coord_with_fan_status(self, fan_status: str):
        """Return a thermostat coord with _compute_fan_status mocked to fan_status."""
        coord = _make_thermostat_coord()
        coord._compute_fan_status = MagicMock(return_value=fan_status)
        return coord

    def test_fan_is_running_true_for_active(self):
        """_fan_is_running() returns True when fan_status='active'."""
        ClimateAdvisorCoordinator = _get_coordinator_class()
        coord = self._make_coord_with_fan_status("active")
        coord._fan_is_running = types.MethodType(ClimateAdvisorCoordinator._fan_is_running, coord)
        assert coord._fan_is_running() is True

    def test_fan_is_running_true_for_untracked(self):
        """_fan_is_running() returns True when fan_status='running (untracked)'."""
        ClimateAdvisorCoordinator = _get_coordinator_class()
        coord = self._make_coord_with_fan_status("running (untracked)")
        coord._fan_is_running = types.MethodType(ClimateAdvisorCoordinator._fan_is_running, coord)
        assert coord._fan_is_running() is True

    def test_fan_is_running_true_for_manual_override(self):
        """_fan_is_running() returns True when fan_status='running (manual override)'."""
        ClimateAdvisorCoordinator = _get_coordinator_class()
        coord = self._make_coord_with_fan_status("running (manual override)")
        coord._fan_is_running = types.MethodType(ClimateAdvisorCoordinator._fan_is_running, coord)
        assert coord._fan_is_running() is True

    def test_fan_is_running_false_for_inactive(self):
        """_fan_is_running() returns False when fan_status='inactive'."""
        ClimateAdvisorCoordinator = _get_coordinator_class()
        coord = self._make_coord_with_fan_status("inactive")
        coord._fan_is_running = types.MethodType(ClimateAdvisorCoordinator._fan_is_running, coord)
        assert coord._fan_is_running() is False

    def test_fan_is_running_false_for_disabled(self):
        """_fan_is_running() returns False when fan_status='disabled'."""
        ClimateAdvisorCoordinator = _get_coordinator_class()
        coord = self._make_coord_with_fan_status("disabled")
        coord._fan_is_running = types.MethodType(ClimateAdvisorCoordinator._fan_is_running, coord)
        assert coord._fan_is_running() is False

    def test_chart_log_hvac_action_change_uses_fan_is_running(self):
        """hvac_action_change chart_log write passes fan=True when fan is untracked."""
        ClimateAdvisorCoordinator = _get_coordinator_class()
        coord = _make_thermostat_coord()
        # Simulate fan in "running (untracked)" state — ae._fan_active is False
        coord.automation_engine._fan_active = False
        coord._compute_fan_status = MagicMock(return_value="running (untracked)")
        coord._fan_is_running = types.MethodType(ClimateAdvisorCoordinator._fan_is_running, coord)

        # Trigger hvac_action_change: idle → heating crosses the chart_active_actions boundary
        old = _make_state("heat", hvac_action="idle")
        new = _make_state("heat", hvac_action="heating")
        asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

        hvac_action_calls = [
            c for c in coord._chart_log.append.call_args_list if c.kwargs.get("event") == "hvac_action_change"
        ]
        all_calls = coord._chart_log.append.call_args_list
        assert len(hvac_action_calls) == 1, f"Expected 1 hvac_action_change write; got {all_calls}"
        assert hvac_action_calls[0].kwargs.get("fan") is True, (
            "chart_log fan= should be True when fan is running (untracked)"
        )

    def test_chart_log_hvac_action_change_fan_false_when_inactive(self):
        """hvac_action_change chart_log write passes fan=False when fan is inactive."""
        ClimateAdvisorCoordinator = _get_coordinator_class()
        coord = _make_thermostat_coord()
        coord.automation_engine._fan_active = False
        coord._compute_fan_status = MagicMock(return_value="inactive")
        coord._fan_is_running = types.MethodType(ClimateAdvisorCoordinator._fan_is_running, coord)

        old = _make_state("heat", hvac_action="idle")
        new = _make_state("heat", hvac_action="heating")
        asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

        hvac_action_calls = [
            c for c in coord._chart_log.append.call_args_list if c.kwargs.get("event") == "hvac_action_change"
        ]
        assert len(hvac_action_calls) == 1
        assert hvac_action_calls[0].kwargs.get("fan") is False


class TestUntrackedFanEvent:
    """Issue #331 follow-up: fan_running_untracked entry/exit, deduped (thermostat blower visibility)."""

    def test_untracked_fan_entry_dedup_and_exit(self):
        coord = _make_update_data_coord(hvac_mode="cool", hvac_action="fan", ca_fan_active=False)
        coord._untracked_fan_active = False
        # Drive the untracked state via the fan-status computation (mocked on this stub).
        # The entry/exit dedup logic under test is independent of how status is computed —
        # _compute_fan_status itself is covered by TestFanPhysicallyRunning in test_coordinator_chart.
        coord._compute_fan_status = MagicMock(return_value="running (untracked)")

        fixed_now = datetime(2026, 4, 8, 21, 0, 0)
        with patch("custom_components.climate_advisor.coordinator.dt_util.now", return_value=fixed_now):
            # Entry: untracked fan → exactly one fan_running_untracked event
            asyncio.run(coord._async_update_data())
            types = [c.args[0] for c in coord._emit_event.call_args_list]
            assert "fan_running_untracked" in types
            assert coord._untracked_fan_active is True

            # Dedup: still untracked next cycle → no re-emit
            coord._emit_event.reset_mock()
            asyncio.run(coord._async_update_data())
            assert "fan_running_untracked" not in [c.args[0] for c in coord._emit_event.call_args_list]

            # Exit: fan stops → fan_untracked_cleared, flag reset
            coord._compute_fan_status = MagicMock(return_value="inactive")
            coord._emit_event.reset_mock()
            asyncio.run(coord._async_update_data())
            types3 = [c.args[0] for c in coord._emit_event.call_args_list]
            assert "fan_untracked_cleared" in types3
            assert coord._untracked_fan_active is False

    def test_untracked_fan_reclassified_to_override_does_not_emit_cleared(self):
        """Issue #774: fan status flipping from 'running (untracked)' to 'running (manual
        override)' in the same cycle (e.g. an RF-timer restart-reconcile re-arming an
        override on a still-running fan) is a reclassification, not a stop — must NOT emit
        fan_untracked_cleared. Confirmed live: the fan never physically stopped, but the
        pre-fix code emitted a false "Fan stopped (untracked fan ended)" event for exactly
        this transition."""
        coord = _make_update_data_coord(hvac_mode="cool", hvac_action="fan", ca_fan_active=False)
        coord._untracked_fan_active = False
        coord._compute_fan_status = MagicMock(return_value="running (untracked)")

        fixed_now = datetime(2026, 4, 8, 21, 0, 0)
        with patch("custom_components.climate_advisor.coordinator.dt_util.now", return_value=fixed_now):
            # Entry: untracked fan
            asyncio.run(coord._async_update_data())
            assert coord._untracked_fan_active is True

            # Reclassified to override — same physical fan, different owning status.
            coord._compute_fan_status = MagicMock(return_value="running (manual override)")
            coord._emit_event.reset_mock()
            asyncio.run(coord._async_update_data())
            types = [c.args[0] for c in coord._emit_event.call_args_list]
            assert "fan_untracked_cleared" not in types
            assert coord._untracked_fan_active is False


class TestFanModeOverrideActiveStillDispatches:
    """Issue #774: the thermostat fan_mode-attribute listener (Type 1 / HVAC-fan config)
    must still route a genuine fan-off to on_fan_turned_off() even while a fan override is
    already active — mirrors the equivalent fix in _async_fan_entity_changed() (Type 2
    physical dual-entity listener). Before this fix, `not ae._fan_override_active` was an
    unconditional entry guard on the whole fan_mode-change block, so an active override
    silently blocked the direction-aware dispatch (Issue #359 Fix B) from ever running for
    the off-direction case — exactly the case an override needs it most.
    """

    def test_fan_mode_on_to_auto_with_override_active_dispatches_on_fan_turned_off(self):
        coord = _make_thermostat_coord()
        coord.automation_engine._fan_override_active = True
        coord.automation_engine._fan_command_time = None

        old = _make_state("cool", hvac_action="cooling")
        old.attributes["fan_mode"] = "on"
        new = _make_state("cool", hvac_action="cooling")
        new.attributes["fan_mode"] = "auto"

        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 21, 0, 0)
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

        coord.automation_engine.on_fan_turned_off.assert_called_once()
        coord.automation_engine.handle_fan_manual_override.assert_not_called()

    def test_fan_mode_auto_to_on_with_override_active_still_skips(self):
        """Regression guard: the ON-direction re-detection case (a redundant re-announcement
        while already overridden) must remain unaffected — still no dispatch."""
        coord = _make_thermostat_coord()
        coord.automation_engine._fan_override_active = True
        coord.automation_engine._fan_command_time = None

        old = _make_state("cool", hvac_action="cooling")
        old.attributes["fan_mode"] = "auto"
        new = _make_state("cool", hvac_action="cooling")
        new.attributes["fan_mode"] = "on"

        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 21, 0, 0)
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(old, new)))

        coord.automation_engine.on_fan_turned_off.assert_not_called()
        coord.automation_engine.handle_fan_manual_override.assert_not_called()


# ---------------------------------------------------------------------------
# Issue #912 — fan-only runtime falsely reported as heat/cool runtime
# ---------------------------------------------------------------------------
#
# Occupant framing: before this fix, a night where only the thermostat's
# fan_only mode (or a WHF-driven fan_only state) ran was reported to the user
# as real heat/cool runtime — implying the heater or AC ran for hours when the
# compressor/burner never turned on. These tests pin the fix: fan_only time
# accumulates under its own counter, heat/cool accounting is unaffected, and a
# fan_only session is never mistaken for a thermal (compressor/burner) event.


class TestIssue912FanOnlyRuntimeTracking:
    def test_fan_only_full_session_increments_only_its_own_counter(self):
        """A fan_only-only session must leave hvac_runtime_minutes at 0 and
        accumulate solely under thermostat_fan_only_runtime_minutes."""
        coord = _make_thermostat_coord()
        on_old = _make_state("off", hvac_action="")
        on_new = _make_state("fan_only", hvac_action="fan")
        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 10, 0, 0)
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(on_old, on_new)))

        assert coord._hvac_session_mode == "fan_only"
        assert coord._hvac_on_since is None
        assert coord._thermostat_fan_only_on_since == datetime(2026, 4, 8, 10, 0, 0)

        off_old = _make_state("fan_only", hvac_action="fan")
        off_new = _make_state("off", hvac_action="")
        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 12, 10, 0)  # +130 min
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(off_old, off_new)))

        assert coord._today_record.hvac_runtime_minutes == 0.0
        assert coord._today_record.thermostat_fan_only_runtime_minutes == pytest.approx(130.0)
        assert coord._hvac_session_mode is None

    def test_heat_session_still_increments_hvac_runtime_regression_guard(self):
        """A pure heat session must still accumulate hvac_runtime_minutes exactly
        as before — this fix must not regress the existing, correct behavior."""
        coord = _make_thermostat_coord()
        on_old = _make_state("off", hvac_action="")
        on_new = _make_state("heat", hvac_action="heating")
        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 6, 0, 0)
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(on_old, on_new)))

        off_old = _make_state("heat", hvac_action="heating")
        off_new = _make_state("off", hvac_action="")
        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 6, 45, 0)  # +45 min
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(off_old, off_new)))

        assert coord._today_record.hvac_runtime_minutes == pytest.approx(45.0)
        assert coord._today_record.thermostat_fan_only_runtime_minutes == 0.0

    def test_mixed_day_heat_then_glide_to_fan_only_then_off_splits_counters(self):
        """Heat runs 30 min, glides (no off-edge — hvac_action stays 'fan' the whole
        time on a thermostat that never reliably reports 'heating') into a 90-min
        fan_only purge tail, then fully turns off. Each counter must reflect only
        its own true elapsed span — this is the most likely literal mechanism
        behind Issue #912's reported 402-minute false HVAC runtime."""
        coord = _make_thermostat_coord()

        # owner decision 2026-11-13: the heat run must be REPORTED (a 'fan' in heat mode is no run any more)
        on_old = _make_state("off", hvac_action="")
        on_new = _make_state("heat", hvac_action="heating")
        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 6, 0, 0)
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(on_old, on_new)))
        assert coord._hvac_session_mode == "heat"

        # Glide: hvac_action stays "fan" on both sides (old_action == new_action) —
        # the "no distinguishing signal at all" branch.
        glide_old = _make_state("heat", hvac_action="heating")
        glide_new = _make_state("fan_only", hvac_action="fan")
        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 6, 30, 0)  # +30 min of heat
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(glide_old, glide_new)))

        assert coord._today_record.hvac_runtime_minutes == pytest.approx(30.0)
        assert coord._hvac_session_mode == "fan_only"
        assert coord._hvac_on_since is None
        assert coord._thermostat_fan_only_on_since == datetime(2026, 4, 8, 6, 30, 0)

        off_old = _make_state("fan_only", hvac_action="fan")
        off_new = _make_state("off", hvac_action="")
        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 8, 0, 0)  # +90 min of fan_only
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(off_old, off_new)))

        assert coord._today_record.hvac_runtime_minutes == pytest.approx(30.0)
        assert coord._today_record.thermostat_fan_only_runtime_minutes == pytest.approx(90.0)
        assert coord._hvac_session_mode is None

    def test_glide_via_differing_hvac_action_branch(self):
        """The sibling glide branch: old_action != new_action but neither side is a
        running heat/cool action (e.g. 'fan' -> ''), so the heat_cool-switch inner
        check doesn't apply and this falls to the state-based glide detection."""
        coord = _make_thermostat_coord()
        # owner decision 2026-11-13: the heat run is reported ('heating'); a 'fan' in heat mode is no run any more
        on_old = _make_state("off", hvac_action="")
        on_new = _make_state("heat", hvac_action="heating")
        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 6, 0, 0)
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(on_old, on_new)))

        glide_old = _make_state("heat", hvac_action="heating")
        glide_new = _make_state("fan_only", hvac_action="")
        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 6, 20, 0)  # +20 min of heat
            asyncio.run(coord._async_thermostat_changed(_make_thermostat_event(glide_old, glide_new)))

        assert coord._today_record.hvac_runtime_minutes == pytest.approx(20.0)
        assert coord._hvac_session_mode == "fan_only"
        # _start_hvac_observation must have fired exactly once — for the original
        # turn-on into heat — and never again for the glide into fan_only.
        coord._start_hvac_observation.assert_called_once_with("heat")


# ---------------------------------------------------------------------------
# Issue #912 — observation continuity across a heat/cool <-> fan_only glide
# ---------------------------------------------------------------------------


def _make_glide_continuity_coord():
    """Minimal real-instance coordinator for exercising _glide_hvac_session_mode()
    and the REAL _end_hvac_active_phase() (not mocked), to verify the in-progress
    thermal observation is transitioned cleanly rather than left dangling or
    silently dropped."""
    ClimateAdvisorCoordinator = _get_coordinator_class()
    coord = object.__new__(ClimateAdvisorCoordinator)

    coord.config = {"weather_entity": "weather.test"}
    hass = MagicMock()
    hass.states.get = MagicMock(return_value=MagicMock(attributes={}))
    coord.hass = hass

    coord._today_record = None
    coord._hvac_on_since = None
    coord._thermostat_fan_only_on_since = None
    coord._hvac_session_mode = None
    coord._pending_observations = {}
    coord._get_indoor_temp_with_provenance = MagicMock(
        return_value=MagicMock(primary_value=72.0, reason=None, sleep_reason=None)
    )
    coord._get_outdoor_temp = MagicMock(return_value=60.0)
    coord._start_hvac_observation = AsyncMock()
    coord.learning = MagicMock()
    coord._executor_job = MagicMock()

    return coord


class TestObservationContinuityAcrossGlide:
    def test_glide_out_of_heat_ends_the_pending_run_at_the_glide(self):
        """Gliding out of heat is the off edge for the heat run: it commits (or rejects with a code) there, the same
        as a real turn-off, instead of leaving the observation stuck 'active' (which would silently drop it).
        Issue #1512: no post_heat phase any more, so the old expectation of '_phase == post_heat' was a state that
        no longer exists."""
        from custom_components.climate_advisor.const import OBS_TYPE_HVAC_HEAT

        coord = _make_glide_continuity_coord()
        coord._hvac_session_mode = "heat"
        coord._hvac_on_since = datetime(2026, 4, 8, 6, 0, 0)
        coord._pending_observations[OBS_TYPE_HVAC_HEAT] = {
            "_phase": "active",
            "active_start": datetime(2026, 4, 8, 6, 0, 0).isoformat(),
            "active_samples": [],
            "start_indoor_f": 68.0,
            "peak_indoor_f": None,
        }

        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 6, 30, 0)
            mock_dt.parse_datetime = lambda s: datetime.fromisoformat(s) if s else None
            coord._glide_hvac_session_mode("fan_only")

        # Old: record_hvac_run got the heat run; the per-run commit is retired (the cycle recorder closes the cycle
        # on the real thermostat edge) so the glide only removes the pending observation.
        assert OBS_TYPE_HVAC_HEAT not in coord._pending_observations
        assert coord._hvac_session_mode == "fan_only"
        coord._start_hvac_observation.assert_not_called()

    def test_glide_back_into_heat_does_not_start_new_observation(self):
        """Gliding back into heat/cool after a fan_only interlude must NOT itself
        call _start_hvac_observation() — only a genuine turn-on edge (the
        not-was_running/is_running branch in _async_thermostat_changed) does
        that; otherwise gliding would double-count or falsely resume."""
        coord = _make_glide_continuity_coord()
        coord._hvac_session_mode = "fan_only"
        coord._thermostat_fan_only_on_since = datetime(2026, 4, 8, 6, 30, 0)

        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 6, 45, 0)
            coord._glide_hvac_session_mode("heat")

        coord._start_hvac_observation.assert_not_called()
        assert coord._hvac_session_mode == "heat"
        assert coord._hvac_on_since == datetime(2026, 4, 8, 6, 45, 0)


# ---------------------------------------------------------------------------
# Issue #912 — restart reconciliation must respect session mode
# ---------------------------------------------------------------------------


class TestRestartReconciliationFanOnly:
    def test_restart_mid_fan_only_session_sets_fan_only_timer_not_hvac(self):
        """HA restarting while the thermostat is already in fan_only must arm
        _thermostat_fan_only_on_since (not _hvac_on_since), record
        _hvac_session_mode == 'fan_only', and never start a thermal observation."""
        ClimateAdvisorCoordinator = _get_coordinator_class()
        coord = object.__new__(ClimateAdvisorCoordinator)
        coord._hvac_on_since = None
        coord._thermostat_fan_only_on_since = None
        coord._hvac_session_mode = None
        coord._start_hvac_observation = AsyncMock()

        climate_state = _make_state("fan_only", hvac_action="fan")

        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 7, 0, 0)
            asyncio.run(ClimateAdvisorCoordinator._initialize_hvac_session_from_current_state(coord, climate_state))

        assert coord._hvac_session_mode == "fan_only"
        assert coord._thermostat_fan_only_on_since == datetime(2026, 4, 8, 7, 0, 0)
        assert coord._hvac_on_since is None
        coord._start_hvac_observation.assert_not_called()

    def test_restart_mid_heat_session_still_sets_hvac_on_since(self):
        """Regression guard: restart mid-heat must still arm _hvac_on_since and
        start a thermal observation, exactly as before this fix."""
        ClimateAdvisorCoordinator = _get_coordinator_class()
        coord = object.__new__(ClimateAdvisorCoordinator)
        coord._hvac_on_since = None
        coord._thermostat_fan_only_on_since = None
        coord._hvac_session_mode = None
        coord._start_hvac_observation = AsyncMock()

        climate_state = _make_state("heat", hvac_action="heating")

        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt:
            mock_dt.now.return_value = datetime(2026, 4, 8, 7, 0, 0)
            asyncio.run(ClimateAdvisorCoordinator._initialize_hvac_session_from_current_state(coord, climate_state))

        assert coord._hvac_session_mode == "heat"
        assert coord._hvac_on_since == datetime(2026, 4, 8, 7, 0, 0)
        assert coord._thermostat_fan_only_on_since is None
        coord._start_hvac_observation.assert_called_once_with("heat")


@pytest.fixture(autouse=True)
def _freeze_module_now(frozen_now):
    """Issue #1186: this file's intended clock, applied per test (was an import-time assignment)."""
    frozen_now(_frozen_now_value())
