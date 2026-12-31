"""Issue #2066: the hours the heating, the cooling and the fan ran today, for the home's own cost sums.

Occupant view: somebody multiplies "Heating runtime today" by their gas price. The hours must be right while a run is
under way, start from zero every night, survive a restart, and never drop during the day (Home Assistant's statistics
would count the whole day again).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.climate_advisor import runtime_today as rt
from custom_components.climate_advisor.const import (
    CONF_FAN_MODE,
    FAN_MODE_DISABLED,
    FAN_MODE_HVAC,
    FAN_MODE_WHOLE_HOUSE,
)
from custom_components.climate_advisor.day_record_live import DayRecordLive
from custom_components.climate_advisor.learning import DailyRecord
from custom_components.climate_advisor.sensor import ClimateAdvisorRuntimeTodaySensor

NOON = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)


class _Clock:
    now = NOON


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(rt, "dt_util", SimpleNamespace(now=lambda: clock.now, as_local=lambda t: t))
    monkeypatch.setattr("custom_components.climate_advisor.sensor.dt_util", SimpleNamespace(now=lambda: clock.now))
    return clock


def _zone(fan_mode=FAN_MODE_DISABLED, *, reported=True):
    zone = SimpleNamespace(
        config={CONF_FAN_MODE: fan_mode},
        whf=False,
        thermostat=SimpleNamespace(state="heat", attributes={"hvac_action": "idle"}),
    )
    zone.day_record = DayRecordLive(zone)
    zone.day_record.record = DailyRecord(date="2026-01-15", day_type="cold", trend_direction="stable")
    zone._control_climate_entity = lambda: "climate.house"
    zone.reported = None  # the fan's own state; None: it gives no feedback
    zone.fan = SimpleNamespace(physically_running=lambda: zone.whf, physical_state=lambda: zone.reported)
    zone.thermostat.reports_runs = lambda: reported
    zone.thermostat.fan_profile = lambda: None
    hass = SimpleNamespace(states=SimpleNamespace(get=lambda _e: zone.thermostat))
    return zone, rt.RuntimeToday(hass, zone)


def _sensor(zone, runtime, key):
    entry = MagicMock(entry_id="z", title="House")
    return ClimateAdvisorRuntimeTodaySensor(zone, entry, runtime, key)


def test_a_run_under_way_counts_and_heating_and_cooling_stay_apart(clock):
    zone, runtime = _zone()
    zone.day_record.record.hvac_heat_runtime_minutes = 60.0
    zone.day_record.record.hvac_cool_runtime_minutes = 30.0
    zone.day_record._session_mode, zone.day_record._hvac_on_since = "heat", NOON - timedelta(minutes=15)
    assert runtime.hours(rt.KEY_HEATING) == 1.25
    assert runtime.hours(rt.KEY_COOLING) == 0.5


def test_a_thermostat_that_never_reported_a_run_is_unknown_not_zero(clock):
    zone, runtime = _zone(reported=False)
    assert runtime.hours(rt.KEY_HEATING) is None and runtime.hours(rt.KEY_COOLING) is None
    assert runtime.hours(rt.KEY_FAN) == 0.0


@pytest.mark.parametrize("fan_mode", [FAN_MODE_DISABLED, FAN_MODE_HVAC])
def test_the_blower_counts_only_without_heating_or_cooling(clock, fan_mode):
    zone, runtime = _zone(fan_mode)
    for action, minutes in (("fan", 20), ("heating", 30), ("idle", 10), ("fan", 40)):
        zone.thermostat.attributes = {"hvac_action": action}
        runtime.step_fan()
        clock.now += timedelta(minutes=minutes)
    runtime.step_fan()
    assert runtime.hours(rt.KEY_FAN) == 1.0


def test_a_fan_set_to_on_counts_while_the_thermostat_says_idle(clock):
    zone, runtime = _zone()
    zone.thermostat.attributes = {"hvac_action": "idle", "fan_mode": "on"}
    runtime.step_fan()
    clock.now += timedelta(minutes=30)
    assert runtime.hours(rt.KEY_FAN) == 0.5


def test_fan_only_mode_counts_when_the_thermostat_reports_no_action(clock):
    zone, runtime = _zone()
    zone.thermostat = SimpleNamespace(state="fan_only", attributes={})
    runtime.step_fan()
    clock.now += timedelta(minutes=30)
    assert runtime.hours(rt.KEY_FAN) == 0.5  # live, before the next step
    zone.thermostat = None  # the thermostat went away
    runtime.step_fan()
    clock.now += timedelta(minutes=30)
    assert runtime.hours(rt.KEY_FAN) == 0.5


def test_a_whole_house_fan_zone_counts_that_fan_and_not_the_blower(clock):
    zone, runtime = _zone(FAN_MODE_WHOLE_HOUSE)
    zone.thermostat.attributes = {"hvac_action": "fan"}
    runtime.step_fan()
    clock.now += timedelta(minutes=30)
    assert runtime.hours(rt.KEY_FAN) == 0.0
    zone.whf = True
    runtime.step_fan()
    clock.now += timedelta(minutes=30)
    runtime.step_fan()
    assert zone.day_record.record.fan_runtime_minutes == 30.0


def test_a_fan_that_runs_past_the_day_end_starts_the_new_day_at_zero(clock):
    zone, runtime = _zone(FAN_MODE_WHOLE_HOUSE)
    zone.whf = True
    clock.now = datetime(2026, 1, 15, 23, 0, tzinfo=UTC)
    runtime.step_fan()
    clock.now = datetime(2026, 1, 15, 23, 59, tzinfo=UTC)
    runtime.step_fan()  # what the coordinator does before it stores the day
    assert zone.day_record.record.fan_runtime_minutes == 59.0
    zone.day_record.record = None
    assert runtime.hours(rt.KEY_FAN) == 0.0
    clock.now += timedelta(minutes=31)
    runtime.step_fan()  # no record yet: the minutes wait for it
    zone.day_record.record = DailyRecord(date="2026-01-16", day_type="cold", trend_direction="stable")
    runtime.step_fan()
    assert zone.day_record.record.fan_runtime_minutes == 31.0


def test_a_saved_day_keeps_the_fans_minutes():
    record = DailyRecord(date="2026-01-15", day_type="cold", trend_direction="stable", fan_runtime_minutes=42.0)
    assert DailyRecord.from_dict(vars(record)).fan_runtime_minutes == 42.0


def test_after_a_crash_the_value_waits_instead_of_dropping(clock):
    zone, runtime = _zone()
    sensor = _sensor(zone, runtime, rt.KEY_HEATING)
    zone.day_record.record.hvac_heat_runtime_minutes = 240.0  # what was saved before the crash
    sensor._restored = ("2026-01-15", 4.5)  # the last state written
    assert sensor.native_value == 4.5
    zone.day_record.record.hvac_heat_runtime_minutes = 300.0
    assert sensor.native_value == 5.0 and sensor._restored is None


def test_yesterdays_state_never_holds_todays_value_up(clock):
    zone, runtime = _zone()
    sensor = _sensor(zone, runtime, rt.KEY_HEATING)
    sensor._restored = ("2026-01-14", 9.0)
    assert sensor.native_value == 0.0
    sensor._restored = ("2026-01-15", 9.0)
    clock.now = datetime(2026, 1, 15, 23, 59, 5, tzinfo=UTC)
    assert sensor.native_value == 0.0  # 23:59 already belongs to the next day


def test_the_built_in_estimate_and_the_flat_price_example_agree():
    """The example replaces the built-in figure: same hours, same power, same price, same money."""
    from custom_components.climate_advisor.learning import estimate_daily_cost

    heat, cool = 150.0, 48.0
    built_in = estimate_daily_cost(heat, cool, heat + cool, 0.30, 3.5, 3.0)
    assert built_in == round((heat / 60 * 3.5 + cool / 60 * 3.0) * 0.30, 2)


def test_a_fan_with_its_own_feedback_counts_from_the_moment_it_turns(clock):
    """The fan's own state decides at once, also while Climate Advisor still waits for its command to be confirmed."""
    zone, runtime = _zone(FAN_MODE_WHOLE_HOUSE)
    zone.reported, zone.whf = True, False  # it runs; the command is not confirmed yet
    runtime.step_fan()
    clock.now += timedelta(minutes=20)
    zone.reported, zone.whf = False, True  # it stopped; the status has not caught up yet
    runtime.step_fan()
    clock.now += timedelta(minutes=20)
    assert runtime.hours(rt.KEY_FAN) == pytest.approx(20 / 60, abs=0.001)
