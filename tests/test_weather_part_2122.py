"""Issue #2122: the weather part keeps planning alive when its file, notice or saved forecast is bad.

Occupant story: the weather service goes down or Home Assistant restarts. The last good forecast is used, a damaged
saved one is ignored, and a notice that cannot be shown never stops the half-hourly plan.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.climate_advisor import weather_live
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
from custom_components.climate_advisor.weather_live import WeatherLive
from tools.sim_harness._loop import run_coro

NOW = datetime(2026, 11, 6, 12, 0, tzinfo=UTC)
_LOG = "custom_components.climate_advisor.weather_live"


def _hour(offset: int, temp: float) -> dict:
    return {"datetime": (NOW + timedelta(hours=offset)).isoformat(), "temperature": temp}


@pytest.fixture
def zone(monkeypatch: pytest.MonkeyPatch) -> ClimateAdvisorCoordinator:
    coord = object.__new__(ClimateAdvisorCoordinator)
    coord.config = {"weather_entity": "weather.home", "temp_unit": "fahrenheit", "name": "House"}
    coord.config_entry = SimpleNamespace(title="House")
    coord.hass = MagicMock()
    coord._entry_id = "Z1"
    coord._last_outdoor_temp = 41.0
    coord._executor_job = AsyncMock(side_effect=lambda fn, *a: fn(*a))
    monkeypatch.setattr(weather_live.dt_util, "now", lambda *_a: NOW)
    return coord


def test_a_zone_without_its_files_records_nothing_and_still_refreshes(zone) -> None:
    run_coro(zone.weather.async_load())
    zone.weather._fetch_hourly = AsyncMock(return_value=[_hour(0, 50.0)])
    run_coro(zone.weather.async_refresh_hourly())
    assert zone.weather.points() == [(NOW, 50.0)]
    zone._executor_job.assert_not_awaited()


def test_an_opened_archive_records_each_good_forecast(zone, tmp_path: Path) -> None:
    zone.weather.open_files(tmp_path, "Z1")
    run_coro(zone.weather.async_load())
    zone.weather._fetch_hourly = AsyncMock(return_value=[_hour(0, 50.0), {**_hour(1, 51.0), "synthetic": True}])
    run_coro(zone.weather.async_refresh_hourly())
    assert len(zone.weather.archive._snapshots) == 1
    assert list(tmp_path.iterdir())


def test_an_archive_that_cannot_be_written_never_costs_the_forecast(zone, tmp_path: Path, caplog) -> None:
    zone.weather.open_files(tmp_path, "Z1")
    zone._executor_job = AsyncMock(side_effect=OSError("disk full"))
    zone.weather._fetch_hourly = AsyncMock(return_value=[_hour(0, 50.0)])
    run_coro(zone.weather.async_refresh_hourly())
    assert zone.weather.forecast_now(NOW) == 50.0
    assert "could not record snapshot" in caplog.text


@pytest.mark.parametrize("saved", [None, "text", [], {"daily": "text", "hourly": 7}, {}])
def test_a_damaged_saved_forecast_is_ignored(zone, saved) -> None:
    zone.weather.restore_kept(saved)
    assert zone.weather.daily == [] and zone.weather.hourly == []


def test_the_kept_forecast_survives_a_restart_without_its_past(zone) -> None:
    before = WeatherLive(zone)
    before.daily = [{"datetime": "2026-11-05", "temperature": 60}, {"datetime": "2026-11-06", "temperature": 61}]
    before.hourly = [_hour(-5, 40.0), _hour(2, 52.0)]
    zone.weather.restore_kept(before.save()["kept_forecast"])
    assert [e["datetime"] for e in zone.weather.daily] == ["2026-11-06"]
    assert [e["temperature"] for e in zone.weather.hourly] == [52.0]


def test_the_outdoor_temperature_ahead_falls_back_to_the_current_reading(zone) -> None:
    assert zone.weather.outdoor_at(NOW + timedelta(hours=1)) == 41.0
    zone.weather.hourly = [_hour(0, 50.0), _hour(2, 54.0)]
    assert zone.weather.outdoor_at(NOW + timedelta(hours=1)) == pytest.approx(52.0)


def test_a_notice_that_cannot_be_shown_or_removed_never_breaks_the_cycle(zone, monkeypatch, caplog) -> None:
    registry = MagicMock()
    registry.async_create_issue.side_effect = registry.async_delete_issue.side_effect = RuntimeError("no registry")
    monkeypatch.setattr(weather_live, "ir", registry)
    caplog.set_level(logging.DEBUG, logger=_LOG)
    zone.weather._note_daily_type("weather.home", None)
    zone.weather._note_daily_type("weather.home", "daily")
    assert "Repairs notice failed" in caplog.text and "Repairs notice removal failed" in caplog.text
    zone.weather._note_daily_type("weather.home", "daily")  # the same source again is not announced again
    assert registry.async_delete_issue.call_count == 1


def test_an_extreme_is_warned_about_again_the_next_day(zone) -> None:
    zone.weather._observed_extreme_warned = {("low", "2026-11-06T05:00:00")}
    zone.weather.new_day()
    assert zone.weather._observed_extreme_warned == set()
