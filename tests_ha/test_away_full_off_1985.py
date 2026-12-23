"""Real-HA tests for Issue #1985: a thermostat completely off while nobody is home.

Occupant story: on vacation the thermostat is off and stays off however cold the house gets, also after Home Assistant
restarts. If it drops off the network the usual notice still goes out. Back home the house is heated again. The
assistant names the missing protection, in describe_zone and in check_setup.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from custom_components.climate_advisor import llm
from tests_ha.test_assistant_describe_1943 import _with_llm
from tests_ha.test_assistant_helper_1864 import CHECK, _call, _house, _ours
from tests_ha.test_away_off_assistant_1985 import _entry

pytestmark = pytest.mark.house

_VAC = "input_boolean.vacation"
_FULL = "full_off_away_vacation"
_COLD = {
    "start": datetime(2026, 1, 15, 18, 0, tzinfo=UTC),
    "initial_indoor_f": 58.0,
    "outdoor_f": 15.0,
    "high_f": 25.0,
    "low_f": 10.0,
    "initial_hvac_mode": "heat",
    "extra_states": {_VAC: "on"},
    "ca_config": {
        "vacation_toggle_entity": _VAC,
        "away_strategy_main": _FULL,
        "safety_heat": 60.0,
        "safety_cool": 85.0,
    },
}


def _starts(house, since: int = 0) -> list:
    return [
        c
        for c in house.calls[since:]
        if c.origin.startswith("ca:")
        and c.domain == "climate"
        and c.service in ("set_hvac_mode", "set_temperature", "turn_on")
        and c.data.get("hvac_mode") != "off"
    ]


async def test_it_stays_off_below_the_safe_temperature_and_across_a_restart(make_house) -> None:
    house = await make_house(**_COLD)
    await house.advance(minutes=15)
    assert house.coordinator._occupancy_mode == "vacation"
    assert house.thermostat.mode == "off"
    mark = len(house.calls)
    await house.advance(hours=3)
    assert _starts(house, mark) == []

    mark = len(house.calls)
    await house.restart()
    await house.advance(hours=1)
    assert house.coordinator.automation_engine.full_off_now()
    assert _starts(house, mark) == []
    assert house.thermostat.mode == "off"

    house.hass.states.async_set(_VAC, "off")
    await house.advance(minutes=5)
    assert house.coordinator._occupancy_mode == "home"
    assert house.thermostat.mode == "heat"


async def test_the_assistant_names_the_missing_protection(make_house) -> None:
    house = await _with_llm(await _house(make_house))
    texts = await llm._texts(house.hass, "en", "entity", "selector")
    data = {"climate_entity": "climate.main", "temp_unit": "fahrenheit", "away_strategy_main": _FULL}
    view = {
        "sources_off": ["climate.main"],
        "roles": ["main"],
        "held": None,
        "full_off": ["climate.main"],
        "unprotected": ["heat", "cool"],
    }
    off = llm._describe(house.hass, _entry(data, view), texts)["away_off"]
    assert off["main"] == "Completely off when away or on vacation (no protection)"
    assert off["never_started"] == ["main"] and off["unprotected"] == ["freezing", "overheating"]


async def test_check_setup_names_the_risk(make_house) -> None:
    house = await _house(make_house)
    hass, entry = house.hass, house.ca_entry
    tools, _ = await _ours(hass, "homeassistant")
    hass.config_entries.async_update_entry(entry, data={**entry.data, "away_strategy_main": _FULL})
    await hass.async_block_till_done()
    (zone,) = (await _call(hass, tools[CHECK])).data["zones"]
    found = [p for p in zone["problems"] if p.get("check") == "away_full_off_warning"]
    assert len(found) == 1 and "freeze" in found[0]["what_to_do"]
