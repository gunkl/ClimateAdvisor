"""Real-HA tests for Issue #2066: runtime entities and the cost examples, as the assistant gives them.

Occupant story: somebody with a gas furnace asks the assistant what heating costs, pastes the answer into
configuration.yaml, and gets a figure for today and one for this month that follow their thermostat.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
import yaml
from homeassistant.components.llm import async_get_tools
from homeassistant.helpers import llm
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.climate_advisor import guide_examples as ge

pytestmark = pytest.mark.house

EXPLAIN = "climate_advisor__explain_setting"
_HOUSE: dict[str, Any] = {
    "units": "us",
    "startup": "settled",
    "profile": "scripted",
    "start": datetime(2026, 1, 15, 14, 0, tzinfo=UTC),
    "initial_indoor_f": 70.0,
    "outdoor_f": 35.0,
    "high_f": 40.0,
    "low_f": 28.0,
    "initial_hvac_mode": "heat",
}


async def _heat(house) -> float:
    """The room is cold, so the thermostat heats for about half an hour, then stops. Returns the hours it heated."""
    house.set_indoor(house.thermostat.setpoint_f - 4)
    for _ in range(60):
        await house.advance(seconds=10)
        if house.thermostat.action == "heating":
            break
    assert house.thermostat.action == "heating"
    start = dt_util.utcnow()
    await house.advance(minutes=30)
    house.set_indoor(house.thermostat.setpoint_f + 3)
    for _ in range(60):
        await house.advance(seconds=10)
        if house.thermostat.action != "heating":
            break
    assert house.thermostat.action != "heating"
    return (dt_util.utcnow() - start).total_seconds() / 3600


async def _examples(hass) -> list[dict[str, Any]]:
    ctx = llm.LLMContext(platform="test", context=None, language="en", assistant="conversation", device_id=None)
    tools = {t.name: t for t in (await async_get_tools(hass, ctx, "homeassistant")).tools}
    result = await tools[EXPLAIN].async_call(
        hass, llm.ToolInput(EXPLAIN, {"setting": "What does heating cost me per day?"}), ctx
    )
    assert result.error is not True, result.data
    return result.data["example_automations"]


@pytest.mark.parametrize("expected_lingering_timers", [True])  # the utility meters' own midnight resets
async def test_the_examples_turn_the_hours_into_money(make_house, expected_lingering_timers) -> None:
    house = await make_house(**_HOUSE)
    hass = house.hass
    for component in ("homeassistant", "llm"):
        assert await async_setup_component(hass, component, {})
    flat, gas, variable = await _examples(hass)
    assert "sensor.your_electricity_price" in variable["replace_with_your_own"]
    assert flat["filled_in_for_zone"] == house.ca_entry.title and "not_in_this_zone_yet" not in flat
    bodies = [yaml.safe_load(example["yaml"]) for example in (flat, gas)]
    templates = [block for body in bodies for block in body["template"]]
    meters = {name: meter for body in bodies for name, meter in body["utility_meter"].items()}
    assert await async_setup_component(hass, "template", {"template": templates})
    assert await async_setup_component(hass, "utility_meter", {"utility_meter": meters})
    await hass.async_block_till_done()

    first = await _heat(house)
    hours = float(house.sensor("heating_runtime_today").state)
    assert hours == pytest.approx(first, abs=0.02)
    assert float(house.sensor("cooling_runtime_today").state) == 0.0

    def value(entity: str) -> float:
        return float(hass.states.get(entity).state)

    assert value("sensor.heating_and_cooling_cost_today") == pytest.approx(hours * 3.5 * 0.30, abs=0.01)
    assert value("sensor.gas_heating_cost_today") == pytest.approx(hours * 0.8 * 1.50, abs=0.01)
    assert value("sensor.gas_heating_cost_this_month") == pytest.approx(hours * 0.8 * 1.50, abs=0.02)


async def test_the_entities_are_made_for_statistics_and_follow_the_blower(make_house) -> None:
    house = await make_house(**_HOUSE)
    fan = house.sensor("fan_runtime_today")
    assert fan.attributes["unit_of_measurement"] == "h" and fan.attributes["device_class"] == "duration"
    assert fan.attributes["state_class"] == "total_increasing"
    house.set_indoor(76.0)
    await house.occupant_sets_fan_mode("on")
    await house.advance(minutes=30)
    await house.occupant_sets_fan_mode("auto")
    await house.advance(minutes=10)
    assert float(house.sensor("fan_runtime_today").state) == pytest.approx(0.5, abs=0.02)


async def test_a_restart_keeps_the_hours_of_the_day(make_house) -> None:
    house = await make_house(**_HOUSE)
    heated = await _heat(house)
    before = float(house.sensor("heating_runtime_today").state)
    assert before == pytest.approx(heated, abs=0.02)
    await house.restart()
    assert float(house.sensor("heating_runtime_today").state) == pytest.approx(before, abs=0.01)


@pytest.mark.parametrize("expected_lingering_timers", [True])  # the utility meters' own midnight resets
async def test_a_changing_price_counts_every_minute_at_its_own_price(hass, freezer, expected_lingering_timers) -> None:
    example = ge.GUIDE_EXAMPLES["cost_estimate"][2]
    body = yaml.safe_load(ge.render(example, {}, "fahrenheit"))
    freezer.move_to("2026-01-15T18:00:00+00:00")

    async def minutes(action: str, price: str, count: int) -> None:
        hass.states.async_set("climate.your_thermostat", "heat", {"hvac_action": action})
        hass.states.async_set("sensor.your_electricity_price", price, {"unit_of_measurement": "USD/kWh"})
        await hass.async_block_till_done()
        for _ in range(count):
            freezer.tick(60)
            async_fire_time_changed(hass)
            await hass.async_block_till_done()

    await minutes("idle", "0.20", 0)
    for domain in ("sensor", "template", "utility_meter"):
        assert await async_setup_component(hass, domain, {domain: body[domain]})
    await hass.async_block_till_done()
    await minutes("heating", "0.20", 30)
    await minutes("heating", "0.40", 30)  # the price doubles in the middle of the run
    await minutes("idle", "0.40", 10)
    await minutes("fan", "0.40", 10)

    today = hass.states.get("sensor.variable_heating_and_cooling_cost_today")
    assert float(today.state) == pytest.approx(0.5 * 3.5 * 0.20 + 0.5 * 3.5 * 0.40, abs=0.02)
    assert today.attributes["unit_of_measurement"] == "USD"
    month = hass.states.get("sensor.variable_heating_and_cooling_cost_this_month")
    assert float(month.state) == pytest.approx(float(today.state), abs=0.001)


@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_the_month_keeps_adding_up_when_the_day_starts_again(hass, expected_lingering_timers) -> None:
    """Heating runtime today drops to zero every night; the month's cost must not drop or count a day twice."""
    example = ge.GUIDE_EXAMPLES["cost_estimate"][1]
    body = yaml.safe_load(ge.render(example, {}, "fahrenheit"))
    runtime = "sensor.your_zone_heating_runtime_today"
    hass.states.async_set(runtime, "0.0")
    for domain in ("template", "utility_meter"):
        assert await async_setup_component(hass, domain, {domain: body[domain]})
    await hass.async_block_till_done()
    for hours in ("2.0", "5.0", "unavailable", "5.0", "0.0", "1.0", "3.0"):
        hass.states.async_set(runtime, hours)
        await hass.async_block_till_done()
    month = hass.states.get("sensor.gas_heating_cost_this_month")
    assert float(month.state) == pytest.approx((5.0 + 3.0) * 0.8 * 1.50, abs=0.01)
