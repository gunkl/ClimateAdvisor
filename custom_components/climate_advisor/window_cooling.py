"""Window cooling (the economizer): on a hot day, open windows and cool outdoor air help the air conditioning.

It decides when that starts and ends and runs the fan for it through the fan's owner (``host.fan``). The thermostat's
band stays as it is.
"""

from __future__ import annotations

import contextlib
import logging
from typing import TYPE_CHECKING, Any, cast

from homeassistant.util import dt as dt_util

from . import i18n
from .classifier import DayClassification
from .comfort_periods import comfort_setting
from .const import (
    CONF_FAN_MODE,
    DEFAULT_COMFORT_COOL,
    ECONOMIZER_EVENING_END_HOUR,
    ECONOMIZER_EVENING_START_HOUR,
    ECONOMIZER_MORNING_END_HOUR,
    ECONOMIZER_MORNING_START_HOUR,
    ECONOMIZER_TEMP_DELTA,
    FAN_MODE_DISABLED,
)
from .hvac_command_result import HvacCommandResult
from .record_text import _R

if TYPE_CHECKING:
    from .automation import AutomationEngine
    from .economizer_fsm import EconomizerFsmInputs, EconomizerTransition
    from .fan_owner import FanOwner

from .economizer_lifecycle import (
    EconomizerLifecycleInputs,
    EconomizerLifecycleState,
    derive_economizer_lifecycle_state,
)
from .engine_inputs import (
    EngineFacts,
)
from .engine_part import EngineHost, EnginePart
from .fan_owner import (
    FanCommandResult,
    FanOwner,
)
from .nat_vent_gate import (
    fan_available_for_nat_vent,
)
from .temperature import (
    format_temp,
)

_LOGGER = logging.getLogger(__name__)


class WindowCoolingHost(EngineHost):
    """What window cooling may ask of the engine besides."""

    @property
    def current_classification(self) -> DayClassification | None:
        return self._engine._current_classification

    def decision_facts(self, facts: EngineFacts) -> contextlib.AbstractContextManager[None]:
        return self._engine.decision_facts(facts)

    @property
    def fan(self) -> FanOwner:
        return self._engine.fan_owner

    def humid_air_blocks_fan_start(self, *, starter: str) -> bool:
        return self._engine._humid_air_blocks_fan_start(starter=starter)

    def manual_change_protected(self) -> bool:
        return self._engine._manual_change_protected()

    def mode_change_context(self, reason: str) -> contextlib.AbstractContextManager[None]:
        return self._engine._mode_change_context(reason)

    @property
    def natural_vent_active(self) -> bool:
        return self._engine._natural_vent_active

    def note_deferred_to_protected_change(self) -> None:
        self._engine._note_deferred_to_protected_change()

    def outdoor_air_blocked(self) -> bool:
        return self._engine.outdoor_air_blocked()

    def report_outdoor_air_skip(self, starter: str) -> None:
        self._engine._report_outdoor_air_skip(starter)

    async def set_temperature_for_mode(
        self, c: DayClassification, *, reason: str | i18n.Msg
    ) -> HvacCommandResult | None:
        return await self._engine._set_temperature_for_mode(c, reason=reason)

    @property
    def temp_unit(self) -> str:
        return self._engine._temp_unit

    def tp(self, value_f: float | None, decimals: int) -> i18n.Temp:
        return self._engine._tp(value_f, decimals)


class WindowCooling(EnginePart):
    """Window cooling: its phase, and the fan it runs for it."""

    host: WindowCoolingHost

    def __init__(self, engine: AutomationEngine) -> None:
        super().__init__(engine)
        self.host = WindowCoolingHost(engine)
        # Economizer state (two-phase window cooling per Issue #27)
        # Phase "cool-down": AC runs to cool to set temp (outdoor air assists)
        # Phase "maintain": AC off, natural ventilation holds temp
        self.running: bool = False
        self.phase: str = "inactive"  # "inactive", "cool-down", "maintain"

    def decision_facts(self, facts: EngineFacts) -> contextlib.AbstractContextManager[None]:
        """The zone's facts for one call into this part (``engine_inputs.decide`` asks the object it calls)."""
        return self.host.decision_facts(facts)

    def restore(self, state: dict[str, Any]) -> None:
        self.running = state.get("economizer_active", False)
        self.phase = state.get("economizer_phase", "inactive")

    def to_state(self) -> dict[str, Any]:
        return {"economizer_active": self.running, "economizer_phase": self.phase}

    def end_for_stopped_fan(self, trigger: str, cause: str) -> None:
        """End an economizer session whose fan was stopped or recorded off by anything but the economizer (#1705).

        The one hook for every such path: ``fan_owner.deactivate()`` (a stop that went out or found the fan already off)
        and the flag-clear helpers (``fan_owner._clear_fan_flags_and_start_grace()``,
        ``fan_owner.clear_stale_fan_ownership()``, the RF-timer settle clear). The economizer acts only when its phase
        changes, so a session left recorded with no fan never restarts it. Recording it INACTIVE (through the
        economizer's own state writer) lets its next tick re-check the window and start the fan again if free cooling
        still applies. Session bookkeeping only: no command is sent. No-op with no session.

        No comfort restore runs here, unlike ``end()`` (#1208). That is safe only because the
        economizer never writes the HVAC mode or setpoint itself (the band stays armed, #264): if it ever does, this
        path must restore what it wrote, or ending a session this way would leave that write in place.
        """
        if not self.session_active:
            return
        _LOGGER.info(
            "Economizer session ended: its fan is off (cause=%s trigger=%s phase=%s) -- next tick re-checks",
            cause,
            trigger,
            self.phase,
        )
        self._apply_economizer_fsm_state(EconomizerLifecycleState.INACTIVE)

    @property
    def lifecycle_state(self) -> EconomizerLifecycleState:
        """Current economizer session state, derived from existing flags (Issue #746).

        Purely a computed view of ``running``/``phase``, so it
        cannot desync from the flags it reads. See ``economizer_lifecycle.py`` for the
        pure derivation.
        """
        return derive_economizer_lifecycle_state(
            EconomizerLifecycleInputs(
                economizer_active=self.running,
                economizer_phase=self.phase,
            )
        )

    @property
    def session_active(self) -> bool:
        """Whether an economizer session (cool-down or maintain) is running (Issue #1705, read-only view).

        The one accessor for this fact: every reader outside the economizer's own writers (the coordinator, the
        fan owner, bedtime, the HVAC-off fan assert, the #89 clear) uses it instead of ``running``.
        """
        return self.lifecycle_state is not EconomizerLifecycleState.INACTIVE

    def build_fsm_inputs(
        self,
        *,
        outdoor_temp: float,
        indoor_temp: float | None,
        windows_physically_open: bool,
        current_hour: int,
    ) -> EconomizerFsmInputs:
        """Build the FSM's input snapshot from current engine state + this call's
        parameters (Issue #746). Mirrors ``_build_nat_vent_fsm_inputs()``'s role."""
        from .economizer_fsm import EconomizerFsmInputs

        c = self.host.current_classification
        day_type = c.day_type if c else None

        if current_hour < 0:
            in_window = True
        else:
            in_window = (ECONOMIZER_MORNING_START_HOUR <= current_hour < ECONOMIZER_MORNING_END_HOUR) or (
                ECONOMIZER_EVENING_START_HOUR <= current_hour < ECONOMIZER_EVENING_END_HOUR
            )

        return EconomizerFsmInputs(
            day_type=day_type,
            natural_vent_active=bool(self.host.natural_vent_active),
            outdoor=outdoor_temp,
            indoor=indoor_temp,
            comfort_cool=float(comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL)),
            delta=float(self.host.config.get("economizer_temp_delta", ECONOMIZER_TEMP_DELTA)),
            windows_physically_open=windows_physically_open,
            in_window=in_window,
            aggressive_savings=bool(self.host.config.get("aggressive_savings", False)),
            now=dt_util.now(),
        )

    def _apply_economizer_fsm_state(self, state: EconomizerLifecycleState) -> None:
        """Write ``running``/``phase`` from an
        ``economizer_fsm.transition()`` result (Issue #746).

        Inverse of ``lifecycle_state``'s derivation — see
        ``economizer_lifecycle.py``'s ``derive_economizer_lifecycle_state()``. Since
        the two underlying flags are always set in lockstep in production (see that
        module's docstring), this is a straight, unconditional write — matches legacy
        setting both fields together on every real write site.
        """
        self.running = state != EconomizerLifecycleState.INACTIVE
        self.phase = state.value

    def _apply_economizer_fsm_state_after_activation(
        self, to_state: EconomizerLifecycleState, activation_result: FanCommandResult
    ) -> bool:
        """Apply an FSM decision computed BEFORE an ``await fan_owner.activate(...)``
        call, guarding against the same Issue #935 rate-limit race this mirrors on
        the nat-vent side (Issue #936).

        ``_check()`` computes ``result.to_state``
        (MAINTAIN or COOL_DOWN) from the FSM, then awaits ``fan_owner.activate(...)``
        — a real event-loop yield point — before this method used to be called.
        If the fan-ON command is rate-limited (Issue #641 deferred it up to 5
        minutes) or overridden by a concurrent manual action, applying the
        pre-await ``to_state`` anyway makes ``running``/
        ``phase`` claim ventilation is running when the fan was never
        actually told to turn on — and because ``_apply_economizer_fsm_state()``
        would already have written that ``to_state``, the FSM's own
        ``current_state`` on the next tick reads back as matching ``result.to_state``
        again, so ``result.changed`` comes back ``False`` and ``fan_owner.activate()``
        is never retried. This is the direct mirror of Issue #935's
        ``_apply_nat_vent_fsm_state_after_activation()`` fix, same fallback
        direction: on entry, applying INACTIVE here is what lets the FSM's own
        eligibility re-check naturally retry activation on its own next cycle.

        Issue #1205 (the start-side mirror of #935/#936 for ``SUPPRESSED``): a refused start
        (the occupant's fan-off hold, a sealed house, the HVAC-fan restriction, a fan switch
        that ignored CA's command) leaves the fan off, so recording MAINTAIN/COOL_DOWN would
        claim ventilation is running while the fan is not -- and, as above, ``result.changed``
        would then be False on every later tick, so the economizer would never start the fan
        once the refusal ended. ``SUPPRESSED`` is applied as INACTIVE for every cause: none of
        them runs a fan, and ``running`` only means "this fan run is the
        economizer's" (``_fan_owner()``), so there is nothing for it to claim.

        Every other ``FanCommandResult`` (``EXECUTED``, ``ALREADY_IN_STATE``, ``DISABLED``)
        means no override intervened mid-await and no command was deferred, so the pre-await
        ``to_state`` is still correct to apply.

        Returns True when ``to_state`` was applied, False when INACTIVE was applied instead.
        """
        if activation_result in (
            FanCommandResult.OVERRIDDEN,
            FanCommandResult.RATE_LIMITED_NEW,
            FanCommandResult.RATE_LIMITED_DUP,
            FanCommandResult.SUPPRESSED,
            FanCommandResult.DRY_RUN,  # Issue #1304: observe-only sent nothing, so no economizer session
        ):
            # Same WARNING(anomaly)/INFO(fresh)/DEBUG(repeat) split as
            # _apply_nat_vent_fsm_state_after_activation() (#935) and
            # _end_nat_vent_session() (#931) — RATE_LIMITED_NEW/DUP is routine
            # anti-cycling behavior that can repeat every tick for up to 5
            # minutes, while OVERRIDDEN is a genuine anomaly worth a WARNING.
            if activation_result is FanCommandResult.OVERRIDDEN:
                _log = _LOGGER.warning
            elif activation_result is FanCommandResult.RATE_LIMITED_NEW:
                _log = _LOGGER.info
            else:
                # RATE_LIMITED_DUP, DRY_RUN (Issue #1304), and SUPPRESSED (Issue #1205): the refusal itself was
                # already logged by fan_owner.activate() (once per hold per caller for the fan-off hold), so a per-tick
                # retry stays quiet.
                _log = _LOGGER.debug
            _log(
                "Economizer stays inactive: fan start not applied, retrying next tick result=%s skipped_state=%s",
                activation_result.name,
                to_state,
            )
            self._apply_economizer_fsm_state(EconomizerLifecycleState.INACTIVE)
            return False
        self._apply_economizer_fsm_state(to_state)
        return True

    async def _check(
        self,
        outdoor_temp: float,
        indoor_temp: float | None,
        windows_physically_open: bool,
        current_hour: int,
    ) -> bool:
        """Sole implementation of ``check()`` (Issue #757,
        strangler-fig graduation Phase 6 Step 1 — the legacy two-phase branch was
        removed once ``_economizer_fsm_authoritative`` had been permanently True in
        production for weeks with zero corpus divergence, per Issue #746/Phase 5).

        Computes the decision via ``economizer_fsm.transition()``, then applies
        the side effects (fan activate/deactivate, HVAC resume, logging).
        """
        from .economizer_fsm import EconomizerFsmEvent, EconomizerFsmEventKind
        from .economizer_fsm import transition as _economizer_fsm_transition

        unit = self.host.temp_unit
        comfort_cool = comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL)
        aggressive_savings = self.host.config.get("aggressive_savings", False)

        inputs = self.build_fsm_inputs(
            outdoor_temp=outdoor_temp,
            indoor_temp=indoor_temp,
            windows_physically_open=windows_physically_open,
            current_hour=current_hour,
        )
        current_state = self.lifecycle_state
        event = EconomizerFsmEvent(kind=EconomizerFsmEventKind.TICK, inputs=inputs)
        result: EconomizerTransition = _economizer_fsm_transition(current_state, event)

        # Same direction-rejected debug log production emits before its eligibility
        # check — only ever populated once the gate has actually been reached (not
        # on the not-hot-day short-circuit), same reachability as legacy.
        if result.direction_ok is False:
            _LOGGER.debug(
                "Economizer gate: direction rejected — outdoor %.1f°F >= indoor %.1f°F"
                " (free-cooling direction required)",
                outdoor_temp,
                indoor_temp if indoor_temp is not None else 0.0,
            )

        # Nat-vent-active short-circuit: return False without touching state at all —
        # the same asymmetry legacy's own `if self._natural_vent_active: return False`
        # branch preserves (deliberately NOT deactivating even if already active).
        if result.deferred:
            return False

        if self.host.outdoor_air_blocked():
            # Issue #1867 (owner decision): no window cooling while the "Outdoor air not suitable" entity is on, with
            # or without a fan. A running session Climate Advisor started is ended (the turn-on edge does it at once,
            # this tick is the backstop); none is started (the open window pauses HVAC like any other).
            if current_state != EconomizerLifecycleState.INACTIVE:
                await self.end(outdoor_temp, reason=_R("reason_outdoor_air_fan_stop"))
            elif result.to_state != EconomizerLifecycleState.INACTIVE:
                self.host.report_outdoor_air_skip("economizer")
                self._apply_economizer_fsm_state(EconomizerLifecycleState.INACTIVE)
            return False

        if result.to_state == EconomizerLifecycleState.INACTIVE:
            if result.changed:
                await self.end(outdoor_temp)
            return False

        if not result.changed:
            return True

        if (
            current_state == EconomizerLifecycleState.INACTIVE
            and fan_available_for_nat_vent(str(self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)))
            and self.host.humid_air_blocks_fan_start(starter="economizer")
        ):
            # Issue #1691 (#1507 H1): no economizer fan START into humid outdoor air (an active economizer moving
            # between cool-down and maintain keeps its running fan: D4 start-only, and applying INACTIVE there would
            # leave the fan running with no economizer session to stop it). A house with no fan keeps its window-cooling
            # AC run (no fan, no air pulled in: review A1). The economizer stays inactive (the open window pauses HVAC
            # like any other); the guard is asked again on the next tick.
            self._apply_economizer_fsm_state(EconomizerLifecycleState.INACTIVE)
            return False

        if result.to_state == EconomizerLifecycleState.MAINTAIN:
            activation_result = await self.host.fan.activate(reason=_R("reason_economizer_maintain"))
            if not self._apply_economizer_fsm_state_after_activation(result.to_state, activation_result):
                return True  # the FSM did decide to engage; the fan start was not applied
            if aggressive_savings:
                _LOGGER.info(
                    "Economizer (savings): ventilation only, outdoor=%s, band stays armed",
                    format_temp(outdoor_temp, unit),
                )
            else:
                _LOGGER.info(
                    "Economizer phase=maintain: indoor=%s, band armed, ventilation holding",
                    format_temp(indoor_temp if indoor_temp is not None else 0, unit),
                )
        else:  # COOL_DOWN
            activation_result = await self.host.fan.activate(
                reason=_R(
                    "reason_economizer_cool_down",
                    indoor=self.host.tp(indoor_temp, 0),
                    comfort=self.host.tp(comfort_cool, 0),
                    outdoor=self.host.tp(outdoor_temp, 0),
                )
            )
            if not self._apply_economizer_fsm_state_after_activation(result.to_state, activation_result):
                return True  # the FSM did decide to engage; the fan start was not applied
            _LOGGER.info(
                "Economizer phase=cool-down: indoor=%s, outdoor=%s — band holds comfort_cool=%s, fan assists",
                format_temp(cast(float, indoor_temp), unit),  # cool-down is only chosen with a known indoor reading
                format_temp(outdoor_temp, unit),
                format_temp(comfort_cool, unit),
            )

        return True

    async def check(
        self,
        outdoor_temp: float,
        indoor_temp: float | None,
        windows_physically_open: bool,
        current_hour: int = -1,
    ) -> bool:
        """Two-phase window cooling strategy (Issue #27).

        Phase 1 — cool-down: When windows are open and outdoor temp has dropped
        near comfort, run AC to cool to set temp. Outdoor air assists, making
        AC more efficient.

        Phase 2 — maintain: Once indoor reaches comfort (or below), pause AC
        and let natural ventilation hold the temperature.

        Time-bounded to morning (6-9 AM) and evening (5 PM - midnight) hours.
        Respects aggressive_savings: when True, skip AC assist and rely on
        ventilation only.

        Returns True if economizer is active (either phase), False otherwise.

        Issue #757 (strangler-fig graduation Phase 6 Step 1): the legacy two-phase
        body that used to live here was removed once ``_economizer_fsm_authoritative``
        had been permanently True in production for weeks with zero corpus divergence
        (Issue #746/Phase 5). This now always delegates to the FSM-based
        ``_check()`` — same logging, same events, same
        fan/HVAC writes.
        """
        return await self._check(outdoor_temp, indoor_temp, windows_physically_open, current_hour)

    async def end(self, outdoor_temp: float, *, reason: str | i18n.Msg | None = None) -> None:
        """Deactivate economizer and resume normal AC operation.

        Issue #936: mirrors ``_end_nat_vent_session()``'s (#931) gating pattern —
        only clear ``running``/``phase`` once the paired
        fan-off command actually ran. ``RATE_LIMITED_NEW``/``RATE_LIMITED_DUP``
        mean the Issue #641 rate limiter deferred the real command (by up to 5
        minutes) instead of issuing it now; clearing the flags anyway would leave
        a physically-running fan with nothing left to retry stopping it, since
        ``_check()`` derives ``current_state`` from
        these same flags on its next tick. The HVAC-resume block below stays
        unconditional regardless of the fan result — same as ``_exit_nat_vent()``'s
        own sensors-closed branch, which always resumes HVAC independent of the
        fan command's outcome; only the session bookkeeping flags are gated.
        """
        unit = self.host.temp_unit
        c = self.host.current_classification
        result = await self.host.fan.deactivate(
            reason=reason if reason is not None else _R("reason_economizer_off_fan"), ends_economizer=False
        )
        if result is FanCommandResult.DRY_RUN:
            # Issue #1304: observe-only sent no stop -- the fan runs on, so its economizer session stays recorded.
            _LOGGER.debug("Economizer session kept — fan-off not sent (observe-only)")
        elif result in (FanCommandResult.RATE_LIMITED_NEW, FanCommandResult.RATE_LIMITED_DUP):
            # Same INFO(fresh)/DEBUG(repeat) split as _end_nat_vent_session() (#931)
            # and _apply_nat_vent_fsm_state_after_activation() (#935) — this can repeat
            # every tick for up to 5 minutes and must not be per-tick log noise.
            _log = _LOGGER.debug if result is FanCommandResult.RATE_LIMITED_DUP else _LOGGER.info
            _log(
                "Economizer session preserved — fan-off command deferred: result=%s retry=next_tick",
                result.name,
            )
        else:
            self.running = False
            self.phase = "inactive"
        # Issue #1208: no ``hvac_mode == "cool"`` gate. The economizer ends on a hot day (label "cool") AND when the
        # day is reclassified warm/mild (label "off", band still armed); the latter used to leave the thermostat as
        # the economizer left it. The restore resolves the family from the armed band.
        if c and self.host.manual_change_protected():
            self.host.note_deferred_to_protected_change()
        elif c:
            # Issue #1066 (F4): no blind _set_hvac_mode("cool") first -- the selector call below
            # writes mode + setpoint (and may legitimately arm heat if the floor needs defending).
            with self.host.mode_change_context("restore"):
                await self.host.set_temperature_for_mode(
                    c,
                    reason=_R("reason_economizer_off_restoring"),
                )
        _LOGGER.info("Economizer deactivated: outdoor=%s", format_temp(outdoor_temp, unit))
