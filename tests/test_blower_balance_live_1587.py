"""Issue #1587 step 4: the live blower balancing learning (``blower_balance_live.py``) with a stand-in coordinator.

Occupant story: with rooms that balance and a forced-air thermostat, Climate Advisor watches the blower, measures each
blower-only run and, while everyone is away, runs a 15-minute blower test about ten minutes after the home empties.
The test stops early when heating or cooling starts, a fire is lit, someone comes home or a fan rule blocks the
blower; when the person changes the blower during a test it is theirs and Climate Advisor leaves it alone. A blower-off
a test still owes survives a restart.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.climate_advisor import blower_balance_live as bbl
from custom_components.climate_advisor import blower_learning as bl

T0 = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
TSTAT = "climate.main"


class _States:
    def __init__(self) -> None:
        self.data: dict[str, SimpleNamespace] = {}

    def get(self, entity: str) -> SimpleNamespace | None:
        return self.data.get(entity)

    def set(self, entity: str, state: str, **attributes: Any) -> None:
        self.data[entity] = SimpleNamespace(state=state, attributes=attributes)


class _Engine:
    def __init__(self, hass: SimpleNamespace) -> None:
        self.hass = hass
        self.thermostat: Any = TSTAT
        self.dry_run = False
        self.fan_owner = SimpleNamespace(
            active=False,
            override_active=False,
            min_runtime_active=False,
            forced_air_thermostat=self.forced_air_thermostat,
            command_blower_trial=self.command_blower_trial,
            set_blower_trial_state=self.set_blower_trial_state,
            note_blower_trial_run=self.note_blower_trial_run,
            off_hold_active=lambda: self.hold,
            hvac_fan_restriction_block_reason=lambda: self.restriction,
        )
        self.natural_vent = SimpleNamespace(active=False)
        self.fan_limits = SimpleNamespace(
            humid_air_verdict=self.humid_air_verdict, outdoor_air_blocked=self.outdoor_air_blocked
        )
        self.window_cooling = SimpleNamespace(session_active=False)
        self.hold = False
        self.humid = False
        self.outdoor = False
        self.restriction: str | None = None
        self.accept = True
        self.commands: list[tuple[str, bool]] = []
        self.flags: list[bool] = []
        self.runs: list[tuple[datetime, datetime]] = []
        self.source_router = SimpleNamespace(sources=["climate.second", 5])

    def forced_air_thermostat(self) -> Any:
        if self.thermostat == "boom":
            raise RuntimeError("half built")
        return self.thermostat

    def _fan_profile_for(self, _entity: str) -> None:
        return None

    def humid_air_verdict(self) -> SimpleNamespace:
        return SimpleNamespace(blocks=self.humid)

    def outdoor_air_blocked(self) -> bool:
        return self.outdoor

    async def command_blower_trial(self, entity: str, on: bool) -> bool:
        self.commands.append((entity, on))
        if self.accept:
            state = self.hass.states.get(entity)
            if state is None:
                return False  # no fan modes to choose from
            state.attributes["fan_mode"] = "on" if on else "auto"
        return self.accept

    def set_blower_trial_state(self, *, running: bool) -> None:
        self.flags.append(running)

    def note_blower_trial_run(self, start: datetime, end: datetime) -> None:
        self.runs.append((start, end))


class _Co:
    def __init__(self, **config: Any) -> None:
        self.config: dict[str, Any] = {
            "climate_entity": TSTAT,
            "temp_unit": "fahrenheit",
            "rooms": [
                {"id": "r1", "name": "Den", "sensor": "sensor.den"},
                {"id": "r2", "name": "Loft", "sensor": "sensor.loft"},
            ],
            **config,
        }
        self.hass = SimpleNamespace(states=_States())
        self.hass.states.set(TSTAT, "heat", fan_mode="auto", fan_modes=["auto", "on"], hvac_action="idle")
        self.automation_engine = _Engine(self.hass)
        self._occupancy_mode = "away"
        self.occupancy = SimpleNamespace(away_since=T0 - timedelta(hours=1))
        self._startup_coalesce_active = False
        self._unsub_listeners: list[Any] = []
        self.windows = False
        self.fire = False
        self.main: Any = 70.0
        self.room_temps: dict[str, float | None] = {"r1": 68.0, "r2": 73.0}
        self.saves = 0
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.spawned: list[Any] = []

    @property
    def openings(self) -> SimpleNamespace:
        return SimpleNamespace(any_open=self._any_open)

    def _any_open(self) -> bool:
        if self.windows == "boom":
            raise RuntimeError("no sensors")
        return bool(self.windows)

    @property
    def fireplace(self) -> SimpleNamespace:
        if self.fire == "boom":
            raise RuntimeError("no session")
        return SimpleNamespace(burning=self.fire)

    @property
    def readings(self) -> SimpleNamespace:
        return SimpleNamespace(indoor_reading=self._indoor_reading)

    def _indoor_reading(self) -> SimpleNamespace:
        if self.main == "boom":
            raise RuntimeError("no sensor")
        return SimpleNamespace(primary_value=self.main)

    async def _async_save_state(self) -> None:
        self.saves += 1

    def _spawn(self, coro: Any) -> None:
        self.spawned.append(coro)

    async def drain(self) -> None:
        while self.spawned:
            await self.spawned.pop(0)

    def push_blower_balance_status(self) -> None:
        self.pushes = getattr(self, "pushes", 0) + 1

    def _emit_event(self, name: str, data: dict[str, Any]) -> None:
        self.events.append((name, data))

    def _zone_scoped(self, func: Any) -> Any:
        return func

    def _zone_scoped_sync(self, func: Any) -> Any:
        return func


@pytest.fixture
def clock(monkeypatch):
    """A movable clock for dt_util.now()/utcnow() and stand-ins for the HA timers and listeners."""
    now = [T0]
    dt_mod = sys.modules["homeassistant.util.dt"]
    dt_mod.now = lambda time_zone=None: now[0]
    dt_mod.utcnow = lambda: now[0]
    timers: list[tuple[float, Any]] = []
    cancelled: list[bool] = []

    def _later(_hass, delay, func):
        timers.append((delay, func))
        return lambda: cancelled.append(True)

    monkeypatch.setattr(bbl, "async_call_later", _later)
    monkeypatch.setattr(bbl, "async_track_state_change_event", lambda _h, entities, _f: ("listener", tuple(entities)))
    clock_ns = SimpleNamespace(now=now, timers=timers, cancelled=cancelled)

    def advance(minutes: float) -> None:
        now[0] = now[0] + timedelta(minutes=minutes)

    clock_ns.advance = advance
    return clock_ns


@pytest.fixture
def co(monkeypatch):
    coordinator = _Co()
    monkeypatch.setattr(bbl, "read_room_temps_f", lambda _h, rooms, _u, _n: dict(coordinator.room_temps))
    return coordinator


def _step(live: bbl.BlowerBalanceLive, co: _Co, trigger: str = "tick") -> None:
    async def _run() -> None:
        await live.async_step(trigger)
        await co.drain()

    asyncio.run(_run())


def _quiet_hour(live, co, clock, minutes: int = 60) -> None:
    for _ in range(minutes // 5):
        _step(live, co)
        clock.advance(5)


# --------------------------------------------------------------------------- applies, facts


def test_applies_needs_learning_rooms_and_a_forced_air_thermostat(co):
    live = bbl.BlowerBalanceLive(co)
    assert live.applies()
    assert live._thermostats() == [TSTAT, "climate.second"]
    co.automation_engine.thermostat = "climate.blower"
    assert live._thermostats() == [TSTAT, "climate.second", "climate.blower"]
    co.automation_engine.thermostat = None
    assert not live.applies() and live.view() is None
    co.automation_engine.thermostat = "boom"
    assert live.blower_thermostat() is None
    co.automation_engine.thermostat = TSTAT
    co.config["blower_balance_learning"] = False
    assert not live.applies()
    assert live.view() == {"learning": False} and live.attribute() == {"learning": False}
    co.config["blower_balance_learning"] = True
    co.config["rooms"] = []
    assert not live.applies() and live.attribute() is None
    co.config = "junk"  # an unreadable config: no rooms
    assert not live.applies()
    del co.automation_engine
    assert live.blower_thermostat() is None


def test_facts_that_cannot_be_read_count_as_quiet(co, clock):
    live = bbl.BlowerBalanceLive(co)
    co.windows = "boom"
    co.fire = "boom"
    co.main = "boom"
    assert live._windows_open() is False
    assert live._fire() is False
    assert live._main_f() is None
    assert live.spread_f(bl.OCC_AWAY) is None
    co.main = None
    assert live._main_f() is None
    co.hass.states.data.pop(TSTAT)
    assert live._blower_on(TSTAT) is False
    assert live._hvac_running() == (False, None)
    co.hass.states.set(TSTAT, "unavailable")
    assert live._blower_on(TSTAT) is False


def test_spread_reads_rooms_against_the_main_sensor(co):
    live = bbl.BlowerBalanceLive(co)
    assert live.spread_f(bl.OCC_AWAY) == pytest.approx(2.5)
    # an in-use entity that reads off leaves the room out at home, never while away
    co.config["rooms"][0]["in_use_entity"] = "binary_sensor.den"
    co.hass.states.set("binary_sensor.den", "off")
    assert live.spread_f(bl.OCC_HOME) == pytest.approx(3.0)
    assert live.spread_f(bl.OCC_AWAY) == pytest.approx(2.5)
    co.config["rooms"][1]["balance"] = False
    assert live.spread_f(bl.OCC_AWAY) == pytest.approx(2.0)


def test_occupancy_and_running_hvac(co):
    live = bbl.BlowerBalanceLive(co)
    assert live._occupancy() == bl.OCC_AWAY
    co._occupancy_mode = "vacation"
    assert live._occupancy() == bl.OCC_VACATION
    co._occupancy_mode = "home"
    assert live._occupancy() == bl.OCC_HOME
    co.hass.states.set("climate.second", "cool", hvac_action="cooling")
    assert live._hvac_running() == (True, "cool")
    co.hass.states.set("climate.second", "heat", hvac_action="preheating")
    assert live._hvac_running() == (True, "heat")


def test_blocked_reasons_in_order(co):
    live = bbl.BlowerBalanceLive(co)
    ae = co.automation_engine
    assert live._blocked() is None
    ae.restriction = "quiet hours"
    assert live._blocked() == "HVAC fan restriction (quiet hours)"
    assert live._blocked_for_running() == "HVAC fan restriction (quiet hours)"
    ae.outdoor = True
    assert live._blocked() == "outdoor air not suitable"
    assert live._blocked_for_running() == "outdoor air not suitable"
    ae.humid = True
    assert live._blocked() == "humid-air guard"
    assert live._blocked_for_running() == "humid-air guard"
    ae.hold = True
    assert live._blocked() == "the occupant's fan-off hold"
    ae.fan_owner.override_active = True
    assert live._blocked() == "the occupant's fan override"
    ae.humid = ae.outdoor = False
    ae.restriction = None
    assert live._blocked_for_running() == "the occupant's fan override"
    ae.fan_owner.active = True
    assert live._blocked() == "Climate Advisor's fan is running"
    co._startup_coalesce_active = True
    assert live._blocked() == "starting up"


# --------------------------------------------------------------------------- subscribing, restoring


def test_subscribe_follows_the_thermostats_only_when_needed(co, clock):
    live = bbl.BlowerBalanceLive(co)
    live.subscribe()
    assert co._unsub_listeners[0] == ("listener", (TSTAT, "climate.second"))
    assert co._unsub_listeners[1] == live.cancel_timers
    other = _Co(blower_balance_learning=False)
    idle = bbl.BlowerBalanceLive(other)
    idle.subscribe()
    assert other._unsub_listeners == []
    assert not idle.wanted()
    # a blower-off still owed keeps the listener and the tick even with learning off
    idle.restore({"version": 1, "off_pending": TSTAT})
    assert idle.wanted()
    idle.subscribe()
    assert len(other._unsub_listeners) == 2
    nothing = _Co(blower_balance_learning=False, climate_entity="")
    nothing.automation_engine.source_router = None
    nothing.automation_engine.thermostat = None
    gone = bbl.BlowerBalanceLive(nothing)
    gone.restore({"version": 1, "off_pending": TSTAT})
    gone.subscribe()
    assert nothing._unsub_listeners == []


def test_state_round_trip(co):
    live = bbl.BlowerBalanceLive(co)
    live.store.add(bl.context_key("heating", False, "longer"), bl.RunResult(T0, 0.8, bl.SOURCE_TRIAL, bl.OCC_AWAY))
    again = bbl.BlowerBalanceLive(co)
    again.restore(live.to_state())
    assert again.to_state() == live.to_state()


# --------------------------------------------------------------------------- the away test, end to end


def test_away_test_runs_fifteen_minutes_and_is_measured(co, clock, caplog):
    caplog.set_level("INFO", logger=bbl.__name__)
    live = bbl.BlowerBalanceLive(co)
    co.occupancy.away_since = T0  # the home just emptied
    _step(live, co)
    assert live.trial is None  # just left
    clock.advance(5)
    _step(live, co)
    assert live.trial is None
    clock.advance(6)  # 11 minutes after leaving: a test starts
    _step(live, co)
    assert live.trial is not None
    assert co.automation_engine.commands == [(TSTAT, True)]
    assert co.automation_engine.flags == [True]
    assert live.store.trials_today == 1 and live.store.off_pending == TSTAT
    assert co.events[0][0] == "blower_trial_started"
    assert live.status() == {"until": (clock.now[0] + timedelta(minutes=15)).isoformat()}
    assert live._run_source(None) == bl.SOURCE_TRIAL
    view = live.view()
    assert view["trial"]["context"] == "heating|closed|longer" and view["trials_today"] == 1
    assert live.attribute()["testing"] is True
    _step(live, co, "thermostat")  # the thermostat reports the blower on: the run starts
    # the rooms even out while the blower runs
    for _ in range(3):
        clock.advance(5)
        co.room_temps = {"r1": 69.0, "r2": 71.5}
        _step(live, co, "thermostat")
    assert live.trial is not None
    # the timer fires
    delay, end = clock.timers[-1]
    assert delay == bl.TRIAL_LENGTH_S
    end(None)
    asyncio.run(co.drain())
    assert live.trial is None
    assert co.automation_engine.commands[-1] == (TSTAT, False)
    assert co.automation_engine.flags == [True, False]
    assert len(co.automation_engine.runs) == 1
    assert live.store.off_pending == TSTAT  # until the off has settled
    assert co.events[-1] == ("blower_trial_ended", {"context": "heating|closed|longer", "why": "finished"})
    results = live.store.results["heating|closed|longer"]
    assert len(results) == 1 and results[0].source == bl.SOURCE_TRIAL and results[0].improvement_f > 0.5
    assert "Blower run measured" in caplog.text and "Blower test ended: finished" in caplog.text
    assert live.status() is None
    # a second test waits an hour
    clock.advance(30)
    co.room_temps = {"r1": 67.0, "r2": 73.0}
    _step(live, co)
    assert live.trial is None
    assert co.saves >= 2


def test_after_run_fan_is_measured_as_after_run(co, clock):
    live = bbl.BlowerBalanceLive(co)
    co.automation_engine.dry_run = True  # observe only: never a test, still learns
    _quiet_hour(live, co, clock)
    co.hass.states.set(TSTAT, "heat", fan_mode="auto", fan_modes=["auto", "on"], hvac_action="heating")
    _step(live, co, "thermostat")
    assert live.store.last_hvac_mode == "heat"
    clock.advance(10)
    co.hass.states.set(TSTAT, "heat", fan_mode="auto", fan_modes=["auto", "on"], hvac_action="fan")
    _step(live, co, "thermostat")
    assert live.store.last_hvac_end == clock.now[0]
    assert live._context(clock.now[0], False) == "heating|closed|after_run"
    assert live._run_source("heating|closed|after_run") == bl.SOURCE_AFTER_RUN
    co.automation_engine.fan_owner.min_runtime_active = True
    assert live._run_source("heating|closed|after_run") == bl.SOURCE_MIN_RUNTIME
    co.automation_engine.fan_owner.min_runtime_active = False
    assert live._run_source(None) == bl.SOURCE_OTHER
    assert live.trial is None and co.automation_engine.commands == []


def test_no_season_no_context(co):
    live = bbl.BlowerBalanceLive(co)
    co.hass.states.set(TSTAT, "off", fan_mode="auto", fan_modes=["auto", "on"], hvac_action="idle")
    assert live._context(T0, False) is None
    view = live.view()
    assert view["context"] is None and view["verdict_now"] is None
    assert live._context(T0, True) is None
    live.store.last_hvac_mode = "cool"
    assert live._context(T0, True) == "cooling|closed|under_30"


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ("heat", "heating or cooling started"),
        ("fire", "a fire was lit"),
        ("home", "someone came home"),
        ("observe", "observe only"),
        ("humid", "humid-air guard"),
        ("thermostat", "the forced-air thermostat changed"),
    ],
)
def test_a_test_ends_early(co, clock, change, why):
    live = bbl.BlowerBalanceLive(co)
    _step(live, co)
    assert live.trial is not None
    clock.advance(1)
    if change == "heat":
        co.hass.states.data[TSTAT].attributes["hvac_action"] = "heating"
    elif change == "fire":
        co.fire = True
    elif change == "home":
        co._occupancy_mode = "home"
    elif change == "observe":
        co.automation_engine.dry_run = True
    elif change == "humid":
        co.automation_engine.humid = True
    elif change == "thermostat":
        co.hass.states.set("climate.blower", "heat", fan_mode="auto", fan_modes=["auto", "on"], hvac_action="idle")
        co.automation_engine.thermostat = "climate.blower"
    _step(live, co, "thermostat")
    assert live.trial is None
    assert co.events[-1] == ("blower_trial_ended", {"context": "heating|closed|longer", "why": why})
    assert co.automation_engine.commands[-1] == (TSTAT, False)
    assert clock.cancelled


def test_a_test_at_home_keeps_running_when_home_tests_are_on(co, clock):
    co.config["blower_trials_when_home"] = True
    co.room_temps = {"r1": 67.0, "r2": 74.0}
    live = bbl.BlowerBalanceLive(co)
    co._occupancy_mode = "home"
    _step(live, co)
    assert live.trial is not None and live.trial.home
    assert live.store.home_trials_today == 1
    clock.advance(5)
    _step(live, co)
    assert live.trial is not None


def test_the_person_changing_the_blower_releases_the_test(co, clock, caplog):
    caplog.set_level("INFO", logger=bbl.__name__)
    live = bbl.BlowerBalanceLive(co)
    _step(live, co)
    co.hass.states.data[TSTAT].attributes["fan_mode"] = "auto"
    _step(live, co, "thermostat")  # may still be the reading from before the test: still the test's
    assert live.trial is not None
    clock.advance(5)
    _step(live, co, "thermostat")
    assert live.trial is None
    assert co.automation_engine.commands == [(TSTAT, True)]  # never stopped by Climate Advisor
    assert live.store.off_pending is None
    assert co.events[-1] == ("blower_trial_ended", {"context": "heating|closed|longer", "why": "released"})
    assert "Blower test released" in caplog.text


def test_learning_switched_off_mid_test_ends_it(co, clock):
    live = bbl.BlowerBalanceLive(co)
    _step(live, co)
    co.config["blower_balance_learning"] = False
    clock.advance(1)
    _step(live, co)
    assert live.trial is None and co.automation_engine.commands[-1] == (TSTAT, False)


def test_a_refused_start_is_not_a_test(co, clock):
    co.automation_engine.accept = False
    live = bbl.BlowerBalanceLive(co)
    _step(live, co)
    assert live.trial is None and live.store.trials_today == 0


def test_a_refused_off_is_owed_and_retried(co, clock, caplog):
    caplog.set_level("INFO", logger=bbl.__name__)
    live = bbl.BlowerBalanceLive(co)
    _step(live, co)
    co.automation_engine.accept = False
    clock.advance(1)
    co.fire = True
    _step(live, co)
    assert live.trial is None and live.store.off_pending == TSTAT
    assert "could not be sent yet" in caplog.text
    _step(live, co)  # still refused
    assert live.store.off_pending == TSTAT
    co.automation_engine.accept = True
    _step(live, co)
    assert "owed blower-off is sent" in caplog.text
    clock.advance(5)
    _step(live, co)
    assert live.store.off_pending is None


def test_owed_off_after_a_restart(co, clock, caplog):
    caplog.set_level("INFO", logger=bbl.__name__)
    live = bbl.BlowerBalanceLive(co)
    live.restore({"version": 1, "off_pending": TSTAT})
    assert "still owed" in caplog.text
    co.hass.states.set(TSTAT, "unavailable")
    _step(live, co)
    assert live.store.off_pending == TSTAT  # not loaded yet
    co.hass.states.set(TSTAT, "heat", fan_mode="auto", fan_modes=["auto", "on"], hvac_action="idle")
    co.config["blower_balance_learning"] = False
    _step(live, co)
    assert live.store.off_pending is None  # the blower is not on: nothing to send
    assert co.automation_engine.commands == []
    assert "blower-off has settled" in caplog.text


def test_a_failing_step_is_logged_never_raised(co, clock, caplog, monkeypatch):
    live = bbl.BlowerBalanceLive(co)

    async def _boom(_trigger):
        raise RuntimeError("boom")

    monkeypatch.setattr(live, "_step", _boom)
    _step(live, co)
    assert "Blower balancing step failed" in caplog.text


def test_a_change_during_a_step_steps_again(co, clock):
    live = bbl.BlowerBalanceLive(co)
    seen: list[str] = []

    async def _slow(trigger):
        seen.append(trigger)
        if trigger == "tick":
            await live.async_step("thermostat")  # arrives while the first step awaits

    live._step = _slow
    asyncio.run(live.async_step("tick"))
    assert seen == ["tick", "thermostat"]


def test_the_listener_steps(co, clock):
    live = bbl.BlowerBalanceLive(co)
    asyncio.run(live._async_changed(None))
    asyncio.run(co.drain())
    assert live.trial is not None


def test_a_failing_end_is_logged(co, clock, caplog, monkeypatch):
    live = bbl.BlowerBalanceLive(co)

    async def _boom(_now, _why):
        raise RuntimeError("boom")

    monkeypatch.setattr(live, "_end_run", _boom)
    asyncio.run(live._async_end("finished"))
    assert "Blower run end failed" in caplog.text


def test_noop_paths(co, clock):
    live = bbl.BlowerBalanceLive(co)
    assert asyncio.run(live._check_run(T0, TSTAT, False, bl.OCC_AWAY)) is False
    assert asyncio.run(live._end_run(T0, "x")) is False
    live._finish(T0, owed=False)
    assert asyncio.run(live._settle_off(T0)) is False
    live.cancel_timers()
    assert co.automation_engine.flags == []


def test_the_thermostat_disappearing_mid_test(co, clock):
    live = bbl.BlowerBalanceLive(co)
    _step(live, co)
    clock.advance(1)
    co.hass.states.data.pop(TSTAT)
    co.automation_engine.thermostat = None
    _step(live, co)
    assert live.trial is None
    assert live.store.off_pending == TSTAT  # settled once the thermostat is back


def test_sleep_hours_with_a_broken_schedule_count_as_awake(co, clock, monkeypatch):
    co.config["blower_trials_when_home"] = True
    co._occupancy_mode = "home"
    co.room_temps = {"r1": 67.0, "r2": 74.0}

    def _boom(_now, _config):
        raise ValueError("bad schedule")

    monkeypatch.setattr(bbl, "_in_sleep_window", _boom)
    live = bbl.BlowerBalanceLive(co)
    _step(live, co)
    assert live.trial is not None
    co.config["blower_trials_when_home"] = False
    assert live.settings().trials_when_home is False


def test_attribute_summarises_the_view(co, clock):
    live = bbl.BlowerBalanceLive(co)
    attribute = live.attribute()
    assert attribute["learning"] is True
    assert attribute["context"] == "heating|closed|longer"
    assert attribute["verdict_now"] == bl.VERDICT_UNKNOWN
    assert set(attribute["verdicts"]) == set(bl.ALL_CONTEXTS)
    assert attribute["testing"] is False


# ---------------------------------------------------------------- the "learn faster" hint (Blower Tests While Home)


def _teach(live, season, sinces=bl._TESTABLE_SINCES, occupancy=bl.OCC_AWAY):
    for since in sinces:
        for _ in range(bl.VERDICT_MIN_RUNS):
            live.store.add(
                bl.context_key(season, False, since),
                bl.RunResult(at=T0, improvement_f=1.0, source=bl.SOURCE_TRIAL, occupancy=occupancy),
            )


def test_a_home_that_is_rarely_empty_is_told_how_to_learn_faster(co, clock):
    live = bbl.BlowerBalanceLive(co)
    view = live.view()
    assert view["home_tests"] is False
    assert view["home_tests_hint"] == bl.TRIAL_MAX_HOME_PER_DAY

    co.config["blower_trials_when_home"] = True
    view = live.view()
    assert view["home_tests"] is True and view["home_tests_hint"] is None, "already on: nothing to hint"


def test_the_hint_ends_with_this_seasons_learning_not_with_the_other_season(co, clock):
    live = bbl.BlowerBalanceLive(co)
    season = live.view()["context"].split("|")[0]
    other = next(s for s in bl.SEASONS if s != season)
    _teach(live, other)
    assert live.view()["home_tests_hint"], "the other season's results do not finish this one"
    _teach(live, season, bl._TESTABLE_SINCES[:-1])
    assert live.view()["home_tests_hint"], "one situation is still open"
    _teach(live, season, bl._TESTABLE_SINCES[-1:])
    assert live.view()["home_tests_hint"] is None, "open windows and the after-run fan do not keep it up for good"


def test_no_hint_when_a_test_could_not_run_or_the_season_is_unknown(co, clock):
    live = bbl.BlowerBalanceLive(co)
    co.automation_engine.dry_run = True
    assert live.view()["home_tests_hint"] is None, "observe-only: no test ever runs"
    assert bl.tests_unfinished(live.store, None) is False


def test_a_result_learned_on_vacation_only_is_still_being_tested(co, clock):
    live = bbl.BlowerBalanceLive(co)
    _teach(live, bl.SEASON_HEATING, occupancy=bl.OCC_VACATION)
    assert bl.tests_unfinished(live.store, bl.SEASON_HEATING) is True


def test_the_hint_names_the_setting_as_settings_shows_it_in_every_language():
    root = Path(bl.__file__).parent / "frontend" / "i18n"
    for path in sorted((root / "dashboard").glob("*.json")):
        hint = json.loads(path.read_text(encoding="utf-8"))["dashboard.rooms.blower.home_tests_hint"]
        labels = json.loads((root / "settings" / path.name).read_text(encoding="utf-8"))
        assert labels["settings.blower_trials_when_home.label"] in hint, path.name
