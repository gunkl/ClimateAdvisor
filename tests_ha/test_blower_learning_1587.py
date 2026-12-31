"""Real-HA tests for Issue #1587 step 4: blower balancing learning and the tests while away.

Occupant story: a forced-air house with a cold den and a warm loft. Blower Balancing Learning is on (the default).
Everyone leaves; about ten minutes later, with heating idle, Climate Advisor runs the furnace blower on its own for 15
minutes to learn whether that evens out the rooms, then turns it back to auto. The result shows on the Rooms panel
and on the Fan Status sensor. No test runs while someone is home (unless Blower Tests While Home is on), in
observe-only, or while the "Outdoor air not suitable" entity is on; a blower the person changes during a test is
theirs and Climate Advisor leaves it alone. Real Home Assistant: the real coordinator, its timers and listeners, the
simulated thermostat, the sensor platform and the Rooms endpoint.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.climate_advisor.api import ClimateAdvisorStatusView
from custom_components.climate_advisor.const import OCCUPANCY_TOGGLE_CONFIRM_SECONDS

pytestmark = pytest.mark.house

MAIN = "sensor.hall_temperature"
DEN = "sensor.den_temperature"
LOFT = "sensor.loft_temperature"
HOME = "input_boolean.home"
AIR = "binary_sensor.outdoor_air_poor"
ROOMS = [
    {"id": "a" * 32, "name": "Den", "sensor": DEN},
    {"id": "b" * 32, "name": "Loft", "sensor": LOFT},
]
_TEMP_F = {"unit_of_measurement": "°F", "device_class": "temperature"}
_READINGS = {MAIN: "70.0", DEN: "66.0", LOFT: "74.0"}
_START = datetime(2026, 1, 15, 18, 0, tzinfo=UTC)  # a winter day, outside the sleep window


async def _house(make_house, *, home: str = "on", **ca: Any):
    house = await make_house(
        units="us",
        fan="hvac_fan",
        contacts=[],
        profile="scripted",
        startup="settled",
        start=_START,
        initial_indoor_f=70.0,
        outdoor_f=55.0,
        high_f=60.0,
        low_f=45.0,
        initial_hvac_mode="heat",
        extra_states={**_READINGS, HOME: home},
        ca_config={
            "indoor_temp_source": "sensor",
            "indoor_temp_entity": MAIN,
            "rooms": ROOMS,
            "home_toggle_entity": HOME,
            "fan_min_runtime_per_hour": 0,
            "comfort_heat": 62,
            "setback_heat": 58,
            **ca,
        },
    )
    _read_rooms(house)
    await house.advance(minutes=1)
    return house


def _read_rooms(house, readings: dict[str, str] | None = None) -> None:
    for entity_id, value in (readings or _READINGS).items():
        house.hass.states.async_set(entity_id, value, _TEMP_F, force_update=True)


async def _minutes(house, minutes: int, readings: dict[str, str] | None = None) -> None:
    """Advance a minute at a time, the room sensors reporting every minute."""
    for _ in range(minutes):
        _read_rooms(house, readings)
        await house.advance(minutes=1)


async def _leave(house) -> None:
    house.hass.states.async_set(HOME, "off")
    await house.advance(seconds=OCCUPANCY_TOGGLE_CONFIRM_SECONDS + 5)


def _ca_fan_modes(house, since: int = 0) -> list[str]:
    return [
        c.data["fan_mode"]
        for c in house.calls[since:]
        if c.origin.startswith("ca:") and c.domain == "climate" and c.service == "set_fan_mode"
    ]


async def _status(house) -> dict:
    request = SimpleNamespace(
        app={"hass": house.hass}, query={}, method="GET", path="/api/climate_advisor/status", remote="t"
    )
    return json.loads((await ClimateAdvisorStatusView().get(request)).text)


def _live(house):
    return house.coordinator._blower_balance_live()


async def test_a_blower_test_runs_after_everyone_leaves(make_house) -> None:
    house = await _house(make_house)
    await _minutes(house, 20)
    assert _ca_fan_modes(house) == [], "no test while someone is home"
    assert house.thermostat.action in ("idle", "off"), "precondition: heating idle"

    await _leave(house)
    assert house.coordinator._occupancy_mode == "away"
    await _minutes(house, 8)
    assert _ca_fan_modes(house) == [], "the first test waits about ten minutes after the home empties"
    await _minutes(house, 5)
    assert _ca_fan_modes(house) == ["on"]
    assert house.thermostat.fan_mode == "on"
    live = _live(house)
    assert live.trial is not None
    status = house.coordinator.blower_balance_status()
    assert status is not None and "until" in status
    assert house.coordinator.data["blower_balance"]["testing"] is True
    assert house.sensor("fan_status").attributes["blower_balance"]["testing"] is True
    assert house.sensor("fan_status").state == "active"
    assert (await _status(house))["blower_test"]["until"] == status["until"]
    assert house.coordinator.automation_engine.fan_owner._blower_trial_running is True
    assert not house.coordinator.automation_engine.fan_owner.override_active, "the test's own blower is not an override"

    # the rooms even out while the blower runs; after 15 minutes it goes back to auto
    await _minutes(house, 16, {MAIN: "70.0", DEN: "68.0", LOFT: "72.0"})
    assert _ca_fan_modes(house) == ["on", "auto"]
    assert house.thermostat.fan_mode == "auto"
    assert live.trial is None
    assert live.store.trials_today == 1 and live.store.off_pending is None
    results = live.store.results.get("heating|closed|longer") or []
    assert len(results) == 1 and results[0].source == "trial" and results[0].occupancy == "away"
    assert results[0].improvement_f > 0.5

    # what the person sees: the Fan Status attribute and the Rooms panel view
    attribute = house.sensor("fan_status").attributes["blower_balance"]
    assert attribute["learning"] is True and attribute["testing"] is False
    assert attribute["verdicts"]["heating|closed|longer"] == "unknown"  # one run: not known yet
    view = house.coordinator.blower_balance_view()
    assert view["verdicts"]["heating|closed|longer"]["runs"] == 1
    # the learning is saved with the zone's state
    assert house.coordinator._build_state_dict()["blower_balance"]["results"]["heating|closed|longer"]

    # no second test within the hour
    await _minutes(house, 30)
    assert _ca_fan_modes(house) == ["on", "auto"]


async def test_the_rooms_endpoint_carries_the_verdicts(make_house, hass_client, hass_admin_user) -> None:
    house = await _house(make_house)
    refresh = await house.hass.auth.async_create_refresh_token(hass_admin_user, "https://example.com/app")
    client = await hass_client(house.hass.auth.async_create_access_token(refresh))
    body = await (await client.get("/api/climate_advisor/rooms", params={"zone": house.ca_entry.entry_id})).json()
    section = body["blower_balance"]
    assert section["learning"] is True and section["trial"] is None and section["trials_today"] == 0
    assert section["context"] == "heating|closed|longer" and section["verdict_now"] == "unknown"
    assert len(section["verdicts"]) == 16
    assert (await _status(house))["blower_test"] is None


async def test_the_person_changing_the_blower_during_a_test_keeps_it(make_house) -> None:
    house = await _house(make_house)
    await _leave(house)
    await _minutes(house, 13)
    assert _ca_fan_modes(house) == ["on"], "precondition: a test runs"
    await house.occupant_sets_fan_mode("auto")
    await _minutes(house, 6)  # an earlier reading could be the one from before the test
    assert _live(house).trial is None
    since = len(house.calls)
    await house.occupant_sets_fan_mode("on")  # the person's own blower now
    await _minutes(house, 20)
    assert _ca_fan_modes(house, since) == [], "Climate Advisor never stops the person's blower"
    assert house.thermostat.fan_mode == "on"


async def test_no_test_in_observe_only(make_house) -> None:
    house = await _house(make_house)
    await house.set_automation(False)
    await _leave(house)
    await _minutes(house, 30)
    assert _ca_fan_modes(house) == []
    assert _live(house).trial is None


async def test_no_test_while_the_outdoor_air_is_not_suitable(make_house) -> None:
    house = await _house(make_house, outdoor_air_block_entity=AIR)
    house.hass.states.async_set(AIR, "on", {})
    await _leave(house)
    await _minutes(house, 30)
    assert _ca_fan_modes(house) == []


async def test_no_test_with_learning_off(make_house) -> None:
    house = await _house(make_house, blower_balance_learning=False)
    await _leave(house)
    await _minutes(house, 30)
    assert _ca_fan_modes(house) == []
    assert house.coordinator.blower_balance_view() == {"learning": False}


async def test_tests_at_home_need_the_setting_and_a_bigger_spread(make_house) -> None:
    house = await _house(make_house, blower_trials_when_home=True)
    await _minutes(house, 15, {MAIN: "70.0", DEN: "68.5", LOFT: "71.5"})  # 1.5 F: enough away, not at home
    assert _ca_fan_modes(house) == []
    await _minutes(house, 6)  # the 5-minute check
    assert _ca_fan_modes(house) == ["on"], "a 4 F spread at home starts a test with the setting on"
    assert _live(house).trial is not None and _live(house).trial.home


async def test_an_owed_blower_off_is_sent_after_a_restart(make_house) -> None:
    house = await _house(make_house)
    await _leave(house)
    await _minutes(house, 13)
    assert house.thermostat.fan_mode == "on", "precondition: a test runs"
    await house.restart()
    _read_rooms(house)
    await _minutes(house, 2)
    assert house.thermostat.fan_mode == "auto", "the test's blower is turned back off after a restart"
    await _minutes(house, 10)
    assert _live(house).store.off_pending is None
