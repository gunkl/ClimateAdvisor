"""Issue #1943: the assistant can say whether a zone is on its night temperatures, and which ones.

Occupant story: at 23:00 someone asks "why is it cooler right now?". The answer must come from the temperatures the
thermostat is really told, not from the clock: away, a manual change, an early start or an open window at night means
the night temperatures do not apply, while an overnight pre-cool or a Lower high-cost period moves them.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.climate_advisor import comfort_band as cb
from custom_components.climate_advisor import comfort_periods as cp
from custom_components.climate_advisor.arrival_window import ARRIVAL_KEY, ArrivalSpan
from custom_components.climate_advisor.assistant_helper import night_temperatures
from custom_components.climate_advisor.current_hold import tou_bank_band
from custom_components.climate_advisor.engine_inputs import DURING_LOWER, DURING_OFF, TouPeak
from custom_components.climate_advisor.safety_hold import HOLD_LINKED, SafetyHold

NIGHT = datetime(2026, 1, 15, 23, 30)
DAY = datetime(2026, 1, 15, 14, 0)
CONFIG = {
    "comfort_heat": 70.0,
    "comfort_cool": 75.0,
    "setback_heat": 60.0,
    "setback_cool": 80.0,
    "sleep_heat": 66.0,
    "sleep_cool": 78.0,
    "wake_time": "06:30:00",
    "sleep_time": "22:30:00",
}


def _band(at=NIGHT, occupancy="home", mode="heat", config=None, **kwargs):
    day = SimpleNamespace(hvac_mode=mode, day_type="cold" if mode == "heat" else "hot")
    return cb.resolve_active_band(day, {**CONFIG, **(config or {})}, occupancy_mode=occupancy, now=at, **kwargs)


def _told(band, unit="fahrenheit", *, in_control=True):
    return night_temperatures(band, in_control=in_control, unit=unit)


def _peak(during, lower=4.0):
    return TouPeak(during=during, lower_by_f=lower, start=NIGHT - timedelta(hours=1), end=NIGHT + timedelta(hours=1))


NO = {"apply_now": False}


@pytest.mark.parametrize(("unit", "heat", "cool"), [("fahrenheit", 66.0, 78.0), ("celsius", 18.9, 25.6)])
def test_the_night_range_in_the_zones_unit(unit, heat, cool):
    told = _told(_band(), unit)
    assert told["apply_now"] is True
    assert told["heat"] == pytest.approx(heat, abs=0.05) and told["cool"] == pytest.approx(cool, abs=0.05)
    assert set(told) == {"apply_now", "heat", "cool"}, "no bedtime, wake-up time or anything else"
    assert _told(_band(DAY), unit) == NO


def test_guest_counts_as_home_and_away_or_vacation_does_not():
    assert _told(_band(occupancy="guest"))["apply_now"] is True
    assert _told(_band(occupancy="away")) == _told(_band(occupancy="vacation")) == NO


def test_a_bedtime_turn_down_that_started_early_counts():
    assert _told(_band(DAY, stopped_early=True))["heat"] == 66.0


@pytest.mark.parametrize(("unit", "heat"), [("fahrenheit", 62.0), ("celsius", 16.7)])
def test_a_lower_high_cost_period_moves_the_night_range(unit, heat):
    band = _band(tou_peak=_peak(DURING_LOWER))
    assert band.context == cb.BAND_CONTEXT_TOU_PEAK_LOWER, "the label alone does not say it is night"
    told = _told(band, unit)
    assert told["apply_now"] is True and told["heat"] == pytest.approx(heat, abs=0.05)
    assert _told(_band(DAY, tou_peak=_peak(DURING_LOWER))) == NO


def test_an_off_high_cost_period_replaces_it():
    assert _told(_band(tou_peak=_peak(DURING_OFF))) == NO


def test_a_linked_zone_that_waits_a_little_is_on_moved_night_temperatures():
    """Issue #1986: 1 F short of the night temperature while the other zone goes first; not when it is left unheated."""
    waiting = _band(safety_hold=SafetyHold(reasons=(HOLD_LINKED,), back_heat_f=1.0))
    assert waiting.context == cb.BAND_CONTEXT_LINKED_ZONE
    assert _told(waiting) == {"apply_now": True, "heat": 65.0, "cool": 78.0}
    assert _told(_band(safety_hold=SafetyHold(heat=True, reasons=(HOLD_LINKED,)))) == NO
    # it may not cool while the other zone heats: at night it is still heated to the night temperature
    assert _told(_band(safety_hold=SafetyHold(cool=True, reasons=(HOLD_LINKED,))))["heat"] == 66.0
    assert _told(_band(DAY, safety_hold=SafetyHold(reasons=(HOLD_LINKED,), back_heat_f=1.0))) == NO


def test_an_expected_arrival_in_the_sleep_hours_gets_the_night_range():
    """Issue #1981: Away, but the house is kept as if somebody were home."""
    span = ArrivalSpan(NIGHT - timedelta(hours=1), NIGHT, NIGHT + timedelta(hours=2), True, lambda: NIGHT)
    band = _band(occupancy="away", config={ARRIVAL_KEY: span})
    assert band.context == cb.BAND_CONTEXT_ARRIVAL and _told(band) == {"apply_now": True, "heat": 66.0, "cool": 78.0}


def test_an_early_start_ends_it(monkeypatch):
    monkeypatch.setattr(cb, "early_edges", lambda config, at, floor, ceiling, **k: (70.0, ceiling))
    band = _band()
    assert band.context == cb.BAND_CONTEXT_EARLY_START and _told(band) == NO


def test_a_time_of_use_pre_heat_owns_the_thermostat():
    assert _told(tou_bank_band(_band(), 72.0, "heat")) == NO


def test_not_while_something_else_decides_the_temperature():
    """A manual change, an open window, a fan session or the Automation switch off."""
    assert _told(_band(), in_control=False) == NO


def test_no_comfort_period_is_reported_as_in_force_at_night():
    """``comfort_period`` and ``night_temperatures`` never both apply."""
    assert cp.active_period(CONFIG, NIGHT) is None
