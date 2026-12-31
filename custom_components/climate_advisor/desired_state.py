"""DesiredState — explicit temporal-intention schema (architecture-reset Step 3).

Per the plan's design correction: a pure `decide()` core can't just express
instantaneous HVAC/fan state — today's automation.py schedules 9 distinct
timer mechanisms (revisit, fan min-runtime cycling, override confirm, setpoint
accept-check, setpoint retry/nudge, grace period + restart restore, fan
thermostat backstop, post-fan-on/off setpoint verify) as scattered
`async_call_later` callbacks with their own cancel-flag bookkeeping. Under the
functional-core model, these become DATA the pure core returns — "please
re-evaluate at T", "please retry this setpoint at T", "please hold grace until
T", "please send this notification" — and the shell (still `automation.py`,
still scheduling real timers) becomes a uniform interpreter of that data
instead of 9 bespoke schedulers.

This module started as a DESIGN deliverable (Step 3), not a production
migration — every field traces to one of the 9 real mechanisms enumerated in
the Step-3 status report, nothing invented. All 9 now have their real
BRANCHING decision wired: grace (`decide_grace_start`), revisit-after-action
(`decide_revisit`), the fan thermostat backstop re-arm
(`decide_fan_thermo_backstop`), the override confirm disabled/pending branch
(`decide_override_confirm`), fan min-runtime cycling
(`decide_fan_cycle_on`/`decide_fan_cycle_off`), and — the last of the 9 — the
setpoint accept-check/retry/nudge/backoff family
(`decide_setpoint_retry_action`/`decide_scheduled_write_seq_current`). The
post-fan setpoint verify pair is wired too, via the sibling
`setpoint_verify_decision.py` module (same DATA-not-side-effect pattern, kept
separate since it isn't itself a temporal-schedule type). Scheduling the real
timer, cancelling prior ones, and emitting events always stay the shell's job
— only the branching DECISION moves into pure data.

One deliberate exception: `decide_setpoint_retry_schedule()` (constructing a
`PendingSetpointRetry` with a resolved `at: datetime`) is schema-validated by
`TestDecideSetpointRetrySchedule` but NOT called from automation.py's actual
scheduling. The real retry/nudge delays (900s / 30s) have never depended on
`dt_util.now()` — they are fixed constants, unlike grace/revisit which already
read the wall clock in the pre-refactor code. Deriving the delay via
`(at - now).total_seconds()` here would introduce a new `dt_util.now()` call
into a path that never had one, repeating the exact `decide_fan_cycle_on`/
`decide_fan_cycle_off` pitfall found earlier this session: `dt_util` is a bare,
unpatched `MagicMock` in the tests covering this exact retry/nudge path, so
mocked datetime arithmetic silently returns a `MagicMock`, not a real float,
breaking `async_call_later`'s delay argument. `PendingSetpointRetry` remains a
validated, correctly-shaped schema for this intention; the shell simply keeps
using its own literal delay constants rather than round-tripping them through
a datetime it doesn't otherwise need.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

from .const import UNAVAILABLE_STATES
from .time_utils import instant_after


@dataclass(frozen=True)
class ScheduledReevaluation:
    """ "Please call me back at this time" — covers revisit, fan min-runtime
    cycling, and the fan thermostat backstop (self-rescheduling: the shell
    re-issues a new ScheduledReevaluation each time it handles one).

    Field-by-field correspondence:
      at     -> the real code's `async_call_later(hass, delay_seconds, cb)` delay,
                already resolved to an absolute time by the pure core (which has
                no wall-clock access) — the shell computes `delay = at - now()`.
      reason -> a stable tag identifying WHICH mechanism this is
                ("revisit" | "fan_min_runtime_on" | "fan_min_runtime_off" |
                "fan_min_runtime_retry" | "fan_thermo_backstop"), so the shell
                knows which handler to invoke when it fires — replaces today's
                9 separately-named callback closures with one data-driven dispatch.
    """

    at: datetime
    reason: str


@dataclass(frozen=True)
class PendingSetpointRetry:
    """ "Please verify/retry this setpoint" — covers the setpoint accept-check
    (10s), the nudge-then-retry escalation (30s), and the repeated-rejection
    backoff (900s). All three are really the same underlying intention at
    different delays/attempt counts, currently implemented as 3 separately
    scheduled closures sharing `_write_seq`/`_setpoint_reject_streak` state.

      at              -> resolved absolute retry time
      temperature      -> the setpoint to (re)assert
      mode             -> the hvac_mode to (re)assert it under
      write_seq        -> replaces `self._write_seq` — the shell still needs to
                           know "is this retry stale" (a newer command superseded
                           it), but that comparison becomes a data check against
                           the DesiredState's own sequence number, not an
                           instance-attribute a closure captured at schedule time.
      reject_streak    -> replaces `self._setpoint_reject_streak` — how many
                           consecutive rejections have occurred, so the shell can
                           decide nudge-vs-immediate-retry-vs-give-up without its
                           own separate counter.
    """

    at: datetime
    temperature: float
    mode: str
    write_seq: int
    reject_streak: int


@dataclass(frozen=True)
class GraceUntil:
    """ "Please hold grace until this time, then re-check." Covers both grace
    starting fresh (_start_grace_period) and restoring after an HA restart
    (_reschedule_grace_timer) — the restart case is just this same value
    reconstructed from persisted state, not a different mechanism.

      at             -> absolute grace-expiry time (the real code stores
                         self._grace_end_time as an ISO string for the SAME
                         purpose — this is that value, typed as datetime)
      source         -> "manual" | "automation" — which grace budget/notify
                         config applies (mirrors _start_grace_period's own arg)
      should_notify  -> whether expiry should send a notification (the real
                         code reads this from config at grace-START time and
                         must remember it until expiry — currently an inner
                         closure captures it; here it's plain data)
    """

    at: datetime
    source: str
    should_notify: bool


def decide_grace_start(
    *,
    source: str,
    manual_duration_seconds: float,
    manual_should_notify: bool,
    automation_duration_seconds: float,
    automation_should_notify: bool,
    now: datetime,
) -> GraceUntil | None:
    """Pure reimplementation of _start_grace_period()'s duration/should_notify resolution.

    Architecture-reset Step 2 (session state machine slice) — the first real
    wiring of a DesiredState type into production, not just a paper design.
    Returns None when the resolved duration is <= 0 (grace disabled for that
    source), mirroring the real method's early return in that case. The shell
    (``_start_grace_period()``) still owns all the side effects this decision
    doesn't cover: cancelling prior timers, scheduling the real
    ``async_call_later``, setting instance flags, and emitting the
    ``grace_started`` event.
    """
    if source == "manual":
        duration = manual_duration_seconds
        should_notify = manual_should_notify
    else:
        duration = automation_duration_seconds
        should_notify = automation_should_notify

    if duration <= 0:
        return None

    return GraceUntil(at=instant_after(duration, now=now), source=source, should_notify=should_notify)


@dataclass(frozen=True)
class OverrideConfirmPending:
    """ "Please confirm/reject this detected override at this time." Covers
    _override_confirm_cancel — the window during which a detected thermostat
    change might be transient (reverted) or a real user override.

      at     -> absolute confirm-expiry time
      mode   -> the mode that was detected, to compare against at expiry
    """

    at: datetime
    mode: str


@dataclass(frozen=True)
class SetpointVerify:
    """ "Please re-assert this setpoint at this time." Covers the two 30s
    post-fan-on/off verify timers — Ecobee-class thermostats may revert to
    their own comfort program right after a fan command, so CA re-asserts its
    setpoint shortly after to make sure the correction sticks.

      at            -> absolute verify time
      expected_temp -> the setpoint that should be in effect
      expected_mode -> the hvac_mode that should be in effect
      write_seq     -> same staleness-check purpose as PendingSetpointRetry.write_seq
    """

    at: datetime
    expected_temp: float | None
    expected_mode: str | None
    write_seq: int


@dataclass(frozen=True)
class NotificationRequest:
    """ "Please send this notification." Every _notify() call already IS this
    shape at the call site (message, title, notification_type) — this makes
    that shape a first-class part of DesiredState instead of a side effect
    fired inline mid-decision, so a pure core could express "this decision
    also wants to tell the occupant X" without calling hass.services directly.
    """

    message: str
    title: str
    notification_type: str


@dataclass(frozen=True)
class DesiredState:
    """The full intended state a decision produces — instantaneous AND temporal.

    Instantaneous fields mirror what today's action_log already records
    (climate.set_temperature / set_hvac_mode / fan turn_on/off calls).
    Temporal fields mirror the 9 real timer mechanisms enumerated in the
    Step-3 status report — every one of the dataclasses above traces to a
    specific existing `async_call_later` call site, not an invented concept.

    A None temporal field means "no change to that pending intention" (e.g.
    a decision that doesn't touch grace leaves grace_until unset, rather than
    the shell having to guess whether to cancel an existing timer). The shell
    reconciles DesiredState against actual pending timers the same way it
    already reconciles instantaneous state against the actual thermostat.
    """

    hvac_mode: str | None = None
    setpoint: float | None = None
    setpoint_low: float | None = None
    setpoint_high: float | None = None
    fan_command: str | None = None  # "on" | "off" | None (no change)

    scheduled_reevaluations: tuple[ScheduledReevaluation, ...] = field(default_factory=tuple)
    pending_setpoint_retry: PendingSetpointRetry | None = None
    grace_until: GraceUntil | None = None
    override_confirm_pending: OverrideConfirmPending | None = None
    setpoint_verify: SetpointVerify | None = None
    notifications: tuple[NotificationRequest, ...] = field(default_factory=tuple)


def decide_revisit(*, has_revisit_callback: bool, delay_seconds: float, now: datetime) -> ScheduledReevaluation | None:
    """Pure reimplementation of _schedule_revisit()'s decision: whether to schedule
    a follow-up re-evaluation after an HVAC action, and when.

    Returns None when no revisit callback is registered (mirrors the real
    method's `if not self._revisit_callback: return` early exit) — the shell
    still owns cancelling any prior timer and scheduling the real
    `async_call_later`.
    """
    if not has_revisit_callback:
        return None
    return ScheduledReevaluation(at=instant_after(delay_seconds, now=now), reason="revisit")


def decide_override_confirm(
    *, confirm_seconds: float, detected_mode: str, now: datetime
) -> OverrideConfirmPending | None:
    """Pure reimplementation of start_override_confirmation()'s disabled-vs-pending branch.

    Returns None when confirm_seconds <= 0 (confirmation disabled) — the shell
    interprets None as "accept the override immediately" (calls
    _confirm_override(detected_mode) right away), mirroring the real method's
    own early-return branch. Otherwise returns the pending window to schedule.
    """
    if confirm_seconds <= 0:
        return None
    return OverrideConfirmPending(at=instant_after(confirm_seconds, now=now), mode=detected_mode)


def decide_fan_thermo_backstop(
    *, fan_running: bool, delay_seconds: float, now: datetime
) -> ScheduledReevaluation | None:
    """Pure reimplementation of fan_owner._thermo_backstop_task()'s re-arm decision: the
    backstop timer only reschedules itself while a CA-owned fan is still active.

    Returns None when the fan is no longer running (mirrors the real method's
    `if self._fan_running: fan_owner.start_fan_thermo_backstop()` — only re-arms in
    that case). The shell still owns scheduling the real `async_call_later` and
    invoking `natural_vent.fan_thermostat_check()`/`natural_vent.nat_vent_temperature_check()`.
    """
    if not fan_running:
        return None
    return ScheduledReevaluation(at=instant_after(delay_seconds, now=now), reason="fan_thermo_backstop")


_FAN_MODE_DISABLED = "disabled"  # mirrors const.FAN_MODE_DISABLED — duplicated locally per the
# same import-independence convention nat_vent_gate.py/fan_thermostat_decision.py already use.

# Issue #641: mirrors const.FAN_MIN_TOGGLE_INTERVAL_S (same import-independence convention as
# above). CONF_FAN_MIN_RUNTIME_PER_HOUR's config-flow selector allows 1-59 minutes, but values
# below 5 (short ON segment) or above 55 (short OFF segment) would otherwise compute an on/off
# phase duration shorter than the hard safety floor fan_owner.activate()/fan_owner.deactivate() now
# enforce — every such off/on command would be silently suppressed by that backstop, stranding
# the fan on far longer than the configured cycle intended. Flooring both phase durations here
# keeps this feature's own schedule always compatible with the safety floor, for both new and
# already-persisted configurations, without needing a config-flow-only fix that could only
# protect configs saved after the fix shipped.
_FAN_MIN_TOGGLE_INTERVAL_S = 300.0


class FanCycleOutcome(Enum):
    """The real outcomes fan_owner._cycle_on() can produce."""

    DISABLED = "disabled"  # feature disabled (min_runtime<=0 or fan_mode disabled) — no-op
    OVERRIDE_SUSPENDED = "override_suspended"  # user has manual control — cycle suspended
    ACTIVATE_ALWAYS_ON = "activate_always_on"  # min_runtime>=60 — activate, never schedule off
    ACTIVATE_WITH_OFF_TIMER = "activate_with_off_timer"  # activate, schedule off at min_runtime
    RETRY_LATER = "retry_later"  # fan already active for another reason — retry in 60min


def decide_fan_cycle_on(
    *,
    min_runtime_minutes: float,
    fan_mode: str,
    fan_override_active: bool,
    fan_active: bool,
) -> tuple[FanCycleOutcome, float | None]:
    """Pure reimplementation of fan_owner._cycle_on()'s decision (min-runtime cycling "on" phase).

    Returns (outcome, delay_seconds). delay_seconds is a raw duration (not an
    absolute time) — this mechanism only ever needs a relative re-check delay,
    never wall-clock alignment, so it deliberately does NOT take a `now`
    parameter (unlike decide_grace_start/decide_revisit/etc.) — avoiding a
    dependency on `dt_util.now()` that existing tests mock as a bare
    MagicMock in this specific code path (the original code never called
    dt_util.now() here either, just raw arithmetic on min_runtime).

    delay_seconds is None for DISABLED/OVERRIDE_SUSPENDED/ACTIVATE_ALWAYS_ON
    (nothing further to schedule); for ACTIVATE_WITH_OFF_TIMER it's the
    off-phase re-check delay; for RETRY_LATER it's the 60-minute retry delay.
    The shell owns actually calling fan_owner.activate() when the outcome starts
    with ACTIVATE, and converting delay_seconds into a real async_call_later.
    """
    if min_runtime_minutes <= 0 or fan_mode == _FAN_MODE_DISABLED:
        return FanCycleOutcome.DISABLED, None
    if fan_override_active:
        return FanCycleOutcome.OVERRIDE_SUSPENDED, None
    if not fan_active:
        if min_runtime_minutes >= 60:
            return FanCycleOutcome.ACTIVATE_ALWAYS_ON, None
        # Issue #641: floor the ON-phase duration so the scheduled off-command is never
        # itself suppressed by the fan-toggle rate-limit backstop (see module-level
        # _FAN_MIN_TOGGLE_INTERVAL_S comment above).
        return FanCycleOutcome.ACTIVATE_WITH_OFF_TIMER, max(_FAN_MIN_TOGGLE_INTERVAL_S, min_runtime_minutes * 60.0)
    return FanCycleOutcome.RETRY_LATER, 60.0 * 60.0


def decide_fan_cycle_off(*, fan_min_runtime_active: bool, min_runtime_minutes: float) -> tuple[bool, float]:
    """Pure reimplementation of fan_owner._cycle_off()'s decision (min-runtime cycling "off" phase).

    Returns (should_deactivate, wait_seconds) — wait_seconds is a raw duration,
    same rationale as decide_fan_cycle_on (no `now` parameter needed).
    should_deactivate mirrors the real method's `if fan_owner.min_runtime_active:`
    guard — the shell calls fan_owner.deactivate() only when True. wait_seconds (the
    "on" phase re-check delay) is ALWAYS returned, matching the real method's
    unconditional final `async_call_later` call.

    Issue #641: floored at _FAN_MIN_TOGGLE_INTERVAL_S (same reasoning as
    decide_fan_cycle_on's ACTIVATE_WITH_OFF_TIMER delay) so the subsequent on-command
    is never itself suppressed by the rate-limit backstop.
    """
    wait_seconds = max(_FAN_MIN_TOGGLE_INTERVAL_S, (60.0 - min_runtime_minutes) * 60.0)
    return fan_min_runtime_active, wait_seconds


def decide_setpoint_retry_schedule(
    *,
    temperature: float,
    mode: str,
    write_seq: int,
    reject_streak: int,
    delay_seconds: float,
    now: datetime,
) -> PendingSetpointRetry:
    """Pure construction of the PendingSetpointRetry intention that WOULD represent
    the 900s backoff (`_check_single_setpoint_accepted()`'s REASSERT outcome) or
    the 30s nudge-then-target follow-up (`_retry_callback()`'s NUDGE_THEN_TARGET
    branch) — the same triple (`_retry_seq`/`_retry_temp`/`_retry_mode` in the
    real code) those two real call sites capture before scheduling
    `async_call_later`.

    NOT called from production automation.py — see the module docstring's
    "One deliberate exception" note. Both real delays are literal constants that
    never depended on `dt_util.now()`; this function exists as validated schema
    (proving `PendingSetpointRetry` fits the real data) rather than as a
    production dependency, avoiding a `dt_util.now()`-mocking pitfall.

    Always returns a value (no None case): an unlimited-retry backoff is the
    current, unchanged behavior — this function does not add a give-up path.
    """
    return PendingSetpointRetry(
        at=instant_after(delay_seconds, now=now),
        temperature=temperature,
        mode=mode,
        write_seq=write_seq,
        reject_streak=reject_streak,
    )


class SetpointRetryAction(Enum):
    """The real outcomes _retry_callback() can produce."""

    SUPERSEDED = "superseded"  # a newer command replaced this one; skip entirely
    DIRECT_RETRY = "direct_retry"  # re-send the target setpoint immediately
    NUDGE_THEN_TARGET = "nudge_then_target"  # send a 1-degree nudge now, real target in 30s


def decide_setpoint_retry_action(
    *, current_write_seq: int, retry_write_seq: int, reject_streak: int
) -> SetpointRetryAction:
    """Pure reimplementation of _retry_callback()'s decision: is this retry
    stale, and if not, nudge-first or retry directly.

    Mirrors the real method's `if self._write_seq != _retry_seq: return`
    staleness guard, then `_do_nudge = self._setpoint_reject_streak >= 2`
    (Issue #411: some thermostat integrations dedup a repeated identical
    set_temperature payload, so retrying with the exact same value can never
    succeed — a brief nudge forces the device to recognize a real change
    before the actual target is sent 30s later). The original code precomputed
    `_do_nudge` once at verify time and captured it in the closure; here it is
    re-derived from `reject_streak` at the moment of firing instead, since
    `PendingSetpointRetry` already carries `reject_streak` as data — one fewer
    piece of captured closure state.
    """
    if current_write_seq != retry_write_seq:
        return SetpointRetryAction.SUPERSEDED
    if reject_streak >= 2:
        return SetpointRetryAction.NUDGE_THEN_TARGET
    return SetpointRetryAction.DIRECT_RETRY


def decide_scheduled_write_seq_current(*, current_write_seq: int, target_write_seq: int) -> bool:
    """Pure staleness check shared by every write_seq-tagged scheduled action.

    True means "no newer command has superseded this one, proceed" — used by
    `_send_real_target()`'s own `if self._write_seq != _retry_seq: return`
    guard (the second-stage check after a NUDGE_THEN_TARGET decision), the
    same staleness concept `decide_setpoint_retry_action` checks for the first
    stage, kept as a standalone one-line function since the send-real-target
    site has no nudge/reject_streak branching of its own to combine it with.
    """
    return current_write_seq == target_write_seq


# Issue #1049 (Part of #1048): seconds during which a just-sent successful mode command
# is trusted as in-flight, so the write that immediately follows it does not send a duplicate
# set_hvac_mode while a cloud thermostat's state still echoes the old mode (lag 30-120 s).
MODE_SWITCH_DEDUPE_SECONDS = 120

_EXPLICIT_SWITCH_MODES = frozenset({"heat", "cool"})
_UNREADABLE_LIVE_STATES = UNAVAILABLE_STATES


def decide_explicit_mode_switch(
    *,
    commanded_mode: str,
    live_state: object,
    advertised_modes: tuple[str, ...] | list[str],
    recent_switch_to_mode: bool,
    auto_holds_setpoint: bool = False,
) -> bool:
    """True when a setpoint write must be preceded by an explicit ``climate.set_hvac_mode``.

    Sensi and HA-core ecobee ignore the ``hvac_mode`` kwarg of ``climate.set_temperature``
    (Issue #1048), so the mode embedded in the write never takes effect. Acts ONLY when:
    the commanded mode is single Heat or Cool (post-fan verify can pass off/auto/fan_only);
    the thermostat advertises that mode; the live state is a *real* mode different from the
    commanded one (Off, Auto, heat_cool and the opposite mode all count; None / non-string /
    unavailable / unknown never trigger a mode call); and no successful mode command to this
    same mode went out moments ago. Adds no pause / override / window guard of its own.

    Issue #1756: ``auto_holds_setpoint`` (a read-back already saw this thermostat hold the setpoint in ``auto``)
    skips the Heat switch while live is ``auto`` -- on a Netatmo-like valve that switch is a 30 degC boost.
    """
    if commanded_mode not in _EXPLICIT_SWITCH_MODES:
        return False
    if commanded_mode not in advertised_modes:
        return False
    if not isinstance(live_state, str) or not live_state or live_state in _UNREADABLE_LIVE_STATES:
        return False
    if live_state == commanded_mode:
        return False
    if auto_holds_setpoint and commanded_mode == "heat" and live_state == "auto":
        return False
    return not recent_switch_to_mode


def decide_open_sensor_hold(
    *,
    natural_vent_active: bool,
    whf_owns_hvac: bool,
    any_sensor_settled_open: bool,
) -> bool:
    """True when a monitored door/window is genuinely open and nothing legitimately owns it.

    Issue #1048 (Phase 2): the single definition of the open-window predicate that three
    sites used to hand-write -- ``AutomationEngine._apply_comfort_band()``,
    ``_sync_paused_by_door_with_live_sensors()`` and
    ``door_window_fsm.derive_door_window_lifecycle_state()``'s pause-entry tail.

    Held (True) only when a sensor is open past its OWN delay (a blip is not an open window)
    and neither nat-vent nor a whole-house-fan session owns the HVAC/window relationship
    (they legitimately run with windows open). Callers layer their own extra conditions
    (planned-window period, already-paused, grace) on top.

    Issue #1229: ``any_sensor_settled_open`` is the per-sensor read
    (``AutomationEngine._any_monitored_sensor_settled_open()``). It used to be "any sensor
    open AND nothing pending house-wide", so a second door inside its delay hid a window open
    for hours and heating/cooling ran into it. A dark sensor that last read open still counts
    (#1181: these are hold/restore reads; starting a pause asks the live-open read elsewhere).
    """
    return any_sensor_settled_open and not natural_vent_active and not whf_owns_hvac


_OCCUPANCY_AWAY = "away"  # mirrors const.OCCUPANCY_AWAY
_OCCUPANCY_VACATION = "vacation"  # mirrors const.OCCUPANCY_VACATION
# Same import-independence convention as _FAN_MODE_DISABLED above.


class ScheduledBandGate(Enum):
    """Whether a scheduled/cyclical caller may (re)arm its comfort band right now.

    Issue #498: `apply_classification()` (the real 30-min decision loop) already
    gets this right; `handle_bedtime()`, `handle_morning_wakeup()`, and
    `handle_pre_cool()` each hand-rolled their own partial, drifted copy of the
    same four checks — wakeup's copy was missing the fan-override guard entirely
    (the 06:30 wake-up bug), and none of the three checked paused-by-door at all.
    One shared pure gate, reused by all four call sites, so the checks can't
    drift apart again.
    """

    PROCEED = "proceed"  # safe to compute and arm this handler's band
    DEFER_OCCUPANCY = "defer_occupancy"  # away/vacation setback owns temperature right now
    DEFER_OVERRIDE = "defer_override"  # manual override active, not adopting
    DEFER_PAUSED = "defer_paused"  # paused by an open door/window
    DEFER_NAT_VENT = "defer_nat_vent"  # nat-vent/WHF session currently owns HVAC


def decide_scheduled_band_gate(
    *,
    occupancy_mode: str,
    manual_override_active: bool,
    paused_by_door: bool,
    natural_vent_active: bool,
    whf_owns_hvac: bool,
) -> ScheduledBandGate:
    """Pure gate shared by apply_classification()/handle_bedtime()/handle_morning_wakeup()/
    handle_pre_cool() (Issue #498).

    Check order mirrors apply_classification()'s original inline order (occupancy,
    override, paused-by-door, nat-vent/WHF) so behavior is unchanged for the caller
    that already had all four checks — this is a pure extraction, not a reordering.

    `DEFER_OCCUPANCY` covers both AWAY and VACATION identically: the gate only
    answers "may band-arming proceed?". apply_classification()'s AWAY branch has
    an *additional* action beyond deferring (it calls handle_occupancy_away() to
    reapply the away setback) — that stays the caller's own responsibility, not
    something this gate does, since VACATION has no equivalent extra action and
    the two must not be conflated into one piece of caller logic.

    `whf_owns_hvac` is OR'd with `natural_vent_active` for the same reason
    apply_classification()'s original inline check did (Issue #495): a manually/
    remotely-detected WHF session sets `fan_owner.pre_fan_hvac_mode` via
    `fan_owner.suppress_hvac()` without setting `natural_vent.active` (a manual
    override isn't a nat-vent decision), so both flags must be checked to catch
    every case where the whole-house fan currently owns the thermostat.
    """
    if occupancy_mode in (_OCCUPANCY_AWAY, _OCCUPANCY_VACATION):
        return ScheduledBandGate.DEFER_OCCUPANCY
    if manual_override_active:
        return ScheduledBandGate.DEFER_OVERRIDE
    if paused_by_door:
        return ScheduledBandGate.DEFER_PAUSED
    if natural_vent_active or whf_owns_hvac:
        return ScheduledBandGate.DEFER_NAT_VENT
    return ScheduledBandGate.PROCEED
