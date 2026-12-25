"""Issue #2085: a time-of-use schedule that applies only in certain months, with the helper the assistant gives.

Occupant story: high-cost hours only from June to September. The person asks Home Assistant's assistant, makes the
helper from the answer and picks it as "Only while this is on". On October 1 the schedule stops applying by itself.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
import yaml
from homeassistant.components.llm import async_get_tools
from homeassistant.helpers import llm
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

pytestmark = pytest.mark.house

EXPLAIN = "climate_advisor__explain_setting"
HELPER = "binary_sensor.summer_tou_months"
PEAK = {
    "id": "peak",
    "name": "Peak",
    "days": ["all"],
    "start": "16:00",
    "end": "21:00",
    "cost_tag": "high",
    "condition_entity": HELPER,
}


async def _example(hass) -> dict:
    assert await async_setup_component(hass, "homeassistant", {})
    assert await async_setup_component(hass, "llm", {})
    ctx = llm.LLMContext(platform="test", context=None, language="en", assistant="conversation", device_id=None)
    tools = {t.name: t for t in (await async_get_tools(hass, ctx, "homeassistant")).tools}
    question = {"setting": "How do I use a TOU schedule only in summer?"}
    result = await tools[EXPLAIN].async_call(hass, llm.ToolInput(EXPLAIN, question), ctx)
    (example,) = result.data["example_automations"]
    return yaml.safe_load(example["yaml"])


@pytest.mark.parametrize("expected_lingering_timers", [True])  # Home Assistant's own clock tick for now()
async def test_the_schedule_stops_applying_when_the_last_month_ends(make_house, expected_lingering_timers) -> None:
    house = await make_house(
        outdoor_f=80.0,
        high_f=90.0,
        low_f=66.0,
        initial_indoor_f=73.0,
        start=datetime(2026, 9, 30, 18, 0, tzinfo=UTC),
        ca_config={"schedules": [PEAK]},
    )
    hass = house.hass
    assert await async_setup_component(hass, "template", await _example(hass))
    await hass.async_block_till_done()

    async def applies() -> bool:
        await house.advance(minutes=31)  # the regular 30-minute cycle reads the helper
        found = house.coordinator._tou_schedule_filter
        assert not found.failed_open, "the helper must be readable"
        assert [s.id for s in found.kept] + [s.id for s, _ in found.skipped] == ["peak"]
        return bool(found.kept)

    assert dt_util.now().month == 9 and hass.states.get(HELPER).state == "on"
    assert await applies()

    await house.advance_to(dt_util.start_of_local_day(datetime(2026, 10, 1, 12)).astimezone(UTC))
    await house.advance(minutes=2)
    assert dt_util.now().month == 10 and hass.states.get(HELPER).state == "off"
    assert not await applies()
