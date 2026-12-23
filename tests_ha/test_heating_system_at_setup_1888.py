"""Issue #1888: the Heating system choice on the first setup screen, through real Home Assistant.

Occupant view: someone with radiators adds Climate Advisor and picks "Radiators" on the first setup screen. The new
zone starts as a radiators zone straight away: the radiator model starts learning from day one, and Configure > Core
Settings shows "Radiators". Someone who leaves the field alone gets forced air, as before. Reconfiguring the zone
(another thermostat or weather service) keeps the choice.

Real Home Assistant: the config FlowManager (schema and selector validation), the reconfigure and options flows, and
a real, loaded zone with its coordinator on a simulated thermostat.
"""

from __future__ import annotations

from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from tests_ha.house.builder import CA_DOMAIN, SIM_DOMAIN, WEATHER_ENTITY

_PKG = "custom_components.climate_advisor"

_SETPOINTS_OK = {
    "comfort_heat": 68,
    "comfort_cool": 74,
    "setback_heat": 63,
    "setback_cool": 79,
    "sleep_heat": 64,
    "sleep_cool": 72,
}
_SCHEDULE = {
    "zone_name": "Downstairs",
    "wake_time": "06:30:00",
    "sleep_time": "22:30:00",
    "briefing_time": "06:00:00",
}


def _field(result, name: str):
    return next((k for k in result["data_schema"].schema if str(k) == name), None)


async def _run_wizard(hass, core: dict) -> dict:
    """The whole setup wizard with ``core`` on its first screen and defaults everywhere else."""
    flow = hass.config_entries.flow
    result = await flow.async_init(CA_DOMAIN, context={"source": SOURCE_USER})
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "user", result
    field = _field(result, "heating_system")
    assert field is not None, "the first setup screen offers the heating system"
    assert field.default() == "forced_air"
    picker = result["data_schema"].schema[field]
    assert list(picker.config["options"]) == ["forced_air", "radiators", "underfloor", "room_heater"]
    assert picker.config["translation_key"] == "heating_system"
    result = await flow.async_configure(result["flow_id"], core)
    assert result["step_id"] == "unit", result
    result = await flow.async_configure(result["flow_id"], {"temp_unit": "fahrenheit"})
    result = await flow.async_configure(result["flow_id"], _SETPOINTS_OK)
    assert result["step_id"] == "temperature_sources", result
    result = await flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "sensors", result
    result = await flow.async_configure(result["flow_id"], {})
    if result.get("step_id") == "linked_zone":  # Issue #1986: asked because there is another zone; left blank here
        result = await flow.async_configure(result["flow_id"], {})
    assert result["step_id"] == "occupancy", result
    result = await flow.async_configure(result["flow_id"], {})
    result = await flow.async_configure(result["flow_id"], _SCHEDULE)
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    return result


async def test_leaving_the_field_alone_sets_up_a_forced_air_zone(hass) -> None:
    with (
        patch(f"{_PKG}.async_setup_entry", return_value=True),
        patch(f"{_PKG}.async_unload_entry", return_value=True),
    ):
        result = await _run_wizard(
            hass,
            {"weather_entity": "weather.home", "climate_entity": "climate.hall", "notify_service": "notify.notify"},
        )
        assert result["result"].data["heating_system"] == "forced_air"
        await hass.async_block_till_done()
        await hass.config_entries.async_unload(result["result"].entry_id)


async def test_a_value_that_is_not_offered_is_refused(hass) -> None:
    from homeassistant.data_entry_flow import InvalidData

    result = await hass.config_entries.flow.async_init(CA_DOMAIN, context={"source": SOURCE_USER})
    with pytest.raises(InvalidData):
        await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {
                "weather_entity": "weather.home",
                "climate_entity": "climate.hall",
                "heating_system": "wood_stove",
                "notify_service": "notify.notify",
            },
        )
    hass.config_entries.flow.async_abort(result["flow_id"])


async def _new_thermostat(hass, house, name: str) -> str:
    before = {s.entity_id for s in hass.states.async_all("climate")}
    sim = MockConfigEntry(domain=SIM_DOMAIN, title=name, data={**house.sim_entry.data, "name": name})
    sim.add_to_hass(hass)
    assert await hass.config_entries.async_setup(sim.entry_id)
    await hass.async_block_till_done()
    return next(s.entity_id for s in hass.states.async_all("climate") if s.entity_id not in before)


@pytest.mark.house
@pytest.mark.parametrize("system", ["radiators", "room_heater"])
async def test_radiators_chosen_at_setup_run_the_zone_as_radiators_from_day_one(make_house, system: str) -> None:
    house = await make_house(units="us", profile="scripted", initial_indoor_f=72.0)
    hass = house.hass
    climate = await _new_thermostat(hass, house, "Downstairs Thermostat")

    result = await _run_wizard(
        hass,
        {
            "weather_entity": WEATHER_ENTITY,
            "climate_entity": climate,
            "heating_system": system,
            "notify_service": "notify.notify",
        },
    )
    entry = result["result"]
    await house._drain()
    try:
        assert entry.state is ConfigEntryState.LOADED
        assert entry.data["heating_system"] == system
        coordinator = entry.runtime_data
        assert coordinator.config["heating_system"] == system
        # The radiator / underfloor model runs for this zone from the start (forced air: None).
        summary = coordinator.emitter_model_summary()
        assert summary is not None and summary["heating_system"] == system

        # Configure > Core Settings shows the choice made at setup.
        options = hass.config_entries.options
        menu = await options.async_init(entry.entry_id)
        core = await options.async_configure(menu["flow_id"], {"next_step_id": "core"})
        assert core["type"] is FlowResultType.FORM and core["step_id"] == "core"
        assert _field(core, "heating_system").default() == system
        options.async_abort(core["flow_id"])

        # Reconfigure (same thermostat, same weather) keeps it: the form does not ask, and saving does not reset it.
        recon = await hass.config_entries.flow.async_init(
            CA_DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        assert recon["type"] is FlowResultType.FORM and recon["step_id"] == "reconfigure", recon
        assert _field(recon, "heating_system") is None
        recon = await hass.config_entries.flow.async_configure(
            recon["flow_id"],
            {"weather_entity": WEATHER_ENTITY, "climate_entity": climate, "notify_service": "notify.notify"},
        )
        assert recon["type"] is FlowResultType.ABORT and recon["reason"] == "reconfigure_successful", recon
        await house._drain()
        assert entry.data["heating_system"] == system
        assert entry.state is ConfigEntryState.LOADED
        assert entry.runtime_data.config["heating_system"] == system
        assert entry.runtime_data.emitter_model_summary() is not None
    finally:
        if entry.state is ConfigEntryState.LOADED:
            await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
