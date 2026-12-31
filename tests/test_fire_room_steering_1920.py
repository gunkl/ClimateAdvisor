"""Issue #1920: the fireplace room is left out of room steering and blower balancing while the fire burns.

Occupant story: the living room has the fireplace and steers heating with the office. With Fire Holds Heating at Away
off, the fire made the living room hot, its reading held the thermostat back and the office went cold. Now, while the
fire burns and until the living room is back within about 1 F of the main sensor (at most 6 hours after the fire goes
out; 4 hours when its sensor reads nothing), the living room is left out: the office steers. If the living room is the
only room that would count, steering stands down and the Rooms card says why. Balancing ignores it too.

The fireplace room is the room marked "Has the fireplace" (stored ``fireplace: True``); with none marked, the room
whose sensor is the zone's Fireplace Room Sensor.

Tiers: the pure rules; the real coordinator + engine under FakeHass (``tests/test_fireplace_1545.Fire``); the real
options flow step handlers.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest

from tools.sim_harness.ha_stubs import install_ha_stubs

install_ha_stubs()

from custom_components.climate_advisor import fireplace as fp  # noqa: E402
from custom_components.climate_advisor import room_balance, rooms  # noqa: E402
from custom_components.climate_advisor import room_steering as rs  # noqa: E402
from custom_components.climate_advisor import room_steering_live as rsl  # noqa: E402
from custom_components.climate_advisor.blower_learning import RunObserver, Sample  # noqa: E402
from tests.test_fireplace_1545 import ROOM, Fire  # noqa: E402

LIVING = "living0000000000000000000000000a"
OFFICE = "office0000000000000000000000000b"
OFFICE_SENSOR = "sensor.office_temp"
FIRE_REASON = "fireplace_room"
DUPLICATE_ERROR = "room_fireplace_duplicate"
NOW = datetime(2026, 12, 17, 20, 0, tzinfo=UTC)


def _room(room_id: str, sensor: str, **extra: Any) -> dict[str, Any]:
    return {"id": room_id, "name": room_id[:6], "sensor": sensor, **extra}


# =========================================================================== which room is the fireplace room


class TestWhichRoom:
    def test_the_marked_room_is_the_fireplace_room(self) -> None:
        listed = [_room(OFFICE, OFFICE_SENSOR), _room(LIVING, "sensor.living_far_wall", fireplace=True)]
        assert rooms.fire_room(listed, ROOM)["id"] == LIVING, "the mark wins over the Fireplace Room Sensor"

    def test_with_none_marked_the_fireplace_room_sensors_room_counts(self) -> None:
        listed = [_room(OFFICE, OFFICE_SENSOR), _room(LIVING, ROOM)]
        assert rooms.fire_room(listed, ROOM)["id"] == LIVING
        assert rooms.fire_room(listed, None) is None
        assert rooms.fire_room(listed, "sensor.elsewhere") is None

    def test_a_room_saved_before_1_0_54_has_no_fireplace(self) -> None:
        old = _room(LIVING, ROOM)
        assert rooms.room_has_fireplace(old) is False
        assert rooms.room_has_fireplace({**old, "fireplace": "yes"}) is False, "only a stored True counts"

    def test_only_one_room_can_have_the_fireplace(self) -> None:
        listed = [_room(LIVING, ROOM, fireplace=True), _room(OFFICE, OFFICE_SENSOR)]
        assert rooms.fireplace_form_error(True, listed, OFFICE) == DUPLICATE_ERROR
        assert rooms.fireplace_form_error(True, listed, LIVING) is None, "editing the room that has it"
        assert rooms.fireplace_form_error(False, listed, OFFICE) is None
        assert rooms.fireplace_fields(True) == {"fireplace": True}
        assert rooms.fireplace_fields(False) == {}, "the default is not stored"


# =========================================================================== the pure steering rules


def _group(values: dict[str, float], *, excluded: str | None = None) -> rs.GroupReading:
    listed = [_room(LIVING, ROOM, drives="heat"), _room(OFFICE, OFFICE_SENSOR, drives="heat")]
    return rs.group_reading(
        listed,
        "heat",
        is_active=lambda room: True,
        read_f=lambda room: values.get(room["id"]),
        excluded=lambda room: room["id"] == excluded,
    )


class TestGroupRule:
    def test_the_fireplace_room_is_left_out_of_the_group(self) -> None:
        both = _group({LIVING: 78.0, OFFICE: 64.0})
        assert both.average_f == pytest.approx(71.0), "the control: the hot room lifts the group"
        fire = _group({LIVING: 78.0, OFFICE: 64.0}, excluded=LIVING)
        assert fire.average_f == pytest.approx(64.0) and fire.used_ids == (OFFICE,)
        assert fire.active_ids == (OFFICE,) and fire.excluded_ids == (LIVING,)

    def test_the_fireplace_room_alone_gives_no_reading(self) -> None:
        fire = _group({LIVING: 78.0}, excluded=LIVING)
        assert fire.average_f is None and fire.used_ids == () and fire.excluded_ids == (LIVING,)


def _snapshot(heating: rs.GroupReading, *, active: bool = False) -> rsl.SteeringSnapshot:
    empty = rs.GroupReading("cool", (), (), None)
    return rsl.SteeringSnapshot(
        heat_demand=False,
        cool_demand=False,
        heating=heating,
        cooling=empty,
        priority="heating" if active else "none",
        active=active,
        mode="heat",
        loop_state=None,
        gate_reason=None,
        comfort_target_f=68.0,
        target_heat_f=68.0,
        target_cool_f=74.0,
        offset_f=0.0,
        automation_enabled=True,
        context=None,
        thermostat_mode="heat",
    )


class TestRoomsCardReason:
    def test_with_only_the_fireplace_room_the_card_says_it_is_left_out(self) -> None:
        snap = _snapshot(_group({LIVING: 78.0}, excluded=LIVING))
        assert rsl.steering_reason(snap) == FIRE_REASON
        assert FIRE_REASON in rsl.STEERING_REASONS

    def test_another_room_that_counts_steers(self) -> None:
        snap = _snapshot(_group({LIVING: 78.0, OFFICE: 64.0}, excluded=LIVING), active=True)
        assert rsl.steering_reason(snap) is None

    def test_the_card_payload_lists_the_room_left_out(self) -> None:
        snap = _snapshot(_group({LIVING: 78.0, OFFICE: 64.0}, excluded=LIVING))
        inputs = rsl.SteeringCardInputs(snapshot=snap, rooms=((LIVING, "heat"), (OFFICE, "heat")))
        card = rsl.steering_card(inputs, [], NOW, "fahrenheit")
        assert card["groups"]["heating"]["excluded_ids"] == [LIVING]
        assert card["groups"]["cooling"]["excluded_ids"] == []


# =========================================================================== the after-heat tail


def test_a_fire_room_that_reads_nothing_uses_the_fixed_tail() -> None:
    session = fp.FireplaceSession()
    session.start(NOW)
    session.stop(NOW)
    early = NOW + timedelta(seconds=fp.TAIL_FIXED_S - 60)
    assert session.masks_learning(early, room_f=None, main_f=68.0, has_room_sensor=True)
    later = NOW + timedelta(seconds=fp.TAIL_FIXED_S)
    assert not session.masks_learning(later, room_f=None, main_f=68.0, has_room_sensor=True)
    assert session.off_at is None


# =========================================================================== the real coordinator and engine


def _fire(**cfg: Any) -> Fire:
    cfg.setdefault("fireplace_heat_hold", False)
    return Fire(**cfg)


def _office(f: Fire, minutes: float, value: float) -> None:
    f.feed(minutes, type="remote_sensor_report", entity=OFFICE_SENSOR, value_f=value, unit="°F")


def _living_room_house(**extra: Any) -> list[dict[str, Any]]:
    return [_room(LIVING, ROOM, drives="heat", **extra), _room(OFFICE, OFFICE_SENSOR, drives="heat")]


def _heat_ids(f: Fire) -> tuple[tuple[str, ...], tuple[str, ...]]:
    reading = f.engine.steering.room_group_reading("heat")
    return reading.used_ids, reading.excluded_ids


def test_the_fire_room_is_left_out_while_it_burns_and_until_it_cools_back() -> None:
    f = _fire(rooms=_living_room_house())  # none marked: the Fireplace Room Sensor's room
    try:
        _office(f, 0, 65.0)
        f.room(0, 68.0)
        assert f.coord.fireplace.excluded_room_id() is None
        assert _heat_ids(f) == ((LIVING, OFFICE), ()), "no fire: both rooms steer"
        f.set_signal(10, "on")
        f.room(60, 78.0)
        _office(f, 60, 65.0)
        f.go(65)
        assert f.coord.fireplace.excluded_room_id() == LIVING
        assert _heat_ids(f) == ((OFFICE,), (LIVING,)), "the fire burns: the office steers"
        assert f.engine.steering.room_group_reading("heat").average_f == pytest.approx(65.0)
        f.set_signal(120, "off")
        f.room(125, 74.0)
        _office(f, 125, 65.0)
        f.go(130)
        assert _heat_ids(f) == ((OFFICE,), (LIVING,)), "the fire is out but the room is still hot: still left out"
        f.room(150, 68.5)  # back within 1 F of the main sensor (68)
        _office(f, 150, 65.0)
        f.go(160)
        assert f.coord.fireplace.excluded_room_id() is None
        assert _heat_ids(f) == ((LIVING, OFFICE), ()), "back near the main sensor: it steers again"
    finally:
        f.close()


def test_a_room_that_stays_warm_comes_back_after_six_hours_at_most() -> None:
    f = _fire(rooms=_living_room_house())
    try:
        f.set_signal(10, "on")
        f.room(30, 75.0)
        f.set_signal(40, "off")
        for minute in range(60, 40 + 360, 30):
            f.room(minute, 75.0)
            _office(f, minute, 65.0)
        f.go(40 + 355)
        assert f.coord.fireplace.excluded_room_id() == LIVING
        f.room(40 + 365, 75.0)
        _office(f, 40 + 365, 65.0)
        f.go(40 + 370)
        assert f.coord.fireplace.excluded_room_id() is None, "six hours after the fire went out it counts again"
    finally:
        f.close()


def test_the_marked_room_is_judged_on_its_own_sensor() -> None:
    far_wall = "sensor.living_far_wall"
    listed = [_room(LIVING, far_wall, drives="heat", fireplace=True), _room(OFFICE, OFFICE_SENSOR, drives="heat")]
    f = _fire(rooms=listed)
    try:
        f.set_signal(10, "on")
        f.feed(20, type="remote_sensor_report", entity=far_wall, value_f=76.0, unit="°F")
        _office(f, 20, 65.0)
        f.go(25)
        assert f.coord.fireplace.excluded_room_id() == LIVING
        assert _heat_ids(f) == ((OFFICE,), (LIVING,))
        f.set_signal(60, "off")
        f.room(70, 80.0)  # the sensor next to the fire is still hot ...
        f.feed(70, type="remote_sensor_report", entity=far_wall, value_f=68.5, unit="°F")  # ... the room is not
        f.go(75)
        assert f.coord.fireplace.excluded_room_id() is None
    finally:
        f.close()


def test_the_fire_room_alone_stands_steering_down_and_the_card_says_why() -> None:
    f = _fire(rooms=[_room(LIVING, ROOM, drives="heat")])
    try:
        f.engine._remote_target_mode = "heat"
        f.engine._remote_target_f = 68.0
        f.room(5, 66.0)
        f.go(6)
        assert f.engine.steering._room_steering_context(None) is not None, "the control: no fire, the room steers"
        f.set_signal(10, "on")
        f.room(30, 78.0)
        f.go(31)
        assert f.engine.steering._room_steering_context(None) is None, "the thermostat follows its normal target"
        view = f.engine.steering.room_steering_view()
        assert view.heating.excluded_ids == (LIVING,) and view.heating.used_ids == ()
        assert rsl.steering_reason(_snapshot(view.heating)) == FIRE_REASON
    finally:
        f.close()


def test_with_the_heat_hold_on_steering_still_stands_down_entirely() -> None:
    f = _fire(rooms=_living_room_house(), fireplace_heat_hold=True)
    try:
        _office(f, 5, 65.0)
        f.set_signal(10, "on")
        f.go(15)
        assert f.engine.fireplace_hold_active()
        _gate, reason = f.engine.steering._remote_offset_gate_and_reason()
        assert reason == "fireplace"
        assert f.coord.fireplace.excluded_room_id() == LIVING
    finally:
        f.close()


# =========================================================================== balancing


def test_the_blower_spread_leaves_the_fire_room_out() -> None:
    f = _fire(rooms=_living_room_house())
    try:
        live = f.coord._blower_balance_live()
        f.room(5, 78.0)
        _office(f, 5, 68.0)
        f.go(6)
        before = live.spread_f("home")
        assert before is not None and before >= 4.0, "the control: no fire, the hot room makes the spread"
        f.set_signal(10, "on")
        f.room(15, 78.0)
        _office(f, 15, 68.0)
        f.go(16)
        assert live.spread_f("home") == pytest.approx(0.0, abs=0.01), "the fire room is left out of the spread"
    finally:
        f.close()


def test_a_blower_run_is_not_measured_across_the_fire_room_coming_back() -> None:
    observer = RunObserver()

    def sample(minutes: float, *, blower: bool, left_out: str | None) -> Sample:
        return Sample(
            at=NOW + timedelta(minutes=minutes),
            spread_f=3.0,
            blower=blower,
            hvac=False,
            windows_open=False,
            fire=False,
            left_out=left_out,
        )

    for minute in range(0, 60, 5):
        observer.observe(sample(minute, blower=False, left_out=LIVING), context="c", source="s", occupancy="home")
    observer.observe(sample(60, blower=True, left_out=LIVING), context="c", source="s", occupancy="home")
    assert observer.run is not None
    observer.observe(sample(65, blower=True, left_out=None), context="c", source="s", occupancy="home")
    assert observer.run is None, "the room set changed mid-run"
    assert any("fireplace room" in why for why in observer.dropped)


def test_register_advice_ignores_the_fire_room_while_the_fire_masked_learning() -> None:
    main = "sensor.hall"
    listed = [_room(LIVING, ROOM), _room(OFFICE, OFFICE_SENSOR)]
    rows = []
    for i in range(48):  # 8 hours of heating rows every 10 minutes, the fire in the second half
        ts = NOW - timedelta(hours=8) + timedelta(minutes=10 * i)
        fire = i >= 24
        row: dict[str, Any] = {
            "ts": ts.isoformat(),
            "hvac": "heating",
            "indoor_sensors": {main: 68.0},
            "room_temps": {LIVING: 78.0 if fire else 68.0, OFFICE: 67.0},
        }
        if fire:
            row["learn_excl"] = ["fireplace"]
        rows.append(row)

    def offset(fire_room_id: str | None) -> float:
        out = room_balance.build_room_balance(
            rows=rows,
            rooms=listed,
            main_entity=main,
            live={},
            unit="fahrenheit",
            now=NOW,
            zone_hvac_action="heating",
            fire_room_id=fire_room_id,
        )
        return next(r for r in out["rooms"] if r["id"] == LIVING)["heating"]["offset"]

    assert offset(None) == pytest.approx(5.0), "the control: the fire's hours count"
    assert offset(LIVING) == pytest.approx(0.0), "only the hours without the fire count"


# =========================================================================== the Rooms form


def test_the_rooms_form_stores_and_shows_has_the_fireplace() -> None:
    from tests.test_config_flow import FULL_CONFIG
    from tests.test_rooms_1353 import _CF, _drive, _flow

    data = {**FULL_CONFIG, "rooms": [_room(LIVING, ROOM), _room(OFFICE, OFFICE_SENSOR)]}
    flow, captured, companions = _flow(data)
    with companions, patch(f"{_CF}.ir.async_create_issue"):
        form = _drive(flow, [("async_step_rooms", {"room_manage": LIVING}), ("async_step_rooms_edit", None)])
        keys = {str(k): k for k in form["data_schema"].schema}
        assert keys["room_fireplace"].default() is False, "an old room shows No"
        _drive(
            flow,
            [("async_step_rooms_edit", {"room_name": "living", "room_sensor": ROOM, "room_fireplace": True})],
        )
        saved = {r["id"]: r for r in captured["data"]["rooms"]}
        assert saved[LIVING]["fireplace"] is True and "fireplace" not in saved[OFFICE]
        flow.config_entry.data["rooms"] = captured["data"]["rooms"]
        form = _drive(flow, [("async_step_rooms", {"room_manage": LIVING}), ("async_step_rooms_edit", None)])
        keys = {str(k): k for k in form["data_schema"].schema}
        assert keys["room_fireplace"].default() is True, "it shows what was saved"
        # a second room cannot have it too
        form = _drive(
            flow,
            [
                ("async_step_rooms", {"room_manage": OFFICE}),
                (
                    "async_step_rooms_edit",
                    {"room_name": "office", "room_sensor": OFFICE_SENSOR, "room_fireplace": True},
                ),
            ],
        )
        assert form["errors"] == {"room_fireplace": DUPLICATE_ERROR}
        # turned off again: the field goes (the default is not stored)
        _drive(
            flow,
            [
                ("async_step_rooms", {"room_manage": LIVING}),
                ("async_step_rooms_edit", {"room_name": "living", "room_sensor": ROOM, "room_fireplace": False}),
            ],
        )
    assert "fireplace" not in {r["id"]: r for r in captured["data"]["rooms"]}[LIVING]


def test_a_submit_without_the_field_keeps_the_stored_answer() -> None:
    from tests.test_config_flow import FULL_CONFIG
    from tests.test_rooms_1353 import _CF, _drive, _flow

    data = {**FULL_CONFIG, "rooms": [_room(LIVING, ROOM, fireplace=True)]}
    flow, captured, companions = _flow(data)
    with companions, patch(f"{_CF}.ir.async_create_issue"):
        _drive(
            flow,
            [
                ("async_step_rooms", {"room_manage": LIVING}),
                ("async_step_rooms_edit", {"room_name": "Lounge", "room_sensor": ROOM}),
            ],
        )
    (saved,) = captured["data"]["rooms"]
    assert saved["fireplace"] is True and saved["name"] == "Lounge"


def test_the_settings_tab_payload_says_whether_a_room_has_the_fireplace() -> None:
    from custom_components.climate_advisor.dashboard_api import room_settings_entry

    assert room_settings_entry(_room(LIVING, ROOM), "fahrenheit")["fireplace"] is False
    assert room_settings_entry(_room(LIVING, ROOM, fireplace=True), "fahrenheit")["fireplace"] is True
