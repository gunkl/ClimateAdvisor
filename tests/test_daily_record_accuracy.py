"""Tests for Issue #84 — Daily Record data accuracy fixes.

Covers two bugs fixed in coordinator.py:

Bug A: windows_opened was only set when a contact sensor opened WITHIN the exact
recommended time window.  The time-range guard was removed — now any contact
sensor open on a windows-recommended day earns credit.

Bug B: manual_overrides was incremented on every thermostat temperature change,
including integration-initiated ones.  Now gated by
``not automation_engine._temp_command_pending``.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch

# ── HA module stubs (must happen before importing climate_advisor) ──
if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

# Patch dt_util.now to return a fixed datetime so isoformat() calls are stable
from datetime import datetime

import pytest  # noqa: E402


def _frozen_now_value():
    return datetime(2026, 4, 5, 10, 0, 0)


from custom_components.climate_advisor.classifier import DayClassification  # noqa: E402
from custom_components.climate_advisor.day_record_live import DayRecordLive  # noqa: E402
from custom_components.climate_advisor.learning import DailyRecord  # noqa: E402
from tests.helpers.thermostat_steps import bind_thermostat_listener  # noqa: E402


def _get_coordinator_class():
    """Return the current ClimateAdvisorCoordinator class.

    test_occupancy.py deletes custom_components.climate_advisor.coordinator from
    sys.modules and re-imports it.  If we hold a module-level reference, our
    bound methods have stale __globals__ so patches on the new module don't apply.
    Always importing fresh via importlib ensures method __globals__ == patched module.
    """
    mod = importlib.import_module("custom_components.climate_advisor.coordinator")
    return mod.ClimateAdvisorCoordinator


# ---------------------------------------------------------------------------
# Helpers shared by both test classes
# ---------------------------------------------------------------------------

_SENSOR_ID = "binary_sensor.front_window"
_THERMOSTAT_ID = "climate.thermostat"

_PATCH_CALL_LATER = "custom_components.climate_advisor.coordinator.async_call_later"
_PATCH_CALLBACK = "custom_components.climate_advisor.coordinator.callback"


def _consume_coroutine(coro):
    """Close a coroutine to prevent 'never awaited' RuntimeWarning."""
    coro.close()


def _make_classification(**overrides):
    """Build a DayClassification bypassing __post_init__ validation."""
    c = object.__new__(DayClassification)
    defaults = {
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
        "windows_recommended": True,
        "window_open_time": None,
        "window_close_time": None,
        "setback_modifier": 0.0,
        "window_opportunity_morning": False,
        "window_opportunity_evening": False,
    }
    defaults.update(overrides)
    c.__dict__.update(defaults)
    return c


def _make_today_record(**overrides) -> DailyRecord:
    """Build a DailyRecord with sensible defaults."""
    kwargs = dict(date="2026-04-05", day_type="warm", trend_direction="stable")
    kwargs.update(overrides)
    return DailyRecord(**kwargs)


def _make_coordinator_stub(*, sensor_open: bool = True, classification=None):
    """Build a minimal coordinator-like object for testing _async_door_window_changed.

    Uses ``object.__new__`` (same pattern as test_startup_override.py) so we
    avoid running __init__ against mocked HA machinery.
    """
    hass = MagicMock()
    hass.services = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.async_create_task = MagicMock(side_effect=_consume_coroutine)

    ClimateAdvisorCoordinator = _get_coordinator_class()
    coord = object.__new__(ClimateAdvisorCoordinator)
    coord.hass = hass
    coord.config = {"sensor_debounce_seconds": 0}  # immediate debounce for tests

    # Automation engine — MagicMock (NOT AsyncMock) per project convention
    ae = MagicMock()
    ae._is_within_planned_window_period = MagicMock(return_value=False)
    ae.handle_door_window_open = AsyncMock()
    ae.handle_all_doors_windows_closed = AsyncMock()
    ae._temp_command_pending = False
    coord.automation_engine = ae

    coord._current_classification = classification
    windows_rec = bool(classification and classification.windows_recommended)
    coord.day_record.record = _make_today_record(windows_recommended=windows_rec)
    coord._resolved_sensors = [_SENSOR_ID]
    coord._door_open_timers = {}
    coord._door_open_timer_expiry = {}
    coord._async_save_state = AsyncMock()

    # _is_sensor_open reads hass.states — configure based on sensor_open param
    def _is_sensor_open(entity_id: str) -> bool:
        state = coord.hass.states.get(entity_id)
        if not state:
            return False
        return state.state == "on"

    coord._is_sensor_open = _is_sensor_open

    # Set sensor state
    mock_state = MagicMock()
    mock_state.state = "on" if sensor_open else "off"
    coord.hass.states.get = MagicMock(return_value=mock_state)

    # Bind the real method under test (use same class instance for correct __globals__)
    coord._async_door_window_changed = types.MethodType(ClimateAdvisorCoordinator._async_door_window_changed, coord)

    return coord


def _make_thermostat_coordinator_stub(*, temp_command_pending: bool = False):
    """Build a minimal coordinator-like object for testing _async_thermostat_changed."""
    hass = MagicMock()
    hass.services = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.async_create_task = MagicMock(side_effect=_consume_coroutine)

    ClimateAdvisorCoordinator = _get_coordinator_class()
    coord = object.__new__(ClimateAdvisorCoordinator)
    coord.hass = hass
    coord.config = {
        "climate_entity": _THERMOSTAT_ID,
        "weather_entity": "weather.forecast_home",
        "comfort_heat": 70,
        "comfort_cool": 75,
    }

    # Automation engine — MagicMock (NOT AsyncMock)
    ae = MagicMock()
    ae.is_paused_by_door = False
    ae._hvac_command_pending = False
    ae._manual_override_active = False
    ae._fan_command_pending = False
    ae._fan_override_active = False
    ae._fan_active = False
    ae._natural_vent_active = False
    ae._temp_command_pending = temp_command_pending
    ae._temp_command_time = None  # no recent temp command by default
    ae.handle_manual_override_during_pause = AsyncMock()
    ae.handle_manual_override = MagicMock()
    ae.handle_fan_manual_override = MagicMock()
    coord.automation_engine = ae

    coord._current_classification = _make_classification()
    coord.day_record.record = _make_today_record()
    coord._async_save_state = AsyncMock()

    # Helpers used inside _async_thermostat_changed
    coord._is_recent_hvac_command = MagicMock(return_value=False)
    coord._is_recent_temp_command = MagicMock(return_value=False)
    coord.fan.is_recent_command = MagicMock(return_value=False)
    coord._emit_event = MagicMock()
    coord.day_record._hvac_on_since = None
    coord._pre_heat_sample_buffer = []
    coord.day_record.flush_hvac_runtime = MagicMock()
    coord.observations.start_hvac = AsyncMock()
    coord.observations.end_hvac = AsyncMock()
    coord.observations.abandon = AsyncMock()
    coord.readings.indoor_temp = MagicMock(return_value=72.0)
    coord.readings.outdoor_temp = MagicMock(return_value=65.0)
    coord._startup_coalesce_active = False  # Bug 1 (Issue #321)

    # Bind the real method under test (use same class instance for correct __globals__)
    bind_thermostat_listener(coord, ClimateAdvisorCoordinator)

    return coord


def _make_event(data: dict) -> MagicMock:
    """Create a mock HA Event with the given data dict."""
    event = MagicMock()
    event.data = data
    return event


def _make_state(state_value: str, attributes: dict | None = None) -> MagicMock:
    """Create a mock HA state object."""
    s = MagicMock()
    s.state = state_value
    s.attributes = attributes or {}
    return s


def _run_door_window_open(coord, entity_id: str = _SENSOR_ID) -> None:
    """Trigger _async_door_window_changed for an open sensor and run the debounce.

    The coordinator uses async_call_later + a @callback-decorated closure.
    We patch both so the callback fires immediately, then run the resulting
    _do_debounce() coroutine synchronously.
    """
    event = _make_event(
        {
            "entity_id": entity_id,
            "new_state": _make_state("on"),
        }
    )

    captured_task: list = []

    def _capture_task(coro):
        """Capture _do_debounce; close immediate refresh coroutines to avoid RuntimeWarning."""
        if hasattr(coro, "__qualname__") and "_do_debounce" in coro.__qualname__:
            captured_task.append(coro)
        else:
            coro.close()

    coord.hass.async_create_task = MagicMock(side_effect=_capture_task)

    with (
        patch(_PATCH_CALL_LATER) as mock_call_later,
        patch(_PATCH_CALLBACK, side_effect=lambda fn: fn),
    ):
        mock_call_later.return_value = MagicMock()
        asyncio.run(coord._async_door_window_changed(event))
        # _debounce_expired callback was registered; call it now
        assert mock_call_later.call_count == 1, "async_call_later should be called once"
        debounce_callback = mock_call_later.call_args[0][2]
        debounce_callback(None)  # fires _do_debounce() via async_create_task

    # Run the captured _do_debounce coroutine
    assert len(captured_task) == 1, "_do_debounce() should have been scheduled once"
    asyncio.run(captured_task[0])


# ---------------------------------------------------------------------------
# Tests: windows_opened tracking (Bug A)
# ---------------------------------------------------------------------------


class TestWindowsOpenedTracking:
    """Bug A: windows_opened should be set whenever a sensor opens on a
    windows-recommended day, regardless of time-of-day.
    """

    def test_windows_opened_set_when_sensor_opens_during_recommended_day(self):
        """Sensor opens when windows_recommended=True — windows_opened becomes True."""
        classification = _make_classification(windows_recommended=True)
        coord = _make_coordinator_stub(sensor_open=True, classification=classification)
        coord.day_record.record.windows_opened = False

        _run_door_window_open(coord)

        assert coord.day_record.record.windows_opened is True
        assert coord.day_record.record.window_open_actual_time is not None

    def test_windows_opened_not_set_when_not_recommended(self):
        """Sensor opens but windows_recommended=False — windows_opened stays False."""
        classification = _make_classification(windows_recommended=False)
        coord = _make_coordinator_stub(sensor_open=True, classification=classification)
        coord.day_record.record.windows_recommended = False
        coord.day_record.record.windows_opened = False

        _run_door_window_open(coord)

        assert coord.day_record.record.windows_opened is False

    def test_windows_opened_only_set_once(self):
        """Two sensor opens on same day — windows_opened set once, first time wins."""
        classification = _make_classification(windows_recommended=True)
        coord = _make_coordinator_stub(sensor_open=True, classification=classification)
        coord.day_record.record.windows_opened = False

        _run_door_window_open(coord)

        first_time = coord.day_record.record.window_open_actual_time
        assert coord.day_record.record.windows_opened is True
        assert first_time is not None

        # Second open should not overwrite window_open_actual_time
        _run_door_window_open(coord)

        assert coord.day_record.record.windows_opened is True
        assert coord.day_record.record.window_open_actual_time == first_time

    def test_windows_opened_no_record(self):
        """Sensor opens but _today_record is None — no AttributeError raised."""
        classification = _make_classification(windows_recommended=True)
        coord = _make_coordinator_stub(sensor_open=True, classification=classification)
        coord.day_record.record = None  # simulate record not yet initialised

        # Should complete without raising
        _run_door_window_open(coord)

    def test_windows_opened_no_classification(self):
        """Sensor opens but _current_classification is None — no AttributeError raised."""
        coord = _make_coordinator_stub(sensor_open=True, classification=None)
        coord._current_classification = None
        coord._classification_fetched_at = None
        coord.day_record.record.windows_opened = False

        # Should complete without raising and NOT set windows_opened
        _run_door_window_open(coord)

        assert coord.day_record.record.windows_opened is False


# ---------------------------------------------------------------------------
# Tests: manual_overrides tracking (Bug B)
# ---------------------------------------------------------------------------


class TestManualOverridesTracking:
    """Bug B: manual_overrides should only increment when the user (not the
    integration) changes the thermostat setpoint temperature.
    """

    def test_manual_override_counted_when_user_changes_temp(self):
        """Temperature attribute changes with _temp_command_pending=False
        → manual_overrides incremented by 1.
        """
        coord = _make_thermostat_coordinator_stub(temp_command_pending=False)
        coord.day_record.record.manual_overrides = 0

        old_state = _make_state("cool", {"temperature": 72.0})
        new_state = _make_state("cool", {"temperature": 74.0})
        event = _make_event({"new_state": new_state, "old_state": old_state})

        asyncio.run(coord._async_thermostat_changed(event))

        assert coord.day_record.record.manual_overrides == 1

    def test_manual_override_not_counted_when_automation_changes_temp(self):
        """Same temperature change but _temp_command_pending=True
        → manual_overrides NOT incremented.
        """
        coord = _make_thermostat_coordinator_stub(temp_command_pending=True)
        coord.day_record.record.manual_overrides = 0

        old_state = _make_state("cool", {"temperature": 72.0})
        new_state = _make_state("cool", {"temperature": 74.0})
        event = _make_event({"new_state": new_state, "old_state": old_state})

        asyncio.run(coord._async_thermostat_changed(event))

        assert coord.day_record.record.manual_overrides == 0

    def test_manual_override_no_record(self):
        """Temperature changes but _today_record is None — no error raised."""
        coord = _make_thermostat_coordinator_stub(temp_command_pending=False)
        coord.day_record.record = None

        old_state = _make_state("cool", {"temperature": 72.0})
        new_state = _make_state("cool", {"temperature": 74.0})
        event = _make_event({"new_state": new_state, "old_state": old_state})

        # Should complete without raising
        asyncio.run(coord._async_thermostat_changed(event))

    def test_override_details_populated_on_manual_change(self):
        """override_details list gets one entry on a manual temperature change."""
        coord = _make_thermostat_coordinator_stub(temp_command_pending=False)
        coord.day_record.record.manual_overrides = 0
        coord.day_record.record.override_details = []

        old_state = _make_state("cool", {"temperature": 72.0})
        new_state = _make_state("cool", {"temperature": 75.0})
        event = _make_event({"new_state": new_state, "old_state": old_state})

        asyncio.run(coord._async_thermostat_changed(event))

        assert len(coord.day_record.record.override_details) == 1
        detail = coord.day_record.record.override_details[0]
        assert detail["old_temp"] == 72.0
        assert detail["new_temp"] == 75.0
        assert detail["direction"] == "up"
        assert detail["magnitude"] == 3.0

    def test_override_details_not_populated_on_automation_change(self):
        """override_details stays empty when _temp_command_pending=True."""
        coord = _make_thermostat_coordinator_stub(temp_command_pending=True)
        coord.day_record.record.manual_overrides = 0
        coord.day_record.record.override_details = []

        old_state = _make_state("cool", {"temperature": 72.0})
        new_state = _make_state("cool", {"temperature": 75.0})
        event = _make_event({"new_state": new_state, "old_state": old_state})

        asyncio.run(coord._async_thermostat_changed(event))

        assert coord.day_record.record.override_details == []

    def test_manual_override_count_matches_details_on_none_new_temp(self):
        """Issue #583: a None new_temp must not increment manual_overrides without
        a matching override_details entry — the counter and list must never diverge.
        """
        coord = _make_thermostat_coordinator_stub(temp_command_pending=False)
        coord.day_record.record.manual_overrides = 0
        coord.day_record.record.override_details = []

        old_state = _make_state("cool", {"temperature": 72.0})
        new_state = _make_state("cool", {"temperature": None})
        event = _make_event({"new_state": new_state, "old_state": old_state})

        asyncio.run(coord._async_thermostat_changed(event))

        assert coord.day_record.record.manual_overrides == len(coord.day_record.record.override_details)
        assert coord.day_record.record.manual_overrides == 0

    def test_manual_override_count_matches_details_on_none_old_temp(self):
        """Issue #583: same invariant when old_temp (rather than new_temp) is None."""
        coord = _make_thermostat_coordinator_stub(temp_command_pending=False)
        coord.day_record.record.manual_overrides = 0
        coord.day_record.record.override_details = []

        old_state = _make_state("cool", {"temperature": None})
        new_state = _make_state("cool", {"temperature": 72.0})
        event = _make_event({"new_state": new_state, "old_state": old_state})

        asyncio.run(coord._async_thermostat_changed(event))

        assert coord.day_record.record.manual_overrides == len(coord.day_record.record.override_details)
        assert coord.day_record.record.manual_overrides == 0


# ---------------------------------------------------------------------------
# TestDailyRecordBriefingPreservation — Issue #176
# ---------------------------------------------------------------------------


class TestDailyRecordBriefingPreservation:
    """Accumulated DailyRecord counters must survive the briefing send re-firing.

    Regression for Issue #176: after an HA restart mid-day, async_restore_state()
    correctly restores _today_record, but the briefing send then unconditionally
    created a fresh DailyRecord with all counters at zero. The fix preserves same-day
    accumulated fields when the record's date matches today.
    """

    def test_daily_record_survives_briefing_after_restart(self):
        """Counters accumulated before restart are preserved when briefing fires again.

        Scenario: HA restarts with hvac_runtime_minutes=19.8 already in _today_record.
        the briefing send fires on the same calendar day. The new record must
        keep the accumulated counters rather than resetting to zero.
        """
        ClimateAdvisorCoordinator = _get_coordinator_class()
        coord = object.__new__(ClimateAdvisorCoordinator)

        hass = MagicMock()
        hass.services = MagicMock()
        hass.services.async_call = AsyncMock()
        hass.async_create_task = MagicMock(side_effect=_consume_coroutine)
        hass.async_add_executor_job = AsyncMock(side_effect=lambda fn: fn())
        coord.hass = hass

        # Pre-restart accumulated record — date matches patched dt_util.now() "2026-04-05"
        coord.day_record.record = _make_today_record(
            date="2026-04-05",
            hvac_runtime_minutes=19.8,
            manual_overrides=3,
            comfort_violations_minutes=12.0,
        )

        # Coordinator state
        coord.briefing._sent_today = False
        coord._automation_enabled = False  # exits early after DailyRecord creation
        coord._current_classification = None
        coord._classification_fetched_at = None
        coord._occupancy_mode = "home"
        coord.predictions.last_predicted_indoor = []
        coord.briefing._full = ""
        coord.briefing._short = ""
        coord.briefing._day_type = None
        coord.predictions.solar_phase_offset = 0.0
        coord.config = {
            "learning_enabled": False,
            "push_briefing": False,
            "email_briefing": False,
            "notify_service": "notify.test",
        }

        ae = MagicMock()
        ae.apply_classification = AsyncMock()
        ae._natural_vent_active = False
        ae._fan_override_active = False
        coord.automation_engine = ae

        learning = MagicMock()
        learning.get_thermal_model = MagicMock(return_value={})
        learning.generate_suggestions = MagicMock(return_value=[])
        learning.get_last_suggestion_keys = MagicMock(return_value=[])
        coord.learning = learning

        coord.weather.async_snapshot = AsyncMock(return_value=MagicMock(current_outdoor_temp=65.0))
        coord.weather._fetch_hourly = AsyncMock(return_value=[])
        coord.window_advice.apply_outdoor_gate = MagicMock()
        coord.briefing.build_text = MagicMock(return_value=("briefing text", "short"))
        coord.observations.learning_health = MagicMock(return_value={})
        coord.readings.indoor_temp = MagicMock(return_value=72.0)
        coord._async_save_state = AsyncMock()

        cls = _make_classification()
        _fake_now = datetime(2026, 4, 5, 10, 0, 0)

        with (
            patch("custom_components.climate_advisor.coordinator.classify_day", return_value=cls),
            patch("custom_components.climate_advisor.predictions_live._build_predicted_indoor_future", return_value=[]),
            patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt_util,
            patch("custom_components.climate_advisor.predictions_live.dt_util", mock_dt_util),
        ):
            mock_dt_util.now.return_value = _fake_now
            asyncio.run(coord.briefing.send(_fake_now))

        assert coord.day_record.record.hvac_runtime_minutes == 19.8, (
            f"hvac_runtime_minutes was reset to {coord.day_record.record.hvac_runtime_minutes} "
            "(expected 19.8 — DailyRecord not preserving accumulated counters after restart)"
        )
        assert coord.day_record.record.manual_overrides == 3
        assert coord.day_record.record.comfort_violations_minutes == 12.0

    def test_briefing_starts_fresh_on_new_day(self):
        """When _today_record.date != today, counters are NOT carried over (next-day reset)."""
        ClimateAdvisorCoordinator = _get_coordinator_class()
        coord = object.__new__(ClimateAdvisorCoordinator)

        hass = MagicMock()
        hass.services = MagicMock()
        hass.services.async_call = AsyncMock()
        hass.async_create_task = MagicMock(side_effect=_consume_coroutine)
        hass.async_add_executor_job = AsyncMock(side_effect=lambda fn: fn())
        coord.hass = hass

        # Yesterday's record — different date
        coord.day_record.record = _make_today_record(
            date="2026-04-04",  # yesterday; dt_util.now() returns 2026-04-05
            hvac_runtime_minutes=95.0,
            manual_overrides=5,
        )

        coord.briefing._sent_today = False
        coord._automation_enabled = False
        coord._current_classification = None
        coord._classification_fetched_at = None
        coord._occupancy_mode = "home"
        coord.predictions.last_predicted_indoor = []
        coord.briefing._full = ""
        coord.briefing._short = ""
        coord.briefing._day_type = None
        coord.predictions.solar_phase_offset = 0.0
        coord.config = {
            "learning_enabled": False,
            "push_briefing": False,
            "email_briefing": False,
            "notify_service": "notify.test",
        }

        ae = MagicMock()
        ae.apply_classification = AsyncMock()
        ae._natural_vent_active = False
        ae._fan_override_active = False
        coord.automation_engine = ae

        learning = MagicMock()
        learning.get_thermal_model = MagicMock(return_value={})
        learning.generate_suggestions = MagicMock(return_value=[])
        learning.get_last_suggestion_keys = MagicMock(return_value=[])
        coord.learning = learning

        coord.weather.async_snapshot = AsyncMock(return_value=MagicMock(current_outdoor_temp=65.0))
        coord.weather._fetch_hourly = AsyncMock(return_value=[])
        coord.window_advice.apply_outdoor_gate = MagicMock()
        coord.briefing.build_text = MagicMock(return_value=("briefing text", "short"))
        coord.observations.learning_health = MagicMock(return_value={})
        coord.readings.indoor_temp = MagicMock(return_value=72.0)
        coord._async_save_state = AsyncMock()

        cls = _make_classification()
        _fake_now = datetime(2026, 4, 5, 10, 0, 0)

        with (
            patch("custom_components.climate_advisor.coordinator.classify_day", return_value=cls),
            patch("custom_components.climate_advisor.predictions_live._build_predicted_indoor_future", return_value=[]),
            patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt_util,
            patch("custom_components.climate_advisor.predictions_live.dt_util", mock_dt_util),
        ):
            mock_dt_util.now.return_value = _fake_now
            asyncio.run(coord.briefing.send(_fake_now))

        # Yesterday's counters must NOT carry over — fresh day
        assert coord.day_record.record.hvac_runtime_minutes == 0.0
        assert coord.day_record.record.manual_overrides == 0


# ---------------------------------------------------------------------------
# TestEnsureTodayRecord — Issue #602
# ---------------------------------------------------------------------------


class TestEnsureTodayRecord:
    """_ensure_today_record() must be idempotent within a day and roll over correctly
    across a date change — it's now called every ~30-min regular classification cycle,
    not just once daily from the briefing send, so repeated same-day calls must
    never reset accumulated counters.
    """

    def _make_coord(self, *, today_record=None):
        ClimateAdvisorCoordinator = _get_coordinator_class()
        coord = object.__new__(ClimateAdvisorCoordinator)
        coord.day_record = DayRecordLive(coord)
        coord.day_record.record = today_record
        coord.config = {"learning_enabled": False}
        return coord

    def test_creates_record_when_none(self):
        coord = self._make_coord(today_record=None)
        cls = _make_classification(day_type="hot", hvac_mode="cool")
        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt_util:
            mock_dt_util.now.return_value = datetime(2026, 4, 5, 0, 30, 0)
            coord.day_record.ensure(cls)
        assert coord.day_record.record is not None
        assert coord.day_record.record.date == "2026-04-05"
        assert coord.day_record.record.day_type == "hot"

    def test_repeated_same_day_calls_do_not_reset_counters(self):
        """Simulates two 30-min regular cycles on the same day — accumulated
        counters between calls must survive, matching Issue #176's existing
        briefing-preservation guarantee."""
        coord = self._make_coord(
            today_record=_make_today_record(
                date="2026-04-05",
                hvac_runtime_minutes=19.8,
                manual_overrides=3,
                comfort_violations_minutes=12.0,
                windows_opened=True,
            )
        )
        cls = _make_classification(day_type="warm", hvac_mode="cool")
        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt_util:
            mock_dt_util.now.return_value = datetime(2026, 4, 5, 10, 0, 0)
            coord.day_record.ensure(cls)
        # Same-day call must be a true no-op — same object, nothing rebuilt.
        assert coord.day_record.record.hvac_runtime_minutes == 19.8
        assert coord.day_record.record.manual_overrides == 3
        assert coord.day_record.record.comfort_violations_minutes == 12.0
        assert coord.day_record.record.windows_opened is True

    def test_rolls_over_on_new_day_preserving_no_counters(self):
        coord = self._make_coord(
            today_record=_make_today_record(
                date="2026-04-04",  # yesterday
                hvac_runtime_minutes=95.0,
                manual_overrides=5,
            )
        )
        cls = _make_classification(day_type="mild", hvac_mode="off")
        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt_util:
            mock_dt_util.now.return_value = datetime(2026, 4, 5, 0, 30, 0)
            coord.day_record.ensure(cls)
        assert coord.day_record.record.date == "2026-04-05"
        assert coord.day_record.record.day_type == "mild"
        assert coord.day_record.record.hvac_runtime_minutes == 0.0
        assert coord.day_record.record.manual_overrides == 0

    def test_idempotent_across_many_calls_same_day(self):
        """Regression guard: calling day_record.ensure() many times in one day
        (mirroring ~48 real 30-min cycles) must never reset counters — this is the
        exact failure mode that would silently reintroduce Issue #176 at 30-min
        cadence instead of once-daily."""
        coord = self._make_coord(today_record=None)
        cls = _make_classification(day_type="hot", hvac_mode="cool")
        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt_util:
            mock_dt_util.now.return_value = datetime(2026, 4, 5, 0, 30, 0)
            coord.day_record.ensure(cls)
            coord.day_record.record.manual_overrides = 2
            coord.day_record.record.hvac_runtime_minutes = 45.0
            for _ in range(10):
                coord.day_record.ensure(cls)
        assert coord.day_record.record.manual_overrides == 2
        assert coord.day_record.record.hvac_runtime_minutes == 45.0


# ---------------------------------------------------------------------------
# TestIssue912ThermostatFanOnlyRuntimeField — DailyRecord persistence
# ---------------------------------------------------------------------------


class TestIssue912ThermostatFanOnlyRuntimeField:
    """New DailyRecord field must round-trip through persistence and default
    safely for records saved before this field existed (Issue #912)."""

    def test_field_persists_through_asdict_and_reconstruction(self):
        """Full dataclass round-trip: asdict() -> DailyRecord(**dict) must
        preserve the new field exactly, same as every other DailyRecord field."""
        from dataclasses import asdict

        record = _make_today_record(thermostat_fan_only_runtime_minutes=123.4)
        record_data = asdict(record)
        assert record_data["thermostat_fan_only_runtime_minutes"] == 123.4

        reloaded = DailyRecord(**record_data)
        assert reloaded.thermostat_fan_only_runtime_minutes == 123.4

    def test_legacy_record_dict_missing_key_defaults_to_zero(self):
        """A record dict persisted before Issue #912 (no such key at all) must
        still construct cleanly, defaulting the new field to 0.0 — no migration
        step is required since DailyRecord is a plain @dataclass with a default
        on every field."""
        from dataclasses import asdict

        legacy_record = _make_today_record(hvac_runtime_minutes=45.0)
        legacy_data = asdict(legacy_record)
        assert "thermostat_fan_only_runtime_minutes" in legacy_data  # sanity: field exists in current schema
        del legacy_data["thermostat_fan_only_runtime_minutes"]  # simulate a pre-Issue-912 persisted record

        reloaded = DailyRecord(**legacy_data)
        assert reloaded.thermostat_fan_only_runtime_minutes == 0.0
        assert reloaded.hvac_runtime_minutes == 45.0

    def test_ensure_today_record_rollover_resets_fan_only_runtime_on_new_day(self):
        """Regression guard mirroring test_rolls_over_on_new_day_preserving_no_counters:
        a genuine day rollover must start the new field at 0.0 too, not carry
        yesterday's fan-only runtime into a fresh day."""
        ClimateAdvisorCoordinator = _get_coordinator_class()
        coord = object.__new__(ClimateAdvisorCoordinator)
        coord.day_record = DayRecordLive(coord)
        coord.day_record.record = _make_today_record(
            date="2026-04-04",  # yesterday
            hvac_runtime_minutes=10.0,
            thermostat_fan_only_runtime_minutes=402.0,
        )
        coord.config = {"learning_enabled": False}

        cls = _make_classification(day_type="mild", hvac_mode="off")
        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt_util:
            mock_dt_util.now.return_value = datetime(2026, 4, 5, 0, 30, 0)
            coord.day_record.ensure(cls)

        assert coord.day_record.record.date == "2026-04-05"
        assert coord.day_record.record.thermostat_fan_only_runtime_minutes == 0.0
        assert coord.day_record.record.hvac_runtime_minutes == 0.0


@pytest.fixture(autouse=True)
def _freeze_module_now(frozen_now):
    """Issue #1186: this file's intended clock, applied per test (was an import-time assignment)."""
    frozen_now(_frozen_now_value())


class TestEstimatedLowNotRecorded:
    """Issue #1211: a forecast low that is only the (outdoor - 15) stand-in must never reach
    the learning record, where it would train the weather bias."""

    def _record_for(self, **cls_kwargs):
        ClimateAdvisorCoordinator = _get_coordinator_class()
        coord = object.__new__(ClimateAdvisorCoordinator)
        coord.day_record = DayRecordLive(coord)
        coord.day_record.record = None
        coord.config = {"learning_enabled": True}
        cls = _make_classification(day_type="mild", hvac_mode="off", today_low=50.0, **cls_kwargs)
        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt_util:
            mock_dt_util.now.return_value = datetime(2026, 4, 5, 8, 0, 0)
            coord.day_record.ensure(cls)
        return coord.day_record.record

    def test_real_low_is_recorded(self):
        assert self._record_for().forecast_low_f == 50.0

    def test_estimated_low_is_not_recorded(self):
        record = self._record_for(low_is_estimated=True)
        assert record.forecast_low_f is None
        assert record.forecast_high_f is not None  # the high is still a real forecast


class TestRecordWindowsFlagIsAnyTimeToday:
    """Issue #1211 (O5): the record's windows_recommended means "recommended at any point today"."""

    def _coord(self, record):
        ClimateAdvisorCoordinator = _get_coordinator_class()
        coord = object.__new__(ClimateAdvisorCoordinator)
        coord.day_record = DayRecordLive(coord)
        coord.day_record.record = record
        coord.config = {"learning_enabled": False}
        return coord

    def _call(self, coord, windows_recommended):
        cls = _make_classification(day_type="mild", hvac_mode="off", windows_recommended=windows_recommended)
        with patch("custom_components.climate_advisor.coordinator.dt_util") as mock_dt_util:
            mock_dt_util.now.return_value = datetime(2026, 4, 5, 13, 0, 0)
            coord.day_record.ensure(cls)

    def test_later_recommendation_turns_the_flag_on(self):
        coord = self._coord(_make_today_record(date="2026-04-05", windows_recommended=False))
        self._call(coord, True)
        assert coord.day_record.record.windows_recommended is True

    def test_flag_never_turns_back_off(self):
        coord = self._coord(_make_today_record(date="2026-04-05", windows_recommended=True))
        self._call(coord, False)
        assert coord.day_record.record.windows_recommended is True
