"""The chart's overnight pre-cool dip belongs to the night it is drawn on.

Occupant view: on a night the thermostat holds the sleep temperature, the chart must not show it 2 F lower because the
NEXT night will be pre-cooled; and on a night that is being pre-cooled the dip must stay when the day after is mild.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor.awake_schedule import AWAKE_WEEK_KEY
from custom_components.climate_advisor.target_band import _compute_target_band_schedule
from tools.sim_harness import surfaces

HOT, MILD = 90.0, 78.0
SLEEP, DIP = 78.0, 76.0  # sleep_cool, and sleep_cool with the hot-day pre-cool
CONFIG = {
    "comfort_heat": 66,
    "comfort_cool": 76,
    "setback_heat": 60,
    "setback_cool": 80,
    "sleep_heat": 64,
    "sleep_cool": 78,
    "sleep_time": "22:30",
    "wake_time": "06:30",
}
UTC = timezone.utc  # noqa: UP017 - the stub clock compares with this object
MIDNIGHT = datetime(2026, 7, 14, tzinfo=UTC)


def _night(start: str, first: tuple[float, float], second: tuple[float, float], unit: str) -> dict:
    """Cycles every 30 min from ``start`` to 06:00 on the 14th; ``(today, tomorrow)`` highs for each date."""
    at, events = datetime.fromisoformat(start), []
    while at <= datetime(2026, 7, 14, 6, 0):
        today, tomorrow = second if at.day == 14 else first
        hot = today >= 85
        events.append({"time": at.isoformat(), "type": "temp_update", "indoor_f": 77.0, "outdoor_f": 85.0})
        events.append(
            {
                "time": at.isoformat(),
                "type": "classification",
                "day_type": "hot" if hot else "warm",
                "hvac_mode": "cool" if hot else "off",
                "windows_recommended": False,
                "today_high": today,
                "tomorrow_high": tomorrow,
                "today_low": 70,
                "tomorrow_low": 70,
            }
        )
        at += timedelta(minutes=30)
    config = {**CONFIG, "primary_engine": "v3", "manual_grace_seconds": 1800, "temp_unit": unit}
    return {
        "name": "pre_cool_night",
        "description": "",
        "config": config,
        "events": events,
        "assertions": [],
        "thermal_model": {"confidence": "none", "confidence_k_passive": "none"},
        "use_coordinator": True,
        "skip_startup_coalesce": True,
    }


@pytest.mark.parametrize("unit", ["fahrenheit", "celsius"])
@pytest.mark.parametrize(
    ("start", "first", "second", "held"),
    [
        pytest.param("2026-07-13T21:00:00", (HOT, HOT), (HOT, HOT), DIP, id="hot-days-in-a-row"),
        pytest.param("2026-07-13T21:00:00", (HOT, MILD), (MILD, HOT), SLEEP, id="only-the-next-night-is-pre-cooled"),
        pytest.param("2026-07-13T21:00:00", (MILD, HOT), (HOT, MILD), DIP, id="only-this-night-is-pre-cooled"),
        pytest.param("2026-07-14T03:30:00", (HOT, HOT), (HOT, HOT), SLEEP, id="started-after-the-trigger"),
    ],
)
def test_chart_shows_the_night_the_thermostat_holds(monkeypatch, unit, start, first, second, held):
    seen: dict[str, tuple[float, float]] = {}
    real = surfaces.SurfaceProbe._sample_surfaces

    def _spy(self, label, now, armed):
        coord = self._session.coordinator
        hour = now.replace(minute=0, second=0, microsecond=0)
        forecast = [{"datetime": hour.isoformat(), "temperature": 85.0}]
        row = coord.chart.display_band(now, coord.predictions.thermal_model, hourly_forecast_override=forecast)[0]
        seen[now.strftime("%d %H:%M")] = (row["upper"], armed.ceiling)
        return real(self, label, now, armed)

    monkeypatch.setattr(surfaces.SurfaceProbe, "_sample_surfaces", _spy)
    result = surfaces.run_scenario_surfaces(_night(start, first, second, unit), "pre_cool_night")
    assert result.error is None
    assert result.divergences == []
    for at in ("14 03:30", "14 04:00", "14 05:00", "14 06:00"):
        chart, armed = seen[at]
        assert (chart, armed) == pytest.approx((held, held), abs=0.1), at


@pytest.mark.parametrize("unit", ["fahrenheit", "celsius"])
@pytest.mark.parametrize(
    ("mode", "sleep_heat", "sleep_cool"),
    [
        pytest.param("cool", 64, 84, id="cool-above-away"),
        pytest.param("cool", 64, 70, id="cool-below-comfort"),
        pytest.param("heat", 55, 78, id="heat-below-away"),
        pytest.param("heat", 72, 78, id="heat-above-comfort"),
    ],
)
def test_sleep_temperature_outside_the_setback_limits_without_a_pre_cool(unit, mode, sleep_heat, sleep_cool):
    """Issue #1089's cause: the chart must show the sleep temperature as set, on nights with no pre-cool."""
    scenario = _night("2026-07-13T23:30:00", (MILD, MILD), (MILD, MILD), unit)
    scenario["config"].update(comfort_heat=68, sleep_heat=sleep_heat, sleep_cool=sleep_cool)
    for event in scenario["events"]:
        if event["type"] == "classification":
            event["hvac_mode"] = mode
    result = surfaces.run_scenario_surfaces(scenario, "sleep_outside_limits")
    assert result.error is None
    assert result.compared.get("chart_band", 0) > 0
    assert result.divergences == []


def _upper(at: datetime, config: dict | None = None, **pre_cool) -> float:
    return _compute_target_band_schedule([at], config or CONFIG, "home", MIDNIGHT, **pre_cool)[0]["upper"]


# The same nights from an awake schedule: one 06:30-22:30 block a day, in seconds.
WEEK = {**CONFIG, AWAKE_WEEK_KEY: (((23400, 81000),),) * 7}


@pytest.mark.parametrize("config", [CONFIG, WEEK], ids=["fixed-times", "awake-schedule"])
def test_dip_starts_at_its_own_trigger_and_not_the_night_before(config):
    trigger = MIDNIGHT + timedelta(days=1, hours=2, minutes=30)
    plan = {"pre_cool_trigger_h": 2.5, "pre_cool_target": DIP, "pre_cool_from": trigger}
    assert _upper(MIDNIGHT + timedelta(hours=4), config, **plan) == SLEEP
    assert _upper(MIDNIGHT + timedelta(days=1, hours=2), config, **plan) == SLEEP
    assert _upper(MIDNIGHT + timedelta(days=1, hours=4), config, **plan) == DIP


@pytest.mark.parametrize("config", [CONFIG, WEEK], ids=["fixed-times", "awake-schedule"])
def test_held_pre_cool_lasts_until_the_wake_up_only(config):
    held = (MIDNIGHT + timedelta(hours=2, minutes=30), MIDNIGHT + timedelta(hours=6, minutes=30), 75.0)
    assert _upper(MIDNIGHT + timedelta(hours=2), config, pre_cool_held=held) == SLEEP
    assert _upper(MIDNIGHT + timedelta(hours=4), config, pre_cool_held=held) == 75.0
    assert _upper(MIDNIGHT + timedelta(days=1, hours=4), config, pre_cool_held=held) == SLEEP


@pytest.mark.tz_sensitive
def test_a_forecast_without_a_time_zone_is_compared_in_local_time():
    """The household's own clock decides: held from 02:30 to 06:30 at home, wherever home is (Issue #2037)."""
    home = dt_util.as_local(MIDNIGHT).tzinfo
    since, wake = datetime(2026, 7, 14, 2, 30, tzinfo=home), datetime(2026, 7, 14, 6, 30, tzinfo=home)
    held = (since.astimezone(UTC), wake.astimezone(UTC), 75.0)
    assert _upper(datetime(2026, 7, 14, 2), pre_cool_held=held) == SLEEP
    assert _upper(datetime(2026, 7, 14, 4), pre_cool_held=held) == 75.0
