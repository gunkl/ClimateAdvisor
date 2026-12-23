"""Issue #1986: linked zones never work against each other, wait for the one that goes first, and take turns.

Also what heats the house and who stands in for a device that does not answer. The pure decisions (``linked_group``);
nothing here touches Home Assistant.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.climate_advisor.linked_group import (
    HOUSE_EACH,
    HOUSE_MAIN,
    HOUSE_ROOMS,
    NO_SHARE,
    ORDER_MAIN_FIRST,
    ORDER_ROOM_FIRST,
    STAND_BACK_F,
    STEP_IN_AFTER_S,
    TURN_HOLD_BACK_F,
    TURN_MAX_HOME_PER_DAY,
    WHY_HOUSE,
    WHY_OPPOSITE,
    WHY_ORDER,
    WHY_TURN,
    HouseTakeover,
    Link,
    LinkedGroup,
    ZoneView,
    normalize_house,
    normalize_order,
    turn_members,
)

T0 = datetime(2026, 1, 6, 10, 0, tzinfo=UTC)
BOTH = frozenset({"heat", "cool"})
ALL = turn_members("main", {"room": BOTH})


def _zone(name: str, reading: float | None, can: frozenset[str] = BOTH, **kw: object) -> ZoneView:
    return ZoneView(name, reading, 70.0, 75.0, can, **kw)  # type: ignore[arg-type]


def _decide(group: LinkedGroup, views: list[ZoneView], link: Link | None = None, at: datetime = T0, **kw: object):
    links = {"room": link or Link("main")}
    return group.decide(views, links, now=at, home=bool(kw.pop("home", True)), **kw)  # type: ignore[arg-type]


def test_a_zone_without_a_link_is_never_changed():
    shares = LinkedGroup().decide([_zone("main", 60), _zone("other", 85)], {}, now=T0, home=True, turns=ALL)
    assert shares == {"main": NO_SHARE, "other": NO_SHARE}


def test_together_changes_nothing_while_both_need_heat():
    shares = _decide(LinkedGroup(), [_zone("main", 66), _zone("room", 68)])
    assert not any(s.any for s in shares.values())


@pytest.mark.parametrize(
    ("main", "room", "blocked_zone", "family"), [(66, 76, "room", "cool"), (69.5, 79, "main", "heat")]
)
def test_the_zone_furthest_from_its_target_goes_first_when_they_need_opposite_things(main, room, blocked_zone, family):
    shares = _decide(LinkedGroup(), [_zone("main", main), _zone("room", room)])
    assert shares[blocked_zone].blocked == frozenset({family})
    assert shares[blocked_zone].why == WHY_OPPOSITE
    assert not shares["main" if blocked_zone == "room" else "room"].any


def test_a_run_that_goes_on_past_its_target_still_blocks_the_opposite():
    shares = _decide(LinkedGroup(), [_zone("main", 70.2, running="heat"), _zone("room", 74.0, running="cool")])
    assert [s.blocked for s in shares.values()].count(frozenset()) == 1


def test_the_direction_does_not_flip_until_the_other_side_is_clearly_worse_and_time_has_passed():
    group = LinkedGroup()
    _decide(group, [_zone("main", 67), _zone("room", 76)])
    assert _decide(group, [_zone("main", 69), _zone("room", 79)], at=T0 + timedelta(minutes=10))["room"].blocked
    later = _decide(group, [_zone("main", 69), _zone("room", 79)], at=T0 + timedelta(minutes=31))
    assert later["main"].blocked == {"heat"}
    assert not later["room"].any


def test_a_zone_that_only_heats_is_not_blocked_from_cooling():
    shares = _decide(LinkedGroup(), [_zone("main", 66), _zone("room", 80, frozenset({"heat"}))])
    assert not any(s.any for s in shares.values())


@pytest.mark.parametrize(("order", "waits"), [(ORDER_MAIN_FIRST, "room"), (ORDER_ROOM_FIRST, "main")])
def test_the_zone_that_waits_holds_a_little_short_of_its_target(order, waits):
    shares = _decide(LinkedGroup(), [_zone("main", 70), _zone("room", 70)], Link("main", heating=order))
    assert shares[waits].back_heat_f == STAND_BACK_F
    assert shares[waits].back_cool_f == 0  # cooling is its own choice
    assert shares[waits].why == WHY_ORDER


def test_a_waiting_zone_steps_in_after_an_hour_short_of_its_target_and_waits_again_once_warm():
    group, link = LinkedGroup(), Link("main", heating=ORDER_MAIN_FIRST)
    views = [_zone("main", 70), _zone("room", 69)]
    assert _decide(group, views, link)["room"].any
    after = T0 + timedelta(seconds=STEP_IN_AFTER_S)
    assert not _decide(group, views, link, at=after)["room"].any
    assert not _decide(group, [_zone("main", 70), _zone("room", 69.9)], link, at=after)["room"].any
    assert _decide(group, [_zone("main", 70), _zone("room", 70)], link, at=after)["room"].any


@pytest.mark.parametrize("main", [_zone("main", 70, frozenset()), _zone("main", 70, frozenset({"cool"}))])
def test_no_zone_waits_for_one_that_cannot_heat_now(main):
    shares = _decide(LinkedGroup(), [main, _zone("room", 69)], Link("main", heating=ORDER_MAIN_FIRST))
    assert not shares["room"].any


def test_no_zone_waits_when_the_main_zone_is_gone():
    shares = _decide(LinkedGroup(), [_zone("room", 69)], Link("main", heating=ORDER_MAIN_FIRST))
    assert shares == {"room": NO_SHARE}


def test_a_turn_starts_only_on_a_real_need_and_holds_the_others_back():
    group = LinkedGroup()
    quiet = _decide(group, [_zone("main", 71), _zone("room", 71)], turns=ALL, home=False)
    assert not any(s.any for s in quiet.values())
    shares = _decide(group, [_zone("main", 71), _zone("room", 69.5)], turns=ALL, home=False)
    assert shares["main"].back_heat_f == TURN_HOLD_BACK_F
    assert shares["main"].why == WHY_TURN
    assert not shares["room"].any


def test_no_turn_when_not_allowed_or_when_another_zone_is_already_cold():
    views = [_zone("main", 71), _zone("room", 69.5)]
    assert not _decide(LinkedGroup(), views)["main"].any
    assert not _decide(LinkedGroup(), [_zone("main", 69), _zone("room", 69.5)], turns=ALL)["main"].any


@pytest.mark.parametrize(
    ("main", "minutes", "allowed"), [(68.5, 5, True), (71, 61, True), (71, 5, False)], ids=["cold", "over", "stopped"]
)
def test_a_turn_ends_when_another_zone_gets_cold_the_time_is_up_or_it_may_no_longer_run(main, minutes, allowed):
    group = LinkedGroup()
    _decide(group, [_zone("main", 71), _zone("room", 69.5)], turns=ALL)
    views = [_zone("main", main), _zone("room", 69.5)]
    shares = _decide(group, views, at=T0 + timedelta(minutes=minutes), turns=ALL if allowed else {})
    assert not shares["main"].any


def test_only_the_zones_that_take_part_wait_and_the_main_zone_takes_part_with_any_room():
    assert turn_members("main", {"room": frozenset()}) == {"heat": frozenset(), "cool": frozenset()}
    turns = turn_members("main", {"room": frozenset({"heat"}), "office": frozenset()})
    assert turns == {"heat": frozenset({"main", "room"}), "cool": frozenset()}
    group, links = LinkedGroup(), {"room": Link("main"), "office": Link("main")}
    views = [_zone("main", 71), _zone("office", 66), _zone("room", 69.5)]  # a cold office does not stop the others
    shares = group.decide(views, links, now=T0, home=True, turns=turns)
    assert group.turn is not None and group.turn.zone == "room"
    assert shares["main"].why == WHY_TURN and not shares["office"].any
    group.decide(views, links, now=T0, home=True, turns={"heat": frozenset({"main", "office"})})
    assert group.turn is None  # the room's own learning finished, or someone came home


def test_turns_alternate_and_stop_at_the_daily_limit():
    group, started = LinkedGroup(), []
    for step in range(12 * 12):
        views = [_zone("main", 69.8), _zone("room", 69.8)]
        _decide(group, views, at=T0 + timedelta(minutes=5 * step), turns=ALL)
        if group.turn is not None and (not started or started[-1][1] != group.turn.since):
            started.append((group.turn.zone, group.turn.since))
    assert [z for z, _ in started] == ["main", "room"] * (TURN_MAX_HOME_PER_DAY // 2)


def test_an_unknown_stored_choice_reads_as_together():
    assert [normalize_order(v) for v in ("main_first", "x", None, 3)] == ["main_first", *["together"] * 3]
    assert [normalize_house(v) for v in ("rooms", "x", None)] == ["rooms", HOUSE_EACH, HOUSE_EACH]


def _house(name: str, reading: float, **kw: object) -> ZoneView:
    return _zone(name, reading, safe_low_f=55.0, safe_high_f=85.0, **kw)


HEAT = frozenset({"heat"})
ROOMS = {"r1": Link("main", heating=ORDER_MAIN_FIRST), "r2": Link("main")}


@pytest.mark.parametrize(("house", "off"), [(HOUSE_MAIN, {"r1", "r2"}), (HOUSE_ROOMS, {"main"}), (HOUSE_EACH, set())])
def test_the_house_choice_keeps_the_other_heaters_off_and_replaces_the_heating_orders(house, off):
    views = [_house("main", 68), _house("r1", 68), _house("r2", 68)]
    shares = LinkedGroup().decide(views, ROOMS, now=T0, home=True, house=house)
    assert {z for z, s in shares.items() if s.blocked == HEAT and s.why == WHY_HOUSE} == off
    assert bool(shares["r1"].back_heat_f) == (house == HOUSE_EACH)


def test_the_house_choice_leaves_cooling_and_its_order_alone():
    link = {"r1": Link("main", cooling=ORDER_ROOM_FIRST)}
    views = [_house("main", 77), _house("r1", 77)]
    shares = LinkedGroup().decide(views, link, now=T0, home=True, house=HOUSE_ROOMS)
    assert shares["main"].blocked == HEAT
    assert shares["main"].back_cool_f == STAND_BACK_F


def test_a_room_without_a_heater_changes_nothing_for_the_others():
    """Rooms heat themselves, but one room only cools: the main zone's heat is still off, as chosen."""
    views = [_house("main", 68), _house("r1", 68), _house("r2", 68, equipment=frozenset({"cool"}))]
    shares = LinkedGroup().decide(views, ROOMS, now=T0, home=True, house=HOUSE_ROOMS)
    assert shares["main"].blocked == HEAT
    only_cool = [_house("main", 68), _house("r2", 68, equipment=frozenset({"cool"}))]
    shares = LinkedGroup().decide(only_cool, {"r2": Link("main")}, now=T0, home=True, house=HOUSE_ROOMS)
    assert not shares["main"].blocked  # nobody else could heat: the choice cannot apply


def _stand(take: HouseTakeover, views: list[ZoneView], minutes: float, **kw: object) -> frozenset[str]:
    args = {"house": HOUSE_ROOMS, "policy": "immediate", "delay_s": 600.0, "margin_f": 3.0, "back_s": 1200.0}
    return take.decide(views, ROOMS, now=T0 + timedelta(minutes=minutes), **{**args, **kw})  # type: ignore[arg-type]


def _views(out: str | None = None, main: float = 68, r1: float = 68) -> list[ZoneView]:
    temps = {"main": main, "r1": r1, "r2": 68.0}
    return [_house(z, t, available=z != out) for z, t in temps.items()]


def test_one_offline_room_is_enough_for_the_main_zone_to_heat_the_house_after_the_wait():
    take = HouseTakeover()
    assert not _stand(take, _views("r1"), 0)
    assert take.next_change_s() == 600.0
    assert not _stand(take, _views("r1"), 9)
    assert _stand(take, _views("r1"), 10) == {"main"}
    assert take.missing == "r1"
    # back: it must answer without a break for the whole switch-back wait
    assert _stand(take, _views(), 12) == {"main"}
    assert _stand(take, _views("r1"), 20) == {"main"}
    assert _stand(take, _views(), 25) == {"main"}
    assert _stand(take, _views(), 44) == {"main"}
    assert not _stand(take, _views(), 45)
    assert take.missing is None


def test_a_short_drop_changes_nothing():
    take = HouseTakeover()
    assert not _stand(take, _views("r1"), 0)
    assert not _stand(take, _views(), 5)
    assert not _stand(take, _views("r1"), 11)  # the wait starts again


@pytest.mark.parametrize(
    ("policy", "room", "steps_in"),
    [("if_needed", 68, False), ("if_needed", 66.9, True), ("never", 60, False), ("never", 54.9, True)],
)
def test_the_takeover_choice_decides_how_cold_the_room_without_its_device_may_get(policy, room, steps_in):
    take = HouseTakeover()
    _stand(take, _views("r1", r1=room), 0, policy=policy)
    assert bool(_stand(take, _views("r1", r1=room), 11, policy=policy)) is steps_in


def test_rooms_heat_themselves_when_the_main_zone_is_out():
    take = HouseTakeover()
    _stand(take, _views("main"), 0, house=HOUSE_MAIN)
    standing = _stand(take, _views("main"), 11, house=HOUSE_MAIN)
    assert standing == {"r1", "r2"}
    shares = LinkedGroup().decide(_views("main"), ROOMS, now=T0, home=True, house=HOUSE_MAIN, standing_in=standing)
    assert not any(s.blocked for s in shares.values())


def test_changing_the_choice_ends_a_stand_in():
    take = HouseTakeover()
    _stand(take, _views("r1"), 0)
    assert _stand(take, _views("r1"), 11)
    assert not _stand(take, _views("r1"), 12, house=HOUSE_EACH)
    assert take.missing is None


def test_only_a_device_that_still_needs_time_alone_starts_a_test_per_job():
    group, views = LinkedGroup(), [_zone("main", 69.8), _zone("room", 69.8)]
    none = {"heat": frozenset(), "cool": frozenset({"main", "room"})}
    assert not any(s.any for s in _decide(group, views, turns=ALL, turn_wants=none).values())
    shares = _decide(group, views, turns=ALL, turn_wants={"heat": frozenset({"room"})})
    assert group.turn is not None and group.turn.zone == "room"
    assert shares["main"].back_heat_f == TURN_HOLD_BACK_F and not shares["room"].any


def test_no_heating_test_while_one_system_heats_the_house():
    group, views = LinkedGroup(), [_zone("main", 69.8, equipment=BOTH), _zone("room", 69.8, equipment=BOTH)]
    _decide(group, views, turns=ALL, house=HOUSE_MAIN)
    assert group.turn is None
