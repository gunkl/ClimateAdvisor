"""Natural ventilation: open windows, and the fan that helps, cool the home instead of the air conditioning.

This part decides when a session starts and when it ends (too cold, away and too warm, outdoor air no longer cooler, the
occupant's own choice), keeps what it must remember of a session, and says what happens to the thermostat at each end.
It runs the fan through the fan's owner (``host.fan``). A window that stays open after a session is paused for by the
engine. The rules are in ``nat_vent_fsm``, ``nat_vent_gate`` and ``nat_vent_exit`` (pure).
Spec: ``docs/nat-vent-lifecycle-spec.md``.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from . import i18n
from .classifier import DayClassification
from .code_words import mode_w
from .comfort_band import (
    resolve_active_band,
)
from .comfort_periods import comfort_setting
from .const import (
    CONF_FAN_MODE,
    CONF_NAT_VENT_HYSTERESIS_F,
    CONF_NAT_VENT_REACTIVATION_LOCKOUT_S,
    CONF_NAT_VENT_SOFT_START_ENABLED,
    CONF_NATURAL_VENT_DELTA,
    CONF_SLEEP_COOL,
    CONF_SLEEP_HEAT,
    DEFAULT_COMFORT_COOL,
    DEFAULT_COMFORT_HEAT,
    DEFAULT_NAT_VENT_SOFT_START_ENABLED,
    DEFAULT_NATURAL_VENT_DELTA,
    DEFAULT_SLEEP_COOL,
    FAN_MIN_TOGGLE_INTERVAL_S,
    FAN_MODE_BOTH,
    FAN_MODE_DISABLED,
    FAN_MODE_HVAC,
    FAN_MODE_WHOLE_HOUSE,
    MIN_VIABLE_NAT_VENT_HOURS,
    NAT_VENT_EXIT_SUSTAIN_S,
    NAT_VENT_HEAT_VETO_REPORT_INTERVAL_S,
    NAT_VENT_HYSTERESIS_F,
    NAT_VENT_REACTIVATION_LOCKOUT_S,
    NAT_VENT_RECENT_HEAT_WINDOW_H,
    OCCUPANCY_AWAY,
    OCCUPANCY_VACATION,
    PEAK_DECLINE_MARGIN_F,
)
from .hvac_command_result import ComfortModeWrite, HvacCommandResult, mode_write_fields
from .record_text import _R, _nest
from .schedule_times import _in_sleep_window

if TYPE_CHECKING:
    from .automation import AutomationEngine
    from .door_window_fsm import DoorWindowFsmEventKind
    from .nat_vent_fsm import NatVentFsmInputs, NatVentTransition
    from .whf_signal import WhfSignalFacts

from .bedtime_window_advice import VETO_BEDTIME_CLOSE_WINDOWS
from .confirmed_transition import is_confirmed as _is_transition_confirmed
from .confirmed_transition import resolve_candidate_since as _resolve_candidate_since
from .engine_inputs import (
    EngineFacts,
)
from .engine_part import EngineHost, EnginePart
from .fan_owner import (
    FanCommandResult,
    FanOwner,
    _fan_archetype_requires_open_sensor,
    _fan_device_label,
    _fan_transition_text,
)
from .fan_thermostat_decision import (
    FanThermostatInputs,
    FanThermostatOutcome,
    _resolve_vent_floor,
    decide_fan_thermostat_check,
)
from .heat_or_cool import HeatOrCool
from .humidity_facts import (
    HumidAirVerdict,
    humid_air_ceiling_from_config,
)
from .hvac_action import is_hvac_compressor_active
from .lifecycle_events import LifecycleEventType
from .nat_vent_cycling import NatVentBand, NatVentCyclingInputs, decide_nat_vent_cycling, nat_vent_band
from .nat_vent_exit import (
    NatVentExitDecision,
    NatVentExitInputs,
    NatVentExitReason,
    decide_nat_vent_exit,
)
from .nat_vent_fsm import overheat_bypasses_grace as _overheat_bypasses_grace
from .nat_vent_gate import (
    FORECAST_PEAK_ABOVE_THRESHOLD,
    HEAT_SIDE_VETO_REASONS,
    HUMID_AIR,
    NO_COOLING_DAY,
    OUTDOOR_AIR,
    RECENT_HEATING,
    NatVentGateInputs,
    NatVentSoftStartGateInputs,
    NatVentStartVeto,
    NatVentStartVetoInputs,
    decide_nat_vent_soft_start_gate,
    explain_nat_vent_gate,
    resolve_vent_rate,
)
from .nat_vent_lifecycle import (
    NatVentLifecycleInputs,
    NatVentLifecycleState,
    derive_nat_vent_lifecycle_state,
)
from .nat_vent_reactivation_lockout import is_reactivation_locked_out
from .radiator_stop import RadiatorStop
from .record_text import msg_text
from .source_router import (
    SourceRouter,
)
from .time_utils import seconds_since
from .whf_safety_enforcer import WhfSafetyEnforcer
from .window_cooling import WindowCooling

_LOGGER = logging.getLogger(__name__)

# Issue #1132: the FanCommandResult values meaning "the fan-ON command did NOT take effect, so the
# pre-await nat-vent activation decision is stale". ONE definition shared by
# apply_nat_vent_fsm_state_after_activation() (decides whether a session is recorded) and
# _nat_vent_activation_applied() (decides whether a door/window pause may be cleared) so the two can
# never disagree about "did the activation work".
# Issue #1140 (#1142 D1): the fan never started because there is no working fan (not configured, or the
# command was refused at run time: read-back gave up #1050, HVAC-fan restriction #835, no "on" fan mode
# #893). No session is recorded; an open window then pauses HVAC like any other (household rule 3).
_NAT_VENT_NO_WORKING_FAN_RESULTS = frozenset({FanCommandResult.DISABLED, FanCommandResult.SUPPRESSED})

# Issue #1304: DRY_RUN (observe-only, nothing sent) records no session either -- the idle-open / grace re-checks simply
# ask again next tick, and a door/window pause recorded with automation on is kept (the thermostat is still Off).
_NAT_VENT_ACTIVATION_NOT_APPLIED = (
    frozenset(
        {
            FanCommandResult.OVERRIDDEN,
            FanCommandResult.RATE_LIMITED_NEW,
            FanCommandResult.RATE_LIMITED_DUP,
            FanCommandResult.DRY_RUN,
        }
    )
    | _NAT_VENT_NO_WORKING_FAN_RESULTS
)


@dataclass(frozen=True)
class NatVentStartProfile:
    """The per-site knobs of the ONE nat-vent start question "may a fan session start now?" (Issue #1142).

    The decision itself is the nat-vent FSM's (``nat_vent_fsm._transition_from_inactive``: override, grace,
    reactivation lockout, full gate, soft start, "a fan exists", forecast-peak and thermal-floor guards).
    ``NaturalVentilation.nat_vent_start_decision()`` only builds the FSM inputs from a profile and asks; a site
    differs from another in nothing but these fields. Not a second decision function.

    * ``hysteresis``: ``None`` reads the configured value; ``0.0`` is the "fresh open" sites that never applied it.
    * ``grace_active``: ``None`` reads the live flag; ``False`` when the caller already decided the grace question.
    * ``paused_by_door``: ``None`` reads the live flag (applies the reactivation lockout while paused);
      ``False`` for the sites that deliberately never consult the lockout.
    * ``apply_reactivation_floor``: use the sleep-aware reactivation floor (sites re-arming a session that ran).
    * ``live_lifecycle_state``: ask from the live nat-vent state; ``False`` asks the pure entry question from INACTIVE
      (a second window opening during a live session must not route through the exit chain).
    * ``soft_start``: whether a soft start may start a session here (also needs the config switch).
    * ``humid_guard``: whether the humid-air guard (Issue #1691, #1507 H1) is asked; False only for the "Next
      Automation" prediction, whose future hours have no humidity.
    * ``fan_ownership``: whether the occupant's fan override and fan-off hold are asked (Issue #1940). False only for
      the Whole-house fan recommended signal, which says whether the fan would help, whoever runs it. The occupant's
      thermostat override is asked either way.
    """

    name: str
    hysteresis: float | None = None
    grace_active: bool | None = None
    paused_by_door: bool | None = None
    apply_reactivation_floor: bool = False
    live_lifecycle_state: bool = False
    soft_start: bool = True
    humid_guard: bool = True
    fan_ownership: bool = True


# The window-open handler: a fresh open, hysteresis never applied, the grace question already answered above it.
NAT_VENT_START_WINDOW_OPEN = NatVentStartProfile("window_open", hysteresis=0.0, grace_active=False)

# The grace-expiry re-check: hysteresis never applied, the lockout never consulted (grace just ended).
NAT_VENT_START_GRACE_RECHECK = NatVentStartProfile(
    "grace_recheck", hysteresis=0.0, paused_by_door=False, apply_reactivation_floor=True
)

# The idle-open re-entry (a sensor open while HVAC idles) and the paused-by-door reactivation: re-arming a session
# that already ran, so the sleep-aware floor and the configured hysteresis apply and the lockout is consulted.
NAT_VENT_START_IDLE_OPEN = NatVentStartProfile("idle_open", apply_reactivation_floor=True, live_lifecycle_state=True)

NAT_VENT_START_PAUSED_REACTIVATION = NatVentStartProfile(
    "paused_reactivation", apply_reactivation_floor=True, live_lifecycle_state=True
)

# The routine re-check and the comfort-band guard: "if I pause now, will the paused-by-door reactivation start a fan
# session on the next check?" -- the same question as the reactivation site, asked as if the pause were already
# recorded (``paused_by_door=True`` applies the lockout), from the pure entry state.
NAT_VENT_START_ROUTINE_RECHECK = NatVentStartProfile(
    "routine_recheck", paused_by_door=True, apply_reactivation_floor=True
)

# The "Next Automation" card's "Natural ventilation at HH:MM" prediction: the engine's idle-open / paused-reactivation
# question asked at a FUTURE time (``at=``) on forecast temperatures. The scan already starts after any grace (the card
# defers to the grace end), so the live grace flag is read as ended; override, lockout and the start guards stay live.
NAT_VENT_START_PREDICTION = NatVentStartProfile(
    "prediction", grace_active=False, apply_reactivation_floor=True, humid_guard=False
)

# Issue #1940: the "Whole-house fan recommended" signal. The routine re-check's question (sleep-aware reactivation
# floor, configured hysteresis, the reactivation lockout applied as if paused, start guards and soft start on, from the
# pure entry state) with the fan's ownership left out: the occupant's fan override and fan-off hold and Climate
# Advisor's own graces decide who acts, not whether outdoor air would help.
NAT_VENT_START_SIGNAL = NatVentStartProfile(
    "signal", grace_active=False, paused_by_door=True, apply_reactivation_floor=True, fan_ownership=False
)


def nat_vent_start_fields(before: str, hold: ComfortModeWrite) -> dict[str, Any]:
    """The ``sensor_opened`` (natural_ventilation) fields of every nat-vent start row (Issues #1597 / #1606).

    ``before`` is the thermostat mode read just before the fan start; ``hold`` is
    ``apply_nat_vent_hvac_state()``'s record of what the thermostat holds afterwards.
    """
    return {"hvac_mode_before": before, "hvac_mode_set": mode_write_fields(hold, nested=True)}


class NaturalVentilationHost(EngineHost):
    """What natural ventilation may ask of the engine besides."""

    async def advise_close_windows_if_too_warm(self) -> None:
        await self._engine._advise_close_windows_if_too_warm()

    def any_monitored_sensor_holding_open(self) -> bool:
        return self._engine._any_monitored_sensor_holding_open()

    def any_monitored_sensor_open(self) -> bool:
        return self._engine._any_monitored_sensor_open()

    def any_monitored_sensor_open_and_settled(self) -> bool:
        return self._engine._any_monitored_sensor_open_and_settled()

    def any_monitored_sensor_settled_open(self) -> bool:
        return self._engine._any_monitored_sensor_settled_open()

    def arm_open_window_off_retry(self, result: HvacCommandResult | None, *, reason: str, session: str) -> None:
        self._engine._arm_open_window_off_retry(result, reason=reason, session=session)

    @property
    def bedtime_advice_provider(self) -> Callable[..., Any] | None:
        return getattr(self._engine, "_bedtime_advice_provider", None)  # getattr: tests build engines via __new__

    def control_model(self) -> dict:
        return self._engine._control_model()

    @property
    def current_classification(self) -> DayClassification | None:
        return getattr(self._engine, "_current_classification", None)

    def decision_pass(self, method_name: str) -> contextlib.AbstractAsyncContextManager[None]:
        return self._engine._decision_pass(method_name)

    def emit_boolean_transition(
        self,
        *,
        before: bool,
        after: bool,
        started: LifecycleEventType,
        ended: LifecycleEventType,
        detail: str | None,
        caller: str,
    ) -> None:
        self._engine._emit_boolean_transition(
            before=before, after=after, started=started, ended=ended, detail=detail, caller=caller
        )

    @property
    def emit_event(self) -> Any | None:
        return self._engine._emit_event_callback

    def facts(self, now: datetime) -> EngineFacts:
        return self._engine._facts(now)

    @property
    def fan(self) -> FanOwner:
        return self._engine.fan_owner

    @property
    def fan_running(self) -> bool:
        return self._engine._fan_running

    def fan_start_blind(self) -> bool:
        return self._engine.fan_limits.fan_start_blind()

    @property
    def fireplace_lock(self) -> bool:
        return bool(getattr(self._engine, "_fireplace_lock", False))

    @property
    def grace_active(self) -> bool:
        return self._engine._grace_active

    @property
    def grace_end_time(self) -> str | None:
        return self._engine._grace_end_time

    def grace_log_fields(self, trigger: str | None, source: str | None, end_iso: str | None) -> str:
        return self._engine._grace_log_fields(trigger, source, end_iso)

    @property
    def heat_or_cool(self) -> HeatOrCool:
        return self._engine.heat_or_cool

    async def hold_thermostat_off_for_open_window(self, reason: str) -> bool | None:
        return await self._engine._hold_thermostat_off_for_open_window(reason)

    def holding_door_pause(self) -> contextlib.AbstractContextManager[None]:
        return self._engine._holding_door_pause()

    def humid_air_blocks_fan_start(self, *, starter: str) -> bool:
        return self._engine.fan_limits.humid_air_blocks_fan_start(starter=starter)

    def humid_air_verdict(self) -> HumidAirVerdict:
        return self._engine.fan_limits.humid_air_verdict()

    def indoor_temp_f(self) -> float | None:
        return self._engine._get_indoor_temp_f()

    def keep_pause_after_refused_reactivation(
        self, activation_result: FanCommandResult, outdoor: float | None, indoor: float | None
    ) -> None:
        self._engine._keep_pause_after_refused_reactivation(activation_result, outdoor, indoor)

    @property
    def last_grace_trigger(self) -> str | None:
        return self._engine._last_grace_trigger

    @property
    def last_mode_write(self) -> Any:
        return self._engine._last_mode_write

    @property
    def last_outdoor_temp(self) -> float | None:
        return self._engine._last_outdoor_temp

    @property
    def last_resume_source(self) -> str | None:
        return self._engine._last_resume_source

    def manual_change_protected(self) -> bool:
        return self._engine._manual_change_protected()

    @property
    def manual_override_active(self) -> bool:
        return self._engine._manual_override_active

    @property
    def manual_override_mode(self) -> str | None:
        return self._engine._manual_override_mode

    def mode_change_context(self, reason: str) -> contextlib.AbstractContextManager[None]:
        return self._engine._mode_change_context(reason)

    def note_deferred_to_protected_change(self) -> None:
        self._engine._note_deferred_to_protected_change()

    def outdoor_air_blocked(self) -> bool:
        return self._engine.fan_limits.outdoor_air_blocked()

    def outdoor_air_blocks_fan_start(self, *, starter: str) -> bool:
        return self._engine.fan_limits.outdoor_air_blocks_fan_start(starter=starter)

    @property
    def override_confirm_pending(self) -> bool:
        return self._engine._override_confirm_pending

    @property
    def paused_with_hvac_already_off(self) -> bool:
        return self._engine._paused_with_hvac_already_off

    @property
    def pre_pause_mode(self) -> str | None:
        return self._engine._pre_pause_mode

    @property
    def radiator(self) -> RadiatorStop:
        return self._engine.radiator

    def report_humid_air_skip(
        self,
        reason: str | None,
        indoor_dp_f: float | None,
        outdoor_dp_f: float | None,
        ceiling_f: float | None,
        starter: str,
    ) -> None:
        self._engine.fan_limits.report_humid_air_skip(reason, indoor_dp_f, outdoor_dp_f, ceiling_f, starter)

    def report_outdoor_air_skip(self, starter: str) -> None:
        self._engine.fan_limits.report_outdoor_air_skip(starter)

    def resolve_door_window_pause_flags(self, *, kind: DoorWindowFsmEventKind) -> None:
        self._engine._resolve_door_window_pause_flags(kind=kind)

    @property
    def role(self) -> str:
        return self._engine.role

    @property
    def sensor_debounce_pending(self) -> bool:
        return self._engine._sensor_debounce_pending

    @property
    def sensor_open_settled(self) -> Callable[[], bool] | None:
        """The coordinator's answer to "does a sensor read open past its own delay?"; None before it is connected."""
        return getattr(self._engine, "_sensor_open_settled_callback", None)

    def set_door_pause(self, paused: bool) -> None:
        self._engine.set_door_pause(paused)

    async def set_hvac_mode(self, mode: str, *, reason: str | i18n.Msg) -> HvacCommandResult:
        return await self._engine._set_hvac_mode(mode, reason=reason)

    def set_pause_origin(self, entity: str | None, since: datetime | None) -> None:
        self._engine.set_pause_origin(entity, since)

    def set_pause_restore_mode(self, mode: str | None) -> None:
        self._engine.set_pause_restore_mode(mode)

    async def set_temperature_for_mode(
        self, c: DayClassification, *, reason: str | i18n.Msg
    ) -> HvacCommandResult | None:
        return await self._engine._set_temperature_for_mode(c, reason=reason)

    @property
    def source_router(self) -> SourceRouter | None:
        return self._engine.source_router

    def spawn_whf_task(self, coro: Any) -> Any:
        return self._engine._spawn_whf_task(coro)

    def start_automation_grace_unless_restore_unsent(self, trigger: str, *results: HvacCommandResult | None) -> None:
        self._engine._start_automation_grace_unless_restore_unsent(trigger, *results)

    def t(self, value_f: float) -> str:
        return self._engine._t(value_f)

    def tdp(self, delta_f: float) -> i18n.TempDelta:
        return self._engine._tdp(delta_f)

    def thermostat_mode_now(self) -> str:
        return self._engine._thermostat_mode_now()

    def tp(self, value_f: float | None) -> i18n.Temp:
        return self._engine._tp(value_f)

    @property
    def whf_safety(self) -> WhfSafetyEnforcer:
        return self._engine.whf_safety

    @property
    def window_cooling(self) -> WindowCooling:
        return self._engine.window_cooling

    def zone_hvac_action(self) -> str | None:
        return self._engine.zone_hvac_action()


class NaturalVentilation(EnginePart):
    """Natural ventilation: whether a session runs, how it starts, how it ends."""

    host: NaturalVentilationHost

    def __init__(self, engine: AutomationEngine) -> None:
        super().__init__(engine)
        self.host = NaturalVentilationHost(engine)
        self._narrow_sleep_vent_logged_on: str | None = None  # Issue #1514: the night the narrow-band note was logged
        # Issue #1095: last (outcome, reasons) _log_nat_vent_eval() emitted — INFO only when it
        # changes so a steady "skipped" state logs once per change, not every 30-min cycle.
        self._last_nat_vent_eval_key: tuple[str, str] | None = None
        self._floor_skip_logged_for: str | None = None
        # Issue #1872: the last heat-side start refusal reported (reason, when), so one reason is one Activity row.
        self._heat_veto_reported: tuple[str, datetime] | None = None
        # Natural ventilation mode (Issue #73)
        self.active: bool = False
        # Timestamp of last outdoor-warm exit (outdoor ≥ indoor → pause).
        # Used for hysteresis lockout. Not serialized — resets on HA restart (acceptable for 5-min window).
        self.outdoor_exit_time: datetime | None = None
        # Issue #821: sustain-confirmation state for decide_nat_vent_exit()'s 5
        # non-manual-override exit reasons — shared between both call sites
        # (check_natural_vent_conditions()'s slow loop and nat_vent_temperature_check()'s
        # fast loop), since both are deciding the same underlying "should this session
        # exit" question, just at different cadences. See confirmed_transition.py and
        # _confirm_nat_vent_exit() below. Not persisted across restarts (matches
        # outdoor_exit_time's precedent) — reset whenever a fresh nat-vent
        # session starts so stale
        # state from a prior session can never be mistaken for sustained confirmation
        # in a new one.
        self._nat_vent_exit_candidate_reason: NatVentExitReason | None = None
        self._nat_vent_exit_candidate_since: datetime | None = None
        # Nat-vent soft-start sub-mode (Issue #540, scoped from #533): qualifies WHY an
        # active nat-vent session was entered — True when entered via the parity/
        # past-peak soft-start gate rather than the full bulk-cooling gate. Coexists with
        # ``active`` the same way _grace_protects_override coexists with
        # _grace_active: same top-level state, a distinct qualifying sub-flag. Cleared
        # alongside every ``active = False`` assignment (see exit_nat_vent()
        # and its documented bypass sites).
        self.soft_start: bool = False
        # Issue #1142: one 'close the windows' push per blower ventilation session.
        self.close_windows_advised: bool = False
        # Issue #1195: timer that finishes a closed-window nat-vent exit the 5-minute fan-toggle floor deferred.
        self._nat_vent_closed_exit_retry_cancel: Any | None = None
        # Issue #1195: bumped on every nat-vent session start/end (_decision_pass); the retry only acts on the
        # session that was live when it was scheduled.
        self._nat_vent_session_seq: int = 0
        # (event_type, event_payload) of the exit the pending retry will complete; kept across a re-schedule.
        self._nat_vent_closed_exit_pending: tuple[str | None, dict[str, Any] | None] | None = None

    def decision_facts(self, facts: EngineFacts) -> contextlib.AbstractContextManager[None]:
        """The zone's facts for one call into this part (``engine_inputs.decide`` asks the object it calls)."""
        return self.host.decision_facts(facts)

    def cleanup(self) -> None:
        """Cancel the timer of this part."""
        self.cancel_closed_exit_retry()

    def cancel_closed_exit_retry(self) -> None:
        """The deferred end of a session with every window shut is not run."""
        if self._nat_vent_closed_exit_retry_cancel:
            self._nat_vent_closed_exit_retry_cancel()
            self._nat_vent_closed_exit_retry_cancel = None

    def note_session_boundary(self) -> None:
        """A session started or ended during the engine's last decision pass."""
        # Issue #1195: a session boundary invalidates a pending closed-window exit retry --
        # it belongs to the session that just ended and must never end a new one.
        self._nat_vent_session_seq += 1
        self.cancel_closed_exit_retry()
        # Issue #1095: a session start/end ends the previous "not engaged" streak;
        # the next block after it is a NEW event and must log at INFO again.
        self.log_next_refusal()

    def log_next_refusal(self) -> None:
        """Whatever keeps a session from starting next is logged at INFO again (Issue #1095)."""
        self._last_nat_vent_eval_key = None

    def restart_exit_confirmation(self) -> None:
        """A fresh session: a reason to end it seen during an earlier one no longer counts (Issue #821)."""
        self._nat_vent_exit_candidate_reason = None
        self._nat_vent_exit_candidate_since = None

    def note_close_windows_advised(self) -> None:
        """The occupant was asked to close the windows during this session: not asked again (Issue #1142)."""
        self.close_windows_advised = True

    # ------------------------------------------------------------------
    # Issue #1443: engine-owned state the coordinator reports into. The coordinator decides WHEN (an observation or a
    # correction); the engine performs the write, so no module outside automation.py assigns an engine private.
    # ------------------------------------------------------------------

    def _occupant_heat_recent(self, now: datetime) -> bool:
        """The occupant's own heat change is in force, or was made within the recent-heating window (Issue #1872).

        The live override flag (cleared by a restart unless re-armed) or the mode-change ring buffer's user entries
        (which survive a restart)."""
        if self.host.manual_override_active and str(self.host.manual_override_mode or "").lower() == "heat":
            return True
        minutes = self.host.heat_or_cool.minutes_since_mode_set("heat", now, reasons=frozenset({"user"}))
        return minutes is not None and minutes <= NAT_VENT_RECENT_HEAT_WINDOW_H * 60.0

    async def stand_down_whf_for_override_conflict(
        self,
        *,
        mode: str | None,
        indoor_temp: float | None,
        event_source: str | None,
    ) -> None:
        """End an active WHF/nat-vent session because a manual HVAC-mode override just
        physically conflicts with it (Issue #714/#748).

        This is the single, shared implementation of the "manual override to an active mode
        detected while WHF owns HVAC — stand the session down immediately" rule. It used to be
        copy-pasted at four call sites (immediate override detection, nat-vent-exit tick,
        nat-vent-temp-check tick, fan-thermostat-check tick) — Issue #748's investigation
        found that duplication was the reason a later, unrelated fix (Issue #486's RF-remote-
        timer-absolute guard) could silently defeat this rule at some call sites without being
        caught: there was no single place to audit both behaviors together. Do not re-duplicate
        this at a new call site — call this method instead.

        Deliberately does NOT call ``exit_nat_vent()``: that function's sensors-closed branch
        restores ``fan_owner.pre_fan_hvac_mode`` (the mode captured BEFORE nat-vent started) via
        ``_set_hvac_mode()``, which has no override awareness of its own and would silently
        overwrite the user's just-set mode right back — the exact bug this rule closes.

        Passes ``safety=True`` to ``fan_owner.deactivate()`` (Issue #1144, superseding Issue #748's
        ``bypass_absolute_override``): this is a hard AC/WHF mutex, not routine automation
        second-guessing an RF remote timer — last setting placed wins, unconditionally, no
        matter what mechanism is currently protecting the losing device. ``safety`` also keys
        the stop on the fan's PHYSICAL state, so an override-only fan (``fan_owner.active=False``
        while physically running) is actually turned off instead of reported ALREADY_IN_STATE.
        """
        result = await self.host.fan.deactivate(
            reason=_R("reason_manual_override_ending_free_cooling", mode=mode_w(str(mode))),
            restore_hvac=False,
            release_suppression=True,
            emit_event=False,
            safety=True,
        )
        # Issue #931: flags clear only once this result is known (see
        # end_nat_vent_session()) — previously cleared unconditionally before this
        # call, which is what the caller at start_override_confirmation() used to also
        # do synchronously for the fire-and-forget dispatch case (see that call site's
        # updated comment for why the "observe it ended within the same tick" property
        # is no longer guaranteed there).
        self.end_nat_vent_session(result)
        self.host.fan.end_fan_override_for_rule2_stop(result)
        if result is FanCommandResult.DRY_RUN:
            # Issue #1304: observe-only sent no stop; the session continues and no exit row is written.
            _LOGGER.info(
                "[DRY RUN] Nat-vent would end for the manual override to %s — nothing sent, session kept role=%s",
                mode,
                self.host.role,
            )
            return
        if self.host.emit_event:
            payload = {
                "indoor_temp": indoor_temp,
                "override_mode": mode,
                "fan_device": _fan_device_label(self.host.config),
                "fan_mode_change": _fan_transition_text(self.host.config, activating=False),
            }
            if event_source is not None:
                payload["source"] = event_source
            self.host.emit_event("nat_vent_manual_override_exit", payload)

    def blower_session_holds_hvac_off(self) -> bool:
        """A thermostat-blower ventilation session is running with a monitored window open (Issue #1142 D7).

        The condition under which no heat/cool band may be armed: the session is live, the fan is the thermostat
        blower, a monitored sensor is holding open, and the occupant's own thermostat change is not in force.
        """
        return bool(
            self.active
            and self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) == FAN_MODE_HVAC
            and self.host.any_monitored_sensor_holding_open()
            and not self.host.manual_change_protected()
        )

    async def check_natural_vent_conditions(self) -> None:
        """Re-evaluate natural ventilation vs pause when temperatures change.

        Called by coordinator on each _async_update_data when sensors are open.
        Mirrors the monitoring logic in tools/simulate.py ClimateSimulator.
        """
        async with self.host.decision_pass("check_natural_vent_conditions"):
            # Issue #523: _paused_by_door alone is no longer a reliable "HVAC was actively
            # interrupted" signal — handle_door_window_open()/_pause_for_door_window() now
            # correctly set it even when HVAC was already off (nothing to interrupt, no
            # grace/resume timer ever starts). Without _actively_paused, that flag-only case
            # would permanently block this idle-open re-evaluation loop below (Issue #244/
            # #402/#504) since nothing else would ever re-trigger it.
            _actively_paused = self.host.paused_by_door and not self.host.paused_with_hvac_already_off
            if not (_actively_paused or self.active):
                # Comfort-ceiling override (Issue #134): if grace is active and indoor has
                # risen above comfort_cool, allow re-evaluation so nat-vent can engage.
                # Grace still blocks rapid door-open/close cycling below the comfort ceiling.
                # Issue #1205: that override is for CA's OWN graces only -- never the occupant's fan-off hold.
                _indoor = self.host.indoor_temp_f()
                _cool = float(comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL))
                # Issue #244: a contact sensor open while HVAC is idle (door opened with
                # nothing to pause) must still be re-evaluated so nat-vent can engage when
                # outdoor later cools below indoor — otherwise the occupant misses free
                # evening cooling. Restricted to HVAC-not-actively-calling so we never fight
                # active heating/cooling.
                #
                # Issue #402 fix: originally this required the thermostat's armed MODE to be
                # literally "off". But _apply_comfort_band() legitimately arms "cool" mode as a
                # ceiling backstop once nat-vent releases HVAC ownership (so the compressor can
                # save the day if the breeze alone can't hold the ceiling) — and that backstop
                # arming was permanently blocking this reactivation path even though the
                # compressor was never actually running (hvac_action stayed "idle" because
                # indoor never reached the armed ceiling). Check hvac_action instead of the
                # armed mode: as long as the compressor isn't ACTIVELY calling for heat/cool,
                # passive/free WHF re-evaluation should still be allowed to resume.
                _hvac_state_244 = self.host.hass.states.get(self.host.climate_entity)
                _hvac_action_244 = (
                    str(_hvac_state_244.attributes.get("hvac_action", "")).lower() if _hvac_state_244 else ""
                )
                if self.host.source_router is not None:  # Issue #1546: a compressor running on either source counts
                    _hvac_action_244 = self.host.zone_hvac_action() or ""
                _hvac_off_244 = (
                    _hvac_state_244 is None
                    or getattr(_hvac_state_244, "state", "off") == "off"
                    or not is_hvac_compressor_active(_hvac_action_244)
                )
                if self.host.source_router is not None:
                    _hvac_off_244 = not is_hvac_compressor_active(_hvac_action_244)
                # Issue #504: re-read of #244 confirmed it was about a sensor open ALL DAY
                # never getting re-evaluated once outdoor cools later — not about reacting
                # within milliseconds of a fresh open. Gate on the same CONF_SENSOR_DEBOUNCE
                # settle window that already governs the pause decision (handle_door_window_open),
                # instead of the raw instantaneous sensor state. A sensor that's been open long
                # enough for #244's scenario to matter has long since cleared its debounce timer,
                # so this is a no-op for #244 — it only blocks reacting to a sensor still
                # bouncing/settling (was previously indistinguishable from a real, stable open).
                # Issue #620: _idle_open must not bypass an active grace period — grace exists
                # specifically to gate nat-vent re-activation (docs/grace-periods-spec.md:79,95),
                # and this widening (Issue #244/#402/#504) was the one path that never checked
                # it. The comfort-ceiling exception beside it (Issue #134) is untouched — genuine
                # overheating during grace still re-engages nat-vent.
                #
                # Issue #757 Phase 6 Step 5 fix: _idle_open must also not bypass a fresh
                # reactivation lockout. Before Step 5, nat_vent_temperature_check()'s fast
                # per-tick exit chain only recognized comfort-floor exits, so an AWAY_CEILING
                # exit could only ever happen via THIS function's own exit-chain below — and
                # entry/exit are mutually exclusive within one call (this precondition block
                # only runs when nat-vent is NOT active), so there was no way to reach here
                # moments after an away-ceiling exit in the same tick. Step 5 made the fast
                # per-tick exit chain recognize AWAY_CEILING too, so a real production tick can
                # now exit via that fast path and then, in the SAME event, reach this idle-open
                # re-entry gate with sensors still open — decide_nat_vent_gate() has no
                # occupancy awareness, and an away-ceiling exit changes none of the outdoor/
                # indoor/comfort_heat inputs it checks (unlike every other exit reason, whose
                # own trigger condition inherently makes immediate re-entry impossible).
                # Reusing the general-purpose reactivation-lockout mechanism (now armed by
                # AWAY_CEILING exits too, see that branch's own comment) rather than adding a
                # new occupancy-specific entry guard — nat-vent activation is deliberately NOT
                # occupancy-gated in general (see golden scenario
                # away_natvent_activates_free_cooling's own regression-proof notes); this is a
                # generic "don't immediately re-enter right after any recent exit" cooldown,
                # the same protection paused-by-door reactivation already has.
                _sensor_open_244 = self.host.any_monitored_sensor_open()
                _locked_out_244 = is_reactivation_locked_out(
                    outdoor_exit_time=self.outdoor_exit_time,
                    now=dt_util.now(),
                    lockout_seconds=float(
                        self.host.config.get(CONF_NAT_VENT_REACTIVATION_LOCKOUT_S, NAT_VENT_REACTIVATION_LOCKOUT_S)
                    ),
                )
                # Issue #1289: "is the house open?" is asked PER SENSOR -- one sensor reading open (not dark,
                # #1181) past its OWN delay suffices. The old house-wide ``not _sensor_debounce_pending`` let a
                # second door inside its delay hide a window open for hours and postponed free cooling.
                _settled_open_1289 = self.host.any_monitored_sensor_open_and_settled()
                # Issue #1540 (owner household rule 3, #1142: no heat or cool with a window open past its debounce,
                # except the occupant's own override): a calling compressor no longer blocks this re-check. #244 kept
                # it out "so we never fight active heating/cooling" -- written when running HVAC into an open window
                # was allowed. Once the opening has settled, heat or cool running into it is exactly what rule 3
                # forbids, so the free-cooling start below must be allowed to take over (it turns the HVAC off when
                # the fan starts). Seen once harness thermostats reported hvac_action (#1537): a window opened while
                # the AC cooled, the fan-on was deferred by the anti-cycling limit (#935), and the retry was skipped
                # with reason hvac_calling, so the AC kept cooling into the open window and the fan never started.
                # The occupant's override still wins: the start decision refuses while it is active (nat_vent_fsm
                # override_active), and grace and the reactivation lockout still gate as before. Heat and cool alike:
                # a furnace calling below the floor is refused by the start decision's own floor.
                _idle_open = (
                    _sensor_open_244 and _settled_open_1289 and not self.host.grace_active and not _locked_out_244
                )
                # Issue #1205: the #134 overheat bypass is for CA's own graces; the occupant's fan-off hold wins.
                # ONE predicate (nat_vent_fsm.overheat_bypasses_grace) shared with the FSM's grace short-circuit.
                _hot_bypass = _overheat_bypasses_grace(
                    grace_active=self.host.grace_active,
                    fan_off_hold_active=self.host.fan.off_hold_active(),
                    indoor=_indoor,
                    comfort_cool=_cool,
                )
                if self.host.fan.off_hold_active():
                    self.host.fan.log_fan_off_hold_beats_ceiling_bypass(indoor=_indoor, comfort_cool=_cool)
                if not (_hot_bypass or _idle_open):
                    # Issue #1095: this was a silent return. Name every blocker that is true so
                    # the occupant/developer can see WHY nat-vent was not evaluated (e.g. a
                    # fan-off grace period holding it back) instead of inferring it.
                    _blockers = [
                        name
                        for name, active in (
                            ("no_sensor_open", not _sensor_open_244),
                            # Issue #1540: a calling compressor is reported, but only beside a real blocker.
                            ("hvac_calling", not _hvac_off_244 and not _idle_open),
                            # Issue #1289: open, but no open sensor is past its own delay yet.
                            ("sensor_debounce_pending", _sensor_open_244 and not _settled_open_1289),
                            ("grace_active", self.host.grace_active),
                            ("reactivation_lockout", _locked_out_244),
                        )
                        if active
                    ]
                    self._log_nat_vent_eval(
                        "skipped",
                        _blockers or ["precondition_not_met"],
                        **(
                            {
                                "grace": self.host.grace_log_fields(
                                    self.host.last_grace_trigger, self.host.last_resume_source, self.host.grace_end_time
                                )
                            }
                            if self.host.grace_active
                            else {}
                        ),
                        indoor=_indoor,
                        outdoor=self.host.last_outdoor_temp,
                        comfort_cool=_cool,
                        paused_by_door=self.host.paused_by_door,
                    )
                    return

            outdoor = self.host.last_outdoor_temp
            # Issue #608: computed unconditionally (not only inside the
            # `if active:` exit-chain block below) because the
            # later paused-reactivation-lockout check also reads it, matching the
            # original code's own unconditional read at its outdoor-rise-exit site.
            indoor = self.host.indoor_temp_f()
            comfort_cool = float(comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL))
            nat_vent_delta = float(self.host.config.get(CONF_NATURAL_VENT_DELTA, DEFAULT_NATURAL_VENT_DELTA))
            threshold = comfort_cool + nat_vent_delta

            # Issue #134: comfort-ceiling re-entry during grace — neither flag is True but
            # indoor has risen above comfort_cool. Check nat-vent conditions directly.
            # (_actively_paused computed above — same value, condition unchanged in between.)
            if not (_actively_paused or self.active):
                _indoor = self.host.indoor_temp_f()
                _comfort_heat = self.nat_vent_reactivation_floor()
                _hysteresis = float(self.host.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F))
                # Issue #411 Pass 4: this was a 4th hand-copied instance of the shared
                # reactivation gate (found after the initial 3-site extraction) — folded
                # into the old reactivation gate (#1142) for consistency, not left as a copy.
                #
                # Issue #757 Phase 6 Step 5: both the full-gate reactivation and the
                # soft-start sub-gate below are decided by a single
                # nat_vent_fsm.transition() call instead of the two hand-sequenced legacy
                # calls — same priority order (decide_nat_vent_gate() first,
                # decide_nat_vent_soft_start_gate() only if that fails), same pure
                # functions underneath. The former legacy ``elif`` chain (a direct
                # ``_paused_by_door``/``is_reactivation_locked_out()`` check, then
                # the old reactivation gate (#1142), then ``_nat_vent_may_soft_start()``) is
                # provably subsumed by this FSM branch's own ``to_state`` handling —
                # the FSM's ``_transition_from_inactive()`` already applies the identical
                # reactivation-lockout check (``PAUSED_REACTIVATION_LOCKOUT``) before ever
                # considering ``ACTIVE_FULL_GATE``/``ACTIVE_SOFT_START``, so a locked-out
                # or non-qualifying case simply falls through with no matching ``if/elif``
                # below and this block does nothing — the same externally-observable
                # outcome as the deleted legacy branches.
                # Issue #1142: the ONE start question with this site's profile (``NAT_VENT_START_IDLE_OPEN``):
                # asked from the live lifecycle state, the real ``_paused_by_door`` (Issue #696: the
                # PAUSED_REACTIVATION_LOCKOUT branch applies here as it does at the paused-reactivation site),
                # the sleep-aware floor, start guards on, soft start per ``CONF_NAT_VENT_SOFT_START_ENABLED``
                # (resolved inside the helper, so the caller-side patch that used to downgrade it is gone).
                _fsm_result = self.nat_vent_start_decision(NAT_VENT_START_IDLE_OPEN, indoor=_indoor, outdoor=outdoor)
                _to_state = _fsm_result.to_state

                # Issue #757 Phase 6 Step 5: the former legacy ``elif`` chain here (a
                # direct ``_paused_by_door``/``is_reactivation_locked_out()`` check, then
                # the old reactivation gate (#1142), then ``_nat_vent_may_soft_start()``) is
                # provably subsumed by ``_to_state`` above — ``_transition_from_inactive()``
                # (nat_vent_fsm.py) already applies the identical reactivation-lockout
                # check (``PAUSED_REACTIVATION_LOCKOUT``) before ever considering
                # ``ACTIVE_FULL_GATE``/``ACTIVE_SOFT_START``, so a locked-out or
                # non-qualifying case leaves ``_to_state`` at neither branch below and
                # this block does nothing — the same externally-observable outcome the
                # deleted legacy branches produced.
                if _to_state == NatVentLifecycleState.ACTIVE_FULL_GATE:
                    # Issue #1606: the mode the thermostat held when ventilation restarted (for the row below).
                    _reeval_mode_before = self.host.thermostat_mode_now()
                    _activation_result = await self.start_nat_vent_fan(
                        start_idle=_fsm_result.fan_should_be_active is False,  # Issue #1876
                        reason=_R(
                            "reason_nv_reengaged",
                            outdoor=self.host.tp(outdoor),
                            indoor=self.host.tp(_indoor),
                            hysteresis=self.host.tdp(_hysteresis),
                            heat=self.host.tp(_comfort_heat),
                            threshold=self.host.tp(threshold),
                        ),
                    )
                    # Preserve _paused_by_door across the apply: legacy's
                    # `active = True` write at this site never
                    # touched _paused_by_door, but _apply_nat_vent_fsm_state()'s
                    # projection unconditionally clears it (it only reads True from
                    # PAUSED_REACTIVATION_LOCKOUT). Without this, a caller that enters
                    # here with _paused_by_door=True (e.g. also
                    # _paused_with_hvac_already_off=True) would flip to
                    # _paused_by_door=False, an incoherent pair legacy never produced.
                    #
                    # Issue #706 (Bug F): routed through
                    # apply_nat_vent_fsm_state_after_activation() — an override
                    # arriving during the await above must not be silently overwritten.
                    # Issue #1205: a same-handler restore is not the pause ending.
                    with self.host.holding_door_pause():
                        self.apply_nat_vent_fsm_state_after_activation(_to_state, _activation_result)
                    # Issue #1140: no working fan -> no session and nothing to report. (Deferred and
                    # overridden commands keep their pre-#1140 reporting; see handle_door_window_open().)
                    # Issue #1304: observe-only (DRY_RUN) sent nothing and recorded no session -> no row either.
                    if _activation_result not in _NAT_VENT_NO_WORKING_FAN_RESULTS | {FanCommandResult.DRY_RUN}:
                        _reeval_hold = await self.apply_nat_vent_hvac_state()
                        # Issue #244: emit so the re-evaluation activation is visible in the
                        # event log / timeline / AI report (previously this path was silent).
                        # Issue #1606: with what the thermostat holds now, like the window-open start row.
                        if self.host.emit_event:
                            self.host.emit_event(
                                "sensor_opened",
                                {
                                    "entity": "natural_vent_reeval",
                                    "result": "natural_ventilation",
                                    "trigger": "open_door_reeval",
                                    **nat_vent_start_fields(_reeval_mode_before, _reeval_hold),
                                    **self.nat_vent_idle_start_fields(_activation_result),  # Issue #1876
                                },
                            )
                elif _to_state == NatVentLifecycleState.ACTIVE_SOFT_START:
                    _LOGGER.info(
                        "Nat-vent soft-start entered: outdoor %.1f°F <= indoor %.1f°F,"
                        " past today's peak %.1f°F by >= %.1f°F, indoor > comfort_heat %.1f°F",
                        outdoor,
                        _indoor,
                        self.host.facts(dt_util.now()).outdoor_today_peak or 0.0,
                        PEAK_DECLINE_MARGIN_F,
                        _comfort_heat,
                    )
                    _activation_result = await self.start_nat_vent_fan(
                        reason=_R("reason_nv_soft_start", outdoor=self.host.tp(outdoor), indoor=self.host.tp(_indoor)),
                        start_idle=_fsm_result.fan_should_be_active is False,  # Issue #1876
                    )
                    # Preserve _paused_by_door across the apply — see the matching
                    # comment on the ACTIVE_FULL_GATE branch above for the rationale.
                    # Issue #706 (Bug F): same override-race guard as the
                    # ACTIVE_FULL_GATE branch above.
                    # Issue #1205: a same-handler restore is not the pause ending.
                    with self.host.holding_door_pause():
                        self.apply_nat_vent_fsm_state_after_activation(_to_state, _activation_result)
                    if _activation_result not in _NAT_VENT_NO_WORKING_FAN_RESULTS | {FanCommandResult.DRY_RUN}:
                        await self.apply_nat_vent_hvac_state()
                        if self.host.emit_event:
                            self.host.emit_event(
                                "nat_vent_soft_start_entered",
                                {
                                    "outdoor": outdoor,
                                    "indoor": _indoor,
                                    "outdoor_today_peak": self.host.facts(dt_util.now()).outdoor_today_peak,
                                    "comfort_heat": _comfort_heat,
                                    "decline_margin_f": PEAK_DECLINE_MARGIN_F,
                                },
                            )
                else:
                    # Issue #1095: the FSM said no — previously silent.
                    self.log_nat_vent_not_engaged(
                        _to_state,
                        indoor=_indoor,
                        outdoor=outdoor,
                        comfort_heat=_comfort_heat,
                        comfort_cool=comfort_cool,
                        nat_vent_delta=nat_vent_delta,
                        hysteresis=_hysteresis,
                        threshold=threshold,
                        veto=_fsm_result.veto,
                    )
                return

            # Issue #540: soft-start → full nat-vent upgrade. Once an active soft-start
            # session's outdoor/indoor delta independently clears the full bulk-cooling
            # gate, drop the qualifier — the session itself (fan, HVAC suppression, exit
            # hierarchy) is already running unchanged; only the status label changes.
            #
            # Issue #757 Phase 6 Step 5: this upgrade check is computed once, together
            # with the exit-chain decision immediately below, via a single
            # ``nat_vent_fsm.transition()`` call — the same pure escalation check
            # (Issue #540, mirrored into ``nat_vent_fsm.py``), read from one shared
            # place. The former legacy twin here (a direct call to the old reactivation gate, deleted in #1142
            # call, run only while non-authoritative) has been removed — see the
            # ``soft_start:`` block below (formerly gated on
            # ``_natvent_fsm_authoritative`` too) for the surviving single path.

            # Issue #608 (Block 5 Phase 2): the 4-check priority-ordered exit chain
            # (comfort-floor, away-ceiling, outdoor-rise, ceiling-threshold)
            # previously inline here now lives in
            # nat_vent_exit.decide_nat_vent_exit() — same conditions, same
            # priority order, differentially validated (tests/test_nat_vent_exit.py
            # + unchanged golden/pending assertions on these exact exit events).
            # Side effects (fan/HVAC calls, event emission, logging) stay here;
            # only the branching condition moved.
            if self.active:
                comfort_heat = float(comfort_setting(self.host.config, "comfort_heat", DEFAULT_COMFORT_HEAT))
                indoor = self.host.indoor_temp_f()
                if indoor is not None and comfort_cool is not None and indoor > comfort_cool:
                    if self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) == FAN_MODE_HVAC:
                        # Issue #1142 D7: blower mode never cools into an open window (the AC-assist band and the
                        # ODE ceiling guard's escalation are both off while ventilating); the remedy is the
                        # occupant's: close the windows.
                        await self.host.advise_close_windows_if_too_warm()
                    else:
                        # Issue #247: the ODE ceiling guard ESCALATES to AC on the classification cycle when
                        # indoor breaches the ceiling under active nat-vent (its three-condition dormancy lifts),
                        # so this is an informational heads-up, not a stuck state.
                        _LOGGER.info(
                            "Nat-vent active but indoor %.1fF > comfort_cool %.1fF --"
                            " ceiling guard will escalate to AC this classification cycle",
                            indoor,
                            comfort_cool,
                        )

                # Issue #757 Phase 6 Step 5: the soft-start escalation check (skipped
                # above) is computed here via nat_vent_fsm.transition() instead of the
                # hand-duplicated inline copy (now removed). The exit-chain decision
                # immediately below is unchanged either way — it already called this
                # same pure decide_nat_vent_exit() function directly, so there is
                # nothing to swap there; the FSM's own transition() calls the identical
                # function with the identical inputs (see tools/sim_harness's
                # nat_vent_fsm_decision_compare.py for the equivalence proof).
                if self.soft_start:
                    from .nat_vent_fsm import NatVentFsmEvent, NatVentFsmEventKind
                    from .nat_vent_fsm import transition as _nat_vent_transition

                    _fsm_current_state = self.nat_vent_lifecycle_state
                    _fsm_inputs = self.build_nat_vent_fsm_inputs(now=dt_util.now(), indoor=indoor, outdoor=outdoor)
                    _fsm_result = _nat_vent_transition(
                        _fsm_current_state, NatVentFsmEvent(kind=NatVentFsmEventKind.TICK, inputs=_fsm_inputs)
                    )
                    if (
                        _fsm_current_state == NatVentLifecycleState.ACTIVE_SOFT_START
                        and _fsm_result.to_state == NatVentLifecycleState.ACTIVE_FULL_GATE
                    ):
                        self.soft_start = False
                        _LOGGER.info(
                            "Nat-vent soft-start upgraded to full free-cooling (FSM-authoritative):"
                            " outdoor %.1f°F, indoor %.1f°F",
                            outdoor if outdoor is not None else 0.0,
                            indoor if indoor is not None else 0.0,
                        )

                exit_decision = decide_nat_vent_exit(
                    NatVentExitInputs(
                        indoor=indoor,
                        outdoor=outdoor,
                        comfort_heat_raw=comfort_heat,
                        sleep_heat=float(self.host.config.get(CONF_SLEEP_HEAT, comfort_heat)),
                        in_sleep_window=_in_sleep_window(dt_util.now(), self.host.config),
                        hysteresis=float(self.host.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F)),
                        comfort_cool=comfort_cool,
                        nat_vent_delta=nat_vent_delta,
                        occupancy_mode=self.host.occupancy_mode,
                        manual_override_active=self.host.manual_override_active,
                        manual_override_mode=self.host.manual_override_mode,
                    )
                )

                # Issue #821: sustain-confirmation — a candidate exit reason must read
                # true continuously for NAT_VENT_EXIT_SUSTAIN_S before it commits (see
                # _confirm_nat_vent_exit()'s own docstring for the live-data root cause
                # this closes). MANUAL_OVERRIDE_CONFLICT and NONE are exempt/no-op
                # inside that helper. An unconfirmed candidate is treated as NONE this
                # tick — the session continues, exactly as if nothing had matched.
                if not self._confirm_nat_vent_exit(exit_decision.reason, dt_util.now()):
                    exit_decision = NatVentExitDecision(reason=NatVentExitReason.NONE)

                if exit_decision.reason == NatVentExitReason.MANUAL_OVERRIDE_CONFLICT:
                    # Issue #714: a manual override to an active HVAC mode structurally
                    # conflicts with WHF/nat-vent — end the session immediately. Deliberately
                    # does NOT call exit_nat_vent() here: that function's sensors-closed
                    # branch restores fan_owner.pre_fan_hvac_mode (the mode captured BEFORE nat-vent
                    # started) via _set_hvac_mode(), which has no override awareness of its
                    # own and would silently overwrite the user's just-set mode right back —
                    # the exact bug this fix closes. Release suppression without writing any
                    # mode; the thermostat already reads the user's chosen mode and that's
                    # exactly where it should stay.
                    _LOGGER.info(
                        "Nat-vent exit: manual override to %s conflicts with WHF — ending free"
                        " cooling session (indoor %.1f°F)",
                        self.host.manual_override_mode,
                        indoor if indoor is not None else 0.0,
                    )
                    await self.stand_down_whf_for_override_conflict(
                        mode=self.host.manual_override_mode,
                        indoor_temp=indoor,
                        event_source=None,
                    )
                    return

                if (
                    exit_decision.reason == NatVentExitReason.COMFORT_FLOOR
                    and self.host.any_monitored_sensor_settled_open()
                ):
                    # Issue #1142 D4 (mirror of the fast loop, which already routes this exit through
                    # exit_nat_vent()): with a window still open the comfort restore below would write heat/cool
                    # into it (rule 3) and record no pause. The choke point ends the session, records the window
                    # pause and leaves the thermostat Off; closing the window re-arms comfort in one write.
                    _LOGGER.info(
                        "Natural vent exit (comfort floor, window still open): indoor %.1f°F ≤ floor %.1f°F --"
                        " pausing instead of restoring comfort",
                        indoor,
                        exit_decision.vent_floor,
                    )
                    await self.exit_nat_vent(
                        reason=_R(
                            "reason_nv_exit_why",
                            why=i18n.Msg(
                                "activity.reason_why_indoor_le_comfort_floor",
                                indoor=self.host.tp(indoor),
                                floor=self.host.tp(exit_decision.vent_floor),
                            ),
                        ),
                        set_outdoor_exit_time=True,
                        event_type="nat_vent_comfort_floor_exit",
                        event_payload={
                            "indoor_temp": indoor,
                            "comfort_heat": exit_decision.vent_floor,
                            "fan_device": _fan_device_label(self.host.config),
                            "fan_mode_change": _fan_transition_text(self.host.config, activating=False),
                        },
                    )
                    return

                if exit_decision.reason == NatVentExitReason.COMFORT_FLOOR:
                    # Issue #1605: routed through the shared exit_nat_vent() choke point (windows closed here; the
                    # window-open case is the branch above). It used to hand-roll the exit and, on a fan-off deferred
                    # by the 5-minute floor (#641), still restored and started the "nat_vent_exit_resume" grace with
                    # the session live -- the #1141 defect exit_nat_vent() already fixed. The choke point applies the
                    # #1141 rule (restore + grace only once the session ended; a deferral is recorded and retried),
                    # the occupant-change protection (#1147), the observe-only rule (#1304), the reactivation lockout
                    # (#739: set_outdoor_exit_time) and the #821 family dwell, and emits the row after the decision.
                    # Issue #1066 (F4) / #1208: with a classification the selector writes mode + setpoint in one
                    # switch, so the blind pre-fan mode replay is skipped (no cool-then-heat double write).
                    await self.exit_nat_vent(
                        reason=_R(
                            "reason_nv_exit_why",
                            why=i18n.Msg(
                                "activity.reason_why_indoor_le_comfort_floor",
                                indoor=self.host.tp(indoor),
                                floor=self.host.tp(exit_decision.vent_floor),
                            ),
                        ),
                        set_outdoor_exit_time=True,
                        event_type="nat_vent_comfort_floor_exit",
                        event_payload={
                            "indoor_temp": indoor,
                            "comfort_heat": exit_decision.vent_floor,
                            "fan_mode_change": _fan_transition_text(self.host.config, activating=False),
                            "fan_device": _fan_device_label(self.host.config),
                        },
                        replay_pre_fan_mode=not self.host.current_classification,
                    )
                    return

                if exit_decision.reason == NatVentExitReason.AWAY_CEILING:
                    _LOGGER.info(
                        "Nat-vent away-mode ceiling exit: indoor %.1fF >= comfort_cool %.1fF while away",
                        indoor,
                        comfort_cool,
                    )
                    if self.host.any_monitored_sensor_settled_open():
                        # Issue #1142 D8: with a window still open this exit used to stop the fan and let the
                        # restore send `cool` at the comfort setpoint into it (never the away setback, no pause
                        # recorded). Same as the outdoor-rise exit: end the session, record the window pause, leave
                        # the thermostat Off; the away setback lands when the window closes.
                        await self.exit_nat_vent(
                            reason=_R("reason_nv_away_ceiling_window_open"),
                            set_outdoor_exit_time=True,
                            event_type="nat_vent_away_ceiling_exit",
                            event_payload={
                                "indoor": indoor,
                                "comfort_cool": comfort_cool,
                                "fan_device": _fan_device_label(self.host.config),
                            },
                        )
                        return
                    # Issue #757 Phase 6 Step 5 fix: arms the same reactivation-lockout
                    # timer every other exit reason already arms (via exit_nat_vent()'s
                    # set_outdoor_exit_time — this branch bypasses that choke point, so
                    # it must set the field directly). Without this, the idle-open
                    # reactivation gate (Issue #244/#402/#504) could immediately
                    # re-activate nat-vent moments later with indoor still at/above the
                    # ceiling — decide_nat_vent_gate() has no occupancy awareness and the
                    # ceiling exit changes none of the outdoor/indoor/comfort_heat inputs
                    # it checks, unlike every other exit reason, whose own trigger
                    # condition inherently makes immediate re-entry impossible. Confirmed
                    # live via golden scenario away_natvent_exits_at_comfort_ceiling:
                    # nat-vent never actually stopped, flip-flopping right at the ceiling
                    # it was supposed to protect.
                    self.outdoor_exit_time = dt_util.now()
                    self.host.heat_or_cool.arm_comfort_family("cooling", dt_util.now())  # Issue #821 Design §4
                    _away_ceiling_result = await self.host.fan.deactivate(reason=_R("reason_nv_away_ceiling"))
                    # Issue #931: flags clear only once the result above is known — see
                    # end_nat_vent_session().
                    self.end_nat_vent_session(_away_ceiling_result)
                    if _away_ceiling_result is FanCommandResult.DRY_RUN:
                        return  # Issue #1304: observe-only sent no stop; the session continues, no exit row
                    # Do NOT pause -- just let away setback handle HVAC
                    # Issue #649: skip emitting a duplicate report for a repeat block within
                    # an already-reported deferral window (same reasoning as exit_nat_vent()'s
                    # centralized handling — this branch doesn't route through that function,
                    # since away-mode ceiling exit intentionally has no pause/grace machinery).
                    if self.host.emit_event and _away_ceiling_result is not FanCommandResult.RATE_LIMITED_DUP:
                        _away_ceiling_payload = {
                            "indoor": indoor,
                            "comfort_cool": comfort_cool,
                            "fan_device": _fan_device_label(self.host.config),
                        }
                        if _away_ceiling_result is FanCommandResult.RATE_LIMITED_NEW:
                            _away_ceiling_payload["fan_mode_change"] = self.host.fan.deferred_fan_mode_change_marker()
                        self.host.emit_event("nat_vent_away_ceiling_exit", _away_ceiling_payload)
                    return

                if exit_decision.reason == NatVentExitReason.OUTDOOR_RISE:
                    _LOGGER.info(
                        "Natural vent exit: outdoor %.1f°F >= indoor %.1f°F — airflow reversed",
                        outdoor,
                        indoor,
                    )
                    # set_outdoor_exit_time=True: the original exit reason this lockout was
                    # built for (Issue #115/#411). Issue #641 later extended the same
                    # treatment to CEILING_THRESHOLD below, once it was found to hand off
                    # into the identical paused-reactivation race.
                    # Issue #690: boundary is now non-strict (>=, via is_outdoor_rise_exit()) —
                    # this text is user-visible on the Debug tab via _last_action_reason.
                    await self.exit_nat_vent(
                        reason=_R(
                            "reason_nv_exit_airflow_reversed",
                            why=i18n.Msg(
                                "activity.reason_why_outdoor_ge_indoor",
                                outdoor=self.host.tp(outdoor),
                                indoor=self.host.tp(indoor),
                            ),
                        ),
                        set_outdoor_exit_time=True,
                        event_type="nat_vent_outdoor_rise_exit",
                        event_payload={
                            "outdoor": outdoor,
                            "indoor": indoor,
                            "fan_device": _fan_device_label(self.host.config),
                            "fan_mode_change": _fan_transition_text(self.host.config, activating=False),
                        },
                    )
                    return

                if exit_decision.reason == NatVentExitReason.CEILING_THRESHOLD:
                    # Issue #411: routing this through exit_nat_vent() is an intentional behavior
                    # change, not a no-op refactor -- this path previously never captured
                    # _pre_pause_mode before pausing (unlike the door-open pause path). It now does,
                    # via exit_nat_vent()'s sensor-open branch.
                    _LOGGER.info(
                        "Natural vent exit: outdoor %.1f°F > threshold %.1f°F",
                        outdoor,
                        threshold,
                    )
                    # Issue #641: same lockout gap and same fix as the outdoor-rise exit
                    # above — the reactivation gate's own ceiling_ok = outdoor < threshold
                    # check is the exact complementary boundary, so outdoor hovering near
                    # threshold can flip-flop this exit against reactivation identically.
                    # Issue #666: event_type was missing here — the sibling exit branch in
                    # this function (OUTDOOR_RISE above) and fan_thermostat_check()'s own
                    # equivalent outdoor-exit branch all pass
                    # "nat_vent_outdoor_rise_exit" (added project-wide by Issue #649, add1b8f
                    # — this call site was the one sibling it missed). event_type is kept
                    # here for the general event_log/notification machinery even though the
                    # two shadow-diagnostic event registries this originally fed (Issue #647's
                    # nat-vent one, Issue #647's door/window one) have both since been removed
                    # (Phase 6 Steps 4-5, graduation).
                    await self.exit_nat_vent(
                        reason=_R(
                            "reason_nv_exit_outdoor_above_threshold",
                            outdoor=self.host.tp(outdoor),
                            threshold=self.host.tp(threshold),
                        ),
                        set_outdoor_exit_time=True,
                        event_type="nat_vent_outdoor_rise_exit",
                        event_payload={
                            "outdoor": outdoor,
                            "indoor": indoor,
                            "fan_device": _fan_device_label(self.host.config),
                            "fan_mode_change": _fan_transition_text(self.host.config, activating=False),
                        },
                    )
                    return

            if self.host.paused_by_door and (outdoor is None or indoor is None):
                # Issue #1095: used to fall off the end of the method with no trace.
                self._log_nat_vent_eval(
                    "skipped",
                    ["temperature_unavailable"],
                    paused_by_door=True,
                    indoor=indoor,
                    outdoor=outdoor,
                )
            if self.host.paused_by_door and outdoor is not None and indoor is not None:
                hysteresis = float(self.host.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F))
                lockout_s = float(
                    self.host.config.get(CONF_NAT_VENT_REACTIVATION_LOCKOUT_S, NAT_VENT_REACTIVATION_LOCKOUT_S)
                )
                comfort_heat = self.nat_vent_reactivation_floor()

                # Issue #757 Phase 6 Step 5: the lockout check, full-gate reactivation,
                # and soft-start sub-gate below are all decided by a single
                # nat_vent_fsm.transition() call — the FSM's PAUSED_REACTIVATION_LOCKOUT
                # branch re-implements the same is_reactivation_locked_out() check this
                # block used to call directly. The former legacy twin here (a direct
                # is_reactivation_locked_out() call, then the old reactivation gate (#1142), then
                # _nat_vent_may_soft_start()) is provably subsumed by the FSM's own
                # PAUSED_REACTIVATION_LOCKOUT transition and has been removed.
                # Issue #1142: the ONE start question with this site's profile
                # (``NAT_VENT_START_PAUSED_REACTIVATION``): live lifecycle state, the real ``_paused_by_door``
                # (the lockout applies), the sleep-aware floor, start guards on, soft start per config.
                _fsm_result = self.nat_vent_start_decision(
                    NAT_VENT_START_PAUSED_REACTIVATION, indoor=indoor, outdoor=outdoor
                )
                _to_state = _fsm_result.to_state

                _starts = _to_state in (NatVentLifecycleState.ACTIVE_FULL_GATE, NatVentLifecycleState.ACTIVE_SOFT_START)
                if _starts and self.no_live_open_sensor_for_start():
                    # Issue #1181/#1289: the pause may be held by a dark sensor (last reading open), and this check
                    # may run on a refresh caused by a door still inside its delay. Neither STARTS the fan: a start
                    # needs a sensor that reads open past its own delay. The pause stays (rule 3).
                    _LOGGER.info(
                        "Nat-vent reactivation while paused skipped: no monitored door/window reads open past its"
                        " delay (dark or still inside its delay) -- door/window pause kept"
                    )
                    return

                if _to_state == NatVentLifecycleState.PAUSED_REACTIVATION_LOCKOUT:
                    _lockout_check_now = dt_util.now()
                    if self.outdoor_exit_time is not None:
                        elapsed = seconds_since(self.outdoor_exit_time, now=_lockout_check_now)
                        _LOGGER.debug(
                            "Nat vent paused-by-door: lockout active — %.0fs elapsed of %.0fs (%.0fs remaining)",
                            elapsed,
                            lockout_s,
                            lockout_s - elapsed,
                        )
                    # Issue #1095: the DEBUG line above is per-tick detail; this is the INFO-on-change record.
                    self.log_nat_vent_not_engaged(
                        _to_state,
                        indoor=indoor,
                        outdoor=outdoor,
                        comfort_heat=comfort_heat,
                        comfort_cool=float(comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL)),
                        nat_vent_delta=float(self.host.config.get(CONF_NATURAL_VENT_DELTA, DEFAULT_NATURAL_VENT_DELTA)),
                        hysteresis=hysteresis,
                        threshold=threshold,
                    )
                    return

                if _to_state == NatVentLifecycleState.ACTIVE_FULL_GATE:
                    # Issue #706 (Bug F): route through
                    # apply_nat_vent_fsm_state_after_activation() — an override
                    # arriving during the await below must not be silently
                    # overwritten by this pre-await _to_state decision.
                    # Issue #1132 (mirror of #931): the pause is cleared below ONLY when the
                    # activation was applied (a nat-vent session is recorded).
                    _applied, _activation_result = await self.activate_fan_for_paused_reactivation(
                        _to_state,
                        reason=_R(
                            "reason_nv_activated_paused",
                            outdoor=self.host.tp(outdoor),
                            indoor=self.host.tp(indoor),
                            hysteresis=self.host.tdp(hysteresis),
                            threshold=self.host.tp(threshold),
                        ),
                        outdoor=outdoor,
                        indoor=indoor,
                        start_idle=_fsm_result.fan_should_be_active is False,  # Issue #1876
                    )
                    if not _applied:
                        return

                    from .door_window_fsm import DoorWindowFsmEventKind

                    self.host.resolve_door_window_pause_flags(kind=DoorWindowFsmEventKind.PAUSED_NAT_VENT_REACTIVATED)
                    if self.host.emit_event:
                        self.host.emit_event(
                            "nat_vent_reactivated_while_paused",
                            {
                                "outdoor": outdoor,
                                "indoor": indoor,
                                "threshold": threshold,
                                **self.nat_vent_idle_start_fields(_activation_result),  # Issue #1876
                            },
                        )
                    self.host.set_pause_origin(None, None)
                    _LOGGER.info(
                        "Natural vent activated: outdoor %.1f°F < indoor %.1f°F − %.1f°F hysteresis,"
                        " outdoor ≤ threshold %.1f°F while paused",
                        outdoor,
                        indoor,
                        hysteresis,
                        threshold,
                    )
                    await self.apply_nat_vent_hvac_state()
                elif _to_state == NatVentLifecycleState.ACTIVE_SOFT_START:
                    # Issue #706 (Bug F): same override-race guard as the
                    # ACTIVE_FULL_GATE branch above.
                    _applied, _activation_result = await self.activate_fan_for_paused_reactivation(
                        _to_state,
                        reason=_R(
                            "reason_nv_soft_start_paused", outdoor=self.host.tp(outdoor), indoor=self.host.tp(indoor)
                        ),
                        outdoor=outdoor,
                        indoor=indoor,
                        start_idle=_fsm_result.fan_should_be_active is False,  # Issue #1876
                    )
                    if not _applied:
                        return

                    from .door_window_fsm import DoorWindowFsmEventKind

                    self.host.resolve_door_window_pause_flags(kind=DoorWindowFsmEventKind.PAUSED_NAT_VENT_REACTIVATED)
                    if self.host.emit_event:
                        self.host.emit_event(
                            "nat_vent_reactivated_while_paused",
                            {
                                "outdoor": outdoor,
                                "indoor": indoor,
                                "threshold": threshold,
                                **self.nat_vent_idle_start_fields(_activation_result),  # Issue #1876
                            },
                        )
                    self.host.set_pause_origin(None, None)
                    _LOGGER.info(
                        "Nat-vent soft-start activated while paused: outdoor %.1f°F <= indoor %.1f°F,"
                        " past today's peak %.1f°F by >= %.1f°F",
                        outdoor,
                        indoor,
                        self.host.facts(dt_util.now()).outdoor_today_peak or 0.0,
                        PEAK_DECLINE_MARGIN_F,
                    )
                    if self.host.emit_event:
                        self.host.emit_event(
                            "nat_vent_soft_start_entered",
                            {
                                "outdoor": outdoor,
                                "indoor": indoor,
                                "outdoor_today_peak": self.host.facts(dt_util.now()).outdoor_today_peak,
                                "comfort_heat": comfort_heat,
                                "decline_margin_f": PEAK_DECLINE_MARGIN_F,
                            },
                        )
                    await self.apply_nat_vent_hvac_state()
                else:
                    # Issue #1095: was a DEBUG-only line with hand-computed floor/ceiling flags; now the same
                    # reasons + INFO-on-change as the idle-open path.
                    self.log_nat_vent_not_engaged(
                        _to_state,
                        indoor=indoor,
                        outdoor=outdoor,
                        comfort_heat=comfort_heat,
                        comfort_cool=float(comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL)),
                        nat_vent_delta=float(self.host.config.get(CONF_NATURAL_VENT_DELTA, DEFAULT_NATURAL_VENT_DELTA)),
                        hysteresis=hysteresis,
                        threshold=threshold,
                        veto=_fsm_result.veto,
                    )
                return

    async def nat_vent_temperature_check(self, current_temp: float, *, outdoor: float | None) -> None:
        """Thermostat-style cycling: keep indoor near the comfort midpoint during a nat-vent session.

        Called on every thermostat temperature tick via coordinator._async_thermostat_changed.
        Also called as a 5-minute backstop from fan_owner._thermo_backstop_task().

        When indoor drops to (midpoint - hysteresis) the fan turns off temporarily — the
        nat-vent SESSION stays active (active=True) and HVAC suppression is
        maintained (restore_hvac=False). When indoor warms back to (midpoint + hysteresis)
        the fan re-engages, subject to the outdoor-warm guard.

        Args:
            current_temp: Current indoor temperature in °F.
            outdoor: Current outdoor temperature in °F, sourced fresh by the caller (Issue
                #561) — mirrors fan_thermostat_check()'s existing convention rather than
                reading self._last_outdoor_temp internally. That cached attribute is only
                refreshed by coordinator._apply_outdoor_temp(), and this cycling check is
                the one place that previously read it directly instead of receiving a
                caller-sourced value, letting it silently go stale for hours (Issue #561
                root cause A) while every other nat-vent gate in this module reads a live
                value from its own caller.
        """
        async with self.host.decision_pass("nat_vent_temperature_check"):
            if not self.active:
                return

            # Issue #561: a WHF session can be left believing it's still open (e.g. by
            # fan_owner._reconcile_physical_drift()'s preserve-session path, or by the
            # duplicate-timer-chain defect fixed alongside this) well after the monitored
            # sensors actually closed. Nothing about "cycle the fan back on" is safe to do
            # with every window/door closed — running a whole-house exhaust fan against a
            # sealed building has no cooling benefit and can depressurize the home. Scoped
            # to FAN_MODE_WHOLE_HOUSE/FAN_MODE_BOTH only: FAN_MODE_HVAC's fan-only mode has
            # no separate physical-exterior-airflow requirement (it's the thermostat's own
            # blower, not an exhaust fan) and its reactivation paths are intentionally
            # allowed to re-engage without an open sensor (Issue #134's grace/ceiling path).
            _fan_mode_nvtc = self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
            if _fan_archetype_requires_open_sensor(_fan_mode_nvtc) and not self.host.any_monitored_sensor_open():
                _LOGGER.warning(
                    "Nat-vent session force-closed: _natural_vent_active was True but no"
                    " monitored sensor is open — ending session instead of cycling fan",
                )
                await self.exit_nat_vent(reason=_R("reason_nv_force_closed"))
                return

            comfort_heat = float(comfort_setting(self.host.config, "comfort_heat", DEFAULT_COMFORT_HEAT))
            comfort_cool = float(comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL))
            hysteresis = float(self.host.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F))
            sleep_heat = float(self.host.config.get(CONF_SLEEP_HEAT, comfort_heat))
            in_sleep_window = _in_sleep_window(dt_util.now(), self.host.config)
            # Issue #1872: every point of the band (target, cycle off/on, hard exit) from the one nat_vent_band().
            # In the sleep branch the hard exit (resolve_hard_exit_floor, Issue #456) is one hysteresis step below
            # the cycling-off point, so the fan can cycle off gracefully at sleep_heat before the session ends.
            _band = nat_vent_band(
                comfort_heat_raw=comfort_heat,
                comfort_cool=comfort_cool,
                sleep_heat=sleep_heat,
                in_sleep_window=in_sleep_window,
                hysteresis=hysteresis,
            )
            nat_vent_target = _band.target
            _context = "sleep" if in_sleep_window else "daytime"
            if in_sleep_window:
                self._note_sleep_vent_target_above_band(nat_vent_target, sleep_heat)
            _hard_floor = _band.hard_exit
            off_threshold = _band.off
            on_threshold = _band.on

            # Issue #757 Phase 6 Step 5: the fast per-tick hard-exit check calls
            # decide_nat_vent_exit() — the SAME 4-check priority chain (comfort-floor,
            # away-ceiling, outdoor-rise, ceiling-threshold)
            # check_natural_vent_conditions()'s slow loop already uses. A session can end
            # via any of the 4 reasons within this fast loop's own tick cadence, instead of
            # waiting up to 30 min for the slow loop to catch it. The former legacy branch
            # (comfort-floor only, via resolve_hard_exit_floor()/_hard_floor) has been
            # removed.
            nat_vent_delta_nvtc = float(self.host.config.get(CONF_NATURAL_VENT_DELTA, DEFAULT_NATURAL_VENT_DELTA))
            exit_decision = decide_nat_vent_exit(
                NatVentExitInputs(
                    indoor=current_temp,
                    outdoor=outdoor,
                    comfort_heat_raw=comfort_heat,
                    sleep_heat=sleep_heat,
                    in_sleep_window=in_sleep_window,
                    hysteresis=hysteresis,
                    comfort_cool=comfort_cool,
                    nat_vent_delta=nat_vent_delta_nvtc,
                    occupancy_mode=self.host.occupancy_mode,
                    manual_override_active=self.host.manual_override_active,
                    manual_override_mode=self.host.manual_override_mode,
                )
            )

            # Issue #821: same sustain-confirmation gate as check_natural_vent_conditions()'s
            # slow-loop call site above — shared state (_nat_vent_exit_candidate_reason/
            # _since), since both loops decide the same underlying question.
            if not self._confirm_nat_vent_exit(exit_decision.reason, dt_util.now()):
                exit_decision = NatVentExitDecision(reason=NatVentExitReason.NONE)
            _exit_reason = exit_decision.reason

            # Hard floor (or any of the 4 exit reasons) takes priority over cycling. Sleep
            # window: _hard_floor = sleep_heat - hysteresis (one step below cycling-off
            # threshold), allowing the fan to cycle off gracefully at sleep_heat before the
            # session terminates. Daytime: _hard_floor = comfort_heat (unchanged behaviour).
            if _exit_reason != NatVentExitReason.NONE:
                # Away-mode ceiling exit is intentionally NOT routed through exit_nat_vent()
                # here either — same documented exclusion as check_natural_vent_conditions()'s
                # own AWAY_CEILING branch and exit_nat_vent()'s own docstring ("a different
                # concept with no pause/grace state machine"). Mirrors that branch's exact
                # side effects at this new call site.
                if _exit_reason == NatVentExitReason.AWAY_CEILING:
                    _LOGGER.info(
                        "Nat-vent away-mode ceiling exit via temp-check: indoor %.1f°F >= comfort_cool %.1f°F"
                        " while away",
                        current_temp,
                        comfort_cool,
                    )
                    if self.host.any_monitored_sensor_settled_open():
                        # Issue #1142 D8: see check_natural_vent_conditions()'s matching AWAY_CEILING branch.
                        await self.exit_nat_vent(
                            reason=_R("reason_nv_away_ceiling_temp_check_window_open"),
                            set_outdoor_exit_time=True,
                            event_type="nat_vent_away_ceiling_exit",
                            event_payload={
                                "indoor": current_temp,
                                "comfort_cool": comfort_cool,
                                "fan_device": _fan_device_label(self.host.config),
                                "source": "temp_check",
                            },
                        )
                        return
                    # Issue #757 Phase 6 Step 5 fix: see check_natural_vent_conditions()'s
                    # matching AWAY_CEILING branch for the full incident this closes —
                    # arms the same reactivation lockout every other exit reason already
                    # arms, since this branch bypasses exit_nat_vent()'s choke point too.
                    self.outdoor_exit_time = dt_util.now()
                    self.host.heat_or_cool.arm_comfort_family("cooling", dt_util.now())  # Issue #821 Design §4
                    _away_result = await self.host.fan.deactivate(reason=_R("reason_nv_away_ceiling_temp_check"))
                    # Issue #931: flags clear only once the result above is known — see
                    # end_nat_vent_session() (this site already captured the result for
                    # its event-emission check below, but previously never used it to gate
                    # the flag clear itself).
                    self.end_nat_vent_session(_away_result)
                    if _away_result is FanCommandResult.DRY_RUN:
                        return  # Issue #1304: observe-only sent no stop; the session continues, no exit row
                    if self.host.emit_event and _away_result is not FanCommandResult.RATE_LIMITED_DUP:
                        _away_temp_check_payload = {
                            "indoor": current_temp,
                            "comfort_cool": comfort_cool,
                            "fan_device": _fan_device_label(self.host.config),
                            "source": "temp_check",
                        }
                        if _away_result is FanCommandResult.RATE_LIMITED_NEW:
                            _away_temp_check_payload["fan_mode_change"] = (
                                self.host.fan.deferred_fan_mode_change_marker()
                            )
                        self.host.emit_event("nat_vent_away_ceiling_exit", _away_temp_check_payload)
                    return

                if _exit_reason == NatVentExitReason.MANUAL_OVERRIDE_CONFLICT:
                    # Issue #714: same bypass as check_natural_vent_conditions()'s own branch —
                    # deliberately not routed through exit_nat_vent(), whose sensors-closed
                    # path would restore fan_owner.pre_fan_hvac_mode (captured before nat-vent started)
                    # via _set_hvac_mode(), overwriting the user's just-set mode right back.
                    _LOGGER.info(
                        "Nat-vent exit: manual override to %s conflicts with WHF via temp-check —"
                        " ending free cooling session (indoor %.1f°F)",
                        self.host.manual_override_mode,
                        current_temp,
                    )
                    await self.stand_down_whf_for_override_conflict(
                        mode=self.host.manual_override_mode,
                        indoor_temp=current_temp,
                        event_source="temp_check",
                    )
                    return

                # Remaining 3 reasons all route through the canonical exit_nat_vent() choke
                # point (Issue #418), same as their slow-loop siblings — event_type/payload
                # shape and set_outdoor_exit_time match check_natural_vent_conditions()'s own
                # branches exactly (Issue #641 lockout-arming included for all of them, since
                # each can hand off into a sensor-still-open pause).
                if _exit_reason == NatVentExitReason.COMFORT_FLOOR:
                    _floor_for_log = (
                        exit_decision.vent_floor
                        if exit_decision is not None and exit_decision.vent_floor is not None
                        else _hard_floor
                    )
                    _log_detail = _R(
                        "reason_detail_indoor_le_floor",
                        indoor=self.host.tp(current_temp),
                        floor=self.host.tp(_floor_for_log),
                    )
                    _event_type = "nat_vent_comfort_floor_exit"
                    _payload: dict[str, Any] = {
                        "indoor_temp": current_temp,
                        "comfort_heat": _floor_for_log,
                        "source": "temp_check",
                        "fan_device": _fan_device_label(self.host.config),
                        "fan_mode_change": _fan_transition_text(self.host.config, activating=False),
                    }
                    # Issue #696: previously False on the (now-disproven) assumption that
                    # exit and re-entry always check the identical comfort_heat quantity at
                    # a fixed reading, so they could never both be satisfied by the same
                    # indoor temperature. That holds only within a single tick — indoor
                    # legitimately drifts across the floor between ticks in production (a
                    # real 68->69F rise over 5 real minutes triggered this exact gap on
                    # 2026-08-23), so this exit needs the same anti-flap protection as the
                    # other three exit reasons below.
                    _set_outdoor_exit_time = True
                else:
                    # OUTDOOR_RISE / CEILING_THRESHOLD — both mapped to the same
                    # nat_vent_outdoor_rise_exit event type as their slow-loop siblings
                    # (see check_natural_vent_conditions()'s own CEILING_THRESHOLD branch
                    # comment, Issue #666, for why CEILING_THRESHOLD reuses this type).
                    _outdoor_log = outdoor if outdoor is not None else 0.0
                    _log_detail = (
                        _R(
                            "reason_detail_airflow_reversed",
                            why=i18n.Msg(
                                "activity.reason_why_outdoor_ge_indoor",
                                outdoor=self.host.tp(_outdoor_log),
                                indoor=self.host.tp(current_temp),
                            ),
                        )
                        if _exit_reason == NatVentExitReason.OUTDOOR_RISE
                        else _R("reason_detail_ceiling_threshold", outdoor=self.host.tp(_outdoor_log))
                    )
                    _event_type = "nat_vent_outdoor_rise_exit"
                    _payload = {
                        "outdoor": outdoor,
                        "indoor": current_temp,
                        "source": "temp_check",
                        "fan_device": _fan_device_label(self.host.config),
                        "fan_mode_change": _fan_transition_text(self.host.config, activating=False),
                    }
                    _set_outdoor_exit_time = True

                _LOGGER.info(
                    "Nat-vent hard exit [%s] via temp-check (%s): %s — ending session",
                    _context,
                    _exit_reason.value,
                    _log_detail,
                )
                await self.exit_nat_vent(
                    reason=_R(
                        "reason_nv_exit_temp_check",
                        kind=_exit_reason.value,
                        context=_context,
                        detail=_nest(_log_detail),
                    ),
                    set_outdoor_exit_time=_set_outdoor_exit_time,
                    event_type=_event_type,
                    event_payload=_payload,
                )
                return

            # Issue #698 (Decision 3): the on-threshold outdoor-warm reactivation guard
            # delegates to is_outdoor_rise_exit() — the single source of truth already
            # shared by nat_vent_exit.py's OUTDOOR_RISE check and this module's other
            # outdoor-warm comparisons — instead of a hand-duplicated `outdoor >=
            # current_temp` copy. This is a de-duplication bug fix, not new FSM-only
            # behavior — the boundary semantics (non-strict >=) are unchanged.
            #
            # Issue #757 Phase 6 Step 5: the former legacy branch here (the same cycling
            # decision computed inline instead of via decide_nat_vent_cycling()) has been
            # removed.
            cycling_decision = decide_nat_vent_cycling(
                NatVentCyclingInputs(
                    indoor=current_temp,
                    outdoor=outdoor,
                    comfort_heat_raw=comfort_heat,
                    sleep_heat=sleep_heat,
                    in_sleep_window=in_sleep_window,
                    comfort_cool=comfort_cool,
                    hysteresis=hysteresis,
                    fan_hardware_active=self.host.fan.active,
                )
            )
            _should_be_active = cycling_decision.fan_should_be_active
            _outdoor_rise_blocked = cycling_decision.outdoor_rise_blocked

            if self.host.fan.active and not _should_be_active:
                _LOGGER.info(
                    "Nat-vent cycling [%s]: target=%.1f°F, off=%.1f°F, on=%.1f°F (fan_device=%s)"
                    " — indoor %.1f°F ≤ off_threshold, cycling fan off, session remains active",
                    _context,
                    nat_vent_target,
                    off_threshold,
                    on_threshold,
                    _fan_device_label(self.host.config),
                    current_temp,
                )
                _cycling_off_result = await self.host.fan.deactivate(
                    reason="nat_vent_cycling_off", restore_hvac=False, emit_event=False
                )
                if (
                    self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) != FAN_MODE_DISABLED
                    and self.host.emit_event
                    and _cycling_off_result is not FanCommandResult.RATE_LIMITED_DUP
                    and _cycling_off_result is not FanCommandResult.DRY_RUN  # Issue #1304: nothing sent
                ):
                    _cycling_off_payload = {
                        "indoor_temp": current_temp,
                        "off_threshold": off_threshold,
                        "target": nat_vent_target,
                        "fan_device": _fan_device_label(self.host.config),
                    }
                    if _cycling_off_result is FanCommandResult.RATE_LIMITED_NEW:
                        _cycling_off_payload["fan_mode_change"] = self.host.fan.deferred_fan_mode_change_marker()
                    self.host.emit_event("nat_vent_fan_off", _cycling_off_payload)
                return

            if (
                not self.host.fan.active
                and _should_be_active
                and (
                    self.host.outdoor_air_blocks_fan_start(starter="nat_vent_cycling")  # Issue #1867
                    or self.host.humid_air_blocks_fan_start(starter="nat_vent_cycling")
                )
            ):
                # Issue #1691 (#1507 H1, D4 start-only): the session stays active, but the fan is not switched back
                # on into humid outdoor air; the next cycling check retries (the guard is re-asked every time).
                return

            if not self.host.fan.active and _should_be_active:
                _LOGGER.info(
                    "Nat-vent cycling [%s]: target=%.1f°F, off=%.1f°F, on=%.1f°F (fan_device=%s)"
                    " — indoor %.1f°F ≥ on_threshold, outdoor=%.1f°F, cycling fan on",
                    _context,
                    nat_vent_target,
                    off_threshold,
                    on_threshold,
                    _fan_device_label(self.host.config),
                    current_temp,
                    outdoor if outdoor is not None else 0.0,
                )
                _cycling_on_result = await self.host.fan.activate(reason="nat_vent_cycling_on", emit_event=False)
                if (
                    self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) != FAN_MODE_DISABLED
                    and self.host.emit_event
                    and _cycling_on_result is not FanCommandResult.RATE_LIMITED_DUP
                    and _cycling_on_result is not FanCommandResult.DRY_RUN  # Issue #1304: nothing sent
                ):
                    _cycling_on_payload = {
                        "indoor_temp": current_temp,
                        "outdoor_temp": outdoor,
                        "on_threshold": on_threshold,
                        "target": nat_vent_target,
                        "fan_device": _fan_device_label(self.host.config),
                    }
                    if _cycling_on_result is FanCommandResult.RATE_LIMITED_NEW:
                        _cycling_on_payload["fan_mode_change"] = self.host.fan.deferred_fan_mode_change_marker()
                    self.host.emit_event("nat_vent_fan_on", _cycling_on_payload)
                return

            if not self.host.fan.active and not _should_be_active and _outdoor_rise_blocked:
                _LOGGER.info(
                    "Nat-vent cycling: indoor %.1f°F ≥ on_threshold %.1f°F"
                    " but outdoor %.1f°F ≥ indoor — skipping re-activation"
                    " (outdoor-warm exit condition active)",
                    current_temp,
                    on_threshold,
                    outdoor if outdoor is not None else 0.0,
                )
            return

    async def fan_thermostat_check(
        self,
        *,
        indoor: float | None,
        outdoor: float | None,
        trigger: str,
    ) -> None:
        """Thermostatic safety check for any CA-owned running fan (Issue #327).

        Called on every indoor OR outdoor temperature change and by the 5-minute backstop
        timer.  Deactivates the fan when free-cooling is gone (outdoor >= indoor with the
        configured hysteresis margin) or when the comfort target has been reached.

        Design: idempotent, cheap, safe to call at high frequency.  No-op when no CA fan
        is active or when the user has a manual override in effect.

        Args:
            indoor:  Current indoor temperature in °F (None = unavailable).
            outdoor: Current outdoor temperature in °F (None = unavailable).
            trigger: Caller label for the DEBUG log ("indoor", "outdoor", "timer", etc.).
        """
        ca_fan_active = self.host.fan_running
        if not ca_fan_active:
            _LOGGER.debug(
                "Fan thermostat check: trigger=%s indoor=%s outdoor=%s active=%s decision=keep",
                trigger,
                f"{indoor:.1f}" if indoor is not None else "unavailable",
                f"{outdoor:.1f}" if outdoor is not None else "unavailable",
                False,
            )
            return

        if self.host.fan.override_active:
            if self.host.fan.remote_timer_hours is not None:
                # Issue #486: this is the second suppression choke point (fan_thermostat_check
                # never reaches fan_owner.deactivate() when overridden — it returns "keep" directly),
                # so it needs its own log line mirroring the one in fan_owner.deactivate() for the
                # absolute-timer behavior to be observable regardless of which guard fires.
                # Issue #585: INFO, not WARNING — the RF-timer mutex is working correctly here,
                # not malfunctioning; WARNING is reserved for actual anomalies/clamps/guard-fires.
                _LOGGER.info(
                    "Fan thermostat cycle-off suppressed by active RF remote timer (%sh):"
                    " trigger=%s indoor=%s outdoor=%s",
                    self.host.fan.remote_timer_hours,
                    trigger,
                    f"{indoor:.1f}" if indoor is not None else "unavailable",
                    f"{outdoor:.1f}" if outdoor is not None else "unavailable",
                )
            else:
                _LOGGER.debug(
                    "Fan thermostat check: trigger=%s indoor=%s outdoor=%s active=%s decision=keep",
                    trigger,
                    f"{indoor:.1f}" if indoor is not None else "unavailable",
                    f"{outdoor:.1f}" if outdoor is not None else "unavailable",
                    True,
                )
            return

        comfort_heat = float(comfort_setting(self.host.config, "comfort_heat", DEFAULT_COMFORT_HEAT))
        hysteresis_ftc = float(self.host.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F))
        in_sleep_window = _in_sleep_window(dt_util.now(), self.host.config)
        sleep_heat_ftc = float(self.host.config.get(CONF_SLEEP_HEAT, comfort_heat))

        # Issue #435 follow-up (architecture-reset Step 2): Check 1 + Check 2's decision
        # logic lives in one pure, independently-tested function
        # (fan_thermostat_decision.decide_fan_thermostat_check). As of Issue #757 Step 2
        # this method no longer calls it directly — it's called from fan_fsm.py's own
        # _transition_on_thermostat_check_tick(), reached via fan_owner.resolve_fan_fsm_state()
        # below. This method only reconstructs the same reason strings/log lines/side
        # effects the pre-extraction inline code produced — no decision logic here.
        inputs = FanThermostatInputs(
            indoor=indoor,
            outdoor=outdoor,
            comfort_heat_raw=comfort_heat,
            sleep_heat=sleep_heat_ftc,
            in_sleep_window=in_sleep_window,
            hysteresis=hysteresis_ftc,
            natural_vent_active=self.active,
            manual_override_active=self.host.manual_override_active,
            manual_override_mode=self.host.manual_override_mode,
            archetype_requires_open_sensor=_fan_archetype_requires_open_sensor(
                str(self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED))
            ),
        )

        # Issue #731 Phase 5: routed through fan_owner.resolve_fan_fsm_state(). Per
        # fan_fsm.py's own _transition_on_thermostat_check_tick() docstring, this kind
        # deliberately never projects onto to_state (the real routing below —
        # exit_nat_vent()/fan_owner.deactivate() event-type selection, HVAC-restore-vs-pause
        # decisions — stays entirely in the shell); this reads thermostat_outcome off
        # the returned transition.
        from .fan_fsm import FanFsmEventKind

        _thermostat_check_origin_state = self.host.fan.lifecycle_state

        _thermostat_transition = self.host.fan.resolve_fan_fsm_state(
            kind=FanFsmEventKind.THERMOSTAT_CHECK_TICK,
            origin_state=_thermostat_check_origin_state,
            indoor=indoor,
            outdoor=outdoor,
            hysteresis=hysteresis_ftc,
            in_sleep_window=in_sleep_window,
        )
        outcome = _thermostat_transition.thermostat_outcome

        # Issue #821: this tick-level check's outcomes (STOP_VIA_NAT_VENT_EXIT/
        # STOP_DEACTIVATE/STOP_COOLED_TO_FLOOR) are deliberately NOT sustain-confirmed,
        # unlike decide_nat_vent_exit()'s 4 exit reasons (nat_vent_exit.py). This is a
        # reasoned design boundary, not an oversight: fan_thermostat_check() exists
        # specifically for rapid response to prevent real overshoot (Issue #327's
        # airflow-reversal stop, Issue #402's overcooling stop) — delaying it 90s would
        # trade flap-reduction for reintroducing the exact overshoot bugs it was built
        # to fix. Its stops already arm the same 300s reactivation lockout
        # (`exit_nat_vent()`'s `set_outdoor_exit_time=True`) every sustain-confirmed
        # exit reason also uses, so re-entry is still debounced even though the exit
        # itself is instantaneous. It also wasn't implicated in the reported live
        # incident that motivated Issue #821 — that incident's investigation was
        # inconclusive (the raw disk log for the window had already rotated out of
        # retention; see docs/issue-821-golden-scenario-review-notes.md) and the
        # slow-loop-only predictive exit reason it initially suspected has since been
        # removed entirely (Issue #959). Confirmed by the project owner after
        # independently reproducing a gating attempt here (it broke 6 additional locked
        # golden scenarios) and tracing this method's own history and lockout coverage
        # directly. See docs/08-COMPUTATION-REFERENCE.md §6f for the full rationale.

        if (
            outcome is FanThermostatOutcome.KEEP
            and not inputs.archetype_requires_open_sensor
            and not self.active
            and self._floor_skip_logged_for != self.host.fan.on_since
            and decide_fan_thermostat_check(replace(inputs, archetype_requires_open_sensor=True))
            is not FanThermostatOutcome.KEEP
        ):
            self._floor_skip_logged_for = self.host.fan.on_since
            _LOGGER.info(
                "Fan thermostat check: circulation fan kept running:"
                " floor/outdoor rules apply only to nat-vent sessions"
            )

        if outcome is FanThermostatOutcome.KEEP:
            _LOGGER.debug(
                "Fan thermostat check: trigger=%s indoor=%s outdoor=%s active=%s decision=keep",
                trigger,
                f"{indoor:.1f}" if indoor is not None else "unavailable",
                f"{outdoor:.1f}" if outdoor is not None else "unavailable",
                True,
            )
            return

        if outcome is FanThermostatOutcome.STOP_MANUAL_OVERRIDE_CONFLICT:
            # Issue #714: deliberately not routed through exit_nat_vent() — its
            # sensors-closed branch restores fan_owner.pre_fan_hvac_mode (captured before nat-vent
            # started) via _set_hvac_mode(), which has no override awareness of its own
            # and would silently overwrite the user's just-set mode right back.
            _LOGGER.info(
                "Fan thermostat check: manual override to %s conflicts with WHF —"
                " ending free cooling session (indoor %.1f°F)",
                self.host.manual_override_mode,
                indoor if indoor is not None else 0.0,
            )
            await self.stand_down_whf_for_override_conflict(
                mode=self.host.manual_override_mode,
                indoor_temp=indoor,
                event_source="fan_thermostat_check",
            )
            return

        if outcome is FanThermostatOutcome.STOP_VIA_NAT_VENT_EXIT:
            # Issue #418: actually routed through the canonical nat-vent outdoor-rise
            # exit now (previously this comment claimed it did, but the code hand-rolled
            # active/_paused_by_door/fan_owner.deactivate itself — which set
            # _paused_by_door=True while still restoring HVAC via fan_owner.deactivate()'s
            # default restore_hvac=True, contradicting the pause semantics, and never
            # captured _pre_pause_mode or checked whether a sensor was genuinely still
            # open). exit_nat_vent() gets all three right, mirroring
            # check_natural_vent_conditions()'s equivalent outdoor-rise-exit call site.
            stop_reason = _R(
                "reason_stop_airflow_reversed",
                why=i18n.Msg(
                    "activity.reason_why_outdoor_ge_indoor", outdoor=self.host.tp(outdoor), indoor=self.host.tp(indoor)
                ),
            )
            _LOGGER.debug(
                "Fan thermostat check: trigger=%s indoor=%s outdoor=%s active=%s decision=%s",
                trigger,
                f"{indoor:.1f}",
                f"{outdoor:.1f}",
                True,
                f"stop:{stop_reason}",
            )
            await self.exit_nat_vent(
                reason=_R("reason_nv_exit_fast_loop", why=_nest(stop_reason)),
                set_outdoor_exit_time=True,
                event_type="nat_vent_outdoor_rise_exit",
                event_payload={
                    "outdoor": outdoor,
                    "indoor": indoor,
                    "fan_device": _fan_device_label(self.host.config),
                    "fan_mode_change": _fan_transition_text(self.host.config, activating=False),
                },
            )
            return

        if outcome is FanThermostatOutcome.STOP_DEACTIVATE:
            # --- Check 1's non-nat-vent stop branch: free-cooling direction guard ---
            # Free cooling requires outdoor cooler than indoor. Once outdoor >= indoor the
            # airflow no longer cools (neutral or reversed) — stop. NOTE: NO hysteresis on
            # the STOP side; the anti-flap hysteresis lives on nat-vent RE-activation
            # (check_natural_vent_conditions). Subtracting it here would kill free cooling
            # ~1°F early — e.g. stop at outdoor 71 / indoor 72 while a favorable gradient
            # remains.
            stop_reason = _R(
                "reason_stop_free_cooling_gone",
                why=i18n.Msg(
                    "activity.reason_why_outdoor_ge_indoor", outdoor=self.host.tp(outdoor), indoor=self.host.tp(indoor)
                ),
            )
            _LOGGER.debug(
                "Fan thermostat check: trigger=%s indoor=%s outdoor=%s active=%s decision=%s",
                trigger,
                f"{indoor:.1f}",
                f"{outdoor:.1f}",
                True,
                f"stop:{stop_reason}",
            )
            # Issue #620: previously a bare fan_owner.deactivate() call — restore_hvac defaulted to
            # True with no check of live sensor state, the exact pre-#418 pattern documented
            # above at STOP_VIA_NAT_VENT_EXIT. Route through the same single choke point so a
            # monitored sensor still open at this stop is paused, not silently restored into.
            # This branch fires for ANY CA-owned fan (nat-vent session or not, e.g. a
            # min-runtime-cycle fan) — unlike STOP_VIA_NAT_VENT_EXIT, which only fires when a
            # nat-vent session is active. Only label the event nat-vent-specific when one
            # genuinely was; otherwise emit the same generic event fan_owner.deactivate() itself
            # would have (test_stops_non_natvent_fan_without_natvent_event).
            _was_nat_vent = self.active
            if _was_nat_vent:
                _event_type = "nat_vent_outdoor_rise_exit"
                _event_payload: dict[str, Any] = {
                    "outdoor": outdoor,
                    "indoor": indoor,
                    "fan_device": _fan_device_label(self.host.config),
                    "fan_mode_change": _fan_transition_text(self.host.config, activating=False),
                }
            else:
                _event_type = "fan_deactivated"
                _event_payload = {
                    "reason": _R("reason_fan_thermostat_check", why=_nest(stop_reason)),
                    "fan_mode": self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
                    "fan_device": _fan_device_label(self.host.config),
                }
            # Issue #641: same treatment as STOP_VIA_NAT_VENT_EXIT above and
            # check_natural_vent_conditions()'s OUTDOOR_RISE exit — this branch's own
            # docstring already documents it as "the exact same boundary condition,"
            # just reached via the tick-level Check 1 path instead of the 30-min cycle.
            # Arm the same lockout so outdoor hovering near the indoor boundary can't
            # flip-flop this exit against reactivation any more than its sibling can.
            await self.exit_nat_vent(
                reason=_R("reason_fan_thermostat_check", why=_nest(stop_reason)),
                set_outdoor_exit_time=True,
                event_type=_event_type,
                event_payload=_event_payload,
            )
            return

        # outcome is STOP_COOLED_TO_FLOOR
        # --- Check 2: cooled to target ---
        # A CA fan only runs while outdoor < indoor (Check 1 stops it otherwise), so it is ALWAYS
        # cooling. Stop once indoor has cooled to the comfort floor, to avoid overcooling. Do NOT
        # stop when indoor >= comfort_cool: for a cooling fan, being above the ceiling means "keep
        # cooling" — the inverse would shut the fan off exactly when the home is too warm and needs
        # it most (Issue #327 — caught by the fan_fast_stop_on_outdoor_rise scenario).
        #
        # Issue #402: this floor must be sleep-aware, mirroring the fix #374 already applied to
        # check_natural_vent_conditions() (line ~2182). This tick-level check fires on every
        # thermostat temperature change — far more often than the 30-min classification cycle —
        # so if it used the flat daytime comfort_heat floor during the sleep window, it would
        # always preempt nat_vent_temperature_check()'s correct sleep-window cycling (off at
        # sleep_heat, on at sleep_heat+2*hysteresis) before that logic ever got a chance to run,
        # permanently ending the nat-vent session at comfort_heat instead of letting it cycle.
        vent_floor_ftc = _resolve_vent_floor(inputs)
        stop_reason = _R(
            "reason_stop_cooled_to_floor",
            why=i18n.Msg(
                "activity.reason_why_indoor_le_comfort_floor",
                indoor=self.host.tp(indoor),
                floor=self.host.tp(vent_floor_ftc),
            ),
        )
        _LOGGER.debug(
            "Fan thermostat check: trigger=%s indoor=%s outdoor=%s active=%s decision=%s",
            trigger,
            f"{indoor:.1f}",
            f"{outdoor:.1f}" if outdoor is not None else "unavailable",
            True,
            f"stop:{stop_reason}",
        )
        # Issue #620: previously a bare fan_owner.deactivate() call after manually clearing
        # active — restore_hvac defaulted to True with no check of live sensor
        # state (the exact incident this issue is about: WHF stops here, and the pre-suppression
        # HVAC mode gets restored into a window that's still open). exit_nat_vent() already
        # clears active/soft_start itself and checks the sensor before
        # deciding whether to restore or pause — same single choke point as the two branches
        # above. This branch fires for ANY CA-owned fan (nat-vent or not, e.g. min-runtime
        # cycling) — only label the event nat-vent-specific when one genuinely was active,
        # mirroring the same distinction made for STOP_DEACTIVATE above.
        _was_nat_vent_floor = self.active
        if _was_nat_vent_floor:
            _event_type = "nat_vent_comfort_floor_exit"
            _event_payload = {
                "indoor_temp": indoor,
                "comfort_heat": vent_floor_ftc,
                "fan_mode_change": _fan_transition_text(self.host.config, activating=False),
                "fan_device": _fan_device_label(self.host.config),
            }
        else:
            _event_type = "fan_deactivated"
            _event_payload = {
                "reason": _R("reason_fan_thermostat_check", why=_nest(stop_reason)),
                "fan_mode": self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
                "fan_device": _fan_device_label(self.host.config),
            }
        # Issue #755: previously omitted set_outdoor_exit_time here on the same
        # "self-complementary at a fixed reading" reasoning already disproven for
        # nat_vent_temperature_check()'s COMFORT_FLOOR exit (Issue #696) — indoor
        # legitimately drifts across vent_floor_ftc between ticks in production, so exit
        # and re-entry are not actually self-complementary. This tick-level check runs on
        # every sensor update (not just the 30-min cycle #696 hit), so the exposure window
        # is at least as wide. Arm the same 300s lockout as this method's other two exit
        # branches above, so a sensor-still-open pause here gets the same anti-flap
        # protection at the idle-open re-entry path check_natural_vent_conditions() already
        # consults (fixed by #696).
        await self.exit_nat_vent(
            reason=_R("reason_fan_thermostat_check", why=_nest(stop_reason)),
            set_outdoor_exit_time=True,
            event_type=_event_type,
            event_payload=_event_payload,
        )

    def nat_vent_lockout_status(self, now: datetime) -> tuple[float, float] | None:
        """Elapsed/remaining seconds of the reactivation lockout, or ``None`` if not armed.

        Shared by every call site that needs to log lockout timing (Issue #790) —
        one place to compute ``(elapsed, remaining)`` from ``outdoor_exit_time``
        instead of each site re-deriving the same subtraction.
        """
        if self.outdoor_exit_time is None:
            return None
        lockout_s = float(self.host.config.get(CONF_NAT_VENT_REACTIVATION_LOCKOUT_S, NAT_VENT_REACTIVATION_LOCKOUT_S))
        elapsed = seconds_since(self.outdoor_exit_time, now=now)
        return elapsed, lockout_s

    async def scheduled_fan_teardown(
        self, reason: str | i18n.Msg, *, fan_was_overridden: bool, end_nat_vent_session: bool = True
    ) -> None:
        """Bedtime / wake-up fan stop (Issue #1705 and its wake-up mirror): window cooling's own teardown first.

        Occupant view: when bedtime or wake-up stops a blower that window cooling (the economizer) is running, window
        cooling ends the way it always ends: the blower off, the comfort setting put back (#1208) and "Economizer
        deactivated" in the log. Stopping the fan first would end the session through ``fan_owner.deactivate()``'s hook
        (bookkeeping only) and skip all of that. Then any other CA fan still on is stopped unless the occupant
        overrode it; bedtime also ends the nat-vent session through the shared sole writer (Issue #931: a
        rate-limited/deferred command never strands the fan with the retry disarmed). Wake-up keeps its old fan stop
        (``end_nat_vent_session=False``).
        """
        if self.host.window_cooling.session_active:
            await self.host.window_cooling.end(outdoor_temp=0)
        if self.host.fan.active and not fan_was_overridden:
            result = await self.host.fan.deactivate(reason=reason)
            if end_nat_vent_session:
                self.end_nat_vent_session(result)

    def no_live_open_sensor_for_start(self) -> bool:
        """True when a pause-held fan START must be refused: no sensor reads open past its own delay (Issue #1289).

        For the start sites that act on an existing door/window pause (paused-by-door reactivation, grace-expiry
        re-check): the pause may be held only by a dark sensor (last reading open,
        Issue #1181) or the check may run on a refresh caused by a door still inside its delay -- neither may start
        the fan. Without a coordinator (bare engines, the simulator) there is no per-sensor read: never refuses,
        which keeps those paths' previous behavior.
        """
        cb = self.host.sensor_open_settled
        return cb is not None and not cb()

    def adopt_nat_vent_session(self) -> None:
        """The fan's reconcile took over a running fan as natural ventilation."""
        if not self.active:
            self.close_windows_advised = False  # Issue #1225 item 3: session-start edge
        self.active = True
        # Issue #821: a fresh session activating — reset the exit sustain-confirmation
        # state (stale candidate/timing from a prior session must never leak into a
        # new one) and arm the family-switch lockout's dwell clock.
        self._nat_vent_exit_candidate_reason = None
        self._nat_vent_exit_candidate_since = None
        self.host.heat_or_cool.arm_comfort_family("cooling", dt_util.now())

    def forget_nat_vent_session(self) -> None:
        """The fan is off, whoever stopped it: no natural ventilation session either."""
        self.active = False
        self.soft_start = False

    def end_nat_vent_session(self, result: FanCommandResult) -> bool:
        """Clear nat-vent session bookkeeping only once the paired fan command actually ran.

        Returns True when the session was ended, False when it was preserved because the fan
        command was deferred or, in observe-only, not sent (``DRY_RUN``, Issue #1304).
        (Issue #1141: ``exit_nat_vent()`` records the window pause only on
        True -- a pause and a live session must never both be recorded).

        The sole place ``active``/``soft_start`` are cleared in
        connection with a fan-stop command — every call site that used to hand-write
        this pair of assignments now calls this instead (Issue #931, found while
        investigating a live 2.5h WHF overshoot, and while tracing why the same pattern
        was hand-duplicated at 9 separate sites in this file, most without a result
        check at all. 8 of those 9 were genuinely buggy and are now migrated here; the
        9th — the fan-reconcile "no fan running" site — clears the flag to match
        reality with no command in flight to race with, a different situation, and is
        deliberately left alone).
        ``RATE_LIMITED_NEW``/``RATE_LIMITED_DUP`` means the command never actually
        reached the fan — clearing the flags anyway strands a physically-running fan
        with nothing left to retry stopping it, since ``nat_vent_temperature_check()``
        opens with ``if not active: return``.
        """
        if result is FanCommandResult.DRY_RUN:
            # Issue #1304: observe-only sent no stop, so the fan is still running and the session is still real. The
            # caller emits no exit/escalation row; re-enabling automation lets the next check end it for real.
            _LOGGER.debug("Nat-vent session kept — fan stop not sent (observe-only) role=%s", self.host.role)
            return False
        if result in (FanCommandResult.RATE_LIMITED_NEW, FanCommandResult.RATE_LIMITED_DUP):
            # Issue #931: this is the one diagnostic line that would confirm or refute a
            # recurrence of the exact incident this fixes — must not be filtered out of
            # production logs at the default level. INFO for a fresh deferral (worth a
            # human noticing), DEBUG for a repeat of an already-reported deferral within
            # the same window — same split already used by the fan FSM's rate-limit decision's
            # own DEFER_NEW/DEFER_DUPLICATE logging for the identical reason (Issue #649).
            _log = _LOGGER.debug if result is FanCommandResult.RATE_LIMITED_DUP else _LOGGER.info
            _log(
                "Nat-vent session preserved — fan command deferred: result=%s retry=next_tick",
                result.name,
            )
            return False
        self.active = False
        self.soft_start = False
        self.close_windows_advised = False  # Issue #1142: the next ventilation session may advise once again
        return True

    def _schedule_deferred_closed_exit_retry(
        self,
        reason: str,
        event_type: str | None = None,
        event_payload: dict[str, Any] | None = None,
    ) -> None:
        """Issue #1195: finish a closed-window nat-vent exit that the 5-minute fan-toggle floor deferred.

        The session is kept (#931) because the fan is still on, and with every sensor closed nothing else
        re-runs the exit for a non-WHF fan: the blower and Status "nat-vent" stayed on until some unrelated
        exit condition fired (hours, on a mild night). One timer, due when the floor ends, re-enters
        ``exit_nat_vent()`` -- the same choke point, so restore, grace and events behave exactly as for an
        immediate exit. Re-arming replaces the previous timer; ``cleanup()`` cancels it.

        The original exit's ``reason`` / ``event_type`` / ``event_payload`` are carried through (this is reached
        from every ``exit_nat_vent()`` caller, not only the door/window one), and the retry is bound to the
        session live now (``_nat_vent_session_seq``): a session boundary cancels it, and the retry re-checks.
        """
        if self.host.refuse_if_shut_down("schedule deferred nat-vent closed exit"):
            return
        applies_at = self.host.fan.rate_limited_until
        if isinstance(applies_at, datetime):
            delay = max((applies_at - dt_util.now()).total_seconds(), 0.0) + 1.0
        else:
            delay = float(FAN_MIN_TOGGLE_INTERVAL_S)
        # Issue #1304: in observe-only this re-arms every 5 min while the session runs on; keep that quiet.
        (_LOGGER.debug if self.host.dry_run else _LOGGER.info)(
            "Nat-vent closed-window exit retry scheduled: delay=%.0fs reason=%s",
            delay,
            reason,
        )
        session_seq = self._nat_vent_session_seq
        if event_type is None and self._nat_vent_closed_exit_retry_cancel and self._nat_vent_closed_exit_pending:
            # A later re-schedule without a completion event must not drop the first pending exit's event.
            event_type, event_payload = self._nat_vent_closed_exit_pending
        self._nat_vent_closed_exit_pending = (event_type, event_payload)

        @callback
        def _retry_due(_now: Any) -> None:
            self._nat_vent_closed_exit_retry_cancel = None
            self._nat_vent_closed_exit_pending = None
            self.host.spawn_whf_task(self._retry_deferred_closed_exit(reason, event_type, event_payload, session_seq))

        self.cancel_closed_exit_retry()
        self._nat_vent_closed_exit_retry_cancel = self.host.call_later(delay, _retry_due)

    async def _retry_deferred_closed_exit(
        self,
        reason: str,
        event_type: str | None,
        event_payload: dict[str, Any] | None,
        session_seq: int,
    ) -> None:
        """Run the deferred closed-window nat-vent exit once the floor has ended (Issue #1195).

        Re-enters ``exit_nat_vent()`` with the ORIGINAL exit's reason and completion event, so the log, the
        Activity Report and the restore/grace behave as that exit would have. Guarded like
        ``whf_safety._run_whf_safety_check``: a latched engine does nothing and a failure is logged, never raised.
        """
        if self.host.latched():
            return
        try:
            async with self.host.decision_pass("retry_deferred_closed_exit"):
                if self.host.latched():
                    return
                if not self.active or session_seq != self._nat_vent_session_seq:
                    _LOGGER.debug("Nat-vent closed-window exit retry skipped: its session already ended")
                    return
                if self.host.any_monitored_sensor_holding_open() or self.host.sensor_debounce_pending:
                    # A window reopened (or is settling): the session is legitimate again and the open-window
                    # exit chain owns it. The next close schedules a fresh retry if one is needed.
                    _LOGGER.info("Nat-vent closed-window exit retry skipped: a monitored door/window is open again")
                    return
                (_LOGGER.debug if self.host.dry_run else _LOGGER.info)(  # Issue #1304: observe-only re-asks quietly
                    "Nat-vent closed-window exit retry running: all monitored sensors still closed original_reason=%s",
                    reason,
                )
                await self.exit_nat_vent(
                    reason=reason if reason.endswith(" (deferred retry)") else f"{reason} (deferred retry)",
                    event_type=event_type,
                    event_payload=event_payload,
                )
        except Exception:
            _LOGGER.warning("Nat-vent closed-window exit retry failed: reason=%s", reason, exc_info=True)

    async def exit_nat_vent(
        self,
        *,
        reason: str | i18n.Msg,
        set_outdoor_exit_time: bool = False,
        event_type: str | None = None,
        event_payload: dict[str, Any] | None = None,
        replay_pre_fan_mode: bool = True,
    ) -> FanCommandResult:
        """Single choke point for ending a nat-vent session (Issue #411).

        Unifies the handoff previously hand-rolled at 3 separate call sites (the
        reactive hard-floor exit, the outdoor-reversal exit, and the outdoor-too-warm
        exit) so every path checks the monitored sensor state before deciding whether
        to restore HVAC or pause, instead of each site re-deciding independently.
        Away-mode ceiling exit is intentionally NOT routed through this function — it
        is a different concept with no pause/grace state machine.

        Args:
            reason: Human-readable reason passed through to ``fan_owner.deactivate``.
            set_outdoor_exit_time: Records ``outdoor_exit_time`` for the
                paused-by-door reactivation lockout. Originally only the outdoor-reversal
                exit passed True (Issue #411); Issue #641 extended this to the
                ceiling-threshold exit too, after it was found to exhibit the identical
                flip-flop against the instant reactivation gate whenever it hands off
                into a sensor-still-open pause. Any exit reason that can route through
                this pause branch should arm the lockout unless it's independently
                proven immune to immediate re-satisfaction by the instant gate
                (comfort-floor and away-ceiling exits don't route through this function
                at all, so they're exempt by construction, not by omission).
            event_type: Issue #649 — the caller's own specific Activity Report event type
                (e.g. ``nat_vent_comfort_floor_exit``). Centralizing emission here (instead
                of each of the 7+ call sites emitting before calling this method, as before
                #649) lets the payload accurately reflect whether the underlying fan command
                actually executed or was deferred by the Issue #641 rate limiter, in exactly
                one place. None (the historical default) skips event emission entirely,
                preserving the small number of call sites that build their own event some
                other way.
            event_payload: Payload for ``event_type``. Its ``fan_mode_change`` key is
                overwritten based on the real outcome — left as given when the toggle
                executed, replaced with a "deferred" description when newly rate-limited.
                Ignored if ``event_type`` is None.
            replay_pre_fan_mode: Issue #1605 -- with the windows closed, ``fan_owner.deactivate()`` first replays the
                mode captured when the fan session started, then the selector restore corrects it. The slow-loop
                comfort-floor exit passes False when a classification exists (Issue #1066 F4: the selector alone
                writes mode + setpoint, no cool-then-heat double write); every other caller keeps the replay.

        Returns:
            The ``FanCommandResult`` from the underlying ``fan_owner.deactivate()`` call.
        """
        reason = msg_text(reason)  # Issue #1341: a Msg reason becomes its English text plus the message
        # Issue #931: flags are no longer cleared here, unconditionally, before the
        # deactivate command's result is known — see end_nat_vent_session(), called
        # below in each branch once `result` is actually available.
        # Issue #821 (Design §4): the primary nat-vent-exit choke point — arms the
        # family-switch lockout's dwell clock for every call site that routes through
        # here (11 of the raw sites; the 3 bypass branches that call
        # fan_owner.deactivate()/active=False directly arm it themselves).
        self.host.heat_or_cool.arm_comfort_family("cooling", dt_util.now())
        if set_outdoor_exit_time:
            self.outdoor_exit_time = dt_util.now()
        sensor_open = self.host.any_monitored_sensor_settled_open()
        # Issue #1268: what the exit did to the thermostat, set by each branch below once it is known (the row's
        # ``hvac_restore``). None: the branch states nothing (no classification to restore from).
        _restore: ComfortModeWrite | None = None
        # emit_event=False on both branches: the caller's own specific exit event
        # (nat_vent_comfort_floor_exit, nat_vent_outdoor_rise_exit, etc.) is emitted
        # below, by this method, once the
        # real outcome is known (Issue #649) — letting fan_owner.deactivate() also emit a
        # generic fan_deactivated event here would land at the same timestamp and shadow
        # the specific event in outcome-ordering consumers (Issue #411 — found during
        # test verification).
        if self.host.manual_change_protected():
            self.host.note_deferred_to_protected_change()
            # Issue #1147 (and the sensor-open mirror, Issue #1133): the occupant changed the
            # thermostat during the session (e.g. set it Off) and it is still theirs. Ending the
            # session must not write the pre-vent mode back over it ("nat-vent exit resume"
            # turned an occupant's Off into Cool ~14 min into the Off grace), must not start an
            # automation grace on top of their change, and must not record a window pause
            # (owner rule 1: the occupant's change beats the open-window hold). Only the fan
            # stops and the WHF ownership of the thermostat is released, so
            # ``fan_owner.pre_fan_hvac_mode`` is not stranded (same release as the sensor-open branch,
            # Issue #618) and ``fan_owner.owns_hvac()`` reads False afterwards. The override's own
            # grace / adoption / next scheduled routine decide what the thermostat does next.
            result = await self.host.fan.deactivate(
                reason=reason, restore_hvac=False, release_suppression=True, emit_event=False
            )
            self.end_nat_vent_session(result)
            _restore = ComfortModeWrite(held_reason="occupant_change")
            # Issue #1304: a DRY_RUN stop ended nothing (logged by fan_owner.deactivate()), so this line is DEBUG then.
            _log = (
                _LOGGER.debug
                if result in (FanCommandResult.RATE_LIMITED_DUP, FanCommandResult.DRY_RUN)
                else _LOGGER.info
            )
            _log(
                "Nat-vent exit left HVAC alone: occupant's manual change protected reason=%s "
                "sensor_open=%s override_active=%s confirm_pending=%s",
                reason,
                sensor_open,
                self.host.manual_override_active,
                self.host.override_confirm_pending,
            )
        elif sensor_open:
            # Don't restore active HVAC into an open window — pause instead. The
            # existing pause/grace machinery (_re_pause_for_open_sensor) re-evaluates
            # nat-vent reactivation on the next grace-expiry cycle.
            #
            # Issue #618: release_suppression=True — this IS the session ending (though
            # active itself isn't cleared until end_nat_vent_session() runs a
            # few lines below, after fan_owner.deactivate() returns — see Issue #996's comment on
            # fan_owner.deactivate() for why release_suppression, not this flag, is what a caller
            # here must signal), even though we're not writing a restored mode right now.
            # Without this, fan_owner.pre_fan_hvac_mode stays stranded non-None for as
            # long as the window stays open, and fan_owner.owns_hvac() keeps reporting the WHF as
            # still owning the thermostat long after the session actually ended — which is
            # exactly what happened in the 2026-08-10 incident: the window later closed and
            # handle_all_doors_windows_closed() ran, but apply_classification()'s DEFER_NAT_VENT
            # gate kept deferring the HVAC-mode restore for hours because this flag was never
            # released.
            result = await self.host.fan.deactivate(
                reason=reason, restore_hvac=False, release_suppression=True, emit_event=False
            )
            # Issue #1141: the pause is recorded only if the session actually ended. A fan-off deferred
            # by the 5-minute floor KEEPS the session (#931, the fan is still on), and recording the
            # window pause too would leave session and pause both set -- a combination the
            # door/window and nat-vent FSMs document as unreachable. The exit conditions still hold,
            # so the next tick's retry re-enters this branch and records the pause once the fan-off
            # ran; if the window closes first, the sensors-closed branch below completes the session.
            if self.end_nat_vent_session(result):
                _restore = ComfortModeWrite(held_reason="window_open")  # Rule 3: nothing restored into the window
                # Issue #1142 D4 (cool side) and its heat-side mirror: the window pause is recorded below, so the
                # thermostat must be Off NOW, not at the next 30-minute cycle. A blower session's former AC-assist
                # band (and any mode a comfort restore armed) would otherwise keep heating/cooling into the open
                # window. Written BEFORE the restore target is read: nothing is left to restore (None), so closing
                # the window re-arms through the selector in ONE write (the #1068 nat-vent-exit path) -- no flap.
                _held_off = await self.host.hold_thermostat_off_for_open_window(reason)
                # Issue #1225 item 5: when the hold wrote Off there is nothing to restore -- do not read the mode back
                # (a cloud thermostat's state lags the service call and could still read cool/heat, replayed on close).
                if _held_off is None:
                    # Issue #1295 (mirror of #1293's ``_pause_for_door_window_action``): observe-only sent nothing,
                    # so the heat/AC keeps running and there is no pause to record. Recording one left Climate Advisor
                    # believing the HVAC was paused (``_paused_by_door`` with nothing to restore). The session has
                    # still ended (#1141: session first, then pause -- here no pause, never both); leaving
                    # observe-only pauses for real (``async_reconcile_after_automation_enabled``).
                    _LOGGER.info(
                        "[DRY RUN] Nat-vent exit (%s): window still open -- pause not recorded, thermostat stays"
                        " running (observe-only) role=%s",
                        reason,
                        self.host.role,
                    )
                elif _held_off:
                    self.host.set_pause_restore_mode(None)
                else:
                    state = self.host.hass.states.get(self.host.climate_entity)
                    self.host.set_pause_restore_mode(state.state if state and state.state != "off" else None)
                # Write-shape divergence fix (found while scoping #637 Step 3): this branch
                # used to set only _paused_by_door, unlike _pause_for_door_window()'s full
                # field set. _pre_pause_mode's own truthiness (nothing to restore means the
                # FSM-visible state is equivalent to "already off"/PAUSED_IDLE) is what the
                # FSM's own inputs read, matching decide_door_close_response()'s own
                # truthiness test on pre_pause_mode.
                #
                # Issue #660 Step 4 / #757 Phase 6 Step 4: routed through the shared,
                # unconditionally FSM-authoritative dispatcher for the 2 fields it derives
                # (_paused_by_door/_paused_with_hvac_already_off — Issue #709 removed
                # _grace_active from this derivation, see that method's docstring).
                # _paused_entity/_paused_since aren't part of that derivation (see
                # _apply_door_window_fsm_state()'s own docstring), so they stay direct
                # writes below.
                if _held_off is not None:
                    from .door_window_fsm import DoorWindowFsmEventKind

                    self.host.resolve_door_window_pause_flags(
                        kind=DoorWindowFsmEventKind.NAT_VENT_EXITED_SENSOR_STILL_OPEN
                    )
                    self.host.set_pause_origin("nat-vent-exit", dt_util.now())
                    _LOGGER.info(
                        "Nat-vent exit (%s): monitored sensor still open — pausing HVAC (pre_pause_mode=%s)",
                        reason,
                        self.host.pre_pause_mode,
                    )
            elif result is FanCommandResult.DRY_RUN:
                # Issue #1304: observe-only sent no stop -- the fan runs on, the session continues, no pause.
                _LOGGER.debug("Nat-vent exit (%s): fan stop not sent (observe-only) -- session kept", reason)
            else:
                # Issue #649: a repeat of an already-reported deferral logs at DEBUG, not INFO —
                # one retry tick after another while still blocked.
                _restore = ComfortModeWrite(held_reason="fan_off_pending")
                _log = _LOGGER.debug if result is FanCommandResult.RATE_LIMITED_DUP else _LOGGER.info
                _log(
                    "Nat-vent exit (%s): monitored sensor still open but fan-off deferred — "
                    "window pause not recorded until the fan-off runs",
                    reason,
                )
        else:
            result = await self.host.fan.deactivate(
                reason=reason, restore_hvac=replay_pre_fan_mode, release_suppression=True, emit_event=False
            )
            # Issue #1141 (mirror, found during #1142): restore and the automation grace belong to a
            # session that actually ended. A fan-off deferred by the 5-minute floor KEEPS the session
            # (#931; the fan is still on), and starting "nat_vent_exit_resume" grace now left session and
            # grace both active with the fan running. The completion is not lost: with the house sealed,
            # the WHF safety enforcer (#1144, run right after this by handle_all_doors_windows_closed())
            # stops the fan, ends the session and reclassifies. Issue #1195: a non-WHF fan (hvac_fan blower) has
            # no such enforcer and window-closed is not an exit reason in decide_nat_vent_exit() (a session needs
            # an open window only to START; the sensor-open exit is retried by the slow-loop tick, which does not
            # run while every sensor is closed), so the deferral below schedules its own retry for when the floor
            # ends -- the blower no longer runs on with Status "nat-vent" behind shut windows.
            if self.end_nat_vent_session(result):
                # Issue #821 follow-up (project owner's own fix, confirmed by reading
                # fan_owner.deactivate()'s restore branches directly): fan_owner.deactivate() above
                # restores via self._set_hvac_mode(fan_owner.pre_fan_hvac_mode, ...) — a blind
                # replay of whatever mode was active BEFORE nat-vent started, never
                # consulting the shared family resolver. Since nat-vent only ever starts on
                # a cooling day, this almost always restores "cool" — reproducing the
                # original comfort-floor-defense bug through nat-vent's own most common
                # exit paths (OUTDOOR_RISE/CEILING_THRESHOLD route through this method, and so
                # does nat_vent_temperature_check()'s fast-path COMFORT_FLOOR exit — only
                # check_natural_vent_conditions()'s own slow-loop COMFORT_FLOOR branch avoids
                # this, since it already gets this right via its own follow-up
                # _set_temperature_for_mode() call). Mirrors the exact pattern already used
                # at the door/window-all-closed restore site and resume_from_pause():
                # restore the old mode first
                # (already done, above, by fan_owner.deactivate()), then call
                # _set_temperature_for_mode() so the resolver can correct it if conditions
                # (e.g. indoor now below comfort_heat) call for a different family.
                _resume_write = None
                if self.host.current_classification:
                    with self.host.mode_change_context("nat_vent"):
                        _resume_write = await self.host.set_temperature_for_mode(
                            self.host.current_classification,
                            reason=_R("reason_nv_exit_resume", reason=_nest(reason)),
                        )
                    _restore = self.host.last_mode_write  # Issue #1268: what the selector actually wrote (or why not)
                self.host.start_automation_grace_unless_restore_unsent("nat_vent_exit_resume", _resume_write)
                _log = _LOGGER.debug if result is FanCommandResult.RATE_LIMITED_DUP else _LOGGER.info
                _log("Nat-vent exit (%s): sensors closed — restoring HVAC and starting grace period", reason)
            elif result is FanCommandResult.DRY_RUN:
                # Issue #1304: observe-only sent no stop -- the fan really runs on, so the session is kept: no restore,
                # no grace, no exit row. With every window closed nothing else re-runs this exit for a blower (#1195),
                # so the same closed-exit retry is armed: it re-asks every 5 min (DRY_RUN again while observe-only)
                # and ends the session for real within 5 min of automation being switched back on.
                _LOGGER.debug("Nat-vent exit (%s): fan stop not sent (observe-only) -- session kept", reason)
                self._schedule_deferred_closed_exit_retry(reason, event_type, event_payload)
            else:
                _restore = ComfortModeWrite(held_reason="fan_off_pending")  # the retry's row reports the restore
                _log = _LOGGER.debug if result is FanCommandResult.RATE_LIMITED_DUP else _LOGGER.info
                _log(
                    "Nat-vent exit (%s): sensors closed but fan-off deferred — restore and grace wait for the fan-off",
                    reason,
                )
                self._schedule_deferred_closed_exit_retry(reason, event_type, event_payload)

        if (
            event_type
            and self.host.emit_event
            and result is not FanCommandResult.RATE_LIMITED_DUP
            and result is not FanCommandResult.DRY_RUN  # Issue #1304: no exit row for a stop that was never sent
        ):
            payload = dict(event_payload or {})
            if result is FanCommandResult.RATE_LIMITED_NEW:
                payload["fan_mode_change"] = self.host.fan.deferred_fan_mode_change_marker()
            if _restore is not None:
                payload["hvac_restore"] = mode_write_fields(_restore, nested=True)  # Issue #1268
            # EXECUTED / ALREADY_IN_STATE / OVERRIDDEN / DISABLED: payload's own
            # fan_mode_change (if any) is left exactly as the caller built it — matches
            # pre-#649 behavior for every outcome that isn't a fresh deferral.
            self.host.emit_event(event_type, payload)

        return result

    def nat_vent_reactivation_floor(self) -> float:
        """Sleep-aware comfort floor for nat-vent reactivation/eligibility gates (Issue #417).

        Mirrors the sleep-window branch already used correctly by
        ``nat_vent_temperature_check()`` and ``fan_thermostat_check()``'s comfort-floor
        check. Every reactivation-gate call site (the old reactivation gate, #1142, and its
        4 callers, plus ``fan_owner.reconcile``) previously hardcoded the flat
        daytime ``comfort_heat`` floor with no sleep-window branch — during the sleep
        window, indoor temp sitting between ``sleep_heat`` and ``comfort_heat`` would
        read as "below the floor" and repeatedly reject reactivation, even though the
        session should stay armed until the (lower) sleep floor. This is the same
        failure mode already fixed once for the cycling functions under Issue #402;
        this closes the gap on the reactivation-gate side.

        Issue #775: the daytime branch previously returned raw ``comfort_heat``, which
        sits below the cycling-off threshold (``nat_vent_target - hysteresis``) a *live*
        session already uses in ``nat_vent_temperature_check()``. That let a re-armed
        session push indoor below where a continuously-running session would have
        stopped cycling. The daytime branch now returns that same off_threshold so a
        stopped session can't restart any lower than a live one would have cycled.
        The sleep-window branch is unchanged: ``sleep_heat`` already equals the live
        session's sleep-window off_threshold (``sleep_heat + hysteresis - hysteresis``),
        which is why this gap only showed up during the day.
        """
        return self.nat_vent_band_now().off

    def nat_vent_band_now(self, at: datetime | None = None, *, in_sleep_window: bool | None = None) -> NatVentBand:
        """The nat-vent band points in force at ``at`` (default now; Issue #1872): the config edges and the sleep
        window, through the one pure ``nat_vent_band()`` every floor reads (start floor, cycling, hard exit,
        dashboard, timeline). The engine arms the flat sleep band at bedtime (#1610), so there is no ramp here.

        ``in_sleep_window`` (Issue #1876): ask for the night (True) or day (False) band instead of the one in force
        (the night on-point a predicted or idle night start waits for)."""
        comfort_heat = float(comfort_setting(self.host.config, "comfort_heat", DEFAULT_COMFORT_HEAT, at=at))
        return nat_vent_band(
            comfort_heat_raw=comfort_heat,
            comfort_cool=float(comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL, at=at)),
            sleep_heat=float(self.host.config.get(CONF_SLEEP_HEAT, comfort_heat)),
            in_sleep_window=_in_sleep_window(at if at is not None else dt_util.now(), self.host.config)
            if in_sleep_window is None
            else in_sleep_window,
            hysteresis=float(self.host.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F)),
            sleep_cool=float(self.host.config.get(CONF_SLEEP_COOL, DEFAULT_SLEEP_COOL)),
        )

    def nat_vent_start_band(self, at: datetime) -> tuple[NatVentBand, float]:
        """The band the start veto reads at ``at`` (Issue #1872, review A7): the occupied band (``nat_vent_band_now``)
        at home, the armed away / vacation setback band while nobody is home (REPLAY used the band in force: 63/79
        away, 60/82 vacation), so an empty house is not refused against the occupied floor. Returned with the cool
        edge the forecast thresholds compare against (review C N4): ``comfort_cool`` at home, the setback ceiling while
        away / on vacation."""
        occupancy = self.host.occupancy_mode
        classification = self.host.current_classification
        if occupancy not in (OCCUPANCY_AWAY, OCCUPANCY_VACATION) or classification is None:
            return self.nat_vent_band_now(at), float(
                comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL, at=at)
            )
        armed = resolve_active_band(classification, self.host.config, occupancy_mode=occupancy, now=at)
        band = nat_vent_band(
            comfort_heat_raw=float(armed.floor),
            comfort_cool=float(armed.ceiling),
            sleep_heat=float(armed.floor),
            in_sleep_window=False,
            hysteresis=float(self.host.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F)),
        )
        return band, float(armed.ceiling)

    def _note_sleep_vent_target_above_band(self, target: float, sleep_heat: float) -> None:
        """Log once per night that the overnight nat-vent target sits above ``sleep_cool`` and why (Issue #1514).

        ``sleep_heat + hysteresis`` lands above ``sleep_cool`` only on a sleep band narrower than the hysteresis, which
        setup warns about (narrow or inverted gap). That is the expected result of the occupant's setting (owner ruling
        2026-11-10), not something to correct: the log names the narrow sleep band as the cause.
        """
        sleep_cool = float(self.host.config.get(CONF_SLEEP_COOL, DEFAULT_SLEEP_COOL))
        if target <= sleep_cool + 0.05:
            return
        night = dt_util.now().date().isoformat()
        if self._narrow_sleep_vent_logged_on == night:
            return
        self._narrow_sleep_vent_logged_on = night
        _LOGGER.info(
            "Nat-vent overnight target %s is above sleep cool %s because the sleep band (%s to %s) is narrower than"
            " the cycling step -- the narrow gap setup warns about; expected, nothing is changed role=%s",
            self.host.t(target),
            self.host.t(sleep_cool),
            self.host.t(sleep_heat),
            self.host.t(sleep_cool),
            self.host.role,
        )

    def build_nat_vent_fsm_inputs(
        self,
        *,
        now: datetime,
        indoor: float | None,
        outdoor: float | None,
        hysteresis: float | None = None,
        paused_by_door: bool | None = None,
        fan_hardware_active: bool | None = None,
        grace_active: bool | None = None,
        apply_reactivation_floor: bool = False,
        start_guards: bool = False,
        soft_start_enabled: bool = True,
        override_cleared: bool = False,
        humid_guard: bool = True,
        fan_ownership: bool = True,
    ) -> NatVentFsmInputs:
        """Build the FSM's input snapshot from current engine state (Issue #594
        Phase R, Step 2). Issue #757 Phase 6 Step 5: this was previously also shared
        with ``coordinator._evaluate_nat_vent_fsm()``'s shadow-diagnostic
        construction — that method (a third, independent replica used only for
        comparison) has been deleted along with nat-vent's own shadow-diagnostic
        axes, so this is now the sole builder.

        Args:
            fan_ownership: Issue #1940. False leaves the occupant's fan override and fan-off hold out of the snapshot
                (``override_active`` keeps the occupant's thermostat override only). Only the Whole-house fan
                recommended signal passes False (``NatVentStartProfile.fan_ownership``); every decision keeps True.
            override_cleared: Issue #1142. Build the snapshot as it will read AFTER the grace-expiry handler has
                cleared the manual override and ended the grace (override/grace inputs forced off). Only
                ``_on_grace_expired()``'s prediction of the re-check passes True; it runs before
                ``_clear_manual_override_active()`` but the re-check task runs after it.
            soft_start_enabled: Issue #1142. ``NatVentFsmInputs.soft_start_enabled``: the start sites resolve it
                from their profile and ``CONF_NAT_VENT_SOFT_START_ENABLED``; every other caller keeps True.
            start_guards: Issue #1138 (#1142 D2). ``True`` at the four sites that can START
                nat-vent (window-open handler, paused-by-door reactivation, idle-open re-entry,
                grace-expiry re-check) fills ``NatVentFsmInputs.start_veto`` so the FSM applies
                the forecast-peak and thermal-floor guards. ``False`` (default) for the exit
                chain and startup adoption of an already-running fan, which must not be vetoed.
            grace_active: Overrides ``self._grace_active`` when provided. Issue #757
                Phase 6 Step 5 fix: ``handle_door_window_open()``'s own grace-period
                bypass (Fix 2/#249 — "is outdoor cool enough that grace shouldn't
                block nat-vent") is a DIFFERENT criterion than
                ``_grace_blocks_natvent()``'s overheat exception (Issue #134/#706 —
                "is indoor hot enough that grace shouldn't block nat-vent"). When
                ``handle_door_window_open()``'s own pre-check (calling
                the old reactivation gate (#1142) directly, temperature-only, no grace
                awareness) already decided reactivation is favorable and fell
                through, the immediately-following FSM gate call must not re-block
                on the STILL-True ``self._grace_active`` via the unrelated
                overheat-exception rule — that silently broke the Fix 2 bypass for
                any door-open-during-grace scenario where indoor didn't happen to
                exceed comfort_cool too, live in production since the FSM path went
                authoritative (found when Step 5 made it unconditional).
                ``None`` (every other call site) keeps reading ``self._grace_active``
                live, per Issue #706 Bug D's own fix — this override is narrowly
                scoped to the one call site whose own preceding logic has already
                answered the grace question via a different, already-executed rule.
                (``handle_door_window_open``, ``_re_pause_for_open_sensor``) pass
                ``hysteresis=0.0`` explicitly rather than the configured value — this
                parameter lets a caller preserve that same per-site distinction when
                building FSM inputs instead of always reading the configured value.
                ``None`` (every pre-#694 call site) keeps this method's prior
                behavior unchanged.
            paused_by_door: Overrides ``self._paused_by_door`` when provided. Issue #694
                (Phase 2b): ``check_natural_vent_conditions()``'s idle-open re-entry site
                only ever runs when ``_actively_paused`` is False (see that method's own
                guard) — a real ``_paused_by_door=True and _paused_with_hvac_already_off=
                True`` combination is possible there (the window was never actively
                interrupting HVAC), and the legacy call at that site has never consulted
                the reactivation lockout (only the separate paused-reactivation call site
                does). Feeding the FSM ``self._paused_by_door``'s real value at the
                idle-open site would apply the lockout somewhere legacy never has —
                new decision authority, out of this wiring-only issue's scope. ``False``
                is passed explicitly at that one call site to preserve the exact legacy
                gap; ``None`` (every other caller) keeps this method's prior behavior
                (``self._paused_by_door``) unchanged.
            fan_hardware_active: Overrides ``fan_owner.active`` when provided. Issue #698
                (Phase 2d): only ``nat_vent_temperature_check()``'s FSM-authoritative
                branch needs this — it's the sole caller whose ``transition()`` result
                is read for ``fan_should_be_active`` (mid-session cycling). ``None``
                (every other caller) keeps this method's prior behavior
                (``fan_owner.active``) unchanged — harmless either way, since none of
                those other call sites read ``NatVentTransition.fan_should_be_active``.
            apply_reactivation_floor: Issue #775. ``False`` (default) keeps
                ``comfort_heat_raw``/``in_sleep_window`` genuinely raw/live, matching
                every call site's behavior before this issue — correct for a pure
                first-activation/adopt-gate question (``handle_door_window_open()``'s
                dormancy-mirror check, ``fan_owner.reconcile()``'s adopt gate),
                where there is no live session's own cycling band to hold a restart to.
                ``True`` pre-resolves ``comfort_heat_raw`` through
                ``nat_vent_reactivation_floor()`` (the same daytime
                cycling-off-threshold fix the old reactivation gate (#1142)'s 4 legacy
                callers already apply) and forces ``in_sleep_window=False`` as a
                pass-through, so the gate's own sleep-window branch doesn't re-resolve
                an already-resolved value — same convention documented on
                the old reactivation gate (#1142). Set at the 3 call sites that are
                genuinely re-arming a session that already ran and exited: the
                idle-open re-entry check, the paused-by-door reactivation block, and
                ``_re_pause_for_open_sensor``'s reactivation check.

        Issue #706 (Bug D): ``override_active``/``grace_active`` are now always read
        live from engine state — ``bool(fan_owner.override_active or
        self._manual_override_active)`` and ``bool(self._grace_active)``. Before this
        fix, every real production caller of this method left both fields at their
        dataclass default (``False``, added for Issue #687/Phase 2a but never wired
        here), so the FSM was blind to a real override/grace window and could
        disagree with what ``fan_owner.activate()``'s own override guard actually did.

        Issue #717: ``paused_by_door``/``grace_active``/``manual_override_active`` are
        still read directly off the canonical attributes here — see
        ``_dispatched_paused_by_door``'s declaration comment in ``__init__`` for why a
        same-instance mirror sourced *only* from dispatcher events turned out to be
        the wrong design (it broke the established direct-attribute-assignment test
        fixture convention across 40+ test files, for no real staleness benefit: this
        engine both emits and consumes, so same-object attribute access can never go
        stale the way a genuine cross-instance mirror could). The dispatcher's value
        today is the real, tested emit/audit-trail wiring at every genuine transition
        — proven by ``check_registry_completeness()`` and the dispatcher's own
        ``event_log`` — not as the sole gate on these reads.
        """
        from .nat_vent_fsm import NatVentFsmInputs

        comfort_heat_raw = float(comfort_setting(self.host.config, "comfort_heat", DEFAULT_COMFORT_HEAT, at=now))
        _configured_hysteresis = float(self.host.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F))
        _hysteresis = hysteresis if hysteresis is not None else _configured_hysteresis
        _paused_by_door = paused_by_door if paused_by_door is not None else bool(self.host.paused_by_door)
        _fan_hardware_active = fan_hardware_active if fan_hardware_active is not None else bool(self.host.fan.active)
        _override_active = bool(self.host.fan.override_active or self.host.manual_override_active)
        _grace_active = grace_active if grace_active is not None else bool(self.host.grace_active)
        if override_cleared:
            _override_active = bool(self.host.fan.override_active)
            _grace_active = False
        if not fan_ownership:
            _override_active = bool(self.host.manual_override_active)
        _sleep_heat = float(self.host.config.get(CONF_SLEEP_HEAT, comfort_heat_raw))
        _comfort_cool = float(comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL, at=now))
        _in_sleep_window_val = _in_sleep_window(now, self.host.config)
        # Issue #1876 / #1879: every START question carries the live band's cycling inputs (the real edges, the sleep
        # window and the configured hysteresis, read before the profile adjustments below), so a new session never
        # runs its fan where the session's own cycling would not: idle at night below the on-point, idle by day at or
        # below the off-point (``NatVentFsmInputs.start_idle_cycling``).
        # The real fan state: a fan already running (a second window, an adopted or min-runtime run) keeps running
        # under the cycling hysteresis instead of being reported as an idle start (#1876 review).
        _start_idle_cycling = (
            NatVentCyclingInputs(
                indoor=indoor,
                outdoor=outdoor,
                comfort_heat_raw=comfort_heat_raw,
                sleep_heat=_sleep_heat,
                in_sleep_window=_in_sleep_window_val,
                comfort_cool=_comfort_cool,
                hysteresis=_configured_hysteresis,
                fan_hardware_active=_fan_hardware_active,
            )
            if start_guards
            else None
        )
        if apply_reactivation_floor:
            # Issue #775: pre-resolve through the same daytime cycling-off-threshold
            # formula nat_vent_reactivation_floor() already applies for every other
            # reactivation call site, then force in_sleep_window=False so the gate's
            # own sleep-window branch treats this as already-resolved (same
            # pass-through convention documented on the old reactivation gate (#1142)). Note
            # this reassigns comfort_heat_raw AFTER _sleep_heat's own raw-comfort_heat
            # fallback above is computed, so _sleep_heat is never accidentally
            # derived from the already-tightened value.
            # Issue #1872 (review B#10): the band at ``now`` -- the future time for the "Next Automation" scan --
            # not at the real clock, so a scan across bedtime reads one band for the gate and the veto.
            comfort_heat_raw = self.nat_vent_band_now(now).off
            _in_sleep_window_val = False
        return NatVentFsmInputs(
            indoor=indoor,
            outdoor=outdoor,
            comfort_heat_raw=comfort_heat_raw,
            sleep_heat=_sleep_heat,
            in_sleep_window=_in_sleep_window_val,
            comfort_cool=float(comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL, at=now)),
            nat_vent_delta=float(self.host.config.get(CONF_NATURAL_VENT_DELTA, DEFAULT_NATURAL_VENT_DELTA)),
            hysteresis=_hysteresis,
            # Issue #757 Phase 6 Step 4 fix: same "whole_house_fan" wrong-default bug
            # found and fixed in _build_door_window_fsm_inputs() (this method's own
            # sibling builder, and the original source of the copy-paste — see that
            # method's comment for the full incident). Fixed here too for consistency —
            # this was a live latent bug for any caller of this method with no
            # fan_mode configured, now unconditionally reachable since Step 5.
            fan_mode=str(self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)),
            aggressive_savings=bool(self.host.config.get("aggressive_savings", False)),
            occupancy_mode=self.host.occupancy_mode,
            outdoor_today_peak=self.host.facts(now).outdoor_today_peak,
            outdoor_sample_count=self.host.facts(now).outdoor_today_sample_count,
            peak_decline_margin=PEAK_DECLINE_MARGIN_F,
            paused_by_door=_paused_by_door,
            outdoor_exit_time=self.outdoor_exit_time,
            lockout_seconds=float(
                self.host.config.get(CONF_NAT_VENT_REACTIVATION_LOCKOUT_S, NAT_VENT_REACTIVATION_LOCKOUT_S)
            ),
            now=now,
            fan_hardware_active=_fan_hardware_active,
            override_active=_override_active,
            grace_active=_grace_active,
            # Issue #1205: the #134 overheat exception never overrides the occupant's fan-off hold. Read live from
            # the engine (not from the grace_active override above, which a caller may force False).
            fan_off_hold_active=self.host.fan.off_hold_active() if fan_ownership else False,
            manual_override_active=bool(self.host.manual_override_active) and not override_cleared,
            manual_override_mode=None if override_cleared else self.host.manual_override_mode,
            start_veto=self._build_nat_vent_start_veto_inputs(
                now=now, indoor=indoor, outdoor=outdoor, humid_guard=humid_guard
            )
            if start_guards
            else None,
            soft_start_enabled=soft_start_enabled,
            start_idle_cycling=_start_idle_cycling,
            bedtime_advice_holds=self._bedtime_advice_holds(now) if start_guards else False,
        )

    def _bedtime_advice_holds(self, now: datetime) -> bool:
        """Whether the bedtime window advice holds at ``now`` (Issue #1876): the coordinator's projection says open
        windows would take the sleep-window sensor below the sleep floor before wake (and nothing still needs cooling).
        A start is then vetoed. False on a bare engine or when the provider fails."""
        provider = self.host.bedtime_advice_provider
        if provider is None:
            return False
        try:
            return bool(provider(now))
        except Exception:  # noqa: BLE001 - advice never breaks a start decision
            return False

    def fan_session_about_to_take_over(self, *, caller: str) -> bool:
        """Whether the paused-by-door reactivation will start a fan session on its next check (Issue #1142).

        Asked by the two safety nets that pause an open window outside the window-open handler (the scheduled
        routines' re-check and the comfort-band guard) so they pause QUIETLY: rule 3 still holds, but "HVAC paused"
        is not announced when the fan starts and clears it seconds later. The answer is the nat-vent FSM's, not a
        copy: the routine-recheck profile asks it as if the pause were already recorded.
        """
        transition = self.nat_vent_start_decision(
            NAT_VENT_START_ROUTINE_RECHECK, indoor=self.host.indoor_temp_f(), outdoor=self.host.last_outdoor_temp
        )
        take_over = transition.to_state in (
            NatVentLifecycleState.ACTIVE_FULL_GATE,
            NatVentLifecycleState.ACTIVE_SOFT_START,
        )
        if take_over:
            # Issue #1225 item 1: the FSM's fan-available check is config-only. If ``fan_owner.activate()`` would refuse
            # the start at runtime the fan never takes over, and a pause kept quiet on that promise would never be
            # announced -- the house sits unconditioned in silence. Say so loudly instead.
            refusal = self.host.fan.fan_start_runtime_refusal()
            if refusal is None and self.no_live_open_sensor_for_start():
                # Issue #1298: the pause may be held only by a dark sensor (last reading open, #1181). Every start
                # site refuses then (#1289), so the fan never takes over -- the same predicate keeps this loud.
                refusal = "no monitored door/window reads open past its delay (dark or still inside its delay)"
            if refusal is not None:
                _LOGGER.info(
                    "%s: door/window pause stays loud -- the fan session cannot start right now (%s)", caller, refusal
                )
                return False
        if take_over:
            _LOGGER.info(
                "%s: door/window pause will be quiet -- a fan session is about to take over (to_state=%s)",
                caller,
                transition.to_state.value,
            )
        return take_over

    def nat_vent_start_decision(
        self,
        profile: NatVentStartProfile,
        *,
        indoor: float | None,
        outdoor: float | None,
        override_cleared: bool = False,
        at: datetime | None = None,
    ) -> NatVentTransition:
        """Ask the nat-vent FSM "may a fan session start now?" for one site's profile (Issue #1142).

        Shell glue: builds the FSM inputs from ``profile`` (always with the start guards) and returns the FSM's
        own ``NatVentTransition``. ``to_state`` is ``ACTIVE_FULL_GATE`` / ``ACTIVE_SOFT_START`` when a session
        may start, ``PAUSED_REACTIVATION_LOCKOUT`` when the lockout holds, and ``INACTIVE`` otherwise (with
        ``veto`` set when the temperature gate passed but a start rule refused it).
        ``at``: ask as of a future time (the "Next Automation" prediction); default is now.
        """
        from .nat_vent_fsm import NatVentFsmEvent, NatVentFsmEventKind
        from .nat_vent_fsm import transition as _nat_vent_transition

        _state, _inputs = self._nat_vent_start_inputs(
            profile, indoor=indoor, outdoor=outdoor, override_cleared=override_cleared, at=at
        )
        return _nat_vent_transition(_state, NatVentFsmEvent(kind=NatVentFsmEventKind.TICK, inputs=_inputs))

    def _nat_vent_start_inputs(
        self,
        profile: NatVentStartProfile,
        *,
        indoor: float | None,
        outdoor: float | None,
        override_cleared: bool = False,
        at: datetime | None = None,
        fan_hardware_active: bool | None = None,
    ) -> tuple[NatVentLifecycleState, NatVentFsmInputs]:
        """The state and FSM inputs ``nat_vent_start_decision()`` asks with (Issue #1142; split out for #1940, whose
        signal also needs the inputs to say which part of the gate said no). ``fan_hardware_active``: the fan's real
        state for the idle-start cycling answer (None reads ``fan_owner.active``, as every decision does)."""
        _soft_start = profile.soft_start and bool(
            self.host.config.get(CONF_NAT_VENT_SOFT_START_ENABLED, DEFAULT_NAT_VENT_SOFT_START_ENABLED)
        )
        _inputs = self.build_nat_vent_fsm_inputs(
            now=at if at is not None else dt_util.now(),
            indoor=indoor,
            outdoor=outdoor,
            hysteresis=profile.hysteresis,
            grace_active=profile.grace_active,
            paused_by_door=profile.paused_by_door,
            apply_reactivation_floor=profile.apply_reactivation_floor,
            start_guards=True,
            soft_start_enabled=_soft_start,
            override_cleared=override_cleared,
            humid_guard=profile.humid_guard,
            fan_hardware_active=fan_hardware_active,
            fan_ownership=profile.fan_ownership,
        )
        _state = self.nat_vent_lifecycle_state if profile.live_lifecycle_state else NatVentLifecycleState.INACTIVE
        return _state, _inputs

    def whole_house_fan_signal_facts(
        self, *, economizer_windows_open: bool, current_hour: int
    ) -> WhfSignalFacts | None:
        """The answers the "Whole-house fan recommended" signal is made of (Issue #1940), None unless the fan mode is
        the whole-house fan. A pure read: nothing is logged, recorded or commanded.

        Each fact is an existing function's answer (see ``whf_signal.WhfSignalFacts``);
        ``whf_signal.decide_whf_signal`` orders them. The nat-vent question leaves out the fan's ownership and Climate
        Advisor's graces (``NAT_VENT_START_SIGNAL``; a live session is asked the same way), so the answer says whether
        the fan would help, whoever runs it. ``economizer_windows_open`` is the coordinator's window fact the
        economizer is asked with.
        """
        from .economizer_fsm import EconomizerFsmEvent, EconomizerFsmEventKind
        from .economizer_fsm import transition as _economizer_transition
        from .fan_fsm import FanFsmEvent, FanFsmEventKind
        from .fan_fsm import transition as _fan_transition
        from .nat_vent_fsm import NatVentFsmEvent, NatVentFsmEventKind, explain_entry_gate
        from .nat_vent_fsm import transition as _nat_vent_transition
        from .whf_signal import WhfSignalFacts

        if self.host.config.get(CONF_FAN_MODE) != FAN_MODE_WHOLE_HOUSE:
            return None
        indoor = self.host.indoor_temp_f()
        outdoor = self.host.last_outdoor_temp
        fan_running = bool(self.host.fan.active or self.host.whf_safety.physically_running())

        session = bool(self.active)
        if session:
            nv_state = self.nat_vent_lifecycle_state
            nv_inputs = self.build_nat_vent_fsm_inputs(
                now=dt_util.now(),
                indoor=indoor,
                outdoor=outdoor,
                grace_active=False,
                fan_hardware_active=fan_running,
                fan_ownership=False,
            )
            gate_failures: tuple[str, ...] = ()
        else:
            nv_state, nv_inputs = self._nat_vent_start_inputs(
                NAT_VENT_START_SIGNAL, indoor=indoor, outdoor=outdoor, fan_hardware_active=fan_running
            )
            gate_failures = tuple(explain_entry_gate(nv_inputs))
        nat_vent = _nat_vent_transition(nv_state, NatVentFsmEvent(kind=NatVentFsmEventKind.TICK, inputs=nv_inputs))

        economizer = None
        if outdoor is not None:
            eco_inputs = self.host.window_cooling.build_fsm_inputs(
                outdoor_temp=outdoor,
                indoor_temp=indoor,
                windows_physically_open=economizer_windows_open,
                current_hour=current_hour,
            )
            economizer = _economizer_transition(
                self.host.window_cooling.lifecycle_state,
                EconomizerFsmEvent(kind=EconomizerFsmEventKind.TICK, inputs=eco_inputs),
            )

        # The tick-level fan stop check, asked the way ``fan_thermostat_check`` asks it (the fan FSM's own dispatch;
        # read here without applying the transition).
        stop_check = _fan_transition(
            self.host.fan.lifecycle_state,
            FanFsmEvent(
                kind=FanFsmEventKind.THERMOSTAT_CHECK_TICK,
                inputs=self.host.fan.build_fan_fsm_inputs(indoor=indoor, outdoor=outdoor),
            ),
        ).thermostat_outcome

        return WhfSignalFacts(
            fireplace=self.host.fireplace_lock,
            windows_closed=self.host.whf_safety.start_blocked_by_sealed_house()
            or not self.host.any_monitored_sensor_open(),
            window_settling=self.no_live_open_sensor_for_start(),
            indoor_known=not self.host.fan_start_blind(),
            occupant_thermostat=bool(self.host.manual_override_active),
            fan_running=fan_running,
            outdoor_air_blocked=self.host.outdoor_air_blocked(),
            humid_blocks=self.host.humid_air_verdict().blocks,
            nat_vent_session=session,
            nat_vent=nat_vent,
            gate_failures=gate_failures,
            economizer=economizer,
            economizer_session=self.host.window_cooling.session_active,
            thermostat_check=stop_check or FanThermostatOutcome.KEEP,
        )

    def _forecast_peak_next_2h(self, now: datetime) -> float | None:
        """Highest hourly-forecast temperature in the next 2 hours, or None (Issue #1138).

        Issue #1443: the engine never sees the forecast list. The coordinator computes the peak
        (``engine_inputs.forecast_peak_next_2h``) into the facts it passes in for this decision, and the engine hands
        the number to ``nat_vent_gate.decide_nat_vent_start_veto`` as ``forecast_peak_2h``.
        """
        return self.host.facts(now).forecast_peak_2h

    def _build_nat_vent_start_veto_inputs(
        self, *, now: datetime, indoor: float | None, outdoor: float | None, humid_guard: bool = True
    ) -> NatVentStartVetoInputs:
        """Inputs for the forecast-peak / thermal-floor start guards (Issue #1138) and the humid-air guard (Issue
        #1691: the facts' dew points and latches with the configured ceiling; left at the defaults, i.e. not asked,
        when ``humid_guard`` is False)."""
        thermal = self.host.control_model()
        facts = self.host.facts(now)
        humid: dict[str, Any] = {}
        if humid_guard:
            humid = {
                "indoor_dew_point_f": facts.indoor_dew_point_f,
                "outdoor_dew_point_f": facts.outdoor_dew_point_f,
                "humid_latches": facts.humid_latches,
                "humid_ceiling_f": humid_air_ceiling_from_config(self.host.config),
            }
        if humid_guard:
            # Issue #1867: the user's "Outdoor air not suitable" entity, asked with the humid-air guard (the "Next
            # Automation" prediction leaves both out and skips its scan while either blocks live).
            humid["outdoor_air_blocked"] = self.host.outdoor_air_blocked()
        # Issue #1872: the heat-side guards, at every live start site (prediction included: one answer). The band in
        # force at ``now`` (the future time for the prediction scan; the armed setback band while away). Note for the
        # prediction: a heating run still open is counted up to the scanned time, so it blocks each predicted start
        # until the scan passes the 3 h window (conservative; the live answer is asked again at that time).
        band, cool_edge = self.nat_vent_start_band(now)
        rate = resolve_vent_rate(thermal)
        return NatVentStartVetoInputs(
            outdoor=outdoor,
            indoor=indoor,
            comfort_heat=band.off,
            comfort_cool=float(comfort_setting(self.host.config, "comfort_cool", DEFAULT_COMFORT_COOL, at=now)),
            heat_guard_cool=cool_edge,
            nat_vent_delta=float(self.host.config.get(CONF_NATURAL_VENT_DELTA, DEFAULT_NATURAL_VENT_DELTA)),
            forecast_peak_2h=self._forecast_peak_next_2h(now),
            heat_side_guards=True,
            band=band,
            forecast_high_24h=facts.forecast_high_24h,
            forecast_24h_full=facts.forecast_24h_full,
            day_high_max=facts.day_high_max,
            heating_minutes_recent=self.host.radiator.heating_minutes_in_window(now),
            occupant_heat_recent=self._occupant_heat_recent(now),
            vent_rate_per_h=rate.per_h,
            vent_rate_source=rate.source,
            **humid,
        )

    def report_nat_vent_start_veto(self, veto: NatVentStartVeto, *, entity_id: str) -> None:
        """Log (and for the two guards, emit the Activity Report event for) a refused nat-vent start.

        Moved verbatim from the inline Phase 2 guards of ``handle_door_window_open()`` (Issue #1138):
        same log lines, same event types and payloads.
        """
        if veto.reason == FORECAST_PEAK_ABOVE_THRESHOLD:
            _LOGGER.info(
                "Nat vent skipped: forecast peak %.1f°F > threshold %.1f°F within 2 hr",
                veto.forecast_peak,
                veto.threshold,
            )
            if self.host.emit_event:
                self.host.emit_event(
                    "nat_vent_forecast_skip",
                    {
                        "forecast_peak": veto.forecast_peak,
                        "threshold": veto.threshold,
                        "fan_device": _fan_device_label(self.host.config),
                    },
                )
        elif veto.reason == VETO_BEDTIME_CLOSE_WINDOWS:
            # Issue #1876: the occupant is told to close the windows before bed (one notice per night); no row here.
            _LOGGER.info(
                "Nat vent skipped: bedtime window advice holds -- open windows would take the sleep-window sensor "
                "below the sleep floor before wake (%s)",
                entity_id,
            )
        elif veto.reason == OUTDOOR_AIR:
            self.host.report_outdoor_air_skip("nat_vent")  # Issue #1867
        elif veto.reason == HUMID_AIR:
            self.host.report_humid_air_skip(
                veto.humid_reason,
                veto.indoor_dew_point_f,
                veto.outdoor_dew_point_f,
                veto.humid_ceiling_f,
                "nat_vent",
            )
        elif veto.reason in HEAT_SIDE_VETO_REASONS:
            self._report_heat_side_veto(veto)
        else:
            _LOGGER.info(
                "Nat vent not started (%s): %s (fan_mode=%s) — an open window pauses HVAC like any other",
                entity_id,
                veto.reason,
                self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
            )

    def _report_heat_side_veto(self, veto: NatVentStartVeto) -> None:
        """Issue #1872: INFO line and Activity row for a heat-side start refusal, once per reason per
        ``NAT_VENT_HEAT_VETO_REPORT_INTERVAL_S`` (every start site asks again on each check while the window stays
        open; the repeats log at DEBUG). The line names the numbers and the floor actually used."""
        now = dt_util.now()
        last = self._heat_veto_reported
        repeat = (
            last is not None
            and last[0] == veto.reason
            and 0 <= seconds_since(last[1], now=now) < NAT_VENT_HEAT_VETO_REPORT_INTERVAL_S
        )

        def _f(value: float | None, digits: int = 1) -> float | None:
            return round(value, digits) if value is not None else None

        common = {
            "indoor_temp": _f(veto.indoor),
            "outdoor_temp": _f(veto.outdoor),
            "floor": _f(veto.floor),
            "forecast_high": _f(veto.forecast_high_24h),
            "fan_device": _fan_device_label(self.host.config),
        }
        if veto.reason == NO_COOLING_DAY:
            event = "nat_vent_no_cooling_day_skip"
            payload = {**common, "comfort_cool": _f(veto.threshold)}
            line = (
                "Nat vent skipped: no cooling need -- forecast high %s over the next 24 h, outdoor %s is cold"
                " (indoor=%s floor=%s comfort_cool=%s)"
            )
            args: tuple[Any, ...] = (veto.forecast_high_24h, veto.outdoor, veto.indoor, veto.floor, veto.threshold)
        elif veto.reason == RECENT_HEATING:
            event = "nat_vent_recent_heat_skip"
            payload = {
                **common,
                "heating_minutes": _f(veto.heating_minutes, 0),
                "window_h": NAT_VENT_RECENT_HEAT_WINDOW_H,
                "occupant_heat": veto.occupant_heat,
            }
            line = (
                "Nat vent skipped: the house was being heated -- heating_minutes=%s in the last %.0f h"
                " occupant_heat=%s (indoor=%s outdoor=%s floor=%s)"
            )
            args = (
                veto.heating_minutes,
                NAT_VENT_RECENT_HEAT_WINDOW_H,
                veto.occupant_heat,
                veto.indoor,
                veto.outdoor,
                veto.floor,
            )
        else:  # FLOOR_IMMINENT
            event = "nat_vent_floor_imminent_skip"
            payload = {
                **common,
                "time_to_floor_hr": _f(veto.time_to_floor_hr, 2),
                "comfort_heat": _f(veto.comfort_heat),
                "vent_rate": _f(veto.vent_rate_per_h, 3),
                "rate_source": veto.vent_rate_source,
            }
            line = (
                "Nat vent skipped: floor reached in %.2f hr < %.1f hr (indoor=%s outdoor=%s floor=%s"
                " vent_rate=%s rate_source=%s)"
            )
            args = (
                veto.time_to_floor_hr or 0.0,
                MIN_VIABLE_NAT_VENT_HOURS,
                veto.indoor,
                veto.outdoor,
                veto.floor,
                veto.vent_rate_per_h,
                veto.vent_rate_source or "none (indoor at or below the cycle-off point)",
            )
        if repeat:
            _LOGGER.debug(line + " [repeat]", *args)
            return
        self._heat_veto_reported = (veto.reason, now)
        _LOGGER.info(line, *args)
        if not self.host.emit_event:
            return
        # Literal event names on purpose (review B#12): tests/test_activity_renderers.py finds each renderer's emit
        # call by its string literal, so one ``self._emit_event_callback(event, payload)`` would read as dead code.
        if event == "nat_vent_no_cooling_day_skip":
            self.host.emit_event("nat_vent_no_cooling_day_skip", payload)
        elif event == "nat_vent_recent_heat_skip":
            self.host.emit_event("nat_vent_recent_heat_skip", payload)
        else:
            self.host.emit_event("nat_vent_floor_imminent_skip", payload)

    @property
    def nat_vent_lifecycle_state(self) -> NatVentLifecycleState:
        """Current nat-vent session state, derived from existing flags (Issue #606).

        Purely a computed view of ``active``/``soft_start``/
        ``_paused_by_door``/``outdoor_exit_time``, so it cannot desync from
        the flags it reads. See ``nat_vent_lifecycle.py`` for the pure derivation.

        As of Issue #757 Phase 6 Step 5, this is a production decision input, not
        read-only observability: it unconditionally supplies the FSM's starting state
        at 3 of the 4 wired call sites (the idle-open re-entry site and both
        paused-reactivation branches) — ``handle_door_window_open()``'s entry-gate site
        and ``fan_owner.reconcile()`` deliberately force ``INACTIVE`` instead,
        since those are pure entry-gate questions independent of live session state
        (see their own rationale comments).
        """
        lockout_s = float(self.host.config.get(CONF_NAT_VENT_REACTIVATION_LOCKOUT_S, NAT_VENT_REACTIVATION_LOCKOUT_S))
        return derive_nat_vent_lifecycle_state(
            NatVentLifecycleInputs(
                natural_vent_active=self.active,
                nat_vent_soft_start=self.soft_start,
                paused_by_door=self.host.paused_by_door,
                outdoor_exit_time=self.outdoor_exit_time,
                now=dt_util.now(),
                lockout_seconds=lockout_s,
            )
        )

    def _apply_nat_vent_fsm_state(self, state: NatVentLifecycleState, *, keep_door_pause: bool = False) -> None:
        """Write ``active``/``soft_start``/``_paused_by_door``
        from a ``nat_vent_fsm.transition()`` result (Issue #594 Phase R, Phase 2f).

        Inverse of ``nat_vent_lifecycle_state``'s derivation — see
        ``nat_vent_lifecycle.py``'s ``derive_nat_vent_lifecycle_state()``.
        Deliberately does NOT touch ``outdoor_exit_time`` — the FSM's
        ``to_state`` alone cannot distinguish "just entered lockout" from
        "already mid-lockout," and only the outdoor-reversal exit path
        (``exit_nat_vent(set_outdoor_exit_time=True)``) has the information
        needed to arm it, same exclusion-list treatment as door/window's
        ``_grace_end_time``.

        Called from production at 5 sites (``handle_door_window_open()``,
        ``check_natural_vent_conditions()``'s idle-open re-entry and
        reactivation-while-paused branches, and ``fan_owner.reconcile()``) —
        unconditionally as of Issue #757 Phase 6 Step 5.

        Issue #717: this is a SECOND real writer of ``_paused_by_door``, outside
        ``_resolve_door_window_pause_flags()``'s own before/after diff — the nat-vent
        FSM can set this door/window-owned field directly. Needs its own before/after
        diff so DOOR_PAUSE_STARTED/ENDED still fires correctly on this path — found the
        same way Phase 1 found ``coordinator.py:5088``: a second real writer of a
        field this issue is already instrumenting.

        ``keep_door_pause`` (Issue #1132): a refused paused-reactivation keeps the door/window
        pause, so this writer must not clear it -- clearing then re-recording it emitted a
        spurious DOOR_PAUSE_ENDED/STARTED pair for a pause that never ended.
        """
        _paused_before = bool(self.host.paused_by_door)
        _session_was_active = bool(self.active)
        self.active = state in (
            NatVentLifecycleState.ACTIVE_FULL_GATE,
            NatVentLifecycleState.ACTIVE_SOFT_START,
        )
        if self.active and not _session_was_active:
            # Issue #1225 item 3: reset on the session-START edge, not on each way a session can end (the occupant
            # fan-off path, the reconcile no-fan path and this writer's own stop never did): "once per session".
            self.close_windows_advised = False
        self.soft_start = state == NatVentLifecycleState.ACTIVE_SOFT_START
        self.host.set_door_pause(
            state == NatVentLifecycleState.PAUSED_REACTIVATION_LOCKOUT or (keep_door_pause and _paused_before)
        )
        self.host.emit_boolean_transition(
            before=_paused_before,
            after=bool(self.host.paused_by_door),
            started=LifecycleEventType.DOOR_PAUSE_STARTED,
            ended=LifecycleEventType.DOOR_PAUSE_ENDED,
            detail="nat_vent_fsm_authoritative",
            caller="_apply_nat_vent_fsm_state",
        )

    async def start_nat_vent_fan(self, *, reason: str | i18n.Msg, start_idle: bool) -> FanCommandResult:
        """The fan half of a nat-vent session START, for every start site (Issue #1876).

        Occupant view: on a cool night with the windows open the whole-house fan no longer runs straight away when
        the bedroom is only just above the sleep floor (its 5-minute minimum run took the bedroom 1-2 degrees under
        the floor). The session starts idle and the fan comes on when the bedroom reaches the cycling on-point.

        ``start_idle`` is the nat-vent FSM's answer (``NatVentTransition.fan_should_be_active is False``). By day, or
        when the bedroom is already at the on-point, this is plain ``fan_owner.activate()``. Idle: the same runtime
        refusals ``fan_owner.activate()`` applies (a fan the occupant owns, the fan-off hold, a protected thermostat
        change, a fireplace, a fan switch that gave up, the blower restriction) give the same results, so a start
        the fan could not make is not recorded either; observe-only gives ``DRY_RUN`` ("no paper sessions", #1304).
        The refusals are the one list (``fan_owner.fan_start_refusal``); a fan already running goes to
        ``fan_owner.activate()`` (``ALREADY_IN_STATE``). Otherwise the whole-house fan takes the thermostat as it would
        at a fan start (``fan_owner.suppress_hvac``:
        rule 2/3, the state a session holds after its fan cycles off) and ``SESSION_IDLE`` is returned.
        """
        if not start_idle:
            return await self.host.fan.activate(reason=reason)
        reason = msg_text(reason)
        refusal = self.host.fan.fan_start_refusal(str(self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)))
        if refusal is not None and refusal[0] is FanCommandResult.ALREADY_IN_STATE:
            # A fan already running is never reported as an idle start (#1876 review A-F5 / B-F6).
            return await self.host.fan.activate(reason=reason)
        if refusal is not None:
            _LOGGER.info("Nat-vent idle start refused: %s (%s)", refusal[1], reason)
            return refusal[0]
        if self.host.refuse_if_shut_down(f"start nat-vent session idle ({reason})"):
            return FanCommandResult.DISABLED
        if self.host.dry_run:
            _LOGGER.info(
                "[DRY RUN] Would start a natural-ventilation session idle (%s) role=%s", reason, self.host.role
            )
            return FanCommandResult.DRY_RUN
        await self.host.fan.suppress_hvac(reason=_R("reason_whf_active_suppress"))
        _LOGGER.info(
            "Nat-vent session started idle: fan off until indoor reaches the cycling on-point %.1f°F (%s) role=%s",
            self.nat_vent_band_now().on,
            reason,
            self.host.role,
        )
        return FanCommandResult.SESSION_IDLE

    def nat_vent_idle_start_fields(self, result: FanCommandResult) -> dict[str, Any]:
        """The start-row field of a session that started idle (Issue #1876): ``fan_starts_at`` = the cycling on-point
        (internal degrees F) the fan waits for. Empty for a fan that started (the row then reads as before)."""
        if result is not FanCommandResult.SESSION_IDLE:
            return {}
        return {"fan_starts_at": round(self.nat_vent_band_now().on, 2)}

    async def activate_fan_for_paused_reactivation(
        self,
        to_state: NatVentLifecycleState,
        *,
        reason: str | i18n.Msg,
        outdoor: float | None,
        indoor: float | None,
        start_idle: bool = False,
    ) -> tuple[bool, FanCommandResult]:
        """Issue #1132: fan-ON for a nat-vent reactivation while a door/window pause may be recorded.

        Shared by the three reactivation sites. Captures whether a pause was recorded, runs
        ``fan_owner.activate()``, applies the nat-vent FSM state via
        ``apply_nat_vent_fsm_state_after_activation()``, and -- when the activation was not applied
        -- keeps the pause. Returns ``(applied, result)``; callers clear the pause only if ``applied``.
        """
        reason = msg_text(reason)  # Issue #1341: a Msg reason becomes its English text plus the message
        result = await self.start_nat_vent_fan(reason=reason, start_idle=start_idle)  # Issue #1876
        applied = self._nat_vent_activation_applied(result)
        self.apply_nat_vent_fsm_state_after_activation(to_state, result, keep_door_pause=True)
        if not applied:
            self.host.keep_pause_after_refused_reactivation(result, outdoor, indoor)
        return applied, result

    @staticmethod
    def _nat_vent_activation_applied(activation_result: FanCommandResult) -> bool:
        """True when ``fan_owner.activate()``'s result means the nat-vent activation was applied
        (a nat-vent session is recorded; ALREADY_IN_STATE counts as applied; DISABLED and SUPPRESSED do
        not -- Issue #1140: no working fan means no session).

        Issue #1132 (mirror of #931): the "paused-by-door nat-vent reactivation" sites used to
        clear the door/window pause unconditionally after ``await fan_owner.activate(...)``. An
        OVERRIDDEN or rate-limited command left HVAC off with no pause recorded and no nat-vent
        session (the occupant's HVAC stays off after the window closes). Those sites now clear the
        pause only when this returns True -- the exact predicate
        ``apply_nat_vent_fsm_state_after_activation()`` uses to decide whether a session is
        recorded, so "pause cleared" implies "session recorded".
        """
        return activation_result not in _NAT_VENT_ACTIVATION_NOT_APPLIED

    def apply_nat_vent_fsm_state_after_activation(
        self,
        to_state: NatVentLifecycleState,
        activation_result: FanCommandResult,
        *,
        keep_door_pause: bool = False,
    ) -> None:
        """Apply an FSM decision computed BEFORE an ``await fan_owner.activate(...)``
        call, guarding against the Issue #706 Bug F race and the Issue #935
        rate-limit race.

        All production call sites for ``_apply_nat_vent_fsm_state()`` share the
        same shape: compute a ``to_state`` decision, then ``await
        fan_owner.activate(...)`` — a real event-loop yield point — under
        ``_decision_lock``/``_decision_pass``, then apply that pre-await decision.
        ``fan_owner.handle_fan_manual_override()``/``coordinator.fan.async_entity_changed()``
        are NOT lock-protected and can run to completion during that await window,
        setting ``fan_owner.override_active``/starting grace. When that happens,
        ``fan_owner.activate()``'s own override guard rejects the real fan command and
        returns ``FanCommandResult.OVERRIDDEN`` — the definitive, race-free signal
        that the pre-await ``to_state`` is now stale. In that case, apply
        ``INACTIVE`` instead of the stale decision so ``active`` never
        disagrees with the fact the real command was rejected.

        Issue #935: ``FanCommandResult.RATE_LIMITED_NEW``/``RATE_LIMITED_DUP`` mean
        the same thing for this purpose — the Issue #641 rate limiter deferred the
        real fan-ON command (by up to 5 minutes) instead of issuing it now. Applying
        the pre-await ``to_state`` (an ACTIVE_* state) in that case makes
        ``active`` claim a session is running when the fan was never
        actually told to turn on, leaving the home unprotected while the system's own
        status says cooling is active. This is the mirror-image of Issue #931's
        ``end_nat_vent_session()`` fix — but with OPPOSITE correct behavior: on exit
        (#931), preserving the active session lets the existing per-tick retry loop
        (``nat_vent_temperature_check()``) keep checking on its own next cycle. On
        entry (#935), applying INACTIVE here is what lets the existing idle-open
        re-evaluation loop (gated on ``not active``) naturally
        retry on its own next cycle — the two directions need opposite fallback
        states, do not copy #931's "preserve active" pattern onto this method.

        ``DISABLED``/``SUPPRESSED`` (Issue #1140: no working fan, so no session either) and ``DRY_RUN``
        (Issue #1304: observe-only sent nothing -- "no paper sessions") are applied as INACTIVE like the
        three results above. ``EXECUTED`` and
        ``ALREADY_IN_STATE`` mean no override intervened mid-await and no command was
        deferred, so the pre-await ``to_state`` is still correct to apply.
        """
        if activation_result in _NAT_VENT_ACTIVATION_NOT_APPLIED:
            # Issue #935 verification finding: OVERRIDDEN is a genuine anomaly (worth
            # a WARNING), but RATE_LIMITED_NEW/DUP is routine anti-cycling behavior
            # that can repeat every tick for up to 5 minutes — same INFO/DEBUG split
            # already used by fan_owner.activate()'s own DEFER_NEW/DEFER_DUPLICATE logging
            # (#649) and end_nat_vent_session() (#931), for the same reason: a
            # per-tick WARNING here would be log noise that dilutes the genuinely
            # anomalous OVERRIDDEN signal.
            if activation_result is FanCommandResult.OVERRIDDEN:
                _log = _LOGGER.warning
            elif activation_result is FanCommandResult.RATE_LIMITED_NEW:
                _log = _LOGGER.info
            else:
                _log = _LOGGER.debug
            _log(
                "Nat-vent FSM state application skipped: fan command was %s"
                " during activation — applying INACTIVE instead of stale %s decision",
                activation_result.name,
                to_state,
            )
            self._apply_nat_vent_fsm_state(NatVentLifecycleState.INACTIVE, keep_door_pause=keep_door_pause)
        else:
            self._apply_nat_vent_fsm_state(to_state)

    def _nat_vent_gate_inputs(
        self,
        *,
        outdoor: float | None,
        indoor: float | None,
        comfort_heat: float,
        comfort_cool: float,
        nat_vent_delta: float,
        hysteresis: float = 0.0,
    ) -> NatVentGateInputs:
        """Build the gate inputs once for both the decision and its logged explanation (Issue #1095)."""
        return NatVentGateInputs(
            outdoor=outdoor,
            indoor=indoor,
            comfort_heat_raw=comfort_heat,
            sleep_heat=comfort_heat,
            in_sleep_window=False,
            comfort_cool=comfort_cool,
            nat_vent_delta=nat_vent_delta,
            hysteresis=hysteresis,
            fan_mode=self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
            aggressive_savings=bool(self.host.config.get("aggressive_savings", False)),
        )

    def _nat_vent_gate_rejections(
        self,
        *,
        outdoor: float | None,
        indoor: float | None,
        comfort_heat: float,
        comfort_cool: float,
        nat_vent_delta: float,
        hysteresis: float = 0.0,
    ) -> list[str]:
        """Why the temperature gate says no (empty list = it says yes). Issue #1095."""
        return explain_nat_vent_gate(
            self._nat_vent_gate_inputs(
                outdoor=outdoor,
                indoor=indoor,
                comfort_heat=comfort_heat,
                comfort_cool=comfort_cool,
                nat_vent_delta=nat_vent_delta,
                hysteresis=hysteresis,
            )
        )

    def log_nat_vent_not_engaged(
        self,
        to_state: NatVentLifecycleState,
        *,
        indoor: float | None,
        outdoor: float | None,
        comfort_heat: float,
        comfort_cool: float,
        nat_vent_delta: float,
        hysteresis: float,
        threshold: float,
        veto: NatVentStartVeto | None = None,
    ) -> None:
        """Log why the nat-vent FSM declined to engage, in the order the FSM itself decides (Issue #1095).

        ``veto`` (Issue #1138/#1140): the start rule that refused an otherwise-passing gate (no
        working fan, forecast peak, imminent floor); the temperature reasons are then empty.

        ``nat_vent_fsm._transition_from_inactive()`` checks override/grace FIRST, then the
        reactivation lockout, then the temperature gate, so reasons are listed in that
        order. Grace blocks unless indoor exceeds ``comfort_cool`` (Issue #134 overheat
        exception, ``nat_vent_fsm._grace_blocks_natvent()``); the same predicate is applied
        here so the log never blames grace for a case the FSM let through. Temperature
        reasons come from the single gate implementation (``explain_nat_vent_gate``). Only the
        full gate is explained: a declined soft-start sub-gate is not itemised.
        """
        reasons: list[str] = []
        if self.host.fan.override_active or self.host.manual_override_active:
            reasons.append("override_active")
        _fan_off_hold = self.host.fan.off_hold_active()
        if self.host.grace_active and not _overheat_bypasses_grace(
            grace_active=True, fan_off_hold_active=_fan_off_hold, indoor=indoor, comfort_cool=comfort_cool
        ):
            reasons.append("grace_active")
        if _fan_off_hold:
            self.host.fan.log_fan_off_hold_beats_ceiling_bypass(indoor=indoor, comfort_cool=comfort_cool)
        if to_state == NatVentLifecycleState.PAUSED_REACTIVATION_LOCKOUT:
            reasons.append("reactivation_lockout")
        if veto is not None:
            reasons.append(veto.reason)
            if veto.reason in (HUMID_AIR, OUTDOOR_AIR) or veto.reason in HEAT_SIDE_VETO_REASONS:
                # Issue #1691: every start site reports a humid refusal (one Activity row per humid spell); Issue
                # #1867: and an "outdoor air not suitable" refusal (one INFO line per spell); Issue #1872: and a
                # heat-side refusal (one Activity row per reason per hour).
                self.report_nat_vent_start_veto(veto, entity_id="")
        reasons.extend(
            self._nat_vent_gate_rejections(
                outdoor=outdoor,
                indoor=indoor,
                comfort_heat=comfort_heat,
                comfort_cool=comfort_cool,
                nat_vent_delta=nat_vent_delta,
                hysteresis=hysteresis,
            )
        )
        values: dict[str, Any] = {}
        if self.host.grace_active:
            values["grace"] = self.host.grace_log_fields(
                self.host.last_grace_trigger, self.host.last_resume_source, self.host.grace_end_time
            )
        values.update(indoor=indoor, outdoor=outdoor, comfort_floor=comfort_heat, threshold=threshold)
        self._log_nat_vent_eval("not engaged", reasons or ["fsm_declined"], **values)

    def _log_nat_vent_eval(self, outcome: str, reasons: list[str], **values: Any) -> None:
        """Log a nat-vent entry-evaluation outcome with its reason (Issue #1095).

        ``check_natural_vent_conditions()`` used to return silently on every skip. INFO on a
        change of (outcome, reasons) so the transition is visible; DEBUG when it repeats so a
        steady state doesn't flood the log every 30-minute cycle.
        """
        reason_text = ",".join(reasons) if reasons else "none"
        key = (outcome, reason_text)
        level = logging.INFO if key != self._last_nat_vent_eval_key else logging.DEBUG
        self._last_nat_vent_eval_key = key
        fields = " ".join(f"{k}={round(v, 1) if isinstance(v, float) else v}" for k, v in values.items())
        _LOGGER.log(level, "Nat-vent evaluation %s: reason=%s %s", outcome, reason_text, fields)

    def _nat_vent_may_soft_start(
        self,
        *,
        outdoor: float | None,
        indoor: float | None,
        comfort_heat: float,
        comfort_cool: float,
        full_gate_active: bool,
    ) -> bool:
        """Shared soft-start sub-gate for nat-vent (Issue #540, scoped from #533).

        Distinct from the old reactivation gate (#1142)/``decide_nat_vent_gate()`` — allows
        WHF purge/comfort activation at outdoor/indoor parity once today's outdoor temp
        is confirmed past its peak and declining, without waiting for the full
        bulk-cooling gate's hysteresis-cleared delta. Opt-out via
        ``CONF_NAT_VENT_SOFT_START_ENABLED`` (default on; disable it if you only want the fan to run once outdoor is
        measurably cooler than indoor). Since Issue #1691 the humid-air guard refuses a soft start on humid outdoor
        air like every other start (``nat_vent_gate.decide_nat_vent_start_veto``, guard 3).
        See ``nat_vent_gate.NatVentSoftStartGateInputs``
        for full field rationale.

        Args:
            outdoor: Current outdoor temperature (°F), or None if unavailable.
            indoor: Current indoor temperature (°F), or None if unavailable.
            comfort_heat: Comfort floor (°F) — already sleep-window-resolved by the
                caller, same as the old reactivation gate (#1142)'s ``comfort_heat`` arg.
            comfort_cool: Comfort ceiling (°F).
            full_gate_active: The caller's own full-gate result (``nat_vent_start_decision()``)
                for the same inputs — soft-start stands down once the full gate would
                already apply, so the two gates never compete for the same activation.
        """
        if not self.host.config.get(CONF_NAT_VENT_SOFT_START_ENABLED, DEFAULT_NAT_VENT_SOFT_START_ENABLED):
            return False
        inputs = NatVentSoftStartGateInputs(
            outdoor=outdoor,
            indoor=indoor,
            comfort_heat=comfort_heat,
            comfort_cool=comfort_cool,
            fan_mode=self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
            outdoor_today_peak=self.host.facts(dt_util.now()).outdoor_today_peak,
            outdoor_sample_count=self.host.facts(dt_util.now()).outdoor_today_sample_count,
            peak_decline_margin=PEAK_DECLINE_MARGIN_F,
            full_gate_active=full_gate_active,
        )
        return decide_nat_vent_soft_start_gate(inputs)

    def _confirm_nat_vent_exit_candidate(self, candidate: Any, now: datetime, *, exempt: bool = False) -> bool:
        """Issue #821: the generalized sustain-confirmation gate underlying
        ``_confirm_nat_vent_exit()`` below, which is the only real caller today
        (itself consumed from the two ``decide_nat_vent_exit()`` call sites,
        ``check_natural_vent_conditions()``'s slow loop and
        ``nat_vent_temperature_check()``'s fast loop).

        ``fan_thermostat_check()``'s own STOP_VIA_NAT_VENT_EXIT/STOP_DEACTIVATE/
        STOP_COOLED_TO_FLOOR outcomes (``fan_thermostat_decision.decide_fan_thermostat_check()``,
        fired on every indoor/outdoor temperature CHANGE) do **not** consult this
        method — that loop is deliberately left un-gated. A first attempt at wiring it
        in here was implemented and reverted during this issue's own Verification pass
        after it broke 6 additional locked golden scenarios; the project owner
        subsequently confirmed leaving it un-gated is the correct, deliberate design
        (rapid-response purpose, Issues #327/#402; already shares the 300s
        reactivation lockout; not implicated in the reported live incident, which
        traced to a slow-loop-only exit reason). See the comment at
        ``fan_thermostat_check()``'s own call site (~ the block right after
        ``outcome = _thermostat_transition.thermostat_outcome``) and
        ``docs/08-COMPUTATION-REFERENCE.md`` §6f for the full rationale — do not
        re-wire this method into that call site without re-reading both first.

        Generalizes the shape ``_confirm_nat_vent_exit()`` needs into a candidate that
        can be any hashable/comparable value (not just ``NatVentExitReason``), since
        this method itself does not know or care what kind of "exit candidate" it's
        timing — it only owns the sustain-confirmation clock's generic bookkeeping.

        ``exempt=True`` commits immediately without arming/consulting the clock (used
        for MANUAL_OVERRIDE_CONFLICT-shaped candidates — a user's own thermostat action
        must stay instantaneous) — mirrors ``is_confirmed()``'s own documented
        recommendation to bypass rather than pass ``sustain_seconds=0``, made visible at
        the call site instead.
        """
        if candidate is None or exempt:
            self._nat_vent_exit_candidate_reason = None
            self._nat_vent_exit_candidate_since = None
            return True

        self._nat_vent_exit_candidate_since = _resolve_candidate_since(
            candidate=candidate,
            previous_candidate=self._nat_vent_exit_candidate_reason,
            previous_since=self._nat_vent_exit_candidate_since,
            now=now,
        )
        self._nat_vent_exit_candidate_reason = candidate
        confirmed = _is_transition_confirmed(
            candidate=candidate,
            candidate_since=self._nat_vent_exit_candidate_since,
            now=now,
            sustain_seconds=NAT_VENT_EXIT_SUSTAIN_S,
        )
        if not confirmed:
            _LOGGER.debug(
                "Nat-vent exit candidate %s not yet sustain-confirmed (since %s, needs %.0fs)",
                candidate,
                self._nat_vent_exit_candidate_since,
                NAT_VENT_EXIT_SUSTAIN_S,
            )
        return confirmed

    def _confirm_nat_vent_exit(self, reason: NatVentExitReason, now: datetime) -> bool:
        """Issue #821: sustain-confirmation gate for decide_nat_vent_exit()'s 5
        non-manual-override exit reasons — shared state between both real call sites
        (check_natural_vent_conditions()'s slow loop and nat_vent_temperature_check()'s
        fast loop, since both evaluate the same underlying "should this session exit"
        question against the same active session). Thin wrapper
        over _confirm_nat_vent_exit_candidate() above, translating NatVentExitReason's
        own NONE/MANUAL_OVERRIDE_CONFLICT exemptions into that shared primitive's
        generic candidate/exempt contract.

        Returns True when the reason should commit NOW: either it's the exempt
        MANUAL_OVERRIDE_CONFLICT reason (a user's own thermostat action — must stay
        instantaneous, never delayed by a dwell timer), or reason == NONE (nothing to
        confirm), or the candidate has now been the standing reading for
        NAT_VENT_EXIT_SUSTAIN_S seconds. Returns False when a real exit candidate
        exists but hasn't been sustained long enough yet — the caller should treat this
        tick as if no exit condition fired (session continues).
        """
        if reason == NatVentExitReason.NONE:
            return self._confirm_nat_vent_exit_candidate(None, now)
        if reason == NatVentExitReason.MANUAL_OVERRIDE_CONFLICT:
            return self._confirm_nat_vent_exit_candidate(reason, now, exempt=True)
        return self._confirm_nat_vent_exit_candidate(reason, now)

    async def apply_nat_vent_hvac_state(self) -> ComfortModeWrite:
        """Apply the correct HVAC state when nat-vent is active.

        Returns what the thermostat holds afterwards (Issue #1597, read by the nat-vent start row): ``family="off"``
        when it is Off (written here, or by the whole-house fan's suppression), or a ``held_reason`` when it was left
        alone (``occupant_change``, ``no_window_settled``, ``fan_not_started``). Every other caller ignores it.

        Called immediately after nat-vent activates (all paths) and on every
        30-minute apply_classification() cycle while nat-vent is active.

        FAN_MODE_WHOLE_HOUSE: no-op -- HVAC is already suppressed by fan_owner.activate().

        FAN_MODE_HVAC (the thermostat's own blower): the thermostat is held OFF while the blower ventilates
        (Issue #1142 D7, owner decision 2026-11-01; rule 3: no heat/cool with a window open after the debounce,
        unless the occupant overrides). This replaces Feat #338's "AC assist" (the full occupied comfort band
        armed so the compressor could back up the breeze), which ran the AC with the window open and, while
        away, wrote the occupied ceiling below the away setback. When the house still gets too warm, Climate
        Advisor tells the occupant to close the windows (``_advise_close_windows_if_too_warm()``) instead of
        cooling into them. Nothing else is written: ending the session restores through
        ``_set_temperature_for_mode()`` (the selector, away- and sleep-aware) in ONE write once the windows are
        closed, or leaves the thermostat Off with the window pause recorded while one is still open.
        Applies to ``aggressive_savings`` on and off alike (Issue #843 already made savings mode arm nothing,
        but it left whatever band was armed before the session in place).

        A change the occupant made at the thermostat is theirs (the same exception rule 3 makes everywhere):
        nothing is written over it.
        """
        fan_mode = self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        if fan_mode in (FAN_MODE_DISABLED, FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
            # WHOLE_HOUSE and BOTH: fan_owner.activate() already called _set_hvac_mode("off") to prevent
            # fighting the exhaust fan.
            _LOGGER.info(
                "_apply_nat_vent_hvac_state: no-op (fan_mode=%s — HVAC suppressed by _activate_fan or disabled)",
                fan_mode,
            )
            # Issue #1597: ownership means Climate Advisor actually turned the HVAC Off (#1293).
            return (
                ComfortModeWrite(family="off")
                if self.host.fan.owns_hvac()
                else ComfortModeWrite(held_reason="fan_not_started")
            )

        if self.host.manual_change_protected():
            self.host.note_deferred_to_protected_change()
            _LOGGER.info(
                "_apply_nat_vent_hvac_state: thermostat left alone -- the occupant's manual change is protected "
                "override_active=%s confirm_pending=%s",
                self.host.manual_override_active,
                self.host.override_confirm_pending,
            )
            return ComfortModeWrite(held_reason="occupant_change")

        if not self.host.any_monitored_sensor_settled_open():
            # Issue #1225 (minor): nothing is open past its delay (every window shut, or one still inside its delay),
            # so there is no window to hold Off for -- leave the band to the normal path.
            _LOGGER.info(
                "_apply_nat_vent_hvac_state: no window open past its delay -- thermostat left to the normal path"
            )
            return ComfortModeWrite(held_reason="no_window_settled")

        state = self.host.hass.states.get(self.host.climate_entity)
        mode = state.state if state else None
        _hold = ComfortModeWrite(family="off")  # already Off: nothing to write
        if mode in (None, "off", "unavailable", "unknown"):
            _LOGGER.info(
                "_apply_nat_vent_hvac_state: thermostat already %s -- blower ventilation, no heat/cool armed", mode
            )
        else:
            _LOGGER.info(
                "_apply_nat_vent_hvac_state: blower ventilation with a window open -- thermostat %s -> off "
                "(no AC assist; the occupant is asked to close the windows if the house gets too warm)",
                mode,
            )
            with self.host.mode_change_context("nat_vent"):
                _off_result = await self.host.set_hvac_mode(
                    "off", reason=_R("reason_blower_window_open", mode=mode_w(str(mode)))
                )
            # Issue #1307 (mirror of #1302): a FAILED / UNCONFIRMED Off is re-sent while this blower session is still
            # ventilating with a window open and the thermostat still reads an active mode.
            self.host.arm_open_window_off_retry(
                _off_result, reason=_R("reason_blower_window_open", mode=mode_w(str(mode))), session="blower"
            )
            _hold = ComfortModeWrite(result=_off_result, family="off")
        await self.host.advise_close_windows_if_too_warm()
        return _hold
