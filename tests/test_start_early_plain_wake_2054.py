"""Issue #2054: "Start Early for Wake-up" with the plain Wake-up Time, no Awake Schedule needed.

A real coordinator on the simulator's virtual clock: up at 06:30 at 68 F, asleep from 22:30 at 64 F, in a home that is
not learned yet (a fixed 45 minutes ahead; radiators 2 hours, underfloor 3).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from custom_components.climate_advisor import early_start_live
from custom_components.climate_advisor.assistant_helper import FEATURE_GUIDES
from custom_components.climate_advisor.automation import _in_sleep_window, select_comfort_band
from custom_components.climate_advisor.awake_schedule import AWAKE_WEEK_KEY
from custom_components.climate_advisor.comfort_periods import EARLY_KEY
from custom_components.climate_advisor.const import CONFIG_METADATA
from custom_components.climate_advisor.coordinator import _compute_target_band_schedule
from custom_components.climate_advisor.dashboard_api import build_settings_extra
from custom_components.climate_advisor.early_start import (
    SOURCE_WAKE,
    STATE_BLOCKED,
    STATE_PLANNED,
    STATE_RUNNING,
    EarlyStart,
    EarlyStarts,
    EarlyTarget,
    resolve_early_start,
)
from custom_components.climate_advisor.early_start_live import EarlyStartLive
from custom_components.climate_advisor.schedule_times import coming_wake_up
from custom_components.climate_advisor.timeline_surfaces import next_automation
from tests.test_start_early_live import DAYS, Zone

NIGHT = datetime(2026, 1, 13, 1, 0, tzinfo=UTC)
WAKE = NIGHT.replace(hour=6, minute=30)
ON = {"comfort_periods": [], "sim_schedules": {}, "awake_start_early": True}
LA = ZoneInfo("America/Los_Angeles")


def _zone(*, start=NIGHT, indoor=64.0, mode="heat", **config) -> Zone:
    return Zone({**ON, **config}, start=start, indoor=indoor, mode=mode)


def _lead(zone: Zone) -> float:
    return (zone.one().target.ready_at - zone.one().start_at).total_seconds() / 60


def _band(zone: Zone) -> tuple[float, float]:
    with zone.clock.installed():
        now = zone.clock.now()
        found = select_comfort_band(
            zone.c._current_classification,
            zone.c.config,
            occupancy_mode="home",
            in_sleep_window=_in_sleep_window(now, zone.c.config),
            aggressive_savings=False,
            at=now,
        )
    return found.floor, found.ceiling


# --------------------------------------------------------------------------------------------- how far ahead


@pytest.mark.parametrize(
    ("system", "minutes"), [("forced_air", 45), ("radiators", 120), ("room_heater", 120), ("underfloor", 180)]
)
def test_heating_starts_ahead_of_the_plain_wake_up_time(system, minutes):
    zone = _zone(heating_system=system)
    assert AWAKE_WEEK_KEY not in zone.c.config and zone.early.asked_for
    start = zone.one()
    assert (start.state, start.mode, start.goal, start.target.ready_at) == (STATE_PLANNED, "heat", 68.0, WAKE)
    assert abs(_lead(zone) - minutes) <= 5
    assert build_settings_extra(zone.c.config, zone.early)["start_early_fixed_minutes"] == minutes


@pytest.mark.parametrize("system", ["forced_air", "underfloor"])
def test_cooling_starts_ahead_too(system):
    """Sleeping warmer than by day: 45 minutes, whatever the heating is (no pre-cool: the day is not "hot" here)."""
    zone = _zone(indoor=78.0, mode="cool", sleep_cool=78.0, comfort_cool=74.0, threshold_hot=120, heating_system=system)
    start = zone.one()
    assert (start.mode, start.goal) == ("cool", 74.0) and abs(_lead(zone) - 45) <= 5
    zone.to(WAKE - timedelta(minutes=30))
    assert _band(zone) == (64.0, 74.0)


def test_nothing_starts_when_the_night_is_as_warm_as_the_day():
    assert _zone(sleep_heat=68.0, indoor=68.0).resolve() is None


# --------------------------------------------------------------------------------------------- off and unusable times


def test_off_is_exactly_as_before():
    off, never = _zone(awake_start_early=False), Zone({"comfort_periods": [], "sim_schedules": {}}, start=NIGHT)
    for zone in (off, never):
        assert zone.resolve() is None and not zone.early.asked_for and EARLY_KEY not in zone.c.config
        assert build_settings_extra(zone.c.config, zone.early)["start_early_fixed_minutes"] is None
        zone.to(WAKE - timedelta(minutes=5))
        assert _band(zone) == (64.0, 72.0) and "early_start" not in [name for name, _p, _t in zone.log]
        assert "early_start" not in zone.c._build_state_dict()


@pytest.mark.parametrize("bad", [None, "", "soon", "25:00"])
def test_without_a_usable_wake_up_time_nothing_is_planned(bad, caplog):
    zone = _zone()
    zone.c.config["wake_time"] = bad
    assert zone.resolve() is None
    zone.c.config.pop("wake_time")
    assert zone.resolve() is None
    assert "cannot be planned" not in caplog.text


def test_wake_up_and_bedtime_at_the_same_time_are_no_night():
    assert _zone(sleep_time="06:30").resolve() is None


# --------------------------------------------------------------------------------------------- the night itself


def test_it_starts_and_every_surface_says_so_then_hands_over_at_the_wake_up():
    zone = _zone()
    zone.resolve()
    hours = [NIGHT + timedelta(minutes=30 * n) for n in range(18)]
    with zone.clock.installed():
        zone.c._timeline_shadow_run("test")
        timeline = zone.c._surface_timeline(live=False)
        upcoming = str(next_automation(timeline, zone.clock.now(), "fahrenheit"))
        rows = _compute_target_band_schedule(hours, zone.c.config, "home", NIGHT)
    (step,) = [s for s in timeline.steps if s.reason == "pre_heat_start.early"]
    assert step.facts["ready"] == WAKE.isoformat() and "early" in upcoming
    floors = {h.strftime("%H:%M"): row["lower"] for h, row in zip(hours, rows, strict=True)}
    assert floors["05:30"] == 64.0 and floors["06:00"] == floors["06:30"] == floors["07:30"] == floors["08:30"] == 68.0

    assert _band(zone) == (64.0, 72.0)
    zone.to(WAKE - timedelta(minutes=30))
    assert zone.early.running is not None and _band(zone) == (68.0, 76.0)
    with zone.clock.installed():
        assert zone.c._compute_automation_status().code == "early_start"
    for minute in (0, 1, 20):  # no step back to the sleep temperature
        zone.to(WAKE + timedelta(minutes=minute))
        zone.resolve()
        assert zone.early.running is None and _band(zone) == (68.0, 76.0)
    assert [name for name, _p, _t in zone.log].count("early_start") == 1


def test_a_restart_in_the_middle_goes_on_even_when_the_room_is_nearly_there():
    zone = _zone()
    zone.resolve()
    zone.to(WAKE - timedelta(minutes=30))
    began, saved = zone.early.running.start_at, zone.c._build_state_dict()["early_start"]
    again = _zone(start=WAKE - timedelta(minutes=20), indoor=67.8)
    assert again.resolve() is None  # without the saved start there would be nothing left to do
    again.early.restore(saved)
    start = again.one()
    assert (start.state, start.start_at) == (STATE_RUNNING, began) and _band(again) == (68.0, 76.0)
    assert "early_start" not in [name for name, _p, _t in again.log]  # not announced a second time


@pytest.mark.parametrize("mode", ["away", "vacation"])
def test_nothing_for_an_empty_house(mode):
    zone = _zone()
    zone.c._occupancy_mode = mode
    assert zone.resolve() is None


@pytest.mark.parametrize(
    ("why", "arrange"),
    [
        ("manual", lambda c: setattr(c.automation_engine, "_manual_override_active", True)),
        ("window", lambda c: setattr(c, "_any_sensor_open", lambda: True)),
    ],
)
def test_it_waits_for_a_manual_change_or_an_open_window(why, arrange):
    zone = _zone(start=WAKE - timedelta(minutes=40))
    zone.early.unload()
    zone.early._store((), None)
    arrange(zone.c)
    start = zone.one()
    assert (start.state, start.blocked) == (STATE_BLOCKED, why) and _band(zone) == (64.0, 72.0)


@pytest.mark.parametrize(("end", "starts"), [("06:00", True), ("07:00", False)])
def test_a_high_cost_period_comes_first(end, starts):
    peak = {
        "id": "p", "name": "Peak", "days": ["all"], "start": "05:00", "end": end, "cost_tag": "high",
        "preheat_max": 68.0, "during_period": "lower",
    }  # fmt: skip
    zone = _zone(schedules=[peak])
    zone.c._tou_kept_schedules = zone.c._stored_schedules([peak])
    if starts:
        assert zone.one().start_at == WAKE.replace(hour=6, minute=0)
    else:
        assert zone.resolve() is None


def test_an_overnight_pre_cool_keeps_its_night():
    zone = _zone()
    assert zone.resolve() is not None
    zone.c._pre_cool_trigger_dt = NIGHT + timedelta(hours=1, minutes=30)
    assert zone.resolve() is None


# --------------------------------------------------------------------------------------------- a changed wake-up time


def _set_wake(zone: Zone, value: str) -> None:
    with zone.clock.installed():
        assert zone.c.apply_schedule_time("wake_time", value)


def test_a_time_changed_that_evening_moves_the_start():
    zone = _zone(start=NIGHT.replace(hour=20), indoor=66.0)
    assert zone.one().target.ready_at == WAKE + timedelta(days=1)
    _set_wake(zone, "05:00:00")
    assert not zone.c._pending_schedule_times
    assert zone.one().target.ready_at == datetime(2026, 1, 14, 5, 0, tzinfo=UTC)


def test_a_time_changed_while_it_runs_is_a_new_plan():
    zone = _zone(start=WAKE - timedelta(minutes=40))
    assert zone.one().state == STATE_RUNNING
    _set_wake(zone, "08:00:00")
    start = zone.one()
    assert (start.state, start.target.ready_at) == (STATE_PLANNED, WAKE.replace(hour=8, minute=0))
    assert _band(zone) == (64.0, 72.0)


def test_a_waiting_later_time_is_the_one_aimed_at():
    """Up since 06:30, tomorrow set to 08:00 at seven: that waits for bedtime, and 08:00 today is not a wake-up."""
    zone = _zone(start=WAKE.replace(hour=7), indoor=66.0, sleep_time="01:00")
    _set_wake(zone, "08:00:00")
    assert zone.c._pending_schedule_times == {"wake_time": "08:00:00"} and zone.c.config["wake_time"] == "06:30"
    tomorrow = datetime(2026, 1, 14, 8, 0, tzinfo=UTC)
    with zone.clock.installed():
        assert coming_wake_up(zone.c.config, zone.c._pending_schedule_times, zone.clock.now())[0] == tomorrow
    zone.clock._clock = tomorrow - timedelta(hours=10)
    start = zone.one()
    assert (start.target.ready_at, start.goal) == (tomorrow, 68.0)
    key = (start.target.source, start.target.ready_at)
    with zone.clock.installed():  # bedtime releases it: the same start goes on
        zone.clock._clock = tomorrow - timedelta(hours=7)
        zone.c._release_held_schedule_times("sleep_time")
    assert zone.c.config["wake_time"] == "08:00:00"
    assert (zone.one().target.source, zone.one().target.ready_at) == key


def test_a_waiting_time_does_not_touch_this_mornings_wake_up():
    """Asleep at 06:00, moved to 05:30: this morning still ends at 06:30."""
    zone = _zone(start=WAKE - timedelta(minutes=30))
    _set_wake(zone, "05:30:00")
    assert zone.c._pending_schedule_times == {"wake_time": "05:30:00"}
    assert zone.one().target.ready_at == WAKE


# --------------------------------------------------------------------------------------------- with an awake schedule


def test_a_schedule_that_becomes_unreadable_hands_over_to_the_plain_time():
    week = {d: [{"from": "06:00:00", "to": "22:00:00"}] for d in DAYS}
    zone = _zone(awake_schedule_entity="schedule.awake", sim_schedules={"schedule.awake": week})
    assert zone.one().target.ready_at == WAKE.replace(minute=0)
    zone.hass.is_running = True
    with zone.clock.installed():
        zone.c.awake._unreadable_since = zone.clock.now()
        zone.clock._clock = NIGHT + timedelta(minutes=6)
        zone.c.awake.tick(zone.clock.now())
    assert AWAKE_WEEK_KEY not in zone.c.config
    start = zone.one()
    assert (start.state, start.target.ready_at) == (STATE_PLANNED, WAKE)


# --------------------------------------------------------------------------------------------- the clocks change

FALL, SPRING = datetime(2026, 11, 1, tzinfo=LA), datetime(2026, 3, 8, tzinfo=LA)


@pytest.mark.parametrize("night", [FALL, SPRING], ids=["autumn", "spring"])
@pytest.mark.parametrize(("system", "minutes"), [("forced_air", 45), ("radiators", 120), ("underfloor", 180)])
def test_the_lead_is_real_minutes_when_the_clocks_change(night, system, minutes):
    """Up at 04:30: three hours ahead lies on the other side of the change."""
    target = EarlyTarget(SOURCE_WAKE, night.replace(hour=4, minute=30), 68.0, 76.0)
    found = resolve_early_start(
        target, now=night, indoor=64.0, held_floor=64.0, held_ceiling=72.0, thermal_model={}, heating_system=system
    )
    lead = (target.ready_at.astimezone(UTC) - found.start_at.astimezone(UTC)).total_seconds() / 60
    assert abs(lead - minutes) <= 5  # planned to the five-minute check
    assert found.start_at.tzinfo is LA


def test_a_running_start_goes_on_through_the_hour_that_comes_twice():
    began = datetime(2026, 11, 1, 1, 40, tzinfo=LA)
    target = EarlyTarget(SOURCE_WAKE, datetime(2026, 11, 1, 4, 30, tzinfo=LA), 68.0, 76.0)
    clock = [began]
    starts = EarlyStarts((EarlyStart(STATE_RUNNING, target, mode="heat", start_at=began),), lambda: clock[0])
    at = began.astimezone(UTC)
    while at < target.ready_at.astimezone(UTC):
        clock[0] = at.astimezone(LA)
        assert starts.edges(clock[0], 64.0, 72.0) == (68.0, 76.0), clock[0]
        at += timedelta(minutes=5)
    assert starts.edges(target.ready_at, 64.0, 72.0) == (64.0, 72.0)


def test_waiting_in_the_repeated_hour_checks_again_in_five_minutes_not_at_once(monkeypatch):
    now = datetime(2026, 11, 1, 1, 30, fold=1, tzinfo=LA)
    blocked = EarlyStart(
        STATE_BLOCKED, EarlyTarget(SOURCE_WAKE, now.replace(hour=4), 68.0, 76.0), "heat", now, "window"
    )
    coordinator = SimpleNamespace(
        config={EARLY_KEY: EarlyStarts((blocked,), lambda: now)}, hass=None, _zone_scoped=lambda fn: fn
    )
    armed = []
    monkeypatch.setattr(
        early_start_live, "async_track_point_in_time", lambda _h, _f, at: armed.append(at) or (lambda: None)
    )
    EarlyStartLive(coordinator)._arm(now)
    assert [at.astimezone(UTC) - now.astimezone(UTC) for at in armed] == [timedelta(minutes=5)]


# --------------------------------------------------------------------------------------------- what the settings say


def test_no_text_says_it_needs_an_awake_schedule():
    assert "only with" not in CONFIG_METADATA["awake_start_early"]["description"]
    guide = FEATURE_GUIDES["schedule"]
    assert "use an Awake schedule" not in guide.summary and "Start early for wake-up" in guide.summary
    assert any("awake_start_early" in step.settings for step in guide.steps)
