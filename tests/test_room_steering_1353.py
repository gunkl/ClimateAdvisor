"""Issue #1353 step 4: the pure room-steering rules (which rooms steer, when, and the bedroom-sensor room).

Each test states the occupant-visible rule it pins. The engine wiring and the entities are pinned against a real
Home Assistant in ``tests_ha/test_room_steering_1353.py``.
"""

from __future__ import annotations

from datetime import time

import pytest

from custom_components.climate_advisor import room_steering as rs


def _room(rid: str, sensor: str, **extra):
    return {"id": rid, "name": rid.title(), "sensor": sensor, **extra}


BED = _room("bed", "sensor.bed", drives="both", when="sleep")


# ------------------------------------------------------------------------------------------------ reading the fields
@pytest.mark.parametrize(
    ("room", "drives", "when"),
    [
        ({}, None, "always"),
        ({"drives": "heat"}, "heat", "always"),
        ({"drives": "both", "when": "schedule"}, "both", "schedule"),
        ({"drives": "sideways", "when": "never"}, None, "always"),
        ({"drives": 3, "when": 4}, None, "always"),
        ({"drives": "none"}, None, "always"),
    ],
)
def test_a_room_reads_its_drives_and_when_with_safe_defaults(room, drives, when) -> None:
    assert rs.room_drives(room) == drives
    assert rs.room_when(room) == when


def test_drives_mode_both_counts_for_heat_and_cool_advice_only_for_neither() -> None:
    assert rs.drives_mode({"drives": "both"}, "heat") and rs.drives_mode({"drives": "both"}, "cool")
    assert rs.drives_mode({"drives": "heat"}, "heat") and not rs.drives_mode({"drives": "heat"}, "cool")
    assert not rs.drives_mode({}, "heat")


def test_the_bedroom_room_is_the_first_drives_both_during_sleep_room_and_does_not_steer() -> None:
    second_bed = _room("bed2", "sensor.bed2", drives="both", when="sleep")
    living = _room("liv", "sensor.liv", drives="heat")
    advice = _room("den", "sensor.den")
    rooms = [advice, BED, living, second_bed]
    assert rs.sleep_room_sensor(rooms) == "sensor.bed"
    assert rs.steering_rooms(rooms) == [living, second_bed], "only the first bedroom room is the sleep sensor"
    assert rs.uses_room_steering(rooms)
    assert not rs.uses_room_steering([BED, advice]), "the bedroom room alone is not room steering"
    assert rs.sleep_room_sensor([advice]) is None
    assert rs.sleep_room_sensor([{"drives": "both", "when": "sleep", "sensor": ""}]) is None


# ------------------------------------------------------------------------------------------------------- when rules
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("16:00", time(16, 0)),
        ("06:30:45", time(6, 30)),
        ("25:00", None),
        ("16", None),
        ("a:b", None),
        ("1:2:3:4", None),
        (None, None),
    ],
)
def test_clock_times_are_hh_mm_with_optional_seconds(value, expected) -> None:
    assert rs.parse_clock(value) == expected


def test_a_schedule_is_start_inclusive_end_exclusive_and_may_cross_midnight() -> None:
    day = (time(16), time(22))
    assert rs.schedule_active(*day, time(16, 0, 30))
    assert not rs.schedule_active(*day, time(22))
    assert not rs.schedule_active(*day, time(15, 59))
    night = (time(22), time(6))
    assert rs.schedule_active(*night, time(23)) and rs.schedule_active(*night, time(5, 59))
    assert not rs.schedule_active(*night, time(12))
    assert not rs.schedule_active(time(8), time(8), time(8)), "equal times are an empty schedule"


def test_each_when_option_steers_only_when_it_says() -> None:
    def active(room, now=time(12), sleep=False, occ=None):
        return rs.room_when_active(room, now=now, in_sleep_window=sleep, occupancy_state=occ)

    assert active({"drives": "heat"})
    assert active({"when": "sleep"}, sleep=True) and not active({"when": "sleep"})
    occ = {"when": "occupancy", "occupancy_entity": "binary_sensor.x"}
    assert active(occ, occ="on")
    assert not active(occ, occ="off")
    # Issue #1587 (steps 2-3): the one in-use rule (room_targets.room_in_use): an entity that cannot be read, or that
    # does not exist, counts as in use, so a dead motion-sensor battery never stops an occupied room being served.
    assert active(occ, occ="unavailable") and active(occ, occ="unknown") and active(occ)
    sched = {"when": "schedule", "schedule_start": "16:00", "schedule_end": "22:00:00"}
    assert active(sched, now=time(17)) and not active(sched, now=time(9))
    assert not active({"when": "schedule", "schedule_start": "16:00"}, now=time(17)), "a half schedule never steers"


# ------------------------------------------------------------------------------------------------------ the groups
def test_a_group_averages_its_active_rooms_that_read() -> None:
    rooms = [
        _room("a", "s.a", drives="heat"),
        _room("b", "s.b", drives="both"),
        _room("c", "s.c", drives="cool"),
        _room("d", "s.d", drives="heat"),  # inactive
        _room("e", "s.e", drives="heat"),  # no reading
        _room("f", "s.f", drives="heat"),  # not finite
    ]
    values = {"s.a": 62.0, "s.b": 66.0, "s.c": 80.0, "s.d": 50.0, "s.e": None, "s.f": float("nan")}
    reading = rs.group_reading(rooms, "heat", is_active=lambda r: r["id"] != "d", read_f=lambda r: values[r["sensor"]])
    assert reading == rs.GroupReading("heat", ("a", "b", "e", "f"), ("a", "b"), 64.0)
    assert reading.group == "heating"
    empty = rs.group_reading(rooms[:1], "cool", is_active=lambda r: True, read_f=lambda r: 70.0)
    assert empty.average_f is None and empty.group == "cooling"
    assert rs.GroupReading("off", (), (), None).group == "none"


def test_with_a_remote_main_sensor_the_coldest_steers_heat_and_the_warmest_steers_cool() -> None:
    assert rs.combine_with_main("heat", 64.0, None) == 64.0
    assert rs.combine_with_main("heat", 64.0, 62.0) == 62.0
    assert rs.combine_with_main("cool", 76.0, 78.0) == 78.0


# ------------------------------------------------------------------------------------- the bedroom room and old key
def test_room_names_are_made_unique_and_kept_short() -> None:
    rooms = [{"name": "Bedroom"}, {"name": "bedroom 2"}, {}]
    assert rs.unique_room_name("Bedroom", rooms, 40) == "Bedroom 3"
    assert rs.unique_room_name("Nursery", rooms, 40) == "Nursery"
    assert rs.unique_room_name("   ", [], 40) == "Bedroom"
    assert rs.unique_room_name("Bedroom", rooms, 8) == "Bedroo 2", "cut to fit with its number"


def _ids():
    counter = iter(range(100))
    return lambda: f"new{next(counter)}"


def _reconcile(rooms, sensor, max_rooms=8):
    return rs.reconcile_sleep_room(
        rooms, sensor, new_id=_ids(), name="Bedroom", max_rooms=max_rooms, max_name_length=40
    )


def test_reconcile_adds_the_bedroom_room_for_an_old_sleep_sensor() -> None:
    living = _room("liv", "sensor.liv", drives="heat")
    assert _reconcile([living], "sensor.bed") == [
        living,
        {"id": "new0", "name": "Bedroom", "sensor": "sensor.bed", "drives": "both", "when": "sleep"},
    ]


def test_reconcile_keeps_the_own_settings_of_a_room_that_has_the_sleep_sensor() -> None:
    """The key moved to a sensor a room already uses: that room keeps what the person set; the old bedroom room
    goes back to advice only."""
    den = _room("den", "sensor.bed", drives="heat", when="schedule", schedule_start="1:00", schedule_end="2:00")
    other_bed = _room("old", "sensor.old", drives="both", when="sleep")
    out = _reconcile([other_bed, den], "sensor.bed")
    assert out == [{"id": "old", "name": "Old", "sensor": "sensor.old"}, den]
    assert _reconcile([den], "sensor.bed") is None, "nothing to write: the room keeps its settings"


def test_reconcile_turns_an_advice_only_room_with_the_sleep_sensor_into_the_bedroom_room() -> None:
    """1.0.9 and later let people add the bedroom sensor as an advice room: it becomes the bedroom room (it had no
    steering settings, so nothing is lost)."""
    advice = _room("bed", "sensor.bed")
    living = _room("liv", "sensor.liv", drives="heat")
    assert _reconcile([living, advice], "sensor.bed") == [living, BED]


def test_reconcile_writes_nothing_when_the_rooms_already_agree() -> None:
    assert _reconcile([BED], "sensor.bed") is None
    assert _reconcile([_room("liv", "sensor.liv")], None) is None
    assert _reconcile([_room("liv", "sensor.liv")], "") is None


def test_reconcile_with_no_sleep_sensor_returns_the_bedroom_room_to_advice_only() -> None:
    assert _reconcile([BED], None) == [{"id": "bed", "name": "Bed", "sensor": "sensor.bed"}]


def test_reconcile_with_a_full_list_keeps_the_old_key_alone() -> None:
    full = [_room(f"r{i}", f"sensor.r{i}") for i in range(2)]
    assert _reconcile(full, "sensor.bed", max_rooms=2) is None
    with_bed_advice = [full[0], _room("bed", "sensor.bed")]
    assert _reconcile(with_bed_advice, "sensor.bed", max_rooms=2) == [full[0], BED], (
        "an advice-only room with the sleep sensor becomes the bedroom room, full list or not"
    )
    other_bed = _room("old", "sensor.old", drives="both", when="sleep")
    out = _reconcile([other_bed, full[0]], "sensor.bed", max_rooms=2)
    assert out == [{"id": "old", "name": "Old", "sensor": "sensor.old"}, full[0]]


def test_the_old_key_is_written_only_when_the_bedroom_room_changed() -> None:
    living = _room("liv", "sensor.liv")
    assert rs.sleep_key_after_save([living], [living, BED]) == (True, "sensor.bed")
    assert rs.sleep_key_after_save([BED], [living], "sensor.bed") == (True, None)
    assert rs.sleep_key_after_save([BED], [living], "sensor.new") == (False, None), (
        "a key set elsewhere in the same session is never cleared by deleting the old bedroom room"
    )
    assert rs.sleep_key_after_save([BED], [living]) == (False, None)
    assert rs.sleep_key_after_save([BED], [BED, living]) == (False, "sensor.bed")


# --------------------------------------------------------------------------------------------------- the Rooms form
def _error(drives="heat", when="always", start=None, end=None, occ=None, rooms=(), editing=None):
    return rs.steering_form_error(
        drives=drives,
        when=when,
        schedule_start=start,
        schedule_end=end,
        occupancy_entity=occ,
        rooms=list(rooms),
        editing_id=editing,
    )


def test_the_form_checks_schedule_occupancy_and_a_second_bedroom() -> None:
    assert _error(drives="none", when="schedule") is None, "advice only is never checked"
    assert _error() is None
    assert _error(when="schedule", start="16:00", end="16:00") == ("schedule_start", "room_schedule_invalid")
    assert _error(when="schedule", start="16:00") == ("schedule_start", "room_schedule_invalid")
    assert _error(when="schedule", start="16:00", end="22:00") is None
    assert _error(when="occupancy") == ("occupancy_entity", "room_occupancy_required")
    assert _error(when="occupancy", occ="binary_sensor.x") is None
    assert _error(drives="both", when="sleep", rooms=[BED]) == ("when", "room_sleep_duplicate")
    assert _error(drives="both", when="sleep", rooms=[BED], editing="bed") is None, "editing the bedroom room itself"


def test_the_form_stores_only_the_fields_that_apply() -> None:
    def fields(drives, when, start="16:00", end="22:00", occ="binary_sensor.x"):
        return rs.steering_fields(
            drives=drives, when=when, schedule_start=start, schedule_end=end, occupancy_entity=occ
        )

    assert fields("none", "schedule") == {}
    assert fields("heat", "always") == {"drives": "heat"}
    assert fields("cool", "sleep") == {"drives": "cool", "when": "sleep"}
    assert fields("both", "schedule") == {
        "drives": "both",
        "when": "schedule",
        "schedule_start": "16:00",
        "schedule_end": "22:00",
    }
    assert fields("heat", "occupancy") == {"drives": "heat", "when": "occupancy", "occupancy_entity": "binary_sensor.x"}
    assert fields("heat", "bogus") == {"drives": "heat"}
