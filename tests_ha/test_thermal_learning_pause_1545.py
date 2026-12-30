"""Real-HA tests for Issue #1545: the per-zone "Thermal learning" switch.

Occupant story: a wood stove is lit for the evening. The owner turns the zone's Thermal learning switch off so the
stove's heat is not learned as the furnace's. While it is off the zone keeps heating and cooling as before, the
models keep predicting, but nothing new is learned: the chart rows are marked, no model refits. Turning the switch
back on does not resume at once: the stove's heat lingers in the house, so learning stays excluded for one more
hour. The choice survives a Home Assistant restart. Real Home Assistant, the real coordinator and switch entity.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from custom_components.climate_advisor.api import ClimateAdvisorStatusView
from custom_components.climate_advisor.learning_exclusion import PAUSE_TAIL_S

pytestmark = pytest.mark.house

_START = datetime(2026, 1, 15, 14, 0, tzinfo=UTC)


async def _house(make_house):
    return await make_house(
        start=_START,
        initial_indoor_f=68.0,
        outdoor_f=35.0,
        high_f=45.0,
        low_f=28.0,
        initial_hvac_mode="heat",
        startup="settled",
    )


def _switch_entity_id(house) -> str:
    from homeassistant.helpers import entity_registry as er

    reg = er.async_get(house.hass)
    ent = next(
        e
        for e in er.async_entries_for_config_entry(reg, house.ca_entry.entry_id)
        if e.unique_id == f"{house.ca_entry.entry_id}_thermal_learning"
    )
    return ent.entity_id


async def _turn(house, on: bool) -> None:
    await house.hass.services.async_call(
        "switch", "turn_on" if on else "turn_off", {"entity_id": _switch_entity_id(house)}, blocking=True
    )
    await house._drain()


async def test_switch_exists_and_is_on_by_default(make_house):
    house = await _house(make_house)
    assert house.state(_switch_entity_id(house)).state == "on"
    assert house.coordinator.learning_pause.exclusion() == frozenset()


async def test_turning_it_off_marks_rows_and_blocks_fits_then_a_one_hour_tail(make_house):
    house = await _house(make_house)
    co = house.coordinator
    await _turn(house, False)
    assert house.state(_switch_entity_id(house)).state == "off"
    assert co.learning_pause.exclusion() == {"paused"}
    assert co.learning_pause.fits_blocked() is True
    assert co.v4.start_fit("nightly") is False  # the nightly refit is skipped
    assert co.learning_pause.indoor_f() is None  # no observation is fed

    co.chart.add_occupancy_row("occupancy_change")  # a real chart_log write site
    assert co.chart.log.raw_entries()[-1].get("learn_excl") == ["paused"]
    # the zone still heats: the pause stops learning, not control
    assert house.thermostat.mode == "heat"

    await _turn(house, True)
    assert house.state(_switch_entity_id(house)).state == "on"
    assert co.learning_pause.exclusion() == {"paused"}  # the after-heat tail
    await house.advance(seconds=PAUSE_TAIL_S - 600)
    assert co.learning_pause.exclusion() == {"paused"}
    await house.advance(seconds=900)
    assert co.learning_pause.exclusion() == frozenset()
    co.chart.add_occupancy_row("occupancy_change")
    assert "learn_excl" not in co.chart.log.raw_entries()[-1]


async def test_the_pause_survives_a_restart_and_keeps_the_switch_off(make_house):
    house = await _house(make_house)
    await _turn(house, False)
    await house.advance(minutes=10)
    await house._drain()
    await house.coordinator._async_save_state()
    await house.restart(down_for_seconds=120)
    co = house.coordinator
    assert co.learning_pause.enabled is False
    assert house.state(_switch_entity_id(house)).state == "off"
    assert co.learning_pause.exclusion() == {"paused"}
    assert co.v4.start_fit("nightly") is False


async def test_the_tail_survives_a_restart(make_house):
    house = await _house(make_house)
    await _turn(house, False)
    await _turn(house, True)
    await house.coordinator._async_save_state()
    await house.restart(down_for_seconds=300)
    assert house.coordinator.learning_pause.exclusion() == {"paused"}
    await house.advance(seconds=PAUSE_TAIL_S)
    assert house.coordinator.learning_pause.exclusion() == frozenset()


async def test_the_switch_on_one_zone_does_not_pause_another_instance_state(make_house):
    """Control: a house that never touched the switch learns normally (the exclusion is not global)."""
    house = await _house(make_house)
    house.coordinator.chart.add_occupancy_row("occupancy_change")
    assert "learn_excl" not in house.coordinator.chart.log.raw_entries()[-1]
    assert house.coordinator.learning_pause.indoor_f() is not None


async def _status(house) -> dict:
    request = SimpleNamespace(
        app={"hass": house.hass}, query={}, method="GET", path="/api/climate_advisor/status", remote="t"
    )
    return json.loads((await ClimateAdvisorStatusView().get(request)).text)


async def test_the_status_endpoint_shows_the_pause_and_the_tail(make_house):
    """The Status tab reads ``thermal_learning`` from this payload: it must carry the live state."""
    house = await _house(make_house)
    assert (await _status(house))["thermal_learning"]["excluded"] is False
    await _turn(house, False)
    tl = (await _status(house))["thermal_learning"]
    assert tl["switch_on"] is False and tl["reasons"] == ["paused"] and tl["paused_since"]
    await _turn(house, True)
    tl = (await _status(house))["thermal_learning"]
    assert tl["switch_on"] is True and tl["reasons"] == ["paused"] and tl["tail_until"]


async def test_a_pause_between_polls_marks_the_row_written_at_the_moment_it_starts(make_house):
    house = await _house(make_house)
    co = house.coordinator
    await house.advance(minutes=7)  # between two 30-minute polls
    before = len(co.chart.log.raw_entries())
    await _turn(house, False)
    rows = co.chart.log.raw_entries()[before:]
    assert rows and rows[0].get("learn_excl") == ["paused"]
    assert all("learn_excl" in r for r in rows)
