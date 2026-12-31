"""Real-HA tests for Issue #1983 (PR A): the lowest and highest safe temperatures.

Occupant story: someone sets Lowest Safe Temperature to 15 °C (59 °F) in Configure > Temperature Setpoints. Saving it
needs no reload: the running zone takes it at once and the Heat Threshold shows it while it sets the heating edge.
Home Assistant's assistant reports the two limits (``describe_zone`` ``safety_limits``) and, asked to check the setup,
names a safe temperature that overrides another temperature on the page.
"""

from __future__ import annotations

import pytest
from homeassistant.helpers import issue_registry as ir

from custom_components.climate_advisor import config_flow
from custom_components.climate_advisor.const import OCCUPANCY_AWAY
from custom_components.climate_advisor.current_hold import active_thresholds_for
from tests_ha.house.builder import CA_DOMAIN
from tests_ha.test_assistant_helper_1864 import CHECK, DESCRIBE, _call, _house, _ours

pytestmark = pytest.mark.house


async def _zone(house, tool: str) -> dict:
    tools, _ = await _ours(house.hass, "homeassistant")
    (zone,) = (await _call(house.hass, tools[tool], zone=house.ca_entry.title)).data["zones"]
    return zone


async def test_describe_zone_reports_the_limits_in_force(make_house) -> None:
    house = await _house(make_house)
    hass, entry = house.hass, house.ca_entry
    zone = await _zone(house, DESCRIBE)
    limits = zone["safety_limits"]
    assert limits["low_set"] is False and limits["high_set"] is False
    # not set: the vacation temperatures in force (here derived from Away -/+ 3 °F), never the Away ones
    assert limits["low"] == float(entry.data.get("setback_heat", 63)) - 3
    assert limits["unit"] == "°F"

    hass.config_entries.async_update_entry(entry, data={**entry.data, "safety_heat": 50.0, "temp_unit": "celsius"})
    await hass.async_block_till_done()
    limits = (await _zone(house, DESCRIBE))["safety_limits"]
    assert limits["low_set"] is True and limits["low"] == 10.0 and limits["unit"] == "°C"


async def test_check_setup_names_a_safe_temperature_that_overrides_another(make_house) -> None:
    house = await _house(make_house)
    hass, entry = house.hass, house.ca_entry
    warmer = float(entry.data.get("setback_heat", 63)) + 1  # above the Away (and Vacation) heating temperature
    hass.config_entries.async_update_entry(entry, data={**entry.data, "safety_heat": warmer})
    await hass.async_block_till_done()
    zone = await _zone(house, CHECK)
    by_check = {p.get("check"): p for p in zone["problems"]}
    problem = by_check["safety_heat_above_heat_warning"]
    assert problem["setting"] == "safety_heat" and "Submit again" not in problem["what_to_do"]


async def test_a_saved_limit_applies_at_once_without_a_reload(make_house) -> None:
    house = await _house(make_house)
    hass, entry, co = house.hass, house.ca_entry, house.coordinator
    floor_away = float(entry.data.get("setback_heat", 63))
    data = {**entry.data, "safety_heat": floor_away + 2}
    config_flow.commit_zone_settings(hass, entry, data)
    await hass.async_block_till_done()
    assert co.config["safety_heat"] == floor_away + 2
    assert ir.async_get(hass).async_get_issue(CA_DOMAIN, f"reload_needed_{entry.entry_id}") is None

    co._occupancy_mode = OCCUPANCY_AWAY
    thresholds = active_thresholds_for(co)
    assert thresholds["provisional"] is False
    assert thresholds["heat"] == floor_away + 2 and thresholds.get("heat_at_safety") is True

    cleared = {k: v for k, v in entry.data.items() if k != "safety_heat"}
    config_flow.commit_zone_settings(hass, entry, cleared)
    await hass.async_block_till_done()
    assert "safety_heat" not in co.config
