"""Issues #2004/#2008: WeekScheduleReader follows a real Home Assistant schedule helper, edits included."""

from __future__ import annotations

from datetime import datetime
from unittest.mock import patch

import pytest
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor.week_schedule import WeekScheduleReader

ENTITY = "schedule.awake"


def _item(**days):
    base = {d: [] for d in ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")}
    return {"id": "awake", "name": "Awake", **base, **days}


@pytest.fixture
async def no_leftovers(hass):
    """Remove the helpers at the end: each keeps its own timer, which the leak check would blame on us."""
    yield
    component = hass.data["entity_components"]["schedule"]
    for entity in list(component.entities):
        await entity.async_remove()


@pytest.fixture
async def helper(hass, hass_storage, no_leftovers):
    """A UI-made helper: Monday 06:30-21:30, Saturday into Sunday 00:45."""
    hass_storage["schedule"] = {
        "key": "schedule",
        "version": 1,
        "minor_version": 1,
        "data": {
            "items": [
                _item(
                    monday=[{"from": "06:30:00", "to": "21:30:00"}],
                    saturday=[{"from": "09:00:00", "to": "24:00:00"}],
                    sunday=[{"from": "00:00:00", "to": "00:45:00"}],
                )
            ]
        },
    }
    assert await async_setup_component(hass, "schedule", {})
    await hass.async_block_till_done()


async def _reader(hass):
    calls: list[str] = []
    reader = WeekScheduleReader(hass, calls.append)
    reader.watch([ENTITY])
    await reader.async_load()
    await hass.async_block_till_done()
    return reader, calls


async def test_reads_the_week_and_joins_midnight(hass, helper):
    reader, calls = await _reader(hass)
    tz = dt_util.get_default_time_zone()
    block = reader.week(ENTITY).block_at(datetime(2026, 12, 27, 0, 15, tzinfo=tz))
    assert (block.start.day, block.start.hour, block.end.day, block.end.minute) == (26, 9, 27, 45)
    assert calls == [ENTITY]
    reader.unload()


async def test_editing_only_a_far_day_is_noticed(hass, helper, hass_ws_client):
    """An edit that leaves state and next_event alone fires no state_changed: the report event must do it."""
    tz = dt_util.get_default_time_zone()
    with patch("homeassistant.util.dt.now", return_value=datetime(2026, 12, 21, 12, 0, tzinfo=tz)):
        await (
            hass.data["entity_components"]["schedule"]
            .get_entity(ENTITY)
            .async_update_config({"id": "awake", "name": "Awake", "monday": [{"from": "06:30:00", "to": "21:30:00"}]})
        )
        await hass.async_block_till_done()
        reader, calls = await _reader(hass)
        client = await hass_ws_client(hass)
        before = hass.states.get(ENTITY)
        await client.send_json_auto_id(
            {
                "type": "schedule/update",
                "schedule_id": "awake",
                "name": "Awake",
                "monday": [{"from": "06:30:00", "to": "21:30:00"}],
                "thursday": [{"from": "08:00:00", "to": "22:00:00"}],
            }
        )
        assert (await client.receive_json())["success"]
        await hass.async_block_till_done()
        after = hass.states.get(ENTITY)
    assert (before.state, before.attributes) == (after.state, after.attributes)
    assert reader.week(ENTITY).has_block_on(datetime(2026, 12, 24).date())
    assert calls == [ENTITY, ENTITY]
    reader.unload()


async def test_removed_helper_and_unload(hass, helper):
    reader, calls = await _reader(hass)
    hass.states.async_remove(ENTITY)
    await hass.async_block_till_done()
    assert reader.week(ENTITY) is None and calls == [ENTITY, ENTITY]
    reader.unload()
    hass.states.async_set(ENTITY, "on")
    await hass.async_block_till_done()
    assert calls == [ENTITY, ENTITY]


async def test_a_helper_that_appears_later_is_read(hass, hass_storage, no_leftovers):
    calls: list[str] = []
    reader = WeekScheduleReader(hass, calls.append)
    reader.watch([ENTITY, "binary_sensor.not_a_schedule"])
    await reader.async_load()
    assert reader.week(ENTITY) is None
    assert await async_setup_component(
        hass, "schedule", {"schedule": {"awake": {"name": "Awake", "monday": [{"from": "06:30", "to": "21:30"}]}}}
    )
    await hass.async_block_till_done()
    assert not reader.week(ENTITY).is_empty
    reader.unload()


async def test_a_failing_read_is_none(hass, helper):
    calls: list[str] = []
    reader = WeekScheduleReader(hass, calls.append)
    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=RuntimeError("boom")):
        reader.watch([ENTITY])
        await reader.async_load()
        await hass.async_block_till_done()
    assert reader.week(ENTITY) is None
    reader.unload()


async def test_a_change_during_a_read_is_read_again_and_a_dropped_helper_is_forgotten(hass, helper):
    """The answer in flight is already old when the helper changes, so it is read once more."""
    plans = [{"monday": [{"from": "06:00", "to": "20:00"}]}, {"monday": [{"from": "07:00", "to": "21:00"}]}]
    calls: list[str] = []
    reader = WeekScheduleReader(hass, calls.append)
    reads = 0

    async def _slow(*_args, **_kwargs):
        nonlocal reads
        reads += 1
        if reads == 1:
            await reader.async_load()  # a second read asked for while the first one runs
        return {ENTITY: plans[min(reads, 2) - 1]}

    with patch("homeassistant.core.ServiceRegistry.async_call", side_effect=_slow):
        reader.watch([ENTITY])
        await hass.async_block_till_done()
        assert reads == 2 and calls == [ENTITY]
        assert reader.week(ENTITY).days[0] == ((7 * 3600, 21 * 3600),)
        reader.watch([ENTITY])  # a read is on its way when the helper is no longer picked
        reader.watch([])
        await hass.async_block_till_done()
    assert reader.week(ENTITY) is None and calls == [ENTITY]


async def test_an_unusable_answer_is_none(hass, helper):
    reader = WeekScheduleReader(hass, lambda _entity: None)
    with patch("homeassistant.core.ServiceRegistry.async_call", return_value={ENTITY: {"monday": "nope"}}):
        reader.watch([ENTITY])
        await reader.async_load()
        await hass.async_block_till_done()
    assert reader.week(ENTITY) is None
    reader.unload()


async def test_reads_only_the_picked_helpers_and_sends_nothing_else(hass, hass_storage, no_leftovers):
    """HA-BOUNDARY-EXCEPTIONS §7: a schedule the user did not pick is never asked for."""
    items = [_item(monday=[{"from": "06:30:00", "to": "21:30:00"}]), {**_item(), "id": "other", "name": "Other"}]
    hass_storage["schedule"] = {"key": "schedule", "version": 1, "minor_version": 1, "data": {"items": items}}
    assert await async_setup_component(hass, "schedule", {})
    await hass.async_block_till_done()
    sent = []
    hass.bus.async_listen("call_service", lambda e: sent.append(e.data))
    reader, _calls = await _reader(hass)
    hass.states.async_set("schedule.other", "on", {"changed": True})
    await hass.async_block_till_done()
    assert sent and {(d["domain"], d["service"], d["service_data"]["entity_id"]) for d in sent} == {
        ("schedule", "get_schedule", ENTITY)
    }
    reader.unload()
