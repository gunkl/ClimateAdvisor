"""Issue #2122: the fan, its wall remote and the whole-house fan's safety check as parts of the zone.

Occupant story: someone presses the wall remote, or the fan changes on its own, while a sensor is unreadable, Home
Assistant restarts or the zone is shut down. The fan's parts must listen to the right things, keep a press until the
fan answers, name the fan honestly on Status, and leave no timer behind.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.climate_advisor import fan_live, fan_remote_live, whf_safety_live
from custom_components.climate_advisor.const import (
    CONF_FAN_ENTITY,
    CONF_FAN_MODE,
    CONF_FAN_REMOTE_ENTITY,
    CONF_FAN_STATE_ENTITY,
    CONF_FAN_STATE_FEEDBACK,
    FAN_MODE_HVAC,
    FAN_MODE_WHOLE_HOUSE,
)
from custom_components.climate_advisor.fan_status import FAN_STATUS_THERMOSTAT
from tests.helpers.fan_parts import attach_fan_parts

NOW = datetime(2026, 7, 15, 14, 0, tzinfo=UTC)
FAN, DETECTOR, REMOTE, THERMOSTAT = "switch.whf", "binary_sensor.whf", "event.remote", "climate.house"


@pytest.fixture(autouse=True)
def _clock(frozen_now):
    frozen_now(NOW)


def _state(value, **attrs):
    return SimpleNamespace(state=value, attributes=attrs, last_changed=NOW, context=None)


def _event(old, new):
    return SimpleNamespace(data={"old_state": old, "new_state": new}, context=None)


class _House:
    """The three fan parts on a stand-in zone whose timers and listeners fire on demand."""

    def __init__(self, monkeypatch, **config):
        self.states = {THERMOSTAT: _state("cool", hvac_action="idle", fan_mode="auto")}
        self.timers, self.listeners, self.unsubscribed, self.cancelled, self.tasks = [], {}, [], [], []
        self.c = attach_fan_parts(MagicMock())
        self.c.config = {CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: FAN, CONF_FAN_STATE_FEEDBACK: True}
        self.c.config.update(config)
        self.c.hass.states.get = self.states.get
        self.c.hass.services.async_call = AsyncMock()
        self.c.async_request_refresh = AsyncMock()
        self.c._control_climate_entity = lambda: THERMOSTAT
        self.c._zone_scoped = self.c._zone_scoped_sync = lambda fn: fn
        self.c._spawn = self.c.hass.async_create_task = lambda coro, **_k: self.tasks.append(coro)
        self.c._suppress_during_startup_coalescing = lambda *_a, **_k: False
        self.c._startup_coalesce_active = False
        self.c.thermostat.fan_profile = lambda: None
        self.engine = self.c.automation_engine = MagicMock(
            fan_owner=MagicMock(
                active=False,
                override_active=False,
                min_runtime_active=False,
                command_pending=False,
                command_time=None,
                on_since=None,
                rate_limited_until=None,
            ),
            natural_vent=MagicMock(active=False),
            _grace_active=False,
        )
        self.engine.config = self.c.config
        self.engine.fan_owner.is_thermostat_schedule_blower = lambda: False
        self.engine.fan_owner.fan_command_context_matches = lambda *_a: False
        for part in (self.c.fan, self.c.fan_remote, self.c.whf_safety):
            monkeypatch.setattr(part.host, "call_later", self._call_later)
            monkeypatch.setattr(part.host, "decide_sync", lambda fn, *a, **k: fn(*a, **k))
        for module in (fan_live, fan_remote_live):
            monkeypatch.setattr(module, "async_track_state_change_event", self._track)

    def _call_later(self, delay, fn):
        self.timers.append((delay, fn))
        return lambda: self.cancelled.append(delay)

    def _track(self, _hass, entity, fn):
        self.listeners[entity] = fn
        return lambda: self.unsubscribed.append(entity)

    def run(self, coro):
        """Run a listener, then every task it started."""
        asyncio.run(coro)
        while self.tasks:
            asyncio.run(self.tasks.pop(0))

    def fire(self):
        """The newest timer ends."""
        self.timers[-1][1](None)
        while self.tasks:
            asyncio.run(self.tasks.pop(0))

    def press(self, token, at=NOW):
        old, new = self.states.get(REMOTE), _state(at.isoformat(), event_type=token)
        self.states[REMOTE] = new
        self.run(self.c.fan_remote.async_remote_changed(_event(old, new)))


@pytest.fixture
def house(monkeypatch):
    return lambda **config: _House(monkeypatch, **config)


# ---- listening ----


def test_the_fan_and_its_detector_are_both_heard_until_the_zone_stops(house):
    h = house(**{CONF_FAN_STATE_ENTITY: DETECTOR})
    h.run(h.c.fan.async_start())
    assert set(h.listeners) == {FAN, DETECTOR}
    h.c.fan.on_release_reclassify("WHF release")
    h.c.fan.stop()
    assert h.unsubscribed == [FAN, DETECTOR] and len(h.cancelled) == 1
    h.c.fan.stop()  # a second stop finds nothing left
    assert len(h.unsubscribed) == 2 and len(h.cancelled) == 1


def test_a_pending_lead_in_check_ends_with_the_zone(house):
    h = house()
    h.c.fan.defer_blower_reconcile(1000.0)
    assert len(h.timers) == 1
    h.c.fan.stop()
    assert len(h.cancelled) == 1


def test_the_press_the_remote_repeats_after_a_reconnect_is_not_new(house):
    h = house(**{CONF_FAN_REMOTE_ENTITY: REMOTE})
    h.states[REMOTE] = _state(NOW.isoformat(), event_type="timer_2h")
    h.run(h.c.fan_remote.async_start())
    assert set(h.listeners) == {REMOTE}
    h.run(h.listeners[REMOTE](_event(_state("unavailable"), h.states[REMOTE])))
    assert not h.c.fan_remote.burst_open and h.timers == []
    h.c.fan_remote.stop()
    assert h.unsubscribed == [REMOTE]


def test_a_remote_that_is_offline_at_the_start_seeds_nothing(house):
    h = house(**{CONF_FAN_REMOTE_ENTITY: REMOTE})
    h.states[REMOTE] = _state("unavailable")
    h.run(h.c.fan_remote.async_start())
    h.press("timer_2h")
    assert h.c.fan_remote.burst_open


# ---- a press of the remote ----


def test_a_press_waits_for_the_fan_and_is_dropped_when_it_never_starts(house):
    h = house(**{CONF_FAN_REMOTE_ENTITY: REMOTE})
    h.states[FAN] = _state("off")
    h.press("high")
    h.press("timer_4h", NOW + timedelta(milliseconds=300))
    assert len(h.cancelled) == 1  # the second packet replaced the first one's window
    h.fire()  # the window ends: the fan still reads off
    assert h.c.fan_remote.press_pending and not h.c.fan_remote.burst_open
    h.fire()  # nor did it start before the deadline
    assert not h.c.fan_remote.press_pending
    h.engine.fan_owner.handle_fan_manual_override.assert_not_called()


def test_the_fan_starting_confirms_the_press_with_its_timer(house):
    h = house(**{CONF_FAN_REMOTE_ENTITY: REMOTE})
    h.states[FAN] = _state("off")
    h.press("timer_4h")
    h.fire()
    h.states[FAN] = _state("on")
    h.run(h.c.fan.async_entity_changed(_event(_state("off"), _state("on"))))
    h.engine.fan_owner.handle_fan_manual_override.assert_called_once()
    assert h.engine.fan_owner.handle_fan_manual_override.call_args.kwargs["duration_override"] == 4 * 3600
    assert not h.c.fan_remote.press_pending
    h.fire()  # a deadline that fires anyway finds nothing to record
    h.engine.fan_owner.handle_fan_manual_override.assert_called_once()


def test_a_second_press_replaces_the_one_that_waits(house):
    h = house(**{CONF_FAN_REMOTE_ENTITY: REMOTE})
    h.states[FAN] = _state("off")
    for hours, at in ((2, NOW), (8, NOW + timedelta(seconds=3))):
        h.press(f"timer_{hours}h", at)
        h.fire()
    assert len(h.cancelled) == 1
    assert h.c.fan_remote.take_pending_press().timer_hours == 8.0


def test_a_window_that_collected_nothing_records_nothing(house):
    h = house()
    h.run(h.c.fan_remote._async_flush_burst())
    h.c.fan_remote._burst = fan_remote_live.PendingPress()
    h.run(h.c.fan_remote._async_flush_burst())
    h.engine.fan_owner.handle_fan_manual_override.assert_not_called()
    h.engine.fan_owner.handle_fan_speed_observed.assert_not_called()
    h.c.async_request_refresh.assert_not_awaited()


def test_a_press_time_that_cannot_be_read_has_no_age(house):
    remote = house().c.fan_remote
    assert remote._event_age_seconds("not a time") is None
    assert remote._event_age_seconds((NOW - timedelta(seconds=40)).isoformat()) == 40.0


@pytest.mark.parametrize("state", ["not a time", "unavailable"])
def test_an_unreadable_remote_resumes_no_timer(house, state):
    h = house(**{CONF_FAN_REMOTE_ENTITY: REMOTE})
    h.states[REMOTE] = _state(state, event_type="timer_4h")
    assert h.c.fan_remote.running_timer() is None


def test_a_failing_read_of_the_remote_resumes_no_timer(house):
    h = house(**{CONF_FAN_REMOTE_ENTITY: REMOTE})
    h.c.hass.states.get = MagicMock(side_effect=RuntimeError("no states"))
    assert h.c.fan_remote.running_timer() is None


# ---- ownership and commands ----


def test_a_fan_without_feedback_that_is_already_in_the_wanted_state_gets_no_command(house):
    h = house(**{CONF_FAN_STATE_FEEDBACK: False})
    h.c.readings.indoor_temp = lambda: 72.0
    h.run(h.c.fan.async_assert_command_only())
    h.run(h.c.fan.async_assert_command_only())
    assert [c.args[1] for c in h.c.hass.services.async_call.await_args_list] == ["turn_off"]
    h.engine.fan_owner.active = True
    h.run(h.c.fan.async_assert_command_only())
    assert [c.args[1] for c in h.c.hass.services.async_call.await_args_list] == ["turn_off", "turn_on"]


def test_the_end_of_a_grace_leaves_the_fan_alone_while_the_zone_cannot_be_read(house):
    h = house()
    h.engine.fan_owner.reconcile = AsyncMock()
    h.states.clear()
    h.c.fan.on_grace_ended()
    h.c.fan.on_deferred_reconcile()
    h.run(h.tasks.pop())
    h.c.automation_engine = None
    h.run(h.c.fan._async_reconcile_after_grace())
    h.engine.fan_owner.reconcile.assert_not_awaited()


def test_a_lost_thermostat_does_not_clear_the_fans_owner(house):
    h = house(**{CONF_FAN_MODE: FAN_MODE_HVAC})
    h.engine.fan_owner.active = True
    h.states.clear()
    h.c.fan.self_heal_ownership()
    h.engine.fan_owner.clear_stale_fan_ownership.assert_not_called()


def test_a_fan_mode_that_is_off_still_reads_the_blower(house):
    h = house(**{CONF_FAN_MODE: "disabled"})
    assert h.c.fan.running_for_reconcile(fan_mode_attr="on", hvac_action_attr="fan") is True
    assert h.c.fan.running_for_reconcile(fan_mode_attr="auto", hvac_action_attr="idle") is False


def test_a_new_lead_in_check_replaces_the_old_one_even_when_that_cannot_be_cancelled(house, monkeypatch):
    h = house()
    h.c.fan._lead_in_cancel = MagicMock(side_effect=RuntimeError("gone"))
    h.c.fan.defer_blower_reconcile(1000.0)
    assert len(h.timers) == 1
    monkeypatch.setattr(h.c.fan.host, "call_later", MagicMock(side_effect=RuntimeError("no timer")))
    h.c.fan.defer_blower_reconcile(1000.0)  # must not break the thermostat listener
    assert h.c.fan._lead_in_cancel is None


# ---- the Status lines ----


@pytest.mark.parametrize(
    ("balancing", "schedule", "expected"),
    [(True, False, "active"), (False, True, FAN_STATUS_THERMOSTAT), (False, False, "running (untracked)")],
)
def test_a_running_blower_is_named_by_what_runs_it(house, balancing, schedule, expected):
    h = house(**{CONF_FAN_MODE: FAN_MODE_HVAC})
    h.states[THERMOSTAT] = _state("cool", hvac_action="fan", fan_mode="on")
    h.c.fireplace.circulating = False
    h.engine.fan_owner.is_thermostat_schedule_blower = lambda: schedule
    h.c.blower_balance_trial_running = lambda: balancing
    assert h.c.fan.status() == expected and h.c.fan.hvac_status() == expected


def test_the_occupants_requests_are_named_until_they_end(house):
    h = house()
    text = h.c.fan.occupant_requests_text
    ends = NOW + timedelta(hours=1)
    ae = SimpleNamespace(fan_owner=SimpleNamespace(off_hold_until=ends, override_until=ends, override_active=True))
    assert text(ae, "thermostat").code == "fan_requests"
    assert text(ae, "fan_off") and text(ae, "fan_manual_override")
    gone = SimpleNamespace(fan_owner=SimpleNamespace(off_hold_until=NOW, override_until=ends.replace(tzinfo=None)))
    assert text(gone, "thermostat") == ""  # over, and a time that cannot be compared


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({}, "other"),
        ({"active": True}, None),
        ({"indoor": None}, None),
        ({"indoor": 70.0}, None),
        ({"_fireplace_lock": True}, "fireplace"),
        ({"hold": True}, "fan_off_hold"),
        ({"smoke": True}, "outdoor_air"),
        ({"humid": True}, "humid_air"),
        ({"outdoor": 80.0}, "outdoor_warmer"),
        ({"rate_limited_until": NOW}, "toggle_floor"),
        ({"band": None}, None),  # a failing read is not a reason
    ],
)
def test_what_keeps_the_window_cooling_fan_off_is_named(house, change, expected):
    h = house()
    ae = h.engine
    house_now = {"indoor": 76.0, "band": SimpleNamespace(on=74.0), "hold": False, "smoke": False, "humid": False}
    house_now |= {"outdoor": 65.0} | change
    ae.natural_vent.active, ae._fireplace_lock = True, False
    ae._get_indoor_temp_f = lambda: house_now["indoor"]
    ae.natural_vent.nat_vent_band_now = lambda: house_now["band"]
    ae.fan_owner.off_hold_active = lambda: house_now["hold"]
    ae.fan_limits.outdoor_air_blocked = lambda: house_now["smoke"]
    ae.fan_limits.humid_air_verdict = lambda: SimpleNamespace(blocks=house_now["humid"])
    h.c._last_outdoor_temp = house_now["outdoor"]
    for name, value in change.items():
        if name.startswith("_"):
            setattr(ae, name, value)
        elif name in ("active", "rate_limited_until"):
            setattr(ae.fan_owner, name, value)
    assert h.c.fan.nat_vent_held_by() == expected


# ---- the safety check ----


def test_a_failing_safety_hook_never_breaks_the_listener_it_follows():
    @whf_safety_live.check_after_event(MagicMock(side_effect=RuntimeError("boom")))
    async def listener(_self, _event):
        return "done"

    assert asyncio.run(listener(None, None)) == "done"


def test_the_other_thermostats_change_is_checked_and_a_failure_is_kept_inside(house):
    safety = house().c.whf_safety
    safety.request_check = MagicMock()
    safety.check_after_thermostat(_event(_state("off"), _state("cool")))
    safety.check_after_thermostat(_event(_state("cool", hvac_action="idle"), _state("cool", hvac_action="cooling")))
    assert [c.args[0] for c in safety.request_check.call_args_list] == ["thermostat_mode", "thermostat_action"]
    safety.request_check.side_effect = RuntimeError("boom")
    safety.check_after_thermostat(_event(_state("off"), _state("cool")))


def test_the_safety_check_starts_once_and_stops_with_its_timers(house, monkeypatch):
    h = house()
    ticks, stopped = [], []
    track = lambda _hass, fn, every: ticks.append((fn, every)) or (lambda: stopped.append("tick"))  # noqa: E731
    monkeypatch.setattr(whf_safety_live, "async_track_time_interval", track)
    monkeypatch.setattr(whf_safety_live, "async_at_started", lambda _hass, _fn: lambda: stopped.append("start"))
    h.c.hass.is_running = False
    safety = h.c.whf_safety
    safety.start_ticking()
    assert ticks[0][1] == timedelta(seconds=15) and safety.started_at == NOW
    assert safety.sensors_readable_for_s(NOW) == 0.0  # Home Assistant still starts: the 60 seconds have not begun
    safety.arm_unreadable_sensor_check()
    safety.stop()
    assert stopped == ["tick", "start"] and len(h.cancelled) == 1


def test_no_engine_means_no_occupant_fan_start(house):
    h = house()
    h.c.automation_engine = None
    assert h.c.whf_safety._occupant_fan_on_at(True, 30.0) is None
