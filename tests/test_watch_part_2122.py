"""Issue #2122: the parts that watch the home (promises, incidents, comfort stall, swing) stay out of the way.

Occupant story: a reading fails, a stored file is damaged or an event carries no time. The household must not lose its
heating or cooling over the bookkeeping: the step is skipped or logged, the real alert still goes out, and nothing here
ever commands the equipment.
"""

from __future__ import annotations

import ast
import asyncio
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
from custom_components.climate_advisor.watch_live import WatchLive, _promise_miss_rows
from custom_components.climate_advisor.whf_safety_decision import sensor_reading
from tests.helpers.part_files import PACKAGE
from tests.test_comfort_stall import T0, _rig
from tests.test_cross_day_restore_batch import _NOW, _TODAY, _YESTERDAY, _base, _coord
from tests.test_incident_detection import _make_coordinator_stub
from tests.test_learning_exclusion_1545 import _swing_env, _thermostat
from tests.test_promise_wiring import NOW, _make_coord, _now_patch

PKG = "custom_components.climate_advisor"
WATCH = f"{PKG}.watch_live"
SWING = f"{PKG}.swing_live"


def _broken(*_a, **_k):
    raise RuntimeError("no reading")


# ---------------------------------------------------------------------------------------------- nothing is commanded


@pytest.mark.parametrize("name", ["watch_live.py", "comfort_stall_live.py", "swing_live.py"])
def test_the_watching_parts_never_command_the_equipment(name):
    names = {n.attr for n in ast.walk(ast.parse((PACKAGE / name).read_text("utf-8"))) if isinstance(n, ast.Attribute)}
    assert not names & {"async_call", "services", "decide", "decide_sync", "apply_band", "apply_occupancy"}


# ---------------------------------------------------------------------------------------------- promises


def test_a_failing_promise_layer_never_reaches_the_caller(caplog):
    c = _make_coord()
    c.readings.indoor_temp = _broken
    with caplog.at_level(logging.DEBUG, logger=WATCH), _now_patch():
        c.watch.record_reading()
        c.watch.observe_command("climate", "set_temperature", {"temperature": 70}, "climate")
        c.watch._journal = None
        c.watch.record_event(NOW, "override_detected", {})
    for text in ("promise reading skipped", "command skipped: kind=climate", "event skipped: type=override_detected"):
        assert text in caplog.text


def test_an_overlap_that_cannot_be_judged_still_alerts():
    c = _make_coord(hvac_action="cooling", fan_on=True)
    c.automation_engine._recent_duplicate = MagicMock(return_value=False)
    c.watch._journal = None
    with _now_patch():
        assert [v.name for v in c.watch.check_invariants(hvac_action="cooling")] == ["ac_whf_mutex"]
    c._notify_in_background.assert_called_once()


def test_open_windows_reach_the_promise_reading():
    c = _make_coord()
    assert c.watch.host.contacts_open() is None  # no sensors: not known
    c._resolved_sensors = ["binary_sensor.window"]
    for is_open in (True, False):
        reading = sensor_reading(
            state="on" if is_open else "off", is_open=is_open, age_s=600.0, since_start_s=600.0, readable_for_s=600.0
        )
        c.whf_safety.sensor_readings = lambda reading=reading: ((reading,), [])
        assert c.watch.host.contacts_open() is is_open


def test_the_counters_survive_a_restart_and_a_damaged_file_loads_as_empty():
    today = NOW.date().isoformat()
    stats = {"comfort_kept": {"days": {today: 2}, "hits": 2, "last_ts": NOW.isoformat()}}
    c = object.__new__(ClimateAdvisorCoordinator)
    with patch(f"{WATCH}.dt_util.now", return_value=NOW):
        c.watch.load({"promise_stats": stats})
        assert c.watch.save() == {"promise_stats": stats} and c.watch.stats == stats
        for damaged in ("text", [1], {"comfort_kept": 3, "unknown": {}}, None):
            c.watch.load({"promise_stats": damaged})
            assert c.watch.save() == {"promise_stats": {}}  # the key is always written


@pytest.mark.parametrize("saved_date", [_YESTERDAY, _TODAY])
def test_a_restart_the_next_day_keeps_the_promise_counters(saved_date):
    stats = {"comfort_kept": {"days": {_YESTERDAY: 2}, "hits": 2, "last_ts": f"{_YESTERDAY}T10:00:00+00:00"}}
    coord = _coord(_base(saved_date, promise_stats=stats))
    coord.watch = WatchLive(coord)  # the shared stub's parts are mocks: this one is real
    type(coord).ZONE_PARTS = ("watch",)  # a mock has a class of its own, so no other test sees this
    with patch(f"{PKG}.coordinator.dt_util.now", return_value=_NOW):
        asyncio.run(coord.async_restore_state())
    assert coord.watch.stats == stats and coord.watch.save() == {"promise_stats": stats}


def test_a_stored_miss_with_an_unreadable_time_is_still_listed():
    entry = {"days": {"2026-07-15": 1}, "misses": [{"ts": "unreadable", "msg": None}, {"ts": 5}, "text"]}
    rows = _promise_miss_rows("comfort_kept", entry)
    listed = [(r["ts"], r["date"], r["count"]) for r in rows]
    assert listed == [
        ("unreadable", "unreadable", 1),
        (None, "2026-07-15", 1),
    ]


# ---------------------------------------------------------------------------------------------- incidents


def _scan(c):
    now = datetime.now(UTC)
    with patch(f"{WATCH}.dt_util") as dt, patch(f"{PKG}.coordinator.dt_util", dt):
        dt.now.return_value = now
        c.watch.detect_incidents()
    return [e for e in c._event_log if e.get("type") == "incident_detected"]


def test_events_with_unreadable_times_do_not_stop_the_scan():
    c = _make_coordinator_stub()
    c._event_log = [
        {"type": "classification_applied", "time": "zz-1"},
        {"type": "override_detected", "time": "zz-2"},  # its own time cannot be read
        {"type": "override_detected"},  # no time: too old to look at
    ]
    assert _scan(c) == []
    # the automation's time cannot be read, the override's can
    stamp = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
    c._event_log = [
        {"type": "classification_applied", "time": stamp[:-6] + "!"},
        {"type": "override_detected", "time": stamp},
    ]
    assert _scan(c) == []


def test_a_failing_stall_check_does_not_hide_a_cold_house(caplog):
    c = _make_coordinator_stub({"comfort_heat": 70})
    c.readings.indoor_temp.return_value = 60.0
    c.comfort_stall.check = _broken
    with caplog.at_level(logging.WARNING, logger=WATCH):
        assert [e["incident_class"] for e in _scan(c)] == ["comfort_undertemp"]
    assert "Comfort stall tracking failed" in caplog.text


def test_the_thermostat_is_left_out_of_an_incident_before_the_engine_exists():
    c = _make_coordinator_stub()
    c.automation_engine = None
    assert c.watch._thermostat_context() == {}


# ---------------------------------------------------------------------------------------------- comfort stall


def test_the_stall_check_waits_for_the_engine():
    r = _rig()
    try:
        r.coord.automation_engine = None
        r.coord.comfort_stall.check(60.0, 68.0, 75.0, T0)
        assert r.coord.comfort_stall.status is None and r.names() == []
    finally:
        r.close()


def test_a_house_with_two_thermostats_is_judged_by_the_one_that_answers():
    r = _rig()
    try:
        r.coord.__dict__["sources"] = SimpleNamespace(
            router=object(), states=lambda: [SimpleNamespace(state="unavailable"), SimpleNamespace(state="heat")]
        )
        r.ae.zone_hvac_action = lambda: "idle"
        r.ae._source_capabilities = lambda: SimpleNamespace(modes=("off", "heat"))
        r.thermostat = None  # the main one is out
        for minutes in range(0, 211, 30):
            r.tick(minutes, 60.0)
        assert r.names() == ["hvac_output_stall"]
        assert r.events[0][1]["thermostat_mode"] == "heat"
    finally:
        r.close()


# ---------------------------------------------------------------------------------------------- swing and overshoot


def test_a_failing_swing_step_is_logged_and_the_next_edge_works(caplog):
    env = _swing_env()
    reading = env.coord.readings.primary_indoor_entity
    env.coord.readings.primary_indoor_entity = _broken
    with caplog.at_level(logging.WARNING, logger=SWING):
        env.run(env.coord.swing.async_note_edges(_thermostat("idle"), _thermostat("heating")))
    assert "Swing sampling edge handling failed" in caplog.text and env.coord.swing._cycles == {}
    env.coord.readings.primary_indoor_entity = reading
    env.run(env.coord.swing.async_note_edges(_thermostat("idle"), _thermostat("heating")))
    assert "heat" in env.coord.swing._cycles


def test_dropping_the_open_windows_names_the_overshoots_only():
    swing = _swing_env().coord.swing
    swing._cycles, swing._coasts = {"heat": {}}, {"heat": {}, "cool": {}}
    assert swing.drop_coasts() == ["cool", "heat"] and swing._cycles == {"heat": {}}
    assert swing.drop_open() == [] and swing._cycles == {}
