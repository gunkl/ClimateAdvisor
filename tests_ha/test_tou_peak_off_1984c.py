"""Real-HA test for Issue #1984 (part C): a high-cost period set to "During the period: Off".

Occupant story: a cold day in a home shown in Celsius, comfort heating 20 °C, lowest safe temperature 16 °C, and a
15:00-17:00 high-cost period whose schedule says Off (pre-heat no higher than 20 °C, so no pre-heat first). From
15:00 the thermostat is set to heat at 16 °C, so heating stays off while the house coasts down and the thermostat
itself heats if it gets to 16 °C. The Heat Threshold sensor, the Status sentence and describe_zone say so. When the
room reaches 16 °C the Activity log records it once (no notification). At 17:00 heating goes back to 20 °C on time.

Real Home Assistant, the real coordinator (its own edge timer and 5-minute check), the real status view.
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
    "schedules": [_PEAK],
}


async def _status(hass, entry_id: str) -> dict:
    request = SimpleNamespace(
        app={"hass": hass}, query={"entry_id": entry_id}, method="GET", path="/api/climate_advisor/status", remote="t"
    )
    response = await ClimateAdvisorStatusView().get(request)
    return json.loads(response.text)


async def test_off_holds_heating_at_the_safe_temperature_and_returns_on_time(make_house):
    house = await make_house(**_COLD, units="metric", ca_config=dict(_CONFIG))
    coord = house.coordinator
    await house.advance_to(_at(14, 55))
    assert coord._current_classification is not None and coord._current_classification.hvac_mode == "heat"
    assert house.thermostat.setpoint_f == pytest.approx(68.0, abs=0.5), "precondition: comfort before the period"

    await house.advance_to(_at(15, 1))
    assert house.thermostat.mode == "heat"
    assert house.thermostat.setpoint_f == pytest.approx(_SAFE_F, abs=0.3)  # on time: the edge timer, not 15:30
    heat = house.sensor("heat_threshold")
    assert float(heat.state) == pytest.approx(16.0, abs=0.1)
    assert heat.attributes.get("context") == "tou_peak_off"
    body = await _status(house.hass, house.ca_entry.entry_id)
    assert "heating off down to 16" in body["automation_status"]
    period = feature_states._tou_period(coord, coord.config)
    assert period is not None and period["during"] == "off" and period["heating_to"] == pytest.approx(16.0, abs=0.1)

    # The room coasts down to the safe temperature: recorded once, and nothing else is sent.
    house.set_indoor(61.0)
    await house.advance_to(_at(15, 40))
    await house.advance_to(_at(16, 20))
    reached = [e for e in coord._event_log if e.get("type") == "tou_peak_floor_reached"]
    assert len(reached) == 1 and reached[0]["mode"] == "heat"
    assert reached[0]["limit_f"] == pytest.approx(_SAFE_F, abs=0.1)
    assert house.thermostat.setpoint_f == pytest.approx(_SAFE_F, abs=0.3)

    await house.advance_to(_at(17, 1))
    assert house.thermostat.setpoint_f == pytest.approx(68.0, abs=0.5)  # on time, before the 17:30 cycle
    assert house.sensor("heat_threshold").attributes.get("context") != "tou_peak_off"
    assert feature_states._tou_period(coord, coord.config) is None
