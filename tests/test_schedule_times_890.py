"""Issue #890: wake-up time and bedtime as Home Assistant ``time`` entities, planned from live.

Occupant story: an automation (Workday, a school calendar, shift work) sets tomorrow's wake-up time and bedtime. The
two entities show the Settings values, saving a change keeps it for good (the same config keys Settings writes) and
never reloads the integration, and Climate Advisor plans from the new time from its next step: the wake-up and bedtime
timers are re-armed (the old time stops firing, the new one fires once), an early turn-down armed for the old bedtime is
re-evaluated, and a pending overnight pre-cool is re-planned. A change that would flip the household between awake and
asleep right now waits for the matching wake-up / bedtime instead of repeating or skipping one.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from custom_components.climate_advisor import _async_apply_schedule_times
from custom_components.climate_advisor import time as time_platform
from custom_components.climate_advisor.automation import _in_sleep_window
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
from custom_components.climate_advisor.schedule_times import (
    CONF_SLEEP_TIME,
    CONF_WAKE_TIME,
    apply_schedule_time,
    events_ran,
    holds_until,
    normalize_schedule_time,
    parse_schedule_time,
    restart_holds,
    schedule_time,
)

_PKG = Path(__file__).resolve().parent.parent / "custom_components" / "climate_advisor"
_COORD = "custom_components.climate_advisor.coordinator"


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 7, hour, minute, tzinfo=UTC)


# ---------------------------------------------------------------- the pure module


def test_schedule_time_is_a_plain_read_with_the_callers_default():
    assert schedule_time({CONF_WAKE_TIME: "07:00:00"}, CONF_WAKE_TIME, "06:30") == "07:00:00"
    assert schedule_time({}, CONF_SLEEP_TIME, "22:30") == "22:30"
    assert schedule_time({}, CONF_SLEEP_TIME) is None


def test_parse_and_normalize_follow_the_settings_format():
    assert parse_schedule_time("06:30:00") == time(6, 30)
    assert parse_schedule_time("6:05") == time(6, 5)
    assert parse_schedule_time("") is None and parse_schedule_time(None) is None
    assert parse_schedule_time("soon") is None and parse_schedule_time("07") is None
    assert normalize_schedule_time(time(7, 15, 42, 9)) == "07:15:00"  # whole minutes: every timer runs at second 0
    assert normalize_schedule_time("22:30") == "22:30:00"
    assert normalize_schedule_time("25:00") is None and normalize_schedule_time("x") is None


def test_apply_schedule_time_returns_the_replaced_value():
    cfg: dict = {}
    assert apply_schedule_time(cfg, CONF_WAKE_TIME, "07:00:00") is None
    assert apply_schedule_time(cfg, CONF_WAKE_TIME, "08:00:00") == "07:00:00"
    assert cfg == {CONF_WAKE_TIME: "08:00:00"}


_CFG = {CONF_WAKE_TIME: "06:30:00", CONF_SLEEP_TIME: "22:30:00"}


@pytest.mark.parametrize(
    ("key", "new", "now", "held"),
    [
        (CONF_WAKE_TIME, "07:15:00", _at(20), False),  # evening, tomorrow's wake-up: live
        (CONF_WAKE_TIME, "07:15:00", _at(2), False),  # asleep, still asleep after the change: live
        (CONF_WAKE_TIME, "11:00:00", _at(8), True),  # up since 06:30: a later time would put the house back to sleep
        (CONF_WAKE_TIME, "07:00:00", _at(8), False),  # already passed today: applies from tomorrow, no flip now
        (CONF_WAKE_TIME, "02:00:00", _at(3), True),  # asleep at 03:00: a time already passed would wake it now
        (CONF_SLEEP_TIME, "23:30:00", _at(14), False),  # afternoon, later bedtime: live
        (CONF_SLEEP_TIME, "21:00:00", _at(14), False),  # afternoon, earlier bedtime that has not come: live
        (CONF_SLEEP_TIME, "13:00:00", _at(14), True),  # a bedtime that already passed would put the house to sleep
        (CONF_SLEEP_TIME, "23:30:00", _at(23), True),  # asleep since 22:30: a later bedtime would wake the house
        (CONF_SLEEP_TIME, "21:00:00", _at(23), False),  # asleep, stays asleep: live
    ],
)
def test_holds_until_only_for_a_change_that_flips_awake_and_asleep(key, new, now, held):
    assert holds_until(key, new, _CFG, now, _in_sleep_window) is held


def test_holds_until_uses_the_defaults_for_a_zone_that_has_not_chosen():
    assert holds_until(CONF_WAKE_TIME, "11:00:00", {}, _at(8), _in_sleep_window) is True
    assert holds_until(CONF_WAKE_TIME, "07:00:00", {}, _at(20), _in_sleep_window) is False


# ---------------------------------------------------------------- a restart keeps a held change held

_TODAY, _YESTERDAY = "2026-12-07", "2026-12-06"


def test_events_ran_reads_only_what_is_usable():
    assert events_ran({"wake": _TODAY, "sleep": _YESTERDAY}) == {"wake": _TODAY, "sleep": _YESTERDAY}
    assert events_ran({"wake": _TODAY, "extra": "x"}) == {"wake": _TODAY}
    assert events_ran(None) == {} and events_ran("junk") == {} and events_ran({"wake": 5}) == {}


@pytest.mark.parametrize(
    ("ran", "cfg", "now", "held"),
    [
        # wake-up ran today, saved wake-up is still ahead: held (the reviewer's repro)
        ({"wake": _TODAY}, {"wake_time": "15:00:00", "sleep_time": "22:30:00"}, _at(14), "wake_time"),
        # bedtime ran today, saved bedtime is still ahead: held (the mirror)
        (
            {"wake": _TODAY, "sleep": _TODAY},
            {"wake_time": "06:30:00", "sleep_time": "23:50:00"},
            _at(23, 5),
            "sleep_time",
        ),
        # the saved times agree with what happened: nothing held
        ({"wake": _TODAY}, {"wake_time": "06:30:00", "sleep_time": "22:30:00"}, _at(14), None),
        ({"wake": _TODAY, "sleep": _TODAY}, {"wake_time": "06:30:00", "sleep_time": "22:30:00"}, _at(23), None),
        # a wake-up moved earlier than now while awake: applies at once (no flip), nothing held
        ({"wake": _TODAY}, {"wake_time": "07:00:00", "sleep_time": "22:30:00"}, _at(14), None),
        # an older state file (no record) or a record from long ago: behaves as before
        ({}, {"wake_time": "15:00:00", "sleep_time": "22:30:00"}, _at(14), None),
        ({"wake": "2026-11-01"}, {"wake_time": "15:00:00", "sleep_time": "22:30:00"}, _at(14), None),
        # a wake-up that never ran today (Home Assistant was down): never read as "still asleep"
        ({"wake": _YESTERDAY, "sleep": _YESTERDAY}, {"wake_time": "06:30:00", "sleep_time": "22:30:00"}, _at(14), None),
        # asleep since yesterday evening, in the small hours, saved times agree: nothing held
        (
            {"wake": _YESTERDAY, "sleep": _YESTERDAY},
            {"wake_time": "06:30:00", "sleep_time": "23:50:00"},
            _at(0, 30),
            None,
        ),
        # a bedtime after midnight (rule #1376): today's 01:00 bedtime ran, wake-up not yet; bedtime moved later: held
        (
            {"wake": _YESTERDAY, "sleep": _TODAY},
            {"wake_time": "06:30:00", "sleep_time": "03:00:00"},
            _at(2),
            "sleep_time",
        ),
        # ... and with the bedtime unchanged at 01:00 the zone is asleep both ways: nothing held
        ({"wake": _YESTERDAY, "sleep": _TODAY}, {"wake_time": "06:30:00", "sleep_time": "01:00:00"}, _at(2), None),
        # ... a bedtime of 01:00 that has not come yet at 00:30 (last night's ran yesterday): awake, nothing held
        (
            {"wake": _YESTERDAY, "sleep": _YESTERDAY},
            {"wake_time": "06:30:00", "sleep_time": "01:00:00"},
            _at(0, 30),
            None,
        ),
    ],
)
def test_restart_holds_keeps_only_a_change_that_would_flip_the_zone(ran, cfg, now, held):
    got = restart_holds(ran, cfg, now, _in_sleep_window)
    assert (got[0] if got else None) == held
    if got:
        # the time planned from meanwhile keeps the zone in the state it is in
        key, saved, stand_in = got
        assert saved == cfg[key] and stand_in == f"{(now - timedelta(minutes=1)).strftime('%H:%M')}:00"
        awake = key == "wake_time"
        assert _in_sleep_window(now, {**cfg, key: stand_in}) is (not awake)


def test_restart_holds_reads_local_wall_clock_in_los_angeles():
    from zoneinfo import ZoneInfo

    la = ZoneInfo("America/Los_Angeles")
    now = datetime(2026, 12, 7, 14, 0, tzinfo=la)  # 22:00 UTC: the UTC date is the same, the wall clock is not
    cfg = {"wake_time": "15:00:00", "sleep_time": "22:30:00"}
    assert restart_holds({"wake": "2026-12-07"}, cfg, now, _in_sleep_window) is not None
    late = datetime(2026, 12, 7, 19, 0, tzinfo=la)  # 03:00 UTC next day, still Dec 7 locally
    assert (
        restart_holds(
            {"wake": "2026-12-07"}, {"wake_time": "06:30:00", "sleep_time": "22:30:00"}, late, _in_sleep_window
        )
        is None
    )


# ---------------------------------------------------------------- DRY guard


def test_no_runtime_module_reads_the_two_times_directly():
    """Every runtime read goes through ``schedule_time`` so a live change is seen everywhere (Issue #890).

    Catches ``.get("wake_time")``, ``config["wake_time"]`` and a loop over the two key names.
    """
    allowed = {"config_flow.py", "schedule_times.py"}  # Settings forms read the stored value itself
    direct = re.compile(
        r"""\.get\(\s*["'](?:wake|sleep)_time["']|\[\s*["'](?:wake|sleep)_time["']\s*\]"""
        r"""|\bin\s*[\(\[]\s*["'](?:wake|sleep)_time["']"""
    )
    offenders = [
        f"{path.name}:{n}"
        for path in sorted(_PKG.glob("*.py"))
        if path.name not in allowed
        for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if direct.search(line) and not line.lstrip().startswith("#")
    ]
    # v4_archive stores a copy of the two times inside its own record: it is not a read of the zone's setting.
    assert [o for o in offenders if not o.startswith("v4_archive.py")] == []


# ---------------------------------------------------------------- the entities


def _entities(coord: MagicMock) -> list:
    entry = MagicMock()
    entry.entry_id = "zone1"
    entry.title = "Living Room"
    entry.runtime_data = coord
    added: list = []
    asyncio.run(time_platform.async_setup_entry(MagicMock(), entry, added.extend))
    for ent in added:
        ent.async_write_ha_state = MagicMock()
    return added


def test_two_entities_with_the_documented_identity():
    from homeassistant.const import EntityCategory

    wake, bed = _entities(MagicMock())
    assert (wake._attr_unique_id, bed._attr_unique_id) == ("zone1_wake_time", "zone1_sleep_time")
    assert (wake._attr_translation_key, bed._attr_translation_key) == ("wake_time", "sleep_time")
    for ent in (wake, bed):
        assert ent._attr_has_entity_name is True
        assert ent._attr_entity_category is EntityCategory.CONFIG
        assert ent.available is True
        assert not hasattr(ent, "_attr_icon") or ent._attr_icon is None  # the icon is in icons.json
    assert time_platform.PARALLEL_UPDATES == 0


def test_the_entity_shows_the_setting_and_saves_a_change():
    coord = MagicMock()
    coord.schedule_time_setting = lambda key: {CONF_WAKE_TIME: "06:45:00", CONF_SLEEP_TIME: "22:15:00"}[key]
    coord.async_set_schedule_time = AsyncMock()
    wake, bed = _entities(coord)
    assert (wake.native_value, bed.native_value) == (time(6, 45), time(22, 15))
    asyncio.run(wake.async_set_value(time(7, 0)))
    coord.async_set_schedule_time.assert_awaited_once_with(CONF_WAKE_TIME, time(7, 0))
    wake.async_write_ha_state.assert_called_once()


# ---------------------------------------------------------------- the coordinator


class _Timers:
    """Stands in for ``async_track_time_change``: records every arming and which ones were cancelled."""

    def __init__(self) -> None:
        self.armed: list[tuple[int, int, object, MagicMock]] = []

    def __call__(self, _hass, action, *, hour, minute, second):
        cancel = MagicMock(name=f"cancel_{hour:02d}{minute:02d}")
        self.armed.append((hour, minute, action, cancel))
        return cancel

    def live(self) -> list[tuple[int, int]]:
        return [(h, m) for h, m, _a, c in self.armed if not c.called]


def _coordinator(*, now: datetime | None = None, **config):
    now = now or _at(14)
    coord = object.__new__(ClimateAdvisorCoordinator)
    coord.config = {**_CFG, **config}
    coord.hass = MagicMock()
    coord._entry_id = "zone1"
    coord._unsub_listeners = []
    coord._unsub_wake_timer = None
    coord._unsub_bed_timer = None
    coord._pending_schedule_times = {}
    coord._zone_scoped = lambda fn: fn
    coord._spawn = MagicMock(side_effect=lambda coro: coro.close())
    coord.async_update_listeners = MagicMock()
    coord.async_request_refresh = AsyncMock()
    coord.automation_engine = MagicMock()
    coord.automation_engine.stop_early_active.return_value = False
    coord._pre_cool_trigger_scheduled = False
    coord._pre_cool_trigger_dt = None
    timers = _Timers()
    coord._test_timers = timers
    patches = [
        patch(f"{_COORD}.async_track_time_change", side_effect=timers),
        patch(f"{_COORD}.dt_util.now", side_effect=lambda: now),
    ]
    for p in patches:
        p.start()
    coord._test_patches = patches
    coord._arm_wake_timer(time(6, 30))
    coord._arm_bed_timer(time(22, 30))
    return coord


@pytest.fixture(autouse=True)
def _stop_patches():
    yield
    patch.stopall()


def test_an_evening_wake_change_applies_now_and_rearms_only_the_wake_timer(caplog):
    coord = _coordinator(now=_at(20))
    with caplog.at_level(logging.INFO):
        assert coord.apply_schedule_time(CONF_WAKE_TIME, time(7, 15)) is True
    assert coord.config[CONF_WAKE_TIME] == "07:15:00"
    assert coord._test_timers.live() == [(22, 30), (7, 15)]  # the old 06:30 no longer fires, the bedtime one is kept
    assert coord.schedule_time_setting(CONF_WAKE_TIME) == "07:15:00"
    coord.async_update_listeners.assert_called_once()
    assert any("Wake-up time changed 06:30:00 -> 07:15:00: applied now" in r.message for r in caplog.records)


def test_a_repeat_of_the_same_value_changes_nothing():
    coord = _coordinator()
    assert coord.apply_schedule_time(CONF_SLEEP_TIME, "22:30") is False
    assert coord._test_timers.live() == [(6, 30), (22, 30)]
    coord.async_update_listeners.assert_not_called()


def test_a_bad_value_is_refused_without_changing_anything(caplog):
    coord = _coordinator()
    with caplog.at_level(logging.WARNING):
        assert coord.apply_schedule_time(CONF_WAKE_TIME, "never") is False
    assert coord.config[CONF_WAKE_TIME] == "06:30:00"
    assert "not a time" in caplog.text


def test_bedtime_moved_earlier_in_the_afternoon_moves_tonights_transition():
    coord = _coordinator(now=_at(14))
    coord.apply_schedule_time(CONF_SLEEP_TIME, time(21, 0))
    assert coord._test_timers.live() == [(6, 30), (21, 0)]
    assert _in_sleep_window(_at(21, 5), coord.config) is True  # the sleep band now starts at 21:00
    assert _in_sleep_window(_at(20, 55), coord.config) is False


def test_the_new_time_fires_exactly_once_and_the_old_one_never_again():
    coord = _coordinator(now=_at(14))
    first_bed_cancel = coord._unsub_bed_timer
    coord.apply_schedule_time(CONF_SLEEP_TIME, time(21, 0))
    first_bed_cancel.assert_called_once()
    assert first_bed_cancel not in coord._unsub_listeners
    coord.apply_schedule_time(CONF_SLEEP_TIME, time(21, 30))  # a second change re-arms again, still one live timer
    assert [t for t in coord._test_timers.live() if t != (6, 30)] == [(21, 30)]
    assert len(coord._unsub_listeners) == 2  # the unload sweep cancels each timer once


def _real_engine(coord, *, until: datetime):
    from custom_components.climate_advisor.automation import AutomationEngine

    engine = object.__new__(AutomationEngine)
    engine.config = coord.config  # the coordinator and its engine share one config dict
    engine._stop_early_until = until
    coord.automation_engine = engine
    return engine


def test_an_early_turn_down_armed_for_the_old_bedtime_is_re_evaluated_when_bedtime_moves_later(caplog):
    coord = _coordinator(now=_at(21, 30))
    engine = _real_engine(coord, until=_at(22, 30))
    with caplog.at_level(logging.INFO):
        coord.apply_schedule_time(CONF_SLEEP_TIME, time(23, 0))
    assert engine._stop_early_until is None
    assert any("early turn-down had started and is re-evaluated" in r.message for r in caplog.records)


def test_an_early_turn_down_stays_when_bedtime_moves_earlier(caplog):
    coord = _coordinator(now=_at(21, 30))
    engine = _real_engine(coord, until=_at(22, 30))
    with caplog.at_level(logging.INFO):
        coord.apply_schedule_time(CONF_SLEEP_TIME, time(21, 45))
    assert engine._stop_early_until == _at(22, 30)
    assert any("early turn-down had already started and stays" in r.message for r in caplog.records)


def test_a_bedtime_moved_past_midnight_counts_as_later():
    """23:30 -> 00:30 with the early turn-down armed for 23:30: the string 00:30 < 23:30 used to read "earlier"."""
    coord = _coordinator(now=_at(23, 5), **{CONF_SLEEP_TIME: "23:30:00", CONF_WAKE_TIME: "06:30:00"})
    engine = _real_engine(coord, until=_at(23, 30))
    coord.apply_schedule_time(CONF_SLEEP_TIME, time(0, 30))
    assert engine._stop_early_until is None  # the turn-down ends at the real bedtime, not at 23:30


def test_the_early_turn_down_is_judged_against_the_bedtime_in_use_not_a_held_one():
    coord = _coordinator(now=_at(21, 30))
    engine = _real_engine(coord, until=_at(22, 30))
    coord._pending_schedule_times = {CONF_SLEEP_TIME: "23:59:00"}  # held earlier: must not matter
    coord.apply_schedule_time(CONF_SLEEP_TIME, time(21, 45))
    assert engine._stop_early_until == _at(22, 30)


def test_no_early_turn_down_means_nothing_to_reconcile():
    coord = _coordinator(now=_at(21, 30))
    engine = _real_engine(coord, until=_at(22, 30))
    engine._stop_early_until = None
    assert engine.reconcile_stop_early(_at(21, 30)) is None


def test_a_pending_pre_cool_is_re_planned_and_a_started_one_is_kept(caplog):
    coord = _coordinator(now=_at(20))
    coord._pre_cool_trigger_scheduled = True
    coord._pre_cool_trigger_dt = _at(20) + timedelta(hours=6)
    coord._cancel_pre_cool_trigger = MagicMock()
    coord._maybe_schedule_pre_cool = MagicMock(side_effect=lambda: setattr(coord, "_pre_cool_trigger_scheduled", True))
    with caplog.at_level(logging.INFO):
        coord.apply_schedule_time(CONF_WAKE_TIME, time(8, 0))
    coord._cancel_pre_cool_trigger.assert_called_once()
    coord._maybe_schedule_pre_cool.assert_called_once()
    assert "the overnight pre-cool was re-planned" in caplog.text

    started = _coordinator(now=_at(20))
    started._pre_cool_trigger_scheduled = True
    started._pre_cool_trigger_dt = None  # fired: nothing left to move
    started._maybe_schedule_pre_cool = MagicMock()
    with caplog.at_level(logging.INFO):
        started.apply_schedule_time(CONF_WAKE_TIME, time(8, 0))
    started._maybe_schedule_pre_cool.assert_not_called()
    assert "tonight's pre-cool has already started and is kept" in caplog.text


def test_a_wake_time_moved_to_a_time_already_passed_today_applies_from_tomorrow(caplog):
    """Up since 06:30 and it is 08:00: 07:00 is already past, so today's wake-up is left alone and tomorrow's moves."""
    coord = _coordinator(now=_at(8))
    coord.apply_schedule_time(CONF_WAKE_TIME, time(7, 0))
    assert coord.config[CONF_WAKE_TIME] == "07:00:00"
    assert _in_sleep_window(_at(8), coord.config) is False  # still awake: no second wake-up, no sleep band
    assert coord._test_timers.live() == [(22, 30), (7, 0)]


def test_a_change_that_would_put_the_awake_house_back_to_sleep_is_held_until_bedtime(caplog):
    coord = _coordinator(now=_at(8))
    with caplog.at_level(logging.INFO):
        assert coord.apply_schedule_time(CONF_WAKE_TIME, time(11, 0)) is True
    assert coord.config[CONF_WAKE_TIME] == "06:30:00"  # planning keeps today's schedule
    assert coord.schedule_time_setting(CONF_WAKE_TIME) == "11:00:00"  # the entity and Settings show what was set
    assert coord._test_timers.live() == [(6, 30), (22, 30)]  # no re-arm yet: no repeated wake-up
    assert "held until the next bedtime" in caplog.text
    coord._release_held_schedule_times(CONF_SLEEP_TIME)  # the bedtime event releases a held wake-up time
    assert coord.config[CONF_WAKE_TIME] == "11:00:00"
    assert coord._test_timers.live() == [(22, 30), (11, 0)]
    assert coord._pending_schedule_times == {}


def test_a_held_bedtime_waits_for_the_wake_up_not_for_the_bedtime():
    coord = _coordinator(now=_at(23))
    coord.apply_schedule_time(CONF_SLEEP_TIME, time(23, 30))
    assert coord.config[CONF_SLEEP_TIME] == "22:30:00"
    coord._release_held_schedule_times(CONF_SLEEP_TIME)  # a bedtime event releases a held wake-up time, not this
    assert coord._pending_schedule_times == {CONF_SLEEP_TIME: "23:30:00"}
    coord._release_held_schedule_times(CONF_WAKE_TIME)
    assert coord.config[CONF_SLEEP_TIME] == "23:30:00"
    assert coord._test_timers.live() == [(6, 30), (23, 30)]


def test_changing_a_held_value_back_drops_the_hold():
    coord = _coordinator(now=_at(8))
    coord.apply_schedule_time(CONF_WAKE_TIME, time(11, 0))
    assert coord.apply_schedule_time(CONF_WAKE_TIME, time(6, 30)) is True
    assert coord._pending_schedule_times == {}
    assert coord.schedule_time_setting(CONF_WAKE_TIME) == "06:30:00"


def test_the_bedtime_and_wake_up_handlers_release_what_they_hold():
    coord = _coordinator(now=_at(8))
    coord.apply_schedule_time(CONF_WAKE_TIME, time(11, 0))
    coord._release_held_schedule_times = MagicMock()
    coord._get_indoor_temp = MagicMock(return_value=70.0)
    with patch(f"{_COORD}.decide", new=AsyncMock()):
        asyncio.run(coord._async_bedtime(_at(22, 30)))
        asyncio.run(coord._async_morning_wakeup(_at(6, 30)))
    assert [c.args for c in coord._release_held_schedule_times.call_args_list] == [
        (CONF_SLEEP_TIME,),
        (CONF_WAKE_TIME,),
    ]


def test_saving_writes_the_entry_data_key_settings_uses_and_does_not_reload():
    coord = _coordinator(now=_at(20))
    entry = MagicMock()
    entry.data = {"wake_time": "06:30:00", "sleep_time": "22:30:00", "zone_name": "Home"}
    coord.hass.config_entries.async_get_entry.return_value = entry
    asyncio.run(coord.async_set_schedule_time(CONF_WAKE_TIME, time(7, 15, 30)))
    (_, kwargs) = coord.hass.config_entries.async_update_entry.call_args
    assert kwargs["data"] == {"wake_time": "07:15:00", "sleep_time": "22:30:00", "zone_name": "Home"}
    coord.hass.config_entries.async_reload.assert_not_called()
    coord.hass.config_entries.async_schedule_reload.assert_not_called()
    assert coord.config[CONF_WAKE_TIME] == "07:15:00"


def test_a_value_already_saved_is_not_written_again():
    coord = _coordinator(now=_at(20))
    entry = MagicMock()
    entry.data = {"wake_time": "07:15:00"}
    coord.hass.config_entries.async_get_entry.return_value = entry
    asyncio.run(coord.async_set_schedule_time(CONF_WAKE_TIME, time(7, 15)))
    coord.hass.config_entries.async_update_entry.assert_not_called()


def test_setting_without_a_registered_entry_still_applies_to_the_running_zone():
    coord = _coordinator(now=_at(20))
    coord._entry_id = ""
    asyncio.run(coord.async_set_schedule_time(CONF_SLEEP_TIME, time(23, 0)))
    assert coord.config[CONF_SLEEP_TIME] == "23:00:00"


def test_the_setting_of_a_zone_that_never_chose_is_the_settings_default():
    coord = _coordinator()
    coord.config = {}
    assert coord.schedule_time_setting(CONF_WAKE_TIME) == "06:30:00"
    assert coord.schedule_time_setting(CONF_SLEEP_TIME) == "22:30:00"


def test_two_zones_keep_their_own_times():
    first, second = _coordinator(now=_at(20)), _coordinator(now=_at(20))
    first.apply_schedule_time(CONF_WAKE_TIME, time(9, 0))
    assert second.config[CONF_WAKE_TIME] == "06:30:00"
    assert second.schedule_time_setting(CONF_WAKE_TIME) == "06:30:00"
    assert first.config is not second.config


def test_a_failing_replan_never_blocks_the_change(caplog):
    coord = _coordinator(now=_at(20))
    coord.automation_engine.stop_early_active.side_effect = RuntimeError("boom")
    assert coord.apply_schedule_time(CONF_SLEEP_TIME, time(23, 0)) is True
    assert coord.config[CONF_SLEEP_TIME] == "23:00:00"


def test_the_entry_update_listener_applies_both_times_and_never_reloads():
    coord = _coordinator(now=_at(20))
    entry = MagicMock()
    entry.runtime_data = coord
    entry.data = {"wake_time": "07:00:00", "sleep_time": "23:00:00"}
    hass = MagicMock()
    asyncio.run(_async_apply_schedule_times(hass, entry))
    assert (coord.config[CONF_WAKE_TIME], coord.config[CONF_SLEEP_TIME]) == ("07:00:00", "23:00:00")
    hass.config_entries.async_reload.assert_not_called()
    entry.data = {"zone_name": "Home"}  # another setting saved: nothing to apply
    asyncio.run(_async_apply_schedule_times(hass, entry))
    assert coord.config[CONF_WAKE_TIME] == "07:00:00"


def test_a_pre_cool_whose_new_time_has_passed_is_dropped_not_left_showing_the_old_plan(caplog):
    coord = _coordinator(now=_at(20))
    coord._pre_cool_trigger_scheduled = True
    coord._pre_cool_trigger_dt = _at(20) + timedelta(hours=6)
    coord._pre_cool_status = "scheduled at 02:30"
    coord._pre_cool_target = 74.0
    coord._cancel_pre_cool_trigger = MagicMock()
    coord._maybe_schedule_pre_cool = MagicMock()  # the new trigger time has passed: it schedules nothing
    with caplog.at_level(logging.INFO):
        coord.apply_schedule_time(CONF_WAKE_TIME, time(8, 0))
    assert coord._pre_cool_status is None and coord._pre_cool_target is None
    assert "re-planned" not in caplog.text
    assert "no overnight pre-cool is planned for the new time" in caplog.text


# ---------------------------------------------------------------- a held value shown consistently


def test_saved_schedule_time_prefers_the_held_value():
    from custom_components.climate_advisor.schedule_times import saved_schedule_time

    assert saved_schedule_time(_CFG, {CONF_WAKE_TIME: "11:00:00"}, CONF_WAKE_TIME) == "11:00:00"
    assert saved_schedule_time(_CFG, None, CONF_WAKE_TIME) == "06:30:00"
    assert saved_schedule_time({}, {}, CONF_WAKE_TIME, "x") == "x"


def test_the_briefing_quotes_the_time_the_event_will_use():
    from custom_components.climate_advisor.schedule_times import time_for_next_event

    # Up since 06:30, a wake-up held to 11:00: bedtime (22:30) releases it before tomorrow's wake-up, so it is quoted.
    held = {CONF_WAKE_TIME: "11:00:00"}
    assert time_for_next_event(CONF_WAKE_TIME, _CFG, held, _at(8), "06:30") == "11:00:00"
    # Asleep at 03:00, a wake-up held to 02:00: today's 06:30 wake-up still comes first, then the held value.
    assert time_for_next_event(CONF_WAKE_TIME, _CFG, {CONF_WAKE_TIME: "02:00:00"}, _at(3), "06:30") == "06:30:00"
    # Afternoon, a bedtime held to 13:00: tonight's bedtime (22:30) comes before the wake-up that releases it.
    assert time_for_next_event(CONF_SLEEP_TIME, _CFG, {CONF_SLEEP_TIME: "13:00:00"}, _at(14), "22:30") == "22:30:00"
    # Nothing held, or unset: the value in use (the caller's default when unset).
    assert time_for_next_event(CONF_WAKE_TIME, _CFG, {}, _at(8), "06:30") == "06:30:00"
    assert time_for_next_event(CONF_WAKE_TIME, {}, None, _at(8), "06:30") == "06:30"


def test_the_coordinator_hands_the_briefing_the_next_events_time():
    coord = _coordinator(now=_at(8))
    coord.apply_schedule_time(CONF_WAKE_TIME, time(11, 0))  # held
    assert coord._schedule_time_for_next_event(CONF_WAKE_TIME, "06:30") == "11:00:00"
    assert coord._schedule_time_for_next_event(CONF_SLEEP_TIME, "22:30") == "22:30:00"
