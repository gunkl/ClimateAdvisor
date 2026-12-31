"""Issue #1587 step 4: the engine side of the blower balancing tests.

Occupant story: a blower test turns the forced-air thermostat's blower on for 15 minutes while the home is away. The
engine sends that fan-only command (never in observe-only, never without a fan mode that turns the blower back off),
treats the running blower as Climate Advisor's own (not an occupant's fan), and counts the test's minutes toward Fan
Minimum Runtime: the hour's minimum-runtime run waits while a test runs, is skipped when tests already ran long enough
in the last hour, and is shortened by test minutes otherwise.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from custom_components.climate_advisor.const import (
    CONF_FAN_MIN_RUNTIME_PER_HOUR,
    CONF_FAN_MODE,
    FAN_MODE_DISABLED,
    FAN_MODE_HVAC,
)
from tests.test_fan_control import _PATCH_CALL_LATER, _make_automation_engine

NOW = datetime(2026, 1, 15, 12, 0, tzinfo=UTC)
_NOW_PATH = "custom_components.climate_advisor.automation.dt_util.now"


def _engine(fan_mode: str = FAN_MODE_HVAC, minutes: int = 10):
    return _make_automation_engine({CONF_FAN_MODE: fan_mode, CONF_FAN_MIN_RUNTIME_PER_HOUR: minutes})


def _fan_calls(engine) -> list[dict]:
    return [c.args[2] for c in engine.hass.services.async_call.call_args_list if c.args[1] == "set_fan_mode"]


def test_trial_minutes_of_the_last_hour_are_credited():
    engine = _engine()
    assert engine.fan_owner.blower_trial_credit_s(NOW) == 0.0
    engine.fan_owner.note_blower_trial_run(NOW, NOW)  # nothing ran
    engine.fan_owner.note_blower_trial_run(
        NOW - timedelta(minutes=70), NOW - timedelta(minutes=55)
    )  # 5 min inside the hour
    engine.fan_owner.note_blower_trial_run(NOW - timedelta(minutes=20), NOW - timedelta(minutes=5))  # 15 min
    assert engine.fan_owner.blower_trial_credit_s(NOW) == 20 * 60
    for i in range(20):
        engine.fan_owner.note_blower_trial_run(
            NOW - timedelta(days=2, minutes=i + 1), NOW - timedelta(days=2, minutes=i)
        )
    assert len(engine.fan_owner._blower_trial_spans) == 12


def test_the_test_blower_is_climate_advisors_own_only_where_the_blower_is_the_fan():
    engine = _engine()
    assert engine.fan_owner.ca_circulation_owns_blower() is False
    engine.fan_owner.set_blower_trial_state(running=True)
    assert engine.fan_owner.ca_circulation_owns_blower() is True
    engine.fan_owner.set_blower_trial_state(running=False)
    assert engine.fan_owner.ca_circulation_owns_blower() is False
    other = _engine(FAN_MODE_DISABLED)
    other.fan_owner.set_blower_trial_state(running=True)
    assert other.fan_owner.ca_circulation_owns_blower() is False


def test_command_turns_the_blower_on_and_back_to_auto():
    engine = _engine()
    with patch(_NOW_PATH, return_value=NOW):
        assert asyncio.run(engine.fan_owner.command_blower_trial("climate.thermostat", True)) is True
        assert asyncio.run(engine.fan_owner.command_blower_trial("climate.thermostat", False)) is True
    assert [c["fan_mode"] for c in _fan_calls(engine)] == ["on", "auto"]
    assert engine.fan_owner.command_time == NOW  # the echo is Climate Advisor's own


def test_command_refused_in_observe_only_or_without_usable_fan_modes(caplog):
    caplog.set_level("INFO")
    engine = _engine()
    engine.dry_run = True
    assert asyncio.run(engine.fan_owner.command_blower_trial("climate.thermostat", True)) is False
    assert "[DRY RUN] Would set the blower" in caplog.text
    engine = _engine()
    only_on = MagicMock()
    only_on.attributes = {"fan_modes": ["on"]}
    engine.hass.states.get.return_value = only_on
    assert asyncio.run(engine.fan_owner.command_blower_trial("climate.thermostat", True)) is False
    engine.hass.states.get.return_value = None
    assert asyncio.run(engine.fan_owner.command_blower_trial("climate.thermostat", False)) is False
    assert _fan_calls(engine) == []


def test_min_runtime_waits_while_a_test_runs():
    engine = _engine()
    engine.fan_owner.set_blower_trial_state(running=True)
    with patch(_PATCH_CALL_LATER, return_value=MagicMock()) as later:
        asyncio.run(engine.fan_owner._cycle_on())
    engine.hass.services.async_call.assert_not_called()
    assert engine.fan_owner.min_runtime_active is False
    assert [c.args[1] for c in later.call_args_list] == [300]


def test_min_runtime_skipped_when_tests_already_ran_long_enough(caplog):
    caplog.set_level("INFO")
    engine = _engine()
    engine.fan_owner.note_blower_trial_run(NOW - timedelta(minutes=30), NOW - timedelta(minutes=15))
    with patch(_NOW_PATH, return_value=NOW), patch(_PATCH_CALL_LATER, return_value=MagicMock()) as later:
        asyncio.run(engine.fan_owner._cycle_on())
        engine.hass.services.async_call.assert_not_called()
        assert [c.args[1] for c in later.call_args_list] == [3600.0]
        # the retry callback starts the next check
        callback = later.call_args_list[0].args[2]
        engine._spawn_whf_task = MagicMock(side_effect=lambda coro: coro.close())
        callback(NOW)
        engine._spawn_whf_task.assert_called_once()
    assert "satisfied by blower tests" in caplog.text


def test_min_runtime_shortened_by_test_minutes(caplog):
    caplog.set_level("INFO")
    engine = _engine(minutes=20)
    engine.fan_owner.note_blower_trial_run(NOW - timedelta(minutes=30), NOW - timedelta(minutes=20))  # 10 of 20 minutes
    with patch(_NOW_PATH, return_value=NOW), patch(_PATCH_CALL_LATER, return_value=MagicMock()) as later:
        asyncio.run(engine.fan_owner._cycle_on())
    engine.hass.services.async_call.assert_called()
    assert engine.fan_owner.min_runtime_active is True
    delays = [c.args[1] for c in later.call_args_list]
    assert 600 in delays and 1200 not in delays
    assert "shortened by blower tests" in caplog.text


def test_min_runtime_never_shorter_than_the_toggle_floor():
    engine = _engine(minutes=10)
    engine.fan_owner.note_blower_trial_run(NOW - timedelta(minutes=12), NOW - timedelta(minutes=4))  # 8 of 10 minutes
    with patch(_NOW_PATH, return_value=NOW), patch(_PATCH_CALL_LATER, return_value=MagicMock()) as later:
        asyncio.run(engine.fan_owner._cycle_on())
    delays = [c.args[1] for c in later.call_args_list]
    assert 300.0 in delays and 600 not in delays
