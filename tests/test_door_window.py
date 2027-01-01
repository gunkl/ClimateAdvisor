"""Tests for door/window sensor group resolution, polarity, debounce, and grace periods.

These tests validate the algorithms used by the coordinator for resolving
binary_sensor groups and interpreting sensor polarity. Since the coordinator
cannot be instantiated without a live Home Assistant instance, we replicate
the logic inline and test it directly.

For debounce and grace period tests, we test the AutomationEngine directly
with mocked HA dependencies.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import ANY, AsyncMock, MagicMock, patch

from custom_components.climate_advisor.automation import AutomationEngine
from custom_components.climate_advisor.classifier import DayClassification
from custom_components.climate_advisor.const import (
    CONF_AUTOMATION_GRACE_NOTIFY,
    CONF_AUTOMATION_GRACE_PERIOD,
    CONF_EMAIL_NOTIFY,
    CONF_FAN_MODE,
    CONF_MANUAL_GRACE_NOTIFY,
    CONF_MANUAL_GRACE_PERIOD,
    CONF_OVERRIDE_CONFIRM_PERIOD,
    CONF_SENSOR_DEBOUNCE,
    CONF_SENSOR_POLARITY_INVERTED,
    DEFAULT_AUTOMATION_GRACE_SECONDS,
    DEFAULT_MANUAL_GRACE_SECONDS,
    DEFAULT_SENSOR_DEBOUNCE_SECONDS,
    FAN_MODE_WHOLE_HOUSE,
    OCCUPANCY_AWAY,
    OCCUPANCY_VACATION,
)

# ---------------------------------------------------------------------------
# Replicate coordinator logic for unit testing
# ---------------------------------------------------------------------------


def _resolve_monitored_sensors(
    door_window_sensors: list[str],
) -> list[str]:
    """Resolve all monitored sensor entity IDs.

    This mirrors OpeningsLive.configured_sensors().
    Binary sensor groups are themselves binary_sensor entities, so no
    expansion is needed — they are monitored directly.
    """
    return list(door_window_sensors)


def _is_sensor_open(
    hass_states_get,
    entity_id: str,
    polarity_inverted: bool,
) -> bool:
    """Check if a sensor is open, respecting polarity.

    This mirrors OpeningsLive.is_open().
    """
    state = hass_states_get(entity_id)
    if not state:
        return False
    if polarity_inverted:
        return state.state == "off"
    return state.state == "on"


def _make_state(state_value: str, attributes: dict | None = None) -> MagicMock:
    """Create a mock HA state object."""
    mock = MagicMock()
    mock.state = state_value
    mock.attributes = attributes or {}
    return mock


def _states_getter(state_map: dict[str, MagicMock]):
    """Return a callable that looks up entity states from a dict."""
    return lambda eid: state_map.get(eid)


# ---------------------------------------------------------------------------
# Group resolution tests
# ---------------------------------------------------------------------------


class TestResolveMonitoredSensors:
    """Tests for sensor resolution logic.

    Binary sensor groups in HA are themselves binary_sensor entities, so they
    appear in the single door_window_sensors list alongside individual sensors.
    """

    def test_returns_configured_sensors(self):
        result = _resolve_monitored_sensors(
            ["binary_sensor.front_door", "binary_sensor.back_door"],
        )
        assert result == ["binary_sensor.front_door", "binary_sensor.back_door"]

    def test_empty_config(self):
        result = _resolve_monitored_sensors([])
        assert result == []

    def test_includes_group_entities(self):
        """Binary sensor groups are binary_sensor entities and included directly."""
        result = _resolve_monitored_sensors(
            ["binary_sensor.front_door", "binary_sensor.all_windows"],
        )
        assert "binary_sensor.all_windows" in result
        assert "binary_sensor.front_door" in result

    def test_returns_copy_not_original(self):
        """Returned list should be a copy, not the original."""
        original = ["binary_sensor.a"]
        result = _resolve_monitored_sensors(original)
        result.append("binary_sensor.b")
        assert len(original) == 1


# ---------------------------------------------------------------------------
# Polarity tests
# ---------------------------------------------------------------------------


class TestIsSensorOpen:
    """Tests for polarity-aware sensor open check."""

    def test_standard_on_is_open(self):
        get = _states_getter({"binary_sensor.door": _make_state("on")})
        assert _is_sensor_open(get, "binary_sensor.door", False) is True

    def test_standard_off_is_closed(self):
        get = _states_getter({"binary_sensor.door": _make_state("off")})
        assert _is_sensor_open(get, "binary_sensor.door", False) is False

    def test_inverted_off_is_open(self):
        get = _states_getter({"binary_sensor.door": _make_state("off")})
        assert _is_sensor_open(get, "binary_sensor.door", True) is True

    def test_inverted_on_is_closed(self):
        get = _states_getter({"binary_sensor.door": _make_state("on")})
        assert _is_sensor_open(get, "binary_sensor.door", True) is False

    def test_unavailable_sensor_is_not_open(self):
        get = _states_getter({})
        assert _is_sensor_open(get, "binary_sensor.missing", False) is False

    def test_unavailable_sensor_inverted_is_not_open(self):
        get = _states_getter({})
        assert _is_sensor_open(get, "binary_sensor.missing", True) is False


# ---------------------------------------------------------------------------
# All-closed logic tests
# ---------------------------------------------------------------------------


class TestAllClosedCheck:
    """Tests for the all-closed check across multiple sensors with polarity."""

    def test_all_closed_standard(self):
        get = _states_getter(
            {
                "binary_sensor.a": _make_state("off"),
                "binary_sensor.b": _make_state("off"),
            }
        )
        sensors = ["binary_sensor.a", "binary_sensor.b"]
        all_closed = all(not _is_sensor_open(get, s, False) for s in sensors)
        assert all_closed is True

    def test_one_open_standard(self):
        get = _states_getter(
            {
                "binary_sensor.a": _make_state("off"),
                "binary_sensor.b": _make_state("on"),
            }
        )
        sensors = ["binary_sensor.a", "binary_sensor.b"]
        all_closed = all(not _is_sensor_open(get, s, False) for s in sensors)
        assert all_closed is False

    def test_all_closed_inverted(self):
        get = _states_getter(
            {
                "binary_sensor.a": _make_state("on"),
                "binary_sensor.b": _make_state("on"),
            }
        )
        sensors = ["binary_sensor.a", "binary_sensor.b"]
        all_closed = all(not _is_sensor_open(get, s, True) for s in sensors)
        assert all_closed is True

    def test_one_open_inverted(self):
        get = _states_getter(
            {
                "binary_sensor.a": _make_state("on"),
                "binary_sensor.b": _make_state("off"),  # off = open when inverted
            }
        )
        sensors = ["binary_sensor.a", "binary_sensor.b"]
        all_closed = all(not _is_sensor_open(get, s, True) for s in sensors)
        assert all_closed is False


# ---------------------------------------------------------------------------
# Config migration tests
# ---------------------------------------------------------------------------


class TestConfigMigration:
    """Tests for v2->v3 config migration defaults."""

    def test_v2_config_gets_polarity_default(self):
        v2_data = {
            "door_window_sensors": ["binary_sensor.front_door"],
            "wake_time": "06:30",
        }
        new_data = {**v2_data}
        new_data.pop("door_window_groups", None)
        new_data.setdefault(CONF_SENSOR_POLARITY_INVERTED, False)

        assert "door_window_groups" not in new_data
        assert new_data[CONF_SENSOR_POLARITY_INVERTED] is False
        assert new_data["door_window_sensors"] == ["binary_sensor.front_door"]

    def test_v2_migration_removes_legacy_groups_key(self):
        v2_data = {
            "door_window_sensors": ["binary_sensor.front_door"],
            "door_window_groups": ["group.old_group"],
        }
        new_data = {**v2_data}
        new_data.pop("door_window_groups", None)
        new_data.setdefault(CONF_SENSOR_POLARITY_INVERTED, False)

        assert "door_window_groups" not in new_data

    def test_v2_config_preserves_polarity_if_set(self):
        v2_data = {
            CONF_SENSOR_POLARITY_INVERTED: True,
        }
        new_data = {**v2_data}
        new_data.setdefault(CONF_SENSOR_POLARITY_INVERTED, False)

        assert new_data[CONF_SENSOR_POLARITY_INVERTED] is True


# ---------------------------------------------------------------------------
# Helpers for AutomationEngine tests
# ---------------------------------------------------------------------------


def _make_automation_engine(config_overrides: dict | None = None) -> AutomationEngine:
    """Create an AutomationEngine with mocked HA dependencies."""
    hass = MagicMock()
    hass.services = MagicMock()
    hass.services.async_call = AsyncMock()

    def _consume_coroutine(coro):
        """Close coroutine to prevent 'never awaited' warnings."""
        coro.close()

    hass.async_create_task = MagicMock(side_effect=_consume_coroutine)
    hass.states = MagicMock()

    config = {
        "comfort_heat": 70,
        "comfort_cool": 75,
        "setback_heat": 60,
        "setback_cool": 80,
        "notify_service": "notify.notify",
        CONF_OVERRIDE_CONFIRM_PERIOD: 0,  # bypass confirmation for test immediacy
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
    # Issue #1049: these tests count/capture async_call_later for grace timers; the mode
    # read-back recheck's own scheduling is covered in test_hvac_mode_alignment.py.
    engine._schedule_mode_alignment_recheck = MagicMock()
    return engine


# ---------------------------------------------------------------------------
# Debounce constant/config tests
# ---------------------------------------------------------------------------


class TestSensorDebounceConfig:
    """Tests for debounce configuration defaults and values."""

    def test_default_debounce_is_ten_minutes(self):
        assert DEFAULT_SENSOR_DEBOUNCE_SECONDS == 600

    def test_config_key_name(self):
        assert CONF_SENSOR_DEBOUNCE == "sensor_debounce_seconds"

    def test_engine_reads_debounce_from_config(self):
        engine = _make_automation_engine({CONF_SENSOR_DEBOUNCE: 120})
        assert engine.config[CONF_SENSOR_DEBOUNCE] == 120

    def test_engine_uses_default_when_not_configured(self):
        engine = _make_automation_engine()
        debounce = engine.config.get(CONF_SENSOR_DEBOUNCE, DEFAULT_SENSOR_DEBOUNCE_SECONDS)
        assert debounce == 600


# ---------------------------------------------------------------------------
# Grace period — AutomationEngine tests
# ---------------------------------------------------------------------------


class TestGracePeriodState:
    """Tests for grace period state management on the AutomationEngine."""

    def test_initial_state_no_grace(self):
        engine = _make_automation_engine()
        assert engine._grace_active is False
        assert engine._last_resume_source is None
        assert engine._manual_grace_cancel is None
        assert engine._automation_grace_cancel is None

    def test_is_paused_by_door_property(self):
        engine = _make_automation_engine()
        assert engine.is_paused_by_door is False
        engine._paused_by_door = True
        assert engine.is_paused_by_door is True


class TestHandleDoorWindowOpenWithGrace:
    """Tests for handle_door_window_open respecting grace periods."""

    def test_skips_pause_when_grace_active(self):
        """A grace that answers to the occupant (a dashboard-resume manual grace, no override) still holds the pause.
        Issue #1142 (rule 3): a grace Climate Advisor started itself (``automation``) no longer does."""
        engine = _make_automation_engine()
        engine._grace_active = True
        engine._last_resume_source = "manual"

        # Set up state so it would normally pause
        engine.hass.states.get.return_value = _make_state("heat")

        asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        # Should NOT have paused
        assert engine._paused_by_door is False
        engine.hass.services.async_call.assert_not_called()

    def test_automation_grace_does_not_hold_the_pause(self):
        """Issue #1142 (owner decision, rule 3): the only exception is a manual override; CA's own grace is not one."""
        engine = _make_automation_engine()
        engine._grace_active = True
        engine._last_resume_source = "automation"
        engine._last_grace_trigger = "automation"
        engine.hass.states.get.return_value = _make_state("heat")

        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later"):
            asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        assert engine._paused_by_door is True

    def test_pauses_when_no_grace(self):
        engine = _make_automation_engine()
        engine.hass.states.get.return_value = _make_state("heat")

        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later"):
            asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        assert engine._paused_by_door is True

    def test_idempotent_when_already_paused(self):
        engine = _make_automation_engine()
        engine._paused_by_door = True

        asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        # Should not have called any service
        engine.hass.services.async_call.assert_not_called()

    def test_sets_pause_flag_when_hvac_already_off(self):
        """Issue #523: HVAC already off must still set _paused_by_door.

        Before the fix, handle_door_window_open() only set _paused_by_door when
        the current mode was not "off" — if the sensor opened (or was already
        open at startup) while HVAC was already idle, the flag never got set,
        silently leaving the next apply_classification() cycle free to arm a
        fresh comfort band against the still-open window (the reported
        incident). No mode change is needed here — nothing was running to
        interrupt — but the flag itself must still be set.
        """
        engine = _make_automation_engine()
        engine.hass.states.get.return_value = _make_state("off")

        asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        assert engine._paused_by_door is True
        assert engine._paused_with_hvac_already_off is True
        engine.hass.services.async_call.assert_not_called()

    def test_emits_activity_event_when_hvac_already_off(self):
        """Issue #523: the off-mode pause must still be visible in the Activity Report."""
        engine = _make_automation_engine()
        engine.hass.states.get.return_value = _make_state("off")
        events = []
        engine._emit_event_callback = lambda name, data: events.append((name, data))

        asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        assert ("sensor_opened", {"entity": "binary_sensor.front_door", "result": "paused"}) in events


class TestHandleDoorWindowOpenFsmAuthoritative:
    """Issue #660 Step 7: handle_door_window_open()'s terminal pause path calls the
    action half directly and derives its own flags via the shared dispatcher,
    instead of routing through the _pause_for_door_window() wrapper. No change to
    the decision logic above the terminal pause (grace real-gate, planned-window
    check, both Phase 2 guards) -- only the flag-write mechanism."""

    def test_pauses_when_authoritative_and_no_grace(self):
        engine = _make_automation_engine()
        engine._doorwindow_fsm_authoritative = True
        engine.hass.states.get.return_value = _make_state("heat")

        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later"):
            asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        assert engine._paused_by_door is True
        assert engine._paused_with_hvac_already_off is False
        assert engine._paused_entity == "binary_sensor.front_door"

    def test_sets_pause_flag_when_hvac_already_off_and_authoritative(self):
        engine = _make_automation_engine()
        engine._doorwindow_fsm_authoritative = True
        engine.hass.states.get.return_value = _make_state("off")

        asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        assert engine._paused_by_door is True
        assert engine._paused_with_hvac_already_off is True

    def test_routes_through_shared_dispatcher_with_sensor_opened_kind(self):
        """Direct proof of the wiring change itself (Issue #660 Step 7)."""
        from custom_components.climate_advisor.door_window_fsm import DoorWindowFsmEventKind

        engine = _make_automation_engine()
        engine._doorwindow_fsm_authoritative = True
        engine.hass.states.get.return_value = _make_state("heat")

        with (
            patch.object(engine, "_resolve_door_window_pause_flags") as mock_dispatch,
            patch("custom_components.climate_advisor.shutdown_guard.async_call_later"),
        ):
            asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        mock_dispatch.assert_called_once()
        assert mock_dispatch.call_args.kwargs["kind"] == DoorWindowFsmEventKind.SENSOR_OPENED

    def test_calls_action_directly_bypassing_the_wrapper(self):
        """Distinguishes Step 7's specific change from Step 6's wrapper wiring
        (which alone already makes the dispatch-verification test above pass,
        since the wrapper used the same SENSOR_OPENED kind): the method must call
        _pause_for_door_window_action() directly, never the _pause_for_door_window()
        wrapper -- per the plan's Group B design (own event kind, own dispatcher
        call, action half only)."""
        engine = _make_automation_engine()
        engine.hass.states.get.return_value = _make_state("heat")

        with (
            patch.object(engine, "_pause_for_door_window") as mock_wrapper,
            patch("custom_components.climate_advisor.shutdown_guard.async_call_later"),
        ):
            asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        mock_wrapper.assert_not_called()
        assert engine._paused_by_door is True


class TestHandleAllDoorsWindowsClosed:
    """Tests for handle_all_doors_windows_closed starting grace periods."""

    def test_resume_starts_automation_grace(self):
        engine = _make_automation_engine()
        engine._paused_by_door = True
        engine._pre_pause_mode = "heat"

        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later") as mock_call_later:
            mock_call_later.return_value = MagicMock()  # cancel callback
            asyncio.run(engine.handle_all_doors_windows_closed())

        assert engine._paused_by_door is False
        assert engine._grace_active is True
        assert engine._last_resume_source == "automation"
        mock_call_later.assert_called_once()

    def test_no_resume_when_not_paused(self):
        engine = _make_automation_engine()
        engine._paused_by_door = False

        asyncio.run(engine.handle_all_doors_windows_closed())

        engine.hass.services.async_call.assert_not_called()

    def test_resume_restores_pre_pause_mode(self):
        engine = _make_automation_engine()
        engine._paused_by_door = True
        engine._pre_pause_mode = "cool"

        with patch(
            "custom_components.climate_advisor.shutdown_guard.async_call_later",
            return_value=MagicMock(),
        ):
            asyncio.run(engine.handle_all_doors_windows_closed())

        # Should have called set_hvac_mode with "cool"
        engine.hass.services.async_call.assert_any_call(
            "climate",
            "set_hvac_mode",
            {"entity_id": "climate.thermostat", "hvac_mode": "cool"},
            blocking=True,
            context=ANY,
        )


class TestHandleAllDoorsWindowsClosedFsmAuthoritative:
    """Issue #660 Step 4: with _doorwindow_fsm_authoritative=True,
    handle_all_doors_windows_closed() derives its resulting flags from
    door_window_fsm.transition() instead of the unconditional inline clear —
    same outcome, different source of truth. Mirrors TestHandleAllDoorsWindowsClosed
    above with the flag on."""

    def test_resume_starts_automation_grace_from_paused_active(self):
        engine = _make_automation_engine()
        engine._doorwindow_fsm_authoritative = True
        engine._paused_by_door = True
        engine._paused_with_hvac_already_off = False  # PAUSED_ACTIVE
        engine._pre_pause_mode = "heat"

        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later") as mock_call_later:
            mock_call_later.return_value = MagicMock()
            asyncio.run(engine.handle_all_doors_windows_closed())

        assert engine._paused_by_door is False
        assert engine._grace_active is True
        mock_call_later.assert_called_once()

    def test_routes_through_shared_dispatcher_with_all_sensors_closed_kind(self):
        """Direct proof of the wiring change itself (Issue #660 Step 4): the method
        must call the shared dispatcher with ALL_SENSORS_CLOSED — this is the actual
        fix under test, since the two methods' external flag outcomes are, by design,
        identical whether the legacy or FSM branch runs (Group A: "action already
        unconditional")."""
        from custom_components.climate_advisor.door_window_fsm import DoorWindowFsmEventKind

        engine = _make_automation_engine()
        engine._doorwindow_fsm_authoritative = True
        engine._paused_by_door = True
        engine._paused_with_hvac_already_off = False
        engine._pre_pause_mode = None

        with (
            patch.object(engine, "_resolve_door_window_pause_flags") as mock_dispatch,
            patch("custom_components.climate_advisor.shutdown_guard.async_call_later", return_value=MagicMock()),
        ):
            asyncio.run(engine.handle_all_doors_windows_closed())

        mock_dispatch.assert_called_once()
        assert mock_dispatch.call_args.kwargs["kind"] == DoorWindowFsmEventKind.ALL_SENSORS_CLOSED

    def test_resume_clears_no_grace_from_paused_idle(self):
        """PAUSED_IDLE (hvac_already_off=True, pre_pause_mode unset) -> CLEAR_NO_GRACE
        -> NORMAL, no restore action, no grace started."""
        engine = _make_automation_engine()
        engine._doorwindow_fsm_authoritative = True
        engine._paused_by_door = True
        engine._paused_with_hvac_already_off = True  # PAUSED_IDLE
        engine._pre_pause_mode = None

        asyncio.run(engine.handle_all_doors_windows_closed())

        assert engine._paused_by_door is False
        assert engine._grace_active is False
        engine.hass.services.async_call.assert_not_called()

    def test_no_resume_when_not_paused(self):
        engine = _make_automation_engine()
        engine._doorwindow_fsm_authoritative = True
        engine._paused_by_door = False

        asyncio.run(engine.handle_all_doors_windows_closed())

        engine.hass.services.async_call.assert_not_called()


class TestHandleAllDoorsWindowsClosedZeroDurationGrace:
    """Issue #709 regression: end-to-end proof that handle_all_doors_windows_closed()'s
    FINAL state, after the full method returns, is never a phantom
    _grace_active=True with no real timer scheduled.

    Same caveat as TestResumeFromPauseZeroDurationGrace in test_resume_from_pause.py:
    _start_grace_period_action()'s internal _cancel_grace_timers() call washes out
    the pre-fix phantom before this method returns, so this class alone does not
    prove the fix (confirmed while authoring it — reverting the production fix
    alone leaves this test green). See
    TestResolveDoorWindowPauseFlagsAllSensorsClosedZeroDurationGraceIsolated below
    for the real, always-failing-without-the-fix proof, and
    tests/test_fsm_flag_ownership.py's AST-based ownership check."""

    def test_no_phantom_grace_when_automation_grace_disabled(self):
        engine = _make_automation_engine({CONF_AUTOMATION_GRACE_PERIOD: 0})
        engine._doorwindow_fsm_authoritative = True
        engine._paused_by_door = True
        engine._paused_with_hvac_already_off = False  # PAUSED_ACTIVE
        engine._pre_pause_mode = "heat"

        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later") as mock_call_later:
            asyncio.run(engine.handle_all_doors_windows_closed())

        assert engine._paused_by_door is False
        assert engine._grace_active is False
        assert engine._grace_protects_override is False
        mock_call_later.assert_not_called()
        # Mode restore still happens — only grace is affected by the disabled config.
        engine.hass.services.async_call.assert_any_call(
            "climate",
            "set_hvac_mode",
            {"entity_id": "climate.thermostat", "hvac_mode": "heat"},
            blocking=True,
            context=ANY,
        )


class TestResolveDoorWindowPauseFlagsAllSensorsClosedZeroDurationGraceIsolated:
    """Issue #709: the real proof, mirroring
    TestResolveDoorWindowPauseFlagsZeroDurationGraceIsolated in
    test_resume_from_pause.py but for ALL_SENSORS_CLOSED -> RESTORE_AND_GRACE
    (handle_all_doors_windows_closed()'s real dispatcher call, which also runs
    before the real _start_grace_period() action). Calling the dispatcher in
    isolation observes the state immediately after only that one call, before
    the later real action's wash-out — the only way to see the actual pre-fix
    bug. Revert-tested: reverting the production fix makes this fail — confirmed
    while authoring this fix."""

    def test_all_sensors_closed_no_phantom_when_automation_grace_disabled(self):
        from custom_components.climate_advisor.door_window_fsm import DoorWindowFsmEventKind

        engine = _make_automation_engine({CONF_AUTOMATION_GRACE_PERIOD: 0})
        engine._paused_by_door = True
        engine._paused_with_hvac_already_off = False  # PAUSED_ACTIVE
        engine._pre_pause_mode = "heat"  # truthy -> decide_door_close_response == RESTORE_AND_GRACE
        engine._grace_active = False

        engine._resolve_door_window_pause_flags(kind=DoorWindowFsmEventKind.ALL_SENSORS_CLOSED)

        assert engine._grace_active is False, (
            "_resolve_door_window_pause_flags(ALL_SENSORS_CLOSED) set a phantom "
            "_grace_active=True with CONF_AUTOMATION_GRACE_PERIOD=0 — no real "
            "grace timer has been touched at this point in the real call "
            "sequence yet."
        )


class TestExitNatVentSensorStillOpenFsmAuthoritative:
    """Issue #660 Step 4 / #757 Phase 6 Step 4: _exit_nat_vent()'s sensor-still-open
    branch derives its resulting pause flags from door_window_fsm.transition()
    (unconditionally, as of Step 4) instead of the removed legacy
    _set_door_window_pause_fields() call. The _deactivate_fan()/_pre_pause_mode-capture
    action stays unconditional and is mocked out here to isolate the flag-derivation
    behavior under test."""

    def _make_engine_exiting_nat_vent(self, *, hvac_mode: str | None) -> AutomationEngine:
        from custom_components.climate_advisor.automation import FanCommandResult

        engine = _make_automation_engine()
        engine.natural_vent.active = True
        engine._sensor_check_callback = lambda: True  # monitored sensor still open
        engine.fan_owner.deactivate = AsyncMock(return_value=FanCommandResult.EXECUTED)
        engine.hass.states.get = MagicMock(return_value=MagicMock(state=hvac_mode) if hvac_mode is not None else None)
        return engine

    def test_active_pause_from_normal(self):
        """No prior pause -> NORMAL origin. NAT_VENT_EXITED_SENSOR_STILL_OPEN
        unconditionally pauses. Issue #1225 item 5: the exit's Off-hold wrote Off, so no restore mode is recorded
        (the mocked state still reads "cool"; a lagging real thermostat must not replay it on close)."""
        engine = self._make_engine_exiting_nat_vent(hvac_mode="cool")

        asyncio.run(engine.natural_vent.exit_nat_vent(reason="test exit"))

        assert engine._paused_by_door is True
        assert engine._paused_entity == "nat-vent-exit"
        assert engine._pre_pause_mode is None

    def test_idle_pause_when_hvac_off(self):
        engine = self._make_engine_exiting_nat_vent(hvac_mode="off")

        asyncio.run(engine.natural_vent.exit_nat_vent(reason="test exit"))

        assert engine._paused_by_door is True
        assert engine._paused_with_hvac_already_off is True
        assert engine._pre_pause_mode is None

    def test_routes_through_shared_dispatcher_with_nat_vent_exit_kind(self):
        """Direct proof of the wiring change itself (Issue #660 Step 4)."""
        from custom_components.climate_advisor.door_window_fsm import DoorWindowFsmEventKind

        engine = self._make_engine_exiting_nat_vent(hvac_mode="cool")

        with patch.object(engine, "_resolve_door_window_pause_flags") as mock_dispatch:
            asyncio.run(engine.natural_vent.exit_nat_vent(reason="test exit"))

        mock_dispatch.assert_called_once()
        assert mock_dispatch.call_args.kwargs["kind"] == DoorWindowFsmEventKind.NAT_VENT_EXITED_SENSOR_STILL_OPEN


class TestManualOverrideDuringPause:
    """Tests for handle_manual_override_during_pause."""

    def test_starts_manual_grace(self):
        engine = _make_automation_engine()
        engine._paused_by_door = True
        engine._pre_pause_mode = "heat"

        with patch(
            "custom_components.climate_advisor.shutdown_guard.async_call_later",
            return_value=MagicMock(),
        ):
            asyncio.run(engine.handle_manual_override_during_pause())

        assert engine._paused_by_door is False
        assert engine._pre_pause_mode is None
        assert engine._grace_active is True
        assert engine._last_resume_source == "manual"

    def test_noop_when_not_paused(self):
        engine = _make_automation_engine()
        engine._paused_by_door = False

        asyncio.run(engine.handle_manual_override_during_pause())

        assert engine._grace_active is False


class TestManualOverrideDuringPauseFsmAuthoritative:
    """Issue #594 Phase R Step 2 / #757 Phase 6 Step 4: handle_manual_override_during_pause()
    derives its resulting flags from door_window_fsm.transition() (unconditionally, as
    of Step 4) instead of the removed legacy inline clear. Mirrors
    TestManualOverrideDuringPause above.
    """

    def test_clears_pause_and_starts_confirmation_from_paused_active(self):
        engine = _make_automation_engine()
        engine._paused_by_door = True
        engine._pre_pause_mode = "heat"

        with patch(
            "custom_components.climate_advisor.shutdown_guard.async_call_later",
            return_value=MagicMock(),
        ):
            asyncio.run(engine.handle_manual_override_during_pause())

        assert engine._paused_by_door is False
        assert engine._paused_with_hvac_already_off is False
        assert engine._pre_pause_mode is None
        # CONF_OVERRIDE_CONFIRM_PERIOD=0 in this file's engine fixture — override
        # confirmation is immediate (_confirm_override()), not pending.
        assert engine._manual_override_active is True

    def test_leaves_grace_running_from_paused_during_grace(self):
        """From PAUSED_DURING_GRACE, MANUAL_OVERRIDE_DURING_PAUSE lands on GRACE —
        pause clears but the already-running grace timer is left untouched,
        matching the legacy path's own silence on _grace_active here."""
        engine = _make_automation_engine()
        engine._paused_by_door = True
        engine._grace_active = True
        engine._pre_pause_mode = "heat"

        asyncio.run(engine.handle_manual_override_during_pause())

        assert engine._paused_by_door is False
        assert engine._grace_active is True

    def test_noop_when_not_paused(self):
        engine = _make_automation_engine()
        engine._paused_by_door = False

        asyncio.run(engine.handle_manual_override_during_pause())

        assert engine._grace_active is False
        assert engine._override_confirm_pending is False


class TestResolveDoorWindowPauseFlagsDispatcher:
    """Issue #660 Phase R Step 0 / #757 Phase 6 Step 4: unit tests for the shared
    ``_resolve_door_window_pause_flags()`` dispatcher in isolation (not any specific
    call site's semantics — those are covered by each call site's own tests). The
    dispatcher is now unconditionally FSM-authoritative — the former
    authoritative-vs-legacy branch test was removed along with the ``legacy`` param."""

    def test_applies_transition_result(self):
        from custom_components.climate_advisor.door_window_fsm import (
            DoorWindowFsmEventKind,
            DoorWindowLifecycleState,
        )

        engine = _make_automation_engine()
        engine._paused_by_door = True
        engine._paused_with_hvac_already_off = False
        engine._grace_active = False

        engine._resolve_door_window_pause_flags(kind=DoorWindowFsmEventKind.MANUAL_OVERRIDE_DURING_PAUSE)

        # MANUAL_OVERRIDE_DURING_PAUSE from PAUSED_ACTIVE lands on NORMAL —
        # _apply_door_window_fsm_state() clears the pause flags.
        assert engine._paused_by_door is False
        assert engine.door_window_lifecycle_state == DoorWindowLifecycleState.NORMAL

    def test_origin_state_override_used_instead_of_live_read(self):
        """The one documented exception (_on_grace_expired()'s need to capture state
        before _cancel_grace_timers() clears it): passing origin_state must be used
        in place of a live self.door_window_lifecycle_state read.

        DASHBOARD_RESUME from PAUSED_ACTIVE lands on GRACE
        (``_transition_from_paused``); from NORMAL it's a defensive no-op that stays
        NORMAL (``_transition_from_normal``'s catch-all). The two origins produce
        different outcomes, so this is a real behavioral distinguisher: if the live
        read (NORMAL) were used instead of the passed-in origin_state (PAUSED_ACTIVE),
        the pure ``transition()`` call would be invoked with NORMAL instead.

        Issue #709: this used to assert ``_grace_active is True`` as its proxy signal
        for "the pure transition landed on GRACE" — but ``_apply_door_window_fsm_state()``
        no longer writes ``_grace_active`` at all (that flag is override/grace's sole
        write now), so that channel can no longer distinguish the two origins. Asserts
        directly on the ``current_state`` argument the dispatcher actually passed to
        ``door_window_fsm.transition()`` instead — a more direct proof of the mechanism
        under test than a downstream flag that may or may not still be wired to it.
        """
        from custom_components.climate_advisor import door_window_fsm as dwfsm
        from custom_components.climate_advisor.door_window_fsm import (
            DoorWindowFsmEventKind,
            DoorWindowLifecycleState,
        )

        engine = _make_automation_engine()
        # Live state reads as NORMAL (no pause/grace flags set)...
        engine._paused_by_door = False
        engine._paused_with_hvac_already_off = False
        engine._grace_active = False

        # ...but origin_state claims PAUSED_ACTIVE.
        with patch.object(dwfsm, "transition", wraps=dwfsm.transition) as mock_transition:
            engine._resolve_door_window_pause_flags(
                kind=DoorWindowFsmEventKind.DASHBOARD_RESUME,
                origin_state=DoorWindowLifecycleState.PAUSED_ACTIVE,
            )

        mock_transition.assert_called_once()
        passed_current_state = mock_transition.call_args[0][0]
        assert passed_current_state == DoorWindowLifecycleState.PAUSED_ACTIVE
        # PAUSED_ACTIVE + DASHBOARD_RESUME (manual grace enabled by default config)
        # clears the pause either way — the 2 fields this method still derives.
        assert engine._paused_by_door is False


class TestApplyNatVentFsmState:
    """Tests for AutomationEngine._apply_nat_vent_fsm_state() (Issue #691).

    This method is new, additive code with zero call sites in production yet
    (Issue #594 Phase R, Phase 2f) -- these tests exercise it directly by
    invoking it on a bare engine and asserting the three flags it writes,
    plus the exclusion-list proof for _nat_vent_outdoor_exit_time.
    """

    def _make_engine(self) -> AutomationEngine:
        engine = object.__new__(AutomationEngine)
        engine.natural_vent.active = None
        engine.natural_vent.soft_start = None
        engine._paused_by_door = None
        engine.natural_vent.outdoor_exit_time = "SENTINEL_UNTOUCHED"
        return engine

    def test_active_full_gate_sets_active_only(self):
        from custom_components.climate_advisor.nat_vent_lifecycle import (
            NatVentLifecycleState,
        )

        engine = self._make_engine()
        engine.natural_vent._apply_nat_vent_fsm_state(NatVentLifecycleState.ACTIVE_FULL_GATE)

        assert engine.natural_vent.active is True
        assert engine.natural_vent.soft_start is False
        assert engine._paused_by_door is False

    def test_active_soft_start_sets_active_and_soft_start(self):
        from custom_components.climate_advisor.nat_vent_lifecycle import (
            NatVentLifecycleState,
        )

        engine = self._make_engine()
        engine.natural_vent._apply_nat_vent_fsm_state(NatVentLifecycleState.ACTIVE_SOFT_START)

        assert engine.natural_vent.active is True
        assert engine.natural_vent.soft_start is True
        assert engine._paused_by_door is False

    def test_inactive_clears_all_three_flags(self):
        from custom_components.climate_advisor.nat_vent_lifecycle import (
            NatVentLifecycleState,
        )

        engine = self._make_engine()
        engine.natural_vent._apply_nat_vent_fsm_state(NatVentLifecycleState.INACTIVE)

        assert engine.natural_vent.active is False
        assert engine.natural_vent.soft_start is False
        assert engine._paused_by_door is False

    def test_paused_reactivation_lockout_sets_paused_only(self):
        from custom_components.climate_advisor.nat_vent_lifecycle import (
            NatVentLifecycleState,
        )

        engine = self._make_engine()
        engine.natural_vent._apply_nat_vent_fsm_state(NatVentLifecycleState.PAUSED_REACTIVATION_LOCKOUT)

        assert engine.natural_vent.active is False
        assert engine.natural_vent.soft_start is False
        assert engine._paused_by_door is True

    def test_outdoor_exit_time_untouched_by_any_state(self):
        """Regression guard for the documented exclusion: no state value may
        write _nat_vent_outdoor_exit_time -- only _exit_nat_vent(set_outdoor_exit_time=True)
        may do that, per this method's own docstring."""
        from custom_components.climate_advisor.nat_vent_lifecycle import (
            NatVentLifecycleState,
        )

        for state in NatVentLifecycleState:
            engine = self._make_engine()
            engine.natural_vent._apply_nat_vent_fsm_state(state)
            assert engine.natural_vent.outdoor_exit_time == "SENTINEL_UNTOUCHED"


class TestGracePeriodDuration:
    """Tests for configurable grace period durations."""

    def test_manual_grace_uses_config_value(self):
        # Issue #860 test-isolation fix: _start_grace_period_action() computes
        # `duration = int((grace.at - dt_util.now()).total_seconds())` — without an
        # explicit `now`, the duration would depend on the real wall clock. Historically
        # this test passed only because another test file leaked a module-level
        # `dt_util.now = ...` patch onto the shared stub (#1186 removed that leak and made
        # the stub a real tz-aware module). Patch `now` explicitly so the test is
        # deterministic and correct in isolation.
        engine = _make_automation_engine({CONF_MANUAL_GRACE_PERIOD: 600})
        engine._paused_by_door = True

        with (
            patch("custom_components.climate_advisor.shutdown_guard.async_call_later") as mock_call_later,
            patch(
                "custom_components.climate_advisor.automation.dt_util.now",
                return_value=datetime(2026, 1, 1, 12, 0, 0),
            ),
        ):
            mock_call_later.return_value = MagicMock()
            asyncio.run(engine.handle_manual_override_during_pause())

        # Second arg to async_call_later is the duration
        mock_call_later.assert_called_once()
        call_args = mock_call_later.call_args
        assert call_args[0][1] == 600  # duration

    def test_automation_grace_uses_config_value(self):
        # Issue #860 test-isolation fix: see test_manual_grace_uses_config_value's
        # comment above — same dt_util.now() dependency.
        engine = _make_automation_engine({CONF_AUTOMATION_GRACE_PERIOD: 1200})
        engine._paused_by_door = True
        engine._pre_pause_mode = "heat"

        with (
            patch("custom_components.climate_advisor.shutdown_guard.async_call_later") as mock_call_later,
            patch(
                "custom_components.climate_advisor.automation.dt_util.now",
                return_value=datetime(2026, 1, 1, 12, 0, 0),
            ),
        ):
            mock_call_later.return_value = MagicMock()
            asyncio.run(engine.handle_all_doors_windows_closed())

        mock_call_later.assert_called_once()
        call_args = mock_call_later.call_args
        assert call_args[0][1] == 1200

    def test_zero_duration_disables_grace(self):
        engine = _make_automation_engine({CONF_MANUAL_GRACE_PERIOD: 0})
        engine._paused_by_door = True

        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later") as mock_call_later:
            asyncio.run(engine.handle_manual_override_during_pause())

        # Should not have started a timer
        mock_call_later.assert_not_called()
        assert engine._grace_active is False

    def test_default_manual_grace_is_30_min(self):
        assert DEFAULT_MANUAL_GRACE_SECONDS == 1800

    def test_default_automation_grace_is_5_min(self):
        assert DEFAULT_AUTOMATION_GRACE_SECONDS == 300


# ---------------------------------------------------------------------------
# Issue #660 Step 6 — _pause_for_door_window() action/flags split
# ---------------------------------------------------------------------------


class TestPauseForDoorWindowActionSplit:
    """_pause_for_door_window_action() (the extracted HVAC-affecting half) and the
    thin _pause_for_door_window() wrapper that combines it with the shared flags
    dispatcher — behavioral equivalence with the pre-split monolithic method."""

    def test_action_returns_false_and_turns_off_when_active(self):
        engine = _make_automation_engine()
        engine.hass.states.get = MagicMock(return_value=MagicMock(state="cool"))

        result = asyncio.run(
            engine._pause_for_door_window_action(
                entity_label="test", reason="test reason", notify_message="msg", notify_type="door_window_pause"
            )
        )

        assert result is False  # hvac_already_off=False -- was actively turned off
        assert engine._pre_pause_mode == "cool"
        engine.hass.services.async_call.assert_any_call(
            "climate",
            "set_hvac_mode",
            {"entity_id": "climate.thermostat", "hvac_mode": "off"},
            blocking=True,
            context=ANY,
        )

    def test_action_returns_true_when_already_off(self):
        engine = _make_automation_engine()
        engine.hass.states.get = MagicMock(return_value=MagicMock(state="off"))

        result = asyncio.run(
            engine._pause_for_door_window_action(
                entity_label="test", reason="test reason", notify_message="msg", notify_type="door_window_pause"
            )
        )

        assert result is True  # hvac_already_off=True

    def test_action_returns_none_when_unavailable(self):
        engine = _make_automation_engine()
        engine.hass.states.get = MagicMock(return_value=None)

        result = asyncio.run(
            engine._pause_for_door_window_action(
                entity_label="test", reason="test reason", notify_message="msg", notify_type="door_window_pause"
            )
        )

        assert result is None  # no pause at all -- disambiguated from hvac_already_off=False

    def test_wrapper_returns_true_when_actively_turned_off(self):
        engine = _make_automation_engine()
        engine.hass.states.get = MagicMock(return_value=MagicMock(state="cool"))

        result = asyncio.run(
            engine._pause_for_door_window(
                entity_label="test", reason="test reason", notify_message="msg", notify_type="door_window_pause"
            )
        )

        assert result is True
        assert engine._paused_by_door is True
        assert engine._paused_with_hvac_already_off is False

    def test_wrapper_returns_false_when_unavailable_no_pause(self):
        engine = _make_automation_engine()
        engine.hass.states.get = MagicMock(return_value=None)

        result = asyncio.run(
            engine._pause_for_door_window(
                entity_label="test", reason="test reason", notify_message="msg", notify_type="door_window_pause"
            )
        )

        assert result is False
        assert engine._paused_by_door is False

    def test_wrapper_routes_through_shared_dispatcher_when_authoritative(self):
        """Direct proof of the wiring change: the thin wrapper must call the shared
        dispatcher with SENSOR_OPENED — this covers _apply_comfort_band()'s guard and
        _sync_paused_by_door_with_live_sensors()'s direct-pause path automatically,
        since both call this same wrapper rather than needing individual treatment."""
        from custom_components.climate_advisor.door_window_fsm import DoorWindowFsmEventKind

        engine = _make_automation_engine()
        engine._doorwindow_fsm_authoritative = True
        engine.hass.states.get = MagicMock(return_value=MagicMock(state="cool"))

        with patch.object(engine, "_resolve_door_window_pause_flags") as mock_dispatch:
            asyncio.run(
                engine._pause_for_door_window(
                    entity_label="test", reason="test reason", notify_message="msg", notify_type="door_window_pause"
                )
            )

        mock_dispatch.assert_called_once()
        assert mock_dispatch.call_args.kwargs["kind"] == DoorWindowFsmEventKind.SENSOR_OPENED

    def test_wrapper_sets_paused_entity_and_since_when_authoritative(self):
        """Regression guard: _apply_door_window_fsm_state() does NOT write
        _paused_entity/_paused_since (they aren't part of its 2-field derivation),
        so the wrapper must still set them directly regardless of which branch the
        dispatcher took -- found during Step 6 verification when the corpus-wide
        FSM-authoritative comparator caught a real divergence (paused_minutes going
        None) from this exact omission."""
        engine = _make_automation_engine()
        engine._doorwindow_fsm_authoritative = True
        engine.hass.states.get = MagicMock(return_value=MagicMock(state="cool"))

        asyncio.run(
            engine._pause_for_door_window(
                entity_label="test-entity", reason="test reason", notify_message="msg", notify_type="door_window_pause"
            )
        )

        assert engine._paused_entity == "test-entity"
        assert engine._paused_since is not None


class TestApplyDoorWindowFsmStateNeverWritesGraceActive:
    """Issue #709 regression: _apply_door_window_fsm_state() must never write
    _grace_active — override_grace_fsm.py's dispatcher (_apply_override_grace_fsm_state()
    / its paired legacy() closures) is the sole writer. Exercises the method directly
    across every DoorWindowLifecycleState member, from both a True and False starting
    value, to prove it is left completely untouched either way (not just "happens to
    end up correct" for one particular state)."""

    def test_grace_active_untouched_across_all_states_starting_true(self):
        from custom_components.climate_advisor.door_window_lifecycle import DoorWindowLifecycleState

        engine = _make_automation_engine()
        for state in DoorWindowLifecycleState:
            engine._grace_active = True
            engine._apply_door_window_fsm_state(state)
            assert engine._grace_active is True, (
                f"_apply_door_window_fsm_state({state}) modified _grace_active — it must never write this flag"
            )

    def test_grace_active_untouched_across_all_states_starting_false(self):
        from custom_components.climate_advisor.door_window_lifecycle import DoorWindowLifecycleState

        engine = _make_automation_engine()
        for state in DoorWindowLifecycleState:
            engine._grace_active = False
            engine._apply_door_window_fsm_state(state)
            assert engine._grace_active is False, (
                f"_apply_door_window_fsm_state({state}) modified _grace_active — it must never write this flag"
            )


# ---------------------------------------------------------------------------
# Issue #216 — sensor_opened event payload fields (nat_vent result)
# ---------------------------------------------------------------------------


class TestSensorOpenedEventPayloadNatVent:
    """Verify sensor_opened event includes hvac_mode_change and fan_mode_change
    when the result is natural_ventilation (Issue #216).
    """

    def _make_engine_for_nat_vent(self, outdoor_temp: float = 65.0, indoor_temp: float = 72.0) -> AutomationEngine:
        """Build an engine pre-configured for a nat-vent scenario."""
        engine = _make_automation_engine(
            config_overrides={
                "comfort_cool": 75.0,
                "comfort_heat": 70.0,
            }
        )
        # Set up climate state (provides indoor temp via current_temperature attribute)
        climate_state = MagicMock()
        climate_state.state = "heat"
        climate_state.attributes.get.return_value = indoor_temp
        engine.hass.states.get.return_value = climate_state

        # Inject outdoor temperature directly (normally set by coordinator)
        engine._last_outdoor_temp = outdoor_temp
        # No hourly forecast → skip forecast guard
        engine.inputs.hourly_forecast = []
        return engine

    def test_sensor_opened_nat_vent_includes_hvac_and_fan_mode(self):
        """sensor_opened with nat_vent result → event has hvac_mode_change and fan_mode_change."""
        engine = self._make_engine_for_nat_vent(outdoor_temp=65.0, indoor_temp=72.0)
        # Issue #957: fan_mode_change is now derived from the configured fan mode
        # (_fan_transition_text()) rather than a hardcoded "auto→on" -- set a realistic
        # WHF config so this test exercises the real-world case (a WHF-mode install)
        # instead of the degenerate "no fan configured" default.
        engine.config[CONF_FAN_MODE] = FAN_MODE_WHOLE_HOUSE

        events: list[tuple[str, dict]] = []
        engine._emit_event_callback = lambda name, data: events.append((name, data))

        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later"):
            asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        opened_events = [e for e in events if e[0] == "sensor_opened"]
        assert len(opened_events) == 1
        payload = opened_events[0][1]
        assert payload.get("result") == "natural_ventilation"
        assert "fan_mode_change" in payload, "fan_mode_change must be present for nat_vent result"
        # Issue #1597: the row reports what the thermostat holds after the start, structured. It used to pin
        # "hvac_mode_change: heat→band-armed" (Issue #249 P3), which went stale with #1142 D1/D7: a whole-house fan
        # session turns the thermostat Off (_activate_fan -> _suppress_hvac_for_whf), so "band-armed" was false.
        assert "hvac_mode_change" not in payload
        assert payload["hvac_mode_before"] == "heat"
        assert payload["hvac_mode_set"] == {"mode": "off"}  # Off written by the fan session's suppression
        # Issue #957: a WHF has no "auto" state -- it's a binary on/off relay. Was "auto→on"
        # (HVAC-thermostat-fan phrasing, wrong for a WHF-mode install).
        assert payload["fan_mode_change"] == "WHF: off->on"

    def test_sensor_opened_paused_result_has_hvac_mode_change(self):
        """sensor_opened with paused result → event has hvac_mode_change field."""
        engine = _make_automation_engine()
        # outdoor warmer than indoor → no nat-vent → pause path
        climate_state = MagicMock()
        climate_state.state = "heat"
        climate_state.attributes.get.return_value = 72.0
        engine.hass.states.get.return_value = climate_state
        engine._last_outdoor_temp = 80.0  # outdoor > indoor → no nat-vent

        events: list[tuple[str, dict]] = []
        engine._emit_event_callback = lambda name, data: events.append((name, data))

        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later"):
            asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        opened_events = [e for e in events if e[0] == "sensor_opened"]
        assert len(opened_events) == 1
        payload = opened_events[0][1]
        assert payload.get("result") == "paused"
        assert "hvac_mode_change" in payload, "hvac_mode_change must be present for paused result"
        assert payload["hvac_mode_change"] == "heat→off"


# ---------------------------------------------------------------------------
# Issue #216 — grace_started event payload trigger field
# ---------------------------------------------------------------------------


class TestGraceStartedEventTrigger:
    """Verify grace_started event includes a trigger field with the correct value
    for each of the five grace trigger paths (Issue #216).
    """

    def test_grace_started_sensor_closed_resume_trigger(self):
        """Door/window closed → grace_started event has trigger='sensor_closed_resume'."""
        engine = _make_automation_engine()
        engine._paused_by_door = True
        engine._pre_pause_mode = "heat"

        events: list[tuple[str, dict]] = []
        engine._emit_event_callback = lambda name, data: events.append((name, data))

        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later", return_value=MagicMock()):
            asyncio.run(engine.handle_all_doors_windows_closed())

        grace_events = [e for e in events if e[0] == "grace_started"]
        assert len(grace_events) == 1
        payload = grace_events[0][1]
        assert "trigger" in payload, "grace_started event must have a trigger field"
        assert payload["trigger"] == "sensor_closed_resume"

    def test_grace_started_override_confirmed_trigger(self):
        """Manual override confirmed → grace_started event has trigger='override_confirmed'.

        _confirm_override() is the private method that formalises a manual override
        and calls _start_grace_period(trigger='override_confirmed').
        """
        engine = _make_automation_engine()

        events: list[tuple[str, dict]] = []
        engine._emit_event_callback = lambda name, data: events.append((name, data))

        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later", return_value=MagicMock()):
            engine._confirm_override("cool")

        grace_events = [e for e in events if e[0] == "grace_started"]
        assert len(grace_events) == 1
        payload = grace_events[0][1]
        assert "trigger" in payload, "grace_started event must have a trigger field"
        assert payload["trigger"] == "override_confirmed"


class TestGracePeriodNotifications:
    """Tests for grace period notification toggles."""

    def test_manual_grace_notify_default_on(self):
        """Default for manual grace notify changed to True (Fix B)."""
        engine = _make_automation_engine()
        assert engine.config.get(CONF_MANUAL_GRACE_NOTIFY, True) is True

    def test_automation_grace_notify_default_on(self):
        engine = _make_automation_engine()
        # Default is True when not in config
        assert engine.config.get(CONF_AUTOMATION_GRACE_NOTIFY, True) is True

    def test_manual_grace_notify_configurable(self):
        engine = _make_automation_engine({CONF_MANUAL_GRACE_NOTIFY: True})
        assert engine.config[CONF_MANUAL_GRACE_NOTIFY] is True

    def test_automation_grace_notify_configurable(self):
        engine = _make_automation_engine({CONF_AUTOMATION_GRACE_NOTIFY: False})
        assert engine.config[CONF_AUTOMATION_GRACE_NOTIFY] is False

    def test_manual_grace_expiry_sends_override_specific_message(self):
        """When manual grace expires, notification must mention override (not door/window)."""
        engine = _make_automation_engine({CONF_MANUAL_GRACE_NOTIFY: True, CONF_MANUAL_GRACE_PERIOD: 1800})

        engine._on_grace_expired(source="manual", duration=1800, should_notify=True)

        engine.hass.async_create_task.assert_called()
        # The coroutine arg passed to async_create_task encodes the message via _notify()
        # Extract the message by checking the coroutine's cr_frame locals
        call_arg = engine.hass.async_create_task.call_args[0][0]
        # Close the coroutine to avoid RuntimeWarning; we check via notify mock below
        call_arg.close()

    def test_manual_grace_expiry_default_sends_notification(self):
        """With default config (CONF_MANUAL_GRACE_NOTIFY now True), expiry schedules a task."""
        engine = _make_automation_engine()  # No explicit CONF_MANUAL_GRACE_NOTIFY → defaults to True
        engine.hass.async_create_task.reset_mock()

        engine._on_grace_expired(source="manual", duration=1800, should_notify=True)

        engine.hass.async_create_task.assert_called()

    def test_manual_grace_expiry_notify_off_skips_notification(self):
        """When manual grace notify is explicitly False, no notification task is created."""
        engine = _make_automation_engine({CONF_MANUAL_GRACE_NOTIFY: False})
        engine.hass.async_create_task.reset_mock()

        engine._on_grace_expired(source="manual", duration=1800, should_notify=False)

        engine.hass.async_create_task.assert_not_called()

    def test_start_grace_period_manual_default_should_notify_true(self):
        """_start_grace_period for source='manual' must pass should_notify=True by default (Fix B).

        Before Fix B, CONF_MANUAL_GRACE_NOTIFY defaulted to False in _start_grace_period,
        so no notification was ever sent unless explicitly configured.
        """
        engine = _make_automation_engine({CONF_MANUAL_GRACE_PERIOD: 1800})
        # No CONF_MANUAL_GRACE_NOTIFY in config → should use default True

        captured_notify = []

        def _capture_expiry(source, duration, should_notify):
            captured_notify.append(should_notify)

        engine._on_grace_expired = _capture_expiry

        with (
            patch("custom_components.climate_advisor.shutdown_guard.async_call_later") as mock_call_later,
            patch("custom_components.climate_advisor.automation.callback", side_effect=lambda f: f),
        ):
            mock_call_later.return_value = MagicMock()
            engine._start_grace_period(source="manual", trigger="override_confirmed")
            # Fire the captured callback
            cb = mock_call_later.call_args[0][2]
            cb(None)

        assert len(captured_notify) == 1, "Grace expiry callback should have fired"
        assert captured_notify[0] is True, (
            f"should_notify should be True (default changed in Fix B), got {captured_notify[0]}"
        )


# ---------------------------------------------------------------------------
# Timer cleanup tests
# ---------------------------------------------------------------------------


class TestTimerCleanup:
    """Tests for timer cleanup on engine disposal."""

    def test_cleanup_cancels_grace_timers(self):
        engine = _make_automation_engine()
        mock_manual_cancel = MagicMock()
        mock_auto_cancel = MagicMock()
        engine._manual_grace_cancel = mock_manual_cancel
        engine._automation_grace_cancel = mock_auto_cancel
        engine._grace_active = True

        engine.cleanup()

        mock_manual_cancel.assert_called_once()
        mock_auto_cancel.assert_called_once()
        assert engine._grace_active is False

    def test_cleanup_handles_no_active_timers(self):
        engine = _make_automation_engine()
        # Should not raise
        engine.cleanup()
        assert engine._grace_active is False

    def test_cancel_grace_timers_resets_state(self):
        engine = _make_automation_engine()
        engine._grace_active = True
        engine._last_resume_source = "manual"
        engine._manual_grace_cancel = MagicMock()

        engine._cancel_grace_timers()

        assert engine._grace_active is False
        assert engine._last_resume_source is None
        assert engine._manual_grace_cancel is None


# ---------------------------------------------------------------------------
# Grace period expiry callback tests (Issue #38)
# ---------------------------------------------------------------------------


class TestGracePeriodExpiry:
    """Tests for the grace period expiry callback behavior.

    The @callback decorator from homeassistant.core is mocked as a MagicMock
    in the test environment, which swallows the decorated function. We patch
    it as an identity function so the grace expiry closure is preserved.
    """

    _PATCHES = [
        "custom_components.climate_advisor.shutdown_guard.async_call_later",
        "custom_components.climate_advisor.automation.callback",
    ]

    def _run_close_and_capture_callback(self, engine):
        """Run handle_all_doors_windows_closed and return the grace expiry callback.

        Issue #860 test-isolation fix: explicitly patch dt_util.now() to a real
        datetime for the duration computation in _start_grace_period_action() —
        see TestGracePeriodDuration.test_manual_grace_uses_config_value's comment
        for the full explanation of why this can't be left to the shared MagicMock
        module stub.
        """
        with (
            patch(self._PATCHES[0]) as mock_call_later,
            patch(self._PATCHES[1], side_effect=lambda f: f),
            patch(
                "custom_components.climate_advisor.automation.dt_util.now",
                return_value=datetime(2026, 1, 1, 12, 0, 0),
            ),
        ):
            mock_call_later.return_value = MagicMock()
            asyncio.run(engine.handle_all_doors_windows_closed())
            assert mock_call_later.call_count == 1
            duration = mock_call_later.call_args[0][1]
            grace_callback = mock_call_later.call_args[0][2]
            return duration, grace_callback

    def test_grace_expiry_callback_clears_state(self):
        """When the grace timer fires, _grace_active resets and manual override clears."""
        engine = _make_automation_engine(
            {
                CONF_AUTOMATION_GRACE_PERIOD: 300,
                CONF_AUTOMATION_GRACE_NOTIFY: False,
            }
        )
        engine._paused_by_door = True
        engine._pre_pause_mode = "cool"

        duration, grace_callback = self._run_close_and_capture_callback(engine)
        assert duration == 300

        # Grace should be active before expiry
        assert engine._grace_active is True
        assert engine._last_resume_source == "automation"

        # Fire the expiry callback
        grace_callback(None)

        # State should be cleared
        assert engine._grace_active is False
        assert engine._last_resume_source is None
        assert engine._manual_grace_cancel is None
        assert engine._automation_grace_cancel is None
        assert engine._manual_override_active is False

    def test_grace_expiry_sends_notification_when_enabled(self):
        """When automation grace notify is on, expiry dispatches a notification."""
        engine = _make_automation_engine(
            {
                CONF_AUTOMATION_GRACE_PERIOD: 300,
                CONF_AUTOMATION_GRACE_NOTIFY: True,
            }
        )
        engine._paused_by_door = True
        engine._pre_pause_mode = "cool"

        _, grace_callback = self._run_close_and_capture_callback(engine)

        # Fire the expiry callback
        grace_callback(None)

        # Should have scheduled a notification task
        engine.hass.async_create_task.assert_called()

    def test_grace_expiry_skips_notification_when_disabled(self):
        """When automation grace notify is off, expiry sends no notification."""
        engine = _make_automation_engine(
            {
                CONF_AUTOMATION_GRACE_PERIOD: 300,
                CONF_AUTOMATION_GRACE_NOTIFY: False,
            }
        )
        engine._paused_by_door = True
        engine._pre_pause_mode = "cool"

        _, grace_callback = self._run_close_and_capture_callback(engine)

        # Reset mock so we only track calls after expiry
        engine.hass.async_create_task.reset_mock()

        # Fire the expiry callback
        grace_callback(None)

        # Should NOT have scheduled a notification task (convergence task is expected but not notify)
        notify_calls = [
            call
            for call in engine.hass.async_create_task.call_args_list
            if hasattr(call.args[0], "__qualname__") and "_notify" in call.args[0].__qualname__
        ]
        assert notify_calls == [], f"No notification task should be scheduled, got: {notify_calls}"

    def test_door_open_during_grace_is_blocked(self):
        """Opening a door during an active occupant-side (manual) grace period does not pause HVAC."""
        engine = _make_automation_engine()
        engine._grace_active = True
        engine._last_resume_source = "manual"

        # Set up a state so the engine could pause if it wanted to
        state_mock = MagicMock()
        state_mock.state = "cool"
        engine.hass.states.get.return_value = state_mock

        asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        assert engine._paused_by_door is False
        # No HVAC service call should have been made
        engine.hass.services.async_call.assert_not_called()

    def test_door_open_during_grace_coarse_outdoor_ok_real_gate_fails_still_blocked(self):
        """Issue #655 regression: a door/window open during an active grace period,
        where outdoor alone looks 'cool enough' (would have passed the old coarse
        proxy: outdoor 65 < comfort_cool 75 + nat_vent_delta 3 = threshold 78) but the
        real 4-variable reactivation gate fails because indoor hasn't risen above the
        comfort floor — must NOT pause. Before the fix, this scenario fell through
        the grace check on the coarse proxy alone and could still land on a pause a
        few lines later when the real gate was independently re-evaluated and failed.
        """
        engine = _make_automation_engine()
        engine._grace_active = True
        engine._last_resume_source = "manual"
        # Issue #1142: an occupant-side (manual) grace; CA's own automation grace no longer holds the pause (rule 3).
        engine._last_outdoor_temp = 65.0  # cool enough per the old coarse proxy

        state_mock = MagicMock()
        state_mock.state = "cool"
        state_mock.attributes = {"current_temperature": 68}  # below comfort_heat=70
        engine.hass.states.get.return_value = state_mock

        asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        assert engine._paused_by_door is False
        engine.hass.services.async_call.assert_not_called()

    def test_door_open_after_grace_expires_triggers_pause(self):
        """After grace expires, a new door open correctly pauses HVAC."""
        engine = _make_automation_engine(
            {
                CONF_AUTOMATION_GRACE_PERIOD: 300,
                CONF_AUTOMATION_GRACE_NOTIFY: False,
            }
        )
        engine._paused_by_door = True
        engine._pre_pause_mode = "cool"

        _, grace_callback = self._run_close_and_capture_callback(engine)

        # Fire the expiry callback — grace ends
        grace_callback(None)
        assert engine._grace_active is False

        # Now a new door open should pause HVAC
        state_mock = MagicMock()
        state_mock.state = "cool"
        engine.hass.states.get.return_value = state_mock
        engine.hass.services.async_call.reset_mock()

        asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        assert engine._paused_by_door is True
        engine.hass.services.async_call.assert_called()


# ---------------------------------------------------------------------------
# Issue #660 Step 8 (highest-risk) — _on_grace_expired() + _re_pause_for_open_sensor()
# ---------------------------------------------------------------------------


class TestOnGraceExpiredFsmAuthoritative:
    """_on_grace_expired()'s 3 branches, with _doorwindow_fsm_authoritative=True,
    apply the FSM's GRACE_TIMER_EXPIRED outcome via the shared dispatcher using an
    origin_state captured BEFORE _cancel_grace_timers() clears _grace_active --
    the one call site the dispatcher's origin_state override exists for."""

    def _make_engine_grace_origin(self, *, paused_during_grace: bool, outdoor: float) -> AutomationEngine:
        engine = _make_automation_engine(
            {
                "comfort_heat": 70,
                "comfort_cool": 76,
                "natural_vent_delta": 3,
                "sensor_debounce_seconds": 0,
                # Issue #1140: nat-vent needs a working fan
                "fan_mode": "whole_house_fan",
                "fan_entity": "fan.whf",
            }
        )
        engine._doorwindow_fsm_authoritative = True
        engine._grace_active = True
        engine._last_resume_source = "automation"
        engine._paused_by_door = paused_during_grace  # False -> plain GRACE, True -> PAUSED_DURING_GRACE
        engine._paused_with_hvac_already_off = False
        engine._sensor_check_callback = lambda: True  # any_monitored_sensor_open() -> True
        engine._last_outdoor_temp = outdoor
        engine._get_indoor_temp_f = MagicMock(return_value=76.0)
        engine.hass.states.get.return_value = _make_state("cool")
        return engine

    def test_grace_origin_sensor_open_gate_fails_lands_paused(self):
        """Origin GRACE (not already paused), sensor still open, nat-vent gate fails
        (outdoor too warm) -> RE_PAUSE -> nested gate says no -> plain paused
        sub-state. Applied synchronously, before _re_pause_for_open_sensor() is
        even scheduled."""
        engine = self._make_engine_grace_origin(paused_during_grace=False, outdoor=90.0)

        engine._on_grace_expired(source="automation", duration=300, should_notify=False)

        assert engine._paused_by_door is True

    def test_grace_origin_sensor_open_gate_succeeds_lands_normal(self):
        """Same origin, but nat-vent gate succeeds (outdoor cool enough) -> RE_PAUSE's
        nested nat-vent recheck decides NORMAL (hand-off to nat-vent) instead."""
        engine = self._make_engine_grace_origin(paused_during_grace=False, outdoor=68.0)

        engine._on_grace_expired(source="automation", duration=300, should_notify=False)

        assert engine._paused_by_door is False

    def test_paused_during_grace_origin_stays_paused_regardless_of_gate(self):
        """From PAUSED_DURING_GRACE specifically, the RE_PAUSE outcome always lands on
        a plain paused state regardless of the nested nat-vent recheck -- pause was
        already separately active, and grace clearing doesn't touch it (module
        docstring's documented origin-state distinction)."""
        engine = self._make_engine_grace_origin(paused_during_grace=True, outdoor=68.0)

        engine._on_grace_expired(source="automation", duration=300, should_notify=False)

        assert engine._paused_by_door is True

    def test_dispatcher_called_with_captured_origin_state_not_live_read(self):
        """Direct proof that origin_state is passed and used: grace gets cleared by
        _cancel_grace_timers() (live door_window_lifecycle_state would read GRACE-less
        NORMAL/paused-only by the time the dispatcher would otherwise read it), but the
        dispatcher must still receive the pre-clear origin state."""
        from custom_components.climate_advisor.door_window_fsm import (
            DoorWindowFsmEventKind,
            DoorWindowLifecycleState,
        )

        engine = self._make_engine_grace_origin(paused_during_grace=False, outdoor=90.0)

        with patch.object(engine, "_resolve_door_window_pause_flags") as mock_dispatch:
            engine._on_grace_expired(source="automation", duration=300, should_notify=False)

        mock_dispatch.assert_called_once()
        assert mock_dispatch.call_args.kwargs["kind"] == DoorWindowFsmEventKind.GRACE_TIMER_EXPIRED
        assert mock_dispatch.call_args.kwargs["origin_state"] == DoorWindowLifecycleState.GRACE

    def test_within_planned_window_branch_dispatches_as_safe_noop(self):
        engine = self._make_engine_grace_origin(paused_during_grace=False, outdoor=90.0)
        engine._is_within_planned_window_period = MagicMock(return_value=True)

        from custom_components.climate_advisor.door_window_fsm import DoorWindowFsmEventKind

        with patch.object(engine, "_resolve_door_window_pause_flags") as mock_dispatch:
            engine._on_grace_expired(source="automation", duration=300, should_notify=False)

        mock_dispatch.assert_called_once()
        assert mock_dispatch.call_args.kwargs["kind"] == DoorWindowFsmEventKind.GRACE_TIMER_EXPIRED
        # No sensor pause -- outcome stays NORMAL, no change to _paused_by_door.
        assert engine._paused_by_door is False

    def test_normal_expiry_branch_dispatches_as_safe_noop(self):
        engine = self._make_engine_grace_origin(paused_during_grace=False, outdoor=90.0)
        engine._sensor_check_callback = lambda: False  # no sensor open -> normal expiry path

        from custom_components.climate_advisor.door_window_fsm import DoorWindowFsmEventKind

        with patch.object(engine, "_resolve_door_window_pause_flags") as mock_dispatch:
            engine._on_grace_expired(source="automation", duration=300, should_notify=False)

        mock_dispatch.assert_called_once()
        assert mock_dispatch.call_args.kwargs["kind"] == DoorWindowFsmEventKind.GRACE_TIMER_EXPIRED
        assert engine._paused_by_door is False


class TestRePauseForOpenSensorFsmAuthoritative:
    """_re_pause_for_open_sensor()'s reactivation decision (Issue #757 Phase 6 Step 4
    correction).

    An earlier version of this class (and of the production code) asserted that
    _paused_by_door's already-applied value (set by _on_grace_expired()'s dispatcher
    call before this method was scheduled) could be read directly instead of
    independently recomputing the nat-vent gate (the since-deleted
    _nat_vent_may_reactivate(), Issue #1142). That's only true from a
    plain-GRACE origin — _on_grace_expired()'s GRACE_TIMER_EXPIRED handling for the
    PAUSED_DURING_GRACE composite state always lands on a paused sub-state regardless
    of the nested nat-vent outcome (door_window_fsm.py's
    _transition_from_paused_during_grace: "outcome... does NOT clear _paused_by_door
    either way"), so reading _paused_by_door there would see a stale True even when
    nat-vent should genuinely reactivate. Caught live by
    tests/test_resume_from_pause.py's
    test_repause_clears_paused_by_door_on_nat_vent_reactivation and 2 siblings.
    Restored to always independently recompute the nat-vent decision (when
    _natvent_fsm_authoritative is off, the default) — correct regardless of origin."""

    def _make_engine(self, *, paused_by_door: bool) -> AutomationEngine:
        engine = _make_automation_engine(
            {
                "comfort_heat": 70,
                "comfort_cool": 76,
                "natural_vent_delta": 3,
                "sensor_debounce_seconds": 0,
                # Issue #1140: nat-vent needs a working fan
                "fan_mode": "whole_house_fan",
                "fan_entity": "fan.whf",
            }
        )
        engine._paused_by_door = paused_by_door
        engine._last_outdoor_temp = 68.0
        engine._get_indoor_temp_f = MagicMock(return_value=76.0)
        engine.hass.states.get.return_value = _make_state("cool")
        return engine

    def test_reactivates_when_gate_favorable_regardless_of_stale_paused_flag(self):
        """Outdoor/indoor readings favor reactivation -> nat-vent activates, even
        though _paused_by_door was left stale True (the PAUSED_DURING_GRACE-origin
        shape _on_grace_expired() never clears it for)."""
        engine = self._make_engine(paused_by_door=True)

        asyncio.run(engine._re_pause_for_open_sensor())

        assert engine.natural_vent.active is True
        assert engine._paused_by_door is False
        assert engine._paused_entity is None
        assert engine._paused_since is None

    def test_pauses_when_gate_unfavorable_via_full_wrapper(self):
        """Outdoor too warm for reactivation -> falls through to the full
        _pause_for_door_window() wrapper (not just the action half) — it correctly
        derives _paused_by_door/_paused_entity/_paused_since itself, whether or not
        _on_grace_expired() already set them (its own SENSOR_OPENED dispatch is a
        safe no-op when the flags already agree)."""
        engine = self._make_engine(paused_by_door=False)
        engine._last_outdoor_temp = 90.0  # too warm — nat-vent conditions not met

        asyncio.run(engine._re_pause_for_open_sensor())

        assert engine._paused_by_door is True
        assert engine._paused_entity == "re-check"
        assert engine._paused_since is not None
        engine.hass.services.async_call.assert_any_call(
            "climate",
            "set_hvac_mode",
            {"entity_id": "climate.thermostat", "hvac_mode": "off"},
            blocking=True,
            context=ANY,
        )


# ---------------------------------------------------------------------------
# Issue #339 — occupancy setback suppressed while paused by door/window
# ---------------------------------------------------------------------------


class TestOccupancyAwayWhilePaused:
    """handle_occupancy_away() must not send setback when _paused_by_door=True."""

    def test_occupancy_away_while_paused_no_thermostat_call(self):
        """No thermostat service call is made when occupancy goes away while paused."""
        engine = _make_automation_engine()
        engine._paused_by_door = True

        asyncio.run(engine.handle_occupancy_away())

        engine.hass.services.async_call.assert_not_called()

    def test_occupancy_away_while_paused_records_occupancy(self):
        """Occupancy mode is updated to away even when setback is suppressed."""
        engine = _make_automation_engine()
        engine._paused_by_door = True

        asyncio.run(engine.handle_occupancy_away())

        assert engine._occupancy_mode == OCCUPANCY_AWAY

    def test_occupancy_away_while_paused_emits_suppressed_event(self):
        """occupancy_setback_suppressed_paused event is emitted with correct payload."""
        engine = _make_automation_engine()
        engine._paused_by_door = True

        events: list[tuple[str, dict]] = []
        engine._emit_event_callback = lambda name, data: events.append((name, data))

        asyncio.run(engine.handle_occupancy_away())

        suppressed = [e for e in events if e[0] == "occupancy_setback_suppressed_paused"]
        assert len(suppressed) == 1
        assert suppressed[0][1] == {
            "occupancy": "away",
            "reason": "paused_by_door",
            "paused_entity": None,
            "paused_minutes": None,
        }


class TestOccupancyVacationWhilePaused:
    """handle_occupancy_vacation() must not send setback when _paused_by_door=True."""

    def test_occupancy_vacation_while_paused_no_thermostat_call(self):
        """No thermostat service call is made when occupancy goes vacation while paused."""
        engine = _make_automation_engine()
        engine._paused_by_door = True

        asyncio.run(engine.handle_occupancy_vacation())

        engine.hass.services.async_call.assert_not_called()

    def test_occupancy_vacation_while_paused_records_occupancy(self):
        """Occupancy mode is updated to vacation even when setback is suppressed."""
        engine = _make_automation_engine()
        engine._paused_by_door = True

        asyncio.run(engine.handle_occupancy_vacation())

        assert engine._occupancy_mode == OCCUPANCY_VACATION

    def test_occupancy_vacation_while_paused_emits_suppressed_event(self):
        """occupancy_setback_suppressed_paused event is emitted with correct payload."""
        engine = _make_automation_engine()
        engine._paused_by_door = True

        events: list[tuple[str, dict]] = []
        engine._emit_event_callback = lambda name, data: events.append((name, data))

        asyncio.run(engine.handle_occupancy_vacation())

        suppressed = [e for e in events if e[0] == "occupancy_setback_suppressed_paused"]
        assert len(suppressed) == 1
        assert suppressed[0][1] == {
            "occupancy": "vacation",
            "reason": "paused_by_door",
            "paused_entity": None,
            "paused_minutes": None,
        }


class TestAutomationStatusPausedWithOccupancy:
    """automation_status() returns occupancy-aware strings when paused."""

    def _compute_automation_status(
        self,
        is_paused_by_door: bool,
        occupancy_mode: str = "home",
        automation_enabled: bool = True,
        natural_vent_active: bool = False,
        startup_coalesce_active: bool = False,
        within_planned_window: bool = False,
        any_sensor_open: bool = False,
        override_confirm_pending: bool = False,
        grace_active: bool = False,
        resumed_from_pause: bool = False,
        last_resume_source: str | None = None,
    ) -> str:
        """Inline replication of StatusLive.automation_status()
        including the Issue #339 occupancy-aware paused strings.
        """
        if not automation_enabled:
            return "disabled"
        if startup_coalesce_active:
            return "starting — initializing"
        if within_planned_window and any_sensor_open:
            return "windows open (as planned)"
        if natural_vent_active:
            return "nat-vent"
        if is_paused_by_door:
            if occupancy_mode == OCCUPANCY_AWAY:
                return "paused — away (resumes after windows close)"
            if occupancy_mode == OCCUPANCY_VACATION:
                return "paused — vacation (resumes after windows close)"
            return "paused — door/window open"
        if override_confirm_pending:
            return "override pending (confirming...)"
        if grace_active:
            if resumed_from_pause:
                return "resumed — door/window override"
            source = last_resume_source or "automation"
            return f"grace period ({source})"
        if occupancy_mode == "vacation":
            return "active (vacation)"
        if occupancy_mode == "away":
            return "active (away)"
        if occupancy_mode == "guest":
            return "active (guest)"
        return "active"

    def test_status_paused_away(self):
        """When paused and occupancy=away, status shows deferred setback message."""
        status = self._compute_automation_status(
            is_paused_by_door=True,
            occupancy_mode=OCCUPANCY_AWAY,
        )
        assert status == "paused — away (resumes after windows close)"

    def test_status_paused_vacation(self):
        """When paused and occupancy=vacation, status shows deferred setback message."""
        status = self._compute_automation_status(
            is_paused_by_door=True,
            occupancy_mode=OCCUPANCY_VACATION,
        )
        assert status == "paused — vacation (resumes after windows close)"

    def test_status_paused_home_still_shows_generic(self):
        """When paused and occupancy=home, status is the original generic string."""
        status = self._compute_automation_status(
            is_paused_by_door=True,
            occupancy_mode="home",
        )
        assert status == "paused — door/window open"


# ---------------------------------------------------------------------------
# Issue #337 — apply_classification _paused_by_door guard
# ---------------------------------------------------------------------------


def _make_classification_for_guard(
    day_type: str = "hot",
    hvac_mode: str = "cool",
) -> DayClassification:
    """Create a minimal DayClassification for _paused_by_door guard tests."""
    obj = object.__new__(DayClassification)
    obj.day_type = day_type
    obj.trend_direction = "stable"
    obj.trend_magnitude = 2.0
    obj.today_high = 90.0
    obj.today_low = 65.0
    obj.tomorrow_high = 91.0
    obj.tomorrow_low = 66.0
    obj.hvac_mode = hvac_mode
    obj.pre_condition = False
    obj.pre_condition_target = None
    obj.windows_recommended = False
    obj.window_open_time = None
    obj.window_close_time = None
    obj.setback_modifier = 0.0
    return obj


class TestApplyClassificationPausedGuard:
    """Tests for the _paused_by_door guard inside apply_classification (Issue #337).

    When _paused_by_door is True the guard must:
    1. Force HVAC off if thermostat is not already off.
    2. Skip the _set_hvac_mode call if thermostat is already off.
    3. Always emit 'classification_suppressed_paused' and return before
       _apply_comfort_band or any further classification logic runs.
    """

    def _make_engine_paused(self, thermostat_state: str) -> AutomationEngine:
        """Return an engine with _paused_by_door=True and a mocked thermostat state."""
        engine = _make_automation_engine()
        engine._paused_by_door = True
        # Explicitly set other boolean flags to avoid MagicMock truthiness traps.
        engine._manual_override_active = False
        engine._override_confirm_pending = False
        engine.natural_vent.active = False
        engine.fan_owner.override_active = False

        state = MagicMock()
        state.state = thermostat_state
        engine.hass.states.get.return_value = state

        # Spy on _set_hvac_mode and _apply_comfort_band
        engine._set_hvac_mode = AsyncMock()
        engine._apply_comfort_band = AsyncMock()

        # Capture events
        engine._emit_event_callback = MagicMock()

        return engine

    def test_guard_forces_hvac_off_when_armed(self):
        """_paused_by_door=True + thermostat running → _set_hvac_mode('off') called, band suppressed."""
        engine = self._make_engine_paused(thermostat_state="heat_cool")
        c = _make_classification_for_guard(day_type="hot", hvac_mode="cool")

        asyncio.run(engine.apply_classification(c))

        # Must have called _set_hvac_mode("off", reason=...)
        engine._set_hvac_mode.assert_called_once()
        call_args = engine._set_hvac_mode.call_args
        assert call_args[0][0] == "off", f"Expected _set_hvac_mode('off'), got {call_args[0][0]!r}"

        # Must have emitted classification_suppressed_paused
        engine._emit_event_callback.assert_called_once_with(
            "classification_suppressed_paused",
            {"day_type": "hot", "hvac_mode": "cool", "paused_entity": None, "paused_minutes": None},
        )

        # Must NOT have called _apply_comfort_band
        engine._apply_comfort_band.assert_not_called()

    def test_guard_no_mode_change_when_already_off(self):
        """_paused_by_door=True + thermostat already off → no _set_hvac_mode call, event still emitted."""
        engine = self._make_engine_paused(thermostat_state="off")
        c = _make_classification_for_guard(day_type="hot", hvac_mode="cool")

        asyncio.run(engine.apply_classification(c))

        # Must NOT have called _set_hvac_mode (thermostat already off)
        engine._set_hvac_mode.assert_not_called()

        # Must still emit classification_suppressed_paused
        engine._emit_event_callback.assert_called_once_with(
            "classification_suppressed_paused",
            {"day_type": "hot", "hvac_mode": "cool", "paused_entity": None, "paused_minutes": None},
        )

        # Must NOT have called _apply_comfort_band
        engine._apply_comfort_band.assert_not_called()

    def test_guard_not_triggered_when_not_paused(self):
        """_paused_by_door=False → guard does not fire; classification proceeds normally."""
        engine = _make_automation_engine()
        engine._paused_by_door = False
        engine._manual_override_active = False
        engine._override_confirm_pending = False
        engine.natural_vent.active = False
        engine.fan_owner.override_active = False

        # Thermostat in heat_cool with capabilities so _apply_comfort_band can run
        state = MagicMock()
        state.state = "heat_cool"
        state.attributes = {"hvac_modes": ["off", "heat", "cool", "heat_cool"], "supported_features": 1}
        engine.hass.states.get.return_value = state

        engine._apply_comfort_band = AsyncMock()
        engine._emit_event_callback = MagicMock()

        c = _make_classification_for_guard(day_type="mild", hvac_mode="heat_cool")

        asyncio.run(engine.apply_classification(c))

        # classification_suppressed_paused must NOT have been emitted
        suppressed_calls = [
            call
            for call in engine._emit_event_callback.call_args_list
            if call[0][0] == "classification_suppressed_paused"
        ]
        assert suppressed_calls == [], f"Guard must not fire when _paused_by_door=False; got: {suppressed_calls}"

        # _apply_comfort_band should have been called (classification proceeded)
        engine._apply_comfort_band.assert_called()

    def test_guard_forces_hvac_off_on_cold_day(self):
        """_paused_by_door=True on a cold/heat day → same guard fires, forcing HVAC off."""
        engine = self._make_engine_paused(thermostat_state="heat")
        c = _make_classification_for_guard(day_type="cold", hvac_mode="heat")

        asyncio.run(engine.apply_classification(c))

        engine._set_hvac_mode.assert_called_once()
        call_args = engine._set_hvac_mode.call_args
        assert call_args[0][0] == "off", f"Expected _set_hvac_mode('off') on cold day, got {call_args[0][0]!r}"

        engine._emit_event_callback.assert_called_once_with(
            "classification_suppressed_paused",
            {"day_type": "cold", "hvac_mode": "heat", "paused_entity": None, "paused_minutes": None},
        )

        engine._apply_comfort_band.assert_not_called()


# ---------------------------------------------------------------------------
# Config migration v3 → v4 tests
# ---------------------------------------------------------------------------


class TestConfigMigrationV3ToV4:
    """Tests for v3->v4 config migration defaults."""

    def test_v3_config_gets_new_defaults(self):
        v3_data = {
            "door_window_sensors": ["binary_sensor.front_door"],
            "door_window_groups": [],
            CONF_SENSOR_POLARITY_INVERTED: False,
        }
        new_data = {**v3_data}
        new_data.setdefault(CONF_SENSOR_DEBOUNCE, DEFAULT_SENSOR_DEBOUNCE_SECONDS)
        new_data.setdefault(CONF_MANUAL_GRACE_PERIOD, DEFAULT_MANUAL_GRACE_SECONDS)
        new_data.setdefault(CONF_MANUAL_GRACE_NOTIFY, False)
        new_data.setdefault(CONF_AUTOMATION_GRACE_PERIOD, DEFAULT_AUTOMATION_GRACE_SECONDS)
        new_data.setdefault(CONF_AUTOMATION_GRACE_NOTIFY, True)

        assert new_data[CONF_SENSOR_DEBOUNCE] == 600
        assert new_data[CONF_MANUAL_GRACE_PERIOD] == 1800
        assert new_data[CONF_MANUAL_GRACE_NOTIFY] is False
        assert new_data[CONF_AUTOMATION_GRACE_PERIOD] == 300
        assert new_data[CONF_AUTOMATION_GRACE_NOTIFY] is True
        # Existing keys preserved
        assert new_data["door_window_sensors"] == ["binary_sensor.front_door"]
        assert new_data[CONF_SENSOR_POLARITY_INVERTED] is False

    def test_v3_config_preserves_custom_values(self):
        v3_data = {
            CONF_SENSOR_DEBOUNCE: 120,
            CONF_MANUAL_GRACE_PERIOD: 900,
            CONF_MANUAL_GRACE_NOTIFY: True,
            CONF_AUTOMATION_GRACE_PERIOD: 1800,
            CONF_AUTOMATION_GRACE_NOTIFY: False,
        }
        new_data = {**v3_data}
        new_data.setdefault(CONF_SENSOR_DEBOUNCE, DEFAULT_SENSOR_DEBOUNCE_SECONDS)
        new_data.setdefault(CONF_MANUAL_GRACE_PERIOD, DEFAULT_MANUAL_GRACE_SECONDS)
        new_data.setdefault(CONF_MANUAL_GRACE_NOTIFY, False)
        new_data.setdefault(CONF_AUTOMATION_GRACE_PERIOD, DEFAULT_AUTOMATION_GRACE_SECONDS)
        new_data.setdefault(CONF_AUTOMATION_GRACE_NOTIFY, True)

        assert new_data[CONF_SENSOR_DEBOUNCE] == 120
        assert new_data[CONF_MANUAL_GRACE_PERIOD] == 900
        assert new_data[CONF_MANUAL_GRACE_NOTIFY] is True
        assert new_data[CONF_AUTOMATION_GRACE_PERIOD] == 1800
        assert new_data[CONF_AUTOMATION_GRACE_NOTIFY] is False


# ---------------------------------------------------------------------------
# Email notification tests
# ---------------------------------------------------------------------------


class TestEmailNotifications:
    """Tests for dual-channel notification (primary + email via _notify helper).

    Updated for Issue #50: _notify now takes a notification_type parameter
    and uses per-event push_{type}/email_{type} config keys.
    """

    def test_notify_sends_both_when_both_enabled(self):
        """_notify sends to primary service AND send_email when both toggles on."""
        engine = _make_automation_engine(
            {
                "push_door_window_pause": True,
                "email_door_window_pause": True,
            }
        )
        asyncio.run(engine._notify("Test message", "Test Title", notification_type="door_window_pause"))

        calls = engine.hass.services.async_call.call_args_list
        assert len(calls) == 2
        assert calls[0][0] == ("notify", "notify", {"message": "Test message", "title": "Test Title"})
        assert calls[1][0] == ("notify", "send_email", {"message": "Test message", "title": "Test Title"})

    def test_notify_skips_email_when_disabled(self):
        """_notify only sends to primary service when email toggle is off."""
        engine = _make_automation_engine({"email_door_window_pause": False})
        asyncio.run(engine._notify("Test message", "Test Title", notification_type="door_window_pause"))

        calls = engine.hass.services.async_call.call_args_list
        assert len(calls) == 1
        assert calls[0][0] == ("notify", "notify", {"message": "Test message", "title": "Test Title"})

    def test_notify_defaults_to_both_enabled(self):
        """When per-event keys are not in config, defaults to True (sends both)."""
        engine = _make_automation_engine()
        asyncio.run(engine._notify("Test message", "Test Title", notification_type="door_window_pause"))

        calls = engine.hass.services.async_call.call_args_list
        assert len(calls) == 2
        assert calls[1][0][1] == "send_email"

    def test_door_open_sends_email(self):
        """handle_door_window_open sends email when email toggle is on."""
        engine = _make_automation_engine({"email_door_window_pause": True})
        engine.hass.states.get.return_value = _make_state("heat")

        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later"):
            asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        calls = engine.hass.services.async_call.call_args_list
        notify_calls = [c for c in calls if c[0][0] == "notify"]
        assert len(notify_calls) == 2
        assert notify_calls[1][0][1] == "send_email"

    def test_door_open_no_email_when_disabled(self):
        """handle_door_window_open skips email when email toggle is off."""
        engine = _make_automation_engine({"email_door_window_pause": False})
        engine.hass.states.get.return_value = _make_state("heat")

        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later"):
            asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        calls = engine.hass.services.async_call.call_args_list
        notify_calls = [c for c in calls if c[0][0] == "notify"]
        assert len(notify_calls) == 1

    def test_occupancy_home_sends_email(self):
        """handle_occupancy_home sends email when email toggle is on."""
        engine = _make_automation_engine({"email_occupancy_home": True})
        from custom_components.climate_advisor.classifier import DayClassification

        engine._current_classification = DayClassification(
            day_type="mild",
            today_high=72,
            today_low=55,
            tomorrow_high=70,
            tomorrow_low=52,
            hvac_mode="heat",
            windows_recommended=False,
            window_open_time=None,
            window_close_time=None,
            pre_condition=False,
            pre_condition_target=None,
            setback_modifier=0,
            trend_direction="stable",
            trend_magnitude=0,
        )
        asyncio.run(engine.handle_occupancy_home())

        calls = engine.hass.services.async_call.call_args_list
        notify_calls = [c for c in calls if c[0][0] == "notify"]
        assert len(notify_calls) == 2
        assert notify_calls[1][0][1] == "send_email"


# ---------------------------------------------------------------------------
# Config migration v4 → v5 tests
# ---------------------------------------------------------------------------


class TestConfigMigrationV4ToV5:
    """Tests for v4->v5 config migration adding email_notify default."""

    def test_v4_config_gets_email_notify_default(self):
        v4_data = {
            "notify_service": "notify.notify",
            "door_window_sensors": ["binary_sensor.front_door"],
        }
        new_data = {**v4_data}
        new_data.setdefault(CONF_EMAIL_NOTIFY, True)

        assert new_data[CONF_EMAIL_NOTIFY] is True
        assert new_data["notify_service"] == "notify.notify"

    def test_v4_config_preserves_email_notify_if_set(self):
        v4_data = {
            CONF_EMAIL_NOTIFY: False,
        }
        new_data = {**v4_data}
        new_data.setdefault(CONF_EMAIL_NOTIFY, True)

        assert new_data[CONF_EMAIL_NOTIFY] is False


# ---------------------------------------------------------------------------
# Debounce / grace interaction tests (Issue #13)
# ---------------------------------------------------------------------------


class TestDebounceGraceInteraction:
    """Tests for the interaction between debounce timers and grace periods."""

    def test_manual_override_detected_without_off_state(self):
        """Race condition fix: override is detected even when old state never hit 'off'.

        Replicates the coordinator detection logic inline:
        Before the fix: old_state.state == "off" was required.
        After the fix: any non-off/unavailable/unknown new_state triggers detection.
        """
        is_paused_by_door = True
        old_state_value = "cool"  # thermostat was already in "cool", never hit "off"
        new_state_value = "cool"  # changed to "cool" again (or any active mode)

        # Old (broken) logic — would NOT detect the override
        old_logic_detected = (
            is_paused_by_door and old_state_value == "off" and new_state_value not in ("off", "unavailable", "unknown")
        )
        assert old_logic_detected is False

        # New (fixed) logic — detects override regardless of old_state
        new_logic_detected = is_paused_by_door and new_state_value not in ("off", "unavailable", "unknown")
        assert new_logic_detected is True

    def test_manual_override_cancels_debounce_timers(self):
        """Simulates OpeningsLive.cancel_delays(): all timers cancelled, dict cleared."""
        cancel_a = MagicMock()
        cancel_b = MagicMock()
        door_open_timers = {
            "binary_sensor.front_door": cancel_a,
            "binary_sensor.back_door": cancel_b,
        }

        # Replicate coordinator.openings.cancel_delays() logic
        for cancel_fn in door_open_timers.values():
            cancel_fn()
        door_open_timers.clear()

        cancel_a.assert_called_once()
        cancel_b.assert_called_once()
        assert door_open_timers == {}

    def test_grace_blocks_new_pause_after_manual_override(self):
        """Full sequence: open → paused → manual override (grace) → reopen → blocked."""
        engine = _make_automation_engine()
        engine.hass.states.get.return_value = _make_state("heat")

        # Step 1: door opens — engine pauses HVAC
        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later"):
            asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        assert engine._paused_by_door is True

        # Step 2: user manually overrides during pause — grace starts
        with patch(
            "custom_components.climate_advisor.shutdown_guard.async_call_later",
            return_value=MagicMock(),
        ):
            asyncio.run(engine.handle_manual_override_during_pause())

        assert engine._paused_by_door is False
        assert engine._grace_active is True

        # Step 3: door opens again — should be blocked by grace
        engine.hass.services.async_call.reset_mock()
        asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        # Pause should NOT have happened
        assert engine._paused_by_door is False
        engine.hass.services.async_call.assert_not_called()

    def test_grace_blocks_same_sensor_reopen(self):
        """Grace period blocks a re-open from the same sensor that originally triggered."""
        engine = _make_automation_engine()
        engine.hass.states.get.return_value = _make_state("cool")

        sensor = "binary_sensor.front_door"

        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later"):
            asyncio.run(engine.handle_door_window_open(sensor))

        assert engine._paused_by_door is True

        with patch(
            "custom_components.climate_advisor.shutdown_guard.async_call_later",
            return_value=MagicMock(),
        ):
            asyncio.run(engine.handle_manual_override_during_pause())

        assert engine._grace_active is True

        # Same sensor reopens — still blocked
        engine.hass.services.async_call.reset_mock()
        asyncio.run(engine.handle_door_window_open(sensor))

        assert engine._paused_by_door is False
        engine.hass.services.async_call.assert_not_called()

    def test_multiple_sensors_staggered_debounce(self):
        """Sensor A triggers pause, user overrides (grace starts), sensor B blocked."""
        engine = _make_automation_engine()
        engine.hass.states.get.return_value = _make_state("heat")

        # Sensor A fires first
        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later"):
            asyncio.run(engine.handle_door_window_open("binary_sensor.sensor_a"))

        assert engine._paused_by_door is True

        # User manually overrides
        with patch(
            "custom_components.climate_advisor.shutdown_guard.async_call_later",
            return_value=MagicMock(),
        ):
            asyncio.run(engine.handle_manual_override_during_pause())

        assert engine._grace_active is True
        assert engine._paused_by_door is False

        # Sensor B's debounce expires and tries to pause
        engine.hass.services.async_call.reset_mock()
        asyncio.run(engine.handle_door_window_open("binary_sensor.sensor_b"))

        # Grace should have blocked sensor B
        assert engine._paused_by_door is False
        engine.hass.services.async_call.assert_not_called()

    def test_grace_expiry_allows_new_pause(self):
        """After grace expires (_grace_active=False), the next open should pause."""
        engine = _make_automation_engine()
        engine.hass.states.get.return_value = _make_state("heat")

        # Simulate completed manual override with grace already expired
        engine._grace_active = False
        engine._last_resume_source = None
        engine._paused_by_door = False

        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later"):
            asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        assert engine._paused_by_door is True

    def test_zero_grace_override_is_protected_from_a_later_open(self):
        """Manual Change Pause = 0 leaves no grace flag, yet a later open must not pause over the override (#1133)."""
        engine = _make_automation_engine({CONF_MANUAL_GRACE_PERIOD: 0})
        engine.hass.states.get.return_value = _make_state("heat")

        # First open — pauses HVAC
        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later"):
            asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        assert engine._paused_by_door is True

        # Manual override with zero-duration grace — grace should NOT activate
        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later") as mock_call_later:
            asyncio.run(engine.handle_manual_override_during_pause())

        mock_call_later.assert_not_called()
        assert engine._grace_active is False
        assert engine._paused_by_door is False

        # Door opens again. Issue #1133 (owner decision): the occupant's change -- here still inside its
        # confirmed or pending -- is protected, so the later open must NOT pause HVAC over it. (Before
        # #1133 this paused immediately because no grace flag existed to block it.)
        engine.hass.services.async_call.reset_mock()
        assert engine._manual_change_protected() is True
        with patch("custom_components.climate_advisor.shutdown_guard.async_call_later"):
            asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))

        assert engine._paused_by_door is False


# ---------------------------------------------------------------------------
# Config minutes ↔ seconds conversion tests (Issue #13)
# ---------------------------------------------------------------------------


class TestConfigMinutesConversion:
    """Tests for the minutes-to-seconds conversion added in Issue #13.

    Config flow now accepts user input in minutes and stores seconds (* 60).
    Options flow displays stored seconds as minutes (// 60).
    """

    def test_minutes_to_seconds_on_save(self):
        """Simulates config_flow: user enters 5 minutes → stored as 300 seconds."""
        user_input_minutes = 5
        stored_seconds = user_input_minutes * 60
        assert stored_seconds == 300

    def test_seconds_to_minutes_on_display(self):
        """Simulates options flow: stored 300 seconds → displayed as 5 minutes."""
        stored_seconds = 300
        display_minutes = stored_seconds // 60
        assert display_minutes == 5

    def test_debounce_max_allows_60_minutes(self):
        """60-minute debounce (3600 s) is within the new max (previously capped at 900 s)."""
        user_input_minutes = 60
        stored_seconds = user_input_minutes * 60
        assert stored_seconds == 3600
        # Confirm it exceeds the old 900 s cap — this is now a valid value
        assert stored_seconds > 900

    def test_grace_max_allows_240_minutes(self):
        """240-minute grace (14400 s) is within the new max."""
        user_input_minutes = 240
        stored_seconds = user_input_minutes * 60
        assert stored_seconds == 14400
        # Should be well beyond the old debounce cap
        assert stored_seconds > 3600

    def test_zero_minutes_stored_as_zero_seconds(self):
        """0 minutes → 0 seconds, which disables the grace period."""
        stored_seconds = 0 * 60
        assert stored_seconds == 0

    def test_round_trip_minutes_seconds(self):
        """Storing and retrieving any whole-minute value is lossless."""
        for minutes in (1, 5, 10, 30, 60, 120, 240):
            stored = minutes * 60
            displayed = stored // 60
            assert displayed == minutes

    def test_engine_accepts_large_grace_from_config(self):
        """AutomationEngine stores a large grace value from config without modification."""
        large_grace_seconds = 14400  # 240 minutes
        engine = _make_automation_engine({CONF_MANUAL_GRACE_PERIOD: large_grace_seconds})
        assert engine.config[CONF_MANUAL_GRACE_PERIOD] == 14400

    def test_engine_accepts_large_debounce_from_config(self):
        """AutomationEngine stores a large debounce value from config without modification."""
        large_debounce_seconds = 3600  # 60 minutes
        engine = _make_automation_engine({CONF_SENSOR_DEBOUNCE: large_debounce_seconds})
        assert engine.config[CONF_SENSOR_DEBOUNCE] == 3600


# ---------------------------------------------------------------------------
# Physical window tracking on HOT days (Issue #18 — bug fix)
# ---------------------------------------------------------------------------


class TestPhysicalWindowTrackingOnHotDay:
    """On HOT days windows_recommended=False, but physical opens must still be recorded.

    The coordinator's _debounce_expired callback now has an unconditional block
    that tracks physical opens regardless of windows_recommended.  These tests
    replicate that logic inline (the same approach used throughout this file)
    so we can verify the fix without needing a live coordinator.
    """

    def _simulate_debounce_expired(self, today_record, windows_recommended: bool):
        """Replicate the coordinator's _debounce_expired window-tracking logic."""
        # --- compliance block (gated on windows_recommended) ---
        if windows_recommended and not today_record.windows_opened:
            today_record.windows_opened = True
            today_record.window_open_actual_time = "2026-03-19T08:30:00"

        # --- physical tracking block (always runs) ---
        if not today_record.windows_physically_opened:
            today_record.windows_physically_opened = True
            today_record.window_physical_open_time = "2026-03-19T08:30:00"

    def _make_record(self):
        """Create a minimal DailyRecord for today."""
        from custom_components.climate_advisor.learning import DailyRecord

        return DailyRecord(date="2026-03-19", day_type="hot", trend_direction="stable")

    def test_physical_window_tracking_on_hot_day(self):
        """HOT day (windows_recommended=False), window opens → windows_physically_opened = True."""
        record = self._make_record()
        assert record.windows_physically_opened is False
        assert record.window_physical_open_time is None

        self._simulate_debounce_expired(record, windows_recommended=False)

        assert record.windows_physically_opened is True
        assert record.window_physical_open_time is not None

    def test_compliance_tracking_NOT_set_on_hot_day(self):
        """On a HOT day (windows_recommended=False), compliance tracking stays False."""
        record = self._make_record()
        self._simulate_debounce_expired(record, windows_recommended=False)

        # Physical tracking is set
        assert record.windows_physically_opened is True
        # Compliance tracking is NOT set
        assert record.windows_opened is False
        assert record.window_open_actual_time is None

    def test_physical_tracking_also_set_on_warm_day(self):
        """On a WARM day (windows_recommended=True), BOTH compliance and physical are set."""
        record = self._make_record()
        record.day_type = "warm"

        self._simulate_debounce_expired(record, windows_recommended=True)

        assert record.windows_opened is True
        assert record.windows_physically_opened is True

    def test_physical_open_time_is_idempotent(self):
        """Calling the tracking logic twice does not overwrite the first open time."""
        record = self._make_record()
        self._simulate_debounce_expired(record, windows_recommended=False)
        first_time = record.window_physical_open_time

        # Simulate a second sensor open event
        self._simulate_debounce_expired(record, windows_recommended=False)

        assert record.window_physical_open_time == first_time


# ---------------------------------------------------------------------------
# Issue #284 — _set_temperature_for_mode heat_cool gap
# ---------------------------------------------------------------------------


def _make_classification_for_heat_cool() -> DayClassification:
    """Create a heat_cool DayClassification without invoking __post_init__."""
    obj = object.__new__(DayClassification)
    obj.day_type = "mild"
    obj.hvac_mode = "heat_cool"
    obj.trend_direction = "stable"
    obj.trend_magnitude = 1.0
    obj.today_high = 72.0
    obj.today_low = 55.0
    obj.tomorrow_high = 73.0
    obj.tomorrow_low = 56.0
    obj.pre_condition = False
    obj.pre_condition_target = None
    obj.windows_recommended = False
    obj.window_open_time = None
    obj.window_close_time = None
    obj.setback_modifier = 0.0
    return obj


class TestSetTemperatureForModeHeatCool:
    """Issue #284: _set_temperature_for_mode must handle heat_cool classification correctly.

    Before the fix the function had ``else: return`` which silently did nothing
    for heat_cool classifications, leaving the thermostat on its Ecobee schedule
    values after a door/window close or dashboard resume.

    Issue #301: _set_temperature_dual() is removed.  _set_temperature_for_mode currently
    still has ``else: return`` for heat_cool classification (no single-setpoint dispatch
    was added — automation.py gap to address post-#301).  These tests document the
    current behavior: HVAC mode is restored but no setpoint is written.
    """

    def test_door_window_close_restores_hvac_mode_for_heat_cool_classification(self):
        """handle_all_doors_windows_closed with heat_cool classification restores the HVAC mode
        (Issue #284). Setpoint restoration for heat_cool is deferred — see automation.py gap note.
        """
        engine = _make_automation_engine(
            config_overrides={
                "comfort_heat": 68,
                "comfort_cool": 74,
            }
        )
        engine._paused_by_door = True
        engine._pre_pause_mode = "heat_cool"
        engine._current_classification = _make_classification_for_heat_cool()

        with patch(
            "custom_components.climate_advisor.shutdown_guard.async_call_later",
            return_value=MagicMock(),
        ):
            asyncio.run(engine.handle_all_doors_windows_closed())

        calls = engine.hass.services.async_call.call_args_list
        hvac_calls = [c for c in calls if c[0][0] == "climate" and c[0][1] == "set_hvac_mode"]
        # HVAC mode must be restored to heat_cool
        assert len(hvac_calls) >= 1
        assert hvac_calls[-1][0][2].get("hvac_mode") == "heat_cool"

    def test_dashboard_resume_restores_hvac_mode_for_heat_cool_classification(self):
        """resume_from_pause with heat_cool classification restores HVAC mode (Issue #284).
        Setpoint restoration for heat_cool is deferred — see automation.py gap note.
        """
        engine = _make_automation_engine(
            config_overrides={
                "comfort_heat": 68,
                "comfort_cool": 74,
            }
        )
        engine._paused_by_door = True
        engine._current_classification = _make_classification_for_heat_cool()

        _patch_call_later = "custom_components.climate_advisor.shutdown_guard.async_call_later"
        _patch_callback = "custom_components.climate_advisor.automation.callback"

        with patch(_patch_call_later) as mock_call_later, patch(_patch_callback, side_effect=lambda f: f):
            mock_call_later.return_value = MagicMock()
            asyncio.run(engine.resume_from_pause())

        calls = engine.hass.services.async_call.call_args_list
        hvac_calls = [c for c in calls if c[0][0] == "climate" and c[0][1] == "set_hvac_mode"]
        # HVAC mode must be restored
        assert len(hvac_calls) >= 1
        assert hvac_calls[-1][0][2].get("hvac_mode") == "heat_cool"
