"""Real-HA tests for Issue #2052: the example automations the assistant gives work in Home Assistant as printed.

Occupant story: someone asks Home Assistant's assistant "How do I set up my ERV?", copies the automation from the
answer, puts in their own bypass switch, and the bypass follows Climate Advisor. The same for a damper, a smart vent, a
child's naps, the wake-up time, a stove and the "I'm heading home" button. Every example is loaded by Home Assistant
itself, and those that use this house's entities are run from the tool's own answer.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
import yaml
from homeassistant.components.llm import async_get_tools
from homeassistant.helpers import llm
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed, async_mock_service

from custom_components.climate_advisor import guide_examples as ge

pytestmark = pytest.mark.house

EXPLAIN = "climate_advisor__explain_setting"
ROOM_ID = "a" * 32
BYPASS = "input_boolean.bypass"


async def _house(make_house, **ca_config: Any):
    house = await make_house(units="us", profile="scripted", initial_indoor_f=72.0, ca_config=ca_config)
    assert await async_setup_component(house.hass, "homeassistant", {})
    assert await async_setup_component(house.hass, "llm", {})
    return house


async def _examples(hass, question: str) -> list[dict[str, Any]]:
    ctx = llm.LLMContext(platform="test", context=None, language="en", assistant="conversation", device_id=None)
    tools = {t.name: t for t in (await async_get_tools(hass, ctx, "homeassistant")).tools}
    result = await tools[EXPLAIN].async_call(hass, llm.ToolInput(EXPLAIN, {"setting": question}), ctx)
    assert result.error is not True, result.data
    return result.data["example_automations"]


async def _load(hass, *texts: str) -> None:
    """Load automations as configuration.yaml would; Home Assistant must accept every one."""
    automations = [item for text in texts for item in yaml.safe_load(text)["automation"]]
    assert await async_setup_component(hass, "automation", {"automation": automations})
    await hass.async_block_till_done()
    loaded = {s.attributes["friendly_name"]: s.state for s in hass.states.async_all("automation")}
    assert loaded == {item["alias"]: "on" for item in automations}


async def _stop(hass) -> None:
    """Turn the automations off, so their time triggers do not outlive the test."""
    await hass.services.async_call("automation", "turn_off", {"entity_id": "all"}, blocking=True)


async def test_home_assistant_accepts_every_example(make_house) -> None:
    house = await _house(make_house)
    hass = house.hass
    texts = [ge.render(example, {}, "celsius") for found in ge.GUIDE_EXAMPLES.values() for example in found]
    await _load(hass, *(text for text in texts if text.startswith("automation:")))
    # the template examples are run in test_runtime_today_2066.py (costs), test_tou_hours_891.py (high-cost hours) and
    # test_heating_feedback_example.py (a thermostat that does not report heating)
    (script,) = [yaml.safe_load(text) for text in texts if text.startswith("script:")]
    assert all(text.startswith(("automation:", "script:", "template:", "rest_command:")) for text in texts)
    assert await async_setup_component(hass, "script", script)
    assert hass.states.get("script.heading_home").state == "off"
    await _stop(hass)


async def test_the_bypass_follows_the_zones_own_recommendation(make_house) -> None:
    house = await _house(make_house, ventilation_outdoor_air_entity=BYPASS)
    hass = house.hass
    (example,) = await _examples(hass, "How do I set up my ERV?")
    assert example["filled_in_for_zone"] == house.ca_entry.title and "not_in_this_zone_yet" not in example
    (automation,) = yaml.safe_load(example["yaml"])["automation"]
    signal = automation["triggers"][0]["entity_id"]
    assert signal.endswith("outdoor_air_ventilation_recommended") and hass.states.get(signal) is not None
    await _load(hass, example["yaml"])
    calls = {state: async_mock_service(hass, "switch", f"turn_{state}") for state in ("on", "off")}
    for state in ("on", "off"):
        hass.states.async_set(signal, state)
        await hass.async_block_till_done()
        (call,) = calls[state]
        assert call.data["entity_id"] == ["switch.your_erv_bypass"]


async def test_the_damper_and_the_vent_follow_the_rooms(make_house) -> None:
    room = {"id": ROOM_ID, "name": "Den", "sensor": "sensor.den", "drives": "heat", "when": "always"}
    house = await _house(make_house, rooms=[room])
    hass = house.hass
    examples = await _examples(hass, "How do I set up smart vents?")
    assert all("filled_in_for_zone" in e and "not_in_this_zone_yet" not in e for e in examples), examples
    damper, vent = (yaml.safe_load(e["yaml"])["automation"][0] for e in examples)
    active, priority = damper["triggers"][0]["entity_id"]
    demand = vent["triggers"][0]["entity_id"]
    assert "den" in demand and all(hass.states.get(e) is not None for e in (active, priority, demand))
    for entity, state in ((active, "off"), (priority, "none"), (demand, "unavailable")):
        hass.states.async_set(entity, state)
    await hass.async_block_till_done()
    await _load(hass, *(e["yaml"] for e in examples))
    closed, opened, moved = (
        async_mock_service(hass, "cover", name) for name in ("close_cover", "open_cover", "set_cover_position")
    )

    hass.states.async_set(priority, "heating")
    await hass.async_block_till_done()
    assert len(opened) == 1 and not closed  # steering is not active yet
    hass.states.async_set(active, "on")
    await hass.async_block_till_done()
    assert [c.data["entity_id"] for c in closed] == [["cover.your_upstairs_damper"]]
    hass.states.async_set(active, "off")
    await hass.async_block_till_done()
    assert len(opened) == 2 and len(closed) == 1

    for state, action, position in (
        ("heat_needed", "heating", 100),
        ("satisfied", "heating", 30),
        ("satisfied", "idle", None),  # nothing runs: the vent stays where it is
        ("cool_needed", "cooling", 100),
        ("heat_needed", "cooling", 30),
        ("unavailable", None, None),
    ):
        before = len(moved)
        hass.states.async_set(demand, state, {"zone_hvac_action": action} if action else {})
        await hass.async_block_till_done()
        assert [c.data["position"] for c in moved[before:]][-1:] == ([] if position is None else [position]), state


async def test_the_zones_own_values_change_from_the_examples(make_house) -> None:
    """Naps, the wake-up time, a stove and the "I'm heading home" button, on the zone's real entities."""
    house = await _house(make_house)
    hass = house.hass
    texts = [(await _examples(hass, feature))[0]["yaml"] for feature in ("temperatures", "schedule", "learning")]
    hass.states.async_set("binary_sensor.your_workday_sensor", "off")
    hass.states.async_set("sensor.your_stove_pipe_temperature", "70")
    await _load(hass, *texts)

    def state_of(text: str) -> str:
        entity_id = yaml.safe_load(text)["automation"][0]["actions"][0]["target"]["entity_id"]
        return hass.states.get(entity_id).state

    for nap, wanted in (("on", 71.0), ("off", 68.0)):
        hass.states.async_set("schedule.your_nap_time", nap)
        await house._drain()
        assert float(state_of(texts[0])) == wanted

    assert state_of(texts[1]) != "08:30:00"
    evening = dt_util.now().replace(hour=18, minute=0, second=0, microsecond=0)
    async_fire_time_changed(hass, evening if evening > dt_util.now() else evening + timedelta(days=1))
    await house._drain()
    assert state_of(texts[1]) == "08:30:00"

    for reading, wanted in (("200", "off"), ("75", "on")):
        hass.states.async_set("sensor.your_stove_pipe_temperature", reading)
        await house._drain()
        assert state_of(texts[2]) == wanted

    (button,) = await _examples(hass, "arrival")
    assert f"entry_id: {house.ca_entry.entry_id}" in button["yaml"]
    assert await async_setup_component(hass, "script", yaml.safe_load(button["yaml"]))
    assert house.coordinator.arrival.describe() is None
    await hass.services.async_call("script", "heading_home", blocking=True)
    assert house.coordinator.arrival.describe() is not None
    await _stop(hass)
