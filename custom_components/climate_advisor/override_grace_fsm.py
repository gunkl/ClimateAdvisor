"""Override/grace joint lifecycle FSM — the unified transition table (Issue #639,
Block 5 Phase 3, epic #594).

Assembles the pure pieces this phase built into one explicit
``(state, event) -> Transition`` function, mirroring ``nat_vent_fsm.py``/
``door_window_fsm.py``'s shape:

- ``override_grace_lifecycle.derive_override_grace_lifecycle_state()`` — the
  ``(OverrideConfirmState, GraceState)`` pair this module reuses unchanged.
- ``override_confirm_split.decide_override_confirm_path()`` — the PATH A/B split
  at confirmation expiry.
- ``override_match.decide_override_matches_decision()`` — feeds
  ``door_window_grace_expiry``'s ``override_matches_current_decision`` input.
- ``override_grace_start.decide_grace_protects_override()`` — whether a newly
  started grace protects a real override.
- ``override_cancel_outcome.decide_override_cancel_outcome()`` — what
  ``cancel_override()`` actually had to clear.
- ``desired_state.decide_override_confirm()`` (existing, reused unchanged) —
  disabled-vs-pending at confirmation start.
- ``desired_state.decide_grace_start()`` (existing, reused unchanged) —
  duration/should_notify resolution (not needed for state transitions, only
  for the ``outcome`` audit field, since a disabled grace never actually sets
  ``grace_active``).
- ``door_window_grace_expiry.decide_grace_expiry_outcome()`` (Phase 2, reused
  UNCHANGED per the Phase 3 plan's explicit instruction — not re-extracted).

This module does not re-derive or duplicate any of these pieces' own logic —
it is integration/wiring only.

**Grace is single-slot and always clears override+grace together at expiry.**
Reading ``_on_grace_expired()`` in full (automation.py:4372-4481) found every
branch — ``CLEAR_PLANNED_WINDOW``, ``RE_PAUSE``, adopt-or-not — unconditionally
calls both ``_cancel_grace_timers()`` and ``clear_manual_override()`` before
branching on notification text. ``GraceExpiryOutcome`` therefore does NOT
determine this FSM's own next state the way it determines door/window's —
from override/grace's perspective, ``GRACE_TIMER_EXPIRED`` always lands on
``(IDLE, NONE)``. ``decide_grace_expiry_outcome()`` is still called and its
result recorded in the transition's ``outcome`` field, for audit-trail parity
with door/window's own FSM (same event, same underlying method, two
lifecycles reading two different consequences of it) — not because it
branches this module's next-state.

**Supersession's pending state — a live race until Issue #1216, not the
same-tick transient first described.** Issue #282's "Fix D" branch (``coordinator._async_thermostat_changed()``,
log "New mode change during active override grace") calls
``clear_manual_override(reason="new_override_during_grace")`` — which clears override flags but does NOT call
``_cancel_grace_timers()`` — immediately followed
by ``handle_manual_override()`` re-detecting the new override. Issue #1216 corrected an earlier note here that
called the resulting state a same-tick transient no watchdog could observe. ``handle_manual_override()``
starts a confirmation WINDOW: the new change stays PENDING for the whole confirm period with the replaced
override's grace still running and no override active, so ``manual_changes.check_orphaned_grace()`` (Issue #508)
did see it on its next cycle and reaped the grace, dropping the change. The watchdog now skips while a change
is pending, and that grace expiring keeps the pending change (``unprotected_grace_expiry_keeps_pending``).

**Cross-lifecycle inputs.** ``paused_by_door`` gates whether
``MANUAL_OVERRIDE_DURING_PAUSE``/``DASHBOARD_RESUME`` are even reachable in
production (both real methods early-return when it's False) — a state read
from door/window's own lifecycle, same "communicating automata" convention
(Issue #631) ``nat_vent_fsm.py``'s ``paused_by_door`` read and
``door_window_fsm.py``'s ``natural_vent_active`` read already establish. This
module does not re-derive that guard; the caller only emits these two event
kinds when production's own guard already passed, same "event implies its own
precondition" convention ``door_window_fsm.py``'s ``SENSOR_OPENED`` uses.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum

from .desired_state import decide_override_confirm
from .door_window_grace_expiry import GraceExpiryInputs, decide_grace_expiry_outcome
from .override_cancel_outcome import OverrideCancelOutcome, decide_override_cancel_outcome
from .override_confirm_split import OverrideConfirmPathOutcome, decide_override_confirm_path
from .override_grace_lifecycle import GraceState, OverrideConfirmState, OverrideGraceLifecycleState
from .override_grace_start import decide_grace_protects_override
from .override_match import decide_override_matches_decision

_TRIGGER_OVERRIDE_CONFIRMED = "override_confirmed"
_TRIGGER_DASHBOARD_RESUME = "dashboard_resume"


class OverrideGraceFsmEventKind(Enum):
    """What prompted this transition evaluation — one per real production entry
    point, same per-handler convention door/window's FSM uses (not nat-vent's
    single-TICK convention), since override/grace is handler-triggered, not
    periodically re-evaluated."""

    OVERRIDE_DETECTED = "override_detected"
    OVERRIDE_CONFIRM_EXPIRED = "override_confirm_expired"
    OVERRIDE_SUPERSEDED = "override_superseded"
    OVERRIDE_CANCELLED = "override_cancelled"
    GRACE_TIMER_EXPIRED = "grace_timer_expired"
    MANUAL_OVERRIDE_DURING_PAUSE = "manual_override_during_pause"
    DASHBOARD_RESUME = "dashboard_resume"
    # Issue #661: distinct from OVERRIDE_DETECTED. That kind models the
    # thermostat-mode/setpoint override path, which genuinely routes through
    # start_override_confirmation()'s disabled-vs-pending branch. Fan overrides
    # (fan_owner.handle_fan_manual_override()) never touch that machinery at all — they set
    # fan_owner.override_active and start a protecting grace directly and
    # unconditionally, every time, regardless of origin state. Landing this on
    # the same OVERRIDE_DETECTED kind made _land_after_detection()'s confirm-delay
    # model misfire for the fan path (it would model a PENDING confirmation that
    # production never creates). A dedicated kind lets the fan path land
    # immediately at the dispatcher level without touching the thermostat path's
    # shared confirm-delay logic at all.
    FAN_OVERRIDE_DETECTED = "fan_override_detected"
    # Issue #1133 / #1163: a press of the THERMOSTAT's own fan (the HVAC-fan leg). Same grace landing as
    # FAN_OVERRIDE_DETECTED, but it is not a decision about the heat/cool setting, so a thermostat change
    # still awaiting confirmation stays pending (its timer keeps running). Only a whole-house-fan press
    # replaces a pending thermostat change.
    HVAC_FAN_OVERRIDE_DETECTED = "hvac_fan_override_detected"
    # Issue #672: _start_grace_period()'s "every other trigger" callers (fan-off,
    # window-close, nat-vent-exit, drift-correction) were deliberately never modeled at
    # all — production genuinely starts a real, non-override-protecting grace for these,
    # but the FSM had no event kind to represent it, so it stayed permanently stuck
    # wherever it last was (confirmed live: production=idle/active_unprotected vs
    # fsm=idle/none, indefinitely). Like FAN_OVERRIDE_DETECTED, this is unconditional on
    # origin state — _legacy_set_grace_flags() never reads prior grace/confirm state,
    # only the new trigger — so it's handled the same way, before the state-based
    # dispatch, not inside any of the three _transition_from_* functions.
    UNPROTECTED_GRACE_STARTED = "unprotected_grace_started"
    # Issue #1872: the occupant's confirmed heat/cool change re-armed at startup coalescing (a window open across the
    # restart). Lands on a protecting grace (when the grace really started, which the caller checks via
    # ``grace_would_start``), unconditional on origin state like FAN_OVERRIDE_DETECTED: nothing survives a restart.
    OVERRIDE_RESTORED = "override_restored"


@dataclass(frozen=True)
class OverrideGraceFsmInputs:
    """Every live reading this FSM's transition function may consult — explicit,
    nothing hidden.

    Field-by-field correspondence to the real ``AutomationEngine`` attributes:
      confirm_seconds        -> config CONF_OVERRIDE_CONFIRM_PERIOD
      setpoint_override       -> is_always_confirm_origin(the detected override's source): "setpoint" or "pause"
      current_mode             -> self.hass.states.get(self.climate_entity).state
      classification_mode      -> self._current_classification.hvac_mode
      commanded_mode           -> self._ca_commanded_mode() (Issue #1209): CA's last commanded mode, read live
      manual_override_active   -> self._manual_override_active
      manual_override_mode      -> self._manual_override_mode
      manual_override_source    -> self._manual_override_source
      fan_override_active       -> fan_owner.override_active
      current_setpoint_f        -> to_fahrenheit(thermostat's live "temperature" attribute)
      target_setpoint_f         -> band.floor/ceiling from select_comfort_band() for
                                   classification's mode
      tolerance_f               -> OVERRIDE_ADOPT_SETPOINT_TOLERANCE_F
      any_sensor_open            -> self._any_monitored_sensor_holding_open() (Issue #1181)
      grace_source               -> self._last_resume_source of the EXPIRING grace
                                    ("manual" | "automation")
      grace_would_start           -> desired_state.decide_grace_start(source="manual", ...)
                                    is not None for the config values live right now — i.e.
                                    whether CONF_MANUAL_GRACE_PERIOD is currently > 0
                                    (Issue #664: manual_grace_seconds=0 is a valid, documented
                                    way to disable manual grace entirely — every real
                                    manual-grace-starting transition below must land on
                                    GraceState.NONE in that case instead of unconditionally
                                    assuming grace starts, matching what
                                    ``_start_grace_period_action()`` actually does)
      now                        -> caller-resolved wall-clock time
    """

    confirm_seconds: float
    setpoint_override: bool
    current_mode: str | None
    classification_mode: str | None
    manual_override_active: bool
    manual_override_mode: str | None
    manual_override_source: str | None
    fan_override_active: bool
    current_setpoint_f: float | None
    target_setpoint_f: float | None
    tolerance_f: float
    any_sensor_open: bool
    grace_source: str
    now: datetime
    grace_would_start: bool = True
    # Issue #1073 (S6): what production's ``_override_matches_current_decision()`` actually compares
    # against -- the comfort-edge selector's family and the resolved band edge, NOT
    # ``classification_mode`` (which is "off" on warm/mild days). Resolved by the caller via
    # ``AutomationEngine._override_match_inputs()``; ``classification_mode`` still feeds the
    # confirm-path decisions unchanged. ``decision_mode_resolved`` False keeps the legacy behaviour.
    decision_mode: str | None = None
    decision_mode_resolved: bool = False
    # Issue #1209: the mode Climate Advisor last commanded (None: never). The confirm-expiry split self-resolves a
    # change that has returned to it, exactly as the engine's expiry closure does.
    commanded_mode: str | None = None


@dataclass(frozen=True)
class OverrideGraceFsmEvent:
    kind: OverrideGraceFsmEventKind
    inputs: OverrideGraceFsmInputs


@dataclass(frozen=True)
class OverrideGraceTransition:
    """The transition's full record — audit trail by construction."""

    from_state: OverrideGraceLifecycleState
    to_state: OverrideGraceLifecycleState
    event_kind: OverrideGraceFsmEventKind
    outcome: str | None = None
    at: datetime | None = None

    @property
    def changed(self) -> bool:
        return self.from_state != self.to_state


# The two kinds that start a thermostat-change confirmation (Issue #1158: both must land the same way from
# a running grace, protecting or not).
_DETECTION_KINDS = frozenset(
    {OverrideGraceFsmEventKind.OVERRIDE_DETECTED, OverrideGraceFsmEventKind.MANUAL_OVERRIDE_DURING_PAUSE}
)


def _land_after_detection(inputs: OverrideGraceFsmInputs, current_grace: GraceState) -> OverrideGraceLifecycleState:
    """Shared landing logic for OVERRIDE_DETECTED / OVERRIDE_SUPERSEDED /
    MANUAL_OVERRIDE_DURING_PAUSE — all three route through
    ``start_override_confirmation()``'s own disabled-vs-pending branch."""
    pending = decide_override_confirm(
        confirm_seconds=inputs.confirm_seconds, detected_mode=inputs.current_mode or "", now=inputs.now
    )
    if pending is not None:
        return (OverrideConfirmState.PENDING, current_grace)
    # Confirmation disabled — _confirm_override() fires immediately, which (re)starts a
    # manual grace with trigger="override_confirmed" (protects) UNLESS manual grace is
    # itself disabled via config (Issue #664 — manual_grace_seconds=0 is valid).
    if not inputs.grace_would_start:
        return (OverrideConfirmState.IDLE, GraceState.NONE)
    return (OverrideConfirmState.IDLE, GraceState.ACTIVE_PROTECTING_OVERRIDE)


def _grace_expiry_outcome_str(inputs: OverrideGraceFsmInputs) -> str:
    override_matches = decide_override_matches_decision(
        manual_override_active=inputs.manual_override_active,
        manual_override_mode=inputs.manual_override_mode,
        manual_override_source=inputs.manual_override_source,
        classification_mode=inputs.decision_mode if inputs.decision_mode_resolved else inputs.classification_mode,
        current_setpoint_f=inputs.current_setpoint_f,
        target_setpoint_f=inputs.target_setpoint_f,
        tolerance_f=inputs.tolerance_f,
    )
    outcome = decide_grace_expiry_outcome(
        GraceExpiryInputs(
            any_sensor_open=inputs.any_sensor_open,
            source=inputs.grace_source,
            override_matches_current_decision=override_matches,
        )
    )
    return outcome.value


def unprotected_grace_expiry_keeps_pending(*, confirm_pending: bool, manual_override_active: bool) -> bool:
    """Whether a grace expiring leaves a pending confirmation (and its timer) alone (Issues #1156, #1216).

    For a change with no confirmed override behind it (``manual_override_active`` False): it is the newest thing
    the occupant has done, so the grace just ends and the change keeps waiting for its confirmation (Rule 2).
    That holds whoever's grace it is -- a window-close resume or fan-off cooldown (#1156), a whole-house-fan
    override grace (#1158 M1), and the occupant's own earlier thermostat grace that coordinator Fix D kept running
    after a second change replaced its override (#1216: Cool confirmed, then Off inside Cool's grace). With a
    confirmed override behind it, that grace expiring ends the override, so a pending change is cleared with it
    (timer included); keeping it would leave a pending change with no confirmation timer.
    The engine's expiry branch and both FSM expiry branches call this, so they cannot disagree.
    """
    return confirm_pending and not manual_override_active


def _transition_from_no_grace(
    current_state: OverrideGraceLifecycleState, event: OverrideGraceFsmEvent
) -> OverrideGraceTransition:
    inputs = event.inputs
    kind = event.kind
    confirm, grace = current_state

    if kind == OverrideGraceFsmEventKind.OVERRIDE_DETECTED:
        next_state = _land_after_detection(inputs, grace)
        return OverrideGraceTransition(current_state, next_state, kind, "detected", inputs.now)

    if kind == OverrideGraceFsmEventKind.OVERRIDE_CONFIRM_EXPIRED:
        if confirm != OverrideConfirmState.PENDING:
            return OverrideGraceTransition(current_state, current_state, kind, "unreachable_not_pending", inputs.now)
        path = decide_override_confirm_path(
            setpoint_override=inputs.setpoint_override,
            current_mode=inputs.current_mode or "unknown",
            classification_mode=inputs.classification_mode,
            commanded_mode=inputs.commanded_mode,
        )
        if path == OverrideConfirmPathOutcome.CONFIRM and inputs.grace_would_start:
            next_state = (OverrideConfirmState.IDLE, GraceState.ACTIVE_PROTECTING_OVERRIDE)
        else:
            next_state = (OverrideConfirmState.IDLE, GraceState.NONE)
        return OverrideGraceTransition(current_state, next_state, kind, path.value, inputs.now)

    if kind == OverrideGraceFsmEventKind.MANUAL_OVERRIDE_DURING_PAUSE:
        next_state = _land_after_detection(inputs, grace)
        return OverrideGraceTransition(current_state, next_state, kind, "override_confirmation_started", inputs.now)

    if kind == OverrideGraceFsmEventKind.DASHBOARD_RESUME:
        # resume_from_pause() unconditionally attempts to (re)start grace with
        # trigger="dashboard_resume" — not in GRACE_TRIGGERS_PROTECTING_OVERRIDE — but
        # (Issue #664) only actually starts it if manual grace isn't disabled by config.
        assert not decide_grace_protects_override(_TRIGGER_DASHBOARD_RESUME)
        grace_next = GraceState.ACTIVE_UNPROTECTED if inputs.grace_would_start else GraceState.NONE
        next_state = (confirm, grace_next)
        return OverrideGraceTransition(current_state, next_state, kind, "resumed", inputs.now)

    if kind == OverrideGraceFsmEventKind.OVERRIDE_CANCELLED:
        cancel_outcome = decide_override_cancel_outcome(
            manual_override_active=inputs.manual_override_active,
            fan_override_active=inputs.fan_override_active,
            grace_active=False,
            confirm_pending=current_state[0] == OverrideConfirmState.PENDING,
        )
        next_state = (
            current_state
            if cancel_outcome == OverrideCancelOutcome.NOOP
            else (OverrideConfirmState.IDLE, GraceState.NONE)
        )
        return OverrideGraceTransition(current_state, next_state, kind, cancel_outcome.value, inputs.now)

    # OVERRIDE_SUPERSEDED / GRACE_TIMER_EXPIRED: not reachable with no grace
    # active (supersession requires an active override's grace already
    # running; the timer can't expire with nothing running).
    return OverrideGraceTransition(current_state, current_state, kind, "unreachable_no_grace", inputs.now)


def _transition_from_grace_protecting(
    current_state: OverrideGraceLifecycleState, event: OverrideGraceFsmEvent
) -> OverrideGraceTransition:
    inputs = event.inputs
    kind = event.kind

    if kind == OverrideGraceFsmEventKind.GRACE_TIMER_EXPIRED:
        outcome_str = _grace_expiry_outcome_str(inputs)
        # Same shared rule as the unprotected branch (and the engine's ``_on_grace_expired()``): a press still
        # awaiting confirmation with no confirmed override behind it survives a protecting grace expiring, be it a
        # whole-house-fan override grace (Issue #1158 M1) or a superseded thermostat grace (Issue #1216).
        keep = unprotected_grace_expiry_keeps_pending(
            confirm_pending=current_state[0] == OverrideConfirmState.PENDING,
            manual_override_active=inputs.manual_override_active,
        )
        next_state = (current_state[0] if keep else OverrideConfirmState.IDLE, GraceState.NONE)
        return OverrideGraceTransition(current_state, next_state, kind, outcome_str, inputs.now)

    if kind == OverrideGraceFsmEventKind.OVERRIDE_SUPERSEDED:
        # Issue #282 "Fix D": clear_manual_override() clears override flags but
        # NOT grace (see module docstring's transient orphaned-grace note),
        # then a fresh detection cycle begins.
        next_state = _land_after_detection(inputs, GraceState.ACTIVE_PROTECTING_OVERRIDE)
        return OverrideGraceTransition(current_state, next_state, kind, "superseded", inputs.now)

    if kind == OverrideGraceFsmEventKind.OVERRIDE_CANCELLED:
        outcome = decide_override_cancel_outcome(
            manual_override_active=inputs.manual_override_active,
            fan_override_active=inputs.fan_override_active,
            grace_active=True,
        )
        next_state = (OverrideConfirmState.IDLE, GraceState.NONE)
        return OverrideGraceTransition(current_state, next_state, kind, outcome.value, inputs.now)

    if kind in _DETECTION_KINDS:
        # A second, independent override candidate arrives while a DIFFERENT
        # override's grace already protects (e.g. a fan-only override's grace
        # while a thermostat-mode override is separately being detected).
        # Issue #1158: that includes the occupant's heat/cool press on a door/window-paused
        # thermostat while a whole-house-fan grace (which protects with no thermostat override
        # behind it, FAN_OVERRIDE_DETECTED) is running -- the pause and a protecting grace DO
        # coexist, so this is not a no-op: the press must become a pending confirmation.
        next_state = _land_after_detection(inputs, GraceState.ACTIVE_PROTECTING_OVERRIDE)
        detect_outcome = (
            "detected" if kind == OverrideGraceFsmEventKind.OVERRIDE_DETECTED else "override_confirmation_started"
        )
        return OverrideGraceTransition(current_state, next_state, kind, detect_outcome, inputs.now)

    if kind == OverrideGraceFsmEventKind.OVERRIDE_CONFIRM_EXPIRED and current_state[0] == OverrideConfirmState.PENDING:
        # Issue #1158: a change that became pending under this grace (above) must be able to end, or
        # ``_override_confirm_pending`` would stay True for good. Only the PATH B self-resolve reaches here in
        # production: PATH A (confirm) first runs ``_confirm_override_action()``, whose grace restart clears the
        # running grace's flags, so the FSM sees the no-grace state and lands on a fresh protecting grace there.
        # A self-resolve touches no grace at all, so the running one stays.
        return OverrideGraceTransition(
            current_state,
            (OverrideConfirmState.IDLE, GraceState.ACTIVE_PROTECTING_OVERRIDE),
            kind,
            OverrideConfirmPathOutcome.DISCARD_SELF_RESOLVED.value,
            inputs.now,
        )

    # DASHBOARD_RESUME: resume_from_pause() restarts the grace, and that restart clears a fan-override grace's
    # flags before this event is resolved, so production reaches the no-grace branch; a no-op here is defensive.
    # OVERRIDE_CONFIRM_EXPIRED with nothing pending: unreachable.
    return OverrideGraceTransition(current_state, current_state, kind, "noop_already_protecting", inputs.now)


def _transition_from_grace_unprotected(
    current_state: OverrideGraceLifecycleState, event: OverrideGraceFsmEvent
) -> OverrideGraceTransition:
    inputs = event.inputs
    kind = event.kind
    confirm, _grace = current_state

    if kind == OverrideGraceFsmEventKind.GRACE_TIMER_EXPIRED:
        outcome_str = _grace_expiry_outcome_str(inputs)
        # Issue #1156: this grace is not the occupant's own, so its expiry ends the grace only; a change
        # still inside its confirmation window keeps waiting -- but only under the one rule the engine's
        # ``_on_grace_expired()`` also uses (``unprotected_grace_expiry_keeps_pending``).
        keep = unprotected_grace_expiry_keeps_pending(
            confirm_pending=confirm == OverrideConfirmState.PENDING,
            manual_override_active=inputs.manual_override_active,
        )
        next_state = (confirm if keep else OverrideConfirmState.IDLE, GraceState.NONE)
        return OverrideGraceTransition(current_state, next_state, kind, outcome_str, inputs.now)

    if kind in _DETECTION_KINDS:
        # A possible override is detected while a non-override grace (fan-off,
        # window-close, dashboard-resume) is running — independent flags, no
        # mutual guard between them. Issue #1158: includes a press on a paused thermostat
        # (the door/window FSM has a PAUSED_DURING_GRACE state, so the two do coexist).
        next_state = _land_after_detection(inputs, GraceState.ACTIVE_UNPROTECTED)
        outcome = "detected" if kind == OverrideGraceFsmEventKind.OVERRIDE_DETECTED else "override_confirmation_started"
        return OverrideGraceTransition(current_state, next_state, kind, outcome, inputs.now)

    if kind == OverrideGraceFsmEventKind.OVERRIDE_CONFIRM_EXPIRED:
        if confirm != OverrideConfirmState.PENDING:
            return OverrideGraceTransition(current_state, current_state, kind, "unreachable_not_pending", inputs.now)
        path = decide_override_confirm_path(
            setpoint_override=inputs.setpoint_override,
            current_mode=inputs.current_mode or "unknown",
            classification_mode=inputs.classification_mode,
            commanded_mode=inputs.commanded_mode,
        )
        if path == OverrideConfirmPathOutcome.CONFIRM:
            # _confirm_override() cancels the unprotected grace and starts a fresh
            # protecting one — unless manual grace is disabled by config (Issue #664),
            # in which case _start_grace_period_action() itself no-ops and the prior
            # unprotected grace (cancelled by the same call regardless) does not get
            # replaced by anything.
            next_state = (
                OverrideConfirmState.IDLE,
                GraceState.ACTIVE_PROTECTING_OVERRIDE if inputs.grace_would_start else GraceState.NONE,
            )
        else:
            # PATH B (self-resolve): production never touches grace at all here — the
            # pre-existing, independent unprotected grace (fan-off/window-close/
            # dashboard-resume) is left running untouched.
            next_state = (OverrideConfirmState.IDLE, GraceState.ACTIVE_UNPROTECTED)
        return OverrideGraceTransition(current_state, next_state, kind, path.value, inputs.now)

    if kind == OverrideGraceFsmEventKind.OVERRIDE_CANCELLED:
        grace_cancel_outcome = decide_override_cancel_outcome(
            manual_override_active=inputs.manual_override_active,
            fan_override_active=inputs.fan_override_active,
            grace_active=True,
        )
        next_state = (
            current_state
            if grace_cancel_outcome == OverrideCancelOutcome.NOOP
            else (OverrideConfirmState.IDLE, GraceState.NONE)
        )
        return OverrideGraceTransition(current_state, next_state, kind, grace_cancel_outcome.value, inputs.now)

    # OVERRIDE_SUPERSEDED: requires an active override to supersede, not
    # reachable while unprotected. DASHBOARD_RESUME: guards on paused_by_door; defensive no-op.
    return OverrideGraceTransition(current_state, current_state, kind, "noop_unprotected_grace", inputs.now)


def transition(current_state: OverrideGraceLifecycleState, event: OverrideGraceFsmEvent) -> OverrideGraceTransition:
    """The single entry point: given the current (confirm, grace) state pair and
    an event carrying a live-inputs snapshot, return the next state (and why).

    Dispatches on the grace axis first (the dominant axis — grace outlives or
    is independent of confirm state in most transitions), then the confirm axis
    only where it matters, mirroring ``door_window_fsm.py``'s own precedent of
    collapsing sub-states that share almost all their transition logic.

    ``FAN_OVERRIDE_DETECTED`` (Issue #661) and ``UNPROTECTED_GRACE_STARTED`` (Issue #672)
    are both handled here, before the state-based dispatch, rather than inside any of the
    three ``_transition_from_*`` functions: both are fully idempotent and unconditional on
    origin state in production (``fan_owner.handle_fan_manual_override()`` always lands on
    ``ACTIVE_PROTECTING_OVERRIDE``; ``_legacy_set_grace_flags()`` — the "every other
    trigger" flag-write ``_start_grace_period()`` always performs — always lands on
    ``ACTIVE_UNPROTECTED`` for a non-protecting trigger), so there is no state-dependent
    branching to do, and short-circuiting here keeps ``_land_after_detection()``'s
    thermostat-only confirm-delay model completely untouched by either's different contract.
    """
    if event.kind == OverrideGraceFsmEventKind.FAN_OVERRIDE_DETECTED:
        # Issue #664: "unconditional" means unconditional on ORIGIN STATE — it does not
        # mean grace is guaranteed to actually start; manual_grace_seconds=0 still
        # disables it, same as every other manual-grace-starting transition.
        grace_next = GraceState.ACTIVE_PROTECTING_OVERRIDE if event.inputs.grace_would_start else GraceState.NONE
        next_state = (OverrideConfirmState.IDLE, grace_next)
        return OverrideGraceTransition(
            current_state, next_state, event.kind, "fan_override_immediate", event.inputs.now
        )

    if event.kind == OverrideGraceFsmEventKind.OVERRIDE_RESTORED:
        grace_next = GraceState.ACTIVE_PROTECTING_OVERRIDE if event.inputs.grace_would_start else GraceState.NONE
        return OverrideGraceTransition(
            current_state,
            (OverrideConfirmState.IDLE, grace_next),
            event.kind,
            "override_restored",
            event.inputs.now,
        )

    if event.kind == OverrideGraceFsmEventKind.HVAC_FAN_OVERRIDE_DETECTED:
        grace_next = GraceState.ACTIVE_PROTECTING_OVERRIDE if event.inputs.grace_would_start else GraceState.NONE
        next_state = (current_state[0], grace_next)  # confirm axis preserved
        return OverrideGraceTransition(
            current_state, next_state, event.kind, "hvac_fan_override_keeps_confirm", event.inputs.now
        )

    if event.kind == OverrideGraceFsmEventKind.UNPROTECTED_GRACE_STARTED:
        # Unlike FAN_OVERRIDE_DETECTED, this does NOT consult inputs.grace_would_start:
        # that field is computed by _manual_grace_would_start(), which only ever resolves
        # against the MANUAL grace duration (its own docstring: "every override/grace-
        # modeled event that starts grace uses source='manual'") — but 3 of this event's
        # 4 real triggers (window-close, nat-vent-exit x2) use source="automation". Using
        # it here would silently check the wrong config value. Instead, this event is only
        # ever dispatched by the caller AFTER _start_grace_period_action() has already
        # returned True (a real grace, resolved against the correct source, definitely
        # started) — same established gating convention every other real call site uses
        # (see resume_from_pause()) — so landing unconditionally on ACTIVE_UNPROTECTED is
        # correct by construction, not an assumption.
        #
        # _legacy_set_grace_flags() never touches _override_confirm_pending — preserve
        # whatever confirm state carried over, unlike FAN_OVERRIDE_DETECTED above (which
        # hardcodes IDLE per its own established precedent); only the grace axis changes.
        confirm, _grace = current_state
        next_state = (confirm, GraceState.ACTIVE_UNPROTECTED)
        return OverrideGraceTransition(
            current_state, next_state, event.kind, "unprotected_grace_started", event.inputs.now
        )
    _confirm, grace = current_state
    if grace == GraceState.NONE:
        return _transition_from_no_grace(current_state, event)
    if grace == GraceState.ACTIVE_PROTECTING_OVERRIDE:
        return _transition_from_grace_protecting(current_state, event)
    return _transition_from_grace_unprotected(current_state, event)
