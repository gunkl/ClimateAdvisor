"""A state file with a part that cannot be read: that part is dropped and logged, and the zone loads the rest."""

from __future__ import annotations

import asyncio
import inspect
import re
from datetime import UTC, datetime

import pytest

from custom_components.climate_advisor.awake_schedule import days_from_stored
from custom_components.climate_advisor.const import STATE_FILE
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
from custom_components.climate_advisor.peak_arrival import PeakArrival
from custom_components.climate_advisor.state import StatePersistence
from tests.test_start_early_live import CONFIG, _day
from tools.sim_harness.build_coordinator import build_headless_coordinator

START = datetime(2026, 1, 13, 8, 0, tzinfo=UTC)


def _coordinator():
    c, _hass, clock, _log = build_headless_coordinator(
        dict(CONFIG), start_time=START, climate_attributes={"current_temperature": 66.0}, skip_startup_coalesce=True
    )
    c._current_classification = _day()
    return c, clock


def _saved() -> dict:
    c, clock = _coordinator()
    with clock.installed():
        return c._build_state_dict()


_READ = re.findall(r'state\.get\(\s*"(\w+)"', inspect.getsource(ClimateAdvisorCoordinator.async_restore_state))
_KEYS = sorted({*_saved(), *_READ})
_JUNK = ["x", 5, True, float("inf"), [1], [[1, 2]], {"a": 1}, {"date": "2026-13-45"}, [None], {"a": [{}]}]


@pytest.mark.parametrize("key", _KEYS)
def test_one_damaged_part_never_stops_the_zone_from_loading(key, monkeypatch):
    for junk in _JUNK:
        c, clock = _coordinator()
        state = {**_saved(), key: junk}
        monkeypatch.setattr(c._state_persistence, "load", lambda state=state: state)
        with clock.installed():
            asyncio.run(c.async_restore_state())


def test_a_damaged_history_after_a_unit_change(monkeypatch):
    c, clock = _coordinator()
    state = {**_saved(), "temp_unit": "celsius", "temp_history": {"outdoor": 5}}
    monkeypatch.setattr(c._state_persistence, "load", lambda: state)
    with clock.installed():
        asyncio.run(c.async_restore_state())


def test_a_dropped_part_is_logged_and_the_rest_is_restored(monkeypatch, caplog):
    c, clock = _coordinator()
    state = {**_saved(), "temp_history": "x", "occupancy_mode": "away"}
    monkeypatch.setattr(c._state_persistence, "load", lambda: state)
    with clock.installed():
        asyncio.run(c.async_restore_state())
    assert "temperature history cannot be read and is dropped" in caplog.text
    assert c._occupancy_mode == "away"  # read after it


@pytest.mark.parametrize("raw", [b"\xff\xfe{}", b"{", b"[" * 200_000])
def test_a_file_that_is_not_readable_text_is_an_empty_state(tmp_path, raw):
    (tmp_path / STATE_FILE).write_bytes(raw)
    assert StatePersistence(tmp_path).load() == {}


def test_days_and_dates_that_do_not_exist_are_dropped():
    assert days_from_stored([[float("inf")] * 3]) == days_from_stored("x")
    arrival = PeakArrival()
    arrival.restore({"empty": True, "arrived_at": "2026-02-31T08:00:00+00:00"}, _impossible)
    assert arrival.empty and arrival.arrived_at is None


def _impossible(value: str):
    raise ValueError(value)
