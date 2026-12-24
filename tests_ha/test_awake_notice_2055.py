"""Issue #2055 in a real Home Assistant: the notice about an awake schedule that looks wrong.

Occupant: Repairs says once, in plain words, what the house will not do as they meant; it goes away when the drawing is
fixed, comes back when it changes, and stays quiet after "Ignore", also after a restart.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from homeassistant.core import CoreState
from homeassistant.helpers import issue_registry as ir
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor.const import DOMAIN
from tests_ha.test_reauth_reconfigure_1643_1646 import _second_zone

ENTITY = "schedule.family_awake"
DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
GOOD = ("06:15:00", "20:30:00")
CONFIG = {"awake_schedule_entity": ENTITY, "wake_time": "06:15:00", "sleep_time": "20:30:00"}


def _week(**days):
    """A good week, with the named days drawn differently: ``monday=[(from, to), ...]``."""
    blocks = {day: days.get(day, [GOOD]) for day in DAYS}
    return {day: [{"from": start, "to": end} for start, end in drawn] for day, drawn in blocks.items()}


@pytest.fixture
async def draw(hass, hass_storage):
    """Sets the schedule up with Saturday left empty; the result draws another week."""
    item = {"id": "awake", "name": "Family awake", **_week(saturday=[])}
    hass_storage["schedule"] = {"key": "schedule", "version": 1, "minor_version": 1, "data": {"items": [item]}}
    assert await async_setup_component(hass, "schedule", {})
    await hass.async_block_till_done()

    async def _draw(**days):
        entity = hass.data["entity_components"]["schedule"].get_entity(ENTITY)
        await entity.async_update_config({"id": "awake", "name": "Family awake", **_week(**days)})
        await hass.async_block_till_done()

    yield _draw
    for entity in list(hass.data["entity_components"]["schedule"].entities):
        await entity.async_remove()


def _notices(hass, entry=None):
    prefix = f"awake_schedule_check_{entry.entry_id if entry else ''}"
    return [i for (d, key), i in ir.async_get(hass).issues.items() if d == DOMAIN and key.startswith(prefix)]


def _tick(house, minutes=0):
    house.ca_entry.runtime_data.awake.tick(dt_util.now() + timedelta(minutes=minutes))


def _problems(house):
    return house.ca_entry.runtime_data.awake.view()["problems"]


async def _restart(hass, house, while_down=None):
    """Home Assistant restarts: Repairs keeps only what it saves, which is what an ignored notice must survive."""

    async def down(_house):
        registry = ir.async_get(hass)
        await registry._store.async_save(registry._data_to_save())
        await registry._async_load()
        if while_down is not None:
            await while_down()

    await house.restart(while_down=down)


async def test_the_notice_is_raised_once_replaced_and_cleared(hass, draw, make_house):
    house = await make_house(ca_config=CONFIG)
    _tick(house)
    (notice,) = _notices(hass)
    assert (notice.severity, notice.translation_key, notice.is_fixable) == ("warning", "awake_schedule_check", False)
    assert notice.data == {"entry_id": house.ca_entry.entry_id}  # the assistant finds the zone by it
    words = notice.translation_placeholders
    assert words["zone"] and words["docs_url"].startswith("https://")
    assert "**Family awake**\n- Saturday: no wake-up time drawn" in words["findings"]
    assert "Turned off: 6:15 AM and 8:30 PM." in words["findings"]
    seen = []
    hass.bus.async_listen(ir.EVENT_REPAIRS_ISSUE_REGISTRY_UPDATED, lambda event: seen.append(event.data["action"]))
    _tick(house, 5)
    await hass.async_block_till_done()
    assert seen == [] and _notices(hass) == [notice]

    await draw(saturday=[], sunday=[])
    (other,) = _notices(hass)
    assert other.issue_id != notice.issue_id
    assert "Saturday and Sunday" in other.translation_placeholders["findings"]
    await draw()
    assert _notices(hass) == [] and _problems(house) == []


async def test_ignore_survives_a_restart_and_ends_with_a_change(hass, draw, make_house):
    house = await make_house(ca_config=CONFIG)
    _tick(house)
    assert _problems(house)[0]["days"] == [5]
    ir.async_ignore_issue(hass, DOMAIN, _notices(hass)[0].issue_id, True)
    assert _problems(house) == []  # the dashboard's triangle is gone too
    await _restart(hass, house)
    _tick(house)
    (notice,) = _notices(hass)
    assert notice.active and notice.dismissed_version is not None and _problems(house) == []
    await draw(monday=[])
    (fresh,) = _notices(hass)
    assert fresh.dismissed_version is None and _problems(house)[0]["days"] == [0]


async def test_ignore_survives_a_time_when_the_schedule_cannot_be_read(hass, draw, make_house):
    house = await make_house(ca_config=CONFIG)
    _tick(house)
    ir.async_ignore_issue(hass, DOMAIN, _notices(hass)[0].issue_id, True)
    hass.states.async_set(ENTITY, "unavailable", {"friendly_name": "Family awake"})
    await hass.async_block_till_done()
    assert _problems(house) == []  # the known week still runs
    _tick(house, 6)
    (unreadable,) = [n for n in _notices(hass) if n.dismissed_version is None]
    assert "Family awake can’t be read" in unreadable.translation_placeholders["findings"]
    assert "Turned off" not in unreadable.translation_placeholders["findings"]
    await draw(saturday=[])
    (kept,) = _notices(hass)
    assert kept.dismissed_version is not None and _problems(house) == []


async def test_the_fallback_is_told_after_a_restart_in_it(hass, draw, make_house):
    house = await make_house(ca_config=CONFIG)
    hass.states.async_set(ENTITY, "unavailable", {"friendly_name": "Family awake"})
    await hass.async_block_till_done()
    _tick(house, 6)
    before = [n.issue_id for n in _notices(hass)]
    await _restart(hass, house)
    awake = house.ca_entry.runtime_data.awake
    assert awake.standing_in and [n.issue_id for n in _notices(hass) if n.active] == before
    view = awake.view()
    assert view["source_msg"]["key"] == "dashboard.week.source_unreadable" and view["own_times_msg"] is None
    assert [(p["days"], p["msg"]["key"]) for p in view["problems"]] == [([], "dashboard.week.check_unreadable")]
    await draw()
    assert _notices(hass) == []


async def test_two_zones_on_one_schedule_get_a_notice_each_and_a_deleted_zone_takes_its_own(hass, draw, make_house):
    house = await make_house(ca_config=CONFIG)
    upstairs = await _second_zone(hass, house)
    _tick(house)
    upstairs.runtime_data.awake.tick(dt_util.now())
    first, second = _notices(hass, house.ca_entry), _notices(hass, upstairs)
    assert len(first) == len(second) == 1 and len(_notices(hass)) == 2
    assert first[0].translation_placeholders["zone"] != second[0].translation_placeholders["zone"]
    ir.async_ignore_issue(hass, DOMAIN, second[0].issue_id, True)
    assert _problems(house) != [] and upstairs.runtime_data.awake.view()["problems"] == []
    assert await hass.config_entries.async_remove(upstairs.entry_id)
    await hass.async_block_till_done()
    assert _notices(hass) == first


async def test_observe_only_gets_the_same_notice(hass, draw, make_house):
    house = await make_house(ca_config=CONFIG)
    await house.set_automation(False)
    await draw(saturday=[("22:30:00", "24:00:00")])
    assert len(_notices(hass)) == 1 and _problems(house)


async def test_same_times_every_day_clears_the_notice(hass, draw, make_house):
    house = await make_house(ca_config=CONFIG)
    _tick(house)
    assert _notices(hass)
    data = {k: v for k, v in house.ca_entry.data.items() if k != "awake_schedule_entity"}
    hass.config_entries.async_update_entry(house.ca_entry, data=data)
    await hass.async_block_till_done()
    assert _notices(hass) == []


async def test_a_schedule_with_no_sleep_shows_no_bedtime(hass, draw, make_house):
    house = await make_house(ca_config=CONFIG)
    await draw(**{day: [("00:00:00", "24:00:00")] for day in DAYS})
    assert house.ca_entry.runtime_data.awake.findings()[0].kind == "no_sleep"
    assert {s.state for s in hass.states.async_all("time")} == {"unknown"}
    await draw()
    await hass.async_block_till_done()
    assert {s.state for s in hass.states.async_all("time")} == {"06:15:00", "20:30:00"}


async def test_nothing_is_raised_or_removed_while_home_assistant_starts(hass, draw, make_house):
    house = await make_house(ca_config=CONFIG)
    await draw()
    hass.set_state(CoreState.starting)
    await draw(saturday=[])
    assert _notices(hass) == []
    hass.set_state(CoreState.running)
    _tick(house)
    assert len(_notices(hass)) == 1
