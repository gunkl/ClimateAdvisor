"""Issue #1986 with #1984: someone comes home during a high-cost period, seen in a linked room.

Occupant view: the schedule, and what it does "If someone comes home", are set on the main zone only. The bedroom has
its own heater and its own temperature. Coming home at 15:40 must do the same in the bedroom as in the house, and what
the bedroom's zone says must match what its thermostat holds.
"""

from __future__ import annotations

import pytest
from homeassistant.util.unit_conversion import TemperatureConverter

from custom_components.climate_advisor import feature_states
from tests_ha.test_linked_zones_1986 import _link, _reload
from tests_ha.test_peak_arrival_1984 import _COLD, _CONFIG, _PEAK, _SAFE_F, _VACATION, _at, _status
from tests_ha.test_zone_param_1418 import _add_zone

pytestmark = pytest.mark.house
_ROOM_HEAT_F = 66.0


@pytest.mark.parametrize("units", ["us", "metric"])
@pytest.mark.parametrize("during", ["off", "lower"])
@pytest.mark.parametrize("choice", ["comfort", "stay"])
async def test_the_room_does_what_the_main_zones_schedule_says(make_house, units, during, choice) -> None:
    start = {**_COLD, "start": _at(13, 50)}
    house = await make_house(**start, units=units, ca_config=_CONFIG, extra_states={_VACATION: "on"})
    hass, main = house.hass, house.ca_entry
    sim, room = await _add_zone(hass, house, "Bedroom", _ROOM_HEAT_F, 78.0)
    try:
        # the room has neither the toggle nor the schedule itself
        own = {k: v for k, v in room.data.items() if k not in ("vacation_toggle_entity", "schedules")}
        hass.config_entries.async_update_entry(room, data=own)
        peak = {**_PEAK, "during_period": during, "on_arrival": choice}
        hass.config_entries.async_update_entry(main, data={**main.data, "schedules": [peak]})
        await _reload(hass, main)
        await _link(hass, room, linked_main_zone=main.entry_id)
        coordinator = room.runtime_data

        def held() -> float:
            state = hass.states.get(room.data["climate_entity"])
            assert state.state == "heat"
            return TemperatureConverter.convert(
                state.attributes["temperature"], hass.config.units.temperature_unit, "°F"
            )

        await house.advance_to(_at(15, 30))
        assert coordinator._occupancy_mode == "vacation"
        empty = held()
        assert empty < _ROOM_HEAT_F - 3

        hass.states.async_set(_VACATION, "off")
        await house.advance_to(_at(15, 42))
        assert coordinator._occupancy_mode == main.runtime_data._occupancy_mode == "home"
        period = feature_states._tou_period(coordinator, coordinator.config)
        text = (await _status(hass, room.entry_id))["automation_status"]
        assert period is not None
        if choice == "comfort":
            expected = _ROOM_HEAT_F
            assert period["usual_temperatures_because"] == "someone_came_home"
            assert "because someone came home" in text
        else:
            expected = held()
            assert expected < _ROOM_HEAT_F - 1
            if during == "off":
                assert expected == pytest.approx(_SAFE_F, abs=0.5)
            shown = TemperatureConverter.convert(period["heating_to"], hass.config.units.temperature_unit, "°F")
            assert shown == pytest.approx(expected, abs=0.6)
            assert "because someone came home" not in text
        for at in (_at(15, 43), _at(16, 35)):
            await house.advance_to(at)
            assert held() == pytest.approx(expected, abs=0.5)
            engine = coordinator.automation_engine
            band = engine._resolved_comfort_band(coordinator.current_classification)
            assert band.floor == pytest.approx(expected, abs=0.5)
            row = coordinator.chart.log.raw_entries()[-1]
            drawn = row.get("hold_lower") if row.get("hold_lower") is not None else row["lower"]
            assert drawn == pytest.approx(expected, abs=0.6)
        await house.advance_to(_at(17, 3))
        assert held() == pytest.approx(_ROOM_HEAT_F, abs=0.5)
    finally:
        for entry in (room, sim):
            await hass.config_entries.async_remove(entry.entry_id)
        await hass.async_block_till_done()
