"""Issue #1587 (Release 5, steps 2 and 3): rooms with their own targets, the empty-room margin, away, priority steering.

Occupant view:

* each room's "comfort demand" sensor judges the room against its OWN target: the zone's comfort range in force
  (schedule, sleep, away, time-of-use) moved by the room's target offset, so a bedroom kept 2 °F cooler reads
  "satisfied" at 68 °F when the zone holds 70-75 °F; its ``target`` attribute shows that range;
* a room whose "in use" signal is off is judged with the zone's Empty Room Margin on both sides, so an empty guest room
  is not chased; a signal that cannot be read counts as in use;
* while the zone is away or on vacation, rooms are ignored for comfort: a room is judged against the zone's setback
  itself, its ``target`` is empty and its comfort minutes stop counting;
* each room keeps a comfort score for today, the minutes its reading was outside its own target (Issue #1930)
  (``minutes_outside_target``), also on the Rooms panel;
* rooms that steer: each steers with its reading less its own offset; an empty room counts only once it has drifted
  past the margin; when the rooms that count disagree, the highest priority wins and equal ones are averaged.

Stub tier: the pure rules, the real tracker (fake clock and state machine), the real demand entity, the real engine
methods (partial instance), the Rooms panel payload, and a week-long simulation of a house with jsnyder's measured
room offsets (#1587). The real Home Assistant tier is ``tests_ha/test_room_targets_steps23_1587.py``.
"""

from __future__ import annotations

import sys
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

if "homeassistant" not in sys.modules:
    from tools.sim_harness.ha_stubs import install_ha_stubs

    install_ha_stubs()

import pytest  # noqa: E402

from custom_components.climate_advisor import room_balance, room_tracker  # noqa: E402
from custom_components.climate_advisor import room_steering as rs  # noqa: E402
from custom_components.climate_advisor import room_targets as rt  # noqa: E402
from custom_components.climate_advisor import sensor as sensor_platform  # noqa: E402
from custom_components.climate_advisor.room_demand import (  # noqa: E402
    STATE_COOL_NEEDED,
    STATE_HEAT_NEEDED,
    STATE_SATISFIED,
    STATE_UNAVAILABLE,
)
from custom_components.climate_advisor.room_tracker import (  # noqa: E402
    ATTR_MINUTES_OUTSIDE_TARGET,
    ATTR_TARGET,
    RoomDemandTracker,
)

NOW = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
BAND = {"heat": 70.0, "cool": 75.0, "context": "comfort", "provisional": False}
ROOM_ID = "a" * 32
SENSOR = "sensor.bedroom_temperature"
IN_USE = "binary_sensor.bedroom_occupancy"


def _room(**extra: Any) -> dict[str, Any]:
    return {"id": ROOM_ID, "name": "Bedroom", "sensor": SENSOR, **extra}


def _state(value: object, *, seen: datetime = NOW, unit: str = "°F") -> SimpleNamespace:
    return SimpleNamespace(
        state=str(value), attributes={"unit_of_measurement": unit}, last_reported=seen, last_updated=seen
    )


# =========================================================================== the pure rules


class TestPureRules:
    def test_rooms_are_ignored_only_away_and_on_vacation(self) -> None:
        assert rt.rooms_ignored("away") and rt.rooms_ignored("vacation")
        assert not any(rt.rooms_ignored(mode) for mode in ("home", "guest", None, ""))

    def test_a_room_steers_with_its_reading_less_its_offset(self) -> None:
        assert rt.steering_value_f(_room(target_offset=-2.0), 66.0) == 68.0
        assert rt.steering_value_f(_room(), 66.0) == 66.0

    @pytest.mark.parametrize(
        ("in_use", "value", "mode", "target", "counts"),
        [
            (True, 75.0, "heat", 70.0, True),  # in use always counts
            (True, 60.0, "heat", None, True),
            (False, 68.5, "heat", 70.0, False),  # empty, 1.5 F short: inside the 2 F margin
            (False, 68.0, "heat", 70.0, False),  # exactly the margin: not past it
            (False, 67.9, "heat", 70.0, True),  # past the margin: it counts (never freezes)
            (False, 72.0, "heat", 70.0, False),  # a warm empty room never pushes heating
            (False, 77.1, "cool", 75.0, True),
            (False, 77.0, "cool", 75.0, False),
            (False, 60.0, "heat", None, False),  # no target yet: an empty room does not count
            (False, 60.0, "off", 70.0, False),
        ],
    )
    def test_an_empty_room_counts_only_once_it_drifts_past_the_margin(
        self, in_use: bool, value: float, mode: str, target: float | None, counts: bool
    ) -> None:
        assert rt.steering_counts(in_use=in_use, value_f=value, mode=mode, target_f=target, idle_margin_f=2.0) is counts

    def test_a_negative_margin_is_no_margin(self) -> None:
        assert rt.steering_counts(in_use=False, value_f=69.9, mode="heat", target_f=70.0, idle_margin_f=-5.0)

    def test_the_highest_priority_present_wins(self) -> None:
        high, normal, low = _room(id="h", priority="high"), _room(id="n"), _room(id="l", priority="low")
        assert rt.pick_by_priority([(normal, 60.0), (high, 70.0), (low, 50.0)]) == [(high, 70.0)]
        assert rt.pick_by_priority([(normal, 60.0), (low, 50.0), (_room(id="n2"), 62.0)]) == [
            (normal, 60.0),
            (_room(id="n2"), 62.0),
        ]
        assert rt.pick_by_priority([]) == []


class TestComfortTally:
    DAY = date(2026, 12, 15)
    START = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)

    def _after(self, tally: rt.ComfortTally, now: datetime, outside: bool) -> rt.ComfortTally:
        local = now
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        return rt.tally_after(tally, now=now, day=local.date(), day_start=start, outside=outside)

    def test_time_counts_after_an_outside_judgement_until_the_next_one(self) -> None:
        t = self._after(rt.ComfortTally(), NOW, True)
        assert t.minutes == 0.0 and t.outside and t.since == NOW
        t = self._after(t, NOW + timedelta(minutes=12), False)
        assert t.minutes == pytest.approx(12.0)
        t = self._after(t, NOW + timedelta(minutes=40), True)
        assert t.minutes == pytest.approx(12.0), "time after an inside judgement does not count"

    def test_one_judgement_carries_at_most_thirty_minutes(self) -> None:
        t = self._after(rt.ComfortTally(), NOW, True)
        t = self._after(t, NOW + timedelta(hours=5), True)
        assert t.minutes == pytest.approx(rt.COMFORT_MAX_STEP_MINUTES)

    def test_a_new_day_starts_from_zero_and_counts_only_from_midnight(self) -> None:
        late = datetime(2026, 12, 15, 23, 50, tzinfo=UTC)
        t = self._after(rt.ComfortTally(day=self.DAY, minutes=90.0), late, True)
        assert t.minutes == 90.0
        t = self._after(t, late + timedelta(minutes=20), True)
        assert t.day == date(2026, 12, 16) and t.minutes == pytest.approx(10.0)

    def test_a_clock_that_moved_back_or_cannot_be_compared_counts_nothing(self) -> None:
        t = self._after(rt.ComfortTally(), NOW, True)
        assert self._after(t, NOW - timedelta(minutes=5), True).minutes == 0.0
        naive = rt.ComfortTally(day=NOW.date(), minutes=3.0, since=datetime(2026, 12, 15, 11, 0), outside=True)
        assert self._after(naive, NOW, True).minutes == 3.0


# =========================================================================== steering: the group rule


def _steer_room(room_id: str, **extra: Any) -> dict[str, Any]:
    return {"id": room_id, "name": room_id, "sensor": f"sensor.{room_id}", "drives": "heat", **extra}


def _group(
    rooms: list[dict[str, Any]], values: dict[str, float], *, in_use: dict[str, bool] | None = None, target=70.0
):
    in_use = in_use or {}
    return rs.group_reading(
        rooms,
        "heat",
        is_active=lambda room: True,
        read_f=lambda room: values.get(room["id"]),
        value_of=rt.steering_value_f,
        counts=lambda room, value: rt.steering_counts(
            in_use=in_use.get(room["id"], True), value_f=value, mode="heat", target_f=target, idle_margin_f=2.0
        ),
        pick=rt.pick_by_priority,
    )


class TestPrioritySteering:
    def test_a_high_priority_room_wins_over_normal_ones(self) -> None:
        rooms = [_steer_room("a", priority="high"), _steer_room("b"), _steer_room("c")]
        reading = _group(rooms, {"a": 71.0, "b": 62.0, "c": 63.0})
        assert reading.used_ids == ("a",) and reading.average_f == 71.0
        assert reading.active_ids == ("a", "b", "c")

    def test_equal_priorities_are_averaged_as_before(self) -> None:
        rooms = [_steer_room("a"), _steer_room("b")]
        assert _group(rooms, {"a": 62.0, "b": 66.0}).average_f == 64.0

    def test_a_high_priority_room_that_does_not_read_leaves_the_others_in_charge(self) -> None:
        rooms = [_steer_room("a", priority="high"), _steer_room("b"), _steer_room("c", priority="low")]
        reading = _group(rooms, {"b": 62.0, "c": 50.0})
        assert reading.used_ids == ("b",) and reading.average_f == 62.0

    def test_each_room_steers_against_its_own_target(self) -> None:
        rooms = [_steer_room("a", target_offset=-2.0), _steer_room("b", target_offset=2.0)]
        reading = _group(rooms, {"a": 66.0, "b": 70.0})  # both 2 F under their own targets (68 and 72)
        assert reading.average_f == pytest.approx(68.0)

    def test_an_empty_room_counts_only_past_the_margin_and_by_its_priority(self) -> None:
        rooms = [_steer_room("guest", priority="high", in_use_entity="b.g"), _steer_room("office")]
        values = {"guest": 69.0, "office": 66.0}
        reading = _group(rooms, values, in_use={"guest": False})
        assert reading.used_ids == ("office",), "an empty guest room 1 F short is not chased"
        values["guest"] = 66.5
        reading = _group(rooms, values, in_use={"guest": False})
        assert reading.used_ids == ("guest",), "past the margin it counts again, with its own priority"

    def test_without_the_new_arguments_the_1_0_17_rule_holds(self) -> None:
        rooms = [_steer_room("a", priority="high", target_offset=-3.0), _steer_room("b")]
        reading = rs.group_reading(rooms, "heat", is_active=lambda r: True, read_f=lambda r: {"a": 60.0}.get(r["id"]))
        assert reading.used_ids == ("a",) and reading.average_f == 60.0

    def test_a_value_that_is_not_finite_is_left_out(self) -> None:
        rooms = [_steer_room("a"), _steer_room("b")]
        reading = rs.group_reading(
            rooms,
            "heat",
            is_active=lambda r: True,
            read_f=lambda r: 60.0,
            value_of=lambda room, value: float("nan") if room["id"] == "a" else value,
        )
        assert reading.used_ids == ("b",)


class TestWhileInUse:
    @pytest.mark.parametrize(("state", "active"), [("on", True), ("off", False), ("unavailable", True), (None, True)])
    def test_while_in_use_follows_the_one_in_use_rule(self, state: str | None, active: bool) -> None:
        from datetime import time

        room = {"drives": "heat", "when": "occupancy", "in_use_entity": IN_USE}
        assert rs.room_when_active(room, now=time(12), in_sleep_window=False, occupancy_state=state) is active
        assert rt.room_in_use(room, state) is active, "steering and the idle band agree on every state"


# =========================================================================== the engine


def _engine(rooms: list[dict[str, Any]], states: dict[str, Any], *, mode="heat", target=70.0, config=None):
    from custom_components.climate_advisor.automation import AutomationEngine

    engine = object.__new__(AutomationEngine)
    engine.config = {"sleep_time": "22:30:00", "wake_time": "06:30:00", "rooms": rooms, **(config or {})}
    engine.hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
    engine._remote_target_mode = mode
    engine._remote_target_f = target
    return engine


def test_the_engine_group_applies_offsets_in_use_and_priority(monkeypatch) -> None:
    from custom_components.climate_advisor import automation

    monkeypatch.setattr(automation.dt_util, "utcnow", lambda: NOW)
    monkeypatch.setattr(automation.dt_util, "now", lambda: NOW)
    rooms = [
        _steer_room("kid", priority="high", in_use_entity="input_boolean.kid", target_offset=1.0),
        _steer_room("office"),
        _steer_room("guest", in_use_entity="binary_sensor.guest"),
    ]
    states = {
        "sensor.kid": _state(69.5),
        "sensor.office": _state(64.0),
        "sensor.guest": _state(66.0),
        "input_boolean.kid": SimpleNamespace(state="on"),
        "binary_sensor.guest": SimpleNamespace(state="off"),
    }
    engine = _engine(rooms, states)
    reading = engine.steering.room_group_reading("heat")
    assert reading.used_ids == ("kid",) and reading.average_f == pytest.approx(68.5), "the kid's room (high) wins"
    states["input_boolean.kid"] = SimpleNamespace(state="off")  # the kid left: 68.5 F is inside the 2 F margin
    reading = engine.steering.room_group_reading("heat")
    assert reading.used_ids == ("office", "guest"), "the empty guest room is 4 F short, past its margin"
    assert reading.average_f == pytest.approx(65.0)
    states["sensor.guest"] = _state(69.0)
    assert engine.steering.room_group_reading("heat").used_ids == ("office",)
    # The cooling group is judged against no target while the loop heats: its empty rooms do not count.
    assert engine.steering.room_group_reading("cool").used_ids == ()
    # A custom margin from Room settings.
    engine.config["room_idle_margin_f"] = 0.5
    assert engine.steering.room_group_reading("heat").used_ids == ("kid",), (
        "1.5 F short is past a 0.5 F margin: high wins again"
    )


# =========================================================================== the tracker and the demand entity


class _Clock:
    def __init__(self) -> None:
        self.now = NOW

    def utcnow(self) -> datetime:
        return self.now


def _tracker(
    monkeypatch, states: dict[str, Any], *, room=None, occupancy="home", config=None, band=BAND, restored=None
):
    clock = _Clock()
    monkeypatch.setattr(room_tracker, "dt_util", SimpleNamespace(utcnow=clock.utcnow, as_local=lambda moment: moment))
    monkeypatch.setattr(room_tracker, "async_call_later", lambda _h, _d, _a: lambda: None)
    subscriptions: list[tuple[str, list[str], Any]] = []
    monkeypatch.setattr(
        room_tracker,
        "async_track_state_change_event",
        lambda _hass, ids, action: subscriptions.append(("change", list(ids), action)) or (lambda: None),
    )
    monkeypatch.setattr(room_tracker, "async_track_state_report_event", lambda _h, _ids, _a: lambda: None)
    coordinator = SimpleNamespace(
        config={"temp_unit": "fahrenheit", "climate_entity": "climate.house", **(config or {})},
        automation_enabled=True,
        _occupancy_mode=occupancy,
        chart=SimpleNamespace(hvac_action=lambda: "heating"),
        readings=SimpleNamespace(companion_temp_sensors=lambda: ()),
        last_update_success=True,
        _restored_room_comfort=restored or {},
    )
    states.setdefault("climate.house", SimpleNamespace(state="heat", attributes={"current_temperature": 71.0}))
    hass = SimpleNamespace(states=SimpleNamespace(get=states.get))
    tracker = RoomDemandTracker(hass, coordinator, [room or _room()], lambda: band)
    tracker.clock, tracker.subscriptions, tracker.coordinator = clock, subscriptions, coordinator  # type: ignore[attr-defined]
    return tracker


class TestOwnTarget:
    def test_a_room_is_judged_against_the_zone_band_moved_by_its_offset(self, monkeypatch) -> None:
        states = {SENSOR: _state(69.0)}
        tracker = _tracker(monkeypatch, states, room=_room(target_offset=-2.0))
        tracker.async_start()
        reading = tracker.reading(ROOM_ID)
        assert reading.state == STATE_SATISFIED, "69 F is inside the bedroom's own 68-73 F"
        assert (reading.target_low_f, reading.target_high_f) == (68.0, 73.0)
        assert (reading.own_low_f, reading.own_high_f) == (68.0, 73.0) and reading.in_use is True
        tracker.clock.now += timedelta(minutes=10)
        states[SENSOR] = _state(74.0, seen=tracker.clock.now)
        reading = tracker.refresh(ROOM_ID)
        assert reading.state == STATE_COOL_NEEDED and reading.delta_f == pytest.approx(1.0)

    def test_without_an_offset_nothing_changes(self, monkeypatch) -> None:
        tracker = _tracker(monkeypatch, {SENSOR: _state(69.0)})
        tracker.async_start()
        reading = tracker.reading(ROOM_ID)
        assert reading.state == STATE_HEAT_NEEDED and (reading.target_low_f, reading.target_high_f) == (70.0, 75.0)

    def test_a_room_not_in_use_gets_the_empty_room_margin_and_follows_its_signal(self, monkeypatch) -> None:
        states = {SENSOR: _state(68.5), IN_USE: SimpleNamespace(state="off")}
        tracker = _tracker(monkeypatch, states, room=_room(in_use_entity=IN_USE))
        tracker.async_start()
        reading = tracker.reading(ROOM_ID)
        assert reading.state == STATE_SATISFIED and reading.in_use is False
        assert (reading.target_low_f, reading.target_high_f) == (68.0, 77.0), "judged band: 70-75 widened by 2 F"
        assert (reading.own_low_f, reading.own_high_f) == (70.0, 75.0), "its target itself is not widened"
        # The tracker follows the in-use signal and re-decides the room the moment it changes.
        (handler,) = [action for kind, ids, action in tracker.subscriptions if ids == [IN_USE]]
        tracker.clock.now += timedelta(minutes=10)  # past the minimum hold of the first answer
        states[IN_USE] = SimpleNamespace(state="on")
        handler(SimpleNamespace(data={"entity_id": IN_USE}))
        assert tracker.reading(ROOM_ID).state == STATE_HEAT_NEEDED and tracker.reading(ROOM_ID).in_use is True

    def test_an_unreadable_signal_counts_as_in_use_and_the_margin_is_a_setting(self, monkeypatch) -> None:
        states = {SENSOR: _state(67.0), IN_USE: SimpleNamespace(state="unavailable")}
        tracker = _tracker(monkeypatch, states, room=_room(in_use_entity=IN_USE), config={"room_idle_margin_f": 4.0})
        tracker.async_start()
        assert tracker.reading(ROOM_ID).in_use is True and tracker.reading(ROOM_ID).state == STATE_HEAT_NEEDED
        states[IN_USE] = SimpleNamespace(state="off")
        tracker.clock.now += timedelta(minutes=10)
        reading = tracker.refresh(ROOM_ID)
        assert reading.state == STATE_SATISFIED and reading.target_low_f == 66.0

    @pytest.mark.parametrize("mode", ["away", "vacation"])
    def test_away_and_vacation_ignore_the_room_and_judge_against_the_setback(self, monkeypatch, mode: str) -> None:
        setback = {"heat": 62.0, "cool": 80.0, "context": mode, "provisional": False}
        states = {SENSOR: _state(63.0), IN_USE: SimpleNamespace(state="off")}
        room = _room(target_offset=3.0, in_use_entity=IN_USE)
        tracker = _tracker(monkeypatch, states, room=room, occupancy=mode, band=setback)
        tracker.async_start()
        reading = tracker.reading(ROOM_ID)
        assert reading.state == STATE_SATISFIED, "the offset and the empty-room margin do not apply away"
        assert (reading.target_low_f, reading.target_high_f) == (62.0, 80.0)
        assert reading.own_low_f is None and reading.own_high_f is None and reading.in_use is None
        states[SENSOR] = _state(60.0)
        tracker.clock.now += timedelta(minutes=10)
        assert tracker.refresh(ROOM_ID).state == STATE_HEAT_NEEDED, "below the setback still shows: pipes"
        tracker.clock.now += timedelta(minutes=20)
        assert tracker.refresh(ROOM_ID).minutes_outside == 0, "no comfort minutes while rooms are ignored"

    def test_a_tracker_without_in_use_signals_subscribes_to_none(self, monkeypatch) -> None:
        tracker = _tracker(monkeypatch, {SENSOR: _state(72.0)})
        tracker.async_start()
        assert [ids for _kind, ids, _a in tracker.subscriptions] == [[SENSOR], ["climate.house"]]


class TestComfortScore:
    def test_minutes_outside_its_own_target_count_and_show(self, monkeypatch) -> None:
        states = {SENSOR: _state(67.0)}
        tracker = _tracker(monkeypatch, states, room=_room(target_offset=-2.0))
        tracker.async_start()
        assert tracker.reading(ROOM_ID).state == STATE_HEAT_NEEDED
        for _ in range(4):  # four 5-minute reports while the room stays cold
            tracker.clock.now += timedelta(minutes=5)
            states[SENSOR] = _state(67.0, seen=tracker.clock.now)
            tracker.refresh(ROOM_ID)
        assert tracker.reading(ROOM_ID).minutes_outside == 20
        tracker.clock.now += timedelta(minutes=10)
        states[SENSOR] = _state(69.0, seen=tracker.clock.now)
        assert tracker.refresh(ROOM_ID).minutes_outside == 30, "the 10 minutes before it warmed still count"
        tracker.clock.now += timedelta(minutes=30)
        states[SENSOR] = _state(69.0, seen=tracker.clock.now)
        assert tracker.refresh(ROOM_ID).minutes_outside == 30, "time inside its target does not count"

    def test_an_unavailable_room_keeps_its_minutes_but_adds_none(self, monkeypatch) -> None:
        states = {SENSOR: _state(60.0)}
        tracker = _tracker(monkeypatch, states)
        tracker.async_start()
        tracker.clock.now += timedelta(minutes=15)
        states[SENSOR] = _state("unavailable", seen=tracker.clock.now)
        assert tracker.refresh(ROOM_ID).minutes_outside == 15
        tracker.clock.now += timedelta(minutes=15)
        reading = tracker.refresh(ROOM_ID)
        assert reading.state == STATE_UNAVAILABLE and reading.minutes_outside == 15

    def test_a_failed_evaluation_keeps_the_minutes(self, monkeypatch) -> None:
        states = {SENSOR: _state(60.0)}
        tracker = _tracker(monkeypatch, states)
        tracker.async_start()
        tracker.clock.now += timedelta(minutes=7)
        tracker.refresh(ROOM_ID)

        def _boom():
            raise RuntimeError("band")

        tracker._band = _boom
        assert tracker.refresh(ROOM_ID).minutes_outside == 7

    def test_the_demand_entity_shows_the_target_and_the_minutes_in_the_zone_unit(self, monkeypatch) -> None:
        tracker = _tracker(monkeypatch, {SENSOR: _state(19.0, unit="°C")}, config={"temp_unit": "celsius"})
        tracker._rooms[ROOM_ID] = _room(target_offset=-1.8)
        tracker.async_start()
        entity = sensor_platform.ClimateAdvisorRoomDemandSensor(
            tracker.coordinator, SimpleNamespace(entry_id="z", title="House"), tracker, _room()
        )
        entity.async_write_ha_state = MagicMock()
        attrs = entity.extra_state_attributes
        assert attrs[ATTR_TARGET] == {"low": 20.1, "high": 22.9}  # 68.2-73.2 F shown in Celsius
        assert attrs[ATTR_MINUTES_OUTSIDE_TARGET] == 0
        assert attrs["target_low"] == 20.1 and attrs["target_high"] == 22.9

    def test_away_shows_no_target(self, monkeypatch) -> None:
        tracker = _tracker(monkeypatch, {SENSOR: _state(70.0)}, occupancy="away")
        tracker.async_start()
        entity = sensor_platform.ClimateAdvisorRoomDemandSensor(
            tracker.coordinator, SimpleNamespace(entry_id="z", title="House"), tracker, _room()
        )
        assert entity.extra_state_attributes[ATTR_TARGET] is None


# =========================================================================== the Rooms panel payload


def test_the_rooms_panel_payload_carries_the_target_in_use_and_minutes() -> None:
    rooms = [_room(), {"id": "b" * 32, "name": "Den", "sensor": "sensor.den"}]
    live = {
        ROOM_ID: room_balance.LiveRoom(
            STATE_HEAT_NEEDED, 67.0, target_low_f=68.0, target_high_f=73.0, in_use=False, minutes_outside_target=42
        ),
    }
    out = room_balance.build_room_balance(
        rows=[], rooms=rooms, main_entity="sensor.hall", live=live, unit="celsius", now=NOW, zone_hvac_action=None
    )
    first, second = out["rooms"]
    assert first["target"] == {"low": 20.0, "high": 22.8}
    assert first["in_use"] is False and first["minutes_outside_target"] == 42
    assert second["target"] is None and second["in_use"] is None and second["minutes_outside_target"] is None
    no_target = room_balance.build_room_balance(
        rows=[],
        rooms=[_room()],
        main_entity="sensor.hall",
        live={ROOM_ID: room_balance.LiveRoom(STATE_SATISFIED, 70.0)},
        unit="fahrenheit",
        now=NOW,
        zone_hvac_action=None,
    )
    assert no_target["rooms"][0]["target"] is None, "away (no own target): no target block"


# =========================================================================== simulation: jsnyder's measured offsets


# jsnyder's measured offsets from the thermostat room while heating (#1587, short cycles / long cycles).
MEASURED = {
    "basement_bath": (1.7, 3.4),
    "back_porch": (-2.8, -4.3),
    "back_bedroom": (-1.5, -2.7),
    "basement_bedroom": (0.6, 1.3),
    "finlay": (-3.1, -3.0),
}


def _week(monkeypatch, rooms: list[dict[str, Any]], *, in_use_by_hour=None, config=None) -> dict[str, int]:
    """Seven winter days, 5-minute steps: the main sensor cycles 69.5-71 F (band 70-75); short cycles by day, long ones
    at night (the offsets double for rooms near or far from the air handler). Returns each room's minutes outside its
    own target on the last day."""
    states: dict[str, Any] = {}
    trackers = {}
    for room in rooms:
        tracker = _tracker(monkeypatch, states, room=room, config=config)
        trackers[room["id"]] = tracker
    clock = _Clock()
    for tracker in trackers.values():
        tracker.clock = clock  # type: ignore[attr-defined]
    monkeypatch.setattr(room_tracker, "dt_util", SimpleNamespace(utcnow=clock.utcnow, as_local=lambda moment: moment))
    start = clock.now = datetime(2026, 12, 8, 0, 0, tzinfo=UTC)
    for step in range(7 * 24 * 12):
        clock.now = start + timedelta(minutes=5 * step)
        hour = clock.now.hour
        long_cycles = hour < 7 or hour >= 21
        main = 69.5 + 1.5 * ((step % 6) / 5.0)
        for room in rooms:
            short, long = MEASURED[room["id"]]
            states[room["sensor"]] = _state(round(main + (long if long_cycles else short), 1), seen=clock.now)
            entity = room_targets_in_use_entity(room)
            if entity:
                states[entity] = SimpleNamespace(state="on" if in_use_by_hour(room["id"], hour) else "off")
            if step == 0:
                trackers[room["id"]].async_start()
            else:
                trackers[room["id"]].refresh(room["id"])
    return {room_id: trackers[room_id].reading(room_id).minutes_outside for room_id in trackers}


def room_targets_in_use_entity(room: dict[str, Any]) -> str | None:
    return rt.room_in_use_entity(room)


def test_a_week_with_measured_offsets_targets_change_what_counts_as_uncomfortable(monkeypatch) -> None:
    plain = [{"id": rid, "name": rid, "sensor": f"sensor.{rid}"} for rid in MEASURED]
    before = _week(monkeypatch, plain)
    # Against the zone's own 70-75 F the three cold rooms are uncomfortable all day; the warm ones stay inside.
    assert min(before["finlay"], before["back_porch"], before["back_bedroom"]) > 20 * 60
    assert before["basement_bedroom"] == 0 and before["basement_bath"] == 0
    # The household accepts the porch and the back bedroom a little cooler (their own targets); Finlay's room is only
    # used at night, and by day his room is empty.
    targeted = [
        {**plain[0]},
        {**plain[1], "target_offset": -3.0},
        {**plain[2], "target_offset": -2.0},
        {**plain[3]},
        {**plain[4], "in_use_entity": "binary_sensor.finlay"},
    ]
    night = lambda rid, hour: hour < 7 or hour >= 20  # noqa: E731
    after = _week(monkeypatch, targeted, in_use_by_hour=night)
    # Issue #1930: every minute just past an edge now counts (no 0.5 F demand latch), so the porch's short dips under
    # its lowered target still count; its time outside still drops by about half.
    assert after["back_bedroom"] < before["back_bedroom"] / 2 and after["back_porch"] < before["back_porch"] * 0.6
    assert after["finlay"] == before["finlay"], "3 F short is past the 2 F margin: an empty room still never freezes"
    assert after["basement_bath"] == 0 and after["basement_bedroom"] == 0
    # With a wider Empty Room Margin (Room settings, 4 F) Finlay's empty room by day is no longer chased.
    wider = _week(monkeypatch, targeted, in_use_by_hour=night, config={"room_idle_margin_f": 4.0})
    assert wider["finlay"] < before["finlay"] - 8 * 60
    assert wider["finlay"] > 6 * 60, "his room 3 F short at night is still counted: the zone cannot fix a register"


def test_a_week_with_measured_offsets_priority_decides_which_room_steers() -> None:
    """The steering value over the same week: with Finlay's room high priority at night it alone steers."""
    rooms = [_steer_room(rid) for rid in MEASURED]
    rooms[4]["priority"] = "high"
    for main in (69.5, 70.0, 71.0):
        values = {rid: main + long for rid, (_short, long) in MEASURED.items()}
        reading = _group(rooms, values)
        assert reading.used_ids == ("finlay",) and reading.average_f == pytest.approx(main - 3.0)
        rooms_equal = [_steer_room(rid) for rid in MEASURED]
        assert _group(rooms_equal, values).average_f == pytest.approx(main + (3.4 - 4.3 - 2.7 + 1.3 - 3.0) / 5)


# =========================================================================== the comfort score survives a restart

TODAY = NOW.date()


class TestRoomComfortState:
    """Owner decision on #1587: today's comfort minutes are kept in the zone's state file under ``room_comfort``."""

    def test_today_s_minutes_round_trip_and_older_days_are_left_out(self) -> None:
        tallies = {
            ROOM_ID: rt.ComfortTally(day=TODAY, minutes=42.5, since=NOW, outside=True),
            "b" * 32: rt.ComfortTally(day=TODAY - timedelta(days=1), minutes=90.0),
        }
        saved = rt.room_comfort_to_state(tallies, TODAY)
        assert saved == {"version": 1, "day": "2026-12-15", "minutes": {ROOM_ID: 42.5}}
        assert rt.room_comfort_from_state(saved, today=TODAY, room_ids=[ROOM_ID, "b" * 32]) == {ROOM_ID: 42.5}

    def test_another_day_starts_at_zero_and_a_deleted_room_is_dropped(self) -> None:
        saved = {"version": 1, "day": "2026-12-15", "minutes": {ROOM_ID: 42.5, "gone": 10.0}}
        assert rt.room_comfort_from_state(saved, today=TODAY + timedelta(days=1), room_ids=[ROOM_ID]) == {}
        assert rt.room_comfort_from_state(saved, today=TODAY, room_ids=[ROOM_ID]) == {ROOM_ID: 42.5}

    @pytest.mark.parametrize(
        "raw",
        [
            None,
            "garbage",
            {"version": 2, "day": "2026-12-15", "minutes": {ROOM_ID: 5.0}},
            {"version": 1, "day": "2026-12-15", "minutes": ["not", "a", "dict"]},
            {"version": 1, "minutes": {ROOM_ID: 5.0}},
        ],
    )
    def test_a_missing_or_malformed_entry_reads_as_nothing(self, raw: Any) -> None:
        assert rt.room_comfort_from_state(raw, today=TODAY, room_ids=[ROOM_ID]) == {}

    def test_values_that_are_not_minutes_are_dropped(self) -> None:
        saved = {
            "version": 1,
            "day": "2026-12-15",
            "minutes": {"a": -1.0, "b": float("nan"), "c": True, "d": "12", "e": 7},
        }
        assert rt.room_comfort_from_state(saved, today=TODAY, room_ids="abcde") == {"e": 7.0}

    def test_the_tracker_continues_today_s_count_without_counting_the_restart(self, monkeypatch) -> None:
        states = {SENSOR: _state(67.0)}
        restored = {ROOM_ID: rt.restored_tally(40.0, TODAY), "gone": rt.restored_tally(9.0, TODAY)}
        tracker = _tracker(monkeypatch, states, room=_room(target_offset=-2.0), restored=restored)
        tracker.async_start()
        assert tracker.reading(ROOM_ID).minutes_outside == 40, "the restart itself adds nothing"
        tracker.clock.now += timedelta(minutes=5)
        states[SENSOR] = _state(67.0, seen=tracker.clock.now)
        assert tracker.refresh(ROOM_ID).minutes_outside == 45
        assert set(tracker.comfort_tallies()) == {ROOM_ID}, "a room that no longer exists is not kept"

    def test_the_coordinator_saves_the_live_count_and_reads_back_today_s_only(self, monkeypatch) -> None:
        from custom_components.climate_advisor import coordinator as coordinator_module
        from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator

        monkeypatch.setattr(coordinator_module.dt_util, "now", lambda: NOW)
        coord = SimpleNamespace(config={"rooms": [{"id": ROOM_ID, "name": "Bedroom", "sensor": SENSOR}]})
        coord.room_tracker = None
        ClimateAdvisorCoordinator._restore_room_comfort(
            coord, {"version": 1, "day": "2026-12-15", "minutes": {ROOM_ID: 12.0, "gone": 3.0}}
        )
        assert coord._restored_room_comfort == {ROOM_ID: rt.ComfortTally(day=TODAY, minutes=12.0)}
        # Before the room sensors start, a save keeps what was read back instead of erasing it.
        assert ClimateAdvisorCoordinator._room_comfort_to_state(coord)["minutes"] == {ROOM_ID: 12.0}
        coord.room_tracker = SimpleNamespace(
            comfort_tallies=lambda: {ROOM_ID: rt.ComfortTally(day=TODAY, minutes=20.0, since=NOW)}
        )
        assert ClimateAdvisorCoordinator._room_comfort_to_state(coord) == {
            "version": 1,
            "day": "2026-12-15",
            "minutes": {ROOM_ID: 20.0},
        }
        ClimateAdvisorCoordinator._restore_room_comfort(
            coord, {"version": 1, "day": "2026-12-14", "minutes": {ROOM_ID: 12.0}}
        )
        assert coord._restored_room_comfort == {}, "yesterday's minutes start again at 0"
