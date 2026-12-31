"""Issue #2113: heating-run recording keeps the zone going when something around it fails.

Occupant story: Climate Advisor learns how fast the home warms from every heating and cooling run. A sensor that breaks,
a thermostat that reports half a state or a damaged file may cost it one run, never the listener that noticed it: the
next run is recorded and learned from as before.
"""

from __future__ import annotations

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from custom_components.climate_advisor.const import OBS_TYPE_HVAC_COOL, OBS_TYPE_HVAC_HEAT
from custom_components.climate_advisor.cycle_recorder import CycleRecorder
from tests.test_cycle_wiring_1512 import _T0, _heat_cycle, _Rig, _state


def _broken(*_a, **_k):
    raise RuntimeError("refused")


@pytest.fixture
def rig(tmp_path):
    r = _Rig(tmp_path)
    yield r
    r.close()


def _learns_the_next_run(r: _Rig, start_min: float) -> bool:
    _heat_cycle(r, start_min=start_min)
    r.drain()
    return r.c.cycles.store.has_cycles("heat")


def test_a_zone_without_its_files_records_nothing_and_still_starts_and_stops(tmp_path):
    r = _Rig(tmp_path)
    try:
        cycles = r.c.cycles
        cycles.recorder = cycles.store = None
        asyncio.run(cycles.async_load())
        cycles.start_recording()
        cycles.thermostat_event(_state(action="idle"), _state(), False, True)
        cycles.start_midrun("heat", _state())
        asyncio.run(cycles.persist())
        cycles.stop()
        assert r.tasks == []
    finally:
        r.close()


def test_a_thermostat_whose_setpoint_cannot_be_read_costs_one_event_not_the_recorder(rig, monkeypatch):
    cycles = rig.c.cycles
    with monkeypatch.context() as m:
        m.setattr(rig.c.readings, "setpoint_in_state", _broken)
        cycles.thermostat_event(_state(action="idle"), _state(), False, True)
        cycles.start_midrun("heat", _state())
        assert cycles.recorder.open_modes == []
    assert _learns_the_next_run(rig, 60.0)


def test_a_run_reported_without_a_direction_is_not_a_heating_or_cooling_run(rig):
    """A thermostat that says it runs but reports drying (or nothing) teaches neither rate."""
    for action in ("drying", ""):
        rig.c.cycles.thermostat_event(_state(action="idle"), _state(action=action), False, True)
    assert rig.c.cycles.recorder.open_modes == []


def test_a_run_is_recorded_when_the_thermostat_comes_back_heating(rig):
    rig.at(0)
    rig.c.cycles.thermostat_event(_state(action="idle"), _state(), False, True)
    assert rig.c.cycles.recorder.open_modes == ["heat"]
    # from "unavailable" the old state says nothing: neither a setpoint change nor an observed change is read from it
    rig.at(5)
    rig.c.cycles.thermostat_event(SimpleNamespace(state="unavailable", attributes={}), _state(), False, True)
    assert "heat" in rig.c.cycles.recorder.open_modes


def test_the_engines_own_adjustment_check_may_fail(rig):
    cycles = rig.c.cycles
    rig.c.automation_engine.steering = SimpleNamespace(overcool_adjustment_echo=_broken)
    assert cycles.overcool_echo(_state()) is False
    rig.c.automation_engine.steering.overcool_adjustment_echo = lambda sp: sp == 70.0
    assert cycles.overcool_echo(_state(setpoint=70.0)) is True
    assert cycles.overcool_echo(_state(setpoint=71.0)) is False


def test_companion_sensors_are_listened_to_and_let_go(rig, monkeypatch):
    from custom_components.climate_advisor import cycle_recording_live as live

    cycles, handed, released = rig.c.cycles, {}, []

    def _track(_hass, entities, cb):
        handed["entities"], handed["cb"] = entities, cb
        return lambda: released.append(tuple(entities))

    monkeypatch.setattr(live, "async_track_state_change_event", _track)
    monkeypatch.setattr(live, "callback", lambda fn: fn)
    rig.c._zone_scoped_sync = lambda fn: fn
    wanted = ("sensor.near",)
    monkeypatch.setattr(cycles, "_companion_wanted", lambda: wanted)
    cycles._sync_companion_listener()
    seen = []
    monkeypatch.setattr(cycles, "reading", seen.append)
    handed["cb"](SimpleNamespace(data={"entity_id": "sensor.near"}))
    assert handed["entities"] == ["sensor.near"] and seen == ["sensor.near"]
    # the option goes off: the listener goes, and none takes its place
    wanted = ()
    cycles._sync_companion_listener()
    assert released == [("sensor.near",)] and cycles._companion_unsub is None
    # a sensor list that cannot be read never breaks the 5-minute tick
    monkeypatch.setattr(cycles, "_companion_wanted", _broken)
    cycles._sync_companion_listener()
    cycles.stop()
    assert released == [("sensor.near",)]


def test_cancel_refit_stops_a_running_refit_only(rig):
    cycles = rig.c.cycles
    running, done = MagicMock(), MagicMock()
    running.done.return_value, done.done.return_value = False, True
    for task in (None, done, running):
        cycles._refit_task = task
        cycles.cancel_refit()
    running.cancel.assert_called_once()
    done.cancel.assert_not_called()


def test_paused_learning_keeps_the_waiting_runs(rig):
    cycles = rig.c.cycles
    cycles._pending = {"heat": {"n": 5, "eligible": 5}}
    rig.c.learning_pause.fits_blocked = lambda: True
    assert cycles._refit_due_modes(_T0.timestamp()) == []
    rig.c.learning_pause.fits_blocked = lambda: False
    assert cycles._refit_due_modes(_T0.timestamp()) == ["heat"]
    assert cycles._pending == {"heat": {"n": 5, "eligible": 5}}


def test_a_damaged_learned_state_reads_as_nothing_learned(rig):
    rig.c.learning._state.thermal_model_cache = None
    assert rig.c.cycles._prior_snapshot("heat") == {}
    assert rig.c.cycles._resolution("heat") is None
    assert rig.c.cycles.model_rows("fahrenheit") == []


def test_todays_excluded_runs_are_counted_per_reason(rig, monkeypatch):
    from custom_components.climate_advisor import cycle_recording_live as live

    monkeypatch.setattr(live.dt_util, "parse_datetime", lambda s: None if not s else type(_T0).fromisoformat(s))
    monkeypatch.setattr(live.dt_util, "as_local", lambda t: t)
    today, before = _T0.isoformat(), (_T0 - timedelta(days=1)).isoformat()
    rig.c.observations._rejection_log = {
        OBS_TYPE_HVAC_HEAT: [
            {"reason_code": "cycle_too_short", "timestamp": today},
            {"reason_code": "cycle_too_short", "timestamp": today},
            {"reason_code": "cycle_too_short", "timestamp": before},
            {"reason_code": "cycle_window_open", "timestamp": ""},
            {"reason_code": "r_squared", "timestamp": today},
            "damaged",
        ],
        OBS_TYPE_HVAC_COOL: [{"reason_code": "cycle_window_open", "timestamp": today}],
    }
    assert rig.c.cycles.exclusions_for_day(_T0.date().isoformat()) == {"cycle_too_short": 2, "cycle_window_open": 1}


def test_a_stop_whose_save_fails_leaves_the_save_due(rig):
    """The open run is kept in the store; the file could not be written, so the next save is not put off."""
    cycles = rig.c.cycles
    rig.at(0)
    cycles.thermostat_event(_state(action="idle"), _state(), False, True)
    cycles.store.save = lambda: False
    asyncio.run(cycles.persist())
    assert cycles._last_save is None and cycles.recorder.open_modes == []


def test_the_learned_rows_skip_a_mode_with_nothing_learned(rig):
    rig.c.learning._state.thermal_model_cache = {"cycle_fit_heat": {"q": 6.0, "grade": "ok"}, "cycle_fit_cool": "bad"}
    rows = rig.c.cycles.model_rows("fahrenheit")
    assert [row["mode"] for row in rows] == ["heat"] and rows[0]["q"] == 6.0 and rows[0]["sd_q"] is None


def test_the_part_opens_its_own_file_per_zone(tmp_path):
    r = _Rig(tmp_path)
    try:
        r.c.cycles.open_files(tmp_path, "zone-b")
        assert isinstance(r.c.cycles.recorder, CycleRecorder) and not r.c.cycles.store.has_cycles("heat")
    finally:
        r.close()
