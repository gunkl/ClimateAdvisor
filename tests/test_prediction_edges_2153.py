"""Issue #2153: the predicted indoor line and the ventilation readings on incomplete input.

A forecast row without a time, an unreadable one or one without a temperature must not change the rest of the line, and
a ventilator that cannot be read counts as not running.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor import indoor_prediction as ip
from custom_components.climate_advisor.const import CONF_VENTILATION_OUTDOOR_AIR_ENTITY
from custom_components.climate_advisor.outdoor_air_live import OutdoorAirLive

NOW = datetime(2026, 5, 11, 12, 0, tzinfo=UTC)
CONFIG = {"comfort_heat": 70.0, "comfort_cool": 75.0, "setback_heat": 60.0, "setback_cool": 80.0}


def _row(hours: int, temperature: float | None) -> dict:
    return {"datetime": (NOW + timedelta(hours=hours)).isoformat(), "temperature": temperature}


def _local(hours: int) -> str:
    return dt_util.as_local(NOW + timedelta(hours=hours)).isoformat()


def _step(start: float, setpoint: float | None, mode: str | None) -> float:
    return ip._simulate_indoor_physics_v3(
        start, 65.0, -0.05, 3.0, 1.0, setpoint, comfort_heat=70.0, comfort_cool=75.0, hvac_mode=mode
    )


@pytest.mark.parametrize(("start", "setpoint", "mode"), [(66.0, 70.0, "heat"), (80.0, 75.0, "cool")])
def test_a_step_without_a_mode_takes_it_from_the_setpoint(start: float, setpoint: float, mode: str) -> None:
    assert _step(start, setpoint, None) == _step(start, setpoint, mode)
    assert _step(start, setpoint, None) != _step(start, None, None)


def test_the_breach_time_skips_rows_whose_time_cannot_be_read() -> None:
    rows = [{"temp": 80.0}, {"ts": "soon", "temp": 80.0}, {"ts": NOW.isoformat(), "temp": 80.0}]
    assert ip._find_ceiling_breach_time(rows, 75.0) == NOW


@pytest.mark.tz_sensitive  # Issue #2160: a row belongs to the household's date
def test_a_day_is_judged_by_its_readable_rows() -> None:
    rows = [{"temperature": 99.0}, _row(1, None), _row(0, 50.0)]
    assert ip._compute_day_hvac_modes(rows, NOW) == {dt_util.as_local(NOW).date(): "heat"}


def test_unreadable_forecast_rows_leave_the_line_as_it_is() -> None:
    good = [_row(1, 50.0), _row(2, 52.0), _row(3, 54.0)]
    bad = [{"temperature": 99.0}, {"datetime": "soon", "temperature": 99.0}]
    line = ip._build_predicted_indoor_future(good, CONFIG, NOW, current_indoor_temp=69.0)
    assert len(line) == 5  # three hours and the half-hours between them
    assert ip._build_predicted_indoor_future(bad + good, CONFIG, NOW, current_indoor_temp=69.0) == line


def test_an_idle_hour_with_no_temperature_at_all_shows_the_heating_comfort() -> None:
    idle = SimpleNamespace(hvac_mode="off", windows_recommended=False)
    band = [{"ts": _local(h), "lower": 70.0, "upper": 75.0} for h in (1, 2)]
    line = ip._build_predicted_indoor_future(
        [_row(1, 50.0), _row(2, None)], CONFIG, NOW, classification=idle, band_schedule=band
    )
    assert line[0]["temp"] == 60.0  # the setback: above the outdoor reading plus two degrees
    assert line[-1]["temp"] == 70.0


def _outdoor_air(config: dict, states: object) -> OutdoorAirLive:
    part = object.__new__(OutdoorAirLive)
    part.host = SimpleNamespace(config=config, hass=SimpleNamespace(states=states))
    return part


def _broken(_entity: str) -> None:
    raise RuntimeError("no states")


@pytest.mark.parametrize(
    ("config", "get", "running"),
    [
        ({}, lambda _e: SimpleNamespace(state="on"), False),
        ({CONF_VENTILATION_OUTDOOR_AIR_ENTITY: "binary_sensor.bypass"}, _broken, False),
        ({CONF_VENTILATION_OUTDOOR_AIR_ENTITY: "binary_sensor.bypass"}, lambda _e: SimpleNamespace(state="on"), True),
    ],
)
def test_ventilation_runs_only_when_its_entity_reads_on(config: dict, get: object, running: bool) -> None:
    assert _outdoor_air(config, SimpleNamespace(get=get))._ventilation_running() is running


def test_no_ventilation_share_without_states() -> None:
    assert _outdoor_air({}, None).ventilation_fractions() == (0.0, 0.0)


@pytest.mark.parametrize(
    ("humid", "blocked", "expected"),
    [(None, False, []), (object(), False, ["humid_air"]), (object(), True, ["humid_air", "outdoor_air"])],
)
def test_what_keeps_outdoor_air_out_is_listed_in_order(humid: object, blocked: bool, expected: list[str]) -> None:
    part = _outdoor_air({}, None)
    part.humid_blocks = lambda: humid
    part.blocked = lambda: blocked
    assert part.blocks() == expected


def test_the_usual_hours_are_worked_out_once_an_hour() -> None:
    part = _outdoor_air({}, None)
    part._usual_hours = None
    reads: list[int] = []
    part.host.kept_chart_rows = lambda: reads.append(1) or []
    assert part._usual_recovery_hours(NOW) == part._usual_recovery_hours(NOW + timedelta(minutes=30)) == frozenset()
    assert len(reads) == 1
    part._usual_recovery_hours(NOW + timedelta(hours=1))
    assert len(reads) == 2
