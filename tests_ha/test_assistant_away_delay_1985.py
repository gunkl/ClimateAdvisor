"""Issue #1985: the assistant says a thermostat is off while nobody is home only once the delay after leaving is over.

Occupant story: everyone leaves with a delay of 30 minutes. Until it is over the house keeps its home temperature, so
"is the heating off now?" must not get a yes. After it, the assistant says it is off and what starts it again.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from tests_ha.test_assistant_describe_1943 import _describe, _with_llm

pytestmark = pytest.mark.house

HOME = "input_boolean.home"


async def test_off_while_away_is_described_only_after_the_delay(make_house) -> None:
    house = await _with_llm(
        await make_house(
            start=datetime(2026, 1, 15, 16, 0, tzinfo=UTC),
            initial_indoor_f=68.0,
            outdoor_f=25.0,
            high_f=32.0,
            low_f=18.0,
            initial_hvac_mode="heat",
            extra_states={HOME: "on"},
            ca_config={
                "home_toggle_entity": HOME,
                "away_strategy_main": "off_restart_away_vacation",
                "away_delay_minutes": 30,
            },
        )
    )
    await house.advance(minutes=12)
    at_home = await _describe(house)
    house.hass.states.async_set(HOME, "off")
    await house.advance(minutes=20)  # longer than the usual 15 minutes, shorter than this zone's 30
    waiting = await _describe(house)
    assert waiting["occupancy"] == "away"
    assert waiting["away_off"]["in_force"] is False and waiting["away_off"]["sources_off"] == []
    assert waiting["aiming_for"] == at_home["aiming_for"], "the home temperature stays until the delay is over"
    await house.advance(minutes=15)
    away = await _describe(house)
    assert away["away_off"]["in_force"] is True
    assert away["away_off"]["restarts_past_safe_temperature"] == ["main"]
    assert away["thermostat_mode"] == "off"
