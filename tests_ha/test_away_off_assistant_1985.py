"""Real-HA tests for Issue #1985: the assistant's describe_zone and check_setup for "Off while nobody is home".

Occupant story: asked "is the boiler off while we are away?", describe_zone gives each thermostat's When away choice
in the form's own English words, whether it is in force now, the thermostats off now, the edges held at the safe
temperatures and those temperatures in the zone's unit; a zone with the default choice has no such field. check_setup
says when a thermostat is set to Off with a safe temperature blank (the Vacation temperature is used instead).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from homeassistant.config_entries import ConfigEntryState

from custom_components.climate_advisor import llm
from tests_ha.test_assistant_describe_1943 import _with_llm
from tests_ha.test_assistant_helper_1864 import CHECK, _call, _house, _ours

pytestmark = pytest.mark.house


def _entry(data, view=None):
    engine = SimpleNamespace(away_off_view=lambda: view)
    stub = SimpleNamespace(data={}, automation_engine=engine)
    return SimpleNamespace(
        entry_id="stubzone", title="Stub", state=ConfigEntryState.LOADED, runtime_data=stub, data=data
    )


async def test_describe_zone_gives_the_when_away_choices_and_the_hold(make_house) -> None:
    house = await _with_llm(await _house(make_house))
    texts = await llm._texts(house.hass, "en", "entity", "selector")
    data = {
        "climate_entity": "climate.main",
        "second_climate_entity": "climate.second",
        "temp_unit": "celsius",
        "away_strategy_main": "off_vacation",
        "away_strategy_second": "off_away_vacation",
        "safety_heat": 50.0,
        "safety_cool": 86.0,
    }
    view = {"sources_off": ["climate.main", "climate.second"], "roles": ["main", "second"], "held": "both"}
    zone = llm._describe(house.hass, _entry(data, view), texts)
    assert zone["away_off"] == {
        "main": "Off on vacation",
        "extra": "Off when away or on vacation",
        "in_force": True,
        "sources_off": ["climate.main", "climate.second"],
        "held": "both",
        "safety_minimum": 10.0,
        "safety_maximum": 30.0,
    }

    # not in force now (somebody home): the choices stand, nothing is off or held
    zone = llm._describe(house.hass, _entry({**data, "away_strategy_second": "setback"}, None), texts)
    assert zone["away_off"]["in_force"] is False and zone["away_off"]["sources_off"] == []
    assert zone["away_off"]["held"] is None and zone["away_off"]["extra"] == "Away temperatures"

    # the default choice: no field at all
    plain = {k: v for k, v in data.items() if not k.startswith("away_strategy")}
    assert "away_off" not in llm._describe(house.hass, _entry(plain), texts)


async def test_check_setup_names_a_blank_safe_temperature_while_a_thermostat_is_off(make_house) -> None:
    house = await _house(make_house)
    hass, entry = house.hass, house.ca_entry
    tools, _ = await _ours(hass, "homeassistant")
    hass.config_entries.async_update_entry(entry, data={**entry.data, "away_strategy_main": "off_vacation"})
    await hass.async_block_till_done()
    (zone,) = (await _call(hass, tools[CHECK])).data["zones"]
    checks = {p.get("check"): p for p in zone["problems"]}
    assert "away_off_safety_heat_blank_warning" in checks and "away_off_safety_cool_blank_warning" in checks
    assert "Vacation" in checks["away_off_safety_heat_blank_warning"]["what_to_do"]

    hass.config_entries.async_update_entry(entry, data={**entry.data, "safety_heat": 50.0, "safety_cool": 86.0})
    await hass.async_block_till_done()
    (zone,) = (await _call(hass, tools[CHECK])).data["zones"]
    assert not {p.get("check") for p in zone["problems"]} & {
        "away_off_safety_heat_blank_warning",
        "away_off_safety_cool_blank_warning",
    }
