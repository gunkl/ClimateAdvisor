"""Issue #1587 step 5: Climate Advisor runs the blower to even out the rooms; the "blower would help balance" signal.

Occupant story: a forced-air house with a cold den and a warm loft. Climate Advisor has learned that running the
furnace blower on its own evens out these rooms in this situation ("helps"). While someone is home and the rooms in
use drift at least 2 °F apart (Blower Balancing Start), with heating and cooling idle and the thermostat's own
after-run fan finished, it runs the blower on its own until the rooms are back within 1 °F, for 30 minutes at most,
then waits at least 30 minutes. Never in observe-only, while nobody is home, during a fire or against the Humid-Air
Guard, Outdoor Air Not Suitable or HVAC Fan Restriction; a blower the person changes is theirs. Each run is measured
like any other blower run (source ``balance``) and counts toward Fan Minimum Runtime.
``binary_sensor.<zone>_blower_would_help_balance`` says when running the blower would help, whether or not Climate
Advisor's own runs are switched on.
"""

# ruff: noqa: F811 - the shared ``co`` and ``clock`` fixtures are imported from the step 4 tests
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.climate_advisor import assistant_helper as ah
from custom_components.climate_advisor import binary_sensor as binary_sensor_platform
from custom_components.climate_advisor import blower_balance_live as bbl
from custom_components.climate_advisor import blower_learning as bl
from tests.test_blower_balance_live_1587 import TSTAT, _Co, _step, clock, co  # noqa: F401 - the shared stand-ins

T0 = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
CTX = "heating|closed|longer"


def _helps(live: bbl.BlowerBalanceLive, context: str = CTX, imp: float = 1.0, occ: str = bl.OCC_AWAY) -> None:
    for i in range(bl.VERDICT_MIN_RUNS):
        live.store.add(context, bl.RunResult(T0 - timedelta(days=1, hours=i), imp, bl.SOURCE_TRIAL, occ))


def _home_live(co: _Co) -> bbl.BlowerBalanceLive:
    co._occupancy_mode = "home"
    co.room_temps = {"r1": 67.0, "r2": 73.0}  # 3 F apart from the main sensor's 70 F on average
    live = bbl.BlowerBalanceLive(co)
    _helps(live)
    return live


# --------------------------------------------------------------------------- the pure rules


def _inputs(**over) -> bl.BalanceInputs:
    base = {
        "now": T0,
        "learning_on": True,
        "runs_on": True,
        "blower_usable": True,
        "automation_on": True,
        "occupancy": bl.OCC_HOME,
        "fire": False,
        "blocked": None,
        "hvac_running": False,
        "blower_on": False,
        "hvac_idle_s": None,
        "spread_f": 2.5,
        "start_spread_f": 2.0,
        "context": CTX,
        "context_verdict": bl.Verdict(bl.VERDICT_HELPS, 5, 1.0, False),
        "last_balance_end": None,
    }
    base.update(over)
    return bl.BalanceInputs(**base)


@pytest.mark.parametrize(
    ("over", "why"),
    [
        ({"learning_on": False}, "learning off"),
        ({"runs_on": False}, "balancing runs off"),
        ({"blower_usable": False}, "no forced-air thermostat with usable fan modes"),
        ({"automation_on": False}, "observe only"),
        ({"occupancy": bl.OCC_AWAY}, "nobody home"),
        ({"occupancy": bl.OCC_VACATION}, "nobody home"),
        ({"fire": True}, "fireplace burning"),
        ({"blocked": "humid-air guard"}, "humid-air guard"),
        ({"hvac_running": True}, "heating or cooling running"),
        ({"blower_on": True}, "blower already running"),
        ({"hvac_idle_s": 60.0}, "heating or cooling just stopped"),
        ({"last_balance_end": T0 - timedelta(minutes=29)}, "a balancing run ended within 30 minutes"),
        ({"context": None}, "season not known"),
        ({"context_verdict": None}, "the blower is not known to help here"),
        ({"context_verdict": bl.Verdict(bl.VERDICT_NO_HELP, 5, 0.1, False)}, "the blower is not known to help here"),
        ({"context_verdict": bl.Verdict(bl.VERDICT_UNKNOWN, 2, 1.0, False)}, "the blower is not known to help here"),
        ({"spread_f": None}, "rooms not read"),
        ({"spread_f": 1.9}, "rooms even enough"),
    ],
)
def test_balance_refusal_names_the_first_reason(over, why):
    assert bl.balance_refusal(_inputs(**over)) == why


def test_balance_starts_when_everything_allows_it():
    assert bl.balance_refusal(_inputs()) is None
    assert bl.balance_refusal(_inputs(hvac_idle_s=bl.TRIAL_HVAC_IDLE_S)) is None  # the after-run fan had its chance
    assert bl.balance_refusal(_inputs(last_balance_end=T0 - timedelta(minutes=30))) is None
    assert bl.balance_refusal(_inputs(spread_f=2.0)) is None  # the start spread itself starts a run
    # a vacation-only "helps" verdict is a verdict (vacation results stand in until home or away ones exist)
    assert bl.balance_refusal(_inputs(context_verdict=bl.Verdict(bl.VERDICT_HELPS, 5, 1.0, True))) is None


def test_stop_spread_is_one_degree_or_half_a_small_start_spread():
    assert bl.balance_stop_f(2.0) == 1.0
    assert bl.balance_stop_f(5.0) == 1.0
    assert bl.balance_stop_f(1.2) == pytest.approx(0.6)


def _help(**over) -> bl.WouldHelp:
    base = {
        "occupancy": bl.OCC_HOME,
        "context": CTX,
        "verdict": bl.Verdict(bl.VERDICT_HELPS, 5, 1.0, False),
        "spread_f": 2.5,
        "start_spread_f": 2.0,
        "blocked_by": None,
        "running": False,
        "was_on": False,
    }
    base.update(over)
    return bl.would_help(**base)


def test_would_help_needs_home_helps_no_block_and_the_start_spread():
    assert _help().on is True
    assert _help(occupancy=bl.OCC_AWAY).on is False
    assert _help(verdict=bl.Verdict(bl.VERDICT_NO_HELP, 5, 0.1, False)).on is False
    assert _help(verdict=None, context=None).verdict is None
    assert _help(blocked_by=bl.BLOCK_HUMID_AIR).on is False
    assert _help(spread_f=None).on is False
    assert _help(spread_f=float("nan")).on is False
    assert _help(spread_f=1.5).on is False
    # once on (or while Climate Advisor's run runs) it stays on until the stop spread
    assert _help(spread_f=1.5, was_on=True).on is True
    assert _help(spread_f=1.5, running=True).on is True
    assert _help(spread_f=0.9, was_on=True).on is False
    answer = _help(blocked_by=bl.BLOCK_FIREPLACE, running=True)
    assert (answer.verdict, answer.blocked_by, answer.running, answer.start_spread_f) == (
        bl.VERDICT_HELPS,
        bl.BLOCK_FIREPLACE,
        True,
        2.0,
    )


def test_a_balancing_result_is_stored_and_read_back():
    store = bl.BlowerBalanceStore()
    store.add(CTX, bl.RunResult(T0, 1.2, bl.SOURCE_BALANCE, bl.OCC_HOME))
    again = bl.BlowerBalanceStore.from_state(store.to_state())
    assert again.results[CTX][0].source == bl.SOURCE_BALANCE
    assert again.to_state()["results"][CTX][0]["src"] == "balance"


# --------------------------------------------------------------------------- a balancing run, end to end


def test_a_balancing_run_starts_evens_the_rooms_and_stops(co, clock, caplog):
    caplog.set_level("INFO", logger=bbl.__name__)
    live = _home_live(co)
    co.automation_engine.dry_run = True  # a quiet half hour first (observe-only: nothing runs, the learning watches)
    for _ in range(6):
        _step(live, co)
        clock.advance(5)
    assert co.automation_engine.commands == []
    assert live.would_help() is not None and live.would_help().on is True  # the signal follows the rooms, not the runs
    co.automation_engine.dry_run = False
    _step(live, co)
    run = live.balancing
    assert run is not None and run.kind == bbl.KIND_BALANCE and live.trial is None
    assert co.automation_engine.commands == [(TSTAT, True)]
    assert co.automation_engine.flags == [True]
    assert live.store.off_pending == TSTAT
    assert live.store.trials_today == 0, "a balancing run is not a test"
    assert co.events[-1] == ("blower_balance_started", {"context": CTX, "spread_f": 3.0})
    assert clock.timers[-1][0] == bl.BALANCE_MAX_S
    assert live.balance_status() == {
        "since": clock.now[0].isoformat(),
        "until": (clock.now[0] + timedelta(minutes=30)).isoformat(),
    }
    assert live.status() is None  # the test line stays for tests
    view = live.view()
    assert view["balancing"]["context"] == CTX and view["trial"] is None and view["runs"] is True
    assert view["would_help"] is True
    assert live.attribute()["balancing"] is True and live.attribute()["testing"] is False
    assert live._run_source(CTX) == bl.SOURCE_BALANCE
    assert live.would_help().running is True
    assert "Blower balancing run started" in caplog.text
    _step(live, co, "thermostat")  # the blower reads on: the run opens
    clock.advance(5)
    co.room_temps = {"r1": 68.5, "r2": 71.5}  # 1.5 F: closer, not yet under 1 F
    _step(live, co)
    assert live.balancing is not None
    assert live.would_help().on is True, "the signal holds while the run brings the rooms together"
    clock.advance(5)
    co.room_temps = {"r1": 69.5, "r2": 70.5}  # 0.5 F: evened out
    _step(live, co)
    assert live.balancing is None
    assert co.automation_engine.commands == [(TSTAT, True), (TSTAT, False)]
    assert co.events[-1] == ("blower_balance_ended", {"context": CTX, "why": "the rooms evened out"})
    assert co.automation_engine.flags == [True, False]
    assert co.automation_engine.runs == [(run.started, clock.now[0])], "its minutes count toward Fan Minimum Runtime"
    assert live.store.off_pending == TSTAT, "owed until the off has settled"
    assert live.would_help().on is False
    assert "Blower balancing run ended: the rooms evened out" in caplog.text
    # the run is measured as a balancing run against the quiet half hour before it
    _step(live, co, "thermostat")
    results = [r for r in live.store.results[CTX] if r.source == bl.SOURCE_BALANCE]
    assert len(results) == 1 and results[0].occupancy == bl.OCC_HOME and results[0].improvement_f > 1.0
    # the rooms drift apart again: no new run within 30 minutes, then one
    co.room_temps = {"r1": 67.0, "r2": 73.0}
    for _ in range(5):
        clock.advance(5)
        _step(live, co)
    assert live.balancing is None
    clock.advance(6)
    _step(live, co)
    assert live.balancing is not None


def test_the_run_ends_after_thirty_minutes_at_most(co, clock):
    live = _home_live(co)
    _step(live, co)
    assert live.balancing is not None
    delay, end = clock.timers[-1]
    assert delay == bl.BALANCE_MAX_S
    end(None)
    asyncio.run(co.drain())
    assert live.balancing is None
    assert co.events[-1] == ("blower_balance_ended", {"context": CTX, "why": "finished"})
    assert co.automation_engine.commands[-1] == (TSTAT, False)


@pytest.mark.parametrize(
    ("change", "why"),
    [
        ("heat", "heating or cooling started"),
        ("fire", "a fire was lit"),
        ("away", "everyone left"),
        ("observe", "observe only"),
        ("runs_off", "balancing runs turned off"),
        ("outdoor", "outdoor air not suitable"),
        ("override", "the occupant's fan override"),
        ("learning_off", "learning no longer applies"),
    ],
)
def test_a_balancing_run_ends_early(co, clock, change, why):
    live = _home_live(co)
    _step(live, co)
    assert live.balancing is not None
    clock.advance(1)
    ae = co.automation_engine
    if change == "heat":
        co.hass.states.data[TSTAT].attributes["hvac_action"] = "heating"
    elif change == "fire":
        co.fire = True
    elif change == "away":
        co._occupancy_mode = "away"
    elif change == "observe":
        ae.dry_run = True
    elif change == "runs_off":
        co.config["blower_balance_runs"] = False
    elif change == "outdoor":
        ae.outdoor = True
    elif change == "override":
        ae.fan_owner.override_active = True
    elif change == "learning_off":
        co.config["blower_balance_learning"] = False
    _step(live, co, "thermostat")
    assert live.balancing is None
    assert co.events[-1] == ("blower_balance_ended", {"context": CTX, "why": why})
    assert ae.commands[-1] == (TSTAT, False)


def test_the_person_changing_the_blower_releases_the_run(co, clock, caplog):
    caplog.set_level("INFO", logger=bbl.__name__)
    live = _home_live(co)
    _step(live, co)
    clock.advance(5)
    co.hass.states.data[TSTAT].attributes["fan_mode"] = "auto"
    _step(live, co, "thermostat")
    assert live.balancing is None
    assert co.automation_engine.commands == [(TSTAT, True)], "never stopped by Climate Advisor"
    assert live.store.off_pending is None
    assert co.events[-1] == ("blower_balance_ended", {"context": CTX, "why": "released"})
    assert "Blower balancing run released" in caplog.text


def test_a_refused_off_is_owed_like_a_tests(co, clock):
    live = _home_live(co)
    _step(live, co)
    co.automation_engine.accept = False
    clock.advance(1)
    co.fire = True
    _step(live, co)
    assert live.balancing is None and live.store.off_pending == TSTAT
    co.automation_engine.accept = True
    _step(live, co)
    assert co.automation_engine.commands[-1] == (TSTAT, False) and live.store.off_pending == TSTAT
    clock.advance(5)
    _step(live, co)
    assert live.store.off_pending is None


@pytest.mark.parametrize(
    "setup",
    ["runs_off", "away", "no_help", "humid", "restriction", "hold", "after_run", "observe", "refused", "even"],
)
def test_no_balancing_run(co, clock, setup):
    live = _home_live(co)
    ae = co.automation_engine
    if setup == "runs_off":
        co.config["blower_balance_runs"] = False
    elif setup == "away":
        co._occupancy_mode = "away"
        co.occupancy.away_since = T0  # just left: no test either
    elif setup == "no_help":
        live.store.results.clear()
        _helps(live, imp=0.1)
    elif setup == "humid":
        ae.humid = True
    elif setup == "restriction":
        ae.restriction = "quiet hours"
    elif setup == "hold":
        ae.hold = True
    elif setup == "after_run":
        co.hass.states.set(TSTAT, "heat", fan_mode="auto", fan_modes=["auto", "on"], hvac_action="fan")
    elif setup == "observe":
        ae.dry_run = True
    elif setup == "refused":
        ae.accept = False
    elif setup == "even":
        co.room_temps = {"r1": 69.5, "r2": 71.0}
    _step(live, co)
    assert live.balancing is None
    assert [c for c in ae.commands if c[1]] == ([(TSTAT, True)] if setup == "refused" else [])
    helped = live.would_help()
    if setup == "runs_off":
        assert helped.on is True, "the signal is for the person's own automations when the runs are off"
    elif setup in ("humid", "restriction"):
        assert helped.on is False
        assert helped.blocked_by == (bl.BLOCK_HUMID_AIR if setup == "humid" else bl.BLOCK_FAN_RESTRICTION)
    elif setup in ("away", "no_help", "even"):
        assert helped.on is False


def test_heating_that_just_stopped_waits_for_the_after_run_fan(co, clock):
    live = _home_live(co)
    _helps(live, "heating|closed|after_run")
    _helps(live, "heating|closed|under_30")
    co.hass.states.set(TSTAT, "heat", fan_mode="auto", fan_modes=["auto", "on"], hvac_action="heating")
    _step(live, co)
    clock.advance(1)
    co.hass.states.set(TSTAT, "heat", fan_mode="auto", fan_modes=["auto", "on"], hvac_action="idle")
    _step(live, co)
    assert live.balancing is None  # heating stopped a minute ago: the thermostat's own after-run fan may still come
    clock.advance(2)
    _step(live, co)
    assert live.balancing is not None


def test_a_test_at_home_does_not_start_where_balancing_helps(co, clock):
    co.config["blower_trials_when_home"] = True
    co.config["blower_balance_runs"] = False
    live = _home_live(co)
    _step(live, co)
    assert live.run is None, "the verdict is known: no test, and the runs are off"


# --------------------------------------------------------------------------- the signal and its listeners


def test_would_help_is_none_where_it_cannot_be_worked_out(co, clock):
    live = _home_live(co)
    assert live.would_help() is not None
    co.hass.states.set(TSTAT, "heat", fan_mode="auto", fan_modes=["auto"], hvac_action="idle")
    assert live.would_help() is None  # no fan mode runs the blower on its own
    co.hass.states.set(TSTAT, "heat", fan_mode="auto", fan_modes=["auto", "on"], hvac_action="idle")
    co.config["blower_balance_learning"] = False
    assert live.would_help() is None
    co.config["blower_balance_learning"] = True
    co.automation_engine.thermostat = None
    assert live.would_help() is None
    co.automation_engine.thermostat = TSTAT
    co.fire = True
    assert live.would_help().blocked_by == bl.BLOCK_FIREPLACE


def test_would_help_off_while_the_season_is_unknown(co, clock):
    live = _home_live(co)
    co.hass.states.set(TSTAT, "off", fan_mode="auto", fan_modes=["auto", "on"], hvac_action="idle")
    helped = live.would_help()
    assert helped.on is False and helped.context is None and helped.verdict is None


def test_listeners_hear_every_step_and_the_change_is_logged(co, clock, caplog):
    caplog.set_level("INFO", logger=bbl.__name__)
    co.config["blower_balance_runs"] = False
    live = _home_live(co)
    heard: list[int] = []
    remove = live.add_help_listener(lambda: heard.append(1))
    _step(live, co)
    assert heard == [1] and live._help_on is True
    assert "Blower would help balance: on" in caplog.text
    co.config["blower_balance_learning"] = False
    _step(live, co)  # learning off: the signal is gone, the listeners still hear it
    assert heard == [1, 1] and live._help_on is False
    remove()
    remove()  # removing twice is harmless
    _step(live, co)
    assert heard == [1, 1]


def test_a_failing_signal_never_breaks_the_step(co, clock, monkeypatch):
    live = _home_live(co)

    def _boom():
        raise RuntimeError("boom")

    monkeypatch.setattr(live, "would_help", _boom)
    _step(live, co)
    assert live._help_on is False and live.balancing is not None


def test_view_with_runs_off_and_no_usable_fan_modes(co, clock):
    co.config["blower_balance_runs"] = False
    live = _home_live(co)
    view = live.view()
    assert view["runs"] is False and view["balancing"] is None and view["would_help"] is True
    co.hass.states.set(TSTAT, "heat", fan_mode="auto", fan_modes=["auto"], hvac_action="idle")
    assert live.view()["would_help"] is None


# --------------------------------------------------------------------------- the entity


def _entry(entry_id: str = "zone1") -> MagicMock:
    entry = MagicMock()
    entry.entry_id = entry_id
    entry.title = "Living Room"
    return entry


def _coordinator(answer: bl.WouldHelp | None, **config) -> MagicMock:
    coordinator = MagicMock()
    coordinator.config = {
        "climate_entity": "climate.main",
        "rooms": [{"id": "r1", "name": "Den", "sensor": "sensor.den"}],
        **config,
    }
    coordinator.blower_would_help.return_value = answer
    coordinator.last_update_success = True
    return coordinator


def _setup(coordinator: MagicMock, monkeypatch, removed: list[str]) -> list:
    entry = _entry()
    entry.runtime_data = coordinator
    registry = MagicMock()
    registry.async_get_entity_id.side_effect = lambda _platform, _domain, uid: (
        "binary_sensor.living_room_blower_would_help_balance" if uid.endswith("_blower_would_help_balance") else None
    )
    registry.async_remove.side_effect = removed.append
    monkeypatch.setattr(binary_sensor_platform.er, "async_get", lambda _hass: registry)
    added: list = []
    asyncio.run(binary_sensor_platform.async_setup_entry(MagicMock(), entry, added.extend))
    return [e for e in added if isinstance(e, binary_sensor_platform.ClimateAdvisorBlowerWouldHelpBinarySensor)]


ANSWER = bl.WouldHelp(
    on=True, context=CTX, verdict="helps", spread_f=2.7, start_spread_f=2.0, blocked_by=None, running=False
)


def test_the_entity_exists_only_with_rooms_and_a_forced_air_thermostat(monkeypatch):
    removed: list[str] = []
    (ent,) = _setup(_coordinator(ANSWER), monkeypatch, removed)
    assert removed == []
    assert ent._attr_unique_id == "zone1_blower_would_help_balance"  # owner-approved, never change
    assert ent._attr_translation_key == "blower_would_help_balance"
    assert getattr(ent, "_attr_device_class", None) is None
    assert _setup(_coordinator(ANSWER, heating_system="radiators"), monkeypatch, removed) == []
    assert removed == ["binary_sensor.living_room_blower_would_help_balance"], "a stale entity is removed"
    assert _setup(_coordinator(ANSWER, rooms=[]), monkeypatch, removed) == []
    # nothing registered: nothing to remove
    assert binary_sensor_platform.remove_stale_would_help_entity(MagicMock(), "zone1", keep=True) is False


def test_the_entity_state_attributes_and_availability(monkeypatch):
    coordinator = _coordinator(ANSWER)
    (ent,) = _setup(coordinator, monkeypatch, [])
    assert ent.available is True and ent.is_on is True
    assert ent.extra_state_attributes == {
        "context": CTX,
        "verdict": "helps",
        "spread": 2.7,
        "start_spread": 2.0,
        "blocked_by": None,
        "balancing": False,
    }
    coordinator.config["temp_unit"] = "celsius"
    assert ent.extra_state_attributes["spread"] == 1.5 and ent.extra_state_attributes["start_spread"] == 1.1
    coordinator.blower_would_help.return_value = None
    assert ent.available is False and ent.is_on is None and ent.extra_state_attributes == {}
    coordinator.blower_would_help.return_value = ANSWER
    coordinator.last_update_success = False
    assert ent.available is False


def test_the_entity_writes_only_a_change(monkeypatch):
    from custom_components.climate_advisor.entity import ClimateAdvisorEntity

    # the stubbed CoordinatorEntity has no ``_handle_coordinator_update``; real HA's writes the state
    monkeypatch.setattr(
        ClimateAdvisorEntity, "_handle_coordinator_update", lambda self: self.async_write_ha_state(), raising=False
    )
    coordinator = _coordinator(ANSWER)
    (ent,) = _setup(coordinator, monkeypatch, [])
    ent.hass = MagicMock()
    ent.async_write_ha_state = MagicMock()
    asyncio.run(ent.async_added_to_hass())
    listener = coordinator.async_add_blower_would_help_listener.call_args.args[0]
    assert listener == ent._write_if_changed
    listener()
    assert ent.async_write_ha_state.call_count == 0
    coordinator.blower_would_help.return_value = bl.WouldHelp(
        on=False, context=CTX, verdict="helps", spread_f=0.5, start_spread_f=2.0, blocked_by=None, running=False
    )
    listener()
    listener()
    assert ent.async_write_ha_state.call_count == 1
    ent._handle_coordinator_update()  # the zone update writes and remembers what it showed
    assert ent.async_write_ha_state.call_count == 2
    listener()
    assert ent.async_write_ha_state.call_count == 2


# --------------------------------------------------------------------------- the coordinator's readers


def test_coordinator_readers():
    from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator

    c = object.__new__(ClimateAdvisorCoordinator)
    live = MagicMock()
    live.__class__ = bbl.BlowerBalanceLive
    c._blower_balance = live
    live.balance_status.return_value = {"until": "x"}
    live.would_help.return_value = ANSWER
    live.add_help_listener.return_value = "remove"
    live.run = SimpleNamespace(kind=bbl.KIND_BALANCE)
    assert c.blower_balancing_status() == {"until": "x"}
    assert c.blower_would_help() is ANSWER
    assert c.async_add_blower_would_help_listener(print) == "remove"
    assert c.blower_balance_trial_running() is True, "Climate Advisor's own blower (Fan Status reads active)"
    live.run = None
    assert c.blower_balance_trial_running() is False
    live.would_help.side_effect = RuntimeError("half built")
    assert c.blower_would_help() is None


# --------------------------------------------------------------------------- the assistant's words


def test_assistant_summary_covers_every_state():
    from custom_components.climate_advisor import assistant_helper as ah

    assert ah.blower_balancing_summary({"learning": False}, None)["learning"] is False
    base = {"learning": True, "runs": True, "verdict_now": "helps", "trial": None, "balancing": None}
    running = ah.blower_balancing_summary({**base, "balancing": {"until": "x"}, "would_help": True}, "binary_sensor.x")
    assert running["running_to_balance"] is True and running["signal_entity"] == "binary_sensor.x"
    assert "running the furnace blower on its own to even out the rooms" in running["summary"]
    testing = ah.blower_balancing_summary({**base, "trial": {"until": "x"}}, None)
    assert testing["testing"] is True and "blower test" in testing["summary"] and "signal_entity" not in testing
    off_runs = ah.blower_balancing_summary({**base, "runs": False, "would_help": True}, None)
    assert off_runs["runs_enabled"] is False and "Blower Balancing Runs is off" in off_runs["summary"]
    assert "starts it" in ah.blower_balancing_summary({**base, "would_help": True}, None)["summary"]
    assert "not needed now" in ah.blower_balancing_summary({**base, "would_help": False}, None)["summary"]
    only = ah.blower_balancing_summary({**base, "runs": False, "would_help": False}, None)["summary"]
    assert only.startswith("Blower Balancing Runs is off: Climate Advisor only learns")
    problem = ah.blower_fan_modes_problem("climate.main")
    assert problem["kind"] == "setting" and problem["check"] == "blower_fan_modes"
    assert "climate.main" in problem["problem"] and problem["what_to_do"]


# ------------------------------------------------------- Issue #2177: what "Right now" says around a heating run


@pytest.mark.parametrize(
    ("action", "said", "season"), [("heating", "heating", "heating"), ("cooling", "cooling", "cooling")]
)
def test_right_now_follows_a_heating_or_cooling_run(co, clock, action, said, season):
    """The page said "after-run fan: not known yet" for the whole run, above a list that said the blower helps."""
    live = _home_live(co)
    _helps(live, f"{season}|closed|under_30")
    _helps(live, f"{season}|closed|after_run")  # the signal must stay off during the run even then
    mode = "cool" if action == "cooling" else "heat"

    def thermostat(hvac_action, fan_mode="auto"):
        co.hass.states.set(TSTAT, mode, fan_mode=fan_mode, fan_modes=["auto", "on"], hvac_action=hvac_action)
        _step(live, co)

    thermostat(action)
    for minutes in (0, 5, 20):
        clock.advance(minutes)
        _step(live, co)
        view = live.view()
        assert (view["hvac_running"], view["context"], view["verdict_now"]) == (said, None, None)
        assert live.attribute()["context"] is None
        assert live.would_help().on is False
        assert f"The {said} is running" in ah.blower_balancing_summary(view, None)["summary"]
    thermostat("idle")  # stopped, and the blower is off: no after-run fan
    view = live.view()
    assert (view["hvac_running"], view["context"], view["verdict_now"]) == (None, f"{season}|closed|under_30", "helps")
    assert live.balancing is None  # Climate Advisor still waits two minutes for the thermostat's own fan
    thermostat("fan")  # now the thermostat's blower does run on
    assert live.view()["context"] == f"{season}|closed|after_run"
