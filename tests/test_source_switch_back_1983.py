"""Issue #1983: the wait before switching back, and the single "it's back" notice.

Occupant story (Sergio, #1983): the Daikin split (the zone's main thermostat) dropped off Wi-Fi and the pellet boiler
took over. When the Daikin answers again it must answer for the whole wait (10 minutes by default, 0 to 60) before it
gets the job back, so flaky Wi-Fi does not start and stop the boiler. The household hears "it's back" once, when the
job really changes hands. No wait when they pick a source, when the boiler drops out too, or when it never took over.

Real coordinator and engine on FakeHass, FakeScheduler time.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from custom_components.climate_advisor import source_router as sr
from custom_components.climate_advisor.source_switch_back import switch_back_delay_s
from tests.test_backup_takeover_1983 import (
    _CORE,
    BOILER,
    BOILER_MODES,
    DAIKIN,
    _back,
    _drop,
    _field,
    _heating,
    _options,
    _takeover_notices,
    _to,
    _zone,
)

HEAT_OFF = ("set_hvac_mode", "off", None)


def _taken_over(wait_s: int | None = None, **extra):
    """A zone whose boiler heats because the Daikin is out."""
    coord, hass, scheduler, events = _zone()
    coord.config.update(extra)
    if wait_s is not None:
        coord.config["switch_back_delay_seconds"] = wait_s
    _heating(coord, hass, scheduler)
    with scheduler.installed():
        _drop(hass, scheduler)
        scheduler.advance_by(125)
    assert coord.automation_engine.climate_entity == BOILER and hass.states.get(BOILER).state == "heat"
    return coord, hass, scheduler, events


def _back_notices(hass, start: int = 0) -> list[str]:
    return [
        a["data"]["message"]
        for a in hass.action_log[start:]
        if a["domain"] == "notify" and a["service"] != "send_email" and "has its job back" in a["data"]["message"]
    ]


def test_the_boiler_keeps_heating_until_the_daikin_has_answered_for_ten_minutes():
    coord, hass, scheduler, _ = _taken_over()
    engine = coord.automation_engine
    n = len(hass.action_log)
    with scheduler.installed():
        _back(hass, scheduler, mode="off")
        scheduler.advance_by(300)
        asyncio.run(engine._set_temperature(70.0, reason="cycle", mode="heat"))  # a cycle's command meanwhile
        scheduler.advance_by(290)
        assert engine.climate_entity == BOILER and hass.states.get(BOILER).state == "heat"
        assert ("set_temperature", "heat", 70.0) in _to(hass, BOILER, n)
        assert _to(hass, DAIKIN, n) == [] and _back_notices(hass, n) == []
        scheduler.advance_by(15)
    assert engine.climate_entity == DAIKIN and hass.states.get(DAIKIN).state == "heat"
    assert _to(hass, BOILER, n).count(HEAT_OFF) == 1 and hass.states.get(BOILER).state == "off"
    assert len(_back_notices(hass, n)) == 1
    assert engine.source_router.holds() == () and coord.sources.outage_notices == {}


def test_a_daikin_that_comes_back_heating_is_turned_off_while_the_boiler_has_the_job():
    coord, hass, scheduler, _ = _taken_over()
    n = len(hass.action_log)
    with scheduler.installed():
        for _ in range(2):  # also the second time, after another drop
            _back(hass, scheduler, mode="heat")
            scheduler.advance_by(5)
            assert hass.states.get(DAIKIN).state == "off" and hass.states.get(BOILER).state == "heat"
            _drop(hass, scheduler)
    assert _to(hass, DAIKIN, n).count(HEAT_OFF) == 2


def test_a_drop_during_the_wait_starts_it_over_and_is_still_one_outage():
    coord, hass, scheduler, _ = _taken_over()
    engine = coord.automation_engine
    n = len(hass.action_log)
    with scheduler.installed():
        for _ in range(3):
            _back(hass, scheduler, mode="off")
            scheduler.advance_by(500)
            _drop(hass, scheduler)
            scheduler.advance_by(200)
            assert engine.climate_entity == BOILER
            assert coord.sources.outage_view()["state"] == "taken_over"
        assert _to(hass, BOILER, n) == []  # never stopped or started
        assert _takeover_notices(hass, n) == [] and _back_notices(hass, n) == []
        _back(hass, scheduler, mode="off")
        scheduler.advance_by(590)
        assert engine.climate_entity == BOILER
        scheduler.advance_by(15)
    assert engine.climate_entity == DAIKIN
    assert len(_back_notices(hass, n)) == 1


def test_zero_switches_back_at_once_with_the_notice():
    coord, hass, scheduler, _ = _taken_over(0)
    n = len(hass.action_log)
    with scheduler.installed():
        _back(hass, scheduler, mode="off")
        scheduler.advance_by(5)
    assert coord.automation_engine.climate_entity == DAIKIN
    assert hass.states.get(BOILER).state == "off"
    assert len(_back_notices(hass, n)) == 1


def test_the_boiler_dropping_out_during_the_wait_hands_the_job_over_at_once():
    coord, hass, scheduler, _ = _taken_over()
    n = len(hass.action_log)
    with scheduler.installed():
        _back(hass, scheduler, mode="off")
        scheduler.advance_by(60)
        _drop(hass, scheduler, BOILER)
        scheduler.advance_by(2)
        assert coord.automation_engine.climate_entity == DAIKIN and hass.states.get(DAIKIN).state == "heat"
        scheduler.advance_by(900)  # nothing left over from the wait
    assert len(_back_notices(hass, n)) == 1


@pytest.mark.parametrize(("picked", "lead", "told"), [("second", BOILER, 0), ("both", DAIKIN, 1)])
def test_picking_a_heat_source_ends_the_wait(picked, lead, told):
    coord, hass, scheduler, _ = _taken_over()
    n = len(hass.action_log)
    with scheduler.installed():
        _back(hass, scheduler, mode="off")
        scheduler.advance_by(60)
        assert coord.sources.apply_heat_source(picked) is True
        scheduler.advance_by(5)
        assert coord.automation_engine.climate_entity == lead and hass.states.get(BOILER).state == "heat"
        assert hass.states.get(DAIKIN).state == ("heat" if picked == "both" else "off")
        assert coord.sources.outage_view() is None
        scheduler.advance_by(900)
    assert len(_back_notices(hass, n)) == told  # "it has its job back" is only said when it does


def test_no_wait_when_the_boiler_never_took_over():
    coord, hass, scheduler, _ = _zone()
    coord.config["backup_takeover"] = "never"
    _heating(coord, hass, scheduler)
    n = len(hass.action_log)
    with scheduler.installed():
        _drop(hass, scheduler)
        scheduler.advance_by(130)
        assert _to(hass, BOILER, n) == []
        _back(hass, scheduler, mode="off")
        scheduler.advance_by(5)
    assert coord.automation_engine.climate_entity == DAIKIN and hass.states.get(DAIKIN).state == "heat"
    assert not coord.sources.switch_back.waiting
    assert len(_back_notices(hass, n)) == 1  # at the return, as before


def test_with_both_the_returned_daikin_joins_at_once():
    coord, hass, scheduler, _ = _zone(selection="both")
    _heating(coord, hass, scheduler)
    with scheduler.installed():
        _drop(hass, scheduler)
        scheduler.advance_by(130)
        assert coord.automation_engine.climate_entity == BOILER
        _back(hass, scheduler, mode="off")
        scheduler.advance_by(5)
    assert hass.states.get(DAIKIN).state == "heat" and hass.states.get(BOILER).state == "heat"
    assert not coord.sources.switch_back.waiting


def test_a_job_the_boiler_cannot_do_goes_to_the_returned_daikin_at_once():
    coord, hass, scheduler, _ = _taken_over()
    engine = coord.automation_engine
    with scheduler.installed():
        _back(hass, scheduler, mode="off")
        scheduler.advance_by(60)
        asyncio.run(engine._set_temperature(75.0, reason="t", mode="cool"))
        scheduler.advance_by(2)
        assert engine.climate_entity == DAIKIN and hass.states.get(DAIKIN).state == "cool"
        assert hass.states.get(BOILER).state == "off"


def test_a_daikin_set_to_off_while_nobody_is_home_gets_no_job_and_no_notice():
    """Issue #1985: the household left during the wait and the Daikin is set to Off when away."""
    coord, hass, scheduler, _ = _taken_over()
    router = coord.automation_engine.source_router
    n = len(hass.action_log)
    with scheduler.installed():
        _back(hass, scheduler, mode="off")
        coord.automation_engine.sync_away_off_holds = lambda: False  # keep the hold set here
        router.set_hold(sr.SourceHold(DAIKIN, sr.HOLD_AWAY_OFF))
        scheduler.advance_by(605)
    assert coord.automation_engine.climate_entity == BOILER and hass.states.get(BOILER).state == "heat"
    assert _back_notices(hass, n) == [] and not coord.sources.switch_back.waiting


def test_thermostats_still_loading_after_a_restart_do_not_start_a_wait():
    coord, hass, scheduler, _ = _taken_over()
    coord.sources.outage_notices.clear()
    coord._startup_coalesce_active = True
    with scheduler.installed():
        _back(hass, scheduler, mode="off")
    assert not coord.sources.switch_back.waiting


def test_next_automation_says_when_it_switches_back():
    coord, hass, scheduler, _ = _taken_over()
    with scheduler.installed():
        _back(hass, scheduler, mode="off")
        scheduler.advance_by(60)
        now = scheduler.now()
        at, name = coord.sources.takeover_at(now)
        assert name == coord.automation_engine._source_name(DAIKIN)
        assert (at - coord.sources.switch_back._since).total_seconds() == 600
        action, _time = coord._compute_next_automation_action(
            SimpleNamespace(day_type="cold", hvac_mode="heat", pre_condition=False, windows_recommended=False)
        )
        assert action.code == "heat_source_takeover"
        assert not coord._compute_automation_status().code.startswith("heat_source")  # heating as usual
        view = coord.sources.outage_view()
        assert (view["source"], view["other"], view["state"]) == (DAIKIN, BOILER, "switching_back")
        assert view["switches_back_at"] == at.isoformat()
        assert coord.sources.outage_debug()["holds"][0]["reason"] == sr.HOLD_SWITCH_BACK


def test_a_changed_wait_counts_the_time_already_waited():
    coord, hass, scheduler, _ = _taken_over()
    with scheduler.installed():
        assert coord.sources.switch_back.apply_setting({}) is False  # unchanged
        _back(hass, scheduler, mode="off")
        scheduler.advance_by(200)
        assert coord.sources.switch_back.apply_setting({"switch_back_delay_seconds": 300}) is True
        scheduler.advance_by(90)
        assert coord.automation_engine.climate_entity == BOILER
        scheduler.advance_by(15)
        assert coord.automation_engine.climate_entity == DAIKIN
        assert coord.sources.switch_back.apply_setting({}) is True  # removed: the default again
    assert "switch_back_delay_seconds" not in coord.config


def test_unload_ends_the_wait():
    coord, hass, scheduler, _ = _taken_over()
    n = len(hass.action_log)
    with scheduler.installed():
        _back(hass, scheduler, mode="off")
        coord.sources.switch_back.cancel()
        scheduler.advance_by(900)
        assert coord.sources.switch_back.next_step(scheduler.now()) is None
        asyncio.run(coord.sources.switch_back.async_finish("late"))  # nothing waits: nothing happens
        coord.sources.switch_back.selection_changed("both")
    assert _back_notices(hass, n) == []


@pytest.mark.parametrize(
    ("stored", "expected"),
    [(None, 600), (0, 0), (300, 300), (99999, 3600), (-1, 600), ("x", 600), (float("nan"), 600)],
)
def test_the_wait_is_read_within_its_limits(stored, expected):
    assert switch_back_delay_s({"switch_back_delay_seconds": stored}) == expected


def test_configure_shows_minutes_and_stores_seconds():
    key = "switch_back_delay_seconds"
    flow, _ = _options(dict(_CORE))
    assert _field(asyncio.run(flow.async_step_core(None)), key) is None  # one thermostat: not shown
    base = {**_CORE, "second_climate_entity": BOILER}
    flow, _ = _options(base)
    assert _field(asyncio.run(flow.async_step_core(None)), key).default() == 10
    flow, _ = _options({**base, key: 0})
    assert _field(asyncio.run(flow.async_step_core(None)), key).default() == 0
    flow, captured = _options(base)
    asyncio.run(flow.async_step_core({**base, key: 0}))
    assert captured["data"][key] == 0
    flow, captured = _options({**base, key: 1200})
    asyncio.run(flow.async_step_core(dict(_CORE)))
    assert key not in captured["data"]  # goes with the extra thermostat


def test_the_boiler_modes_limit_the_hold():
    coord, hass, scheduler, _ = _taken_over()
    with scheduler.installed():
        _back(hass, scheduler, mode="off")
    hold = coord.automation_engine.source_router.hold(DAIKIN, sr.HOLD_SWITCH_BACK)
    assert hold.modes == frozenset(BOILER_MODES)
