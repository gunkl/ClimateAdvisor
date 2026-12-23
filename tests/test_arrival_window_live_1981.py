"""Issue #1981: the arrival window on a running zone, and every place that tells the occupant.

A real coordinator on the simulator's virtual clock. Tuesday 13 January 2026, 08:00, nobody home: comfort 68-76 F,
away 60-82 F, a room at 61 F and a home that is not learned yet.
"""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.climate_advisor import ai_skills_context as asc
from custom_components.climate_advisor import i18n
from custom_components.climate_advisor.arrival_window import ARRIVAL_KEY, ArrivalWindowError
from custom_components.climate_advisor.automation import resolve_active_band
from custom_components.climate_advisor.comfort_periods import EARLY_KEY, saved_config
from custom_components.climate_advisor.const import HEATING_SYSTEM_OPTIONS
from custom_components.climate_advisor.coordinator import _compute_target_band_schedule
from custom_components.climate_advisor.early_start import ARRIVAL_LEAD_BY_SYSTEM, arrival_lead_minutes
from custom_components.climate_advisor.linked_zones_live import follow_arrival
from custom_components.climate_advisor.timeline_surfaces import next_automation
from tests.early_start_plant import Home, simulate
from tests.test_start_early_live import CONFIG, _day
from tests.test_start_early_live import Zone as StartEarlyZone
from tools.sim_harness.build_coordinator import build_headless_coordinator

START = datetime(2026, 1, 13, 8, 0, tzinfo=UTC)
H = timedelta(hours=1)
ZONE = {**CONFIG, "setback_heat": 60.0, "setback_cool": 82.0}


class Zone:
    def __init__(self, config=None, *, occupancy="away", indoor=61.0):
        self.c, self.hass, self.clock, self.log = build_headless_coordinator(
            {**ZONE, **(config or {})},
            start_time=START,
            climate_attributes={"current_temperature": indoor},
            skip_startup_coalesce=True,
        )
        self.c._current_classification = _day()
        self.occupancy(occupancy)
        with self.clock.installed():
            self.c._resolve_tou_schedule_state()
        self.arrival = self.c.arrival

    def occupancy(self, mode):
        self.c._occupancy_mode = mode
        self.c.automation_engine.set_occupancy_mode(mode)

    def set(self, first, last):
        with self.clock.installed():
            asyncio.run(self.arrival.async_set(START + first, START + last))

    def to(self, ahead):
        with self.clock.installed():
            self.clock.advance_to(START + ahead)

    def band(self, at=None):
        with self.clock.installed():
            now = at or self.clock.now()
            engine, mode = self.c.automation_engine, self.c._occupancy_mode
            return resolve_active_band(
                self.c._current_classification,
                self.c.config,
                occupancy_mode=mode,
                now=now,
                safety_hold=engine.planned_safety_hold(mode, now),
                tou_peak=self.c._tou_peak_now(now),
            )

    def events(self):
        return [name for name, _p, _t in self.log if name.startswith("arrival")]


def test_the_empty_house_gets_ready_and_goes_back_when_nobody_comes():
    zone = Zone()
    zone.set(9 * H, 11 * H)
    assert zone.events() == ["arrival_window_set"]
    assert (zone.band().floor, zone.band().context) == (60.0, "away")
    plan = zone.arrival.plan
    assert plan.mode == "heat" and plan.goal == 68.0 and START + 5 * H <= plan.start_at < START + 9 * H
    with zone.clock.installed():
        zone.c._timeline_shadow_run("test")
        assert "arrival" in str(next_automation(zone.c._surface_timeline(live=False), START, "fahrenheit"))

    zone.to(9 * H - timedelta(minutes=5))
    assert zone.arrival.preparing and zone.events().count("arrival_preheat_started") == 1
    assert (zone.band().floor, zone.band().context) == (68.0, "arrival")
    with zone.clock.installed():
        assert zone.c._compute_automation_status().code == "arrival"
        said = zone.c._compute_next_action(zone.c._current_classification, ae=zone.c.automation_engine)
        assert said.code == "arrival" and "ready for an arrival" in said  # not "the house is coasting"
    assert zone.c._build_state_dict()["arrival_window"]["started_at"]
    assert ARRIVAL_KEY not in saved_config(zone.c.config)

    zone.to(11 * H + timedelta(minutes=14))
    assert zone.arrival.preparing
    zone.to(11 * H + timedelta(minutes=16))
    assert zone.arrival.window is None and zone.events()[-1] == "arrival_window_expired"
    assert zone.band().floor == 60.0
    assert "arrival_window" not in zone.c._build_state_dict()


def test_nobody_came_sends_one_notice():
    zone = Zone()
    sent = []

    async def _notify(message, *_args, **_kwargs):
        sent.append(message.key)

    zone.c.automation_engine._notify = _notify
    zone.set(H, 2 * H)
    zone.to(4 * H)
    assert sent.count("notify.arrival_expired") == 1


def test_somebody_arriving_ends_the_window():
    zone = Zone()
    zone.set(2 * H, 4 * H)
    zone.to(3 * H)
    with zone.clock.installed():
        zone.occupancy("home")
        zone.arrival.occupancy_changed("away", "home")
    assert zone.arrival.window is None and zone.events()[-1] == "arrival_window_cleared"


def test_a_window_set_at_home_is_kept_and_does_nothing_until_the_house_is_empty():
    zone = Zone(occupancy="home", indoor=68.0)
    zone.set(6 * H, 8 * H)
    assert zone.arrival.window is not None and ARRIVAL_KEY not in zone.c.config
    zone.to(H)
    with zone.clock.installed():
        zone.occupancy("away")
        zone.arrival.occupancy_changed("home", "away")
    assert ARRIVAL_KEY in zone.c.config
    zone.to(6 * H + timedelta(minutes=1))
    assert zone.band().floor == 68.0


def test_a_window_nobody_left_for_ends_quietly():
    zone = Zone(occupancy="home", indoor=68.0)
    sent = []
    zone.c.automation_engine._notify = lambda *a, **k: sent.append(a)
    zone.set(H, 2 * H)
    zone.to(3 * H)
    assert zone.arrival.window is None
    assert [a for a in sent if "arrival" in str(a[0].key)] == []


def test_a_window_next_month_is_only_kept():
    zone = Zone()
    zone.set(timedelta(days=30), timedelta(days=30, hours=3))
    assert zone.arrival.plan is None and ARRIVAL_KEY not in zone.c.config
    assert zone.arrival.describe()["state"] == "set" and zone.arrival.view("en")["text"].startswith("Arrival expected")


def test_a_new_window_replaces_the_old_and_a_bad_one_changes_nothing():
    zone = Zone()
    zone.set(5 * H, 6 * H)
    kept = zone.arrival.window
    with pytest.raises(ArrivalWindowError):
        zone.set(5 * H, 18 * H)
    assert zone.arrival.window == kept
    zone.set(7 * H, 8 * H)
    assert zone.arrival.window.earliest == START + 7 * H
    assert zone.events() == ["arrival_window_set", "arrival_window_set"]


NEARLY = 2 * H - timedelta(minutes=15)  # a window at 2 h is being prepared for by now


class Writes:
    """The occupancy handler runs (each can write to the thermostat) and the notices sent."""

    def __init__(self, zone):
        self.runs, self.sent = [], []
        handler = zone.c._run_occupancy_handler

        async def _run(mode, *args, **kwargs):
            self.runs.append(mode)
            return await handler(mode, *args, **kwargs)

        async def _notify(message, *_args, **_kwargs):
            if "entity_health" not in str(getattr(message, "key", message)):  # this bare zone has no weather entity
                self.sent.append(getattr(message, "key", message))

        zone.c._run_occupancy_handler = _run
        zone.c.automation_engine._notify = _notify


@pytest.mark.parametrize("indoor", [61.0, 67.5])
@pytest.mark.parametrize("move", [-10, 5, 25, 55])
def test_a_new_estimate_of_the_same_trip_moves_the_window_without_a_pause(indoor, move):
    zone = Zone(indoor=61.0)
    writes = Writes(zone)
    zone.set(2 * H, 3 * H)
    zone.to(NEARLY)
    assert zone.arrival.preparing and writes.runs == ["away"]
    began = zone.arrival.window.started_at
    zone.c._get_indoor_temp = lambda: indoor
    zone.set(2 * H + timedelta(minutes=move), 3 * H + timedelta(minutes=move))
    assert zone.arrival.preparing and zone.arrival.window.started_at == began
    assert zone.arrival.window.earliest == START + 2 * H + timedelta(minutes=move)
    zone.to(NEARLY + timedelta(minutes=20))
    assert zone.arrival.preparing and zone.band().floor == 68.0
    assert writes.runs == ["away"] and writes.sent == []
    assert zone.events().count("arrival_preheat_started") == 1


def test_a_much_later_estimate_lets_the_house_rest_and_starts_again_in_time():
    zone = Zone()
    writes = Writes(zone)
    zone.set(2 * H, 3 * H)
    zone.to(NEARLY)
    zone.set(12 * H, 13 * H)
    assert not zone.arrival.preparing and zone.band().floor == 60.0 and writes.runs == ["away", "away"]
    zone.to(12 * H - timedelta(minutes=1))
    assert zone.arrival.preparing and zone.band().floor == 68.0 and writes.sent == []


@pytest.mark.parametrize("opens", [timedelta(minutes=5), timedelta(0), -timedelta(minutes=40)])
def test_a_window_that_opens_now_starts_at_once_and_says_when_it_is_really_ready(opens):
    zone = Zone()
    zone.set(opens, 3 * H)
    answer = zone.arrival.describe()
    assert answer["state"] == "preparing" and answer["mode"] == "heat" and zone.band().floor == 68.0
    ready = datetime.fromisoformat(answer["comfortable_at"])
    assert START + timedelta(minutes=20) < ready < START + 12 * H
    status = zone.arrival.status_params()
    assert status["late"] == "yes" and zone.arrival.window.started_at == START


def test_inside_the_away_delay_the_window_writes_nothing_itself():
    zone = Zone(indoor=68.0)
    writes = Writes(zone)
    zone.c._occupancy_away_timer_cancel = lambda: None
    zone.set(timedelta(0), 2 * H)
    assert zone.arrival.preparing and writes.runs == []
    zone.set(20 * H, 21 * H)
    assert not zone.arrival.preparing and writes.runs == []


def test_a_new_estimate_with_the_thermostat_off_while_away_does_not_turn_it_off_again():
    zone = Zone({"away_strategy_main": "off_away_vacation", "safety_heat": 50.0, "safety_cool": 90.0})
    zone.set(2 * H, 3 * H)
    assert zone.band().floor == 50.0
    zone.to(NEARLY)
    assert zone.arrival.preparing and zone.band().floor == 68.0
    zone.set(2 * H + timedelta(minutes=20), 3 * H)
    assert zone.arrival.preparing and zone.band().floor == 68.0


def test_a_linked_room_follows_its_main_zones_window():
    main, room = Zone(), Zone({"comfort_heat": 66.0})
    sent = Writes(room).sent
    main.set(2 * H, 3 * H)
    room.arrival.follow(main.arrival)
    with room.clock.installed():
        room.arrival.resolve()
    assert room.arrival.window.latest == START + 3 * H and room.arrival.plan.goal == 66.0
    assert room.arrival.to_state() is None and main.arrival.to_state() is not None
    main.set(4 * H, 5 * H)
    assert room.arrival.window.earliest == START + 4 * H
    with main.clock.installed():
        asyncio.run(main.arrival.async_clear())
    assert room.arrival.window is None
    main.set(H, 2 * H)
    room.to(3 * H)
    assert room.arrival.window is None and not [
        k for k in sent if "arrival" in str(k)
    ]  # over here too, and the main zone tells it
    main.set(4 * H, 5 * H)
    started = room.arrival.window
    room.arrival.follow(main.arrival)  # the main zone was loaded again: the same window goes on
    assert room.arrival.window is started and main.arrival._followers == [room.arrival]
    room.arrival.follow(None)  # disabled or deleted
    assert room.arrival.window is None and not main.arrival._followers
    main.set(4 * H, 5 * H)
    assert room.arrival.window is None
    room.arrival.follow(main.arrival)
    room.arrival.shutdown()
    assert not main.arrival._followers


def test_a_linked_rooms_own_window_is_not_cleared_with_the_main_one():
    main, room = Zone(), Zone()
    room.arrival.follow(main.arrival)
    room.set(4 * H, 5 * H)
    with main.clock.installed():
        assert asyncio.run(main.arrival.async_clear()) is False
        asyncio.run(room.arrival._async_follow(None))
    assert room.arrival.window is not None and room.arrival.to_state() is not None


def test_start_early_and_an_arrival_window_never_act_together():
    """A period at 71 F from 10:00 with Start early on; everybody leaves at 09:30 and is expected at 09:45."""
    office = StartEarlyZone({"setback_heat": 60.0, "setback_cool": 82.0})
    c, arrival = office.c, office.c.arrival

    def _occupancy(old, new):
        with office.clock.installed():
            c._occupancy_mode = new
            c.automation_engine.set_occupancy_mode(new)
            arrival.occupancy_changed(old, new)

    with office.clock.installed():
        asyncio.run(arrival.async_set(START + timedelta(minutes=105), START + 3 * H))
    office.to(START + timedelta(minutes=90))
    office.resolve()
    assert c.config.get(EARLY_KEY) is not None and ARRIVAL_KEY not in c.config  # at home: only Start early
    _occupancy("home", "away")
    assert c.config.get(EARLY_KEY) is None and ARRIVAL_KEY in c.config  # empty: only the arrival window
    assert arrival.plan.goal in (None, 68.0)  # comfortable at 09:45, before the period
    _occupancy("away", "home")
    assert ARRIVAL_KEY not in c.config and arrival.window is None
    office.resolve()
    assert c.config.get(EARLY_KEY) is not None  # home again: Start early goes on


def test_clearing_brings_the_away_temperatures_back():
    zone = Zone()
    zone.set(timedelta(minutes=10), 4 * H)
    assert zone.band().floor == 68.0
    with zone.clock.installed():
        assert asyncio.run(zone.arrival.async_clear()) is True
        assert asyncio.run(zone.arrival.async_clear()) is False
    assert zone.band().floor == 60.0


def test_a_restart_goes_on_with_the_window():
    zone = Zone()
    zone.set(H, 4 * H)
    zone.to(H)
    saved = zone.arrival.to_state()
    again = Zone()
    again.to(H)
    again.arrival.restore(saved)
    with again.clock.installed():
        again.arrival.resolve()
    assert again.arrival.preparing and again.band().floor == 68.0
    assert "arrival_preheat_started" not in again.events()


def test_a_window_at_the_wake_up_warms_to_the_morning_not_the_night():
    zone = Zone({"wake_time": "17:00", "sleep_time": "09:00"})
    zone.set(9 * H, 11 * H)
    zone.to(9 * H - timedelta(minutes=20))
    assert zone.arrival.preparing and zone.band().floor == 68.0


def test_a_thermostat_off_while_away_comes_back_for_the_arrival():
    zone = Zone({"away_strategy_main": "off_away_vacation", "safety_heat": 50.0, "safety_cool": 90.0})
    assert zone.band().floor == 50.0
    zone.set(timedelta(minutes=10), 4 * H)
    assert zone.band().floor == 68.0


def test_a_thermostat_completely_off_while_away_comes_back_for_the_arrival_only():
    """Issue #1985: nothing starts it while nobody is expected; the warm-up is still planned ahead for it."""
    zone = Zone({"away_strategy_main": "full_off_away_vacation"})
    engine = zone.c.automation_engine
    engine._away_setback_pending = False  # the 15 minutes after leaving are over
    with zone.clock.installed():
        assert engine.full_off_now() and not zone.c._tou_bank_family_allowed("heat")
    zone.set(4 * H, 5 * H)
    plan = zone.arrival.plan
    assert plan.mode == "heat" and START < plan.start_at < START + 4 * H
    with zone.clock.installed():
        assert engine.full_off_now()  # still off until then
    zone.to(plan.start_at - START + timedelta(minutes=6))  # a start is worked out to within 5 minutes
    with zone.clock.installed():
        assert zone.arrival.preparing and not engine.full_off_now()
        assert zone.c._tou_bank_family_allowed("heat") and zone.band().floor == 68.0
    zone.to(5 * H + timedelta(minutes=16))
    with zone.clock.installed():
        assert zone.arrival.window is None and engine.full_off_now()


PEAK = {"id": "p", "name": "Evening", "days": ["tue"], "start": "16:00", "end": "20:00", "cost_tag": "high"}


@pytest.mark.parametrize(("choice", "inside"), [({"during_period": "lower", "lower_by_f": 4.0}, 64.0), ({}, 68.0)])
def test_a_window_opening_in_a_high_cost_period_is_warm_before_it(choice, inside):
    """Expected at 17:00, the expensive hours start at 16:00: warm by 16:00, then the period's own choice."""
    zone = Zone({"schedules": [PEAK | choice]})
    zone.set(9 * H, 11 * H)
    if choice:
        assert zone.arrival.plan.ready_at == START + 8 * H and zone.arrival.plan.start_at < START + 8 * H
    zone.to(8 * H - timedelta(minutes=5))
    if choice:
        assert zone.band().floor == 68.0
    zone.to(9 * H + timedelta(minutes=5))
    assert zone.band().floor == inside


@pytest.mark.parametrize(("choice", "floor"), [({"on_arrival": "comfort"}, 68.0), ({}, 64.0)])
def test_coming_home_inside_a_high_cost_period_follows_that_periods_own_choice(choice, floor):
    """Issue #1984: warm by 16:00, "Lower" while the house is still empty; at the arrival "If someone comes home" says
    whether the usual temperatures come back."""
    zone = Zone({"schedules": [PEAK | {"during_period": "lower", "lower_by_f": 4.0} | choice]})
    zone.set(9 * H, 11 * H)
    zone.to(8 * H - timedelta(minutes=5))
    assert zone.arrival.preparing and zone.band().floor == 68.0
    zone.to(9 * H + timedelta(minutes=5))
    assert zone.band().floor == 64.0  # nobody is home yet
    with zone.clock.installed():
        zone.c._compute_occupancy_mode = lambda: "home"
        asyncio.run(zone.c._apply_confirmed_occupancy_change("input_boolean.home"))
    assert zone.arrival.window is None and ARRIVAL_KEY not in zone.c.config
    assert zone.band().floor == floor


def test_a_high_cost_period_set_to_off_keeps_the_safe_temperature_while_empty():
    zone = Zone({"schedules": [PEAK | {"during_period": "off"}], "safety_heat": 52.0, "safety_cool": 90.0})
    zone.set(9 * H, 11 * H)
    zone.to(8 * H - timedelta(minutes=5))
    assert zone.band().floor == 68.0
    zone.to(9 * H + timedelta(minutes=5))
    assert zone.band().floor == 52.0
    with zone.clock.installed():
        zone.c._resolve_tou_schedule_state()
        assert zone.c._compute_automation_status().code != "arrival"  # Status names the period


def test_a_manual_change_in_the_empty_house_is_left_alone_at_both_ends():
    zone = Zone()
    zone.set(2 * H, 3 * H)
    ran = []

    async def _handler(mode):
        ran.append(mode)

    zone.c._run_occupancy_handler = _handler
    zone.c.automation_engine._manual_override_active = True
    with zone.clock.installed():
        zone.arrival.window = zone.arrival.window.__class__(
            zone.arrival.window.earliest, zone.arrival.window.latest, START
        )
        zone.arrival.resolve()
        asyncio.run(zone.arrival._async_changed(write=True))
        assert zone.arrival.preparing and ran == []
        zone.c.automation_engine._manual_override_active = False
        asyncio.run(zone.arrival._async_changed(write=True))
    assert ran == ["away"]


def test_a_home_that_cannot_be_ready_in_four_hours_says_when_it_will_be():
    zone = Zone({"heating_system": "underfloor"}, indoor=50.0)
    zone.set(timedelta(minutes=20), 6 * H)
    assert zone.arrival.preparing and zone.arrival.plan.comfortable_at > START + timedelta(minutes=20)
    assert zone.arrival.status_params()["late"] == "yes"


def test_the_grace_applies_at_once_and_an_unreadable_one_is_the_default():
    zone = Zone({"arrival_grace_minutes": "?"})
    assert zone.arrival.until is None and zone.arrival.describe() is None and zone.arrival.view("en") is None
    assert zone.arrival.grace == timedelta(minutes=15)
    zone.set(6 * H, 8 * H)
    with zone.clock.installed():
        zone.arrival.apply_setting({"arrival_grace_minutes": 45})
        zone.arrival.apply_setting({"arrival_grace_minutes": 45})
        zone.arrival.resolve()
    assert zone.arrival.until == START + 8 * H + timedelta(minutes=45)


def test_a_room_still_cold_after_the_opening_says_it_is_heating():
    zone = Zone()
    zone.set(timedelta(minutes=20), 6 * H)
    zone.to(H)
    assert zone.arrival.status_params()["mode"] == "heat"


def test_the_chart_draws_the_arrival_hours():
    zone = Zone()
    zone.set(6 * H, 8 * H)
    hours = [START + n * H for n in range(12)]
    with zone.clock.installed():
        rows = _compute_target_band_schedule(
            hours, zone.c.config, "away", START, classification=zone.c._current_classification
        )
    lows = [row["lower"] for row in rows]
    assert lows[0] == 60.0 and lows[6] == lows[8] == 68.0 and lows[9] == 60.0


@pytest.mark.parametrize(
    "event", ["arrival_window_set", "arrival_preheat_started", "arrival_window_expired", "arrival_window_cleared"]
)
def test_every_event_reads_well_in_the_activity_list(event):
    payload = {"earliest": START.isoformat(), "latest": (START + H).isoformat(), "mode": "heat", "target": 68.0}
    label, _facts = asc.EVENT_RENDERERS[event](payload, "fahrenheit")
    assert "rrival" in str(label) or "arrived" in str(label)


def test_the_activity_list_does_not_call_the_warm_up_a_setback():
    row = {"mode": "away", "occupancy": "away", "floor": 68.0, "ceiling": 76.0, "outcome": "sent", "arrival": True}
    label, _facts = asc.EVENT_RENDERERS["occupancy_setback"](row, "fahrenheit")
    assert "expected arrival" in str(label) and "setback" not in str(label)


# ---- how often the house is ready on time ----


@pytest.mark.parametrize(
    ("system", "tau_e", "learned", "share"),
    [
        ("forced_air", 0.0, True, 0.95),
        ("radiators", 1.0, True, 0.9),
        ("underfloor", 2.5, True, 0.85),
        ("forced_air", 0.0, False, 0.8),
        ("radiators", 1.0, False, 0.9),
        ("underfloor", 2.5, False, 0.85),
    ],
)
def test_how_often_the_house_is_ready_at_the_start_of_the_window(system, tau_e, learned, share):
    """60 to 68 F for 17:00, over heater power, insulation and 10-40 F outside: comfortable within 15 minutes of the
    start. A home that is not learned yet gets a fixed lead that grows with the degrees to make up."""
    ready_at = START + 9 * H
    ready = []
    for power in (6.0, 9.0, 12.0):
        for leak in (0.03, 0.05):
            for out in (10.0, 25.0, 40.0):
                home = Home(leak=leak, heat=power, tau_e=tau_e)
                got = simulate(
                    home, ready_at=ready_at, outdoor=out, held=(60.0, 82.0), target=(68.0, 76.0), room=60.5,
                    learned=learned, heating_system=system, for_arrival=True,
                )  # fmt: skip
                ready.append(got.ready_minutes is not None and got.ready_minutes <= 15)
    assert sum(ready) / len(ready) >= share


@pytest.mark.parametrize("away", [79.0, 82.0])
def test_cooling_a_home_that_is_not_learned_yet_is_ready_far_more_often(away):
    """From a mild and a deep Away temperature to 75 F, 80 to 103 F outside, against Start early's fixed 45 minutes."""

    def ready(for_arrival):
        got = [
            simulate(
                Home(leak=leak, cool=power), ready_at=START + 9 * H, outdoor=out, held=(60.0, away),
                target=(60.0, 75.0), room=away + 0.5, learned=False, for_arrival=for_arrival,
            ).ready_minutes
            for power in (4.0, 6.0, 9.0) for leak in (0.03, 0.05) for out in (80.0, 88.0, 95.0, 103.0)
        ]  # fmt: skip
        return sum(m is not None and m <= 15 for m in got) / len(got)

    assert ready(True) >= 0.75 and ready(True) >= ready(False) + 0.25


@pytest.mark.parametrize(
    ("system", "mode", "move", "minutes"),
    [
        ("forced_air", "heat", 2.0, 45), ("forced_air", "heat", 8.0, 120), (None, "heat", 8.0, 120),
        ("radiators", "heat", 2.0, 120), ("radiators", "heat", 8.0, 220), ("room_heater", "heat", 8.0, 220),
        ("underfloor", "heat", 2.0, 180), ("underfloor", "heat", 5.0, 220), ("underfloor", "cool", 7.0, 126),
        ("forced_air", "cool", 2.0, 45),
    ],
)  # fmt: skip
def test_the_fixed_lead_grows_with_the_degrees_and_is_never_shorter_than_start_earlys(system, mode, move, minutes):
    assert arrival_lead_minutes(system, mode, move) == minutes


def test_every_heating_system_has_an_arrival_lead_and_it_starts_at_most_four_hours_ahead():
    assert set(ARRIVAL_LEAD_BY_SYSTEM) == set(HEATING_SYSTEM_OPTIONS)
    zone = Zone({"heating_system": "radiators"}, indoor=50.0)
    zone.c._thermal_model = {}
    zone.set(8 * H, 9 * H)
    assert timedelta(0) <= zone.arrival.plan.start_at - (START + 4 * H) <= timedelta(minutes=5)


def test_a_home_that_is_not_learned_yet_calls_its_times_estimates():
    """Status and the action's answer promise nothing until the home is learned; with nothing to do they say nothing."""
    zone = Zone()
    zone.set(timedelta(0), 3 * H)
    learned = zone.arrival.plan
    for learning in (True, False):
        zone.arrival.plan = replace(learned, learning=learning)
        assert zone.arrival.describe()["home_learned_well_enough"] is not learning
        params = zone.arrival.status_params()
        for lang in i18n.LANGUAGES:
            text = i18n.render(i18n.Msg("status.auto.arrival", **params), lang)
            other = i18n.render(i18n.Msg("status.auto.arrival", **{**params, "learning": "no"}), lang)
            assert (text != other) is learning
    zone.arrival.plan = replace(learned, mode=None, learning=False)
    assert zone.arrival.describe()["home_learned_well_enough"] is None


def test_the_expected_time_holds_steady_while_an_unlearned_home_warms_as_expected():
    zone = Zone(indoor=60.0)
    zone.c._thermal_model = {}
    late = []
    for room, passed in ((60.0, 0), (62.0, 30), (64.0, 60)):
        zone.c._get_indoor_temp = lambda room=room: room
        late.append(zone.arrival._late("heat", 68.0, START, START, START + timedelta(minutes=passed), True))
    assert late == [START + timedelta(minutes=m) for m in (120, 120, 120)]


def _entry(entry_id, zone, **data):
    entry = SimpleNamespace(entry_id=entry_id, domain="climate_advisor", disabled_by=None, data=data)
    if zone is not None:
        entry.runtime_data = zone.c
    return entry


def test_which_main_zones_window_a_room_follows():
    """Only a loaded, enabled main zone whose home/away the room uses; otherwise the room is on its own."""
    main, room = Zone(), Zone()
    main.set(4 * H, 5 * H)
    house = _entry("main", main, home_toggle_entity="input_boolean.home")
    bedroom = _entry("room", room, linked_main_zone="main")
    entries = {"main": house, "room": bedroom}
    hass = SimpleNamespace(config_entries=SimpleNamespace(async_get_entry=entries.get))

    def _follows():
        follow_arrival(hass, bedroom)
        return room.arrival.window is not None and room.arrival in main.arrival._followers

    assert _follows()
    bedroom.data = {"linked_main_zone": "main", "linked_follow_occupancy": False}
    assert not _follows() and room.arrival.window is None
    bedroom.data = {"linked_main_zone": "main"}
    house.data = {}  # no home/away toggle to follow
    assert not _follows()
    house.data = {"home_toggle_entity": "input_boolean.home"}
    house.disabled_by = "user"
    assert not _follows()
    house.disabled_by = None
    assert _follows()
    del house.runtime_data  # not loaded
    assert not _follows()
    house.runtime_data = main.c
    assert _follows()
    del entries["main"]  # deleted
    assert not _follows() and room.arrival.window is None

    follow_arrival(hass, house)  # an ordinary zone
    assert main.arrival.window is not None
    follow_arrival(hass, _entry("gone", None))  # a zone that is not running


@pytest.mark.parametrize("grace", [None, "x", float("nan"), float("inf"), 1e300])
def test_a_grace_that_is_not_a_usable_number_never_stops_the_zone(grace):
    zone = Zone({"arrival_grace_minutes": grace})
    zone.set(9 * H, 11 * H)
    assert timedelta(0) < zone.arrival.grace <= timedelta(minutes=120)
    assert zone.arrival.window is not None


def test_a_window_too_far_ahead_is_refused_and_the_one_there_stays():
    zone = Zone()
    zone.set(9 * H, 11 * H)
    before = zone.arrival.window
    with pytest.raises(ArrivalWindowError):
        zone.set(timedelta(days=400), timedelta(days=400) + H)
    assert zone.arrival.window == before


def test_a_window_that_cannot_be_planned_is_forgotten_and_the_update_goes_on(monkeypatch, caplog):
    zone = Zone()
    zone.set(9 * H, 11 * H)
    monkeypatch.setattr(zone.arrival, "_arm", lambda *_a: 1 / 0)
    with zone.clock.installed():
        zone.c._resolve_target_band_schedule()
    assert zone.arrival.window is None and ARRIVAL_KEY not in zone.c.config
    assert "cannot be planned" in caplog.text
    assert zone.band().floor == 60.0


def test_an_action_whose_window_cannot_be_planned_says_so(monkeypatch):
    zone = Zone()
    monkeypatch.setattr(zone.arrival, "_arm", lambda *_a: 1 / 0)
    with pytest.raises(RuntimeError):
        zone.set(9 * H, 11 * H)
    assert zone.arrival.window is None


def test_an_early_start_that_cannot_be_planned_leaves_the_normal_band(monkeypatch, caplog):
    zone = Zone(occupancy="home")
    monkeypatch.setattr(type(zone.c.early), "asked_for", property(lambda _s: 1 / 0))
    with zone.clock.installed():
        zone.c._resolve_target_band_schedule()
    assert EARLY_KEY not in zone.c.config and "early start cannot be planned" in caplog.text
    assert zone.band().floor == 68.0


def test_a_saved_window_too_far_ahead_is_dropped_with_a_log_line(caplog):
    zone = Zone()
    far = START + timedelta(days=361)
    with zone.clock.installed():
        zone.arrival.restore({"earliest": far.isoformat(), "latest": (far + H).isoformat()})
    assert zone.arrival.window is None and "dropped" in caplog.text


def test_a_room_that_follows_a_main_zone_gets_the_same_limit():
    main, room = Zone(), Zone()
    room.arrival.follow(main.arrival)
    with pytest.raises(ArrivalWindowError):
        main.set(timedelta(days=400), timedelta(days=400) + H)
    assert room.arrival.window is None
    with pytest.raises(ArrivalWindowError):
        room.set(timedelta(days=400), timedelta(days=400) + H)
