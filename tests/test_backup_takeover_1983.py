"""Issue #1983 (PR B): the backup takeover waits the whole delay, also after a restart (the strict wait).

Occupant story (Sergio, #1983): a Daikin split (in use, the zone's main thermostat) and a pellet boiler on its own
thermostat heat the same living room. Before #1983, when the Daikin dropped off Wi-Fi for 40 seconds and a 30-minute
cycle ran meanwhile, the cycle's command went straight to the boiler: it started, burned pellets and no one was told
(the 2-minute confirmation found nothing left to change). After a restart with the Daikin offline the boiler got the
job at once. Now (owner decision): the boiler stays off until the Daikin has been silent for the zone's whole
**Backup takeover delay** (2 minutes by default, 1-60), with no exception, also after a restart. Commands keep going
to the Daikin meanwhile, which drops them, exactly as a one-thermostat zone's offline thermostat would. When the wait
ends the boiler takes the job and the household is told once; when the Daikin has been back for the wait before
switching back it gets the job back (``test_source_switch_back_1983.py``).

Real coordinator and engine on FakeHass, FakeScheduler time.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

import pytest  # noqa: E402

from custom_components.climate_advisor import source_router as sr  # noqa: E402
from tools.sim_harness.build_coordinator import build_headless_coordinator  # noqa: E402

NOW = datetime(2026, 12, 22, 7, 0, tzinfo=UTC)
DAIKIN = "climate.daikin"  # the main thermostat (in use)
BOILER = "climate.boiler"  # the second thermostat (the backup)
SPLIT_MODES = ["off", "heat", "cool", "heat_cool", "dry", "fan_only"]
BOILER_MODES = ["off", "heat", "auto"]
_CFG = {"fan_mode": "disabled", "second_climate_entity": BOILER, "manual_grace_seconds": 1800}


def _zone(*, selection: str | None = None, delay_s: int | None = None, boiler: str = "off", daikin: str = "off"):
    cfg = dict(_CFG)
    if selection:
        cfg["heat_source"] = selection
    if delay_s is not None:
        cfg["backup_takeover_delay_seconds"] = delay_s
    coord, hass, scheduler, events = build_headless_coordinator(
        config=cfg,
        climate_entity=DAIKIN,
        climate_state=daikin,
        climate_attributes={"current_temperature": 66.0, "hvac_modes": SPLIT_MODES, "temperature": 68.0},
        start_time=NOW,
        skip_startup_coalesce=True,
    )
    with scheduler.installed():
        hass.states.async_set(BOILER, boiler, {"current_temperature": 66.0, "hvac_modes": BOILER_MODES})
        scheduler.advance_by(1)
    return coord, hass, scheduler, events


def _to(hass, entity: str, start: int = 0) -> list[tuple[str, str | None, float | None]]:
    """The climate commands sent to ``entity`` since ``start``."""
    return [
        (a["service"], a["data"].get("hvac_mode"), a["data"].get("temperature"))
        for a in hass.action_log[start:]
        if a["domain"] == "climate" and a["data"].get("entity_id") == entity
    ]


def _takeover_notices(hass, start: int = 0) -> list[dict]:
    return [
        a
        for a in hass.action_log[start:]
        if a["domain"] == "notify" and a["service"] != "send_email" and "until it is back" in a["data"]["message"]
    ]


def _heating(coord, hass, scheduler) -> None:
    with scheduler.installed():
        asyncio.run(coord.automation_engine._set_temperature(69.0, reason="t", mode="heat"))
        scheduler.advance_by(1)
    assert hass.states.get(DAIKIN).state == "heat"
    assert coord.automation_engine.climate_entity == DAIKIN


def _drop(hass, scheduler, entity: str = DAIKIN) -> None:
    hass.states.async_set(entity, "unavailable", {})
    scheduler.advance_by(1)


def _back(hass, scheduler, entity: str = DAIKIN, mode: str = "heat") -> None:
    modes = SPLIT_MODES if entity == DAIKIN else BOILER_MODES
    hass.states.async_set(entity, mode, {"current_temperature": 66.0, "hvac_modes": modes, "temperature": 69.0})
    scheduler.advance_by(1)


# ------------------------------------------------------------------------------------------------- the hole closed


def test_a_command_during_the_wait_lands_on_the_silent_thermostat():
    coord, hass, scheduler, _ = _zone()
    _heating(coord, hass, scheduler)
    engine = coord.automation_engine
    n = len(hass.action_log)
    with scheduler.installed():
        _drop(hass, scheduler)
        hold = engine.source_router.hold(BOILER, sr.HOLD_TAKEOVER)
        assert hold is not None and hold.stands_in_for == DAIKIN  # held at once
        scheduler.advance_by(29)
        # the 30-minute cycle's command, 30 s into the outage
        asyncio.run(engine._set_temperature(70.0, reason="cycle", mode="heat"))
        asyncio.run(engine._set_hvac_mode("heat", reason="cycle"))
        scheduler.advance_by(1)
        assert engine.climate_entity == DAIKIN
    assert _to(hass, BOILER, n) == []  # nothing reaches the boiler
    assert any(c[0] == "set_temperature" for c in _to(hass, DAIKIN, n))  # the Daikin got it (and drops it offline)
    assert hass.states.get(BOILER).state == "off"
    assert _takeover_notices(hass, n) == []


def test_back_within_the_wait_sends_nothing_to_the_backup():
    coord, hass, scheduler, events = _zone()
    _heating(coord, hass, scheduler)
    n, m = len(hass.action_log), len(events)
    with scheduler.installed():
        _drop(hass, scheduler)
        scheduler.advance_by(40)
        _back(hass, scheduler)
        assert coord.automation_engine.source_router.holds() == ()
        assert coord.sources._failover_unsubs == {}
        scheduler.advance_by(300)
    assert _to(hass, BOILER, n) == []
    assert _takeover_notices(hass, n) == []
    assert coord.automation_engine.climate_entity == DAIKIN
    assert not [e for e in events[m:] if "heat_source" in e[0]]


def test_after_the_wait_the_backup_takes_over_and_the_user_is_told_once():
    coord, hass, scheduler, _ = _zone()
    _heating(coord, hass, scheduler)
    engine = coord.automation_engine
    n = len(hass.action_log)
    with scheduler.installed():
        _drop(hass, scheduler)
        scheduler.advance_by(117)
        assert engine.climate_entity == DAIKIN and _to(hass, BOILER, n) == []  # 118 s: still waiting
        scheduler.advance_by(5)
        assert engine.climate_entity == BOILER  # 123 s: the wait is over
        assert engine.source_router.holds() == ()
    assert hass.states.get(BOILER).state == "heat"
    assert ("set_temperature", "heat", 69.0) in _to(hass, BOILER, n)  # the carried target
    notes = _takeover_notices(hass, n)
    assert len(notes) == 1 and DAIKIN in notes[0]["data"]["message"] and BOILER in notes[0]["data"]["message"]
    # The Daikin is back: it takes the job back and the boiler is turned off once
    k = len(hass.action_log)
    with scheduler.installed():
        _back(hass, scheduler, mode="off")
        scheduler.advance_by(605)
    assert engine.climate_entity == DAIKIN
    assert _to(hass, BOILER, k).count(("set_hvac_mode", "off", None)) == 1
    assert hass.states.get(BOILER).state == "off"
    assert coord.sources.outage_notices == {}


def test_the_notice_is_sent_once_per_outage_and_again_for_the_next():
    coord, hass, scheduler, _ = _zone()
    _heating(coord, hass, scheduler)
    n = len(hass.action_log)
    with scheduler.installed():
        _drop(hass, scheduler)
        scheduler.advance_by(130)
        asyncio.run(coord.sources._failover_check(DAIKIN)(None))  # a second run of the check: no new notice
        scheduler.advance_by(5)
        assert len(_takeover_notices(hass, n)) == 1
        _back(hass, scheduler)
        scheduler.advance_by(605)
        _drop(hass, scheduler)
        scheduler.advance_by(130)
    assert len(_takeover_notices(hass, n)) == 2


def test_the_wait_follows_the_configured_delay():
    coord, hass, scheduler, _ = _zone(delay_s=600)
    _heating(coord, hass, scheduler)
    engine = coord.automation_engine
    with scheduler.installed():
        _drop(hass, scheduler)
        scheduler.advance_by(300)
        assert engine.climate_entity == DAIKIN  # the old fixed 2 minutes are long gone: still held
        scheduler.advance_by(305)
    assert engine.climate_entity == BOILER


@pytest.mark.parametrize(("stored", "expected"), [(None, 120.0), (30, 60.0), (7200, 3600.0), ("x", 120.0), (-5, 120.0)])
def test_the_delay_is_read_within_its_limits(stored, expected):
    coord, _hass, _scheduler, _ = _zone()
    if stored is not None:
        coord.config["backup_takeover_delay_seconds"] = stored
    assert coord.sources.backup_delay_s() == expected


def test_each_new_outage_restarts_the_wait():
    coord, hass, scheduler, _ = _zone()
    _heating(coord, hass, scheduler)
    engine = coord.automation_engine
    n = len(hass.action_log)
    with scheduler.installed():
        for _ in range(3):  # flapping: out 100 s, back, out again
            _drop(hass, scheduler)
            scheduler.advance_by(100)
            _back(hass, scheduler)
        _drop(hass, scheduler)
        scheduler.advance_by(100)
        assert engine.climate_entity == DAIKIN
        assert _to(hass, BOILER, n) == []
        scheduler.advance_by(25)
    assert engine.climate_entity == BOILER


# ------------------------------------------------------------------------------------------------------ restart


def test_a_restart_with_the_thermostat_offline_waits_too():
    coord, hass, scheduler, _ = _zone(daikin="unavailable")
    engine = coord.automation_engine
    router = engine.source_router
    hold = router.hold(BOILER, sr.HOLD_TAKEOVER)
    assert hold is not None and hold.stands_in_for == DAIKIN  # held from setup
    assert DAIKIN in coord.sources._failover_unsubs
    n = len(hass.action_log)
    with scheduler.installed():
        asyncio.run(coord.sources.async_reroute("start"))  # the startup re-route honours the hold
        asyncio.run(engine._set_temperature(69.0, reason="the day's plan", mode="heat"))
        scheduler.advance_by(60)
        assert engine.climate_entity == DAIKIN
        assert _to(hass, BOILER, n) == []
        scheduler.advance_by(70)
    assert engine.climate_entity == BOILER
    assert hass.states.get(BOILER).state == "heat"
    assert len(_takeover_notices(hass, n)) == 1


def test_a_thermostat_with_no_state_at_start_holds_the_backup_until_it_reports():
    coord, hass, scheduler, _ = _zone()
    router = coord.automation_engine.source_router
    with scheduler.installed():
        hass.states._states.pop(DAIKIN, None)  # the Daikin's integration has not loaded yet
        router.lead = None
        coord.sources._arm_outages_at_start()
        assert router.hold(BOILER, sr.HOLD_TAKEOVER) is not None
        n = len(hass.action_log)
        # the Daikin's integration loads later and reports for the first time: the hold and the wait end
        hass.states.async_set(DAIKIN, "off", {"hvac_modes": SPLIT_MODES, "current_temperature": 66.0})
        scheduler.advance_by(200)
    assert router.holds() == () and coord.sources._failover_unsubs == {}
    assert _to(hass, BOILER, n) == []


def test_a_backup_already_running_at_start_is_not_held():
    coord, hass, scheduler, _ = _zone(daikin="unavailable", boiler="heat")
    router = coord.automation_engine.source_router
    router.clear_hold(BOILER, sr.HOLD_TAKEOVER)
    coord.sources._cancel_failover()
    coord.sources._arm_outages_at_start()  # setup again, now that the boiler shows Heat
    assert router.holds() == ()
    assert coord.sources._failover_unsubs == {}
    n = len(hass.action_log)
    with scheduler.installed():
        asyncio.run(coord.sources.async_reroute("start"))
        scheduler.advance_by(5)
    assert ("set_hvac_mode", "off", None) not in _to(hass, BOILER, n)  # a running boiler is not stopped
    assert hass.states.get(BOILER).state == "heat"


# --------------------------------------------------------------------------------------------- changes meanwhile


def test_choosing_the_backup_explicitly_runs_it_at_once():
    for choice in ("second", "both"):
        coord, hass, scheduler, _ = _zone()
        _heating(coord, hass, scheduler)
        engine = coord.automation_engine
        with scheduler.installed():
            _drop(hass, scheduler)
            scheduler.advance_by(10)
            assert coord.sources.apply_heat_source(choice) is True
            scheduler.advance_by(5)
        assert BOILER in engine.source_router.active, choice
        assert hass.states.get(BOILER).state == "heat", choice


def test_both_has_no_hold():
    coord, hass, scheduler, _ = _zone(selection="both")
    _heating(coord, hass, scheduler)
    assert hass.states.get(BOILER).state == "heat"
    with scheduler.installed():
        _drop(hass, scheduler)
        assert coord.automation_engine.source_router.holds() == ()
        scheduler.advance_by(200)
    assert hass.states.get(BOILER).state == "heat"  # the source still responding keeps running


def test_the_selected_second_source_going_out_holds_the_main_one():
    coord, hass, scheduler, _ = _zone(selection="second")
    _heating_second = coord.automation_engine
    with scheduler.installed():
        asyncio.run(_heating_second._set_temperature(69.0, reason="t", mode="heat"))
        scheduler.advance_by(1)
        assert _heating_second.climate_entity == BOILER
        n = len(hass.action_log)
        _drop(hass, scheduler, BOILER)
        assert _heating_second.source_router.hold(DAIKIN, sr.HOLD_TAKEOVER) is not None
        asyncio.run(_heating_second._set_temperature(70.0, reason="cycle", mode="heat"))
        scheduler.advance_by(60)
        assert _to(hass, DAIKIN, n) == []
        scheduler.advance_by(70)
    assert _heating_second.climate_entity == DAIKIN and hass.states.get(DAIKIN).state == "heat"


def test_the_source_not_in_use_going_out_re_routes_at_once_as_before():
    coord, hass, scheduler, _ = _zone()
    _heating(coord, hass, scheduler)
    with scheduler.installed():
        _drop(hass, scheduler, BOILER)
        assert coord.automation_engine.source_router.holds() == ()
        assert coord.sources._failover_unsubs == {}
    assert coord.automation_engine.climate_entity == DAIKIN


def test_a_delay_change_mid_wait_re_arms_for_the_time_left():
    coord, hass, scheduler, _ = _zone(delay_s=600)
    _heating(coord, hass, scheduler)
    engine = coord.automation_engine
    with scheduler.installed():
        _drop(hass, scheduler)
        scheduler.advance_by(100)
        assert coord.sources.apply_backup_takeover({"backup_takeover_delay_seconds": 180}) is True
        assert coord.sources.apply_backup_takeover({"backup_takeover_delay_seconds": 180}) is False  # unchanged
        scheduler.advance_by(75)
        assert engine.climate_entity == DAIKIN  # 176 s of 180
        scheduler.advance_by(10)
        assert engine.climate_entity == BOILER
    # a shorter delay that has already passed lets the backup take over now
    coord, hass, scheduler, _ = _zone(delay_s=600)
    _heating(coord, hass, scheduler)
    with scheduler.installed():
        _drop(hass, scheduler)
        scheduler.advance_by(200)
        coord.sources.apply_backup_takeover({"backup_takeover_delay_seconds": 60})
        scheduler.advance_by(2)
    assert coord.automation_engine.climate_entity == BOILER


def test_clearing_the_delay_returns_to_the_default():
    coord, _hass, _scheduler, _ = _zone(delay_s=600)
    assert coord.sources.apply_backup_takeover({}) is True
    assert "backup_takeover_delay_seconds" not in coord.config and coord.sources.backup_delay_s() == 120.0


def test_a_failing_re_arm_never_breaks_the_settings_save(monkeypatch):
    coord, hass, scheduler, _ = _zone()
    _heating(coord, hass, scheduler)
    with scheduler.installed():
        _drop(hass, scheduler)

        def boom(*_a, **_k):
            raise RuntimeError("timer")

        monkeypatch.setattr(coord.sources, "_arm_failover", boom)
        assert coord.sources.apply_backup_takeover({"backup_takeover_delay_seconds": 300}) is True


def test_apply_backup_takeover_without_a_config_dict_does_nothing():
    coord, _hass, _scheduler, _ = _zone()
    coord.config = None
    assert coord.sources.apply_backup_takeover({"backup_takeover_delay_seconds": 300}) is False


def test_observe_only_sends_nothing():
    coord, hass, scheduler, _ = _zone()
    _heating(coord, hass, scheduler)
    engine = coord.automation_engine
    engine.dry_run = True
    n = len(hass.action_log)
    with scheduler.installed():
        _drop(hass, scheduler)
        assert engine.source_router.hold(BOILER, sr.HOLD_TAKEOVER) is not None  # the decisions still run
        scheduler.advance_by(130)
        assert engine.source_router.holds() == ()
    assert _to(hass, BOILER, n) == []  # nothing sent to a thermostat


def test_when_the_backup_is_out_too_nothing_is_claimed():
    coord, hass, scheduler, _ = _zone()
    _heating(coord, hass, scheduler)
    n = len(hass.action_log)
    with scheduler.installed():
        _drop(hass, scheduler)
        _drop(hass, scheduler, BOILER)
        scheduler.advance_by(130)
    assert _takeover_notices(hass, n) == []


def test_a_one_thermostat_zone_is_untouched():
    coord, hass, scheduler, _ = build_headless_coordinator(
        config={"fan_mode": "disabled"}, climate_entity=DAIKIN, start_time=NOW, skip_startup_coalesce=True
    )
    assert coord.sources.router is None
    coord.sources._arm_outages_at_start()
    with scheduler.installed():
        hass.states.async_set(DAIKIN, "unavailable", {})
        scheduler.advance_by(200)
    assert coord.sources._failover_unsubs == {} and coord.sources._takeover_hold_for(DAIKIN) is None
    assert coord.sources._hold_backup_for(DAIKIN, NOW) is False


def test_two_zones_hold_only_their_own_backup():
    a = _zone()
    b, hb, sb, _ = build_headless_coordinator(
        config={**_CFG, "second_climate_entity": "climate.zone2_boiler"},
        climate_entity="climate.zone2_daikin",
        climate_attributes={"hvac_modes": SPLIT_MODES},
        start_time=NOW,
        skip_startup_coalesce=True,
    )
    with sb.installed():
        hb.states.async_set("climate.zone2_boiler", "off", {"hvac_modes": BOILER_MODES})
        sb.advance_by(1)
    coord, hass, scheduler, _ = a
    _heating(coord, hass, scheduler)
    with scheduler.installed():
        _drop(hass, scheduler)
    assert coord.automation_engine.source_router.holds() != ()
    assert b.automation_engine.source_router.holds() == ()


# ------------------------------------------------------------------------------------------------------ settings


def test_the_update_listener_applies_a_saved_delay():
    from custom_components.climate_advisor import _async_apply_schedule_times

    coordinator = MagicMock()
    entry = SimpleNamespace(data={"backup_takeover_delay_seconds": 300}, runtime_data=coordinator)
    asyncio.run(_async_apply_schedule_times(MagicMock(), entry))
    coordinator.sources.apply_backup_takeover.assert_called_once_with(entry.data)


def test_the_delay_alone_is_a_live_setting():
    from custom_components.climate_advisor.config_flow import LIVE_SETTING_KEYS

    assert "backup_takeover_delay_seconds" in LIVE_SETTING_KEYS


_CORE = {
    "zone_name": "House",
    "weather_entity": "weather.home",
    "climate_entity": DAIKIN,
    "temp_unit": "fahrenheit",
    "notify_service": "notify.notify",
}


def _options(entry_data: dict):
    from tests.test_config_flow import _make_options_flow

    flow, captured = _make_options_flow(entry_data)
    flow.config_entry.title = "House"
    flow.config_entry.unique_id = DAIKIN
    flow.config_entry.entry_id = "z1"
    flow.hass.config_entries.async_entries.return_value = []
    return flow, captured


def _field(result, key: str):
    for marker in result["data_schema"].schema:
        if str(marker) == key:
            return marker
    return None


def test_core_shows_the_delay_only_with_a_second_thermostat_in_minutes():
    flow, _ = _options(dict(_CORE))
    assert _field(asyncio.run(flow.async_step_core(None)), "backup_takeover_delay_seconds") is None
    flow, _ = _options({**_CORE, "second_climate_entity": BOILER})
    marker = _field(asyncio.run(flow.async_step_core(None)), "backup_takeover_delay_seconds")
    assert marker is not None and marker.default() == 2  # minutes
    flow, _ = _options({**_CORE, "second_climate_entity": BOILER, "backup_takeover_delay_seconds": 900})
    assert _field(asyncio.run(flow.async_step_core(None)), "backup_takeover_delay_seconds").default() == 15


@pytest.mark.parametrize(("stored", "minutes"), [("bad", 2), (10, 1), (99999, 60)])
def test_core_shows_an_odd_stored_delay_within_the_form_limits(stored, minutes):
    flow, _ = _options({**_CORE, "second_climate_entity": BOILER, "backup_takeover_delay_seconds": stored})
    assert _field(asyncio.run(flow.async_step_core(None)), "backup_takeover_delay_seconds").default() == minutes


def test_core_saves_the_delay_in_seconds():
    flow, captured = _options({**_CORE, "second_climate_entity": BOILER})
    asyncio.run(flow.async_step_core({**_CORE, "second_climate_entity": BOILER, "backup_takeover_delay_seconds": 5}))
    assert captured["data"]["backup_takeover_delay_seconds"] == 300


def test_core_drops_the_delay_with_the_second_thermostat():
    flow, captured = _options(
        {**_CORE, "second_climate_entity": BOILER, "heat_source": "main", "backup_takeover_delay_seconds": 300}
    )
    asyncio.run(flow.async_step_core(dict(_CORE)))
    assert "backup_takeover_delay_seconds" not in captured["data"]


def test_a_reshown_core_form_keeps_the_typed_minutes():
    flow, _ = _options({**_CORE, "second_climate_entity": BOILER})
    flow.hass.config_entries.async_entries.return_value = [
        SimpleNamespace(entry_id="z2", unique_id="climate.x", data={"climate_entity": "climate.x"})
    ]
    result = asyncio.run(
        flow.async_step_core({**_CORE, "second_climate_entity": "climate.x", "backup_takeover_delay_seconds": 7})
    )
    assert result["errors"]  # another zone's thermostat: the form is shown again
    assert _field(result, "backup_takeover_delay_seconds").default() == 7


def test_the_settings_save_logs_the_backup_takeover_as_live(caplog):
    import logging

    from custom_components.climate_advisor.config_flow import commit_zone_settings

    hass = MagicMock()
    entry = SimpleNamespace(data={"backup_takeover_delay_seconds": 120}, entry_id="z1")
    with caplog.at_level(logging.INFO):
        commit_zone_settings(hass, entry, {"backup_takeover_delay_seconds": 300})
    assert "backup takeover" in caplog.text and "without a reload" in caplog.text


def test_the_failover_check_without_a_router_or_after_recovery_does_nothing():
    coord, hass, scheduler, _ = _zone()
    coord.sources.async_reroute = AsyncMock(return_value=True)
    with scheduler.installed():
        asyncio.run(coord.sources._failover_check(DAIKIN)(None))  # the Daikin responds: nothing
    coord.sources.async_reroute.assert_not_called()
    coord.automation_engine.__dict__["_source_router"] = None
    with scheduler.installed():
        asyncio.run(coord.sources._async_authorize_takeover(DAIKIN, cause="wait_over"))
    assert coord.sources._hold_backup_for(DAIKIN, NOW) is False
    assert coord.sources._note_availability(SimpleNamespace(data={"entity_id": DAIKIN})) == []


def test_a_router_already_planned_during_setup_is_re_planned_with_the_start_hold():
    # A read during setup can make the router plan from the live states before the start holds are set; the boiler
    # then led. The start hold re-plans it so the silent Daikin leads again, and nothing is sent.
    coord, hass, scheduler, _ = _zone(daikin="unavailable")
    engine = coord.automation_engine
    router = engine.source_router
    router.clear_hold(BOILER, sr.HOLD_TAKEOVER)
    coord.sources._cancel_failover()
    router.initialize("main", engine._source_views(router))
    assert router.lead == BOILER
    n = len(hass.action_log)
    coord.sources._arm_outages_at_start()
    assert router.lead == DAIKIN and router.hold(BOILER, sr.HOLD_TAKEOVER) is not None
    assert hass.action_log[n:] == []


def test_no_hold_when_the_backup_already_runs_or_does_not_stand_in():
    coord, hass, scheduler, _ = _zone()
    router = coord.automation_engine.source_router
    router.active, router.lead = (BOILER,), BOILER  # the boiler already does the job (e.g. cooling routed to it)
    assert coord.sources._hold_backup_for(DAIKIN, NOW) is False
    router.active = ()  # Off job, the boiler leads: nothing to stand in for
    assert coord.sources._hold_backup_for(DAIKIN, NOW) is False
    assert router.holds() == ()
    other = SimpleNamespace(data={"entity_id": "climate.elsewhere", "old_state": None, "new_state": None})
    assert coord.sources._note_availability(other) == []


def test_a_thermostat_first_reporting_unavailable_changes_nothing_and_one_notice_per_outage():
    coord, hass, scheduler, _ = _zone()
    coord.sources.async_reroute = AsyncMock(return_value=True)
    event = SimpleNamespace(
        data={"entity_id": DAIKIN, "old_state": None, "new_state": SimpleNamespace(state="unavailable")}
    )
    with scheduler.installed():
        asyncio.run(coord.sources._async_availability_changed(event))
        n = len(hass.action_log)
        coord.sources._notify_takeover_once(DAIKIN, BOILER)
        coord.sources._notify_takeover_once(DAIKIN, BOILER)
        scheduler.advance_by(5)
    coord.sources.async_reroute.assert_not_called()
    assert coord.sources._failover_unsubs == {}
    assert len(_takeover_notices(hass, n)) == 1
