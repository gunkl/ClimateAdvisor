"""Issue #1930: the Rooms section's shared timeline, between-runs advice, who steered, and the ``get_rooms`` service.

Occupant story: the Rooms card shows each room's last 24 hours as a strip (below / in / above its own target), when
heating ran, and under each strip when that room steered and how hard. The register advice now comes from how far a
room sits from its own target between heating runs over the week (most of the day heating is off), and the heating-time
gap only adds a warning when the change would overheat or overcool the room while heating runs. "Outside its target"
minutes count only time the reading was really outside. A dashboard card (and automations) read the same section
through ``climate_advisor.get_rooms``.

Covers: the engine's one read of who steers (``steering_who_now`` / ``steer_by_now``), the coordinator's tolerant read
and every chart row writer recording ``steer_by``, the chart log keeping it and ``get_chart_data`` stripping it, the
strip / heating runs / between-runs / steered maths (gaps, Away and Vacation rows, no band, the fireplace room, learning
thresholds), the advice rule and its caution, ``steering_now``, the corrected comfort minutes, and the service.
"""

from __future__ import annotations

import ast
import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.climate_advisor import chart_log as chart_log_mod
from custom_components.climate_advisor import room_balance as rb
from custom_components.climate_advisor import room_steering_live, room_tracker
from custom_components.climate_advisor.api import ClimateAdvisorRoomsView, async_rooms_payload
from custom_components.climate_advisor.chart_live import ChartLive
from custom_components.climate_advisor.const import (
    DOMAIN,
    ROOM_BALANCE_BETWEEN_MIN_HOURS_24H,
    ROOM_BALANCE_MAX_GAP_MINUTES,
    ROOM_BALANCE_MIN_HOURS,
)
from custom_components.climate_advisor.remote_offset import RemoteLoopState
from custom_components.climate_advisor.room_demand import STATE_HEAT_NEEDED
from custom_components.climate_advisor.room_tracker import RoomDemandTracker
from custom_components.climate_advisor.setpoint_steering import SetpointSteering
from tests.test_forecast_chart_integration import (
    _NOW,
    _daily_6day_forecast,
    _get_coordinator_module,
    _make_full_chart_coord,
    _patched_dt_util,
)

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
MAIN = "climate.living"
LIV, BED = "a" * 32, "b" * 32
ROOMS = [
    {"id": LIV, "name": "Livingroom", "sensor": "sensor.liv"},
    {"id": BED, "name": "Bedroom", "sensor": "sensor.bed", "target_offset": -2.0},
]
HOUR = 3600.0
BEDROOM_SENSOR = "bedroom_sensor"


# ------------------------------------------------------------------------------------------------ row builders
def _row(minutes_ago: float, hvac: str, temps: dict[str, float | None], **extra: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "ts": (NOW - timedelta(minutes=minutes_ago)).isoformat(),
        "hvac": hvac,
        "indoor_sensors": {MAIN: 70.0},
        "room_temps": temps,
        "lower": 68.0,
        "upper": 74.0,
        "occupancy": "home",
    }
    row.update(extra)
    return row


def _every(start_ago: float, stop_ago: float, step: float, hvac: str, temps: dict, **extra: Any) -> list[dict]:
    """A row every ``step`` minutes from ``start_ago`` down to (not including) ``stop_ago`` minutes ago."""
    rows, m = [], start_ago
    while m > stop_ago:
        rows.append(_row(m, hvac, temps, **extra))
        m -= step
    return rows


def _build(rows: list[dict], *, rooms=ROOMS, unit: str = "fahrenheit", fire_room_id: str | None = None) -> dict:
    return rb.build_room_balance(
        rows=rows,
        rooms=rooms,
        main_entity=MAIN,
        live={},
        unit=unit,
        now=NOW,
        zone_hvac_action="idle",
        fire_room_id=fire_room_id,
    )


def _iso(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat()


# ================================================================================ who steered: the engine's one read
def _engine(
    *,
    state: Any = None,
    thermostat: str = "heat",
    dry_run: bool = False,
    mode: str | None = "heat",
    used: tuple[str, ...] = (LIV,),
    config: dict | None = None,
) -> Any:
    stub = SimpleNamespace(
        host=SimpleNamespace(
            dry_run=dry_run,
            hass=SimpleNamespace(states=SimpleNamespace(get=lambda _e: SimpleNamespace(state=thermostat))),
            target_mode=mode,
            config=config if config is not None else {"rooms": ROOMS, "sleep_indoor_temp_entity": "sensor.bed"},
        ),
        remote_offset_state=lambda: state,
        steering_thermostat=lambda: "climate.z",
        room_group_reading=lambda _mode: SimpleNamespace(used_ids=used),
    )
    stub.steering.steering_who_now = lambda: SetpointSteering.steering.steering_who_now(stub)
    return stub


def _loop(context: str | None, offset: float | None, state: RemoteLoopState = RemoteLoopState.ACTIVE) -> Any:
    return SimpleNamespace(context=context, offset_f=offset, state=state)


@pytest.mark.parametrize(
    ("loop", "kwargs", "expected"),
    [
        (_loop("rooms", 2.004), {}, ("rooms", (LIV,), 2.0)),
        (_loop("rooms", None, RemoteLoopState.HOLDING), {}, ("rooms", (LIV,), 0.0)),  # steering, nothing held
        (_loop("rooms", -1.5), {"mode": "cool", "thermostat": "cool"}, ("rooms", (LIV,), -1.5)),
        (_loop("sleep", 1.0, RemoteLoopState.WAITING), {}, ("bedroom", (BED,), 1.0)),  # the bedroom sensor's room
        (
            _loop("sleep", 1.0),
            {"config": {"sleep_indoor_temp_entity": "sensor.x"}},
            ("bedroom", (BEDROOM_SENSOR,), 1.0),
        ),
        (_loop("main", 2.0), {}, ("remote", (), 2.0)),  # a remote main sensor steers all day
        (_loop("rooms", 2.0, RemoteLoopState.GATED), {}, None),  # a stand-down: nobody
        (_loop("rooms", 2.0, RemoteLoopState.CLEARING), {}, None),
        (_loop("rooms", 2.0), {"thermostat": "off"}, None),  # the thermostat is not heating or cooling
        (_loop("rooms", 2.0), {"dry_run": True}, None),  # observe only commands nothing
        (_loop("rooms", 2.0), {"used": ()}, None),  # no room counts
        (_loop("rooms", 2.0), {"mode": None}, None),
        (_loop(None, None), {}, None),  # the thermostat's own sensor
        (None, {}, None),
    ],
)
def test_who_steers_now(loop: Any, kwargs: dict, expected: Any) -> None:
    assert SetpointSteering.steering.steering_who_now(_engine(state=loop, **kwargs)) == expected


def test_steer_by_records_the_rooms_and_the_bedroom_but_never_a_remote_main_sensor() -> None:
    assert SetpointSteering.steering.steer_by_now(_engine(state=_loop("rooms", 2.0))) == {"ids": [LIV], "push_f": 2.0}
    assert SetpointSteering.steering.steer_by_now(_engine(state=_loop("sleep", 1.0))) == {"ids": [BED], "push_f": 1.0}
    assert SetpointSteering.steering.steer_by_now(_engine(state=_loop("main", 2.0))) is None
    assert SetpointSteering.steering.steer_by_now(_engine(state=None)) is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ({"ids": [LIV, BED], "push_f": 2.004}, {"ids": [LIV, BED], "push_f": 2.0}),
        ({"ids": ("x",), "push_f": 0}, {"ids": ["x"], "push_f": 0.0}),
        (None, None),
        ({"ids": [], "push_f": 1.0}, None),  # nobody
        ({"ids": [LIV], "push_f": float("nan")}, None),
        ({"ids": [LIV], "push_f": True}, None),
        ({"ids": [3], "push_f": 1.0}, None),
        ({"ids": "abc", "push_f": 1.0}, None),
        ("rooms", None),
    ],
)
def test_the_coordinator_reads_the_engine_tolerantly(value: Any, expected: Any) -> None:
    stub = SimpleNamespace(automation_engine=SimpleNamespace(steering=SimpleNamespace(steer_by_now=lambda: value)))
    assert ChartLive(stub).steer_by() == expected


def test_a_failed_or_missing_read_never_breaks_a_chart_row() -> None:
    def _boom() -> None:
        raise RuntimeError("engine gone")

    assert ChartLive(SimpleNamespace(automation_engine=None)).steer_by() is None
    assert ChartLive(SimpleNamespace(automation_engine=SimpleNamespace())).steer_by() is None
    stub = SimpleNamespace(automation_engine=SimpleNamespace(steering=SimpleNamespace(steer_by_now=_boom)))
    assert ChartLive(stub).steer_by() is None


def test_every_chart_row_writer_records_who_steered() -> None:
    tree = ast.parse((ROOT / "custom_components" / "climate_advisor" / "chart_live.py").read_text(encoding="utf-8"))
    calls = [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "append"
        and isinstance(node.func.value, ast.Attribute)
        and node.func.value.attr == "history"
    ]
    assert len(calls) >= 5
    for call in calls:
        assert any(kw.arg == "steer_by" for kw in call.keywords), f"line {call.lineno} does not record steer_by"


def test_the_log_writes_it_only_when_someone_steered_and_keeps_it(tmp_path: Path) -> None:
    with patch.object(chart_log_mod.dt_util, "now", return_value=NOW):
        log = chart_log_mod.ChartStateLog(tmp_path)
        log.append(hvac="heating", fan=False, indoor=70.0, outdoor=30.0, steer_by={"ids": [LIV], "push_f": 2.0})
        log.append(hvac="idle", fan=False, indoor=70.0, outdoor=30.0)
        log.save()
        again = chart_log_mod.ChartStateLog(tmp_path)
        again.load()
    assert [r.get("steer_by", "absent") for r in again.raw_entries()] == [{"ids": [LIV], "push_f": 2.0}, "absent"]


@pytest.mark.parametrize("temp_unit", ["celsius", "fahrenheit"])
def test_the_chart_payload_never_carries_it(temp_unit: str) -> None:
    rows = [
        {
            "ts": (_NOW - timedelta(hours=h)).isoformat(),
            "hvac": "heating",
            "fan": False,
            "indoor": 70.0,
            "outdoor": 30.0,
            "steer_by": {"ids": [LIV], "push_f": 2.0},
        }
        for h in (3, 2, 1)
    ]
    coord = _make_full_chart_coord(daily_forecast_full=_daily_6day_forecast(), temp_unit=temp_unit)
    coord.chart.log.get_entries.return_value = rows
    now_p, as_local_p = _patched_dt_util(_get_coordinator_module(), now=_NOW)
    with now_p, as_local_p:
        result = coord.chart.get_chart_data("24h")
    assert result["state_log"] and all("steer_by" not in e for e in result["state_log"])


# ====================================================================================== the 24-hour timeline
def test_the_strip_merges_rows_and_marks_the_time_before_the_first_row_unknown() -> None:
    rows = [
        _row(600, "idle", {LIV: 70.0}),  # in its target 68-74
        _row(570, "idle", {LIV: 70.5}),  # still in: merged with the previous row
        _row(540, "idle", {LIV: 67.0}),  # below
        _row(510, "idle", {LIV: 75.0}),  # above
        _row(480, "idle", {LIV: 70.0}),  # in, until now (a stretch over the gap limit: unknown)
        *_every(450, 0, 30, "idle", {LIV: 70.0}),
    ]
    strip = _build(rows, rooms=ROOMS[:1])["rooms"][0]["strip"]
    assert strip[0] == {"from": _iso(24 * 60), "to": _iso(600), "where": "unknown"}
    assert [s["where"] for s in strip] == ["unknown", "in", "below", "above", "in"]
    assert strip[1] == {"from": _iso(600), "to": _iso(540), "where": "in"}
    assert strip[-1]["to"] == NOW.isoformat()


def test_the_strip_starts_at_the_window_with_the_row_before_it() -> None:
    rows = [_row(24 * 60 + 20, "idle", {LIV: 67.0}), *_every(24 * 60 - 10, 0, 30, "idle", {LIV: 70.0})]
    strip = _build(rows, rooms=ROOMS[:1])["rooms"][0]["strip"]
    assert strip[0] == {"from": _iso(24 * 60), "to": _iso(24 * 60 - 10), "where": "below"}


def test_away_vacation_no_band_no_reading_and_gaps_are_unknown() -> None:
    rows = [
        _row(300, "idle", {LIV: 67.0}, occupancy="away"),
        _row(270, "idle", {LIV: 67.0}, occupancy="vacation"),
        _row(240, "idle", {LIV: 67.0}, lower=None),  # an older row without the band
        _row(210, "idle", {LIV: None}),  # the room read nothing
        _row(180, "idle", {}),  # a room added later
        _row(150, "idle", {LIV: 67.0}),  # then a gap longer than the limit
        _row(30, "idle", {LIV: 67.0}),
    ]
    room = _build(rows, rooms=ROOMS[:1])["rooms"][0]
    whats = [(s["from"], s["where"]) for s in room["strip"]]
    assert whats == [(_iso(24 * 60), "unknown"), (_iso(30), "below")]
    # only the last row counted: it is 1 F below its target from 30 minutes ago until now
    assert room["between_runs"]["h24"]["hours"] == 0.5
    assert room["between_runs"]["h24"]["gap"] == -1.0
    assert room["avg_24h"] == 67.0


def test_the_room_s_own_target_moves_the_band_and_the_average_is_time_weighted() -> None:
    # Bedroom offset -2: its own target is 66-72 F, so 67 F is inside it.
    rows = [_row(120, "idle", {BED: 67.0}), _row(60, "idle", {BED: 70.0}), _row(30, "idle", {BED: 73.0})]
    bed = _build(rows)["rooms"][1]
    assert [s["where"] for s in bed["strip"]] == ["unknown", "in", "above"]
    assert bed["avg_24h"] == round((67.0 * 60 + 70.0 * 30 + 73.0 * 30) / 120, 1)
    assert _build(rows, unit="celsius")["rooms"][1]["avg_24h"] == round((69.25 - 32) * 5 / 9, 1)


def test_heating_runs_are_merged_and_clipped_to_the_day() -> None:
    rows = [
        _row(24 * 60 + 10, "heating", {LIV: 70.0}),  # started before the window
        _row(24 * 60 - 20, "idle", {LIV: 70.0}),
        _row(300, "heating", {LIV: 70.0}),
        _row(280, "heating", {LIV: 70.0}),  # the same run
        _row(260, "idle", {LIV: 70.0}),
        _row(100, "cooling", {LIV: 70.0}),
        _row(100 - ROOM_BALANCE_MAX_GAP_MINUTES - 5, "idle", {LIV: 70.0}),  # a gap ends the cooling: not a run
    ]
    out = _build(rows, rooms=ROOMS[:1])
    assert out["day"] == {"start": _iso(24 * 60), "end": NOW.isoformat()}
    assert out["heating_runs"] == [
        {"from": _iso(24 * 60), "to": _iso(24 * 60 - 20), "season": "heating"},
        {"from": _iso(300), "to": _iso(260), "season": "heating"},
    ]


# ========================================================================================== between runs
def test_between_runs_counts_only_idle_rows_and_measures_from_the_nearest_edge() -> None:
    rows = [
        *_every(8 * 60, 7 * 60, 30, "heating", {LIV: 60.0}),  # while heating: never counted between runs
        *_every(7 * 60, 6 * 60, 30, "", {LIV: 60.0}),  # the thermostat unavailable: not idle
        *_every(6 * 60, 3 * 60, 30, "idle", {LIV: 67.0}),  # 3 h, 1 F below 68
        *_every(3 * 60, 0, 30, "fan", {LIV: 75.0}),  # 3 h, 1 F above 74
    ]
    block = _build(rows, rooms=ROOMS[:1])["rooms"][0]["between_runs"]
    assert block["h24"] == {"gap": 0.0, "hours": 6.0, "learning": False}
    assert block["d7"] == {"gap": 0.0, "hours": 6.0, "learning": False}
    inside = _build(_every(6 * 60, 0, 30, "off", {LIV: 70.0}), rooms=ROOMS[:1])["rooms"][0]
    assert inside["between_runs"]["d7"]["gap"] == 0.0, "inside its target is 0, whatever the distance to the middle"


def test_learning_thresholds_for_24_hours_and_7_days() -> None:
    assert ROOM_BALANCE_BETWEEN_MIN_HOURS_24H == 6.0 and ROOM_BALANCE_MIN_HOURS == 6.0
    just = _every(6 * 60, 0, 30, "idle", {LIV: 67.0})
    block = _build(just, rooms=ROOMS[:1])["rooms"][0]["between_runs"]
    assert block["h24"]["learning"] is False and block["d7"]["learning"] is False
    short = _every(5 * 60 + 30, 0, 30, "idle", {LIV: 67.0})
    block = _build(short, rooms=ROOMS[:1])["rooms"][0]["between_runs"]
    assert block["h24"] == {"gap": -1.0, "hours": 5.5, "learning": True}, "the number is shown, marked learning"
    old = _every(3 * 1440, 3 * 1440 - 8 * 60, 30, "idle", {LIV: 67.0})  # three days ago; the last row's stretch to
    block = _build(old, rooms=ROOMS[:1])["rooms"][0]["between_runs"]  # now is a gap, so 7.5 h count
    assert block["h24"] == {"gap": None, "hours": 0.0, "learning": True}
    assert block["d7"]["learning"] is False and block["d7"]["hours"] == 7.5
    assert _build([], rooms=ROOMS[:1])["between_min_hours"] == {"h24": 6.0, "d7": 6.0}


def test_the_fireplace_room_is_left_out_while_the_fire_burned() -> None:
    rows = _every(8 * 60, 0, 30, "idle", {LIV: 76.0}, learn_excl=["fireplace"])
    room = _build(rows, rooms=ROOMS[:1], fire_room_id=LIV)["rooms"][0]
    assert room["between_runs"]["d7"]["hours"] == 0.0
    assert {s["where"] for s in room["strip"][1:]} == {"above"}, "the strip still shows where the room was"


# ===================================================================================== the advice and caution
def test_the_advice_comes_from_the_week_between_runs() -> None:
    # 2 h of heating with the Livingroom at the main sensor's level, then 8 h idle 1 F below its own target.
    rows = [
        *_every(10 * 60, 8 * 60, 15, "heating", {LIV: 70.0, BED: 70.0}),
        *_every(8 * 60, 0, 30, "idle", {LIV: 67.0, BED: 73.0}),
    ]
    liv, bed = _build(rows)["rooms"]
    assert liv["between_runs"]["d7"]["gap"] == -1.0
    assert liv["heating"]["advice"] == rb.ADVICE_OPEN_MORE
    assert bed["between_runs"]["d7"]["gap"] == 1.0  # above its own 66-72 F
    assert bed["heating"]["advice"] == rb.ADVICE_CLOSE_A_BIT
    assert liv["cooling"] is None, "no cooling observed: no cooling advice"


def test_learning_between_runs_is_learning_advice() -> None:
    rows = [
        *_every(10 * 60, 4 * 60, 15, "heating", {LIV: 70.0}),
        *_every(4 * 60, 0, 30, "idle", {LIV: 60.0}),
    ]
    assert _build(rows, rooms=ROOMS[:1])["rooms"][0]["heating"]["advice"] == rb.ADVICE_LEARNING


@pytest.mark.parametrize(
    ("season", "advice", "offset_f", "expected"),
    [
        (rb.SEASON_HEATING, rb.ADVICE_OPEN_MORE, 1.5, rb.CAUTION_OVERHEAT),  # already 1.5 F warmer while heating
        (rb.SEASON_HEATING, rb.ADVICE_OPEN_MORE, 1.44, None),  # shown as 1.4
        (rb.SEASON_HEATING, rb.ADVICE_OPEN_MORE, -3.0, None),
        (rb.SEASON_HEATING, rb.ADVICE_CLOSE_A_BIT, -1.5, rb.CAUTION_OVERCOOL),
        (rb.SEASON_HEATING, rb.ADVICE_CLOSE_A_BIT, 3.0, None),
        (rb.SEASON_COOLING, rb.ADVICE_OPEN_MORE, -1.5, rb.CAUTION_OVERCOOL),  # more cool air into a cold room
        (rb.SEASON_COOLING, rb.ADVICE_CLOSE_A_BIT, 1.5, rb.CAUTION_OVERHEAT),
        (rb.SEASON_COOLING, rb.ADVICE_OPEN_MORE, 1.5, None),
        (rb.SEASON_HEATING, rb.ADVICE_BALANCED, 3.0, None),
        (rb.SEASON_HEATING, rb.ADVICE_LEARNING, 3.0, None),
    ],
)
def test_caution_table(season: str, advice: str, offset_f: float, expected: str | None) -> None:
    assert rb.caution_for(season, advice, 10 * HOUR, offset_f, "fahrenheit") == expected


def test_caution_needs_the_season_s_hours_and_follows_the_shown_number_in_celsius() -> None:
    assert rb.caution_for(rb.SEASON_HEATING, rb.ADVICE_OPEN_MORE, 6 * HOUR - 1, 4.0, "fahrenheit") is None
    assert rb.caution_for(rb.SEASON_HEATING, rb.ADVICE_OPEN_MORE, 10 * HOUR, 0.8 * 9 / 5, "celsius") == "overheat"


def test_a_room_warm_while_heating_but_cold_between_runs_gets_open_more_with_a_caution() -> None:
    # The bedroom from the mock: 1.9 F warmer than the house while heating, below its own target between runs.
    rows = [
        *_every(16 * 60, 8 * 60, 15, "heating", {LIV: 71.9}),
        *_every(8 * 60, 0, 30, "idle", {LIV: 67.0}),
    ]
    out = _build(rows, rooms=ROOMS[:1])
    block = out["rooms"][0]["heating"]
    assert (block["offset"], block["advice"], block["caution"]) == (1.9, rb.ADVICE_OPEN_MORE, rb.CAUTION_OVERHEAT)
    assert out["suggestions"] == [
        {
            "room_id": LIV,
            "room": "Livingroom",
            "season": "heating",
            "advice": rb.ADVICE_OPEN_MORE,
            "offset": 1.9,
            "gap": -1.0,
            "caution": rb.CAUTION_OVERHEAT,
            "pattern": None,
        }
    ]
    assert out["between_limit"] == 0.5


# ============================================================================================ steered
def test_steered_hours_and_segments_come_from_steer_by() -> None:
    steer = {"ids": [LIV, BED], "push_f": 2.0}
    rows = [
        _row(3 * 1440, "heating", {LIV: 70.0}, steer_by=steer),  # 30 min three days ago (7 days only)
        _row(3 * 1440 - 30, "idle", {LIV: 70.0}),
        _row(300, "heating", {LIV: 70.0}, steer_by=steer),
        _row(270, "heating", {LIV: 70.0}, steer_by=steer),  # same push: one segment
        _row(240, "heating", {LIV: 70.0}, steer_by={"ids": [LIV], "push_f": 1.0}),
        _row(210, "idle", {LIV: 70.0}),  # nobody
        _row(180, "idle", {LIV: 70.0}, steer_by={"ids": [BED], "push_f": -1.0}),  # the bedroom only
        _row(150, "idle", {LIV: 70.0}, steer_by="broken"),
        _row(30, "idle", {LIV: 70.0}, steer_by=steer),  # after a gap (not counted): counts to now
    ]
    out = _build(rows)
    liv, bed = out["rooms"]
    last = 30
    assert liv["steered"]["segments"] == [
        {"from": _iso(300), "to": _iso(240), "push": 2.0},
        {"from": _iso(240), "to": _iso(210), "push": 1.0},
        {"from": _iso(last), "to": NOW.isoformat(), "push": 2.0},
    ]
    assert liv["steered"]["h24_hours"] == round((90 + last) / 60, 1)
    assert liv["steered"]["d7_hours"] == round((30 + 90 + last) / 60, 1)
    assert bed["steered"]["segments"][1] == {"from": _iso(180), "to": _iso(150), "push": -1.0}
    assert out["steer_known_since"] == _iso(3 * 1440)
    assert _build(rows, unit="celsius")["rooms"][0]["steered"]["segments"][0]["push"] == 1.1  # a difference


def test_rows_before_steer_by_leave_the_line_unknown() -> None:
    out = _build(_every(600, 0, 30, "heating", {LIV: 70.0}, steer_f=2.0))
    assert out["steer_known_since"] is None
    assert out["rooms"][0]["steered"] == {"h24_hours": 0.0, "d7_hours": 0.0, "segments": []}


# ============================================================================================ steering now
def _now_inputs(**kw: Any) -> rb.SteeringNowInputs:
    return rb.SteeringNowInputs(**kw)


def test_steering_now_rooms() -> None:
    out = rb.steering_now(
        _now_inputs(
            who=("rooms", (LIV,), 2.0),
            rooms_reading_f=68.1,
            rooms_target_f=68.0,
            rooms_comfort_target_f=68.0,
            rooms_reason="starting",
            wake_time="06:30:00",
        ),
        "fahrenheit",
    )
    assert out == {
        "who": "rooms",
        "room_ids": [LIV],
        "setting": 70.0,
        "target": 68.0,
        "push": 2.0,
        "reading": 68.1,
        "until": None,
        "reason": None,
    }


def test_steering_now_bedroom_at_night_says_until_when() -> None:
    out = rb.steering_now(
        _now_inputs(
            who=("bedroom", (BED,), 1.0),
            loop_context="sleep",
            loop_comfort_target_f=65.0,
            loop_commanded_f=66.0,
            loop_reading_f=64.6,
            rooms_reason="bedroom_sensor",
            wake_time="06:30:00",
        ),
        "celsius",
    )
    assert out["who"] == "bedroom" and out["room_ids"] == [BED] and out["until"] == "06:30:00"
    assert (out["setting"], out["target"], out["reading"], out["push"]) == (18.9, 18.3, 18.1, 0.6)
    assert out["reason"] == "bedroom_sensor"


def test_steering_now_remote_away_and_main() -> None:
    remote = rb.steering_now(
        _now_inputs(who=("remote", (), 2.0), loop_comfort_target_f=68.0, loop_reading_f=66.0), "fahrenheit"
    )
    assert remote["who"] == "remote" and remote["setting"] == 70.0 and remote["until"] is None
    away = rb.steering_now(_now_inputs(who=("rooms", (LIV,), 2.0), occupancy="away"), "fahrenheit")
    assert away["who"] == "away" and away["reason"] == "away" and away["room_ids"] == []
    assert rb.steering_now(_now_inputs(occupancy="vacation"), "fahrenheit")["who"] == "away"
    main = rb.steering_now(_now_inputs(rooms_reason="thermostat_mode"), "fahrenheit")
    assert main == {
        "who": "main",
        "room_ids": [],
        "setting": None,
        "target": None,
        "push": None,
        "reading": None,
        "until": None,
        "reason": "thermostat_mode",
    }


def test_the_endpoint_builds_steering_now_from_the_engine_on_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_rooms_api_1353 import _coord, _request

    monkeypatch.setattr(room_steering_live, "room_balance_inputs", lambda c: c.room_balance_inputs())
    monkeypatch.setattr("custom_components.climate_advisor.zone_registry.ir.async_create_issue", MagicMock())
    monkeypatch.setattr("custom_components.climate_advisor.api.zone_registry.list_zones", lambda _h: [])

    def _zone(who: Any) -> Any:
        coordinator = _coord()
        coordinator.config = {"rooms": ROOMS, "sleep_indoor_temp_entity": "sensor.bed"}
        coordinator._occupancy_mode = "home"
        coordinator.automation_engine.steering.steering_who_now.return_value = who
        coordinator.automation_engine.steering.remote_offset_state.return_value = None
        return coordinator

    coordinator = _zone(("bedroom", (BED,), 1.0))
    resp = asyncio.run(ClimateAdvisorRoomsView().get(_request({"zoneA": coordinator}, {"zone": "zoneA"})))
    assert resp.status == 200
    body = resp.json_data
    assert body["steering_now"]["who"] == "bedroom" and body["steering_now"]["room_ids"] == [BED]
    assert body["bedroom_room_id"] == BED
    assert {"day", "heating_runs", "steer_known_since", "between_limit"} <= set(body)
    assert {"strip", "avg_24h", "between_runs", "steered"} <= set(body["rooms"][0])
    resp = asyncio.run(ClimateAdvisorRoomsView().get(_request({"zoneA": _zone("garbage")}, {"zone": "zoneA"})))
    assert resp.json_data["steering_now"]["who"] == "main", "a malformed read is nobody, never an error"


def test_steering_now_shows_a_kind_it_does_not_know_as_the_main_sensor() -> None:
    out = rb.steering_now(_now_inputs(who=("someone_else", (LIV,), 2.0), rooms_reason="no_room_now"), "fahrenheit")
    assert out["who"] == "main" and out["room_ids"] == [] and out["push"] is None
    assert out["reason"] == "no_room_now"


@pytest.mark.parametrize(
    "value",
    [
        {"ids": "not-a-list", "push_f": 1.0},
        "steered",
        {"push_f": 1.0},
    ],
)
def test_a_malformed_steer_by_on_a_row_is_nobody(value: Any) -> None:
    rows = _every(600, 0, 30, "heating", {LIV: 70.0}, steer_by=value)
    out = _build(rows)
    assert out["steer_known_since"] is None
    assert out["rooms"][0]["steered"] == {"h24_hours": 0.0, "d7_hours": 0.0, "segments": []}


class _Engine:
    """An automation engine whose two reads answer, raise or are missing."""

    def __init__(self, who: Any = None, loop: Any = None, *, raises: bool = False) -> None:
        self._who, self._loop, self._raises = who, loop, raises
        self.steering = self

    def steering_who_now(self) -> Any:
        if self._raises:
            raise RuntimeError("engine not ready")
        return self._who

    def remote_offset_state(self) -> Any:
        if self._raises:
            raise RuntimeError("engine not ready")
        return self._loop


@pytest.mark.parametrize(
    ("who", "expected"),
    [
        (("rooms", (LIV,), 1.5), ("rooms", (LIV,), 1.5)),
        (("bedroom", (BED,), 1), ("bedroom", (BED,), 1.0)),
        (None, None),
        ("rooms", None),
        (("rooms", (LIV,)), None),
        ((7, (LIV,), 1.0), None),
        (("rooms", [LIV], 1.0), None),
        (("rooms", (LIV,), True), None),
        (("rooms", (LIV,), "1.5"), None),
        (("rooms", (LIV,), float("nan")), None),
        (("rooms", (LIV, 3), 1.0), None),
    ],
)
def test_the_endpoint_reads_who_steers_tolerantly(who: Any, expected: Any) -> None:
    from custom_components.climate_advisor import api

    assert api._steering_who(_Engine(who)) == expected


def test_a_failing_or_missing_engine_is_nobody_and_never_breaks_the_body() -> None:
    from custom_components.climate_advisor import api

    assert api._steering_who(_Engine(raises=True)) is None
    assert api._steering_who(None) is None
    zone = SimpleNamespace(automation_engine=_Engine(raises=True), _occupancy_mode=None)
    inputs = api._steering_now_inputs(zone, None, "06:30:00")
    assert inputs.who is None and inputs.loop_context is None and inputs.occupancy is None
    assert inputs.wake_time == "06:30:00"
    assert rb.steering_now(inputs, "fahrenheit")["who"] == "main"
    # a loop state that is not the engine's own type is not read
    zone = SimpleNamespace(automation_engine=_Engine(("remote", (), 2.0), loop="active"), _occupancy_mode=3)
    inputs = api._steering_now_inputs(zone, None, None)
    assert inputs.who == ("remote", (), 2.0) and inputs.loop_comfort_target_f is None and inputs.occupancy is None


# ======================================================================================= the corrected minutes
def test_minutes_outside_count_the_reading_not_the_demand_latch(monkeypatch: pytest.MonkeyPatch) -> None:
    """Before #1930 "heat needed" kept counting after the room was back inside (the 0.5 F hysteresis and the
    10-minute hold), and a dip of less than 0.5 F past the edge never counted."""
    from tests.test_room_targets_steps23_1587 import BAND, ROOM_ID, SENSOR, _room, _state, _tracker

    states = {SENSOR: _state(BAND["heat"] - 1.0)}
    tracker: RoomDemandTracker = _tracker(monkeypatch, states, room=_room())
    tracker.async_start()
    assert tracker.reading(ROOM_ID).state == STATE_HEAT_NEEDED
    tracker.clock.now += timedelta(minutes=10)
    states[SENSOR] = _state(BAND["heat"] + 0.2, seen=tracker.clock.now)  # back inside, still within the latch
    reading = tracker.refresh(ROOM_ID)
    assert reading.state == STATE_HEAT_NEEDED and reading.minutes_outside == 10
    tracker.clock.now += timedelta(minutes=20)
    states[SENSOR] = _state(BAND["heat"] + 0.2, seen=tracker.clock.now)
    assert tracker.refresh(ROOM_ID).minutes_outside == 10, "inside its target, whatever the demand state says"
    states[SENSOR] = _state(BAND["heat"] - 0.3, seen=tracker.clock.now)  # just below: past the edge, under 0.5 F
    tracker.refresh(ROOM_ID)
    tracker.clock.now += timedelta(minutes=15)
    assert tracker.refresh(ROOM_ID).minutes_outside == 25, "a small dip below its target counts"
    assert room_tracker.band_delta_f(69.7, 70.0, 75.0) < 0


# ============================================================================================ the service
def test_get_rooms_is_registered_response_only_with_the_zone_field() -> None:
    from custom_components.climate_advisor import async_setup
    from custom_components.climate_advisor.services import ZONE_SCOPED_SERVICES
    from tools.sim_harness.fake_hass import FakeHass
    from tools.sim_harness.ha_stubs import _SupportsResponse

    hass = FakeHass()
    assert asyncio.run(async_setup(hass, {})) is True
    assert "get_rooms" in ZONE_SCOPED_SERVICES
    assert hass.services.has_service(DOMAIN, "get_rooms")
    assert hass.services.supports_response(DOMAIN, "get_rooms") == _SupportsResponse.ONLY
    yaml_text = (ROOT / "custom_components" / "climate_advisor" / "services.yaml").read_text(encoding="utf-8")
    assert "\nget_rooms:\n  fields:\n    entry_id:\n      required: true" in yaml_text


def test_get_rooms_returns_exactly_the_rooms_body_and_rejects_an_unknown_zone(monkeypatch: pytest.MonkeyPatch) -> None:
    from homeassistant.exceptions import ServiceValidationError

    from tools.sim_harness._loop import run_coro
    from tools.sim_harness.build_coordinator import build_headless_multi_zone

    zones, fake_hass, _scheduler = build_headless_multi_zone(zone_count=1)
    coordinator = zones["zone_0"]["coordinator"]
    entry_id = zones["zone_0"]["entry"].entry_id
    frozen = datetime(2026, 12, 17, 12, 0, tzinfo=UTC)
    real = room_steering_live.room_balance_inputs
    monkeypatch.setattr(room_steering_live, "room_balance_inputs", lambda c: {**real(c), "now": frozen})
    body = run_coro(
        fake_hass.services.async_call(DOMAIN, "get_rooms", {"entry_id": entry_id}, blocking=True, return_response=True)
    )
    direct = run_coro(async_rooms_payload(fake_hass, coordinator))
    assert body == direct
    assert body["day"]["end"] == frozen.isoformat() and "steering_now" in body and body["rooms"] == []
    with pytest.raises(ServiceValidationError) as caught:
        run_coro(fake_hass.services.async_call(DOMAIN, "get_rooms", {"entry_id": "nope"}, return_response=True))
    assert caught.value.translation_key == "unknown_zone"


def test_a_failure_while_building_is_the_translated_service_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.climate_advisor import api
    from tools.sim_harness._loop import run_coro
    from tools.sim_harness.build_coordinator import build_headless_multi_zone

    zones, fake_hass, _scheduler = build_headless_multi_zone(zone_count=1)
    monkeypatch.setattr(api, "async_rooms_payload", AsyncMock(side_effect=OSError("disk")))
    with pytest.raises(HomeAssistantError) as caught:
        run_coro(
            fake_hass.services.async_call(
                DOMAIN, "get_rooms", {"entry_id": zones["zone_0"]["entry"].entry_id}, return_response=True
            )
        )
    assert caught.value.translation_key == "service_failed"
    assert caught.value.translation_placeholders["service"] == "get_rooms"
