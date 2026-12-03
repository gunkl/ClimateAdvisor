"""Issue #1353 (R3a PR 1): a zone's room sensors, stored and validated (stub tier).

Occupant view: in Configure → Rooms the owner lists up to 10 rooms, each a name and a temperature sensor.
A room can not use the zone's main indoor sensor or the thermostat's own sensor (the zone already reads
those), a sensor that is not a temperature, a sensor another room uses, or a name another room has. Editing
a room keeps its id (its future outputs are keyed by it) and any field a later release stored on it. Saving
raises the usual "reload needed" repair (since 0.9.129; new rooms appear after the reload). The real flow is driven
through Home Assistant in ``tests_ha/test_rooms_options_1353.py``; this file covers the pure rules and the step
handlers directly.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import patch

import pytest

from custom_components.climate_advisor import rooms
from tests.test_config_flow import FULL_CONFIG, _make_options_flow

_CF = "custom_components.climate_advisor.config_flow"
_PKG = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor"


def _room(room_id: str, name: str, sensor: str, **extra: object) -> dict:
    return {"id": room_id, "name": name, "sensor": sensor, **extra}


# --------------------------------------------------------------------------- pure rules


class TestStoredRooms:
    def test_an_entry_from_before_rooms_reads_as_no_rooms(self):
        assert rooms.stored_rooms({}) == []

    def test_a_malformed_value_reads_as_no_rooms(self):
        assert rooms.stored_rooms({"rooms": "office"}) == []
        assert rooms.stored_rooms({"rooms": None}) == []

    def test_entries_without_a_string_id_are_skipped_and_order_is_kept(self):
        good_a, good_b = _room("a", "A", "sensor.a"), _room("b", "B", "sensor.b")
        assert rooms.stored_rooms({"rooms": [good_b, "junk", {"name": "no id"}, {"id": 3}, good_a]}) == [good_b, good_a]

    def test_returns_copies(self):
        stored = [_room("a", "A", "sensor.a")]
        rooms.stored_rooms({"rooms": stored})[0]["name"] = "changed"
        assert stored[0]["name"] == "A"


class TestRoomName:
    def test_whitespace_is_trimmed_and_non_text_is_empty(self):
        assert rooms.normalize_room_name("  Office \t") == "Office"
        assert rooms.normalize_room_name(None) == ""

    def test_required(self):
        assert rooms.room_name_error("", [], None) == "room_name_required"

    def test_max_length(self):
        assert rooms.room_name_error("x" * rooms.ROOM_NAME_MAX_LENGTH, [], None) is None
        assert rooms.room_name_error("x" * (rooms.ROOM_NAME_MAX_LENGTH + 1), [], None) == "room_name_invalid"

    def test_one_line(self):
        assert rooms.room_name_error("Office\nupstairs", [], None) == "room_name_invalid"

    @pytest.mark.parametrize(
        "char",
        [
            "\u200b",  # zero-width space (Cf)
            "\u200d",  # zero-width joiner (Cf)
            "\u202e",  # right-to-left override (Cf)
            "\ufeff",  # byte order mark / zero-width no-break space (Cf)
            "\u2028",  # line separator (Zl)
            "\u2029",  # paragraph separator (Zp)
        ],
    )
    def test_invisible_and_separator_characters(self, char):
        assert rooms.room_name_error(f"Off{char}ice", [], None) == "room_name_invalid"
        # A name made only of them is refused: Cf survives trimming (invalid); Zl/Zp trim away (required).
        only = rooms.normalize_room_name(char * 3)
        expected = "room_name_required" if char in "\u2028\u2029" else "room_name_invalid"
        assert rooms.room_name_error(only, [], None) == expected

    def test_name_is_stored_nfc(self):
        assert rooms.normalize_room_name("Cafe\u0301") == "Caf\u00e9"

    def test_unique_ignoring_case(self):
        existing = [_room("a", "Office", "sensor.a")]
        assert rooms.room_name_error("OFFICE", existing, None) == "room_name_duplicate"
        assert rooms.room_name_error("ofFice", existing, "a") is None, "a room may keep its own name"
        assert rooms.room_name_error("Den", existing, None) is None

    def test_unique_after_nfc_and_casefold(self):
        existing = [_room("a", "Caf\u00e9", "sensor.a"), _room("b", "Stra\u00dfe", "sensor.b")]
        assert rooms.room_name_error(rooms.normalize_room_name("CAFE\u0301"), existing, None) == "room_name_duplicate"
        assert rooms.room_name_error("STRASSE", existing, None) == "room_name_duplicate", "casefold, not lower()"
        decomposed = [_room("c", "Cafe\u0301", "sensor.c")]  # stored by hand, not NFC
        assert rooms.room_name_error("caf\u00e9", decomposed, None) == "room_name_duplicate"


class TestRoomSensor:
    @staticmethod
    def _err(sensor="sensor.office", existing=(), editing=None, **kw):
        args = {"exists": True, "is_temperature": True, "main_sensor": None, "outdoor_sensor": None, "companions": ()}
        args |= kw
        return rooms.room_sensor_error(sensor, list(existing), editing, **args)

    def test_acceptable(self):
        assert self._err() is None

    def test_missing(self):
        assert self._err(exists=False) == "room_sensor_not_found"

    def test_not_a_temperature(self):
        assert self._err(is_temperature=False) == "room_sensor_not_temperature"

    def test_main_indoor_sensor_is_rejected(self):
        assert self._err(main_sensor="sensor.office") == "room_sensor_is_main"
        assert self._err(main_sensor="sensor.hall") is None

    def test_outdoor_sensor_is_rejected(self):
        assert self._err(outdoor_sensor="sensor.office") == "room_sensor_is_outdoor"
        assert self._err(outdoor_sensor="sensor.porch") is None

    def test_thermostat_companion_is_rejected(self):
        assert self._err(companions=("sensor.office",)) == "room_sensor_is_companion"

    def test_duplicate_sensor(self):
        existing = [_room("a", "A", "sensor.office")]
        assert self._err(existing=existing) == "room_sensor_duplicate"
        assert self._err(existing=existing, editing="a") is None, "a room may keep its own sensor"


class TestIsTemperatureSensor:
    @pytest.mark.parametrize(
        ("device_class", "unit", "state", "expected"),
        [
            ("temperature", None, None, True),
            (None, "°F", "70.5", True),
            (None, "°C", "21", True),
            (None, "°F", "unavailable", False),
            (None, "°F", None, False),
            (None, "%", "40", False),
            ("humidity", "%", "40", False),
        ],
    )
    def test_cases(self, device_class, unit, state, expected):
        assert rooms.is_temperature_sensor(device_class, unit, state) is expected


class TestBuildRoom:
    def test_add_assigns_a_uuid_hex(self):
        room = rooms.build_room(None, "Office", "sensor.office")
        assert set(room) == {"id", "name", "sensor"}
        assert len(room["id"]) == 32 and int(room["id"], 16) >= 0

    def test_edit_keeps_the_id_and_unknown_fields(self):
        existing = _room("abc", "Office", "sensor.office", drives="heat", own_range=[68, 74])
        room = rooms.build_room(existing, "Study", "sensor.study")
        assert room == {"id": "abc", "name": "Study", "sensor": "sensor.study", "drives": "heat", "own_range": [68, 74]}


def test_limits_reach_every_language_through_placeholders():
    """The limits are placeholders filled from the code, never numbers written into the text, in all languages."""
    for path in [_PKG / "strings.json", *sorted((_PKG / "translations").glob("*.json"))]:
        catalog = json.loads(path.read_text(encoding="utf-8"))
        options = catalog["options"]
        for text in (
            options["error"]["room_name_invalid"],
            options["step"]["rooms_add"]["data_description"]["room_name"],
            options["step"]["rooms_edit"]["data_description"]["room_name"],
        ):
            assert "{max_len}" in text and "40" not in text, (path.name, text)
        for text in (options["error"]["rooms_max_reached"], catalog["common"]["rooms_full_notice"]):
            assert "{max}" in text and "10" not in text, (path.name, text)
        assert "{notice}" in options["step"]["rooms"]["description"], path.name


# --------------------------------------------------------------------------- step handlers (REAL, stub tier)


def _flow(entry_data: dict, *, facts=(True, True), companions=()):
    flow, captured = _make_options_flow(entry_data)
    flow._room_sensor_facts = lambda sensor: facts
    return flow, captured, patch(f"{_CF}.discover_companion_temp_sensors", return_value=tuple(companions))


def _drive(flow, steps):
    async def _run():
        result = None
        for name, user_input in steps:
            result = await getattr(flow, name)(user_input)
        return result

    return asyncio.run(_run())


class TestRoomsSteps:
    def test_add_then_edit_keeps_id_and_unknown_fields_and_raises_the_reload_repair(self):
        flow, captured, companions = _flow(dict(FULL_CONFIG))
        with companions, patch(f"{_CF}.ir.async_create_issue") as create_issue:
            result = _drive(
                flow,
                [
                    ("async_step_rooms", {"room_manage": "add_new"}),
                    ("async_step_rooms_add", {"room_name": "  Office ", "room_sensor": "sensor.office"}),
                ],
            )
            assert result["step_id"] == "rooms"
            (added,) = captured["data"]["rooms"]
            assert added["name"] == "Office" and added["sensor"] == "sensor.office"
            # A later release stored a field this form does not show.
            flow.config_entry.data["rooms"] = [{**added, "drives": "heat"}]
            _drive(
                flow,
                [
                    ("async_step_rooms", {"room_manage": added["id"]}),
                    ("async_step_rooms_edit", {"room_name": "Study", "room_sensor": "sensor.study"}),
                ],
            )
        assert captured["data"]["rooms"] == [
            {"id": added["id"], "name": "Study", "sensor": "sensor.study", "drives": "heat"}
        ]
        # Issue #1353 (PR 3): the zone reads the rooms now, so each save raises the "reload needed" repair (the
        # outputs appear on the reload); the flow itself never reloads.
        assert create_issue.call_count == 2
        assert {c.kwargs["translation_key"] for c in create_issue.call_args_list} == {"reload_needed"}
        flow.hass.config_entries.async_reload.assert_not_called()

    def test_delete(self):
        data = {**FULL_CONFIG, "rooms": [_room("a", "A", "sensor.a"), _room("b", "B", "sensor.b")]}
        flow, captured, companions = _flow(data)
        with companions:
            _drive(
                flow,
                [
                    ("async_step_rooms", {"room_manage": "a"}),
                    ("async_step_rooms_edit", {"room_name": "A", "room_sensor": "sensor.a", "delete_room": True}),
                ],
            )
        assert captured["data"]["rooms"] == [_room("b", "B", "sensor.b")]

    def test_main_sensor_only_counts_while_the_indoor_source_is_a_sensor(self):
        base = {**FULL_CONFIG, "indoor_temp_entity": "sensor.hall"}
        for source, expected in (("sensor", {"room_sensor": "room_sensor_is_main"}), ("climate_fallback", None)):
            flow, captured, companions = _flow({**base, "indoor_temp_source": source})
            with companions:
                result = _drive(
                    flow,
                    [
                        ("async_step_rooms", {"room_manage": "add_new"}),
                        ("async_step_rooms_add", {"room_name": "Hall", "room_sensor": "sensor.hall"}),
                    ],
                )
            if expected is None:
                assert result["step_id"] == "rooms" and captured["data"]["rooms"][0]["sensor"] == "sensor.hall"
            else:
                assert result["step_id"] == "rooms_add" and result["errors"] == expected
                assert "data" not in captured

    def test_errors_keep_what_was_typed(self):
        flow, captured, companions = _flow(dict(FULL_CONFIG), facts=(True, False))
        with companions:
            result = _drive(
                flow,
                [
                    ("async_step_rooms", {"room_manage": "add_new"}),
                    ("async_step_rooms_add", {"room_name": "Office", "room_sensor": "sensor.humidity"}),
                ],
            )
        assert result["errors"] == {"room_sensor": "room_sensor_not_temperature"}
        shown = {str(k): k for k in result["data_schema"].schema}
        assert shown["room_name"].default() == "Office"
        assert shown["room_sensor"].description["suggested_value"] == "sensor.humidity"
        assert "delete_room" not in shown, "a new room has nothing to delete"

    def test_at_the_cap_add_is_hidden_and_a_forced_add_is_refused(self):
        full = [_room(f"r{i}", f"Room {i}", f"sensor.r{i}") for i in range(rooms.MAX_ROOMS)]
        flow, captured, companions = _flow({**FULL_CONFIG, "rooms": full})
        with companions:
            listed = _drive(flow, [("async_step_rooms", None)])
            # The option list itself (no "Add") is checked through real Home Assistant (tests_ha).
            assert not listed.get("errors"), "the cap is a notice in the description, not a red error"
            placeholders = listed["description_placeholders"]
            assert placeholders["count"] == "10" and placeholders["max"] == "10"
            assert placeholders["notice"].startswith("\n\n") and placeholders["notice"].strip()
            # the defensive path: an add that reached the form anyway
            result = _drive(flow, [("async_step_rooms_add", {"room_name": "Eleven", "room_sensor": "sensor.r11"})])
        assert result["errors"] == {"base": "rooms_max_reached"}
        assert "data" not in captured

    def test_under_the_cap_there_is_no_notice(self):
        flow, _captured, companions = _flow(dict(FULL_CONFIG))
        with companions:
            listed = _drive(flow, [("async_step_rooms", None)])
        assert listed["description_placeholders"] == {"count": "0", "max": "10", "notice": ""}

    def test_outdoor_sensor_only_counts_while_the_outdoor_source_is_a_sensor(self):
        base = {**FULL_CONFIG, "outdoor_temp_entity": "sensor.porch"}
        for source, expected in (("sensor", {"room_sensor": "room_sensor_is_outdoor"}), ("weather_service", None)):
            flow, captured, companions = _flow({**base, "outdoor_temp_source": source})
            with companions:
                result = _drive(
                    flow,
                    [
                        ("async_step_rooms", {"room_manage": "add_new"}),
                        ("async_step_rooms_add", {"room_name": "Porch", "room_sensor": "sensor.porch"}),
                    ],
                )
            assert result.get("errors") == expected if expected else captured["data"]["rooms"][0]["name"] == "Porch"

    def test_edit_of_a_room_deleted_meanwhile_returns_to_the_list_and_adds_nothing(self):
        data = {**FULL_CONFIG, "rooms": [_room("a", "A", "sensor.a")]}
        flow, captured, companions = _flow(data)
        with companions:
            form = _drive(flow, [("async_step_rooms", {"room_manage": "a"})])
            assert form["step_id"] == "rooms_edit"
            flow.config_entry.data["rooms"] = []  # deleted from another settings dialog
            result = _drive(flow, [("async_step_rooms_edit", {"room_name": "A", "room_sensor": "sensor.a"})])
        assert result["step_id"] == "rooms"
        assert "data" not in captured, "nothing was saved: the edit did not turn into an add"
        assert flow._editing_room_id is None

    def test_add_and_edit_have_their_own_step(self):
        data = {**FULL_CONFIG, "rooms": [_room("a", "A", "sensor.a")]}
        flow, _captured, companions = _flow(data)
        with companions:
            add = _drive(flow, [("async_step_rooms", {"room_manage": "add_new"})])
            edit = _drive(flow, [("async_step_rooms", {"room_manage": "a"})])
        assert add["step_id"] == "rooms_add" and edit["step_id"] == "rooms_edit"
        assert "delete_room" in {str(k) for k in edit["data_schema"].schema}
        assert add["description_placeholders"] == {"max": "10", "max_len": "40"}
