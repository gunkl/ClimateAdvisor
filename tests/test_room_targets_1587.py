"""Issue #1587 (Release 5, step 1): rooms with their own targets, priority, in use and balancing; settings only.

Occupant view: in Configure -> Rooms each room gets a target offset (the bedroom 2 °F cooler), a priority, one "in use"
signal and balancing (a setting and an optional signal); Room settings holds the zone's empty room margin and the blower
balancing switches. This release stores them and changes nothing in how the house is run. A room that already steered
"while in use" keeps its occupancy sensor as its in-use signal, and an older release keeps steering on it after a
downgrade. A large offset warns once (one thermostat serves every room); Submit again keeps it.

Stub tier: the pure rules (``room_targets.py``), the real options-flow step handlers, the settings-tab rule, the
diagnostics redaction, the Rooms panel payload and the assistant's re-check. The real Home Assistant flow is in
``tests_ha/test_room_targets_1587.py``.
"""

from __future__ import annotations

import asyncio
import json
import math
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.climate_advisor import room_targets as rt
from custom_components.climate_advisor.const import CONFIG_METADATA
from tests.test_config_flow import FULL_CONFIG, _make_options_flow

_CF = "custom_components.climate_advisor.config_flow"
_PKG = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor"
ROOM_ID = "a" * 32
_THERMOSTAT = "climate.living_room"


def _room(**extra: Any) -> dict[str, Any]:
    return {"id": ROOM_ID, "name": "Bedroom", "sensor": "sensor.bedroom", **extra}


# --------------------------------------------------------------------------- reading the stored fields


class TestStoredFields:
    def test_a_room_saved_before_reads_as_every_default(self) -> None:
        room = _room()
        assert rt.room_target_offset_f(room) == 0.0
        assert rt.room_priority(room) == "normal"
        assert rt.room_balance_setting(room) is True, "balance is on for existing rooms"
        assert rt.room_balance_entity(room) is None
        assert rt.room_in_use_entity(room) is None

    @pytest.mark.parametrize("raw", [True, "2", None, math.nan, math.inf])
    def test_a_bad_offset_reads_as_zero(self, raw: object) -> None:
        assert rt.room_target_offset_f(_room(target_offset=raw)) == 0.0

    def test_offset_priority_balance(self) -> None:
        room = _room(target_offset=-2, priority="high", balance=False, balance_entity="input_boolean.b")
        assert rt.room_target_offset_f(room) == -2.0
        assert rt.room_priority(room) == "high"
        assert rt.room_balance_setting(room) is False
        assert rt.room_balance_entity(room) == "input_boolean.b"
        assert rt.room_priority(_room(priority="urgent")) == "normal"
        assert rt.room_balance_setting(_room(balance=0)) is True, "only a stored False is off"

    def test_the_in_use_entity_reads_the_steering_occupancy_sensor_first(self) -> None:
        # A room saved before 1.0.40 holds it only as the steering field (the read-time migration).
        assert rt.room_in_use_entity(_room(when="occupancy", occupancy_entity="binary_sensor.m")) == "binary_sensor.m"
        assert rt.room_in_use_entity(_room(in_use_entity="switch.s")) == "switch.s"
        # Only an older release can make them differ (it changed the steering sensor after a downgrade): that wins.
        both = _room(in_use_entity="binary_sensor.old", occupancy_entity="binary_sensor.new")
        assert rt.room_in_use_entity(both) == "binary_sensor.new"
        assert rt.room_in_use_entity(_room(in_use_entity="", occupancy_entity="")) is None


class TestEntityRules:
    @pytest.mark.parametrize(
        ("state", "expected"), [("on", True), ("off", False), ("unavailable", None), ("unknown", None), (None, None)]
    )
    def test_entity_reads_on(self, state: str | None, expected: bool | None) -> None:
        assert rt.entity_reads_on(state) is expected

    def test_in_use(self) -> None:
        assert rt.room_in_use(_room(), None) is True, "no entity: always in use"
        room = _room(in_use_entity="binary_sensor.motion")
        assert rt.room_in_use(room, "on") is True
        assert rt.room_in_use(room, "off") is False
        assert rt.room_in_use(room, "unavailable") is True, "unreadable counts as in use"
        assert rt.room_in_use(room, None) is True

    def test_balance_active_is_the_setting_and_the_entity(self) -> None:
        assert rt.balance_active(_room(), None) is True
        assert rt.balance_active(_room(balance=False), "on") is False
        room = _room(balance_entity="input_boolean.guests_away")
        assert rt.balance_active(room, "on") is True
        assert rt.balance_active(room, "off") is False
        assert rt.balance_active(room, "unknown") is True, "unreadable counts as on (owner decision)"
        assert rt.balance_active({**room, "balance": False}, "on") is False


# --------------------------------------------------------------------------- the form helpers


class TestFormHelpers:
    def test_only_values_that_differ_from_the_default_are_stored(self) -> None:
        assert (
            rt.target_fields(offset_f=0.0, in_use_entity=None, priority="normal", balance=True, balance_entity="") == {}
        )
        assert rt.target_fields(
            offset_f=-2.0, in_use_entity="switch.s", priority="low", balance=False, balance_entity="binary_sensor.b"
        ) == {
            "target_offset": -2.0,
            "in_use_entity": "switch.s",
            "priority": "low",
            "balance": False,
            "balance_entity": "binary_sensor.b",
        }
        assert (
            rt.target_fields(offset_f=math.nan, in_use_entity=1, priority="x", balance=None, balance_entity=None) == {}
        )

    def test_offset_display_converts_a_difference_by_scale_only(self) -> None:
        assert rt.offset_display(-2.0, "fahrenheit") == -2.0
        assert rt.offset_display(-2.0, "celsius") == -1.1  # not (-2 - 32) * 5 / 9
        assert rt.offset_display(3.6, "celsius") == 2.0

    def test_offset_from_form(self) -> None:
        assert rt.offset_from_form(-1.0, 0.0, "celsius") == -1.8
        assert rt.offset_from_form(-1.1, -2.0, "celsius") == -2.0, "untouched: the stored degF is kept (no drift)"
        assert rt.offset_from_form(1.5, 0.0, "fahrenheit") == 1.5
        assert rt.offset_from_form(None, -2.0, "celsius") == 0.0, "a cleared field is 0"
        assert rt.offset_from_form(25, 0.0, "fahrenheit") == 25.0, "no limit"

    @pytest.mark.parametrize(
        ("offset_f", "unit", "large"),
        [(3.5, "fahrenheit", False), (4.0, "fahrenheit", True), (-4.5, "fahrenheit", True), (3.5, "celsius", False),
         (3.6, "celsius", True), (-3.6, "celsius", True)],
    )  # fmt: skip
    def test_large_offset(self, offset_f: float, unit: str, large: bool) -> None:
        assert rt.offset_is_large(offset_f, unit) is large

    def test_room_settings_view(self) -> None:
        view = rt.room_settings_view(_room(target_offset=-2.0, when="occupancy", occupancy_entity="b.m"), "celsius")
        assert view == {
            "target_offset": -1.1,
            "priority": "normal",
            "in_use_entity": "b.m",
            "balance": True,
            "balance_entity": None,
        }


# --------------------------------------------------------------------------- zone settings


class TestZoneSettings:
    def test_defaults_when_absent(self) -> None:
        assert rt.room_idle_margin_f({}) == 2.0
        assert rt.blower_settings({}) == rt.BlowerSettings(
            learning=True, runs=True, start_spread_f=2.0, trials_when_home=False
        )

    def test_stored_and_invalid_values(self) -> None:
        config = {
            "room_idle_margin_f": 3.5,
            "blower_balance_learning": False,
            "blower_balance_runs": False,
            "blower_balance_start_spread_f": 1.0,
            "blower_trials_when_home": True,
        }
        assert rt.room_idle_margin_f(config) == 3.5
        assert rt.blower_settings(config) == rt.BlowerSettings(False, False, 1.0, True)
        bad = {"room_idle_margin_f": -1, "blower_balance_runs": "no", "blower_balance_start_spread_f": "x"}
        assert rt.room_idle_margin_f(bad) == 2.0
        assert rt.blower_settings(bad).runs is True and rt.blower_settings(bad).start_spread_f == 2.0

    def test_metadata_defaults_match_the_module(self) -> None:
        assert CONFIG_METADATA["room_idle_margin_f"]["default"] == rt.room_idle_margin_f({})
        assert CONFIG_METADATA["blower_balance_start_spread_f"]["default"] == rt.blower_settings({}).start_spread_f
        assert CONFIG_METADATA["blower_balance_learning"]["default"] is True
        assert CONFIG_METADATA["blower_balance_runs"]["default"] is True
        assert CONFIG_METADATA["blower_trials_when_home"]["default"] is False
        for key in ("room_idle_margin_f", "blower_balance_start_spread_f"):
            assert CONFIG_METADATA[key]["display_transform"] == "temp_delta"


# --------------------------------------------------------------------------- bands, priority, spread


class TestBandsPriorityAndSpread:
    zone = rt.Band(68.0, 74.0)

    def test_the_room_band_follows_the_zone_band(self) -> None:
        assert rt.room_target_band(self.zone, -2.0) == rt.Band(66.0, 72.0)
        sleep = rt.Band(64.0, 70.0)
        assert rt.room_target_band(sleep, -2.0) == rt.Band(62.0, 70.0 - 2.0)

    def test_idle_rooms_get_the_wider_band(self) -> None:
        room = _room(target_offset=1.0)
        assert rt.room_band(self.zone, room, in_use=True, idle_margin_f=2.0) == rt.Band(69.0, 75.0)
        assert rt.room_band(self.zone, room, in_use=False, idle_margin_f=2.0) == rt.Band(67.0, 77.0)
        assert rt.idle_band(self.zone, -5.0) == self.zone, "a negative margin never narrows the band"

    def test_distance_from_band(self) -> None:
        assert rt.distance_from_band(70.0, self.zone) == 0.0
        assert rt.distance_from_band(68.0, self.zone) == 0.0
        assert rt.distance_from_band(66.5, self.zone) == 1.5
        assert rt.distance_from_band(75.0, self.zone) == 1.0

    def test_priority_order_and_average(self) -> None:
        assert [rt.priority_rank(p) for p in ("high", "normal", "low", "x")] == [2, 1, 0, 1]
        items = [("a", "low"), ("b", "high"), ("c", "normal"), ("d", "high")]
        assert rt.top_priority(items, lambda i: i[1]) == [("b", "high"), ("d", "high")]
        assert rt.top_priority([], lambda i: "high") == []
        assert rt.priority_average([(70.0, "normal"), (66.0, "high"), (68.0, "high")]) == 67.0
        assert rt.priority_average([(70.0, "normal"), (72.0, "normal")]) == 71.0, "equal priority is averaged"
        assert rt.priority_average([(math.nan, "high"), (70.0, "low")]) == 70.0
        assert rt.priority_average([]) is None

    def test_spread_is_the_priority_weighted_mean_distance(self) -> None:
        band = rt.Band(68.0, 72.0)
        samples = [
            rt.SpreadSample(70.0, band, "normal"),  # inside: 0
            rt.SpreadSample(65.0, band, "high"),  # 3 below, weight 2
            rt.SpreadSample(73.0, band, "low"),  # 1 above, weight 0.5
        ]
        assert rt.balance_spread_f(samples) == pytest.approx((0 * 1 + 3 * 2 + 1 * 0.5) / 3.5)
        assert rt.balance_spread_f([rt.SpreadSample(math.nan, band, "high")]) is None
        assert rt.balance_spread_f([]) is None
        assert rt.balance_spread_f([rt.SpreadSample(66.0, band, "odd")]) == 2.0


# --------------------------------------------------------------------------- the real options-flow step handlers


def _flow(entry_data: dict[str, Any], *, states: dict[str, Any] | None = None):
    flow, captured = _make_options_flow(entry_data)
    flow._room_sensor_facts = lambda sensor: (True, True)
    known = states or {}
    flow.hass.states.get = lambda entity_id: known.get(entity_id)
    return flow, captured


def _drive(flow: Any, steps: list[tuple[str, Any]]) -> Any:
    async def _run() -> Any:
        result = None
        for name, user_input in steps:
            result = await getattr(flow, name)(user_input)
        return result

    with patch(f"{_CF}.discover_companion_temp_sensors", return_value=()), patch(f"{_CF}.ir.async_create_issue"):
        return asyncio.run(_run())


def _form(**extra: Any) -> dict[str, Any]:
    """What Home Assistant sends for the room form with every default (voluptuous fills the defaults)."""
    return {
        "room_name": "Bedroom",
        "room_sensor": "sensor.bedroom",
        "room_target_offset": 0.0,
        "room_priority": "normal",
        "room_balance": True,
        "room_drives": "none",
        **extra,
    }


def _fields(result: Any) -> dict[str, Any]:
    return {str(k): k for k in result["data_schema"].schema}


class TestRoomForm:
    def test_every_default_stores_nothing_new(self) -> None:
        flow, captured = _flow(dict(FULL_CONFIG))
        _drive(flow, [("async_step_rooms_add", _form())])
        (room,) = captured["data"]["rooms"]
        assert set(room) == {"id", "name", "sensor"}

    def test_the_fields_are_stored_and_a_steering_room_writes_both_in_use_keys(self) -> None:
        flow, captured = _flow(dict(FULL_CONFIG))
        _drive(
            flow,
            [
                (
                    "async_step_rooms_add",
                    _form(
                        room_target_offset=-2.0,
                        room_priority="high",
                        room_in_use="binary_sensor.bedroom_motion",
                        room_balance=False,
                        room_balance_entity="input_boolean.balance_bedroom",
                        room_drives="heat",
                        room_when="occupancy",
                    ),
                )
            ],
        )
        (room,) = captured["data"]["rooms"]
        assert room["target_offset"] == -2.0 and room["priority"] == "high" and room["balance"] is False
        assert room["in_use_entity"] == "binary_sensor.bedroom_motion"
        assert room["occupancy_entity"] == "binary_sensor.bedroom_motion", "kept for an older release (downgrade)"
        assert room["balance_entity"] == "input_boolean.balance_bedroom"

    def test_an_advice_only_room_stores_only_the_in_use_signal(self) -> None:
        flow, captured = _flow(dict(FULL_CONFIG))
        _drive(flow, [("async_step_rooms_add", _form(room_in_use="switch.office_in_use"))])
        (room,) = captured["data"]["rooms"]
        assert room["in_use_entity"] == "switch.office_in_use" and "occupancy_entity" not in room

    def test_while_in_use_needs_the_in_use_signal(self) -> None:
        flow, captured = _flow(dict(FULL_CONFIG))
        result = _drive(flow, [("async_step_rooms_add", _form(room_drives="heat", room_when="occupancy"))])
        assert result["errors"] == {"room_in_use": "room_occupancy_required"}
        assert "data" not in captured

    def test_a_room_saved_before_shows_its_occupancy_sensor_as_in_use_and_keeps_it(self) -> None:
        old = _room(drives="heat", when="occupancy", occupancy_entity="binary_sensor.m", future_field=1)
        flow, captured = _flow({**FULL_CONFIG, "rooms": [old]})
        shown = _drive(flow, [("async_step_rooms", {"room_manage": ROOM_ID}), ("async_step_rooms_edit", None)])
        fields = _fields(shown)
        assert fields["room_in_use"].description["suggested_value"] == "binary_sensor.m"
        assert "room_occupancy" not in fields, "one in-use picker replaces the steering occupancy picker"
        assert fields["room_balance"].default() is True and fields["room_priority"].default() == "normal"
        _drive(
            flow,
            [
                (
                    "async_step_rooms_edit",
                    _form(room_in_use="binary_sensor.m", room_drives="heat", room_when="occupancy"),
                )
            ],
        )
        (room,) = captured["data"]["rooms"]
        assert room["occupancy_entity"] == room["in_use_entity"] == "binary_sensor.m"
        assert room["future_field"] == 1, "unknown fields are kept"

    def test_setting_a_field_back_to_its_default_removes_it(self) -> None:
        stored = _room(
            target_offset=-2.0, priority="low", balance=False, balance_entity="switch.b", in_use_entity="s.x"
        )
        flow, captured = _flow({**FULL_CONFIG, "rooms": [stored]})
        _drive(flow, [("async_step_rooms", {"room_manage": ROOM_ID}), ("async_step_rooms_edit", _form())])
        (room,) = captured["data"]["rooms"]
        assert set(room) == {"id", "name", "sensor"}

    def test_an_older_form_without_the_fields_keeps_them(self) -> None:
        stored = _room(target_offset=-2.0, priority="low")
        flow, captured = _flow({**FULL_CONFIG, "rooms": [stored]})
        _drive(
            flow,
            [
                ("async_step_rooms", {"room_manage": ROOM_ID}),
                ("async_step_rooms_edit", {"room_name": "Bed", "room_sensor": "sensor.bedroom"}),
            ],
        )
        (room,) = captured["data"]["rooms"]
        assert room["target_offset"] == -2.0 and room["priority"] == "low" and room["name"] == "Bed"

    def test_celsius_offset_is_shown_and_saved_as_a_difference_without_drift(self) -> None:
        stored = _room(target_offset=-2.0)
        flow, captured = _flow({**FULL_CONFIG, "temp_unit": "celsius", "rooms": [stored]})
        shown = _drive(flow, [("async_step_rooms", {"room_manage": ROOM_ID}), ("async_step_rooms_edit", None)])
        offset = _fields(shown)["room_target_offset"]
        assert offset.default() == -1.1
        _drive(flow, [("async_step_rooms_edit", _form(room_target_offset=-1.1))])
        assert captured["data"]["rooms"][0]["target_offset"] == -2.0, "untouched: no drift"
        _drive(
            flow,
            [("async_step_rooms", {"room_manage": ROOM_ID}), ("async_step_rooms_edit", _form(room_target_offset=-1.5))],
        )
        assert captured["data"]["rooms"][0]["target_offset"] == -2.7, "converted by scale only"

    def test_a_large_offset_warns_once_and_the_same_submit_saves(self) -> None:
        flow, captured = _flow(dict(FULL_CONFIG))
        result = _drive(flow, [("async_step_rooms_add", _form(room_target_offset=-5.0))])
        assert result["step_id"] == "rooms_add" and result["errors"] == {
            "room_target_offset": "room_offset_large_warning"
        }
        assert "data" not in captured
        assert _fields(result)["room_target_offset"].default() == -5.0, "what was typed is kept"
        # A different large value warns again; the identical resubmit saves.
        result = _drive(flow, [("async_step_rooms_add", _form(room_target_offset=-6.0))])
        assert result["errors"] == {"room_target_offset": "room_offset_large_warning"}
        result = _drive(flow, [("async_step_rooms_add", _form(room_target_offset=-6.0))])
        assert result["step_id"] == "rooms"
        assert captured["data"]["rooms"][0]["target_offset"] == -6.0

    def test_an_unchanged_large_offset_does_not_warn_again(self) -> None:
        flow, captured = _flow({**FULL_CONFIG, "rooms": [_room(target_offset=6.0)]})
        result = _drive(
            flow,
            [
                ("async_step_rooms", {"room_manage": ROOM_ID}),
                ("async_step_rooms_edit", _form(room_name="Guest", room_target_offset=6.0)),
            ],
        )
        assert result["step_id"] == "rooms" and captured["data"]["rooms"][0]["name"] == "Guest"

    def test_a_large_celsius_offset_warns_from_two_degrees(self) -> None:
        flow, captured = _flow({**FULL_CONFIG, "temp_unit": "celsius"})
        result = _drive(flow, [("async_step_rooms_add", _form(room_target_offset=1.9))])
        assert result["step_id"] == "rooms"
        flow, captured = _flow({**FULL_CONFIG, "temp_unit": "celsius"})
        result = _drive(flow, [("async_step_rooms_add", _form(room_target_offset=2.0))])
        assert result["errors"] == {"room_target_offset": "room_offset_large_warning"}

    def test_another_error_comes_first_then_the_warning(self) -> None:
        flow, captured = _flow(dict(FULL_CONFIG))
        result = _drive(flow, [("async_step_rooms_add", _form(room_name="", room_target_offset=9.0))])
        assert result["errors"] == {"room_name": "room_name_required"}
        result = _drive(flow, [("async_step_rooms_add", _form(room_target_offset=9.0))])
        assert result["errors"] == {"room_target_offset": "room_offset_large_warning"}


class TestRoomSettingsStep:
    def test_forced_air_with_fan_modes_shows_every_field_and_saves_in_fahrenheit(self) -> None:
        states = {"climate.living_room": SimpleNamespace(attributes={"fan_modes": ["auto", "on"]})}
        flow, captured = _flow({**FULL_CONFIG, "temp_unit": "celsius"}, states=states)
        result = _drive(flow, [("async_step_rooms", {"room_manage": "zone_settings"})])
        assert result["step_id"] == "rooms_settings"
        fields = _fields(result)
        assert set(fields) == {
            "room_idle_margin_f",
            "blower_balance_learning",
            "blower_balance_runs",
            "blower_balance_start_spread_f",
            "blower_trials_when_home",
        }
        assert fields["room_idle_margin_f"].default() == 1.1  # 2 degF as a Celsius difference
        assert fields["blower_balance_learning"].default() is True
        assert fields["blower_trials_when_home"].default() is False
        submitted = {
            "room_idle_margin_f": 1.1,  # untouched
            "blower_balance_learning": True,
            "blower_balance_runs": False,
            "blower_balance_start_spread_f": 2.0,  # 3.6 degF
            "blower_trials_when_home": True,
        }
        result = _drive(flow, [("async_step_rooms_settings", submitted)])
        assert result["step_id"] == "rooms"
        data = captured["data"]
        assert data["room_idle_margin_f"] == 2.0, "untouched: the stored degF (the default) is kept"
        assert data["blower_balance_start_spread_f"] == 3.6
        assert data["blower_balance_runs"] is False and data["blower_trials_when_home"] is True

    @pytest.mark.parametrize(
        ("config", "states"),
        [
            ({"heating_system": "radiators"}, {_THERMOSTAT: SimpleNamespace(attributes={"fan_modes": ["on"]})}),
            ({}, {_THERMOSTAT: SimpleNamespace(attributes={"fan_modes": []})}),
            ({}, {}),
        ],
    )  # fmt: skip
    def test_the_blower_fields_hide_without_a_forced_air_thermostat_that_has_fan_modes(
        self, config: dict[str, Any], states: dict[str, Any]
    ) -> None:
        flow, captured = _flow({**FULL_CONFIG, **config, "blower_balance_runs": False}, states=states)
        result = _drive(flow, [("async_step_rooms_settings", None)])
        assert set(_fields(result)) == {"room_idle_margin_f"}
        _drive(flow, [("async_step_rooms_settings", {"room_idle_margin_f": 4.0})])
        assert captured["data"]["room_idle_margin_f"] == 4.0
        assert captured["data"]["blower_balance_runs"] is False, "a hidden setting keeps its stored value"

    def test_a_forced_air_second_thermostat_offers_the_blower(self) -> None:
        config = {
            **FULL_CONFIG,
            "heating_system": "radiators",
            "second_climate_entity": "climate.furnace",
            "second_heating_system": "forced_air",
        }
        states = {"climate.furnace": SimpleNamespace(attributes={"fan_modes": ["auto", "on"]})}
        flow, _captured = _flow(config, states=states)
        result = _drive(flow, [("async_step_rooms_settings", None)])
        assert "blower_balance_runs" in _fields(result)


# --------------------------------------------------------------------------- the Settings tab, diagnostics, payload


def test_the_settings_tab_shows_room_settings_only_for_a_zone_with_rooms() -> None:
    from custom_components.climate_advisor.indoor_temp import forced_air_thermostats, settings_row_applies

    base = {"climate_entity": "climate.a"}
    assert not settings_row_applies("room_idle_margin_f", base)
    with_rooms = {**base, "rooms": [_room()]}
    assert settings_row_applies("room_idle_margin_f", with_rooms)
    assert settings_row_applies("blower_balance_runs", with_rooms)
    radiators = {**with_rooms, "heating_system": "radiators"}
    assert settings_row_applies("room_idle_margin_f", radiators)
    assert not settings_row_applies("blower_balance_runs", radiators)
    second = {**radiators, "second_climate_entity": "climate.b", "second_heating_system": "forced_air"}
    assert settings_row_applies("blower_trials_when_home", second)
    assert forced_air_thermostats(second) == ["climate.b"]
    assert forced_air_thermostats({**base, "second_climate_entity": "climate.a"}) == ["climate.a"]
    assert forced_air_thermostats({}) == []


def test_diagnostics_hide_the_in_use_and_balance_entities() -> None:
    from custom_components.climate_advisor.diagnostics import _config_for_diagnostics

    config = {"rooms": [_room(in_use_entity="binary_sensor.emma_motion", balance_entity="input_boolean.emma"), _room()]}
    first, second = _config_for_diagnostics(config)["rooms"]
    assert (first["in_use_entity"], first["balance_entity"]) == ("in_use_1", "balance_1")
    assert "in_use_entity" not in second


def test_the_rooms_payload_carries_each_rooms_settings() -> None:
    from custom_components.climate_advisor.room_balance import build_room_balance

    payload = build_room_balance(
        rows=[],
        rooms=[_room(target_offset=-2.0, priority="high", in_use_entity="switch.s"), {**_room(), "id": "b" * 32}],
        main_entity="sensor.main",
        live={},
        unit="fahrenheit",
        now=datetime(2026, 12, 15, 12, tzinfo=UTC),
        zone_hvac_action=None,
    )
    first, second = payload["rooms"]
    assert first["settings"] == {
        "target_offset": -2.0,
        "priority": "high",
        "in_use_entity": "switch.s",
        "balance": True,
        "balance_entity": None,
    }
    assert second["settings"]["priority"] == "normal" and second["settings"]["target_offset"] == 0.0


# --------------------------------------------------------------------------- strings, translations, steering reader


def test_every_language_has_the_new_strings() -> None:
    keys = ("room_target_offset", "room_priority", "room_in_use", "room_balance", "room_balance_entity")
    for path in [_PKG / "strings.json", *sorted((_PKG / "translations").glob("*.json"))]:
        data = json.loads(path.read_text(encoding="utf-8"))
        steps = data["options"]["step"]
        for step in ("rooms_add", "rooms_edit"):
            assert all(k in steps[step]["data"] and k in steps[step]["data_description"] for k in keys), path.name
            assert "room_occupancy" not in steps[step]["data"], path.name
        assert set(steps["rooms_settings"]["data"]) == set(steps["rooms_settings"]["data_description"]), path.name
        assert len(steps["rooms_settings"]["data"]) == 5, path.name
        assert data["options"]["error"]["room_offset_large_warning"], path.name
        assert set(data["selector"]["room_priority"]["options"]) == {"high", "normal", "low"}, path.name
        assert data["common"]["room_zone_settings"], path.name


def test_while_in_use_steering_reads_the_in_use_entity() -> None:
    """The engine's ``when`` check reads ``room_in_use_entity``: ``in_use_entity`` for a room saved by this release."""
    from custom_components.climate_advisor.automation import AutomationEngine

    engine = object.__new__(AutomationEngine)
    engine.config = {"sleep_time": "22:30:00", "wake_time": "06:30:00"}
    engine.hass = SimpleNamespace(
        states=SimpleNamespace(get=lambda e: SimpleNamespace(state="on") if e == "switch.s" else None)
    )
    noon = datetime(2026, 12, 15, 12, 0)
    assert (
        engine.steering._room_is_active({"drives": "heat", "when": "occupancy", "in_use_entity": "switch.s"}, noon)
        is True
    )
    # Steps 2-3: a missing in-use entity counts as in use (room_in_use), so the room keeps steering.
    assert (
        engine.steering._room_is_active({"drives": "heat", "when": "occupancy", "in_use_entity": "switch.x"}, noon)
        is True
    )
    engine.hass = SimpleNamespace(states=SimpleNamespace(get=lambda e: SimpleNamespace(state="off")))
    assert (
        engine.steering._room_is_active({"drives": "heat", "when": "occupancy", "in_use_entity": "switch.s"}, noon)
        is False
    )
