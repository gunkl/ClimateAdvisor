"""The whole-house fan's safety check where no simulator scenario runs it, pinned as it is today.

Written before the check moved out of the engine. They pin what is sent, armed, recorded and told to the occupant.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest

from custom_components.climate_advisor import i18n
from custom_components.climate_advisor.fan_owner import FanCommandResult
from tests.helpers.fan_home import FAN_OFF, FAN_ON, MAIN, WHF, Home

VERIFY_S = 20.5  # a stop is judged after its 20 s window
HVAC_MODE = ("climate", "set_hvac_mode", MAIN)


def _title(key: str) -> str:
    return i18n.render_en(i18n.Msg(f"notify.title.{key}"))


STOPPED, FAILED, SEALED = _title("whf_stopped"), _title("whf_stop_failed"), _title("whf_observe_sealed")
HVAC_OFF, BOTH_RUN = _title("whf_hvac_off"), _title("whf_observe_rule2")


def _sealed(monkeypatch: pytest.MonkeyPatch, **config: Any) -> Home:
    """The occupant's fan runs and every window is closed."""
    home = Home(monkeypatch, **config)
    home.measured(fan_on=True, window_open=False)
    home.states[WHF].state = "on"
    return home


def _heating_beside_the_fan(monkeypatch: pytest.MonkeyPatch, *, mode_age_s: float, overlap_s: float = 60.0) -> Home:
    home = Home(monkeypatch)
    home.measured(fan_on=True, window_open=True, overlap_for_s=overlap_s)
    home.states[MAIN].state = "heat"
    home.states[MAIN].attributes["hvac_action"] = "heating"
    home.states[MAIN].last_changed = home.now - timedelta(seconds=mode_age_s)
    return home


# ---- a stop that does not take


def test_a_fan_that_will_not_stop_is_tried_three_times_then_left_for_five_minutes(monkeypatch):
    home = _sealed(monkeypatch)
    assert home.run(home.engine.whf_safety.enforce("tick")) is FanCommandResult.EXECUTED
    assert home.sent == [FAN_OFF] and home.notified == [STOPPED]
    home.elapse(VERIFY_S)
    home.elapse(VERIFY_S)
    assert home.sent == [FAN_OFF] * 3 and home.notified == [STOPPED]
    home.elapse(VERIFY_S)  # the third stop did not take either: one report, no fourth command
    assert home.sent == [FAN_OFF] * 3 and home.notified == [STOPPED, FAILED]
    assert "3 off commands" in home.messages[-1]
    assert "could not be stopped" in (home.engine._last_action_reason or "")
    home.now += timedelta(seconds=299)
    home.ask(home.engine.whf_safety.request_check, "tick")
    home.run(home.engine.whf_safety.enforce("tick"))
    assert home.sent == [FAN_OFF] * 3
    home.now += timedelta(seconds=1)
    home.run(home.engine.whf_safety.enforce("tick"))
    assert home.sent == [FAN_OFF] * 4


def test_a_fan_whose_switch_already_reads_off_is_reported_at_the_first_retry(monkeypatch, caplog):
    home = _sealed(monkeypatch)
    home.states[WHF].state = "off"
    home.run(home.engine.whf_safety.enforce("tick"))
    assert home.notified == [STOPPED]
    home.elapse(VERIFY_S)
    assert home.sent == [FAN_OFF] * 2 and home.notified == [STOPPED, FAILED]
    assert "control entity already reads off" in home.messages[-1]
    home.elapse(VERIFY_S)
    home.elapse(VERIFY_S)
    assert home.sent == [FAN_OFF] * 3 and home.notified == [STOPPED, FAILED]
    assert caplog.text.count("could not be stopped") == 1  # told once per episode


def test_unloading_cancels_every_safety_timer(monkeypatch):
    home = Home(monkeypatch)
    home.measured(fan_on=False, window_open=True)
    home.states[WHF].state = "on"  # the switch disagrees with the fan: a forced start waits five seconds
    home.run(home.engine.fan_owner.activate(reason="test"))
    assert home.sent[-1] == FAN_OFF and 5.0 in [d for d, _ in home.timers]
    home.engine.cleanup()
    assert 5.0 in home.cancelled
    home = _sealed(monkeypatch)
    home.engine.fan_owner.pre_fan_hvac_mode = "cool"
    home.run(home.engine.whf_safety.enforce("tick"))
    home.now += timedelta(seconds=15)
    home.fan_on = False
    home.run(home.engine.whf_safety.enforce("tick"))
    assert {VERIFY_S, 6.5} <= {d for d, _ in home.timers}  # the verify and the quiet window
    for _ in range(2):
        home.engine.cleanup()
    assert (home.cancelled.count(VERIFY_S), home.cancelled.count(6.5)) == (1, 1)  # once each


def test_a_check_that_waited_behind_the_shutdown_sends_nothing(monkeypatch):
    home = _sealed(monkeypatch)

    async def shut_down_while_waiting() -> None:
        async with home.engine._decision_lock:
            check = asyncio.ensure_future(home.engine.whf_safety.enforce("tick"))
            await asyncio.sleep(0)
            home.engine._shut_down = True
        assert await check is None

    home.run(shut_down_while_waiting())
    assert home.sent == [] and home.timers == [] and home.notified == []


def test_a_check_that_fails_is_logged_and_the_next_one_runs(monkeypatch, caplog):
    home = _sealed(monkeypatch)
    good = home.engine.whf_safety.snapshot_source
    home.engine.whf_safety.snapshot_source = lambda: 1 / 0
    with caplog.at_level(logging.WARNING):
        home.ask(home.engine.whf_safety.request_check, "tick")
    assert home.sent == [] and "WHF safety check failed: trigger=tick" in caplog.text
    home.engine.whf_safety.snapshot_source = good
    home.ask(home.engine.whf_safety.request_check, "tick")
    assert home.sent == [FAN_OFF]


def test_a_failing_notification_does_not_stop_the_stop(monkeypatch, caplog):
    home = _sealed(monkeypatch)
    home.engine._notify = AsyncMock(side_effect=RuntimeError("no service"))
    with caplog.at_level(logging.WARNING):
        home.run(home.engine.whf_safety.enforce("tick"))
    assert home.sent == [FAN_OFF] and VERIFY_S in [d for d, _ in home.timers]
    assert f"WHF safety notification failed: title={STOPPED}" in caplog.text


# ---- a fire


def test_a_retried_fireplace_stop_is_told_once_and_a_new_one_again(monkeypatch):
    home = _sealed(monkeypatch)
    home.engine.set_fireplace_state(lock=True, circulating=False)
    home.run(home.engine.whf_safety.enforce("tick"))
    home.elapse(VERIFY_S)
    assert home.sent == [FAN_OFF] * 2 and home.notified == [STOPPED]
    home.fan_on = False
    home.now += timedelta(seconds=21)
    home.run(home.engine.whf_safety.enforce("tick"))
    home.fan_on = True  # the occupant starts it again
    home.run(home.engine.whf_safety.enforce("tick"))
    assert home.sent == [FAN_OFF] * 3 and home.notified == [STOPPED] * 2


def test_a_fireplace_stop_ten_minutes_later_is_told_again(monkeypatch):
    home = _sealed(monkeypatch)
    home.engine.set_fireplace_state(lock=True, circulating=False)
    home.run(home.engine.whf_safety.enforce("tick"))
    home.now += timedelta(seconds=600)
    home.run(home.engine.whf_safety.enforce("tick"))
    assert home.notified == [STOPPED] * 2


# ---- heating or cooling beside the fan


def test_heating_that_came_on_after_the_fan_stops_the_fan(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    home = _heating_beside_the_fan(monkeypatch, mode_age_s=60)
    home.run(home.engine.whf_safety.enforce("tick"))
    assert home.sent == [FAN_OFF] and home.notified == [STOPPED]
    assert "Action recorded: Whole-house fan stopped (fan and heating/cooling were both running)" in caplog.text
    assert ("whf_rule2_backstop", {"stopped": "fan", "trigger": "tick", "thermostat_mode": "heat"}) in home.payloads


def test_a_fan_that_came_on_after_the_heating_stops_the_heating(monkeypatch, caplog):
    caplog.set_level(logging.INFO)
    home = _heating_beside_the_fan(monkeypatch, mode_age_s=6000)
    home.run(home.engine.whf_safety.enforce("tick"))
    assert home.sent == [HVAC_MODE] and home.data[-1]["hvac_mode"] == "off"
    assert home.notified == [HVAC_OFF]
    assert ("whf_rule2_backstop", {"stopped": "hvac", "trigger": "tick", "thermostat_mode": "heat"}) in home.payloads
    assert "Action recorded: Heating/cooling turned off (whole-house fan running)" in caplog.text
    home.now += timedelta(seconds=60)
    home.run(home.engine.whf_safety.enforce("tick"))  # sent again, told once in ten minutes
    assert home.sent == [HVAC_MODE] * 2 and home.notified == [HVAC_OFF]
    assert home.events.count("whf_rule2_backstop") == 2


# ---- automation switched off


def test_observe_only_tells_the_occupant_once_per_closed_house(monkeypatch):
    home = _sealed(monkeypatch)
    home.engine.dry_run = True
    for _ in range(2):
        home.run(home.engine.whf_safety.enforce("tick"))
    assert home.sent == [] and home.notified == [SEALED]
    assert home.payloads == [("whf_sealed_observe_notified", {"trigger": "tick"})]
    home.measured(fan_on=True, window_open=True)
    home.run(home.engine.whf_safety.enforce("tick"))
    home.measured(fan_on=True, window_open=False)
    home.run(home.engine.whf_safety.enforce("tick"))
    assert home.sent == [] and home.notified == [SEALED] * 2


def test_observe_only_waits_for_a_fan_that_just_started(monkeypatch):
    home = _sealed(monkeypatch)
    home.snapshot["fan_on_for_s"] = 4.0
    home.engine.dry_run = True
    home.run(home.engine.whf_safety.enforce("tick"))
    assert home.notified == [] and [d for d, _ in home.timers] == [6.5]
    home.snapshot["fan_on_for_s"] = 10.5
    home.elapse(6.5)
    assert home.sent == [] and home.notified == [SEALED]


@pytest.mark.parametrize("sealed", [True, False])
def test_an_observe_only_notice_that_failed_is_tried_again(monkeypatch, sealed):
    home = _sealed(monkeypatch) if sealed else _heating_beside_the_fan(monkeypatch, mode_age_s=60)
    home.engine.dry_run = True
    real, home.engine._notify = home.engine._notify, AsyncMock(side_effect=RuntimeError("no service"))
    home.run(home.engine.whf_safety.enforce("tick"))
    assert home.notified == [] and home.events == []
    home.engine._notify = real
    home.run(home.engine.whf_safety.enforce("tick"))
    assert home.sent == [] and home.notified == [SEALED if sealed else BOTH_RUN] and len(home.events) == 1


def test_observe_only_tells_once_that_the_fan_and_the_heating_run_together(monkeypatch):
    home = _heating_beside_the_fan(monkeypatch, mode_age_s=60)
    home.engine.dry_run = True
    for _ in range(2):
        home.run(home.engine.whf_safety.enforce("tick"))
    assert home.sent == [] and home.notified == [BOTH_RUN]
    assert home.payloads == [("whf_rule2_observe_notified", {"trigger": "tick"})]
    home.states[MAIN].state = "off"
    home.run(home.engine.whf_safety.enforce("tick"))
    home.states[MAIN].state = "heat"
    home.run(home.engine.whf_safety.enforce("tick"))
    assert home.notified == [BOTH_RUN] * 2


def test_observe_only_waits_before_it_calls_a_short_overlap(monkeypatch):
    home = _heating_beside_the_fan(monkeypatch, mode_age_s=60, overlap_s=1.0)
    home.engine.dry_run = True
    home.run(home.engine.whf_safety.enforce("tick"))
    assert home.notified == [] and len(home.timers) == 1
    home.snapshot["overlap_for_s"] = 60.0
    home.fire()
    assert home.sent == [] and home.notified == [BOTH_RUN]


# ---- a stored time without a zone never blocks a stop, a start or the heating


NAIVE = datetime(2026, 7, 15, 19, 59, 55)


def test_a_stop_goes_out_when_the_last_command_or_the_hold_has_no_zone(monkeypatch):
    home = _sealed(monkeypatch)
    home.engine.fan_owner.whf_last_command = ("off", NAIVE, True)
    home.engine.whf_safety.stop_gave_up_at = NAIVE
    home.engine.whf_safety.stop_attempts = 3
    home.run(home.engine.whf_safety.enforce("tick"))
    assert home.sent == [FAN_OFF]  # a fresh first attempt, not a give-up
    assert home.engine.whf_safety.stop_gave_up_at is None and FAILED not in home.notified


def test_a_fan_start_goes_out_when_the_occupants_press_has_no_zone(monkeypatch):
    home = Home(monkeypatch)
    home.engine.fan_owner._occupant_fan_action_at = home.now - timedelta(seconds=5)
    home.run(home.engine.fan_owner.activate(reason="test"))
    assert home.sent == []  # a press five seconds ago: the fan is still on its way up
    home.engine.fan_owner._occupant_fan_action_at = NAIVE
    home.run(home.engine.fan_owner.activate(reason="test"))
    assert home.sent[-1] == FAN_ON


def test_a_press_time_that_cannot_be_read_falls_back_to_the_measured_one(monkeypatch):
    home = _heating_beside_the_fan(monkeypatch, mode_age_s=6000, overlap_s=0.0)
    home.engine.fan_owner.override_active = True
    home.engine.fan_owner.whf_press_time = "garbage"
    home.engine._occupant_hvac_on_at = home.now - timedelta(minutes=5)
    home.snapshot["occupant_fan_on_at"] = home.now - timedelta(minutes=1)
    home.run(home.engine.whf_safety.enforce("tick"))
    assert home.sent == [HVAC_MODE] and home.data[-1]["hvac_mode"] == "off"  # the fan is the newer wish


@pytest.mark.parametrize(("seen_off_at", "released"), [(NAIVE, True), (None, False)])
def test_the_heating_comes_back_after_the_quiet_window(monkeypatch, seen_off_at, released):
    home = _sealed(monkeypatch)
    home.engine.fan_owner.pre_fan_hvac_mode = "cool"
    reclassified: list[bool] = []
    home.engine._reclassify_callback = lambda: reclassified.append(True)
    home.run(home.engine.whf_safety.enforce("tick"))
    assert home.engine.whf_safety.restore_pending is True and home.sent == [FAN_OFF]
    home.fan_on = False
    home.engine.whf_safety._whf_off_seen_at = seen_off_at
    home.run(home.engine.whf_safety.enforce("tick"))
    if not released:
        assert home.sent == [FAN_OFF] and reclassified == []
        home.elapse(6.5)
    assert HVAC_MODE in home.sent and home.data[-1] == {"entity_id": MAIN, "hvac_mode": "cool"}
    assert reclassified == [True] and home.engine.whf_safety.restore_pending is False


# ---- a forced start


def _forced(monkeypatch: pytest.MonkeyPatch) -> Home:
    """The switch reads on while the fan stands still: off now, on in five seconds."""
    home = Home(monkeypatch)
    home.measured(fan_on=False, window_open=True)
    home.states[WHF].state = "on"
    home.run(home.engine.fan_owner.activate(reason="test"))
    assert home.sent == [HVAC_MODE, FAN_OFF]
    return home


def test_a_forced_start_switches_on_after_five_seconds(monkeypatch):
    home = _forced(monkeypatch)
    home.elapse(5.0)
    assert home.sent == [HVAC_MODE, FAN_OFF, FAN_ON]
    assert home.engine.fan_owner.command_time == home.now
    assert home.pending[-1] is True and home.engine.fan_owner.command_pending is False
    assert home.engine.fan_owner.last_whf_command_direction() == "on"


def test_a_window_closed_within_the_five_seconds_ends_a_forced_start(monkeypatch):
    home = _forced(monkeypatch)
    home.engine.fan_owner.pre_fan_hvac_mode = "cool"
    home.measured(fan_on=False, window_open=False)
    home.elapse(5.0)
    assert FAN_ON not in home.sent and home.engine.fan_owner.active is False
    assert home.data[-1]["hvac_mode"] == "cool" and home.engine.fan_owner.pre_fan_hvac_mode is None


def test_the_occupants_off_within_the_five_seconds_holds_the_fan_off(monkeypatch):
    home = _forced(monkeypatch)
    home.now += timedelta(seconds=2)
    home.engine.fan_owner.note_occupant_fan_action()
    home.elapse(5.0)
    assert FAN_ON not in home.sent and home.engine.fan_owner.active is False
    assert home.engine.fan_owner.off_hold_active() is True and home.engine._last_grace_trigger == "fan_off"


@pytest.mark.parametrize("taken_over", ["override_active", "off_hold_until"])
def test_an_occupants_own_run_or_pause_stops_a_forced_start(monkeypatch, taken_over):
    home = _forced(monkeypatch)
    setattr(
        home.engine.fan_owner, taken_over, True if taken_over == "override_active" else home.now + timedelta(hours=1)
    )
    home.elapse(5.0)
    assert FAN_ON not in home.sent and home.engine._grace_active is False


def test_a_forced_start_needs_climate_advisor_to_still_want_the_fan(monkeypatch):
    home = _forced(monkeypatch)
    home.engine.fan_owner.active = False
    home.elapse(5.0)
    assert home.sent == [HVAC_MODE, FAN_OFF]
