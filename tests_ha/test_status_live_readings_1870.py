"""Real-HA test for Issue #1870: the Status tab's indoor sensor cards show each sensor's reading now.

Occupant story: the hallway thermostat and a bedroom sensor each have a card on the Status tab. The cards read the
chart's last logged point, which is written every 30 minutes (and on HVAC / setpoint / day-type changes), so after the
house warmed a degree the thermostat's card still said the old temperature. The status payload now carries every indoor
sensor's reading now (``indoor_sensors_now``), named like the chart names them (``indoor_sensors_meta``), and the cards
show those. Real Home Assistant, the real coordinator, sensor reads and status view.

Prove the test is not vacuous with ``scripts/revert_proof.py origin/main tests_ha/test_status_live_readings_1870.py``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from custom_components.climate_advisor.api import ClimateAdvisorStatusView
from tests_ha.house.builder import CLIMATE_ENTITY

pytestmark = pytest.mark.house

BED = "sensor.house_bedroom_temperature"
_ATTRS = {"unit_of_measurement": "°F", "device_class": "temperature", "friendly_name": "Bedroom"}


async def _status(house) -> dict:
    request = SimpleNamespace(
        app={"hass": house.hass}, query={}, method="GET", path="/api/climate_advisor/status", remote="t"
    )
    return json.loads((await ClimateAdvisorStatusView().get(request)).text)


async def test_cards_read_now_not_the_last_chart_row(make_house) -> None:
    house = await make_house(
        profile="scripted",
        start=datetime(2026, 1, 15, 14, 0, tzinfo=UTC),
        initial_indoor_f=70.0,
        outdoor_f=45.0,
        high_f=50.0,
        low_f=35.0,
        extra_states={BED: "66.0"},
        ca_config={"sleep_indoor_temp_entity": BED},
    )
    house.hass.states.async_set(BED, "66.0", _ATTRS)
    await house.advance(seconds=10)

    body = await _status(house)
    assert body["indoor_sensors_now"][CLIMATE_ENTITY] == pytest.approx(house.thermostat.indoor_f, abs=0.05)
    assert body["indoor_sensors_now"][BED] == 66.0
    metas = {m["id"]: m for m in body["indoor_sensors_meta"]}
    assert metas[CLIMATE_ENTITY]["role_code"] == "thermostat"
    assert metas[BED]["role_code"] == "bedroom_sensor" and metas[BED]["name"] == "Bedroom"

    # The house warms a degree and the bedroom cools: no chart row is written, the payload says so anyway.
    rows_before = len(house.coordinator._chart_log.raw_entries())
    climate = house.hass.states.get(CLIMATE_ENTITY)
    house.hass.states.async_set(CLIMATE_ENTITY, climate.state, {**climate.attributes, "current_temperature": 71.2})
    house.hass.states.async_set(BED, "65.3", _ATTRS)
    await house.hass.async_block_till_done()
    assert len(house.coordinator._chart_log.raw_entries()) == rows_before, "precondition: no new chart row"

    body = await _status(house)
    assert body["indoor_sensors_now"] == {CLIMATE_ENTITY: 71.2, BED: 65.3}
    last = house.coordinator._chart_log.raw_entries()[-1].get("indoor_sensors") or {}
    assert last.get(CLIMATE_ENTITY) != 71.2, "the chart's last row still holds the old reading"

    # A sensor that drops out reads null (the card then falls back to the chart's last point), and keeps its card.
    house.hass.states.async_set(BED, "unavailable", _ATTRS)
    body = await _status(house)
    assert body["indoor_sensors_now"][BED] is None
    assert BED in {m["id"] for m in body["indoor_sensors_meta"]}
