"""Issue #1985, 1.0.140: the delay after leaving, and the chart while a thermostat is off but restarts."""

from __future__ import annotations

import asyncio
import math
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.climate_advisor import _async_apply_schedule_times
from custom_components.climate_advisor.briefing import _leaving_home_msg
from custom_components.climate_advisor.chart_log import _bucket_hold
from custom_components.climate_advisor.const import CONF_HOME_TOGGLE
from custom_components.climate_advisor.safety_hold import (
    AWAY_STRATEGY_RESTART_AWAY_VACATION as RESTART,
)
from custom_components.climate_advisor.safety_hold import away_delay_minutes
from tests.test_away_full_off_1985 import DAIKIN, FULL, _hours, _occupancy, _one, _room, _two, dt_util
from tests.test_occupancy import _make_coordinator, _make_occupancy_event, _toggle_and_confirm

ROOT = Path(__file__).parents[1] / "custom_components" / "climate_advisor"
LIMITS = {"safety_heat": 60.0, "safety_cool": 86.0}


@pytest.mark.parametrize(
    ("saved", "minutes"),
    [(5, 5), (15.0, 15), (0, 1), (-3, 1), (500, 120), (None, 15), ("x", 15), (math.nan, 15), (math.inf, 15)],
)
def test_the_delay_is_always_usable(saved, minutes):
    assert away_delay_minutes({"away_delay_minutes": saved}) == minutes


def test_the_delay_is_fifteen_minutes_unless_changed():
    assert away_delay_minutes({}) == 15


@pytest.mark.parametrize("minutes", [5, 40])
def test_everyone_leaving_starts_a_wait_of_that_long(minutes):
    coord = _make_coordinator(
        config_overrides={CONF_HOME_TOGGLE: "input_boolean.home_mode", "away_delay_minutes": minutes},
        state_map={"input_boolean.home_mode": "off"},
    )
    coord._occupancy_mode = "home"
    away = coord.automation_engine.handle_occupancy_away = AsyncMock()
    delays = []

    def _later(_hass, delay, _callback):
        delays.append(delay)
        return MagicMock()

    with patch("custom_components.climate_advisor.coordinator.async_call_later", side_effect=_later):
        _toggle_and_confirm(coord, _make_occupancy_event())
    assert delays == [minutes * 60]
    away.assert_not_called()


def _context(coord, scheduler) -> dict:
    with scheduler.installed():
        return coord._read_chart_context()


def test_a_row_says_where_a_thermostat_that_is_off_restarts():
    coord, _hass, scheduler = _one(away_strategy_main=RESTART, **LIMITS)
    assert "band_off" not in _context(coord, scheduler)
    _occupancy(coord, scheduler, "vacation")
    row = _context(coord, scheduler)
    assert (row["band_off"], row["hold_lower"], row["hold_upper"]) == (True, 60.0, 86.0)


def test_completely_off_has_no_restart_temperatures():
    coord, _hass, scheduler = _one(away_strategy_main=FULL, **LIMITS)
    _occupancy(coord, scheduler, "vacation")
    assert coord._chart_restart_limits() == (None, None)
    assert "hold_lower" not in _context(coord, scheduler)


def test_a_zone_another_thermostat_keeps_has_its_band():
    coord, _hass, scheduler = _two(away_strategy_second=RESTART, **LIMITS)
    _occupancy(coord, scheduler, "vacation")
    assert coord._chart_restart_limits() == (None, None)


@pytest.mark.parametrize(
    ("modes", "want"),
    [(["off", "heat"], (60.0, None)), (["off", "cool"], (None, 86.0)), (["off", "heat", "cool"], (60.0, 86.0))],
)
def test_only_the_side_it_can_start(modes, want):
    coord, hass, scheduler = _one(away_strategy_main=RESTART, **LIMITS)
    _room(hass, scheduler, DAIKIN, 72.0, modes, state=modes[1])
    _occupancy(coord, scheduler, "vacation")
    with scheduler.installed():
        assert coord._chart_restart_limits() == want


@pytest.mark.parametrize(("room", "family"), [(55.0, "heat"), (90.0, "cool")])
def test_once_it_restarts_the_band_is_back(room, family):
    coord, hass, scheduler = _one(away_strategy_main=RESTART, **LIMITS)
    modes = ["off", "heat", "cool"]
    _room(hass, scheduler, DAIKIN, 72.0, modes, state="heat")
    _occupancy(coord, scheduler, "vacation")
    _room(hass, scheduler, DAIKIN, room, modes, state="off")
    with scheduler.installed():
        coord.automation_engine.step_away_restart()
        assert coord.automation_engine._away_restart.families == frozenset({family})
        assert coord._chart_restart_limits() == (None, None)
        assert "band_off" not in coord._read_chart_context()
        assert coord._chart_display_band(dt_util.now(), None, _hours(coord))


def test_an_hour_of_off_rows_keeps_its_restart_temperatures():
    off = {"ts": "t", "lower": 60.0, "upper": 80.0, "band_off": True}
    assert _bucket_hold([{**off, "hold_lower": 60.0}] * 2) == {"band_off": True, "hold_lower": 60.0}
    assert _bucket_hold([off, off]) == {"band_off": True}


def test_every_chart_event_has_a_text():
    code = "\n".join(p.read_text(encoding="utf-8") for p in ROOT.glob("*.py"))
    events = set(re.findall(r'\bevent="([a-z0-9_]+)"', code))
    texts = set(re.findall(r'"event\.([a-z0-9_]+)"', (ROOT / "frontend" / "chart_v2.js").read_text(encoding="utf-8")))
    assert events and events <= texts


def test_the_briefing_says_the_delay():
    for mode in ("heat", "cool", "off"):
        msg = _leaving_home_msg(SimpleNamespace(hvac_mode=mode), 60.0, 80.0, away_delay=5)
        assert msg.params["minutes"] == 5


def test_a_saved_delay_reaches_the_running_zone_and_leaves_a_running_wait_alone():
    coord, _hass, scheduler = _one(away_delay_minutes=15)
    waiting = coord._occupancy_away_timer_cancel = MagicMock()
    entry = SimpleNamespace(runtime_data=coord, data={**coord.config, "away_delay_minutes": 5})
    with scheduler.installed():
        asyncio.run(_async_apply_schedule_times(coord.hass, entry))
    assert away_delay_minutes(coord.config) == 5
    waiting.assert_not_called()
    assert coord._occupancy_away_timer_cancel is waiting
