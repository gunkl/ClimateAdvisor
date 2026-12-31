"""Issue #2058: the briefing and the chart quote the temperature the thermostat holds overnight.

Occupant view: Adaptive Bedtime Setback and Maximum Setback Depth are gone. They never reached the thermostat, which
always held the Sleep Heating / Sleep Cooling temperature within the safe temperatures; only the briefing and the chart
could quote another number. If these fail, someone reads "set back to 55 °F" at breakfast and wakes up in a 58 °F house.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from custom_components.climate_advisor.classifier import DayClassification
from custom_components.climate_advisor.const import DEFAULT_SLEEP_COOL, DEFAULT_SLEEP_HEAT
from tools.sim_harness._loop import run_coro
from tools.sim_harness.build_coordinator import build_headless_coordinator

NOW = datetime(2026, 1, 15, 22, 30, tzinfo=UTC)
TWO_AM = datetime(2026, 1, 16, 2, 0, tzinfo=UTC)

# A fast house, fully learned: the old formula would have set back as far as the "maximum depth" allowed.
_LEARNED = {"confidence": "high", "heating_rate_f_per_hour": 6.0, "cooling_rate_f_per_hour": 6.0}

_SLEEP = {
    "saved": {"sleep_heat": 66.0, "sleep_cool": 73.0},
    "not_saved": {},
    "outside_the_safe_temperatures": {
        "sleep_heat": 55.0,
        "sleep_cool": 84.0,
        "safety_heat": 58.0,
        "safety_cool": 82.0,
    },
    "beyond_the_away_temperatures": {"sleep_heat": 58.0, "sleep_cool": 82.0},
}
# What each case must arm (heating, cooling), written out so that the armed value itself cannot drift with the change.
_ARMED = {
    "saved": (66.0, 73.0),
    "not_saved": (DEFAULT_SLEEP_HEAT, DEFAULT_SLEEP_COOL),
    "outside_the_safe_temperatures": (58.0, 82.0),
    "beyond_the_away_temperatures": (58.0, 82.0),
}
_OLD_SETTINGS = {
    "none_stored": {},
    "stored_deep": {"adaptive_setback_enabled": True, "max_setback_depth_f": 10.0},
    "stored_shallow": {"adaptive_setback_enabled": True, "max_setback_depth_f": 1.0},
    "stored_off": {"adaptive_setback_enabled": False, "max_setback_depth_f": 10.0},
}


def _zone(config: dict, *, modes=("off", "heat", "cool")):
    coord, _hass, scheduler, events = build_headless_coordinator(
        config={
            "comfort_heat": 70.0,
            "comfort_cool": 75.0,
            "setback_heat": 60.0,
            "setback_cool": 80.0,
            "wake_time": "06:30",
            "sleep_time": "22:30",
            "primary_engine": "v3",
            "shadow_engine": "none",
            **config,
        },
        climate_state=modes[1],
        climate_attributes={"current_temperature": 71.0, "hvac_modes": list(modes), "temperature": 70.0},
        start_time=NOW,
        skip_startup_coalesce=True,
    )
    coord.predictions.thermal_model = dict(_LEARNED)
    coord.learning.get_thermal_model = MagicMock(return_value=dict(_LEARNED))
    return coord, scheduler, events


def _day(kind: str, **over) -> DayClassification:
    high, low = {"cold": (35.0, 20.0), "hot": (95.0, 72.0), "warm": (80.0, 66.0)}[kind]
    return DayClassification(
        day_type=kind,
        trend_direction=over.get("trend", "stable"),
        trend_magnitude=over.get("magnitude", 1.0),
        today_high=high,
        today_low=low,
        tomorrow_high=high + over.get("magnitude", 1.0),
        tomorrow_low=low,
    )


def _bedtime_row(text: str) -> float:
    found = re.search(r"Bedtime Setback: (\d+)°F", text)
    assert found, text
    return float(found.group(1))


@pytest.mark.parametrize("old_settings", _OLD_SETTINGS)
@pytest.mark.parametrize("learning", [True, False])
@pytest.mark.parametrize("sleep", _SLEEP)
@pytest.mark.parametrize("side", ["heat", "cool"])
def test_briefing_and_chart_quote_what_bedtime_arms(side, sleep, learning, old_settings):
    config = {**_SLEEP[sleep], **_OLD_SETTINGS[old_settings], "learning_enabled": learning}
    coord, scheduler, events = _zone(config)
    with scheduler.installed():
        day = _day("cold" if side == "heat" else "hot")
        assert day.hvac_mode == side
        coord._current_classification = day
        coord.automation_engine._current_classification = day
        run_coro(coord.automation_engine.handle_bedtime())
        armed = next(data for name, data, *_ in events if name == "bedtime_setback")
        text, _short = coord.briefing.build_text(day, suggestions=[])
        chart = coord._build_target_band_for(
            NOW,
            coord.predictions.control_thermal_model(coord.predictions.thermal_model),
            [{"datetime": TWO_AM.isoformat()}],
        )[0]
    held = (armed["floor"], armed["ceiling"])
    assert held == _ARMED[sleep]
    assert (chart["lower"], chart["upper"]) == held
    assert _bedtime_row(text) == held[0 if side == "heat" else 1]
    if side == "heat":
        assert f"At bedtime I'll set back to {held[0]:.0f}°F." in text
    assert "conservative setback" not in text


@pytest.mark.parametrize(("sleep", "ceiling"), [("saved", 73), ("outside_the_safe_temperatures", 82)])
def test_cooling_only_zone_warm_day_quotes_the_armed_ceiling(sleep, ceiling):
    """A cooling-only zone quotes a bedtime on warm days too, and its "tonight I'll cool the home to" sentence uses the
    same number (a heat-and-cool zone has neither on a warm day)."""
    coord, scheduler, _events = _zone(_SLEEP[sleep], modes=("off", "cool"))
    with scheduler.installed():
        day = _day("warm", trend="warming", magnitude=12.0)
        assert day.setback_modifier < 0
        coord._current_classification = day
        text, _short = coord.briefing.build_text(day, suggestions=[])
    assert _bedtime_row(text) == ceiling
    assert re.search(rf"cool the home to {ceiling}°F", text), text


@pytest.mark.parametrize(("sleep", "floor"), [("saved", 66), ("outside_the_safe_temperatures", 58)])
def test_heating_only_zone_warm_day_quotes_the_armed_floor(sleep, floor):
    """The heating mirror: a bedtime number, and no promise to cool."""
    coord, scheduler, _events = _zone(_SLEEP[sleep], modes=("off", "heat"))
    with scheduler.installed():
        day = _day("warm", trend="warming", magnitude=12.0)
        coord._current_classification = day
        text, _short = coord.briefing.build_text(day, suggestions=[])
    assert _bedtime_row(text) == floor
    assert "cool the home to" not in text
