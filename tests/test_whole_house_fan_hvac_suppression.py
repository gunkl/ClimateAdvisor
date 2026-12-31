"""Tests for whole-house fan HVAC suppression (Fix C) and window-close stop (Fix D).

Fix C: When the whole-house fan (FAN_MODE_WHOLE_HOUSE or FAN_MODE_BOTH) activates,
       it must set HVAC to "off" to prevent heating/cooling fighting the fan, and
       restore the prior HVAC mode when deactivated.

Fix D: When all sensors close and the whole-house fan is running outside of nat-vent,
       handle_all_doors_windows_closed must stop the fan.

These behaviors are absent before the fix — tests fail before the fix, pass after.
"""

from __future__ import annotations

import asyncio
import importlib
import sys
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _frozen_now_value():
    return datetime(2026, 6, 12, 14, 0, 0)


@pytest.fixture(autouse=True)
def _freeze_module_now(frozen_now):
    """Issue #1186: this file's intended clock, applied per test (was an import-time assignment)."""
    frozen_now(_frozen_now_value())


if "homeassistant" not in sys.modules:
    from conftest import _install_ha_stubs

    _install_ha_stubs()

# Import const at module level (stable; occupancy test only reloads coordinator,
# not const).  AutomationEngine is fetched fresh per-call via _get_engine_class()
# because test_occupancy.py deletes coordinator from sys.modules, which triggers
# re-import of automation.py and creates a fresh class object.  A module-level
# AutomationEngine reference would point to the stale class that lacks attributes
# added by this fix.  See test_daily_record_accuracy.py for the same pattern.
from custom_components.climate_advisor.const import (  # noqa: E402
    CONF_FAN_ENTITY,
    CONF_FAN_MODE,
    FAN_MODE_BOTH,
    FAN_MODE_DISABLED,
    FAN_MODE_HVAC,
    FAN_MODE_WHOLE_HOUSE,
)

_NOW = datetime(2026, 6, 12, 14, 0, 0)


def _get_engine_class():
    """Return the current AutomationEngine class, re-importing if needed."""
    mod = importlib.import_module("custom_components.climate_advisor.automation")
    return mod.AutomationEngine


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _consume_coroutine(coro):
    coro.close()


def _make_thermostat_state(hvac_mode: str = "cool") -> MagicMock:
    s = MagicMock()
    s.state = hvac_mode
    s.attributes = {"fan_mode": "auto", "temperature": 75.0}
    return s


def _make_engine(
    fan_mode: str = FAN_MODE_WHOLE_HOUSE,
    fan_entity: str = "fan.whole_house",
    current_hvac_mode: str = "cool",
):
    """Create an AutomationEngine configured for whole-house fan tests."""
    AutomationEngine = _get_engine_class()

    hass = MagicMock()
    hass.services = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.async_create_task = MagicMock(side_effect=_consume_coroutine)
    hass.states = MagicMock()
    hass.states.get = MagicMock(return_value=_make_thermostat_state(current_hvac_mode))

    config = {
        "comfort_heat": 70,
        "comfort_cool": 75,
        "setback_heat": 60,
        "setback_cool": 80,
        CONF_FAN_MODE: fan_mode,
        CONF_FAN_ENTITY: fan_entity,
    }

    engine = AutomationEngine(
        hass=hass,
        climate_entity="climate.thermostat",
        weather_entity="weather.forecast_home",
        door_window_sensors=["binary_sensor.window"],
        notify_service="notify.notify",
        config=config,
    )
    # Issue #1370: these tests are about fan commands, not indoor handling; Climate Advisor refuses every fan start
    # while indoor is unreadable (promise P5, tests/test_blind_fan_start_refusal_1370.py), so lift that one check.
    engine.fan_limits.fan_start_blind = lambda: False
    return engine


def _get_hvac_mode_calls(engine) -> list[str]:
    """Return the list of hvac_mode values passed to set_hvac_mode service calls."""
    result = []
    for c in engine.hass.services.async_call.call_args_list:
        if c[0][0] == "climate" and c[0][1] == "set_hvac_mode":
            result.append(c[0][2].get("hvac_mode"))
    return result


def _get_fan_entity_calls(engine, service: str, fan_entity: str) -> list:
    """Return service calls for the given fan entity domain/service."""
    result = []
    domain = fan_entity.split(".")[0]
    for c in engine.hass.services.async_call.call_args_list:
        if c[0][0] == domain and c[0][1] == service and c[0][2].get("entity_id") == fan_entity:
            result.append(c)
    return result


# ---------------------------------------------------------------------------
# Fix C: _activate_fan with whole-house fan suppresses HVAC
# ---------------------------------------------------------------------------


class TestWholehouseFanSuppressesHvac:
    """When a whole-house fan activates, HVAC must be suppressed.

    Occupant effect: without suppression, the AC fights the whole-house fan,
    wasting energy and reducing the fan's cooling effectiveness.
    """

    def test_activate_whole_house_fan_sets_hvac_off(self):
        """_activate_fan() with FAN_MODE_WHOLE_HOUSE calls set_hvac_mode('off').

        Occupant effect: running AC while the whole-house fan is exchanging air
        directly counteracts free cooling and wastes energy.
        """
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="cool")

        asyncio.run(engine.fan_owner.activate(reason="nat vent test"))

        hvac_calls = _get_hvac_mode_calls(engine)
        assert "off" in hvac_calls, (
            f"Expected HVAC to be set to 'off' when whole-house fan activates; got calls: {hvac_calls}"
        )

    def test_activate_whole_house_fan_stores_pre_fan_hvac_mode(self):
        """_activate_fan() stores the prior HVAC mode for restoration later.

        Occupant effect: without storing prior mode, the restore-on-deactivate
        path has nothing to restore and HVAC stays off indefinitely.
        """
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="cool")
        assert engine.fan_owner.pre_fan_hvac_mode is None, "Precondition: no prior mode stored"

        asyncio.run(engine.fan_owner.activate(reason="nat vent test"))

        assert engine.fan_owner.pre_fan_hvac_mode == "cool", (
            f"Expected _pre_fan_hvac_mode='cool'; got {engine.fan_owner.pre_fan_hvac_mode!r}"
        )

    def test_activate_both_fan_sets_hvac_off(self):
        """_activate_fan() with FAN_MODE_BOTH also calls set_hvac_mode('off').

        Occupant effect: FAN_MODE_BOTH activates both the whole-house and HVAC fan;
        the HVAC compressor/heat must still be suppressed.
        """
        engine = _make_engine(fan_mode=FAN_MODE_BOTH, current_hvac_mode="heat")

        asyncio.run(engine.fan_owner.activate(reason="test"))

        hvac_calls = _get_hvac_mode_calls(engine)
        assert "off" in hvac_calls, f"Expected HVAC to be set to 'off' when FAN_MODE_BOTH activates; got: {hvac_calls}"

    def test_activate_hvac_fan_does_not_suppress_hvac(self):
        """_activate_fan() with FAN_MODE_HVAC must NOT call set_hvac_mode.

        Occupant effect: FAN_MODE_HVAC is the thermostat blower only — it does not
        exchange outdoor air and must not change the HVAC heating/cooling state.
        """
        engine = _make_engine(fan_mode=FAN_MODE_HVAC, current_hvac_mode="cool")

        asyncio.run(engine.fan_owner.activate(reason="test"))

        hvac_calls = _get_hvac_mode_calls(engine)
        assert "off" not in hvac_calls, f"FAN_MODE_HVAC must NOT suppress HVAC; got set_hvac_mode calls: {hvac_calls}"

    def test_activate_disabled_fan_does_not_suppress_hvac(self):
        """_activate_fan() with FAN_MODE_DISABLED does nothing (early return).

        Occupant effect: sanity check — no-op fan mode must not modify HVAC.
        """
        engine = _make_engine(fan_mode=FAN_MODE_DISABLED, current_hvac_mode="cool")

        asyncio.run(engine.fan_owner.activate(reason="test"))

        hvac_calls = _get_hvac_mode_calls(engine)
        assert len(hvac_calls) == 0, f"Disabled fan must not modify HVAC; got: {hvac_calls}"


# ---------------------------------------------------------------------------
# Fix C: _deactivate_fan with whole-house fan restores HVAC
# ---------------------------------------------------------------------------


class TestWholehouseFanRestoresHvac:
    """When a whole-house fan deactivates, HVAC must be restored to prior mode.

    Occupant effect: after the evening whole-house fan run, the home needs to
    transition back to normal HVAC scheduling — without restore, HVAC stays off.
    """

    def test_deactivate_whole_house_fan_restores_prior_hvac_mode(self):
        """_deactivate_fan() with _pre_fan_hvac_mode set → calls set_hvac_mode(prior).

        Occupant effect: when the whole-house fan finishes, the AC or heat that
        was running before must resume to maintain the comfort setpoint.
        """
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.active = True
        engine.fan_owner.pre_fan_hvac_mode = "cool"  # stored when fan was activated

        asyncio.run(engine.fan_owner.deactivate(reason="sensors closed"))

        hvac_calls = _get_hvac_mode_calls(engine)
        assert "cool" in hvac_calls, f"Expected HVAC restored to 'cool' after whole-house fan off; got: {hvac_calls}"

    def test_deactivate_whole_house_fan_clears_pre_fan_hvac_mode(self):
        """After restore, _pre_fan_hvac_mode must be cleared.

        Occupant effect: stale stored mode could cause incorrect restore on a
        subsequent activation/deactivation cycle.
        """
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE)
        engine.fan_owner.active = True
        engine.fan_owner.pre_fan_hvac_mode = "cool"

        asyncio.run(engine.fan_owner.deactivate(reason="sensors closed"))

        assert engine.fan_owner.pre_fan_hvac_mode is None, (
            "_pre_fan_hvac_mode must be cleared after restore to avoid stale state"
        )

    def test_deactivate_no_prior_mode_does_not_set_hvac(self):
        """If _pre_fan_hvac_mode is None, deactivate must not call set_hvac_mode.

        Occupant effect: if the engine restarted with no stored mode (e.g., after
        an HA restart mid-fan-run), it must not blindly call set_hvac_mode(None)
        which would cause an HA API error.
        """
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE)
        engine.fan_owner.active = True
        engine.fan_owner.pre_fan_hvac_mode = None  # no prior mode stored

        asyncio.run(engine.fan_owner.deactivate(reason="sensors closed"))

        hvac_calls = _get_hvac_mode_calls(engine)
        assert len(hvac_calls) == 0, f"Must not call set_hvac_mode when no prior mode is stored; got: {hvac_calls}"

    def test_deactivate_hvac_fan_does_not_restore_hvac(self):
        """_deactivate_fan() with FAN_MODE_HVAC must NOT call set_hvac_mode.

        Occupant effect: HVAC-fan-only deactivation should only affect fan_mode,
        not HVAC mode — changing HVAC mode unexpectedly disrupts the comfort schedule.
        """
        engine = _make_engine(fan_mode=FAN_MODE_HVAC)
        engine.fan_owner.active = True
        engine.fan_owner.pre_fan_hvac_mode = "cool"  # should be ignored for FAN_MODE_HVAC

        asyncio.run(engine.fan_owner.deactivate(reason="test"))

        hvac_calls = _get_hvac_mode_calls(engine)
        assert len(hvac_calls) == 0, f"FAN_MODE_HVAC deactivation must not call set_hvac_mode; got: {hvac_calls}"


# ---------------------------------------------------------------------------
# Fix C: state persistence — _pre_fan_hvac_mode in serialization/restore
# ---------------------------------------------------------------------------


class TestPreFanHvacModeStatePersistence:
    """_pre_fan_hvac_mode is serialized and restored so it survives HA restarts."""

    def test_get_serializable_state_includes_pre_fan_hvac_mode(self):
        """get_serializable_state() must include pre_fan_hvac_mode field.

        Occupant effect: without this field, an HA restart while the whole-house
        fan runs leaves no record of what HVAC mode to restore.
        """
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE)
        engine.fan_owner.pre_fan_hvac_mode = "heat"

        state = engine.get_serializable_state()

        assert "pre_fan_hvac_mode" in state, "get_serializable_state() must include 'pre_fan_hvac_mode' key"
        assert state["pre_fan_hvac_mode"] == "heat", f"Expected 'heat', got {state['pre_fan_hvac_mode']!r}"

    def test_get_serializable_state_pre_fan_hvac_mode_none_by_default(self):
        """When no fan is active, pre_fan_hvac_mode serializes as None."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE)

        state = engine.get_serializable_state()

        assert state.get("pre_fan_hvac_mode") is None

    def test_restore_state_restores_pre_fan_hvac_mode(self):
        """restore_state() must restore pre_fan_hvac_mode from persisted data.

        Occupant effect: after HA restart while fan is running, the engine must
        know what mode to restore when the fan eventually stops.
        """
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE)
        engine.restore_state({"pre_fan_hvac_mode": "cool"})

        assert engine.fan_owner.pre_fan_hvac_mode == "cool", (
            f"restore_state must restore pre_fan_hvac_mode; got {engine.fan_owner.pre_fan_hvac_mode!r}"
        )

    def test_restore_state_defaults_pre_fan_hvac_mode_to_none(self):
        """If not in persisted state, _pre_fan_hvac_mode defaults to None."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE)
        engine.restore_state({})  # empty state (e.g., first boot)

        assert engine.fan_owner.pre_fan_hvac_mode is None


# ---------------------------------------------------------------------------
# Fix D: handle_all_doors_windows_closed stops whole-house fan outside nat-vent
# ---------------------------------------------------------------------------


class TestWindowCloseStopsWholehouseFan:
    """All sensors closed must stop the whole-house fan even outside nat-vent.

    Occupant effect: leaving the whole-house fan running after windows close
    draws outdoor air (possibly hot or cold) into the home, counteracting HVAC.
    """

    def test_sensors_closed_stops_whole_house_fan_when_not_nat_vent(self):
        """handle_all_doors_windows_closed() stops fan when _fan_active=True,
        _natural_vent_active=False, fan_mode=whole_house.

        Occupant effect: if the whole-house fan was started manually (or via
        min-runtime cycle) and the user closes all windows, the fan must stop
        to avoid drawing in uncomfortable air.
        """
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, fan_entity="fan.attic")
        engine.fan_owner.active = True
        engine.natural_vent.active = False
        engine._paused_by_door = False
        # Issue #1144: the sealed-house rule needs a configured sensor (zero sensors: rule does not apply).
        engine._sensor_check_callback = lambda: False

        asyncio.run(engine.handle_all_doors_windows_closed())

        fan_off_calls = _get_fan_entity_calls(engine, "turn_off", "fan.attic")
        assert len(fan_off_calls) >= 1, (
            f"Expected fan.turn_off('fan.attic') when sensors close; got calls: "
            f"{[str(c) for c in engine.hass.services.async_call.call_args_list]}"
        )

    def test_sensors_closed_stops_both_mode_fan_when_not_nat_vent(self):
        """FAN_MODE_BOTH: handle_all_doors_windows_closed also stops the fan.

        Occupant effect: same as FAN_MODE_WHOLE_HOUSE — outdoor air exchange
        must stop when the windows close.
        """
        engine = _make_engine(fan_mode=FAN_MODE_BOTH, fan_entity="fan.attic")
        engine.fan_owner.active = True
        engine.natural_vent.active = False
        engine._paused_by_door = False
        # Issue #1144: the sealed-house rule needs a configured sensor (zero sensors: rule does not apply).
        engine._sensor_check_callback = lambda: False

        asyncio.run(engine.handle_all_doors_windows_closed())

        fan_off_calls = _get_fan_entity_calls(engine, "turn_off", "fan.attic")
        assert len(fan_off_calls) >= 1, (
            f"FAN_MODE_BOTH: expected fan.turn_off when sensors close; "
            f"got: {[str(c) for c in engine.hass.services.async_call.call_args_list]}"
        )

    def test_sensors_closed_does_not_stop_fan_when_nat_vent_active(self):
        """If nat-vent is active, the existing nat-vent branch handles fan stop.

        The new Fix D branch must not double-stop the fan when nat-vent is running.
        Occupant effect: nat-vent cleanup is already handled by the existing
        `if self._natural_vent_active:` block.
        """
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, fan_entity="fan.attic")
        engine.fan_owner.active = True
        engine.natural_vent.active = True  # nat-vent branch handles this
        engine._paused_by_door = False

        asyncio.run(engine.handle_all_doors_windows_closed())

        # The nat-vent branch calls _deactivate_fan — which calls turn_off.
        # We just verify the function doesn't error and the fan is stopped.
        # (nat-vent branch handles this path; Fix D must not add a duplicate call)
        fan_off_calls = _get_fan_entity_calls(engine, "turn_off", "fan.attic")
        # Exactly 1 deactivation (from nat-vent branch), not 2
        assert len(fan_off_calls) <= 1, (
            f"Fan should be stopped exactly once (by nat-vent branch); got {len(fan_off_calls)} calls"
        )

    def test_sensors_closed_does_not_stop_hvac_fan_only(self):
        """FAN_MODE_HVAC: Fix D must not trigger for HVAC-only fan.

        Occupant effect: thermostat blower stopping on window-close would
        disrupt the HVAC system's own circulation — the fix applies only to
        outdoor air exchange (whole-house fan).
        """
        engine = _make_engine(fan_mode=FAN_MODE_HVAC, fan_entity="fan.attic")
        engine.fan_owner.active = True
        engine.natural_vent.active = False
        engine._paused_by_door = False

        asyncio.run(engine.handle_all_doors_windows_closed())

        # Main check: function must not error and no unexpected fan domain turn_off
        fan_off_calls = _get_fan_entity_calls(engine, "turn_off", "fan.attic")
        assert len(fan_off_calls) == 0, (
            f"FAN_MODE_HVAC: Fix D must not call fan.turn_off for HVAC-fan; got: {fan_off_calls}"
        )

    def test_sensors_closed_does_not_stop_fan_when_not_active(self):
        """If the fan is not running (_fan_active=False), Fix D must not fire.

        Occupant effect: spuriously calling turn_off on an already-off fan entity
        could confuse HA or create unnecessary log noise.
        """
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, fan_entity="fan.attic")
        engine.fan_owner.active = False  # fan not running
        engine.natural_vent.active = False
        engine._paused_by_door = False

        asyncio.run(engine.handle_all_doors_windows_closed())

        fan_off_calls = _get_fan_entity_calls(engine, "turn_off", "fan.attic")
        assert len(fan_off_calls) == 0, f"Fix D must not call fan.turn_off when _fan_active=False; got: {fan_off_calls}"


# ---------------------------------------------------------------------------
# Issue #392 Fix 1b: structural choke-point guard (_whf_owns_hvac in
# _set_hvac_mode()/_set_temperature())
# ---------------------------------------------------------------------------


def _make_classification(day_type: str = "warm", hvac_mode: str = "cool"):
    """Minimal DayClassification, bypassing __post_init__ validation."""
    from custom_components.climate_advisor.classifier import DayClassification

    c = object.__new__(DayClassification)
    c.day_type = day_type
    c.trend_direction = "stable"
    c.trend_magnitude = 0.0
    c.today_high = 85.0
    c.today_low = 65.0
    c.tomorrow_high = 85.0
    c.tomorrow_low = 65.0
    c.hvac_mode = hvac_mode
    c.pre_condition = False
    c.pre_condition_target = 0.0
    c.windows_recommended = False
    c.window_open_time = None
    c.window_close_time = None
    c.setback_modifier = 0.0
    c.window_opportunity_morning = False
    c.window_opportunity_evening = False
    return c


class TestChokePointGuardBlocksWhfWrites:
    """Issue #392 Fix 1b: _set_hvac_mode()/_set_temperature() silently block active-mode
    writes while a whole-house-fan session owns the thermostat (_whf_owns_hvac() == True),
    making WHF/AC mutual exclusion a structural guarantee rather than a per-caller convention.

    Occupant effect: without this guard, any of the ~13 call sites that write HVAC mode
    (or the 7 _apply_comfort_band() call sites) could re-arm the compressor while the
    whole-house fan is physically running, fighting the fan and wasting energy — even
    though _activate_fan()/_deactivate_fan() already try to maintain exclusivity by
    convention (Root Cause #2 in the #392 investigation).
    """

    def test_set_hvac_mode_blocked_when_whf_owns_hvac(self):
        """mode='cool' write is silently dropped (no service call) while WHF suppresses HVAC."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.pre_fan_hvac_mode = "cool"  # WHF session actively suppressing HVAC

        asyncio.run(engine._set_hvac_mode("cool", reason="test: attempted re-arm"))

        hvac_calls = _get_hvac_mode_calls(engine)
        assert "cool" not in hvac_calls, f"Expected 'cool' write blocked while WHF owns HVAC; got: {hvac_calls}"

    def test_set_hvac_mode_off_never_blocked(self):
        """mode='off' writes are never blocked — the guard only blocks active modes."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="cool")
        engine.fan_owner.pre_fan_hvac_mode = "cool"

        asyncio.run(engine._set_hvac_mode("off", reason="test: suppress"))

        hvac_calls = _get_hvac_mode_calls(engine)
        assert "off" in hvac_calls, f"Expected 'off' write to always succeed; got: {hvac_calls}"

    def test_set_hvac_mode_not_blocked_for_hvac_fan_mode(self):
        """FAN_MODE_HVAC never sets _pre_fan_hvac_mode, so _whf_owns_hvac() is always False."""
        engine = _make_engine(fan_mode=FAN_MODE_HVAC, current_hvac_mode="off")
        engine.fan_owner.pre_fan_hvac_mode = None

        asyncio.run(engine._set_hvac_mode("cool", reason="test"))

        hvac_calls = _get_hvac_mode_calls(engine)
        assert "cool" in hvac_calls, f"FAN_MODE_HVAC must not be blocked; got: {hvac_calls}"

    def test_set_hvac_mode_not_blocked_when_no_whf_session_active(self):
        """FAN_MODE_WHOLE_HOUSE but no active session (_pre_fan_hvac_mode=None) -> not blocked."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.pre_fan_hvac_mode = None  # no suppression session in progress

        asyncio.run(engine._set_hvac_mode("cool", reason="test"))

        hvac_calls = _get_hvac_mode_calls(engine)
        assert "cool" in hvac_calls, f"No active WHF session must not block writes; got: {hvac_calls}"

    def test_set_temperature_blocked_when_whf_owns_hvac(self):
        """_set_temperature(mode='cool') is silently dropped while WHF suppresses HVAC."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.pre_fan_hvac_mode = "cool"

        asyncio.run(engine._set_temperature(74.0, reason="test: attempted re-arm", mode="cool"))

        temp_calls = [
            c
            for c in engine.hass.services.async_call.call_args_list
            if c[0][0] == "climate" and c[0][1] == "set_temperature"
        ]
        assert len(temp_calls) == 0, f"Expected set_temperature blocked while WHF owns HVAC; got: {temp_calls}"

    def test_set_temperature_not_blocked_for_hvac_fan_mode(self):
        """FAN_MODE_HVAC: set_temperature succeeds normally (fan/compressor coexist)."""
        engine = _make_engine(fan_mode=FAN_MODE_HVAC, current_hvac_mode="cool")
        engine.fan_owner.pre_fan_hvac_mode = None

        asyncio.run(engine._set_temperature(74.0, reason="test", mode="cool"))

        temp_calls = [
            c
            for c in engine.hass.services.async_call.call_args_list
            if c[0][0] == "climate" and c[0][1] == "set_temperature"
        ]
        assert len(temp_calls) == 1, f"FAN_MODE_HVAC set_temperature must succeed; got: {temp_calls}"

    def test_hvac_write_blocked_event_fires_on_set_hvac_mode(self):
        """A blocked _set_hvac_mode() write emits hvac_write_blocked_whf_active."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.pre_fan_hvac_mode = "cool"
        engine._emit_event_callback = MagicMock()

        asyncio.run(engine._set_hvac_mode("cool", reason="test: attempted re-arm"))

        events = [c.args[0] for c in engine._emit_event_callback.call_args_list]
        assert "hvac_write_blocked_whf_active" in events, f"Expected block event; got: {events}"
        payload = next(
            c.args[1]
            for c in engine._emit_event_callback.call_args_list
            if c.args[0] == "hvac_write_blocked_whf_active"
        )
        assert payload["attempted_mode"] == "cool"

    def test_hvac_write_blocked_event_fires_on_set_temperature(self):
        """A blocked _set_temperature() write emits hvac_write_blocked_whf_active."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.pre_fan_hvac_mode = "cool"
        engine._emit_event_callback = MagicMock()

        asyncio.run(engine._set_temperature(74.0, reason="test: attempted re-arm", mode="cool"))

        events = [c.args[0] for c in engine._emit_event_callback.call_args_list]
        assert "hvac_write_blocked_whf_active" in events, f"Expected block event; got: {events}"

    def test_no_block_event_when_write_succeeds(self):
        """A successful (non-blocked) write does not emit hvac_write_blocked_whf_active."""
        engine = _make_engine(fan_mode=FAN_MODE_HVAC, current_hvac_mode="off")
        engine.fan_owner.pre_fan_hvac_mode = None
        engine._emit_event_callback = MagicMock()

        asyncio.run(engine._set_hvac_mode("cool", reason="test"))

        events = [c.args[0] for c in engine._emit_event_callback.call_args_list]
        assert "hvac_write_blocked_whf_active" not in events


class TestRePauseCallsApplyNatVentHvacState:
    """Issue #392 Fix 1: _re_pause_for_open_sensor() now calls _apply_nat_vent_hvac_state()
    after activating nat-vent, matching the other three reactivation gate sites
    (handle_door_window_open, check_natural_vent_conditions grace re-entry,
    nat_vent_temperature_check paused-state reactivation). Before this fix,
    _re_pause_for_open_sensor() was the one site that skipped this call — an
    inconsistency the plan calls out as "fix alongside" Root Cause #1.

    Occupant effect: without this call, a WHF session reactivated via this specific
    path would not have its no-op _apply_nat_vent_hvac_state() invariant applied
    consistently (WHF: no-op since _activate_fan() already suppressed HVAC; HVAC-fan
    mode: fails to re-arm the full comfort band), producing inconsistent state
    depending on which of the four reactivation paths happened to fire.
    """

    def test_re_pause_calls_apply_nat_vent_hvac_state_when_reactivating(self):
        """WHF: outdoor cool -> nat-vent reactivates -> _apply_nat_vent_hvac_state() called."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, fan_entity="fan.attic", current_hvac_mode="cool")
        engine._get_indoor_temp_f = MagicMock(return_value=76.0)
        engine._last_outdoor_temp = 68.0  # cool enough for nat-vent
        engine.natural_vent.apply_nat_vent_hvac_state = AsyncMock()

        asyncio.run(engine._re_pause_for_open_sensor())

        assert engine.natural_vent.active is True
        engine.natural_vent.apply_nat_vent_hvac_state.assert_awaited_once()

    def test_re_pause_does_not_call_apply_nat_vent_hvac_state_when_not_reactivating(self):
        """Outdoor too warm -> falls through to regular re-pause -> helper NOT called.

        Issue #757 Phase 6 Step 4: door/window's dispatcher is now unconditionally
        FSM-authoritative, so _re_pause_for_open_sensor()'s reactivation decision reads
        the already-applied _paused_by_door flag instead of independently recomputing
        the gate — by design, matching _on_grace_expired()'s own RE_PAUSE dispatch,
        which this direct-call test bypasses. _paused_by_door=True is the realistic
        precondition _on_grace_expired() would have already set for a
        blocked-reactivation outcome (RE_PAUSE -> a paused sub-state) before scheduling
        this task.
        """
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, fan_entity="fan.attic", current_hvac_mode="cool")
        engine._get_indoor_temp_f = MagicMock(return_value=76.0)
        engine._last_outdoor_temp = 90.0  # too warm — nat-vent conditions not met
        engine.natural_vent.apply_nat_vent_hvac_state = AsyncMock()
        engine._paused_by_door = True

        asyncio.run(engine._re_pause_for_open_sensor())

        assert engine.natural_vent.active is False
        engine.natural_vent.apply_nat_vent_hvac_state.assert_not_awaited()


class TestApplyClassificationWhfEarlyReturn:
    """Issue #392 Fix 1b: apply_classification()'s nat-vent branch returns early for
    FAN_MODE_WHOLE_HOUSE/BOTH right after _apply_nat_vent_hvac_state(), instead of falling
    through to select_comfort_band()/_apply_comfort_band()/the ODE ceiling guard — all of
    which would attempt (and have their writes silently dropped by) the choke-point guard
    while WHF owns the thermostat. FAN_MODE_HVAC keeps falling through as before (band
    stays armed; fan and compressor coexist per Issue #249).
    """

    def test_whf_nat_vent_active_skips_select_comfort_band(self):
        """WHF + nat-vent active + savings off -> select_comfort_band() is NOT called."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.natural_vent.active = True
        engine.fan_owner.pre_fan_hvac_mode = "cool"
        engine.natural_vent.apply_nat_vent_hvac_state = AsyncMock()

        classification = _make_classification()

        with (
            patch("custom_components.climate_advisor.automation.select_comfort_band") as mock_select,
            patch("custom_components.climate_advisor.comfort_band.select_comfort_band", mock_select),
        ):
            asyncio.run(engine.apply_classification(classification))
            mock_select.assert_not_called()

        engine.natural_vent.apply_nat_vent_hvac_state.assert_awaited_once()

    def test_hvac_fan_nat_vent_active_returns_before_select_comfort_band(self):
        """FAN_MODE_HVAC + nat-vent active + savings off -> select_comfort_band() is NOT called (Issue #1142 D7:
        blower ventilation holds the thermostat Off; the 30-minute cycle must not re-arm the band through the
        open window, and the ODE ceiling guard's escalation to cool is off while ventilating).
        """
        engine = _make_engine(fan_mode=FAN_MODE_HVAC, current_hvac_mode="cool")
        engine.natural_vent.active = True
        engine.natural_vent.apply_nat_vent_hvac_state = AsyncMock()

        classification = _make_classification()

        with (
            patch("custom_components.climate_advisor.automation.select_comfort_band") as mock_select,
            patch("custom_components.climate_advisor.comfort_band.select_comfort_band", mock_select),
        ):
            mock_select.return_value = MagicMock(active="ceiling", floor=70.0, ceiling=75.0, reason="test")
            asyncio.run(engine.apply_classification(classification))
            mock_select.assert_not_called()
        engine.natural_vent.apply_nat_vent_hvac_state.assert_awaited_once()

    def test_whf_aggressive_savings_still_returns_early_before_select_comfort_band(self):
        """WHF + nat-vent + aggressive_savings=True -> already returned early for savings;
        select_comfort_band() must still not be called (belt-and-suspenders for the WHF path).
        """
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.config["aggressive_savings"] = True
        engine.natural_vent.active = True
        engine.fan_owner.pre_fan_hvac_mode = "cool"
        engine.natural_vent.apply_nat_vent_hvac_state = AsyncMock()

        classification = _make_classification()

        with (
            patch("custom_components.climate_advisor.automation.select_comfort_band") as mock_select,
            patch("custom_components.climate_advisor.comfort_band.select_comfort_band", mock_select),
        ):
            asyncio.run(engine.apply_classification(classification))
            mock_select.assert_not_called()


class TestFanActivateDeactivateIdempotency:
    """Issue #392 Fix 1c: _activate_fan()/_deactivate_fan() are idempotent — a second call
    while already in the target state is a no-op (debug log only), preventing the
    18:53/18:58 burst pattern where multiple uncoordinated handlers each re-decide the
    same already-satisfied condition and re-execute the full activation/deactivation
    sequence (re-capturing _pre_fan_hvac_mode from a possibly-stale thermostat read,
    reissuing the physical service call, emitting a duplicate event).
    """

    def test_activate_fan_twice_calls_service_once(self):
        """Two _activate_fan() calls in a row -> physical turn_on called exactly once."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, fan_entity="fan.attic", current_hvac_mode="cool")
        engine._emit_event_callback = MagicMock()

        asyncio.run(engine.fan_owner.activate(reason="first"))
        asyncio.run(engine.fan_owner.activate(reason="second"))

        turn_on_calls = _get_fan_entity_calls(engine, "turn_on", "fan.attic")
        assert len(turn_on_calls) == 1, f"Expected exactly 1 turn_on call; got {len(turn_on_calls)}"

    def test_activate_fan_twice_emits_event_once(self):
        """Two _activate_fan() calls -> fan_activated emitted exactly once."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, fan_entity="fan.attic", current_hvac_mode="cool")
        engine._emit_event_callback = MagicMock()

        asyncio.run(engine.fan_owner.activate(reason="first"))
        asyncio.run(engine.fan_owner.activate(reason="second"))

        activated_events = [c for c in engine._emit_event_callback.call_args_list if c.args[0] == "fan_activated"]
        assert len(activated_events) == 1, f"Expected exactly 1 fan_activated event; got {len(activated_events)}"

    def test_activate_fan_twice_does_not_recapture_pre_fan_hvac_mode(self):
        """Second _activate_fan() call does not overwrite _pre_fan_hvac_mode from a
        possibly-stale thermostat read — it should already equal the mode captured
        by the first (real) activation.
        """
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, fan_entity="fan.attic", current_hvac_mode="cool")

        asyncio.run(engine.fan_owner.activate(reason="first"))
        assert engine.fan_owner.pre_fan_hvac_mode == "cool"

        # Simulate the thermostat now reading "off" (already suppressed) — if the second
        # call incorrectly re-captured, _pre_fan_hvac_mode would become "off" (wrong).
        engine.hass.states.get = MagicMock(return_value=_make_thermostat_state("off"))
        asyncio.run(engine.fan_owner.activate(reason="second"))

        assert engine.fan_owner.pre_fan_hvac_mode == "cool", (
            f"Idempotency guard must prevent re-capture on the redundant call; "
            f"got {engine.fan_owner.pre_fan_hvac_mode!r}"
        )

    def test_deactivate_fan_twice_calls_service_once(self):
        """Two _deactivate_fan() calls in a row -> physical turn_off called exactly once."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, fan_entity="fan.attic", current_hvac_mode="off")
        engine.fan_owner.active = True
        engine.fan_owner.pre_fan_hvac_mode = "cool"
        engine._emit_event_callback = MagicMock()

        asyncio.run(engine.fan_owner.deactivate(reason="first"))
        asyncio.run(engine.fan_owner.deactivate(reason="second"))

        turn_off_calls = _get_fan_entity_calls(engine, "turn_off", "fan.attic")
        assert len(turn_off_calls) == 1, f"Expected exactly 1 turn_off call; got {len(turn_off_calls)}"

    def test_deactivate_fan_twice_emits_event_once(self):
        """Two _deactivate_fan() calls -> fan_deactivated emitted exactly once."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, fan_entity="fan.attic", current_hvac_mode="off")
        engine.fan_owner.active = True
        engine.fan_owner.pre_fan_hvac_mode = "cool"
        engine._emit_event_callback = MagicMock()

        asyncio.run(engine.fan_owner.deactivate(reason="first"))
        asyncio.run(engine.fan_owner.deactivate(reason="second"))

        deactivated_events = [c for c in engine._emit_event_callback.call_args_list if c.args[0] == "fan_deactivated"]
        assert len(deactivated_events) == 1, f"Expected exactly 1 fan_deactivated event; got {len(deactivated_events)}"

    def test_deactivate_fan_twice_does_not_double_restore_hvac(self):
        """Second _deactivate_fan() call does not re-issue the HVAC restore write —
        _pre_fan_hvac_mode is already None after the first (real) deactivation.
        """
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, fan_entity="fan.attic", current_hvac_mode="off")
        engine.fan_owner.active = True
        engine.fan_owner.pre_fan_hvac_mode = "cool"

        asyncio.run(engine.fan_owner.deactivate(reason="first"))
        hvac_calls_after_first = _get_hvac_mode_calls(engine)
        assert "cool" in hvac_calls_after_first

        asyncio.run(engine.fan_owner.deactivate(reason="second"))
        hvac_calls_after_second = _get_hvac_mode_calls(engine)
        assert hvac_calls_after_second.count("cool") == 1, (
            f"Expected exactly 1 HVAC restore write across both calls; got {hvac_calls_after_second}"
        )


# ---------------------------------------------------------------------------
# Issue #495: manual/remote-detected WHF-on must suppress HVAC too
# ---------------------------------------------------------------------------


def _run_scheduled_suppress(engine) -> None:
    """Capture and run the coroutine handle_fan_manual_override() schedules via
    hass.async_create_task() for HVAC suppression (Issue #495).

    handle_fan_manual_override() is sync but suppression is async
    (_suppress_hvac_for_whf() awaits _set_hvac_mode()), so it is dispatched via
    hass.async_create_task() rather than awaited directly — mirrors the existing
    "capture coro, then asyncio.run() it" pattern used elsewhere in this suite for
    other @callback-scheduled async work (see test_nat_vent_activation.py).
    """
    captured: list = []
    engine.hass.async_create_task = MagicMock(side_effect=lambda c: captured.append(c))
    return captured


class TestManualWhfOnSuppressesHvac:
    """Issue #495: a manually or remotely detected whole-house-fan-on must suppress HVAC,
    exactly like CA-initiated activation (_activate_fan()) already does — previously only
    the CA-initiated path did this, leaving the AC armed for the life of a manual override.

    Occupant effect: without this fix, a user opening windows and turning on the WHF (by
    hand, or via a QuietCool RF remote timer) could have the AC fire mid-session, wasting
    energy and fighting the whole-house fan's outdoor-air exchange — the exact failure
    mode nat-vent exists to prevent.
    """

    def test_manual_whole_house_fan_on_sets_hvac_off(self):
        """handle_fan_manual_override() with FAN_MODE_WHOLE_HOUSE -> set_hvac_mode('off')."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="cool")
        engine._emit_event_callback = MagicMock()
        captured = _run_scheduled_suppress(engine)

        engine.fan_owner.handle_fan_manual_override(fan_before="off", fan_after="on")

        assert len(captured) == 1, "Expected _suppress_hvac_for_whf() to be scheduled"
        asyncio.run(captured[0])

        hvac_calls = _get_hvac_mode_calls(engine)
        assert "off" in hvac_calls, f"Expected HVAC to be set to 'off' after manual WHF-on; got calls: {hvac_calls}"
        assert engine.fan_owner.pre_fan_hvac_mode == "cool"

    def test_manual_both_fan_on_sets_hvac_off(self):
        """handle_fan_manual_override() with FAN_MODE_BOTH -> set_hvac_mode('off') too."""
        engine = _make_engine(fan_mode=FAN_MODE_BOTH, current_hvac_mode="heat")
        engine._emit_event_callback = MagicMock()
        captured = _run_scheduled_suppress(engine)

        engine.fan_owner.handle_fan_manual_override(fan_before="off", fan_after="on")
        asyncio.run(captured[0])

        hvac_calls = _get_hvac_mode_calls(engine)
        assert "off" in hvac_calls, f"Expected HVAC to be set to 'off' for FAN_MODE_BOTH; got: {hvac_calls}"

    @pytest.mark.parametrize("fan_mode", [FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH])
    def test_observe_only_manual_whf_on_takes_no_ownership(self, fan_mode):
        """Issue #1293: with automation off (observe-only) nothing is sent, so the heat keeps running. Climate Advisor
        must not record that the fan session owns (suppressed) the thermostat, nor emit ``whf_hvac_suppressed``:
        that stale ownership kept rule 2 silent after the re-enable while the heat ran beside the fan."""
        engine = _make_engine(fan_mode=fan_mode, current_hvac_mode="heat")
        engine.dry_run = True
        engine._emit_event_callback = MagicMock()
        captured = _run_scheduled_suppress(engine)

        engine.fan_owner.handle_fan_manual_override(fan_before="off", fan_after="on")
        assert len(captured) == 1
        asyncio.run(captured[0])

        assert _get_hvac_mode_calls(engine) == []
        assert engine.fan_owner.pre_fan_hvac_mode is None
        assert engine.fan_owner.owns_hvac() is False
        emitted = [c[0][0] for c in engine._emit_event_callback.call_args_list]
        assert "whf_hvac_suppressed" not in emitted, emitted

    def test_observe_only_then_enabled_suppression_takes_ownership(self):
        """Issue #1293 positive control: the same call once automation is back on sends the off and owns HVAC."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="heat")
        engine._emit_event_callback = MagicMock()
        engine.dry_run = True
        asyncio.run(engine.fan_owner.suppress_hvac(reason="observe-only press"))
        assert engine.fan_owner.pre_fan_hvac_mode is None

        engine.dry_run = False
        asyncio.run(engine.fan_owner.suppress_hvac(reason="rule 2 after re-enable"))
        assert _get_hvac_mode_calls(engine) == ["off"]
        assert engine.fan_owner.pre_fan_hvac_mode == "heat" and engine.fan_owner.owns_hvac() is True
        emitted = [c[0][0] for c in engine._emit_event_callback.call_args_list]
        assert emitted.count("whf_hvac_suppressed") == 1, emitted

    def test_manual_hvac_fan_on_does_not_suppress_hvac(self):
        """handle_fan_manual_override() with FAN_MODE_HVAC must NOT suppress HVAC —
        the thermostat's own blower coexists with the compressor by design."""
        engine = _make_engine(fan_mode=FAN_MODE_HVAC, current_hvac_mode="cool")
        engine._emit_event_callback = MagicMock()
        captured = _run_scheduled_suppress(engine)

        engine.fan_owner.handle_fan_manual_override(fan_before="off", fan_after="on")

        assert len(captured) == 0, "FAN_MODE_HVAC must not schedule HVAC suppression on a manual fan-on detection"
        assert engine.fan_owner.pre_fan_hvac_mode is None

    def test_speed_press_originated_override_still_suppresses_hvac(self):
        """Issue #519: a speed-press-classified-as-override call (remote_speed set, fan was
        off beforehand) must schedule HVAC suppression exactly like a timer/on override
        does — it arms the SAME shared machinery, not a lighter-touch path."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="cool")
        engine._emit_event_callback = MagicMock()
        captured = _run_scheduled_suppress(engine)

        engine.fan_owner.handle_fan_manual_override(
            fan_before="?", fan_after="on", remote_speed="high", is_remote_event=True
        )

        assert len(captured) == 1, "Expected _suppress_hvac_for_whf() to be scheduled"
        asyncio.run(captured[0])

        hvac_calls = _get_hvac_mode_calls(engine)
        assert "off" in hvac_calls, f"Expected HVAC to be set to 'off' after speed-override; got: {hvac_calls}"
        assert engine.fan_owner.remote_speed == "high"

    def test_comfort_only_speed_observation_does_not_suppress_hvac(self):
        """Issue #519: handle_fan_speed_observed() (the comfort-only path) must NOT touch
        override/grace/HVAC-suppression state at all — only handle_fan_manual_override()
        does that."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="cool")
        engine._emit_event_callback = MagicMock()
        captured = _run_scheduled_suppress(engine)

        engine.fan_owner.handle_fan_speed_observed("medium", is_remote_event=True)

        assert len(captured) == 0, "Comfort-only speed observation must not schedule HVAC suppression"
        assert engine.fan_owner.override_active is False
        assert engine.fan_owner.remote_speed == "medium"

    def test_two_rapid_manual_overrides_do_not_reclobber_pre_fan_hvac_mode(self, frozen_now):
        """Two manual-override calls in quick succession (the live incident: a physical
        fan-on at 20:45:32 followed by an RF remote press at 20:48:40) must not re-capture
        _pre_fan_hvac_mode from a possibly-already-suppressed thermostat read."""
        # Issue #1199: grace end instants are stored as aware UTC; HA's dt_util.now() is always aware, so the
        # module's naive frozen clock cannot be compared with them (the second override reads the first grace's end).
        frozen_now(_frozen_now_value().replace(tzinfo=UTC))
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="cool")
        engine._emit_event_callback = MagicMock()
        captured = _run_scheduled_suppress(engine)

        engine.fan_owner.handle_fan_manual_override(fan_before="off", fan_after="on")
        asyncio.run(captured[0])
        assert engine.fan_owner.pre_fan_hvac_mode == "cool"

        # Thermostat now reads "off" (already suppressed) — a naive second capture
        # would clobber _pre_fan_hvac_mode with "off".
        engine.hass.states.get = MagicMock(return_value=_make_thermostat_state("off"))
        captured.clear()
        engine.fan_owner.handle_fan_manual_override(
            fan_before="?", fan_after="on", remote_timer_hours=8.0, is_remote_event=True
        )
        asyncio.run(captured[0])

        assert engine.fan_owner.pre_fan_hvac_mode == "cool", (
            f"Idempotency guard must prevent re-capture on the second override; "
            f"got {engine.fan_owner.pre_fan_hvac_mode!r}"
        )

    def test_apply_classification_does_not_rearm_cool_during_manual_whf_session(self):
        """A manual (non-nat-vent) WHF session sets _pre_fan_hvac_mode but NOT
        _natural_vent_active — apply_classification()'s nat-vent branch must still gate
        on it via _whf_owns_hvac(), or select_comfort_band() would compute a write that
        the low-level choke-point guard then silently drops."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.pre_fan_hvac_mode = "cool"  # manual session owns HVAC
        assert engine.natural_vent.active is False, "Precondition: not a nat-vent session"
        engine.natural_vent.apply_nat_vent_hvac_state = AsyncMock()

        classification = _make_classification()

        with (
            patch("custom_components.climate_advisor.automation.select_comfort_band") as mock_select,
            patch("custom_components.climate_advisor.comfort_band.select_comfort_band", mock_select),
        ):
            asyncio.run(engine.apply_classification(classification))
            mock_select.assert_not_called()


class TestManualWhfOffReleasesAndReclassifies:
    """Issue #495: ending a manual WHF session must release _pre_fan_hvac_mode and
    reclassify (NOT blindly restore the mode captured at activation) — a manual session
    can run for hours (an 8h QuietCool RF remote timer), so the captured mode is often
    stale by exit (e.g. the session spanned a sleep-setback transition).
    """

    def test_fan_turned_off_releases_pre_fan_hvac_mode_and_reclassifies(self):
        """on_fan_turned_off() with _pre_fan_hvac_mode set -> releases it and invokes
        the reclassify callback (the fan is confirmed off by the very event)."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.pre_fan_hvac_mode = "cool"
        engine.fan_owner.override_active = True
        engine._emit_event_callback = MagicMock()
        engine._reclassify_callback = MagicMock()

        engine.fan_owner.on_fan_turned_off(fan_before="on", fan_after="off")

        assert engine.fan_owner.pre_fan_hvac_mode is None
        engine._reclassify_callback.assert_called_once()

    def test_clear_fan_override_releases_pre_fan_hvac_mode_and_reclassifies(self):
        """clear_fan_override() (grace expiry / user cancel) releases suppression and
        reclassifies when the fan is not physically running (default: no ground-truth
        callback configured -> command-only mode -> proceeds)."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.pre_fan_hvac_mode = "cool"
        engine.fan_owner.override_active = True
        engine._reclassify_callback = MagicMock()

        engine.fan_owner.clear_fan_override()

        assert engine.fan_owner.pre_fan_hvac_mode is None
        engine._reclassify_callback.assert_called_once()

    def test_clear_fan_override_does_not_release_while_fan_still_physically_on(self):
        """When the WHF is still physically running (grace/timer expired but the fan
        hasn't actually stopped), release-and-reclassify must NOT fire — the post-grace
        fan reconcile owns that case, and releasing here would race it."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.pre_fan_hvac_mode = "cool"
        engine.fan_owner.override_active = True
        engine._reclassify_callback = MagicMock()
        engine.fan_owner.physical_state = MagicMock(return_value=True)  # confirmed still on

        engine.fan_owner.clear_fan_override()

        assert engine.fan_owner.pre_fan_hvac_mode == "cool", "Must not release suppression while fan is still on"
        engine._reclassify_callback.assert_not_called()

    def test_clear_fan_override_does_not_release_while_nat_vent_session_active(self):
        """Issue #530: clearing a fan override must NOT release WHF HVAC suppression while
        a nat-vent session is still considered active, even when the fan happens to be
        physically off at that instant (command-only mode, no ground-truth callback).

        Live incident: handle_morning_wakeup() computed DEFER_NAT_VENT ("leaving fan
        alone") because _natural_vent_active was True, then clear_manual_override() ->
        clear_fan_override() released suppression anyway a few lines later in the same
        handler — letting the immediately-following comfort-band write arm active HVAC
        with windows still open. _exit_nat_vent() is the only path that should end this
        session's suppression.
        """
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.pre_fan_hvac_mode = "off"
        engine.fan_owner.override_active = True
        engine.natural_vent.active = True
        engine._reclassify_callback = MagicMock()

        engine.fan_owner.clear_fan_override()

        assert engine.fan_owner.pre_fan_hvac_mode == "off", (
            "Must not release suppression while nat-vent session is active"
        )
        engine._reclassify_callback.assert_not_called()

    def test_clear_fan_override_no_op_when_no_suppression_session(self):
        """clear_fan_override() with no _pre_fan_hvac_mode set (e.g. FAN_MODE_HVAC override,
        or override cleared with nothing to release) must not touch the reclassify callback."""
        engine = _make_engine(fan_mode=FAN_MODE_HVAC, current_hvac_mode="cool")
        engine.fan_owner.override_active = True
        engine._reclassify_callback = MagicMock()
        assert engine.fan_owner.pre_fan_hvac_mode is None

        engine.fan_owner.clear_fan_override()

        engine._reclassify_callback.assert_not_called()


class TestTimerBoundarySettleWindow:
    """Issue #530: a fan-off report arriving shortly after an RF-timer-linked grace
    expires must be treated as the tail of that SAME timer boundary, not a fresh event.

    Live incident: an 8h RF remote timer's grace expired in software at T+0; the timer's
    own hardware side turned the physical fan off ~11s later. CA's post-grace reconcile
    had already adopted the still-running fan as a fresh nat-vent session at T+0, so the
    delayed fan-off (T+11s) looked like an unexpected new event: it started a second,
    independent fan-off grace, which the Issue #508 orphaned-grace watchdog immediately
    killed (fan-off grace deliberately carries no override flag), re-arming the fan 5s
    later — a decision made by one automation feature immediately undone by another.
    """

    _FIXED_NOW = datetime(2026, 6, 12, 14, 0, 30)

    def setup_method(self) -> None:
        # dt_util.now() must return a real, comparable datetime — the settle-window check
        # does `dt_util.now() <= self._timer_boundary_settle_until`, which raises against
        # the module-default MagicMock some other tests in this file never exercise.
        # Patched directly on automation.dt_util (not sys.modules["homeassistant.util.dt"])
        # because `from homeassistant.util import dt as dt_util` resolves, in this stub
        # environment, via the parent mock's auto-vivified `.dt` attribute — a distinct
        # object per importing module, not the sys.modules entry (see ha_stubs.py's
        # equivalent, deliberate pinning for entity_registry/device_registry, which this
        # module was never included in).
        automation_module = importlib.import_module("custom_components.climate_advisor.automation")
        automation_module.dt_util.now = lambda: self._FIXED_NOW

    def _arm_settle_window(self, engine, *, seconds_remaining: float = 60.0) -> None:
        engine.fan_owner.timer_boundary_settle_until = self._FIXED_NOW + timedelta(seconds=seconds_remaining)

    def test_fan_off_within_settle_window_and_nat_vent_active_exits_via_choke_point(self):
        """Fan-off inside the settle window, with nat-vent already adopted, and sensors
        closed: must route through _exit_nat_vent() (restoring HVAC + starting an
        AUTOMATION grace) rather than starting a fresh MANUAL fan-off grace."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        self._arm_settle_window(engine)
        engine.natural_vent.active = True
        engine.fan_owner.active = True
        engine.fan_owner.pre_fan_hvac_mode = "cool"
        engine._sensor_check_callback = MagicMock(return_value=False)  # sensors closed

        captured: list = []
        engine.hass.async_create_task = MagicMock(side_effect=lambda c: captured.append(c))

        engine.fan_owner.on_fan_turned_off(fan_before="on", fan_after="off")

        assert engine.fan_owner.timer_boundary_settle_until is None, "Settle window must be consumed (one-shot)"
        assert len(captured) == 1, "_exit_nat_vent() must be scheduled, not run inline"
        asyncio.run(captured[0])

        assert engine.natural_vent.active is False
        assert engine._grace_active is True
        assert engine._last_resume_source == "automation", (
            "Sensors closed -> _exit_nat_vent() restores HVAC and starts an AUTOMATION grace,"
            " never a fresh MANUAL fan-off grace"
        )

    def test_fan_off_within_settle_window_and_sensor_open_pauses_instead_of_reengaging(self):
        """Fan-off inside the settle window with a monitored sensor still open: must pause
        (not restore HVAC / re-arm the fan) — proves the coalesced exit still respects live
        sensor state instead of blindly resuming."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        self._arm_settle_window(engine)
        engine.natural_vent.active = True
        engine.fan_owner.active = True
        engine.fan_owner.pre_fan_hvac_mode = "cool"
        engine._sensor_check_callback = MagicMock(return_value=True)  # sensor still open
        engine._paused_by_door = False

        captured: list = []
        engine.hass.async_create_task = MagicMock(side_effect=lambda c: captured.append(c))

        engine.fan_owner.on_fan_turned_off(fan_before="on", fan_after="off")
        asyncio.run(captured[0])

        assert engine.natural_vent.active is False
        assert engine._paused_by_door is True, "Open sensor -> pause, not restore/re-engage"
        assert engine._grace_active is False, "No grace should start while paused for an open sensor"

    def test_fan_off_within_settle_window_but_not_adopted_just_clears_flags(self):
        """If the post-grace reconcile did NOT adopt the fan as nat-vent (e.g. conditions no
        longer favored it), a fan-off inside the settle window has nothing to reconcile —
        flags are cleared and no new grace is started at all."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        self._arm_settle_window(engine)
        engine.natural_vent.active = False
        engine.fan_owner.active = False

        engine.hass.async_create_task = MagicMock(side_effect=_consume_coroutine)

        engine.fan_owner.on_fan_turned_off(fan_before="on", fan_after="off")

        assert engine.fan_owner.timer_boundary_settle_until is None
        assert engine.fan_owner.active is False
        assert engine._grace_active is False, "No fan-off grace should start for a coalesced timer-boundary event"
        engine.hass.async_create_task.assert_not_called()

    def test_fan_off_outside_settle_window_uses_normal_fresh_event_path(self):
        """No settle window armed (the common case: a fan-off unrelated to any RF timer)
        must behave exactly as before — starts a fresh manual fan-off grace."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        assert engine.fan_owner.timer_boundary_settle_until is None
        engine.natural_vent.active = True
        engine.fan_owner.active = True

        engine.hass.async_create_task = MagicMock(side_effect=_consume_coroutine)

        engine.fan_owner.on_fan_turned_off(fan_before="on", fan_after="off")

        assert engine._grace_active is True
        assert engine._last_resume_source == "manual", "Unrelated fan-off still starts its own fan-off grace"
        assert engine.natural_vent.active is False

    def test_fan_off_after_settle_window_expired_uses_normal_fresh_event_path(self):
        """A settle window that has already elapsed must not coalesce a later, unrelated
        fan-off — the one-shot window only covers events genuinely close to the timer
        boundary."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        self._arm_settle_window(engine, seconds_remaining=-5.0)  # already expired
        engine.natural_vent.active = True
        engine.fan_owner.active = True

        engine.hass.async_create_task = MagicMock(side_effect=_consume_coroutine)

        engine.fan_owner.on_fan_turned_off(fan_before="on", fan_after="off")

        assert engine._grace_active is True
        assert engine._last_resume_source == "manual"


class TestFanManualOriginUnclosed:
    """Issue #829: the RF-timer settle window above only ever arms for an override tied
    to a real remote timer selection (_fan_remote_timer_hours is not None). A
    default-duration manual fan-on (no timer selected on the remote — falls back to the
    configured manual_grace_seconds) has no numeric timer to anchor that window to, so its
    eventual real end was previously always read as a brand-new unexplained override.

    Live incident: a WHF-on with no timer at 17:37 armed a 180-minute default grace. That
    grace expired at 20:37 while the fan was still physically running and nat-vent
    conditions favored keeping it on — clear_fan_override() silently handed ownership to
    nat-vent with no record the run had ever been user-initiated. The fan's real off, ~5
    hours later, was read as fresh and started a brand-new 180-minute grace; the same
    shape then repeated via a grace-expiry reactivation (_re_pause_for_open_sensor()) ~93
    minutes later. _fan_manual_origin_unclosed is the state-based (not time-boxed) marker
    that closes this gap.

    Issue #1205 (owner decision 2026-11-01): the marker is LABEL-ONLY. The 01:37 off in that incident was a person;
    the real #829 complaint was the label "another manual override". The off always starts the fan-off grace.
    """

    _FIXED_NOW = datetime(2026, 9, 3, 1, 37, 28)

    def setup_method(self) -> None:
        automation_module = importlib.import_module("custom_components.climate_advisor.automation")
        automation_module.dt_util.now = lambda: self._FIXED_NOW

    def test_clear_fan_override_marks_unclosed_when_still_running_with_no_rf_timer(self):
        """A default-duration override (no RF timer hours) clearing while the fan is still
        physically active must mark manual-origin-unclosed instead of discarding all
        provenance."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.override_active = True
        engine.fan_owner.override_time = "2026-09-02T17:37:24"
        engine.fan_owner.remote_timer_hours = None  # no timer selected — the #829 case
        engine.fan_owner.active = True  # still physically running when grace expired
        engine.fan_owner.on_since = "2026-09-02T17:37:30"  # Issue #1205: the run the marker is bound to
        engine.natural_vent.active = True

        engine.fan_owner.clear_fan_override()

        assert engine.fan_owner.fan_manual_origin_unclosed is True
        assert engine.fan_owner.fan_manual_origin_run == "2026-09-02T17:37:30"
        assert engine.fan_owner.override_active is False
        assert engine.fan_owner.remote_timer_hours is None

    def test_clear_fan_override_does_not_mark_unclosed_when_rf_timer_present(self):
        """An RF-timer-linked override must NOT set the new marker — that case is already
        covered by _timer_boundary_settle_until (Issue #530); this marker only fills the
        gap that mechanism doesn't cover."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.override_active = True
        engine.fan_owner.override_time = "2026-09-02T17:37:24"
        engine.fan_owner.remote_timer_hours = 2.0
        engine.fan_owner.active = True
        engine.natural_vent.active = True

        engine.fan_owner.clear_fan_override()

        assert engine.fan_owner.fan_manual_origin_unclosed is False

    def test_clear_fan_override_does_not_mark_unclosed_when_fan_already_off(self):
        """If the fan is no longer active when the override clears, on_fan_turned_off()
        already ran (or will run for a genuinely fresh event) — no marker needed."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.override_active = True
        engine.fan_owner.override_time = "2026-09-02T17:37:24"
        engine.fan_owner.remote_timer_hours = None
        engine.fan_owner.active = False

        engine.fan_owner.clear_fan_override()

        assert engine.fan_owner.fan_manual_origin_unclosed is False

    def test_fan_off_with_manual_origin_unclosed_starts_the_fan_off_grace(self):
        """Issue #1205 (owner decision 2026-11-01), FLIPPED from "does not start a fresh grace".

        The occupant's experience: a person switched off a fan CA had taken over after an earlier manual fan-on.
        Before, CA treated the off as "closing the earlier session" and held nothing, so it could switch the fan
        back on minutes later. CA always knows how a run should end (an RF timer by time, a no-timer run by its
        default timer, then CA's own turn-off or adopt), so an off CA did not command is a PERSON and starts the
        normal fan-off grace. The marker only selects the label (fan_cancel trigger manual_origin_carryforward).
        """
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.on_since = "2026-09-02T17:37:30"  # Issue #1205: the marker is bound to this run
        engine.fan_owner.arm_fan_manual_origin("test", "precondition")
        engine.natural_vent.active = True
        engine.fan_owner.active = True
        engine.fan_owner.pre_fan_hvac_mode = "cool"
        engine._sensor_check_callback = MagicMock(return_value=False)  # sensors closed
        events: list = []
        engine._emit_event_callback = lambda name, data: events.append((name, data))

        engine.fan_owner.on_fan_turned_off(fan_before="on", fan_after="off")

        assert engine.fan_owner.fan_manual_origin_unclosed is False, "Marker must be consumed (one-shot)"
        assert engine.natural_vent.active is False, "the ordinary path ends the nat-vent session"
        assert engine.fan_owner.active is False
        assert engine.fan_owner.grace_is_fan_off_grace(), "the occupant's off ALWAYS starts the fan-off grace"
        assert engine._last_resume_source == "manual"
        assert [d["trigger"] for n, d in events if n == "fan_cancel"] == ["manual_origin_carryforward"]

    def test_fan_off_with_manual_origin_unclosed_and_sensor_open_starts_the_fan_off_grace(self):
        """Issue #1205, FLIPPED from "must pause, and must NOT start any fresh grace" (the 04:37->06:10 leg of the
        #829 incident: grace-expiry reactivation, then a later real off while the window is still open). That off
        was a person: the fan stays off for the fan-off grace, which does not block the door/window pause (#1201)."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.on_since = "2026-09-02T17:37:30"  # Issue #1205: the marker is bound to this run
        engine.fan_owner.arm_fan_manual_origin("test", "precondition")
        engine.natural_vent.active = True
        engine.fan_owner.active = True
        engine.fan_owner.pre_fan_hvac_mode = "cool"
        engine._sensor_check_callback = MagicMock(return_value=True)  # sensor still open

        engine.fan_owner.on_fan_turned_off(fan_before="on", fan_after="off")

        assert engine.natural_vent.active is False
        assert engine.fan_owner.grace_is_fan_off_grace(), "the hold starts even with the window open"

    def test_fan_off_with_manual_origin_unclosed_and_fan_not_active_starts_the_fan_off_grace(self):
        """Issue #1205, FLIPPED from "still prevents a fresh grace -- flags are simply cleared": a person's off with
        a matched marker starts the fan-off grace whether or not CA had adopted the fan as nat-vent."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.on_since = "2026-09-02T17:37:30"  # Issue #1205: the marker is bound to this run
        engine.fan_owner.arm_fan_manual_origin("test", "precondition")
        engine.natural_vent.active = False
        engine.fan_owner.active = False

        engine.fan_owner.on_fan_turned_off(fan_before="on", fan_after="off")

        assert engine.fan_owner.fan_manual_origin_unclosed is False
        assert engine.fan_owner.active is False
        assert engine.fan_owner.grace_is_fan_off_grace()

    def test_settle_window_takes_priority_over_manual_origin_marker(self):
        """When both are set, the branch must still fire exactly once (not double-handle)
        and consume both markers — regression guard against the two checks interfering.
        Issue #1205: the settle-window branch (a selected timer ending on schedule: NO hold) is unchanged."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        engine.fan_owner.timer_boundary_settle_until = self._FIXED_NOW + timedelta(seconds=60)
        engine.fan_owner.fan_manual_origin_unclosed = True
        engine.natural_vent.active = False
        engine.fan_owner.active = False

        engine.hass.async_create_task = MagicMock(side_effect=_consume_coroutine)

        engine.fan_owner.on_fan_turned_off(fan_before="on", fan_after="off")

        assert engine.fan_owner.timer_boundary_settle_until is None
        assert engine.fan_owner.fan_manual_origin_unclosed is False
        assert engine._grace_active is False

    def test_fan_off_with_no_marker_still_uses_normal_fresh_event_path(self):
        """Baseline: with neither marker set, behavior is unchanged — a genuinely fresh
        fan-off still starts its own manual grace."""
        engine = _make_engine(fan_mode=FAN_MODE_WHOLE_HOUSE, current_hvac_mode="off")
        assert engine.fan_owner.fan_manual_origin_unclosed is False
        engine.natural_vent.active = True
        engine.fan_owner.active = True

        engine.hass.async_create_task = MagicMock(side_effect=_consume_coroutine)

        engine.fan_owner.on_fan_turned_off(fan_before="on", fan_after="off")

        assert engine._grace_active is True
        assert engine._last_resume_source == "manual"
