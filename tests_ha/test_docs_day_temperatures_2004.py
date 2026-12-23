"""Issue #2004: the docs recipe "Different temperatures through the day" works as printed.

Occupant story: warmer in the morning, another temperature while working from home, normal in between, set per weekday
in a Schedule helper. The YAML is read from the docs, so the recipe can't drift from what Home Assistant accepts.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

pytestmark = pytest.mark.house

_START = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)
_DOC = Path(__file__).resolve().parents[1] / "docs" / "configuration-options.md"


def _recipe() -> str:
    text = _DOC.read_text(encoding="utf-8").split("#### Different temperatures through the day", 1)[1]
    return text.split("```yaml\n", 1)[1].split("```", 1)[0]


async def test_the_docs_recipe_follows_the_slots(make_house):
    house = await make_house(
        units="us",  # the recipe is printed in Fahrenheit
        start=_START,
        initial_indoor_f=68.0,
        outdoor_f=35.0,
        high_f=45.0,
        low_f=28.0,
        initial_hvac_mode="heat",
        startup="settled",
        ca_config={"wake_time": "00:00:00", "sleep_time": "23:59:00", "comfort_heat": 68.0, "comfort_cool": 76.0},
    )
    hass = house.hass
    heat_id, cool_id = (
        next(
            e.entity_id
            for e in er.async_entries_for_config_entry(er.async_get(hass), house.ca_entry.entry_id)
            if e.unique_id == f"{house.ca_entry.entry_id}_{key}"
        )
        for key in ("comfort_heat", "comfort_cool")
    )
    now = dt_util.now().replace(second=0, microsecond=0)

    def at(minutes: int) -> str:
        return (now + timedelta(minutes=minutes)).strftime("%H:%M:%S")

    # two slots back to back (the schedule stays on, only its data changes), then no slot
    day = now.strftime("%A").lower()
    slots = [
        {"from": at(10), "to": at(20), "data": {"heat": 70, "cool": 74}},
        {"from": at(20), "to": at(30), "data": {"heat": 72}},
    ]
    assert await async_setup_component(
        hass, "schedule", {"schedule": {"day_temperatures": {"name": "Day temperatures", day: slots}}}
    )
    recipe = _recipe()
    for printed, mine in (("heating", heat_id), ("cooling", cool_id)):
        recipe = recipe.replace(f"number.living_room_comfortable_{printed}_temperature", mine)
    config = yaml.safe_load(recipe)
    assert await async_setup_component(hass, "automation", config)
    await house._drain()
    automation = hass.states.get("automation.different_temperatures_through_the_day")
    assert automation is not None and automation.state == "on", "Home Assistant accepts the automation as printed"

    seen = []
    for _ in range(4):
        await house.advance(minutes=5 if not seen else 10)
        heat, cool = (float(hass.states.get(e).state) for e in (heat_id, cool_id))
        seen.append((heat, cool, round(house.thermostat.setpoint_f)))
    # the second slot leaves the cooling temperature out: the normal one applies
    assert seen == [(68.0, 76.0, 68), (70.0, 74.0, 70), (72.0, 76.0, 72), (68.0, 76.0, 68)]
    assert not house.coordinator.automation_engine._manual_override_active
    # the schedule's own timer for next week, which Home Assistant only cancels when the entity goes away
    await hass.data["entity_components"]["schedule"].async_remove_entity("schedule.day_temperatures")
