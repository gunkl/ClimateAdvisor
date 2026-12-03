"""Register balance advice per room (Issue #1353, R3a PR 5): ``room_balance.py``, behind the Rooms panel.

The advice table (heating and cooling, the 1.5 F / 0.8 C edges, the 6 h boundary), the time-weighted offsets read from
chart_log rows, gaps, a room added mid-window, missing data, Celsius, the sparkline and the live fields.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from custom_components.climate_advisor import room_balance as rb
from custom_components.climate_advisor import rooms as rooms_mod
from custom_components.climate_advisor.const import (
    ROOM_BALANCE_LIMIT_C,
    ROOM_BALANCE_LIMIT_F,
    ROOM_BALANCE_MAX_GAP_MINUTES,
    ROOM_BALANCE_MIN_HOURS,
    ROOM_BALANCE_TREND_STEP_MINUTES,
    ROOM_BALANCE_WINDOW_DAYS,
)

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=UTC)
MAIN = "climate.living"
ROOMS = [{"id": "r1", "name": "Office", "sensor": "sensor.office"}, {"id": "r2", "name": "Den", "sensor": "sensor.den"}]
HOUR = 3600.0


def _row(minutes_ago: float, hvac: str, main: float | None, rooms: dict | None, **extra):
    ts = (NOW - timedelta(minutes=minutes_ago)).isoformat()
    row: dict = {"ts": ts, "hvac": hvac, "indoor": main, "indoor_sensors": {MAIN: main}}
    if rooms is not None:
        row["room_temps"] = rooms
    row.update(extra)
    return row


def _run(rows, *, rooms=ROOMS, live=None, unit="fahrenheit", main=MAIN, now=NOW, action="heating"):
    return rb.build_room_balance(
        rows=rows, rooms=rooms, main_entity=main, live=live or {}, unit=unit, now=now, zone_hvac_action=action
    )


def _steady(hvac: str, hours: float, main: float, room_offsets: dict[str, float], *, start_ago: float | None = None):
    """Rows every 30 min covering ``hours`` of ``hvac``, the last one 30 min before ``now`` + a closing idle row."""
    start = start_ago if start_ago is not None else hours * 60
    rows = []
    minutes = start
    while minutes > start - hours * 60:
        rows.append(_row(minutes, hvac, main, {rid: main + off for rid, off in room_offsets.items()}))
        minutes -= 30
    rows.append(_row(minutes, "idle", main, {rid: main + off for rid, off in room_offsets.items()}))
    return rows


# --------------------------------------------------------------------------------------------- the advice table
@pytest.mark.parametrize(
    ("season", "offset_f", "expected"),
    [
        (rb.SEASON_HEATING, -1.5, rb.ADVICE_OPEN_MORE),  # exactly the limit counts
        (rb.SEASON_HEATING, -1.46, rb.ADVICE_OPEN_MORE),  # shown as -1.5, so it must not read "balanced"
        (rb.SEASON_HEATING, -1.44, rb.ADVICE_BALANCED),  # shown as -1.4
        (rb.SEASON_HEATING, -4.0, rb.ADVICE_OPEN_MORE),
        (rb.SEASON_HEATING, 1.5, rb.ADVICE_CLOSE_A_BIT),
        (rb.SEASON_HEATING, 1.46, rb.ADVICE_CLOSE_A_BIT),
        (rb.SEASON_HEATING, 1.44, rb.ADVICE_BALANCED),
        (rb.SEASON_HEATING, 3.0, rb.ADVICE_CLOSE_A_BIT),
        (rb.SEASON_HEATING, 0.0, rb.ADVICE_BALANCED),
        # cooling: the same numbers with the advice reversed (a warm room while cooling needs more air)
        (rb.SEASON_COOLING, 1.5, rb.ADVICE_OPEN_MORE),
        (rb.SEASON_COOLING, 1.44, rb.ADVICE_BALANCED),
        (rb.SEASON_COOLING, -1.5, rb.ADVICE_CLOSE_A_BIT),
        (rb.SEASON_COOLING, -1.44, rb.ADVICE_BALANCED),
        (rb.SEASON_COOLING, 0.0, rb.ADVICE_BALANCED),
    ],
)
def test_advice_table_fahrenheit(season, offset_f, expected):
    assert rb.advice_for(season, 10 * HOUR, offset_f, "fahrenheit") == expected


@pytest.mark.parametrize(
    ("season", "offset_c", "expected"),
    [
        (rb.SEASON_HEATING, -0.8, rb.ADVICE_OPEN_MORE),  # 0.8 C is the Celsius limit, exactly
        (rb.SEASON_HEATING, -0.79, rb.ADVICE_OPEN_MORE),  # shown as -0.8, so it must not read "balanced"
        (rb.SEASON_HEATING, -0.74, rb.ADVICE_BALANCED),  # shown as -0.7
        (rb.SEASON_HEATING, 0.8, rb.ADVICE_CLOSE_A_BIT),
        (rb.SEASON_HEATING, 0.74, rb.ADVICE_BALANCED),
        (rb.SEASON_COOLING, 0.8, rb.ADVICE_OPEN_MORE),
        (rb.SEASON_COOLING, -0.8, rb.ADVICE_CLOSE_A_BIT),
        (rb.SEASON_COOLING, 0.74, rb.ADVICE_BALANCED),
    ],
)
def test_advice_table_celsius(season, offset_c, expected):
    # The offset arrives in internal F deltas: a Celsius zone's 0.8 degrees is 1.44 F, and it must read as the limit.
    assert rb.advice_for(season, 10 * HOUR, offset_c * 9 / 5, "celsius") == expected


def test_limits_are_the_documented_numbers():
    assert ROOM_BALANCE_LIMIT_F == 1.5
    assert ROOM_BALANCE_LIMIT_C == 0.8
    assert rb.limit_for_unit("fahrenheit") == 1.5
    assert rb.limit_for_unit("celsius") == 0.8
    assert ROOM_BALANCE_WINDOW_DAYS == 7
    assert ROOM_BALANCE_MIN_HOURS == 6.0


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (6 * HOUR, rb.ADVICE_OPEN_MORE),  # 6 h exactly is enough
        (6 * HOUR - 1, rb.ADVICE_LEARNING),
        (0.0, rb.ADVICE_LEARNING),
        (100 * HOUR, rb.ADVICE_OPEN_MORE),
    ],
)
def test_six_hour_boundary(seconds, expected):
    assert rb.advice_for(rb.SEASON_HEATING, seconds, -3.0, "fahrenheit") == expected


def test_no_mean_is_learning_whatever_the_hours():
    assert rb.advice_for(rb.SEASON_HEATING, 50 * HOUR, None, "fahrenheit") == rb.ADVICE_LEARNING


# ------------------------------------------------------------------------------------------- reading chart rows
def test_heating_offset_and_hours_from_rows():
    # 7 h of heating (14 half-hour rows), Office 2 F below the main sensor, Den 2 F above it.
    rows = _steady("heating", 7, 70.0, {"r1": -2.0, "r2": 2.0})
    out = _run(rows)
    office, den = out["rooms"]
    assert office["heating"] == {"hours": 7.0, "offset": -2.0, "advice": rb.ADVICE_OPEN_MORE}
    assert den["heating"] == {"hours": 7.0, "offset": 2.0, "advice": rb.ADVICE_CLOSE_A_BIT}
    assert office["cooling"] is None
    assert out["unit"] == "fahrenheit"
    assert out["window_days"] == 7
    assert out["min_hours"] == 6.0
    assert out["limit"] == 1.5
    assert out["zone_hvac_action"] == "heating"


def test_balanced_room_and_under_six_hours_learns():
    rows = _steady("heating", 7, 70.0, {"r1": 0.5, "r2": -3.0})
    assert _run(rows)["rooms"][0]["heating"]["advice"] == rb.ADVICE_BALANCED
    short = _steady("heating", 5.5, 70.0, {"r1": -3.0, "r2": -3.0})
    block = _run(short)["rooms"][0]["heating"]
    assert block["hours"] == 5.5
    assert block["advice"] == rb.ADVICE_LEARNING  # the offset is shown, the advice waits for 6 h


def test_cooling_is_its_own_season_with_the_advice_reversed():
    rows = _steady("cooling", 8, 75.0, {"r1": 2.0, "r2": -2.0})
    office, den = _run(rows, action="cooling")["rooms"]
    assert office["cooling"] == {"hours": 8.0, "offset": 2.0, "advice": rb.ADVICE_OPEN_MORE}  # warm while cooling
    assert den["cooling"] == {"hours": 8.0, "offset": -2.0, "advice": rb.ADVICE_CLOSE_A_BIT}
    assert office["heating"] is None


def test_both_seasons_are_shown_separately():
    rows = _steady("heating", 7, 70.0, {"r1": -2.0, "r2": 0.0}) + _steady(
        "cooling", 7, 76.0, {"r1": 0.0, "r2": 3.0}, start_ago=1000
    )
    office, den = _run(rows)["rooms"]
    assert office["heating"]["advice"] == rb.ADVICE_OPEN_MORE
    assert office["cooling"]["advice"] == rb.ADVICE_BALANCED
    assert den["heating"]["advice"] == rb.ADVICE_BALANCED
    assert den["cooling"]["advice"] == rb.ADVICE_OPEN_MORE


def test_offset_is_time_weighted():
    # 1 h at -4 F then 3 h at -1 F: the mean is (-4*1 + -1*3) / 4 = -1.75, not the plain mean of the four rows.
    rows = [
        _row(240, "heating", 70.0, {"r1": 66.0}),
        _row(180, "heating", 70.0, {"r1": 69.0}),
        _row(120, "heating", 70.0, {"r1": 69.0}),
        _row(60, "heating", 70.0, {"r1": 69.0}),
        _row(0, "idle", 70.0, {"r1": 69.0}),
    ]
    assert _run(rows, rooms=ROOMS[:1])["rooms"][0]["heating"] == {
        "hours": 4.0,
        "offset": -1.8,  # -1.75 shown to one decimal
        "advice": rb.ADVICE_LEARNING,
    }


def test_the_newest_row_counts_until_now():
    rows = [_row(30, "heating", 70.0, {"r1": 68.0})]
    assert _run(rows, rooms=ROOMS[:1])["rooms"][0]["heating"]["hours"] == 0.5


def test_a_gap_is_not_counted():
    # Nothing for 3 h (a restart) between two rows: the stretch between them is not heating we observed.
    rows = [
        _row(300, "heating", 70.0, {"r1": 68.0}),
        _row(240, "heating", 70.0, {"r1": 68.0}),  # counts 1 h up to the next row
        _row(60, "heating", 70.0, {"r1": 68.0}),  # 3 h later: the 3 h are skipped, this row counts 1 h to now
        _row(0, "idle", 70.0, {"r1": 68.0}),
    ]
    assert _run(rows, rooms=ROOMS[:1])["rooms"][0]["heating"]["hours"] == 2.0
    limit = ROOM_BALANCE_MAX_GAP_MINUTES
    exact = [_row(limit, "heating", 70.0, {"r1": 68.0}), _row(0, "idle", 70.0, {"r1": 68.0})]
    assert _run(exact, rooms=ROOMS[:1])["rooms"][0]["heating"]["hours"] == 1.0  # exactly the limit still counts
    over = [_row(limit + 1, "heating", 70.0, {"r1": 68.0}), _row(0, "idle", 70.0, {"r1": 68.0})]
    assert _run(over, rooms=ROOMS[:1])["rooms"][0]["heating"] is None


def test_only_heating_and_cooling_rows_count():
    rows = [
        _row(180, "idle", 70.0, {"r1": 60.0}),
        _row(150, "fan", 70.0, {"r1": 60.0}),
        _row(120, "", 70.0, {"r1": 60.0}),
        _row(90, "HEATING", 70.0, {"r1": 68.0}),  # case is ignored
        _row(60, "idle", 70.0, {"r1": 60.0}),
    ]
    block = _run(rows, rooms=ROOMS[:1])["rooms"][0]["heating"]
    assert block["hours"] == 0.5
    assert block["offset"] == -2.0


def test_main_reading_is_the_main_sensor_not_the_swapped_indoor():
    # In the sleep window ``indoor`` is the bedroom sensor; the offset must use the main sensor's own reading.
    rows = [_row(60, "heating", 70.0, {"r1": 68.0}, indoor=64.0), _row(0, "idle", 70.0, {"r1": 68.0}, indoor=64.0)]
    assert _run(rows, rooms=ROOMS[:1])["rooms"][0]["heating"]["offset"] == -2.0


def test_a_row_without_the_main_reading_or_the_room_reading_counts_for_nothing():
    rows = [
        _row(120, "heating", None, {"r1": 68.0}),  # main unreadable
        _row(90, "heating", 70.0, {"r1": None}),  # room unreadable
        _row(60, "heating", 70.0, {"r1": "warm"}),  # not a number
        _row(45, "heating", 70.0, {"r1": True}),  # a bool is not a reading
        _row(30, "heating", 70.0, {"r1": float("nan")}),
        _row(15, "heating", 70.0, {}),  # no room entry
        _row(10, "heating", 70.0, None),  # no room_temps at all (a row from before rooms)
    ]
    assert _run(rows, rooms=ROOMS[:1])["rooms"][0]["heating"] is None
    no_sensors = _row(60, "heating", 70.0, {"r1": 68.0})
    no_sensors["indoor_sensors"] = "broken"
    assert _run([no_sensors], rooms=ROOMS[:1])["rooms"][0]["heating"] is None
    other_main = [_row(60, "heating", 70.0, {"r1": 68.0}), _row(0, "idle", 70.0, {"r1": 68.0})]
    assert _run(other_main, rooms=ROOMS[:1], main="sensor.not_logged")["rooms"][0]["heating"] is None


def test_a_room_added_mid_window_counts_from_its_first_reading():
    old = _steady("heating", 4, 70.0, {"r1": -2.0}, start_ago=600)
    new = _steady("heating", 4, 70.0, {"r1": -2.0, "r2": -2.0}, start_ago=240)
    office, den = _run(old + new)["rooms"]
    assert office["heating"]["hours"] == 8.0
    assert den["heating"]["hours"] == 4.0
    assert den["heating"]["advice"] == rb.ADVICE_LEARNING  # not enough yet
    assert office["heating"]["advice"] == rb.ADVICE_OPEN_MORE


def test_rows_outside_the_window_and_unreadable_timestamps_are_ignored():
    inside = _row(60, "heating", 70.0, {"r1": 68.0})
    old = _row(ROOM_BALANCE_WINDOW_DAYS * 1440 + 5, "heating", 70.0, {"r1": 60.0})
    future = _row(-30, "heating", 70.0, {"r1": 60.0})
    bad = {"ts": "yesterday", "hvac": "heating", "indoor_sensors": {MAIN: 70.0}, "room_temps": {"r1": 60.0}}
    missing = {"hvac": "heating", "indoor_sensors": {MAIN: 70.0}, "room_temps": {"r1": 60.0}}
    wrong_type = {"ts": 12345, "hvac": "heating", "indoor_sensors": {MAIN: 70.0}, "room_temps": {"r1": 60.0}}
    closing = _row(0, "idle", 70.0, {"r1": 68.0})
    block = _run([old, bad, missing, wrong_type, inside, future, closing], rooms=ROOMS[:1])["rooms"][0]["heating"]
    assert block == {"hours": 1.0, "offset": -2.0, "advice": rb.ADVICE_LEARNING}


def test_rows_in_any_order_and_naive_timestamps():
    first = _row(120, "heating", 70.0, {"r1": 68.0})
    second = _row(60, "heating", 70.0, {"r1": 68.0})
    closing = _row(0, "idle", 70.0, {"r1": 68.0})
    naive = dict(first)
    naive["ts"] = (NOW - timedelta(minutes=120)).replace(tzinfo=None).isoformat()  # read as UTC, like chart_log
    for rows in ([closing, second, first], [closing, second, naive]):
        assert _run(rows, rooms=ROOMS[:1])["rooms"][0]["heating"]["hours"] == 2.0


def test_no_rooms_or_no_rows():
    assert _run([], rooms=[])["rooms"] == []
    out = _run([])
    assert [r["heating"] for r in out["rooms"]] == [None, None]
    assert [r["trend"] for r in out["rooms"]] == [[], []]


# ----------------------------------------------------------------------------------------------- celsius, live
def test_celsius_zone_shows_scale_only_offsets_and_its_own_limit():
    # 70 F main, Office 68.5 F: -1.5 F = -0.83 C: the Celsius limit (0.8) is passed, so "open".
    rows = _steady("heating", 7, 70.0, {"r1": -1.5, "r2": -1.4})
    office, den = _run(rows, unit="celsius")["rooms"]
    assert office["heating"]["offset"] == -0.8
    assert office["heating"]["advice"] == rb.ADVICE_OPEN_MORE
    # -1.4 F is -0.78 C, shown as -0.8: the advice follows the shown number, so it must not read "balanced"
    assert den["heating"]["offset"] == -0.8
    assert den["heating"]["advice"] == rb.ADVICE_OPEN_MORE
    assert _run(rows, unit="celsius")["limit"] == 0.8
    # temperatures are converted with the offset, differences without
    assert _run(rows, unit="celsius", live={"r1": rb.LiveRoom("satisfied", 68.0)})["rooms"][0]["temperature"] == 20.0


def test_live_fields_and_unavailable_when_missing():
    live = {"r1": rb.LiveRoom("heat_needed", 66.04), "r2": rb.LiveRoom("unavailable", None)}
    office, den = _run([], live=live)["rooms"]
    assert (office["state"], office["temperature"]) == ("heat_needed", 66.0)
    assert (den["state"], den["temperature"]) == ("unavailable", None)
    missing = _run([], live={})["rooms"][0]
    assert (missing["state"], missing["temperature"]) == ("unavailable", None)
    assert [r["name"] for r in _run([])["rooms"]] == ["Office", "Den"]
    assert _run([], rooms=[{"id": "x", "name": "", "sensor": "s"}])["rooms"][0]["name"] == "x"  # an unnamed room


# --------------------------------------------------------------------------------------------------- sparkline
def test_trend_is_a_downsampled_series_over_the_whole_window():
    out = _run([])
    assert out["trend_step_minutes"] == ROOM_BALANCE_TREND_STEP_MINUTES == 180
    start = datetime.fromisoformat(out["trend_start"])
    assert start == NOW - timedelta(days=7)
    rows = [
        _row(10, "idle", 70.0, {"r1": 70.0}),  # the newest bucket
        _row(20, "idle", 70.0, {"r1": 72.0}),  # same bucket: the mean is 71
        _row(ROOM_BALANCE_WINDOW_DAYS * 1440 - 1, "idle", 70.0, {"r1": 60.0}),  # the first bucket
    ]
    office, den = _run(rows)["rooms"]
    assert len(office["trend"]) == 56  # 7 days of 3 h
    assert office["trend"][0] == 60.0
    assert office["trend"][-1] == 71.0
    assert office["trend"][1:-1] == [None] * 54
    assert den["trend"] == []  # a room with no reading draws nothing


def test_trend_in_celsius_and_a_row_at_the_window_edge():
    rows = [_row(ROOM_BALANCE_WINDOW_DAYS * 1440, "idle", 70.0, {"r1": 68.0}), _row(0, "idle", 70.0, {"r1": 50.0})]
    office = _run(rows, unit="celsius", rooms=ROOMS[:1])["rooms"][0]
    assert office["trend"][0] == 20.0
    assert office["trend"][-1] == 10.0  # the row at exactly now falls in the last bucket


# ------------------------------------------------------------------------------------------ small readers
def test_main_entity_is_the_configured_sensor_or_the_thermostat():
    assert (
        rooms_mod.main_indoor_entity(
            {"indoor_temp_source": "sensor", "indoor_temp_entity": "sensor.hall", "climate_entity": MAIN}
        )
        == "sensor.hall"
    )
    assert (
        rooms_mod.main_indoor_entity(
            {"indoor_temp_source": "input_number", "indoor_temp_entity": "input_number.t", "climate_entity": MAIN}
        )
        == "input_number.t"
    )
    assert (
        rooms_mod.main_indoor_entity(
            {"indoor_temp_source": "climate_fallback", "indoor_temp_entity": "sensor.hall", "climate_entity": MAIN}
        )
        == MAIN
    )
    assert rooms_mod.main_indoor_entity({"climate_entity": MAIN}) == MAIN
    assert rooms_mod.main_indoor_entity({"indoor_temp_source": "sensor"}) == ""
    assert rooms_mod.main_indoor_entity({}) == ""


def test_window_rows_prefers_the_bisected_window_and_falls_back_to_every_row():
    seen = []

    def window(lo, hi):
        seen.append((lo, hi))
        return [{"ts": "a"}]

    assert rb.window_rows(window, lambda: [{"ts": "all"}], NOW) == [{"ts": "a"}]
    assert seen == [(NOW.timestamp() - 7 * 86400, NOW.timestamp())]
    assert rb.window_rows(lambda lo, hi: None, lambda: [{"ts": "all"}], NOW) == [{"ts": "all"}]
