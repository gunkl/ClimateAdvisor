"""Issue #2008 in a real Home Assistant: pick a schedule helper, live; the time entities follow it and refuse a set."""

from __future__ import annotations

from datetime import time, timedelta

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor.awake_schedule import AWAKE_WEEK_KEY

ENTITY = "schedule.family_awake"
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
PICKED = {"awake_schedule_entity": ENTITY}
FORM = {"wake_time": "06:30:00", "sleep_time": "22:30:00", "briefing_time": "06:00:00"}


@pytest.fixture
async def helper(hass, hass_storage):
    """A schedule that is on right now and has its own times every day."""
    now = dt_util.now()
    start, end = (time(0, 0), time(21, 10)) if now.hour < 12 else (time(3, 20), time(23, 59))
    block = [{"from": start.isoformat(), "to": end.isoformat()}]
    item = {"id": "awake", "name": "Family awake", **dict.fromkeys(DAYS, block)}
    hass_storage["schedule"] = {"key": "schedule", "version": 1, "minor_version": 1, "data": {"items": [item]}}
    assert await async_setup_component(hass, "schedule", {})
    await hass.async_block_till_done()
    yield start, end
    for entity in list(hass.data["entity_components"]["schedule"].entities):
        await entity.async_remove()


async def _configure(house, values):
    options = house.hass.config_entries.options
    result = await options.async_init(house.ca_entry.entry_id)
    result = await options.async_configure(result["flow_id"], {"next_step_id": "schedule"})
    assert result["step_id"] == "schedule"
    await options.async_configure(result["flow_id"], {**FORM, **values})
    await house.hass.async_block_till_done()


async def test_pick_follow_refuse_and_clear(hass, helper, make_house):
    house = await make_house()
    coord = house.ca_entry.runtime_data
    await _configure(house, PICKED)
    assert house.ca_entry.data["awake_schedule_entity"] == ENTITY
    assert AWAKE_WEEK_KEY not in house.ca_entry.data  # the week never reaches the saved settings
    assert coord.awake.sets_the_times
    assert (coord.awake._waiting or coord.awake._in_use).week[0] == (
        (helper[0].hour * 3600 + helper[0].minute * 60, helper[1].hour * 3600 + helper[1].minute * 60),
    )
    entity_ids = [s.entity_id for s in hass.states.async_all("time")]
    assert len(entity_ids) == 2
    with pytest.raises(ServiceValidationError) as refused:
        await hass.services.async_call(
            "time", "set_value", {"entity_id": entity_ids[0], "time": "07:00:00"}, blocking=True
        )
    assert refused.value.translation_key == "set_by_awake_schedule"
    assert refused.value.translation_placeholders == {"schedule": "Family awake"}

    await _configure(house, {})
    assert "awake_schedule_entity" not in house.ca_entry.data and "awake_schedule_entity" not in coord.config
    assert not coord.awake.sets_the_times
    await hass.services.async_call("time", "set_value", {"entity_id": entity_ids[0], "time": "07:00:00"}, blocking=True)


async def test_reload_keeps_following(hass, helper, make_house):
    house = await make_house()
    await _configure(house, PICKED)
    assert await hass.config_entries.async_reload(house.ca_entry.entry_id)
    await hass.async_block_till_done()
    coord = house.ca_entry.runtime_data
    assert coord.awake.managing
    saved = coord._build_state_dict()
    in_use = coord.awake.to_state()
    assert saved.get("awake_schedule") == in_use


async def test_deleted_schedule_falls_back(hass, helper, make_house):
    house = await make_house()
    await _configure(house, PICKED)
    coord = house.ca_entry.runtime_data
    hass.states.async_remove(ENTITY)
    await hass.async_block_till_done()
    coord.awake.tick(dt_util.now() + timedelta(minutes=6))
    assert not coord.awake.sets_the_times
