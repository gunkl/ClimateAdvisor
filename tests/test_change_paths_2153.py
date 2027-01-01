"""Paths of a person's change, the overnight pre-cool, doors and windows, and home and away that no other test and no
scenario reached (Issue #2153). Written against the code before it moved out of the coordinator."""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, time, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.util import dt as dt_util

from custom_components.climate_advisor import pre_cool
from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator
from custom_components.climate_advisor.manual_changes_live import ThermostatChange

NOW = datetime(2026, 7, 11, 14, 0, tzinfo=UTC)
WINDOW = "binary_sensor.window"
HOME = "input_boolean.home"


def _close(coro: Any) -> None:
    coro.close()


def _coord(**config: Any) -> ClimateAdvisorCoordinator:
    coord = object.__new__(ClimateAdvisorCoordinator)
    coord.hass = MagicMock()
    coord.hass.async_create_task = MagicMock(side_effect=_close)
    coord.config = {"climate_entity": "climate.t", **config}
    coord.automation_engine = MagicMock()
    coord._emit_event = MagicMock()
    coord._async_save_state = AsyncMock()
    coord.async_request_refresh = AsyncMock()
    coord._occupancy_mode = "home"
    return coord


@pytest.fixture
def timers(monkeypatch) -> list[MagicMock]:
    """The cancel function of every timer that was armed."""
    made: list[MagicMock] = []

    def _later(_hass: Any, _delay: float, _callback: Any) -> MagicMock:
        made.append(MagicMock())
        return made[-1]

    monkeypatch.setattr("custom_components.climate_advisor.coordinator.async_call_later", _later)
    return made


def _state(value: str, **attributes: Any) -> SimpleNamespace:
    return SimpleNamespace(state=value, attributes=attributes, last_changed=NOW)


# ---- a person's change that landed during a command ----


def test_a_change_to_fan_only_during_a_command_is_not_judged_again(timers) -> None:
    coord = _coord()
    event = SimpleNamespace(context=None)
    coord.manual_changes._note_dropped_change(event, _state("cool"), _state("fan_only"), ["state"])
    assert timers == [] and coord.manual_changes._dropped_change is None


def test_two_dropped_changes_are_judged_once_against_the_first_value(timers) -> None:
    coord = _coord()
    note = coord.manual_changes._note_dropped_change
    event = SimpleNamespace(context="c")
    note(event, _state("cool", temperature=74), _state("cool", temperature=72), ["temperature"])
    note(event, _state("cool", temperature=72), _state("cool", temperature=70), ["temperature"])
    assert len(timers) == 2 and timers[0].call_count == 1 and timers[1].call_count == 0
    assert coord.manual_changes._dropped_change == {
        "before": {"temperature": 74},
        "after": {"temperature": 70},
        "context": "c",
        "attempt": 1,
    }


def test_a_dropped_change_that_no_longer_shows_is_let_go(timers) -> None:
    coord = _coord()
    coord._control_climate_entity = lambda: "climate.t"
    coord._async_thermostat_changed = AsyncMock()
    event = SimpleNamespace(context=None)
    old, new = _state("cool", temperature=74), _state("cool", temperature=72)
    coord.manual_changes._note_dropped_change(event, old, new, ["temperature"])
    coord.hass.states.get.return_value = _state("cool", temperature=76)
    asyncio.run(coord.manual_changes._async_recheck_dropped_change())
    coord._async_thermostat_changed.assert_not_awaited()
    assert coord.manual_changes._dropped_change is None


def test_a_setpoint_the_thermostat_restores_with_its_fan_off_is_sent_again() -> None:
    coord = _coord()
    engine = coord.automation_engine
    engine._last_commanded_hvac_mode = engine._last_commanded_hvac_time = None
    engine._temp_command_pending = engine._hvac_command_pending = engine.fan_owner.command_pending = False
    sent = coord._async_reassert_setpoint_after_fan_off = MagicMock(return_value=MagicMock())
    old, new = _state("cool", temperature=74), _state("cool", temperature=72)
    change = ThermostatChange(SimpleNamespace(context=None), old, new, None, None, False, False)
    judged = asyncio.run(
        coord.manual_changes.async_judge_setpoint_change(change, fan_turned_off=True, mode_override=False)
    )
    assert judged is False and sent.call_count == 1
    engine.handle_manual_override.assert_not_called()


# ---- the overnight pre-cool ----


def _trigger(classification: Any, now: datetime, modifier: float | None, **config: Any) -> datetime | None:
    with patch.object(pre_cool, "resolve_pre_cool_modifier_for_night", return_value=modifier):
        return pre_cool._compute_pre_cool_trigger_time_pure(classification, {"sleep_cool": 78, **config}, now)


def test_a_pre_cool_that_would_not_cool_lower_is_not_planned() -> None:
    day = SimpleNamespace(window_close_time=None)
    assert _trigger(day, NOW, 0.0) is None
    assert _trigger(day, NOW, -3.0) is not None


@pytest.mark.tz_sensitive  # Issue #2160: the windows close by the household's clock
def test_windows_that_close_at_night_start_no_pre_cool_on_a_night_that_needs_none() -> None:
    day = SimpleNamespace(window_close_time=time(23, 30))
    now = datetime(2026, 7, 11, 14, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)
    assert _trigger(day, now, None) is None
    # half an hour after the windows close
    assert _trigger(day, now, -3.0) == datetime(2026, 7, 12, 0, 0, tzinfo=dt_util.DEFAULT_TIME_ZONE)


class _Nights:
    """A schedule whose nights run from 23:00 to 06:00, as far as it reaches."""

    def __init__(self, count: int) -> None:
        self._nights = [
            (datetime(2026, 7, 11 + n, 23, 0, tzinfo=UTC), datetime(2026, 7, 12 + n, 6, 0, tzinfo=UTC))
            for n in range(count)
        ]

    def night(self, at: datetime) -> tuple[datetime, datetime] | None:
        return next((n for n in self._nights if n[1] > at), None)


def test_an_awake_schedule_plans_the_pre_cool_by_the_coming_night() -> None:
    day = SimpleNamespace(window_close_time=None)
    late = datetime(2026, 7, 12, 3, 0, tzinfo=UTC)  # past tonight's start: the night after
    with patch.object(pre_cool, "sleep_plan", return_value=_Nights(2)):
        assert _trigger(day, NOW, -3.0) == datetime(2026, 7, 12, 2, 0, tzinfo=UTC)
        assert _trigger(day, late, -3.0) == datetime(2026, 7, 13, 2, 0, tzinfo=UTC)
    with patch.object(pre_cool, "sleep_plan", return_value=_Nights(1)):
        assert _trigger(day, late, -3.0) is None


# ---- doors and windows ----


def test_a_sensor_that_was_removed_is_forgotten() -> None:
    coord = _coord()
    coord.openings.last_readings.update({WINDOW: "open", "binary_sensor.gone": "open"})
    coord.openings.sensors = [WINDOW]
    coord.hass.states.get.return_value = _state("on")
    assert coord.openings.sync_readings() is True
    assert coord.openings.last_readings == {WINDOW: "open"}
    assert coord.openings.sync_readings() is False


@pytest.mark.parametrize(("opened", "pending"), [(5, True), (500, False), (None, False)])
def test_a_window_that_just_opened_waits_before_its_timer_exists(opened: int | None, pending: bool) -> None:
    coord = _coord(sensor_debounce_seconds=60)
    coord.openings.sensors = [WINDOW]
    state = _state("on")
    state.last_changed = None if opened is None else NOW - timedelta(seconds=opened)
    coord.hass.states.get.return_value = state
    with patch("custom_components.climate_advisor.coordinator.dt_util.now", return_value=NOW):
        assert coord.openings.delay_pending() is pending


def test_a_removed_sensor_or_a_second_open_report_starts_no_new_delay(timers) -> None:
    coord = _coord()
    coord.openings.sensors = [WINDOW]
    coord.watch.record_reading = MagicMock()
    coord.cycles.flags = MagicMock()
    asyncio.run(coord.openings._async_door_window_changed(SimpleNamespace(data={"entity_id": WINDOW})))
    coord.watch.record_reading.assert_not_called()
    coord.hass.states.get.return_value = _state("on")
    event = SimpleNamespace(data={"entity_id": WINDOW, "old_state": _state("off"), "new_state": _state("on")})
    asyncio.run(coord.openings._async_door_window_changed(event))
    asyncio.run(coord.openings._async_door_window_changed(event))
    assert len(timers) == 1 and list(coord.openings.open_timers) == [WINDOW]


# ---- home and away ----


def _leaving_house(**config: Any) -> ClimateAdvisorCoordinator:
    coord = _coord(home_toggle_entity=HOME, **config)
    coord.hass.states.get.return_value = _state("off")
    coord.day_record.record = None
    coord.sources = SimpleNamespace(router=None)
    coord.tou = MagicMock()
    coord.tou.relaxed_peak.return_value = None
    coord.arrival = MagicMock()
    coord.fireplace = MagicMock()
    coord.fireplace.everyone_left = AsyncMock()
    for name in ("sensor_health", "timeline", "chart", "status"):
        setattr(coord, name, MagicMock())
    return coord


def test_an_activity_row_that_fails_does_not_stop_the_away_delay(timers, caplog) -> None:
    coord = _leaving_house()
    coord._indoor_zone_title = lambda: "Home"
    coord._emit_event.side_effect = RuntimeError("no log")
    with caplog.at_level(logging.DEBUG, logger="custom_components.climate_advisor"):
        asyncio.run(coord.occupancy.apply_confirmed_change(HOME))
    assert "occupancy_mode_changed event failed" in caplog.text
    assert coord._occupancy_mode == "away" and len(timers) == 1 and coord.occupancy.away_ends is not None


def test_a_thermostat_let_go_by_the_occupancy_is_routed_again() -> None:
    coord = _leaving_house()
    coord.sources = SimpleNamespace(router=object(), async_reroute=AsyncMock())
    for name in ("handle_occupancy_away", "handle_occupancy_vacation", "handle_occupancy_home"):
        setattr(coord.automation_engine, name, AsyncMock())
    coord.automation_engine.sync_away_off_holds.side_effect = [True, False]
    asyncio.run(coord.occupancy.run_handler("vacation"))
    asyncio.run(coord.occupancy.run_handler("home"))
    coord.sources.async_reroute.assert_awaited_once_with("occupancy vacation")


def test_a_when_away_choice_taken_back_to_the_default_waits_for_the_next_absence() -> None:
    coord = _coord(away_strategy_main="off_all")
    coord.async_update_listeners = MagicMock()
    coord._zone_log_id = lambda: "Home"
    coord._spawn = MagicMock()
    assert coord.away_off.apply_choice({}) is True
    assert "away_strategy_main" not in coord.config
    coord._spawn.assert_not_called()  # somebody is home: nothing to plan again
    coord.async_update_listeners.assert_called_once_with()
    assert coord.away_off.apply_choice({}) is False


def test_a_failing_re_plan_of_the_when_away_choice_still_updates_status(caplog) -> None:
    coord = _leaving_house()
    coord.occupancy.run_handler = AsyncMock(side_effect=RuntimeError("engine"))
    with caplog.at_level(logging.WARNING, logger="custom_components.climate_advisor"):
        asyncio.run(coord.away_off.async_replan("away"))
    assert "When away: re-plan failed" in caplog.text
    coord.chart.add_occupancy_row.assert_called_once_with(None)
    coord.status.refresh_after_occupancy.assert_called_once_with()
