"""Issue #1353 step 4: register balancing, the short-run / long-run split and the ranked suggestions.

A room whose gap grows on long runs is likely far from (or very close to) the air handler; a room whose gap is the same
on short and long runs points at the register or something blocking it. The panel lists at most two changes to make
first, the farthest past the limit first. The existing season advice is unchanged (``test_room_balance_1353.py``).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from custom_components.climate_advisor import room_balance as rb
from custom_components.climate_advisor.const import (
    ROOM_BALANCE_LONG_RUN_MINUTES,
    ROOM_BALANCE_MAX_SUGGESTIONS,
    ROOM_BALANCE_REGIME_MIN_HOURS,
)

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
MAIN = "climate.living"
ROOMS = [{"id": "r1", "name": "Office", "sensor": "sensor.office"}, {"id": "r2", "name": "Den", "sensor": "sensor.den"}]


def _row(minutes_ago: float, hvac: str, offsets: dict[str, float], main: float = 70.0) -> dict:
    return {
        "ts": (NOW - timedelta(minutes=minutes_ago)).isoformat(),
        "hvac": hvac,
        "indoor": main,
        "indoor_sensors": {MAIN: main},
        "room_temps": {rid: main + off for rid, off in offsets.items()},
    }


def _runs(start_ago: float, count: int, run_minutes: float, offsets: dict[str, float], hvac: str = "heating"):
    """``count`` runs of ``run_minutes`` (a row every 5 minutes), each followed by 10 idle minutes."""
    rows = []
    t = start_ago
    for _ in range(count):
        m = 0.0
        while m < run_minutes:
            rows.append(_row(t - m, hvac, offsets))
            m += 5
        rows.append(_row(t - run_minutes, "idle", offsets))
        t -= run_minutes + 10
    return rows, t


def _build(rows):
    return rb.build_room_balance(
        rows=rows, rooms=ROOMS, main_entity=MAIN, live={}, unit="fahrenheit", now=NOW, zone_hvac_action="idle"
    )


def test_a_gap_that_grows_on_long_runs_reads_as_distance_and_a_steady_one_as_the_register() -> None:
    # 12 short runs (10 min) then 4 long runs (60 min); Office is 1 F cold on short runs and 3 F cold on long ones,
    # Den is 2 F cold on both.
    short, t = _runs(30 * 60, 12, 10, {"r1": -1.0, "r2": -2.0})
    long, _ = _runs(t, 4, 60, {"r1": -3.0, "r2": -2.0})
    payload = _build(short + long)
    office, den = payload["rooms"]
    heating = office["regimes"]["heating"]
    assert heating["pattern"] == rb.PATTERN_GROWS
    assert heating["short"] == {"hours": 2.0, "offset": -1.0}
    assert heating["long"] == {"hours": 4.0, "offset": -3.0}
    assert den["regimes"]["heating"]["pattern"] == rb.PATTERN_STEADY
    assert office["regimes"]["cooling"] == {"short": None, "long": None, "pattern": None}
    assert payload["long_run_minutes"] == ROOM_BALANCE_LONG_RUN_MINUTES


def test_with_too_little_time_in_either_run_length_the_pattern_is_not_told() -> None:
    rows, _ = _runs(10 * 60, 3, 60, {"r1": -3.0, "r2": 0.0})
    office = _build(rows)["rooms"][0]
    assert office["regimes"]["heating"]["short"] is None
    assert office["regimes"]["heating"]["pattern"] is None


def test_offset_pattern_needs_both_regimes_on_the_same_side() -> None:
    need = ROOM_BALANCE_REGIME_MIN_HOURS * 3600

    def season(offset_f: float, seconds: float = need):
        s = rb._Season()
        s.seconds = seconds
        s.weighted_offset_f = offset_f * seconds
        return s

    assert rb.offset_pattern(season(-1.0), season(-1.5)) == rb.PATTERN_GROWS, "exactly the ratio counts"
    assert rb.offset_pattern(season(-1.0), season(-1.4)) == rb.PATTERN_STEADY
    assert rb.offset_pattern(season(1.0), season(-3.0)) == rb.PATTERN_STEADY, "opposite sides do not grow"
    assert rb.offset_pattern(season(-1.0, need - 1), season(-3.0)) is None
    assert rb.offset_pattern(None, season(-3.0)) is None
    assert rb._regime_block(season(1.0, 0.0), "fahrenheit") is None


def test_the_suggestions_are_the_two_rooms_farthest_past_the_limit() -> None:
    def room(rid: str, heating: tuple[str, float] | None, cooling: tuple[str, float] | None = None, pattern=None):
        out: dict = {"id": rid, "name": rid.upper(), "regimes": {"heating": {"pattern": pattern}}}
        for key, value in (("heating", heating), ("cooling", cooling)):
            if value is not None:
                out[key] = {"advice": value[0], "offset": value[1]}
        return out

    rooms = [
        room("a", ("open_more", -2.0), ("close_a_bit", -2.0)),  # both seasons, a tie: once, heating
        room("b", ("balanced", 0.2)),
        room("c", ("close_a_bit", 4.0), pattern="steady"),
        room("d", ("learning", None)),
        {"id": "e", "name": "E", "heating": "not a block"},
    ]
    found = rb.rank_suggestions(rooms, 1.5)
    assert ROOM_BALANCE_MAX_SUGGESTIONS == 2
    assert found == [
        {"room_id": "c", "room": "C", "season": "heating", "advice": "close_a_bit", "offset": 4.0, "pattern": "steady"},
        {"room_id": "a", "room": "A", "season": "heating", "advice": "open_more", "offset": -2.0, "pattern": None},
    ]
    assert rb.rank_suggestions([room("b", ("balanced", 0.2))], 1.5) == []


def test_a_room_is_suggested_once_for_the_season_the_zone_runs_now() -> None:
    """Spring or fall: a room can be cold while heating and cold while cooling (opposite advice). One line per room:
    the season running now, else the season farthest past the limit."""
    spring = {
        "id": "s",
        "name": "Sun room",
        "heating": {"advice": "open_more", "offset": -2.0},
        "cooling": {"advice": "close_a_bit", "offset": -3.0},
    }
    other = {"id": "o", "name": "Office", "heating": {"advice": "open_more", "offset": -1.8}}
    pick = {(s["room_id"], s["season"]) for s in rb.rank_suggestions([spring, other], 1.5, "heating")}
    assert pick == {("s", "heating"), ("o", "heating")}
    assert [(s["room_id"], s["season"]) for s in rb.rank_suggestions([spring], 1.5, "cooling")] == [("s", "cooling")]
    assert [(s["room_id"], s["season"]) for s in rb.rank_suggestions([spring], 1.5)] == [("s", "cooling")], (
        "idle: the season farthest past the limit"
    )
    only_heating = rb.rank_suggestions([other], 1.5, "cooling")
    assert [(s["room_id"], s["season"]) for s in only_heating] == [("o", "heating")]


def test_the_payload_lists_the_suggestions_and_never_fully_close() -> None:
    rows, _ = _runs(30 * 60, 30, 60, {"r1": -3.0, "r2": 0.0})
    payload = _build(rows)
    assert [(s["room_id"], s["advice"]) for s in payload["suggestions"]] == [("r1", "open_more")]
