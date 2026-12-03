"""Issue #1533: Reconfigure of the dev thermostat simulator keeps the occupancy schedules saved by its options flow.

Developer view: Settings -> Devices & services -> the simulator -> Reconfigure used to replace the entry's data with
only the form's fields, so the saved home/away/vacation schedules silently vanished. Dev tooling only; real Home
Assistant flow manager and the real simulator config flow.
"""

from __future__ import annotations

import pytest
import voluptuous as vol
from homeassistant.config_entries import SOURCE_RECONFIGURE
from homeassistant.data_entry_flow import FlowResultType

from tests_ha.house.builder import SIM_DOMAIN

pytestmark = pytest.mark.house

_SCHEDULES = [
    {
        "id": "abc123",
        "name": "Work",
        "days": ["mon", "tue", "wed", "thu", "fri"],
        "start": "09:00:00",
        "end": "17:00:00",
        "target": "away",
    }
]


async def test_reconfigure_keeps_occupancy_schedules(make_house) -> None:
    house = await make_house(units="us", profile="closed_loop", initial_indoor_f=72.0)
    hass, sim = house.hass, house.sim_entry
    hass.config_entries.async_update_entry(sim, data={**sim.data, "occupancy_schedules": _SCHEDULES})

    result = await hass.config_entries.flow.async_init(
        SIM_DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": sim.entry_id}
    )
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "reconfigure", result
    # Submit the form as shown (every field at its pre-filled default), as a developer who only clicks Submit.
    shown = {str(k): k.default() for k in result["data_schema"].schema if k.default is not vol.UNDEFINED}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], shown)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful", result
    await hass.async_block_till_done()

    assert sim.data["occupancy_schedules"] == _SCHEDULES


async def test_reconfigure_lets_a_cleared_optional_field_stay_cleared(make_house) -> None:
    house = await make_house(units="us", profile="closed_loop", initial_indoor_f=72.0)
    hass, sim = house.hass, house.sim_entry
    hass.config_entries.async_update_entry(
        sim, data={**sim.data, "off_offset_heat_f": 0.5, "occupancy_schedules": _SCHEDULES}
    )

    result = await hass.config_entries.flow.async_init(
        SIM_DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": sim.entry_id}
    )
    # Submit every pre-filled required field, but not the optional off offset (the developer cleared it).
    shown = {str(k): k.default() for k in result["data_schema"].schema if k.default is not vol.UNDEFINED}
    assert "off_offset_heat_f" not in shown
    result = await hass.config_entries.flow.async_configure(result["flow_id"], shown)
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reconfigure_successful", result
    await hass.async_block_till_done()

    assert "off_offset_heat_f" not in sim.data
    assert sim.data["occupancy_schedules"] == _SCHEDULES
