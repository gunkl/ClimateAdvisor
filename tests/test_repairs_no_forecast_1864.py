"""Issue #1864: the "weather service gives no forecast" Repairs notice has a fix step that shows the setting.

Owner decision (2026-12-09): a fix step only shows the right setting, prefilled with the current value and explained;
the occupant saves it, exactly as the options screen would (``config_flow.commit_zone_settings``). Nothing is written
by showing the step. A choice that gives no forecast either is warned about once, as on the Core Settings screen.
End to end on real Home Assistant: ``tests_ha/test_assistant_helper_1864.py``.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from custom_components.climate_advisor import repairs
from custom_components.climate_advisor.repairs import WeatherNoForecastRepairFlow, async_create_fix_flow

DAILY = 1  # WeatherEntityFeature.FORECAST_DAILY


def _hass(entry):
    hass = MagicMock()
    states = {
        "weather.good": SimpleNamespace(attributes={"supported_features": DAILY}),
        "weather.bare": SimpleNamespace(attributes={"supported_features": 0}),
    }
    hass.states.get = states.get
    hass.config_entries.async_get_entry = MagicMock(return_value=entry)
    return hass


def _flow(entry):
    flow = WeatherNoForecastRepairFlow("Z1")
    flow.hass = _hass(entry)
    return flow


def _entry():
    return SimpleNamespace(entry_id="Z1", data={"weather_entity": "weather.bare", "comfort_heat": 70})


def test_the_notice_opens_this_fix_step_for_its_zone():
    flow = asyncio.run(async_create_fix_flow(MagicMock(), "weather_no_forecast_Z1", {"entry_id": "Z1"}))
    assert isinstance(flow, WeatherNoForecastRepairFlow) and flow._entry_id == "Z1"


def test_the_step_shows_the_current_weather_service_and_writes_nothing():
    entry = _entry()
    flow = _flow(entry)
    with patch.object(repairs, "commit_zone_settings") as commit:
        result = asyncio.run(flow.async_step_init({"issue_id": "weather_no_forecast_Z1"}))
    assert result["type"] == "form" and result["step_id"] == "init"
    (field,) = result["data_schema"].schema
    assert str(field) == "weather_entity" and field.default() == "weather.bare"
    commit.assert_not_called()


def test_a_service_with_a_forecast_is_saved_like_the_options_screen():
    entry = _entry()
    flow = _flow(entry)
    with patch.object(repairs, "commit_zone_settings") as commit:
        result = asyncio.run(flow.async_step_init({"weather_entity": "weather.good"}))
    assert result["type"] == "create_entry"
    commit.assert_called_once_with(flow.hass, entry, {"weather_entity": "weather.good", "comfort_heat": 70})


def test_a_service_without_a_forecast_is_warned_about_once_then_saved():
    entry = _entry()
    flow = _flow(entry)
    with patch.object(repairs, "commit_zone_settings") as commit:
        first = asyncio.run(flow.async_step_init({"weather_entity": "weather.bare"}))
        assert first["type"] == "form" and first["errors"] == {"weather_entity": "weather_no_forecast_warning"}
        commit.assert_not_called()
        second = asyncio.run(flow.async_step_init({"weather_entity": "weather.bare"}))
    assert second["type"] == "create_entry"
    commit.assert_called_once()


def test_a_removed_zone_just_clears_the_notice():
    flow = _flow(None)
    with patch.object(repairs, "commit_zone_settings") as commit:
        result = asyncio.run(flow.async_step_init(None))
    assert result["type"] == "create_entry"
    commit.assert_not_called()
