"""The fan's paths that neither a simulator scenario nor an older test runs, pinned as they are today.

Written before the fan's code moved out of the engine. They pin what is sent, armed and recorded.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from custom_components.climate_advisor.automation import AutomationEngine
from custom_components.climate_advisor.fan_owner import FanCommandResult
from tests.helpers.fan_home import MAIN, SECOND, START, WHF, Home, own_fan

BLOWER = ("climate", "set_fan_mode", MAIN)

# ---- the minimum-runtime cycle


def test_the_cycle_runs_the_fan_then_stops_it_then_runs_it_again(monkeypatch):
    home = Home(monkeypatch, fan_min_runtime_per_hour=20)
    home.run(home.engine.fan_owner._cycle_on())
    assert home.sent == START
    assert home.engine.fan_owner.min_runtime_active is True
    assert 1200.0 in [d for d, _ in home.timers]
    off = next(i for i, (d, _) in enumerate(home.timers) if d == 1200.0)
    home.now += timedelta(minutes=20)
    home.states[WHF].state = "on"
    home.fire(off)
    assert home.sent[2:] == [("fan", "turn_off", WHF), ("climate", "set_hvac_mode", MAIN)]
    assert home.engine.fan_owner.min_runtime_active is False and home.engine.fan_owner.active is False
    assert home.timers[-1][0] == 2400.0
    home.now += timedelta(minutes=40)
    home.states[WHF].state = "off"
    home.fire()
    assert home.sent[-1] == ("fan", "turn_on", WHF)
    assert home.engine.fan_owner.min_runtime_active is True


def test_the_cycle_waits_while_another_owner_runs_the_fan(monkeypatch):
    home = Home(monkeypatch, fan_min_runtime_per_hour=20)
    own_fan(home.engine)
    home.run(home.engine.fan_owner._cycle_on())
    assert home.sent == [] and home.engine.fan_owner.min_runtime_active is False
    waited = home.timers[-1][0]
    home.engine.fan_owner.active = False
    home.fire()
    assert waited > 0 and home.sent == START


@pytest.mark.parametrize("owner", ["natural ventilation", "window cooling"])
def test_a_run_taken_over_by_ventilation_ends_without_a_stop(monkeypatch, owner):
    home = Home(monkeypatch, fan_mode="hvac_fan", fan_min_runtime_per_hour=20)
    own_fan(home.engine)
    home.engine.fan_owner.min_runtime_active = True
    if owner == "window cooling":
        home.engine.window_cooling.running, home.engine.window_cooling.phase = True, "maintain"
    else:
        home.engine.natural_vent.active = True
    home.run(home.engine.fan_owner._cycle_off())
    assert home.sent == [] and home.engine.fan_owner.active is True
    assert home.engine.fan_owner.min_runtime_active is False
    assert len(home.timers) == 1


def test_observe_only_keeps_the_cycle_running(monkeypatch):
    home = Home(monkeypatch, fan_min_runtime_per_hour=20)
    own_fan(home.engine)
    home.engine.fan_owner.min_runtime_active = True
    home.engine.dry_run = True
    home.run(home.engine.fan_owner._cycle_off())
    assert home.sent == [] and home.engine.fan_owner.min_runtime_active is True and home.engine.fan_owner.active is True


def test_bad_outdoor_air_defers_the_cycle(monkeypatch):
    home = Home(monkeypatch, fan_min_runtime_per_hour=20)
    home.engine.fan_limits.outdoor_air_blocks_fan_start = lambda *, starter: starter == "min_runtime"
    home.run(home.engine.fan_owner._cycle_on())
    assert home.sent == [] and home.engine.fan_owner.min_runtime_active is False
    assert [d for d, _ in home.timers] == [300]
    home.engine.fan_limits.outdoor_air_blocks_fan_start = lambda *, starter: False
    home.elapse(300)
    assert home.sent == START and home.engine.fan_owner.min_runtime_active is True


def test_the_occupants_fan_off_defers_the_cycle_until_its_end(monkeypatch):
    home = Home(monkeypatch, fan_min_runtime_per_hour=20)
    home.engine.fan_owner.off_hold_until = home.now + timedelta(minutes=10)
    home.run(home.engine.fan_owner._cycle_on())
    assert home.sent == [] and [d for d, _ in home.timers] == [605.0]
    home.now += timedelta(seconds=605)
    home.fire()
    assert home.sent == START


# ---- the reconcile


def _reconcile(home: Home, *, running: bool, indoor: float = 78.0, outdoor: float = 65.0, trigger="backstop_30min"):
    home.run(
        home.engine.fan_owner.reconcile(
            indoor=indoor, outdoor=outdoor, thermostat_fan_running=running, any_sensor_open=True, trigger=trigger
        )
    )


def test_a_restart_after_the_occupants_run_ended_drops_it(monkeypatch):
    home = Home(monkeypatch)
    home.engine.fan_owner.pending_override_rearm_end = (home.now - timedelta(minutes=5)).isoformat()
    _reconcile(home, running=False, trigger="ha_restart")
    assert home.engine.fan_owner.pending_override_rearm_end is None
    assert home.engine.fan_owner.override_active is False and home.sent == []


def test_observe_only_records_a_stopped_fan_as_stopped(monkeypatch):
    home = Home(monkeypatch)
    own_fan(home.engine)
    home.engine.fan_owner.pre_fan_hvac_mode = "cool"
    home.engine.dry_run = True
    _reconcile(home, running=False)
    assert home.sent == []
    assert home.engine.fan_owner.active is False and home.engine.fan_owner.on_since is None
    assert home.engine.fan_owner.pre_fan_hvac_mode is None


def test_bad_outdoor_air_leaves_a_foreign_fan_alone(monkeypatch):
    home = Home(monkeypatch)
    home.engine.fan_limits.outdoor_air_blocked = lambda: True
    _reconcile(home, running=True)
    assert home.sent == [] and home.engine.fan_owner.active is False and home.engine.natural_vent.active is False


@pytest.mark.parametrize("outdoor", [65.0, 95.0])  # would be adopted / would be stopped
def test_observe_only_neither_adopts_nor_stops_a_foreign_fan(monkeypatch, outdoor):
    home = Home(monkeypatch)
    home.engine.dry_run = True
    _reconcile(home, running=True, outdoor=outdoor)
    assert home.sent == [] and home.events == [] and home.timers == []
    assert home.engine.fan_owner.active is False and home.engine.natural_vent.active is False


def test_a_fan_worth_running_is_adopted(monkeypatch):
    home = Home(monkeypatch)
    home.engine.natural_vent.close_windows_advised = True
    home.engine.natural_vent._nat_vent_exit_candidate_reason = "x"
    home.engine.natural_vent._nat_vent_exit_candidate_since = home.now
    _reconcile(home, running=True)
    e = home.engine
    assert (e.fan_owner.active, e.natural_vent.active, e.natural_vent.close_windows_advised) == (True, True, False)
    assert (e.natural_vent._nat_vent_exit_candidate_reason, e.natural_vent._nat_vent_exit_candidate_since) == (
        None,
        None,
    )
    assert e.heat_or_cool._comfort_mode_family == "cooling"


def test_a_deferred_stop_reruns_the_reconcile_once(monkeypatch):
    home = Home(monkeypatch)
    calls: list[str] = []
    home.engine.fan_owner._deferred_reconcile = lambda: calls.append("again")
    cancelled: list[str] = []
    home.engine.fan_owner.deferred_reconcile_cancel = lambda: cancelled.append("old")
    home.engine.fan_owner.rate_limited_until = home.now + timedelta(seconds=100)
    home.engine.fan_owner.rate_limited_direction = "deactivate"
    home.engine.fan_owner._arm_deferred_reconcile_retry("test")
    assert cancelled == ["old"] and [d for d, _ in home.timers] == [101.0]
    home.fire()
    assert calls == ["again"] and home.engine.fan_owner.deferred_reconcile_cancel is None
    home.engine.fan_owner._arm_deferred_reconcile_retry("test")
    home.engine._shut_down = True
    home.fire()
    assert calls == ["again"]


# ---- the sender


def test_the_second_step_of_a_forced_start_is_sent_and_a_failure_is_swallowed(monkeypatch):
    home = Home(monkeypatch)
    own_fan(home.engine)
    home.run(home.engine.fan_owner._finish_forced_whf_start(WHF, "fan", "test"))
    assert home.sent == [("fan", "turn_on", WHF)]
    home.engine.hass.services.async_call.side_effect = RuntimeError("offline")
    home.run(home.engine.fan_owner._finish_forced_whf_start(WHF, "fan", "test"))
    assert home.engine.fan_owner.command_pending is False
    home.engine._shut_down = True
    home.engine.hass.services.async_call.side_effect = home._call
    home.run(home.engine.fan_owner._finish_forced_whf_start(WHF, "fan", "test"))
    assert home.sent == [("fan", "turn_on", WHF)]


def test_a_blower_that_cannot_be_stopped_is_never_started(monkeypatch):
    home = Home(monkeypatch, fan_mode="hvac_fan")
    home.states[MAIN].attributes["fan_modes"] = ["on"]
    for _ in range(2):
        home.run(home.engine.fan_owner.activate(reason="test"))
    assert home.sent == [] and home.engine.fan_owner.active is False


def test_a_running_fire_refuses_the_start(monkeypatch):
    home = Home(monkeypatch)
    home.engine.set_fireplace_state(lock=True, circulating=False)
    assert home.run(home.engine.fan_owner.activate(reason="test")) is FanCommandResult.SUPPRESSED
    assert home.sent == [] and home.engine.fan_owner.active is False
    home.engine.set_fireplace_state(lock=False, circulating=False)
    home.run(home.engine.fan_owner.activate(reason="test"))
    assert home.sent == START


def test_observe_only_releases_a_stranded_suppression_without_sending(monkeypatch):
    home = Home(monkeypatch)
    home.engine.fan_owner.pre_fan_hvac_mode = "cool"
    home.engine.dry_run = True
    home.run(home.engine.fan_owner.deactivate(reason="test"))
    assert home.sent == [] and home.engine.fan_owner.pre_fan_hvac_mode is None and home.events == []


# ---- two thermostats


def _two_thermostats(home: Home) -> None:
    home.states[SECOND] = SimpleNamespace(state="heat", attributes={"fan_modes": ["auto", "on"], "fan_mode": "auto"})
    home.engine._send_source_extra = AsyncMock()
    home.router = SimpleNamespace(sources=[MAIN, SECOND], second=SECOND, main=MAIN)


def test_the_other_heating_thermostat_goes_off_with_the_whole_house_fan(monkeypatch):
    home = Home(monkeypatch)
    _two_thermostats(home)
    monkeypatch.setattr(AutomationEngine, "source_router", home.router)
    monkeypatch.setattr(AutomationEngine, "climate_entity", MAIN)
    home.states[MAIN].state = "heat"  # its own off is sent by the suppression itself
    home.run(home.engine.fan_owner._whf_off_other_sources())
    home.engine._send_source_extra.assert_awaited_once_with(
        "set_hvac_mode", {"entity_id": SECOND, "hvac_mode": "off"}, blocking=True
    )


def test_the_blower_is_the_forced_air_thermostats(monkeypatch):
    home = Home(monkeypatch, fan_mode="hvac_fan", heating_system="boiler", second_heating_system="forced_air")
    _two_thermostats(home)
    monkeypatch.setattr(AutomationEngine, "source_router", home.router)
    monkeypatch.setattr(AutomationEngine, "climate_entity", MAIN)
    engine = home.engine
    assert (
        engine.fan_owner.forced_air_thermostat() == SECOND
        and engine.fan_owner.forced_air_thermostat(prefer=SECOND) == SECOND
    )
    assert engine.fan_owner.hvac_fan_thermostat() == SECOND and engine.fan_owner.hvac_fan_session_thermostat() == SECOND
    home.states[MAIN].attributes["fan_mode"] = "on"
    assert engine.fan_owner.hvac_fan_session_thermostat() == MAIN  # after a restart: the one whose blower reads on
    engine.fan_owner._hvac_fan_session_entity = SECOND
    assert engine.fan_owner.hvac_fan_session_thermostat() == SECOND


# ---- a restart


@pytest.mark.parametrize(
    ("saved", "kept"),
    [("garbage", False), ("2026-07-15T20:30:00", True), ("2026-07-15T19:30:00+00:00", False)],
)
def test_the_fan_off_hold_after_a_restart(monkeypatch, saved, kept):
    home = Home(monkeypatch)
    home.engine.fan_owner._restore_fan_off_hold({"fan_off_hold_until": saved})
    assert home.engine.fan_owner.off_hold_until == (datetime(2026, 7, 15, 20, 30, tzinfo=UTC) if kept else None)


def test_what_is_saved_comes_back_as_hints_only(monkeypatch):
    home = Home(monkeypatch)
    own_fan(home.engine)
    e = home.engine
    e.fan_owner.override_active, e.fan_owner.override_time, e.fan_owner.remote_speed = True, "t", "high"
    e.fan_owner.min_runtime_active, e.fan_owner.pre_fan_hvac_mode = True, "cool"
    e.fan_owner.override_until = home.now + timedelta(hours=1)
    saved = e.get_serializable_state()
    assert {k: v for k, v in saved.items() if "fan" in k} == {
        "fan_active": True,
        "fan_off_hold_until": None,
        "fan_override_until": "2026-07-15T21:00:00+00:00",
        "fan_on_since": "2026-07-15T19:00:00+00:00",
        "last_fan_active": None,
        "fan_override_active": True,
        "fan_override_time": "t",
        "fan_remote_timer_hours": None,
        "fan_remote_speed": "high",
        "fan_min_runtime_active": True,
        "pre_fan_hvac_mode": "cool",
    }
    after = Home(monkeypatch).engine
    after.restore_state(saved)
    assert (after.fan_owner.active, after.fan_owner.on_since) == (True, "2026-07-15T19:00:00+00:00")
    assert (after.fan_owner.min_runtime_active, after.fan_owner.pre_fan_hvac_mode) == (True, "cool")
    assert (after.fan_owner.override_active, after.fan_owner.override_time, after.fan_owner.remote_speed) == (
        False,
        None,
        None,
    )


def test_the_result_words(monkeypatch):
    home = Home(monkeypatch)
    assert home.run(home.engine.fan_owner.activate(reason="test")) is FanCommandResult.EXECUTED
    assert home.run(home.engine.fan_owner.activate(reason="test")) is FanCommandResult.ALREADY_IN_STATE


# ---- what may start, and what is only recorded


@pytest.mark.parametrize(
    ("restrict", "mode"), [("heat", "_last_hvac_cooling_active"), ("cool", "_last_hvac_heating_active")]
)
def test_the_blower_starts_when_the_last_run_cannot_be_read(monkeypatch, restrict, mode):
    home = Home(monkeypatch, fan_mode="hvac_fan", hvac_fan_restrict_mode=restrict)
    setattr(home.engine.heat_or_cool, mode, "2026-07-15T19:30:00")
    assert home.run(home.engine.fan_owner.activate(reason="test")) is FanCommandResult.SUPPRESSED
    assert home.sent == []
    setattr(home.engine.heat_or_cool, mode, "garbage")
    assert home.run(home.engine.fan_owner.activate(reason="test")) is FanCommandResult.EXECUTED
    assert home.sent == [BLOWER] and home.data[-1]["fan_mode"] == "on"


def test_a_blower_run_the_thermostat_started_is_recorded_once_and_measured(monkeypatch):
    home = Home(monkeypatch, fan_mode="disabled")
    _reconcile(home, running=True)
    home.now += timedelta(minutes=5)
    _reconcile(home, running=True)
    assert home.events == ["fan_observed_started"]
    home.engine.fan_owner.note_observed_fan_stopped()
    assert home.payloads[-1][0] == "fan_observed_stopped" and home.payloads[-1][1]["duration_minutes"] == 5.0
    assert home.sent == []


def test_a_fire_logs_a_repeated_refusal_once(monkeypatch, caplog):
    home = Home(monkeypatch)
    home.engine.set_fireplace_state(lock=True, circulating=False)
    with caplog.at_level(logging.DEBUG):
        for _ in range(2):
            home.run(home.engine.fan_owner.activate(reason="test"))
    levels = [r.levelname for r in caplog.records if "a fireplace is on" in r.getMessage()]
    assert levels == ["INFO", "DEBUG"]


def test_a_blower_left_on_by_the_old_settings_is_handed_back_once(monkeypatch):
    home = Home(monkeypatch, fan_mode="disabled")
    home.states[MAIN].attributes["fan_mode"] = "on"
    home.engine.fan_owner.release_orphan_fan_pending = True
    for _ in range(2):
        _reconcile(home, running=True)
    assert home.sent == [BLOWER] and home.data[-1]["fan_mode"] == "auto"
    assert ("fan_orphan_released", {"old_fan_mode": "on", "command_sent": "auto"}) in home.payloads


@pytest.mark.parametrize("why", ["already idle", "no idle value", "no thermostat", "observe-only", "unloaded"])
def test_a_blower_that_cannot_be_handed_back_is_left_alone(monkeypatch, why):
    home = Home(monkeypatch, fan_mode="disabled")
    attributes = home.states[MAIN].attributes
    attributes["fan_mode"] = "auto" if why == "already idle" else "on"
    if why == "no idle value":
        attributes["fan_modes"] = ["on"]
    if why == "no thermostat":
        del home.states[MAIN]
    home.engine.dry_run = why == "observe-only"
    home.engine._shut_down = why == "unloaded"
    home.run(home.engine.fan_owner._release_orphaned_hvac_fan())
    told = [("fan_orphan_released", {"old_fan_mode": "on", "command_sent": None, "dry_run": True})]
    assert home.sent == [] and home.payloads == (told if why == "observe-only" else [])


def test_observe_only_logs_what_it_would_do_once_in_half_an_hour(monkeypatch, caplog):
    home = Home(monkeypatch)
    home.engine.dry_run = True
    levels = []
    for reason, wait_s in [("a: 1", 0), ("a: 2", 1799), ("b", 0), ("a: 3", 1)]:
        home.now += timedelta(seconds=wait_s)
        caplog.clear()
        with caplog.at_level(logging.DEBUG):
            assert home.run(home.engine.fan_owner.activate(reason=reason)) is FanCommandResult.DRY_RUN
        levels += [r.levelname for r in caplog.records if "Would activate fan" in r.getMessage()]
    assert levels == ["INFO", "DEBUG", "INFO", "INFO"] and home.sent == []


@pytest.mark.parametrize(
    ("sensors", "window_open", "why"),
    [([], False, "no door/window sensors"), (["a"], True, "is open"), (["a"], False, "unreadable")],
)
def test_the_reason_a_house_is_not_called_sealed(monkeypatch, sensors, window_open, why):
    home = Home(monkeypatch, door_window_sensors=sensors)
    home.engine._any_monitored_sensor_open = lambda: window_open
    assert why in home.engine.whf_safety.unsealed_reason()


# ---- a start or stop that waits for the five-minute floor


def _deferred_start(home: Home) -> None:
    """The fan went on and off again; the start that follows has to wait."""
    home.run(home.engine.fan_owner.activate(reason="first"))
    home.now += timedelta(seconds=301)
    home.states[WHF].state = "on"
    home.run(home.engine.fan_owner.deactivate(reason="first"))
    home.states[WHF].state = "off"
    home.now += timedelta(seconds=60)
    home.sent.clear()
    assert home.run(home.engine.fan_owner.activate(reason="again")) is FanCommandResult.RATE_LIMITED_NEW


def test_a_pause_that_ends_drops_only_the_start_it_was_waiting_for(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    home = Home(monkeypatch)
    engine = home.engine
    _deferred_start(home)
    due = engine.fan_owner.rate_limited_until
    engine.fan_owner.raise_fan_manual_origin_pending("test", "rate_limited")
    assert engine.fan_owner._fan_manual_origin_pending == (due, engine.fan_owner._fan_start_seq)
    engine.fan_owner._fan_start_seq += 1
    engine.fan_owner.raise_fan_manual_origin_pending("test", "rate_limited")  # the same wait keeps its first note
    assert engine.fan_owner._fan_manual_origin_pending == (due, engine.fan_owner._fan_start_seq - 1)
    engine.fan_owner.rate_limited_until = due + timedelta(minutes=5)  # a newer one took its place
    engine.fan_owner.discard_fan_manual_origin_pending("door_pause_ended")
    assert engine.fan_owner._fan_manual_origin_pending is None
    assert engine.fan_owner.rate_limited_until == due + timedelta(minutes=5)
    engine.fan_owner.raise_fan_manual_origin_pending("test", "rate_limited")
    engine.fan_owner.discard_fan_manual_origin_pending("door_pause_ended")
    assert engine.fan_owner.rate_limited_until is None and engine.fan_owner.rate_limited_direction is None
    dropped = [r.getMessage() for r in caplog.records if "pending discarded: reason=door_pause_ended" in r.getMessage()]
    assert [line.split("deferral_record_cleared=")[1].split()[0] for line in dropped] == ["False", "True"]
    engine.fan_owner.raise_fan_manual_origin_pending("test", "rate_limited")
    assert engine.fan_owner._fan_manual_origin_pending is None  # nothing waits, so there is nothing to remember


@pytest.mark.parametrize("direction", ["activate", None])
def test_a_reconcile_retry_without_a_waiting_stop_takes_the_whole_floor(monkeypatch, direction):
    home = Home(monkeypatch)
    home.engine.fan_owner._deferred_reconcile = None
    home.engine.fan_owner._arm_deferred_reconcile_retry("test")
    assert home.timers == []
    home.engine.fan_owner._deferred_reconcile = lambda: None
    home.engine.fan_owner.rate_limited_until = home.now + timedelta(seconds=30)
    home.engine.fan_owner.rate_limited_direction = direction
    home.engine.fan_owner._arm_deferred_reconcile_retry("test")
    assert [d for d, _ in home.timers] == [301.0]


def test_a_cycle_held_off_by_an_end_time_it_cannot_subtract_retries_in_five_minutes(monkeypatch):
    class NoSubtraction(datetime):
        def __sub__(self, _other):
            raise TypeError

    home = Home(monkeypatch, fan_min_runtime_per_hour=20)
    home.engine.fan_owner.off_hold_until = NoSubtraction(2026, 7, 15, 21, 0, tzinfo=UTC)
    home.run(home.engine.fan_owner._cycle_on())
    assert home.sent == [] and [d for d, _ in home.timers] == [300]


# ---- the fan stands still although Climate Advisor started it


def test_a_fan_still_spinning_up_is_not_corrected(monkeypatch):
    home = Home(monkeypatch)
    home.measured(fan_on=False, window_open=True)
    home.run(home.engine.fan_owner.activate(reason="test"))
    home.now += timedelta(seconds=9)
    for _ in range(3):
        home.ask(home.engine.fan_owner._reconcile_physical_drift)
    assert home.sent == START and home.engine.fan_owner.active is True and "fan_cancel" not in home.events
    home.now += timedelta(seconds=1)  # the ten seconds are over
    home.states[WHF].state = "on"
    for _ in range(2):
        home.ask(home.engine.fan_owner._reconcile_physical_drift)
    assert home.engine.fan_owner.active is False and "fan_cancel" in home.events
    assert home.sent == [*START, ("fan", "turn_off", WHF)]


def test_a_blower_whose_thermostat_is_missing_is_not_corrected(monkeypatch):
    home = Home(monkeypatch, fan_mode="hvac_fan")
    own_fan(home.engine)
    thermostat = home.states.pop(MAIN)
    for _ in range(3):
        home.ask(home.engine.fan_owner._reconcile_physical_drift)
    assert home.engine.fan_owner.active is True and home.events == []
    home.states[MAIN] = thermostat
    for _ in range(2):
        home.ask(home.engine.fan_owner._reconcile_physical_drift)
    assert home.engine.fan_owner.active is False and "fan_cancel" in home.events and home.sent == []


def test_a_switch_that_never_reacts_is_tried_twice_then_reported_once(monkeypatch, caplog):
    home = Home(monkeypatch)
    home.engine.fan_owner.physical_state = lambda: None
    home.states[WHF].last_changed = home.now - timedelta(hours=1)
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            home.run(home.engine.fan_owner.activate(reason="test"))
            home.now += timedelta(seconds=310)
            for _ in range(2):
                home.ask(home.engine.fan_owner._reconcile_physical_drift)
    assert [s for s in home.sent if s[0] == "fan"] == [("fan", "turn_on", WHF)] * 2
    assert [p["retry"] for n, p in home.payloads if n == "fan_cancel"] == [True, False]
    assert caplog.text.count("Fan command ignored twice") == 1
    home.engine._cancel_grace_timers()
    assert home.run(home.engine.fan_owner.activate(reason="test")) is FanCommandResult.SUPPRESSED


# ---- the occupant's fan run


def _pressed(home: Home, hours: float) -> None:
    home.ask(home.engine.fan_owner.handle_fan_manual_override, "off", "on", duration_override=hours * 3600)


@pytest.mark.parametrize("left_s", [1800, 0.5, 0])
def test_the_occupants_run_outlives_another_changes_pause_only_while_it_has_time(monkeypatch, left_s):
    home = Home(monkeypatch)
    _pressed(home, 1)
    engine = home.engine
    engine._last_grace_trigger = "window_close"  # the running pause is another change's, and that change waits
    engine._override_confirm_pending = True
    engine.fan_owner.override_until = home.now + timedelta(seconds=3600 + left_s)
    home.elapse(3600)
    assert engine.fan_owner.override_active is (left_s >= 1)
    assert [d for d, _ in home.timers if d == 1800] == ([1800] if left_s >= 1 else [])


def test_the_run_ends_when_its_pause_cannot_be_started_again(monkeypatch):
    home = Home(monkeypatch)
    _pressed(home, 1)
    home.engine._start_grace_period_action = lambda *_a, **_k: False
    home.ask(home.engine._clear_manual_override_active, "grace_expired", keep_fan_override=True)
    assert home.engine.fan_owner.override_active is False


@pytest.mark.parametrize("held", ["run", "pause", "pause alone"])
def test_the_fan_cards_cancel_leaves_the_thermostat_change_alone(monkeypatch, held):
    home = Home(monkeypatch)
    engine = home.engine
    told: list[str] = []
    engine._post_grace_fan_check_callback = lambda: told.append("fan check")
    engine._request_refresh_callback = lambda: told.append("refresh")
    if held == "run":
        _pressed(home, 1)
    else:
        home.ask(engine.fan_owner.on_fan_turned_off, "on", "off")
        assert engine.fan_owner.off_hold_active() is True
    if held == "pause alone":  # its timer was replaced by the thermostat change's, which has ended
        engine._grace_active = False
        engine._last_grace_trigger = None
    engine._override_confirm_pending = True
    cancelled = len(home.cancelled)
    assert home.ask(engine.cancel_override, "user_cancel_fan_override") is True
    assert engine._override_confirm_pending is True
    assert (engine.fan_owner.override_active, engine.fan_owner.off_hold_active(), engine._grace_active) == (
        False,
        False,
        False,
    )
    assert (len(home.cancelled) > cancelled) is (held != "pause alone")
    assert engine._last_grace_trigger is None and told == ["fan check", "refresh"]
    assert home.ask(engine.cancel_override, "user_cancel_fan_override") is False
    assert engine._override_confirm_pending is True and told == ["fan check", "refresh"]


@pytest.mark.parametrize("observe_only", [True, False])
def test_observe_only_keeps_the_occupants_run_when_they_also_switch_on_the_cooling(monkeypatch, observe_only):
    home = Home(monkeypatch)
    _pressed(home, 1)
    home.engine.dry_run = observe_only
    home.engine.fan_owner.physical_state = lambda: False
    home.run(
        home.engine.natural_vent.stand_down_whf_for_override_conflict(mode="cool", indoor_temp=78.0, event_source=None)
    )
    assert home.engine.fan_owner.override_active is observe_only and ("fan", "turn_off", WHF) not in home.sent


@pytest.mark.parametrize(
    ("saved", "end"),
    [
        ("garbage", None),
        (5, None),
        ("2026-07-15T20:30:00", "2026-07-15T20:30:00+00:00"),
        ("2026-07-15T19:30:00", None),
    ],
)
def test_the_occupants_run_waits_for_the_first_look_after_a_restart(monkeypatch, saved, end):
    home = Home(monkeypatch)
    home.engine.restore_state({"fan_override_until": saved})
    assert home.engine.fan_owner.pending_override_rearm_end == end
    _reconcile(home, running=True, trigger="ha_restart")
    assert home.engine.fan_owner.override_active is (end is not None)
    assert home.engine.fan_owner.pending_override_rearm_end is None


def test_the_occupants_speed_is_recorded_without_taking_over(monkeypatch):
    home = Home(monkeypatch)
    own_fan(home.engine)
    home.engine.fan_owner.handle_fan_speed_observed("high")
    assert home.engine.fan_owner.remote_speed == "high" and home.engine.fan_owner.override_active is False
    assert home.engine._grace_active is False and home.sent == [] and home.timers == []
    (event,) = home.payloads
    assert event[0] == "fan_speed_observed" and (event[1]["speed"], event[1]["is_remote_event"]) == ("high", True)


# ---- window cooling


def _hot_day(monkeypatch: pytest.MonkeyPatch, **config: object) -> Home:
    home = Home(monkeypatch, fan_mode="hvac_fan", **config)
    home.engine._current_classification = SimpleNamespace(day_type="hot", hvac_mode="cool")
    home.engine._set_temperature_for_mode = AsyncMock()
    return home


def _look(home: Home, outdoor: float, hour: int = -1) -> bool:
    return home.run(home.engine.window_cooling.check(outdoor, 80.0, True, hour))


@pytest.mark.parametrize(("hour", "starts"), [(-1, True), (12, False), (20, True)])
def test_window_cooling_runs_in_its_hours_or_when_no_hour_is_given(monkeypatch, hour, starts):
    home = _hot_day(monkeypatch)
    assert _look(home, 70.0, hour) is starts
    assert home.sent == ([BLOWER] if starts else []) and home.engine.window_cooling.session_active is starts


def test_observe_only_keeps_window_cooling_recorded(monkeypatch):
    home = _hot_day(monkeypatch)
    _look(home, 70.0)
    home.now += timedelta(seconds=301)
    home.sent.clear()
    home.engine.dry_run = True
    _look(home, 95.0)
    assert home.sent == [] and home.engine.window_cooling.session_active is True
    home.engine.dry_run = False
    _look(home, 95.0)
    assert home.sent == [BLOWER] and home.data[-1]["fan_mode"] == "auto"
    assert home.engine.window_cooling.session_active is False


@pytest.mark.parametrize("occupant_change_pending", [True, False])
def test_window_cooling_that_ends_never_overwrites_a_pending_change(monkeypatch, occupant_change_pending):
    home = _hot_day(monkeypatch)
    _look(home, 70.0)
    home.now += timedelta(seconds=301)
    home.engine._override_confirm_pending = occupant_change_pending
    home.engine._deferred_while_pending = False
    _look(home, 95.0)
    assert home.engine.window_cooling.session_active is False
    assert home.engine._set_temperature_for_mode.await_count == (0 if occupant_change_pending else 1)
    assert home.engine._deferred_while_pending is occupant_change_pending


def test_the_self_heal_drops_the_fan_and_its_window_cooling(monkeypatch):
    home = _hot_day(monkeypatch)
    _look(home, 70.0)
    home.sent.clear()
    home.engine.fan_owner.clear_stale_fan_ownership()
    assert (home.engine.fan_owner.active, home.engine.fan_owner.on_since) == (False, None)
    assert home.engine.window_cooling.session_active is False and home.sent == []
