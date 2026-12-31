"""Steering a thermostat on another sensor: paths that no scenario and no other test reaches.

Occupant outcome: the extra degrees Climate Advisor puts on a thermostat go only to a thermostat that is in use and can
be reached, are taken off again when nobody needs them, and a room that cannot be read never steers.

Two groups: a zone with two thermostats (each has its own offset), and rooms that steer. All on the real engine; the
assertions are the thermostat commands and what the engine reports. ``_owner`` is the one place that names who has the
code.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest

from custom_components.climate_advisor.hvac_command_result import HvacCommandResult
from tests.test_heat_sources_1546 import (
    _ROOM,
    MAIN,
    SECOND,
    SPLIT_MODES,
    _check,
    _run,
    _sp,
    _steer_engine,
    _write,
)
from tools.sim_harness.fake_hass import FakeState

STEER_LOG = "custom_components.climate_advisor"


def _owner(engine: Any) -> Any:
    """Who steers the thermostat."""
    return engine.steering


def _wait(scheduler: Any, minutes: float) -> None:
    with scheduler.installed():
        scheduler.advance_by(minutes * 60)


def _reads(hass: Any, scheduler: Any, value: Any, entity: str = _ROOM) -> None:
    """The sensor reports ``value`` now."""
    now = scheduler.now()
    hass.states.set(
        entity,
        FakeState(
            state=str(value),
            attributes={"unit_of_measurement": "°F"},
            last_changed=now,
            last_updated=now,
            last_reported=now,
        ),
    )


def _thermostat(hass: Any, entity: str, mode: str, **attrs: Any) -> None:
    hass.states.async_set(entity, mode, {"hvac_modes": SPLIT_MODES, "hvac_action": "idle", **attrs})


# ── two thermostats, each on its own offset ────────────────────────────────────────────────────────────────────────
class TestTwoThermostats:
    def _both_steered(self) -> tuple[Any, Any, Any]:
        engine, hass, scheduler = _steer_engine(selection="both")
        _write(engine, scheduler)
        _check(engine, scheduler)
        assert _sp(hass, MAIN) == [68.0, 70.0] and _sp(hass, SECOND) == [68.0, 70.0]
        return engine, hass, scheduler

    def test_a_thermostat_taken_out_of_use_keeps_no_offset(self):
        """Both, then Main alone, then Both again: the split starts from the plain target, not from its old +2."""
        engine, hass, scheduler = self._both_steered()
        engine.config["heat_source"] = "main"
        _run(scheduler, engine.reroute_heat_sources(why="selector"))
        _reads(hass, scheduler, 68.0)  # the room is fine: no step is due
        _check(engine, scheduler)
        engine.config["heat_source"] = "both"
        n = len(hass.action_log)
        _write(engine, scheduler)
        assert _sp(hass, SECOND, n) == [68.0], "the split's old offset must not come back"

    def test_a_new_target_carries_both_offsets_and_is_not_sent_again(self):
        engine, hass, scheduler = self._both_steered()
        n = len(hass.action_log)
        _write(engine, scheduler, 67.0)
        assert _sp(hass, MAIN, n) == [69.0] and _sp(hass, SECOND, n) == [69.0]
        n = len(hass.action_log)
        _check(engine, scheduler)
        assert hass.action_log[n:] == [], "both hold target and offset: nothing is due"

    def test_the_split_keeps_its_own_offset_when_the_boiler_comes_back(self):
        """The boiler drops out and returns: it leads again, and the split goes on from the +2 it already has."""
        engine, hass, scheduler = self._both_steered()
        boiler = dict(hass.states.get(MAIN).attributes)
        router = engine.source_router

        def _replan() -> str:
            with scheduler.installed():
                return router.refresh("both", engine._source_views(router)).lead

        hass.states.async_set(MAIN, "unavailable", {})
        assert _replan() == SECOND
        _wait(scheduler, 1)
        _reads(hass, scheduler, 68.0)
        _check(engine, scheduler)
        hass.states.async_set(MAIN, "heat", boiler)
        assert _replan() == MAIN
        _wait(scheduler, 1)
        n = len(hass.action_log)
        _check(engine, scheduler)
        assert _sp(hass, SECOND, n) == [], "a room in band changes nothing"
        _wait(scheduler, 30)
        _reads(hass, scheduler, 65.0)
        _check(engine, scheduler)
        assert _sp(hass, SECOND, n) == [72.0], "the next step is on top of the +2, not from nothing"

    def _split_offline(self, hass: Any) -> list[float]:
        """Every setpoint for the split fails from now on; returns the list of what was tried."""
        send = hass.services.async_call
        tried: list[float] = []

        async def _call(domain: str, service: str, data: dict | None = None, **kwargs: Any) -> Any:
            if data and data.get("entity_id") == SECOND:
                tried.append(data["temperature"])
                raise RuntimeError("offline")
            return await send(domain, service, data, **kwargs)

        hass.services.async_call = _call
        return tried

    def test_a_step_the_second_thermostat_did_not_get_is_not_repeated_every_minute(self, caplog):
        engine, hass, scheduler = _steer_engine(selection="both")
        _write(engine, scheduler)
        tried = self._split_offline(hass)
        with caplog.at_level(logging.WARNING, logger=STEER_LOG):
            _check(engine, scheduler)
        assert tried == [70.0] and _sp(hass, MAIN) == [68.0, 70.0], "the boiler gets its own step all the same"
        assert "offset write not executed (failed)" in caplog.text
        for _ in range(14):
            _wait(scheduler, 1)
            _reads(hass, scheduler, 65.0)
            _check(engine, scheduler)
        assert tried == [70.0], "a thermostat that is offline was written to again within 15 minutes"

    def test_after_a_failed_step_the_loop_also_waits_for_a_new_reading(self):
        engine, hass, scheduler = _steer_engine(selection="both")
        _write(engine, scheduler)
        tried = self._split_offline(hass)
        _check(engine, scheduler)
        _wait(scheduler, 20)
        _check(engine, scheduler)
        assert len(tried) == 1, "the sensor said nothing since the failure: nothing new to decide on"
        _reads(hass, scheduler, 65.0)
        _check(engine, scheduler)
        assert len(tried) == 2, "a new reading after the wait: one more try"

    @pytest.mark.parametrize(
        ("why", "result"), [("shut_down", HvacCommandResult.FAILED), ("observe_only", HvacCommandResult.DRY_RUN)]
    )
    def test_nothing_goes_to_the_second_thermostat_once_the_zone_may_not_act(self, why, result):
        engine, hass, scheduler = self._both_steered()
        if why == "shut_down":
            engine.cleanup()
        else:
            engine.dry_run = True
        n = len(hass.action_log)
        sent = _run(scheduler, _owner(engine)._send_steering_setpoint(66.0, thermostat=SECOND, mode="heat", reason="x"))
        assert sent is result and hass.action_log[n:] == []

    def test_automation_off_takes_the_offset_off_a_second_thermostat_the_boiler_does_not_share(self):
        """The boiler is steered by nothing here; the split has the offset and must not keep it."""
        engine, hass, scheduler = _steer_engine(selection="both", main_loc="thermostat")
        _write(engine, scheduler)
        _check(engine, scheduler)
        assert _sp(hass, MAIN) == [68.0] and _sp(hass, SECOND)[-1] == 70.0, "precondition: only the split is steered"
        n = len(hass.action_log)
        _run(scheduler, _owner(engine).release_command_adjustments())
        assert _sp(hass, SECOND, n) == [68.0] and _sp(hass, MAIN, n) == []

    def test_automation_off_leaves_a_second_thermostat_on_the_plain_target_alone(self):
        engine, hass, scheduler = _steer_engine(selection="both", second_loc="thermostat")
        _write(engine, scheduler)
        _check(engine, scheduler)
        assert _sp(hass, MAIN)[-1] == 70.0 and _sp(hass, SECOND) == [68.0], "precondition: only the boiler is steered"
        n = len(hass.action_log)
        _run(scheduler, _owner(engine).release_command_adjustments())
        assert _sp(hass, MAIN, n) == [68.0] and _sp(hass, SECOND, n) == []

    def test_automation_off_never_writes_a_second_thermostat_somebody_changed_by_hand(self):
        engine, hass, scheduler = self._both_steered()
        engine.source_router.start_grace(SECOND, scheduler.now(), 1800)
        n = len(hass.action_log)
        _run(scheduler, _owner(engine).release_command_adjustments())
        assert _sp(hass, MAIN, n) == [68.0] and _sp(hass, SECOND, n) == []


# ── when the loop must stay still ──────────────────────────────────────────────────────────────────────────────────
class TestTheLoopStaysStill:
    def test_before_climate_advisor_wrote_any_target(self):
        engine, hass, scheduler = _steer_engine()
        for _ in range(30):  # longer than the loop waits for a band of its own
            _reads(hass, scheduler, 65.0)
            _check(engine, scheduler)
            _wait(scheduler, 1)
        assert _sp(hass, MAIN) == []

    def test_after_the_zone_was_shut_down(self, caplog):
        engine, hass, scheduler = _steer_engine()
        _write(engine, scheduler)
        engine.cleanup()
        n = len(hass.action_log)
        with caplog.at_level(logging.WARNING, logger=STEER_LOG):
            _check(engine, scheduler)
        assert hass.action_log[n:] == [] and "asked to remote offset check" in caplog.text

    def test_while_another_setpoint_is_on_its_way(self):
        engine, hass, scheduler = _steer_engine()
        send = hass.services.async_call
        during: list[int] = []

        async def _call(domain: str, service: str, data: dict | None = None, **kwargs: Any) -> Any:
            if service == "set_temperature" and not during:
                during.append(len(hass.action_log))
                await _owner(engine).remote_offset_check()
                during.append(len(hass.action_log))
            return await send(domain, service, data, **kwargs)

        hass.services.async_call = _call
        _write(engine, scheduler)
        assert during[0] == during[1], "a second setpoint was sent while the first was still on its way"
        assert _sp(hass, MAIN) == [68.0]
        _check(engine, scheduler)
        assert _sp(hass, MAIN) == [68.0, 70.0]

    def test_a_season_that_rules_the_mode_out_is_not_a_failed_write(self, caplog):
        """The zone may not heat any more: nothing is sent, and the loop goes on as soon as it may heat again (a
        refused write would have made it wait 15 minutes)."""
        engine, hass, scheduler = _steer_engine(main_modes=SPLIT_MODES)
        _write(engine, scheduler)
        engine.config["hvac_season"] = "cool_only"
        with caplog.at_level(logging.WARNING, logger=STEER_LOG):
            _check(engine, scheduler)
        assert _sp(hass, MAIN) == [68.0] and "offset write not executed" not in caplog.text
        engine.config["hvac_season"] = "auto"
        _write(engine, scheduler)
        assert _sp(hass, MAIN) == [68.0, 70.0]

    @pytest.mark.parametrize(("room", "written"), [(68.0, []), (65.0, [70.0])])
    def test_an_unreadable_setpoint_after_a_gate_is_rewritten_only_for_a_step(self, room, written):
        """While somebody else had the thermostat its setpoint became unknown, and it reports none now. With the room
        in band there is nothing to put right; with a cold room the step is sent."""
        engine, hass, scheduler = _steer_engine()
        _write(engine, scheduler)
        _check(engine, scheduler)
        engine._paused_by_door = True
        _check(engine, scheduler)
        engine._paused_by_door = False
        _thermostat(hass, MAIN, "heat", temperature=None)
        _wait(scheduler, 20)
        _reads(hass, scheduler, room)
        n = len(hass.action_log)
        _check(engine, scheduler)
        assert _sp(hass, MAIN, n) == written


# ── rooms that steer ───────────────────────────────────────────────────────────────────────────────────────────────
def _room(room_id: str, **extra: Any) -> dict[str, Any]:
    return {"id": room_id, "name": room_id, "sensor": f"sensor.{room_id}", "drives": "both", "when": "always", **extra}


def _rooms_zone(
    rooms: list[dict[str, Any]], readings: dict[str, Any], *, main: float = 68.0, main_loc: str = "thermostat"
) -> tuple[Any, Any, Any]:
    engine, hass, scheduler = _steer_engine(main_loc=main_loc, room=main)
    engine.config["rooms"] = rooms
    for room_id, value in readings.items():
        _reads(hass, scheduler, value, f"sensor.{room_id}")
    _write(engine, scheduler)
    return engine, hass, scheduler


def _steered_by(engine: Any, scheduler: Any) -> dict[str, Any] | None:
    with scheduler.installed():
        return _owner(engine).steer_by_now()


class TestRooms:
    def test_a_cold_room_raises_the_thermostat_and_every_reader_says_so(self):
        engine, hass, scheduler = _rooms_zone([_room("study")], {"study": 62.0})
        _check(engine, scheduler)
        assert _sp(hass, MAIN) == [68.0, 70.0]
        with scheduler.installed():
            view = _owner(engine).room_steering_view()
            pushed = _owner(engine).room_steering_offset_in_force_f()
        assert (view.active, view.priority, view.mode, view.offset_f) == (True, "heating", "heat", 2.0)
        assert (view.loop_state, view.gate_reason, view.context) == ("active", None, "rooms")
        assert view.comfort_target_f == 68.0 and view.heating.used_ids == ("study",) and view.heating.average_f == 62.0
        assert pushed == 2.0
        assert _steered_by(engine, scheduler) == {"ids": ["study"], "push_f": 2.0}

    @pytest.mark.parametrize("why", ["observe_only", "off", "door_open"])
    def test_the_rooms_are_not_said_to_steer_when_they_do_not(self, why):
        engine, hass, scheduler = _rooms_zone([_room("study")], {"study": 62.0})
        _check(engine, scheduler)
        if why == "observe_only":
            engine.dry_run = True
        elif why == "off":
            _thermostat(hass, MAIN, "off", temperature=70.0)
        else:
            engine._paused_by_door = True
        with scheduler.installed():
            view = _owner(engine).room_steering_view()
        assert (view.active, view.priority, view.offset_f) == (False, "none", 0.0)
        assert view.context == "rooms"  # still the rooms' turn: they are only standing down
        assert view.gate_reason == ("door_window_pause" if why == "door_open" else None)
        assert _steered_by(engine, scheduler) is None

    @pytest.mark.parametrize(
        ("mode", "target", "main", "study", "written"),
        [
            ("heat", 68.0, 62.0, 68.0, [70.0]),  # the main sensor is the coldest
            ("heat", 68.0, 68.0, 62.0, [70.0]),  # the room is the coldest
            ("heat", 68.0, 68.0, 68.0, []),
            ("cool", 75.0, 79.0, 75.0, [73.0]),  # the main sensor is the warmest
            ("cool", 75.0, 75.0, 79.0, [73.0]),
        ],
    )
    def test_with_a_main_sensor_elsewhere_the_worst_of_the_two_steers(self, mode, target, main, study, written):
        engine, hass, scheduler = _steer_engine(main_loc="remote", room=main, main_modes=SPLIT_MODES)
        engine.config["rooms"] = [_room("study")]
        _reads(hass, scheduler, study, "sensor.study")
        _write(engine, scheduler, target, mode)
        _thermostat(hass, MAIN, mode, temperature=target)
        n = len(hass.action_log)
        _check(engine, scheduler)
        assert _sp(hass, MAIN, n) == written
        assert _steered_by(engine, scheduler)["ids"] == ["study"]

    @pytest.mark.parametrize("reading", ["unavailable", "nonsense", 200.0])
    def test_a_room_that_cannot_be_read_does_not_steer(self, reading):
        engine, hass, scheduler = _rooms_zone([_room("study"), _room("hall")], {"study": reading, "hall": 68.0})
        _check(engine, scheduler)
        assert _sp(hass, MAIN) == [68.0]
        assert _steered_by(engine, scheduler) == {"ids": ["hall"], "push_f": 0.0}

    def test_a_room_without_a_sensor_does_not_steer(self):
        engine, hass, scheduler = _rooms_zone([_room("study", sensor=""), _room("hall")], {"hall": 68.0})
        _check(engine, scheduler)
        assert _sp(hass, MAIN) == [68.0] and _steered_by(engine, scheduler) == {"ids": ["hall"], "push_f": 0.0}

    def test_a_room_whose_sensor_went_quiet_does_not_steer(self):
        engine, hass, scheduler = _rooms_zone([_room("study"), _room("hall")], {"study": 62.0, "hall": 68.0})
        _wait(scheduler, 121)
        _reads(hass, scheduler, 68.0, "sensor.hall")
        _check(engine, scheduler)
        assert _sp(hass, MAIN) == [68.0] and _steered_by(engine, scheduler)["ids"] == ["hall"]

    @pytest.mark.parametrize(
        ("in_use", "study", "steers"),
        [
            ("on", 66.0, True),  # in use: its own reading counts
            ("off", 66.0, False),  # empty, 2 degrees under: inside the empty room margin
            ("off", 58.0, True),  # empty, but far too cold
            ("unavailable", 66.0, True),  # unknown counts as in use
            (None, 66.0, True),  # the entity does not exist
        ],
    )
    def test_an_empty_room_steers_only_when_it_drifted_far(self, in_use, study, steers):
        engine, hass, scheduler = _rooms_zone([_room("study", in_use_entity="binary_sensor.desk")], {"study": study})
        if in_use is not None:
            hass.states.async_set("binary_sensor.desk", in_use, {})
        _check(engine, scheduler)
        assert (_steered_by(engine, scheduler) is not None) is steers

    @pytest.mark.parametrize(
        ("when", "steers"),
        [
            ({"when": "schedule", "schedule_start": "09:00", "schedule_end": "12:00"}, True),  # it is 10:00
            ({"when": "schedule", "schedule_start": "12:00", "schedule_end": "15:00"}, False),
            ({"when": "sleep", "drives": "heat"}, False),  # only at night
        ],
    )
    def test_a_room_steers_only_in_its_own_hours(self, when, steers):
        engine, hass, scheduler = _rooms_zone([_room("study", **when)], {"study": 62.0})
        _check(engine, scheduler)
        assert _sp(hass, MAIN) == ([68.0, 70.0] if steers else [68.0])
        assert (_steered_by(engine, scheduler) is not None) is steers
