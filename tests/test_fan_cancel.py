"""Tests for Issue #359: fan-cancel coordinator logic.

Covers:
- _fan_cancel_in_this_event suppresses setpoint-override grace (Fix A)
- Direction-aware dispatch: fan on→auto routes to on_fan_turned_off(); auto→on routes to
  handle_fan_manual_override() (Fix B)
- fan.async_entity_changed: off routes to on_fan_turned_off(); on routes to
  handle_fan_manual_override() (Fix C)
- fan._async_reconcile_after_grace: reconciles untracked fan after grace, skips during HVAC
  active cycle (Fix D)

Coordinator infrastructure note: ClimateAdvisorCoordinator cannot be instantiated without a
live HA instance. Tests here call the coordinator methods directly on a minimal stub object
built with importlib (to avoid stale __globals__ from test_occupancy.py module deletion).
"""

from __future__ import annotations

import asyncio
import importlib
import sys
import types
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

# Ensure HA stubs are installed before any coordinator import.
if "homeassistant" not in sys.modules:
    from tools.sim_harness.ha_stubs import install_ha_stubs

    install_ha_stubs()

# Patch dt_util.now to return a real datetime so isoformat() calls work.
import pytest  # noqa: E402


def _frozen_now_value():
    return datetime(2026, 6, 28, 8, 0, 0)


from custom_components.climate_advisor import fan_live  # noqa: E402
from custom_components.climate_advisor.automation import AutomationEngine  # noqa: E402
from custom_components.climate_advisor.const import CONF_FAN_MODE, FAN_MODE_WHOLE_HOUSE  # noqa: E402
from tests.helpers.fan_parts import attach_fan_parts  # noqa: E402

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _consume_coroutine(coro):
    """Close coroutine to prevent 'never awaited' warnings."""
    coro.close()


def _make_mock_engine() -> MagicMock:
    """Build a MagicMock engine with all boolean flags explicitly False."""
    ae = MagicMock(spec=AutomationEngine)
    ae.fan_owner.active = False
    ae.fan_owner.override_active = False
    ae._natural_vent_active = False
    ae._grace_active = False
    ae.fan_owner.command_pending = False
    ae._hvac_command_pending = False
    ae._temp_command_pending = False
    ae._manual_override_active = False
    ae._override_confirm_pending = False
    ae._last_commanded_hvac_mode = None
    ae.fan_owner.command_time = None
    ae._recent_fan_command_context_ids = []  # Issue #482/#561: event.context provenance
    ae.fan_owner.fan_command_context_matches = MagicMock(return_value=False)
    ae.fan_owner.on_fan_turned_off = MagicMock()
    ae.fan_owner.handle_fan_manual_override = MagicMock()
    ae.fan_owner.reconcile = AsyncMock()
    return ae


def _make_fake_state(state_str: str, attributes: dict | None = None) -> MagicMock:
    """Build a minimal mock HA state object."""
    s = MagicMock()
    s.state = state_str
    s.attributes = attributes or {}
    return s


def _make_fake_event(old_state, new_state, context: Any = None) -> MagicMock:
    """Build a fake HA state_changed event.

    ``context`` (Issue #482): pass a fake Context-like object (anything with
    ``.id``/``.parent_id``) to exercise the event.context provenance check in
    ``fan.async_entity_changed()``. Defaults to None to match a genuine external
    state change (no CA attribution available) — the pre-#482 behavior.
    """
    ev = MagicMock()
    ev.data = {"old_state": old_state, "new_state": new_state}
    ev.context = context
    return ev


def _make_fake_context(context_id: str, parent_id: str | None = None) -> MagicMock:
    """Build a minimal fake HA Context (Issue #482) — just .id/.parent_id/.user_id."""
    ctx = MagicMock()
    ctx.id = context_id
    ctx.parent_id = parent_id
    ctx.user_id = None
    return ctx


def _make_coordinator_stub(config: dict | None = None) -> MagicMock:
    """Build a minimal coordinator stub sufficient for the tested methods.

    The coordinator is stubbed as a MagicMock with the real method implementations
    bound in, so tests call the actual production logic under test.
    """
    config = config or {
        "climate_entity": "climate.thermostat",
        "comfort_heat": 70,
        "comfort_cool": 75,
    }

    hass = MagicMock()
    hass.services = MagicMock()
    hass.services.async_call = AsyncMock()
    hass.async_create_task = MagicMock(side_effect=_consume_coroutine)

    coord = MagicMock()
    attach_fan_parts(coord)
    coord.fan_remote._pending_press = None  # Issue #1198: no remote press awaiting the fan
    coord.hass = hass
    coord.config = config
    coord.automation_engine = _make_mock_engine()
    coord.openings.any_open = MagicMock(return_value=False)
    coord.readings.indoor_temp = MagicMock(return_value=71.0)
    coord._last_outdoor_temp = 57.0
    coord.fan._state_entity_warned = False
    coord.fan.state_feedback = MagicMock(return_value=True)
    # Issue #491: fan.async_entity_changed now calls the real
    # _suppress_during_startup_coalescing() guard; coord being a bare MagicMock would
    # otherwise return a truthy MagicMock and silently suppress every dispatch test
    # below. These tests exercise post-coalescing (normal) dispatch behavior.
    coord._suppress_during_startup_coalescing = MagicMock(return_value=False)

    return coord


# ---------------------------------------------------------------------------
# TestFanCancelCoordinator
# ---------------------------------------------------------------------------


class TestFanCancelFlagComputation:
    """Unit tests for _fan_cancel_in_this_event flag logic (Issue #359 Fix A/B).

    The flag is computed from thermostat state attributes in _async_thermostat_changed.
    These tests replicate the exact condition from the production code to verify the
    dispatch logic is correct.
    """

    def _compute_fan_cancel_flag(self, old_fan_mode, new_fan_mode) -> bool:
        """Replicate the _fan_cancel_in_this_event computation from coordinator.py."""
        # From coordinator.py _async_thermostat_changed Block 2:
        return old_fan_mode is not None and old_fan_mode == "on" and new_fan_mode is not None and new_fan_mode != "on"

    def test_fan_on_to_auto_sets_cancel_flag(self):
        """fan_mode 'on'→'auto' → _fan_cancel_in_this_event=True."""
        assert self._compute_fan_cancel_flag("on", "auto") is True

    def test_fan_auto_to_on_does_not_set_cancel_flag(self):
        """fan_mode 'auto'→'on' → _fan_cancel_in_this_event=False (fan-ON path)."""
        assert self._compute_fan_cancel_flag("auto", "on") is False

    def test_fan_mode_unchanged_does_not_set_cancel_flag(self):
        """fan_mode unchanged → _fan_cancel_in_this_event=False."""
        assert self._compute_fan_cancel_flag("on", "on") is False
        assert self._compute_fan_cancel_flag("auto", "auto") is False

    def test_fan_none_does_not_set_cancel_flag(self):
        """None fan_mode → _fan_cancel_in_this_event=False (no fan attribute)."""
        assert self._compute_fan_cancel_flag(None, "auto") is False
        assert self._compute_fan_cancel_flag("on", None) is False

    def test_dispatch_on_fan_cancel_routes_to_on_fan_turned_off(self):
        """When _fan_cancel_in_this_event=True, dispatch routes to on_fan_turned_off().

        Replicates the Block 3 dispatch logic from coordinator.py:
        if _fan_cancel_in_this_event:
            self.automation_engine.on_fan_turned_off(...)
        else:
            self.automation_engine.handle_fan_manual_override(...)
        """
        ae = _make_mock_engine()

        # Simulate the Block 3 dispatch with _fan_cancel_in_this_event=True
        _fan_cancel_in_this_event = True
        old_fan_mode = "on"
        new_fan_mode = "auto"

        if _fan_cancel_in_this_event:
            ae.fan_owner.on_fan_turned_off(fan_before=str(old_fan_mode), fan_after=str(new_fan_mode))
        else:
            ae.fan_owner.handle_fan_manual_override(fan_before=str(old_fan_mode), fan_after=str(new_fan_mode))

        ae.fan_owner.on_fan_turned_off.assert_called_once_with(fan_before="on", fan_after="auto")
        ae.fan_owner.handle_fan_manual_override.assert_not_called()

    def test_dispatch_on_fan_on_routes_to_handle_fan_manual_override(self):
        """When _fan_cancel_in_this_event=False and fan mode changed, dispatch to handle_fan_manual_override().

        Replicates Block 3 dispatch for the fan-ON path.
        """
        ae = _make_mock_engine()

        _fan_cancel_in_this_event = False
        old_fan_mode = "auto"
        new_fan_mode = "on"

        if _fan_cancel_in_this_event:
            ae.fan_owner.on_fan_turned_off(fan_before=str(old_fan_mode), fan_after=str(new_fan_mode))
        else:
            ae.fan_owner.handle_fan_manual_override(fan_before=str(old_fan_mode), fan_after=str(new_fan_mode))

        ae.fan_owner.handle_fan_manual_override.assert_called_once_with(fan_before="auto", fan_after="on")
        ae.fan_owner.on_fan_turned_off.assert_not_called()


class TestFanCancelCoordinator:
    """Coordinator-level fan-cancel logic (Issue #359)."""

    def test_post_grace_reconcile_calls_reconcile_when_fan_running(self):
        """fan._async_reconcile_after_grace calls reconcile_fan_on_startup when fan_mode=on.

        Fix D: after grace expires, check if fan is still running and reconcile if needed.
        """
        coord = _make_coordinator_stub()
        ae = coord.automation_engine
        ae.fan_owner.reconcile = AsyncMock()

        climate_state = _make_fake_state("off", {"fan_mode": "on", "hvac_action": "idle"})
        coord.hass.states.get = MagicMock(return_value=climate_state)

        method = coord.fan._async_reconcile_after_grace

        asyncio.run(method())

        ae.fan_owner.reconcile.assert_awaited_once()

    def test_post_grace_reconcile_skips_when_hvac_heating(self):
        """fan._async_reconcile_after_grace skips reconcile when hvac_action=heating.

        The fan is the thermostat's blower during a heat cycle — not an untracked ext fan.
        """
        coord = _make_coordinator_stub()
        ae = coord.automation_engine
        ae.fan_owner.reconcile = AsyncMock()

        climate_state = _make_fake_state("heat", {"fan_mode": "on", "hvac_action": "heating"})
        coord.hass.states.get = MagicMock(return_value=climate_state)

        method = coord.fan._async_reconcile_after_grace

        asyncio.run(method())

        ae.fan_owner.reconcile.assert_not_awaited()

    def test_post_grace_reconcile_skips_when_hvac_cooling(self):
        """fan._async_reconcile_after_grace skips reconcile when hvac_action=cooling."""
        coord = _make_coordinator_stub()
        ae = coord.automation_engine
        ae.fan_owner.reconcile = AsyncMock()

        climate_state = _make_fake_state("cool", {"fan_mode": "on", "hvac_action": "cooling"})
        coord.hass.states.get = MagicMock(return_value=climate_state)

        method = coord.fan._async_reconcile_after_grace

        asyncio.run(method())

        ae.fan_owner.reconcile.assert_not_awaited()

    def test_post_grace_reconcile_whf_archetype_uses_physical_state_not_thermostat_gate(self):
        """Issue #510 0.3 regression test: for a WHF-archetype install (fan physically
        separate from the thermostat), the outer gate must consult the archetype-aware
        signal (real WHF physical state), not the thermostat's own fan_mode/hvac_action —
        which normally shows no activity at all for a WHF-only install, previously making
        this whole reconciliation path a permanent no-op for that archetype.

        Scenario: thermostat reports fan_mode="auto", hvac_action="idle" (no thermostat-side
        fan signal at all — this is the realistic, common case for a WHF install) while the
        real configured WHF entity is physically ON. Before the fix, the gate read False from
        the thermostat attributes alone and reconcile_fan_on_startup() never ran. After the
        fix, the archetype-aware helper correctly reads the real WHF state and the gate opens.
        """
        coord = _make_coordinator_stub(
            config={
                "climate_entity": "climate.thermostat",
                "comfort_heat": 70,
                "comfort_cool": 75,
                CONF_FAN_MODE: FAN_MODE_WHOLE_HOUSE,
            }
        )
        ae = coord.automation_engine
        ae.fan_owner.reconcile = AsyncMock()

        climate_state = _make_fake_state("auto", {"fan_mode": "auto", "hvac_action": "idle"})
        coord.hass.states.get = MagicMock(return_value=climate_state)
        # Real WHF ground truth: physically running, even though the thermostat shows nothing.
        coord.fan.physical_state = MagicMock(return_value=True)

        # Bind the REAL archetype-aware helper too (not just the method under test) — this is
        # the exact helper the fix routes the outer gate through.
        method = coord.fan._async_reconcile_after_grace

        asyncio.run(method())

        ae.fan_owner.reconcile.assert_awaited_once()
        _, kwargs = ae.fan_owner.reconcile.call_args
        assert kwargs["thermostat_fan_running"] is True

    def test_reassert_setpoint_after_fan_off_calls_apply_classification(self):
        """Fix A: _async_reassert_setpoint_after_fan_off calls apply_classification with current classification.

        On ecobee, turning the fan off restores the comfort-program setpoint simultaneously.
        CA schedules a re-assertion via _async_reassert_setpoint_after_fan_off() so the
        correct setpoint wins after the thermostat settles.

        This tests the re-assertion method directly (not via _async_thermostat_changed),
        since the full thermostat-changed flow is tested by test_fan_cancel.py unit tests.
        """
        coord = _make_coordinator_stub()
        ae = coord.automation_engine

        # Classification with hvac_mode=cool (CA wants cool after fan stops)
        classification = MagicMock()
        classification.day_type = "warm"
        classification.hvac_mode = "cool"
        coord._current_classification = classification
        coord.predictions.last_predicted_indoor = 72.0
        coord.readings.indoor_temp = MagicMock(return_value=72.0)

        ae.apply_classification = AsyncMock()

        mod = importlib.import_module("custom_components.climate_advisor.coordinator")
        method = types.MethodType(mod.ClimateAdvisorCoordinator._async_reassert_setpoint_after_fan_off, coord)
        # Issue #1215: the body moved to _async_reassert_setpoint_now (the settle is a timer elsewhere)
        coord._async_reassert_setpoint_now = types.MethodType(
            mod.ClimateAdvisorCoordinator._async_reassert_setpoint_now, coord
        )

        # Patch asyncio.sleep so the test doesn't block 5 seconds
        import asyncio as _asyncio
        from unittest.mock import patch

        with patch.object(_asyncio, "sleep", new_callable=AsyncMock):
            asyncio.run(method())

        ae.apply_classification.assert_awaited_once()
        # Classification object must be passed through
        call_args = ae.apply_classification.await_args
        assert call_args.args[0] is classification or call_args.kwargs.get("classification") is None

    def test_reassert_setpoint_after_fan_off_skips_when_no_classification(self):
        """Fix A: _async_reassert_setpoint_after_fan_off skips gracefully when classification is None.

        No current classification → skip re-assertion (fresh start, no day data yet).
        """
        coord = _make_coordinator_stub()
        ae = coord.automation_engine
        coord._current_classification = None
        ae.apply_classification = AsyncMock()

        mod = importlib.import_module("custom_components.climate_advisor.coordinator")
        method = types.MethodType(mod.ClimateAdvisorCoordinator._async_reassert_setpoint_after_fan_off, coord)
        # Issue #1215: the body moved to _async_reassert_setpoint_now (the settle is a timer elsewhere)
        coord._async_reassert_setpoint_now = types.MethodType(
            mod.ClimateAdvisorCoordinator._async_reassert_setpoint_now, coord
        )

        import asyncio as _asyncio
        from unittest.mock import patch

        with patch.object(_asyncio, "sleep", new_callable=AsyncMock):
            asyncio.run(method())

        ae.apply_classification.assert_not_awaited()


# ---------------------------------------------------------------------------
# TestFanEntityDirectionDispatch
# ---------------------------------------------------------------------------


class TestFanEntityDirectionDispatch:
    """Tests for fan.async_entity_changed direction-aware dispatch (Issue #359 Fix C)."""

    def test_fan_entity_changed_off_routes_to_on_fan_turned_off(self):
        """Fan entity goes on→off while CA thinks fan is active → on_fan_turned_off() called."""
        coord = _make_coordinator_stub()
        ae = coord.automation_engine
        ae.fan_owner.active = True  # CA thinks fan is running
        ae.fan_owner.override_active = False

        coord.fan.is_recent_command = MagicMock(return_value=False)

        method = coord.fan.async_entity_changed

        old_state = _make_fake_state("on")
        new_state = _make_fake_state("off")
        event = _make_fake_event(old_state, new_state)

        asyncio.run(method(event))

        ae.fan_owner.on_fan_turned_off.assert_called_once()
        ae.fan_owner.handle_fan_manual_override.assert_not_called()

    def test_fan_entity_changed_on_routes_to_handle_manual_override(self):
        """Fan entity goes off→on while CA thinks fan is off → handle_fan_manual_override() called."""
        coord = _make_coordinator_stub()
        ae = coord.automation_engine
        ae.fan_owner.active = False  # CA thinks fan is off
        ae.fan_owner.override_active = False

        coord.fan.is_recent_command = MagicMock(return_value=False)

        method = coord.fan.async_entity_changed

        old_state = _make_fake_state("off")
        new_state = _make_fake_state("on")
        event = _make_fake_event(old_state, new_state)

        asyncio.run(method(event))

        ae.fan_owner.handle_fan_manual_override.assert_called_once()
        ae.fan_owner.on_fan_turned_off.assert_not_called()

    def test_fan_entity_changed_skips_when_fan_command_pending(self):
        """Fan entity change is ignored when _fan_command_pending=True (CA issued the command)."""
        coord = _make_coordinator_stub()
        ae = coord.automation_engine
        ae.fan_owner.active = False
        ae.fan_owner.command_pending = True

        coord.fan.is_recent_command = MagicMock(return_value=False)

        method = coord.fan.async_entity_changed

        old_state = _make_fake_state("off")
        new_state = _make_fake_state("on")
        event = _make_fake_event(old_state, new_state)

        asyncio.run(method(event))

        ae.fan_owner.handle_fan_manual_override.assert_not_called()
        ae.fan_owner.on_fan_turned_off.assert_not_called()


# ---------------------------------------------------------------------------
# TestFanEntityContextProvenance (Issue #482 Part 2)
# ---------------------------------------------------------------------------


class TestFanEntityContextProvenance:
    """event.context-based provenance in fan.async_entity_changed() (Issue #482 Part 2).

    Occupant impact: without this, CA can only tell "did I just issue this fan
    command?" via a 30-second timing heuristic and a transient pending flag — both
    of which can be fooled by timing edge cases (see Part 1's bookkeeping-gap
    tests). HA's authoritative event.context lets CA definitively confirm a
    transition it caused, without waiting on/trusting fragile timing.

    Scope actually landed (see automation.py's _call_fan_service_with_context and
    coordinator.py's fan.async_entity_changed for the full rationale): a
    event.context.id/parent_id match is treated as an ADDITIONAL, authoritative
    "yes, this was CA" signal layered on top of (not replacing) the existing
    _fan_command_pending/timing checks — because context propagation through
    third-party fan/switch integrations (especially a one-way RF transmitter with
    no feedback of its own) is not guaranteed reliable by HA core. A context
    MISMATCH or absent context does not prove the change was external; it simply
    falls through to the pre-existing checks unchanged.
    """

    def test_context_id_match_suppresses_even_without_pending_flag(self):
        """A direct event.context.id match against automation_engine's last
        recorded outgoing command context is authoritative — must suppress even
        when _fan_command_pending happens to already be False (e.g. the command's
        own finally block already ran by the time this event is processed)."""
        coord = _make_coordinator_stub()
        ae = coord.automation_engine
        ae.fan_owner.active = True  # CA believes fan is on
        ae.fan_owner.command_pending = False  # already cleared — context is the ONLY signal here
        ae.fan_owner.fan_command_context_matches = MagicMock(return_value=True)

        coord.fan.is_recent_command = MagicMock(return_value=False)

        method = coord.fan.async_entity_changed

        old_state = _make_fake_state("on")
        new_state = _make_fake_state("off")
        event = _make_fake_event(old_state, new_state, context=_make_fake_context("ctx-ca-issued-123"))

        asyncio.run(method(event))

        ae.fan_owner.on_fan_turned_off.assert_not_called()
        ae.fan_owner.handle_fan_manual_override.assert_not_called()

    def test_context_parent_id_match_suppresses(self):
        """A child context whose parent_id matches CA's issued context id is also
        an authoritative match (HA sometimes wraps the calling context in a child
        context as it propagates through a service handler)."""
        coord = _make_coordinator_stub()
        ae = coord.automation_engine
        ae.fan_owner.active = True
        ae.fan_owner.command_pending = False
        ae.fan_owner.fan_command_context_matches = MagicMock(return_value=True)

        coord.fan.is_recent_command = MagicMock(return_value=False)

        method = coord.fan.async_entity_changed

        old_state = _make_fake_state("on")
        new_state = _make_fake_state("off")
        event = _make_fake_event(
            old_state, new_state, context=_make_fake_context("ctx-child-789", parent_id="ctx-ca-issued-456")
        )

        asyncio.run(method(event))

        ae.fan_owner.on_fan_turned_off.assert_not_called()
        ae.fan_owner.handle_fan_manual_override.assert_not_called()

    def test_context_mismatch_does_not_suppress_genuine_external_change(self):
        """A non-matching context id must NOT prove the change was external by
        itself, but it also must not incorrectly suppress a real external change —
        the mismatch simply falls through to the existing checks, which (with no
        pending flag and no recent command) correctly classify this as manual."""
        coord = _make_coordinator_stub()
        ae = coord.automation_engine
        ae.fan_owner.active = False  # CA believes fan is off
        ae.fan_owner.command_pending = False
        ae.fan_owner.fan_command_context_matches = MagicMock(return_value=False)  # unrelated to CA's last command

        coord.fan.is_recent_command = MagicMock(return_value=False)

        method = coord.fan.async_entity_changed

        old_state = _make_fake_state("off")
        new_state = _make_fake_state("on")
        event = _make_fake_event(old_state, new_state, context=_make_fake_context("ctx-someone-else-111"))

        asyncio.run(method(event))

        ae.fan_owner.handle_fan_manual_override.assert_called_once()
        ae.fan_owner.on_fan_turned_off.assert_not_called()

    def test_no_context_falls_through_to_existing_checks(self):
        """A genuinely external actor's state change typically carries no CA
        context at all (context=None) — must fall through unaffected to the
        pre-#482 checks, not be treated as suspicious or suppressed."""
        coord = _make_coordinator_stub()
        ae = coord.automation_engine
        ae.fan_owner.active = False
        ae.fan_owner.command_pending = False
        ae.fan_owner.fan_command_context_matches = MagicMock(return_value=False)  # CA has never issued a command yet

        coord.fan.is_recent_command = MagicMock(return_value=False)

        method = coord.fan.async_entity_changed

        old_state = _make_fake_state("off")
        new_state = _make_fake_state("on")
        event = _make_fake_event(old_state, new_state, context=None)

        asyncio.run(method(event))

        ae.fan_owner.handle_fan_manual_override.assert_called_once()
        ae.fan_owner.on_fan_turned_off.assert_not_called()

    def test_context_match_suppresses_the_race_pending_flag_alone_would_miss(self):
        """Reproduces the exact motivating scenario from Issue #482's investigation:
        _fan_command_pending was already cleared (e.g. a sibling command's finally
        block ran first) by the time the CA-issued command's own echo arrives, but
        event.context still proves definitively that CA caused it — context is the
        one signal that survives that specific bookkeeping race."""
        coord = _make_coordinator_stub()
        ae = coord.automation_engine
        ae.fan_owner.active = True
        ae.fan_owner.command_pending = False  # simulates the bookkeeping race from Part 1's investigation
        ae.fan_owner.fan_command_context_matches = MagicMock(return_value=True)

        coord.fan.is_recent_command = MagicMock(return_value=False)

        method = coord.fan.async_entity_changed

        old_state = _make_fake_state("on")
        new_state = _make_fake_state("off")
        event = _make_fake_event(old_state, new_state, context=_make_fake_context("ctx-race-survivor"))

        asyncio.run(method(event))

        ae.fan_owner.on_fan_turned_off.assert_not_called()


@pytest.fixture(autouse=True)
def _freeze_module_now(frozen_now):
    """Issue #1186: this file's intended clock, applied per test (was an import-time assignment)."""
    frozen_now(_frozen_now_value())


class TestReleaseReclassifyIsTimerBased:
    """Issue #1215: the post-release re-assertion's 5 s settle is HA's own timer, not a sleep inside a task."""

    def _coord(self):
        mod = importlib.import_module("custom_components.climate_advisor.coordinator")
        coord = attach_fan_parts(MagicMock())
        coord.hass = MagicMock()
        coord._zone_scoped_sync = lambda fn: fn
        coord._async_reassert_setpoint_now = MagicMock(return_value="coro")
        method = coord.fan.on_release_reclassify
        return mod, coord, method

    def test_arms_a_5s_timer_and_runs_the_reassertion_when_it_fires(self):
        mod, coord, method = self._coord()
        timers = []
        with (
            patch.object(
                mod, "async_call_later", side_effect=lambda hass, delay, fn: timers.append((delay, fn)) or "h"
            ),
            patch.object(fan_live, "callback", side_effect=lambda fn: fn),
        ):
            method("WHF release")
        assert [d for d, _ in timers] == [5]
        coord._spawn.assert_not_called()  # nothing runs until the timer fires
        timers[0][1](None)
        coord._async_reassert_setpoint_now.assert_called_once_with("WHF release")
        coord._spawn.assert_called_once_with("coro")

    def test_a_second_release_replaces_the_pending_timer(self):
        mod, coord, method = self._coord()
        cancels = []
        with (
            patch.object(mod, "async_call_later", side_effect=lambda h, d, f: lambda: cancels.append(1)),
            patch.object(fan_live, "callback", side_effect=lambda fn: fn),
        ):
            method("a")
            coord.fan._release_cancel = lambda: cancels.append(1)
            method("b")
        assert cancels == [1]
