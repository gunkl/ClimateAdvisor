"""Real-HA tests for Issue #890: the zone's Wake-up time and Bedtime as Home Assistant ``time`` entities.

Occupant story: an automation sets tomorrow's wake-up time and bedtime (a Workday sensor, a school calendar, shift
work). The two entities show what Settings holds, ``time.set_value`` keeps the change for good (the config entry's
own ``wake_time`` / ``sleep_time``, as Settings writes them), the zone is never reloaded, the wake-up and bedtime
timers move to the new time (the old one stops firing, the new one fires once) and the value survives a restart.
Real Home Assistant, the real coordinator and entity platform.
"""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.house

_START = datetime(2026, 1, 15, 14, 0, tzinfo=UTC)  # Thursday 14:00, awake
_CONFIG = {"wake_time": "06:30:00", "sleep_time": "22:30:00"}


async def _house(make_house, **kwargs):
    return await make_house(
        start=_START,
        initial_indoor_f=68.0,
        outdoor_f=35.0,
        high_f=45.0,
        low_f=28.0,
        initial_hvac_mode="heat",
        startup="settled",
        ca_config=dict(_CONFIG),
        **kwargs,
    )


def _entity_id(house, key: str) -> str:
    from homeassistant.helpers import entity_registry as er

    reg = er.async_get(house.hass)
    return next(
        e.entity_id
        for e in er.async_entries_for_config_entry(reg, house.ca_entry.entry_id)
        if e.unique_id == f"{house.ca_entry.entry_id}_{key}"
    )


async def _set(house, key: str, value: str) -> None:
    await house.hass.services.async_call(
        "time", "set_value", {"entity_id": _entity_id(house, key), "time": value}, blocking=True
    )
    await house._drain()


def _spy(house):
    engine = house.coordinator.automation_engine
    engine.handle_bedtime = AsyncMock()
    engine.handle_morning_wakeup = AsyncMock()
    return engine


async def test_the_entities_show_the_settings_values_on_the_zone_device(make_house):
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    house = await _house(make_house)
    assert house.state(_entity_id(house, "wake_time")).state == "06:30:00"
    assert house.state(_entity_id(house, "sleep_time")).state == "22:30:00"
    reg = er.async_get(house.hass)
    wake = reg.async_get(_entity_id(house, "wake_time"))
    assert wake.entity_category is er.EntityCategory.CONFIG
    assert wake.translation_key == "wake_time" and wake.has_entity_name
    device = dr.async_get(house.hass).async_get(wake.device_id)
    assert (house.ca_entry.domain, house.ca_entry.entry_id) in device.identifiers
    assert house.state(_entity_id(house, "wake_time")).name.endswith("Wake-up time")
    assert house.state(_entity_id(house, "sleep_time")).name.endswith("Bedtime")


async def test_set_value_keeps_the_time_without_a_reload_and_moves_the_timer(make_house):
    house = await _house(make_house)
    coordinator = house.coordinator
    engine = _spy(house)

    await _set(house, "sleep_time", "21:00:00")

    assert house.ca_entry.data["sleep_time"] == "21:00:00"  # the key and format Settings writes, no new option key
    assert house.state(_entity_id(house, "sleep_time")).state == "21:00:00"
    assert house.coordinator is coordinator  # the zone was not reloaded
    assert coordinator.config["sleep_time"] == "21:00:00"

    await house.advance(hours=6, minutes=40)  # 20:45 (the house starts at 14:05, settled): not the new bedtime yet
    engine.handle_bedtime.assert_not_awaited()
    await house.advance(minutes=20)  # 21:05
    assert engine.handle_bedtime.await_count == 1  # the new time fired once
    await house.advance(hours=1, minutes=40)  # 22:45, past the old 22:30
    assert engine.handle_bedtime.await_count == 1  # the old time no longer fires


async def test_a_wake_change_re_arms_the_wake_timer_and_the_old_time_is_silent(make_house):
    house = await _house(make_house)
    engine = _spy(house)
    await _set(house, "wake_time", "07:45:00")
    assert house.coordinator.config["wake_time"] == "07:45:00"
    await house.advance(hours=17, minutes=0)  # to 07:00 next day: past the old 06:30
    engine.handle_morning_wakeup.assert_not_awaited()
    await house.advance(minutes=50)  # 07:50
    assert engine.handle_morning_wakeup.await_count == 1


async def test_a_settings_edit_updates_the_entity_and_the_running_zone_without_a_reload(make_house):
    house = await _house(make_house)
    coordinator = house.coordinator
    engine = _spy(house)
    house.hass.config_entries.async_update_entry(house.ca_entry, data={**house.ca_entry.data, "wake_time": "07:45:00"})
    await house._drain()
    assert house.state(_entity_id(house, "wake_time")).state == "07:45:00"
    assert house.coordinator is coordinator and coordinator.config["wake_time"] == "07:45:00"
    await house.advance(hours=17, minutes=30)  # 07:30 next day
    engine.handle_morning_wakeup.assert_not_awaited()


async def test_the_value_survives_a_restart(make_house):
    house = await _house(make_house)
    await _set(house, "wake_time", "07:10:00")
    await house.restart()
    assert house.state(_entity_id(house, "wake_time")).state == "07:10:00"
    assert house.coordinator.config["wake_time"] == "07:10:00"


async def test_a_bedtime_already_passed_today_waits_and_no_bedtime_is_repeated_or_skipped(make_house, caplog):
    import logging

    house = await _house(make_house)
    engine = _spy(house)
    with caplog.at_level(logging.INFO):
        await _set(house, "sleep_time", "13:00:00")  # 14:00 now: 13:00 is behind us
    assert house.state(_entity_id(house, "sleep_time")).state == "13:00:00"  # shown as set
    assert house.coordinator.config["sleep_time"] == "22:30:00"  # planning keeps tonight's bedtime
    assert any("held until the next wake-up" in r.message for r in caplog.records)
    await house.advance(hours=8, minutes=45)  # 22:45
    assert engine.handle_bedtime.await_count == 1  # tonight's bedtime came once, at the old time
    await house.advance(hours=8)  # 06:45 next day: the wake-up releases the held bedtime
    assert engine.handle_morning_wakeup.await_count == 1
    assert house.coordinator.config["sleep_time"] == "13:00:00"


async def test_times_are_local_wall_clock(make_house):
    house = await _house(make_house, time_zone="America/Los_Angeles")  # 14:00 UTC is 06:00 local
    engine = _spy(house)
    await _set(house, "sleep_time", "08:00:00")  # 08:00 local = 16:00 UTC
    await house.advance(hours=1, minutes=40)  # 07:45 local (the house starts at 06:05)
    engine.handle_bedtime.assert_not_awaited()
    await house.advance(minutes=20)  # 08:05 local
    assert engine.handle_bedtime.await_count == 1


# ---- A restart keeps a held change held, and never invents one ----

_MORNING = datetime(2026, 1, 15, 6, 0, tzinfo=UTC)  # before today's wake-up


async def _house_through(make_house, hours: float, **kwargs):
    house = await make_house(
        start=_MORNING,
        initial_indoor_f=68.0,
        outdoor_f=35.0,
        high_f=45.0,
        low_f=28.0,
        initial_hvac_mode="heat",
        startup="settled",
        ca_config=dict(_CONFIG),
        **kwargs,
    )
    await house.advance(hours=hours)
    return house


def _asleep(house) -> bool:
    from homeassistant.util import dt as dt_util

    from custom_components.climate_advisor.schedule_times import _in_sleep_window

    return _in_sleep_window(dt_util.now(), house.coordinator.config)


def _stored_hold(house) -> dict:
    import json

    state = json.loads(house.coordinator._state_persistence._path.read_text(encoding="utf-8"))
    return state.get("held_schedule_times", {})


async def test_a_wake_change_held_before_a_restart_stays_held_after_it(make_house):
    house = await _house(make_house)  # 14:05, awake
    await _set(house, "wake_time", "15:00:00")  # 15:00 is still ahead: held, the zone stays awake
    assert house.coordinator.config["wake_time"] == "06:30:00"
    assert _stored_hold(house)["wake_time"]["in_use"] == "06:30:00"
    assert _stored_hold(house)["wake_time"]["saved"] == "15:00:00"

    await house.restart()
    engine = _spy(house)

    assert house.coordinator._pending_schedule_times == {"wake_time": "15:00:00"}  # still held, not applied at once
    assert house.coordinator.config["wake_time"] == "06:30:00"  # the real time in use, no stand-in
    assert house.state(_entity_id(house, "wake_time")).state == "15:00:00"  # shown as set
    assert house.ca_entry.data["wake_time"] == "15:00:00"
    await house.advance(hours=1, minutes=5)  # 15:10: no second wake-up at the new time
    engine.handle_morning_wakeup.assert_not_awaited()
    await house.advance(hours=8)  # 23:10: tonight's bedtime came once and released the change
    assert engine.handle_bedtime.await_count == 1
    assert house.coordinator.config["wake_time"] == "15:00:00"
    assert _stored_hold(house) == {}  # released: nothing left waiting
    await house.advance(hours=16)  # 15:10 next day: the new time applies from the next day
    assert engine.handle_morning_wakeup.await_count == 1


async def test_a_bedtime_change_held_before_a_restart_stays_held_after_it(make_house):
    house = await _house_through(make_house, 17)  # 23:05, tonight's bedtime (22:30) has run
    await _set(house, "sleep_time", "23:50:00")  # still ahead: held, the zone stays asleep
    assert house.coordinator.config["sleep_time"] == "22:30:00"

    await house.restart()
    engine = _spy(house)

    assert house.coordinator._pending_schedule_times == {"sleep_time": "23:50:00"}
    assert house.coordinator.config["sleep_time"] == "22:30:00"
    await house.advance(hours=1)  # 00:10: no second bedtime at the new time
    engine.handle_bedtime.assert_not_awaited()
    await house.advance(hours=7)  # 07:10: tomorrow's wake-up came once and released the change
    assert engine.handle_morning_wakeup.await_count == 1
    assert house.coordinator.config["sleep_time"] == "23:50:00"
    await house.advance(hours=16)  # 23:10 next day: not yet
    engine.handle_bedtime.assert_not_awaited()
    await house.advance(hours=1)  # 00:10: the new bedtime fired once
    assert engine.handle_bedtime.await_count == 1


async def test_a_wake_moved_earlier_in_the_morning_stays_held_after_a_restart(make_house):
    house = await _house_through(make_house, 1 / 12)  # 06:10, still asleep
    await _set(house, "wake_time", "06:00:00")  # would wake the house now: held
    assert house.coordinator._pending_schedule_times == {"wake_time": "06:00:00"}

    await house.restart()
    engine = _spy(house)

    assert house.coordinator._pending_schedule_times == {"wake_time": "06:00:00"}  # the right time is held
    assert house.coordinator.config == {**house.coordinator.config, "wake_time": "06:30:00", "sleep_time": "22:30:00"}
    await house.advance(hours=1)  # 07:15: this morning's wake-up came once, at the old time
    assert engine.handle_morning_wakeup.await_count == 1
    assert not _asleep(house)
    await house.advance(hours=15.5)  # 22:45: tonight's bedtime came once and released the change
    assert engine.handle_bedtime.await_count == 1
    assert house.coordinator.config["wake_time"] == "06:00:00"
    await house.advance(hours=7.5)  # 06:15 next day: the new time fired once
    assert engine.handle_morning_wakeup.await_count == 2


async def test_a_bedtime_moved_earlier_in_the_evening_stays_held_after_a_restart(make_house):
    house = await _house_through(make_house, 15.5)  # 21:35, awake
    await _set(house, "sleep_time", "21:00:00")  # already passed: would put the house to sleep now, so held
    assert house.coordinator._pending_schedule_times == {"sleep_time": "21:00:00"}

    await house.restart()
    engine = _spy(house)

    assert house.coordinator._pending_schedule_times == {"sleep_time": "21:00:00"}
    assert house.coordinator.config["sleep_time"] == "22:30:00"
    assert not _asleep(house)  # still awake after the restart
    await house.advance(hours=1.5)  # 23:10: tonight's bedtime was not skipped
    assert engine.handle_bedtime.await_count == 1


@pytest.mark.parametrize("down_minutes", [40, 105, 280])  # back at 07:00, 08:05 and 11:00
async def test_a_wake_up_missed_while_down_is_not_a_held_change(make_house, down_minutes):
    house = await _house_through(make_house, 0.25)  # 06:20, nothing edited
    await house.restart(down_for_seconds=down_minutes * 60)  # down across 06:30
    engine = _spy(house)

    assert house.coordinator._pending_schedule_times == {}
    assert house.coordinator.config["wake_time"] == "06:30:00" and house.coordinator.config["sleep_time"] == "22:30:00"
    assert _stored_hold(house) == {}
    await house.advance(hours=8 - down_minutes / 60)  # about 14:25
    assert not _asleep(house)  # awake all day, not read as still asleep
    await house.advance(hours=9)  # about 23:25
    assert engine.handle_bedtime.await_count == 1  # tonight's bedtime still fires


async def test_the_daylight_saving_night_is_not_a_held_change(make_house):
    cfg = {"wake_time": "02:30:00", "sleep_time": "22:30:00"}  # 02:30 does not exist on spring-forward night
    house = await make_house(
        start=datetime(2026, 3, 8, 9, 0, tzinfo=UTC),  # 01:00 PST
        initial_indoor_f=68.0,
        outdoor_f=45.0,
        high_f=60.0,
        low_f=40.0,
        initial_hvac_mode="heat",
        startup="settled",
        ca_config=cfg,
        time_zone="America/Los_Angeles",
    )
    await house.restart(down_for_seconds=3 * 3600)  # down across the skipped hour
    engine = _spy(house)

    assert house.coordinator._pending_schedule_times == {}
    assert house.coordinator.config["wake_time"] == "02:30:00" and house.coordinator.config["sleep_time"] == "22:30:00"
    await house.advance(hours=18)  # about 23:05 local (back at about 05:05 PDT)
    assert engine.handle_bedtime.await_count == 1


async def test_a_double_restart_keeps_the_change_held(make_house):
    house = await _house(make_house)
    await _set(house, "wake_time", "15:00:00")
    await house.restart()
    await house.restart()
    engine = _spy(house)
    assert house.coordinator._pending_schedule_times == {"wake_time": "15:00:00"}
    assert house.coordinator.config["wake_time"] == "06:30:00"
    await house.advance(hours=1, minutes=5)  # 15:10
    engine.handle_morning_wakeup.assert_not_awaited()


async def test_an_edit_made_while_down_replaces_the_held_change(make_house):
    house = await _house(make_house)
    await _set(house, "wake_time", "15:00:00")

    async def _edit(h):
        h.hass.config_entries.async_update_entry(h.ca_entry, data={**h.ca_entry.data, "wake_time": "16:00:00"})

    await house.restart(while_down=_edit)
    assert house.coordinator._pending_schedule_times == {}  # the hold is dropped, as without this feature
    assert house.coordinator.config["wake_time"] == "16:00:00"


async def test_a_change_whose_releasing_bedtime_came_while_down_applies_at_startup(make_house):
    house = await _house(make_house)  # 14:05
    await _set(house, "wake_time", "15:00:00")
    await house.restart(down_for_seconds=9 * 3600)  # back at 23:05, past tonight's bedtime
    assert house.coordinator._pending_schedule_times == {}
    assert house.coordinator.config["wake_time"] == "15:00:00"
    assert _stored_hold(house) == {}


async def test_a_state_file_without_the_key_behaves_as_before(make_house):
    import json

    house = await _house(make_house)
    await _set(house, "wake_time", "15:00:00")
    path = house.coordinator._state_persistence._path

    async def _older_file(h):  # the file an older version wrote: no such key
        state = json.loads(path.read_text(encoding="utf-8"))
        assert "held_schedule_times" in state
        state.pop("held_schedule_times")
        path.write_text(json.dumps(state), encoding="utf-8")

    await house.restart(while_down=_older_file)

    assert house.coordinator._pending_schedule_times == {}  # nothing known to hold: the saved time applies at once
    assert house.coordinator.config["wake_time"] == "15:00:00"
