"""Issue #1986: which zones can be linked, and which settings a linked room zone runs with."""

from __future__ import annotations

import pytest

from custom_components.climate_advisor.linked_zones import (
    MAX_ROOM_ZONES,
    follows_high_cost,
    follows_occupancy,
    linked_rooms,
    main_zone_choices,
    running_settings,
)

HOUSE = {
    "home_toggle_entity": "input_boolean.home",
    "vacation_toggle_entity": "input_boolean.vacation",
    "home_toggle_invert": True,
    "schedules": [{"name": "Peak", "start": "16:00", "end": "21:00"}],
    "comfort_heat": 70,
}
ROOM = {
    "home_toggle_entity": "input_boolean.room_used",
    "guest_toggle_entity": "input_boolean.room_guest",
    "comfort_heat": 66,
    "linked_main_zone": "main",
}


def test_a_linked_room_takes_the_toggles_and_schedules_and_nothing_else() -> None:
    run = running_settings(ROOM, HOUSE)
    assert run["home_toggle_entity"] == "input_boolean.home"
    assert run["home_toggle_invert"] is True
    assert "guest_toggle_entity" not in run  # the main zone has none: the room's own must not mix in
    assert run["schedules"] == HOUSE["schedules"]
    assert run["schedules"] is not HOUSE["schedules"]
    assert run["comfort_heat"] == 66
    assert ROOM["home_toggle_entity"] == "input_boolean.room_used"  # the saved settings are untouched


@pytest.mark.parametrize("own", [{}, ROOM, HOUSE])
def test_without_a_main_zone_a_zone_runs_with_its_own_settings(own) -> None:
    assert running_settings(own, None) == own


def test_each_choice_can_be_turned_off() -> None:
    run = running_settings({**ROOM, "linked_follow_occupancy": False}, HOUSE)
    assert run["home_toggle_entity"] == "input_boolean.room_used"
    assert run["schedules"] == HOUSE["schedules"]
    run = running_settings({**ROOM, "linked_follow_high_cost": False}, HOUSE)
    assert run["home_toggle_entity"] == "input_boolean.home"
    assert "schedules" not in run


def test_a_main_zone_without_toggles_or_schedules_leaves_the_rooms_own() -> None:
    own = {**ROOM, "schedules": [{"name": "Mine"}]}
    assert running_settings(own, {"comfort_heat": 70, "schedules": []}) == own
    assert not follows_occupancy(own, {})
    assert not follows_high_cost(own, {})
    assert not follows_occupancy(own, None)


def test_one_level_and_at_most_five_rooms() -> None:
    zones = {"main": {}, "a": {"linked_main_zone": "main"}, "b": {}, "c": {}}
    assert linked_rooms(zones, "main") == ["a"]
    assert main_zone_choices(zones, "b") == ["main", "c"]  # not the room, not itself
    assert main_zone_choices(zones, "main") == []  # a main zone cannot become a room
    assert main_zone_choices(zones, None) == ["main", "b", "c"]  # a zone being set up
    full = {"main": {}, **{f"r{i}": {"linked_main_zone": "main"} for i in range(MAX_ROOM_ZONES)}, "new": {}}
    assert main_zone_choices(full, "new") == []
    assert main_zone_choices(full, "r0") == ["main", "new"]  # its own main zone stays selectable
