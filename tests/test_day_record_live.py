"""The run under way (``day_record_live.py``): heating to cooling with no stop, whose edges count, a late start."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.climate_advisor import day_record_live as drl
from custom_components.climate_advisor.learning import DailyRecord
from tests.helpers.multi_patch import patch_run_clock

T0 = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


def _state(mode: str, action: str, entity: str = "climate.main") -> SimpleNamespace:
    return SimpleNamespace(state=mode, attributes={"hvac_action": action}, entity_id=entity)


@pytest.fixture
def day():
    """The real part on a stand-in coordinator with one thermostat, a day's record and CA's own fan off."""
    coord = MagicMock()
    coord.config = {"climate_entity": "climate.main"}
    coord.sources.router = None
    coord.automation_engine.fan_owner.active = False
    coord.automation_engine._natural_vent_active = False
    coord.observations.start_hvac = AsyncMock()
    part = drl.DayRecordLive(coord)
    part.record = DailyRecord(date="2026-11-20", day_type="cold", trend_direction="stable")
    part.coord = coord
    return part


def _follow(day, old, new, at, **kw):
    with patch_run_clock() as clock:
        clock.now.return_value = at
        asyncio.run(day.async_follow_run(old, new, **kw))


def test_heating_to_cooling_with_no_stop_is_a_new_run(day):
    _follow(day, _state("heat_cool", "idle"), _state("heat_cool", "heating"), T0)
    _follow(day, _state("heat_cool", "heating"), _state("heat_cool", "cooling"), T0 + timedelta(minutes=20))
    assert day._session_mode == "cool"
    assert day.record.hvac_runtime_minutes == pytest.approx(20.0)
    assert [c.args for c in day.coord.observations.start_hvac.await_args_list] == [("heat",), ("cool",)]
    assert day.coord.observations.abandon.call_count == 2  # the unfinished heating reading is never fitted


def test_another_thermostats_edge_leaves_the_run_alone(day):
    day.coord.sources.router = object()
    _follow(day, _state("heat", "idle"), _state("heat", "heating"), T0, entity="climate.main")
    _follow(day, _state("heat", "heating"), _state("heat", "idle"), T0 + timedelta(minutes=5), entity="climate.other")
    assert day._session_mode == "heat"
    assert day._session_entity == "climate.main"


def test_our_own_fan_is_no_fan_only_run(day):
    day.coord.automation_engine.fan_owner.active = True
    _follow(day, _state("off", "off"), _state("fan_only", "fan"), T0)
    assert day._session_mode is None


def test_a_cooling_run_seen_at_startup_is_counted(day):
    with patch_run_clock() as clock:
        clock.now.return_value = T0
        asyncio.run(day._async_start_late_session(_state("cool", "cooling")))
    assert (day._session_mode, day._hvac_on_since, day._session_entity) == ("cool", T0, "climate.main")


def test_an_unreadable_humidity_counts_as_not_humid(day, monkeypatch):
    monkeypatch.setattr(drl, "overcool_humid_from_facts", MagicMock(side_effect=ValueError))
    assert day._overcool_humid_now(T0) is False
