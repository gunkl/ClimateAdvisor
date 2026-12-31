"""Issue #1903: the Steering section of the dashboard's Rooms card (display only).

The ``steering`` field of ``GET /api/climate_advisor/rooms``: whether the rooms steer now and, if not, why; the group
and its rooms; the combined reading against its target; the thermostat's push; and the push over the last 24 hours
from the chart log. Built by ``room_steering_live.steering_card`` (its one shape), read on the loop from the zone's
steering publisher (the same snapshot the five steering entities show).
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest

from custom_components.climate_advisor import room_steering_live as live
from custom_components.climate_advisor.api import ClimateAdvisorRoomsView
from custom_components.climate_advisor.room_steering import GroupReading, RoomSteeringView
from tests.test_rooms_api_1353 import _coord, _request, stand_in_inputs  # noqa: F401 - an autouse fixture

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "custom_components" / "climate_advisor" / "frontend"
NOW = datetime(2026, 1, 15, 14, 0, tzinfo=UTC)


def _snap(**over: Any) -> live.SteeringSnapshot:
    base: dict[str, Any] = {
        "heat_demand": True,
        "cool_demand": False,
        "heating": GroupReading("heat", ("a", "b"), ("a",), 64.0),
        "cooling": GroupReading("cool", ("c",), ("c",), 76.0),
        "priority": "heating",
        "active": True,
        "mode": "heat",
        "loop_state": "clamped",
        "gate_reason": None,
        "comfort_target_f": 68.0,
        "target_heat_f": 68.0,
        "target_cool_f": 76.0,
        "offset_f": 4.0,
        "automation_enabled": True,
        "context": "rooms",
        "thermostat_mode": "heat",
        "observe_only": False,
    }
    base.update(over)
    return live.SteeringSnapshot(**base)


def _off(**over: Any) -> live.SteeringSnapshot:
    return _snap(**{"active": False, "priority": "none", "offset_f": 0.0, "loop_state": None, **over})


# ------------------------------------------------------------------------------------------------------- the reason
_EMPTY_HEAT = GroupReading("heat", (), (), None)


@pytest.mark.parametrize(
    ("snap", "reason"),
    [
        (_snap(), None),
        (_snap(loop_state="frozen"), None),  # held for a door that just opened: still steering
        (_off(automation_enabled=False, observe_only=True), "automation_off"),
        (_off(observe_only=True, thermostat_mode="off"), "observe_only"),
        (_off(thermostat_mode="off"), "thermostat_mode"),
        (_off(thermostat_mode="heat_cool"), "thermostat_mode"),
        (_off(thermostat_mode=None), "thermostat_mode"),
        (_off(loop_state="gated", gate_reason="away"), "away"),
        (_off(loop_state="gated", gate_reason="fireplace"), "fireplace"),
        (_off(loop_state="gated", gate_reason="occupant_change"), "occupant_change"),
        (_off(loop_state="frozen", gate_reason="debounce"), "debounce"),
        (_off(loop_state="gated", gate_reason="something_new"), "stand_down"),
        (_off(loop_state="gated", gate_reason=None), "stand_down"),
        (_off(loop_state="stale"), "no_reading"),
        (_off(loop_state="clearing"), "ending"),
        (_off(context="sleep"), "bedroom_sensor"),
        (_off(heating=_EMPTY_HEAT), "no_room_now"),
        (_off(heating=GroupReading("heat", ("a",), (), None)), "no_room_counts"),
        (_off(), "starting"),  # rooms read and count, the loop has not picked them up yet (a restart)
        # no mode yet: both groups are looked at
        (_off(mode=None, heating=_EMPTY_HEAT, cooling=GroupReading("cool", (), (), None)), "no_room_now"),
        (_off(mode=None, heating=_EMPTY_HEAT), "starting"),
        (_off(mode="cool", cooling=GroupReading("cool", ("c",), (), None)), "no_room_counts"),
    ],
)
def test_the_reason_names_why_the_rooms_stand_down(snap: live.SteeringSnapshot, reason: str | None) -> None:
    assert live.steering_reason(snap) == reason
    assert reason is None or reason in live.STEERING_REASONS


def test_every_reason_has_words_on_the_card() -> None:
    """Each code the backend can send is a catalog message the card uses (a literal key, so the checker sees it)."""
    js = (FRONTEND / "ca_rooms_view.js").read_text(encoding="utf-8")  # Issue #1930: the shared renderer
    en = json.loads((FRONTEND / "i18n" / "dashboard" / "en.json").read_text(encoding="utf-8"))
    for code in live.STEERING_REASONS:
        assert f"{code}: 'steer.reason.{code}'" in js, code
        assert f"dashboard.rooms.steer.reason.{code}" in en, code
    assert len(set(live.STEERING_REASONS)) == len(live.STEERING_REASONS) == 19


# ------------------------------------------------------------------------------------------------------ the history
def _row(minutes_ago: float, setpoint: Any, steer: Any = None, **extra: Any) -> dict[str, Any]:
    """A chart-log row; ``steer`` is its ``steer_f`` (the rooms' offset then, since the #1903 follow-up)."""
    row: dict[str, Any] = {"ts": (NOW - timedelta(minutes=minutes_ago)).isoformat(), "setpoint": setpoint, **extra}
    if steer is not None:
        row["steer_f"] = steer
    return row


def test_the_history_is_the_last_24_hours_of_setpoints_and_their_push() -> None:
    rows = [
        _row(30, 72.0, 4.0),  # the rooms hold +4
        _row(25 * 60, 70.0, 2.0),  # older than 24 h: left out
        _row(600, 68.0, 0.0),  # no offset held: push 0
        _row(60, 70.0, 2.0),
        _row(90, None),  # the thermostat off: no setting, left out
        _row(120, "71"),  # not a number: left out
        _row(150, True),  # a bool is not a number
        _row(-5, 74.0, 6.0),  # in the future: left out
        {"ts": "garbage", "setpoint": 70.0},
        {"setpoint": 70.0},
        _row(200, float("nan")),
        _row(300, 67.0, -3.0),  # cooling: the setting below the target, a negative push
    ]
    points = live.push_history(rows, NOW, "fahrenheit")
    assert [p["setpoint"] for p in points] == [68.0, 67.0, 70.0, 72.0]  # oldest first
    assert [p["push"] for p in points] == [0.0, -3.0, 2.0, 4.0]
    assert points[0]["ts"] == (NOW - timedelta(minutes=600)).isoformat()


def test_the_history_is_in_the_zones_unit_with_the_push_a_difference() -> None:
    points = live.push_history([_row(30, 71.6, 3.6)], NOW, "celsius")
    assert points == [{"ts": (NOW - timedelta(minutes=30)).isoformat(), "setpoint": 22.0, "push": 2.0}]


def test_the_history_takes_a_naive_timestamp_as_utc() -> None:
    naive = (NOW - timedelta(hours=1)).replace(tzinfo=None).isoformat()
    assert live.push_history([{"ts": naive, "setpoint": 70.0}], NOW, "fahrenheit")[0]["setpoint"] == 70.0


# --------------------------------------------------------------------------------------------------------- the shape
def test_the_card_shape_on_and_in_fahrenheit() -> None:
    inputs = live.SteeringCardInputs(snapshot=_snap(), rooms=(("a", "heat"), ("b", "heat"), ("c", "cool")))
    card = live.steering_card(inputs, [_row(30, 72.0, 4.0)], NOW, "fahrenheit")
    assert card == {
        "active": True,
        "reason": None,
        "loop_state": "clamped",
        "group": "heating",
        "comfort_target": 68.0,
        "setpoint": 72.0,
        "offset": 4.0,
        "groups": {
            "heating": {
                "average": 64.0,
                "target": 68.0,
                "active_ids": ["a", "b"],
                "used_ids": ["a"],
                "excluded_ids": [],
            },
            "cooling": {"average": 76.0, "target": 76.0, "active_ids": ["c"], "used_ids": ["c"], "excluded_ids": []},
        },
        "rooms": [{"id": "a", "drives": "heat"}, {"id": "b", "drives": "heat"}, {"id": "c", "drives": "cool"}],
        "history": {
            "hours": 24,
            "start": (NOW - timedelta(hours=24)).isoformat(),
            "end": NOW.isoformat(),
            "points": [{"ts": (NOW - timedelta(minutes=30)).isoformat(), "setpoint": 72.0, "push": 4.0}],
        },
    }
    json.dumps(card)  # the body is plain JSON


def test_the_card_in_celsius_converts_temperatures_and_differences_apart() -> None:
    snap = _snap(mode="cool", priority="cooling", comfort_target_f=77.0, offset_f=-3.6, target_cool_f=77.0)
    card = live.steering_card(live.SteeringCardInputs(snapshot=snap, rooms=()), [], NOW, "celsius")
    assert card["comfort_target"] == 25.0 and card["setpoint"] == 23.0 and card["offset"] == -2.0
    assert card["groups"]["cooling"] == {
        "average": 24.4,
        "target": 25.0,
        "active_ids": ["c"],
        "used_ids": ["c"],
        "excluded_ids": [],
    }
    assert card["group"] == "cooling" and card["history"]["points"] == []


def test_standing_down_the_card_names_the_mode_group_and_holds_no_push() -> None:
    card = live.steering_card(
        live.SteeringCardInputs(snapshot=_off(loop_state="gated", gate_reason="away"), rooms=()), [], NOW, "fahrenheit"
    )
    assert card["active"] is False and card["reason"] == "away" and card["group"] == "heating"
    assert card["setpoint"] == card["comfort_target"] == 68.0 and card["offset"] == 0.0
    card = live.steering_card(
        live.SteeringCardInputs(snapshot=_off(mode=None, comfort_target_f=None), rooms=()), [], NOW, "fahrenheit"
    )
    assert card["group"] is None and card["comfort_target"] is None and card["setpoint"] is None


# ---------------------------------------------------------------------------------------------- read on the loop
STEER_ROOMS = [
    {"id": "a", "name": "Living", "sensor": "sensor.a", "drives": "heat"},
    {"id": "bed", "name": "Bedroom", "sensor": "sensor.bed", "drives": "both", "when": "sleep"},  # the bedroom sensor
    {"id": "o", "name": "Office", "sensor": "sensor.o"},  # advice only
    {"id": "c", "name": "Upstairs", "sensor": "sensor.c", "drives": "cool"},
]


def _publisher(snapshot: live.SteeringSnapshot | None) -> live.RoomSteeringPublisher:
    publisher = live.RoomSteeringPublisher.__new__(live.RoomSteeringPublisher)
    publisher.refresh = MagicMock(return_value=snapshot)  # type: ignore[method-assign]
    return publisher


def test_the_inputs_come_from_the_zones_one_publisher() -> None:
    snap = _snap()
    publisher = _publisher(snap)
    coordinator = SimpleNamespace(config={"rooms": STEER_ROOMS}, room_steering_publisher=publisher)
    inputs = live.steering_card_inputs(coordinator)
    assert inputs == live.SteeringCardInputs(snapshot=snap, rooms=(("a", "heat"), ("c", "cool")))
    publisher.refresh.assert_called_once()  # re-read now, so the card and the entities agree


def test_no_inputs_without_a_steering_room_or_a_publisher() -> None:
    advice_only = [{"id": "o", "name": "Office", "sensor": "sensor.o"}, STEER_ROOMS[1]]
    publisher = _publisher(_snap())
    advice_zone = SimpleNamespace(config={"rooms": advice_only}, room_steering_publisher=publisher)
    assert live.steering_card_inputs(advice_zone) is None
    assert live.steering_card_inputs(SimpleNamespace(config={"rooms": STEER_ROOMS})) is None  # entities not loaded
    assert live.steering_card_inputs(SimpleNamespace(config=None)) is None
    no_snapshot = SimpleNamespace(config={"rooms": STEER_ROOMS}, room_steering_publisher=_publisher(None))
    assert live.steering_card_inputs(no_snapshot) is None


def test_the_snapshot_carries_the_facts_the_reason_needs() -> None:
    """The publisher's snapshot adds the loop's context, the steered thermostat's mode and observe only."""
    view = RoomSteeringView(
        heating=GroupReading("heat", ("a",), ("a",), 64.0),
        cooling=GroupReading("cool", (), (), None),
        priority="none",
        active=False,
        mode="heat",
        loop_state=None,
        gate_reason=None,
        comfort_target_f=68.0,
        offset_f=0.0,
        context="sleep",
    )
    engine = MagicMock()
    engine.steering.room_steering_view.return_value = view
    engine.steering.steering_thermostat.return_value = "climate.z"
    engine.dry_run = True
    coordinator = MagicMock()
    coordinator.automation_engine = engine
    coordinator.automation_enabled = True
    hass = MagicMock()
    hass.states.get.return_value = SimpleNamespace(state="heat")
    publisher = live.RoomSteeringPublisher(hass, coordinator, lambda: {"heat": 68.0, "cool": 76.0})
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(live, "decide_sync", lambda _c, method: method())
        snap = publisher._build(NOW)
    assert snap.context == "sleep" and snap.thermostat_mode == "heat" and snap.observe_only is True
    assert live.steering_reason(snap) == "observe_only"
    assert RoomSteeringView.__dataclass_fields__["context"].default is None  # older callers build it unchanged
    assert {f.name for f in dataclasses.fields(live.SteeringSnapshot)} >= {"context", "thermostat_mode", "observe_only"}


# ----------------------------------------------------------------------------------------------------- the endpoint
def _patch_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("custom_components.climate_advisor.zone_registry.ir.async_create_issue", MagicMock())
    monkeypatch.setattr("custom_components.climate_advisor.api.zone_registry.list_zones", lambda _h: [])


def test_the_endpoint_carries_the_steering_section(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_zone(monkeypatch)
    coordinator = _coord(rows=[_row(30, 72.0, 4.0, hvac="heating")])
    coordinator.room_balance_inputs.return_value["now"] = NOW
    coordinator.__dict__["room_steering_publisher"] = _publisher(_snap())
    coordinator.config = {"rooms": STEER_ROOMS}
    resp = asyncio.run(ClimateAdvisorRoomsView().get(_request({"zoneA": coordinator}, {"zone": "zoneA"})))
    assert resp.status == 200
    steering = resp.json_data["steering"]
    assert steering["active"] is True and steering["setpoint"] == 72.0 and steering["offset"] == 4.0
    assert steering["rooms"] == [{"id": "a", "drives": "heat"}, {"id": "c", "drives": "cool"}]
    assert steering["history"]["points"] == [
        {"ts": (NOW - timedelta(minutes=30)).isoformat(), "setpoint": 72.0, "push": 4.0}
    ]


def test_the_endpoint_sends_null_without_steering_and_on_a_failed_read(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_zone(monkeypatch)
    resp = asyncio.run(ClimateAdvisorRoomsView().get(_request({"zoneA": _coord()}, {"zone": "zoneA"})))
    assert resp.status == 200 and resp.json_data["steering"] is None
    assert resp.json_data["rooms"][0]["heating"]["advice"] == "open_more"  # the rest of the body is unchanged

    def _boom(_coordinator: Any) -> None:
        raise RuntimeError("publisher gone")

    monkeypatch.setattr(live, "steering_card_inputs", _boom)
    resp = asyncio.run(ClimateAdvisorRoomsView().get(_request({"zoneA": _coord()}, {"zone": "zoneA"})))
    assert resp.status == 200 and resp.json_data["steering"] is None


def test_the_docs_name_the_field_and_its_shape() -> None:
    rest = (ROOT / "docs" / "rest-api.md").read_text(encoding="utf-8")
    assert re.search(r"`steering` \(Issue #1903", rest)
    for key in ("reason", "loop_state", "comfort_target", "setpoint", "offset", "groups", "history"):
        assert key in rest.split("`steering` (Issue #1903", 1)[1].split("|", 1)[0], key
