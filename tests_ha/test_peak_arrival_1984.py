"""Real-HA test for Issue #1984: "If someone comes home" during a high-cost period set to Off.

Occupant story: a cold day in a home shown in Celsius, comfort heating 20 °C, and a 15:00-17:00 high-cost period set to
Off. The house is on Vacation when the period starts, and the vacation toggle goes off at 15:40. With "Go to comfort"
heating goes back to 20 °C within about a minute and Status says why; with "Stay with the plan" it stays at the lowest
safe temperature until 17:00.

Real Home Assistant, the real coordinator, the real toggle with its confirmation delay, the real status view.
"""

from __future__ import annotations

import json
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from custom_components.climate_advisor import feature_states
from custom_components.climate_advisor.api import ClimateAdvisorStatusView
from tools.tz_unit_matrix import ha_time_zone_name

pytestmark = pytest.mark.house

# The schedule's times are the home's local clock: follow the HA time zone of the matrix (CA_TEST_HA_TZ).
_TZ = ZoneInfo(ha_time_zone_name() or "UTC")


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 1, 13, hour, minute, tzinfo=_TZ)


_VACATION = "input_boolean.vacation"
_SAFE_F = 60.8  # 16 °C
_PEAK = {
    "id": "peak1",
    "name": "Afternoon Peak",
    "days": ["all"],
    "start": "15:00",
    "end": "17:00",
    "cost_tag": "high",
    "preheat_max": 68.0,
    "during_period": "off",
}
_COLD = {
    "start": _at(13, 50),
    "initial_indoor_f": 68.5,
    "outdoor_f": 30.0,
    "high_f": 38.0,
    "low_f": 25.0,
    "initial_hvac_mode": "heat",
}
_CONFIG = {
    "comfort_heat": 68.0,
    "comfort_cool": 76.0,
    "setback_heat": 60.0,
    "setback_cool": 80.0,
    "safety_heat": _SAFE_F,
    "vacation_toggle_entity": _VACATION,
}


async def _status(hass, entry_id: str) -> dict:
    request = SimpleNamespace(
        app={"hass": hass}, query={"entry_id": entry_id}, method="GET", path="/api/climate_advisor/status", remote="t"
    )
    response = await ClimateAdvisorStatusView().get(request)
    return json.loads(response.text)


@pytest.mark.parametrize(("choice", "held_f"), [("comfort", 68.0), ("stay", _SAFE_F)])
async def test_coming_home_during_an_off_period(make_house, choice, held_f):
    config = {**_CONFIG, "schedules": [{**_PEAK, "on_arrival": choice}]}
    house = await make_house(**_COLD, units="metric", ca_config=config, extra_states={_VACATION: "on"})
    coord = house.coordinator
    await house.advance_to(_at(15, 30))
    assert coord._occupancy_mode == "vacation", "precondition: the house is empty"
    assert house.thermostat.setpoint_f == pytest.approx(_SAFE_F, abs=0.3)

    house.hass.states.async_set(_VACATION, "off")
    await house.advance_to(_at(15, 42))  # the toggle is confirmed after a minute
    assert coord._occupancy_mode == "home"
    assert house.thermostat.setpoint_f == pytest.approx(held_f, abs=0.3)
    text = (await _status(house.hass, house.ca_entry.entry_id))["automation_status"]
    period = feature_states._tou_period(coord, coord.config)
    assert period is not None
    if choice == "comfort":
        assert "because someone came home" in text
        assert period["usual_temperatures_because"] == "someone_came_home"
        assert coord._build_state_dict()["peak_arrival"]["arrived_at"] is not None  # kept across a restart
    else:
        assert "heating off down to 16" in text
        assert period["heating_to"] == pytest.approx(16.0, abs=0.1)

    await house.advance_to(_at(16, 35))  # through a 30-minute cycle
    assert house.thermostat.setpoint_f == pytest.approx(held_f, abs=0.3)
    await house.advance_to(_at(17, 1))
    assert house.thermostat.setpoint_f == pytest.approx(68.0, abs=0.5)
