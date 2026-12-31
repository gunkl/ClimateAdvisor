"""Tests for whole-house fan control (Issue #18 Phase 4, Issue #37, Issue #55).

Tests cover:
- _activate_fan: whole_house_fan, hvac_fan, both, disabled
- _deactivate_fan: whole_house_fan, hvac_fan, both, disabled
- switch domain detection (switch.attic_fan)
- dry_run mode skips all service calls
- fan activation integrates with economizer maintain phase
- fan deactivation integrates with economizer off
- Fan state tracking (_fan_active, _fan_on_since, runtime) (Issue #37)
- Fan override detection and handling (Issue #37)
- Fan behavior at transitions (bedtime, wakeup) (Issue #37)
- Fan state serialization (save/restore) (Issue #37)
- fan.status sub-states (Issue #55)
- ClimateAdvisorFanStatusSensor attributes fan_override_since + fan_running (Issue #55)
"""

from __future__ import annotations

import asyncio
import contextlib
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# Patch dt_util.now to return a real datetime (needed for isoformat() calls)
def _frozen_now_value():
    return datetime(2026, 3, 19, 14, 30, 0)


from custom_components.climate_advisor.automation import AutomationEngine, FanCommandResult  # noqa: E402
from custom_components.climate_advisor.classifier import DayClassification  # noqa: E402
from custom_components.climate_advisor.const import (  # noqa: E402
    ATTR_FAN_OVERRIDE_SINCE,
    ATTR_FAN_RUNNING,
    ATTR_FAN_RUNTIME,
    CONF_FAN_ENTITY,
    CONF_FAN_MIN_RUNTIME_PER_HOUR,
    CONF_FAN_MODE,
    CONF_HVAC_FAN_RESTRICT_MODE,
    DAY_TYPE_HOT,
    DAY_TYPE_MILD,
    FAN_MODE_BOTH,
    FAN_MODE_DISABLED,
    FAN_MODE_HVAC,
    FAN_MODE_WHOLE_HOUSE,
    HVAC_FAN_RESTRICT_COOL,
    HVAC_FAN_RESTRICT_HEAT,
)
from custom_components.climate_advisor.fan_owner import FanOwner, FanOwnerHost  # noqa: E402
from custom_components.climate_advisor.hvac_command_result import ComfortModeWrite  # noqa: E402
from custom_components.climate_advisor.nat_vent_exit import NatVentExitReason  # noqa: E402
from tests.helpers.fan_parts import attach_fan_parts  # noqa: E402

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _consume_coroutine(coro):
    """Close coroutine to prevent 'never awaited' warnings."""
    coro.close()


def _make_automation_engine(config_overrides: dict | None = None) -> AutomationEngine:
    """Create an AutomationEngine with mocked HA dependencies."""
    hass = MagicMock()
    hass.services = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.async_create_task = MagicMock(side_effect=_consume_coroutine)
    hass.states = MagicMock()
    # Issue #968: fan_mode_resolver reads the real fan_modes list from the climate
    # entity to pick a valid on/off value — default to the pre-#968 "on"/"auto"
    # vocabulary so every test that doesn't explicitly override hass.states.get
    # keeps its old, literal "on"/"auto" service-call assertions unchanged.
    _default_thermostat_state = MagicMock()
    _default_thermostat_state.attributes = {"fan_modes": ["auto", "on"]}
    hass.states.get.return_value = _default_thermostat_state

    config = {
        "comfort_heat": 70,
        "comfort_cool": 75,
        "setback_heat": 60,
        "setback_cool": 80,
        "notify_service": "notify.notify",
    }
    if config_overrides:
        config.update(config_overrides)

    engine = AutomationEngine(
        hass=hass,
        climate_entity="climate.thermostat",
        weather_entity="weather.forecast_home",
        door_window_sensors=["binary_sensor.front_door"],
        notify_service=config["notify_service"],
        config=config,
    )
    # Issue #1370: these tests are about fan commands, not indoor handling; Climate Advisor refuses every fan start
    # while indoor is unreadable (promise P5, tests/test_blind_fan_start_refusal_1370.py), so lift that one check.
    engine.fan_limits.fan_start_blind = lambda: False
    return engine


def _make_hot_classification() -> DayClassification:
    """Build a HOT DayClassification (bypasses __post_init__)."""
    c = object.__new__(DayClassification)
    c.day_type = DAY_TYPE_HOT
    c.trend_direction = "stable"
    c.trend_magnitude = 0.0
    c.today_high = 90.0
    c.today_low = 70.0
    c.tomorrow_high = 90.0
    c.tomorrow_low = 70.0
    c.hvac_mode = "cool"
    c.pre_condition = True
    c.pre_condition_target = -2.0
    c.windows_recommended = False
    c.window_open_time = None
    c.window_close_time = None
    c.setback_modifier = 0.0
    c.window_opportunity_morning = False
    c.window_opportunity_evening = False
    return c


def _make_heat_classification() -> DayClassification:
    """Build a MILD/heat DayClassification (bypasses __post_init__)."""
    c = object.__new__(DayClassification)
    c.day_type = DAY_TYPE_MILD
    c.trend_direction = "stable"
    c.trend_magnitude = 0.0
    c.today_high = 65.0
    c.today_low = 50.0
    c.tomorrow_high = 65.0
    c.tomorrow_low = 50.0
    c.hvac_mode = "heat"
    c.pre_condition = False
    c.pre_condition_target = 0.0
    c.windows_recommended = False
    c.window_open_time = None
    c.window_close_time = None
    c.setback_modifier = 0.0
    c.window_opportunity_morning = False
    c.window_opportunity_evening = False
    return c


def _get_service_calls(engine, domain: str, service: str) -> list:
    """Extract calls matching a specific domain and service."""
    return [c for c in engine.hass.services.async_call.call_args_list if c[0][0] == domain and c[0][1] == service]


# ---------------------------------------------------------------------------
# _activate_fan tests
# ---------------------------------------------------------------------------


class TestActivateFan:
    """Tests for _activate_fan."""

    def test_activate_whole_house_fan(self):
        """fan_mode=whole_house_fan, fan_entity=fan.attic → calls fan.turn_on."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )

        asyncio.run(engine.fan_owner.activate(reason="test"))

        calls = _get_service_calls(engine, "fan", "turn_on")
        assert len(calls) == 1
        assert calls[0][0][2]["entity_id"] == "fan.attic"
        # Should NOT call HVAC fan mode
        hvac_fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(hvac_fan_calls) == 0

    def test_activate_hvac_fan(self):
        """fan_mode=hvac_fan → calls climate.set_fan_mode with 'on'."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})

        asyncio.run(engine.fan_owner.activate(reason="test"))

        calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(calls) == 1
        assert calls[0][0][2]["fan_mode"] == "on"
        assert calls[0][0][2]["entity_id"] == "climate.thermostat"

    def test_activate_hvac_fan_named_speed_vocabulary(self):
        """Issue #893/#968: a thermostat with no literal 'on' (fan_modes=[auto,low,medium,
        high]) must get the highest named speed tier commanded, not a hardcoded 'on' the
        entity would silently reject. This is the scenario that produced #893's repeating
        grace-period churn — this test would FAIL if the fan_mode_resolver fix were
        reverted (the old code unconditionally sent 'on', not 'high')."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        named_speed_state = MagicMock()
        named_speed_state.attributes = {"fan_modes": ["auto", "low", "medium", "high"]}
        engine.hass.states.get = MagicMock(return_value=named_speed_state)

        asyncio.run(engine.fan_owner.activate(reason="test"))

        calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(calls) == 1
        assert calls[0][0][2]["fan_mode"] == "high"

    def test_deactivate_hvac_fan_named_speed_vocabulary(self):
        """Off-direction mirror of the above: must resolve to 'auto', not a hardcoded
        value the entity's real fan_modes list may not contain."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        engine.fan_owner.active = True
        named_speed_state = MagicMock()
        named_speed_state.attributes = {"fan_modes": ["auto", "low", "medium", "high"]}
        engine.hass.states.get = MagicMock(return_value=named_speed_state)

        asyncio.run(engine.fan_owner.deactivate(reason="test"))

        calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(calls) == 1
        assert calls[0][0][2]["fan_mode"] == "auto"

    def test_activate_hvac_fan_no_valid_value_skips_command(self):
        """Issue #968: when fan_modes has no 'on' and no named speed tier at all, CA must
        skip the command (and log an error) rather than send an arbitrary/invalid value."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        empty_state = MagicMock()
        empty_state.attributes = {"fan_modes": []}
        engine.hass.states.get = MagicMock(return_value=empty_state)

        asyncio.run(engine.fan_owner.activate(reason="test"))

        calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(calls) == 0

    def test_no_on_fan_mode_logs_error_once_per_cause_then_debug_and_rearms(self, caplog):
        """Issue #1205 (C-a): the economizer retries about twice an hour, so an unchanged "no 'on' fan_mode" cause is
        an ERROR once and DEBUG after that. A different cause (other fan_modes) logs ERROR again, and so does the same
        cause after a successful command re-armed it."""
        import logging

        caplog.set_level(logging.DEBUG, logger="custom_components.climate_advisor")
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        state = MagicMock()
        state.attributes = {"fan_modes": ["auto"]}
        engine.hass.states.get = MagicMock(return_value=state)

        def refusals() -> list[str]:
            return [r.levelname for r in caplog.records if "Cannot activate HVAC fan" in r.getMessage()]

        for _ in range(4):
            asyncio.run(engine.fan_owner.activate(reason="economizer maintain"))
        assert refusals() == ["ERROR", "DEBUG", "DEBUG", "DEBUG"]

        state.attributes = {"fan_modes": ["auto", "diffuse"]}  # a different cause
        asyncio.run(engine.fan_owner.activate(reason="economizer maintain"))
        assert refusals()[-1] == "ERROR"

        state.attributes = {"fan_modes": ["auto", "on"]}  # the thermostat now works: success re-arms the ERROR
        engine.fan_owner.command_time = None
        engine.fan_owner.fan_toggle_command_time = None
        asyncio.run(engine.fan_owner.activate(reason="economizer maintain"))
        assert len(_get_service_calls(engine, "climate", "set_fan_mode")) == 1
        asyncio.run(engine.fan_owner.deactivate(reason="test"))
        state.attributes = {"fan_modes": ["auto", "diffuse"]}
        asyncio.run(engine.fan_owner.activate(reason="economizer maintain"))
        assert refusals()[-1] == "ERROR"

    def test_activate_both_fans(self):
        """fan_mode=both → calls fan.turn_on, suppresses HVAC, then sets fan_mode 'on'.

        Fix C (Issue #277): FAN_MODE_BOTH includes a whole-house fan, so HVAC is
        suppressed to 'off' first (which asserts fan_mode='auto'), then the HVAC
        fan-only mode is activated (fan_mode='on').  Two set_fan_mode calls total:
        1. 'auto'  — asserted by _set_hvac_mode('off') fan-assertion guard
        2. 'on'    — activated by the FAN_MODE_HVAC branch in _activate_fan
        """
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_BOTH,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )

        asyncio.run(engine.fan_owner.activate(reason="test"))

        fan_calls = _get_service_calls(engine, "fan", "turn_on")
        assert len(fan_calls) == 1
        assert fan_calls[0][0][2]["entity_id"] == "fan.attic"

        hvac_fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        # Two calls: 'auto' (from HVAC-off fan assertion) then 'on' (from fan-only activation)
        assert len(hvac_fan_calls) == 2, f"Expected 2 set_fan_mode calls; got {hvac_fan_calls}"
        assert hvac_fan_calls[0][0][2]["fan_mode"] == "auto"
        assert hvac_fan_calls[1][0][2]["fan_mode"] == "on"

    def test_fan_disabled_skips_all_activate(self):
        """fan_mode=disabled → no service calls on activate."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_DISABLED})

        asyncio.run(engine.fan_owner.activate(reason="test"))

        engine.hass.services.async_call.assert_not_called()

    def test_fan_disabled_by_default_skips_all(self):
        """No fan_mode in config → defaults to disabled, no service calls."""
        engine = _make_automation_engine()  # no fan config at all

        asyncio.run(engine.fan_owner.activate(reason="test"))

        engine.hass.services.async_call.assert_not_called()


# ---------------------------------------------------------------------------
# hvac_fan_restrict_mode tests (Issue #835)
# ---------------------------------------------------------------------------


def _thermostat_state(mode: str):
    """Minimal state stub with the `.state` attribute the guard reads, plus a
    default fan_modes list (Issue #968) so fan_mode_resolver resolves "on"/"auto"
    exactly as it did before the fan_mode vocabulary fix.
    """
    state = MagicMock()
    state.state = mode
    state.attributes = {"fan_modes": ["auto", "on"]}
    return state


class TestHvacFanRestriction:
    """Tests for the heat/cool/both hvac_fan_restrict_mode guard (Issue #835)."""

    def test_restrict_both_default_unrestricted(self):
        """No restriction configured (default) → HVAC fan activates as before."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        engine.hass.states.get = MagicMock(return_value=_thermostat_state("cool"))

        result = asyncio.run(engine.fan_owner.activate(reason="test"))

        assert result == FanCommandResult.EXECUTED
        calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(calls) == 1
        assert calls[0][0][2]["fan_mode"] == "on"

    def test_restrict_heat_blocked_while_currently_cooling(self):
        """restrict=heat, hvac_mode=cool → HVAC fan does not activate."""
        engine = _make_automation_engine(
            {CONF_FAN_MODE: FAN_MODE_HVAC, CONF_HVAC_FAN_RESTRICT_MODE: HVAC_FAN_RESTRICT_HEAT}
        )
        engine.hass.states.get = MagicMock(return_value=_thermostat_state("cool"))

        result = asyncio.run(engine.fan_owner.activate(reason="test"))

        assert result == FanCommandResult.SUPPRESSED
        assert len(_get_service_calls(engine, "climate", "set_fan_mode")) == 0
        assert engine.fan_owner.active is False

    def test_restrict_heat_blocked_recent_cooling_within_2h(self):
        """restrict=heat, hvac off, cooled 30 min ago → blocked.

        The module-level ``dt_util.now`` patch at the top of this file doesn't reach
        automation.py's ``dt_util`` symbol (a known mock-harness limitation: importing
        a submodule through a MagicMock parent binds an auto-generated child mock, not
        the real sys.modules entry — see TestReconcileFanDriftIntegration's identical
        explicit-patch usage elsewhere in this file), so time-relative assertions patch
        it explicitly.
        """
        engine = _make_automation_engine(
            {CONF_FAN_MODE: FAN_MODE_HVAC, CONF_HVAC_FAN_RESTRICT_MODE: HVAC_FAN_RESTRICT_HEAT}
        )
        engine.hass.states.get = MagicMock(return_value=_thermostat_state("off"))
        _now = datetime(2026, 3, 19, 14, 30, 0)
        engine.heat_or_cool._last_hvac_cooling_active = (_now - timedelta(minutes=30)).isoformat()

        with patch("custom_components.climate_advisor.automation.dt_util.now", return_value=_now):
            result = asyncio.run(engine.fan_owner.activate(reason="test"))

        assert result == FanCommandResult.SUPPRESSED
        assert len(_get_service_calls(engine, "climate", "set_fan_mode")) == 0

    def test_restrict_heat_allowed_cooling_over_2h_ago(self):
        """restrict=heat, hvac off, cooled 3 hours ago → allowed (outside 2h window)."""
        engine = _make_automation_engine(
            {CONF_FAN_MODE: FAN_MODE_HVAC, CONF_HVAC_FAN_RESTRICT_MODE: HVAC_FAN_RESTRICT_HEAT}
        )
        engine.hass.states.get = MagicMock(return_value=_thermostat_state("off"))
        _now = datetime(2026, 3, 19, 14, 30, 0)
        engine.heat_or_cool._last_hvac_cooling_active = (_now - timedelta(hours=3)).isoformat()

        with patch("custom_components.climate_advisor.automation.dt_util.now", return_value=_now):
            result = asyncio.run(engine.fan_owner.activate(reason="test"))

        assert result == FanCommandResult.EXECUTED
        assert len(_get_service_calls(engine, "climate", "set_fan_mode")) == 1

    def test_restrict_heat_allowed_no_cooling_history(self):
        """restrict=heat, hvac off, no recorded cooling ever → allowed."""
        engine = _make_automation_engine(
            {CONF_FAN_MODE: FAN_MODE_HVAC, CONF_HVAC_FAN_RESTRICT_MODE: HVAC_FAN_RESTRICT_HEAT}
        )
        engine.hass.states.get = MagicMock(return_value=_thermostat_state("off"))
        assert engine.heat_or_cool._last_hvac_cooling_active is None

        result = asyncio.run(engine.fan_owner.activate(reason="test"))

        assert result == FanCommandResult.EXECUTED

    def test_restrict_heat_allowed_while_heating(self):
        """restrict=heat, hvac_mode=heat → allowed."""
        engine = _make_automation_engine(
            {CONF_FAN_MODE: FAN_MODE_HVAC, CONF_HVAC_FAN_RESTRICT_MODE: HVAC_FAN_RESTRICT_HEAT}
        )
        engine.hass.states.get = MagicMock(return_value=_thermostat_state("heat"))

        result = asyncio.run(engine.fan_owner.activate(reason="test"))

        assert result == FanCommandResult.EXECUTED

    def test_restrict_cool_blocked_while_currently_heating(self):
        """restrict=cool, hvac_mode=heat → HVAC fan does not activate (symmetric case)."""
        engine = _make_automation_engine(
            {CONF_FAN_MODE: FAN_MODE_HVAC, CONF_HVAC_FAN_RESTRICT_MODE: HVAC_FAN_RESTRICT_COOL}
        )
        engine.hass.states.get = MagicMock(return_value=_thermostat_state("heat"))

        result = asyncio.run(engine.fan_owner.activate(reason="test"))

        assert result == FanCommandResult.SUPPRESSED

    def test_restrict_cool_blocked_recent_heating_within_2h(self):
        """restrict=cool, hvac off, heated 30 min ago → blocked (symmetric case)."""
        engine = _make_automation_engine(
            {CONF_FAN_MODE: FAN_MODE_HVAC, CONF_HVAC_FAN_RESTRICT_MODE: HVAC_FAN_RESTRICT_COOL}
        )
        engine.hass.states.get = MagicMock(return_value=_thermostat_state("off"))
        _now = datetime(2026, 3, 19, 14, 30, 0)
        engine.heat_or_cool._last_hvac_heating_active = (_now - timedelta(minutes=30)).isoformat()

        with patch("custom_components.climate_advisor.automation.dt_util.now", return_value=_now):
            result = asyncio.run(engine.fan_owner.activate(reason="test"))

        assert result == FanCommandResult.SUPPRESSED

    def test_restrict_cool_allowed_while_cooling(self):
        """restrict=cool, hvac_mode=cool → allowed (symmetric case)."""
        engine = _make_automation_engine(
            {CONF_FAN_MODE: FAN_MODE_HVAC, CONF_HVAC_FAN_RESTRICT_MODE: HVAC_FAN_RESTRICT_COOL}
        )
        engine.hass.states.get = MagicMock(return_value=_thermostat_state("cool"))

        result = asyncio.run(engine.fan_owner.activate(reason="test"))

        assert result == FanCommandResult.EXECUTED

    def test_restrict_heat_both_fan_mode_whf_still_activates(self):
        """fan_mode=both, restrict=heat, currently cooling → WHF leg still activates,
        HVAC leg is suppressed; overall result is EXECUTED (something did activate)."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_BOTH,
                CONF_FAN_ENTITY: "fan.attic",
                CONF_HVAC_FAN_RESTRICT_MODE: HVAC_FAN_RESTRICT_HEAT,
            }
        )
        engine.hass.states.get = MagicMock(return_value=_thermostat_state("cool"))

        result = asyncio.run(engine.fan_owner.activate(reason="test"))

        assert result == FanCommandResult.EXECUTED
        whf_calls = _get_service_calls(engine, "fan", "turn_on")
        assert len(whf_calls) == 1
        # No 'on' fan_mode call — only 'auto' from the HVAC-suppression-for-WHF branch.
        hvac_fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert all(c[0][2]["fan_mode"] != "on" for c in hvac_fan_calls)
        assert engine.fan_owner.active is True

    def test_serializable_state_round_trip(self):
        """last_hvac_heating_active/last_hvac_cooling_active persist across restart."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        engine.heat_or_cool._last_hvac_heating_active = "2026-03-19T10:00:00"
        engine.heat_or_cool._last_hvac_cooling_active = "2026-03-19T12:00:00"

        state = engine.get_serializable_state()
        assert state["last_hvac_heating_active"] == "2026-03-19T10:00:00"
        assert state["last_hvac_cooling_active"] == "2026-03-19T12:00:00"

        restored = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        restored.restore_state(state)
        assert restored.heat_or_cool._last_hvac_heating_active == "2026-03-19T10:00:00"
        assert restored.heat_or_cool._last_hvac_cooling_active == "2026-03-19T12:00:00"


# ---------------------------------------------------------------------------
# _deactivate_fan tests
# ---------------------------------------------------------------------------


class TestDeactivateFan:
    """Tests for _deactivate_fan."""

    def test_deactivate_whole_house_fan(self):
        """fan_mode=whole_house_fan, fan_entity=fan.attic → calls fan.turn_off."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )
        # Fix 1c idempotency guard: _deactivate_fan() is now a no-op unless
        # _fan_active is already True (mirrors _activate_fan()'s equivalent guard).
        engine.fan_owner.active = True

        asyncio.run(engine.fan_owner.deactivate(reason="test"))

        calls = _get_service_calls(engine, "fan", "turn_off")
        assert len(calls) == 1
        assert calls[0][0][2]["entity_id"] == "fan.attic"
        # Should NOT call HVAC fan mode
        hvac_fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(hvac_fan_calls) == 0

    def test_deactivate_hvac_fan(self):
        """fan_mode=hvac_fan → calls climate.set_fan_mode with 'auto'."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        # Fix 1c idempotency guard requires _fan_active=True before deactivate is real.
        engine.fan_owner.active = True

        asyncio.run(engine.fan_owner.deactivate(reason="test"))

        calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(calls) == 1
        assert calls[0][0][2]["fan_mode"] == "auto"
        assert calls[0][0][2]["entity_id"] == "climate.thermostat"

    def test_deactivate_both_fans(self):
        """fan_mode=both → calls both fan.turn_off and climate.set_fan_mode 'auto'."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_BOTH,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )
        # Fix 1c idempotency guard requires _fan_active=True before deactivate is real.
        engine.fan_owner.active = True

        asyncio.run(engine.fan_owner.deactivate(reason="test"))

        fan_calls = _get_service_calls(engine, "fan", "turn_off")
        assert len(fan_calls) == 1
        assert fan_calls[0][0][2]["entity_id"] == "fan.attic"

        hvac_fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(hvac_fan_calls) == 1
        assert hvac_fan_calls[0][0][2]["fan_mode"] == "auto"

    def test_fan_disabled_skips_all_deactivate(self):
        """fan_mode=disabled → no service calls on deactivate."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_DISABLED})

        asyncio.run(engine.fan_owner.deactivate(reason="test"))

        engine.hass.services.async_call.assert_not_called()

    def test_already_inactive_cancels_orphaned_backstop_timer(self):
        """Issue #733: if something cleared _fan_active without going through the full
        deactivation path below (e.g. reconcile_fan_on_startup()'s no-fan branch), the
        5-min self-rescheduling thermostatic backstop timer armed by an earlier
        _activate_fan() call is left running but orphaned — pointing at flags that now
        say nothing is active. Its one tick then no-ops and never reschedules again,
        silently ending thermostatic oversight. The early-return "already inactive"
        path must cancel any such timer, not just the full-deactivation path."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE})
        engine.fan_owner.active = False  # already inactive → early-return path
        cancel = MagicMock()
        engine.fan_owner._fan_thermo_cancel = cancel

        asyncio.run(engine.fan_owner.deactivate(reason="test"))

        cancel.assert_called_once()
        assert engine.fan_owner._fan_thermo_cancel is None

    def test_already_inactive_no_timer_is_still_a_noop(self):
        """No spurious calls when nothing was scheduled — cancel is safe/idempotent."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE})
        engine.fan_owner.active = False
        engine.fan_owner._fan_thermo_cancel = None

        result = asyncio.run(engine.fan_owner.deactivate(reason="test"))

        assert result == FanCommandResult.ALREADY_IN_STATE
        assert engine.fan_owner._fan_thermo_cancel is None

    def test_cycling_off_mid_session_does_not_cancel_backstop(self):
        """Issue #996: nat_vent_temperature_check()'s cycling-off call
        (restore_hvac=False, release_suppression left at its default) must NOT cancel
        the backstop — the nat-vent session is still open and expected to resume, and
        the backstop is the only thing (besides a fragile thermostat state-change
        listener) that will ever re-invoke nat_vent_temperature_check() to notice the
        fan should turn back on. Mirrors the real call shape at automation.py's
        nat_vent_temperature_check() cycling-off branch exactly."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE})
        engine.fan_owner.active = True
        engine.natural_vent.active = True
        cancel = MagicMock()
        engine.fan_owner._fan_thermo_cancel = cancel

        asyncio.run(engine.fan_owner.deactivate(reason="nat_vent_cycling_off", restore_hvac=False, emit_event=False))

        cancel.assert_not_called()
        assert engine.fan_owner._fan_thermo_cancel is cancel

    def test_genuine_deactivation_cancels_backstop(self):
        """A plain deactivation (release_suppression defaults to restore_hvac=True) must
        still cancel the backstop — guards against an inverted conditional."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE})
        engine.fan_owner.active = True
        cancel = MagicMock()
        engine.fan_owner._fan_thermo_cancel = cancel

        asyncio.run(engine.fan_owner.deactivate(reason="test"))

        cancel.assert_called_once()
        assert engine.fan_owner._fan_thermo_cancel is None

    def test_exit_nat_vent_style_release_cancels_backstop(self):
        """Issue #996 regression guard: _exit_nat_vent()'s sensor-open branch calls
        _deactivate_fan(restore_hvac=False, release_suppression=True) while
        _natural_vent_active is STILL True (it only clears afterward, in
        _end_nat_vent_session()). The backstop must still be cancelled here — proving
        the fix keys off release_suppression, not _natural_vent_active."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE})
        engine.fan_owner.active = True
        engine.natural_vent.active = True
        cancel = MagicMock()
        engine.fan_owner._fan_thermo_cancel = cancel

        asyncio.run(
            engine.fan_owner.deactivate(
                reason="nat-vent exit", restore_hvac=False, release_suppression=True, emit_event=False
            )
        )

        cancel.assert_called_once()
        assert engine.fan_owner._fan_thermo_cancel is None

    def test_already_inactive_mid_nat_vent_session_does_not_cancel_backstop(self):
        """Issue #996: sibling to test_already_inactive_cancels_orphaned_backstop_timer
        — a redundant _deactivate_fan() call landing on the already-inactive branch
        while a nat-vent session is still open (restore_hvac=False, so
        release_suppression defaults to False) must not cancel the backstop either."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE})
        engine.fan_owner.active = False
        engine.natural_vent.active = True
        cancel = MagicMock()
        engine.fan_owner._fan_thermo_cancel = cancel

        asyncio.run(engine.fan_owner.deactivate(reason="test", restore_hvac=False))

        cancel.assert_not_called()
        assert engine.fan_owner._fan_thermo_cancel is cancel


# ---------------------------------------------------------------------------
# release_suppression (Issue #618)
# ---------------------------------------------------------------------------


class TestReleaseSuppression:
    """Issue #618: _pre_fan_hvac_mode must not stay stranded when a genuine session
    ends but the caller doesn't want a mode written right now (e.g. a window is still
    open). Before this fix, restore_hvac=False always skipped clearing the snapshot too,
    which left _whf_owns_hvac() reporting True for hours after the session actually
    ended (the 2026-08-10 incident: apply_classification()'s DEFER_NAT_VENT gate kept
    deferring the HVAC-mode restore long after windows closed).
    """

    def test_already_inactive_release_suppression_clears_snapshot_without_writing_mode(self):
        """Fan already physically inactive, restore_hvac=False, release_suppression=True
        → _pre_fan_hvac_mode is cleared, but no set_hvac_mode service call is made."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.attic"})
        engine.fan_owner.active = False
        engine.fan_owner.pre_fan_hvac_mode = "cool"

        asyncio.run(
            engine.fan_owner.deactivate(reason="test session end", restore_hvac=False, release_suppression=True)
        )

        assert engine.fan_owner.pre_fan_hvac_mode is None
        assert engine.fan_owner.owns_hvac() is False
        mode_calls = _get_service_calls(engine, "climate", "set_hvac_mode")
        assert len(mode_calls) == 0

    def test_already_inactive_default_release_suppression_still_strands_on_restore_hvac_false(self):
        """Without an explicit release_suppression (mid-session cycling-off, the
        legitimate case), the old stranding behavior is preserved by design — the
        session is expected to resume, so the snapshot must survive the cycle."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.attic"})
        engine.fan_owner.active = False
        engine.fan_owner.pre_fan_hvac_mode = "cool"

        asyncio.run(engine.fan_owner.deactivate(reason="nat_vent_cycling_off", restore_hvac=False))

        assert engine.fan_owner.pre_fan_hvac_mode == "cool"
        assert engine.fan_owner.owns_hvac() is True

    def test_active_fan_release_suppression_clears_snapshot_without_writing_mode(self):
        """Fan physically active, restore_hvac=False, release_suppression=True (the
        reconcile no-fan branch's paused-by-door shape) → snapshot cleared, physical fan
        turned off, but no HVAC mode write."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.attic"})
        engine.fan_owner.active = True
        engine.fan_owner.pre_fan_hvac_mode = "heat"

        asyncio.run(
            engine.fan_owner.deactivate(reason="paused by open door", restore_hvac=False, release_suppression=True)
        )

        assert engine.fan_owner.pre_fan_hvac_mode is None
        assert engine.fan_owner.owns_hvac() is False
        mode_calls = _get_service_calls(engine, "climate", "set_hvac_mode")
        assert len(mode_calls) == 0
        fan_off_calls = _get_service_calls(engine, "fan", "turn_off")
        assert len(fan_off_calls) == 1


# ---------------------------------------------------------------------------
# Switch domain detection
# ---------------------------------------------------------------------------


class TestSwitchDomainFan:
    """Fan entity in switch domain uses switch.turn_on / switch.turn_off."""

    def test_switch_domain_activate(self):
        """fan_entity=switch.attic_fan → calls switch.turn_on."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "switch.attic_fan",
            }
        )

        asyncio.run(engine.fan_owner.activate(reason="test"))

        calls = _get_service_calls(engine, "switch", "turn_on")
        assert len(calls) == 1
        assert calls[0][0][2]["entity_id"] == "switch.attic_fan"

    def test_switch_domain_deactivate(self):
        """fan_entity=switch.attic_fan → calls switch.turn_off."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "switch.attic_fan",
            }
        )
        # Fix 1c idempotency guard requires _fan_active=True before deactivate is real.
        engine.fan_owner.active = True

        asyncio.run(engine.fan_owner.deactivate(reason="test"))

        calls = _get_service_calls(engine, "switch", "turn_off")
        assert len(calls) == 1
        assert calls[0][0][2]["entity_id"] == "switch.attic_fan"


# ---------------------------------------------------------------------------
# Dry run mode
# ---------------------------------------------------------------------------


class TestDryRunFan:
    """When dry_run=True, fan methods log but do not call any services."""

    def test_dry_run_skips_activate(self):
        """dry_run=True → _activate_fan logs but makes no service calls."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )
        engine.dry_run = True

        asyncio.run(engine.fan_owner.activate(reason="dry run test"))

        engine.hass.services.async_call.assert_not_called()

    def test_dry_run_skips_deactivate(self):
        """dry_run=True → _deactivate_fan logs but makes no service calls."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_BOTH,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )
        engine.dry_run = True

        asyncio.run(engine.fan_owner.deactivate(reason="dry run test"))

        engine.hass.services.async_call.assert_not_called()


# ---------------------------------------------------------------------------
# Economizer integration
# ---------------------------------------------------------------------------


class TestFanEconomizerIntegration:
    """Fan activates/deactivates together with the economizer."""

    def test_fan_activates_with_economizer_maintain(self):
        """When economizer enters maintain phase, fan activates."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )
        engine._current_classification = _make_hot_classification()

        # indoor at/below comfort → maintain phase
        asyncio.run(
            engine.window_cooling.check(
                outdoor_temp=72.0,
                indoor_temp=75.0,
                windows_physically_open=True,
                current_hour=19,
            )
        )

        assert engine.window_cooling.phase == "maintain"
        fan_on_calls = _get_service_calls(engine, "fan", "turn_on")
        assert len(fan_on_calls) == 1
        assert fan_on_calls[0][0][2]["entity_id"] == "fan.attic"

    def test_fan_activates_with_economizer_maintain_savings_mode(self):
        """Savings mode also activates fan when entering maintain phase."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
                "aggressive_savings": True,
            }
        )
        engine._current_classification = _make_hot_classification()

        asyncio.run(
            engine.window_cooling.check(
                outdoor_temp=72.0,
                indoor_temp=80.0,
                windows_physically_open=True,
                current_hour=18,
            )
        )

        assert engine.window_cooling.phase == "maintain"
        fan_on_calls = _get_service_calls(engine, "fan", "turn_on")
        assert len(fan_on_calls) == 1

    def test_fan_deactivates_with_economizer_off(self):
        """When economizer deactivates, fan deactivates too."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )
        engine._current_classification = _make_hot_classification()
        engine.window_cooling.running = True
        engine.window_cooling.phase = "maintain"
        # Fix 1c idempotency guard: fan must already be active for deactivate to be real
        # (mirrors production — the economizer only ever stops a fan it previously started).
        engine.fan_owner.active = True

        # Trigger deactivation: outdoor too warm
        asyncio.run(
            engine.window_cooling.check(
                outdoor_temp=80.0,
                indoor_temp=76.0,
                windows_physically_open=True,
                current_hour=18,
            )
        )

        assert engine.window_cooling.running is False
        fan_off_calls = _get_service_calls(engine, "fan", "turn_off")
        assert len(fan_off_calls) == 1
        assert fan_off_calls[0][0][2]["entity_id"] == "fan.attic"

    def test_no_fan_calls_when_fan_disabled_in_economizer(self):
        """When fan_mode=disabled, economizer transitions make no fan service calls."""
        engine = _make_automation_engine()  # no fan config
        engine._current_classification = _make_hot_classification()

        asyncio.run(
            engine.window_cooling.check(
                outdoor_temp=72.0,
                indoor_temp=75.0,
                windows_physically_open=True,
                current_hour=19,
            )
        )

        assert engine.window_cooling.phase == "maintain"
        # Only HVAC calls (set_hvac_mode) — no fan calls
        fan_calls = [c for c in engine.hass.services.async_call.call_args_list if c[0][0] in ("fan", "switch")]
        assert len(fan_calls) == 0


# ---------------------------------------------------------------------------
# Fan state tracking (Issue #37)
# ---------------------------------------------------------------------------


class TestFanStateTracking:
    """Tests for fan state tracking fields (_fan_active, _fan_on_since)."""

    def test_activate_fan_sets_fan_active(self):
        """_activate_fan sets _fan_active=True and _fan_on_since."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )

        assert engine.fan_owner.active is False
        assert engine.fan_owner.on_since is None

        asyncio.run(engine.fan_owner.activate(reason="test"))

        assert engine.fan_owner.active is True
        assert engine.fan_owner.on_since is not None

    def test_deactivate_fan_clears_fan_active(self):
        """_deactivate_fan clears _fan_active and _fan_on_since."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )
        engine.fan_owner.active = True
        engine.fan_owner.on_since = "2026-03-20T10:00:00"

        asyncio.run(engine.fan_owner.deactivate(reason="test"))

        assert engine.fan_owner.active is False
        assert engine.fan_owner.on_since is None

    def test_activate_fan_records_action(self):
        """_activate_fan calls _record_action with fan-specific reason."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_HVAC,
            }
        )

        asyncio.run(engine.fan_owner.activate(reason="economizer maintain"))

        assert engine._last_action_reason is not None
        assert "Fan activated" in engine._last_action_reason

    def test_deactivate_fan_records_action(self):
        """_deactivate_fan calls _record_action."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_HVAC,
            }
        )
        engine.fan_owner.active = True

        asyncio.run(engine.fan_owner.deactivate(reason="economizer off"))

        assert engine._last_action_reason is not None
        assert "Fan deactivated" in engine._last_action_reason

    def test_get_fan_runtime_minutes_when_inactive(self):
        """_get_fan_runtime_minutes returns 0.0 when fan is inactive."""
        engine = _make_automation_engine()

        assert engine.fan_owner.get_fan_runtime_minutes() == 0.0

    def test_get_fan_runtime_minutes_when_active(self):
        """_get_fan_runtime_minutes returns positive value when fan is on."""
        from datetime import timedelta
        from unittest.mock import patch

        from custom_components.climate_advisor import fan_owner

        engine = _make_automation_engine()
        engine.fan_owner.active = True

        mock_now = datetime(2026, 3, 19, 14, 30, 0)
        ten_min_before = mock_now - timedelta(minutes=10)
        engine.fan_owner.on_since = ten_min_before.isoformat()

        # Patch dt_util directly on the fan's module
        mock_dt = MagicMock()
        mock_dt.now = MagicMock(return_value=mock_now)
        with patch.object(fan_owner, "dt_util", mock_dt):
            runtime = engine.fan_owner.get_fan_runtime_minutes()
        assert 9.0 <= runtime <= 11.0

    def test_fan_command_pending_set_during_activate(self):
        """_fan_command_pending is False after _activate_fan completes."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )

        asyncio.run(engine.fan_owner.activate(reason="test"))

        # After completion, pending should be cleared
        assert engine.fan_owner.command_pending is False


# ---------------------------------------------------------------------------
# Fan override (Issue #37)
# ---------------------------------------------------------------------------


class TestFanOverride:
    """Tests for fan manual override detection and handling."""

    def test_handle_fan_manual_override_sets_flags(self):
        """handle_fan_manual_override sets _fan_override_active and time."""
        engine = _make_automation_engine()

        engine.fan_owner.handle_fan_manual_override()

        assert engine.fan_owner.override_active is True
        assert engine.fan_owner.override_time is not None

    def test_clear_fan_override_resets_flags(self):
        """clear_fan_override resets _fan_override_active and time."""
        engine = _make_automation_engine()
        engine.fan_owner.override_active = True
        engine.fan_owner.override_time = "2026-03-20T10:00:00"

        engine.fan_owner.clear_fan_override()

        assert engine.fan_owner.override_active is False
        assert engine.fan_owner.override_time is None

    def test_activate_fan_skips_when_override_active(self):
        """_activate_fan does nothing when _fan_override_active is True."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )
        engine.fan_owner.override_active = True

        asyncio.run(engine.fan_owner.activate(reason="test"))

        engine.hass.services.async_call.assert_not_called()
        assert engine.fan_owner.active is False

    def test_activate_fan_skips_when_manual_hvac_override_active(self):
        """Issue #714/#705: _activate_fan must not start WHF while a manual override
        to an active HVAC mode is in effect — starting it would call
        _suppress_hvac_for_whf() -> _set_hvac_mode('off', ...) and silently force the
        thermostat back to 'off', overriding the user's manual choice with no
        override check at all (the entry-side half of the #705 bug)."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )
        engine._manual_override_active = True
        engine._manual_override_mode = "cool"

        result = asyncio.run(engine.fan_owner.activate(reason="test"))

        engine.hass.services.async_call.assert_not_called()
        assert engine.fan_owner.active is False
        assert result is FanCommandResult.OVERRIDDEN

    def test_activate_fan_proceeds_when_manual_override_mode_is_off(self):
        """A manual override that resolved to 'off' (or was cleared) must not block
        activation — only an active mode (heat/cool/heat_cool) conflicts with WHF."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )
        engine._manual_override_active = True
        engine._manual_override_mode = "off"

        asyncio.run(engine.fan_owner.activate(reason="test"))

        assert engine.fan_owner.active is True

    def test_deactivate_fan_skips_when_override_active(self):
        """_deactivate_fan does nothing when _fan_override_active is True."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )
        engine.fan_owner.override_active = True
        engine.fan_owner.active = True

        asyncio.run(engine.fan_owner.deactivate(reason="test"))

        engine.hass.services.async_call.assert_not_called()
        assert engine.fan_owner.active is True  # unchanged

    def test_clear_manual_override_also_clears_fan_override(self):
        """clear_manual_override clears both HVAC and fan overrides."""
        engine = _make_automation_engine()
        engine._manual_override_active = True
        engine._manual_override_mode = "cool"
        engine._manual_override_time = "2026-03-20T10:00:00"
        engine.fan_owner.override_active = True
        engine.fan_owner.override_time = "2026-03-20T10:00:00"

        engine.clear_manual_override()

        assert engine._manual_override_active is False
        assert engine.fan_owner.override_active is False
        assert engine.fan_owner.override_time is None


class TestManualOverrideEndsNatVentImmediately:
    """Issue #714/#705: reproduction of the live incident — WHF cycling, nat-vent
    flagged active, HVAC shown "cool" and enabled, windows open, all at once.

    A manual override to an active HVAC mode must end an already-running nat-vent/
    WHF session the instant the mode change is detected (event-driven, same as
    handle_all_doors_windows_closed() reacting to a sensor closing) — not on some
    later tick.
    """

    def _engine_with_active_nat_vent(self) -> AutomationEngine:
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )
        engine.natural_vent.active = True
        engine.fan_owner.active = True
        engine.fan_owner.pre_fan_hvac_mode = "off"  # captured before nat-vent started (stale by design)
        state_mock = MagicMock()
        state_mock.state = "cool"  # the user's just-set thermostat mode
        engine.hass.states.get = MagicMock(return_value=state_mock)
        return engine

    def test_override_detection_schedules_standdown_without_clearing_flag_early(self):
        """Issue #931: _natural_vent_active must NOT flip False synchronously here
        anymore — only once the scheduled stand-down task actually runs
        _deactivate_fan() and its result is known does the flag clear (see
        _end_nat_vent_session(), the sole writer). Previously this cleared the flag
        unconditionally before the fan command even ran, which — if the underlying
        _deactivate_fan() call came back RATE_LIMITED_NEW/RATE_LIMITED_DUP — could
        strand a physically-running fan with the one retry mechanism
        (nat_vent_temperature_check()) silently disarmed. See
        test_override_detection_turns_off_the_fan_without_restoring_stale_mode below
        for the flag actually clearing once the task runs."""
        engine = self._engine_with_active_nat_vent()
        engine.hass.async_create_task = MagicMock(side_effect=_consume_coroutine)

        engine.handle_manual_override(source="normal", old_mode="off", new_mode="cool")

        assert engine.natural_vent.active is True
        engine.hass.async_create_task.assert_called_once()

    def test_override_detection_turns_off_the_fan_without_restoring_stale_mode(self):
        """The scheduled stand-down must turn off the fan but must NOT write any HVAC
        mode — _pre_fan_hvac_mode ("off", captured before nat-vent started) must never
        be written back over the user's just-set "cool", which is exactly the bug this
        fix closes (_exit_nat_vent()'s default restore would do exactly that)."""
        engine = self._engine_with_active_nat_vent()
        scheduled: list = []
        engine.hass.async_create_task = MagicMock(side_effect=lambda coro: scheduled.append(coro))

        engine.handle_manual_override(source="normal", old_mode="off", new_mode="cool")

        assert scheduled, "Expected the stand-down coroutine to be scheduled"
        for coro in scheduled:
            asyncio.run(coro)

        fan_calls = [c for c in engine.hass.services.async_call.call_args_list if c.args[0] == "fan"]
        assert fan_calls, "Expected the fan to be turned off"
        hvac_mode_calls = [
            c for c in engine.hass.services.async_call.call_args_list if c.args[:2] == ("climate", "set_hvac_mode")
        ]
        assert not hvac_mode_calls, (
            f"Must not write any HVAC mode — the thermostat already reads the user's chosen"
            f" mode. Got: {hvac_mode_calls}"
        )
        assert engine.fan_owner.pre_fan_hvac_mode is None, "Suppression snapshot must be released, not left stranded"
        # Issue #931: the flag only clears once the scheduled task's own
        # _deactivate_fan() call resolves — confirms _end_nat_vent_session() is
        # reached (with a real, non-rate-limited result) once the task actually runs,
        # completing the deferred half of the previously-synchronous clear.
        assert engine.natural_vent.active is False

    def test_no_action_when_whf_not_currently_owning_hvac(self):
        """A mode change with no active WHF suppression session must not touch
        nat-vent bookkeeping — this is a targeted mutex fix, not a blanket override
        reaction."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )
        state_mock = MagicMock()
        state_mock.state = "cool"
        engine.hass.states.get = MagicMock(return_value=state_mock)
        scheduled: list = []
        engine.hass.async_create_task = MagicMock(side_effect=lambda coro: scheduled.append(coro))

        engine.handle_manual_override(source="normal", old_mode="off", new_mode="cool")

        assert not scheduled, "No WHF suppression session active — nothing to stand down"

    def test_override_to_off_does_not_trigger_standdown(self):
        """Reverting to 'off' is never a conflict — the guard only fires for an
        active mode, matching _whf_owns_hvac()'s own scope."""
        engine = self._engine_with_active_nat_vent()
        engine.hass.states.get.return_value.state = "off"
        scheduled: list = []
        engine.hass.async_create_task = MagicMock(side_effect=lambda coro: scheduled.append(coro))

        engine.handle_manual_override(source="normal", old_mode="cool", new_mode="off")

        assert not scheduled
        assert engine.natural_vent.active is True


class TestManualOverrideEndsNatVentDespiteRfRemoteTimer:
    """Issue #748: reproduction of the 2026-08-22 live incident — a WHF session
    started via a QuietCool RF remote timer silently blocked the Issue #714
    mutex stand-down, leaving AC and WHF running simultaneously for 5+ minutes.

    Root cause: _deactivate_fan()'s Issue #486 "RF remote timer is absolute"
    guard and Issue #714's "manual override conflict" stand-down both funnel
    through the same early-return gate with no way to distinguish "routine
    automation second-guessing a remote press" (must respect the timer) from
    "a hard AC/WHF mutex violation" (must never respect it) — see this
    project's docs/grace-periods-spec.md for the full precedence rule.
    """

    def _engine_with_active_nat_vent_and_rf_timer(self) -> AutomationEngine:
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )
        engine.natural_vent.active = True
        engine.fan_owner.active = True
        engine.fan_owner.override_active = True
        engine.fan_owner.remote_timer_hours = 1.0
        engine.fan_owner.pre_fan_hvac_mode = "off"
        state_mock = MagicMock()
        state_mock.state = "cool"  # the user's just-set thermostat mode
        engine.hass.states.get = MagicMock(return_value=state_mock)
        return engine

    def test_stand_down_turns_off_fan_despite_active_rf_remote_timer(self):
        """The one hard-mutex call path must bypass the RF-timer-absolute guard —
        this is the exact defeat observed in production on 2026-08-22."""
        engine = self._engine_with_active_nat_vent_and_rf_timer()
        scheduled: list = []
        engine.hass.async_create_task = MagicMock(side_effect=lambda coro: scheduled.append(coro))

        engine.handle_manual_override(source="normal", old_mode="off", new_mode="cool")

        assert scheduled, "Expected the stand-down coroutine to be scheduled"
        for coro in scheduled:
            asyncio.run(coro)

        fan_calls = [c for c in engine.hass.services.async_call.call_args_list if c.args[0] == "fan"]
        assert fan_calls, "WHF must be turned off even though an RF remote timer is active"

    def test_routine_deactivation_still_respects_rf_remote_timer(self):
        """Issue #486 must still hold for every other (non-mutex) shutoff path —
        this fix is a narrow bypass for the hard mutex, not a removal of RF-timer
        protection against routine automation second-guessing."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )
        engine.fan_owner.active = True
        engine.fan_owner.override_active = True
        engine.fan_owner.remote_timer_hours = 2.0

        result = asyncio.run(engine.fan_owner.deactivate(reason="nat_vent_cycling_off"))

        assert result is FanCommandResult.OVERRIDDEN
        engine.hass.services.async_call.assert_not_called()
        assert engine.fan_owner.active is True  # unchanged

    def test_override_only_fan_is_physically_turned_off_by_the_stand_down(self):
        """Issue #1144 H2: an override-only fan (manual/RF press) has ``_fan_active=False`` while it physically
        runs. The stand-down used to report ALREADY_IN_STATE and leave it running next to the occupant's heat;
        it must now turn it off, RF timer or not, and the occupant outcome is a stopped fan."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.attic"})
        engine.fan_owner.active = False
        engine.fan_owner.override_active = True
        engine.fan_owner.remote_timer_hours = 2.0
        engine.fan_owner.physical_state = lambda: True
        state_mock = MagicMock()
        state_mock.state = "heat"
        engine.hass.states.get = MagicMock(return_value=state_mock)

        asyncio.run(
            engine.natural_vent.stand_down_whf_for_override_conflict(mode="heat", indoor_temp=70.0, event_source="test")
        )

        fan_calls = [c for c in engine.hass.services.async_call.call_args_list if c.args[:2] == ("fan", "turn_off")]
        assert fan_calls, "the occupant's heat must stop the physically running override-only fan"

    def test_stand_down_stop_inside_the_rate_limit_window_still_executes(self):
        """Issue #1144: a safety stop is never deferred by the 300 s toggle floor."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.attic"})
        engine.fan_owner.active = True
        _now = datetime(2026, 3, 19, 14, 30, 0)
        engine.fan_owner.fan_toggle_command_time = _now - timedelta(seconds=20)  # inside the 300 s floor
        state_mock = MagicMock()
        state_mock.state = "cool"
        engine.hass.states.get = MagicMock(return_value=state_mock)

        with patch("custom_components.climate_advisor.automation.dt_util.now", return_value=_now):
            asyncio.run(
                engine.natural_vent.stand_down_whf_for_override_conflict(
                    mode="cool", indoor_temp=70.0, event_source="test"
                )
            )

        fan_calls = [c for c in engine.hass.services.async_call.call_args_list if c.args[:2] == ("fan", "turn_off")]
        assert fan_calls, "rate-limited: the hard AC/WHF mutex stop was deferred"


class TestSealedHouseWhfGuard:
    """Issue #882 / #1144: reproduction of the 2026-09-09 live incident -- a WHF session started via a
    QuietCool RF remote timer kept running for ~5m53s after all monitored doors/windows closed, until an
    unrelated timer expiry happened to turn it off. Occupant impact: the whole-house fan pulled outdoor air
    through a sealed house with nothing watching for it.

    Issue #1144 turned the sealed-house guard into the WHF safety enforcer (``enforce_whf_safety``), which
    reads ground truth and also covers a fan switched on while the house was already sealed. These tests
    assert OUTCOMES (a ``fan.turn_off`` went out, the override ended), not call sites.
    """

    def _engine_with_active_override(self, *, sensor_open: bool) -> AutomationEngine:
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )
        engine.fan_owner.override_active = True
        engine.fan_owner.remote_timer_hours = 2.0
        engine._sensor_check_callback = lambda: sensor_open
        engine.fan_owner.physical_state = lambda: True
        return engine

    @staticmethod
    def _fan_off_calls(engine):
        return [c for c in engine.hass.services.async_call.call_args_list if c.args[:2] == ("fan", "turn_off")]

    def test_override_session_stopped_when_all_sensors_close(self):
        """The exact incident scenario: a manual/RF-remote override session, no _fan_active, all sensors
        closed -- the enforcer must still turn the fan off, bypassing the Issue #486 absolute-override guard."""
        engine = self._engine_with_active_override(sensor_open=False)

        result = asyncio.run(engine.whf_safety.enforce("test"))

        assert result is FanCommandResult.EXECUTED
        assert self._fan_off_calls(engine), "WHF must be turned off once all sensors close, even under an override"
        assert engine.fan_owner.override_active is False, "a safety stop ends the fan override"

    def test_noop_while_any_sensor_still_open(self):
        """Must not fight a legitimate, still-justified WHF session."""
        engine = self._engine_with_active_override(sensor_open=True)

        result = asyncio.run(engine.whf_safety.enforce("test"))

        assert result is None
        engine.hass.services.async_call.assert_not_called()
        assert engine.fan_owner.override_active is True

    def test_handle_all_doors_windows_closed_stops_override_session(self):
        """The primary, event-driven path (~1-3s latency) that fires the instant the coordinator detects all
        sensors closed -- this is what should have caught the 2026-09-09 incident immediately."""
        engine = self._engine_with_active_override(sensor_open=False)
        engine._paused_by_door = False

        asyncio.run(engine.handle_all_doors_windows_closed())

        assert self._fan_off_calls(engine), "handle_all_doors_windows_closed() must stop an override-active WHF"

    def test_nat_vent_session_with_rf_timer_is_stopped_on_close(self):
        """Issue #1144: handle_all_doors_windows_closed() returned right after _exit_nat_vent(), whose
        deactivation an RF-timer override blocks -- the fan then ran on for up to 5 minutes. It must stop now."""
        engine = self._engine_with_active_override(sensor_open=False)
        engine.natural_vent.active = True
        engine.fan_owner.active = True
        engine._paused_by_door = False

        asyncio.run(engine.handle_all_doors_windows_closed())

        assert self._fan_off_calls(engine), "RF-timer nat-vent session left running against a sealed house"
        assert engine.natural_vent.active is False

    def test_thermo_backstop_stops_override_session_as_fallback(self):
        """The 5-minute backstop must catch a sealed-house override session even if every event was missed."""
        engine = self._engine_with_active_override(sensor_open=False)
        engine._get_indoor_temp_f = MagicMock(return_value=72.0)
        engine._last_outdoor_temp = 65.0
        engine.natural_vent.fan_thermostat_check = AsyncMock()
        engine.fan_owner.start_fan_thermo_backstop = MagicMock()

        asyncio.run(engine.fan_owner._thermo_backstop_task())

        assert self._fan_off_calls(engine), "The 5-minute thermostatic backstop must also enforce the safety rule"

    def test_restart_reconcile_does_not_rearm_override_against_sealed_house(self):
        """_reconcile_fan_on_startup_locked() already receives any_sensor_open as a live-read parameter -- it
        must not re-arm a WHF override across a restart when that parameter says the house is sealed."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.attic"})
        engine._sensor_check_callback = lambda: False
        engine.fan_owner.physical_state = lambda: True

        asyncio.run(
            engine.fan_owner._reconcile_locked(
                indoor=72.0,
                outdoor=65.0,
                thermostat_fan_running=True,
                any_sensor_open=False,
                trigger="ha_restart",
                remote_timer_provenance=(3600.0, 1.0),
            )
        )

        assert engine.fan_owner.override_active is False, "Must not re-arm the override against a sealed house"
        assert self._fan_off_calls(engine), "Must actively turn off the physically-running fan, not just skip re-arming"

    def test_fan_pressed_on_while_already_sealed_is_stopped(self):
        """Issue #1144 (the 2026-10-30 incident): the fan is switched on while the house is ALREADY sealed, so
        no sensor event ever fires. The enforcer is asked by the fan listener / tick and must stop it."""
        engine = self._engine_with_active_override(sensor_open=False)
        engine.fan_owner.remote_timer_hours = None

        result = asyncio.run(engine.whf_safety.enforce("tick"))

        assert result is FanCommandResult.EXECUTED
        assert self._fan_off_calls(engine)

    def test_zero_configured_sensors_the_rule_does_not_apply(self):
        """Owner decision 1: with no sensors configured sealed-ness cannot be judged -- never stop the fan."""
        engine = self._engine_with_active_override(sensor_open=False)
        engine._sensor_check_callback = None

        assert asyncio.run(engine.whf_safety.enforce("tick")) is None
        engine.hass.services.async_call.assert_not_called()


# ---------------------------------------------------------------------------
# Fan behavior at transitions (Issue #37)
# ---------------------------------------------------------------------------


class TestFanTransitions:
    """Tests for fan deactivation at bedtime and morning wakeup."""

    def test_bedtime_deactivates_fan(self):
        """handle_bedtime deactivates fan if active."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
                "comfort_cool": 75,
            }
        )
        engine._current_classification = _make_hot_classification()
        engine.fan_owner.active = True
        engine.fan_owner.on_since = "2026-03-20T18:00:00"

        asyncio.run(engine.handle_bedtime())

        assert engine.fan_owner.active is False
        fan_off_calls = _get_service_calls(engine, "fan", "turn_off")
        assert len(fan_off_calls) == 1

    def test_bedtime_deactivates_economizer(self):
        """handle_bedtime deactivates economizer if active."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
                "comfort_cool": 75,
            }
        )
        engine._current_classification = _make_hot_classification()
        engine.window_cooling.running = True
        engine.window_cooling.phase = "maintain"

        asyncio.run(engine.handle_bedtime())

        assert engine.window_cooling.running is False
        assert engine.window_cooling.phase == "inactive"

    def test_morning_wakeup_deactivates_fan(self):
        """handle_morning_wakeup deactivates fan if still running."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
                "comfort_cool": 75,
            }
        )
        engine._current_classification = _make_hot_classification()
        engine.fan_owner.active = True
        engine.fan_owner.on_since = "2026-03-20T06:00:00"

        asyncio.run(engine.handle_morning_wakeup())

        assert engine.fan_owner.active is False

    def test_morning_wakeup_clears_fan_override(self):
        """handle_morning_wakeup clears fan override."""
        engine = _make_automation_engine()
        engine._current_classification = _make_hot_classification()
        engine.fan_owner.override_active = True
        engine.fan_owner.override_time = "2026-03-20T22:00:00"

        asyncio.run(engine.handle_morning_wakeup())

        assert engine.fan_owner.override_active is False

    def test_morning_wakeup_rechecks_active_nat_vent_session_against_new_band(self):
        """Issue #711: an active nat-vent/WHF session must be re-checked against the
        just-armed daytime band immediately at wake_time, not left running until
        whatever the next unrelated tick happens to be (previously up to 5 minutes,
        via the periodic backstop — long enough for indoor to drift straight through
        the graceful daytime cycle-off point into the hard exit floor before daytime
        rules ever got a look at the session; confirmed live, 2026-08-21).
        """
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.attic"})
        engine._current_classification = _make_hot_classification()
        engine.natural_vent.active = True
        engine.fan_owner.active = True
        engine._last_outdoor_temp = 60.0
        engine.natural_vent.nat_vent_temperature_check = AsyncMock()

        asyncio.run(engine.handle_morning_wakeup(indoor_temp=69.0))

        engine.natural_vent.nat_vent_temperature_check.assert_awaited_once_with(69.0, outdoor=60.0)

    def test_morning_wakeup_skips_nat_vent_recheck_when_indoor_unavailable(self):
        """indoor_temp=None (sensor unavailable) must not be passed through to
        nat_vent_temperature_check(), which requires a real reading — mirrors the
        existing None-guard already used by the morning pre-cool overshoot check."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.attic"})
        engine._current_classification = _make_hot_classification()
        engine.natural_vent.active = True
        engine.fan_owner.active = True
        engine.natural_vent.nat_vent_temperature_check = AsyncMock()

        asyncio.run(engine.handle_morning_wakeup(indoor_temp=None))

        engine.natural_vent.nat_vent_temperature_check.assert_not_awaited()

    def test_morning_wakeup_cycles_fan_off_gracefully_instead_of_stale_hard_exit(self):
        """End-to-end reproduction of the 2026-08-21 live incident, using the real
        (unmocked) nat_vent_temperature_check(): comfort_heat=68/comfort_cool=74 ->
        daytime cycling target=71, off_threshold=70, on_threshold=72. Indoor=69 sits
        below the graceful cycle-off point but above the hard exit floor (68) — the
        session must cycle the fan off and stay active, not wait for a later tick and
        risk hard-exiting once indoor drifts further down.
        """
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
                "comfort_heat": 68,
                "comfort_cool": 74,
            }
        )
        engine._current_classification = _make_hot_classification()
        engine.natural_vent.active = True
        engine.fan_owner.active = True
        engine._last_outdoor_temp = 56.0
        engine._sensor_check_callback = lambda: True  # windows still open, matches live incident

        asyncio.run(engine.handle_morning_wakeup(indoor_temp=69.0))

        assert engine.fan_owner.active is False, "Fan should cycle off at the graceful 70F threshold"
        assert engine.natural_vent.active is True, "Session must stay active — this is a cycle, not an exit"

    def test_bedtime_preserves_fan_active_at_override_but_clears_override_bookkeeping(self):
        """Issue #498: a fan the user was actively overriding at bedtime must be left
        running — clear_manual_override()'s unconditional clear_fan_override() call
        still resets the _fan_override_active bookkeeping flag itself (a transition-
        point reset, unrelated to whether the fan gets touched), but handle_bedtime()
        must snapshot the override state BEFORE that call to decide whether to
        deactivate, not re-read the already-cleared flag afterward. Previously this
        test asserted the opposite (fan deactivated) — that was the same class of bug
        as the reported 06:30 wake-up incident, just never triggered in production
        for bedtime specifically.
        """
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                CONF_FAN_ENTITY: "fan.attic",
            }
        )
        engine._current_classification = _make_hot_classification()
        engine.fan_owner.active = True
        engine.fan_owner.override_active = True

        asyncio.run(engine.handle_bedtime())

        # Bookkeeping flag is still reset at this transition point...
        assert engine.fan_owner.override_active is False
        # ...but the fan itself, which the user was actively overriding, must be left running
        assert engine.fan_owner.active is True


# ---------------------------------------------------------------------------
# Fan state serialization (Issue #37)
# ---------------------------------------------------------------------------


class TestFanSerialization:
    """Tests for fan state persistence via get_serializable_state / restore_state."""

    def test_serializable_state_includes_fan_fields(self):
        """get_serializable_state includes all fan tracking fields."""
        engine = _make_automation_engine()
        engine.fan_owner.active = True
        engine.fan_owner.on_since = "2026-03-20T10:00:00"
        engine.fan_owner.override_active = True
        engine.fan_owner.override_time = "2026-03-20T10:05:00"

        state = engine.get_serializable_state()

        assert state["fan_active"] is True
        assert state["fan_on_since"] == "2026-03-20T10:00:00"
        assert state["fan_override_active"] is True
        assert state["fan_override_time"] == "2026-03-20T10:05:00"

    def test_restore_state_loads_fan_fields(self):
        """restore_state populates fan tracking fields from saved data."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})

        engine.restore_state(
            {
                "fan_active": True,
                "fan_on_since": "2026-03-20T10:00:00",
                "fan_override_active": True,
                "fan_override_time": "2026-03-20T10:05:00",
            }
        )

        assert engine.fan_owner.active is True
        assert engine.fan_owner.on_since == "2026-03-20T10:00:00"
        # Issue #327: fan override is CLEARED on restart (clean slate, matching HVAC override).
        # Restoring it perpetuated a stale override with no grace timer → permanent fan lockout.
        # Restart now reclaims fan control; startup coalesce reconciles the real fan disposition.
        assert engine.fan_owner.override_active is False
        assert engine.fan_owner.override_time is None

    def test_restore_state_defaults_fan_fields(self):
        """restore_state defaults fan fields to inactive when not present."""
        engine = _make_automation_engine()

        engine.restore_state({})

        assert engine.fan_owner.active is False
        assert engine.fan_owner.on_since is None
        assert engine.fan_owner.override_active is False
        assert engine.fan_owner.override_time is None


# ---------------------------------------------------------------------------
# fan.status tests (Issue #55)
# ---------------------------------------------------------------------------


def _compute_fan_status(fan_override_active: bool, fan_active: bool, fan_mode: str) -> str:
    """Mirror of coordinator.fan.status for unit testing."""
    if fan_mode == FAN_MODE_DISABLED:
        return "disabled"
    if fan_override_active:
        return "running (manual override)" if fan_active else "off (manual override)"
    if fan_active:
        return "active"
    return "inactive"


class TestFanStatusComputation:
    """Unit tests for fan.status() logic (Issue #55).

    Tests the five distinct status strings returned based on
    fan_mode config, override flag, and fan active state.

    Note (Issue #91): fan.status intentionally does NOT guard against
    hvac_mode=off because the fan can legitimately run when HVAC is off
    (natural ventilation mode sets hvac_mode=off then activates the fan).
    The fix for stale hvac_action display is in _async_climate_entity_changed
    (clearing _fan_active when thermostat goes to off externally).
    """

    def test_status_disabled(self):
        """fan_mode=disabled always returns 'disabled' regardless of other state."""
        result = _compute_fan_status(False, False, FAN_MODE_DISABLED)
        assert result == "disabled"

    def test_status_disabled_even_if_override(self):
        """fan_mode=disabled returns 'disabled' even when override flag is set."""
        result = _compute_fan_status(True, True, FAN_MODE_DISABLED)
        assert result == "disabled"

    def test_status_inactive(self):
        """No override, fan not running -> 'inactive'."""
        result = _compute_fan_status(False, False, FAN_MODE_HVAC)
        assert result == "inactive"

    def test_status_active(self):
        """No override, fan running -> 'active'."""
        result = _compute_fan_status(False, True, FAN_MODE_WHOLE_HOUSE)
        assert result == "active"

    def test_status_active_hvac_fan_while_hvac_off(self):
        """_fan_active=True with hvac_mode=off is valid during natural ventilation."""
        # FAN_MODE_HVAC fan can run while thermostat is off (nat vent sets hvac_mode=off
        # then activates fan). fan.status must return "active" in this case.
        result = _compute_fan_status(False, True, FAN_MODE_HVAC)
        assert result == "active"

    def test_status_override_on(self):
        """Override active and fan is running -> 'running (manual override)'."""
        result = _compute_fan_status(True, True, FAN_MODE_HVAC)
        assert result == "running (manual override)"

    def test_status_override_off(self):
        """Override active but fan is NOT running -> 'off (manual override)'."""
        result = _compute_fan_status(True, False, FAN_MODE_WHOLE_HOUSE)
        assert result == "off (manual override)"


# ---------------------------------------------------------------------------
# ClimateAdvisorFanStatusSensor attribute tests (Issue #55)
# ---------------------------------------------------------------------------


def _fan_sensor_extra_state_attributes(data: dict) -> dict:
    """Build a real ClimateAdvisorFanStatusSensor over `data` and return its attributes."""
    from custom_components.climate_advisor.sensor import ClimateAdvisorFanStatusSensor

    coord = MagicMock()
    attach_fan_parts(coord)
    coord.data = data
    entry = MagicMock()
    entry.entry_id = "test_entry"
    sensor = ClimateAdvisorFanStatusSensor(coord, entry)
    return sensor.extra_state_attributes


class TestFanSensorAttributes:
    """Unit tests for the real ClimateAdvisorFanStatusSensor.extra_state_attributes (Issue #55).

    Verifies fan_override_since and fan_running are exposed correctly.
    """

    def test_attributes_include_runtime(self):
        """fan_runtime_minutes is always present and rounded to 1 decimal."""
        attrs = _fan_sensor_extra_state_attributes({ATTR_FAN_RUNTIME: 12.456})
        assert attrs["fan_runtime_minutes"] == 12.5

    def test_attributes_fan_override_since_when_active(self):
        """fan_override_since returns the ISO timestamp when override is active."""
        ts = "2026-03-27T10:05:00"
        attrs = _fan_sensor_extra_state_attributes(
            {ATTR_FAN_OVERRIDE_SINCE: ts, ATTR_FAN_RUNNING: False, ATTR_FAN_RUNTIME: 0.0}
        )
        assert attrs["fan_override_since"] == ts

    def test_attributes_fan_override_since_none_when_no_override(self):
        """fan_override_since is None when no override is active."""
        attrs = _fan_sensor_extra_state_attributes(
            {ATTR_FAN_OVERRIDE_SINCE: None, ATTR_FAN_RUNNING: False, ATTR_FAN_RUNTIME: 0.0}
        )
        assert attrs["fan_override_since"] is None

    def test_attributes_fan_running_true_when_active(self):
        """fan_running is True when the fan is on."""
        attrs = _fan_sensor_extra_state_attributes(
            {ATTR_FAN_RUNNING: True, ATTR_FAN_OVERRIDE_SINCE: None, ATTR_FAN_RUNTIME: 5.0}
        )
        assert attrs["fan_running"] is True

    def test_attributes_fan_running_false_when_inactive(self):
        """fan_running is False when the fan is off."""
        attrs = _fan_sensor_extra_state_attributes(
            {ATTR_FAN_RUNNING: False, ATTR_FAN_OVERRIDE_SINCE: None, ATTR_FAN_RUNTIME: 0.0}
        )
        assert attrs["fan_running"] is False

    def test_attributes_fan_running_defaults_false_when_key_absent(self):
        """fan_running defaults to False when key is absent from coordinator data."""
        attrs = _fan_sensor_extra_state_attributes({ATTR_FAN_RUNTIME: 0.0})
        assert attrs["fan_running"] is False


_PATCH_CALL_LATER = "custom_components.climate_advisor.shutdown_guard.async_call_later"
# Issue #821: automation.dt_util.now() resolves to a MagicMock in this file's stub
# environment despite the module-level sys.modules patch above (the two `dt` module
# objects diverge by the time automation.py is imported) — harmless everywhere the
# result is only stored/compared for truthiness, but _confirm_nat_vent_exit()'s
# sustain-confirmation arithmetic ((now - candidate_since).total_seconds()) needs a
# real datetime. Tests exercising a comfort-floor exit patch this explicitly.
_DT_NOW_PATH = "custom_components.climate_advisor.automation.dt_util.now"
_FIXED_NOW = datetime(2026, 3, 19, 14, 30, 0)


class TestMinFanRuntime:
    """Tests for the minimum fan runtime per hour rolling cycle (Issue #77)."""

    def test_cycle_on_activates_fan(self):
        """_fan_cycle_on activates fan and stores a cancel token when feature is enabled."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_HVAC,
                CONF_FAN_MIN_RUNTIME_PER_HOUR: 10,
            }
        )
        cancel_mock = MagicMock()
        with patch(_PATCH_CALL_LATER, return_value=cancel_mock) as mock_later:
            asyncio.run(engine.fan_owner._cycle_on())
        engine.hass.services.async_call.assert_called()
        assert engine.fan_owner.min_runtime_active is True
        # Issue #327: _activate_fan now also schedules the fan thermostatic backstop timer (300s)
        # alongside the 30s post-fan verify; _fan_cycle_on adds the min_runtime deactivation (600s).
        delays = [c.args[1] for c in mock_later.call_args_list]
        assert 30.0 in delays  # post-fan setpoint verify
        assert 10 * 60 in delays  # min-runtime deactivation
        assert engine.fan_owner._fan_min_cycle_cancel is cancel_mock

    def test_cycle_on_skips_when_zero(self):
        """_fan_cycle_on does nothing when min_runtime is 0."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_HVAC,
                CONF_FAN_MIN_RUNTIME_PER_HOUR: 0,
            }
        )
        asyncio.run(engine.fan_owner._cycle_on())
        engine.hass.services.async_call.assert_not_called()
        assert engine.fan_owner.min_runtime_active is False

    def test_cycle_on_skips_when_fan_mode_disabled(self):
        """_fan_cycle_on does nothing when CONF_FAN_MODE is disabled."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_DISABLED,
                CONF_FAN_MIN_RUNTIME_PER_HOUR: 10,
            }
        )
        asyncio.run(engine.fan_owner._cycle_on())
        engine.hass.services.async_call.assert_not_called()
        assert engine.fan_owner.min_runtime_active is False

    def test_cycle_on_skips_when_override_active(self):
        """_fan_cycle_on does nothing if fan override is active."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_HVAC,
                CONF_FAN_MIN_RUNTIME_PER_HOUR: 10,
            }
        )
        engine.fan_owner.override_active = True
        asyncio.run(engine.fan_owner._cycle_on())
        engine.hass.services.async_call.assert_not_called()
        assert engine.fan_owner.min_runtime_active is False

    def test_cycle_on_retries_when_fan_already_running(self):
        """_fan_cycle_on schedules a 60-min retry without activation when fan is already on."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_HVAC,
                CONF_FAN_MIN_RUNTIME_PER_HOUR: 10,
            }
        )
        engine.fan_owner.active = True
        cancel_mock = MagicMock()
        with patch(_PATCH_CALL_LATER, return_value=cancel_mock) as mock_later:
            asyncio.run(engine.fan_owner._cycle_on())
        engine.hass.services.async_call.assert_not_called()
        assert engine.fan_owner.min_runtime_active is False
        # Retry is scheduled for 60 * 60 seconds
        mock_later.assert_called_once()
        assert mock_later.call_args[0][1] == 60 * 60

    def test_cycle_on_no_deactivation_when_60_min(self):
        """_fan_cycle_on with min_runtime=60 activates fan and schedules no deactivation."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_HVAC,
                CONF_FAN_MIN_RUNTIME_PER_HOUR: 60,
            }
        )
        with patch(_PATCH_CALL_LATER) as mock_later:
            asyncio.run(engine.fan_owner._cycle_on())
        engine.hass.services.async_call.assert_called()
        assert engine.fan_owner.min_runtime_active is True
        # Always-on (min_runtime>=60): _fan_cycle_on schedules NO deactivation timer, so
        # _fan_min_cycle_cancel stays None. _activate_fan still schedules the 30s verify and the
        # Issue #327 backstop timer (300s) — assert the verify is present, not a brittle total count.
        delays = [c.args[1] for c in mock_later.call_args_list]
        assert 30.0 in delays
        assert engine.fan_owner._fan_min_cycle_cancel is None

    def test_cycle_off_deactivates_fan_and_schedules_next_on(self):
        """_fan_cycle_off deactivates fan and schedules next cycle after wait period."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_HVAC,
                CONF_FAN_MIN_RUNTIME_PER_HOUR: 10,
            }
        )
        engine.fan_owner.min_runtime_active = True
        engine.fan_owner.active = True
        engine.fan_owner.on_since = "2026-03-19T14:20:00"
        cancel_mock = MagicMock()
        with patch(_PATCH_CALL_LATER, return_value=cancel_mock) as mock_later:
            asyncio.run(engine.fan_owner._cycle_off())
        assert engine.fan_owner.min_runtime_active is False
        # Deactivation service call was made
        engine.hass.services.async_call.assert_called()
        # Next "on" is scheduled for (60 - 10) * 60 = 3000 seconds; also 30s verify
        assert mock_later.call_count == 2  # 30s verify + next-cycle scheduling
        assert mock_later.call_args[0][1] == (60 - 10) * 60
        assert engine.fan_owner._fan_min_cycle_cancel is cancel_mock

    def test_override_stops_cycle(self):
        """handle_fan_manual_override cancels any pending cycle timer."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_HVAC,
                CONF_FAN_MIN_RUNTIME_PER_HOUR: 10,
            }
        )
        cancel_mock = MagicMock()
        engine.fan_owner._fan_min_cycle_cancel = cancel_mock
        engine.fan_owner.min_runtime_active = True
        engine.fan_owner.handle_fan_manual_override()
        cancel_mock.assert_called_once()
        assert engine.fan_owner._fan_min_cycle_cancel is None
        assert engine.fan_owner.min_runtime_active is False

    def test_start_cycles_cancels_old_and_starts_new(self):
        """start_min_fan_runtime_cycles cancels existing timer before starting a new cycle."""
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_HVAC,
                CONF_FAN_MIN_RUNTIME_PER_HOUR: 5,
            }
        )
        old_cancel = MagicMock()
        engine.fan_owner._fan_min_cycle_cancel = old_cancel
        engine.fan_owner.min_runtime_active = True
        with patch(_PATCH_CALL_LATER):
            asyncio.run(engine.fan_owner.start_min_runtime_cycles())
        old_cancel.assert_called_once()  # old timer cancelled


# ---------------------------------------------------------------------------
# Issue #89 / #91 / #1705: the thermostat-Off clear of CA's blower flag, driven through the REAL
# coordinator._async_thermostat_changed (replaces a test-body copy of the pre-#91 clause, which could not catch a
# change to production).
# ---------------------------------------------------------------------------


def _thermostat_off_coord(fan_mode: str = FAN_MODE_HVAC):
    from tests.test_fan_command_guard import _make_coord

    coord = _make_coord()
    coord.config["fan_mode"] = fan_mode
    ae = coord.automation_engine
    ae.config = {CONF_FAN_MODE: fan_mode}
    ae.fan_owner.active = True
    ae.fan_owner.override_active = False
    ae.natural_vent.active = False
    ae.window_cooling.session_active = False
    ae._last_commanded_hvac_mode = None
    ae._last_commanded_hvac_time = None
    ae.recognise_own_mode_echo = MagicMock(return_value=False)
    ae.command_context_matches = MagicMock(return_value=False)
    ae.fan_owner.clear_stale_hvac_fan_flag = MagicMock()
    return coord


def _run_thermostat_change(coord, old_mode: str, new_mode: str, *, recheck: bool = False, fan_from="on", fan_to="on"):
    from tests.test_fan_command_guard import _NOW, _fixed_now, _make_state, _make_thermostat_event

    event = _make_thermostat_event(_make_state(old_mode, fan_mode=fan_from), _make_state(new_mode, fan_mode=fan_to))
    coord._fan_command_time = None
    with _fixed_now(_NOW):
        asyncio.run(coord._async_thermostat_changed(event, recheck=recheck))


class TestFanStateCleanupOnThermostatOff:
    """The #89 clear: a real change to Off (CA's own or the occupant's) clears CA's HVAC-fan flag; an off -> off event,
    a nat-vent or economizer session, a whole-house fan, an occupant fan override and the dropped-change re-check
    never do (Issue #1705: the economizer's own fan_mode echo used to clear it, so its blower was stopped)."""

    def test_hvac_fan_cool_to_off_clears(self):
        coord = _thermostat_off_coord()
        _run_thermostat_change(coord, "cool", "off")
        coord.automation_engine.fan_owner.clear_stale_hvac_fan_flag.assert_called_once()

    def test_off_to_off_attribute_echo_keeps(self):
        # The echo of CA's own set_fan_mode while paused (fan_mode attribute changes, state stays off).
        coord = _thermostat_off_coord()
        _run_thermostat_change(coord, "off", "off", fan_from="auto", fan_to="on")
        coord.automation_engine.fan_owner.clear_stale_hvac_fan_flag.assert_not_called()

    def test_economizer_session_keeps(self):
        coord = _thermostat_off_coord()
        coord.automation_engine.window_cooling.session_active = True
        _run_thermostat_change(coord, "cool", "off")
        coord.automation_engine.fan_owner.clear_stale_hvac_fan_flag.assert_not_called()

    def test_nat_vent_session_keeps(self):
        coord = _thermostat_off_coord()
        coord.automation_engine.natural_vent.active = True
        _run_thermostat_change(coord, "cool", "off")
        coord.automation_engine.fan_owner.clear_stale_hvac_fan_flag.assert_not_called()

    def test_whole_house_fan_keeps(self):
        coord = _thermostat_off_coord(FAN_MODE_WHOLE_HOUSE)
        _run_thermostat_change(coord, "cool", "off")
        coord.automation_engine.fan_owner.clear_stale_hvac_fan_flag.assert_not_called()

    def test_fan_override_keeps(self):
        coord = _thermostat_off_coord()
        coord.automation_engine.fan_owner.override_active = True
        _run_thermostat_change(coord, "cool", "off")
        coord.automation_engine.fan_owner.clear_stale_hvac_fan_flag.assert_not_called()

    def test_recheck_keeps(self):
        coord = _thermostat_off_coord()
        _run_thermostat_change(coord, "cool", "off", recheck=True)
        coord.automation_engine.fan_owner.clear_stale_hvac_fan_flag.assert_not_called()

    def test_heat_does_not_clear(self):
        coord = _thermostat_off_coord()
        _run_thermostat_change(coord, "off", "heat")
        coord.automation_engine.fan_owner.clear_stale_hvac_fan_flag.assert_not_called()


# ---------------------------------------------------------------------------
# Natural vent comfort-floor exit tests (TDD — feature not yet implemented)
# ---------------------------------------------------------------------------


def _make_nat_vent_engine(indoor_temp: float) -> AutomationEngine:
    """Create engine pre-configured for nat-vent comfort-floor-exit tests.

    Issue #821: decide_nat_vent_exit()'s candidates now require sustain-confirmation
    (NAT_VENT_EXIT_SUSTAIN_S = 90s) before the exit actually commits — these tests
    exercise the resulting SIDE EFFECTS of a committed COMFORT_FLOOR exit, not the
    sustain-confirmation timing itself (see tests/test_confirmed_transition.py and the
    dedicated sustain-confirmation tests in tests/test_nat_vent_exit_sustain.py for
    that). Pre-arming the candidate state to "already sustained" (since well over 90s
    before the module's fixed dt_util.now()) preserves each test's original single-call
    assertion shape.
    """
    engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
    engine.natural_vent.active = True
    engine._paused_by_door = False
    engine.fan_owner.active = True
    engine.fan_owner.override_active = False
    engine._last_outdoor_temp = 62.0  # well below threshold (75+3=78) — outdoor alone won't exit
    engine._current_classification = _make_heat_classification()
    engine.natural_vent._nat_vent_exit_candidate_reason = NatVentExitReason.COMFORT_FLOOR
    engine.natural_vent._nat_vent_exit_candidate_since = datetime(2026, 3, 19, 14, 0, 0)

    mock_cs = MagicMock()
    # Issue #1066 (F4): the exit's mode restore is now the setpoint write's explicit mode switch, which
    # needs the thermostat's advertised modes (a real climate entity always has them).
    mock_cs.attributes = {
        "current_temperature": indoor_temp,
        "fan_modes": ["auto", "on"],
        "hvac_modes": ["off", "heat", "cool"],
        "supported_features": 1,
    }
    mock_cs.state = "off"
    engine.hass.states.get.return_value = mock_cs

    return engine


class TestNatVentComfortFloorExit:
    """TDD tests for the comfort-floor exit condition in check_natural_vent_conditions().

    These tests FAIL until the comfort-floor exit feature is implemented in automation.py.
    When indoor temp drops to (or below) comfort_heat, natural vent should be deactivated
    and HVAC restored to the classification mode.
    """

    def test_nat_vent_exits_when_indoor_at_comfort_heat_floor(self):
        """Indoor exactly at comfort_heat floor (70) → nat vent exits, HVAC restored to heat."""
        engine = _make_nat_vent_engine(indoor_temp=70.0)
        with patch(_PATCH_CALL_LATER), patch(_DT_NOW_PATH, return_value=_FIXED_NOW):
            asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        assert engine.natural_vent.active is False
        assert engine._paused_by_door is False

        fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(fan_calls) == 1
        assert fan_calls[0][0][2]["fan_mode"] == "auto"

        hvac_calls = _get_service_calls(engine, "climate", "set_hvac_mode")
        assert len(hvac_calls) == 1
        assert hvac_calls[0][0][2]["hvac_mode"] == "heat"

    def test_nat_vent_exits_when_indoor_below_comfort_heat_floor(self):
        """Indoor strictly below comfort_heat floor (68 < 70) → nat vent exits, HVAC restored."""
        engine = _make_nat_vent_engine(indoor_temp=68.0)
        with patch(_PATCH_CALL_LATER), patch(_DT_NOW_PATH, return_value=_FIXED_NOW):
            asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        assert engine.natural_vent.active is False
        assert engine._paused_by_door is False

        fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(fan_calls) == 1
        assert fan_calls[0][0][2]["fan_mode"] == "auto"

        hvac_calls = _get_service_calls(engine, "climate", "set_hvac_mode")
        assert len(hvac_calls) == 1
        assert hvac_calls[0][0][2]["hvac_mode"] == "heat"

    def test_nat_vent_continues_when_indoor_above_comfort_heat_floor(self):
        """Indoor above comfort_heat floor (72 > 70) → nat vent continues, no service calls."""
        engine = _make_nat_vent_engine(indoor_temp=72.0)
        asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        assert engine.natural_vent.active is True

        assert len(_get_service_calls(engine, "climate", "set_fan_mode")) == 0
        assert len(_get_service_calls(engine, "climate", "set_hvac_mode")) == 0

    def test_comfort_floor_exit_takes_priority_over_outdoor_warmth(self):
        """Both comfort-floor AND outdoor-warm conditions true — comfort-floor path wins (no paused_by_door)."""
        engine = _make_nat_vent_engine(indoor_temp=70.0)
        engine._last_outdoor_temp = 80.0  # above threshold 78 too
        with patch(_PATCH_CALL_LATER), patch(_DT_NOW_PATH, return_value=_FIXED_NOW):
            asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        # Comfort-floor path does NOT set paused_by_door; outdoor-warmth path does
        assert engine._paused_by_door is False
        assert engine.natural_vent.active is False

        fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(fan_calls) == 1
        assert fan_calls[0][0][2]["fan_mode"] == "auto"

    def test_comfort_floor_exit_without_classification_only_deactivates_fan(self):
        """No current classification → fan deactivated but no set_hvac_mode call."""
        engine = _make_nat_vent_engine(indoor_temp=70.0)
        engine._current_classification = None
        with patch(_PATCH_CALL_LATER), patch(_DT_NOW_PATH, return_value=_FIXED_NOW):
            asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        assert engine.natural_vent.active is False

        fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(fan_calls) == 1
        assert fan_calls[0][0][2]["fan_mode"] == "auto"

        assert len(_get_service_calls(engine, "climate", "set_hvac_mode")) == 0

    def test_comfort_floor_exit_arms_the_floor_when_classification_off(self):
        """Classification hvac_mode='off' (a mild day) → fan deactivated AND the comfort floor armed (Issue #1208).

        Rewritten from ``..._skips_hvac_restore_when_classification_off``: that name pinned the bug. The "off" label
        is not a plan to leave HVAC off -- Climate Advisor arms the comfort band on mild/warm days every cycle -- so
        a house that fell to its comfort floor while ventilating must have heat armed, exactly as on a cool day.
        The old assertion (no mode write) let the cooled house sit with the thermostat Off until the next cycle."""
        cls_off = object.__new__(DayClassification)
        cls_off.day_type = DAY_TYPE_MILD
        cls_off.trend_direction = "stable"
        cls_off.trend_magnitude = 0.0
        cls_off.today_high = 65.0
        cls_off.today_low = 50.0
        cls_off.tomorrow_high = 65.0
        cls_off.tomorrow_low = 50.0
        cls_off.hvac_mode = "off"
        cls_off.pre_condition = False
        cls_off.pre_condition_target = 0.0
        cls_off.windows_recommended = False
        cls_off.window_open_time = None
        cls_off.window_close_time = None
        cls_off.setback_modifier = 0.0
        cls_off.window_opportunity_morning = False
        cls_off.window_opportunity_evening = False

        engine = _make_nat_vent_engine(indoor_temp=70.0)
        engine._current_classification = cls_off
        with patch(_PATCH_CALL_LATER), patch(_DT_NOW_PATH, return_value=_FIXED_NOW):
            asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(fan_calls) == 1
        assert fan_calls[0][0][2]["fan_mode"] == "auto"

        hvac_calls = _get_service_calls(engine, "climate", "set_hvac_mode")
        assert [c[0][2]["hvac_mode"] for c in hvac_calls] == ["heat"]

    def test_comfort_floor_exit_emits_event(self):
        """Comfort-floor exit fires the nat_vent_comfort_floor_exit event with indoor_temp payload.

        Note: _start_grace_period also fires a grace_started event, so call_count may be > 1.
        We assert the specific nat_vent_comfort_floor_exit event was emitted with correct payload.
        """
        engine = _make_nat_vent_engine(indoor_temp=70.0)
        engine._emit_event_callback = MagicMock()
        with patch(_PATCH_CALL_LATER), patch(_DT_NOW_PATH, return_value=_FIXED_NOW):
            asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        # Extract all event names fired
        event_names = [call[0][0] for call in engine._emit_event_callback.call_args_list]
        assert "nat_vent_comfort_floor_exit" in event_names

        # Verify the payload of the nat_vent_comfort_floor_exit event
        comfort_floor_call = next(
            call for call in engine._emit_event_callback.call_args_list if call[0][0] == "nat_vent_comfort_floor_exit"
        )
        assert "indoor_temp" in comfort_floor_call[0][1]
        assert "fan_device" in comfort_floor_call[0][1], "Issue #402: exit events must identify the fan mechanism"

    def test_comfort_floor_exit_arms_reactivation_lockout(self):
        """Issue #739: check_natural_vent_conditions()'s own COMFORT_FLOOR branch bypasses
        _exit_nat_vent() entirely (it calls _deactivate_fan() directly, per the Issue #620
        note above), so it never armed _nat_vent_outdoor_exit_time — the field the
        reactivation lockout reads. Production incident (2026-08-22): this exit fired with a
        monitored window still open, and the WHF reactivated within a minute on a ~1F uptick,
        immediately re-breaching the floor it had just exited to protect. Fixed to set the
        exit time directly, matching the AWAY_CEILING branch in the same method."""
        engine = _make_nat_vent_engine(indoor_temp=70.0)
        assert engine.natural_vent.outdoor_exit_time is None
        with patch(_PATCH_CALL_LATER), patch(_DT_NOW_PATH, return_value=_FIXED_NOW):
            asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        assert engine.natural_vent.active is False
        assert engine.natural_vent.outdoor_exit_time is not None, (
            "Issue #739: COMFORT_FLOOR exit via check_natural_vent_conditions() must arm the "
            "same reactivation lockout as every sibling exit reason in this method"
        )

    def test_comfort_floor_check_skipped_when_not_in_nat_vent(self):
        """_natural_vent_active=False → no service calls even when indoor is below floor."""
        engine = _make_nat_vent_engine(indoor_temp=65.0)
        engine.natural_vent.active = False
        engine._paused_by_door = False
        asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        assert len(engine.hass.services.async_call.call_args_list) == 0
        assert engine.natural_vent.active is False


# ---------------------------------------------------------------------------
# _exit_nat_vent() restore branch must consult the shared family resolver
# (Issue #821 follow-up — project owner's own fix)
# ---------------------------------------------------------------------------


class TestExitNatVentRestoreConsultsResolver:
    """_deactivate_fan() restores HVAC mode via a blind replay of
    self._pre_fan_hvac_mode (whatever mode was active BEFORE nat-vent started),
    never consulting the shared family resolver — reproducing the original
    comfort-floor-defense bug through nat-vent's own most common exit path
    (OUTDOOR_RISE/CEILING_THRESHOLD/window-close all route through
    _exit_nat_vent(), unlike check_natural_vent_conditions()'s separate
    COMFORT_FLOOR branch, which already called _set_temperature_for_mode() on its
    own). The fix adds a follow-up _set_temperature_for_mode() call right after
    _deactivate_fan() in the sensors-closed restore branch.

    A full end-to-end golden/pending scenario
    (issue_821_exit_nat_vent_restore_defends_floor.json) exercises this too, but
    its own notes are explicit that reverting this exact fix does NOT make that
    scenario fail on its own — a later grace-period expiry independently
    re-triggers the same resolver moments later regardless, in that scenario's
    specific timeline. These direct unit tests are the ones that actually
    discriminate: they mock _set_temperature_for_mode() and assert it IS called,
    with the current classification, from exactly this call site.
    """

    def test_sensors_closed_restore_calls_set_temperature_for_mode(self):
        """The sensors-closed restore branch calls _set_temperature_for_mode()
        with the current classification, right after restoring the old mode."""
        engine = _make_nat_vent_engine(indoor_temp=67.0)
        engine._current_classification = _make_heat_classification()
        engine._current_classification.hvac_mode = "cool"
        engine._sensor_check_callback = lambda: False  # sensors all closed
        engine._set_temperature_for_mode = AsyncMock()

        asyncio.run(engine.natural_vent.exit_nat_vent(reason="test exit"))

        engine._set_temperature_for_mode.assert_awaited_once()
        call_args = engine._set_temperature_for_mode.call_args
        assert call_args[0][0] is engine._current_classification, (
            "Issue #821: the restore must consult the shared resolver via the CURRENT "
            "classification, not a stale snapshot"
        )

    def test_sensors_closed_restore_noop_when_no_current_classification(self):
        """Guard: no _current_classification (e.g. very early startup) must not
        call _set_temperature_for_mode() with None — matches every other real
        call site's own `if self._current_classification:` guard convention."""
        engine = _make_nat_vent_engine(indoor_temp=67.0)
        engine._current_classification = None
        engine._sensor_check_callback = lambda: False
        engine._set_temperature_for_mode = AsyncMock()

        asyncio.run(engine.natural_vent.exit_nat_vent(reason="test exit"))

        engine._set_temperature_for_mode.assert_not_awaited()

    def test_sensors_still_open_pause_branch_does_not_call_set_temperature_for_mode(self):
        """Regression guard: the PAUSE branch (sensor still open) must NOT restore
        anything — the fix is scoped to the sensors-closed restore branch only,
        per the project owner's explicit instruction not to touch the pause branch."""
        engine = _make_nat_vent_engine(indoor_temp=67.0)
        engine._current_classification = _make_heat_classification()
        engine._sensor_check_callback = lambda: True  # a monitored sensor is still open
        engine._set_temperature_for_mode = AsyncMock()

        asyncio.run(engine.natural_vent.exit_nat_vent(reason="test exit"))

        engine._set_temperature_for_mode.assert_not_awaited()


# ---------------------------------------------------------------------------
# _set_hvac_mode("off") → assert fan_mode=auto (Issue #113)
# ---------------------------------------------------------------------------


class TestSetHvacModeOffFanAssert:
    """When CA sets hvac_mode=off, it should also assert fan_mode=auto for HVAC-
    controlled fans so post-heat blowdown fans don't linger in untracked state."""

    def _make_engine_with_fan_mode(self, fan_mode: str) -> AutomationEngine:
        engine = _make_automation_engine(
            config_overrides={
                CONF_FAN_MODE: fan_mode,
                "climate_entity": "climate.thermostat",
            }
        )
        engine.climate_entity = "climate.thermostat"
        return engine

    def test_set_hvac_off_asserts_fan_auto_for_hvac_fan_mode(self):
        """hvac_mode=off + fan_mode=hvac_fan → set_fan_mode('auto') is called."""
        engine = self._make_engine_with_fan_mode(FAN_MODE_HVAC)
        asyncio.run(engine._set_hvac_mode("off", reason="warm day"))

        fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(fan_calls) == 1, f"Expected 1 set_fan_mode call; got {fan_calls}"
        assert fan_calls[0][0][2]["fan_mode"] == "auto"

    def test_set_hvac_off_asserts_fan_auto_for_both_fan_mode(self):
        """hvac_mode=off + fan_mode=both → set_fan_mode('auto') is called."""
        engine = self._make_engine_with_fan_mode(FAN_MODE_BOTH)
        asyncio.run(engine._set_hvac_mode("off", reason="warm day"))

        fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(fan_calls) == 1
        assert fan_calls[0][0][2]["fan_mode"] == "auto"

    def test_set_hvac_off_no_fan_call_when_fan_disabled(self):
        """hvac_mode=off + fan_mode=disabled → no set_fan_mode call."""
        engine = self._make_engine_with_fan_mode(FAN_MODE_DISABLED)
        asyncio.run(engine._set_hvac_mode("off", reason="warm day"))

        fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(fan_calls) == 0, "No fan call when fan feature is disabled"

    def test_set_hvac_off_no_fan_call_for_whole_house_fan(self):
        """hvac_mode=off + fan_mode=whole_house → no set_fan_mode on climate entity."""
        engine = self._make_engine_with_fan_mode(FAN_MODE_WHOLE_HOUSE)
        asyncio.run(engine._set_hvac_mode("off", reason="warm day"))

        # Whole-house fans use a separate entity (fan.attic) — no climate set_fan_mode
        fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(fan_calls) == 0

    def test_set_hvac_heat_does_not_assert_fan_auto(self):
        """hvac_mode=heat (not off) → no set_fan_mode call."""
        engine = self._make_engine_with_fan_mode(FAN_MODE_HVAC)
        asyncio.run(engine._set_hvac_mode("heat", reason="morning restore"))

        fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(fan_calls) == 0, "set_fan_mode should only fire when mode=off"

    def test_nat_vent_flow_still_activates_fan_after_hvac_off(self):
        """Natural vent: _set_hvac_mode('off') then _activate_fan() → fan ends up on."""
        engine = self._make_engine_with_fan_mode(FAN_MODE_HVAC)

        async def _run():
            await engine._set_hvac_mode("off", reason="nat vent start")
            await engine.fan_owner.activate(reason="nat vent circulation")

        asyncio.run(_run())

        # The last set_fan_mode call must be "on" (activate overrides the auto)
        fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(fan_calls) == 2  # first "auto" from _set_hvac_mode, then "on" from _activate_fan
        assert fan_calls[0][0][2]["fan_mode"] == "auto"
        assert fan_calls[1][0][2]["fan_mode"] == "on"
        assert engine.fan_owner.active is True


# ---------------------------------------------------------------------------
# Fix 1 (Issue #134): _set_hvac_mode("off") must not clobber active nat-vent
# ---------------------------------------------------------------------------


class TestSetHvacModeOffNatVentGuard:
    """When nat-vent is already active, _set_hvac_mode("off") must NOT assert
    fan_mode=auto — doing so silently stops the fan while CA believes it's on."""

    def _make_engine_nat_vent_active(self, fan_mode: str) -> AutomationEngine:
        engine = _make_automation_engine(
            config_overrides={
                CONF_FAN_MODE: fan_mode,
                "climate_entity": "climate.thermostat",
            }
        )
        engine.climate_entity = "climate.thermostat"
        engine.natural_vent.active = True
        engine.fan_owner.active = True
        return engine

    def test_nat_vent_active_hvac_off_does_not_assert_fan_auto(self):
        """nat-vent active + _set_hvac_mode('off') → NO set_fan_mode call (Issue #134)."""
        engine = self._make_engine_nat_vent_active(FAN_MODE_HVAC)
        asyncio.run(engine._set_hvac_mode("off", reason="daily classification"))

        fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(fan_calls) == 0, (
            f"_set_hvac_mode('off') must not assert fan_mode=auto when nat-vent is active; got {fan_calls}"
        )
        assert engine.natural_vent.active is True

    def test_nat_vent_active_fan_mode_both_no_clobber(self):
        """nat-vent active + fan_mode=both + hvac_mode=off → no set_fan_mode call."""
        engine = self._make_engine_nat_vent_active(FAN_MODE_BOTH)
        asyncio.run(engine._set_hvac_mode("off", reason="daily classification"))

        fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(fan_calls) == 0
        assert engine.natural_vent.active is True

    def test_nat_vent_inactive_hvac_off_still_asserts_fan_auto(self):
        """nat-vent NOT active + _set_hvac_mode('off') → set_fan_mode('auto') fires as before."""
        engine = _make_automation_engine(
            config_overrides={
                CONF_FAN_MODE: FAN_MODE_HVAC,
                "climate_entity": "climate.thermostat",
            }
        )
        engine.climate_entity = "climate.thermostat"
        engine.natural_vent.active = False

        asyncio.run(engine._set_hvac_mode("off", reason="daily classification"))

        fan_calls = _get_service_calls(engine, "climate", "set_fan_mode")
        assert len(fan_calls) == 1
        assert fan_calls[0][0][2]["fan_mode"] == "auto"


# ---------------------------------------------------------------------------
# Fix 2 (Issue #134): comfort-ceiling override in check_natural_vent_conditions
# ---------------------------------------------------------------------------


def _make_grace_nat_vent_engine(indoor_temp: float, grace_active: bool = True) -> AutomationEngine:
    """Engine with both nat-vent flags False (fan exited at comfort floor) and grace active."""
    engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
    engine.natural_vent.active = False
    engine._paused_by_door = False
    engine._grace_active = grace_active
    engine.fan_owner.active = False
    engine.fan_owner.override_active = False
    engine._last_outdoor_temp = 65.0  # cool enough for nat-vent (< comfort_cool + delta)

    mock_cs = MagicMock()
    mock_cs.attributes = {"current_temperature": indoor_temp, "fan_modes": ["auto", "on"]}
    mock_cs.state = "off"
    engine.hass.states.get.return_value = mock_cs

    return engine


class TestCheckNatVentGraceComfortCeiling:
    """Fix 2: grace period must not block nat-vent re-evaluation when indoor > comfort_cool.

    Before the fix, check_natural_vent_conditions() returned immediately when both
    _paused_by_door and _natural_vent_active were False — even if indoor was overheating.
    """

    def test_grace_active_indoor_above_comfort_cool_blocks_nat_vent_for_hvac_fan(self):
        """grace=True, indoor=76 > comfort_cool=75, FAN_MODE_HVAC → nat-vent does NOT activate.

        Issue #392 Fix 1: for FAN_MODE_HVAC, the ceiling threshold (comfort_cool, since
        aggressive_savings is off here) is still a valid handoff point to AC — fan and
        compressor coexist safely for this archetype (band stays armed, Issue #249).
        Once indoor exceeds the ceiling, reactivation must be BLOCKED so the compressor
        (not the fan) handles the excess heat, matching the ODE ceiling guard's own
        dormancy condition (`indoor <= ceiling_threshold`). This is the mirror image of
        the FAN_MODE_WHOLE_HOUSE case (test_grace_active_whole_house_fan_ignores_ceiling
        below), where the ceiling does not apply because WHF is direction-only.

        Before Issue #392's archetype-aware ceiling fix, this test asserted the opposite
        (nat-vent activates) — that was correct only for the (untested-for-archetype)
        general case, but wrong once FAN_MODE_HVAC's ceiling-escalation contract is
        applied to the four reactivation gates, not just the ODE guard.
        """
        engine = _make_grace_nat_vent_engine(indoor_temp=76.0, grace_active=True)
        with patch(_PATCH_CALL_LATER):
            asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        assert engine.natural_vent.active is False, (
            "FAN_MODE_HVAC: indoor (76) > ceiling_threshold (comfort_cool=75) must block "
            "nat-vent reactivation — compressor should take over, not the fan"
        )

    def test_grace_active_whole_house_fan_ignores_ceiling(self):
        """grace=True, indoor=76 > comfort_cool=75, FAN_MODE_WHOLE_HOUSE, outdoor cool → activates.

        Issue #392 Fix 1: WHF's ceiling_threshold is always None (mutually exclusive with
        AC, direction-only convergence) — the comfort ceiling never blocks WHF reactivation,
        only the outdoor/indoor direction primary gate does. Outdoor (65) < indoor (76), so
        nat-vent must activate despite indoor being well past the comfort ceiling.
        """
        engine = _make_grace_nat_vent_engine(indoor_temp=76.0, grace_active=True)
        engine.config[CONF_FAN_MODE] = FAN_MODE_WHOLE_HOUSE

        with patch(_PATCH_CALL_LATER):
            asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        assert engine.natural_vent.active is True, (
            "FAN_MODE_WHOLE_HOUSE: ceiling_threshold is None, so indoor > comfort_cool must "
            "NOT block reactivation as long as outdoor < indoor"
        )

    def test_grace_active_outdoor_too_warm_no_nat_vent(self):
        """grace=True, indoor=76 > comfort_cool, but outdoor=74 is above threshold (75+3=78) — activates."""
        engine = _make_grace_nat_vent_engine(indoor_temp=76.0, grace_active=True)
        engine._last_outdoor_temp = 79.0  # above threshold — nat-vent should not fire
        with patch(_PATCH_CALL_LATER):
            asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        assert engine.natural_vent.active is False

    def test_grace_active_indoor_at_comfort_cool_no_nat_vent(self):
        """grace=True, indoor=75 == comfort_cool=75 → comfort ceiling not breached → no nat-vent."""
        engine = _make_grace_nat_vent_engine(indoor_temp=75.0, grace_active=True)
        with patch(_PATCH_CALL_LATER):
            asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        assert engine.natural_vent.active is False, (
            "Comfort ceiling is not breached at exactly comfort_cool — grace should hold"
        )

    def test_grace_active_indoor_below_comfort_cool_no_nat_vent(self):
        """grace=True, indoor=73 < comfort_cool=75 → comfort ceiling not breached → no nat-vent."""
        engine = _make_grace_nat_vent_engine(indoor_temp=73.0, grace_active=True)
        with patch(_PATCH_CALL_LATER):
            asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        assert engine.natural_vent.active is False

    def test_no_grace_indoor_above_comfort_cool_no_fallthrough(self):
        """grace=False, indoor=76 — no grace, so normal early-return applies → no nat-vent."""
        engine = _make_grace_nat_vent_engine(indoor_temp=76.0, grace_active=False)
        with patch(_PATCH_CALL_LATER):
            asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        assert engine.natural_vent.active is False


def _make_idle_reactivation_engine(
    hvac_state: str, hvac_action: str, indoor_temp: float = 71.0, outdoor_temp: float = 60.0
) -> AutomationEngine:
    """Engine with neither nat-vent flag set, a sensor open, and a given thermostat state.

    comfort_heat=68, comfort_cool=74 (default overrides) so indoor=71 is above the
    Issue #775 daytime reactivation floor ((68+74)/2-1=70, this site is a genuine
    reactivation-after-exit path) and outdoor=60 < indoor - hysteresis, satisfying the
    reactivation condition itself — the only variable under test is whether the
    HVAC-state gate permits re-evaluation to run.
    """
    engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, "comfort_heat": 68.0, "comfort_cool": 74.0})
    engine.natural_vent.active = False
    engine._paused_by_door = False
    engine._grace_active = False
    engine.fan_owner.active = False
    engine.fan_owner.override_active = False
    engine._last_outdoor_temp = outdoor_temp
    engine._sensor_check_callback = lambda: True
    engine.fan_owner.activate = AsyncMock()
    # Issue #1597/#1606: the hold returns what the thermostat holds; the re-check start row reports it.
    engine.natural_vent.apply_nat_vent_hvac_state = AsyncMock(return_value=ComfortModeWrite(family="off"))
    engine._emit_event_callback = MagicMock()

    mock_cs = MagicMock()
    mock_cs.attributes = {"current_temperature": indoor_temp, "hvac_action": hvac_action}
    mock_cs.state = hvac_state
    engine.hass.states.get.return_value = mock_cs

    return engine


class TestIdleReactivationGate:
    """Issue #244 idle re-eval gate, widened in Issue #402 to check hvac_action instead of

    the literal armed mode. _apply_comfort_band() legitimately arms 'cool' mode as a ceiling
    backstop once nat-vent releases HVAC ownership — but that permanently blocked this
    reactivation path even when the compressor was never actually running (hvac_action
    stayed 'idle' because indoor never reached the armed ceiling). Occupant impact: WHF
    silently stopped controlling the home for hours overnight once this armed-but-idle state
    was reached, despite outdoor conditions remaining ideal for free cooling.
    """

    def test_reactivates_when_mode_off(self):
        """REGRESSION GUARD: the original case — thermostat mode literally 'off' — still works."""
        engine = _make_idle_reactivation_engine(hvac_state="off", hvac_action="off")
        with patch(_PATCH_CALL_LATER):
            asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        engine.fan_owner.activate.assert_awaited()
        assert engine.natural_vent.active is True

    def test_reactivates_when_mode_cool_but_action_idle(self):
        """THE FIX: mode='cool' (ceiling backstop armed) but hvac_action='idle' (compressor

        not actually running) must still permit reactivation — this is exactly the state
        _apply_comfort_band() leaves the thermostat in after a nat-vent floor-exit.
        """
        engine = _make_idle_reactivation_engine(hvac_state="cool", hvac_action="idle")
        with patch(_PATCH_CALL_LATER):
            asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        engine.fan_owner.activate.assert_awaited()
        assert engine.natural_vent.active is True

    def test_hands_over_when_mode_cool_and_action_cooling(self):
        """Issue #1540 (supersedes the #244/#402 'never while the compressor runs' guard): the AC is

        actively cooling (hvac_action='cooling') into a settled open window while the outside air
        can do the job. Household rule 3 forbids cooling into the opening, so the idle-open path
        must hand over to the fan instead of leaving the AC running. The occupant-override and
        comfort-floor refusals are covered in test_open_window_calling_compressor_1540.py.
        """
        engine = _make_idle_reactivation_engine(hvac_state="cool", hvac_action="cooling")
        with patch(_PATCH_CALL_LATER):
            asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        engine.fan_owner.activate.assert_awaited()
        assert engine.natural_vent.active is True


# ---------------------------------------------------------------------------
# Issue #327: fan_thermostat_check + reconcile_fan_on_startup
# ---------------------------------------------------------------------------


class TestFanThermostatCheck:
    """Thermostatic fast-loop that stops a running CA fan (Issue #327)."""

    def _engine(self, **cfg):
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, **cfg})
        engine.fan_owner.deactivate = AsyncMock()
        engine._emit_event_callback = MagicMock()
        engine._current_classification = None
        return engine

    def test_keeps_fan_when_outdoor_below_indoor(self):
        """REGRESSION GUARD: outdoor 71 / indoor 72 (1°F favorable gradient) must KEEP the fan.

        The original Check-1 used ``outdoor >= indoor - hysteresis`` (71 >= 71) and stopped here,
        killing nat-vent the instant it activated. The stop must fire only at outdoor >= indoor.
        """
        engine = self._engine()
        engine.natural_vent.active = True
        engine.fan_owner.active = True

        asyncio.run(engine.natural_vent.fan_thermostat_check(indoor=72.0, outdoor=71.0, trigger="test"))

        engine.fan_owner.deactivate.assert_not_awaited()
        assert engine.natural_vent.active is True

    def test_stops_natvent_and_emits_outdoor_rise_exit(self):
        """outdoor >= indoor while nat-vent active → deactivate + nat_vent_outdoor_rise_exit.

        Issue #418: this now routes through the canonical _exit_nat_vent() choke point
        (Issue #411) instead of hand-rolling _natural_vent_active/_paused_by_door/
        _deactivate_fan() inline. A monitored sensor is still open (matching the real
        precondition — nat-vent can't be active without one), so _exit_nat_vent() must
        pause rather than restore HVAC into an open window: restore_hvac=False,
        _paused_by_door=True, _pre_pause_mode captured, and the outdoor-exit lockout
        timer set (set_outdoor_exit_time=True).
        """
        engine = self._engine()
        engine.natural_vent.active = True
        engine.fan_owner.active = True
        engine._sensor_check_callback = lambda: True  # window that started nat-vent is still open

        asyncio.run(engine.natural_vent.fan_thermostat_check(indoor=72.0, outdoor=72.5, trigger="test"))

        engine.fan_owner.deactivate.assert_awaited()
        call_kwargs = engine.fan_owner.deactivate.call_args[1]
        assert call_kwargs.get("restore_hvac") is False, (
            f"Issue #418: sensor still open -- must not restore HVAC into it; got: {call_kwargs}"
        )
        assert engine.natural_vent.active is False
        assert engine._paused_by_door is True
        # Issue #1225 item 5 (supersedes #418 here): the Off-hold wrote Off at this exit, so nothing is left to restore
        # (closing the window re-arms through the selector in one write); the mocked state still reads "cool".
        assert engine._pre_pause_mode is None, "the Off-hold wrote Off: no restore mode is recorded"
        assert engine.natural_vent.outdoor_exit_time is not None, (
            "Issue #418: set_outdoor_exit_time=True must set the reactivation lockout timer"
        )
        events = [c.args[0] for c in engine._emit_event_callback.call_args_list]
        assert "nat_vent_outdoor_rise_exit" in events
        payload = next(
            c.args[1] for c in engine._emit_event_callback.call_args_list if c.args[0] == "nat_vent_outdoor_rise_exit"
        )
        assert "fan_device" in payload, "Issue #402: exit events must identify the fan mechanism"

    def test_stops_natvent_restores_hvac_when_no_sensor_open(self):
        """Issue #418 regression: if no sensor is known open, _exit_nat_vent() must
        restore HVAC (not pause) and start a grace period — the fast-loop path must not
        strand HVAC off with no notion of when to resume, unlike the pre-fix code which
        unconditionally set _paused_by_door=True regardless of sensor state.
        """
        engine = self._engine()
        engine.natural_vent.active = True
        engine.fan_owner.active = True
        engine._sensor_check_callback = None

        asyncio.run(engine.natural_vent.fan_thermostat_check(indoor=72.0, outdoor=72.5, trigger="test"))

        engine.fan_owner.deactivate.assert_awaited()
        call_kwargs = engine.fan_owner.deactivate.call_args[1]
        assert call_kwargs.get("restore_hvac", True) is True
        assert engine._grace_active is True
        assert engine._last_resume_source == "automation"

    def test_stops_non_natvent_fan_without_natvent_event(self):
        """A non-nat-vent running fan stops on outdoor>=indoor with a generic reason (no nat-vent event)."""
        engine = self._engine()
        engine.natural_vent.active = False
        engine.fan_owner.active = True

        asyncio.run(engine.natural_vent.fan_thermostat_check(indoor=72.0, outdoor=73.0, trigger="test"))

        engine.fan_owner.deactivate.assert_awaited()
        events = [c.args[0] for c in engine._emit_event_callback.call_args_list]
        assert "nat_vent_outdoor_rise_exit" not in events

    def test_stop_deactivate_arms_reactivation_lockout(self):
        """Issue #641: STOP_DEACTIVATE (this branch, the non-nat-vent-specific direction-
        reversal stop) is documented in its own code comment as 'the exact same boundary
        condition' as STOP_VIA_NAT_VENT_EXIT — found during this issue's coverage audit to
        be missing the same set_outdoor_exit_time=True lockout its sibling already has,
        letting outdoor hover near the indoor boundary flip-flop this exit against
        reactivation. Fixed to match its sibling."""
        engine = self._engine()
        engine.natural_vent.active = False
        engine.fan_owner.active = True

        asyncio.run(engine.natural_vent.fan_thermostat_check(indoor=72.0, outdoor=73.0, trigger="test"))

        assert engine.natural_vent.outdoor_exit_time is not None, (
            "STOP_DEACTIVATE must arm the same reactivation lockout as its sibling STOP_VIA_NAT_VENT_EXIT branch"
        )

    def test_stop_cooled_to_floor_arms_reactivation_lockout(self):
        """Issue #755: STOP_COOLED_TO_FLOOR previously omitted set_outdoor_exit_time=True on
        the same "self-complementary at a fixed reading" reasoning already disproven for
        nat_vent_temperature_check()'s COMFORT_FLOOR exit (Issue #696) — indoor legitimately
        drifts across the floor between ticks in production, and this tick-level check fires
        on every sensor update (a higher-frequency trigger than #696's), so the exposure
        window is at least as wide. Fixed to match its two sibling branches above."""
        engine = self._engine()
        engine.natural_vent.active = True
        engine.fan_owner.active = True
        engine._sensor_check_callback = lambda: True  # window still open at exit

        asyncio.run(engine.natural_vent.fan_thermostat_check(indoor=68.0, outdoor=60.0, trigger="test"))

        engine.fan_owner.deactivate.assert_awaited()
        assert engine.natural_vent.active is False
        assert engine.natural_vent.outdoor_exit_time is not None, (
            "Issue #755: STOP_COOLED_TO_FLOOR must arm the same reactivation lockout as its "
            "STOP_VIA_NAT_VENT_EXIT/STOP_DEACTIVATE siblings"
        )

    def test_noop_when_override_active(self):
        """Manual fan override in effect → fast loop is a no-op (user has control)."""
        engine = self._engine()
        engine.fan_owner.active = True
        engine.natural_vent.active = True
        engine.fan_owner.override_active = True

        asyncio.run(engine.natural_vent.fan_thermostat_check(indoor=72.0, outdoor=80.0, trigger="test"))

        engine.fan_owner.deactivate.assert_not_awaited()

    def test_noop_when_no_fan_active(self):
        """No CA fan active → no-op even if outdoor is warm."""
        engine = self._engine()
        engine.fan_owner.active = False
        engine.natural_vent.active = False

        asyncio.run(engine.natural_vent.fan_thermostat_check(indoor=72.0, outdoor=80.0, trigger="test"))

        engine.fan_owner.deactivate.assert_not_awaited()

    # -----------------------------------------------------------------
    # Issue #402: Check 2's hard floor must be sleep-aware, mirroring the
    # #374 fix already applied to check_natural_vent_conditions(). Before this
    # fix, this tick-level check always used the flat comfort_heat floor and —
    # because it fires far more often than the 30-min classification cycle —
    # always preempted nat_vent_temperature_check()'s correct sleep-window
    # cycling, permanently ending nat-vent sessions at comfort_heat overnight
    # instead of letting them cycle around the (lower) sleep floor.
    # -----------------------------------------------------------------

    _DT_NOW_PATH = "custom_components.climate_advisor.automation.dt_util.now"
    _SLEEP_NOW = datetime(2026, 7, 21, 2, 0, 0)  # 02:00 — inside 22:30-07:00 sleep window

    def _sleep_engine(self, **cfg):
        engine = self._engine(
            comfort_heat=68.0,
            comfort_cool=74.0,
            sleep_heat=64.0,
            sleep_time="22:30",
            wake_time="07:00",
            nat_vent_hysteresis_f=1.0,
            **cfg,
        )
        return engine

    def test_sleep_window_does_not_stop_at_comfort_heat(self):
        """Occupant: overnight, WHF must keep running past comfort_heat (68°F) — it should

        only stop at the sleep floor (sleep_heat - hysteresis = 63°F), not the flat daytime
        comfort_heat floor. This is the exact regression from Issue #402 — before the fix,
        indoor=68 during the sleep window incorrectly ended the whole nat-vent session here.
        """
        engine = self._sleep_engine()
        engine.natural_vent.active = True
        engine.fan_owner.active = True

        with patch(self._DT_NOW_PATH, return_value=self._SLEEP_NOW):
            asyncio.run(engine.natural_vent.fan_thermostat_check(indoor=68.0, outdoor=60.0, trigger="test"))

        engine.fan_owner.deactivate.assert_not_awaited()
        assert engine.natural_vent.active is True

    def test_sleep_window_stops_at_sleep_floor(self):
        """Occupant: WHF should still stop if indoor genuinely reaches the sleep floor

        (sleep_heat - hysteresis = 64-1 = 63°F) — the safety net still works, just at the
        correct sleep-aware threshold instead of the daytime one.
        """
        engine = self._sleep_engine()
        engine.natural_vent.active = True
        engine.fan_owner.active = True

        with patch(self._DT_NOW_PATH, return_value=self._SLEEP_NOW):
            asyncio.run(engine.natural_vent.fan_thermostat_check(indoor=63.0, outdoor=60.0, trigger="test"))

        engine.fan_owner.deactivate.assert_awaited()
        assert engine.natural_vent.active is False

    def test_daytime_still_stops_at_comfort_heat(self):
        """REGRESSION GUARD: daytime behavior is unchanged — comfort_heat (68°F) still ends

        the session outside the sleep window.
        """
        engine = self._sleep_engine()
        engine.natural_vent.active = True
        engine.fan_owner.active = True

        with (
            patch("custom_components.climate_advisor.natural_ventilation._in_sleep_window", return_value=False),
            patch("custom_components.climate_advisor.fan_owner._in_sleep_window", return_value=False),
        ):
            asyncio.run(engine.natural_vent.fan_thermostat_check(indoor=68.0, outdoor=60.0, trigger="test"))

        engine.fan_owner.deactivate.assert_awaited()
        assert engine.natural_vent.active is False


class TestThermoBackstopTask:
    """Issue #402 follow-up: the existing 5-minute backstop timer (Issue #327) must also

    re-evaluate nat-vent cycling (nat_vent_temperature_check), not just the coarser hard
    floor (fan_thermostat_check). nat_vent_temperature_check has no timer of its own —
    it's only invoked when the thermostat's current_temperature attribute produces a
    distinct change event — so without this, indoor could sit below the cycling
    off-threshold for minutes with nothing re-checking. Confirmed against live production
    data: the fan ran ~4+ minutes past its cycling off-threshold before a fresh temperature
    tick happened to arrive.
    """

    def _engine(self, **cfg):
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, **cfg})
        engine.natural_vent.fan_thermostat_check = AsyncMock()
        engine.natural_vent.nat_vent_temperature_check = AsyncMock()
        engine.fan_owner.start_fan_thermo_backstop = MagicMock()
        engine._get_indoor_temp_f = MagicMock(return_value=69.0)
        engine._last_outdoor_temp = 65.0
        return engine

    def test_backstop_invokes_nat_vent_cycling_check_when_active(self):
        """When nat-vent is active, the backstop tick must also call

        nat_vent_temperature_check with the current indoor reading.
        """
        engine = self._engine()
        engine.natural_vent.active = True
        engine.fan_owner.active = True

        asyncio.run(engine.fan_owner._thermo_backstop_task())

        engine.natural_vent.nat_vent_temperature_check.assert_awaited_once_with(69.0, outdoor=65.0)

    def test_backstop_skips_nat_vent_check_when_not_active(self):
        """REGRESSION GUARD: when nat-vent is not active (e.g. a plain HVAC-fan-only

        session), the backstop must not call nat_vent_temperature_check at all.
        """
        engine = self._engine()
        engine.natural_vent.active = False
        engine.fan_owner.active = True

        asyncio.run(engine.fan_owner._thermo_backstop_task())

        engine.natural_vent.nat_vent_temperature_check.assert_not_awaited()

    def test_backstop_still_calls_fan_thermostat_check(self):
        """REGRESSION GUARD: the existing fan_thermostat_check() backstop call must be

        unaffected by this addition.
        """
        engine = self._engine()
        engine.natural_vent.active = True
        engine.fan_owner.active = True

        asyncio.run(engine.fan_owner._thermo_backstop_task())

        engine.natural_vent.fan_thermostat_check.assert_awaited_once_with(indoor=69.0, outdoor=65.0, trigger="timer")

    def test_backstop_skips_nat_vent_check_when_indoor_unavailable(self):
        """nat_vent_temperature_check requires a float — must not be called with None."""
        engine = self._engine()
        engine._get_indoor_temp_f = MagicMock(return_value=None)
        engine.natural_vent.active = True
        engine.fan_owner.active = True

        asyncio.run(engine.fan_owner._thermo_backstop_task())

        engine.natural_vent.nat_vent_temperature_check.assert_not_awaited()


# ---------------------------------------------------------------------------
# Issue #423: self-healing physical-state drift correction
# ---------------------------------------------------------------------------


class TestReconcileFanPhysicalDrift:
    """_reconcile_fan_physical_drift() — self-corrects a stale _fan_active (Issue #423)."""

    def _engine(
        self,
        fan_mode=FAN_MODE_WHOLE_HOUSE,
        physical_state=False,
        recent_command=False,
        sensor_open=True,
        climate_fan_mode="auto",
        climate_hvac_action="",
    ):
        engine = _make_automation_engine({CONF_FAN_MODE: fan_mode})
        engine.fan_owner.physical_state = MagicMock(return_value=physical_state)
        engine.fan_owner.recent_command = MagicMock(return_value=recent_command)
        engine.fan_owner._clear_fan_flags_and_start_grace = MagicMock()
        # Issue #561: default represents a legitimate open-window session experiencing a
        # physical-state hiccup (the scenario this whole class is about) — sensor_open=False
        # is exercised by its own dedicated test below.
        engine._sensor_check_callback = MagicMock(return_value=sensor_open)
        # Issue #988: FAN_MODE_HVAC's ground truth is read directly from the climate entity's
        # own attributes, not the WHF physical-state callback above.
        _cs = MagicMock()
        _cs.attributes = {"fan_mode": climate_fan_mode, "hvac_action": climate_hvac_action}
        engine.hass.states.get = MagicMock(return_value=_cs)
        return engine

    def test_noop_when_fan_not_active(self):
        """_fan_active already False — nothing to reconcile, no-op."""
        engine = self._engine()
        engine.fan_owner.active = False

        engine.fan_owner._reconcile_physical_drift()

        engine.fan_owner._clear_fan_flags_and_start_grace.assert_not_called()
        engine.fan_owner.physical_state.assert_not_called()

    def test_noop_for_hvac_mode_when_thermostat_agrees(self):
        """Issue #988: FAN_MODE_HVAC now participates in drift reconciliation, but a
        thermostat that agrees the fan is running produces no correction."""
        engine = self._engine(fan_mode=FAN_MODE_HVAC, climate_fan_mode="on")
        engine.fan_owner.active = True

        engine.fan_owner._reconcile_physical_drift()

        engine.fan_owner._clear_fan_flags_and_start_grace.assert_not_called()
        assert engine.fan_owner.fan_drift_tick_count == 0

    def test_hvac_mode_second_consecutive_drift_tick_corrects(self):
        """Issue #988: mirrors test_second_consecutive_drift_tick_corrects for FAN_MODE_HVAC —
        two consecutive ticks of the thermostat's own attributes disagreeing with _fan_active
        self-correct, without sending a redundant hardware command (the ground truth just
        confirmed the same entity a command would target is already off)."""
        engine = self._engine(fan_mode=FAN_MODE_HVAC, climate_fan_mode="auto")
        engine.fan_owner.active = True
        engine.natural_vent.active = True

        engine.fan_owner._reconcile_physical_drift()
        engine.fan_owner._reconcile_physical_drift()

        engine.fan_owner._clear_fan_flags_and_start_grace.assert_called_once_with(
            reason="physical-state drift confirmed over 2 backstop ticks",
            trigger_label="physical_drift_correction",
            preserve_nat_vent_session=True,
            source="automation",
        )
        assert engine.fan_owner.fan_drift_tick_count == 0
        engine.hass.async_create_task.assert_not_called()

    def test_hvac_mode_first_drift_tick_does_not_correct(self):
        """First tick of disagreement only logs — does not correct yet (2-tick guard),
        same as the WHF archetype."""
        engine = self._engine(fan_mode=FAN_MODE_HVAC, climate_fan_mode="auto")
        engine.fan_owner.active = True

        engine.fan_owner._reconcile_physical_drift()

        engine.fan_owner._clear_fan_flags_and_start_grace.assert_not_called()
        assert engine.fan_owner.fan_drift_tick_count == 1

    def test_hvac_mode_noop_on_recent_ca_command_echo(self):
        """A CA fan command was issued in the last 30s — skip, matches the WHF guard."""
        engine = self._engine(fan_mode=FAN_MODE_HVAC, climate_fan_mode="auto", recent_command=True)
        engine.fan_owner.active = True

        engine.fan_owner._reconcile_physical_drift()

        engine.fan_owner._clear_fan_flags_and_start_grace.assert_not_called()
        assert engine.fan_owner.fan_drift_tick_count == 0

    def test_both_mode_ground_truth_stays_whf_only(self):
        """Issue #988 scope note: FAN_MODE_BOTH must keep sourcing drift ground truth from
        the WHF physical-state callback, not the thermostat's attributes — BOTH's
        two-mechanisms-one-flag gap is out of scope for this fix. A thermostat confirming
        the HVAC blower is running must not mask a genuinely stuck WHF-side flag."""
        engine = self._engine(fan_mode=FAN_MODE_BOTH, physical_state=False, climate_fan_mode="on")
        engine.fan_owner.active = True

        engine.fan_owner._reconcile_physical_drift()
        engine.fan_owner._reconcile_physical_drift()

        # physical_state (WHF callback) says off both ticks -> still corrects, driven by the
        # WHF signal, even though the thermostat attributes (climate_fan_mode="on") disagree.
        engine.fan_owner._clear_fan_flags_and_start_grace.assert_called_once()
        engine.fan_owner.physical_state.assert_called()

    def test_noop_when_physical_state_agrees(self):
        """_fan_active=True and physical state confirms on — no drift, no correction."""
        engine = self._engine(physical_state=True)
        engine.fan_owner.active = True

        engine.fan_owner._reconcile_physical_drift()

        engine.fan_owner._clear_fan_flags_and_start_grace.assert_not_called()
        assert engine.fan_owner.fan_drift_tick_count == 0

    def test_noop_command_only_mode(self):
        """_get_fan_physical_state_callback() returns None (command-only mode, no feedback
        entity) — no ground truth, must not correct."""
        engine = self._engine(physical_state=None)
        engine.fan_owner.active = True

        engine.fan_owner._reconcile_physical_drift()

        engine.fan_owner._clear_fan_flags_and_start_grace.assert_not_called()

    def test_noop_on_recent_ca_command_echo(self):
        """A CA fan command was issued in the last 30s — skip, this is command echo/lag,
        not real drift (mirrors fan.is_recent_command()'s existing purpose elsewhere)."""
        engine = self._engine(physical_state=False, recent_command=True)
        engine.fan_owner.active = True

        engine.fan_owner._reconcile_physical_drift()

        engine.fan_owner._clear_fan_flags_and_start_grace.assert_not_called()
        assert engine.fan_owner.fan_drift_tick_count == 0

    def test_first_drift_tick_does_not_correct(self):
        """First tick of disagreement only logs — does not correct yet (2-tick guard)."""
        engine = self._engine(physical_state=False)
        engine.fan_owner.active = True

        engine.fan_owner._reconcile_physical_drift()

        engine.fan_owner._clear_fan_flags_and_start_grace.assert_not_called()
        assert engine.fan_owner.fan_drift_tick_count == 1

    def test_second_consecutive_drift_tick_corrects(self):
        """Second consecutive tick of disagreement (5 min later) confirms drift and
        self-corrects — preserving the nat-vent session (sensors still open) so
        cycling-on can re-fire."""
        engine = self._engine(physical_state=False)
        engine.fan_owner.active = True
        engine.natural_vent.active = True

        engine.fan_owner._reconcile_physical_drift()
        engine.fan_owner._reconcile_physical_drift()

        engine.fan_owner._clear_fan_flags_and_start_grace.assert_called_once_with(
            reason="physical-state drift confirmed over 2 backstop ticks",
            trigger_label="physical_drift_correction",
            preserve_nat_vent_session=True,
            source="automation",
        )
        assert engine.fan_owner.fan_drift_tick_count == 0

    def test_drift_correction_does_not_preserve_session_when_sensors_closed(self):
        """Issue #561: if the monitored sensors are already closed by the time drift is
        confirmed, the session must NOT be preserved — otherwise _natural_vent_active
        stays True indefinitely with no further log line, until temperature happens to
        cross a cycling threshold again and reactivates the fan against a sealed house
        (the exact mechanism behind the reported incident)."""
        engine = self._engine(physical_state=False, sensor_open=False)
        engine.fan_owner.active = True
        engine.natural_vent.active = True

        engine.fan_owner._reconcile_physical_drift()
        engine.fan_owner._reconcile_physical_drift()

        engine.fan_owner._clear_fan_flags_and_start_grace.assert_called_once_with(
            reason="physical-state drift confirmed over 2 backstop ticks",
            trigger_label="physical_drift_correction",
            preserve_nat_vent_session=False,
            source="automation",
        )

    def test_correction_emits_fan_cancel_with_drift_trigger(self):
        """The correction emits a fan_cancel event with a distinct trigger so Activity
        Report consumers can tell a self-correction apart from a genuine user fan-off."""
        engine = self._engine(physical_state=False)
        engine.fan_owner.active = True
        events: list[tuple] = []
        engine._emit_event_callback = lambda name, payload: events.append((name, payload))

        engine.fan_owner._reconcile_physical_drift()
        engine.fan_owner._reconcile_physical_drift()

        cancel_events = [e for e in events if e[0] == "fan_cancel"]
        assert len(cancel_events) == 1, f"Expected one fan_cancel event; got: {events}"
        assert cancel_events[0][1]["trigger"] == "physical_drift_correction"

    def test_drift_tick_count_resets_on_agreement(self):
        """A single tick of disagreement followed by a tick where physical state now agrees
        must reset the counter — no correction on a transient blip that resolved itself."""
        engine = self._engine(physical_state=False)
        engine.fan_owner.active = True
        engine.fan_owner._reconcile_physical_drift()
        assert engine.fan_owner.fan_drift_tick_count == 1

        engine.fan_owner.physical_state = MagicMock(return_value=True)
        engine.fan_owner._reconcile_physical_drift()

        assert engine.fan_owner.fan_drift_tick_count == 0
        engine.fan_owner._clear_fan_flags_and_start_grace.assert_not_called()

    def test_correction_grace_period_is_labeled_automation_not_manual(self):
        """Issue #446: the drift correction is CA fixing its own stale belief, not a user
        action — the grace period it starts must be labeled "automation", not "manual",
        or the Activity Report falsely tells the user they turned the fan off.

        Uses the REAL (unmocked) _clear_fan_flags_and_start_grace()/_start_grace_period()
        so the actual emitted grace_started event's source field is asserted directly —
        a mock-call-args assertion alone wouldn't catch a label bug this specific."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE})
        engine.fan_owner.physical_state = MagicMock(return_value=False)
        engine.fan_owner.recent_command = MagicMock(return_value=False)
        engine.fan_owner.active = True
        events: list[tuple] = []
        engine._emit_event_callback = lambda name, payload: events.append((name, payload))

        engine.fan_owner._reconcile_physical_drift()
        engine.fan_owner._reconcile_physical_drift()

        grace_events = [e for e in events if e[0] == "grace_started"]
        assert len(grace_events) == 1, f"Expected one grace_started event; got: {events}"
        assert grace_events[0][1]["source"] == "automation", (
            f"Drift-correction grace period must be source='automation', not "
            f"{grace_events[0][1]['source']!r} — nobody touched the fan"
        )


class TestReconcileFanDriftIntegration:
    """Issue #423 integration: drift correction + immediate re-cycle-on in the same backstop tick."""

    def test_drift_correction_allows_immediate_recycle_on(self):
        """The exact reported incident's recovery path: _fan_active stuck True with the real
        WHF off, indoor well above the sleep on_threshold. Two backstop ticks confirm the
        drift and correct it (preserving _natural_vent_active); the immediately-following
        nat_vent_temperature_check() call in the same _thermo_backstop_task() tick must then
        re-fire _activate_fan() — the real HA service call that turns the WHF back on.
        """
        engine = _make_automation_engine(
            {
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
                # Chosen so indoor=69 sits well above the daytime on_threshold (midpoint=63,
                # on=64) and nowhere near the off_threshold (62) -- isolates the drift/recycle
                # behavior under test from the separate cycling-off decision.
                "comfort_heat": 60.0,
                "comfort_cool": 66.0,
                "nat_vent_hysteresis_f": 1.0,
            }
        )
        engine.fan_owner.physical_state = MagicMock(return_value=False)
        engine.fan_owner.recent_command = MagicMock(return_value=False)
        engine._get_indoor_temp_f = MagicMock(return_value=69.0)  # well above on_threshold
        engine._last_outdoor_temp = 59.0  # well below indoor -- favorable
        engine.fan_owner.start_fan_thermo_backstop = MagicMock()
        engine.natural_vent.fan_thermostat_check = AsyncMock()
        # Issue #561: windows are genuinely open in this scenario — this test is about a
        # pure physical-state drift on an otherwise-legitimate session, not a stale session
        # with closed windows (that case is covered separately).
        engine._sensor_check_callback = MagicMock(return_value=True)

        engine.fan_owner.active = True
        engine.natural_vent.active = True

        _dt_now_path = "custom_components.climate_advisor.automation.dt_util.now"
        with patch(_dt_now_path, return_value=datetime(2026, 4, 20, 2, 0, 0)):
            # First tick: drift detected, not yet confirmed (1/2) -- session/flags untouched.
            asyncio.run(engine.fan_owner._thermo_backstop_task())
            assert engine.fan_owner.active is True
            assert engine.natural_vent.active is True

            # Second tick: drift confirmed -- flags cleared (preserving the session), then
            # nat_vent_temperature_check's cycling-on branch re-fires _activate_fan() because
            # indoor (69) is still above on_threshold and _fan_active is now False.
            asyncio.run(engine.fan_owner._thermo_backstop_task())

        assert engine.natural_vent.active is True, "Issue #423: session must survive the correction"
        assert engine.fan_owner.active is True, "cycling-on must have re-activated the real fan on the same tick"


class TestReconcileFanDriftIntegrationLoadBearing:
    """Architecture-reset Step 2: proves _reconcile_fan_physical_drift() genuinely calls
    decide_fan_drift_reconciliation() to decide, not some other code path that happens
    to agree. Patches the exact name automation.py imports at module scope."""

    def test_forcing_reset_outcome_prevents_a_real_confirmed_correction(self):
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE})
        engine.fan_owner.physical_state = MagicMock(return_value=False)
        engine.fan_owner.recent_command = MagicMock(return_value=False)
        engine.fan_owner._clear_fan_flags_and_start_grace = MagicMock()
        engine.fan_owner.active = True

        from custom_components.climate_advisor.fan_drift_reconciliation import FanDriftOutcome

        with patch(
            "custom_components.climate_advisor.fan_owner.decide_fan_drift_reconciliation",
            lambda inputs: (FanDriftOutcome.RESET, 0),
        ):
            # Two real drift ticks would normally confirm and correct — forcing RESET
            # every time must prevent that, proving the real decision function is load-bearing.
            engine.fan_owner._reconcile_physical_drift()
            engine.fan_owner._reconcile_physical_drift()

        engine.fan_owner._clear_fan_flags_and_start_grace.assert_not_called()
        assert engine.fan_owner.fan_drift_tick_count == 0


class TestReconcileFanOnStartup:
    """Startup fan reconciliation — no running fan is ever left in limbo (Issue #327)."""

    def _engine(self, fan_mode=FAN_MODE_WHOLE_HOUSE):
        engine = _make_automation_engine({CONF_FAN_MODE: fan_mode})
        engine.fan_owner.deactivate = AsyncMock()
        return engine

    @staticmethod
    def _set_live_thermostat(engine, *, fan_mode_attr, hvac_action):
        """Make the live thermostat read explicit (Issue #1103): the classifier that separates the
        thermostat's own schedule blower from an unowned manual fan reads exactly these two attributes."""
        state = MagicMock()
        state.attributes = {"fan_modes": ["auto", "on"], "fan_mode": fan_mode_attr, "hvac_action": hvac_action}
        engine.hass.states.get.return_value = state

    def test_no_fan_when_thermostat_fan_not_running(self):
        """thermostat fan off → decision no-fan; stale flags cleared, deactivate called to
        release any stranded HVAC suppression (Issue #405).

        Issue #949: the no-fan branch no longer writes self._fan_active at all (an
        earlier version of the fix forced it to True immediately before calling
        _deactivate_fan(), but that produced a spurious fan_deactivated event on
        every ordinary restart where the fan was never running — see
        test_no_fan_and_nothing_stranded_is_a_true_noop). _deactivate_fan is mocked
        in this fixture and never touches _fan_active either, so engine._fan_active
        reads True here simply because the fixture set it to True (as stale) before
        the call and nothing in this test's path changes it. The full real-method
        round trip for a genuine fan-on-to-off transition (ending at
        _fan_active=False, fan_deactivated emitted) is covered by
        test_no_fan_branch_real_off_transition_emits_fan_deactivated below.
        """
        engine = self._engine()
        engine.fan_owner.active = True  # stale

        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=60.0, thermostat_fan_running=False, any_sensor_open=True)
        )

        engine.fan_owner.deactivate.assert_awaited_once()
        assert engine.fan_owner.deactivate.call_args.kwargs.get("restore_hvac") is True
        assert engine.fan_owner.active is True  # set True by the branch itself; see docstring (Issue #949)
        assert engine.natural_vent.active is False

    def test_stranded_hvac_suppression_released_when_fan_confirmed_off(self):
        """Issue #405: a WHF suppression session that ends via nat-vent cycling-off
        (restore_hvac=False, by design) followed by a coalesce boundary that confirms
        the fan is off must not leave _pre_fan_hvac_mode stranded forever — it must be
        restored via the real _deactivate_fan() restore path, not just flag-cleared."""
        engine = self._engine()
        engine.fan_owner.deactivate = FanOwner.deactivate.__get__(engine.fan_owner)  # use the real method
        engine._set_hvac_mode = AsyncMock()
        engine.fan_owner.active = False
        engine.natural_vent.active = False
        engine.fan_owner.pre_fan_hvac_mode = "cool"  # stranded from a prior _activate_fan() session

        asyncio.run(
            engine.fan_owner.reconcile(indoor=69.0, outdoor=70.0, thermostat_fan_running=False, any_sensor_open=True)
        )

        engine._set_hvac_mode.assert_awaited_once()
        assert engine._set_hvac_mode.call_args.args[0] == "cool"
        assert engine.fan_owner.pre_fan_hvac_mode is None

    def test_no_fan_branch_real_off_transition_emits_fan_deactivated(self):
        """Issue #949 regression test: a REAL fan-on-to-off transition reaching the
        no-fan branch (engine._fan_active=True on entry, matching the actual physical
        session this branch exists to close out) must emit a fan_deactivated event.

        Before the Issue #949 fix, this branch set self._fan_active = False immediately
        before calling _deactivate_fan() — which trips _deactivate_fan()'s own
        idempotency guard (`if not self._fan_active: return ALREADY_IN_STATE`)
        unconditionally, since the guard reads exactly the flag this branch had just
        set. The real fan_deactivated emission lives further down _deactivate_fan(),
        past that guard, so it could never fire from this call site — every real
        physical fan-off reconcile_fan_on_startup() correctly detected went completely
        unrecorded in the Activity Report (confirmed live: 27 fan_activated events vs.
        zero fan_deactivated/off-shaped events in one overnight production window).

        This is exactly the test shape missing from Issue #405's own regression tests
        (test_stranded_hvac_suppression_released_when_fan_confirmed_off and its
        siblings all start with engine._fan_active already False, sidestepping this
        exact ordering bug; test_no_fan_when_thermostat_fan_not_running starts with
        _fan_active=True but mocks _deactivate_fan entirely, so it never exercises the
        guard or real event emission at all) — added here as the regression-origin
        trace's identified gap, not a duplicate of existing coverage.
        """
        engine = self._engine()
        engine.fan_owner.deactivate = FanOwner.deactivate.__get__(engine.fan_owner)  # real method
        engine._emit_event_callback = MagicMock()
        engine.fan_owner.active = True  # real prior CA-owned session, not a stale/default flag
        engine.natural_vent.active = True
        engine.fan_owner.on_since = "2026-07-10T06:01:00-07:00"
        engine.fan_owner.pre_fan_hvac_mode = None  # isolate fan_deactivated from stranded-suppression restore

        asyncio.run(
            engine.fan_owner.reconcile(indoor=71.0, outdoor=66.0, thermostat_fan_running=False, any_sensor_open=True)
        )

        emitted_event_types = [call.args[0] for call in engine._emit_event_callback.call_args_list]
        assert "fan_deactivated" in emitted_event_types, (
            f"Expected a fan_deactivated event for this real fan-on-to-off transition, got: {emitted_event_types}"
        )
        # State correctness must hold too, not just the event (Issue #949 fixed the
        # observability gap without changing this branch's existing state outcome).
        assert engine.fan_owner.active is False
        assert engine.natural_vent.active is False

    def test_deactivate_fan_guard_trips_when_fan_active_false_at_call_time(self):
        """Root-cause proof for the Issue #949 regression: _deactivate_fan()'s
        idempotency guard is unconditional on self._fan_active AT CALL TIME — it has
        no memory of what set that flag or when. Calling it with _fan_active already
        False (the pre-fix no-fan branch's own doing, one line earlier) always hits
        the early-return path and never emits fan_deactivated, regardless of whether
        a real session was ending. This is the mechanical bug the fix (setting
        _fan_active=True immediately before the call, like this function's sibling
        branches) corrects.
        """
        engine = self._engine()
        engine.fan_owner.deactivate = FanOwner.deactivate.__get__(engine.fan_owner)  # real method
        engine._emit_event_callback = MagicMock()
        engine.fan_owner.active = False  # reproduces the pre-fix no-fan branch's own write
        engine.fan_owner.pre_fan_hvac_mode = None

        result = asyncio.run(engine.fan_owner.deactivate(reason="test — reproduces pre-#949 ordering"))

        assert result == FanCommandResult.ALREADY_IN_STATE
        emitted_event_types = [call.args[0] for call in engine._emit_event_callback.call_args_list]
        assert "fan_deactivated" not in emitted_event_types

    def test_stranded_hvac_suppression_not_restored_while_paused_by_door(self):
        """Issue #523: never restore a suppressed HVAC mode while paused for an open
        door/window — matches the invariant #418 already established for the
        nat-vent-exit path. Without this guard, a WHF session left _pre_fan_hvac_mode
        stranded from before a restart could silently re-command HVAC on right after
        the startup classification block correctly paused it for an open window."""
        engine = self._engine()
        engine.fan_owner.deactivate = FanOwner.deactivate.__get__(engine.fan_owner)  # real method
        engine._set_hvac_mode = AsyncMock()
        engine.fan_owner.active = False
        engine.natural_vent.active = False
        engine.fan_owner.pre_fan_hvac_mode = "cool"  # stranded from a prior _activate_fan() session
        engine._paused_by_door = True  # startup coalesce just paused for an open window

        asyncio.run(
            engine.fan_owner.reconcile(indoor=71.0, outdoor=76.0, thermostat_fan_running=False, any_sensor_open=True)
        )

        engine._set_hvac_mode.assert_not_awaited()

    def test_stranded_hvac_suppression_still_released_while_paused_by_door(self):
        """Issue #618: #523's pause guard correctly blocks the WRITE, but must not also
        re-strand the snapshot — before this fix, _paused_by_door=True meant
        restore_hvac=False, and the old code never cleared _pre_fan_hvac_mode in that
        case either, silently reproducing the exact #405 stranding bug this branch was
        written to fix (just gated behind a door-pause instead of a restart). Once the
        door later closes, _whf_owns_hvac() must not still report True from this call."""
        engine = self._engine()
        engine.fan_owner.deactivate = FanOwner.deactivate.__get__(engine.fan_owner)  # real method
        engine._set_hvac_mode = AsyncMock()
        engine.fan_owner.active = False
        engine.natural_vent.active = False
        engine.fan_owner.pre_fan_hvac_mode = "cool"
        engine._paused_by_door = True

        asyncio.run(
            engine.fan_owner.reconcile(indoor=71.0, outdoor=76.0, thermostat_fan_running=False, any_sensor_open=True)
        )

        engine._set_hvac_mode.assert_not_awaited()
        assert engine.fan_owner.pre_fan_hvac_mode is None
        assert engine.fan_owner.owns_hvac() is False

    def test_recent_hvac_session_ended_blocks_restore(self):
        """Issue #618: the 2026-08-10 incident — hvac_action transitions cooling->fan
        (a normal post-compressor blower phase) triggers this reconcile with
        recent_hvac_session_ended=True. Must never force HVAC off because of it, even
        though nothing is paused and a stranded snapshot exists — the suppression is
        still released (no future stranding), just not restored via THIS call."""
        engine = self._engine()
        engine.fan_owner.deactivate = FanOwner.deactivate.__get__(engine.fan_owner)  # real method
        engine._set_hvac_mode = AsyncMock()
        engine.fan_owner.active = False
        engine.natural_vent.active = False
        engine.fan_owner.pre_fan_hvac_mode = "off"  # stranded from an earlier WHF session
        engine._paused_by_door = False

        asyncio.run(
            engine.fan_owner.reconcile(
                indoor=75.0,
                outdoor=95.0,
                thermostat_fan_running=False,
                any_sensor_open=False,
                recent_hvac_session_ended=True,
            )
        )

        engine._set_hvac_mode.assert_not_awaited()
        assert engine.fan_owner.pre_fan_hvac_mode is None
        assert engine.fan_owner.owns_hvac() is False

    def test_no_fan_and_nothing_stranded_is_a_true_noop(self):
        """Companion to the #405 regression test: when nothing is stranded, releasing
        the (nonexistent) suppression must not issue a spurious HVAC write or Activity
        Log event on every ordinary restart — the common case."""
        engine = self._engine()
        engine.fan_owner.deactivate = FanOwner.deactivate.__get__(engine.fan_owner)  # real method
        engine._set_hvac_mode = AsyncMock()
        engine._emit_event_callback = MagicMock()
        engine.fan_owner.active = False
        engine.natural_vent.active = False
        engine.fan_owner.pre_fan_hvac_mode = None

        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=60.0, thermostat_fan_running=False, any_sensor_open=True)
        )

        engine._set_hvac_mode.assert_not_awaited()
        engine._emit_event_callback.assert_not_called()
        assert engine.fan_owner.pre_fan_hvac_mode is None

    def test_no_fan_stranded_suppression_stays_inert_during_manual_override(self):
        """Known scope boundary: if a manual fan override is active when a no-fan
        reconcile fires, _deactivate_fan()'s override guard returns before ever
        reaching the restore logic — the stranded flag is left untouched until the
        override clears and a later reconcile runs. This is existing, intentional
        behavior (CA never fights a manual override), not a gap introduced here."""
        engine = self._engine()
        engine.fan_owner.deactivate = FanOwner.deactivate.__get__(engine.fan_owner)  # real method
        engine._set_hvac_mode = AsyncMock()
        engine.fan_owner.active = False
        engine.natural_vent.active = False
        engine.fan_owner.pre_fan_hvac_mode = "cool"
        engine.fan_owner.override_active = True

        asyncio.run(
            engine.fan_owner.reconcile(indoor=69.0, outdoor=70.0, thermostat_fan_running=False, any_sensor_open=True)
        )

        engine._set_hvac_mode.assert_not_awaited()
        assert engine.fan_owner.pre_fan_hvac_mode == "cool"

    def test_recent_fan_command_defers_instead_of_clobbering(self):
        """Issue #733: _do_startup_coalesce() can activate nat-vent (which stamps
        _fan_command_time via _activate_fan()) and then call reconcile_fan_on_startup()
        moments later in the same pass, before the physical WHF entity has reported
        its new state back to HA. Without this guard, that stale
        thermostat_fan_running=False read looked identical to a genuine "fan is off"
        and clobbered _fan_active/_natural_vent_active right after they were correctly
        set — leaving the physical fan running with no software oversight for the rest
        of the night. When a fan command was issued in the last 30s, reconcile must
        defer to it instead of the stale read."""
        engine = self._engine()
        engine.fan_owner.recent_command = MagicMock(return_value=True)
        engine.fan_owner.active = True
        engine.natural_vent.active = True
        engine.natural_vent.soft_start = True

        asyncio.run(
            engine.fan_owner.reconcile(indoor=70.0, outdoor=62.0, thermostat_fan_running=False, any_sensor_open=True)
        )

        engine.fan_owner.deactivate.assert_not_awaited()
        assert engine.fan_owner.active is True
        assert engine.natural_vent.active is True
        assert engine.natural_vent.soft_start is True

    def test_no_recent_fan_command_still_clobbers_stale_state(self):
        """Companion to the #733 fix: when no fan command was issued recently, a
        thermostat_fan_running=False read is genuine ground truth and must still
        clear stale flags exactly as before — the guard must not become a blanket
        bypass of the no-fan branch.

        Issue #949: the no-fan branch no longer writes self._fan_active at all (see
        test_no_fan_when_thermostat_fan_not_running's docstring for the full
        history). _deactivate_fan is mocked here too, so _fan_active reads True
        after this call simply because this fixture sets it to True before calling
        reconcile and nothing on this path changes it. _natural_vent_active IS a
        direct, unconditional write in this branch (independent of _fan_active and
        of _deactivate_fan entirely), so it still reads False as before.
        """
        engine = self._engine()
        engine.fan_owner.recent_command = MagicMock(return_value=False)
        engine.fan_owner.active = True
        engine.natural_vent.active = True

        asyncio.run(
            engine.fan_owner.reconcile(indoor=70.0, outdoor=62.0, thermostat_fan_running=False, any_sensor_open=True)
        )

        engine.fan_owner.deactivate.assert_awaited_once()
        assert engine.fan_owner.active is True  # set True by the branch itself; see docstring (Issue #949)
        assert engine.natural_vent.active is False

    def test_adopt_on_when_nat_vent_eligible(self):
        """Fan running + window open + outdoor cooler → adopt as CA nat-vent."""
        engine = self._engine()
        engine._emit_event_callback = MagicMock()

        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=True)
        )

        assert engine.fan_owner.active is True
        assert engine.natural_vent.active is True
        engine.fan_owner.deactivate.assert_not_awaited()

    def test_adopt_on_records_activity_log_entry(self):
        """Issue #402 follow-up: the adopt-on path must not silently adopt the fan with

        zero activity log trace — before this fix it set flags and started the backstop
        but never called _record_action() or emitted a fan_activated event, unlike the
        turn-off branch which does emit one.
        """
        engine = self._engine()
        engine._emit_event_callback = MagicMock()
        engine._record_action = MagicMock()

        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=True)
        )

        engine._record_action.assert_called_once()
        assert engine._record_action.call_args.args[0] == "Fan activated"
        reason = engine._record_action.call_args.args[1]
        assert "75.0" in reason and "65.0" in reason, f"reason must state real temps; got: {reason!r}"

        engine._emit_event_callback.assert_called_once()
        event_type, payload = engine._emit_event_callback.call_args.args
        assert event_type == "fan_activated"
        assert payload.get("reason"), "fan_activated event must carry a non-empty reason"
        assert "fan_device" in payload

    def test_adopt_on_deferred_when_recent_fan_command(self):
        """Issue #952: nat_vent_temperature_check() can call _deactivate_fan() and the
        resulting state-change listener can re-invoke reconcile_fan_on_startup() moments
        later, in the same tick, before a dual-entity WHF's physical off has propagated
        back to HA — thermostat_fan_running still reads True. Without this guard the
        adopt-on branch would wrongly re-arm _fan_active=True, undoing CA's own
        just-issued deactivation and causing the WHF status to flap
        active/active(unconfirmed). When a fan command was issued in the last 30s,
        reconcile must defer instead of adopting."""
        engine = self._engine()
        engine.fan_owner.recent_command = MagicMock(return_value=True)
        engine._emit_event_callback = MagicMock()
        engine._record_action = MagicMock()
        engine.fan_owner.active = False
        engine.natural_vent.active = False

        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=True)
        )

        engine.fan_owner.deactivate.assert_not_awaited()
        engine._record_action.assert_not_called()
        engine._emit_event_callback.assert_not_called()
        assert engine.fan_owner.active is False
        assert engine.natural_vent.active is False

    def test_adopt_on_proceeds_when_no_recent_fan_command(self):
        """Companion to the #952 guard: when no fan command was issued recently, a
        thermostat_fan_running=True read is genuine ground truth and adopt-on must
        still proceed exactly as before — the guard must not become a blanket bypass
        of the adopt-on branch."""
        engine = self._engine()
        engine.fan_owner.recent_command = MagicMock(return_value=False)
        engine._emit_event_callback = MagicMock()

        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=True)
        )

        assert engine.fan_owner.active is True
        assert engine.natural_vent.active is True
        engine.fan_owner.deactivate.assert_not_awaited()

    def test_turn_off_deferred_when_recent_fan_command(self):
        """Issue #952 mirror: the turn-off branch (fan running but not nat-vent-eligible)
        reads the exact same possibly-stale thermostat_fan_running=True value as the
        adopt-on branch, and must defer identically — otherwise a stale read here would
        redundantly re-issue a turn-off command CA already just sent."""
        engine = self._engine(fan_mode=FAN_MODE_HVAC)
        engine.fan_owner.recent_command = MagicMock(return_value=True)
        engine._emit_event_callback = MagicMock()

        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=False)
        )

        engine.fan_owner.deactivate.assert_not_awaited()
        engine._emit_event_callback.assert_not_called()

    def test_turn_off_proceeds_when_no_recent_fan_command(self):
        """Companion to the #952 guard: when no fan command was issued recently, the
        turn-off branch must still proceed exactly as before. Uses FAN_MODE_WHOLE_HOUSE
        (default) — the recent-command guard fires before the archetype branch and is
        archetype-agnostic; FAN_MODE_HVAC would now hit Issue #984's silent-adopt branch
        instead, which is covered separately by test_adopt_circulation_when_not_eligible_hvac."""
        engine = self._engine()
        engine.fan_owner.recent_command = MagicMock(return_value=False)

        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=False)
        )

        engine.fan_owner.deactivate.assert_awaited()
        assert engine.natural_vent.active is False

    def test_turn_off_when_not_eligible_whole_house(self):
        """Fan running, sensors closed (not nat-vent eligible), WHF archetype → turn off.
        WHF/BOTH's only legitimate reason to run is nat-vent (it pulls outside air in), so
        this branch is unchanged by Issue #984 — see
        test_adopt_circulation_when_not_eligible_hvac for the archetype that changed."""
        engine = self._engine()

        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=False)
        )

        engine.fan_owner.deactivate.assert_awaited()
        assert engine.natural_vent.active is False

    def test_adopt_circulation_when_not_eligible_hvac(self):
        """Issue #984: fan running, sensors closed (not nat-vent eligible), HVAC-fan
        archetype → silently adopt as ordinary circulation, NOT turn off. FAN_MODE_HVAC
        has no separate physical-exterior-airflow requirement (it's the thermostat's own
        blower, not an exhaust fan) — before this fix, every ordinary blower/min-runtime
        cycle on a plain HVAC-fan config was misread as an aborted nat-vent session,
        spamming the Activity Report with a phantom 'natural ventilation ended' + grace
        period (Issue #893).

        Issue #1103 scoping: this is the UNTRACKED-fan variant -- the live thermostat reports
        fan_mode "on" (someone set the fan on) with no CA record behind it, so it is not the
        thermostat's own schedule and stays adopted. The occupant's fan keeps running and is
        accounted for (see test_observe_only_thermostat_schedule_blower_hvac for the schedule case)."""
        engine = self._engine(fan_mode=FAN_MODE_HVAC)
        self._set_live_thermostat(engine, fan_mode_attr="on", hvac_action="fan")
        engine._emit_event_callback = MagicMock()

        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=False)
        )

        engine.fan_owner.deactivate.assert_not_awaited()
        engine._emit_event_callback.assert_not_called()
        assert engine.fan_owner.active is True
        assert engine.natural_vent.active is False

    def test_observe_only_thermostat_schedule_blower_hvac(self):
        """Issue #1103: the same reconcile, but the live thermostat reports an Ecobee schedule blower
        (hvac_action "fan" with fan_mode attribute "auto") and CA has no command record. The occupant's
        thermostat keeps running its own fan-minimum-runtime blower: CA records it
        (fan_observed_started), does NOT claim it (_fan_active stays False), does not stop it, starts no
        grace and does not route through the nat-vent exit."""
        engine = self._engine(fan_mode=FAN_MODE_HVAC)
        self._set_live_thermostat(engine, fan_mode_attr="auto", hvac_action="fan")
        engine.natural_vent.exit_nat_vent = AsyncMock()
        engine._emit_event_callback = MagicMock()

        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=False)
        )

        engine.fan_owner.deactivate.assert_not_awaited()
        engine.natural_vent.exit_nat_vent.assert_not_awaited()
        assert engine.fan_owner.active is False
        assert engine.natural_vent.active is False
        assert engine._grace_active is False
        emitted = [c.args[0] for c in engine._emit_event_callback.call_args_list]
        assert emitted == ["fan_observed_started"], emitted

    def test_turn_off_when_outdoor_warmer_whole_house(self):
        """Fan running, window open but outdoor warmer than indoor → not eligible → turn off."""
        engine = self._engine(fan_mode=FAN_MODE_WHOLE_HOUSE)

        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=80.0, thermostat_fan_running=True, any_sensor_open=True)
        )

        engine.fan_owner.deactivate.assert_awaited()

    def test_unwarranted_fan_correction_suppressed_within_cooldown(self):
        """Issue #446: reconcile_fan_on_startup() is called from 4 different sites with no
        rate limit — a fan that keeps re-appearing as unwarranted (e.g. a thermostat's own
        circulation schedule) previously triggered a full correction on every single call.
        Two calls within the 5-minute cooldown must only correct once. Uses FAN_MODE_WHOLE_HOUSE
        (default) — the cooldown lives on the turn-off branch, which since Issue #984 is
        scoped to WHF/BOTH archetypes only; FAN_MODE_HVAC now silently adopts instead of
        correcting at all, so it no longer exercises this cooldown path."""
        engine = self._engine()

        with patch(
            "custom_components.climate_advisor.automation.dt_util.now",
            return_value=datetime(2026, 7, 10, 8, 24, 0),
        ):
            asyncio.run(
                engine.fan_owner.reconcile(
                    indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=False
                )
            )
        with patch(
            "custom_components.climate_advisor.automation.dt_util.now",
            return_value=datetime(2026, 7, 10, 8, 28, 59),  # just under 5 min later — within cooldown
        ):
            asyncio.run(
                engine.fan_owner.reconcile(
                    indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=False
                )
            )

        assert engine.fan_owner.deactivate.await_count == 1, (
            f"Expected exactly 1 correction within the cooldown window, got {engine.fan_owner.deactivate.await_count}"
        )

    def test_unwarranted_fan_correction_fires_again_after_cooldown(self):
        """Not a permanent suppression — a genuinely persistent stray fan must still get
        corrected again once the cooldown window elapses. Uses FAN_MODE_WHOLE_HOUSE
        (default) — see test_unwarranted_fan_correction_suppressed_within_cooldown for why."""
        engine = self._engine()

        with patch(
            "custom_components.climate_advisor.automation.dt_util.now",
            return_value=datetime(2026, 7, 10, 8, 24, 0),
        ):
            asyncio.run(
                engine.fan_owner.reconcile(
                    indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=False
                )
            )
        with patch(
            "custom_components.climate_advisor.automation.dt_util.now",
            return_value=datetime(2026, 7, 10, 8, 30, 1),  # just past the 5-minute cooldown
        ):
            asyncio.run(
                engine.fan_owner.reconcile(
                    indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=False
                )
            )

        assert engine.fan_owner.deactivate.await_count == 2, (
            f"Expected a fresh correction after the cooldown elapsed, got {engine.fan_owner.deactivate.await_count}"
        )

    def test_suppressed_correction_is_logged_not_silent(self, caplog):
        """A persistently-stray fan must stay visible in logs even while suppressed —
        never silently dropped. Uses FAN_MODE_WHOLE_HOUSE (default) — see
        test_unwarranted_fan_correction_suppressed_within_cooldown for why."""
        import logging

        engine = self._engine()

        with patch(
            "custom_components.climate_advisor.automation.dt_util.now",
            return_value=datetime(2026, 7, 10, 8, 24, 0),
        ):
            asyncio.run(
                engine.fan_owner.reconcile(
                    indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=False
                )
            )
        with (
            caplog.at_level(logging.INFO, logger="custom_components.climate_advisor"),
            patch(
                "custom_components.climate_advisor.automation.dt_util.now",
                return_value=datetime(2026, 7, 10, 8, 27, 0),
            ),
        ):
            asyncio.run(
                engine.fan_owner.reconcile(
                    indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=False
                )
            )

        assert any("suppressed" in r.message.lower() for r in caplog.records), (
            "Expected an INFO log line reporting the suppressed correction"
        )


class TestReconcileFanOnStartupReentrancyGuard:
    """Issue #561: reconcile_fan_on_startup() is called from 4 independent sites with no
    coordination between them. Two overlapping calls previously each independently reached
    the "adopt-on" branch and each started their own self-rescheduling backstop timer,
    leaving one permanently uncancellable and ticking forever in parallel with the other —
    the root cause of the WHF activating while all windows were closed, hours after the
    legitimate session had ended.
    """

    def _engine(self, fan_mode=FAN_MODE_WHOLE_HOUSE):
        engine = _make_automation_engine({CONF_FAN_MODE: fan_mode})
        engine.fan_owner.deactivate = AsyncMock()
        return engine

    def test_concurrent_call_is_skipped_not_processed(self):
        """A second call arriving while the first is still marked in-progress must be
        skipped entirely — not run the decision logic a second time."""
        engine = self._engine()
        engine.fan_owner._reconcile_fan_in_progress = True  # simulates an in-flight call

        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=60.0, thermostat_fan_running=True, any_sensor_open=True)
        )

        # No decision was made: neither the "adopt-on" nor "turn-off"/"no-fan" side effects
        # ran (_start_fan_thermo_backstop untouched, no fan-flag mutation, no deactivate call).
        assert engine.fan_owner.active is False
        assert engine.natural_vent.active is False
        engine.fan_owner.deactivate.assert_not_awaited()

    def test_flag_cleared_after_completion_so_the_next_call_can_proceed(self):
        """The reentrancy flag must not get stuck True after a call completes — otherwise
        every future reconcile would be silently skipped forever."""
        engine = self._engine()

        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=60.0, thermostat_fan_running=False, any_sensor_open=True)
        )

        assert engine.fan_owner._reconcile_fan_in_progress is False

    def test_flag_cleared_even_if_the_body_raises(self):
        """The reentrancy flag must be released via try/finally — a mid-call exception
        must not permanently wedge every future reconcile call into skipping."""
        engine = self._engine()
        engine.fan_owner.deactivate = AsyncMock(side_effect=RuntimeError("boom"))

        with contextlib.suppress(RuntimeError):
            asyncio.run(
                engine.fan_owner.reconcile(
                    indoor=75.0, outdoor=60.0, thermostat_fan_running=False, any_sensor_open=True
                )
            )

        assert engine.fan_owner._reconcile_fan_in_progress is False

    def test_two_sequential_calls_both_adopt_independently(self):
        """REGRESSION GUARD: the guard must only block genuinely *concurrent* calls —
        two calls that run one after another (the normal case for the 4 real call sites
        firing at different times) must both still be processed normally."""
        engine = self._engine()
        engine.fan_owner.start_fan_thermo_backstop = MagicMock()

        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=60.0, thermostat_fan_running=True, any_sensor_open=True)
        )
        assert engine.natural_vent.active is True

        engine.natural_vent.active = False
        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=60.0, thermostat_fan_running=True, any_sensor_open=True)
        )
        assert engine.natural_vent.active is True, "a second, sequential call must still be processed"


class TestReconcileFanOnStartupDuplicateAdoptGuard:
    """Issue #600: reconcile_fan_on_startup() has 4 independent callers (ha_restart,
    backstop_30min, post_grace_expiry, thermostat_state_change) with no coordination
    between sequential (non-overlapping) triggers — the Issue #561 mutex only blocks
    concurrent re-entry, not a second trigger landing minutes later. Without a guard, two
    triggers landing while nat-vent is already CA-owned each redundantly re-adopt: duplicate
    "Fan activated" Activity Record entries for one real event, and _fan_on_since silently
    jumping forward each time.
    """

    def _engine(self, fan_mode=FAN_MODE_WHOLE_HOUSE):
        engine = _make_automation_engine({CONF_FAN_MODE: fan_mode})
        engine.fan_owner.deactivate = AsyncMock()
        engine.fan_owner.start_fan_thermo_backstop = MagicMock()
        return engine

    def test_reconfirm_of_already_adopted_session_does_not_reemit(self):
        """A second adopt-eligible reconcile while nat-vent is already CA-owned must not
        record another activity-log entry or emit a second fan_activated event."""
        engine = self._engine()
        engine._emit_event_callback = MagicMock()
        engine._record_action = MagicMock()

        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=True)
        )
        assert engine._record_action.call_count == 1
        assert engine._emit_event_callback.call_count == 1

        # Second, sequential trigger — session is already CA-owned (_natural_vent_active
        # stays True from the first call, matching the real cross-trigger scenario).
        asyncio.run(
            engine.fan_owner.reconcile(indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=True)
        )
        assert engine._record_action.call_count == 1, "re-confirmation must not record a second entry"
        assert engine._emit_event_callback.call_count == 1, "re-confirmation must not emit a second event"
        assert engine.natural_vent.active is True
        assert engine.fan_owner.active is True

    def test_reconfirm_of_already_adopted_session_preserves_fan_on_since(self):
        """_fan_on_since must be stamped once, at true first adoption — a redundant
        re-confirmation must not overwrite it with a later timestamp (Issue #600)."""
        engine = self._engine()
        engine._emit_event_callback = MagicMock()

        with patch(
            "custom_components.climate_advisor.automation.dt_util.now",
            return_value=datetime(2026, 8, 7, 20, 12, 0),
        ):
            asyncio.run(
                engine.fan_owner.reconcile(indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=True)
            )
        first_since = engine.fan_owner.on_since
        assert first_since is not None

        with patch(
            "custom_components.climate_advisor.automation.dt_util.now",
            return_value=datetime(2026, 8, 7, 20, 17, 0),
        ):
            asyncio.run(
                engine.fan_owner.reconcile(indoor=75.0, outdoor=65.0, thermostat_fan_running=True, any_sensor_open=True)
            )
        assert engine.fan_owner.on_since == first_since, (
            "a redundant re-confirmation must not jump the displayed session start time forward"
        )


class TestFanThermoBackstopGenerationGuard:
    """Issue #561 defense-in-depth: self._fan_thermo_cancel can only ever hold one live
    cancel handle, so if two backstop timer chains are ever started concurrently, the
    earlier one becomes permanently uncancellable and both tick forever in parallel. The
    generation counter ensures a superseded chain self-terminates on its next tick instead.
    """

    def test_generation_increments_on_every_start(self):
        """Every call to _start_fan_thermo_backstop() must stamp a new, strictly
        increasing generation — the mechanism the tick callback checks against."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE})

        engine.fan_owner.start_fan_thermo_backstop()
        first = engine.fan_owner._fan_thermo_generation
        engine.fan_owner.start_fan_thermo_backstop()
        second = engine.fan_owner._fan_thermo_generation

        assert second > first

    def test_stale_tick_after_new_chain_started_is_a_noop(self):
        """Directly exercises the tick callback's own generation check: manually stamping
        an older generation onto the engine and then invoking the callback captured by
        async_call_later must not create a new backstop task."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE})
        engine.hass.async_create_task = MagicMock()

        captured_ticks = []
        with patch(
            "custom_components.climate_advisor.shutdown_guard.async_call_later",
            side_effect=lambda hass, delay, cb: captured_ticks.append(cb) or MagicMock(),
        ):
            engine.fan_owner.start_fan_thermo_backstop()  # generation 1 tick captured

        # A second, newer chain starts (e.g. from a since-fixed reentrancy gap elsewhere)
        # before the first chain's tick ever fires.
        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later"):
            engine.fan_owner.start_fan_thermo_backstop()  # generation 2

        # Now the stale generation-1 tick fires late.
        stale_tick = captured_ticks[0]
        stale_tick(None)

        engine.hass.async_create_task.assert_not_called()


class TestFanEventEmission:
    """Issue #331 follow-up: _activate_fan/_deactivate_fan emit fan_activated/fan_deactivated."""

    def test_activate_emits_fan_activated_with_reason(self):
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        engine._emit_event_callback = MagicMock()
        asyncio.run(engine.fan_owner.activate(reason="min_runtime_cycle"))
        calls = {c.args[0]: c.args[1] for c in engine._emit_event_callback.call_args_list}
        assert "fan_activated" in calls
        assert calls["fan_activated"]["reason"] == "min_runtime_cycle"
        # Issue #392 Fix 2: payload carries fan_device so the renderer can label the
        # archetype (hvac_fan/whf/both) instead of a generic "fan" string.
        assert calls["fan_activated"]["fan_device"] == "hvac_fan"

    def test_activate_emits_fan_activated_with_whf_device_label(self):
        """FAN_MODE_WHOLE_HOUSE -> fan_activated payload carries fan_device='whf'."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.attic"})
        engine._emit_event_callback = MagicMock()
        asyncio.run(engine.fan_owner.activate(reason="natural ventilation"))
        calls = {c.args[0]: c.args[1] for c in engine._emit_event_callback.call_args_list}
        assert calls["fan_activated"]["fan_device"] == "whf"

    def test_deactivate_emits_fan_deactivated(self):
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        engine.fan_owner.active = True
        engine._emit_event_callback = MagicMock()
        asyncio.run(engine.fan_owner.deactivate(reason="economizer off -- fan no longer needed"))
        calls = {c.args[0]: c.args[1] for c in engine._emit_event_callback.call_args_list}
        assert "fan_deactivated" in calls
        # Issue #392 Fix 2: payload carries fan_device so the renderer can label the archetype.
        assert calls["fan_deactivated"]["fan_device"] == "hvac_fan"

    def test_emit_event_false_suppresses_event(self):
        """nat-vent cycler passes emit_event=False so it does not double with nat_vent_fan_on."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        engine._emit_event_callback = MagicMock()
        asyncio.run(engine.fan_owner.activate(reason="nat_vent_cycling_on", emit_event=False))
        types = [c.args[0] for c in engine._emit_event_callback.call_args_list]
        assert "fan_activated" not in types


# ---------------------------------------------------------------------------
# Issue #359: on_fan_turned_off() — fan-OFF dispatch (new method)
# ---------------------------------------------------------------------------


class TestFanTurnedOff:
    """Tests for on_fan_turned_off() — the fan-OFF path added by Issue #359.

    on_fan_turned_off() is called when the thermostat reports fan_mode on→auto.
    It must:
      - Clear _fan_active (fan is physically off)
      - Clear _natural_vent_active (nat-vent session ends with the fan)
      - NOT set _fan_override_active (that flag means "user turned fan ON")
      - Clear stale _fan_override_active if it was somehow True (log + clear)
      - Emit a fan_cancel event
      - Start a grace period (trigger="fan_off") to gate nat-vent re-activation

    Occupant impact: without on_fan_turned_off(), CA previously called
    handle_fan_manual_override() on a fan-off event — setting _fan_override_active=True,
    which blocked CA from re-activating nat-vent the next morning. The occupant woke
    to a warming home (71°F) with no automatic nat-vent despite ideal outdoor conditions.
    """

    def test_on_fan_turned_off_clears_fan_active(self):
        """on_fan_turned_off clears _fan_active — fan is physically off."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        engine.fan_owner.active = True
        engine.fan_owner.on_since = "2026-06-28T07:00:00"
        engine.natural_vent.active = False

        with patch(_PATCH_CALL_LATER):
            engine.fan_owner.on_fan_turned_off(fan_before="on", fan_after="auto")

        assert engine.fan_owner.active is False

    def test_on_fan_turned_off_clears_natural_vent_active(self):
        """on_fan_turned_off clears _natural_vent_active — nat-vent session ends."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        engine.fan_owner.active = True
        engine.natural_vent.active = True

        with patch(_PATCH_CALL_LATER):
            engine.fan_owner.on_fan_turned_off(fan_before="on", fan_after="auto")

        assert engine.natural_vent.active is False

    def test_on_fan_turned_off_does_not_set_override(self):
        """on_fan_turned_off does NOT set _fan_override_active — that is the fan-ON path."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        engine.fan_owner.active = True
        engine.fan_owner.override_active = False

        with patch(_PATCH_CALL_LATER):
            engine.fan_owner.on_fan_turned_off(fan_before="on", fan_after="auto")

        assert engine.fan_owner.override_active is False

    def test_on_fan_turned_off_clears_stale_override(self):
        """on_fan_turned_off clears _fan_override_active when it is stale-True."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        engine.fan_owner.active = False
        engine.natural_vent.active = False
        engine.fan_owner.override_active = True  # stale state
        engine.fan_owner.override_time = "2026-06-28T06:00:00"

        with patch(_PATCH_CALL_LATER):
            engine.fan_owner.on_fan_turned_off(fan_before="on", fan_after="auto")

        assert engine.fan_owner.override_active is False
        assert engine.fan_owner.override_time is None

    def test_on_fan_turned_off_emits_fan_cancel_event(self):
        """on_fan_turned_off emits a fan_cancel event with fan_before/fan_after."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        engine.fan_owner.active = True
        engine.natural_vent.active = False

        events: list[tuple] = []
        engine._emit_event_callback = lambda name, payload: events.append((name, payload))

        with patch(_PATCH_CALL_LATER):
            engine.fan_owner.on_fan_turned_off(fan_before="on", fan_after="auto")

        cancel_events = [e for e in events if e[0] == "fan_cancel"]
        assert len(cancel_events) == 1, f"Expected fan_cancel event; got events: {events}"
        assert cancel_events[0][1]["fan_before"] == "on"
        assert cancel_events[0][1]["fan_after"] == "auto"

    def test_on_fan_turned_off_starts_grace_with_fan_off_trigger(self):
        """on_fan_turned_off starts a grace period with trigger='fan_off'."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_HVAC})
        engine.fan_owner.active = True
        engine.natural_vent.active = False

        events: list[tuple] = []
        engine._emit_event_callback = lambda name, payload: events.append((name, payload))

        with patch(_PATCH_CALL_LATER):
            engine.fan_owner.on_fan_turned_off(fan_before="on", fan_after="auto")

        assert engine._grace_active is True
        grace_events = [e for e in events if e[0] == "grace_started"]
        assert len(grace_events) >= 1, f"Expected grace_started event; got events: {events}"
        assert grace_events[0][1]["trigger"] == "fan_off"

    def test_post_grace_callback_attribute_exists_and_is_none_initially(self):
        """_post_grace_fan_check_callback is initialized to None on a fresh engine."""
        engine = _make_automation_engine()
        assert hasattr(engine, "_post_grace_fan_check_callback")
        assert engine._post_grace_fan_check_callback is None


class TestDeactivateFanRestoresStrandedHvacSuppression:
    """Issue #402 follow-up: _deactivate_fan's idempotency guard must not strand

    _pre_fan_hvac_mode when the fan is already physically off.

    nat_vent_temperature_check()'s cycling-off path calls
    _deactivate_fan(restore_hvac=False) to stop the fan motor while intentionally
    keeping HVAC suppressed (_pre_fan_hvac_mode stays set) so the nat-vent session
    survives the cycle. If sensors close (or any other caller) subsequently invokes
    _deactivate_fan(restore_hvac=True) while the fan is already inactive, the
    idempotency guard must still release the HVAC suppression — otherwise
    _pre_fan_hvac_mode is stranded forever and _whf_owns_hvac() blocks every future
    HVAC write with hvac_write_blocked_whf_active, even though nat-vent has ended.

    Occupant impact without this fix: after natural ventilation cycles the fan off
    right before windows close, the home's HVAC never re-arms — the occupant is left
    with the thermostat permanently suppressed to "off" with no way to recover short
    of a restart.
    """

    def test_restore_hvac_true_while_fan_already_inactive_clears_pre_fan_hvac_mode(self):
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.whole_house"})
        engine.fan_owner.active = False  # already cycled off
        engine.fan_owner.pre_fan_hvac_mode = "cool"  # stranded suppression latch

        import asyncio

        asyncio.run(engine.fan_owner.deactivate(reason="door/window closed", restore_hvac=True))

        assert engine.fan_owner.pre_fan_hvac_mode is None

    def test_restore_hvac_true_while_fan_already_inactive_calls_set_hvac_mode(self):
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.whole_house"})
        engine.fan_owner.active = False
        engine.fan_owner.pre_fan_hvac_mode = "cool"
        engine._set_hvac_mode = AsyncMock()

        import asyncio

        asyncio.run(engine.fan_owner.deactivate(reason="door/window closed", restore_hvac=True))

        engine._set_hvac_mode.assert_awaited_once()
        call_args = engine._set_hvac_mode.await_args
        assert call_args.args[0] == "cool"

    def test_restore_hvac_false_while_fan_already_inactive_stays_stranded_by_design(self):
        """restore_hvac=False (mid-cycle) must NOT clear the latch — session continuity."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.whole_house"})
        engine.fan_owner.active = False
        engine.fan_owner.pre_fan_hvac_mode = "cool"

        import asyncio

        asyncio.run(engine.fan_owner.deactivate(reason="nat_vent_cycling_off", restore_hvac=False))

        assert engine.fan_owner.pre_fan_hvac_mode == "cool"

    def test_fan_already_inactive_with_no_pending_restore_is_true_noop(self):
        """No stranded latch, no fan to stop — genuinely nothing to do."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.whole_house"})
        engine.fan_owner.active = False
        engine.fan_owner.pre_fan_hvac_mode = None
        engine._set_hvac_mode = AsyncMock()

        import asyncio

        asyncio.run(engine.fan_owner.deactivate(reason="redundant call", restore_hvac=True))

        engine._set_hvac_mode.assert_not_awaited()

    def test_restore_hvac_true_while_fan_already_inactive_emits_activity_record_event(self):
        """Issue #618: this exact restore was previously invisible in the dashboard
        Activity Record (only a DEBUG log line) — the 2026-08-10 incident's harmful
        14:46 action left no trace anywhere a user could review. Must now emit a
        stranded_hvac_suppression_restored event."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.whole_house"})
        engine.fan_owner.active = False
        engine.fan_owner.pre_fan_hvac_mode = "cool"
        engine._emit_event_callback = MagicMock()

        import asyncio

        asyncio.run(engine.fan_owner.deactivate(reason="door/window closed", restore_hvac=True))

        # Issue #1073: the restore's real mode change also emits an orthogonal thermostat_mode_set audit row.
        _calls = [c.args for c in engine._emit_event_callback.call_args_list if c.args[0] != "thermostat_mode_set"]
        assert len(_calls) == 1
        event_name, payload = _calls[0]
        assert event_name == "stranded_hvac_suppression_restored"
        assert payload["restore_mode"] == "cool"


# ---------------------------------------------------------------------------
# Dual fan status tests (Issue #374)
# ---------------------------------------------------------------------------


def _make_coordinator_for_fan_status(
    fan_mode: str,
    fan_active: bool = False,
    fan_override_active: bool = False,
    natural_vent_active: bool = False,
    physical_state: bool | None = None,
    climate_fan_mode: str = "auto",
    climate_hvac_action: str = "",
    recent_fan_command: bool = False,
):
    """Build a minimal coordinator stub for testing fan.whf_status / fan.hvac_status.

    Uses object.__new__ to bypass DataUpdateCoordinator.__init__, then attaches only the
    attributes required by the two status methods and fan.status.

    Issue #510 0.1c: recent_fan_command controls fan.is_recent_command()'s return value,
    which the "active (unconfirmed)" branch now consults — mocked directly (matching this
    file's existing idiom for the same real-clock-dependent check elsewhere) rather than
    exercising the real dt_util-based implementation. Defaults to False (settled -> ground
    truth wins, "inactive"), matching a coordinator with no recent fan command.
    """
    from custom_components.climate_advisor.coordinator import ClimateAdvisorCoordinator

    coord = object.__new__(ClimateAdvisorCoordinator)

    hass = MagicMock()
    cs = MagicMock()
    cs.attributes = {"fan_mode": climate_fan_mode, "hvac_action": climate_hvac_action}
    hass.states.get.return_value = cs
    coord.hass = hass

    coord.config = {"climate_entity": "climate.thermostat"}

    ae = MagicMock()
    ae.config = {CONF_FAN_MODE: fan_mode}
    ae.fan_owner.active = fan_active
    ae.fan_owner.override_active = fan_override_active
    ae.natural_vent.active = natural_vent_active
    # Issue #1104: the shared classifier is real (not a MagicMock attribute), reading the same stub state.
    import types as _types

    ae.hass = hass
    ae.climate_entity = "climate.thermostat"
    ae.fan_owner.command_pending = False
    ae.fan_owner.recent_command = lambda threshold_seconds=30.0: recent_fan_command
    ae.fan_owner.physical_state = None
    ae.fan_owner.host = FanOwnerHost(ae)
    ae.fan_owner.is_thermostat_schedule_blower = _types.MethodType(FanOwner.is_thermostat_schedule_blower, ae.fan_owner)
    coord.automation_engine = ae

    # Wire fan.physical_state to return the supplied physical_state value
    coord.fan.physical_state = MagicMock(return_value=physical_state)
    coord.fan.is_recent_command = MagicMock(return_value=recent_fan_command)

    return coord


class TestDualFanStatus:
    """Tests for fan.whf_status() and fan.hvac_status() (Issue #374).

    Both methods are on the coordinator. Tests use a minimal coordinator stub built via
    object.__new__ to avoid DataUpdateCoordinator.__init__ requirements.
    """

    def test_whf_status_returns_none_when_not_configured(self):
        """fan.whf_status returns None when fan_mode is FAN_MODE_HVAC."""
        coord = _make_coordinator_for_fan_status(fan_mode=FAN_MODE_HVAC)
        assert coord.fan.whf_status() is None

    def test_whf_status_returns_none_when_disabled(self):
        """fan.whf_status returns None when fan_mode is FAN_MODE_DISABLED."""
        coord = _make_coordinator_for_fan_status(fan_mode=FAN_MODE_DISABLED)
        assert coord.fan.whf_status() is None

    def test_hvac_fan_status_returns_none_when_not_configured(self):
        """fan.hvac_status returns None when fan_mode is FAN_MODE_WHOLE_HOUSE."""
        coord = _make_coordinator_for_fan_status(fan_mode=FAN_MODE_WHOLE_HOUSE)
        assert coord.fan.hvac_status() is None

    def test_hvac_fan_status_returns_none_when_disabled(self):
        """fan.hvac_status returns None when fan_mode is FAN_MODE_DISABLED."""
        coord = _make_coordinator_for_fan_status(fan_mode=FAN_MODE_DISABLED)
        assert coord.fan.hvac_status() is None

    def test_whf_status_active_when_fan_active_and_physical_on(self):
        """fan.whf_status returns 'active' when _fan_active=True and physical state=True."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=True,
            physical_state=True,
        )
        assert coord.fan.whf_status() == "active"

    def test_whf_status_active_unconfirmed_when_physical_off(self):
        """fan.whf_status returns 'active (unconfirmed)' when _fan_active=True but
        physical=False, WITHIN the recent-command transient window (Issue #510 0.1c)."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=True,
            physical_state=False,
            recent_fan_command=True,
        )
        result = coord.fan.whf_status()
        assert result == "active (unconfirmed)"

    def test_whf_status_settles_to_inactive_once_stale(self):
        """Issue #510 0.1c: once NOT within the recent-command window, ground truth wins —
        'active (unconfirmed)' must not persist indefinitely (the reported #510 WARNING fired
        138 times over 24+ hours before this fix)."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=True,
            physical_state=False,
            recent_fan_command=False,
        )
        with patch("custom_components.climate_advisor.fan_live._LOGGER") as mock_logger:
            result = coord.fan.whf_status()
        assert result == "inactive"
        mock_logger.warning.assert_called_once()

    def test_hvac_fan_status_active_when_fan_active(self):
        """fan.hvac_status returns 'active' when _fan_active=True and the
        thermostat confirms the fan is running (Issue #571 — this function gained a
        ground-truth cross-check mirroring fan.whf_status(), so climate_hvac_action
        must now say 'fan' the same way physical_state=True does for the WHF sibling)."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_HVAC,
            fan_active=True,
            climate_hvac_action="fan",
        )
        assert coord.fan.hvac_status() == "active"

    def test_hvac_fan_status_active_unconfirmed_when_thermostat_off(self):
        """Issue #571: mirrors test_whf_status_active_unconfirmed_when_physical_off() —
        _fan_active=True but the thermostat doesn't yet confirm it, within the
        recent-command transient window -> 'active (unconfirmed)', not a stale-flag warning."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_HVAC,
            fan_active=True,
            climate_hvac_action="",
            recent_fan_command=True,
        )
        assert coord.fan.hvac_status() == "active (unconfirmed)"

    def test_hvac_fan_status_settles_to_inactive_once_stale(self):
        """Issue #571: mirrors test_whf_status_settles_to_inactive_once_stale() — once NOT
        within the recent-command window, ground truth wins and a WARNING is logged."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_HVAC,
            fan_active=True,
            climate_hvac_action="",
            recent_fan_command=False,
        )
        with patch("custom_components.climate_advisor.fan_live._LOGGER") as mock_logger:
            result = coord.fan.hvac_status()
        assert result == "inactive"
        mock_logger.warning.assert_called_once()

    def test_hvac_fan_status_running_untracked_respects_recent_command_guard(self):
        """Issue #571: the OFF-direction fallback (fan not CA-owned, thermostat says on)
        must NOT report 'running (untracked)' within 30s of CA's own most recent fan
        command — mirrors the WHF/general fan_status coverage for the same guard."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_HVAC,
            fan_active=False,
            climate_hvac_action="fan",
            recent_fan_command=True,
        )
        assert coord.fan.hvac_status() == "inactive"

    def test_hvac_fan_status_running_untracked_when_not_recent(self):
        """Companion to the guard test above — proves the guard doesn't over-suppress
        genuine untracked detection once outside the recent-command window."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_HVAC,
            fan_active=False,
            climate_hvac_action="fan",
            recent_fan_command=False,
        )
        assert coord.fan.hvac_status() == "running (thermostat)"

    def test_both_mode_returns_whf_active_and_hvac_active(self):
        """FAN_MODE_BOTH: both fan.whf_status and fan.hvac_status return 'active'."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_BOTH,
            fan_active=True,
            physical_state=True,
            climate_hvac_action="fan",
        )
        assert coord.fan.whf_status() == "active"
        assert coord.fan.hvac_status() == "active"

    def test_compute_fan_status_active_unconfirmed_within_recent_command_window(self):
        """fan.status returns 'active (unconfirmed)' when _fan_active=True but
        physical=False, WITHIN the recent-command transient window (Issue #510 0.1c)."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=True,
            physical_state=False,
            recent_fan_command=True,
        )
        result = coord.fan.status()
        assert result == "active (unconfirmed)"

    def test_compute_fan_status_warns_and_settles_on_stale_flag(self):
        """Issue #510 0.1c: once NOT within the recent-command window, ground truth wins and
        the WARNING fires — must not stay 'active (unconfirmed)' indefinitely."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=True,
            physical_state=False,
            recent_fan_command=False,
        )
        with patch("custom_components.climate_advisor.fan_live._LOGGER") as mock_logger:
            result = coord.fan.status()
        assert result == "inactive"
        mock_logger.warning.assert_called_once()

    def test_compute_fan_status_whf_untracked_respects_recent_command_guard(self):
        """Issue #571: fan.status's WHF ground-truth fallback must NOT report
        'running (untracked)' within 30s of CA's own most recent fan command."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=False,
            physical_state=True,
            recent_fan_command=True,
        )
        assert coord.fan.status() == "inactive"

    def test_compute_fan_status_whf_untracked_when_not_recent(self):
        """Companion to the guard test above -- proves the guard doesn't over-suppress
        genuine untracked detection once outside the recent-command window."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=False,
            physical_state=True,
            recent_fan_command=False,
        )
        assert coord.fan.status() == "running (untracked)"

    def test_compute_fan_status_hvac_untracked_respects_recent_command_guard(self):
        """Issue #571: fan.status's HVAC/BOTH ground-truth fallback (thermostat
        attributes) must NOT report 'running (untracked)' within 30s of CA's own most
        recent fan command."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_HVAC,
            fan_active=False,
            climate_hvac_action="fan",
            recent_fan_command=True,
        )
        assert coord.fan.status() == "inactive"

    def test_compute_fan_status_hvac_untracked_when_not_recent(self):
        """Companion to the guard test above for the HVAC/BOTH branch."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_HVAC,
            fan_active=False,
            climate_hvac_action="fan",
            recent_fan_command=False,
        )
        assert coord.fan.status() == "running (thermostat)"

    def test_whf_status_nat_vent_idle(self):
        """fan.whf_status returns 'nat-vent (session active, fan idle)' when nat-vent active, fan idle."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=False,
            natural_vent_active=True,
            physical_state=False,
        )
        assert coord.fan.whf_status() == "nat-vent (session active, fan idle)"

    def test_whf_status_nat_vent_stale_flag_confirmed_running(self):
        """Issue #510 0.1b regression test: the exact reported bug — a stale
        _natural_vent_active flag must NOT mask a WHF that ground truth confirms is
        physically running. Must return 'running (untracked)', not
        'nat-vent (session active, fan idle)'."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=False,
            natural_vent_active=True,
            physical_state=True,  # ground truth: WHF is physically ON
        )
        with patch("custom_components.climate_advisor.fan_live._LOGGER") as mock_logger:
            result = coord.fan.whf_status()
        assert result == "running (untracked)"
        assert result != "nat-vent (session active, fan idle)"
        mock_logger.info.assert_called_once()

    def test_compute_fan_status_nat_vent_stale_flag_confirmed_running(self):
        """Issue #510 0.1b regression test (same scenario, fan.status variant) —
        also asserts the new INFO log line fires so this correction is diagnosable live."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=False,
            natural_vent_active=True,
            physical_state=True,
        )
        with patch("custom_components.climate_advisor.fan_live._LOGGER") as mock_logger:
            result = coord.fan.status()
        assert result == "running (untracked)"
        mock_logger.info.assert_called_once()
        assert "nat-vent session flag stale" in mock_logger.info.call_args[0][0]

    def test_whf_status_nat_vent_cycling_off_recent_command_not_external(self):
        """Issue #955 regression test: a nat-vent MID-SESSION cycle-off
        (_natural_vent_active stays True) must not be reported as 'running
        (untracked)' while CA's own off-command is still propagating to the
        physical entity — mirrors the session-exit guard from #571. No INFO log
        should fire either, since this is not a genuinely stale flag."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=False,
            natural_vent_active=True,
            physical_state=True,
            recent_fan_command=True,
        )
        with patch("custom_components.climate_advisor.fan_live._LOGGER") as mock_logger:
            result = coord.fan.whf_status()
        assert result == "nat-vent (session active, fan idle)"
        mock_logger.info.assert_not_called()

    def test_compute_fan_status_nat_vent_cycling_off_recent_command_not_external(self):
        """Issue #955 regression test (same scenario, fan.status variant)."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=False,
            natural_vent_active=True,
            physical_state=True,
            recent_fan_command=True,
        )
        with patch("custom_components.climate_advisor.fan_live._LOGGER") as mock_logger:
            result = coord.fan.status()
        assert result == "nat-vent (session active, fan idle)"
        mock_logger.info.assert_not_called()

    def test_hvac_fan_status_nat_vent_idle(self):
        """fan.hvac_status returns 'nat-vent (session active, fan idle)' when nat-vent active, fan idle."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_HVAC,
            fan_active=False,
            natural_vent_active=True,
        )
        assert coord.fan.hvac_status() == "nat-vent (session active, fan idle)"

    def test_whf_status_running_untracked_when_physical_on(self):
        """fan.whf_status returns 'running (untracked)' when physical state=True but CA flags clear."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=False,
            physical_state=True,
        )
        assert coord.fan.whf_status() == "running (untracked)"

    def test_whf_status_untracked_respects_recent_command_guard(self):
        """Issue #571: fan.whf_status must NOT report 'running (untracked)' within 30s
        of CA's own most recent fan command -- the physical entity simply hasn't caught up
        to CA's own just-issued off-command yet."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=False,
            physical_state=True,
            recent_fan_command=True,
        )
        assert coord.fan.whf_status() == "inactive"

    def test_hvac_fan_status_running_untracked_via_thermostat(self):
        """fan.hvac_status returns 'running (untracked)' when thermostat fan_mode='on'."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_HVAC,
            fan_active=False,
            climate_fan_mode="on",
        )
        assert coord.fan.hvac_status() == "running (untracked)"

    def test_whf_status_override_running(self):
        """fan.whf_status returns 'running (manual override)' when override active and physical on."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_override_active=True,
            fan_active=False,
            physical_state=True,
        )
        assert coord.fan.whf_status() == "running (manual override)"

    def test_whf_status_override_off(self):
        """fan.whf_status returns 'off (manual override)' when override active but physical off."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_override_active=True,
            fan_active=False,
            physical_state=False,
        )
        assert coord.fan.whf_status() == "off (manual override)"

    def test_hvac_fan_status_override_running(self):
        """fan.hvac_status returns 'running (manual override)' when override active and fan active."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_HVAC,
            fan_override_active=True,
            fan_active=True,
        )
        assert coord.fan.hvac_status() == "running (manual override)"

    def test_hvac_fan_status_override_off(self):
        """fan.hvac_status returns 'off (manual override)' when override active but fan inactive."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_HVAC,
            fan_override_active=True,
            fan_active=False,
            climate_fan_mode="auto",
        )
        assert coord.fan.hvac_status() == "off (manual override)"

    def test_hvac_fan_status_override_running_ground_truth_confirms(self):
        """Issue #988: mirrors test_whf_status_override_running -- override active,
        CA's own fan_active=False, but the thermostat itself confirms the fan is running.
        Must report 'running (manual override)', not trust the stale False flag."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_HVAC,
            fan_override_active=True,
            fan_active=False,
            climate_fan_mode="on",
        )
        assert coord.fan.hvac_status() == "running (manual override)"

    def test_hvac_fan_status_nat_vent_idle_ground_truth_confirms_running(self):
        """Issue #988: mirrors test_whf_status_nat_vent_cycling_off_runs_ground_truth_fallback --
        nat-vent session flag is stale but the thermostat confirms the fan is genuinely
        running; must report 'running (untracked)', not the stale idle label."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_HVAC,
            fan_active=False,
            natural_vent_active=True,
            climate_fan_mode="on",
        )
        with patch("custom_components.climate_advisor.fan_live._LOGGER") as mock_logger:
            result = coord.fan.hvac_status()
        assert result == "running (untracked)"
        mock_logger.info.assert_called_once()
        assert "nat-vent session flag stale" in mock_logger.info.call_args[0][0]

    def test_whf_status_inactive(self):
        """fan.whf_status returns 'inactive' when all flags clear and physical off."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=False,
            physical_state=False,
        )
        assert coord.fan.whf_status() == "inactive"

    def test_hvac_fan_status_inactive(self):
        """fan.hvac_status returns 'inactive' when all flags clear and thermostat fan=auto."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_HVAC,
            fan_active=False,
            climate_fan_mode="auto",
        )
        assert coord.fan.hvac_status() == "inactive"


class TestWhfStatusRateLimitSuffix:
    """Issue #641: fan.whf_status() must surface an active rate-limit suppression
    via a suffix on the existing status string, per the Status Card Ontology rule
    (extend the existing card's value, don't add a new one)."""

    def test_suffix_shown_while_within_cooldown(self):
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=False,
            physical_state=False,
        )
        now = datetime(2026, 8, 15, 6, 41, 0)
        applies_at = now + timedelta(seconds=120)
        coord.automation_engine.fan_owner.rate_limited_until = applies_at
        coord.automation_engine.fan_owner.rate_limited_direction = "deactivate"
        with patch("custom_components.climate_advisor.coordinator.dt_util.now", return_value=now):
            result = coord.fan.whf_status()
        # Issue #1341: the card uses the one clock formatter (12-hour in English, no seconds)
        assert result == "inactive (off pending — 5-min floor, applies at 6:43 AM)"

    def test_suffix_absent_once_cooldown_elapses(self):
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=False,
            physical_state=False,
        )
        now = datetime(2026, 8, 15, 6, 41, 0)
        coord.automation_engine.fan_owner.rate_limited_until = now - timedelta(seconds=1)  # already lifted
        with patch("custom_components.climate_advisor.coordinator.dt_util.now", return_value=now):
            result = coord.fan.whf_status()
        assert result == "inactive"

    def test_suffix_absent_when_never_rate_limited(self):
        """MagicMock's default unset-attribute truthiness must not be mistaken for an
        active cooldown — the isinstance(until, datetime) guard is load-bearing here,
        matching this codebase's established mocked-engine defensive pattern."""
        coord = _make_coordinator_for_fan_status(
            fan_mode=FAN_MODE_WHOLE_HOUSE,
            fan_active=True,
            physical_state=True,
        )
        # coord.automation_engine is a bare MagicMock() — _fan_rate_limited_until was
        # never set, so accessing it returns a truthy MagicMock, not None.
        assert coord.fan.whf_status() == "active"


class TestCommandWhfControlEntity:
    """Issue #449 — dedup-safe WHF control-entity commands in dual-entity setups.

    Root cause (confirmed via real HA entity history, not theory): once a one-way
    transmitter entity's HA-reported state already says "on", a plain turn_on call is
    silently absorbed and never reaches the physical device — the real fan stayed off
    for hours while CA repeated the same no-op command every 10 minutes.
    """

    def _engine(self, *, control_state, ground_truth):
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.whf"})
        if control_state is None:
            engine.hass.states.get = MagicMock(return_value=None)
        else:
            state_mock = MagicMock()
            state_mock.state = control_state
            engine.hass.states.get = MagicMock(return_value=state_mock)
        engine.fan_owner.physical_state = MagicMock(return_value=ground_truth)
        return engine

    def test_no_ground_truth_sends_plain_command_regardless_of_control_state(self):
        """Command-only mode (or the callback currently returns None) — always the
        plain, direct command, matching pre-#449 behavior exactly. A control entity
        already reading "on" must NOT trigger a toggle here — this is the blast-radius
        boundary for single-entity setups."""
        engine = self._engine(control_state="on", ground_truth=None)

        commanded = asyncio.run(engine.fan_owner._command_whf_control_entity(True, reason="test"))

        assert commanded is True
        calls = engine.hass.services.async_call.call_args_list
        assert len(calls) == 1
        assert calls[0].args == ("fan", "turn_on", {"entity_id": "fan.whf"})

    def test_want_on_control_on_ground_truth_on_leaves_alone(self):
        """Both signals agree the fan is really on — no command, nothing to fix."""
        engine = self._engine(control_state="on", ground_truth=True)

        commanded = asyncio.run(engine.fan_owner._command_whf_control_entity(True, reason="test"))

        assert commanded is False
        engine.hass.services.async_call.assert_not_called()

    def test_want_on_control_on_ground_truth_off_forces_toggle(self):
        """The confirmed real-world bug (#449): control claims on but the fan is really off — must force a real
        transition, not a single (silently-dropped) turn_on. Issue #1215: the off goes out now and the turn_on 5 s
        later in its own task, outside the decision lock (there is no sleep inside the helper any more)."""
        engine = self._engine(control_state="on", ground_truth=False)
        engine.fan_owner.active = True
        timers: list = []

        with (
            patch(
                "custom_components.climate_advisor.shutdown_guard.async_call_later",
                side_effect=lambda hass, delay, fn: timers.append((delay, fn)) or MagicMock(),
            ),
            patch("custom_components.climate_advisor.automation.dt_util.now", return_value=datetime(2026, 1, 1)),
        ):
            commanded = asyncio.run(engine.fan_owner._command_whf_control_entity(True, reason="test"))
            calls = engine.hass.services.async_call.call_args_list
            assert commanded is True
            assert [c.args for c in calls] == [("fan", "turn_off", {"entity_id": "fan.whf"})]
            assert [d for d, _ in timers] == [5.0], "the turn_on must be a deferred 5 s step, not an inline sleep"

            asyncio.run(engine.fan_owner._finish_forced_whf_start("fan.whf", "fan", "test"))

        calls = engine.hass.services.async_call.call_args_list
        assert [c.args for c in calls] == [
            ("fan", "turn_off", {"entity_id": "fan.whf"}),
            ("fan", "turn_on", {"entity_id": "fan.whf"}),
        ]

    def test_want_off_control_off_ground_truth_off_leaves_alone(self):
        """Both signals agree the fan is really off — no command needed."""
        engine = self._engine(control_state="off", ground_truth=False)

        commanded = asyncio.run(engine.fan_owner._command_whf_control_entity(False, reason="test"))

        assert commanded is False
        engine.hass.services.async_call.assert_not_called()

    def test_want_off_control_off_ground_truth_on_sends_one_plain_off_and_never_a_turn_on(self):
        """Issue #1215 (was: "forces on->wait->off"). Control reads off but the fan still runs: with the firmware
        following the remote's real power state this is a stop whose power reading has not caught up yet, and the
        old on-then-off restarted the fan 29 times in two minutes. A stop is ONE plain turn_off, never a turn_on,
        and there is no sleep to hold the decision lock."""
        engine = self._engine(control_state="off", ground_truth=True)

        with (
            patch("custom_components.climate_advisor.automation.asyncio.sleep", new=AsyncMock()) as mock_sleep,
            patch("custom_components.climate_advisor.automation.dt_util.now", return_value=datetime(2026, 1, 1)),
        ):
            commanded = asyncio.run(engine.fan_owner._command_whf_control_entity(False, reason="test"))

        assert commanded is True
        assert [c.args for c in engine.hass.services.async_call.call_args_list] == [
            ("fan", "turn_off", {"entity_id": "fan.whf"})
        ]
        mock_sleep.assert_not_awaited()

    def test_a_stop_already_converging_is_not_sent_again(self):
        """Issue #1215: a second stop inside the first one's convergence window is the same stop."""
        engine = self._engine(control_state="on", ground_truth=True)
        clock = [datetime(2026, 11, 1, 15, 12, 14)]
        with patch("custom_components.climate_advisor.automation.dt_util.now", side_effect=lambda: clock[0]):
            assert asyncio.run(engine.fan_owner._command_whf_control_entity(False, reason="first")) is True
            engine.hass.states.get.return_value.state = "off"  # the entity flipped; the power reading still says on
            clock[0] += timedelta(seconds=5)
            assert asyncio.run(engine.fan_owner._command_whf_control_entity(False, reason="second")) is False
        assert len(engine.hass.services.async_call.call_args_list) == 1

    def test_a_start_inside_the_spin_up_lag_is_not_drift(self):
        """Issue #1215 mirror A: control on + power reading not yet on, seconds after CA's own turn_on, is the fan
        spinning up. The #449 off-then-on there would stop a fan CA just started."""
        engine = self._engine(control_state="off", ground_truth=False)
        clock = [datetime(2026, 11, 1, 15, 12, 30)]
        with patch("custom_components.climate_advisor.automation.dt_util.now", side_effect=lambda: clock[0]):
            assert (
                asyncio.run(engine.fan_owner._command_whf_control_entity(True, reason="start")) is True
            )  # plain turn_on
            engine.hass.states.get.return_value.state = "on"  # the entity flipped; the power reading lags 5.5 s
            clock[0] += timedelta(seconds=2)
            assert asyncio.run(engine.fan_owner._command_whf_control_entity(True, reason="re-entry")) is False
        assert [c.args[1] for c in engine.hass.services.async_call.call_args_list] == ["turn_on"]

    def test_a_start_after_the_lag_with_the_fan_still_off_is_the_449_drift_and_still_forces_a_transition(self):
        """The evidence the off-then-on stays for the START direction: entity on, fan off 30 s after the last
        command (a wall switch or power loss; the firmware change only covers the remote)."""
        engine = self._engine(control_state="on", ground_truth=False)
        engine.fan_owner.active = True
        clock = [datetime(2026, 11, 1, 15, 12, 30)]
        engine.fan_owner._record_whf_command("on", control_was_on=False)
        clock[0] += timedelta(seconds=30)
        with (
            patch("custom_components.climate_advisor.automation.dt_util.now", side_effect=lambda: clock[0]),
            patch("custom_components.climate_advisor.shutdown_guard.async_call_later", return_value=MagicMock()),
        ):
            engine.fan_owner.whf_last_command = ("on", datetime(2026, 11, 1, 15, 12, 30), False)
            assert asyncio.run(engine.fan_owner._command_whf_control_entity(True, reason="drift")) is True
        assert [c.args[1] for c in engine.hass.services.async_call.call_args_list] == ["turn_off"]

    def test_a_forced_start_never_turns_on_into_a_sealed_house(self):
        """Issue #1215: the 5 s second step re-checks the gates; the house sealed meanwhile -> no turn_on."""
        engine = self._engine(control_state="off", ground_truth=False)
        engine.fan_owner.active = True
        engine.whf_safety.start_blocked_by_sealed_house = MagicMock(return_value=True)
        engine.fan_owner.deactivate = AsyncMock()
        asyncio.run(engine.fan_owner._finish_forced_whf_start("fan.whf", "fan", "drift"))
        assert not [c for c in engine.hass.services.async_call.call_args_list if c.args[1] == "turn_on"]
        engine.fan_owner.deactivate.assert_awaited_once()
        # and the helper itself refuses a turn_on while sealed
        assert asyncio.run(engine.fan_owner._command_whf_control_entity(True, reason="x")) is False
        assert not [c for c in engine.hass.services.async_call.call_args_list if c.args[1] == "turn_on"]

    def test_a_forced_start_never_turns_on_inside_an_occupant_fan_off_pause(self):
        """Issue #1205 x #1215: the occupant turned the fan off inside the 5 s gap and that started the fan-off
        pause -> the second step sends no turn_on."""
        engine = self._engine(control_state="off", ground_truth=False)
        engine.fan_owner.active = True
        engine.fan_owner.off_hold_active = MagicMock(return_value=True)
        asyncio.run(engine.fan_owner._finish_forced_whf_start("fan.whf", "fan", "drift"))
        assert not [c for c in engine.hass.services.async_call.call_args_list if c.args[1] == "turn_on"]

    def test_control_does_not_match_desired_sends_single_direct_command(self):
        """Control genuinely needs to transition — no toggle needed, one command."""
        engine = self._engine(control_state="off", ground_truth=False)

        commanded = asyncio.run(engine.fan_owner._command_whf_control_entity(True, reason="test"))

        assert commanded is True
        calls = engine.hass.services.async_call.call_args_list
        assert len(calls) == 1
        assert calls[0].args == ("fan", "turn_on", {"entity_id": "fan.whf"})

    def test_hvac_mode_is_a_no_op(self):
        """FAN_MODE_HVAC must be entirely unaffected — the helper no-ops for this
        archetype regardless of inputs, confirming the blast-radius boundary."""
        engine = self._engine(control_state="on", ground_truth=False)
        engine.config[CONF_FAN_MODE] = FAN_MODE_HVAC

        commanded = asyncio.run(engine.fan_owner._command_whf_control_entity(True, reason="test"))

        assert commanded is False
        engine.hass.services.async_call.assert_not_called()


class TestCommandWhfControlEntityWiring:
    """Issue #449 — confirms the new helper is genuinely load-bearing through
    _activate_fan()/_deactivate_fan()/drift-reconciliation, not dead code."""

    def test_activate_fan_uses_the_new_helper(self):
        """_activate_fan()'s WHF branch must route through _command_whf_control_entity,
        not a direct service call — proven by forcing the toggle path and confirming
        the resulting 2-call sequence."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.whf"})
        state_mock = MagicMock()
        state_mock.state = "on"
        engine.hass.states.get = MagicMock(return_value=state_mock)
        engine.fan_owner.physical_state = MagicMock(return_value=False)
        timers: list = []

        with (
            patch(
                "custom_components.climate_advisor.shutdown_guard.async_call_later",
                side_effect=lambda hass, delay, fn: timers.append((delay, fn)) or MagicMock(),
            ),
            patch("custom_components.climate_advisor.automation.dt_util.now", return_value=datetime(2026, 1, 1)),
        ):
            asyncio.run(engine.fan_owner.activate(reason="test"))
            calls = [c for c in engine.hass.services.async_call.call_args_list if c.args[0] == "fan"]
            assert [c.args[1] for c in calls] == ["turn_off"], f"Expected the forced toggle's first step, got {calls}"
            assert [d for d, _ in timers if d == 5.0], "the turn_on step must be deferred (#1215: no inline sleep)"
            asyncio.run(engine.fan_owner._finish_forced_whf_start("fan.whf", "fan", "test"))

        calls = [c for c in engine.hass.services.async_call.call_args_list if c.args[0] == "fan"]
        assert [c.args[1] for c in calls] == ["turn_off", "turn_on"], f"Expected the forced toggle, got {calls}"
        assert engine.fan_owner.active is True

    def test_deactivate_fan_uses_the_new_helper(self):
        """_deactivate_fan()'s WHF branch must route through _command_whf_control_entity."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.whf"})
        engine.fan_owner.active = True
        state_mock = MagicMock()
        state_mock.state = "off"
        engine.hass.states.get = MagicMock(return_value=state_mock)
        engine.fan_owner.physical_state = MagicMock(return_value=True)

        with (
            patch("custom_components.climate_advisor.automation.asyncio.sleep", new=AsyncMock()) as mock_sleep,
            patch("custom_components.climate_advisor.automation.dt_util.now", return_value=datetime(2026, 1, 1)),
        ):
            asyncio.run(engine.fan_owner.deactivate(reason="test"))

        calls = [c for c in engine.hass.services.async_call.call_args_list if c.args[0] == "fan"]
        assert [c.args[1] for c in calls] == ["turn_off"], f"Expected ONE plain turn_off (#1215), got {calls}"
        mock_sleep.assert_not_awaited()
        assert engine.fan_owner.active is False

    def test_drift_correction_schedules_control_entity_reconcile(self):
        """The real overnight incident, reproduced and fixed end-to-end: control entity
        stuck "on", ground truth confirms off over 2 backstop ticks — the drift
        correction must schedule a reconcile that turns the control entity off (a
        single direct command, since control no longer matches "off" once we ask for
        it), so the next reactivation starts from a truthful state."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.whf"})
        state_mock = MagicMock()
        state_mock.state = "on"
        engine.hass.states.get = MagicMock(return_value=state_mock)
        engine.fan_owner.physical_state = MagicMock(return_value=False)
        engine.fan_owner.recent_command = MagicMock(return_value=False)
        engine.fan_owner.active = True

        scheduled: list = []
        engine.hass.async_create_task = MagicMock(side_effect=lambda coro: scheduled.append(coro))

        engine.fan_owner._reconcile_physical_drift()
        engine.fan_owner._reconcile_physical_drift()  # 2nd tick confirms drift -> CORRECT

        # Find the reconcile coroutine (not the min-runtime-cycle one _clear_fan_flags
        # also schedules) and run it for real to prove it issues the off command.
        assert scheduled, "Expected _reconcile_fan_physical_drift to schedule at least one task"
        engine.hass.services.async_call.reset_mock()
        for coro in scheduled:
            asyncio.run(coro)
        calls = [c for c in engine.hass.services.async_call.call_args_list if c.args[:2] == ("fan", "turn_off")]
        assert len(calls) == 1, (
            f"Expected exactly one turn_off reconcile command among scheduled tasks, got: "
            f"{engine.hass.services.async_call.call_args_list}"
        )


class TestReconcileFanDriftBookkeeping:
    """Issue #482 Part 1 — drift-reconciliation off-command must set the same
    _fan_command_pending/_fan_command_time bookkeeping every other WHF command site
    sets, so coordinator.fan.async_entity_changed() can suppress the resulting
    state-changed event as CA-initiated instead of misclassifying it as manual
    (which would start a spurious grace period).

    Occupant impact if this regresses: a self-correcting drift-reconciliation
    off-command gets misread as the user manually turning the fan off, starting an
    unwanted 90-minute (or however configured) manual-override grace period that
    blocks CA from re-engaging free cooling or HVAC when it otherwise should.
    """

    def _engine_with_confirmed_drift(self) -> tuple[AutomationEngine, list]:
        """Build an engine primed so _reconcile_fan_physical_drift() confirms drift
        on the 2nd call and schedules the off-command reconcile task (mirrors
        TestCommandWhfControlEntityWiring.test_drift_correction_schedules_control_entity_reconcile).
        """
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.whf"})
        state_mock = MagicMock()
        state_mock.state = "on"
        engine.hass.states.get = MagicMock(return_value=state_mock)
        engine.fan_owner.physical_state = MagicMock(return_value=False)
        engine.fan_owner.recent_command = MagicMock(return_value=False)
        engine.fan_owner.active = True

        scheduled: list = []
        engine.hass.async_create_task = MagicMock(side_effect=lambda coro: scheduled.append(coro))

        engine.fan_owner._reconcile_physical_drift()
        engine.fan_owner._reconcile_physical_drift()  # 2nd tick confirms drift -> CORRECT
        return engine, scheduled

    def test_bookkeeping_stamped_synchronously_before_task_runs(self):
        """The core Issue #482 Part 1 assertion: _fan_command_pending/_fan_command_time
        must already be set the instant _reconcile_fan_physical_drift() returns —
        BEFORE the scheduled off-command coroutine has actually been awaited/run.
        This is the exact window coordinator.fan.async_entity_changed() checks.

        Revert-test: reverting the Issue #482 Part 1 fix (removing the sync stamp
        before self.hass.async_create_task(...)) makes this assertion fail — the old
        code left _fan_command_pending=False and _fan_command_time unchanged through
        this whole window, matching every other unset-bookkeeping WHF command gap.
        """
        engine, scheduled = self._engine_with_confirmed_drift()

        try:
            assert scheduled, "Expected _reconcile_fan_physical_drift to schedule the reconcile task"
            # Bookkeeping must already be set — the task has NOT been run yet at this point.
            assert engine.fan_owner.command_pending is True, (
                "_fan_command_pending must be stamped synchronously before the off-command "
                "task is created, matching _activate_fan()/_deactivate_fan()'s pattern"
            )
            assert engine.fan_owner.command_time is not None, "_fan_command_time must be stamped synchronously"
        finally:
            # Close every scheduled-but-never-run coroutine to avoid an unraisable
            # "coroutine was never awaited" RuntimeWarning at cross-test GC time
            # (CLAUDE.md Testing Requirements — async mock hygiene).
            for coro in scheduled:
                coro.close()

    def test_bookkeeping_cleared_after_task_completes(self):
        """After the scheduled off-command coroutine actually runs to completion,
        _fan_command_pending must return to False — mirroring the finally-block
        pattern _activate_fan()/_deactivate_fan() already use, so the flag doesn't
        stay stuck True and wrongly suppress a later, genuinely-external fan change.
        """
        engine, scheduled = self._engine_with_confirmed_drift()

        for coro in scheduled:
            asyncio.run(coro)

        assert engine.fan_owner.command_pending is False, (
            "_fan_command_pending must be cleared once the reconcile off-command completes"
        )

    def test_fan_command_context_id_stamped_for_reconcile_off_command(self):
        """Issue #482 Part 2: the reconcile off-command routes through
        _call_fan_service_with_context (the same funnel _activate_fan/_deactivate_fan
        use), so it also records a command context — giving the resulting
        state-changed event a real HA Context to be attributed against."""
        engine, scheduled = self._engine_with_confirmed_drift()

        for coro in scheduled:
            asyncio.run(coro)

        assert engine._recent_fan_command_context_ids, (
            "Drift-reconciliation off-command must record a fan command context "
            "via _call_fan_service_with_context, same as every other WHF command site"
        )


class TestCallFanServiceWithContext:
    """Issue #482 Part 2 — every outgoing WHF fan/switch service call carries a
    fresh HA Context, and a short-lived recency set (Issue #561) records its id so
    coordinator.fan.async_entity_changed() can check event.context against it."""

    def test_context_kwarg_passed_to_service_call(self):
        """The service call must include a context= kwarg (a real Context instance,
        not None) — required for HA to propagate it onto the resulting state write."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.whf"})

        asyncio.run(engine.fan_owner._call_fan_service_with_context("fan", "turn_on", "fan.whf"))

        call = engine.hass.services.async_call.call_args_list[0]
        assert call.args == ("fan", "turn_on", {"entity_id": "fan.whf"})
        assert call.kwargs.get("context") is not None

    def test_fan_command_context_id_recorded(self):
        """The issued Context's id must be recorded, so the provenance check in
        coordinator.py has something real to compare against."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.whf"})
        assert engine._recent_fan_command_context_ids == []

        with patch("custom_components.climate_advisor.automation.dt_util.now", return_value=datetime(2026, 1, 1)):
            asyncio.run(engine.fan_owner._call_fan_service_with_context("fan", "turn_on", "fan.whf"))

            call = engine.hass.services.async_call.call_args_list[0]
            issued_context = call.kwargs["context"]
            assert engine.fan_owner.fan_command_context_matches(issued_context.id, None)

    def test_each_call_gets_a_distinct_context(self):
        """Two separate commands must not share a context id — otherwise a stale
        context from an earlier command could wrongly confirm attribution for a
        later, unrelated event."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.whf"})

        with patch("custom_components.climate_advisor.automation.dt_util.now", return_value=datetime(2026, 1, 1)):
            asyncio.run(engine.fan_owner._call_fan_service_with_context("fan", "turn_on", "fan.whf"))
            first_id = engine._recent_fan_command_context_ids[-1][0]

            asyncio.run(engine.fan_owner._call_fan_service_with_context("fan", "turn_off", "fan.whf"))
            second_id = engine._recent_fan_command_context_ids[-1][0]

        assert first_id is not None
        assert second_id is not None
        assert first_id != second_id

    def test_overlapping_commands_both_still_match(self):
        """Issue #561: two commands issued in quick succession must BOTH still be
        matchable afterward — the old single last-write-wins _fan_command_context_id
        would let the second overwrite the first, causing the first command's
        resulting state-changed event to be misattributed as a manual override."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.whf"})

        with patch("custom_components.climate_advisor.automation.dt_util.now", return_value=datetime(2026, 1, 1)):
            asyncio.run(engine.fan_owner._call_fan_service_with_context("fan", "turn_on", "fan.whf"))
            first_id = engine._recent_fan_command_context_ids[-1][0]

            asyncio.run(engine.fan_owner._call_fan_service_with_context("fan", "turn_on", "fan.whf"))
            second_id = engine._recent_fan_command_context_ids[-1][0]

            assert engine.fan_owner.fan_command_context_matches(first_id, None), (
                "the earlier command's context must still match after a second overlapping command"
            )
            assert engine.fan_owner.fan_command_context_matches(second_id, None)

    def test_stale_context_does_not_match_after_30s(self):
        """A context older than the 30s recency window must no longer match — otherwise
        a genuinely external fan change that happens to reuse an unrelated old id
        (astronomically unlikely, but the window bound must still hold) or a very
        late-arriving event should not be attributed to a long-past CA command."""
        engine = _make_automation_engine({CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE, CONF_FAN_ENTITY: "fan.whf"})
        fixed_now = datetime(2026, 1, 1, 12, 0, 0)

        with patch("custom_components.climate_advisor.automation.dt_util.now", return_value=fixed_now):
            engine.fan_owner._record_fan_command_context("ctx-old")
            # Backdate it past the 30s window directly, rather than sleeping in a test.
            engine._recent_fan_command_context_ids[0] = (
                "ctx-old",
                fixed_now - timedelta(seconds=31),
            )

            assert not engine.fan_owner.fan_command_context_matches("ctx-old", None)


class TestShouldRunUntrackedFanBackstop:
    """Issue #627: coordinator.fan.should_run_backstop() gates the
    backstop_30min "untracked fan" reconcile behind the startup-coalescing window, the
    same idiom every sibling override-detection check in coordinator.py already uses.

    Before this fix, the backstop's only gate was `_fan_override_active` — the exact flag
    restore_state()'s Issue #263/#327 clean-slate policy wipes to False on every restart.
    That let the backstop fire on the very first post-restart update cycle (before the
    300s coalescing window had any chance to settle), misclassify a whole-house fan still
    legitimately running under a pre-restart RF-remote timer as "unwarranted," turn it
    off, and release `_pre_fan_hvac_mode` — which then let `apply_classification()` commit
    the thermostat to Cool mode moments later with nothing left to stop it (a real
    AC/whole-house-fan mutex violation, live incident 2026-08-11).
    """

    def _make_coord(self, *, startup_coalesce_active: bool, fan_override_active: bool, grace_active: bool):
        coord = attach_fan_parts(MagicMock())
        coord._startup_coalesce_active = startup_coalesce_active
        coord.automation_engine = MagicMock()
        coord.automation_engine.fan_owner.override_active = fan_override_active
        coord.automation_engine._grace_active = grace_active
        return coord

    def test_suppressed_during_startup_coalescing_window(self):
        """REGRESSION GUARD: an untracked fan detected while _startup_coalesce_active is
        True (the exact post-restart state that misfired in the live incident — clean-slate
        already wiped _fan_override_active to False) must NOT trigger the backstop."""
        coord = self._make_coord(startup_coalesce_active=True, fan_override_active=False, grace_active=False)
        assert coord.fan.should_run_backstop(True) is False

    def test_fires_once_coalescing_window_closes(self):
        """The exact same untracked-fan/no-override/no-grace state must fire normally once
        _startup_coalesce_active flips False — the fix delays the decision, it doesn't
        remove it."""
        coord = self._make_coord(startup_coalesce_active=False, fan_override_active=False, grace_active=False)
        assert coord.fan.should_run_backstop(True) is True

    def test_not_untracked_never_fires_regardless_of_window(self):
        coord = self._make_coord(startup_coalesce_active=False, fan_override_active=False, grace_active=False)
        assert coord.fan.should_run_backstop(False) is False

    def test_active_fan_override_still_suppresses_outside_the_window(self):
        """Pre-existing behavior (unchanged by this fix): a live manual fan override still
        blocks the backstop even once the coalescing window has closed."""
        coord = self._make_coord(startup_coalesce_active=False, fan_override_active=True, grace_active=False)
        assert coord.fan.should_run_backstop(True) is False

    def test_active_grace_still_suppresses_outside_the_window(self):
        """Pre-existing behavior (unchanged by this fix): an active grace period still
        blocks the backstop even once the coalescing window has closed."""
        coord = self._make_coord(startup_coalesce_active=False, fan_override_active=False, grace_active=True)
        assert coord.fan.should_run_backstop(True) is False


# ---------------------------------------------------------------------------
# Issue #1180: CA turning HVAC off must not stop the blower the OCCUPANT turned on
# ---------------------------------------------------------------------------


class TestHvacOffKeepsOccupantBlower:
    """Under hvac_fan/both the occupant sets the thermostat blower to On for circulation; when Climate Advisor
    then turns heating/cooling off for its own reasons it must leave that blower running (Issue #1180)."""

    @staticmethod
    def _engine(fan_mode: str, thermostat_mode: str = "heat") -> AutomationEngine:
        # manual_grace_seconds=0: the override has no grace timer, so it is still active when the door pauses HVAC
        engine = _make_automation_engine(config_overrides={CONF_FAN_MODE: fan_mode, "manual_grace_seconds": 0})
        engine.hass.states.get.return_value.state = thermostat_mode
        engine.hass.states.get.return_value.attributes = {"fan_modes": ["auto", "on"], "fan_mode": "on"}
        engine._last_outdoor_temp = 95.0  # too hot for nat-vent: the open door pauses HVAC
        return engine

    @staticmethod
    def _press_blower(engine: AutomationEngine) -> None:
        engine.fan_owner.handle_fan_manual_override(fan_before="auto", fan_after="on", hvac_fan=True)

    @staticmethod
    def _auto_asserts(engine: AutomationEngine) -> list:
        return [c for c in _get_service_calls(engine, "climate", "set_fan_mode") if c[0][2]["fan_mode"] == "auto"]

    @pytest.mark.parametrize("fan_mode", [FAN_MODE_HVAC, FAN_MODE_BOTH])
    def test_door_window_pause_keeps_blower(self, fan_mode):
        engine = self._engine(fan_mode)
        self._press_blower(engine)
        asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        assert engine._paused_by_door is True
        assert _get_service_calls(engine, "climate", "set_hvac_mode"), "the pause must still turn HVAC off"
        assert self._auto_asserts(engine) == []
        assert engine.fan_owner.override_active is True
        assert engine.fan_owner.override_is_hvac_fan is True

    def test_mild_day_off_keeps_blower(self, caplog):
        """The mild-day switch-off (and every other CA-initiated off) funnels through ``_set_hvac_mode("off")``."""
        engine = self._engine(FAN_MODE_HVAC)
        self._press_blower(engine)
        with caplog.at_level("INFO", logger="custom_components.climate_advisor"):
            asyncio.run(engine._set_hvac_mode("off", reason="mild day — no heating or cooling needed"))

        assert "Fan auto-assert skipped with hvac_mode=off: occupant thermostat-blower override active" in caplog.text

        assert [c[0][2]["hvac_mode"] for c in _get_service_calls(engine, "climate", "set_hvac_mode")] == ["off"]
        assert self._auto_asserts(engine) == []
        assert engine.fan_owner.override_active is True

    def test_whf_press_under_both_replaces_blower_override(self):
        """A whole-house-fan press REPLACES the blower override (Issue #1133): HVAC suppression resets the
        thermostat blower as before, and the override now belongs to the whole-house fan."""
        engine = self._engine(FAN_MODE_BOTH)
        self._press_blower(engine)
        engine.fan_owner.handle_fan_manual_override(fan_before="off", fan_after="on", hvac_fan=False)
        assert engine.fan_owner.override_is_hvac_fan is False
        asyncio.run(engine._set_hvac_mode("off", reason="whole-house fan on"))

        assert len(self._auto_asserts(engine)) == 1

    @pytest.mark.parametrize("fan_mode", [FAN_MODE_HVAC, FAN_MODE_BOTH])
    def test_no_override_still_asserts_auto(self, fan_mode):
        engine = self._engine(fan_mode)
        asyncio.run(engine._set_hvac_mode("off", reason="mild day"))

        assert len(self._auto_asserts(engine)) == 1

    def test_ca_own_blower_still_asserts_auto(self):
        """CA started the blower itself (no occupant override): the post-heat reset still applies."""
        engine = self._engine(FAN_MODE_HVAC)
        asyncio.run(engine.fan_owner.activate(reason="min runtime"))
        assert engine.fan_owner.active is True
        assert engine.fan_owner.override_active is False
        asyncio.run(engine._set_hvac_mode("off", reason="mild day"))

        assert len(self._auto_asserts(engine)) == 1

    def test_override_end_returns_blower_to_auto(self):
        """After the occupant's blower override ends, CA's next HVAC-off (or fan stop) resets the blower again."""
        engine = self._engine(FAN_MODE_HVAC)
        self._press_blower(engine)
        asyncio.run(engine._set_hvac_mode("off", reason="mild day"))
        assert self._auto_asserts(engine) == []

        engine.fan_owner.clear_fan_override(reason="grace_expired")
        assert engine.fan_owner.override_active is False
        engine.fan_owner.active = True  # the blower is still physically running after the grace
        result = asyncio.run(engine.fan_owner.deactivate(reason="override ended"))

        assert result is FanCommandResult.EXECUTED
        assert len(self._auto_asserts(engine)) == 1
        asyncio.run(engine._set_hvac_mode("off", reason="mild day"))
        assert len(self._auto_asserts(engine)) == 2


@pytest.fixture(autouse=True)
def _freeze_module_now(frozen_now):
    """Issue #1186: this file's intended clock, applied per test (was an import-time assignment)."""
    frozen_now(_frozen_now_value())
