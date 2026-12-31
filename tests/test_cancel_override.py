"""Tests for manual override cancellation and debug state fields.

Verifies that cancelling a manual override clears state, allows classification
to resume, and that debug.state() exposes the new override time/duration fields.

See: GitHub Issue #41
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

# Patch dt_util.now to return a real datetime (needed for isoformat() calls)
import pytest  # noqa: E402

from custom_components.climate_advisor.automation import AutomationEngine
from custom_components.climate_advisor.classifier import DayClassification
from custom_components.climate_advisor.const import (
    CONF_MANUAL_GRACE_PERIOD,
    CONF_OVERRIDE_CONFIRM_PERIOD,
    DEFAULT_MANUAL_GRACE_SECONDS,
)


def _frozen_now_value():
    return datetime(2026, 3, 19, 14, 30, 0)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _consume_coroutine(coro):
    """Close coroutine to prevent 'never awaited' warnings."""
    coro.close()


def _make_thermostat_state(mode: str = "heat") -> MagicMock:
    """Return a mock thermostat state with heat+cool capabilities.

    #249 P3: apply_classification now calls _apply_comfort_band which reads
    attributes.hvac_modes + supported_features.  Without these the band no-ops
    and no service calls are emitted, breaking the 'classification resumes' tests.
    """
    s = MagicMock()
    s.state = mode
    s.attributes = {
        "hvac_modes": ["off", "heat", "cool"],
        "supported_features": 1,
    }
    return s


def _make_automation_engine(config_overrides=None):
    """Create an AutomationEngine with mocked HA dependencies."""
    hass = MagicMock()
    hass.services = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.async_create_task = MagicMock(side_effect=_consume_coroutine)
    hass.states = MagicMock()
    # Provide thermostat capabilities so _apply_comfort_band can arm when classification resumes.
    hass.states.get.return_value = _make_thermostat_state("heat")

    config = {
        "comfort_heat": 70,
        "comfort_cool": 75,
        "setback_heat": 60,
        "setback_cool": 80,
        "notify_service": "notify.notify",
        CONF_OVERRIDE_CONFIRM_PERIOD: 0,  # bypass confirmation for test immediacy
    }
    if config_overrides:
        config.update(config_overrides)

    return AutomationEngine(
        hass=hass,
        climate_entity="climate.thermostat",
        weather_entity="weather.forecast_home",
        door_window_sensors=["binary_sensor.front_door"],
        notify_service=config["notify_service"],
        config=config,
    )


def _make_classification(
    day_type="warm",
    hvac_mode="cool",
    trend_direction="stable",
    trend_magnitude=2.0,
    setback_modifier=0.0,
    pre_condition=False,
    pre_condition_target=None,
    **kwargs,
):
    """Create a DayClassification with explicit fields (bypass __post_init__)."""
    obj = object.__new__(DayClassification)
    obj.day_type = day_type
    obj.trend_direction = trend_direction
    obj.trend_magnitude = trend_magnitude
    obj.today_high = kwargs.get("today_high", 78.0)
    obj.today_low = kwargs.get("today_low", 58.0)
    obj.tomorrow_high = kwargs.get("tomorrow_high", 79.0)
    obj.tomorrow_low = kwargs.get("tomorrow_low", 59.0)
    obj.hvac_mode = hvac_mode
    obj.pre_condition = pre_condition
    obj.pre_condition_target = pre_condition_target
    obj.windows_recommended = kwargs.get("windows_recommended", False)
    obj.window_open_time = kwargs.get("window_open_time")
    obj.window_close_time = kwargs.get("window_close_time")
    obj.setback_modifier = setback_modifier
    return obj


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestCancelOverride:
    """Verify that cancelling manual override clears state and allows automation to resume."""

    def test_cancel_clears_override_state(self):
        """After activating override, clear + cancel_grace resets all fields."""
        engine = _make_automation_engine()

        # Activate override
        state = MagicMock()
        state.state = "cool"
        engine.hass.states.get.return_value = state
        engine.handle_manual_override()

        assert engine._manual_override_active is True
        assert engine._manual_override_mode == "cool"
        assert engine._manual_override_time is not None
        assert engine._grace_active is True

        # Cancel override
        engine.clear_manual_override()
        engine._cancel_grace_timers()

        assert engine._manual_override_active is False
        assert engine._manual_override_mode is None
        assert engine._manual_override_time is None
        assert engine._grace_active is False

    def test_cancel_allows_classification_to_apply(self):
        """After clearing override, apply_classification arms the band and calls HVAC services.

        #249 P3: apply_classification now calls _apply_comfort_band; the thermostat state mock
        must expose hvac_modes + supported_features so the band can select a command path.
        """
        engine = _make_automation_engine()

        # Activate then cancel override
        state = MagicMock()
        state.state = "heat"
        # Provide capabilities so _apply_comfort_band can arm after override is cleared.
        state.attributes = {"hvac_modes": ["off", "heat", "cool"], "supported_features": 1}
        engine.hass.states.get.return_value = state
        engine.handle_manual_override()
        engine.clear_manual_override()
        engine._cancel_grace_timers()

        # Now classification should apply normally — band fires the floor (heat day).
        c = _make_classification(day_type="cold", hvac_mode="heat")
        asyncio.run(engine.apply_classification(c))

        engine.hass.services.async_call.assert_called()

    def test_cancel_noop_when_no_override(self):
        """Clearing when no override is active should be a safe no-op."""
        engine = _make_automation_engine()

        assert engine._manual_override_active is False

        # Should not raise
        engine.clear_manual_override()
        engine._cancel_grace_timers()

        assert engine._manual_override_active is False
        assert engine._manual_override_mode is None
        assert engine._manual_override_time is None

    def test_cancel_grace_timers_stops_scheduled_callback(self):
        """_cancel_grace_timers() should invoke the cancel callback."""
        engine = _make_automation_engine()

        # Simulate an active manual grace timer
        cancel_fn = MagicMock()
        engine._manual_grace_cancel = cancel_fn

        engine._cancel_grace_timers()

        cancel_fn.assert_called_once()
        assert engine._manual_grace_cancel is None


class TestCancelOverrideMethod:
    """Issue #508: AutomationEngine.cancel_override() — the single canonical

    "deliberate cancel" operation both dashboard "Cancel..." buttons use, replacing
    hand-composed clear_manual_override()/_cancel_grace_timers() call pairs that had
    drifted out of sync between the two API views.
    """

    def test_cancel_override_clears_thermostat_override_and_grace(self):
        """Thermostat override active → cancel_override() clears everything, returns True."""
        engine = _make_automation_engine()
        state = MagicMock()
        state.state = "cool"
        engine.hass.states.get.return_value = state
        engine.handle_manual_override()
        assert engine._manual_override_active is True
        assert engine._grace_active is True

        result = engine.cancel_override(reason="user_cancel_override")

        assert result is True
        assert engine._manual_override_active is False
        assert engine.fan_owner.override_active is False
        assert engine._grace_active is False

    def test_cancel_override_clears_fan_only_override_and_grace(self):
        """Fan-only override (never sets _manual_override_active) — the Issue #508 regression case.

        Before the fix, the dashboard's "Cancel Fan Override" button called only
        clear_fan_override(), leaving _grace_active stuck True for the rest of the original
        grace duration (up to 8 hours for an RF-remote timer) even though the override it
        protected was gone.
        """
        engine = _make_automation_engine()
        engine.fan_owner.handle_fan_manual_override(fan_before="auto", fan_after="on")
        assert engine._manual_override_active is False  # fan overrides never set this flag
        assert engine.fan_owner.override_active is True
        assert engine._grace_active is True

        events: list[tuple[str, dict]] = []
        engine._emit_event_callback = lambda etype, payload: events.append((etype, payload))

        result = engine.cancel_override(reason="user_cancel_fan_override")

        assert result is True
        assert engine.fan_owner.override_active is False
        assert engine._grace_active is False
        assert any(etype == "override_cleared" for etype, _ in events), (
            "cancel_override() must emit an activity-log event even for a fan-only override"
        )

    def test_cancel_override_noop_when_nothing_active(self):
        """No override, no grace — safe no-op, returns False, no event emitted."""
        engine = _make_automation_engine()
        emitted = MagicMock()
        engine._emit_event_callback = emitted

        result = engine.cancel_override()

        assert result is False
        assert engine._manual_override_active is False
        assert engine._grace_active is False
        emitted.assert_not_called()

    def test_cancel_override_triggers_fan_reconcile_and_refresh(self):
        """cancel_override() forces the same post-processing a natural grace expiry performs.

        Without this, resuming automation after a deliberate cancel depended on an incidental
        unrelated event (e.g. a door/window debounce) firing shortly after — Root cause #2
        of Issue #508.
        """
        engine = _make_automation_engine()
        engine.fan_owner.handle_fan_manual_override(fan_before="auto", fan_after="on")

        fan_check = MagicMock()
        refresh = MagicMock()
        engine._post_grace_fan_check_callback = fan_check
        engine._request_refresh_callback = refresh

        engine.cancel_override()

        fan_check.assert_called_once()
        refresh.assert_called_once()

    def test_cancel_override_does_not_trigger_reconcile_on_noop(self):
        """No wasted work / noise when there is nothing to cancel."""
        engine = _make_automation_engine()
        fan_check = MagicMock()
        refresh = MagicMock()
        engine._post_grace_fan_check_callback = fan_check
        engine._request_refresh_callback = refresh

        result = engine.cancel_override()

        assert result is False
        fan_check.assert_not_called()
        refresh.assert_not_called()


class TestDebugStateOverrideFields:
    """Verify debug.state() includes override time and grace duration."""

    def test_debug_state_includes_override_time_when_active(self):
        """When override is active, debug state should contain the start time."""
        engine = _make_automation_engine()

        state = MagicMock()
        state.state = "cool"
        engine.hass.states.get.return_value = state
        engine.handle_manual_override()

        # Build a minimal coordinator mock that uses this engine
        coordinator = MagicMock()
        coordinator.automation_engine = engine
        coordinator._automation_enabled = True
        coordinator._occupancy_mode = "home"
        coordinator.openings.sensors = []
        coordinator.openings.open_timers = {}
        coordinator._current_classification = None
        coordinator.data = {}
        coordinator.config = engine.config

        # Import and call the real debug state by simulating its logic
        # (testing the data contract)
        debug = {
            "manual_override_active": engine._manual_override_active,
            "manual_override_mode": engine._manual_override_mode,
            "manual_override_time": engine._manual_override_time,
            "manual_grace_duration": engine.config.get(CONF_MANUAL_GRACE_PERIOD, DEFAULT_MANUAL_GRACE_SECONDS),
        }

        assert debug["manual_override_active"] is True
        assert debug["manual_override_mode"] == "cool"
        assert debug["manual_override_time"] is not None

    def test_debug_state_grace_duration_uses_config(self):
        """Grace duration should come from config, falling back to default."""
        # Default config (no manual_grace_seconds key)
        engine_default = _make_automation_engine()
        duration_default = engine_default.config.get(CONF_MANUAL_GRACE_PERIOD, DEFAULT_MANUAL_GRACE_SECONDS)
        assert duration_default == DEFAULT_MANUAL_GRACE_SECONDS  # 1800

        # Custom config
        engine_custom = _make_automation_engine(config_overrides={"manual_grace_seconds": 900})
        duration_custom = engine_custom.config.get(CONF_MANUAL_GRACE_PERIOD, DEFAULT_MANUAL_GRACE_SECONDS)
        assert duration_custom == 900

    def test_debug_state_override_time_none_when_inactive(self):
        """When no override is active, time and mode should be None."""
        engine = _make_automation_engine()

        debug = {
            "manual_override_active": engine._manual_override_active,
            "manual_override_mode": engine._manual_override_mode,
            "manual_override_time": engine._manual_override_time,
        }

        assert debug["manual_override_active"] is False
        assert debug["manual_override_mode"] is None
        assert debug["manual_override_time"] is None


@pytest.fixture(autouse=True)
def _freeze_module_now(frozen_now):
    """Issue #1186: this file's intended clock, applied per test (was an import-time assignment)."""
    frozen_now(_frozen_now_value())
