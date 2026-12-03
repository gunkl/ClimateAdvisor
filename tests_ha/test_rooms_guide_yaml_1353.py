"""Issue #1353 (rooms PR 4): the YAML in docs/balancing-manual-registers.md and the README example load and work in
real Home Assistant (template sensors, a 7-day statistics mean that survives the idle system, history_stats, the two
Markdown cards, the weekly digest and the README reminder), so the guide cannot rot silently."""

from __future__ import annotations

import re
from datetime import timedelta
from pathlib import Path

import pytest
import yaml
from homeassistant.helpers.template import Template
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import async_fire_time_changed, async_mock_service
from pytest_homeassistant_custom_component.components.recorder.common import async_wait_recording_done

ROOT = Path(__file__).resolve().parent.parent
GUIDE = (ROOT / "docs" / "balancing-manual-registers.md").read_text(encoding="utf-8")
README = (ROOT / "README.md").read_text(encoding="utf-8")
BLOCKS = [yaml.safe_load(b) for b in re.findall(r"```yaml\n(.*?)```", GUIDE, re.S)]
DEMAND = "sensor.living_room_office_comfort_demand"
CLIMATE = "climate.living_room"


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations():
    """Shadow the suite's autouse fixture: it builds ``hass`` before ``recorder_mock``, which the recorder refuses."""
    yield


@pytest.fixture
def expected_lingering_timers() -> bool:
    return True


async def _tick(hass, freezer, minutes):
    freezer.tick(timedelta(minutes=minutes))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()


def _set(hass, offset, action):
    hass.states.async_set(DEMAND, "satisfied", {"offset_from_main": offset, "zone_hvac_action": action})
    hass.states.async_set(CLIMATE, "heat", {"hvac_action": action})


def test_the_guide_has_the_expected_yaml_blocks():
    assert len(BLOCKS) == 7


async def test_guide_chain(recorder_mock, hass, freezer):
    templates, sensors = [], []
    for block in BLOCKS[:4]:
        templates += block.get("template", [])
        sensors += block.get("sensor", [])
    _set(hass, -2.0, "idle")
    assert await async_setup_component(hass, "sensor", {"sensor": sensors})
    assert await async_setup_component(hass, "template", {"template": templates})
    await hass.async_block_till_done()
    for i in range(7 * 6):  # seven hours of heating, the offset wandering
        _set(hass, [-2.0, -2.5, -3.0][i % 3], "heating")
        await hass.async_block_till_done()
        await async_wait_recording_done(hass)
        await _tick(hass, freezer, 10)
    assert float(hass.states.get("sensor.office_heating_offset").state) in (-2.0, -2.5, -3.0)
    _set(hass, 0.5, "idle")
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)
    await _tick(hass, freezer, 30)
    await async_wait_recording_done(hass)
    assert hass.states.get("sensor.office_heating_offset").state == "unknown"
    mean = hass.states.get("sensor.office_heating_offset_7d_mean")
    assert mean.state not in ("unavailable", "unknown"), "the mean survives the idle system"
    assert float(mean.state) == pytest.approx(-2.5, abs=0.2)
    assert float(hass.states.get("sensor.living_room_heating_hours_7d").state) >= 6

    unit = hass.states.get("sensor.office_heating_offset").attributes.get("unit_of_measurement")
    assert unit == "°F"
    hass.states.async_set("sensor.bedroom_heating_offset_7d_mean", "2.1", {"unit_of_measurement": "°F"})
    hass.states.async_set("sensor.den_heating_offset_7d_mean", "0.4", {"unit_of_measurement": "°F"})
    card = Template(BLOCKS[4]["content"], hass).async_render(parse_result=False)
    assert "Office" in card and "open the register more" in card
    assert "Bedroom" in card and "close the register a bit" in card
    assert "Den" in card and "balanced" in card
    assert "°F from the main sensor" in card
    assert card.index("Office") < card.index("Den") < card.index("Bedroom")

    hass.states.async_set("sensor.living_room_cooling_hours_7d", "8")
    hass.states.async_set("sensor.office_cooling_offset_7d_mean", "-1.6", {"unit_of_measurement": "°F"})
    hass.states.async_set("sensor.bedroom_cooling_offset_7d_mean", "2.4", {"unit_of_measurement": "°F"})
    cool = Template(BLOCKS[5]["content"], hass).async_render(parse_result=False)
    assert cool.index("Bedroom") < cool.index("Office")
    assert "Bedroom**, +2.4 °F from the main sensor: open the register more" in cool
    assert "Office**, -1.6 °F from the main sensor: close the register a bit" in cool

    calls = async_mock_service(hass, "notify", "mobile_app_my_phone")
    assert await async_setup_component(hass, "automation", BLOCKS[6])
    await hass.async_block_till_done()
    await hass.services.async_call(
        "automation", "trigger", {"entity_id": "automation.weekly_register_balance"}, blocking=True
    )
    await hass.async_block_till_done()
    assert len(calls) == 1
    message = calls[0].data["message"]
    assert message.startswith("Office: open the register more")
    assert "Bedroom: close the register a bit" in message


async def test_readme_reminder_automation(hass, freezer):
    section = README.split("Remind yourself to open a register when")[1]
    automation = yaml.safe_load(re.findall(r"```yaml\n(.*?)```", section, re.S)[0])
    calls = async_mock_service(hass, "notify", "mobile_app_my_phone")
    hass.states.async_set(DEMAND, "satisfied")
    assert await async_setup_component(hass, "automation", automation)
    await hass.async_block_till_done()
    hass.states.async_set(DEMAND, "heat_needed")
    await hass.async_block_till_done()
    await _tick(hass, freezer, 31)
    assert calls
