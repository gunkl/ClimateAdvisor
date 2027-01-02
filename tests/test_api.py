"""Tests for the Climate Advisor REST API module."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.climate_advisor.api import (
    API_VIEWS,
    _get_coordinator,
)
from custom_components.climate_advisor.briefing_live import BriefingLive
from custom_components.climate_advisor.const import (
    API_AUTOMATION_STATE,
    API_BRIEFING,
    API_CANCEL_OVERRIDE,
    API_CHART_DATA,
    API_CONFIG,
    API_FORCE_RECLASSIFY,
    API_LEARNING,
    API_RESPOND_SUGGESTION,
    API_SEND_BRIEFING,
    API_STATUS,
    API_TOGGLE_AUTOMATION,
    ATTR_CURRENT_SETPOINT,
    ATTR_DAY_TYPE,
    ATTR_TREND,
    ATTR_TREND_MAGNITUDE,
    CONF_AUTOMATION_GRACE_PERIOD,
    CONF_BACKUP_TAKEOVER_DELAY,
    CONF_MANUAL_GRACE_PERIOD,
    CONF_OVERRIDE_CONFIRM_PERIOD,
    CONF_SENSOR_DEBOUNCE,
    CONF_WELCOME_HOME_DEBOUNCE,
    CONFIG_METADATA,
    DEFAULT_AUTOMATION_GRACE_SECONDS,
    DEFAULT_MANUAL_GRACE_SECONDS,
    DEFAULT_OVERRIDE_CONFIRM_SECONDS,
    DEFAULT_SENSOR_DEBOUNCE_SECONDS,
    DEFAULT_WELCOME_HOME_DEBOUNCE_SECONDS,
)
from custom_components.climate_advisor.engine_inputs import TouAvWindow  # noqa: E402
from custom_components.climate_advisor.learning import DailyRecord
from tools.sim_harness.ha_stubs import set_loaded_zones


def _make_request(entry_id: str | None = None) -> MagicMock:
    """Build a minimal fake aiohttp request with an optional entry_id query param."""
    request = MagicMock()
    request.query = {"entry_id": entry_id} if entry_id else {}
    return request


class TestGetCoordinator:
    """Tests for _get_coordinator helper.

    Issue #796 Gap 4: _get_coordinator() now resolves per-request via an
    optional entry_id query param (see zone_registry.py for the underlying
    resolution logic exercised more fully in test_zone_registry.py and
    test_api_multi_zone.py). These three tests cover the pre-existing
    single-zone/no-zone behavior, updated only for the new request argument —
    the backward-compat guarantee is that absent entry_id, single-zone
    behavior is unchanged.

    Issue #885: _get_coordinator() now returns (coordinator, ambiguous_refused)
    instead of a bare coordinator, to centralize ambiguous-zone handling (see
    test_api_multi_zone.py's TestAmbiguousZonePostRefusal for that behavior).
    None of these three single-zone/zero-zone cases are ever ambiguous, so
    ambiguous_refused is always False here — only the tuple shape changed.
    """

    def test_returns_coordinator_when_loaded(self):
        coord = MagicMock()
        hass = MagicMock()
        set_loaded_zones(hass, {"entry_1": coord})
        coordinator, ambiguous_refused = _get_coordinator(hass, _make_request())
        assert coordinator is coord
        assert ambiguous_refused is False

    def test_returns_none_when_not_loaded(self):
        hass = MagicMock()
        hass.data = {}
        coordinator, ambiguous_refused = _get_coordinator(hass, _make_request())
        assert coordinator is None
        assert ambiguous_refused is False

    def test_returns_none_when_domain_empty(self):
        hass = MagicMock()
        set_loaded_zones(hass, {})
        coordinator, ambiguous_refused = _get_coordinator(hass, _make_request())
        assert coordinator is None
        assert ambiguous_refused is False


class TestAPIConstants:
    """Test that API path constants are properly defined."""

    def test_all_paths_under_base(self):
        paths = [
            API_STATUS,
            API_BRIEFING,
            API_CHART_DATA,
            API_AUTOMATION_STATE,
            API_LEARNING,
            API_FORCE_RECLASSIFY,
            API_SEND_BRIEFING,
            API_RESPOND_SUGGESTION,
            API_CONFIG,
            API_CANCEL_OVERRIDE,
            API_TOGGLE_AUTOMATION,
        ]
        for path in paths:
            assert path.startswith("/api/climate_advisor/"), f"{path} has wrong prefix"

    def test_paths_are_unique(self):
        paths = [
            API_STATUS,
            API_BRIEFING,
            API_CHART_DATA,
            API_AUTOMATION_STATE,
            API_LEARNING,
            API_FORCE_RECLASSIFY,
            API_SEND_BRIEFING,
            API_RESPOND_SUGGESTION,
            API_CONFIG,
            API_CANCEL_OVERRIDE,
            API_TOGGLE_AUTOMATION,
        ]
        assert len(paths) == len(set(paths))


class TestAPIViewList:
    """Test the API_VIEWS registry."""

    def test_correct_count(self):
        # Issue #1230 R1: + PredictionAccuracyView; R3b: + TimelineView; R6: + NightStrategyView; #1336: + AILimits;
        # #1353: + RoomsView; #2179: + DiagnosticsView
        assert len(API_VIEWS) == 27

    def test_all_are_callable(self):
        for view_cls in API_VIEWS:
            assert callable(view_cls)


class TestCoordinatorDataContract:
    """Test that the data contract between coordinator and API is correct."""

    def test_status_data_fields(self):
        """API status view expects these keys in coordinator.data."""
        required_keys = [
            ATTR_DAY_TYPE,
            "trend_direction",
            "trend_magnitude",
            "automation_status",
            "compliance_score",
            "next_human_action",
        ]
        coord_data = {
            ATTR_DAY_TYPE: "warm",
            "trend_direction": "stable",
            "trend_magnitude": 2.5,
            "automation_status": "active",
            "compliance_score": 0.92,
            "next_human_action": "Open windows at 08:00 AM",
        }
        for key in required_keys:
            assert key in coord_data

    def test_chart_data_structure(self):
        """Chart data should have all expected series."""
        chart_data = {
            # predicted_outdoor removed — now consumed from state_log.pred_outdoor (historical)
            # and forecast_outdoor (future), merged in the frontend
            "predicted_indoor": [{"ts": "2026-03-18T08:00:00+00:00", "temp": 70.0}],
            "forecast_outdoor": [{"ts": "2026-03-18T08:00:00+00:00", "temp": 60.0}],
            "actual_outdoor": [{"time": "2026-03-18T08:00:00", "temp": 62.0}],
            "actual_indoor": [{"time": "2026-03-18T08:00:00", "temp": 70.0}],
            "current_hour": 14.5,
        }
        assert "predicted_indoor" in chart_data
        assert "forecast_outdoor" in chart_data
        assert "actual_outdoor" in chart_data
        assert "actual_indoor" in chart_data
        assert "current_hour" in chart_data

    def test_debug_state_structure(self):
        """Debug state should have all expected fields."""
        debug_state = {
            "paused_by_door": False,
            "pre_pause_mode": None,
            "grace_active": False,
            "last_resume_source": None,
            "door_window_sensors": {},
            "pending_debounce_timers": [],
            "classification": None,
        }
        assert "paused_by_door" in debug_state
        assert "grace_active" in debug_state
        assert "door_window_sensors" in debug_state

    def test_daily_record_serializable(self):
        """DailyRecord should be serializable for the learning endpoint."""
        from dataclasses import asdict

        record = DailyRecord(date="2026-03-18", day_type="warm", trend_direction="stable")
        data = asdict(record)
        assert data["date"] == "2026-03-18"
        assert data["day_type"] == "warm"
        assert data["manual_overrides"] == 0
        assert data["door_window_pause_events"] == 0


class TestConfigViewDisplayTransform:
    """Tests for seconds-to-minutes display transform in config settings."""

    SECONDS_KEYS = (
        CONF_SENSOR_DEBOUNCE,
        CONF_MANUAL_GRACE_PERIOD,
        CONF_AUTOMATION_GRACE_PERIOD,
        CONF_OVERRIDE_CONFIRM_PERIOD,
        CONF_WELCOME_HOME_DEBOUNCE,
        CONF_BACKUP_TAKEOVER_DELAY,  # Issue #1983
        "switch_back_delay_seconds",  # Issue #1983
    )

    def test_seconds_keys_have_display_transform(self):
        """All seconds-based config keys should declare a display_transform."""
        for key in self.SECONDS_KEYS:
            meta = CONFIG_METADATA[key]
            assert meta.get("display_transform") == "seconds_to_minutes", (
                f"{key} missing display_transform in CONFIG_METADATA"
            )

    def test_seconds_to_minutes_conversion_values(self):
        """Default seconds values should convert to expected minutes."""
        cases = [
            (DEFAULT_SENSOR_DEBOUNCE_SECONDS, 10),
            (DEFAULT_MANUAL_GRACE_SECONDS, 30),
            (DEFAULT_AUTOMATION_GRACE_SECONDS, 5),
            (DEFAULT_OVERRIDE_CONFIRM_SECONDS, 10),
            (DEFAULT_WELCOME_HOME_DEBOUNCE_SECONDS, 60),
        ]
        for seconds, expected_minutes in cases:
            assert seconds // 60 == expected_minutes

    def test_transform_not_applied_to_non_time_keys(self):
        """Non-time settings should not have the seconds_to_minutes display_transform."""
        non_time_keys = [k for k in CONFIG_METADATA if k not in self.SECONDS_KEYS]
        for key in non_time_keys:
            assert CONFIG_METADATA[key].get("display_transform") != "seconds_to_minutes", (
                f"{key} should not have the seconds_to_minutes display_transform"
            )

    def test_none_value_safe_with_transform(self):
        """Seconds-to-minutes transform should not crash on None values."""
        value = None
        transform = "seconds_to_minutes"
        if transform == "seconds_to_minutes" and isinstance(value, (int, float)):
            value = value // 60
        assert value is None

    def test_indoor_temp_source_shows_friendly_label_not_raw_enum(self):
        """Debug/Settings tab must show a friendly label, not the raw stored enum string.

        Confirmed live bug: the config view returned "climate_fallback" verbatim
        for indoor_temp_source (no display_transform existed for this field type
        while several others already had one, e.g. seconds_to_minutes above).
        Invokes the real ClimateAdvisorConfigView, not a reimplementation of its
        transform logic.
        """
        import asyncio

        from custom_components.climate_advisor.api import ClimateAdvisorConfigView

        coord = MagicMock()
        coord.config = {
            "indoor_temp_source": "climate_fallback",
            "outdoor_temp_source": "sensor",
            "outdoor_temp_entity": "sensor.outdoor_temp",
        }
        coord.sensor_health.outdoor_reason = None

        view = ClimateAdvisorConfigView()
        request = _make_view_request(coord)
        resp = asyncio.run(view.get(request))
        settings_by_key = {s["key"]: s["value"] for s in resp.json_data["settings"]}

        assert settings_by_key["indoor_temp_source"] == "Thermostat's built-in sensor"
        # Issue #1032: the selected sensor is named next to its label.
        assert settings_by_key["outdoor_temp_source"] == "Dedicated sensor — sensor.outdoor_temp"

    @staticmethod
    def _outdoor_source_text(config: dict, fallback_reason=None) -> str:
        import asyncio

        from custom_components.climate_advisor.api import ClimateAdvisorConfigView

        coord = MagicMock()
        coord.config = config
        coord.sensor_health.outdoor_reason = fallback_reason
        resp = asyncio.run(ClimateAdvisorConfigView().get(_make_view_request(coord)))
        return {s["key"]: s["value"] for s in resp.json_data["settings"]}["outdoor_temp_source"]

    def test_outdoor_source_names_the_input_helper_too(self):
        text = self._outdoor_source_text(
            {"outdoor_temp_source": "input_number", "outdoor_temp_entity": "input_number.outdoor"}
        )
        assert text == "input_number helper — input_number.outdoor"

    def test_outdoor_source_says_when_the_sensor_failed_and_weather_is_in_use(self):
        text = self._outdoor_source_text(
            {"outdoor_temp_source": "sensor", "outdoor_temp_entity": "sensor.outdoor_temp"},
            fallback_reason="unavailable",
        )
        assert text == "Dedicated sensor — sensor.outdoor_temp (sensor unavailable — using weather service)"

    def test_outdoor_source_with_a_mock_fallback_reason_is_not_rendered(self):
        """A MagicMock coordinator attribute (not a str) must never leak into the text."""
        text = self._outdoor_source_text({"outdoor_temp_source": "sensor", "outdoor_temp_entity": "sensor.o"})
        assert text == "Dedicated sensor — sensor.o"

    def test_outdoor_sensor_source_without_an_entity_is_called_out(self):
        text = self._outdoor_source_text({"outdoor_temp_source": "sensor"})
        assert text == "Dedicated sensor — none selected (using weather service)"

    def test_saved_entity_next_to_weather_service_is_called_out_as_unused(self):
        text = self._outdoor_source_text(
            {"outdoor_temp_source": "weather_service", "outdoor_temp_entity": "sensor.outdoor_temp"}
        )
        assert text == "Weather service — sensor.outdoor_temp selected but not in use"

    def test_weather_service_without_an_entity_is_unchanged(self):
        assert self._outdoor_source_text({"outdoor_temp_source": "weather_service"}) == "Weather service"

    @staticmethod
    def _indoor_source_text(config: dict, reason=None, outdoor_reason=None) -> str:
        import asyncio

        from custom_components.climate_advisor.api import ClimateAdvisorConfigView

        coord = MagicMock()
        coord.config = config
        coord.sensor_health.indoor_reason = reason
        coord.sensor_health.outdoor_reason = outdoor_reason
        resp = asyncio.run(ClimateAdvisorConfigView().get(_make_view_request(coord)))
        return {s["key"]: s["value"] for s in resp.json_data["settings"]}["indoor_temp_source"]

    @staticmethod
    def _settings(config: dict) -> dict:
        import asyncio

        from custom_components.climate_advisor.api import ClimateAdvisorConfigView

        coord = MagicMock()
        coord.config = config
        resp = asyncio.run(ClimateAdvisorConfigView().get(_make_view_request(coord)))
        return {s["key"]: s for s in resp.json_data["settings"]}

    @pytest.mark.unit_sensitive
    def test_temp_delta_settings_shown_in_celsius_for_celsius_users(self):
        """Issue #1063: degree-difference settings are converted (scale-only), not left in degF."""
        s = self._settings({"temp_unit": "celsius", "comfort_deadband_cold_f": 8.0, "comfort_deadband_hot_f": 5.0})
        assert (s["comfort_deadband_cold_f"]["value"], s["comfort_deadband_cold_f"]["unit"]) == (4.4, "°C")
        assert (s["comfort_deadband_hot_f"]["value"], s["comfort_deadband_hot_f"]["unit"]) == (2.8, "°C")

    def test_temp_delta_settings_unchanged_for_fahrenheit_users(self):
        s = self._settings({"temp_unit": "fahrenheit", "comfort_deadband_cold_f": 7.5})
        assert (s["comfort_deadband_cold_f"]["value"], s["comfort_deadband_cold_f"]["unit"]) == (7.5, "°F")

    def test_temp_delta_settings_match_the_options_form(self):
        """Same stored value -> same number on the Settings tab and in the options form."""
        from custom_components.climate_advisor.config_flow import delta_field_display

        stored = {"comfort_deadband_hot_f": 4.3, "comfort_deadband_cold_f": 6.0}
        s = self._settings({"temp_unit": "celsius", **stored})
        for key, value_f in stored.items():
            assert s[key]["value"] == delta_field_display(key, value_f, True)[0]

    def test_indoor_sensor_failure_says_decisions_paused(self):
        text = self._indoor_source_text(
            {"indoor_temp_source": "sensor", "indoor_temp_entity": "sensor.indoor"}, reason="stale"
        )
        assert text == "Dedicated sensor — sensor.indoor (sensor stopped updating — indoor decisions paused)"

    def test_indoor_no_reading_label(self):
        text = self._indoor_source_text(
            {"indoor_temp_source": "input_number", "indoor_temp_entity": "input_number.in"}, reason="no_reading"
        )
        assert text == "input_number helper — input_number.in (no reading — indoor decisions paused)"

    def test_indoor_sensor_source_without_an_entity_is_called_out(self):
        text = self._indoor_source_text({"indoor_temp_source": "sensor"})
        assert text == "Dedicated sensor — none selected (indoor decisions paused)"

    def test_indoor_climate_fallback_with_a_reason(self):
        text = self._indoor_source_text({"indoor_temp_source": "climate_fallback"}, reason="no_reading")
        assert text == "Thermostat's built-in sensor (no reading — indoor decisions paused)"

    def test_indoor_healthy_output_unchanged(self):
        assert (
            self._indoor_source_text({"indoor_temp_source": "sensor", "indoor_temp_entity": "sensor.indoor"})
            == "Dedicated sensor — sensor.indoor"
        )
        assert self._indoor_source_text({"indoor_temp_source": "climate_fallback"}) == "Thermostat's built-in sensor"
        assert (
            self._indoor_source_text({"indoor_temp_source": "climate_fallback", "indoor_temp_entity": "sensor.i"})
            == "Thermostat's built-in sensor — sensor.i selected but not in use"
        )

    def test_indoor_reason_does_not_leak_into_outdoor_text(self):
        text = self._outdoor_source_text(
            {"outdoor_temp_source": "sensor", "outdoor_temp_entity": "sensor.o"}, fallback_reason="stale"
        )
        assert text == "Dedicated sensor — sensor.o (sensor stopped updating — using weather service)"
        indoor = self._indoor_source_text(
            {"indoor_temp_source": "sensor", "indoor_temp_entity": "sensor.i"}, outdoor_reason="stale"
        )
        assert indoor == "Dedicated sensor — sensor.i"


class TestToggleAutomationView:
    """Tests for the toggle_automation API endpoint."""

    # These drive the real view (they used to copy its logic, which tested nothing).
    def _post_toggle(self, enabled):
        import asyncio

        from custom_components.climate_advisor.api import ClimateAdvisorToggleAutomationView

        coord = MagicMock()
        coord.automation_enabled = enabled
        coord.async_set_automation_enabled = AsyncMock()
        resp = asyncio.run(ClimateAdvisorToggleAutomationView().post(_make_view_request(coord)))
        return coord, resp

    def test_toggle_disables_when_enabled(self):
        """Toggling when enabled should disable automation."""
        coord, resp = self._post_toggle(True)
        coord.async_set_automation_enabled.assert_awaited_once_with(False)
        assert resp.status == 200
        assert resp.json_data["automation_enabled"] is False

    def test_toggle_enables_when_disabled(self):
        """Toggling when disabled should enable automation."""
        coord, resp = self._post_toggle(False)
        coord.async_set_automation_enabled.assert_awaited_once_with(True)
        assert resp.status == 200
        assert resp.json_data["automation_enabled"] is True

    def test_toggle_automation_constant_defined(self):
        """API_TOGGLE_AUTOMATION should be under the base path."""
        assert API_TOGGLE_AUTOMATION.startswith("/api/climate_advisor/")
        assert "toggle_automation" in API_TOGGLE_AUTOMATION


# ---------------------------------------------------------------------------
# Helpers for Celsius unit tests (replicate api.py view logic without instantiation)
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# View-driving helpers — exercise the real HomeAssistantView subclasses
# (HomeAssistantView is a real minimal base class as of Issue #452, so these
# no longer need to hand-replicate the view's response dict).
# ---------------------------------------------------------------------------


def _make_view_request(coordinator, climate_state=None):
    hass = MagicMock()
    set_loaded_zones(hass, {"entry1": coordinator})
    hass.states.get.return_value = climate_state
    req = MagicMock()
    req.app = {"hass": hass}
    # Issue #796 Gap 4: _get_coordinator() now reads request.query.get("entry_id").
    # A bare MagicMock().query.get(...) would return a truthy MagicMock instead of
    # None, breaking the single-zone default-coordinator fallback every one of
    # these tests relies on — explicit empty dict matches a real aiohttp request
    # with no query string.
    req.query = {}
    return req


def _simulate_status_get(coordinator, climate_state=None):
    """Call the real ClimateAdvisorStatusView.get() and return its json body."""
    import asyncio

    from custom_components.climate_advisor.api import ClimateAdvisorStatusView

    view = ClimateAdvisorStatusView()
    request = _make_view_request(coordinator, climate_state)
    resp = asyncio.run(view.get(request))
    return resp.json_data


def _simulate_learning_get(coordinator):
    """Call the real ClimateAdvisorLearningView.get() and return its json body."""
    import asyncio

    from custom_components.climate_advisor.api import ClimateAdvisorLearningView

    view = ClimateAdvisorLearningView()
    request = _make_view_request(coordinator)
    resp = asyncio.run(view.get(request))
    return resp.json_data


def _make_classification(**overrides):
    """Build a DayClassification bypassing __post_init__, for select_comfort_band() tests."""
    from custom_components.climate_advisor.classifier import DayClassification

    c = object.__new__(DayClassification)
    defaults = {
        "day_type": "mild",
        "trend_direction": "stable",
        "trend_magnitude": 0,
        "today_high": 78,
        "today_low": 58,
        "tomorrow_high": 79,
        "tomorrow_low": 59,
        "hvac_mode": "heat",
        "pre_condition": False,
        "pre_condition_target": None,
        "windows_recommended": False,
        "window_open_time": None,
        "window_close_time": None,
        "setback_modifier": 0.0,
        "window_opportunity_morning": False,
        "window_opportunity_evening": False,
    }
    defaults.update(overrides)
    c.__dict__.update(defaults)
    return c


def _status_get_with_climate_state(
    config: dict,
    climate_state,
    indoor_temp=70.0,
    outdoor_temp=None,
    occupancy_mode="home",
    classification=None,
    tou_expansion_f=0.0,
    no_classification=False,
):
    """Build a minimal coordinator and drive the real status view, for setpoint/ca-target tests."""
    coord = MagicMock()
    coord.config = config
    coord.data = {}
    coord.readings.indoor_temp.return_value = indoor_temp
    coord._last_outdoor_temp = outdoor_temp
    coord.automation_enabled = True
    coord._occupancy_mode = occupancy_mode
    if no_classification:
        coord.current_classification = None
    else:
        coord.current_classification = classification if classification is not None else _make_classification()
    ae = MagicMock()
    ae._active_tou_av_window.return_value = TouAvWindow(expansion_f=tou_expansion_f)
    ae._manual_override_active = False
    ae._override_confirm_pending = False
    ae.fan_owner.override_active = False
    ae._pre_condition_achieved = False
    ae.is_paused_by_door = False
    coord.automation_engine = ae
    coord.status.contact_details.return_value = []
    return _simulate_status_get(coord, climate_state)


class TestCATargetSleepAware:
    """Issue #402/#462: ca_target_heat/cool must reflect the real live-setpoint band
    (via select_comfort_band(), the same resolver every setpoint-writing code path
    uses) during the sleep window and for away/vacation occupancy — not the flat
    daytime comfort_heat/comfort_cool, and not the display-only sleep/day heuristic
    that used to ignore occupancy mode entirely. Otherwise the divergence indicators
    compare the real thermostat setpoint against the wrong value, masking exactly the
    kind of stuck/frozen-target bug #402 covers.
    """

    _CONFIG = {
        "comfort_heat": 68.0,
        "comfort_cool": 74.0,
        "sleep_heat": 64.0,
        "sleep_cool": 72.0,
        "sleep_time": "22:30",
        "wake_time": "07:00",
    }

    def _get_ca_targets(self, config: dict, now, occupancy_mode="home", **status_kwargs):
        """Drive the real ClimateAdvisorStatusView.get(), patching dt_util.now()."""
        from unittest.mock import patch

        from homeassistant.util import dt as dt_util

        state = MagicMock()
        state.state = "heat"
        state.attributes = {"temperature": 70, "target_temp_low": None, "target_temp_high": None}
        with patch.object(dt_util, "now", return_value=now):
            response = _status_get_with_climate_state(config, state, occupancy_mode=occupancy_mode, **status_kwargs)
        return response["ca_target_heat"], response["ca_target_cool"]

    def test_daytime_uses_comfort_band(self):
        from datetime import datetime

        now = datetime(2026, 7, 21, 14, 0, 0)  # 14:00 — outside sleep window
        heat, cool = self._get_ca_targets(self._CONFIG, now)
        assert heat == 68.0
        assert cool == 74.0

    def test_sleep_window_uses_sleep_band(self):
        from datetime import datetime

        now = datetime(2026, 7, 21, 2, 0, 0)  # 02:00 — inside 22:30-07:00 sleep window
        heat, cool = self._get_ca_targets(self._CONFIG, now)
        assert heat == 64.0
        assert cool == 72.0
        assert heat != 68.0, "must not fall back to the flat daytime comfort_heat overnight"
        assert cool != 74.0, "must not fall back to the flat daytime comfort_cool overnight"

    def test_sleep_window_falls_back_to_default_sleep_temps_when_not_configured(self):
        """Issue #462: select_comfort_band()'s sleep-branch fallback is DEFAULT_SLEEP_HEAT/
        DEFAULT_SLEEP_COOL (64/72), not comfort_heat/comfort_cool (68/74) — the old inline
        implementation's fallback didn't match the live setpoint resolver's actual default."""
        from datetime import datetime

        config = {"comfort_heat": 68.0, "comfort_cool": 74.0, "sleep_time": "22:30", "wake_time": "07:00"}
        now = datetime(2026, 7, 21, 2, 0, 0)
        heat, cool = self._get_ca_targets(config, now)
        assert heat == 64.0
        assert cool == 72.0

    def test_away_mode_uses_setback_band_not_comfort_or_sleep(self):
        """Issue #462 regression: the old inline branch ignored occupancy entirely, so
        away mode showed the comfort/sleep band even though the thermostat was really
        being held at the setback band."""
        from datetime import datetime

        now = datetime(2026, 7, 21, 14, 0, 0)  # daytime — old code would have shown comfort band
        config = {**self._CONFIG, "setback_heat": 60.0, "setback_cool": 80.0}
        heat, cool = self._get_ca_targets(config, now, occupancy_mode="away")
        assert heat == 60.0
        assert cool == 80.0
        assert heat != 68.0
        assert cool != 74.0

    def test_vacation_mode_uses_deep_setback_band(self):
        """Issue #462 regression: vacation mode must show the wider vacation setback
        (setback ± VACATION_SETBACK_EXTRA), not the comfort/sleep band."""
        from datetime import datetime

        from custom_components.climate_advisor.const import VACATION_SETBACK_EXTRA

        now = datetime(2026, 7, 21, 14, 0, 0)
        config = {**self._CONFIG, "setback_heat": 60.0, "setback_cool": 80.0}
        heat, cool = self._get_ca_targets(config, now, occupancy_mode="vacation")
        assert heat == 60.0 - VACATION_SETBACK_EXTRA
        assert cool == 80.0 + VACATION_SETBACK_EXTRA

    def test_away_tou_window_shows_the_expanded_band_the_thermostat_holds(self):
        """Issue #1080: handle_occupancy_away() arms select_comfort_band(tou_expansion_f=...) during a
        TOU window, so ca_target_* must show that widened edge -- not the plain setback -- or the
        dashboard flags a divergence that does not exist. A heat day widens only the floor."""
        from datetime import datetime

        now = datetime(2026, 7, 21, 14, 0, 0)
        config = {**self._CONFIG, "setback_heat": 60.0, "setback_cool": 80.0}
        heat, cool = self._get_ca_targets(config, now, occupancy_mode="away", tou_expansion_f=3.0)
        assert heat == 57.0
        assert cool == 80.0

    def test_home_ignores_tou_expansion(self):
        """Issue #1080: the expansion is an away/vacation-only concept; home/guest never widen."""
        from datetime import datetime

        now = datetime(2026, 7, 21, 14, 0, 0)
        heat, cool = self._get_ca_targets(self._CONFIG, now, occupancy_mode="home", tou_expansion_f=3.0)
        assert (heat, cool) == (68.0, 74.0)

    def test_aggressive_savings_widens_the_comfort_band(self):
        """Issue #1080: aggressive_savings widens the awake comfort band the thermostat is armed with."""
        from datetime import datetime

        from custom_components.climate_advisor.const import CEILING_ESCALATION_SAVINGS_MARGIN_F

        now = datetime(2026, 7, 21, 14, 0, 0)
        config = {**self._CONFIG, "aggressive_savings": True}
        heat, cool = self._get_ca_targets(config, now)
        assert heat == 68.0 - CEILING_ESCALATION_SAVINGS_MARGIN_F
        assert cool == 74.0 + CEILING_ESCALATION_SAVINGS_MARGIN_F

    def test_no_classification_daytime_uses_shared_fallback(self):
        """Issue #1080: before the first classification the shared sleep/day heuristic applies."""
        from datetime import datetime

        now = datetime(2026, 7, 21, 14, 0, 0)
        assert self._get_ca_targets(self._CONFIG, now, no_classification=True) == (68.0, 74.0)

    def test_no_classification_sleep_window_uses_sleep_edges(self):
        from datetime import datetime

        now = datetime(2026, 7, 21, 2, 0, 0)
        assert self._get_ca_targets(self._CONFIG, now, no_classification=True) == (64.0, 72.0)


class TestCATargetAndNatVentCelsiusConversion:
    """Issue #903: ca_target_heat/cool and the nat-vent cycling band are internal-Fahrenheit
    values (from select_comfort_band()/target_band.nat_vent_cycling_band(), both internal-°F
    per temperature.py's module docstring) and must be converted to the display unit before
    landing in the status payload — the frontend renders them directly with the configured
    unit symbol appended (see index.html), so a Celsius-configured install was showing the
    raw Fahrenheit number labeled "°C" on every status poll before this fix.
    """

    def _make_coordinator(
        self,
        temp_unit="celsius",
        comfort_heat=68.0,
        comfort_cool=75.2,
        nat_vent_band=None,
    ):
        state = MagicMock()
        state.state = "heat"
        state.attributes = {"temperature": 70, "target_temp_low": None, "target_temp_high": None}

        coord = MagicMock()
        coord.config = {
            "temp_unit": temp_unit,
            "comfort_heat": comfort_heat,
            "comfort_cool": comfort_cool,
            "sleep_time": "22:30",
            "wake_time": "07:00",
        }
        coord.data = {}
        coord.readings.indoor_temp.return_value = 70.0
        coord._last_outdoor_temp = None
        coord.automation_enabled = True
        coord._occupancy_mode = "home"
        coord.current_classification = _make_classification()
        coord.target_band.nat_vent_cycling_band.return_value = (
            nat_vent_band
            if nat_vent_band is not None
            else {"nat_vent_target": None, "nat_vent_on_threshold": None, "nat_vent_off_threshold": None}
        )
        ae = MagicMock()
        ae._active_tou_av_window.return_value = TouAvWindow()
        ae._manual_override_active = False
        ae._override_confirm_pending = False
        ae.fan_owner.override_active = False
        ae._pre_condition_achieved = False
        ae.is_paused_by_door = False
        coord.automation_engine = ae
        coord.status.contact_details.return_value = []
        return coord, state

    def test_ca_target_heat_cool_converted_to_celsius(self):
        """comfort_cool=75.2°F (24.0°C) must NOT come back as the raw 75.2 number labeled
        Celsius — this was the exact everyday-dashboard bug reported in Issue #903."""
        from datetime import datetime
        from unittest.mock import patch

        import pytest
        from homeassistant.util import dt as dt_util

        coord, state = self._make_coordinator(temp_unit="celsius", comfort_heat=68.0, comfort_cool=75.2)
        now = datetime(2026, 7, 21, 14, 0, 0)  # 14:00 — outside sleep window
        with patch.object(dt_util, "now", return_value=now):
            response = _simulate_status_get(coord, state)

        assert response["ca_target_heat"] == pytest.approx(20.0, abs=0.1)  # 68°F -> 20.0°C
        assert response["ca_target_cool"] == pytest.approx(24.0, abs=0.1)  # 75.2°F -> 24.0°C
        assert response["ca_target_cool"] != 75.2, "must not send the raw Fahrenheit number labeled Celsius"

    def test_ca_target_heat_cool_passthrough_when_fahrenheit(self):
        """Fahrenheit-configured installs must be unaffected by the conversion fix."""
        from datetime import datetime
        from unittest.mock import patch

        from homeassistant.util import dt as dt_util

        coord, state = self._make_coordinator(temp_unit="fahrenheit", comfort_heat=68.0, comfort_cool=75.2)
        now = datetime(2026, 7, 21, 14, 0, 0)
        with patch.object(dt_util, "now", return_value=now):
            response = _simulate_status_get(coord, state)

        assert response["ca_target_heat"] == 68.0
        assert response["ca_target_cool"] == 75.2

    def test_nat_vent_band_converted_to_celsius(self):
        """nat_vent_target/on_threshold/off_threshold must convert the same way as
        ca_target_heat/cool — same internal-°F source, same frontend display pattern."""
        from datetime import datetime
        from unittest.mock import patch

        import pytest
        from homeassistant.util import dt as dt_util

        nat_vent_band = {
            "nat_vent_target": 71.0,  # ~21.7°C
            "nat_vent_on_threshold": 73.0,  # ~22.8°C
            "nat_vent_off_threshold": 69.0,  # ~20.6°C
        }
        coord, state = self._make_coordinator(temp_unit="celsius", nat_vent_band=nat_vent_band)
        now = datetime(2026, 7, 21, 14, 0, 0)
        with patch.object(dt_util, "now", return_value=now):
            response = _simulate_status_get(coord, state)

        assert response["nat_vent_target"] == pytest.approx(21.7, abs=0.1)
        assert response["nat_vent_on_threshold"] == pytest.approx(22.8, abs=0.1)
        assert response["nat_vent_off_threshold"] == pytest.approx(20.6, abs=0.1)
        assert response["nat_vent_target"] != 71.0, "must not send the raw Fahrenheit number labeled Celsius"

    def test_nat_vent_band_none_when_no_active_target(self):
        """target_band.nat_vent_cycling_band() returns all-None when there's no active target —
        the conversion must not raise or synthesize a value."""
        coord, state = self._make_coordinator(temp_unit="celsius", nat_vent_band=None)
        from datetime import datetime
        from unittest.mock import patch

        from homeassistant.util import dt as dt_util

        now = datetime(2026, 7, 21, 14, 0, 0)
        with patch.object(dt_util, "now", return_value=now):
            response = _simulate_status_get(coord, state)

        assert response["nat_vent_target"] is None
        assert response["nat_vent_on_threshold"] is None
        assert response["nat_vent_off_threshold"] is None


class TestStatusSetpointExtraction:
    """Issue #266: the status endpoint must expose the dual band setpoints in heat_cool mode."""

    _CONFIG = {"comfort_heat": 68.0, "comfort_cool": 74.0}

    def test_heat_cool_band_exposes_dual_setpoints(self):
        state = MagicMock()
        state.state = "heat_cool"
        state.attributes = {"temperature": None, "target_temp_low": 64, "target_temp_high": 72}
        response = _status_get_with_climate_state(self._CONFIG, state)
        assert response[ATTR_CURRENT_SETPOINT] is None  # single setpoint is absent in the heat_cool band
        assert response["target_temp_low"] == 64
        assert response["target_temp_high"] == 72

    def test_cool_mode_exposes_single_setpoint(self):
        state = MagicMock()
        state.state = "cool"
        state.attributes = {"temperature": 74, "target_temp_low": None, "target_temp_high": None}
        response = _status_get_with_climate_state(self._CONFIG, state)
        assert response[ATTR_CURRENT_SETPOINT] == 74
        assert response["target_temp_low"] is None and response["target_temp_high"] is None

    def test_off_mode_exposes_no_setpoints(self):
        state = MagicMock()
        state.state = "off"
        state.attributes = {"temperature": 74, "target_temp_low": 64, "target_temp_high": 72}
        response = _status_get_with_climate_state(self._CONFIG, state)
        assert response[ATTR_CURRENT_SETPOINT] is None
        assert response["target_temp_low"] is None and response["target_temp_high"] is None


class TestStatusFanRemoteSpeed:
    """Issue #519: the status endpoint exposes the current QuietCool remote-reported speed,
    null when unknown — mirrors the existing fan_remote_timer_hours field exactly."""

    def test_fan_remote_speed_present_when_known(self):
        state = MagicMock()
        state.state = "cool"
        state.attributes = {"temperature": 74, "target_temp_low": None, "target_temp_high": None}
        coord = MagicMock()
        coord.config = {"comfort_heat": 68.0, "comfort_cool": 74.0}
        coord.data = {"fan_remote_speed": "high"}
        coord.readings.indoor_temp.return_value = 70.0
        coord._last_outdoor_temp = None
        coord.automation_enabled = True
        coord._occupancy_mode = "home"
        coord.current_classification = _make_classification()
        ae = MagicMock()
        ae._manual_override_active = False
        ae._override_confirm_pending = False
        ae.fan_owner.override_active = False
        ae._pre_condition_achieved = False
        ae.is_paused_by_door = False
        coord.automation_engine = ae
        coord.status.contact_details.return_value = []

        response = _simulate_status_get(coord, state)
        assert response["fan_remote_speed"] == "high"

    def test_fan_remote_speed_null_when_unknown(self):
        state = MagicMock()
        state.state = "cool"
        state.attributes = {"temperature": 74, "target_temp_low": None, "target_temp_high": None}
        response = _status_get_with_climate_state({"comfort_heat": 68.0, "comfort_cool": 74.0}, state)
        assert response["fan_remote_speed"] is None


class TestStatusViewCelsiusUnit:
    """Status API must convert temperatures and include 'unit' when temp_unit=celsius."""

    def _make_coordinator(self, temp_unit="celsius", indoor_temp=68.0, outdoor_temp=86.0, trend_magnitude=9.0):
        coord = MagicMock()
        coord.config = {"temp_unit": temp_unit, "climate_entity": "climate.test"}
        coord.data = {
            ATTR_DAY_TYPE: "mild",
            ATTR_TREND: "stable",
            ATTR_TREND_MAGNITUDE: trend_magnitude,
            "automation_status": "active",
            "compliance_score": 1.0,
        }
        coord.readings.indoor_temp.return_value = indoor_temp
        coord._last_outdoor_temp = outdoor_temp
        coord.automation_enabled = True
        coord._occupancy_mode = "home"
        # No live classification available in this stub — an unset MagicMock
        # attribute is truthy by default (per this project's documented
        # AsyncMock/MagicMock testing rules), so this must be explicit or the
        # status view's live-trend-read path (api.py) would read garbage
        # MagicMock attributes instead of falling back to coord.data above.
        coord.current_classification = None
        ae = MagicMock()
        ae._manual_override_active = False
        ae._override_confirm_pending = False
        ae.fan_owner.override_active = False
        ae.is_paused_by_door = False
        coord.automation_engine = ae
        coord.status.contact_details.return_value = []
        coord.day_record.yesterday.return_value = None
        coord.timeline.tomorrow_plan.return_value = None
        return coord

    def test_status_celsius_converts_indoor_temp(self):
        """indoor_temp must be in Celsius when unit=celsius configured."""
        import pytest

        coord = self._make_coordinator(temp_unit="celsius", indoor_temp=68.0)
        response = _simulate_status_get(coord)
        assert response["unit"] == "celsius"  # KeyError before fix
        assert response["indoor_temp"] == pytest.approx(20.0, abs=0.1)  # 68°F → 20°C

    def test_status_passes_hvac_control_issues_through(self):
        """Issue #1049 (change 7): Status API exposes hvac_control_issues, [] when absent."""
        coord = self._make_coordinator()
        coord.data["hvac_control_issues"] = [{"issue": "mode_not_obeyed", "detail": "x"}]
        assert _simulate_status_get(coord)["hvac_control_issues"] == [{"issue": "mode_not_obeyed", "detail": "x"}]
        coord.data.pop("hvac_control_issues")
        assert _simulate_status_get(coord)["hvac_control_issues"] == []

    def test_status_celsius_converts_trend_magnitude(self):
        """trend_magnitude must be converted delta when unit=celsius."""
        import pytest

        coord = self._make_coordinator(temp_unit="celsius", trend_magnitude=9.0)
        response = _simulate_status_get(coord)
        assert response["trend_magnitude"] == pytest.approx(5.0, abs=0.1)  # 9°F delta → 5°C delta

    def test_status_trend_reads_live_classification_not_stale_cache(self):
        """trend fields must reflect the live classification, not a stale coordinator.data snapshot.

        Reproduces the reported bug: coordinator.data (refreshed once per ~30-min
        cycle) said "warming 9°F", but the classifier's own live output for the
        current cycle was "stable, magnitude 0" — the report showed the stale
        cached value instead of the live one. api.py must prefer
        coordinator.current_classification when it's available.
        """
        import pytest

        coord = self._make_coordinator(temp_unit="fahrenheit", trend_magnitude=9.0)
        assert coord.data[ATTR_TREND] == "stable"  # sanity: stale cache disagrees with live below
        live_classification = MagicMock()
        live_classification.trend_direction = "warming"
        live_classification.trend_magnitude = 3.5
        coord.current_classification = live_classification

        response = _simulate_status_get(coord)

        assert response["trend_direction"] == "warming"
        assert response["trend_magnitude"] == pytest.approx(3.5, abs=0.1)

    def test_status_includes_unit_field(self):
        """Status response must include a 'unit' field."""
        coord = self._make_coordinator(temp_unit="fahrenheit", indoor_temp=72.0)
        response = _simulate_status_get(coord)
        assert "unit" in response  # KeyError before fix
        assert response["unit"] == "fahrenheit"

    def test_status_celsius_converts_outdoor_temp(self):
        """outdoor_temp must be in Celsius when unit=celsius configured (Issue #367)."""
        import pytest

        coord = self._make_coordinator(temp_unit="celsius", outdoor_temp=86.0)
        response = _simulate_status_get(coord)
        assert "outdoor_temp" in response
        assert response["outdoor_temp"] == pytest.approx(30.0, abs=0.1)  # 86°F → 30°C

    def test_status_outdoor_temp_none_when_unavailable(self):
        """outdoor_temp must be None when coordinator has no outdoor reading (Issue #367)."""
        coord = self._make_coordinator(temp_unit="fahrenheit", outdoor_temp=None)
        coord._last_outdoor_temp = None
        response = _simulate_status_get(coord)
        assert response["outdoor_temp"] is None

    def test_status_fahrenheit_outdoor_temp_passthrough(self):
        """outdoor_temp passes through unconverted when unit=fahrenheit (Issue #367)."""
        coord = self._make_coordinator(temp_unit="fahrenheit", outdoor_temp=92.0)
        response = _simulate_status_get(coord)
        assert response["outdoor_temp"] == 92.0


class TestLearningViewCelsiusUnit:
    """Learning API must convert comfort range temps and include 'unit' when temp_unit=celsius."""

    def _make_coordinator(self, temp_unit="celsius", comfort_heat=68, comfort_cool=76):
        coord = MagicMock()
        coord.config = {
            "temp_unit": temp_unit,
            "comfort_heat": comfort_heat,
            "comfort_cool": comfort_cool,
        }
        coord.day_record.record = None
        coord.day_record.yesterday.return_value = None
        coord.timeline.tomorrow_plan.return_value = None
        coord.learning = MagicMock()
        coord.learning.generate_suggestions.return_value = []
        coord.learning.get_last_suggestion_keys.return_value = []
        coord.learning.get_compliance_summary.return_value = {}
        return coord

    def test_learning_celsius_converts_comfort_range(self):
        """comfort_range_low/high must be in Celsius when configured."""
        import pytest

        coord = self._make_coordinator(temp_unit="celsius", comfort_heat=68, comfort_cool=76)
        response = _simulate_learning_get(coord)
        assert response["unit"] == "celsius"  # KeyError before fix
        assert response["comfort_range_low"] == pytest.approx(20.0, abs=0.1)  # 68°F → 20°C
        assert response["comfort_range_high"] == pytest.approx(24.4, abs=0.1)  # 76°F → 24.4°C

    def test_learning_includes_unit_field(self):
        """Learning response must include a 'unit' field."""
        coord = self._make_coordinator(temp_unit="fahrenheit")
        response = _simulate_learning_get(coord)
        assert "unit" in response  # KeyError before fix


class TestLearningViewTomorrowPlanUnits:
    """Issue #1049: Tomorrow's Plan sent internal-°F expected_high/low to a frontend that only
    appends the unit symbol, so a 16.3/11 °C forecast rendered as '61.39°C / 51.8°C'."""

    def _coord(self, temp_unit, plan):
        coord = TestLearningViewCelsiusUnit()._make_coordinator(temp_unit=temp_unit)
        coord.timeline.tomorrow_plan.return_value = plan
        return coord

    def _plan(self):
        return {"date": "2026-10-11", "day_type": "mild", "expected_high": 61.34, "expected_low": 51.8}

    def test_celsius_plan_is_converted_without_mutating_the_coordinator_plan(self):
        import pytest

        plan = self._plan()
        response = _simulate_learning_get(self._coord("celsius", plan))
        assert response["tomorrow_plan"]["expected_high"] == pytest.approx(16.3, abs=0.05)
        assert response["tomorrow_plan"]["expected_low"] == pytest.approx(11.0, abs=0.05)
        assert response["tomorrow_plan"]["day_type"] == "mild"
        # coordinator property stays internal degF (a copy was converted)
        assert plan["expected_high"] == 61.34
        assert plan["expected_low"] == 51.8

    def test_fahrenheit_plan_is_unchanged(self):
        response = _simulate_learning_get(self._coord("fahrenheit", self._plan()))
        assert response["tomorrow_plan"]["expected_high"] == 61.3
        assert response["tomorrow_plan"]["expected_low"] == 51.8

    def test_missing_plan_stays_none(self):
        assert _simulate_learning_get(self._coord("celsius", None))["tomorrow_plan"] is None

    def test_frontend_reads_the_keys_the_api_sends(self):
        """The Analysis days table must read expected_high/expected_low and not convert again."""
        from pathlib import Path

        js = (
            Path(__file__).parent.parent / "custom_components" / "climate_advisor" / "frontend" / "nd_analysis.js"
        ).read_text(encoding="utf-8")
        at = js.index("T('days.expected'")
        body = js[at - 200 : at + 200]
        assert "p.expected_high" in body
        assert "p.expected_low" in body
        assert "- 32" not in body
        assert "* 5" not in body


class TestCancelViewsGraceCancellation:
    """Issue #508: both Cancel-override API views must cancel grace, not just the override flag.

    Regression guardrail — a future third cancel-style endpoint that composes primitives by
    hand instead of calling ``AutomationEngine.cancel_override()`` is now the only way to
    reintroduce this bug, and it would need its own omitted test to slip through silently.

    Uses a real AutomationEngine (not a MagicMock) so the real cancel_override() logic runs
    end-to-end through the view, per the "never mirror the logic under test" doctrine.
    """

    def _make_engine(self):
        from unittest.mock import AsyncMock

        from custom_components.climate_advisor.automation import AutomationEngine
        from custom_components.climate_advisor.const import CONF_OVERRIDE_CONFIRM_PERIOD

        hass = MagicMock()
        hass.services = MagicMock()
        hass.services.async_call = AsyncMock()
        hass.async_create_task = MagicMock(side_effect=lambda coro: coro.close())
        hass.states = MagicMock()
        state = MagicMock()
        state.state = "cool"
        state.attributes = {"hvac_modes": ["off", "heat", "cool"], "supported_features": 1}
        hass.states.get.return_value = state

        config = {
            "comfort_heat": 70,
            "comfort_cool": 75,
            "notify_service": "notify.notify",
            CONF_OVERRIDE_CONFIRM_PERIOD: 0,
        }
        return AutomationEngine(
            hass=hass,
            climate_entity="climate.thermostat",
            weather_entity="weather.forecast_home",
            door_window_sensors=[],
            notify_service=config["notify_service"],
            config=config,
        )

    def _make_request(self, coordinator) -> MagicMock:
        hass = MagicMock()
        set_loaded_zones(hass, {"entry1": coordinator})
        hass.async_create_task = MagicMock(side_effect=lambda coro: coro.close())
        req = MagicMock()
        req.app = {"hass": hass}
        req.query = {}
        return req

    def _post(self, view_cls, coordinator):
        import asyncio

        request = self._make_request(coordinator)
        view = view_cls()
        return asyncio.run(view.post(request))

    def test_cancel_override_view_cancels_grace_for_thermostat_override(self):
        from custom_components.climate_advisor.api import ClimateAdvisorCancelOverrideView

        ae = self._make_engine()
        ae.handle_manual_override()
        assert ae._grace_active is True

        coordinator = MagicMock()
        coordinator.automation_engine = ae
        coordinator._current_classification = None

        self._post(ClimateAdvisorCancelOverrideView, coordinator)

        assert ae._manual_override_active is False
        assert ae._grace_active is False

    def test_cancel_override_view_ends_an_unconfirmed_change(self):
        """Issue #1154: Cancel Override within the confirmation window ends the change and says "Override cancelled"."""
        from custom_components.climate_advisor.api import ClimateAdvisorCancelOverrideView
        from custom_components.climate_advisor.const import CONF_OVERRIDE_CONFIRM_PERIOD

        ae = self._make_engine()
        ae.config[CONF_OVERRIDE_CONFIRM_PERIOD] = 600
        ae.handle_manual_override(source="normal", old_mode="heat", new_mode="cool", classification_mode="heat")
        assert ae._override_confirm_pending is True
        assert ae._manual_override_active is False

        coordinator = MagicMock()
        coordinator.automation_engine = ae
        coordinator._current_classification = None

        response = self._post(ClimateAdvisorCancelOverrideView, coordinator)

        assert ae._override_confirm_pending is False
        assert ae._manual_change_protected() is False
        assert response.json_data["message"].startswith("Override cancelled")

    def test_cancel_fan_override_view_cancels_grace(self):
        """The Issue #508 regression: cancelling a FAN-only override must also cancel grace.

        Before the fix, ClimateAdvisorCancelFanOverrideView.post() called only
        clear_fan_override(), leaving _grace_active stuck True for the rest of the original
        (potentially 8-hour, RF-remote-timer) grace duration.
        """
        from custom_components.climate_advisor.api import ClimateAdvisorCancelFanOverrideView

        ae = self._make_engine()
        ae.fan_owner.handle_fan_manual_override(fan_before="auto", fan_after="on")
        assert ae._manual_override_active is False  # fan overrides never set this flag
        assert ae.fan_owner.override_active is True
        assert ae._grace_active is True

        coordinator = MagicMock()
        coordinator.automation_engine = ae
        coordinator._current_classification = None

        response = self._post(ClimateAdvisorCancelFanOverrideView, coordinator)

        assert ae.fan_owner.override_active is False
        assert ae._grace_active is False
        assert response.json_data["status"] == "ok"
        assert "cleared" in response.json_data["message"].lower()

    def test_cancel_fan_override_view_ends_a_fan_off_pause_with_no_grace_behind_it(self):
        """Issue #1205: the fan-off pause keeps its own deadline and can outlive every grace (e.g. a thermostat
        override replaced the fan-off grace and then ended). The fan card's button must still end it and say so.
        The engine paths that produce this state are covered in tests/test_stale_fan_marker_1205.py; this pins
        the view and the status field the dashboard enables the button on."""
        from datetime import timedelta

        from homeassistant.util import dt as dt_util

        from custom_components.climate_advisor.api import ClimateAdvisorCancelFanOverrideView

        ae = self._make_engine()
        ae.fan_owner.off_hold_until = dt_util.now() + timedelta(minutes=30)
        assert ae.fan_owner.off_hold_active() is True
        assert ae._grace_active is False
        assert ae.fan_owner.override_active is False

        coordinator = MagicMock()
        coordinator.automation_engine = ae
        coordinator._current_classification = None

        response = self._post(ClimateAdvisorCancelFanOverrideView, coordinator)

        assert ae.fan_owner.off_hold_active() is False
        assert response.json_data["status"] == "ok"
        assert response.json_data["message"] == "Fan-off pause ended."

    def test_cancel_fan_override_view_noop_message_when_nothing_active(self):
        from custom_components.climate_advisor.api import ClimateAdvisorCancelFanOverrideView

        ae = self._make_engine()
        coordinator = MagicMock()
        coordinator.automation_engine = ae
        coordinator._current_classification = None

        response = self._post(ClimateAdvisorCancelFanOverrideView, coordinator)

        assert response.json_data["status"] == "ok"
        assert "no active fan override" in response.json_data["message"].lower()

    def test_cancel_fan_override_view_schedules_reclassify(self):
        """Root cause #2: cancelling the fan override must schedule a reclassify, not just clear flags."""
        from unittest.mock import patch

        from custom_components.climate_advisor.api import ClimateAdvisorCancelFanOverrideView

        ae = self._make_engine()
        ae.fan_owner.handle_fan_manual_override(fan_before="auto", fan_after="on")

        coordinator = MagicMock()
        coordinator.automation_engine = ae
        coordinator._current_classification = None

        # Issue #1102 (F8): api.py now imports async_call_later at module level and keeps
        # the handle on the coordinator so unload cancels it.
        coordinator._unsub_listeners = []
        with patch("custom_components.climate_advisor.api.async_call_later") as mock_call_later:
            self._post(ClimateAdvisorCancelFanOverrideView, coordinator)
            mock_call_later.assert_called_once()
        assert coordinator._unsub_listeners == [mock_call_later.return_value]


class TestEventLogAndActivityRecordTruncationSignal:
    """Issue #432: ClimateAdvisorEventLogView and ClimateAdvisorActivityRecordView
    must honestly signal when a time-window response might be incomplete — either
    because the event log's retention doesn't reach back as far as requested, or
    (fixed separately, see filter_events_by_window()) because of the old slicing
    bug. `is_truncated` is True whenever the oldest stored event is newer than the
    requested cutoff — that means the log simply doesn't hold data that far back,
    regardless of the reason (fresh install, recent restart, retention backstop).
    An empty log is not "truncated" — there's just nothing there yet.
    """

    def _make_request(self, coordinator, hours: str | None = None) -> MagicMock:
        hass = MagicMock()
        set_loaded_zones(hass, {"entry1": coordinator})
        req = MagicMock()
        req.app = {"hass": hass}
        query = {"hours": hours} if hours is not None else {}
        req.query = query
        req.rel_url = MagicMock()
        req.rel_url.query = query
        return req

    def _get(self, view_cls, coordinator, now, hours: str | None = None):
        import asyncio
        from unittest.mock import patch

        from homeassistant.util import dt as dt_util

        request = self._make_request(coordinator, hours)
        view = view_cls()
        with patch.object(dt_util, "now", return_value=now):
            resp = asyncio.run(view.get(request))
        return resp.json_data

    def _make_coordinator(self, event_log):
        coordinator = MagicMock()
        coordinator.config = {}
        coordinator._event_log = event_log
        return coordinator

    # ---- ClimateAdvisorEventLogView ----

    def test_event_log_not_truncated_when_oldest_event_predates_cutoff(self):
        from datetime import datetime

        from custom_components.climate_advisor.api import ClimateAdvisorEventLogView

        now = datetime(2026, 7, 21, 14, 0, 0)  # cutoff for hours=12 -> 2026-07-21T02:00:00
        oldest_time = "2026-07-20T00:00:00"
        coordinator = self._make_coordinator(
            [
                {"time": oldest_time, "type": "setpoint_applied"},
                {"time": "2026-07-21T10:00:00", "type": "setpoint_applied"},
            ]
        )

        body = self._get(ClimateAdvisorEventLogView, coordinator, now, hours="12")

        assert body["is_truncated"] is False
        assert body["oldest_available"] == oldest_time

    def test_event_log_truncated_when_oldest_event_is_newer_than_cutoff(self):
        from datetime import datetime

        from custom_components.climate_advisor.api import ClimateAdvisorEventLogView

        now = datetime(2026, 7, 21, 14, 0, 0)  # cutoff for hours=12 -> 2026-07-21T02:00:00
        oldest_time = "2026-07-21T10:00:00"  # newer than cutoff — log doesn't reach back far enough
        coordinator = self._make_coordinator([{"time": oldest_time, "type": "setpoint_applied"}])

        body = self._get(ClimateAdvisorEventLogView, coordinator, now, hours="12")

        assert body["is_truncated"] is True
        assert body["oldest_available"] == oldest_time

    def test_event_log_empty_is_not_truncated(self):
        from datetime import datetime

        from custom_components.climate_advisor.api import ClimateAdvisorEventLogView

        now = datetime(2026, 7, 21, 14, 0, 0)
        coordinator = self._make_coordinator([])

        body = self._get(ClimateAdvisorEventLogView, coordinator, now, hours="12")

        assert body["is_truncated"] is False
        assert body["oldest_available"] is None

    # ---- ClimateAdvisorActivityRecordView ----

    def test_activity_record_not_truncated_when_oldest_event_predates_cutoff(self):
        from datetime import datetime

        from custom_components.climate_advisor.api import ClimateAdvisorActivityRecordView

        now = datetime(2026, 7, 21, 14, 0, 0)  # cutoff for hours=12 -> 2026-07-21T02:00:00
        oldest_time = "2026-07-20T00:00:00"
        coordinator = self._make_coordinator(
            [
                {"time": oldest_time, "type": "setpoint_applied"},
                {"time": "2026-07-21T10:00:00", "type": "setpoint_applied"},
            ]
        )

        body = self._get(ClimateAdvisorActivityRecordView, coordinator, now, hours="12")

        assert body["is_truncated"] is False
        assert body["oldest_available"] == oldest_time

    def test_activity_record_truncated_when_oldest_event_is_newer_than_cutoff(self):
        from datetime import datetime

        from custom_components.climate_advisor.api import ClimateAdvisorActivityRecordView

        now = datetime(2026, 7, 21, 14, 0, 0)  # cutoff for hours=12 -> 2026-07-21T02:00:00
        oldest_time = "2026-07-21T10:00:00"  # newer than cutoff — log doesn't reach back far enough
        coordinator = self._make_coordinator([{"time": oldest_time, "type": "setpoint_applied"}])

        body = self._get(ClimateAdvisorActivityRecordView, coordinator, now, hours="12")

        assert body["is_truncated"] is True
        assert body["oldest_available"] == oldest_time

    def test_activity_record_empty_is_not_truncated(self):
        from datetime import datetime

        from custom_components.climate_advisor.api import ClimateAdvisorActivityRecordView

        now = datetime(2026, 7, 21, 14, 0, 0)
        coordinator = self._make_coordinator([])

        body = self._get(ClimateAdvisorActivityRecordView, coordinator, now, hours="12")

        assert body["is_truncated"] is False
        assert body["oldest_available"] is None

    def test_activity_record_table_includes_diagnostic_footer(self):
        """Issue #973: the Activity Record table must carry the same compact
        version/entity-attribute footer the AI Investigator and raw log download
        already got in #968 — it flows through to Copy/Download/GitHub-issue-body
        automatically since the frontend reuses this same table string."""
        from datetime import datetime

        from custom_components.climate_advisor.api import ClimateAdvisorActivityRecordView

        now = datetime(2026, 7, 21, 14, 0, 0)
        coordinator = self._make_coordinator([{"time": "2026-07-21T10:00:00", "type": "setpoint_applied"}])

        body = self._get(ClimateAdvisorActivityRecordView, coordinator, now, hours="12")

        assert "**System:** CA v" in body["table"]


class TestIssue911ZoneScopedHandlers:
    """Issue #911: REST view handlers must run their body inside
    log_capture.zone_scope(coordinator.zone_label) once a coordinator is resolved, so any
    _LOGGER call reached during request handling is attributed to the right zone instead of
    falling through as "unknown zone" and leaking into every zone's AI Investigator report.
    """

    def _make_request(self, coordinator) -> MagicMock:
        hass = MagicMock()
        set_loaded_zones(hass, {"entry1": coordinator})
        req = MagicMock()
        req.app = {"hass": hass}
        req.query = {}
        req.rel_url = MagicMock()
        req.rel_url.query = {}
        return req

    def _briefing_coordinator(self):
        coordinator = MagicMock()
        coordinator.zone_label = "zone_under_test"
        coordinator.briefing = BriefingLive(coordinator)
        coordinator.briefing._full = "full briefing text"
        coordinator.briefing._short = "short briefing text"
        coordinator.briefing._sent_today = False
        return coordinator

    def _briefing_get(self, coordinator, verbosity):
        import asyncio

        from custom_components.climate_advisor.api import ClimateAdvisorBriefingView

        request = self._make_request(coordinator)
        if verbosity is not None:
            request.rel_url.query = {"verbosity": verbosity}
        view = ClimateAdvisorBriefingView()
        view.json = lambda body, status_code=200: (body, status_code)
        with patch("custom_components.climate_advisor.api.briefing_display", side_effect=lambda h, t: t):
            return asyncio.run(view.get(request))

    def test_briefing_view_tldr_only_serves_the_short_briefing_1577(self):
        """Issue #1577: verbosity=tldr_only returns the short briefing the coordinator already built (it used to
        fall through a dead branch and return the full text)."""
        body, status = self._briefing_get(self._briefing_coordinator(), "tldr_only")
        assert status == 200 and body["briefing"] == "short briefing text" and body["verbosity"] == "tldr_only"

    def test_briefing_view_normal_and_verbose_serve_the_full_briefing_1577(self):
        coordinator = self._briefing_coordinator()
        for verbosity in (None, "normal", "verbose"):
            body, status = self._briefing_get(coordinator, verbosity)
            assert status == 200 and body["briefing"] == "full briefing text", verbosity

    def test_briefing_view_tldr_only_falls_back_to_the_full_text_when_no_short_exists_1577(self):
        coordinator = self._briefing_coordinator()
        coordinator.briefing._short = ""
        body, _status = self._briefing_get(coordinator, "tldr_only")
        assert body["briefing"] == "full briefing text"

    def test_briefing_view_never_looks_for_a_regenerate_method_1577(self):
        """The removed branch called coordinator._regenerate_briefing, which never existed; the view must not
        depend on it (a MagicMock coordinator would otherwise fake one)."""
        coordinator = self._briefing_coordinator()
        coordinator._regenerate_briefing = MagicMock(side_effect=AssertionError("must not be called"))
        body, _status = self._briefing_get(coordinator, "verbose")
        assert body["briefing"] == "full briefing text"
        coordinator._regenerate_briefing.assert_not_called()

    def test_investigate_view_warning_tagged_with_zone(self):
        """ClimateAdvisorInvestigateView.post() (non-streaming path) tags a WARNING logged while it stores
        the report with its zone — a second handler on a POST with several guard
        clauses (AI enabled, investigator enabled, client present, rate limit) before the
        wrapped body, verifying the wrap sits after all of them, not just the two shared
        coordinator-resolution guards every handler has."""
        import asyncio
        import logging
        from unittest.mock import AsyncMock

        from custom_components.climate_advisor import log_capture
        from custom_components.climate_advisor.api import ClimateAdvisorInvestigateView
        from custom_components.climate_advisor.const import (
            CONF_AI_ENABLED,
            CONF_AI_INVESTIGATOR_ENABLED,
        )

        coordinator = MagicMock()
        coordinator.zone_label = "zone_under_test"
        coordinator.config = {CONF_AI_ENABLED: True, CONF_AI_INVESTIGATOR_ENABLED: True}
        coordinator.ai_client.check_investigator_rate_limit.return_value = (True, None)
        coordinator.ai_skills.async_execute = AsyncMock(return_value={"success": True, "source": "ai"})

        async def _store(result):
            logging.getLogger("custom_components.climate_advisor.api").warning("probe while storing")

        coordinator.async_store_investigation_report = _store

        request = self._make_request(coordinator)
        request.headers = {}
        request.json = AsyncMock(return_value={"focus": "", "hours": 24})

        handler = log_capture.ClimateAdvisorLogRingBuffer()
        logger = logging.getLogger("custom_components.climate_advisor.api")
        logger.addHandler(handler)
        try:
            asyncio.run(ClimateAdvisorInvestigateView().post(request))
        finally:
            logger.removeHandler(handler)

        records = handler.get_records()
        assert any(r["zone"] == "zone_under_test" and "probe while storing" in r["message"] for r in records)

    def test_guard_clauses_return_before_any_coordinator_attribute_access(self):
        """The ambiguous-zone / not-loaded early returns must exit before
        coordinator.zone_label is ever read — if the zone_scope() wrap were accidentally
        hoisted above the guards, a `None` coordinator would raise AttributeError here
        instead of returning a clean 503."""
        import asyncio

        from custom_components.climate_advisor.api import ClimateAdvisorAutomationStateView

        hass = MagicMock()
        hass.data = {}  # no coordinator loaded
        request = MagicMock()
        request.app = {"hass": hass}
        request.query = {}

        response = asyncio.run(ClimateAdvisorAutomationStateView().get(request))

        assert response.status == 503


def test_briefing_view_renders_in_language_and_adds_msg_sibling():
    """Issue #1341: the briefing endpoint renders in the backend language and adds ``briefing_msg``."""
    import asyncio
    from types import SimpleNamespace

    from custom_components.climate_advisor import i18n
    from custom_components.climate_advisor.api import ClimateAdvisorBriefingView
    from custom_components.climate_advisor.briefing import BriefingText

    i18n.reset_catalogs()
    i18n.load_catalogs()
    msg = i18n.Msg("briefing.title")
    text = BriefingText(i18n.render_en(msg), msg)
    for lang, expect_en in (("en", True), ("fr", False)):
        coordinator = MagicMock()
        coordinator.zone_label = "z"
        coordinator.briefing = BriefingLive(coordinator)
        coordinator.briefing._full = text
        coordinator.briefing._sent_today = False
        hass = SimpleNamespace(config=SimpleNamespace(language=lang), data={}, config_entries=MagicMock())
        set_loaded_zones(hass, {"entry1": coordinator})
        req = MagicMock()
        req.app = {"hass": hass}
        req.query = {}
        req.rel_url.query = {}
        view = ClimateAdvisorBriefingView()
        view.json = lambda body, status_code=200: body
        body = asyncio.run(view.get(req))
        assert body["briefing"] == (str(text) if expect_en else text.rendered("fr"))
        assert body["briefing_msg"] == msg.to_wire()
    coordinator.briefing._full = "plain"
    body = asyncio.run(view.get(req))
    assert body["briefing"] == "plain" and body["briefing_msg"] is None
