"""Tests for Issue #706 (Bug D, Bug F, closes #688): nat-vent FSM override/grace
awareness in real production wiring.

Occupant-first framing: without these fixes, a manual fan override (e.g. an
RF remote or a physical switch) could be silently overridden by Climate
Advisor's own decision machinery — the dashboard/automation state would claim
free cooling is running while the actual fan command was rejected, or a
just-started manual override could be clobbered by a stale decision computed
a moment earlier. These tests confirm the real ``AutomationEngine`` methods
(not a re-implementation) now keep decided state and actual hardware/override
reality in agreement.

- Bug D: ``_build_nat_vent_fsm_inputs()`` (the real production builder used by
  all 5 real call sites) previously left ``override_active``/``grace_active``
  at their dataclass default (``False``) always — only
  ``coordinator._evaluate_nat_vent_fsm()``'s shadow/diagnostic construction
  passed real values. Fixed by reading ``self._fan_override_active or
  self._manual_override_active`` and ``self._grace_active`` live.
- Bug F: 5 production call sites compute an FSM decision, then
  ``await self._activate_fan(...)`` (a real yield point) under
  ``_decision_lock``, then apply the pre-await decision. A manual override
  arriving during that await (via the NOT lock-protected
  ``handle_fan_manual_override()``/``fan.async_entity_changed()``) is
  recorded correctly by override/grace, but the resumed decision then
  silently overwrote it. Fixed via
  ``_apply_nat_vent_fsm_state_after_activation()``, which checks
  ``_activate_fan()``'s return value and applies ``INACTIVE`` instead of the
  stale decision when it returns ``FanCommandResult.OVERRIDDEN``.
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock

from custom_components.climate_advisor.automation import AutomationEngine, FanCommandResult
from custom_components.climate_advisor.const import CONF_FAN_MODE, FAN_MODE_WHOLE_HOUSE

_NOW = datetime(2026, 7, 15, 14, 0, 0)
import pytest  # noqa: E402


def _frozen_now_value():
    return _NOW


def _make_engine(
    *,
    comfort_heat: float = 68.0,
    comfort_cool: float = 74.0,
    nat_vent_delta: float = 3.0,
    hysteresis: float = 1.0,
    indoor_f: float | None = None,
    fan_mode: str = FAN_MODE_WHOLE_HOUSE,
    authoritative: bool = True,
) -> AutomationEngine:
    """Create a real AutomationEngine with mocked HA dependencies. Same pattern
    as tests/test_nat_vent_fsm_phase2b_wiring.py's _make_engine()."""
    hass = MagicMock()
    hass.services = MagicMock()
    hass.services.async_call = AsyncMock()

    def _consume_coroutine(coro):
        coro.close()

    hass.async_create_task = MagicMock(side_effect=_consume_coroutine)

    climate_state = MagicMock()
    climate_state.state = "off"
    climate_state.attributes = {} if indoor_f is None else {"current_temperature": indoor_f}
    hass.states = MagicMock()
    hass.states.get = MagicMock(return_value=climate_state)

    config = {
        "comfort_heat": comfort_heat,
        "comfort_cool": comfort_cool,
        "setback_heat": 60,
        "setback_cool": 80,
        "natural_vent_delta": nat_vent_delta,
        "nat_vent_hysteresis_f": hysteresis,
        "notify_service": "notify.notify",
        CONF_FAN_MODE: fan_mode,
    }

    engine = AutomationEngine(
        hass=hass,
        climate_entity="climate.thermostat",
        weather_entity="weather.forecast_home",
        door_window_sensors=["binary_sensor.front_door"],
        notify_service="notify.notify",
        config=config,
    )
    engine._natvent_fsm_authoritative = authoritative
    return engine


# ---------------------------------------------------------------------------
# (a) Production NatVentFsmInputs build reflects real override/grace state.
# ---------------------------------------------------------------------------


class TestBugDInputsReflectRealState:
    """_build_nat_vent_fsm_inputs() is the real production builder (used by all
    5 real call sites, distinct from coordinator.py's shadow-diagnostic
    construction) -- it must reflect live override/grace flags, not the
    dataclass default of False."""

    def test_override_active_true_when_fan_override_active(self) -> None:
        engine = _make_engine()
        engine.fan_owner.override_active = True
        engine._manual_override_active = False
        engine._grace_active = False
        inputs = engine.natural_vent.build_nat_vent_fsm_inputs(now=_NOW, indoor=72.0, outdoor=65.0)
        assert inputs.override_active is True

    def test_override_active_true_when_manual_override_active(self) -> None:
        engine = _make_engine()
        engine.fan_owner.override_active = False
        engine._manual_override_active = True
        engine._grace_active = False
        inputs = engine.natural_vent.build_nat_vent_fsm_inputs(now=_NOW, indoor=72.0, outdoor=65.0)
        assert inputs.override_active is True

    def test_override_active_false_when_no_override(self) -> None:
        engine = _make_engine()
        engine.fan_owner.override_active = False
        engine._manual_override_active = False
        engine._grace_active = False
        inputs = engine.natural_vent.build_nat_vent_fsm_inputs(now=_NOW, indoor=72.0, outdoor=65.0)
        assert inputs.override_active is False

    def test_grace_active_reflects_live_flag(self) -> None:
        engine = _make_engine()
        engine.fan_owner.override_active = False
        engine._manual_override_active = False
        engine._grace_active = True
        inputs = engine.natural_vent.build_nat_vent_fsm_inputs(now=_NOW, indoor=72.0, outdoor=65.0)
        assert inputs.grace_active is True

        engine._grace_active = False
        inputs = engine.natural_vent.build_nat_vent_fsm_inputs(now=_NOW, indoor=72.0, outdoor=65.0)
        assert inputs.grace_active is False

    def test_all_6_real_call_sites_use_this_shared_builder(self) -> None:
        """Guards against a future call site bypassing _build_nat_vent_fsm_inputs()
        and reconstructing NatVentFsmInputs by hand (which would silently
        reintroduce Bug D at that one site).

        Count is 3: Issue #1142 folded the four START sites (window-open handler,
        grace-expiry re-check, idle-open re-entry, paused-by-door reactivation) into ONE
        ``_nat_vent_start_decision()`` helper that calls this builder once; the two other
        callers are the soft-start escalation tick and startup adoption. Every start
        site still reaches the builder, through the helper. Issue #1940 adds the fourth:
        the Whole-house fan recommended signal asks a live session's own tick through it
        (``whole_house_fan_signal_facts``; read-only, decides nothing)."""
        import inspect

        from custom_components.climate_advisor import fan_owner, natural_ventilation

        src = inspect.getsource(natural_ventilation)
        assert src.count("self.build_nat_vent_fsm_inputs(") == 3
        # startup adoption lives with the fan's owner and asks its host, which forwards to the shared builder
        assert inspect.getsource(fan_owner).count("self.host.build_nat_vent_fsm_inputs(") == 1
        assert inspect.getsource(fan_owner).count("self._engine.natural_vent.build_nat_vent_fsm_inputs(") == 1


# ---------------------------------------------------------------------------
# (b) State-desync scenario: override already active before the decision.
# ---------------------------------------------------------------------------


class TestStateDesyncWithPreExistingOverride:
    """When a manual override is ALREADY active before a nat-vent decision is
    made, the FSM must never mark _natural_vent_active True -- both because
    Bug D now feeds override_active=True into the decision itself (so the
    entry gate is never entered, and _activate_fan() is never even called),
    and because Bug F's post-activation guard is a backstop if it were."""

    def test_handle_door_window_open_skips_activation_when_override_active(self) -> None:
        engine = _make_engine(indoor_f=72.0)
        engine._last_outdoor_temp = 60.0  # would activate easily if override were ignored
        engine.fan_owner.override_active = True
        # If Bug D were unfixed, the entry gate would clear (override_active
        # defaults to False in the FSM inputs) and _activate_fan() WOULD be
        # called. Track calls to prove it never fires.
        engine.fan_owner.activate = AsyncMock(return_value=FanCommandResult.EXECUTED)
        asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))
        engine.fan_owner.activate.assert_not_awaited()
        assert engine.natural_vent.active is False

    def test_handle_door_window_open_skips_activation_when_grace_active(self) -> None:
        """Issue #757 Phase 6 Step 5 correction: this test's original scenario
        (outdoor=60.0, well below the ~77°F threshold) was itself
        temperature-favorable for nat-vent — under Fix 2 (#249,
        handle_door_window_open()'s deliberate grace-period bypass when outdoor
        is cool enough, see tests/test_window_hvac_interaction.py's
        TestGraceNatVentBypass), activation SHOULD proceed despite grace in
        that scenario. Legacy (the pre-Step-5 default, since this test's
        sibling override test doesn't set the flag) correctly implemented Fix
        2; the FSM-authoritative path (this test forces authoritative=True) did
        not — _build_nat_vent_fsm_inputs() had no way for this specific caller
        to signal "grace's blocking question was already resolved favorably by
        my own pre-check," so _grace_blocks_natvent() re-blocked using its own,
        unrelated overheat-exception rule. No single pre-#757 test ever
        exercised both the legacy and FSM paths under this same scenario, so
        the divergence went uncaught — live in production since the FSM path
        went authoritative. Fixed in automation.py's handle_door_window_open()
        (grace_active=False override at its FSM dispatch call, once its own
        temperature-only pre-check already fell through favorably).

        This test now covers the genuinely-still-blocked case instead: outdoor
        ABOVE indoor, so Fix 2's own pre-check gate fails on temperature alone
        (the early return at handle_door_window_open()'s grace block fires
        before ever reaching the FSM dispatch this class is about) — grace
        correctly blocks activation when nothing else justifies overriding it.
        """
        engine = _make_engine(indoor_f=72.0)  # indoor < comfort_cool -> no #134 exception
        engine._last_outdoor_temp = 75.0  # outdoor > indoor -> Fix 2's own gate fails too
        engine._grace_active = True
        engine.fan_owner.activate = AsyncMock(return_value=FanCommandResult.EXECUTED)
        asyncio.run(engine.handle_door_window_open("binary_sensor.front_door"))
        engine.fan_owner.activate.assert_not_awaited()
        assert engine.natural_vent.active is False


# ---------------------------------------------------------------------------
# (c) Bug F race: override arrives DURING the await window.
# ---------------------------------------------------------------------------


class TestBugFRaceDuringActivation:
    """The FSM decision is computed BEFORE `await self._activate_fan(...)`.
    _activate_fan() returning FanCommandResult.OVERRIDDEN is the definitive
    signal a real override intervened during that await -- the pre-await
    decision must not be applied in that case."""

    def _arm_idle_open(self, engine: AutomationEngine, *, outdoor: float) -> None:
        engine._paused_by_door = False
        engine.natural_vent.active = False
        engine.natural_vent.soft_start = False
        engine._grace_active = False
        engine.fan_owner.override_active = False
        engine._sensor_check_callback = lambda: True
        engine._last_outdoor_temp = outdoor
        engine.hass.states.get.return_value.state = "off"

    def test_idle_open_reentry_does_not_clobber_override_that_arrives_mid_activation(self) -> None:
        engine = _make_engine(comfort_heat=68.0, comfort_cool=74.0, indoor_f=72.0)
        self._arm_idle_open(engine, outdoor=68.0)  # favorable -> FSM decides ACTIVE_FULL_GATE

        async def _activate_fan_races_override(*, reason: str, emit_event: bool = True) -> FanCommandResult:
            # Simulates handle_fan_manual_override() winning the race during this
            # await window: a real override starts and the fan command it
            # protects is rejected.
            engine.fan_owner.override_active = True
            engine._grace_active = True
            return FanCommandResult.OVERRIDDEN

        engine.fan_owner.activate = AsyncMock(side_effect=_activate_fan_races_override)
        asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        assert engine.natural_vent.active is False, (
            "the pre-await ACTIVE_FULL_GATE decision must not be applied once "
            "_activate_fan() reports the command was overridden mid-activation"
        )

    def test_paused_reactivation_does_not_clobber_override_that_arrives_mid_activation(self) -> None:
        engine = _make_engine(comfort_heat=68.0, comfort_cool=74.0, indoor_f=72.0)
        engine._paused_by_door = True
        engine._paused_with_hvac_already_off = False
        engine.natural_vent.active = False
        engine.natural_vent.soft_start = False
        engine._last_outdoor_temp = 68.0
        engine.natural_vent.outdoor_exit_time = None
        engine.fan_owner.override_active = False
        engine._grace_active = False

        async def _activate_fan_races_override(*, reason: str, emit_event: bool = True) -> FanCommandResult:
            engine.fan_owner.override_active = True
            return FanCommandResult.OVERRIDDEN

        engine.fan_owner.activate = AsyncMock(side_effect=_activate_fan_races_override)
        asyncio.run(engine.natural_vent.check_natural_vent_conditions())

        assert engine.natural_vent.active is False, (
            "reactivation-while-paused must not apply its pre-await decision once "
            "the activation was actually overridden"
        )

    def test_idle_open_reentry_applies_decision_normally_when_no_race(self) -> None:
        """Control: without any override intervening, the pre-await decision is
        still applied exactly as before -- proves the guard doesn't suppress the
        normal case."""
        engine = _make_engine(comfort_heat=68.0, comfort_cool=74.0, indoor_f=72.0)
        self._arm_idle_open(engine, outdoor=68.0)
        asyncio.run(engine.natural_vent.check_natural_vent_conditions())
        assert engine.natural_vent.active is True


# ---------------------------------------------------------------------------
# (d) Issue #134 overheat-during-grace exception at the engine level.
# ---------------------------------------------------------------------------


class TestOverheatDuringGraceIntegration:
    """Complements the pure-function coverage in test_nat_vent_fsm.py's
    TestGraceOverheatException with an engine-level check: with Bug D now
    wiring grace_active=True into the real decision, nat-vent must still
    engage during grace when indoor genuinely exceeds comfort_cool, and must
    stay inactive during grace otherwise."""

    def test_grace_active_and_overheating_still_engages(self) -> None:
        engine = _make_engine(comfort_heat=68.0, comfort_cool=74.0, indoor_f=78.0)
        engine._paused_by_door = False
        engine.natural_vent.active = False
        engine.natural_vent.soft_start = False
        engine._grace_active = True
        engine.fan_owner.override_active = False
        engine._last_outdoor_temp = 65.0
        asyncio.run(engine.natural_vent.check_natural_vent_conditions())
        assert engine.natural_vent.active is True

    def test_grace_active_and_not_overheating_stays_inactive(self) -> None:
        engine = _make_engine(comfort_heat=68.0, comfort_cool=74.0, indoor_f=70.0)
        engine._paused_by_door = False
        engine.natural_vent.active = False
        engine.natural_vent.soft_start = False
        engine._grace_active = True
        engine.fan_owner.override_active = False
        engine._last_outdoor_temp = 65.0
        asyncio.run(engine.natural_vent.check_natural_vent_conditions())
        assert engine.natural_vent.active is False


@pytest.fixture(autouse=True)
def _freeze_module_now(frozen_now):
    """Issue #1186: this file's intended clock, applied per test (was an import-time assignment)."""
    frozen_now(_frozen_now_value())
