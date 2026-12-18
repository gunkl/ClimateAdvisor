"""Issue #1939: the Status tab's Room steering card and its ``steering`` field on ``GET /api/climate_advisor/status``.

Occupant story: with rooms that can steer, the Status tab shows who steers the thermostat now (the rooms by name, the
bedroom during sleep, the main sensor when the rooms do not count right now, or paused with the reason) and how hard it
pushes. Without such rooms the field is None and the card is hidden. The field is built from the same ``steering_now``
as the Rooms section, in the zone's unit.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from custom_components.climate_advisor import api
from custom_components.climate_advisor import room_balance as rb
from tests.test_api import _status_get_with_climate_state

LIV, KIT, BED = "a" * 32, "c" * 32, "b" * 32
NAMES = {LIV: "Living room", KIT: "Kitchen", BED: "Bedroom"}
ROOMS_CFG = [
    {"id": LIV, "name": "Living room", "sensor": "sensor.liv"},
    {"id": KIT, "name": "Kitchen", "sensor": "sensor.kit"},
    {"id": BED, "name": "Bedroom", "sensor": "sensor.bed"},
]
WAKE = "06:30:00"
REASON_WINDOW = "window_open"
REASON_BEDROOM = "bedroom_sensor"
REASON_NO_COUNT = "no_room_counts"
REASON_MODE = "thermostat_mode"
FIELDS = {"state", "rooms", "push", "reading", "target", "until", "reason"}


def _status(**kw: Any) -> dict[str, Any]:
    unit = kw.pop("unit", "fahrenheit")
    return rb.status_steering(rb.steering_now(rb.SteeringNowInputs(**kw), unit), NAMES, WAKE)


def test_rooms_steering_names_the_rooms_and_the_push() -> None:
    out = _status(
        who=("rooms", (LIV, KIT), 1.5), rooms_reading_f=67.4, rooms_target_f=68.0, rooms_comfort_target_f=68.0
    )
    assert out == {
        "state": "rooms",
        "rooms": ["Living room", "Kitchen"],
        "push": 1.5,
        "reading": 67.4,
        "target": 68.0,
        "until": None,
        "reason": None,
    }


def test_rooms_steering_in_a_celsius_zone_is_in_celsius() -> None:
    out = _status(
        who=("rooms", (LIV,), 1.8),
        rooms_reading_f=67.4,
        rooms_target_f=68.0,
        rooms_comfort_target_f=68.0,
        unit="celsius",
    )
    assert (out["push"], out["reading"], out["target"]) == (1.0, 19.7, 20.0)


def test_the_bedroom_sensor_during_sleep_says_until_wake_up() -> None:
    out = _status(
        who=("bedroom", (BED,), -1.0),
        loop_context="sleep",
        loop_comfort_target_f=65.0,
        loop_reading_f=65.8,
        rooms_reason=REASON_BEDROOM,
        wake_time=WAKE,
    )
    assert out["state"] == "bedroom" and out["rooms"] == ["Bedroom"]
    assert (out["push"], out["reading"], out["target"], out["until"]) == (-1.0, 65.8, 65.0, WAKE)
    assert out["reason"] is None


def test_the_bedroom_reason_without_the_engine_saying_so_is_still_the_bedroom() -> None:
    out = _status(rooms_reason=REASON_BEDROOM)
    assert out["state"] == "bedroom" and out["until"] == WAKE and out["rooms"] == []


@pytest.mark.parametrize(
    "kw",
    [
        {"rooms_reason": REASON_NO_COUNT},
        {"rooms_reason": None},
        {"who": ("remote", (), 2.0), "loop_comfort_target_f": 68.0, "loop_reading_f": 66.0},
    ],
)
def test_the_main_sensor_when_the_rooms_do_not_count_right_now(kw: dict[str, Any]) -> None:
    out = _status(**kw)
    assert out["state"] == "main"
    assert out["rooms"] == [] and out["push"] is None and out["reading"] is None and out["until"] is None
    assert out["reason"] == kw.get("rooms_reason")


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"rooms_reason": REASON_WINDOW}, REASON_WINDOW),
        ({"rooms_reason": REASON_MODE}, REASON_MODE),
        ({"who": ("rooms", (LIV,), 2.0), "occupancy": "away"}, "away"),
    ],
)
def test_paused_says_why(kw: dict[str, Any], reason: str) -> None:
    out = _status(**kw)
    assert out["state"] == "paused" and out["reason"] == reason
    assert out["rooms"] == [] and out["push"] is None and out["target"] is None


def test_the_payload_is_none_without_rooms_that_can_steer(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api.room_steering_live, "steering_card_inputs", lambda _c: None)
    assert api._status_steering_payload(SimpleNamespace(config={"rooms": ROOMS_CFG}), "fahrenheit") is None


def _set_up(monkeypatch: pytest.MonkeyPatch, inputs: rb.SteeringNowInputs) -> None:
    monkeypatch.setattr(api, "_steering_card_inputs", lambda _c: object())
    monkeypatch.setattr(api, "_steering_now_inputs", lambda _c, _s, _w: inputs)


def test_the_payload_names_the_rooms_from_the_zone_config(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_up(monkeypatch, rb.SteeringNowInputs(who=("rooms", (KIT,), -0.5), rooms_reading_f=75.0, rooms_target_f=74.0))
    zone = SimpleNamespace(config={"rooms": ROOMS_CFG, "wake_time": "07:15"})
    out = api._status_steering_payload(zone, "fahrenheit")
    assert out is not None and set(out) == FIELDS
    assert out["state"] == "rooms" and out["rooms"] == ["Kitchen"] and out["push"] == -0.5


def test_the_payload_uses_the_zone_wake_time_for_the_bedroom(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_up(monkeypatch, rb.SteeringNowInputs(rooms_reason=REASON_BEDROOM))
    zone = SimpleNamespace(config={"rooms": ROOMS_CFG, "wake_time": "07:15"})
    assert api._status_steering_payload(zone, "fahrenheit")["until"] == "07:15:00"


def test_a_failing_read_is_none_never_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(api, "_steering_card_inputs", lambda _c: object())

    def _boom(*_a: Any) -> Any:
        raise RuntimeError("not ready")

    monkeypatch.setattr(api, "_steering_now_inputs", _boom)
    assert api._status_steering_payload(SimpleNamespace(config={"rooms": ROOMS_CFG}), "fahrenheit") is None


def _state() -> Any:
    return SimpleNamespace(
        state="heat", attributes={"temperature": 70, "target_temp_low": None, "target_temp_high": None}
    )


def test_the_status_body_carries_steering_only_when_set_up(monkeypatch: pytest.MonkeyPatch) -> None:
    body = _status_get_with_climate_state({}, _state())
    assert "steering" in body and body["steering"] is None, "no steering room: the card is hidden"
    _set_up(monkeypatch, rb.SteeringNowInputs(who=("rooms", (LIV,), 1.0), rooms_reading_f=67.0, rooms_target_f=68.0))
    body = _status_get_with_climate_state({"rooms": ROOMS_CFG}, _state())
    assert body["steering"]["state"] == "rooms" and body["steering"]["rooms"] == ["Living room"]
