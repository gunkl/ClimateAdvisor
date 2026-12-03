"""Issue #1353 / #1775: the YAML in docs/room-radiator-valves.md and the README radiator example load and work in real
Home Assistant (the automation schema, the templated ``for`` holds, the service calls), so the guide cannot rot
silently. Climate Advisor itself never commands a valve; these are the user's automations."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import async_fire_time_changed, async_mock_service

ROOT = Path(__file__).resolve().parent.parent
GUIDE = (ROOT / "docs" / "room-radiator-valves.md").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
GUIDE_BLOCKS = [yaml.safe_load(b) for b in re.findall(r"```yaml\n(.*?)```", GUIDE, re.S)]
README_BLOCK = yaml.safe_load(
    re.findall(
        r"```yaml\n(.*?)```", README.split("Radiators or underfloor heating: let a smart radiator valve")[1], re.S
    )[0]
)
DEMAND = "sensor.living_room_office_comfort_demand"
HEAT_EDGE = "sensor.living_room_heat_threshold"


@pytest.fixture
def expected_lingering_timers() -> bool:
    return True


async def _tick(hass, freezer, minutes):
    freezer.tick(timedelta(minutes=minutes))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def _demand(hass, state, system):
    hass.states.async_set(DEMAND, state, {"heating_system": system})


def test_the_new_guide_and_the_readme_example_have_the_expected_yaml_blocks():
    assert len(GUIDE_BLOCKS) == 2
    assert [len(b["automation"]) for b in GUIDE_BLOCKS] == [1, 2]
    assert len(README_BLOCK["automation"]) == 1
    assert "(docs/room-radiator-valves.md)" in README
    assert "(room-radiator-valves.md)" in (ROOT / "docs" / "balancing-manual-registers.md").read_text(encoding="utf-8")


@pytest.mark.parametrize("block", [GUIDE_BLOCKS[0], README_BLOCK], ids=["guide", "readme"])
async def test_trv_follows_the_comfort_range_edge_on_a_radiator_zone_only(hass, block):
    calls = async_mock_service(hass, "climate", "set_temperature")
    _demand(hass, "satisfied", "radiators")
    hass.states.async_set(HEAT_EDGE, "70.0")
    assert await async_setup_component(hass, "automation", block)
    await hass.async_block_till_done()

    hass.states.async_set(HEAT_EDGE, "66.5")  # the zone drops to the sleep band
    await hass.async_block_till_done()
    assert [(c.data["entity_id"], c.data["temperature"]) for c in calls] == [(["climate.office_trv"], 66.5)]

    hass.states.async_set(HEAT_EDGE, "unavailable")
    await hass.async_block_till_done()
    assert len(calls) == 1, "no number to follow, no call"

    _demand(hass, "satisfied", "forced_air")
    hass.states.async_set(HEAT_EDGE, "69.0")
    await hass.async_block_till_done()
    assert len(calls) == 1, "a ducted zone does nothing"

    _demand(hass, "satisfied", "underfloor")
    hass.states.async_set(HEAT_EDGE, "70.0")
    await hass.async_block_till_done()
    assert calls[-1].data["temperature"] == 70.0 and len(calls) == 2


@pytest.mark.parametrize(
    ("system", "open_after", "close_after"),
    [("radiators", 10, 20), ("underfloor", 20, 45)],
)
async def test_valve_switch_opens_and_closes_after_the_holds(hass, freezer, system, open_after, close_after):
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    _demand(hass, "satisfied", system)
    assert await async_setup_component(hass, "automation", GUIDE_BLOCKS[1])
    await hass.async_block_till_done()

    _demand(hass, "heat_needed", system)
    await hass.async_block_till_done()
    await _tick(hass, freezer, open_after - 1)
    assert not on, "held for less than the wait"
    await _tick(hass, freezer, 2)
    assert len(on) == 1 and on[0].data["entity_id"] == ["switch.office_radiator_valve"]

    for closing in ("satisfied", "cool_needed"):
        _demand(hass, "heat_needed", system)
        await hass.async_block_till_done()
        off.clear()
        _demand(hass, closing, system)
        await hass.async_block_till_done()
        await _tick(hass, freezer, close_after - 1)
        assert not off, f"{closing} held for less than the wait"
        await _tick(hass, freezer, 2)
        assert len(off) == 1, closing


async def test_valve_switch_ignores_a_ducted_zone(hass, freezer):
    on = async_mock_service(hass, "switch", "turn_on")
    off = async_mock_service(hass, "switch", "turn_off")
    _demand(hass, "satisfied", "forced_air")
    assert await async_setup_component(hass, "automation", GUIDE_BLOCKS[1])
    await hass.async_block_till_done()
    _demand(hass, "heat_needed", "forced_air")
    await hass.async_block_till_done()
    await _tick(hass, freezer, 60)
    _demand(hass, "satisfied", "forced_air")
    await hass.async_block_till_done()
    await _tick(hass, freezer, 60)
    assert not on and not off
