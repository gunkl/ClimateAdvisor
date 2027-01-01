"""Issue #2173: a command to an unavailable thermostat is not counted as sent, and the plan is applied on its return.

Occupant story: the thermostat drops out for a few minutes in the evening, just as Climate Advisor sends the bedtime
temperature. Home Assistant skips an unavailable entity without an error, so the command looked accepted, the log said
it was sent, and the home kept the old temperature until the 5-minute follow-up or, if that was lost too, the next
30-minute cycle. Now nothing is sent, nothing is recorded as sent, and the current plan is applied as soon as the
thermostat is back.

Real coordinator and engine on FakeHass (which drops a command to an unavailable climate entity, like Home Assistant).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from unittest.mock import MagicMock

import pytest

from custom_components.climate_advisor.hvac_command_result import HvacCommandResult
from tools.sim_harness.build_coordinator import build_headless_coordinator

NOW = datetime(2026, 12, 22, 19, 0, tzinfo=UTC)
THERMOSTAT = "climate.living_room"
ATTRS = {"current_temperature": 66.0, "hvac_modes": ["off", "heat"], "temperature": 68.0}


@pytest.fixture
def zone():
    coord, hass, scheduler, events = build_headless_coordinator(
        config={"fan_mode": "disabled"},
        climate_entity=THERMOSTAT,
        climate_state="heat",
        climate_attributes=dict(ATTRS),
        start_time=NOW,
        skip_startup_coalesce=True,
    )
    with scheduler.installed():
        scheduler.advance_by(1)
        refresh = MagicMock()
        coord.automation_engine._request_refresh_callback = refresh
        yield coord.automation_engine, hass, scheduler, events, refresh


def _sent(hass, start: int) -> list[str]:
    return [a["service"] for a in hass.action_log[start:] if a["domain"] == "climate"]


def _drop(hass, scheduler) -> None:
    # Home Assistant keeps the capability attributes (hvac_modes) of an unavailable entity
    hass.states.async_set(THERMOSTAT, "unavailable", {"hvac_modes": ATTRS["hvac_modes"]})
    scheduler.advance_by(1)


def _back(hass, scheduler, state: str = "heat") -> None:
    hass.states.async_set(THERMOSTAT, state, dict(ATTRS))
    scheduler.advance_by(1)


def _set_temperature(engine) -> HvacCommandResult:
    return asyncio.run(engine._set_temperature(64.0, reason="bedtime", mode="heat"))


def _set_off(engine) -> HvacCommandResult:
    return asyncio.run(engine._set_hvac_mode("off", reason="window open"))


@pytest.mark.parametrize("write", [_set_temperature, _set_off])
def test_nothing_is_sent_or_recorded_as_sent_while_unavailable(zone, write):
    engine, hass, scheduler, events, _ = zone
    _drop(hass, scheduler)
    n, m, seq = len(hass.action_log), len(events), engine._write_seq
    assert write(engine) is HvacCommandResult.FAILED
    assert _sent(hass, n) == []
    assert engine._hvac_write_record.result is HvacCommandResult.FAILED
    assert engine._write_seq == seq  # no read-back or retry was started for a command that never went out
    assert "thermostat_mode_set" not in [e[0] for e in events[m:]]


def test_an_open_failure_is_not_reported_as_recovered(zone):
    engine, hass, scheduler, events, _ = zone
    engine._note_hvac_command_failed("heat", RuntimeError("429"))
    _drop(hass, scheduler)
    m = len(events)
    _set_temperature(engine)
    assert "hvac_command_recovered" not in [e[0] for e in events[m:]]
    assert engine._hvac_cmd_fail_announced is not None


def test_the_plan_is_applied_once_when_the_thermostat_is_back(zone):
    engine, hass, scheduler, _, refresh = zone
    _drop(hass, scheduler)
    _set_temperature(engine)
    _set_temperature(engine)
    refresh.reset_mock()
    _back(hass, scheduler)
    refresh.assert_called_once_with()
    _drop(hass, scheduler)  # a later dropout with no command in it
    _back(hass, scheduler)
    refresh.assert_called_once_with()


def test_a_dropout_without_a_command_asks_for_nothing(zone):
    _, hass, scheduler, _, refresh = zone
    _drop(hass, scheduler)
    refresh.reset_mock()
    _back(hass, scheduler)
    refresh.assert_not_called()


def test_still_waiting_while_it_goes_from_unavailable_to_unavailable(zone):
    engine, hass, scheduler, _, refresh = zone
    _drop(hass, scheduler)
    _set_temperature(engine)
    refresh.reset_mock()
    hass.states.async_set(THERMOSTAT, "unavailable", {})
    scheduler.advance_by(1)
    refresh.assert_not_called()
    _back(hass, scheduler)
    refresh.assert_called_once_with()


def test_logged_once_per_outage(zone, caplog):
    engine, hass, scheduler, _, _ = zone
    with caplog.at_level(logging.DEBUG):
        for _ in range(2):
            _drop(hass, scheduler)
            _set_temperature(engine)
            _set_temperature(engine)
            _back(hass, scheduler)
    levels = [r.levelno for r in caplog.records if r.getMessage().startswith("Command not sent")]
    assert levels == [logging.WARNING, logging.DEBUG] * 2


@pytest.mark.parametrize("state", ["heat", "off", "unknown"])
def test_control_a_thermostat_that_can_be_reached_gets_the_command(zone, state):
    """``unknown`` is still delivered by Home Assistant (only ``unavailable`` is skipped)."""
    engine, hass, scheduler, _, _ = zone
    hass.states.async_set(THERMOSTAT, state, dict(ATTRS))
    scheduler.advance_by(1)
    n = len(hass.action_log)
    assert _set_temperature(engine) is HvacCommandResult.EXECUTED
    assert "set_temperature" in _sent(hass, n)


def test_control_observe_only_withholds_nothing(zone):
    engine, hass, scheduler, _, refresh = zone
    engine.dry_run = True
    _drop(hass, scheduler)
    assert _set_temperature(engine) is HvacCommandResult.DRY_RUN
    refresh.reset_mock()
    _back(hass, scheduler)
    refresh.assert_not_called()


def test_a_rejected_setpoint_is_not_nudged_while_unavailable(zone):
    """The 15-minute retry writes directly after a second rejection, so it asks too."""
    engine, hass, scheduler, events, _ = zone
    _set_temperature(engine)
    engine._setpoint_reject_streak = 1
    hass.states.async_set(THERMOSTAT, "heat", {**ATTRS, "temperature": 75.0})
    scheduler.advance_by(600)  # the read-back sees another value, and the retry is armed
    assert "setpoint_rejected" in [e[0] for e in events]
    _drop(hass, scheduler)
    n, m = len(hass.action_log), len(events)
    scheduler.advance_by(1200)
    assert "setpoint_nudge" not in [e[0] for e in events[m:]]
    assert _sent(hass, n) == []


def _drop_during_mode_switch(hass, engine, monkeypatch) -> None:
    """The mode switch lands, then the thermostat drops out before the setpoint is sent."""
    real = engine._call_climate

    async def call(service, data, label):
        result = await real(service, data, label)
        if service == "set_hvac_mode":
            hass.states.async_set(THERMOSTAT, "unavailable", {"hvac_modes": ATTRS["hvac_modes"]})
        return result

    monkeypatch.setattr(engine, "_call_climate", call)


def test_a_dropout_during_the_mode_switch_withholds_the_setpoint(zone, monkeypatch):
    engine, hass, scheduler, _, refresh = zone
    hass.states.async_set(THERMOSTAT, "off", dict(ATTRS))
    scheduler.advance_by(1)
    _drop_during_mode_switch(hass, engine, monkeypatch)
    n = len(hass.action_log)
    assert _set_temperature(engine) is HvacCommandResult.FAILED
    assert _sent(hass, n) == ["set_hvac_mode"]
    assert engine._hvac_write_record.result is HvacCommandResult.FAILED
    assert engine._temp_command_pending is False
    refresh.reset_mock()
    _back(hass, scheduler)
    refresh.assert_called_once_with()


def test_a_dropout_during_the_retry_mode_switch_withholds_the_nudge(zone, monkeypatch):
    engine, hass, scheduler, events, refresh = zone
    _set_temperature(engine)
    engine._setpoint_reject_streak = 1
    hass.states.async_set(THERMOSTAT, "heat", {**ATTRS, "temperature": 75.0})
    scheduler.advance_by(600)
    assert "setpoint_rejected" in [e[0] for e in events]
    # Off without an event: an occupant's Off would start an override, which ends the retry earlier
    hass.states.get(THERMOSTAT).state = "off"
    engine._mode_switch_marker = None
    _drop_during_mode_switch(hass, engine, monkeypatch)
    n = len(hass.action_log)
    scheduler.advance_by(600)
    assert _sent(hass, n) == ["set_hvac_mode"]
    refresh.reset_mock()
    _back(hass, scheduler)
    refresh.assert_called_once_with()
