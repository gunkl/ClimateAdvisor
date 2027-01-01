"""Issue #2113: the time-of-use part keeps a high-cost period harmless when something around it fails or changes.

Occupant story: a schedule, a clock, a thermostat reading or the engine is not what it should be on the day of a
high-cost period. The house then keeps its usual temperatures, the period still ends, and nobody gets an error.
"""

from __future__ import annotations

import asyncio
import logging
import sys
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

from custom_components.climate_advisor import i18n  # noqa: E402
from custom_components.climate_advisor.comfort_band import BAND_CONTEXT_TOU_PEAK_LOWER, ComfortBand  # noqa: E402
from custom_components.climate_advisor.const import OCCUPANCY_AWAY, OCCUPANCY_VACATION  # noqa: E402
from custom_components.climate_advisor.engine_inputs import TOU_PEAK_NONE  # noqa: E402
from custom_components.climate_advisor.scheduler import TOUPhase, TOUPhaseResolution  # noqa: E402
from tests.test_tou_schedule_gates_1558_1565 import BASE, IN_WINDOW, _coord  # noqa: E402

PART = "custom_components.climate_advisor.time_of_use_live"
COORD = "custom_components.climate_advisor.coordinator"
LOWER = {**BASE, "during_period": "lower"}
START = IN_WINDOW.replace(hour=14, minute=0)
_BAND = ComfortBand(floor=64.0, ceiling=75.0, active="floor", reason="lower", context=BAND_CONTEXT_TOU_PEAK_LOWER)


@pytest.fixture
def zone():
    """A heating day inside Monday's 14:00-19:00 period whose schedule lowers the heating."""
    c = _coord("heat", LOWER)
    c.async_request_refresh = AsyncMock()
    c._suppress_during_startup_coalescing = MagicMock(return_value=False)
    c._reapply_classification_after_tou_change = AsyncMock()
    c.status.refresh_plan_cards = MagicMock()
    c._zone_scoped = c._zone_scoped_sync = lambda fn: fn
    c._spawn = MagicMock(side_effect=lambda coro, background=False: coro.close())
    c.tou._schedules = c.tou._stored_schedules([LOWER])
    with patch(f"{PART}.dt_util.now", return_value=IN_WINDOW):
        yield c


def _bank(start: datetime = START, **kw) -> TOUPhaseResolution:
    base = {"phase": TOUPhase.PRECONDITIONING, "target": 72.0, "mode": "heat", "schedule_id": "s1"}
    return TOUPhaseResolution(
        **{**base, "schedule_start": start, "precondition_start": start - timedelta(hours=1), **kw}
    )


def _broken(*_a, **_k):
    raise RuntimeError("broken")


# ── reading ──────────────────────────────────────────────────────────────────────────────────────────────────────
def test_a_schedule_that_cannot_be_read_leaves_the_usual_temperatures(zone, monkeypatch):
    assert zone.tou.peak_at().adjusts and zone.tou.peak_windows(IN_WINDOW, timedelta(hours=1))
    for name in ("peak_at", "windows", "relaxed_peak"):
        monkeypatch.setattr(zone.tou._arrivals, name, _broken, raising=False)
    assert zone.tou.peak_at() == TOU_PEAK_NONE
    assert zone.tou.peak_windows(IN_WINDOW, timedelta(hours=1)) == ()
    assert zone.tou.relaxed_peak() is None
    assert not zone.tou.peak_holds("heat")


def test_a_band_that_cannot_be_worked_out_names_no_lowered_temperature(zone, monkeypatch):
    monkeypatch.setattr(f"{PART}.resolve_active_band", _broken)
    assert zone.tou.lowered_edge("heat") is None and zone.tou.off_edge("heat") is None


def test_a_capability_fault_never_loses_the_bank(zone):
    zone.automation_engine._zone_bank_allowed = _broken
    zone.tou._phase = _bank()
    assert zone.tou.bank_allowed("heat") is True and zone.tou.bank_owns_setpoint() is True
    zone.automation_engine._zone_bank_allowed = lambda _mode: False
    assert zone.tou.bank_owns_setpoint() is False and zone.tou.bank_window() is None


def test_the_status_line_of_a_period_names_what_the_household_gets(zone, monkeypatch):
    zone.tou._active_period = SimpleNamespace(cost_tag="high", schedule_end=START + timedelta(hours=5))
    held = {"lower": None, "off": None}
    monkeypatch.setattr(zone.tou, "lowered_edge", lambda _m: held["lower"])
    monkeypatch.setattr(zone.tou, "off_edge", lambda _m: held["off"])
    monkeypatch.setattr(zone.tou, "relaxed_peak", lambda: None)
    assert zone.tou.high_cost_status()[0] == "tou_high_cost"
    monkeypatch.setattr(zone.tou, "relaxed_peak", lambda: TOU_PEAK_NONE)
    assert zone.tou.high_cost_status()[0] == "tou_high_cost_arrival"
    held["off"] = 55.0
    code, params = zone.tou.high_cost_status()
    assert code == "tou_high_cost_off" and params["temp"] == i18n.Temp(55.0, "fahrenheit")
    held["lower"] = 64.0
    assert zone.tou.high_cost_status()[0] == "tou_high_cost_lower"
    zone.tou._active_period = SimpleNamespace(cost_tag="high", schedule_end=None)
    assert zone.tou.high_cost_status()[1]["ends"] == ""


# ── listeners and hours from Home Assistant ──────────────────────────────────────────────────────────────────────
def test_the_enable_entity_and_the_hours_are_followed_until_the_zone_stops(zone):
    zone.config["schedules"] = [{**LOWER, "condition_entity": "input_boolean.winter", "hours_entity": "sensor.hours"}]
    unsub, watch = MagicMock(), MagicMock(async_start=AsyncMock())
    watch.hours.return_value = None
    with (
        patch(f"{PART}.async_track_state_change_event", return_value=unsub) as track,
        patch(f"{PART}.TouHoursWatch", return_value=watch) as made,
    ):
        zone.tou.watch_conditions()
        asyncio.run(zone.tou.async_start_hours())
        assert track.call_args.args[1] == "input_boolean.winter"
        watch.async_start.assert_awaited_once_with(["sensor.hours"])
        zone.tou.watch_conditions()  # a changed schedule list: the old listener goes first
        unsub.assert_called_once()
        made.call_args.args[1]("sensor.hours")  # the hours changed
    zone._spawn.assert_called_once()
    zone.tou.stop()
    zone.tou.stop()  # harmless
    assert unsub.call_count == 2 and watch.unload.call_count == 1
    assert zone.tou._unsub_conditions == [] and zone.tou._hours_watch is None


def test_changed_hours_act_now_and_then_bring_the_plan_along(zone, monkeypatch):
    monkeypatch.setattr(zone.tou, "_async_schedules_changed", AsyncMock())
    asyncio.run(zone.tou._async_hours_changed("sensor.hours"))
    zone.tou._async_schedules_changed.assert_awaited_once()
    zone.async_request_refresh.assert_awaited_once()


def test_a_change_before_the_first_plan_or_while_starting_up_writes_nothing(zone, monkeypatch):
    monkeypatch.setattr(zone.tou, "resolve", MagicMock())
    zone._suppress_during_startup_coalescing.return_value = True
    zone.tou._phase = _bank(IN_WINDOW + timedelta(minutes=30))
    asyncio.run(zone.tou._async_schedules_changed("test"))
    asyncio.run(zone.tou._fire_edge())
    asyncio.run(zone.tou.async_check())
    zone._current_classification = None
    asyncio.run(zone.tou._async_schedules_changed("test"))
    asyncio.run(zone.tou._fire_edge())
    zone.tou.resolve.assert_not_called()
    zone._reapply_classification_after_tou_change.assert_not_awaited()


def test_a_period_that_starts_applying_through_its_entity_lowers_the_heating_now(zone, monkeypatch):
    schedules, zone.tou._schedules = zone.tou._schedules, ()  # its entity was off
    monkeypatch.setattr(zone.tou, "resolve", lambda: setattr(zone.tou, "_schedules", schedules))
    monkeypatch.setattr(zone.tou, "_band_pair", lambda: (_BAND, None))
    asyncio.run(zone.tou._async_schedules_changed("enable entity"))
    zone._reapply_classification_after_tou_change.assert_awaited_once()


# ── the period's band ────────────────────────────────────────────────────────────────────────────────────────────
def test_the_period_band_is_written_once(zone):
    engine = zone.automation_engine
    engine._last_comfort_band = None
    engine._resolved_comfort_band = MagicMock(return_value=_BAND)
    with patch("custom_components.climate_advisor.zone_part.decide_sync", side_effect=lambda _c, fn, *a: fn(*a)):
        assert asyncio.run(zone.tou.async_check_period(source="test")) is True
        assert asyncio.run(zone.tou.async_check_period(source="test")) is False  # deferred writes are not repeated
        engine._last_comfort_band = _BAND
        assert asyncio.run(zone.tou.async_check_period(source="test")) is False  # held already
        engine._resolved_comfort_band = _broken
        assert asyncio.run(zone.tou.async_check_period(source="test")) is False
    zone._reapply_classification_after_tou_change.assert_awaited_once()
    zone._current_classification = None
    assert zone.tou._band_pair() == (None, None)


def test_a_lost_edge_is_caught_by_the_five_minute_check(zone, monkeypatch, caplog):
    monkeypatch.setattr(zone.tou, "async_check_period", AsyncMock(return_value=True))
    monkeypatch.setattr(zone.tou, "_note_floor_reached", MagicMock())
    asyncio.run(zone.tou.async_check())
    zone.status.refresh_plan_cards.assert_called_once()
    zone.tou.async_check_period.side_effect = RuntimeError("broken")
    with caplog.at_level(logging.DEBUG, logger=PART):
        asyncio.run(zone.tou.async_check())
    assert "TOU period check failed" in caplog.text
    zone.tou.async_check_period.reset_mock()
    zone._suppress_during_startup_coalescing.return_value = True
    asyncio.run(zone.tou.async_check())
    zone._current_classification = None
    asyncio.run(zone.tou.async_check())
    zone.tou.async_check_period.assert_not_awaited()


# ── timers ───────────────────────────────────────────────────────────────────────────────────────────────────────
def test_the_edge_timer_is_armed_once_fires_and_goes_with_the_schedule(zone, monkeypatch):
    cancel = MagicMock()
    with patch(f"{COORD}.async_call_later", return_value=cancel) as later:
        zone.tou._arm_edge(IN_WINDOW)
        zone.tou._arm_edge(IN_WINDOW)  # the same edge: not armed again
        assert later.call_count == 1
        later.call_args.args[2](IN_WINDOW)  # the period's end
        assert zone.tou._edge_at is None and zone._spawn.call_args.kwargs == {"background": True}
        cancel.assert_not_called()
        zone.tou._arm_edge(IN_WINDOW)
        monkeypatch.setattr(f"{PART}.peak_edges", _broken)
        zone.tou._arm_edge(IN_WINDOW)  # no edge can be read: no timer; the five-minute check ends the period
        cancel.assert_called_once()
        monkeypatch.setattr(f"{PART}.peak_edges", lambda *_a: (IN_WINDOW,))
        zone.tou._arm_edge(IN_WINDOW)  # due this very moment
        assert later.call_count == 2 and zone.tou._edge_at is None


def test_the_home_bank_timer_fires_in_the_background_and_a_clock_mix_leaves_it_to_the_cycle(zone):
    with patch(f"{COORD}.async_call_later", return_value=MagicMock()) as later:
        zone.tou._arm_home_end(_bank(START.replace(tzinfo=UTC)), False, IN_WINDOW)
        later.assert_not_called()
        zone.tou._arm_home_end(_bank(), False, START - timedelta(minutes=10))
        later.call_args.args[2](START)
    assert zone.tou._home_end_key is None and zone._spawn.call_args.kwargs == {"background": True}


@pytest.mark.parametrize("mode", [OCCUPANCY_AWAY, OCCUPANCY_VACATION])
def test_the_away_bank_ends_on_time(zone, mode):
    zone._occupancy_mode = mode
    zone.tou._phase = _bank(expansion_f=2.0, window_end=START + timedelta(hours=5))
    del zone.tou._sync_away  # the real step, stubbed by ``_coord``
    before = START - timedelta(minutes=10)
    cancel = MagicMock()
    fired = MagicMock()
    with (
        patch(f"{PART}.dt_util.now", return_value=before),
        patch(f"{COORD}.async_call_later", return_value=cancel) as later,
        patch.object(zone.tou, "_fire_away_start", fired),
    ):
        zone.tou._sync_away()
        zone.tou._sync_away()  # the same start: not armed again
        assert later.call_count == 1 and later.call_args.args[1] == 600.0
        later.call_args.args[2](START)
        fired.assert_called_once_with(mode)
        assert zone.tou._away_start_at is None
        zone.tou._sync_away()
        zone.tou.stop()
        cancel.assert_called_once()
        zone.tou._phase = _bank(before)  # its period starts this instant: the regular cycle ends the bank
        zone.tou._sync_away()
        assert later.call_count == 2


# ── the bank on the thermostat ───────────────────────────────────────────────────────────────────────────────────
def test_whether_the_bank_is_held_is_judged_without_the_engines_help(zone):
    state = SimpleNamespace(state="heat", attributes={"temperature": 72.0})
    zone.config["climate_entity"] = "climate.t"
    zone.hass.states.get = MagicMock(side_effect=lambda _e: state)
    zone._control_climate_entity = lambda: "climate.t"
    engine = zone.automation_engine
    engine.steering.commanded_setpoint_for = _broken
    assert zone.tou._holds_bank(_bank()) is True
    engine.steering.commanded_setpoint_for = lambda _t, _m: 69.0  # the sensor loop holds an adjustment of -3
    state.attributes["temperature"] = 69.0
    assert zone.tou._holds_bank(_bank()) is True
    state.attributes["temperature"] = 66.0
    assert zone.tou._holds_bank(_bank()) is False
    assert zone.tou._holds_bank(_bank(target=None)) is False


def test_a_window_whose_clock_does_not_match_is_treated_as_over(zone):
    before = START - timedelta(minutes=30)
    assert zone.tou._bank_push(_bank(), False, before) == (START, "heat")
    gap = _bank(phase=TOUPhase.NONE)
    assert zone.tou._bank_push(gap, False, before) == (START, "heat")
    assert zone.tou._bank_push(gap, False, before.replace(tzinfo=UTC)) == (None, None)


def test_the_saved_arrival_survives_a_restart(zone):
    assert zone.tou.save() == {}  # nothing to remember: nothing is stored
    zone.tou.left()
    zone.tou.arrived(IN_WINDOW.replace(tzinfo=UTC))
    saved = zone.tou.save()
    assert list(saved) == ["peak_arrival"]
    again = _coord("heat", LOWER)
    again.tou.load(saved)
    assert again.tou.save() == saved
    again.tou.left()
    assert again.tou.save() != saved
