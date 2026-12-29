"""Issue #2119: during the Delay After Leaving, the assistant and Next Automation say when it ends and what starts then.

Occupant story: "Why is the heating still on? We left." The house waits 30 minutes before it changes, and both the
assistant and the Next Automation card now say so, only while it waits.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor import i18n
from custom_components.climate_advisor.const import ATTR_NEXT_AUTOMATION_ACTION, ATTR_NEXT_AUTOMATION_TIME
from tests_ha.test_assistant_describe_1943 import _describe, _with_llm

pytestmark = pytest.mark.house

HOME, VACATION = "input_boolean.home", "input_boolean.vacation"
AWAY_TEMPERATURES, OFF = "Change to the Away temperatures", "Off while nobody is home"


async def _house(make_house, strategy: str = "setback"):
    house = await _with_llm(
        await make_house(
            start=datetime(2026, 1, 15, 16, 0, tzinfo=UTC),
            initial_indoor_f=68.0,
            outdoor_f=25.0,
            high_f=32.0,
            low_f=18.0,
            initial_hvac_mode="heat",
            extra_states={HOME: "on", VACATION: "off"},
            ca_config={
                "home_toggle_entity": HOME,
                "vacation_toggle_entity": VACATION,
                "away_strategy_main": strategy,
                "away_delay_minutes": 30,
            },
        )
    )
    await house.advance(minutes=12)
    return house


async def _toggle(house, entity: str, value: str) -> None:
    """Change who is home, and wait out the one-minute confirmation and a little more."""
    house.hass.states.async_set(entity, value)
    await house.advance(minutes=5)


async def _said(house, then: str) -> dict:
    """The wait is described, and the card and the assistant say the same step at the same time."""
    zone = await _describe(house)
    wait = zone["delay_after_leaving"]
    ends = datetime.fromisoformat(wait["ends"])
    assert timedelta(minutes=20) < ends - dt_util.now() < timedelta(minutes=30)
    assert wait == {"ends": wait["ends"], "then": then, "until_then": "nothing is changed for Away yet"}
    assert (zone["next_automation_action"], zone["next_automation_time"]) == (then, i18n.format_time(ends, "en"))
    return zone


async def _silent(house) -> dict:
    """No wait: no field, and the card names neither step."""
    zone = await _describe(house)
    assert "delay_after_leaving" not in zone
    assert str(house.coordinator.data[ATTR_NEXT_AUTOMATION_ACTION]) not in (AWAY_TEMPERATURES, OFF)
    return zone


@pytest.mark.parametrize(
    ("strategy", "then"),
    [("setback", AWAY_TEMPERATURES), ("off_restart_away_vacation", OFF), ("off_away_vacation", OFF)],
)
async def test_the_wait_is_said_until_it_is_over(make_house, strategy: str, then: str) -> None:
    house = await _house(make_house, strategy)
    at_home = await _silent(house)
    mark = len(house.calls)
    await _toggle(house, HOME, "off")
    waiting = await _said(house, then)
    assert waiting["occupancy"] == "away" and waiting["aiming_for"] == at_home["aiming_for"]
    assert not [c for c in house.calls[mark:] if c.domain == "climate"], "the thermostat hears nothing during the wait"
    await house.advance(minutes=20)
    still = await _describe(house)
    assert still["delay_after_leaving"] == waiting["delay_after_leaving"], "the same moment for the whole wait"

    ends = datetime.fromisoformat(waiting["delay_after_leaving"]["ends"])
    while dt_util.now() <= ends:
        await house.advance(minutes=1)
    away = await _silent(house)
    assert away["aiming_for"] != at_home["aiming_for"] or away["thermostat_mode"] == "off", "it changed when it said"


async def test_coming_back_early_ends_it(make_house) -> None:
    house = await _house(make_house)
    before = house.coordinator.data[ATTR_NEXT_AUTOMATION_ACTION], house.coordinator.data[ATTR_NEXT_AUTOMATION_TIME]
    await _toggle(house, HOME, "off")
    await _said(house, AWAY_TEMPERATURES)
    await _toggle(house, HOME, "on")
    await _silent(house)
    after = house.coordinator.data[ATTR_NEXT_AUTOMATION_ACTION], house.coordinator.data[ATTR_NEXT_AUTOMATION_TIME]
    assert after == before


@pytest.mark.parametrize(("strategy", "then"), [("setback", AWAY_TEMPERATURES), ("off_restart_away_vacation", OFF)])
async def test_vacation_ends_it_and_vacation_to_away_waits_again(make_house, strategy: str, then: str) -> None:
    house = await _house(make_house, strategy)
    await _toggle(house, HOME, "off")
    await _said(house, then)
    await _toggle(house, VACATION, "on")
    vacation = await _silent(house)
    assert vacation["occupancy"] == "vacation"
    await _toggle(house, VACATION, "off")
    waiting = await _said(house, then)
    assert waiting["occupancy"] == "away"
    assert "home temperature" not in str(waiting["delay_after_leaving"]), "the house comes from Vacation"
    await house.advance(minutes=31)
    await _silent(house)


async def test_after_a_restart_the_wait_is_over_and_nothing_is_said(make_house) -> None:
    house = await _house(make_house)
    await _toggle(house, HOME, "off")
    await _said(house, AWAY_TEMPERATURES)
    await house.restart()
    await house.advance(minutes=6)  # past the startup settling, still inside the old wait
    assert house.coordinator._occupancy_mode == "away"
    await _silent(house)
