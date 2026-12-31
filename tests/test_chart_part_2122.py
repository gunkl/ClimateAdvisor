"""Issue #2122: the chart part keeps the Status chart and its history harmless when something around it fails.

Occupant story: the disk is full, a sensor read fails or the day's plan cannot be read. The house goes on, the chart
still opens with the lines it can draw, and nobody gets an error.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from custom_components.climate_advisor import chart_data  # noqa: E402
from custom_components.climate_advisor.const import OCCUPANCY_AWAY  # noqa: E402
from custom_components.climate_advisor.zone_capability import ZoneService  # noqa: E402
from tests.test_forecast_chart_integration import (  # noqa: E402
    _NOW,
    _daily_6day_forecast,
    _get_coordinator_module,
    _make_full_chart_coord,
    _patched_dt_util,
)

PART = "custom_components.climate_advisor.chart_live"


def _broken(*_a, **_k):
    raise RuntimeError("broken")


@pytest.fixture
def zone():
    """A cooling day at 8 AM, somebody home, with a real chart part."""
    coord = _make_full_chart_coord(daily_forecast_full=_daily_6day_forecast())
    coord.hass = MagicMock()
    coord._executor_job = AsyncMock(side_effect=lambda fn, *a: fn(*a))
    coord.occupancy.away_timer = None
    now, as_local = _patched_dt_util(_get_coordinator_module())
    with now, as_local:
        yield coord


# ---- the history file ----


def test_a_zone_without_files_has_nothing_to_save(zone) -> None:
    zone.chart.log = None
    asyncio.run(zone.chart.persist())
    zone.chart.add_occupancy_row("occupancy_change")
    zone._executor_job.assert_not_called()


def test_a_full_disk_at_shutdown_is_a_warning_and_the_unload_goes_on(zone, caplog) -> None:
    zone.chart.log.save = _broken
    with caplog.at_level(logging.WARNING, logger=PART):
        asyncio.run(zone.chart.persist())
    assert "recent event rows may be lost" in caplog.text


def test_a_cancelled_save_stays_cancelled(zone) -> None:
    zone._executor_job = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(zone.chart.persist())


def test_leaving_home_works_when_the_row_cannot_be_written(zone, caplog) -> None:
    zone._resolve_target_band_schedule = _broken
    with caplog.at_level(logging.DEBUG, logger=PART):
        zone.chart.add_occupancy_row("occupancy_change")
    zone.chart.log.append.assert_not_called()
    assert "occupancy row not written (occupancy_change)" in caplog.text


def test_a_new_day_type_and_a_manual_change_work_when_the_row_cannot_be_written(zone) -> None:
    zone._fan_is_running = zone.readings.indoor_temp = zone.openings.any_open = _broken
    zone.chart.add_day_type_row(70.0, 80.0)
    zone.chart.add_override_row()
    zone.chart.log.append.assert_not_called()


@pytest.mark.parametrize("tick", ["tick_heating_output", "tick_neighbour"])
def test_the_five_minute_ticks_survive_a_failed_read(zone, tick) -> None:
    zone._spawn = MagicMock()
    zone.chart.heating_output_column = zone.chart.neighbour_columns = _broken
    getattr(zone.chart, tick)()
    zone._spawn.assert_not_called()


# ---- one row's columns: a failed read leaves the column out ----


def test_the_rooms_target_is_left_out_when_the_loop_cannot_be_read(zone) -> None:
    zone.automation_engine.steering.remote_offset_state = _broken
    assert zone.chart.comfort_target() is None


def test_the_planned_windows_are_left_out_when_the_plan_cannot_be_read(zone) -> None:
    zone.timeline.shown = _broken
    assert zone.chart._windows_planned() == {}


def test_the_hold_is_left_out_when_the_drawn_band_cannot_be_worked_out(zone) -> None:
    zone.target_band.schedule = [{"ts": _NOW.isoformat(), "lower": 68.0, "upper": 76.0}]
    zone.chart.display_band = _broken
    assert zone.chart._hold_now() == (None, None)


# ---- what the dashboard draws ----


def test_the_away_band_is_drawn_when_the_home_band_cannot_be_worked_out(zone) -> None:
    zone._occupancy_mode = OCCUPANCY_AWAY
    zone.occupancy.away_timer = lambda: None
    zone.target_band.build = _broken
    band = [{"ts": _NOW.isoformat(), "lower": 60.0, "upper": 80.0}]
    assert zone.chart._away_pending_band(_NOW, None, None, band) == band


def test_no_restart_temperatures_when_they_cannot_be_read(zone) -> None:
    zone.automation_engine.nothing_runs_away = lambda _mode: True
    zone.automation_engine.away_off_view = _broken
    assert zone.chart.restart_limits() == (None, None)


def test_the_line_is_unbroken_when_the_sensor_swaps_cannot_be_worked_out(zone) -> None:
    zone.config["sleep_indoor_temp_entity"] = "sensor.bedroom"
    zone.config["sleep_time"] = object()
    assert zone.chart.ca_swaps(None, 0.0, 1.0, now=_NOW, historical=False) == []


def test_the_chart_opens_without_the_plan_and_without_the_schedule_line(zone) -> None:
    """The strips fall back to the hourly walk; the optional line is empty; every other line is there."""
    whole = zone.chart.get_chart_data("24h")
    zone.timeline.shown = _broken
    zone.predictions.tomorrow_window_plan = MagicMock(side_effect=[None, RuntimeError("broken")])
    zone.predictions.prediction_engines_payload = lambda: {"fallback": True}
    chart = zone.chart.get_chart_data("24h")
    assert chart["schedule_estimate"] == []
    assert chart["predicted_indoor"] and chart["predicted_activity"]
    assert list(chart) == list(whole)


def test_an_hour_the_zone_cannot_serve_is_drawn_off(zone, monkeypatch) -> None:
    """A heat-only zone on a cooling day: no cooling hour in the prediction (Issue #1544)."""
    assert "cool" in {hour["hvac_mode"] for hour in zone.chart.get_chart_data("24h")["predicted_activity"]}
    heat_only = ZoneService(True, False)
    monkeypatch.setattr(type(zone.chart.host), "zone_service", lambda _self: heat_only)
    later = (_NOW + timedelta(hours=2)).isoformat()
    ahead = [h for h in zone.chart.get_chart_data("24h")["predicted_activity"] if h["ts"] > later]
    assert ahead and {hour["hvac_mode"] for hour in ahead} == {"off"}


def test_the_heating_output_row_is_written_only_when_it_moved(zone) -> None:
    zone._spawn = MagicMock(side_effect=lambda coro: coro.close())
    zone.chart.heating_output_column = lambda: {"heat_out": 0.7}
    zone.chart.log = SimpleNamespace(last_entry=lambda: {"heat_out": 0.7})
    zone.chart.tick_heating_output()
    zone._spawn.assert_not_called()
    zone.chart.log = SimpleNamespace(last_entry=lambda: {"heat_out": 0.2})
    zone.chart.tick_heating_output()
    zone._spawn.assert_called_once()


# ---- a damaged history file or forecast: a row or hour without a time is skipped, the others are drawn ----


@pytest.mark.parametrize(
    "line",
    [
        chart_data.extract_historical_setpoint,
        chart_data.extract_historical_target_band,
        chart_data.extract_historical_effective_target,
        chart_data.extract_historical_commanded_setpoint,
    ],
)
def test_a_history_row_without_a_time_is_skipped(line) -> None:
    row = {"ts": _NOW.isoformat(), "setpoint": 72.0, "lower": 68.0, "upper": 76.0}
    assert line([{"setpoint": 50.0, "lower": 40.0, "upper": 41.0}, row]) == line([row])
    assert len(line([row])) == 1


def test_a_measured_row_without_a_time_is_skipped() -> None:
    row = {"ts": _NOW.isoformat(), "indoor": 71.0, "outdoor": 60.0}
    outdoor, indoor = chart_data.actual_lines([{"indoor": 1.0, "outdoor": 1.0}, row], "fahrenheit")
    assert (outdoor, indoor) == chart_data.actual_lines([row], "fahrenheit")
    assert len(outdoor) == len(indoor) == 1


def test_an_hour_without_a_time_is_not_drawn() -> None:
    hour = {"ts": _NOW.isoformat(), "lower": 68.0, "upper": 76.0}
    band = [{"lower": 1.0, "upper": 2.0}, hour]
    activity = chart_data.compute_predicted_activity(band, {hour["ts"]: {"hvac_mode": "cool"}}, {})
    assert [h["ts"] for h in activity] == [hour["ts"]]
    ahead = chart_data.compute_effective_target_forward(band, activity, {hour["ts"]: "cool"}, 1.0, {})
    assert ahead == [{"ts": hour["ts"], "target": 76.0}]
