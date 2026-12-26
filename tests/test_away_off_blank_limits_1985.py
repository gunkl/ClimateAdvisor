"""Issue #1985 (owner decision): Off while nobody is home works with the safe temperatures left blank.

Occupant view: a thermostat set to Off is held at the lowest / highest safe temperature; when one is blank, the Vacation
heating (cooling) temperature in force is used instead (``safety_limits``), the same fallback everywhere. Nothing is
refused: the Occupancy and Temperature Setpoints pages warn once ("set a lowest safe temperature to save more") and
save on the identical resubmit (the #1347 rule).
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.climate_advisor import safety_hold as sh
from custom_components.climate_advisor import setpoint_combinations as sc
from custom_components.climate_advisor.setpoint_combinations import (
    WARN_AWAY_OFF_SAFETY_COOL_BLANK,
    WARN_AWAY_OFF_SAFETY_HEAT_BLANK,
    WARNING_PRIORITY,
    away_off_blank_limit_warnings,
    setpoint_combination_findings,
)

_OK = {
    "comfort_heat": 68.0,
    "comfort_cool": 74.0,
    "setback_heat": 62.0,
    "setback_cool": 80.0,
    "sleep_heat": 64.0,
    "sleep_cool": 76.0,
}
_ENTRY = {
    "weather_entity": "weather.forecast_home",
    "climate_entity": "climate.living_room",
    "notify_service": "notify.notify",
    "temp_unit": "fahrenheit",
    **_OK,
}


def _flow(entry: dict):
    from custom_components.climate_advisor.config_flow import ClimateAdvisorOptionsFlow

    flow = object.__new__(ClimateAdvisorOptionsFlow)
    flow._updates, flow._removed, flow._editing_schedule_id = {}, set(), None
    flow._setpoints_acknowledged = {}
    flow._occupancy_acknowledged = {}
    entry_obj = MagicMock()
    entry_obj.data = dict(entry)
    entry_obj.entry_id = "e1"
    flow.config_entry = entry_obj
    captured: dict = {}

    def _update(e, data):
        captured["data"] = data
        e.data = data

    state = MagicMock()
    state.attributes = {"hvac_modes": ["off", "heat", "cool"]}
    hass = MagicMock()
    hass.config_entries.async_update_entry = MagicMock(side_effect=_update)
    hass.states.get = MagicMock(return_value=state)
    hass.config.units.temperature_unit = "°F"
    flow.hass = hass
    flow.async_step_init = AsyncMock(return_value={"type": "menu", "step_id": "init"})
    return flow, captured


# ------------------------------------------------------------------------------------------------------ the pure rule


def test_the_off_choices_match_safety_hold():
    offs = (*sc.AWAY_OFF_STRATEGIES, *sc.AWAY_RESTART_STRATEGIES, *sc.AWAY_FULL_OFF_STRATEGIES)
    assert set(offs) == set(sh.AWAY_STRATEGY_OPTIONS) - {sh.AWAY_STRATEGY_SETBACK}


@pytest.mark.parametrize("key", sc.AWAY_STRATEGY_FIELDS)
def test_a_blank_limit_warns_only_with_off_chosen(key):
    assert away_off_blank_limit_warnings({}) == {}
    assert away_off_blank_limit_warnings({key: "setback"}) == {}
    assert away_off_blank_limit_warnings({key: "off_vacation"}) == {
        "safety_heat": WARN_AWAY_OFF_SAFETY_HEAT_BLANK,
        "safety_cool": WARN_AWAY_OFF_SAFETY_COOL_BLANK,
    }
    assert away_off_blank_limit_warnings({key: "off_away_vacation", "safety_heat": 55.0}) == {
        "safety_cool": WARN_AWAY_OFF_SAFETY_COOL_BLANK
    }


def test_the_findings_carry_it_and_rank_last():
    found = setpoint_combination_findings({**_OK, "away_strategy_main": "off_vacation"})
    assert found["safety_heat"] == WARN_AWAY_OFF_SAFETY_HEAT_BLANK
    assert WARNING_PRIORITY[-2:] == (WARN_AWAY_OFF_SAFETY_HEAT_BLANK, WARN_AWAY_OFF_SAFETY_COOL_BLANK)


# ------------------------------------------------------------------------------------------------ the options forms


def test_off_with_no_safety_limits_saves_on_the_resubmit():
    flow, captured = _flow(_ENTRY)
    user = {"away_strategy_main": "off_vacation"}
    first = asyncio.run(flow.async_step_occupancy(dict(user)))
    assert first["errors"] == {"away_strategy_main": WARN_AWAY_OFF_SAFETY_HEAT_BLANK}
    assert "data" not in captured
    second = asyncio.run(flow.async_step_occupancy(dict(user)))
    assert second["step_id"] == "init"
    assert captured["data"]["away_strategy_main"] == "off_vacation"


def test_off_with_both_limits_saves_at_once():
    flow, captured = _flow({**_ENTRY, "safety_heat": 55.0, "safety_cool": 85.0})
    result = asyncio.run(flow.async_step_occupancy({"away_strategy_main": "off_away_vacation"}))
    assert result["step_id"] == "init"
    assert captured["data"]["away_strategy_main"] == "off_away_vacation"


def test_only_the_cooling_limit_blank_warns_about_cooling():
    flow, captured = _flow({**_ENTRY, "safety_heat": 55.0})
    first = asyncio.run(flow.async_step_occupancy({"away_strategy_main": "off_vacation"}))
    assert first["errors"] == {"away_strategy_main": WARN_AWAY_OFF_SAFETY_COOL_BLANK}


def test_clearing_a_safe_temperature_while_off_is_chosen_saves_with_the_warning():
    flow, captured = _flow({**_ENTRY, "safety_heat": 55.0, "safety_cool": 85.0, "away_strategy_main": "off_vacation"})
    first = asyncio.run(flow.async_step_setpoints({**_OK, "safety_cool": 85.0}))  # lowest safe temperature cleared
    assert first["errors"] == {"safety_heat": WARN_AWAY_OFF_SAFETY_HEAT_BLANK}
    assert "data" not in captured
    second = asyncio.run(flow.async_step_setpoints({**_OK, "safety_cool": 85.0}))
    assert second["step_id"] == "init"
    assert "safety_heat" not in captured["data"]
    assert captured["data"]["away_strategy_main"] == "off_vacation"


def test_no_warning_without_off():
    flow, captured = _flow({**_ENTRY, "safety_heat": 55.0, "safety_cool": 85.0})
    result = asyncio.run(flow.async_step_setpoints(dict(_OK)))
    assert result["step_id"] == "init"
