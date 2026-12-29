"""Issue #1986: when linked zones take turns running alone, when they stop, and what the dashboard says about it.

Occupant view: turns happen while nobody is home, or at home when the room allows it, never in sleep hours or around
high-cost hours, and end for good once each device has been seen running alone long enough.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from custom_components.climate_advisor import api
from custom_components.climate_advisor import linked_group_live as live
from custom_components.climate_advisor.comfort_periods import LIVE_KEY, LivePeriods
from custom_components.climate_advisor.linked_zones import TURN_LEARNED_ALONE_H, alone_hours, still_to_learn

NOW = datetime(2026, 1, 20, 14, 0, tzinfo=UTC)


def _rows(hvac: str, near: float, hours: float, end: datetime = NOW) -> list[dict]:
    steps = int(hours * 4)
    return [
        {"ts": (end - timedelta(minutes=15 * (steps - k))).isoformat(), "hvac": hvac, "near_f": 68.0, "near_u": near}
        for k in range(steps + 1)
    ]


def test_hours_count_only_while_exactly_one_of_the_two_runs():
    assert alone_hours(_rows("heating", 0.0, 3), NOW)["heat"] == (pytest.approx(3.0), 0.0)
    assert alone_hours(_rows("idle", 0.6, 3), NOW)["heat"] == (0.0, pytest.approx(3.0))
    assert alone_hours(_rows("heating", 0.6, 3), NOW)["heat"] == (0.0, 0.0)
    assert alone_hours(_rows("idle", -1.0, 3), NOW) == {"heat": (0.0, 0.0), "cool": (0.0, pytest.approx(3.0))}


def test_rows_without_the_main_zone_a_bad_time_or_from_long_ago_do_not_count():
    old = _rows("heating", 0.0, 3, NOW - timedelta(days=90))
    unlinked = [{k: v for k, v in r.items() if not k.startswith("near")} for r in _rows("heating", 0.0, 3)]
    gap = [_rows("heating", 0.0, 1, NOW - timedelta(hours=9))[0], _rows("idle", 0.0, 1)[0]]
    assert alone_hours([*old, {"ts": "?"}, *unlinked], NOW)["heat"] == (0.0, 0.0)
    assert alone_hours(gap, NOW)["heat"] == (pytest.approx(0.5), 0.0), "a row speaks for half an hour at most"


def test_a_job_is_learned_once_each_device_ran_alone_long_enough():
    own = _rows("heating", 0.0, TURN_LEARNED_ALONE_H + 1, NOW - timedelta(days=2))
    assert still_to_learn(own, NOW) == ({"cool"}, {"heat", "cool"})
    assert still_to_learn([*own, *_rows("idle", 1.0, TURN_LEARNED_ALONE_H + 1)], NOW) == ({"cool"}, {"cool"})


def _zone(entry: str, occupancy: str = "away", **kw):
    """Just what the turn rules read of a zone."""
    config = {"wake_time": "06:30", "sleep_time": "22:30", **kw.pop("config", {})}
    zone = SimpleNamespace(
        _entry_id=entry,
        _occupancy_mode=occupancy,
        config=config,
        early=kw.pop("early", None),
        arrival=kw.pop("arrival", None),
        chart=SimpleNamespace(history=SimpleNamespace(raw_entries=lambda: kw.get("rows", []))),
        tou=SimpleNamespace(
            bank_owns_setpoint=lambda: kw.get("bank", False),
            peak_at=lambda: SimpleNamespace(adjusts=kw.get("peak", False)),
        ),
        current_classification=SimpleNamespace(hvac_mode="heat"),
    )
    return zone


def _turns(main, room, now: datetime = NOW, families: frozenset[str] = frozenset({"heat"})):
    runner = live.LinkedGroupRunner(main)
    runner.families = lambda _c: families  # type: ignore[method-assign]
    return runner.turns({"main": main, "room": room}, now)[0].get("heat", frozenset())


class _InPeriod(LivePeriods):
    def __init__(self) -> None:
        pass

    def active(self, _at=None):
        return SimpleNamespace(value=lambda _key: 70.0)


ON = {"linked_turns_when_home": True}


@pytest.mark.parametrize(
    ("main", "room", "expected"),
    [
        ({}, {}, True),
        ({"occupancy": "vacation"}, {"occupancy": "vacation"}, True),
        ({"occupancy": "home"}, {}, False),
        ({}, {"occupancy": "home"}, False),
        ({"occupancy": "home"}, {"occupancy": "home", "config": ON}, True),
        ({"peak": True}, {}, False),
        ({}, {"bank": True}, False),
        ({"early": SimpleNamespace(running=object())}, {}, False),
        ({"config": {LIVE_KEY: _InPeriod()}}, {}, False),
        ({}, {"config": {LIVE_KEY: _InPeriod()}}, False),
        ({"arrival": SimpleNamespace(preparing=True)}, {}, False),
        ({}, {"arrival": SimpleNamespace(preparing=True)}, False),
        ({"arrival": SimpleNamespace(preparing=False)}, {}, True),
    ],
    ids=[
        "away",
        "vacation",
        "home",
        "someone in the room",
        "home allowed",
        "high cost",
        "pre-heating",
        "early start",
        "comfort period",
        "room comfort period",
        "arrival",
        "room arrival",
        "no arrival yet",
    ],
)
def test_who_may_take_turns(main, room, expected):
    assert _turns(_zone("main", **main), _zone("room", **room)) == (
        frozenset({"main", "room"}) if expected else frozenset()
    )


def test_no_turns_in_sleep_hours_at_home_but_while_away_the_night_counts():
    night = NOW.replace(hour=2)
    assert not _turns(_zone("main", "home"), _zone("room", "home", config=ON), night)
    assert _turns(_zone("main"), _zone("room"), night)


def test_a_learned_room_and_a_device_that_cannot_do_the_job_take_no_turns():
    rows = [
        *_rows("heating", 0.0, TURN_LEARNED_ALONE_H + 1, NOW - timedelta(days=2)),
        *_rows("idle", 1.0, TURN_LEARNED_ALONE_H + 1),
    ]
    assert not _turns(_zone("main"), _zone("room", rows=rows))
    assert not _turns(_zone("main"), _zone("room"), families=frozenset({"cool"}))


def test_the_hint_shows_only_while_learning_is_unfinished_and_turns_wait_for_an_empty_home():
    def hint(room) -> bool:
        runner = live.LinkedGroupRunner(_zone("main"))
        runner.families = lambda _c: frozenset({"heat"})  # type: ignore[method-assign]
        return runner.learning_hint(room)

    assert hint(_zone("room"))
    assert not hint(_zone("room", config=ON))
    assert not hint(_zone("room", config={"heating_system": "radiators"})), "no gain in homes with radiators"
    mild = _zone("room")
    mild.current_classification = SimpleNamespace(hvac_mode="off")
    assert not hint(mild)


def test_only_the_device_that_still_needs_time_alone_is_tested():
    own_done = _rows("heating", 0.0, TURN_LEARNED_ALONE_H + 1, NOW - timedelta(days=2))
    main_done = _rows("idle", 1.0, TURN_LEARNED_ALONE_H + 1)
    for rows, wanted in (([], {"main", "room"}), (own_done, {"main"}), (main_done, {"room"})):
        runner = live.LinkedGroupRunner(_zone("main"))
        runner.families = lambda _c: frozenset({"heat"})  # type: ignore[method-assign]
        members, wants = runner.turns({"main": runner._main, "room": _zone("room", rows=rows)}, NOW)
        assert members["heat"] == {"main", "room"}, "the other one still waits"
        assert wants == {"heat": wanted, "cool": frozenset()}


def test_no_hint_while_one_system_heats_the_house_or_on_a_cooling_day():
    def hint(main, mode: str = "heat") -> bool:
        runner = live.LinkedGroupRunner(main)
        runner.families = lambda _c: frozenset({"heat", "cool"})  # type: ignore[method-assign]
        room = _zone("room")
        room.current_classification = SimpleNamespace(hvac_mode=mode)
        return runner.learning_hint(room)

    assert hint(_zone("main"))
    assert not hint(_zone("main"), "cool")
    assert not hint(_zone("main", config={"linked_house_heating": "main_zone"}))


def test_the_learning_data_carries_the_hint_for_a_room_only_and_survives_an_error(caplog):
    runner = SimpleNamespace(learning_hint=lambda _c: True)
    main = SimpleNamespace(config={}, linked_group=runner)
    room = SimpleNamespace(config={"linked_main_zone": "main"}, _linked_main=lambda: main)
    assert api._linked_turns_hint(room) == 4, "tests a day while home"
    assert api._linked_turns_hint(main) is None, "the switch is on the room"
    runner.learning_hint = lambda _c: False
    assert api._linked_turns_hint(room) is None
    runner.learning_hint = None  # raises when called
    with caplog.at_level("DEBUG"):
        assert api._linked_turns_hint(room) is None
    assert "hint unavailable" in caplog.text
