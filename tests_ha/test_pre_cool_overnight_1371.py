"""Issue #1371 against real Home Assistant: the overnight pre-cool is scheduled at night, not mid-morning.

Occupant view: on a warm day before a hot one, Climate Advisor used to schedule its "overnight" pre-cool for
10:30 AM (the day's window-close time plus 30 minutes). That flipped the thermostat cool, then heat, then cool
while the house was comfortable. Now the pre-cool is scheduled inside the sleep window, and nothing pre-cools
during the day.
"""

from __future__ import annotations

from datetime import UTC, datetime

from custom_components.climate_advisor.pre_cool import pre_cool_sleep_window_config
from custom_components.climate_advisor.schedule_times import _in_sleep_window


async def _hot_tomorrow(house) -> None:
    house.weather.set_conditions(tomorrow_high_f=99.0)


async def test_warm_day_before_a_hot_one_schedules_the_pre_cool_at_night(make_house) -> None:
    house = await make_house(
        units="us",
        profile="scripted",
        start=datetime(2026, 7, 15, 7, 0, tzinfo=UTC),
        initial_indoor_f=72.0,
        high_f=84.0,
        low_f=62.0,
        before_ca_setup=_hot_tomorrow,
    )
    await house.advance(minutes=10)
    coordinator = house.coordinator
    classification = coordinator.automation_engine._current_classification
    assert classification is not None and classification.day_type == "warm", classification
    assert classification.window_close_time is not None  # the 10:00 close that used to drive the trigger

    trigger = coordinator.pre_cool.starts_at
    assert trigger is not None, "a warm day before a 99 F day is pre-cool eligible"
    assert _in_sleep_window(trigger, pre_cool_sleep_window_config(coordinator.config)), trigger

    # Through the old 10:30 trigger time and past noon: nothing pre-cools while people are awake.
    await house.advance(hours=5)
    events = [e for e in coordinator._event_log if e.get("type") == "pre_cool_applied"]
    assert events == [], events


async def test_pre_cool_decided_in_the_evening_survives_midnight(make_house) -> None:
    """Issue #1378: the 02:30 pre-cool decided on the warm day for the hot day still runs after the 23:59 reset.

    After midnight the forecast rolls: today is the 99 F day and tomorrow is mild. Judged on that new day's
    "tomorrow" the night used to be dropped, so the house went into the hot day without its overnight banking.
    """
    house = await make_house(
        units="us",
        profile="scripted",
        start=datetime(2026, 7, 15, 7, 0, tzinfo=UTC),
        initial_indoor_f=80.0,
        high_f=84.0,
        low_f=62.0,
        before_ca_setup=_hot_tomorrow,
    )
    await house.advance(minutes=10)
    coordinator = house.coordinator
    trigger = coordinator.pre_cool.starts_at
    assert trigger == datetime(2026, 7, 16, 2, 30, tzinfo=UTC), trigger

    # Through the 23:59 day reset.
    await house.advance_to(datetime(2026, 7, 15, 23, 59, 30, tzinfo=UTC))
    assert coordinator.pre_cool.starts_at == trigger, "the day reset must keep the night's pre-cool"

    # The forecast rolls at midnight: the hot day is now today, the day after it is mild.
    house.weather.set_conditions(high_f=99.0, low_f=70.0, tomorrow_high_f=75.0)
    house.weather.async_write_ha_state()
    await house.advance_to(datetime(2026, 7, 16, 3, 0, tzinfo=UTC))
    classification = coordinator.automation_engine._current_classification
    assert classification.today_high >= 95 and classification.tomorrow_high < 80, classification

    applied = [e for e in coordinator._event_log if e.get("type") == "pre_cool_applied"]
    assert len(applied) == 1, [e.get("type") for e in coordinator._event_log][-30:]


async def test_pre_cool_is_re_checked_at_fire_time_when_the_forecast_is_revised(make_house) -> None:
    """Issue #1378 (owner decision): the evening's plan is re-checked on the fresh forecast at 02:30.

    Overnight the "hot" day was revised down to 82 F, cooler than the warm day the plan was made on and not hot.
    The AC does not run at 02:30 for heat that is no longer coming.
    """
    house = await make_house(
        units="us",
        profile="scripted",
        start=datetime(2026, 7, 15, 7, 0, tzinfo=UTC),
        initial_indoor_f=80.0,
        high_f=84.0,
        low_f=62.0,
        before_ca_setup=_hot_tomorrow,
    )
    await house.advance(minutes=10)
    coordinator = house.coordinator
    assert coordinator.pre_cool.starts_at == datetime(2026, 7, 16, 2, 30, tzinfo=UTC)

    await house.advance_to(datetime(2026, 7, 15, 23, 59, 30, tzinfo=UTC))
    house.weather.set_conditions(high_f=82.0, low_f=62.0, tomorrow_high_f=75.0)
    house.weather.async_write_ha_state()
    await house.advance_to(datetime(2026, 7, 16, 3, 0, tzinfo=UTC))

    applied = [
        e for e in coordinator._event_log if e.get("type") in ("pre_cool_applied", "pre_cool_suppressed_nat_vent")
    ]
    assert applied == [], applied


async def test_pre_cool_still_runs_when_it_fires_inside_the_restart_coalesce(make_house) -> None:
    """Issue #1645: a restart shortly before the 02:30 pre-cool no longer loses that night's pre-cool.

    After a restart the coordinator restores its classification at once, but the engine only gets one from
    apply_classification(), which is skipped for the 300 s start-up coalesce. The trigger used to crash on the
    missing plan inside the timer callback (AttributeError) and the status stayed "scheduled".
    """
    house = await make_house(
        units="us",
        profile="scripted",
        start=datetime(2026, 7, 15, 7, 0, tzinfo=UTC),
        initial_indoor_f=80.0,
        high_f=84.0,
        low_f=62.0,
        before_ca_setup=_hot_tomorrow,
    )
    await house.advance(minutes=10)
    coordinator = house.coordinator
    trigger = coordinator.pre_cool.starts_at
    assert trigger == datetime(2026, 7, 16, 2, 30, tzinfo=UTC), trigger

    # Through midnight; the forecast rolls so the hot day is now today (as in the test above).
    await house.advance_to(datetime(2026, 7, 15, 23, 59, 30, tzinfo=UTC))
    house.weather.set_conditions(high_f=99.0, low_f=70.0, tomorrow_high_f=75.0)
    house.weather.async_write_ha_state()

    # A real restart two minutes before the trigger: the coordinator restores its plan, the engine gets none until
    # the 300 s start-up coalesce ends, and the 02:30 trigger falls inside that window.
    await house.advance_to(datetime(2026, 7, 16, 2, 28, tzinfo=UTC))
    await house.restart(settle=False)
    coordinator = house.coordinator
    assert coordinator._startup_coalesce_active
    assert coordinator.automation_engine._current_classification is None

    await house.advance_to(datetime(2026, 7, 16, 2, 31, tzinfo=UTC))
    applied = [e for e in coordinator._event_log if e.get("type") == "pre_cool_applied"]
    assert len(applied) == 1, [e.get("type") for e in coordinator._event_log][-30:]
    status = coordinator.pre_cool.status
    assert status is not None and status.code == "active", status
