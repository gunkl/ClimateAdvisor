"""Issue #1870: the Status tab's indoor sensor cards show each sensor's reading now.

Occupant view: the thermostat's card (and the bedroom's, and any other indoor sensor's) said an old temperature. The
card read the chart's last point, and a chart row is written every 30 minutes (and on HVAC / setpoint / day-type
changes), is an hourly mean on the week and month ranges, and is the end of a past window when the chart is moved back.
On refresh the card first showed the right value (before the chart data arrived), then the older one.

The status payload now carries ``indoor_sensors_now`` (each sensor read now, under the chart rows' own rules, in the
display unit), ``indoor_sensors_meta`` (the sensors named the way the chart names them, so the cards are the same before
and after the chart loads), ``indoor_sensors_now_at`` and ``weather_service_now`` (the weather service's forecast for
this hour, the "weather service says" line). Against 1.0.29 the payload has none of these keys, so every test fails.
"""

from __future__ import annotations

import asyncio
import types
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock

import pytest

from custom_components.climate_advisor.api import ClimateAdvisorStatusView, live_readings_view
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
from custom_components.climate_advisor.engine_inputs import TouAvWindow
from tests.test_api import _make_classification, _make_view_request

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
CLIMATE = "climate.hallway"
BED = "sensor.bedroom_temp"


def _state(value, attributes=None, age_min: float = 1.0):
    s = MagicMock()
    s.state = value
    s.attributes = attributes or {}
    s.last_reported = s.last_updated = NOW - timedelta(minutes=age_min)
    return s


def _coordinator(states: dict, unit: str = "fahrenheit", forecast: list | None = None):
    """A status-view coordinator whose sensor reads are the REAL coordinator methods over ``states``."""
    coord = MagicMock()
    coord.config = {
        "climate_entity": CLIMATE,
        "sleep_indoor_temp_entity": BED,
        "temp_unit": unit,
        "comfort_heat": 68.0,
        "comfort_cool": 74.0,
    }
    coord.hass = MagicMock()
    coord.hass.config.language = "en"
    coord.hass.states.get = lambda eid: states.get(eid)
    coord.data = {}
    coord._get_indoor_temp.return_value = 70.0
    coord._last_outdoor_temp = 50.0
    coord.automation_enabled = True
    coord._occupancy_mode = "home"
    coord.current_classification = _make_classification()
    coord._compute_contact_details.return_value = []
    coord.sensor_health.companion_in_use = None
    coord._v4_store = None
    coord._hourly_forecast_temps = forecast or []
    coord._companion_temp_sensors = lambda: ()
    coord._read_chart_indoor_sensors = types.MethodType(ClimateAdvisorCoordinator._read_chart_indoor_sensors, coord)
    coord.v4_indoor_sensors_meta = types.MethodType(ClimateAdvisorCoordinator.v4_indoor_sensors_meta, coord)
    ae = MagicMock()
    ae._active_tou_av_window.return_value = TouAvWindow()
    ae._manual_override_active = False
    ae._override_confirm_pending = False
    ae._fan_override_active = False
    ae._pre_condition_achieved = False
    ae.is_paused_by_door = False
    coord.automation_engine = ae
    return coord


def _status(coord) -> dict:
    climate = MagicMock()
    climate.state = "heat"
    climate.attributes = {"temperature": 68}
    return asyncio.run(ClimateAdvisorStatusView().get(_make_view_request(coord, climate))).json_data


@pytest.fixture
def now(frozen_now):
    return frozen_now(NOW)


class TestStatusPayload:
    def test_each_sensor_read_now_with_its_name_and_role(self, now):
        states = {
            CLIMATE: _state("heat", {"current_temperature": 70.4, "friendly_name": "Hallway"}),
            BED: _state("66.1", {"friendly_name": "Bedroom"}),
        }
        body = _status(_coordinator(states))
        assert body["indoor_sensors_now"] == {CLIMATE: 70.4, BED: 66.1}
        assert body["indoor_sensors_now_at"] == NOW.isoformat()
        metas = {m["id"]: m for m in body["indoor_sensors_meta"]}
        assert list(metas) == [CLIMATE, BED]
        assert (metas[CLIMATE]["name"], metas[CLIMATE]["role_code"], metas[CLIMATE]["primary"]) == (
            "Hallway",
            "thermostat",
            True,
        )
        assert (metas[BED]["name"], metas[BED]["role_code"], metas[BED]["primary"]) == (
            "Bedroom",
            "bedroom_sensor",
            False,
        )
        assert metas[BED]["role_msg"] == {"key": "status.sensor_role.bedroom_sensor", "params": {}}

    def test_a_new_reading_shows_with_no_new_chart_row(self, now):
        states = {CLIMATE: _state("heat", {"current_temperature": 70.4}), BED: _state("66.1")}
        coord = _coordinator(states)
        assert _status(coord)["indoor_sensors_now"][CLIMATE] == 70.4
        states[CLIMATE] = _state("heat", {"current_temperature": 71.2})
        states[BED] = _state("66.3")
        assert _status(coord)["indoor_sensors_now"] == {CLIMATE: 71.2, BED: 66.3}
        coord._chart_log.append_with_trim.assert_not_called()

    def test_display_unit_like_the_chart(self, now):
        states = {CLIMATE: _state("heat", {"current_temperature": 21.5}), BED: _state("19.0")}
        forecast = [{"datetime": (NOW + timedelta(minutes=20)).isoformat(), "temperature": 50.0}]
        body = _status(_coordinator(states, unit="celsius", forecast=forecast))
        assert body["indoor_sensors_now"] == {CLIMATE: 21.5, BED: 19.0}
        assert body["weather_service_now"] == 10.0

    def test_unreadable_or_stale_sensor_is_null_not_dropped(self, now):
        states = {CLIMATE: _state("heat", {"current_temperature": 70.4}), BED: _state("66.1", age_min=24 * 60)}
        body = _status(_coordinator(states))
        assert body["indoor_sensors_now"] == {CLIMATE: 70.4, BED: None}
        assert [m["id"] for m in body["indoor_sensors_meta"]] == [CLIMATE, BED]
        states[BED] = _state("unavailable")
        assert _status(_coordinator(states))["indoor_sensors_now"][BED] is None

    def test_weather_service_figure_for_this_hour(self, now):
        forecast = [
            {"datetime": (NOW - timedelta(hours=1)).isoformat(), "temperature": 48.0},
            {"datetime": (NOW + timedelta(minutes=10)).isoformat(), "temperature": 51.3},
        ]
        states = {CLIMATE: _state("heat", {"current_temperature": 70.4})}
        assert _status(_coordinator(states, forecast=forecast))["weather_service_now"] == 51.3
        assert _status(_coordinator(states))["weather_service_now"] is None


class TestNeverRaises:
    def test_failed_sensor_read_leaves_empty_readings(self, now):
        coord = MagicMock()
        coord._read_chart_indoor_sensors.side_effect = RuntimeError("boom")
        coord._hourly_forecast_temps = []
        out = live_readings_view(coord, "fahrenheit")
        assert out == {
            "indoor_sensors_now": {},
            "indoor_sensors_meta": [],
            "indoor_sensors_now_at": NOW.isoformat(),
            "weather_service_now": None,
        }

    def test_non_dict_reading_is_ignored(self, now):
        coord = MagicMock()  # an unset MagicMock read (no dict): nothing to show
        coord._hourly_forecast_temps = []
        out = live_readings_view(coord, "fahrenheit")
        assert out["indoor_sensors_now"] == {} and out["indoor_sensors_meta"] == []

    def test_failed_forecast_read_is_null(self, now):
        coord = MagicMock()
        coord._read_chart_indoor_sensors.return_value = {CLIMATE: 70.0}
        coord.v4_indoor_sensors_meta.return_value = [{"id": CLIMATE}]
        coord._hourly_forecast_temps = [object()]  # not a forecast entry: the parser raises
        out = live_readings_view(coord, "fahrenheit")
        assert out["weather_service_now"] is None
        assert out["indoor_sensors_now"] == {CLIMATE: 70.0} and out["indoor_sensors_meta"] == [{"id": CLIMATE}]
