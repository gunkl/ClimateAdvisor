"""Issue #1986: a linked room zone's chart rows and forecast carry its main zone, on two real loaded zones.

Occupant view: a bedroom zone linked to the main zone records what the main zone does next to its own history, so its
learning can tell its own heater from the warmth that comes from there. The main zone and unlinked zones record nothing
new, and an unavailable or removed main zone never breaks the room zone.
"""

from __future__ import annotations

from datetime import timedelta

from homeassistant.config_entries import ConfigEntryState
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor.linked_zones import LINK_MAIN
from tests_ha.test_zone_param_1418 import _add_zone


async def test_a_linked_room_zone_records_its_main_zone(make_house) -> None:
    house = await make_house(units="us", profile="scripted", initial_indoor_f=70.0)
    hass = house.hass
    added = []
    try:
        added.extend(await _add_zone(hass, house, "Bedroom", 66.0, 78.0))
        room_entry, main_entry = added[1], house.ca_entry
        room, main = room_entry.runtime_data, main_entry.runtime_data
        main_climate = main.config["climate_entity"]

        async def tick() -> list[dict]:
            before = room.chart.log.entry_count
            room._async_thermal_sample_tick(dt_util.utcnow() + timedelta(minutes=5))
            await hass.async_block_till_done()
            return [r for r in room.chart.log.raw_entries()[before:] if r.get("event") == "linked_zone_change"]

        assert await tick() == []  # not linked: no extra row, no column
        assert room._neighbour_forecast(dt_util.now()) is None
        assert all("near_u" not in r for r in room.chart.log.raw_entries())

        room.config[LINK_MAIN] = main_entry.entry_id
        rows = await tick()
        assert len(rows) == 1
        assert rows[0]["near_u"] == 0.0
        assert abs(rows[0]["near_f"] - main.readings.indoor_reading().primary_value) < 0.01
        assert await tick() == []  # nothing moved

        state = hass.states.get(main_climate)
        hass.states.async_set(main_climate, state.state, {**state.attributes, "hvac_action": "heating"})
        assert [r["near_u"] for r in await tick()] == [1.0]
        assert all("near_u" not in r for r in main.chart.log.raw_entries())

        expected = room._neighbour_forecast(dt_util.now())
        assert expected is not None
        assert expected.temp_at(dt_util.utcnow().timestamp()) is not None
        assert (
            room.predictions.control_house_stepper() is None
            or room.predictions.control_house_stepper().step is not None
        )
        # the chart the dashboard reads never gets the raw degrees F
        assert all("near_f" not in r for r in room.chart.get_chart_data()["state_log"])

        # the main zone gone (deleted, or not loaded after a restart): the room carries on alone
        room.config[LINK_MAIN] = "gone"
        assert room.chart.neighbour_columns() == {}
        assert room._neighbour_forecast(dt_util.now()) is None
        assert await tick() == []
        room.config[LINK_MAIN] = room_entry.entry_id  # a zone is never its own main zone
        assert room.chart.neighbour_columns() == {}
    finally:
        for entry in reversed(added):
            if entry.state is ConfigEntryState.LOADED:
                await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
