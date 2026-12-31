"""Issue #1903 follow-up: the Rooms card's 24-hour push line shows the rooms' own steering only.

Occupant story: the downstairs rooms steer the heating by day, and at night the bedroom sensor raises the heat for the
bedroom. Before, the card's "Push" line was the thermostat setting less the comfort target, so the bedroom's night
raise (and a remote main sensor, and the lower setting on humid days) looked like the rooms steering. Now each chart
log row of a zone with steering rooms records ``steer_f``: the rooms' own offset then (0 while they hold none). The
push line reads it; a row written before it was recorded is unknown, a gap in the line, never 0.

Covers: the engine's one read (``room_steering_offset_in_force_f``), the coordinator's tolerant read and every chart
row writer passing it, the chart log writing it only when given (and keeping it on save/load), ``get_chart_data()``
stripping it from ``state_log``, and ``push_history`` reading it (old rows unknown).
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from custom_components.climate_advisor import chart_log as chart_log_mod
from custom_components.climate_advisor import room_steering_live as live
from custom_components.climate_advisor.chart_live import ChartLive
from custom_components.climate_advisor.setpoint_steering import SetpointSteering
from tests.test_forecast_chart_integration import (
    _NOW,
    _daily_6day_forecast,
    _get_coordinator_module,
    _make_full_chart_coord,
    _patched_dt_util,
)

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 1, 15, 14, 0, tzinfo=UTC)
ROOM = {"id": "a" * 32, "name": "Living", "sensor": "sensor.a", "drives": "heat"}


# ------------------------------------------------------------------------------------------- the engine's one read
def _engine(*, rooms: list[dict[str, Any]], state: Any = None, dry_run: bool = False) -> Any:
    return SimpleNamespace(
        _steering_room_list=lambda: rooms,
        host=SimpleNamespace(dry_run=dry_run),
        remote_offset_state=lambda: state,
    )


def _state(context: str | None, offset: float | None) -> SimpleNamespace:
    return SimpleNamespace(context=context, offset_f=offset)


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        (_state("rooms", 4.0), 4.0),  # the rooms hold +4 F (heating)
        (_state("rooms", -2.004), -2.0),  # cooling: negative, rounded to 2 dp
        (_state("rooms", None), 0.0),  # the rooms' context, nothing held
        (_state("sleep", 3.0), 0.0),  # the bedroom sensor's night raise is not the rooms'
        (_state("main", 2.0), 0.0),  # a remote main sensor's offset is not the rooms'
        (_state(None, None), 0.0),  # the thermostat's own sensor
        (None, 0.0),  # no loop to describe
    ],
)
def test_only_the_rooms_offset_counts(state: Any, expected: float) -> None:
    value = SetpointSteering.steering.room_steering_offset_in_force_f(_engine(rooms=[ROOM], state=state))
    assert value == expected and isinstance(value, float)


def test_no_steering_room_is_none_and_observe_only_is_zero() -> None:
    assert (
        SetpointSteering.steering.room_steering_offset_in_force_f(_engine(rooms=[], state=_state("rooms", 4.0))) is None
    )
    observe = _engine(rooms=[ROOM], state=_state("rooms", 4.0), dry_run=True)
    assert SetpointSteering.steering.room_steering_offset_in_force_f(observe) == 0.0, "observe only commands nothing"


# ----------------------------------------------------------------------------------------- the coordinator's read
@pytest.mark.parametrize(
    ("engine", "expected"),
    [
        (SimpleNamespace(steering=SimpleNamespace(room_steering_offset_in_force_f=lambda: 4.0)), 4.0),
        (SimpleNamespace(steering=SimpleNamespace(room_steering_offset_in_force_f=lambda: 0)), 0.0),
        (
            SimpleNamespace(steering=SimpleNamespace(room_steering_offset_in_force_f=lambda: None)),
            None,
        ),  # no steering room: no key
        (SimpleNamespace(steering=SimpleNamespace(room_steering_offset_in_force_f=lambda: float("nan"))), None),
        (SimpleNamespace(steering=SimpleNamespace(room_steering_offset_in_force_f=lambda: True)), None),
        (SimpleNamespace(), None),  # an engine without the read (a stub)
        (None, None),
    ],
)
def test_the_coordinator_reads_the_engine_tolerantly(engine: Any, expected: float | None) -> None:
    assert ChartLive(SimpleNamespace(automation_engine=engine)).steer_f() == expected


def test_a_failed_read_never_breaks_a_chart_row() -> None:
    def _boom() -> float:
        raise RuntimeError("engine gone")

    stub = SimpleNamespace(
        automation_engine=SimpleNamespace(steering=SimpleNamespace(room_steering_offset_in_force_f=_boom))
    )
    assert ChartLive(stub).steer_f() is None


def test_every_chart_row_writer_passes_the_rooms_offset() -> None:
    """Each ``self.history.append(...)`` in the chart part records ``steer_f`` (else a row type would read as
    unknown and leave a gap in the line)."""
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
    assert len(calls) >= 5, "the chart row writers were not found"
    for call in calls:
        assert any(kw.arg == "steer_f" for kw in call.keywords), f"line {call.lineno} does not record steer_f"


# ---------------------------------------------------------------------------------------------------- the log
def test_the_log_writes_the_field_only_when_given_and_keeps_it(tmp_path: Path) -> None:
    with patch.object(chart_log_mod.dt_util, "now", return_value=NOW):
        log = chart_log_mod.ChartStateLog(tmp_path)
        log.append(hvac="heating", fan=False, indoor=70.0, outdoor=30.0, setpoint=72.0, steer_f=4.0)
        log.append(hvac="heating", fan=False, indoor=70.0, outdoor=30.0, setpoint=68.0, steer_f=0.0)
        log.append(hvac="heating", fan=False, indoor=70.0, outdoor=30.0, setpoint=68.0)  # no steering room
        log.save()
        again = chart_log_mod.ChartStateLog(tmp_path)
        again.load()
    rows = again.raw_entries()
    assert [r.get("steer_f", "absent") for r in rows] == [4.0, 0.0, "absent"], "0 is written, None is no key"


@pytest.mark.parametrize("temp_unit", ["celsius", "fahrenheit"])
def test_the_chart_payload_never_carries_it(temp_unit: str) -> None:
    rows = [
        {
            "ts": (_NOW - timedelta(hours=h)).isoformat(),
            "hvac": "heating",
            "fan": False,
            "indoor": 70.0,
            "outdoor": 30.0,
            "setpoint": 72.0,
            "steer_f": 4.0,
        }
        for h in (3, 2, 1)
    ]
    coord = _make_full_chart_coord(daily_forecast_full=_daily_6day_forecast(), temp_unit=temp_unit)
    coord.chart.log.get_entries.return_value = rows
    now_p, as_local_p = _patched_dt_util(_get_coordinator_module(), now=_NOW)
    with now_p, as_local_p:
        result = coord.chart.get_chart_data("24h")
    assert result["state_log"] and all("steer_f" not in e for e in result["state_log"])


# --------------------------------------------------------------------------------------------------- the line
def _row(minutes_ago: float, setpoint: float, **extra: Any) -> dict[str, Any]:
    return {"ts": (NOW - timedelta(minutes=minutes_ago)).isoformat(), "setpoint": setpoint, **extra}


def test_the_line_shows_only_the_rooms_push_and_old_rows_are_unknown() -> None:
    rows = [
        _row(20 * 60, 71.0, comfort_target=68.0),  # before the field: unknown, not +3 and not 0
        _row(10 * 60, 68.0),  # before the field, no offset held: still unknown
        _row(8 * 60, 71.0, comfort_target=68.0, steer_f=0.0),  # the bedroom sensor's night raise: not the rooms'
        _row(4 * 60, 66.0, comfort_target=68.0, steer_f=0.0),  # the humid-day lowering: not the rooms'
        _row(60, 72.0, comfort_target=68.0, steer_f=4.0),  # the rooms hold +4
        _row(30, 70.0, steer_f=0.0),
    ]
    points = live.push_history(rows, NOW, "fahrenheit")
    assert [p["push"] for p in points] == [None, None, 0.0, 0.0, 4.0, 0.0]
    assert [p["setpoint"] for p in points] == [71.0, 68.0, 71.0, 66.0, 72.0, 70.0], "the setting line keeps every row"


def test_the_rooms_push_in_celsius_is_a_difference() -> None:
    points = live.push_history([_row(30, 71.6, steer_f=3.6), _row(20, 71.6, steer_f="4")], NOW, "celsius")
    assert [p["push"] for p in points] == [2.0, None], "a non-number is unknown"


def test_the_docs_describe_the_field() -> None:
    rest = (ROOT / "docs" / "rest-api.md").read_text(encoding="utf-8")
    spec = (ROOT / "docs" / "rooms-spec.md").read_text(encoding="utf-8")
    assert "`steer_f`" in rest and "`steer_f`" in spec
