"""No whole-house fan while the house is sealed or the thermostat heats or cools: the check, the stop and its release.

The only writer of the stop episode and of the pending release. It stops the fan through its owner (``host.fan``).
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from . import i18n
from .const import (
    CONF_FAN_MODE,
    FAN_MODE_BOTH,
    FAN_MODE_DISABLED,
    FAN_MODE_WHOLE_HOUSE,
)
from .record_text import _R

if TYPE_CHECKING:
    from .automation import AutomationEngine
    from .fan_owner import FanOwner

from .engine_inputs import (
    EngineFacts,
)
from .engine_part import EngineHost, EnginePart
from .fan_owner import (
    FanCommandResult,
    FanOwner,
)
from .record_text import MsgText, msg_text
from .time_utils import seconds_since
from .whf_safety_decision import (
    WHF_ACTIVE_HVAC_MODES,
    WHF_RESTORE_QUIET_S,
    WHF_STOP_GIVEUP_HOLD_S,
    WHF_STOP_MAX_RETRIES,
    WHF_STOP_VERIFY_S,
    SensorReading,
    WhfSafetyAction,
    WhfSafetyDecision,
    WhfSafetyInputs,
    WhfSafetySnapshot,
    decide_whf_safety,
    house_is_sealed,
)

_LOGGER = logging.getLogger(__name__)


class WhfSafetyEnforcerHost(EngineHost):
    """What the safety check may ask of the engine besides."""

    def any_monitored_sensor_holding_open(self) -> bool:
        return self._engine._any_monitored_sensor_holding_open()

    def any_monitored_sensor_open(self) -> bool:
        return self._engine._any_monitored_sensor_open()

    def decision_facts(self, facts: EngineFacts) -> contextlib.AbstractContextManager[None]:
        return self._engine.decision_facts(facts)

    def decision_pass(self, method_name: str) -> contextlib.AbstractAsyncContextManager[None]:
        return self._engine._decision_pass(method_name)

    @property
    def emit_event(self) -> Any | None:
        return self._engine._emit_event_callback

    def end_grace_left_protecting_nothing(self, reason: str) -> None:
        self._engine._end_grace_left_protecting_nothing(reason)

    def end_nat_vent_session(self, result: FanCommandResult) -> bool:
        return self._engine._end_nat_vent_session(result)

    @property
    def fan(self) -> FanOwner:
        return self._engine.fan_owner

    @property
    def fireplace_lock(self) -> bool:
        return getattr(self._engine, "_fireplace_lock", False) is True

    def forget_occupant_hvac_on(self) -> None:
        self._engine.forget_occupant_hvac_on()

    @property
    def last_commanded_hvac_mode(self) -> str | None:
        return self._engine._last_commanded_hvac_mode

    @property
    def last_commanded_hvac_time(self) -> datetime | None:
        return self._engine._last_commanded_hvac_time

    @property
    def natural_vent_active(self) -> bool:
        return self._engine._natural_vent_active

    async def notify(
        self, message: str | i18n.Msg, title: str | i18n.Msg, notification_type: str, *, observe_only_ok: bool = False
    ) -> None:
        await self._engine._notify(message, title, notification_type, observe_only_ok=observe_only_ok)

    @property
    def occupant_hvac_on_at(self) -> datetime | None:
        return self._engine._occupant_hvac_on_at

    def recent_duplicate(self, key: str, signature: tuple[Any, ...], *, window_seconds: float | None) -> bool:
        return self._engine._recent_duplicate(key, signature, window_seconds=window_seconds)

    @property
    def reclassify(self) -> Callable[..., None] | None:
        return self._engine._reclassify_callback

    def record_action(self, action: str | i18n.Msg, reason: str | i18n.Msg) -> None:
        self._engine._record_action(action, reason)

    @property
    def role(self) -> str:
        return self._engine.role

    @property
    def sensor_check(self) -> Any | None:
        return self._engine._sensor_check_callback

    def spawn_whf_task(self, coro: Any) -> Any:
        return self._engine._spawn_whf_task(coro)

    def zone_guard_state(self) -> Any:
        return self._engine.zone_guard_state()


class WhfSafetyEnforcer(EnginePart):
    """The whole-house fan's safety check: when it runs, what it stops, and when heating and cooling may come back."""

    host: WhfSafetyEnforcerHost

    def __init__(self, engine: AutomationEngine) -> None:
        super().__init__(engine)
        self.host = WhfSafetyEnforcerHost(engine)
        self.snapshot_source: Any | None = None
        self._whf_safety_queued: bool = False
        self._whf_safety_retry_cancel: Any | None = None
        self._whf_safety_verify_cancel: Any | None = None
        self._whf_safety_quiet_cancel: Any | None = None  # Issue #1215: re-asks the HVAC restore after its quiet window
        self._whf_safety_last_stop_at: datetime | None = None
        self._whf_safety_seen_off_since_stop: bool = True
        # Issue #1176: a sealed-house stop's HVAC restore waits for the fan to read physically off.
        self.restore_pending: bool = False
        self._whf_restore_verify_passed: bool = False
        self.stop_attempts: int = 0  # stop commands sent in the current episode (reset when the fan reads off)
        self.stop_gave_up_at: datetime | None = None
        self._whf_stop_failure_alerted: bool = False
        # when the fan was first seen physically off since a stop (restore quiet)
        self._whf_off_seen_at: datetime | None = None
        self._whf_safety_unenforceable_logged: bool = False
        self._whf_safety_observe_logged: bool = False
        self._whf_observe_notified: bool = False
        self._whf_observe_rule2_notified: bool = False  # Issue #1288: observe-only rule-2 notice sent for this overlap
        self._whf_restore_for_fireplace = False  # Issue #1545: the pending gated release follows a fireplace stop

    def decision_facts(self, facts: EngineFacts) -> contextlib.AbstractContextManager[None]:
        """The zone's facts for one call into this part (``engine_inputs.decide`` asks the object it calls)."""
        return self.host.decision_facts(facts)

    def wire(self, *, snapshot_source: Callable[[], WhfSafetySnapshot] | None) -> None:
        """The coordinator's reading of the doors, windows and presses (None: the engine's own signals)."""
        self.snapshot_source = snapshot_source

    # ── WHF safety enforcer (Issue #1144) ──────────────────────────────────────────────────────
    # Owner rules: (1) the whole-house fan never runs on a sealed house -- off within 30 s even under a
    # manual or RF override; (2) WHF and HVAC are mutually exclusive, the occupant's newest action wins.
    # The decision is the pure whf_safety_decision.decide_whf_safety() over ground truth; this class is
    # its shell. It replaces _enforce_sealed_house_whf_guard() (event-driven only: a fan switched on
    # while the house was already sealed fired none of its three triggers), the hand-written restart copy
    # in fan_owner._reconcile_locked(), and the fan-stopping half of the override-conflict stand-down.

    def start_blocked_by_sealed_house(self) -> bool:
        """Rule 1 entry gate: True when Climate Advisor must not START the whole-house fan.

        The same ``house_is_sealed`` definition the stop decision uses (at least one sensor configured, none
        open; an unreadable one counts open for 60 s). Zero configured sensors: never blocks.
        """
        return house_is_sealed(self._whf_safety_snapshot().sensors)

    def physically_running(self) -> bool:
        """Whether the whole-house fan is physically running, for a safety stop's idempotency check.

        Ground truth when readable; when it is not (command-only install, unavailable entity) the
        override flag is the best remaining evidence. ``fan_owner.active`` is deliberately NOT consulted:
        a safety stop exists to catch the fan CA does not own.
        """
        # Issue #1215: inside the convergence window of Climate Advisor's own stop the lagging reading still says
        # "on". That is the stop working, not a fan to stop again (a second command here restarted the fan).
        if self.stop_in_flight() is not None:
            return False
        cb = self.host.fan.physical_state
        if cb is not None:
            physical = cb()
            if physical is not None:
                return physical is True
        return bool(self.host.fan.override_active)

    def restore_deferred(self) -> bool:
        """True while a WHF stop's HVAC restore belongs to the ONE gated release (Issue #1215, Rule 2).

        Every HVAC restore after a whole-house-fan stop must go through ``_complete_whf_safety_release``: while a
        sealed-house stop's release is pending, or the house is sealed and the fan still reads physically on, no
        other path (the untracked-fan reconcile, a nat-vent exit, a deferred closed-window exit) may write the
        pre-fan mode back or release the suppression. Otherwise a fan that cannot be stopped runs beside a restored
        AC (CRITICAL ac_whf_mutex). The gated release itself clears ``restore_pending`` first and runs only
        once the fan reads physically off, so it is never blocked by this.
        """
        fan_mode = self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        if fan_mode not in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
            return False
        if self.restore_pending:
            return True
        return self.host.fan.fan_physically_on_for_release() and self.start_blocked_by_sealed_house()

    def stop_in_flight(self) -> float | None:
        """Seconds since Climate Advisor's own WHF stop while it is still converging, else None (Issue #1215)."""
        return self.host.fan.whf_command_in_flight("off")

    def _note_whf_fan_read_off(self) -> None:
        """The fan reads physically off: the stop episode (attempts, give-up, failure report) is over (Issue #1215)."""
        self._whf_safety_seen_off_since_stop = True
        self.stop_attempts = 0
        self.stop_gave_up_at = None
        self._whf_stop_failure_alerted = False

    def reset_stop_episode(self) -> None:
        """End the stop episode: attempts, give-up hold and failure report start fresh (Issue #1215)."""
        self.stop_attempts = 0
        self.stop_gave_up_at = None
        self._whf_stop_failure_alerted = False

    def stop_hold_active(self, now: datetime) -> bool:
        """True while the enforcer is holding off after giving up on a stop (Issue #1215)."""
        gave_up = self.stop_gave_up_at
        if gave_up is None:
            return False
        try:
            if seconds_since(gave_up, now=now) < WHF_STOP_GIVEUP_HOLD_S:
                return True
        except TypeError:
            pass
        self.stop_gave_up_at = None  # hold over: the next stop starts a fresh episode
        self.stop_attempts = 0
        self._whf_stop_failure_alerted = False
        return False

    def _whf_safety_snapshot(self) -> WhfSafetySnapshot:
        """Ground-truth snapshot: from the coordinator callback, else from the bare engine callbacks."""
        cb = self.snapshot_source
        if cb is not None:
            snap = cb()
            if isinstance(snap, WhfSafetySnapshot):
                return snap
        physical = self.host.fan.physical_state() if self.host.fan.physical_state else None
        sensors: tuple[SensorReading, ...] = ()
        if self.host.sensor_check is not None:
            sensors = (SensorReading(is_open=bool(self.host.sensor_check())),)
        return WhfSafetySnapshot(fan_on=physical, fan_on_for_s=None, sensors=sensors)

    def request_check(self, trigger: str) -> None:
        """Queue a WHF safety check from synchronous code (listeners, timers). Coalesced.

        Triggers arriving while a check is already queued are dropped: the queued check reads live
        ground truth when it runs, so it covers them. A trigger arriving while a check is running
        queues the next one, which waits on the decision lock.
        """
        # The post-stop verify is never coalesced away: it is what ends a command-only fan's wait (Issue #1176).
        if self.host.latched() or (self._whf_safety_queued and trigger != "stop_verify"):
            return
        if self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) not in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
            return
        # Cheap pre-gate (no task for the common case): nothing to enforce while the fan is off. Ground
        # truth when readable, else Climate Advisor's own flags (the unenforceable-install fallback).
        physical = self.host.fan.physical_state() if self.host.fan.physical_state else None
        if physical is False:
            self._note_whf_fan_read_off()
        # Issue #1215: one stop at a time. While Climate Advisor's own stop is converging (the power reading lags the
        # command) or the enforcer is holding after giving up, every trigger (the fan entity flipping because of OUR
        # command, the tick, the settle timer) would only re-decide the same stop.
        if self.stop_in_flight() is not None or self.stop_hold_active(dt_util.now()):
            return
        # A sealed-house stop whose HVAC restore is still waiting needs the check to run even though the fan
        # now reads off (that reading is what releases it) -- Issue #1176.
        if not self.restore_pending and (
            physical is False or (physical is None and not (self.host.fan.active or self.host.fan.override_active))
        ):
            return
        self._whf_safety_queued = True
        self.host.spawn_whf_task(self._run_whf_safety_check(trigger))

    async def _run_whf_safety_check(self, trigger: str) -> None:
        self._whf_safety_queued = False
        try:
            await self.enforce(trigger)
        except Exception:
            _LOGGER.warning("WHF safety check failed: trigger=%s role=%s", trigger, self.host.role, exc_info=True)

    async def enforce(self, trigger: str, *, sealed_confirmed: bool = False) -> FanCommandResult | None:
        """Public entry: take the decision lock, then run the check. Not for callers already under the lock."""
        if self.host.latched():
            return None
        async with self.host.decision_pass("enforce_whf_safety"):
            return await self.enforce_locked(trigger, sealed_confirmed=sealed_confirmed)

    def cancel_timers(self) -> None:
        for attr in (
            "_whf_safety_retry_cancel",
            "_whf_safety_verify_cancel",
            "_whf_safety_quiet_cancel",
        ):
            cancel = getattr(self, attr, None)
            if cancel:
                cancel()
                setattr(self, attr, None)

    def _schedule_whf_safety_timer(self, attr: str, delay_s: float, trigger: str) -> None:
        """Arm (replacing) a one-shot that re-runs the check. Always @callback (creates a task)."""
        previous = getattr(self, attr, None)
        if previous:
            previous()

        @callback
        def _fire(_now: Any) -> None:
            setattr(self, attr, None)
            self.request_check(trigger)

        setattr(self, attr, self.host.call_later(delay_s, _fire))

    async def enforce_locked(
        self,
        trigger: str,
        *,
        emit_event: bool = True,
        sealed_confirmed: bool = False,
        assume_running: bool = False,
    ) -> FanCommandResult | None:
        """Run the WHF safety decision and act on it. Caller holds the decision lock.

        Returns the stop's ``FanCommandResult`` when a stop was attempted, else None (nothing to do,
        deferred, or HVAC suppressed instead). ``assume_running`` is for the restart reconcile, which
        has already established the fan is running even when ground truth is unreadable.
        """
        if self.host.latched():
            return None
        fan_mode = self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        if fan_mode not in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
            return None

        if self.host.dry_run:
            # Observe-only (the occupant switched automation off): Climate Advisor sends no commands, so it
            # never stops the fan (owner decision 2026-10-31) -- it tells the occupant once per sealed episode.
            if not self._whf_safety_observe_logged:
                self._whf_safety_observe_logged = True
                _LOGGER.info(
                    "WHF safety: automation is off (observe-only), no fan command is sent; the occupant is"
                    " notified instead if the fan runs on a sealed house (trigger=%s)",
                    trigger,
                )
            await self._observe_only_whf_notice(trigger)
            return None
        self._whf_safety_observe_logged = False
        # Automation is on: the enforcer acts, so both observe-only notices re-arm for the next time it is switched
        # off. Issue #1720 (mirror of #1718): the rule-2 flag was left set here, so after an observe-only overlap
        # notice, a re-enable and a later observe-only overlap, the occupant was not told again.
        self._whf_observe_notified = False
        self._whf_observe_rule2_notified = False

        snap = self._whf_safety_snapshot()
        if snap.fan_on is False:
            self._note_whf_fan_read_off()
        if self.restore_pending:
            # Issue #1176: the HVAC restore of an earlier sealed-house stop is waiting for the fan to read off.
            if trigger == "stop_verify":
                self._whf_restore_verify_passed = True
            await self._complete_whf_safety_release(trigger=trigger)
        climate_state = self.host.zone_guard_state()  # Issue #1546: every source counts
        thermostat_mode = climate_state.state if climate_state else None
        if thermostat_mode not in WHF_ACTIVE_HVAC_MODES:
            self.host.forget_occupant_hvac_on()  # the occupant's HVAC-on ended; nothing left to compare
        if snap.fan_on is None and not self._whf_safety_unenforceable_logged:
            self._whf_safety_unenforceable_logged = True
            _LOGGER.info(
                "WHF safety: fan state not readable (command-only install or unavailable entity) --"
                " enforcement falls back to Climate Advisor's own override flags; a fan it cannot see"
                " cannot be stopped (trigger=%s)",
                trigger,
            )
        decision = decide_whf_safety(
            WhfSafetyInputs(
                fan_mode=fan_mode,
                fan_on=snap.fan_on,
                fan_believed_on=bool(self.host.fan.active or self.host.fan.override_active or assume_running),
                fan_on_for_s=snap.fan_on_for_s,
                sensors=snap.sensors,
                sealed_confirmed=sealed_confirmed,
                thermostat_mode=thermostat_mode,
                occupant_fan_on_at=self.host.fan.occupant_fan_on_at() or snap.occupant_fan_on_at,
                occupant_hvac_on_at=self.host.occupant_hvac_on_at or snap.occupant_hvac_on_at,
                whf_owns_hvac=self.host.fan.owns_hvac(),
                stop_in_flight_for_s=self.stop_in_flight(),
                fireplace_on=self.host.fireplace_lock,
                **self._whf_rule2_state_inputs(climate_state, snap),
            )
        )

        # Nothing to stop any more (a window opened, the fan is off): the stop episode, if any, is over.
        if (
            decision.action in (WhfSafetyAction.NONE, WhfSafetyAction.DEFER)
            and not decision.in_flight
            and not decision.sealed
        ):
            self.reset_stop_episode()

        if decision.stale_sensor_count and decision.action is not WhfSafetyAction.NONE:
            self._alert_whf_stale_sensors(snap, decision.stale_sensor_count)

        if decision.action is WhfSafetyAction.NONE:
            _LOGGER.debug(
                "WHF safety check: no action: reason=%s trigger=%s fan_on=%s", decision.reason, trigger, snap.fan_on
            )
            return None

        if decision.action is WhfSafetyAction.DEFER:
            _LOGGER.info(
                "WHF safety check deferred: reason=%s trigger=%s retry_in_s=%.1f fan_on_for_s=%s",
                decision.reason,
                trigger,
                decision.retry_in_s or 0.0,
                snap.fan_on_for_s,
            )
            self._schedule_whf_safety_timer("_whf_safety_retry_cancel", (decision.retry_in_s or 0.0) + 0.5, "settle")
            return None

        if decision.action is WhfSafetyAction.SUPPRESS_HVAC:
            if decision.backstop:
                self._announce_whf_rule2_backstop(decision, trigger=trigger, snap=snap, climate_state=climate_state)
                await self.host.fan.suppress_hvac(reason=_R("reason_whf_rule2_backstop"), resend=True)
                return None
            else:
                _LOGGER.warning(
                    "WHF safety: suppressing HVAC: reason=%s trigger=%s thermostat_mode=%s",
                    decision.reason,
                    trigger,
                    thermostat_mode,
                )
            await self.host.fan.suppress_hvac(reason=_R("reason_whf_suppress_newest_wins"))
            return None

        # STOP_SEALED / STOP_MUTEX_FAN / STOP_FIREPLACE
        sealed = decision.action is WhfSafetyAction.STOP_SEALED
        fireplace = decision.action is WhfSafetyAction.STOP_FIREPLACE
        if decision.backstop:
            self._announce_whf_rule2_backstop(decision, trigger=trigger, snap=snap, climate_state=climate_state)
        if fireplace:
            reason_text = _R("reason_fireplace_fan_stop")
        else:
            reason_text = _R("reason_whf_stop_sealed" if sealed else "reason_whf_stop_hvac_on")
        now = dt_util.now()
        if self.stop_hold_active(now):
            _LOGGER.debug("WHF safety stop: held after giving up, next attempt later (trigger=%s)", trigger)
            return None
        attempt = self.stop_attempts + 1
        if attempt > 1:
            # The previous stop's convergence window has ended and the fan still reads on: judge it.
            if attempt > 1 + WHF_STOP_MAX_RETRIES:
                self._give_up_whf_stop(trigger=trigger)
                return None
            self._judge_unconverged_whf_stop(trigger=trigger)
        _LOGGER.info(
            "WHF safety stop sending plain turn_off: attempt=%d/%d reason=%s trigger=%s sealed=%s fan_on=%s"
            " control=%s fan_override=%s rf_timer_h=%s nat_vent=%s",
            attempt,
            1 + WHF_STOP_MAX_RETRIES,
            decision.reason,
            trigger,
            sealed,
            snap.fan_on,
            self.host.fan.whf_control_state_name(),
            self.host.fan.override_active,
            self.host.fan.remote_timer_hours,
            self.host.natural_vent_active,
        )
        _command_before = self.host.fan.whf_last_command
        result = await self.host.fan.deactivate(
            reason=reason_text,
            # Owner principle (Issue #1133): no hand-back. A sealed-house stop gives the thermostat back through
            # the ordinary release path (reclassify: the right mode AND setpoint), but only once the fan reads
            # physically off (Issue #1176, rule 2: the fan and heating/cooling never run together) -- so here it
            # neither restores nor releases; ``_complete_whf_safety_release`` does. A mutex stop must NOT restore:
            # the thermostat is already in the mode the occupant just chose, and a restore would overwrite it.
            restore_hvac=False,
            # Issue #1545: a fireplace stop gives the thermostat back like a sealed-house stop (the gated release,
            # once the fan reads off): the occupant's fan press had suppressed the fire hold's heating.
            release_suppression=not (sealed or fireplace),
            emit_event=emit_event,
            safety=True,
        )
        if (
            result is FanCommandResult.EXECUTED
            and self.host.fan.whf_last_command is not _command_before
            and self.host.fan.whf_last_command is not None
            and self.host.fan.whf_last_command[0] == "off"
        ):
            self.stop_attempts = attempt
        if (sealed or fireplace) and result in (FanCommandResult.EXECUTED, FanCommandResult.ALREADY_IN_STATE):
            self._whf_restore_for_fireplace = fireplace
            # Nothing was commanded when the fan was already off, so there is no verify window to wait for.
            self.arm_restore_pending(fan_already_off=result is FanCommandResult.ALREADY_IN_STATE)
        if result is FanCommandResult.EXECUTED:
            self._after_whf_safety_stop(result, sealed=sealed, reason=reason_text, trigger=trigger, fireplace=fireplace)
        elif (sealed or fireplace) and result is FanCommandResult.ALREADY_IN_STATE:
            # Issue #1264: the sealed decision says the fan must stop and it already reads off -- the occupant's
            # fan-on is over either way, so end its override and grace as an executed stop does (no stop is counted:
            # nothing was commanded). Left alone they ran on for the rest of the timer over a fan that was off.
            self.host.fan.end_fan_override_and_grace(reason="whf_safety_stop")
        if self.restore_pending:
            await self._complete_whf_safety_release(trigger=trigger)
        return result

    def _whf_rule2_state_inputs(self, climate_state: Any, snap: WhfSafetySnapshot) -> dict[str, Any]:
        """The device-state inputs of the rule-2 state backstop (Issue #1288), read from ground truth.

        ``hvac_action`` and the mode's age come from the live thermostat state (``last_changed`` moves with the mode,
        not with ``hvac_action``); the overlap clock is the coordinator's; the own-off age is Climate Advisor's last
        HVAC-off command, so the backstop never re-decides an off that is still landing.
        """
        now = dt_util.now()
        mode_for: float | None = None
        changed = getattr(climate_state, "last_changed", None) if climate_state is not None else None
        if isinstance(changed, datetime):
            try:
                mode_for = max(0.0, (now - changed).total_seconds())
            except TypeError:
                mode_for = None
        own_off_for: float | None = None
        own_at = self.host.last_commanded_hvac_time
        if self.host.last_commanded_hvac_mode == "off" and isinstance(own_at, datetime):
            try:
                own_off_for = max(0.0, seconds_since(own_at, now=now))
            except TypeError:
                own_off_for = None
        attrs = getattr(climate_state, "attributes", None) or {}
        return {
            "hvac_action": attrs.get("hvac_action") if hasattr(attrs, "get") else None,
            "overlap_for_s": snap.overlap_for_s,
            "thermostat_mode_for_s": mode_for,
            "own_hvac_off_for_s": own_off_for,
        }

    def _announce_whf_rule2_backstop(
        self, decision: WhfSafetyDecision, *, trigger: str, snap: WhfSafetySnapshot, climate_state: Any
    ) -> None:
        """WARNING + Activity Record row + event for a rule-2 state-backstop action (Issue #1288).

        The backstop only acts when a press was missed, so it is always worth a WARNING. The occupant notification
        for a fan stop is the ordinary rule-2 stop notice (``_after_whf_safety_stop``, once per episode); a
        suppression gets its own notice here, once per 10-minute episode.
        """
        stops_fan = decision.action is WhfSafetyAction.STOP_MUTEX_FAN
        mode = climate_state.state if climate_state is not None else None
        _LOGGER.warning(
            "WHF safety: %s -- stopping the %s: trigger=%s thermostat_mode=%s fan_on_for_s=%s role=%s",
            decision.reason,
            "whole-house fan" if stops_fan else "heating/cooling",
            trigger,
            mode,
            snap.fan_on_for_s,
            self.host.role,
        )
        self.host.record_action(
            _R("action_whf_stopped_rule2" if stops_fan else "action_hvac_off_whf_running"),
            msg_text(decision.reason_msg) if decision.reason_msg is not None else decision.reason,
        )
        if self.host.emit_event:
            self.host.emit_event(
                "whf_rule2_backstop",
                {"stopped": "fan" if stops_fan else "hvac", "trigger": trigger, "thermostat_mode": mode},
            )
        if not stops_fan and not self.host.recent_duplicate("whf_rule2_backstop_hvac", (True,), window_seconds=600):
            self._notify_whf_safety(i18n.Msg("notify.title.whf_hvac_off"), i18n.Msg("notify.whf_hvac_off"))

    def arm_restore_pending(self, *, fan_already_off: bool, verify_timer: bool = False) -> None:
        """Hand a fan stop's HVAC restore to the ONE gated release (``_complete_whf_safety_release``).

        Issues #1176/#1215/#1271. Arms ``restore_pending`` so the release runs once the fan reads physically off
        and has stayed off (rule 2). Called after a stop went out: by the sealed-house safety stop, and by
        ``fan_owner.deactivate`` when it deferred its own restore because the fan still read on (#1271: a nat-vent exit
        on a window close stopped the fan but nothing was left to release the thermostat). ``fan_already_off``: no
        command was needed, so there is neither a verify window nor a quiet window to wait for. ``verify_timer``: also
        schedule the stop's verify re-ask (``_after_whf_safety_stop`` does that itself for the enforcer's stop).
        """
        self.restore_pending = True
        self._whf_restore_verify_passed = fan_already_off
        if fan_already_off:
            self._whf_off_seen_at = dt_util.now() - timedelta(seconds=WHF_RESTORE_QUIET_S)
        else:
            self._whf_off_seen_at = None
        self.host.fan.cancel_fan_thermo_backstop()  # the release this stop used to make also ended the backstop
        if verify_timer:
            self._schedule_whf_safety_timer("_whf_safety_verify_cancel", WHF_STOP_VERIFY_S, "stop_verify")

    def _judge_unconverged_whf_stop(self, *, trigger: str) -> None:
        """A stop's convergence window ended with the fan still on and Climate Advisor about to retry (Issue #1215).

        If the control entity reads off, a plain ``turn_off`` is no transition at all -- on a template fan it
        transmits nothing -- so the retry cannot be trusted to work: say so, loudly, now. (The retry still goes out;
        another stack may act on it. It is never an "on" first: that would restart the fan in a sealed house.)
        """
        if not self._whf_stop_failure_alerted and self.host.fan.whf_control_state_is("off"):
            self._whf_stop_failure_alerted = True
            self._alert_whf_stop_failed(trigger=trigger, attempts=self.stop_attempts)

    def _give_up_whf_stop(self, *, trigger: str) -> None:
        """The retries are spent and the fan still runs: report once, then hold off for a while (Issue #1215)."""
        self.stop_gave_up_at = dt_util.now()
        if not self._whf_stop_failure_alerted:
            self._whf_stop_failure_alerted = True
            self._alert_whf_stop_failed(trigger=trigger, attempts=self.stop_attempts)
        _LOGGER.warning(
            "WHF safety stop gave up: attempts=%d hold_s=%.0f trigger=%s control=%s -- the fan is still running on a"
            " sealed house; no further command for the hold, then a fresh attempt",
            self.stop_attempts,
            WHF_STOP_GIVEUP_HOLD_S,
            trigger,
            self.host.fan.whf_control_state_name(),
        )

    def _alert_whf_stop_failed(self, *, trigger: str, attempts: int) -> None:
        """WARNING + occupant alert + Activity Record row: the whole-house fan will not stop (Issue #1215).

        The loud half of the firmware-option-1 contract. Climate Advisor stops the fan with a plain ``turn_off``
        and nothing else; a QuietCool controller whose fan entity does not follow the remote's real power state
        reads "off" for a fan started from the remote, so that command transmits nothing and the fan keeps running.
        There is no on-then-off fallback (it restarts the fan in a sealed house); the occupant is told instead.
        """
        mem = self.host.fan.whf_last_command
        control_was_on = mem[2] if mem is not None and mem[0] == "off" else None
        if control_was_on is False:
            detail_msg = i18n.Msg("notify.whf_stop_failed_detail_control_off")
        else:
            detail_msg = i18n.Msg("notify.whf_stop_failed_detail_attempts", attempts=max(attempts, 1))
        detail = i18n.render_en(detail_msg)
        _LOGGER.warning(
            "WHF safety stop failed: whole-house fan could not be stopped: %s"
            " attempts=%d trigger=%s control=%s role=%s",
            detail,
            attempts,
            trigger,
            self.host.fan.whf_control_state_name(),
            self.host.role,
        )
        self.host.record_action(_R("action_whf_stop_failed"), MsgText(detail_msg))
        if not self.host.recent_duplicate("whf_stop_failed", (control_was_on is False,), window_seconds=3600):
            self._notify_whf_safety(
                i18n.Msg("notify.title.whf_stop_failed"),
                i18n.Msg("notify.whf_stop_failed", detail=detail_msg),
            )

    async def _observe_only_whf_notice(self, trigger: str) -> None:
        """Observe-only: notify ONCE per sealed-house episode that the whole-house fan is running (Issue #1144).

        The decision is the same pure ``decide_whf_safety`` the enforcer uses (one authoritative definition of
        "running on a sealed house"); nothing is commanded. The episode re-arms when the fan stops or a door or
        window opens. The ``whf_sealed_observe_notified`` event lets the sealed-house promise (P9) accept this
        run as "observe-only and the occupant was told" -- and only this run.
        """
        snap = self._whf_safety_snapshot()
        fan_mode = self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        climate_state = self.host.zone_guard_state()  # Issue #1546: every source counts
        decision = decide_whf_safety(
            WhfSafetyInputs(
                fan_mode=fan_mode,
                fan_on=snap.fan_on,
                fan_believed_on=bool(self.host.fan.active or self.host.fan.override_active),
                fan_on_for_s=snap.fan_on_for_s,
                sensors=snap.sensors,
                sealed_confirmed=False,
                thermostat_mode=climate_state.state if climate_state else None,
                occupant_fan_on_at=None,
                occupant_hvac_on_at=None,
                whf_owns_hvac=False,
                **self._whf_rule2_state_inputs(climate_state, snap),
            )
        )
        if not decision.sealed:
            # Issue #1718: re-arm BEFORE the rule-2 branch. ``decide_whf_safety`` checks rule 1 (sealed) first, so a
            # backstop decision is never a sealed house: a window opened while the heat/AC also runs beside the fan
            # ends the sealed episode like any other open window. Returning early for the backstop (#1288) left the
            # flag set, and the next sealed episode was silently treated as already notified.
            if self._whf_observe_notified:
                _LOGGER.info(
                    "WHF sealed-house notice re-armed: the fan stopped or a door/window opened role=%s", self.host.role
                )
            self._whf_observe_notified = False
        if decision.backstop:
            await self._observe_only_rule2_notice(decision, trigger=trigger)
            return
        self._whf_observe_rule2_notified = False
        if not decision.sealed:
            return
        if decision.action is WhfSafetyAction.DEFER:
            self._schedule_whf_safety_timer("_whf_safety_retry_cancel", (decision.retry_in_s or 0.0) + 0.5, "settle")
            return
        if self._whf_observe_notified:
            return
        self._whf_observe_notified = True
        _LOGGER.warning(
            "WHF safety: fan running on a sealed house but automation is off (observe-only): notifying, not stopping"
            " trigger=%s role=%s",
            trigger,
            self.host.role,
        )
        try:
            await self.host.notify(
                i18n.Msg("notify.whf_observe_sealed"),
                i18n.Msg("notify.title.whf_observe_sealed"),
                "invariant_violation",
                observe_only_ok=True,
            )
        except Exception:
            _LOGGER.warning("WHF observe-only notification failed", exc_info=True)
            self._whf_observe_notified = False
            return
        if self.host.emit_event:
            self.host.emit_event("whf_sealed_observe_notified", {"trigger": trigger})

    async def _observe_only_rule2_notice(self, decision: WhfSafetyDecision, *, trigger: str) -> None:
        """Observe-only: the fan and heating/cooling run together -- tell the occupant once, command nothing (#1288).

        The mirror of the sealed-house notice above for the rule-2 state backstop. The episode re-arms when either
        device stops. The ``whf_rule2_observe_notified`` event lets the rule-2 promise (P2) accept this overlap as
        "observe-only and the occupant was told".
        """
        if decision.action is WhfSafetyAction.DEFER:
            self._schedule_whf_safety_timer("_whf_safety_retry_cancel", (decision.retry_in_s or 0.0) + 0.5, "settle")
            return
        if self._whf_observe_rule2_notified:
            return
        self._whf_observe_rule2_notified = True
        _LOGGER.warning(
            "WHF safety: %s -- automation is off (observe-only): notifying, not stopping trigger=%s role=%s",
            decision.reason,
            trigger,
            self.host.role,
        )
        try:
            await self.host.notify(
                i18n.Msg("notify.whf_observe_rule2"),
                i18n.Msg("notify.title.whf_observe_rule2"),
                "invariant_violation",
                observe_only_ok=True,
            )
        except Exception:
            _LOGGER.warning("WHF observe-only rule-2 notification failed", exc_info=True)
            self._whf_observe_rule2_notified = False
            return
        if self.host.emit_event:
            self.host.emit_event("whf_rule2_observe_notified", {"trigger": trigger})

    def _after_whf_safety_stop(
        self, result: FanCommandResult, *, sealed: bool, reason: str, trigger: str, fireplace: bool = False
    ) -> None:
        """Bookkeeping after a safety stop command went out (owner decisions 4 and 5).

        ``fireplace`` (Issue #1545, owner ruling 2026-11-13): the stop ends the occupant's override and its grace
        (no manual grace is held for a whole-house fan while a fire burns), and every distinct stop is notified.
        """
        now = dt_util.now()
        if self.host.natural_vent_active:
            self.host.end_nat_vent_session(result)
        self.host.fan.end_fan_override_and_grace(reason="whf_safety_stop", keep_grace=not (sealed or fireplace))
        if fireplace:
            last = self._whf_safety_last_stop_at
            # a verify-retry of the same stop (the fan never read off since, within 10 minutes) is not a new stop
            repeat = (
                isinstance(last, datetime)
                and not self._whf_safety_seen_off_since_stop
                and seconds_since(last, now=now) < 600
            )
            self._whf_safety_last_stop_at = now
            self._whf_safety_seen_off_since_stop = False
            if not repeat:
                self._notify_whf_safety(i18n.Msg("notify.title.whf_stopped"), i18n.Msg("notify.whf_stopped_fireplace"))
            _LOGGER.warning("WHF safety: whole-house fan stopped because a fireplace burns (trigger=%s)", trigger)
            self._schedule_whf_safety_timer("_whf_safety_verify_cancel", WHF_STOP_VERIFY_S, "stop_verify")
            return
        if not sealed and self.host.fan.override_active:
            # Issue #1204 mirror of the rule-2 stand-down: the occupant's newer HVAC change won and the fan is off, so
            # its override is over. ``fan_owner.end_fan_override_and_grace()`` leaves it armed when its grace protects
            # it and no thermostat change is pending or confirmed yet -- the 300 s start-up coalescing window, where the
            # occupant's heat/cool is neither -- and the fan card read "off (manual override)" until that grace
            # ended (hours with an RF timer). End it as the stand-down does, then end the grace if it now protects
            # nothing (else the orphaned-grace watchdog reaps it with a "Stuck grace" ERROR). A pending or confirmed
            # change keeps its grace (the watchdog's own predicate decides).
            self.host.fan.end_fan_override_for_rule2_stop(result)
            # bool(): the call above clears the flag; mypy would keep the ``if ... and fan_owner.override_active``
            # narrowing and call this branch unreachable.
            if not bool(self.host.fan.override_active):
                self.host.end_grace_left_protecting_nothing("whf_safety_stop")
        # Sealed: the restore + reclassify waits for the fan to read physically off (Issue #1176); the caller
        # asks ``_complete_whf_safety_release`` right after this, and the verify below asks again.

        # Stops within 10 minutes of each other belong to one episode: notify once per episode, and count
        # DISTINCT stops (fan observed off since the previous stop) for the anti-oscillation alert.
        # A verify-retry of a stop that did not take is not a new stop.
        last = self._whf_safety_last_stop_at
        in_episode = isinstance(last, datetime) and seconds_since(last, now=now) < 600
        distinct = (not in_episode) or self._whf_safety_seen_off_since_stop
        stops = [t for t in getattr(self, "_whf_safety_stop_times", []) if seconds_since(t, now=now) < 600]
        if distinct:
            stops.append(now)
        self._whf_safety_stop_times = stops
        self._whf_safety_last_stop_at = now
        self._whf_safety_seen_off_since_stop = False

        if not in_episode:
            # Issue #1178: the two stops say different things. A sealed-house stop waits for a window; a rule-2 stop
            # (the fan and the heating/cooling never run together, the newer action wins) does not.
            self._notify_whf_safety(
                i18n.Msg("notify.title.whf_stopped"),
                i18n.Msg("notify.whf_stopped_sealed" if sealed else "notify.whf_stopped_rule2"),
            )
        if len(stops) >= 3 and not self.host.recent_duplicate(
            "whf_safety_oscillation", (len(stops) >= 3,), window_seconds=600
        ):
            self._notify_whf_safety(
                i18n.Msg("notify.title.whf_oscillation"),
                i18n.Msg("notify.whf_oscillation", count=len(stops)),
            )
            _LOGGER.warning("WHF safety anti-oscillation alert: stops_in_10min=%d trigger=%s", len(stops), trigger)
        # A stop that did not take is retried by this verify; the 15 s tick is the second line.
        self._schedule_whf_safety_timer("_whf_safety_verify_cancel", WHF_STOP_VERIFY_S, "stop_verify")

    def _whf_safety_release_blocked(self) -> bool:
        """True while a sealed-house stop's HVAC release must keep waiting (Issue #1176, rule 2).

        Blocked while the fan still reads physically on, and -- for a fan whose physical state cannot be read --
        until the stop's verify window (``WHF_STOP_VERIFY_S``) has passed. False when no such stop is waiting.
        """
        if not self.restore_pending:
            return False
        if self.host.fan.fan_physically_on_for_release():
            self._whf_off_seen_at = None  # on (again): the quiet window starts over when it next reads off
            return True
        physical = self.host.fan.physical_state() if self.host.fan.physical_state else None
        if physical is None:
            return not self._whf_restore_verify_passed
        # Issue #1215: read off is not yet "stopped for good". Heat/cool waits until the fan has read off for the quiet
        # window, so a fan that restarts while the stop is still confirming never meets a restored thermostat.
        return self._whf_restore_quiet_remaining_s() > 0

    def _whf_restore_quiet_remaining_s(self) -> float:
        """Seconds left of the quiet window after the fan first read physically off following a stop (Issue #1215)."""
        now = dt_util.now()
        if self._whf_off_seen_at is None:
            self._whf_off_seen_at = now
        try:
            return max(0.0, WHF_RESTORE_QUIET_S - seconds_since(self._whf_off_seen_at, now=now))
        except TypeError:
            return 0.0

    async def _complete_whf_safety_release(self, *, trigger: str) -> bool:
        """Give the thermostat back after a sealed-house safety stop once the fan is confirmed off (Issue #1176).

        Previously the stop restored HVAC in the same breath as the off command, with no look at whether the
        fan had actually stopped -- heating or cooling could start under a still-spinning fan. Now the release
        waits (``_whf_safety_release_blocked``); the verify timer and every fan/tick check re-asks. When it runs
        it is the same ordinary restore as before (``fan_owner.deactivate`` writes back the pre-fan mode unless the
        occupant's own change is protected, then the day is reclassified). Returns True when the release ran.
        """
        if not self.restore_pending:
            return False
        if self._whf_safety_release_blocked():
            # DEBUG: re-asked on every 15 s tick while a stuck fan keeps reading on (the stop itself is logged).
            _LOGGER.debug(
                "WHF safety: HVAC restore held until the fan reads off and stays off"
                " (trigger=%s fan_physically_on=%s verify_passed=%s quiet_remaining_s=%.1f)",
                trigger,
                self.host.fan.fan_physically_on_for_release(),
                self._whf_restore_verify_passed,
                self._whf_restore_quiet_remaining_s() if not self.host.fan.fan_physically_on_for_release() else -1.0,
            )
            if not self.host.fan.fan_physically_on_for_release() and self.host.fan.physical_state:
                _remaining = self._whf_restore_quiet_remaining_s()
                if _remaining > 0:
                    self._schedule_whf_safety_timer("_whf_safety_quiet_cancel", _remaining + 0.5, "restore_quiet")
            return False
        self.restore_pending = False
        self._whf_restore_verify_passed = False
        self._whf_off_seen_at = None
        # Issue #1181 (owner decision D1): "sealed" here can mean a sensor has been dark for over a minute (the
        # enforcer then counts it closed so a dead sensor never keeps the fan running). If that sensor last read
        # OPEN it still holds the door/window pause: release the fan's suppression but write no heat/cool mode;
        # the reclassify below pauses for the held-open window instead.
        held_open = self.host.any_monitored_sensor_holding_open()
        for_fireplace = getattr(self, "_whf_restore_for_fireplace", False) is True
        self._whf_restore_for_fireplace = False
        _LOGGER.info(
            "WHF safety: fan confirmed off after the %s stop — %s (trigger=%s)",
            "fireplace" if for_fireplace else "sealed-house",
            "a door/window is held open, not restoring HVAC" if held_open else "restoring HVAC",
            trigger,
        )
        if self.host.fan.pre_fan_hvac_mode is not None:
            await self.host.fan.deactivate(
                reason=_R("reason_fireplace_fan_stop" if for_fireplace else "reason_whf_confirmed_off_sealed"),
                restore_hvac=not held_open,
                release_suppression=True,
                emit_event=False,
                safety=True,
            )
        if self.host.reclassify:
            self.host.reclassify()
        return True

    def _alert_whf_stale_sensors(self, snap: WhfSafetySnapshot, count: int) -> None:
        """Alert (once per 6 h per sensor set) that an unavailable sensor is being counted as closed."""
        names_msg = i18n.Msg("notify.sensor_count", n=count)
        names = ", ".join(snap.stale_names) if snap.stale_names else i18n.render_en(names_msg)
        if self.host.recent_duplicate("whf_stale_sensor", (names,), window_seconds=6 * 3600):
            return
        _LOGGER.warning("WHF safety: door/window sensor unavailable > 60 s, counted as closed: sensors=%s", names)
        self._notify_whf_safety(
            i18n.Msg("notify.title.whf_stale_sensors"),
            i18n.Msg(
                "notify.whf_stale_sensors",
                names=", ".join(snap.stale_names) if snap.stale_names else names_msg,
                count=len(snap.stale_names) if snap.stale_names else count,
            ),
        )

    def _notify_whf_safety(self, title: str | i18n.Msg, message: str | i18n.Msg) -> None:
        """Fire-and-forget owner push (a notify failure must never abort a safety stop)."""

        async def _send() -> None:
            try:
                await self.host.notify(message, title, "invariant_violation")
            except Exception:
                _LOGGER.warning("WHF safety notification failed: title=%s", i18n.render_en(title), exc_info=True)

        self.host.spawn_whf_task(_send())

    def house_sealed_with_known_sensors(self) -> bool:
        """True when the whole-house fan cannot run: the enforcer would refuse to start it / stop it as sealed.

        Issue #1093 introduced this as "every sensor reads a real closed state". Issue #1177 (owner decision D3)
        makes "the fan cannot run" reason enough to pre-cool: it is now the enforcer's OWN predicate
        (``start_blocked_by_sealed_house`` -> ``whf_safety_decision.house_is_sealed``): at least one sensor
        configured and none counts open, where an unreadable sensor counts open for 60 s and closed after. So a
        dead sensor that stops the fan also arms the ceiling guard, and a sensor that blipped for a few seconds
        does not. One definition, no parallel copy. (The name is historical.)
        """
        return self.start_blocked_by_sealed_house()

    def unsealed_reason(self) -> str:
        """Why a WHF/BOTH home is not treated as sealed (log text only; Issue #1093).

        Order matters: no sensors configured, a sensor open, otherwise a sensor whose state cannot be read yet.
        """
        if not self.host.config.get("door_window_sensors"):
            return "no door/window sensors configured"
        if self.host.any_monitored_sensor_open():
            return "a door/window is open"
        return "a door/window sensor was unreadable for under a minute"
