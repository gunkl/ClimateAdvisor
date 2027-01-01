"""Issue #1546 (part 1): a second thermostat per zone and the heat source selector.

Occupant story (#1350): a pellet boiler with radiators on a Netatmo thermostat and a Daikin split heat the same living
room. Climate Advisor runs one of them; the owner switches between them by hand when electricity is cheaper, and turns
learning off every time. Now the zone has a second thermostat and ``select.<zone>_heat_source`` (Main / Second /
Both), set by the owner's own automations: heating and cooling go to the selected source when it can do the job, else
to the other one; the source not in use is turned off once; a manual change on either thermostat is not fought; when
the source in use drops off the network the other takes over and the owner is told; and while the second source runs,
the main source's thermal models learn nothing from its heat.

Layers: the pure router (the routing matrix), the real ``AutomationEngine`` on FakeHass (what reaches each
thermostat), the real coordinator (listeners, grace, failover, learning mask, restart), the select platform, Settings
and the quality-scale catalog checks. Revert proofs are in the PR report.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

import pytest  # noqa: E402

from custom_components.climate_advisor import automation as automation_mod  # noqa: E402
from custom_components.climate_advisor import learning_exclusion as lx  # noqa: E402
from custom_components.climate_advisor import source_router as sr  # noqa: E402
from tools.sim_harness.build_coordinator import build_headless_coordinator  # noqa: E402
from tools.sim_harness.build_engine import build_headless_engine  # noqa: E402

NOW = datetime(2026, 12, 8, 10, 0, tzinfo=UTC)
MAIN = "climate.boiler"
SECOND = "climate.split"
BOILER_MODES = ["off", "heat", "auto"]  # a Netatmo-style radiator thermostat: heat only
SPLIT_MODES = ["off", "heat", "cool", "heat_cool", "dry", "fan_only"]
_PKG = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor"


def _view(entity: str, mode: str | None = "off", modes=SPLIT_MODES, available: bool = True) -> sr.SourceView:
    return sr.SourceView(entity, available, mode if available else None, frozenset(modes))


def _views(main_modes=BOILER_MODES, second_modes=SPLIT_MODES, *, main_ok=True, second_ok=True, main="off", sec="off"):
    return {
        MAIN: _view(MAIN, main, main_modes, main_ok),
        SECOND: _view(SECOND, sec, second_modes, second_ok),
    }


# ------------------------------------------------------------------------------------------------ the routing matrix


@pytest.mark.parametrize(
    ("selection", "mode", "main_modes", "second_modes", "active"),
    [
        # heat-only boiler (main) + heat/cool split (second)
        ("main", "heat", BOILER_MODES, SPLIT_MODES, (MAIN,)),
        ("main", "cool", BOILER_MODES, SPLIT_MODES, (SECOND,)),  # the boiler cannot cool: the other one does
        ("second", "heat", BOILER_MODES, SPLIT_MODES, (SECOND,)),
        ("second", "cool", BOILER_MODES, SPLIT_MODES, (SECOND,)),
        ("both", "heat", BOILER_MODES, SPLIT_MODES, (MAIN, SECOND)),
        ("both", "cool", BOILER_MODES, SPLIT_MODES, (SECOND,)),  # Both: only the sources that can do the job
        # the split as main, the boiler second
        ("main", "heat", SPLIT_MODES, BOILER_MODES, (MAIN,)),
        ("second", "heat", SPLIT_MODES, BOILER_MODES, (SECOND,)),
        ("second", "cool", SPLIT_MODES, BOILER_MODES, (MAIN,)),  # selected cannot cool: the other one does
        ("both", "heat", SPLIT_MODES, BOILER_MODES, (MAIN, SECOND)),
        ("both", "cool", SPLIT_MODES, BOILER_MODES, (MAIN,)),
        # two heat/cool sources
        ("second", "cool", SPLIT_MODES, SPLIT_MODES, (SECOND,)),
        ("both", "cool", SPLIT_MODES, SPLIT_MODES, (MAIN, SECOND)),
        # Off: nothing is in use
        ("main", "off", BOILER_MODES, SPLIT_MODES, ()),
        ("both", "off", BOILER_MODES, SPLIT_MODES, ()),
    ],
)
def test_routing_matrix(selection, mode, main_modes, second_modes, active):
    plan = sr.plan_for(selection, _views(main_modes, second_modes), MAIN, SECOND, mode)
    assert plan.active == active
    expected_lead = active[0] if active else (SECOND if selection == "second" else MAIN)
    assert plan.lead == expected_lead


def test_unavailable_source_is_never_chosen_and_the_other_takes_over():
    plan = sr.plan_for("main", _views(SPLIT_MODES, SPLIT_MODES, main_ok=False), MAIN, SECOND, "heat")
    assert plan.active == (SECOND,) and plan.lead == SECOND
    plan = sr.plan_for("both", _views(SPLIT_MODES, SPLIT_MODES, second_ok=False), MAIN, SECOND, "cool")
    assert plan.active == (MAIN,)


def test_no_capable_source_keeps_the_preferred_one_like_a_single_thermostat():
    plan = sr.plan_for("main", _views(BOILER_MODES, BOILER_MODES), MAIN, SECOND, "cool")
    assert plan.active == (MAIN,) and plan.lead == MAIN


def test_a_thermostat_reporting_no_modes_counts_as_able_to_do_everything():
    assert _view(MAIN, "off", modes=()).can_do("cool")
    assert not _view(MAIN, "off", modes=BOILER_MODES).can_do("cool")


def test_source_view_from_state_reads_unavailable_and_modes():
    v = sr.SourceView.from_state(MAIN, SimpleNamespace(state="unavailable", attributes={"hvac_modes": ["heat"]}))
    assert not v.available and v.mode is None
    v = sr.SourceView.from_state(MAIN, None)
    assert not v.available
    v = sr.SourceView.from_state(MAIN, SimpleNamespace(state="heat", attributes={"hvac_modes": ("off", "heat")}))
    assert v.available and v.mode == "heat" and v.hvac_modes == {"off", "heat"}


def test_normalize_and_second_source_of():
    assert sr.normalize_heat_source(None) == "main"
    assert sr.normalize_heat_source("bogus") == "main"
    assert sr.normalize_heat_source("both") == "both"
    assert sr.second_source_of({"x": SECOND}, MAIN, "x") == SECOND
    assert sr.second_source_of({"x": MAIN}, MAIN, "x") is None  # the main one itself is not a second source
    assert sr.second_source_of({}, MAIN, "x") is None
    assert sr.second_source_of({"x": 5}, MAIN, "x") is None


def test_off_targets_turn_a_source_off_once_per_job():
    router = sr.SourceRouter(MAIN, SECOND)
    views = _views(SPLIT_MODES, SPLIT_MODES, main="heat", sec="heat")
    router.initialize("main", views)
    plan = router.note_job("second", views, "heat")  # the selection moved to Second
    assert plan.lead == SECOND
    assert router.off_targets(plan, views, NOW) == [MAIN]
    assert router.off_targets(plan, views, NOW) == []  # once
    plan = router.note_job("second", views, "cool")  # a new job: may be turned off again
    assert router.off_targets(plan, views, NOW) == [MAIN]


def test_off_targets_skip_a_source_that_is_already_off_or_unavailable_or_in_grace():
    router = sr.SourceRouter(MAIN, SECOND)
    views = _views(SPLIT_MODES, SPLIT_MODES, main="off", sec="heat")
    plan = router.note_job("second", views, "heat")
    assert router.off_targets(plan, views, NOW) == []  # already off
    views = _views(SPLIT_MODES, SPLIT_MODES, main_ok=False, sec="heat")
    plan = router.note_job("second", views, "cool")
    assert router.off_targets(plan, views, NOW) == []  # unavailable
    router.start_grace(MAIN, NOW, 1800)
    views = _views(SPLIT_MODES, SPLIT_MODES, main="heat", sec="heat")
    plan = router.note_job("second", views, "heat")
    assert router.in_grace(MAIN, NOW + timedelta(minutes=29))
    assert router.off_targets(plan, views, NOW + timedelta(minutes=29)) == []  # manual change: left alone
    assert not router.in_grace(MAIN, NOW + timedelta(minutes=31))


def test_initialize_after_restart_turns_a_running_source_not_in_use_off_once():
    """A restart in the middle of a switch: the source not in use that still runs is turned off once."""
    router = sr.SourceRouter(MAIN, SECOND)
    views = _views(SPLIT_MODES, SPLIT_MODES, main="heat", sec="heat")
    plan = router.initialize("second", views)
    assert router.job == "heat" and plan.lead == SECOND
    plan = router.note_job("second", views, "heat")  # same job after the restart
    assert router.off_targets(plan, views, NOW) == [MAIN]
    assert router.off_targets(plan, views, NOW) == []  # once


def test_initialize_counts_a_source_not_in_use_that_is_off_as_handled_and_honours_a_running_grace():
    router = sr.SourceRouter(MAIN, SECOND)
    views = _views(SPLIT_MODES, SPLIT_MODES, main="off", sec="heat")
    plan = router.initialize("second", views)
    assert router.off_targets(plan, views, NOW) == []  # already off: nothing re-sent
    store = {MAIN: NOW + timedelta(minutes=10)}  # a grace kept across the reload
    router = sr.SourceRouter(MAIN, SECOND)
    router.adopt_grace_store(store)
    views = _views(SPLIT_MODES, SPLIT_MODES, main="heat", sec="heat")
    plan = router.initialize("second", views)
    assert router.off_targets(plan, views, NOW) == []
    assert router.off_targets(plan, views, NOW + timedelta(minutes=11)) == [MAIN]


def test_revisit_after_the_grace_turns_off_a_source_not_in_use_and_rejoins_a_both_source():
    router = sr.SourceRouter(MAIN, SECOND)
    views = _views(SPLIT_MODES, SPLIT_MODES, main="heat", sec="heat")
    router.initialize("second", views)
    router.off_targets(router.plan("second", views), views, NOW)  # handled once
    router.start_grace(MAIN, NOW, 600, mode="heat")
    assert router.hand_mode(MAIN) == "heat"
    plan = router.plan("second", views)
    assert router.revisit_targets(plan, views, NOW + timedelta(minutes=5)) == ([], [])  # still in grace
    assert router.revisit_targets(plan, views, NOW + timedelta(minutes=11)) == ([MAIN], [])
    assert router.hand_mode(MAIN) is None
    off_views = _views(SPLIT_MODES, SPLIT_MODES, main="off", sec="heat")
    assert router.revisit_targets(plan, off_views, NOW + timedelta(minutes=12)) == ([], [])  # already off
    both = sr.SourceRouter(MAIN, SECOND)
    views = _views(SPLIT_MODES, SPLIT_MODES, main="heat", sec="off")
    both.initialize("both", views)
    both.note_job("both", views, "heat")
    both.start_grace(SECOND, NOW, 60, mode="off")
    assert both.revisit_targets(both.plan("both", views), views, NOW + timedelta(minutes=2)) == ([], [SECOND])


def test_job_from_live_prefers_the_selected_source():
    views = _views(SPLIT_MODES, SPLIT_MODES, main="cool", sec="heat")
    assert sr.job_from_live("second", views, MAIN, SECOND) == "heat"
    assert sr.job_from_live("main", views, MAIN, SECOND) == "cool"
    assert sr.job_from_live("main", _views(), MAIN, SECOND) == "off"


def test_own_echo_and_recent_writes():
    router = sr.SourceRouter(MAIN, SECOND)
    router.note_sent(MAIN, "off", NOW)
    assert router.is_own_echo(MAIN, "off", NOW + timedelta(seconds=30))
    assert not router.is_own_echo(MAIN, "heat", NOW + timedelta(seconds=30))
    assert not router.is_own_echo(MAIN, "off", NOW + timedelta(seconds=200))
    assert router.wrote_recently(MAIN, NOW + timedelta(seconds=60))
    assert not router.wrote_recently(SECOND, NOW)
    assert router.last_sent_mode(MAIN) == "off" and router.last_sent_mode(SECOND) is None


def test_elapsed_times_are_real_seconds_across_a_dst_change_and_a_broken_clock_never_holds():
    from zoneinfo import ZoneInfo

    paris = ZoneInfo("Europe/Paris")
    before = datetime(2026, 10, 25, 2, 59, tzinfo=paris)  # summer time; the clocks go back at 03:00
    after = datetime(2026, 10, 25, 3, 0, tzinfo=paris)  # 1 minute later on the wall, 61 real minutes later
    router = sr.SourceRouter(MAIN, SECOND)
    router.note_sent(MAIN, "off", before)
    assert not router.is_own_echo(MAIN, "off", after)
    assert not router.wrote_recently(MAIN, after)
    router.start_grace(SECOND, before, 30 * 60)
    assert not router.in_grace(SECOND, after)  # a 30-minute grace: over, though the wall clock moved 1 minute
    # A naive clock (only stubs) is never read as recent or as an endless grace.
    naive = datetime(2026, 12, 8, 10, 0)
    assert not router.is_own_echo(MAIN, "off", naive)
    assert not router.wrote_recently(MAIN, naive)
    router.start_grace(SECOND, NOW, 60)
    assert not router.in_grace(SECOND, naive)
    assert not router.in_grace(SECOND, NOW)  # the broken read cleared it
    assert not router.initialized and sr.SourceView(MAIN, True, "heat", frozenset()).can_do("off")


@pytest.mark.parametrize(
    ("action", "credit", "running"),
    [
        ("heating", False, True),
        ("cooling", False, True),
        ("idle", True, False),
        ("off", True, False),
        (None, True, True),  # reports nothing: credited by the selector and the last command
        ("auto", True, True),
        ("auto", False, False),
    ],
)
def test_source_running_for_the_learning_mask(action, credit, running):
    assert sr.source_running(action, auto_credit=credit) is running


def test_learning_exclusion_reason_second_source():
    assert lx.resolve(None, NOW, learning_enabled=True, recal_active=False, second_source_running=True) == {
        "second_source"
    }
    assert not lx.blocks_fits(frozenset({"second_source"}))  # masks samples and rows; refits keep their clean data
    assert lx.resolve(None, NOW, learning_enabled=True, recal_active=False) == frozenset()


# --------------------------------------------------------------------------------------------- the real engine


_CFG = {"fan_mode": "disabled"}


def _engine(*, selection: str | None = None, main_modes=BOILER_MODES, second_modes=SPLIT_MODES, main="off", sec="off"):
    cfg = {**_CFG, "second_climate_entity": SECOND}
    if selection:
        cfg["heat_source"] = selection
    engine, hass, scheduler, events = build_headless_engine(
        config=cfg,
        climate_entity=MAIN,
        climate_state=main,
        climate_attributes={"current_temperature": 66.0, "hvac_modes": list(main_modes), "temperature": 68.0},
        start_time=NOW,
    )
    hass.states.async_set(
        SECOND, sec, {"current_temperature": 66.0, "hvac_modes": list(second_modes), "temperature": 70.0}
    )
    return engine, hass, scheduler, events


def _calls(hass, start: int = 0) -> list[tuple[str, str, str | None, float | None]]:
    return [
        (a["service"], a["data"]["entity_id"], a["data"].get("hvac_mode"), a["data"].get("temperature"))
        for a in hass.action_log[start:]
        if a["domain"] == "climate"
    ]


def _run(scheduler, coro):
    with scheduler.installed():
        return asyncio.run(coro)


def test_one_thermostat_zone_has_no_router_and_drives_the_main_thermostat():
    engine, hass, scheduler, _ = build_headless_engine(
        config=_CFG, climate_entity=MAIN, climate_state="off", start_time=NOW
    )
    assert engine.source_router is None
    assert engine.climate_entity == MAIN == engine.main_climate_entity
    _run(scheduler, engine._set_temperature(69.0, reason="t", mode="heat"))
    assert {c[1] for c in _calls(hass)} == {MAIN}


def test_main_selected_heat_goes_to_the_boiler_and_cool_to_the_split():
    engine, hass, scheduler, _ = _engine()
    _run(scheduler, engine._set_temperature(69.0, reason="t", mode="heat"))
    assert {c[1] for c in _calls(hass)} == {MAIN}
    n = len(hass.action_log)
    _run(scheduler, engine._set_temperature(75.0, reason="t", mode="cool"))
    calls = _calls(hass, n)
    assert calls[0] == ("set_hvac_mode", MAIN, "off", None)  # the source not in use goes off first
    assert ("set_temperature", SECOND, "cool", 75.0) in calls
    assert engine.climate_entity == SECOND
    assert hass.states.get(MAIN).state == "off" and hass.states.get(SECOND).state == "cool"


def test_zone_can_cool_when_only_the_second_source_can_cool():
    engine, _hass, scheduler, _ = _engine()
    heat, cool, _caps = engine._equipment_families()
    assert heat and cool
    zone = engine._zone_capability()
    assert zone.cool.available


def test_second_selected_heats_with_the_split_and_turns_the_boiler_off_once():
    engine, hass, scheduler, _ = _engine()
    _run(scheduler, engine._set_temperature(69.0, reason="t", mode="heat"))  # Main: the boiler heats
    assert hass.states.get(MAIN).state == "heat"
    engine.config["heat_source"] = "second"
    n0 = len(hass.action_log)
    _run(scheduler, engine._set_temperature(69.0, reason="t", mode="heat"))
    calls = _calls(hass, n0)
    assert calls.count(("set_hvac_mode", MAIN, "off", None)) == 1
    assert ("set_temperature", SECOND, "heat", 69.0) in calls
    hass.states.async_set(MAIN, "heat", {"hvac_modes": BOILER_MODES})  # the owner turns the boiler on by hand
    n = len(hass.action_log)
    _run(scheduler, engine._set_temperature(70.0, reason="t", mode="heat"))
    assert all(c[1] == SECOND for c in _calls(hass, n))  # not turned off again in the same job (no fighting)


def test_both_runs_every_capable_source_and_writes_the_setpoint_to_each():
    engine, hass, scheduler, _ = _engine(selection="both")
    _run(scheduler, engine._set_temperature(69.0, reason="t", mode="heat"))
    calls = _calls(hass)
    assert ("set_temperature", MAIN, "heat", 69.0) in calls
    assert ("set_hvac_mode", SECOND, "heat", None) in calls
    assert ("set_temperature", SECOND, "heat", 69.0) in calls
    assert hass.states.get(MAIN).state == "heat" and hass.states.get(SECOND).state == "heat"
    n = len(hass.action_log)
    _run(scheduler, engine._set_temperature(75.0, reason="t", mode="cool"))  # the boiler cannot cool: off
    calls = _calls(hass, n)
    assert ("set_hvac_mode", MAIN, "off", None) in calls
    assert ("set_temperature", SECOND, "cool", 75.0) in calls
    assert not [c for c in calls if c[1] == MAIN and c[2] not in ("off",)]


def test_off_turns_every_source_off():
    engine, hass, scheduler, _ = _engine(selection="both")
    _run(scheduler, engine._set_temperature(69.0, reason="t", mode="heat"))
    _run(scheduler, engine._set_hvac_mode("off", reason="t"))
    assert hass.states.get(MAIN).state == "off" and hass.states.get(SECOND).state == "off"


def test_fan_mode_reaches_another_source_in_use_only_when_it_offers_the_value():
    engine, hass, scheduler, _ = _engine(selection="both", main_modes=SPLIT_MODES)
    hass.states.async_set(MAIN, "heat", {"hvac_modes": SPLIT_MODES, "fan_modes": ["auto", "on"]})
    hass.states.async_set(SECOND, "heat", {"hvac_modes": SPLIT_MODES, "fan_modes": ["auto", "low"]})
    _run(scheduler, engine._set_hvac_mode("heat", reason="t"))
    n = len(hass.action_log)
    _run(
        scheduler,
        engine._call_service_with_context(
            "climate", "set_fan_mode", {"entity_id": MAIN, "fan_mode": "on"}, kind="climate"
        ),
    )
    assert [c[1] for c in _calls(hass, n)] == [MAIN]
    n = len(hass.action_log)
    _run(
        scheduler,
        engine._call_service_with_context(
            "climate", "set_fan_mode", {"entity_id": MAIN, "fan_mode": "auto"}, kind="climate"
        ),
    )
    assert [c[1] for c in _calls(hass, n)] == [MAIN, SECOND]


def test_a_command_for_another_entity_is_not_routed():
    engine, hass, scheduler, _ = _engine()
    _run(
        scheduler,
        engine._call_service_with_context(
            "climate", "set_hvac_mode", {"entity_id": "climate.other", "hvac_mode": "heat"}, kind="climate"
        ),
    )
    assert [c[1] for c in _calls(hass)] == ["climate.other"]


def test_switching_the_selection_turns_the_old_source_off_once_and_carries_the_job():
    engine, hass, scheduler, _ = _engine(main_modes=SPLIT_MODES)
    _run(scheduler, engine._set_temperature(69.0, reason="t", mode="heat"))
    assert engine.climate_entity == MAIN
    engine.config["heat_source"] = "second"
    n = len(hass.action_log)
    assert _run(scheduler, engine.reroute_heat_sources(why="test")) is True
    calls = _calls(hass, n)
    assert calls.count(("set_hvac_mode", MAIN, "off", None)) == 1
    assert ("set_temperature", SECOND, "heat", 69.0) in calls  # the job and its comfort target, the normal write
    assert engine.climate_entity == SECOND
    n = len(hass.action_log)
    assert _run(scheduler, engine.reroute_heat_sources(why="again")) is False  # nothing changed: nothing sent
    assert _calls(hass, n) == []


def test_reroute_sends_nothing_in_observe_only():
    engine, hass, scheduler, _ = _engine(main_modes=SPLIT_MODES)
    _run(scheduler, engine._set_temperature(69.0, reason="t", mode="heat"))
    engine.dry_run = True
    engine.config["heat_source"] = "second"
    n = len(hass.action_log)
    assert _run(scheduler, engine.reroute_heat_sources(why="test")) is True
    assert _calls(hass, n) == []


def test_unavailable_lead_hands_the_job_to_the_other_source():
    engine, hass, scheduler, _ = _engine(main_modes=SPLIT_MODES)
    _run(scheduler, engine._set_temperature(69.0, reason="t", mode="heat"))
    hass.states.async_set(MAIN, "unavailable", {})
    assert _run(scheduler, engine.reroute_heat_sources(why="main unavailable")) is True
    assert engine.climate_entity == SECOND
    assert hass.states.get(SECOND).state == "heat"
    hass.states.async_set(MAIN, "off", {"hvac_modes": SPLIT_MODES})  # back
    assert _run(scheduler, engine.reroute_heat_sources(why="main back")) is True
    assert engine.climate_entity == MAIN
    assert hass.states.get(SECOND).state == "off"


def test_restart_keeps_the_lead_and_re_sends_nothing():
    """A new engine (restart / reload) rebuilds its lead from the live thermostats and sends nothing at start."""
    engine, hass, scheduler, _ = _engine(selection="second", main="off", sec="heat")
    assert engine.climate_entity == SECOND  # first read initializes from live states
    assert engine.source_router.job == "heat"
    assert _calls(hass) == []
    _run(scheduler, engine._set_temperature(69.0, reason="t", mode="heat"))
    assert {c[1] for c in _calls(hass)} == {SECOND}


def test_two_zones_route_only_their_own_thermostats():
    e1, h1, s1, _ = _engine(selection="second")
    e2, h2, s2, _ = build_headless_engine(
        config={**_CFG, "second_climate_entity": "climate.zone2_split"},
        climate_entity="climate.zone2_main",
        climate_state="off",
        climate_attributes={"hvac_modes": SPLIT_MODES},
        start_time=NOW,
    )
    h2.states.async_set("climate.zone2_split", "off", {"hvac_modes": SPLIT_MODES})
    _run(s1, e1._set_temperature(69.0, reason="t", mode="heat"))
    _run(s2, e2._set_temperature(69.0, reason="t", mode="heat"))
    assert {c[1] for c in _calls(h1)} <= {MAIN, SECOND}
    assert {c[1] for c in _calls(h2)} == {"climate.zone2_main"}  # zone 2 selects Main (default)
    assert e1.climate_entity == SECOND and e2.climate_entity == "climate.zone2_main"


# ------------------------------------------------------------------------------------------- the real coordinator


def _coordinator(*, selection: str | None = None, main_modes=SPLIT_MODES, main="off", sec="off", sec_attrs=None):
    cfg = {**_CFG, "second_climate_entity": SECOND, "manual_grace_seconds": 1800}
    if selection:
        cfg["heat_source"] = selection
    coord, hass, scheduler, events = build_headless_coordinator(
        config=cfg,
        climate_entity=MAIN,
        climate_state=main,
        climate_attributes={"current_temperature": 66.0, "hvac_modes": list(main_modes), "temperature": 68.0},
        start_time=NOW,
        skip_startup_coalesce=True,
    )
    with scheduler.installed():
        hass.states.async_set(
            SECOND,
            sec,
            {"current_temperature": 66.0, "hvac_modes": SPLIT_MODES, "temperature": 70.0, **(sec_attrs or {})},
        )
        scheduler.advance_by(1)
    return coord, hass, scheduler, events


def test_coordinator_listens_to_both_thermostats_and_reads_the_lead():
    coord, hass, scheduler, _ = _coordinator(selection="second", sec="heat")
    assert hass._state_listeners.get(SECOND)  # the second thermostat is watched
    assert coord._control_climate_entity() == coord.automation_engine.climate_entity


def test_one_thermostat_coordinator_watches_only_the_main_thermostat():
    coord, hass, scheduler, _ = build_headless_coordinator(
        config=_CFG, climate_entity=MAIN, start_time=NOW, skip_startup_coalesce=True
    )
    assert coord.sources.router is None
    assert coord._control_climate_entity() == MAIN
    assert coord.source_learning.second_running() is False


def test_manual_change_on_the_source_not_in_use_gets_grace():
    coord, hass, scheduler, _ = _coordinator(selection="second", sec="heat")
    engine = coord.automation_engine
    router = engine.source_router
    assert engine.climate_entity == SECOND
    with scheduler.installed():
        hass.states.async_set(MAIN, "heat", {"hvac_modes": SPLIT_MODES, "temperature": 72.0})  # by hand
        scheduler.advance_by(1)
        assert router.in_grace(MAIN, scheduler.now())
        n = len(hass.action_log)
        asyncio.run(engine._set_temperature(75.0, reason="t", mode="cool"))  # a new job inside the grace
        scheduler.advance_by(1)
    assert ("set_hvac_mode", MAIN, "off", None) not in _calls(hass, n)  # no fighting


def test_own_off_echo_on_the_left_source_is_not_a_manual_change():
    coord, hass, scheduler, _ = _coordinator(main="heat")
    engine = coord.automation_engine
    with scheduler.installed():
        coord.sources.apply_heat_source("second")
        scheduler.advance_by(5)
    assert hass.states.get(MAIN).state == "off"
    assert not engine.source_router.in_grace(MAIN, scheduler.now())


def test_selector_change_applies_live_and_moves_the_job():
    coord, hass, scheduler, _ = _coordinator(main="heat")
    engine = coord.automation_engine
    with scheduler.installed():
        asyncio.run(engine._set_temperature(69.0, reason="t", mode="heat"))
        scheduler.advance_by(1)
        n = len(hass.action_log)
        assert coord.sources.apply_heat_source("second") is True
        assert coord.sources.apply_heat_source("second") is False  # unchanged: nothing more
        scheduler.advance_by(5)
    calls = _calls(hass, n)
    assert calls.count(("set_hvac_mode", MAIN, "off", None)) == 1
    assert ("set_hvac_mode", SECOND, "heat", None) in calls
    assert coord.sources.heat_source_setting() == "second" and coord.config["heat_source"] == "second"


def test_async_set_heat_source_writes_the_entry_then_applies():
    coord, hass, scheduler, _ = _coordinator()
    entry = SimpleNamespace(data={"climate_entity": MAIN, "second_climate_entity": SECOND})
    coord._entry_id = "zone1"
    hass.config_entries = MagicMock()
    hass.config_entries.async_get_entry.return_value = entry
    with scheduler.installed():
        asyncio.run(coord.sources.async_set_heat_source("both"))
        scheduler.advance_by(5)
    hass.config_entries.async_update_entry.assert_called_once()
    assert hass.config_entries.async_update_entry.call_args.kwargs["data"]["heat_source"] == "both"
    assert coord.sources.heat_source_setting() == "both"


def test_unavailable_lead_fails_over_after_confirmation_and_notifies_once():
    # Issue #1983: the confirmation is now the zone's backup takeover delay (default 2 minutes) and strict: the boiler
    # is held meanwhile (tests/test_backup_takeover_1983.py covers commands sent during the wait).
    coord, hass, scheduler, _ = _coordinator(main="heat")
    engine = coord.automation_engine
    with scheduler.installed():
        asyncio.run(engine._set_temperature(69.0, reason="t", mode="heat"))
        scheduler.advance_by(1)
        assert engine.climate_entity == MAIN
        n = len(hass.action_log)
        hass.states.async_set(MAIN, "unavailable", {})
        scheduler.advance_by(60)
        assert engine.climate_entity == MAIN  # a short blip is not a failure
        scheduler.advance_by(90)
        assert engine.climate_entity == SECOND
    assert hass.states.get(SECOND).state == "heat"
    notes = [
        a
        for a in hass.action_log[n:]
        if a["domain"] == "notify" and a["service"] != "send_email" and "until it is back" in a["data"]["message"]
    ]
    assert len(notes) == 1
    assert MAIN in notes[0]["data"]["message"] and SECOND in notes[0]["data"]["message"]


def test_short_unavailable_blip_does_not_fail_over():
    coord, hass, scheduler, _ = _coordinator(main="heat")
    engine = coord.automation_engine
    with scheduler.installed():
        asyncio.run(engine._set_temperature(69.0, reason="t", mode="heat"))
        scheduler.advance_by(1)
        hass.states.async_set(MAIN, "unavailable", {})
        scheduler.advance_by(30)
        hass.states.async_set(MAIN, "heat", {"hvac_modes": SPLIT_MODES, "temperature": 69.0})
        scheduler.advance_by(200)
    assert engine.climate_entity == MAIN
    assert hass.states.get(SECOND).state == "off"


def test_learning_is_masked_while_the_second_source_heats():
    coord, hass, scheduler, _ = _coordinator(sec="heat", sec_attrs={"hvac_action": "heating"})
    assert "second_source" in coord.learning_pause.exclusion()
    with scheduler.installed():
        hass.states.async_set(SECOND, "heat", {"hvac_modes": SPLIT_MODES, "hvac_action": "idle"})
    assert "second_source" not in coord.learning_pause.exclusion()


def test_auto_reporting_second_source_is_credited_by_the_mode_it_was_left_in_whatever_the_selection():
    # The thermostat shows a mode but no heating / idle report (Netatmo "auto", #1756)
    coord, hass, scheduler, _ = _coordinator(selection="second", sec="auto", sec_attrs={"hvac_action": "auto"})
    assert coord.source_learning.second_running() is True
    assert "second_source" in coord.learning_pause.exclusion()
    coord.config["heat_source"] = "main"  # what runs counts, not the selector (a failover, cooling, a hand change)
    assert coord.source_learning.second_running() is True
    router = coord.automation_engine.source_router
    router.note_sent(SECOND, "off", scheduler.now())  # CA last sent it Off: not credited
    assert coord.source_learning.second_running() is False
    router.start_grace(SECOND, scheduler.now(), 60, mode="heat")  # then the user set it to heat by hand
    assert coord.source_learning.second_running() is True


def test_a_second_source_reporting_nothing_under_main_is_credited_by_the_last_command():
    coord, hass, scheduler, _ = _coordinator(sec="heat")
    router = coord.automation_engine.source_router
    router.note_sent(SECOND, "heat", scheduler.now())
    assert coord.source_learning.second_running() is True  # no hvac_action at all: the last command was heat


def test_a_boiler_switched_on_by_hand_while_second_is_selected_teaches_the_boiler_not_the_split():
    # Issue #1546 part 2 (replaces part 1's mask): the boiler running on its own is the boiler's own heat. It teaches
    # the main source (no mask) and is recorded as the boiler's run, which masks it out of the split's learning.
    coord, hass, scheduler, _ = _coordinator(selection="second", sec="heat", sec_attrs={"hvac_action": "idle"})
    engine = coord.automation_engine
    assert engine.climate_entity == SECOND
    assert coord.source_learning.second_running() is False
    with scheduler.installed():
        hass.states.async_set(MAIN, "heat", {"hvac_modes": SPLIT_MODES, "hvac_action": "heating"})
        scheduler.advance_by(1)
    assert coord.source_learning.second_running() is False
    assert "second_source" not in coord.learning_pause.exclusion()
    assert coord.source_learning.store.runs.running("main") == "heat"
    assert coord.sources.chart_entity() == MAIN  # the chart row records the boiler's run and setpoint


def test_main_switched_on_by_hand_with_main_selected_and_the_job_off_learns_from_its_own_run():
    coord, hass, scheduler, _ = _coordinator(main="off", sec="off")
    router = coord.automation_engine.source_router
    with scheduler.installed():
        asyncio.run(coord.automation_engine._set_hvac_mode("off", reason="t"))  # Climate Advisor's job: Off
        hass.states.async_set(MAIN, "heat", {"hvac_modes": SPLIT_MODES, "hvac_action": "heating"})
        scheduler.advance_by(1)
    assert router.initialized and router.active == ()
    assert coord.source_learning.second_running() is False, "main's own run is masked out of its own learning"
    assert "second_source" not in coord.learning_pause.exclusion()


def test_second_source_off_or_unavailable_is_never_running():
    coord, hass, scheduler, _ = _coordinator(selection="both", sec="off", sec_attrs={"hvac_action": "heating"})
    assert coord.source_learning.second_running() is False
    with scheduler.installed():
        hass.states.async_set(SECOND, "unavailable", {})
    assert coord.source_learning.second_running() is False


def test_dispatch_routes_lead_events_to_the_thermostat_handler():
    coord, hass, scheduler, _ = _coordinator(selection="second", sec="heat")
    coord._async_thermostat_changed = AsyncMock()
    coord.sources._async_other_changed = AsyncMock()
    lead = coord.automation_engine.climate_entity
    other = MAIN if lead == SECOND else SECOND
    for entity in (lead, other):
        ev = SimpleNamespace(
            data={
                "entity_id": entity,
                "old_state": SimpleNamespace(state="heat"),
                "new_state": SimpleNamespace(state="heat"),
            }
        )
        asyncio.run(coord.sources._async_state_changed(ev))
    assert coord._async_thermostat_changed.await_count == 1
    assert coord.sources._async_other_changed.await_count == 1


# ---------------------------------------------------------------------------------------- select platform, Settings


def _entry(data: dict) -> SimpleNamespace:
    coordinator = MagicMock()
    coordinator.sources.heat_source_setting.return_value = "second"
    coordinator.sources.async_set_heat_source = AsyncMock()
    return SimpleNamespace(entry_id="zone1", title="Living Room", data=data, runtime_data=coordinator)


def test_select_created_only_with_a_second_thermostat_and_stale_one_removed(monkeypatch):
    from custom_components.climate_advisor import select as select_platform

    registry = MagicMock()
    registry.async_get_entity_id.side_effect = lambda _platform, _domain, unique_id: (
        "select.living_room_heat_source" if unique_id.endswith("_heat_source") else None
    )
    monkeypatch.setattr(select_platform.er, "async_get", lambda hass: registry)
    added: list = []
    asyncio.run(select_platform.async_setup_entry(MagicMock(), _entry({"climate_entity": MAIN}), added.extend))
    assert added == []
    registry.async_remove.assert_called_once_with("select.living_room_heat_source")
    registry.reset_mock()
    asyncio.run(
        select_platform.async_setup_entry(
            MagicMock(), _entry({"climate_entity": MAIN, "second_climate_entity": SECOND}), added.extend
        )
    )
    (ent,) = added
    registry.async_remove.assert_not_called()
    assert ent._attr_unique_id == "zone1_heat_source"
    assert ent._attr_translation_key == "heat_source"
    assert ent._attr_options == ["main", "second", "both"]
    from homeassistant.const import EntityCategory

    assert ent._attr_entity_category == EntityCategory.CONFIG
    assert ent.available is True
    assert ent.current_option == "second"
    assert select_platform.PARALLEL_UPDATES == 0


def test_select_option_saves_through_the_coordinator():
    from custom_components.climate_advisor import select as select_platform

    entry = _entry({"climate_entity": MAIN, "second_climate_entity": SECOND})
    ent = select_platform.ClimateAdvisorHeatSourceSelect(entry.runtime_data, entry)
    ent.async_write_ha_state = MagicMock()
    asyncio.run(ent.async_select_option("both"))
    entry.runtime_data.sources.async_set_heat_source.assert_awaited_once_with("both")
    ent.async_write_ha_state.assert_called_once()


def test_select_icons_and_translations_in_every_catalog():
    icons = json.loads((_PKG / "icons.json").read_text(encoding="utf-8"))
    spec = icons["entity"]["select"]["heat_source"]
    assert spec["default"].startswith("mdi:")
    assert set(spec["state"]) == {"main", "second", "both"}
    for path in [_PKG / "strings.json", *sorted((_PKG / "translations").glob("*.json"))]:
        data = json.loads(path.read_text(encoding="utf-8"))
        ent = data["entity"]["select"]["heat_source"]
        assert ent["name"] and set(ent["state"]) == {"main", "second", "both"}, path.name
        assert set(data["selector"]["heat_source"]["options"]) == {"main", "second", "both"}, path.name
        core = data["options"]["step"]["core"]
        for key in ("second_climate_entity", "second_heating_system", "heat_source"):
            assert core["data"][key] and core["data_description"][key], (path.name, key)
        assert data["options"]["error"]["second_source_same_as_main"], path.name


def test_select_platform_is_registered():
    from custom_components.climate_advisor import PLATFORMS

    assert "select" in PLATFORMS


def test_update_listener_applies_a_saved_heat_source():
    from custom_components.climate_advisor import _async_apply_schedule_times

    coordinator = MagicMock()
    entry = SimpleNamespace(data={"heat_source": "both"}, runtime_data=coordinator)
    asyncio.run(_async_apply_schedule_times(MagicMock(), entry))
    coordinator.sources.apply_heat_source.assert_called_once_with("both")


def test_heat_source_alone_is_a_live_setting():
    from custom_components.climate_advisor.config_flow import LIVE_SETTING_KEYS

    assert "heat_source" in LIVE_SETTING_KEYS and "wake_time" in LIVE_SETTING_KEYS
    assert "backup_takeover_delay_seconds" in LIVE_SETTING_KEYS  # Issue #1983: applied by apply_backup_takeover
    assert "second_climate_entity" not in LIVE_SETTING_KEYS  # adding / removing a thermostat reloads the zone


def test_a_thermostat_used_as_another_zones_second_source_is_owned():
    from custom_components.climate_advisor import zone_registry

    other = SimpleNamespace(
        entry_id="z2", unique_id=MAIN, data={"climate_entity": MAIN, "second_climate_entity": SECOND}
    )
    hass = MagicMock()
    hass.config_entries.async_entries.return_value = [other]
    assert zone_registry.thermostat_owned_by_other_zone(hass, SECOND, "z1") is True
    assert zone_registry.thermostat_owned_by_other_zone(hass, "climate.free", "z1") is False


# ------------------------------------------------------------------------------- review round 1 (Issue #1546)


def test_a_restart_in_the_middle_of_a_switch_leaves_only_the_selected_source_heating():
    """Selection Second saved, the boiler still heating when the new engine starts (reload or restart)."""
    engine, hass, scheduler, _ = _engine(selection="second", main_modes=SPLIT_MODES, main="heat")
    _run(scheduler, engine._set_temperature(69.0, reason="t", mode="heat"))
    assert hass.states.get(MAIN).state == "off"
    assert hass.states.get(SECOND).state == "heat"


def test_the_start_reroute_applies_the_selection_once():
    engine, hass, scheduler, _ = _engine(selection="second", main_modes=SPLIT_MODES, main="heat")
    assert _run(scheduler, engine.reroute_heat_sources(why="start")) is True
    calls = _calls(hass)
    assert calls.count(("set_hvac_mode", MAIN, "off", None)) == 1
    assert ("set_temperature", SECOND, "heat", 69.0) in [c for c in calls if c[1] == SECOND] or (
        "set_hvac_mode",
        SECOND,
        "heat",
        None,
    ) in calls
    assert hass.states.get(MAIN).state == "off" and hass.states.get(SECOND).state == "heat"
    n = len(hass.action_log)
    assert _run(scheduler, engine.reroute_heat_sources(why="start again")) is False
    assert _calls(hass, n) == []


def test_both_leaves_a_source_changed_by_hand_alone_during_its_grace():
    engine, hass, scheduler, _ = _engine(selection="both", main_modes=SPLIT_MODES)
    _run(scheduler, engine._set_temperature(69.0, reason="t", mode="heat"))
    router = engine.source_router
    hass.states.async_set(SECOND, "off", {"hvac_modes": SPLIT_MODES, "temperature": 69.0})  # the user, by hand
    router.start_grace(SECOND, NOW, 1800, mode="off")
    n = len(hass.action_log)
    with scheduler.installed():
        asyncio.run(engine._set_temperature(70.0, reason="t", mode="heat"))
    assert [c for c in _calls(hass, n) if c[1] == SECOND] == []  # neither the mode nor the setpoint
    assert hass.states.get(SECOND).state == "off"


def test_revisit_after_the_grace_takes_the_both_source_back():
    engine, hass, scheduler, _ = _engine(selection="both", main_modes=SPLIT_MODES)
    _run(scheduler, engine._set_temperature(69.0, reason="t", mode="heat"))
    router = engine.source_router
    hass.states.async_set(SECOND, "off", {"hvac_modes": SPLIT_MODES, "temperature": 69.0})
    router.start_grace(SECOND, NOW - timedelta(hours=1), 1800, mode="off")  # already over
    n = len(hass.action_log)
    _run(scheduler, engine.revisit_heat_sources(why="test"))
    calls = _calls(hass, n)
    assert ("set_hvac_mode", SECOND, "heat", None) in calls
    assert ("set_temperature", SECOND, "heat", 69.0) in calls  # the normal setpoint path (limits, own adjustments)
    assert hass.states.get(SECOND).state == "heat"


def test_revisit_turns_off_a_source_not_in_use_left_on_by_hand():
    engine, hass, scheduler, _ = _engine(selection="second", main_modes=SPLIT_MODES)
    _run(scheduler, engine._set_temperature(69.0, reason="t", mode="heat"))
    hass.states.async_set(MAIN, "heat", {"hvac_modes": SPLIT_MODES, "temperature": 72.0})
    engine.source_router.start_grace(MAIN, NOW - timedelta(hours=1), 1800, mode="heat")
    n = len(hass.action_log)
    _run(scheduler, engine.revisit_heat_sources(why="test"))
    assert _calls(hass, n) == [("set_hvac_mode", MAIN, "off", None)]
    engine.dry_run = True  # observe-only sends nothing
    hass.states.async_set(MAIN, "heat", {"hvac_modes": SPLIT_MODES})
    engine.source_router.start_grace(MAIN, NOW - timedelta(hours=1), 1, mode="heat")
    n = len(hass.action_log)
    _run(scheduler, engine.revisit_heat_sources(why="test"))
    assert _calls(hass, n) == []


def test_the_grace_end_timer_takes_the_source_back():
    coord, hass, scheduler, _ = _coordinator(selection="second", sec="heat")
    engine = coord.automation_engine
    with scheduler.installed():
        asyncio.run(engine._set_temperature(69.0, reason="t", mode="heat"))
        scheduler.advance_by(1)
        hass.states.async_set(MAIN, "heat", {"hvac_modes": SPLIT_MODES, "temperature": 72.0})  # by hand
        scheduler.advance_by(1)
        assert hass.states.get(MAIN).state == "heat"
        scheduler.advance_by(1700)
        assert hass.states.get(MAIN).state == "heat"  # inside the 1800 s grace: left alone
        scheduler.advance_by(200)
    assert hass.states.get(MAIN).state == "off"  # the grace is over: taken back


def test_a_split_cycling_in_both_never_ends_the_boilers_session():
    coord, hass, scheduler, _ = _coordinator(selection="both", main="heat", sec="heat")
    with scheduler.installed():
        hass.states.async_set(MAIN, "heat", {"hvac_modes": SPLIT_MODES, "hvac_action": "heating"})
        scheduler.advance_by(1)
        assert coord.day_record._session_mode == "heat" and coord.day_record._session_entity == MAIN
        hass.states.async_set(SECOND, "heat", {"hvac_modes": SPLIT_MODES, "hvac_action": "heating"})
        scheduler.advance_by(1)
        hass.states.async_set(SECOND, "heat", {"hvac_modes": SPLIT_MODES, "hvac_action": "idle"})
        scheduler.advance_by(1)
        assert coord.day_record._session_mode == "heat"  # the split's stop is not the boiler's
        hass.states.async_set(MAIN, "heat", {"hvac_modes": SPLIT_MODES, "hvac_action": "idle"})
        scheduler.advance_by(1)
    assert coord.day_record._session_mode is None and coord.day_record._session_entity is None


def test_the_zone_action_sees_the_split_cooling_while_a_heat_only_boiler_leads():
    coord, hass, scheduler, _ = _coordinator(main_modes=BOILER_MODES, main="heat")
    engine = coord.automation_engine
    assert engine.climate_entity == MAIN
    with scheduler.installed():
        hass.states.async_set(MAIN, "heat", {"hvac_modes": BOILER_MODES, "hvac_action": "idle"})
        hass.states.async_set(SECOND, "cool", {"hvac_modes": SPLIT_MODES, "hvac_action": "cooling"})
        scheduler.advance_by(1)
    assert engine.zone_hvac_action() == "cooling"
    assert engine._live_hvac_action() == "cooling"
    assert coord.sources.running_state() is hass.states.get(SECOND)
    assert engine._source_capabilities().supports_cool


def test_the_main_thermostats_room_temperature_drives_the_reactive_checks_while_second_leads():
    coord, hass, scheduler, _ = _coordinator(selection="second", sec="heat")
    assert coord.automation_engine.climate_entity == SECOND
    coord._async_run_temp_reactive_checks = AsyncMock()
    with scheduler.installed():
        hass.states.async_set(MAIN, "off", {"hvac_modes": SPLIT_MODES, "current_temperature": 64.0})
        scheduler.advance_by(1)
    coord._async_run_temp_reactive_checks.assert_awaited()


def test_cooling_moved_to_the_split_is_fitted_to_the_splits_limits():
    engine, hass, scheduler, _ = _engine()
    hass.states.async_set(
        MAIN, "heat", {"hvac_modes": BOILER_MODES, "temperature": 68.0, "min_temp": 41.0, "max_temp": 72.0}
    )
    hass.states.async_set(SECOND, "off", {"hvac_modes": SPLIT_MODES, "min_temp": 61.0, "max_temp": 86.0})
    _run(scheduler, engine._set_temperature(76.0, reason="t", mode="cool"))
    assert ("set_temperature", SECOND, "cool", 76.0) in _calls(hass)  # the boiler's 72 maximum does not clamp it


def test_the_carried_setpoint_is_the_comfort_target_without_the_remote_offset():
    engine, hass, scheduler, _ = _engine(main_modes=SPLIT_MODES)
    _run(scheduler, engine._set_temperature(69.0, reason="t", mode="heat"))
    # the main thermostat holds 71 (69 plus a remote-sensor offset of 2); the target was 69
    hass.states.async_set(MAIN, "heat", {"hvac_modes": SPLIT_MODES, "temperature": 71.0})
    engine.config["heat_source"] = "second"
    n = len(hass.action_log)
    assert _run(scheduler, engine.reroute_heat_sources(why="test")) is True
    assert ("set_temperature", SECOND, "heat", 69.0) in _calls(hass, n)


def test_the_takeover_notice_is_sent_once_per_outage():
    coord, hass, scheduler, _ = _coordinator(main="heat")
    coord.sources.async_reroute = AsyncMock(return_value=True)
    check = coord.sources._failover_check(MAIN)
    with scheduler.installed():
        hass.states.async_set(MAIN, "unavailable", {})
        scheduler.advance_by(1)
        n = len(hass.action_log)
        asyncio.run(check(None))
        asyncio.run(check(None))
        scheduler.advance_by(5)
    notes = [
        a
        for a in hass.action_log[n:]
        if a["domain"] == "notify" and a["service"] != "send_email" and "until it is back" in a["data"]["message"]
    ]
    assert len(notes) == 1


# ----------------------------------------------------------------------------------------- the settings forms

_CORE = {
    "zone_name": "House",
    "weather_entity": "weather.home",
    "climate_entity": MAIN,
    "temp_unit": "fahrenheit",
    "notify_service": "notify.notify",
}


def _options(entry_data: dict, others: list | None = None):
    from tests.test_config_flow import _make_options_flow

    flow, captured = _make_options_flow(entry_data)
    flow.config_entry.title = "House"
    flow.config_entry.unique_id = MAIN
    flow.config_entry.entry_id = "z1"
    flow.hass.config_entries.async_entries.return_value = others or []
    return flow, captured


def _core_keys(result) -> set[str]:
    return {str(k) for k in result["data_schema"].schema}


def test_core_refuses_the_main_thermostat_as_the_second_and_another_zones_thermostat():
    other = SimpleNamespace(entry_id="z2", unique_id="climate.upstairs", data={"climate_entity": "climate.upstairs"})
    flow, _ = _options(dict(_CORE), [other])
    result = asyncio.run(flow.async_step_core({**_CORE, "second_climate_entity": MAIN}))
    assert result["errors"] == {"second_climate_entity": "second_source_same_as_main"}
    result = asyncio.run(flow.async_step_core({**_CORE, "second_climate_entity": "climate.upstairs"}))
    assert result["errors"] == {"second_climate_entity": "thermostat_shared_zone"}


def test_core_shows_the_extra_heating_system_and_heat_source_only_with_a_second_thermostat():
    flow, _ = _options(dict(_CORE))
    keys = _core_keys(asyncio.run(flow.async_step_core(None)))
    assert "second_climate_entity" in keys
    assert "second_heating_system" not in keys and "heat_source" not in keys
    assert "backup_takeover_delay_seconds" not in keys  # Issue #1983: only with a second thermostat
    flow, _ = _options({**_CORE, "second_climate_entity": SECOND})
    keys = _core_keys(asyncio.run(flow.async_step_core(None)))
    assert {"second_heating_system", "heat_source", "backup_takeover_delay_seconds"} <= keys


def test_core_removing_then_adding_the_second_thermostat_in_one_session_keeps_its_settings():
    flow, captured = _options(
        {**_CORE, "second_climate_entity": SECOND, "second_heating_system": "radiators", "heat_source": "second"}
    )

    async def _drive():
        await flow.async_step_core(dict(_CORE))  # removed
        await flow.async_step_core({**_CORE, "second_climate_entity": SECOND})  # added back
        await flow.async_step_core(
            {**_CORE, "second_climate_entity": SECOND, "second_heating_system": "heat_pump", "heat_source": "both"}
        )

    asyncio.run(_drive())
    data = captured["data"]
    assert data["second_climate_entity"] == SECOND
    assert data["second_heating_system"] == "heat_pump" and data["heat_source"] == "both"


def test_core_without_a_second_thermostat_drops_its_heating_system_and_heat_source():
    flow, captured = _options(
        {**_CORE, "second_climate_entity": SECOND, "second_heating_system": "radiators", "heat_source": "second"}
    )
    asyncio.run(flow.async_step_core(dict(_CORE)))
    data = captured["data"]
    assert "second_climate_entity" not in data and "second_heating_system" not in data and "heat_source" not in data


def test_core_normalizes_a_stored_heat_source():
    flow, captured = _options({**_CORE, "second_climate_entity": SECOND})
    asyncio.run(flow.async_step_core({**_CORE, "second_climate_entity": SECOND, "heat_source": "bogus"}))
    assert captured["data"]["heat_source"] == "main"


def test_a_new_zone_on_another_zones_second_thermostat_is_refused():
    from tests.test_config_flow import _run_config_flow_user_step

    other = MagicMock()
    other.entry_id = "z2"
    other.unique_id = MAIN
    other.data = {"climate_entity": MAIN, "second_climate_entity": SECOND}
    user = {"weather_entity": "weather.home", "climate_entity": SECOND, "notify_service": "notify.notify"}
    result = _run_config_flow_user_step([other], user)
    assert result["type"] == "abort" and result["reason"] == "already_configured"


def test_a_one_thermostat_zone_with_no_stale_selector_removes_nothing(monkeypatch):
    from custom_components.climate_advisor import select as select_platform

    registry = MagicMock()
    registry.async_get_entity_id.return_value = None
    monkeypatch.setattr(select_platform.er, "async_get", lambda hass: registry)
    added: list = []
    asyncio.run(select_platform.async_setup_entry(MagicMock(), _entry({"climate_entity": MAIN}), added.extend))
    assert added == []
    registry.async_remove.assert_not_called()


def test_the_settings_page_hides_the_extra_heating_system_and_heat_source_without_an_extra_thermostat():
    # post-wave M4: Python decides (the payload's ``applies``, tests/test_dry_review_b.py renders it); no JS copy
    from custom_components.climate_advisor.indoor_temp import settings_row_applies

    one = {"climate_entity": MAIN}
    two = {**one, "second_climate_entity": SECOND}
    for key in ("second_heating_system", "heat_source"):
        assert not settings_row_applies(key, one) and settings_row_applies(key, two)
    js = (_PKG / "frontend" / "nd_settings.js").read_text(encoding="utf-8")
    assert "s.applies !== false" in js and "by.second_climate_entity" not in js


def test_the_update_cycle_shows_the_watchdog_and_activity_stamps_the_split_cooling():
    coord, hass, scheduler, _ = _coordinator(main_modes=BOILER_MODES, main="heat")
    watchdog = MagicMock(return_value=[])
    coord.watch.check_invariants = watchdog
    stamps: list = []
    real_note = coord.automation_engine.heat_or_cool.note_cycle_activity
    coord.automation_engine.heat_or_cool.note_cycle_activity = lambda action, now: (
        stamps.append(action),
        real_note(action, now),
    )
    with scheduler.installed():
        hass.states.async_set(MAIN, "heat", {"hvac_modes": BOILER_MODES, "hvac_action": "idle"})
        hass.states.async_set(SECOND, "cool", {"hvac_modes": SPLIT_MODES, "hvac_action": "cooling"})
        scheduler.advance_by(1)
        asyncio.run(coord._async_update_data())
        scheduler.advance_by(0)
    assert coord.automation_engine.climate_entity == MAIN
    assert watchdog.call_args.kwargs["hvac_action"] == "cooling"
    assert "cooling" in stamps


# ----------------------------------------------------------- remote-sensor steering follows the source router (#1838)
# The owner's rule: steering "should manage the active one, whichever it is", and with Both, both. Each source reads
# its own "Main sensor location" setting; a handover never carries one source's offset onto the other.

_ROOM = "sensor.room_avg"


def _steer_engine(
    *, selection: str | None = None, main_loc: str = "remote", second_loc: str = "remote", room=65.0, main_modes=None
):
    from tests.test_remote_offset_1194a import _classification
    from tools.sim_harness.fake_hass import FakeState

    cfg = {
        **_CFG,
        "second_climate_entity": SECOND,
        "indoor_temp_source": "sensor",
        "indoor_temp_entity": _ROOM,
        "main_sensor_location": main_loc,
        "second_main_sensor_location": second_loc,
        "comfort_heat": 68.0,
        "comfort_cool": 75.0,
        "sleep_time": "22:00",
        "wake_time": "06:30",
    }
    if selection:
        cfg["heat_source"] = selection
    engine, hass, scheduler, _events = build_headless_engine(
        config=cfg,
        climate_entity=MAIN,
        climate_state="heat",
        climate_attributes={"current_temperature": 68.0, "hvac_modes": main_modes or BOILER_MODES, "temperature": 68.0},
        start_time=NOW,
    )
    hass.states.async_set(SECOND, "off", {"current_temperature": 68.0, "hvac_modes": SPLIT_MODES, "temperature": 70.0})
    engine._current_classification = _classification("heat")
    stamp = scheduler.now()
    hass.states.set(
        _ROOM,
        FakeState(
            state=str(room),
            attributes={"unit_of_measurement": "°F"},
            last_changed=stamp,
            last_updated=stamp,
            last_reported=stamp,
        ),
    )
    return engine, hass, scheduler


def _sp(hass, entity: str, start: int = 0) -> list[float]:
    return [c[3] for c in _calls(hass, start) if c[0] == "set_temperature" and c[1] == entity]


def _write(engine, scheduler, target: float = 68.0, mode: str = "heat"):
    return _run(scheduler, engine._set_temperature(target, reason="band", mode=mode))


def _check(engine, scheduler):
    return _run(scheduler, engine.steering.remote_offset_check())


def test_steering_follows_main_selected():
    engine, hass, scheduler = _steer_engine()
    _write(engine, scheduler)
    _check(engine, scheduler)
    assert _sp(hass, MAIN) == [68.0, 70.0] and _sp(hass, SECOND) == []
    assert engine.steering.steering_thermostat() == MAIN and engine.steering.steering_thermostats() == (MAIN,)


def test_steering_follows_second_selected():
    engine, hass, scheduler = _steer_engine(selection="second")
    _write(engine, scheduler)
    _check(engine, scheduler)
    assert _sp(hass, SECOND) == [68.0, 70.0], "the step must go to the source in use"
    assert _sp(hass, MAIN) == [], "the boiler (off) must get no setpoint"
    assert engine.steering.steering_thermostat() == SECOND


def test_each_source_reads_its_own_main_sensor_location():
    engine, hass, scheduler = _steer_engine(selection="second", main_loc="remote", second_loc="thermostat")
    _write(engine, scheduler)
    _check(engine, scheduler)
    assert _sp(hass, SECOND) == [68.0], "the split's own sensor is the main sensor: no steering"
    engine, hass, scheduler = _steer_engine(main_loc="thermostat", second_loc="remote")
    _write(engine, scheduler)
    _check(engine, scheduler)
    assert _sp(hass, MAIN) == [68.0], "the boiler's own sensor is the main sensor: no steering"


def test_a_handover_starts_the_new_source_from_the_plain_target():
    engine, hass, scheduler = _steer_engine()
    _write(engine, scheduler)
    _check(engine, scheduler)
    assert _sp(hass, MAIN)[-1] == 70.0 and engine.steering._remote_offset_f == pytest.approx(2.0)
    engine.config["heat_source"] = "second"
    n = len(hass.action_log)
    _run(scheduler, engine.reroute_heat_sources(why="selector"))
    assert _sp(hass, SECOND, n) == [68.0], "the boiler's +2 must not be carried onto the split"
    assert engine.steering._remote_offset_f == 0.0 and engine.steering.steering_thermostat() == SECOND
    _check(engine, scheduler)
    assert _sp(hass, SECOND, n) == [68.0, 70.0], "the split is then steered from its own first step"
    assert _sp(hass, MAIN, n) == []


def test_both_steers_each_running_source_on_its_own_offset():
    engine, hass, scheduler = _steer_engine(selection="both")
    _write(engine, scheduler)
    assert _sp(hass, MAIN) == [68.0] and _sp(hass, SECOND) == [68.0]
    # The split is already heating: its step waits (equipment running); the boiler's does not.
    hass.states.async_set(SECOND, "heat", {"hvac_modes": SPLIT_MODES, "temperature": 68.0, "hvac_action": "heating"})
    _check(engine, scheduler)
    assert _sp(hass, MAIN) == [68.0, 70.0] and _sp(hass, SECOND) == [68.0]
    hass.states.async_set(SECOND, "heat", {"hvac_modes": SPLIT_MODES, "temperature": 68.0, "hvac_action": "idle"})
    _check(engine, scheduler)
    assert _sp(hass, SECOND) == [68.0, 70.0], "the split gets its own first step"
    assert _sp(hass, MAIN) == [68.0, 70.0], "the boiler's step clock is its own (startup wait)"
    # A band write carries each source's own offset.
    n = len(hass.action_log)
    _write(engine, scheduler)
    assert _sp(hass, MAIN, n) == [70.0] and _sp(hass, SECOND, n) == [70.0]
    assert engine.steering._steer_slots[SECOND]["_remote_offset_applied_f"] == pytest.approx(2.0)


def test_both_with_only_the_split_remote_steers_only_the_split():
    engine, hass, scheduler = _steer_engine(selection="both", main_loc="thermostat", second_loc="remote")
    _write(engine, scheduler)
    _check(engine, scheduler)
    assert _sp(hass, MAIN) == [68.0] and _sp(hass, SECOND) == [68.0, 70.0]
    n = len(hass.action_log)
    _write(engine, scheduler)
    assert _sp(hass, MAIN, n) == [68.0] and _sp(hass, SECOND, n) == [70.0], "each source's own adjustment"


def test_both_releases_every_sources_offset_when_automation_is_switched_off():
    engine, hass, scheduler = _steer_engine(selection="both")
    _write(engine, scheduler)
    _check(engine, scheduler)
    assert _sp(hass, MAIN)[-1] == 70.0 and _sp(hass, SECOND)[-1] == 70.0
    n = len(hass.action_log)
    _run(scheduler, engine.steering.release_command_adjustments())
    assert _sp(hass, MAIN, n) == [68.0] and _sp(hass, SECOND, n) == [68.0]


def test_both_a_source_in_its_grace_is_not_steered():
    engine, hass, scheduler = _steer_engine(selection="both")
    _write(engine, scheduler)
    engine.source_router.start_grace(SECOND, scheduler.now(), 1800)
    _check(engine, scheduler)
    assert _sp(hass, MAIN) == [68.0, 70.0] and _sp(hass, SECOND) == [68.0]


def test_a_mode_change_drops_every_sources_offset():
    engine, hass, scheduler = _steer_engine(selection="both", main_modes=SPLIT_MODES)  # both can heat and cool
    _write(engine, scheduler)
    _check(engine, scheduler)
    assert engine.steering._steer_slots[SECOND]["_remote_offset_f"] == pytest.approx(2.0)
    n = len(hass.action_log)
    _write(engine, scheduler, 75.0, "cool")
    assert engine.steering._remote_offset_f == 0.0
    assert _sp(hass, SECOND, n) == [75.0], "the split's heating offset must not ride a cool write"


def test_a_steering_write_to_a_source_not_in_use_is_refused():
    engine, hass, scheduler = _steer_engine()  # Main: the split is not in use for heating
    result = _run(scheduler, engine.steering._send_steering_setpoint(68.0, thermostat=SECOND, mode="heat", reason="x"))
    from custom_components.climate_advisor.hvac_command_result import HvacCommandResult

    assert result is HvacCommandResult.FAILED and _sp(hass, SECOND) == []


def test_a_one_thermostat_zone_steers_exactly_as_before():
    from custom_components.climate_advisor.const import THERMOSTAT_SOURCE_MAIN

    engine, hass, scheduler = _steer_engine()
    engine.__dict__.pop("_source_router")
    engine.config["second_main_sensor_location"] = "thermostat"
    assert (
        engine.steering.steering_thermostats() == (MAIN,)
        and engine.steering._steering_source_key(SECOND) == THERMOSTAT_SOURCE_MAIN
    )
    _write(engine, scheduler)
    _check(engine, scheduler)
    assert _sp(hass, MAIN) == [68.0, 70.0] and not engine.steering._steer_slots


def test_the_second_thermostats_setting_counts_only_while_one_is_saved():
    from custom_components.climate_advisor.indoor_temp import main_sensor_remote

    cfg = {"indoor_temp_source": "sensor", "indoor_temp_entity": _ROOM, "second_main_sensor_location": "remote"}
    assert main_sensor_remote(cfg, "second") is False
    assert main_sensor_remote({**cfg, "second_climate_entity": SECOND}, "second") is True
    assert main_sensor_remote({**cfg, "second_climate_entity": SECOND}) is False


def test_the_coordinator_runs_the_loop_on_the_main_sensor_for_a_remote_second_thermostat():
    src = (_PKG / "coordinator.py").read_text(encoding="utf-8")
    assert "main_sensor_remote(self.config, THERMOSTAT_SOURCE_SECOND)" in src


def test_the_second_sensor_location_is_shown_only_with_a_second_thermostat_and_a_sensor_source():
    import importlib
    from unittest.mock import patch

    mod = importlib.import_module("custom_components.climate_advisor.config_flow")

    def keys(data):
        flow = object.__new__(mod.ClimateAdvisorOptionsFlow)
        flow._updates, flow._removed, flow._editing_schedule_id = {}, set(), None
        flow.config_entry = SimpleNamespace(data=dict(data), entry_id="entry1")
        flow.hass = MagicMock()
        seen: list[str] = []
        with patch.object(mod.vol, "Required", side_effect=lambda key, **kw: (seen.append(key), key)[1]):
            asyncio.run(flow.async_step_temperature_sources(None))
        return seen

    base = {
        **_CORE,
        "outdoor_temp_source": "weather_service",
        "indoor_temp_source": "sensor",
        "indoor_temp_entity": _ROOM,
    }
    assert "second_main_sensor_location" not in keys(base)
    assert "second_main_sensor_location" in keys({**base, "second_climate_entity": SECOND})
    fallback = {**base, "second_climate_entity": SECOND, "indoor_temp_source": "climate_fallback"}
    assert "second_main_sensor_location" not in keys(fallback)


def test_removing_the_second_thermostat_drops_its_sensor_location():
    flow, captured = _options({**_CORE, "second_climate_entity": SECOND, "second_main_sensor_location": "remote"})
    asyncio.run(flow.async_step_core(dict(_CORE)))
    assert "second_main_sensor_location" not in captured["data"]


def test_the_settings_page_hides_the_second_sensor_location_without_an_extra_thermostat_and_shares_the_words():
    from custom_components.climate_advisor.indoor_temp import settings_row_applies

    cfg = {"climate_entity": MAIN, "indoor_temp_source": "sensor", "indoor_temp_entity": _ROOM}
    assert not settings_row_applies("second_main_sensor_location", cfg)
    assert settings_row_applies("second_main_sensor_location", {**cfg, "second_climate_entity": SECOND})
    js = (_PKG / "frontend" / "nd_settings.js").read_text(encoding="utf-8")
    assert "s.applies !== false" in js and "key.replace(/^second_/, '')" in js


def test_the_ai_configuration_names_the_second_thermostats_setting():
    from custom_components.climate_advisor.ai_skills_context import build_config_context

    cfg = {
        "indoor_temp_source": "sensor",
        "indoor_temp_entity": _ROOM,
        "second_climate_entity": SECOND,
        "second_main_sensor_location": "remote",
    }
    coord = SimpleNamespace(
        config=cfg, learning_pause=SimpleNamespace(status=lambda: {"excluded": False, "reasons": []})
    )
    text = asyncio.run(build_config_context(None, coord))
    assert "second_main_sensor_location: remote (remote:" in text
    coord = SimpleNamespace(
        config={}, learning_pause=SimpleNamespace(status=lambda: {"excluded": False, "reasons": []})
    )
    assert "second_main_sensor_location" not in asyncio.run(build_config_context(None, coord))


def test_release_in_both_puts_the_other_source_back_from_the_overcool_lowering():
    from custom_components.climate_advisor.humid_overcool import PHASE_ACTIVE, OvercoolState

    engine, hass, scheduler = _steer_engine(
        selection="both", main_modes=SPLIT_MODES, main_loc="thermostat", second_loc="thermostat"
    )
    hass.states.async_set(MAIN, "cool", {"hvac_modes": SPLIT_MODES, "temperature": 75.0})
    hass.states.async_set(SECOND, "cool", {"hvac_modes": SPLIT_MODES, "temperature": 75.0})
    engine.steering._overcool = OvercoolState(phase=PHASE_ACTIVE, magnitude_f=1.5)
    engine.steering._overcool_gate_and_reason = lambda now: ("open", None)
    _write(engine, scheduler, 75.0, "cool")
    assert _sp(hass, MAIN) == [73.5] and _sp(hass, SECOND) == [73.5]
    n = len(hass.action_log)
    _run(scheduler, engine.steering.release_command_adjustments())
    assert _sp(hass, MAIN, n) == [75.0]
    assert _sp(hass, SECOND, n) == [75.0], "the split was left at the humid-overcool lowering"


def test_a_source_rejoining_both_after_its_grace_gets_its_own_value_not_the_leads_offset():
    engine, hass, scheduler = _steer_engine(selection="both", main_loc="remote", second_loc="thermostat")
    _write(engine, scheduler)
    _check(engine, scheduler)
    assert _sp(hass, MAIN)[-1] == 70.0  # the boiler holds 68 + its own 2
    hass.states.async_set(SECOND, "off", {"hvac_modes": SPLIT_MODES, "temperature": 68.0})
    engine.source_router.start_grace(SECOND, NOW - timedelta(hours=1), 1800, mode="off")  # already over
    n = len(hass.action_log)
    _run(scheduler, engine.revisit_heat_sources(why="test"))
    assert _sp(hass, SECOND, n) == [68.0], "the split must not get the boiler's offset"
    assert hass.states.get(SECOND).state == "heat"


def test_the_setpoint_nudge_goes_to_the_lead_only():
    engine, hass, scheduler = _steer_engine(selection="both", main_loc="remote", second_loc="thermostat")
    _write(engine, scheduler)
    seen: list = []
    real = engine._source_command_plan

    def spy(service, data):
        offs, fanout = real(service, data)
        seen.append((dict(data), fanout))
        return offs, fanout

    engine._source_command_plan = spy
    token = automation_mod._STEER_LEAD_ONLY.set(engine.steering)  # what the nudge sets around its call
    try:
        _run(scheduler, engine._call_climate("set_temperature", {"entity_id": MAIN, "temperature": 67.0}, "nudge"))
    finally:
        automation_mod._STEER_LEAD_ONLY.reset(token)
    assert seen and seen[-1][1] == [], "the nudge (with the lead's offset) was copied to the split"
    src = (_PKG / "automation.py").read_text(encoding="utf-8")
    nudge = src[src.index("# Issue #1546: the nudge is for the lead's dedupe only") :][:400]
    assert "_STEER_LEAD_ONLY.set(self.steering)" in nudge


def test_the_lead_only_flag_is_not_seen_by_another_engine_or_a_concurrent_task():
    engine, _hass, _scheduler = _steer_engine(selection="both")
    other, _h2, _s2 = _steer_engine(selection="both")
    seen: list = []

    async def main() -> None:
        go = asyncio.Event()

        async def concurrent() -> None:  # e.g. a timer's write running while the steering step awaits its call
            await go.wait()
            seen.append(automation_mod._STEER_LEAD_ONLY.get() is engine.steering)

        task = asyncio.get_running_loop().create_task(concurrent())
        await asyncio.sleep(0)
        token = automation_mod._STEER_LEAD_ONLY.set(engine.steering)
        try:
            go.set()
            await task  # awaited while the flag is set in THIS task
            seen.append(automation_mod._STEER_LEAD_ONLY.get() is other.steering)
        finally:
            automation_mod._STEER_LEAD_ONLY.reset(token)

    asyncio.run(main())
    assert seen == [False, False], "a concurrent task or another engine read this engine's lead-only flag"
    assert automation_mod._STEER_LEAD_ONLY.get() is None
    assert "_steer_lead_only" not in engine.__dict__


def test_the_carry_over_after_a_restart_is_the_comfort_target_not_the_old_sources_offset_setpoint():
    engine, hass, scheduler = _steer_engine()
    engine._pending_setpoint_target = engine._pending_setpoint_mode = None
    engine._remote_target_f = engine._remote_target_mode = None  # a restart: nothing remembered
    hass.states.async_set(MAIN, "heat", {"hvac_modes": BOILER_MODES, "temperature": 70.0})  # 68 + its offset of 2
    with scheduler.installed():
        assert engine._carry_target_f("heat", hass.states.get(MAIN)) == 68.0


def test_removing_a_zone_drops_its_grace_store():
    from unittest.mock import patch

    from custom_components.climate_advisor import async_remove_entry

    removed = SimpleNamespace(entry_id="gone", data={})
    hass = MagicMock()
    hass.data = {"climate_advisor_source_grace": {"gone": {SECOND: NOW}, "kept": {SECOND: NOW}}}
    hass.config_entries.async_entries.return_value = [removed]
    hass.async_add_executor_job = AsyncMock()
    with (
        patch("custom_components.climate_advisor.ir.async_get", return_value=MagicMock()),
        patch("custom_components.climate_advisor.ir.async_delete_issue"),
        patch("custom_components.climate_advisor.preferred_ai_task_entity", return_value=None),
    ):
        asyncio.run(async_remove_entry(hass, removed))
    assert hass.data["climate_advisor_source_grace"] == {"kept": {SECOND: NOW}}


# ---- Issue #1545 x #1546: the fireplace with two thermostats (owner rulings 2026-11-13) ---------------------------


def _fire(engine) -> float:
    engine.config["fireplace_heat_hold"] = True  # Issue #1892: the hold is a per-zone option (default off)
    engine.set_fireplace_state(lock=True, circulating=False)
    cap = engine._fireplace_heat_cap_f()
    assert cap is not None and cap < 68.0
    return cap


def test_both_plus_a_fire_no_source_is_ever_above_away():
    engine, hass, scheduler = _steer_engine(selection="both", main_loc="thermostat", second_loc="thermostat")
    cap = _fire(engine)
    # a carried / remembered comfort target of 68 reaching the single path: every source in use is held at Away
    _write(engine, scheduler, 68.0)
    assert _sp(hass, MAIN) == [cap] and _sp(hass, SECOND) == [cap], "a source above Away during the fire"
    # the split rejoins after its grace with a target remembered from before the fire
    hass.states.async_set(SECOND, "off", {"hvac_modes": SPLIT_MODES, "temperature": 70.0})
    engine.source_router.start_grace(SECOND, NOW - timedelta(hours=1), 1800, mode="off")
    engine._remote_target_f, engine._remote_target_mode = 68.0, "heat"
    n = len(hass.action_log)
    _run(scheduler, engine.revisit_heat_sources(why="test"))
    assert _sp(hass, SECOND, n) and max(_sp(hass, SECOND, n)) <= cap, "the rejoin lifted the split above Away"
    assert max(_sp(hass, MAIN, n) or [cap]) <= cap
    # no target known yet (just after a start): the copy of the lead's setpoint is held too
    hass.states.async_set(MAIN, "heat", {"hvac_modes": BOILER_MODES, "temperature": 70.0})
    hass.states.async_set(SECOND, "off", {"hvac_modes": SPLIT_MODES, "temperature": 70.0})
    engine.source_router.start_grace(SECOND, NOW - timedelta(hours=1), 1800, mode="off")
    engine._remote_target_f = engine._remote_target_mode = None
    n = len(hass.action_log)
    _run(scheduler, engine.revisit_heat_sources(why="test"))
    assert _sp(hass, SECOND, n) == [cap], "the copied lead setpoint lifted the split above Away"
    # a steering write to the split (Both) with a target from before the fire is held too
    hass.states.async_set(SECOND, "heat", {"hvac_modes": SPLIT_MODES, "temperature": cap})
    n = len(hass.action_log)
    _run(scheduler, engine.steering._send_steering_setpoint(68.0, thermostat=SECOND, mode="heat", reason="step"))
    assert _sp(hass, SECOND, n) == [cap], "a steering write lifted the split above Away"
    # the fire is out: the same target goes through again
    engine.set_fireplace_state(lock=False, circulating=False)
    n = len(hass.action_log)
    _write(engine, scheduler, 68.0)
    assert _sp(hass, MAIN, n) == [68.0] and _sp(hass, SECOND, n) == [68.0]


def test_the_second_source_remote_steered_during_a_fire_gets_no_offset():
    engine, hass, scheduler = _steer_engine(selection="second", main_loc="thermostat", second_loc="remote")
    _write(engine, scheduler)
    _check(engine, scheduler)
    assert _sp(hass, SECOND)[-1] == 70.0  # before the fire: the split is steered 2 degrees up on the room sensor
    cap = _fire(engine)
    n = len(hass.action_log)
    _write(engine, scheduler, cap)
    _check(engine, scheduler)
    scheduler.advance_by(3600)
    _check(engine, scheduler)
    assert _sp(hass, SECOND, n) and max(_sp(hass, SECOND, n)) == cap, "an offset lifted the split during the fire"
    assert engine.steering._remote_offset_gate_and_reason()[1] == "fireplace"


def test_both_remote_steered_during_a_fire_closes_the_loop_on_every_source():
    engine, hass, scheduler = _steer_engine(selection="both", main_loc="remote", second_loc="remote")
    _write(engine, scheduler)
    hass.states.async_set(SECOND, "heat", {"hvac_modes": SPLIT_MODES, "temperature": 68.0, "hvac_action": "idle"})
    _check(engine, scheduler)
    assert _sp(hass, MAIN)[-1] == 70.0 and _sp(hass, SECOND)[-1] == 70.0
    cap = _fire(engine)
    n = len(hass.action_log)
    _write(engine, scheduler, cap)
    _check(engine, scheduler)
    assert _sp(hass, MAIN, n) == [cap] and _sp(hass, SECOND, n) == [cap]
    with engine.steering.steering_slot(SECOND):
        assert engine.steering._remote_offset_gate_and_reason()[1] == "fireplace"


def _fire_engine(*, selection: str, main_system: str, second_system: str | None):
    cfg = {**_CFG, "second_climate_entity": SECOND, "heat_source": selection, "heating_system": main_system}
    if second_system:
        cfg["second_heating_system"] = second_system
    fan = {"fan_modes": ["auto", "on"], "fan_mode": "auto"}
    engine, hass, scheduler, _events = build_headless_engine(
        config=cfg,
        climate_entity=MAIN,
        climate_state="heat",
        climate_attributes={"hvac_modes": SPLIT_MODES, "temperature": 64.0, **fan},
        start_time=NOW,
    )
    hass.states.async_set(SECOND, "off", {"hvac_modes": SPLIT_MODES, "temperature": 64.0, **fan})
    return engine, hass, scheduler


def _fan_calls(hass, start: int = 0) -> list[tuple[str, str]]:
    return [
        (a["data"]["entity_id"], a["data"]["fan_mode"])
        for a in hass.action_log[start:]
        if a["domain"] == "climate" and a["service"] == "set_fan_mode"
    ]


@pytest.mark.parametrize("selection", ["main", "second", "both"])
def test_the_second_thermostat_as_forced_air_gets_the_circulation_on_its_own_fan(selection):
    engine, hass, scheduler = _fire_engine(selection=selection, main_system="radiators", second_system="forced_air")
    assert engine.fireplace_forced_air_thermostat() == SECOND
    assert _run(scheduler, engine.command_fireplace_circulation(True)) is True
    assert _fan_calls(hass) == [(SECOND, "on")], "the circulation must command the forced-air thermostat's fan alone"
    hass.states.async_set(
        SECOND, hass.states.get(SECOND).state, {**hass.states.get(SECOND).attributes, "fan_mode": "on"}
    )
    assert engine.fireplace_blower_reads_off() is False  # read from the split, not the boiler (which reads auto)
    n = len(hass.action_log)
    assert _run(scheduler, engine.command_fireplace_circulation(False, retry=True)) is True  # the pending off
    assert _fan_calls(hass, n) == [(SECOND, "auto")]


@pytest.mark.parametrize("selection", ["second", "both"])
def test_a_forced_air_main_thermostat_keeps_the_circulation_whichever_source_is_selected(selection):
    engine, hass, scheduler = _fire_engine(selection=selection, main_system="forced_air", second_system="radiators")
    assert engine.fireplace_forced_air_thermostat() == MAIN
    _run(scheduler, engine.command_fireplace_circulation(True))
    assert _fan_calls(hass) == [(MAIN, "on")]


def test_no_forced_air_thermostat_means_no_circulation_and_one_thermostat_is_unchanged():
    engine, _hass, _scheduler = _fire_engine(selection="both", main_system="radiators", second_system="underfloor")
    assert engine.fireplace_forced_air_thermostat() is None
    one, _h, _s, _e = build_headless_engine(config=dict(_CFG), climate_entity=MAIN, start_time=NOW)
    assert one.fireplace_forced_air_thermostat() == MAIN


def test_the_coordinator_circulates_with_a_forced_air_second_thermostat():
    coord, hass, scheduler, _ = _coordinator(selection="main")
    coord.config.update({"heating_system": "radiators", "second_heating_system": "forced_air"})
    coord.config["fireplace_room_sensor"] = "sensor.fire_room"
    coord.fireplace._room_entity = lambda: "sensor.fire_room"
    assert coord.fireplace._circulation_possible() is True
    hass.states.async_set(SECOND, "off", {"hvac_modes": SPLIT_MODES, "fan_modes": ["auto", "on"], "fan_mode": "on"})
    assert coord.fireplace._blower_live_on() is True  # the split's blower, not the boiler's
    coord.config["second_heating_system"] = "radiators"
    assert coord.fireplace._circulation_possible() is False


def test_cooling_stays_locked_during_a_fire_on_the_other_source():
    from tests.test_remote_offset_1194a import _classification

    engine, hass, scheduler = _steer_engine(
        selection="both", main_loc="thermostat", second_loc="thermostat", main_modes=SPLIT_MODES
    )
    engine._current_classification = _classification("cool")
    _write(engine, scheduler, 75.0, mode="cool")
    assert hass.states.get(SECOND).state == "cool"  # the job was cooling before the fire
    engine.set_fireplace_state(lock=True, circulating=False)
    for remembered in (None, 75.0):  # the rejoin with no target known (the mode copy), then with one
        hass.states.async_set(SECOND, "off", {"hvac_modes": SPLIT_MODES, "temperature": 75.0})
        engine.source_router.start_grace(SECOND, NOW - timedelta(hours=1), 1800, mode="off")
        engine._remote_target_f, engine._remote_target_mode = remembered, "cool" if remembered else None
        n = len(hass.action_log)
        _run(scheduler, engine.revisit_heat_sources(why="test"))
        assert not [c for c in _calls(hass, n) if c[2] == "cool"], "a rejoin started cooling during a fire"


def test_the_whf_fireplace_stop_still_fires_with_two_thermostats(monkeypatch):
    from custom_components.climate_advisor import whf_safety_enforcer as wse

    engine, hass, scheduler = _steer_engine(selection="both")
    hass.states.async_set(SECOND, "cool", {"hvac_modes": SPLIT_MODES, "hvac_action": "idle"})
    engine.set_fireplace_state(lock=True, circulating=False)
    seen: list = []
    real = wse.decide_whf_safety

    def spy(inputs):
        decision = real(inputs)
        seen.append(decision.action)
        return decision

    monkeypatch.setattr(wse, "decide_whf_safety", spy)
    engine.config["fan_mode"] = "whole_house_fan"
    engine.config["fan_entity"] = "fan.whf"
    hass.states.async_set("fan.whf", "on", {})
    engine.fan_owner.override_active = True
    _run(scheduler, engine.whf_safety.enforce("test"))
    assert seen and seen[-1] is wse.WhfSafetyAction.STOP_FIREPLACE


# ---- review 3: the zone-wide guard reads ----------------------------------------------------------------------------


def test_a_source_that_is_off_never_outranks_one_that_is_on_whatever_it_reports():
    engine, hass, _scheduler, _ = _engine(selection="main", main_modes=SPLIT_MODES)
    hass.states.async_set(MAIN, "off", {"hvac_modes": SPLIT_MODES, "hvac_action": "heating"})  # pump overrun
    hass.states.async_set(SECOND, "cool", {"hvac_modes": SPLIT_MODES, "hvac_action": "idle"})
    assert engine.zone_guard_state() is hass.states.get(SECOND)
    hass.states.async_set(SECOND, "cool", {"hvac_modes": SPLIT_MODES, "hvac_action": "cooling"})
    hass.states.async_set(MAIN, "heat", {"hvac_modes": SPLIT_MODES, "hvac_action": "idle"})
    assert engine.zone_guard_state() is hass.states.get(SECOND)  # the running compressor wins among sources that are on


def test_the_fan_restriction_sees_the_split_cooling_by_hand():
    engine, hass, _scheduler, _ = _engine(selection="main", main="heat")
    engine.config["hvac_fan_restrict_mode"] = "heat"
    hass.states.async_set(MAIN, "heat", {"hvac_modes": BOILER_MODES, "hvac_action": "idle"})
    assert engine.fan_owner._hvac_fan_restriction_verdict().reason is None
    hass.states.async_set(SECOND, "cool", {"hvac_modes": SPLIT_MODES, "hvac_action": "cooling"})
    assert engine.fan_owner._hvac_fan_restriction_verdict().reason is not None


def test_the_observe_only_notice_reads_the_split_cooling_by_hand(monkeypatch):
    from custom_components.climate_advisor import whf_safety_enforcer as wse

    engine, hass, scheduler, _ = _engine(selection="main", main="heat")
    hass.states.async_set(MAIN, "heat", {"hvac_modes": BOILER_MODES, "hvac_action": "idle"})
    hass.states.async_set(SECOND, "cool", {"hvac_modes": SPLIT_MODES, "hvac_action": "cooling"})
    assert engine.climate_entity == MAIN
    seen: list = []
    real = wse.decide_whf_safety
    monkeypatch.setattr(wse, "decide_whf_safety", lambda inputs: (seen.append(inputs.thermostat_mode), real(inputs))[1])
    _run(scheduler, engine.whf_safety._observe_only_whf_notice("test"))
    assert seen == ["cool"]


def test_the_overlap_clock_runs_with_the_split_cooling_beside_the_whole_house_fan():
    coord, hass, scheduler, _ = _coordinator(selection="main", main="off")
    coord.config["fan_mode"] = "whole_house_fan"
    coord.fan.physical_state = lambda: True
    hass.states.async_set(SECOND, "cool", {"hvac_modes": SPLIT_MODES, "hvac_action": "cooling"})
    with scheduler.installed():
        assert coord.whf_safety._overlap_for_s() is not None


def test_the_promise_reading_takes_the_zone_action_for_p2_and_the_leads_mode_for_the_rest():
    from custom_components.climate_advisor.invariant_watchdog import _p2_action

    coord, hass, scheduler, _ = _coordinator(selection="main", main="heat")
    hass.states.async_set(MAIN, "heat", {"hvac_modes": SPLIT_MODES, "hvac_action": "idle", "temperature": 68.0})
    hass.states.async_set(SECOND, "cool", {"hvac_modes": SPLIT_MODES, "hvac_action": "cooling", "temperature": 74.0})
    with scheduler.installed():
        r = coord.watch._reading_now(NOW)
    assert (r.hvac_mode, r.hvac_action, r.setpoint_f) == ("heat", "idle", 68.0)  # the lead, as before
    assert r.zone_hvac_action == "cooling" and _p2_action(r) == "cooling"


def test_a_one_thermostat_promise_reading_has_no_zone_action():
    coord, _hass, scheduler, _ = build_headless_coordinator(
        config=dict(_CFG), climate_entity=MAIN, start_time=NOW, skip_startup_coalesce=True
    )
    with scheduler.installed():
        assert coord.watch._reading_now(NOW).zone_hvac_action is None


# ---- review 3: a rejoin / re-route during a TOU bank -----------------------------------------------------------------


@pytest.mark.parametrize("path", ["revisit", "reroute"])
def test_a_rejoin_during_a_tou_cool_bank_is_a_bank_write(path):
    engine, hass, scheduler = _steer_engine(
        selection="both", main_loc="thermostat", second_loc="thermostat", main_modes=SPLIT_MODES
    )
    from tests.test_remote_offset_1194a import _classification

    engine._current_classification = _classification("cool")
    engine._tou_precondition_active = lambda _now: True
    incidents: list = []
    engine._emit_engine_incident = lambda kind, data: incidents.append(kind)
    skips: list = []
    real = engine.steering._overcool_for_write

    def spy(mode, *, skip_setpoint_sanity_check=False):
        skips.append(skip_setpoint_sanity_check)
        return real(mode, skip_setpoint_sanity_check=skip_setpoint_sanity_check)

    engine.steering._overcool_for_write = spy
    _run(scheduler, engine._set_temperature(66.0, reason="bank", mode="cool", skip_setpoint_sanity_check=True))
    hass.states.async_set(SECOND, "off", {"hvac_modes": SPLIT_MODES, "temperature": 70.0})
    skips.clear()
    n = len(hass.action_log)
    if path == "revisit":
        engine.source_router.start_grace(SECOND, NOW - timedelta(hours=1), 1800, mode="off")
        _run(scheduler, engine.revisit_heat_sources(why="test"))
    else:
        hass.states.async_set(SECOND, "off", {"hvac_modes": SPLIT_MODES, "temperature": 70.0})
        _run(scheduler, engine.reroute_heat_sources(why="test"))
    assert _sp(hass, SECOND, n) == [66.0]
    assert "setpoint_mode_inconsistency" not in incidents, "a false SETPOINT INCONSISTENCY during the bank"
    assert skips and all(skips), "humid overcool must not ride a write during the bank"


# ------------------------------------------------------------------------------- coordinator fallbacks (coverage)


def test_a_reload_keeps_a_running_grace_and_arms_its_end_and_drops_an_expired_one():
    from custom_components.climate_advisor.const import DOMAIN  # noqa: PLC0415

    coord, hass, scheduler, _ = _coordinator(selection="second", sec="heat")
    router = coord.automation_engine.source_router
    coord._entry_id = "zone1"
    with scheduler.installed():
        now = scheduler.now()
        hass.data[f"{DOMAIN}_source_grace"] = {
            "zone1": {MAIN: now + timedelta(minutes=10), "climate.gone": now - timedelta(minutes=1)}
        }
        coord.sources._adopt_grace()
        assert router.in_grace(MAIN, now)
        assert MAIN in coord.sources._grace_timers and "climate.gone" not in coord.sources._grace_timers
        assert "climate.gone" not in hass.data[f"{DOMAIN}_source_grace"]["zone1"]  # an ended grace is forgotten


def test_the_other_sources_unavailable_report_or_an_odd_context_is_handled_safely(monkeypatch):
    coord, hass, scheduler, _ = _coordinator(selection="second", sec="heat")
    engine = coord.automation_engine
    router = engine.source_router
    with scheduler.installed():
        hass.states.async_set(MAIN, "unavailable", {})
        scheduler.advance_by(1)
        hass.states.async_set(MAIN, "heat", {"hvac_modes": SPLIT_MODES, "temperature": 72.0})  # back: not by hand
        scheduler.advance_by(1)
        assert not router.in_grace(MAIN, scheduler.now())

        def odd(*a, **k):
            raise TypeError("context of another kind")

        monkeypatch.setattr(engine, "command_context_matches", odd)
        hass.states.async_set(MAIN, "heat", {"hvac_modes": SPLIT_MODES, "temperature": 74.0})  # by hand
        scheduler.advance_by(1)
        assert router.in_grace(MAIN, scheduler.now())  # an unreadable context is not Climate Advisor's own


def test_the_capability_snapshot_is_none_without_an_engine_or_when_it_fails(monkeypatch):
    coord, hass, scheduler, _ = _coordinator(selection="second")
    snap = coord.equipment.capability_snapshot()
    assert isinstance(snap, dict)

    def boom():
        raise RuntimeError("no states")

    monkeypatch.setattr(coord.automation_engine, "zone_capability_snapshot", boom)
    assert coord.equipment.capability_snapshot() is None
    monkeypatch.setattr(coord, "automation_engine", None)
    assert coord.equipment.capability_snapshot() is None


# ------------------------------------------------------- the HVAC fan uses the forced-air thermostat (post-wave I1)


def _hvac_fan_engine(*, main: str = "off", sec: str = "off", main_system="radiators", second_system="forced_air"):
    """The documented case: a boiler with radiators (main) and a heat-pump split (second), fan mode HVAC fan."""
    cfg = {
        "fan_mode": "hvac_fan",
        "second_climate_entity": SECOND,
        "heat_source": "main",
        "heating_system": main_system,
        "second_heating_system": second_system,
    }
    fan = {"fan_modes": ["auto", "on"], "fan_mode": "auto"}
    engine, hass, scheduler, _events = build_headless_engine(
        config=cfg,
        climate_entity=MAIN,
        climate_state=main,
        climate_attributes={"hvac_modes": BOILER_MODES, "temperature": 64.0, "current_temperature": 72.0, **fan},
        start_time=NOW,
    )
    hass.states.async_set(
        SECOND, sec, {"hvac_modes": SPLIT_MODES, "temperature": 74.0, "current_temperature": 72.0, **fan}
    )
    return engine, hass, scheduler


def _past_the_fan_rate_limit(scheduler) -> None:
    with scheduler.installed():
        scheduler.advance_by(600)


def test_a_fan_start_with_the_job_off_goes_to_the_forced_air_thermostat():
    engine, hass, scheduler = _hvac_fan_engine()
    assert engine.climate_entity == MAIN  # the job is Off: Main selected leads with the boiler
    assert engine.fan_owner.hvac_fan_thermostat() == SECOND
    _run(scheduler, engine.fan_owner.activate(reason="economizer"))
    assert _fan_calls(hass) == [(SECOND, "on")], "the blower must run on the forced-air thermostat"
    hass.states.async_set(SECOND, "off", {**hass.states.get(SECOND).attributes, "fan_mode": "on"})
    _past_the_fan_rate_limit(scheduler)
    n = len(hass.action_log)
    _run(scheduler, engine.fan_owner.deactivate(reason="economizer ends"))
    assert _fan_calls(hass, n) == [(SECOND, "auto")]


def test_a_fan_started_on_the_split_is_turned_off_there_when_the_job_goes_off():
    engine, hass, scheduler = _hvac_fan_engine(main_system="forced_air", second_system="forced_air")
    _run(scheduler, engine._set_temperature(75.0, reason="t", mode="cool"))  # the boiler cannot cool: the split leads
    assert engine.climate_entity == SECOND
    n = len(hass.action_log)
    _run(scheduler, engine.fan_owner.activate(reason="fan cycle"))
    assert _fan_calls(hass, n) == [(SECOND, "on")]
    hass.states.async_set(SECOND, "cool", {**hass.states.get(SECOND).attributes, "fan_mode": "on"})
    _run(scheduler, engine._set_hvac_mode("off", reason="job off"))
    assert engine.climate_entity == MAIN  # the job is Off: the lead is back on the boiler
    hass.states.async_set(SECOND, "off", {**hass.states.get(SECOND).attributes, "fan_mode": "on"})
    _past_the_fan_rate_limit(scheduler)
    n = len(hass.action_log)
    _run(scheduler, engine.fan_owner.deactivate(reason="fan cycle ends"))
    assert _fan_calls(hass, n) == [(SECOND, "auto")], "the off must reach the blower that got the on"


def test_after_a_restart_the_fan_off_finds_the_blower_that_runs():
    engine, hass, scheduler = _hvac_fan_engine(main_system="forced_air", second_system="forced_air")
    engine.fan_owner.active = True  # a restored session; which thermostat got the on is not stored
    hass.states.async_set(SECOND, "off", {**hass.states.get(SECOND).attributes, "fan_mode": "on"})
    assert engine.fan_owner.hvac_fan_thermostat() == MAIN
    assert engine.fan_owner.hvac_fan_session_thermostat() == SECOND  # rebuilt from the blower that reads on
    _run(scheduler, engine.fan_owner.deactivate(reason="after restart"))
    assert _fan_calls(hass) == [(SECOND, "auto")]


def test_the_fan_read_back_follows_the_blower_the_session_runs():
    engine, hass, scheduler = _hvac_fan_engine()
    _run(scheduler, engine.fan_owner.activate(reason="economizer"))
    hass.states.async_set(SECOND, "off", {**hass.states.get(SECOND).attributes, "fan_mode": "on"})
    hass.states.async_set(MAIN, "off", {**hass.states.get(MAIN).attributes, "fan_mode": "auto"})  # the boiler's own
    engine.fan_owner.recent_command = lambda **_k: False
    for _tick in range(3):
        engine.fan_owner._reconcile_physical_drift()
    assert engine.fan_owner.active, "the split's running blower was misread as a drift from the boiler's fan"


def test_one_thermostat_and_forced_air_lead_zones_keep_the_fan_on_the_thermostat_in_use():
    one, hass1, scheduler1, _e = build_headless_engine(
        config={"fan_mode": "hvac_fan", "heating_system": "radiators"},
        climate_entity=MAIN,
        climate_state="off",
        climate_attributes={"fan_modes": ["auto", "on"], "fan_mode": "auto", "current_temperature": 72.0},
        start_time=NOW,
    )
    assert one.fan_owner.hvac_fan_thermostat() == MAIN == one.fan_owner.hvac_fan_session_thermostat()
    _run(scheduler1, one.fan_owner.activate(reason="t"))
    assert _fan_calls(hass1) == [(MAIN, "on")]
    engine, _hass, _scheduler = _hvac_fan_engine(main_system="forced_air", second_system="radiators")
    assert engine.fan_owner.hvac_fan_thermostat() == MAIN
    engine, _hass, _scheduler = _hvac_fan_engine(main_system="radiators", second_system="underfloor")
    assert engine.fan_owner.hvac_fan_thermostat() == MAIN  # no forced-air thermostat: the source in use, as before


def test_the_orphan_release_reaches_the_forced_air_blower_and_the_off_assert_the_thermostat_turned_off():
    engine, hass, scheduler = _hvac_fan_engine()
    hass.states.async_set(SECOND, "off", {**hass.states.get(SECOND).attributes, "fan_mode": "on"})
    _run(scheduler, engine.fan_owner._release_orphaned_hvac_fan())
    assert _fan_calls(hass) == [(SECOND, "auto")], "the blower left on is the split's, not the boiler's"
    n = len(hass.action_log)
    _run(scheduler, engine._set_hvac_mode("off", reason="t"))
    assert _fan_calls(hass, n) == [(MAIN, "auto")]  # no fan session: the thermostat turned off, as before


def test_turning_the_job_off_leaves_the_occupants_fan_on_the_other_thermostat_running():
    engine, hass, scheduler = _hvac_fan_engine(main="heat")
    hass.states.async_set(SECOND, "off", {**hass.states.get(SECOND).attributes, "fan_mode": "on"})  # by hand
    n = len(hass.action_log)
    _run(scheduler, engine._set_hvac_mode("off", reason="job off"))
    assert (SECOND, "auto") not in _fan_calls(hass, n), "the occupant's fan on the split was turned off"


def test_turning_the_job_off_leaves_the_fireplace_circulation_running():
    engine, hass, scheduler = _hvac_fan_engine(main="heat")
    engine._fireplace_circulating = True  # the split's blower spreads the fire's heat
    hass.states.async_set(SECOND, "off", {**hass.states.get(SECOND).attributes, "fan_mode": "on"})
    n = len(hass.action_log)
    _run(scheduler, engine._set_hvac_mode("off", reason="door open"))
    assert (SECOND, "auto") not in _fan_calls(hass, n), "the job's fan-off stopped the fireplace circulation"


def test_turning_the_job_off_spares_the_circulating_blower_on_one_thermostat():
    one, hass, scheduler, _e = build_headless_engine(
        config={"fan_mode": "hvac_fan", "heating_system": "forced_air"},
        climate_entity=MAIN,
        climate_state="heat",
        climate_attributes={"fan_modes": ["auto", "on"], "fan_mode": "on", "current_temperature": 72.0},
        start_time=NOW,
    )
    one._fireplace_circulating = True
    _run(scheduler, one._set_hvac_mode("off", reason="door open"))
    assert _fan_calls(hass) == []


def test_a_fan_start_while_the_boiler_heats_goes_to_the_split():
    engine, hass, scheduler = _hvac_fan_engine(main="heat")
    _run(scheduler, engine._set_temperature(68.0, reason="t", mode="heat"))
    assert engine.climate_entity == MAIN
    n = len(hass.action_log)
    _run(scheduler, engine.fan_owner.activate(reason="fan cycle"))
    assert _fan_calls(hass, n) == [(SECOND, "on")]


def test_the_fan_off_goes_to_the_remembered_thermostat_while_both_blowers_run():
    engine, hass, scheduler = _hvac_fan_engine(main_system="forced_air", second_system="forced_air")
    _run(scheduler, engine._set_temperature(75.0, reason="t", mode="cool"))  # the split leads
    n = len(hass.action_log)
    _run(scheduler, engine.fan_owner.activate(reason="fan cycle"))
    assert _fan_calls(hass, n) == [(SECOND, "on")]
    _run(scheduler, engine._set_hvac_mode("off", reason="job off"))
    assert engine.climate_entity == MAIN
    for entity in (MAIN, SECOND):  # the occupant also runs the boiler's fan: the live state cannot tell them apart
        hass.states.async_set(entity, "off", {**hass.states.get(entity).attributes, "fan_mode": "on"})
    assert engine.fan_owner.hvac_fan_thermostat() == MAIN
    _past_the_fan_rate_limit(scheduler)
    n = len(hass.action_log)
    _run(scheduler, engine.fan_owner.deactivate(reason="fan cycle ends"))
    assert _fan_calls(hass, n) == [(SECOND, "auto")], "the off must follow the thermostat that got the on"


def test_after_a_restart_with_no_blower_running_the_fan_session_is_the_start_pick():
    engine, hass, _scheduler = _hvac_fan_engine()
    engine.fan_owner.active = True  # restored session; neither blower reads on
    assert engine.fan_owner.hvac_fan_session_thermostat() == engine.fan_owner.hvac_fan_thermostat() == SECOND


# --------------------------------------------- a source that is off never counts as running (post-wave review M1)


def test_the_zone_action_skips_a_source_that_is_off_whatever_it_reports():
    engine, hass, _scheduler, _ = _engine(selection="main", main_modes=SPLIT_MODES)
    hass.states.async_set(MAIN, "off", {"hvac_modes": SPLIT_MODES, "hvac_action": "heating"})  # pump overrun
    hass.states.async_set(SECOND, "off", {"hvac_modes": SPLIT_MODES, "hvac_action": "off"})
    assert engine.zone_hvac_action() == "off"
    hass.states.async_set(SECOND, "heat", {"hvac_modes": SPLIT_MODES, "hvac_action": "heating"})
    assert engine.zone_hvac_action() == "heating"  # a source that is on and heats
    hass.states.async_set(MAIN, "heat", {"hvac_modes": SPLIT_MODES, "hvac_action": "idle"})
    hass.states.async_set(SECOND, "off", {"hvac_modes": SPLIT_MODES, "hvac_action": "cooling"})  # its overrun
    assert engine.zone_hvac_action() == "idle"


def test_a_one_thermostat_zone_action_is_its_own_report():
    one, hass, _scheduler, _e = build_headless_engine(
        config={"heating_system": "forced_air"},
        climate_entity=MAIN,
        climate_state="off",
        climate_attributes={"hvac_action": "Heating", "current_temperature": 66.0},
        start_time=NOW,
    )
    assert one.zone_hvac_action() == "heating"  # unchanged: no off-source rule without a second thermostat
    hass.states.async_set(MAIN, "off", {"current_temperature": 66.0})
    assert one.zone_hvac_action() is None


def test_the_whole_house_fan_recheck_runs_during_an_overrun_on_an_off_source():
    engine, hass, _scheduler, _ = _engine(selection="main", main_modes=SPLIT_MODES)
    hass.states.async_set(MAIN, "off", {"hvac_modes": SPLIT_MODES, "hvac_action": "heating"})
    hass.states.async_set(SECOND, "off", {"hvac_modes": SPLIT_MODES, "hvac_action": "idle"})
    assert not automation_mod.is_hvac_compressor_active(engine.zone_hvac_action())


def test_a_source_run_by_hand_while_the_lead_is_off_is_no_state_contradiction():
    coord, hass, scheduler, _ = _coordinator(selection="main", main_modes=BOILER_MODES)
    emitted: list = []
    real_emit = coord._emit_event
    coord._emit_event = lambda name, data=None, *a, **k: (emitted.append(name), real_emit(name, data, *a, **k))[1]
    with scheduler.installed():
        hass.states.async_set(MAIN, "off", {"hvac_modes": BOILER_MODES, "hvac_action": "off"})
        hass.states.async_set(SECOND, "heat", {"hvac_modes": SPLIT_MODES, "hvac_action": "heating"})
        scheduler.advance_by(1)
        asyncio.run(coord._async_update_data())
        scheduler.advance_by(0)
    assert coord.automation_engine.climate_entity == MAIN
    assert "state_contradiction_warning" not in emitted


# ------------------------------------- a rejoin with no target known (post-wave review M3) and the one fire cap (M2)


def _rejoin_with_no_target(engine, hass, scheduler, second_attrs: dict) -> int:
    hass.states.async_set(SECOND, "off", {"hvac_modes": SPLIT_MODES, "temperature": 70.0, **second_attrs})
    assert engine.climate_entity == MAIN
    engine.source_router.start_grace(SECOND, NOW - timedelta(hours=1), 1800, mode="off")  # already over
    engine._remote_target_f = engine._remote_target_mode = None
    n = len(hass.action_log)
    _run(scheduler, engine.revisit_heat_sources(why="test"))
    return n


@pytest.mark.parametrize(("limits", "expected"), [({}, 68.0), ({"max_temp": 67.0}, 67.0)], ids=["plain", "limit"])
def test_a_rejoin_with_no_target_known_gets_the_comfort_target_not_the_leads_display(limits, expected):
    engine, hass, scheduler = _steer_engine(selection="both", main_loc="remote", second_loc="thermostat")
    hass.states.async_set(MAIN, "heat", {"hvac_modes": BOILER_MODES, "temperature": 70.0})  # 68 + the boiler's offset
    n = _rejoin_with_no_target(engine, hass, scheduler, limits)
    assert ("set_hvac_mode", SECOND, "heat", None) in _calls(hass, n)
    assert _sp(hass, SECOND, n) == [expected], "the split got the lead's displayed setpoint (its offset, its limits)"


def test_a_rejoin_with_no_target_at_all_sends_the_mode_alone():
    engine, hass, scheduler = _steer_engine(selection="both", main_loc="thermostat", second_loc="thermostat")
    engine._carry_target_f = lambda mode, state: None  # nothing remembered and no band edge in force (no fire)
    n = _rejoin_with_no_target(engine, hass, scheduler, {})
    assert ("set_hvac_mode", SECOND, "heat", None) in _calls(hass, n)
    assert _sp(hass, SECOND, n) == [], "a setpoint was guessed with no comfort target known"


def test_a_rejoin_with_no_target_in_a_mode_the_zone_may_not_use_sends_nothing():
    engine, hass, scheduler = _steer_engine(selection="both", main_loc="thermostat", second_loc="thermostat")
    engine._carry_target_f = lambda mode, state: None
    engine._refuse_capability_blocked = lambda mode, why: True  # e.g. a heating lock-out in force
    n = _rejoin_with_no_target(engine, hass, scheduler, {})
    assert [c for c in _calls(hass, n) if c[1] == SECOND] == [], "a blocked mode reached the rejoining source"


def test_every_copy_to_another_source_is_held_by_the_fire_cap():
    engine, hass, scheduler = _steer_engine(selection="both", main_loc="thermostat", second_loc="thermostat")
    cap = _fire(engine)
    with engine.steering.steering_slot(SECOND):
        assert engine.steering.steer_source_value(SECOND, 70.0, "heat", False) == cap
        assert engine.steering.steer_source_value(SECOND, 76.0, "cool", False) == 76.0  # cooling is never capped
