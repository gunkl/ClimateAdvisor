"""Issues #2004 / #2008: "Start early" on a running zone: when it may run, and every place that tells the occupant.

A real coordinator on the simulator's virtual clock. Tuesday 13 January 2026, 08:00: comfort 68 F, a "Home office"
period at 71 F from 10:00 to 12:00 on a schedule helper, and a home that is not learned yet (45 minutes ahead).
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.climate_advisor import ai_skills_context as asc
from custom_components.climate_advisor import i18n
from custom_components.climate_advisor.automation import select_comfort_band
from custom_components.climate_advisor.awake_schedule import AWAKE_WEEK_KEY
from custom_components.climate_advisor.classifier import DayClassification
from custom_components.climate_advisor.comfort_periods import EARLY_KEY, LIVE_KEY, saved_config, stored_periods
from custom_components.climate_advisor.coordinator import _compute_target_band_schedule
from custom_components.climate_advisor.dashboard_api import build_settings_extra
from custom_components.climate_advisor.early_start import STATE_BLOCKED, STATE_PLANNED, STATE_RUNNING
from custom_components.climate_advisor.early_start_live import EarlyStartLive
from custom_components.climate_advisor.operation_timeline import StepKind
from custom_components.climate_advisor.timeline_surfaces import next_automation
from tools.sim_harness.build_coordinator import build_headless_coordinator

DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
PERIOD = {"id": "o", "name": "Office", "entity": "schedule.office", "heat": 71.0, "cool": 76.0}
CONFIG = {
    "comfort_heat": 68.0,
    "comfort_cool": 76.0,
    "sleep_heat": 64.0,
    "sleep_cool": 72.0,
    "wake_time": "06:30",
    "sleep_time": "22:30",
}
START = datetime(2026, 1, 13, 8, 0, tzinfo=UTC)
TEN = START + timedelta(hours=2)


def _day(hvac_mode: str = "heat") -> DayClassification:
    cold = hvac_mode == "heat"
    return DayClassification(
        day_type="cold" if cold else "hot",
        trend_direction="stable",
        trend_magnitude=0.0,
        today_high=40.0 if cold else 98.0,
        today_low=28.0 if cold else 70.0,
        tomorrow_high=40.0 if cold else 98.0,
        tomorrow_low=28.0 if cold else 70.0,
        hvac_mode=hvac_mode,
        windows_recommended=False,
    )


class Zone:
    def __init__(self, config=None, *, start=START, indoor=68.0, mode="heat", early=True):
        blocks = {d: ([{"from": "10:00:00", "to": "12:00:00"}] if d == "tuesday" else []) for d in DAYS}
        merged = {
            **CONFIG,
            "comfort_periods": [{**PERIOD, **({"start_early": True} if early else {})}],
            "sim_schedules": {"schedule.office": blocks},
            **(config or {}),
        }
        self.c, self.hass, self.clock, self.log = build_headless_coordinator(
            merged,
            start_time=start,
            climate_attributes={"current_temperature": indoor},
            skip_startup_coalesce=True,
        )
        self.c._current_classification = _day(mode)
        self.early = self.c.early

    def resolve(self):
        with self.clock.installed():
            self.early.resolve()
        return self.early.starts

    def to(self, at: datetime):
        with self.clock.installed():
            self.clock.advance_to(at)

    def one(self):
        starts = self.resolve()
        assert starts is not None
        (start,) = starts.starts
        return start


def test_a_period_is_planned_then_started_and_says_so():
    zone = Zone()
    start = zone.one()
    assert (start.state, start.learning, start.goal) == (STATE_PLANNED, True, 71.0)
    assert TEN - timedelta(minutes=50) <= start.start_at <= TEN - timedelta(minutes=40)
    assert zone.early.status_params() is None and zone.early.to_state() == []
    with zone.clock.installed():
        zone.c._timeline_shadow_run("test")
        upcoming = next_automation(zone.c._surface_timeline(live=False), zone.clock.now(), "fahrenheit")
    assert "early" in str(upcoming)

    zone.to(TEN - timedelta(minutes=30))
    assert zone.early.running is not None
    assert [name for name, _p, _t in zone.log].count("early_start") == 1
    with zone.clock.installed():
        status = zone.c._compute_automation_status()
    assert status.code == "early_start"
    assert zone.c._build_state_dict()["early_start"] == zone.early.to_state() != []
    assert EARLY_KEY not in saved_config(zone.c.config)

    zone.to(TEN + timedelta(minutes=1))
    zone.resolve()
    assert zone.early.running is None and "early_start" not in zone.c._build_state_dict()


def test_off_does_nothing():
    zone = Zone(early=False)
    assert zone.resolve() is None and not zone.early.asked_for and EARLY_KEY not in zone.c.config
    zone.to(TEN - timedelta(minutes=10))
    assert "early_start" not in [name for name, _p, _t in zone.log]


@pytest.mark.parametrize("mode", ["away", "vacation"])
def test_nothing_is_planned_for_an_empty_house(mode):
    zone = Zone()
    zone.c._occupancy_mode = mode
    assert zone.resolve() is None


@pytest.mark.parametrize(
    ("why", "arrange"),
    [
        ("manual", lambda c: setattr(c.automation_engine, "_manual_override_active", True)),
        ("window", lambda c: setattr(c, "_any_sensor_open", lambda: True)),
        ("fireplace", lambda c: setattr(c.automation_engine, "fireplace_hold_active", lambda: True)),
        ("high_cost", lambda c: setattr(c, "_tou_peak_now", lambda _now: SimpleNamespace(adjusts=True))),
    ],
)
def test_it_waits_while_something_else_comes_first(why, arrange):
    zone = Zone(start=TEN - timedelta(minutes=30))
    zone.early.unload()
    zone.c.config.pop(EARLY_KEY, None)
    zone.early._since = {}
    arrange(zone.c)
    if why == "high_cost":  # the band itself needs the real period, so only the reason is asked here
        assert zone.early._blocked(zone.clock.now()) == why
        return
    start = zone.one()
    assert (start.state, start.blocked) == (STATE_BLOCKED, why)
    assert zone.early.running is None and zone.early.to_state() == []


def test_a_blocked_start_begins_when_the_block_ends():
    zone = Zone(start=TEN - timedelta(minutes=30))
    zone.early.unload()
    zone.c.config.pop(EARLY_KEY, None)
    zone.early._since = {}
    zone.c._any_sensor_open = lambda: True
    assert zone.one().state == STATE_BLOCKED
    del zone.c._any_sensor_open
    zone.to(TEN - timedelta(minutes=20))  # its own five-minute check
    assert zone.early.running is not None


def test_a_high_cost_period_moves_the_start_to_its_end():
    peak = {
        "id": "p",
        "name": "Peak",
        "days": ["all"],
        "start": "08:50",
        "end": "09:40",
        "cost_tag": "high",
        "preheat_max": 68.0,
        "during_period": "lower",
    }

    def _zone(schedule):
        zone = Zone({"schedules": [schedule]})
        zone.c._tou_kept_schedules = zone.c._stored_schedules([schedule])  # as each update cycle leaves them
        return zone

    zone = _zone(peak)
    assert zone.one().start_at == START.replace(hour=9, minute=40)
    zone = _zone({**peak, "end": "10:00"})
    assert zone.resolve() is None  # nothing is left of the lead


def test_a_side_the_zone_cannot_use_never_starts():
    zone = Zone()
    zone.c._tou_bank_family_allowed = lambda _mode: False
    assert zone.resolve() is None


def test_cooling_starts_early_too():
    zone = Zone(
        {"comfort_periods": [{**PERIOD, "cool": 72.0, "heat": 66.0, "start_early": True}]}, indoor=76.0, mode="cool"
    )
    start = zone.one()
    assert (start.mode, start.goal) == ("cool", 72.0)
    (step,) = zone.early.planned_steps()
    assert step[1:] == (TEN, "cool", 72.0)


def _awake(**extra):
    return {
        "comfort_periods": [],
        "awake_schedule_entity": "schedule.awake",
        "awake_start_early": True,
        "sim_schedules": {"schedule.awake": {d: [{"from": "06:00:00", "to": "22:00:00"}] for d in DAYS}},
        **extra,
    }


def test_the_wake_up_the_chart_and_the_overnight_pre_cool():
    night = START.replace(hour=3)
    wake = START.replace(hour=6)
    zone = Zone(_awake(), start=night, indoor=64.0)
    assert AWAKE_WEEK_KEY in zone.c.config and zone.early.asked_for
    start = zone.one()
    assert start.target.ready_at == wake and start.goal == 68.0
    hours = [night + timedelta(minutes=30 * n) for n in range(10)]
    with zone.clock.installed():
        rows = _compute_target_band_schedule(hours, zone.c.config, "home", night)
    floors = {h.strftime("%H:%M"): row["lower"] for h, row in zip(hours, rows, strict=True)}
    assert floors["05:00"] == 64.0 and floors["05:30"] == floors["06:00"] == floors["07:00"] == 68.0

    zone.c._pre_cool_trigger_dt = night + timedelta(hours=1)
    assert zone.resolve() is None  # the pre-cool keeps this night


def test_after_the_wake_up_the_chart_stays_open_for_the_morning_ramp():
    zone = Zone(_awake(), start=START.replace(hour=5, minute=30), indoor=64.0)
    zone.resolve()
    assert zone.early.running is not None
    zone.to(START.replace(hour=6, minute=1))
    starts = zone.resolve()
    assert starts is not None and starts.done is not None and zone.early.running is None
    zone.to(START.replace(hour=8, minute=5))
    after = zone.resolve()
    assert after is None or after.done is None


def test_the_setting_applies_at_once():
    zone = Zone(_awake(awake_start_early=False), start=START.replace(hour=3), indoor=64.0)
    assert not zone.early.asked_for
    spawned = []
    zone.c._spawn = lambda coro: (spawned.append(1), coro.close())
    zone.early.apply_setting({"awake_start_early": False})
    assert spawned == []
    zone.early.apply_setting({"awake_start_early": True})
    assert spawned == [1] and zone.early.asked_for


def test_a_restart_goes_on_with_it():
    zone = Zone(start=TEN - timedelta(minutes=40))
    assert zone.one().state == STATE_RUNNING
    saved = zone.early.to_state()
    again = EarlyStartLive(zone.c)
    again.restore([*saved, "broken", ["a", "b", "heat", "not a time"], None])
    assert again.to_state() == saved
    again.restore({"not": "a list"})
    assert again.to_state() == saved


def test_nothing_is_written_right_after_a_restart():
    zone = Zone(start=TEN - timedelta(minutes=46))
    zone.early.unload()
    writes = []
    zone.c._suppress_during_startup_coalescing = lambda _what: True
    zone.c._reapply_classification_after_tou_change = lambda: writes.append(1)
    zone.early._since = {}
    zone.c.config.pop(EARLY_KEY, None)
    with zone.clock.installed():
        zone.clock.advance_to(TEN - timedelta(minutes=40))
        asyncio.run(zone.early._async_due(zone.clock.now()))
    assert zone.early.running is not None and writes == []


def test_settings_say_which_fixed_time_is_used_until_the_home_is_learned():
    zone = Zone()
    extra = build_settings_extra(zone.c.config, zone.early)
    assert extra["start_early_fixed_minutes"] == 45 and extra["comfort_periods"][0]["start_early"] is True
    assert build_settings_extra(zone.c.config)["start_early_fixed_minutes"] is None
    slow = Zone({"heating_system": "underfloor"})
    assert build_settings_extra(slow.c.config, slow.early)["start_early_fixed_minutes"] == 180
    off = Zone(early=False)
    assert build_settings_extra(off.c.config, off.early)["start_early_fixed_minutes"] is None


def test_the_activity_entry_reads_as_a_sentence():
    payload = {"mode": "heat", "target": 71.0, "ready_at": TEN.isoformat(), "learning": True}
    label, fact = asc._render_early_start(payload, "fahrenheit")
    shown = i18n.render(label, "en")
    assert shown.startswith("Started heating early") and "not learned well enough" in shown
    assert "71" in i18n.render(fact, "en")
    calm, _ = asc._render_early_start({**payload, "learning": False, "mode": "cool"}, "celsius")
    assert i18n.render(calm, "en").startswith("Started cooling early") and "fixed" not in i18n.render(calm, "en")


def test_a_period_keeps_its_choice():
    on, off = stored_periods({"comfort_periods": [{**PERIOD, "start_early": True}, {**PERIOD, "id": "p"}]})
    assert on.start_early is True and off.start_early is False


def test_the_plan_lists_the_start():
    zone = Zone()
    zone.resolve()
    with zone.clock.installed():
        zone.c._timeline_shadow_run("test")
        steps = zone.c._surface_timeline(live=False).steps
    (step,) = [s for s in steps if s.reason == "pre_heat_start.early"]
    assert step.kind == StepKind.PREHEAT_START and step.facts["ready"] == TEN.isoformat()


@pytest.mark.parametrize("planned_again", [False, True])
@pytest.mark.parametrize(
    ("mode", "indoor", "period", "held"),
    [
        ("heat", 68.0, {"heat": 71.0, "cool": 76.0}, (71.0, 76.0)),
        ("cool", 76.0, {"heat": 68.0, "cool": 73.0}, (68.0, 73.0)),
    ],
)
def test_no_step_back_before_the_schedule_has_switched_on(mode, indoor, period, held, planned_again):
    """At the set time the schedule helper can read "off" for an instant: a refresh then keeps the temperature."""
    zone = Zone({"comfort_periods": [{**PERIOD, **period, "start_early": True}]}, indoor=indoor, mode=mode)
    zone.resolve()
    zone.to(TEN - timedelta(minutes=30))
    assert zone.early.running is not None

    def band():
        found = select_comfort_band(
            zone.c._current_classification,
            zone.c.config,
            occupancy_mode="home",
            in_sleep_window=False,
            aggressive_savings=False,
            at=zone.clock.now(),
        )
        return found.floor, found.ceiling

    with zone.clock.installed():
        assert band() == held
        zone.clock.advance_to(TEN)
        zone.c.config[LIVE_KEY].on["schedule.office"] = False
        if planned_again:
            zone.early.resolve()
            assert zone.early.running is None
        assert band() == held
        zone.clock.advance_to(TEN + timedelta(minutes=1))
        zone.c.config[LIVE_KEY].on["schedule.office"] = False
        assert band() == (68.0, 76.0)  # a schedule that stays off is not followed any longer
