"""Issue #2008 in a real Home Assistant: pick a schedule helper, live; the time entities follow it and refuse a set."""

from __future__ import annotations

from datetime import time, timedelta

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor.awake_schedule import AWAKE_WEEK_KEY, build_plan

ENTITY = "schedule.family_awake"
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
PICKED = {"awake_schedule_entity": ENTITY}
# Issue #2068: the schedule drawn before noon and the one drawn after it. Each must leave a night of at least 3 hours
# (a shorter gap is not a night, docs/configuration-options.md); 0:00-21:10 left 2 h 50 min, so before noon the
# house read back as awake day and night.
MORNING = (time(0, 0), time(20, 30))  # night 8:30 PM to midnight: 3 h 30 min
AFTERNOON = (time(3, 20), time(23, 59))  # night 11:59 PM to 3:20 AM: 3 h 21 min


def _seconds(clock: time) -> int:
    return clock.hour * 3600 + clock.minute * 60


@pytest.fixture
async def helper(hass, hass_storage):
    """A schedule that is on right now and has its own times every day."""
    now = dt_util.now()
    start, end = MORNING if now.hour < 12 else AFTERNOON
    block = [{"from": start.isoformat(), "to": end.isoformat()}]
    item = {"id": "awake", "name": "Family awake", **dict.fromkeys(DAYS, block)}
    hass_storage["schedule"] = {"key": "schedule", "version": 1, "minor_version": 1, "data": {"items": [item]}}
    assert await async_setup_component(hass, "schedule", {})
    await hass.async_block_till_done()
    yield start, end
    for entity in list(hass.data["entity_components"]["schedule"].entities):
        await entity.async_remove()


@pytest.mark.parametrize("drawn", [MORNING, AFTERNOON], ids=["morning", "afternoon"])
def test_both_drawn_schedules_give_a_night_every_day(drawn):
    """Issue #2068: whichever schedule the clock picks, the house sleeps seven nights a week, so the tests that read
    the week back see one wake-up a day at any hour they run."""
    week = (((_seconds(drawn[0]), _seconds(drawn[1])),),) * 7
    assert len(build_plan(week, 6 * 60 + 30, 22 * 60 + 30).blocks) == 7


async def _open_schedule(house, source):
    """Configure > Schedule, with the first page answered: ``(flow_id, the page that follows)``."""
    options = house.hass.config_entries.options
    result = await options.async_init(house.ca_entry.entry_id)
    result = await options.async_configure(result["flow_id"], {"next_step_id": "schedule"})
    assert result["step_id"] == "schedule"
    first = {"wake_bed_from": source, "briefing_time": "06:00:00"}
    return result["flow_id"], await options.async_configure(result["flow_id"], first)


async def _configure(house, values):
    """Pick the schedule in ``values`` and save, or with ``{}`` go back to the same times every day (Issue #2055)."""
    options = house.hass.config_entries.options
    flow_id, result = await _open_schedule(house, "ha_schedule" if values else "same_times")
    if values:
        assert result["step_id"] == "schedule_helper"
        result = await options.async_configure(flow_id, values)
        assert result["step_id"] == "schedule_review", result
        result = await options.async_configure(flow_id, {})
    else:
        assert result["step_id"] == "schedule_times"
        result = await options.async_configure(flow_id, {"wake_time": "06:30:00", "sleep_time": "22:30:00"})
    assert result["type"] == "menu"
    await house.hass.async_block_till_done()


async def test_pick_follow_refuse_and_clear(hass, helper, make_house):
    house = await make_house()
    coord = house.ca_entry.runtime_data
    await _configure(house, PICKED)
    assert house.ca_entry.data["awake_schedule_entity"] == ENTITY
    assert AWAKE_WEEK_KEY not in house.ca_entry.data  # the week never reaches the saved settings
    assert coord.awake.sets_the_times
    assert (coord.awake._waiting or coord.awake._in_use).week[0] == ((_seconds(helper[0]), _seconds(helper[1])),)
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


async def _add_schedule(hass, hass_storage, item):
    item = {"id": "second", "name": "Second", **item}
    hass_storage["schedule"] = {"key": "schedule", "version": 1, "minor_version": 1, "data": {"items": [item]}}
    assert await async_setup_component(hass, "schedule", {})
    await hass.async_block_till_done()


async def _drop_schedules(hass):
    for entity in list(hass.data["entity_components"]["schedule"].entities):
        await entity.async_remove()


async def test_nothing_is_saved_before_the_last_page(hass, helper, make_house):
    house = await make_house()
    before = dict(house.ca_entry.data)
    options = hass.config_entries.options
    flow_id, result = await _open_schedule(house, "ha_schedule")
    result = await options.async_configure(flow_id, PICKED)
    assert result["step_id"] == "schedule_review"
    words = result["description_placeholders"]
    assert words["schedule"] == "Family awake" and words["week"].startswith("- Every day: up ")
    assert dict(house.ca_entry.data) == before
    options.async_abort(flow_id)  # the window is closed without saving
    await hass.async_block_till_done()
    assert dict(house.ca_entry.data) == before and not house.ca_entry.runtime_data.awake.sets_the_times


async def test_both_times_survive_a_schedule(hass, helper, make_house):
    house = await make_house()
    hass.config_entries.async_update_entry(
        house.ca_entry, data={**house.ca_entry.data, "wake_time": "06:15:00", "sleep_time": "20:30:00"}
    )
    await hass.async_block_till_done()
    await _configure(house, PICKED)
    assert (house.ca_entry.data["wake_time"], house.ca_entry.data["sleep_time"]) == ("06:15:00", "20:30:00")


async def test_an_empty_or_missing_schedule_is_refused_only_when_newly_picked(hass, hass_storage, make_house):
    await _add_schedule(hass, hass_storage, dict.fromkeys(DAYS, []))
    house = await make_house()
    options = hass.config_entries.options
    flow_id, _page = await _open_schedule(house, "ha_schedule")
    result = await options.async_configure(flow_id, {"awake_schedule_entity": "schedule.second"})
    assert result["errors"] == {"awake_schedule_entity": "awake_schedule_empty"}
    result = await options.async_configure(flow_id, {"awake_schedule_entity": "schedule.gone"})
    assert result["errors"] == {"awake_schedule_entity": "awake_schedule_unreadable"}
    options.async_abort(flow_id)
    assert "awake_schedule_entity" not in house.ca_entry.data
    await _drop_schedules(hass)


async def test_a_saved_schedule_that_is_away_does_not_lock_the_pages(hass, helper, make_house):
    house = await make_house()
    await _configure(house, PICKED)
    hass.states.async_set(ENTITY, "unavailable")
    await hass.async_block_till_done()
    options = hass.config_entries.options
    result = await options.async_init(house.ca_entry.entry_id)
    flow_id = result["flow_id"]
    result = await options.async_configure(flow_id, {"next_step_id": "schedule"})
    result = await options.async_configure(flow_id, {"wake_bed_from": "ha_schedule", "briefing_time": "05:30:00"})
    result = await options.async_configure(flow_id, PICKED)
    assert result["step_id"] == "schedule_review"
    assert "can't be read right now" in result["description_placeholders"]["week"]
    await options.async_configure(flow_id, {})
    assert house.ca_entry.data["briefing_time"] == "05:30:00"
    assert house.ca_entry.data["awake_schedule_entity"] == ENTITY
