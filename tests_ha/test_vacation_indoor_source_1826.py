"""Real-HA test for Issue #1826: on a vacation night the bedroom sensor is not the room's reading.

Occupant story: you are away on vacation (setback 60 F / 82 F). The thermostat reads 59 F, inside its swing of the
floor; the bedroom sensor reads 57.4 F, about 2 F colder. Climate Advisor used to judge the empty house by the bedroom
(the sleep window is a clock rule) and logged a false ``comfort_undertemp`` incident every night. Now the room's reading
on a vacation night is the thermostat's, the Status reading and the incident scan agree, and coming home brings the
bedroom sensor back (one announced switch, the occupancy change recorded with the toggle that moved it).

Drives the real coordinator, listeners, 60-second toggle confirmation and incident scan (nothing in the path is mocked).
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from custom_components.climate_advisor.const import OCCUPANCY_TOGGLE_CONFIRM_SECONDS

pytestmark = pytest.mark.house

_VAC = "input_boolean.vacation"
_BEDROOM = "sensor.house_bedroom"
_HOUSE = {
    "profile": "scripted",
    "start": datetime(2026, 1, 15, 2, 0, tzinfo=UTC),  # inside the 20:30 -> 06:30 sleep window
    "initial_indoor_f": 59.0,
    "outdoor_f": 30.0,
    "high_f": 38.0,
    "low_f": 22.0,
    "initial_hvac_mode": "heat",
    "extra_states": {_VAC: "on", _BEDROOM: "57.4"},
    "ca_config": {
        "vacation_toggle_entity": _VAC,
        "sleep_indoor_temp_entity": _BEDROOM,
        "sleep_time": "20:30",
        "wake_time": "06:30",
        "setback_heat": 63,  # vacation floor = away - 3 = 60
        "setback_cool": 79,  # vacation ceiling = away + 3 = 82
    },
}


def _comfort_incidents(coord) -> list[dict]:
    classes = ("comfort_undertemp", "comfort_violation")
    return [e for e in coord._event_log if e.get("type") == "incident_detected" and e.get("incident_class") in classes]


def _rows(coord, kind: str) -> list[dict]:
    return [e for e in coord._event_log if e.get("type") == kind]


async def _vacation_night(make_house):
    house = await make_house(**_HOUSE)
    await house.advance(minutes=15)
    co = house.coordinator
    assert co._occupancy_mode == "vacation", "precondition: vacation from the live toggle"
    return house


async def test_the_vacation_band_is_judged_against_the_thermostat_not_the_bedroom(make_house) -> None:
    house = await _vacation_night(make_house)
    co = house.coordinator
    assert co._resolve_active_comfort_band() == (60.0, 82.0)
    assert co._get_indoor_temp() == pytest.approx(59.0)  # not the bedroom's 57.4
    co._event_log[:] = [e for e in co._event_log if e.get("type") != "incident_detected"]
    co._detect_and_emit_incidents()
    assert _comfort_incidents(co) == []
    await co.async_refresh()
    assert co.data["sleep_indoor_sensor_active"] is False
    assert co.data["indoor_temp"] == pytest.approx(59.0)


async def test_a_real_shortfall_on_the_thermostat_still_raises_the_incident(make_house) -> None:
    house = await _vacation_night(make_house)
    co = house.coordinator
    house.set_indoor(58.0)  # past the 1.5 F swing below the 60 F vacation floor
    co._event_log[:] = [e for e in co._event_log if e.get("type") != "incident_detected"]
    co._detect_and_emit_incidents()
    (incident,) = _comfort_incidents(co)
    assert incident["incident_class"] == "comfort_undertemp"
    assert incident["indoor_f"] == pytest.approx(58.0) and incident["indoor_primary_f"] == pytest.approx(58.0)


async def test_coming_home_brings_the_bedroom_sensor_back_and_records_who_moved_the_mode(make_house) -> None:
    house = await _vacation_night(make_house)
    co = house.coordinator
    house.hass.states.async_set(_VAC, "off")
    await house.advance(seconds=OCCUPANCY_TOGGLE_CONFIRM_SECONDS * 2)
    assert co._occupancy_mode == "home"
    assert co._get_indoor_temp() == pytest.approx(57.4)  # asleep and home: the bedroom again
    (row,) = [r for r in _rows(co, "occupancy_mode_changed") if r["new_occupancy"] == "home"]
    assert (row["old_occupancy"], row["trigger_entity"]) == ("vacation", _VAC)
    assert row["toggle_states"] == {_VAC: "off"}
    switches = [r for r in _rows(co, "indoor_source_changed") if r["to_entity"] == _BEDROOM]
    assert [r["reason_key"] for r in switches] == ["status.indoor_source.reason_sleep_started"]
