"""Automation engine for Climate Advisor.

Manages the creation and dynamic adjustment of Home Assistant automations
based on the day classification and learning state.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import math
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, cast

from homeassistant.core import Context, HomeAssistant, callback
from homeassistant.util import dt as dt_util

from . import i18n
from .arrival_window import arrival_span
from .classifier import DayClassification
from .code_words import day_w, edge_w, family_w, mode_w, occupancy_w, trend_w
from .comfort_band import (
    BAND_CONTEXT_ARRIVAL,
    BAND_CONTEXT_AWAY,
    BAND_CONTEXT_SLEEP,
    ComfortBand,
    _band_num,
    awake_comfort_edges,
    clamp_band_to_safety,
    resolve_active_band,
    select_comfort_band,
    should_defer_to_occupancy_setback,
    tou_peak_off_hold,
)
from .comfort_periods import comfort_setting, saved_config
from .const import (
    CLIMATE_FEATURE_TARGET_TEMP_RANGE,
    COMFORT_MODE_CHANGE_LOG_CAP,
    COMFORT_MODE_SWITCH_MIN_INTERVAL_S,
    COMFORT_RECENT_COMMAND_WINDOW_S,
    CONF_AUTOMATION_GRACE_NOTIFY,
    CONF_AUTOMATION_GRACE_PERIOD,
    CONF_COMFORT_FAMILY_RECENCY_WINDOW_MIN,
    CONF_COMFORT_MODE_SWITCH_MIN_INTERVAL_S,
    CONF_COOL_LOCKOUT_OUTDOOR_TEMP,
    CONF_FAN_MODE,
    CONF_FIREPLACE_HEAT_HOLD,
    CONF_HEAT_LOCKOUT_OUTDOOR_TEMP,
    CONF_HEAT_SOURCE,
    CONF_HVAC_SEASON,
    CONF_MANUAL_GRACE_NOTIFY,
    CONF_MANUAL_GRACE_PERIOD,
    CONF_NAT_VENT_HYSTERESIS_F,
    CONF_NAT_VENT_REACTIVATION_LOCKOUT_S,
    CONF_NAT_VENT_SOFT_START_ENABLED,
    CONF_NATURAL_VENT_DELTA,
    CONF_OUTDOOR_AIR_BLOCK_ENTITY,
    CONF_OVERRIDE_CONFIRM_PERIOD,
    CONF_SECOND_CLIMATE_ENTITY,
    CONF_SENSOR_DEBOUNCE,
    CONF_SLEEP_COOL,
    CONF_SLEEP_HEAT,
    CONF_WELCOME_HOME_DEBOUNCE,
    DEFAULT_AUTOMATION_GRACE_SECONDS,
    DEFAULT_COMFORT_COOL,
    DEFAULT_COMFORT_FAMILY_RECENCY_WINDOW_MIN,
    DEFAULT_COMFORT_HEAT,
    DEFAULT_FIREPLACE_HEAT_HOLD,
    DEFAULT_HVAC_SEASON,
    DEFAULT_MANUAL_GRACE_SECONDS,
    DEFAULT_NAT_VENT_SOFT_START_ENABLED,
    DEFAULT_NATURAL_VENT_DELTA,
    DEFAULT_OVERRIDE_CONFIRM_SECONDS,
    DEFAULT_SENSOR_DEBOUNCE_SECONDS,
    DEFAULT_SETBACK_COOL,
    DEFAULT_SETBACK_HEAT,
    DEFAULT_SLEEP_COOL,
    DEFAULT_SLEEP_HEAT,
    DEFAULT_WELCOME_HOME_DEBOUNCE_SECONDS,
    FAN_MIN_TOGGLE_INTERVAL_S,
    FAN_MODE_BOTH,
    FAN_MODE_DISABLED,
    FAN_MODE_HVAC,
    FAN_MODE_WHOLE_HOUSE,
    GRACE_TRIGGERS_PROTECTING_OVERRIDE,
    HUMID_WINDOWS_NOTICE_MIN_INTERVAL_MINUTES,
    INDOOR_BLIND_EPISODE_GAP_S,
    INDOOR_BLIND_FAN_STOP_S,
    INDOOR_BLIND_PUSH_DEBOUNCE_S,
    MIN_VIABLE_NAT_VENT_HOURS,
    NAT_VENT_EXIT_SUSTAIN_S,
    NAT_VENT_HEAT_VETO_REPORT_INTERVAL_S,
    NAT_VENT_HYSTERESIS_F,
    NAT_VENT_REACTIVATION_LOCKOUT_S,
    NAT_VENT_RECENT_HEAT_WINDOW_H,
    NOTIFICATION_ALWAYS_ON,
    NOTIFICATION_PARENTS,
    OCCUPANCY_AWAY,
    OCCUPANCY_GUEST,
    OCCUPANCY_HOME,
    OCCUPANCY_VACATION,
    OVERRIDE_ADOPT_SETPOINT_TOLERANCE_F,
    OWN_WRITE_ECHO_WINDOW_S,
    PEAK_DECLINE_MARGIN_F,
    REVISIT_DELAY_SECONDS,
    SETPOINT_HOLD_TOLERANCE_F,
    SETPOINT_RETRY_DELAY_S,
    TIMER_BOUNDARY_SETTLE_SECONDS,
    WAKE_STEP_GRACE_S,
)
from .current_hold import _engine_safety_hold
from .desired_state import (
    MODE_SWITCH_DEDUPE_SECONDS,
    ScheduledBandGate,
    SetpointRetryAction,
    decide_explicit_mode_switch,
    decide_grace_start,
    decide_open_sensor_hold,
    decide_override_confirm,
    decide_revisit,
    decide_scheduled_band_gate,
    decide_scheduled_write_seq_current,
    decide_setpoint_retry_action,
)
from .hvac_command_result import ComfortModeWrite, HvacCommandResult, hvac_outcome_label, mode_write_fields
from .indoor_temp import indoor_resolver_kwargs
from .override_confirm_split import (
    OverrideConfirmPathOutcome,
    decide_override_confirm_path,
    is_always_confirm_origin,
)
from .override_match import decide_override_matches_decision
from .own_write_echo import (
    EchoVerdict,
    OwnModeWrite,
    OwnSetpointWrite,
    context_id_matches,
    decide_late_setpoint_echo,
    decide_mode_echo,
    decide_setpoint_echo,
    echo_window_wait_s,
    hold_tolerance,
    holds_own_setpoint,
    outstanding_own_mode_write,
    outstanding_own_write,
    prune_own_writes,
    resolve_step,
    unanswered_after_change,
)
from .pre_cool import compute_pre_cool_target, pre_cool_sleep_window_config, resolve_pre_cool_modifier
from .record_text import _R, _nest
from .schedule_times import _in_sleep_window
from .shutdown_guard import _call_later, _latched, _refuse_if_shut_down
from .status_text import CodedText
from .time_utils import _parse_iso_utc

if TYPE_CHECKING:
    from .classification_fsm import ClassificationDecision
    from .door_window_fsm import DoorWindowFsmEventKind, DoorWindowFsmInputs
    from .nat_vent_fsm import NatVentFsmInputs, NatVentTransition
    from .override_grace_fsm import OverrideGraceFsmEventKind, OverrideGraceFsmInputs
    from .whf_signal import WhfSignalFacts

from . import zone_capability as zc
from .bedtime_window_advice import VETO_BEDTIME_CLOSE_WINDOWS
from .classification_fsm import (
    ClassificationFsmEvent,
    ClassificationFsmEventKind,
    ClassificationFsmInputs,
)
from .classification_fsm import transition as _classification_fsm_transition
from .comfort_family_fsm import (
    ComfortFamilyEvent,
    ComfortFamilyEventKind,
)
from .comfort_family_fsm import transition as _comfort_family_fsm_transition
from .confirmed_transition import is_confirmed as _is_transition_confirmed
from .confirmed_transition import resolve_candidate_since as _resolve_candidate_since
from .door_window_lifecycle import (
    DoorWindowLifecycleInputs,
    DoorWindowLifecycleState,
    derive_door_window_lifecycle_state,
)
from .door_window_open_response import DoorOpenResponse, DoorOpenResponseInputs, decide_door_open_response
from .engine_inputs import (
    DURING_OFF,
    EMPTY_ENGINE_INPUTS,
    TOU_PEAK_NONE,
    EngineFacts,
    EngineInputs,
    StaticEngineInputs,
    TouAvWindow,
    TouPeak,
)
from .fan_mode_resolver import (
    resolve_fan_mode_command,
)
from .fan_owner import (
    FanCommandResult,
    FanOwner,
    _fan_archetype_requires_open_sensor,
    _fan_device_label,
    _override_event_source,
)
from .fan_thermostat_decision import (
    FanThermostatInputs,
    FanThermostatOutcome,
    _resolve_vent_floor,
    decide_fan_thermostat_check,
)
from .heat_or_cool import HeatOrCool
from .humidity_facts import (
    HUMID_AIR_REASON_CEILING,
    HumidAirVerdict,
    fmt_dp_log,
    humid_air_ceiling_from_config,
    humid_air_verdict_from_facts,
)
from .hvac_action import is_hvac_compressor_active
from .incident_payload import build_incident_payload, is_climate_validation_error
from .indoor_temp import (
    CompanionSensors,
    resolve_indoor_temp_f,
)
from .lifecycle_dispatcher import LifecycleDispatcher
from .lifecycle_events import LifecycleEvent, LifecycleEventType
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
    fan_available_for_nat_vent,
    resolve_vent_rate,
)
from .nat_vent_lifecycle import (
    NatVentLifecycleInputs,
    NatVentLifecycleState,
    derive_nat_vent_lifecycle_state,
)
from .nat_vent_plan import effective_window_close
from .nat_vent_reactivation_lockout import is_reactivation_locked_out
from .occupancy_fsm import (
    AwayVacationDecision,
    AwayVacationInputs,
    AwayVacationOutcome,
    HomeDecision,
    HomeInputs,
    HomeNotifyOutcome,
    decide_away_vacation_dispatch,
    decide_home_dispatch,
)
from .ode_ceiling_guard import OdeCeilingGuardOutcome
from .override_grace_lifecycle import (
    GraceState,
    OverrideConfirmState,
    OverrideGraceLifecycleState,
)
from .radiator_stop import RadiatorStop
from .record_text import MsgText, msg_of, msg_text
from .safety_hold import (
    FAMILY_MODES,
    HOLD_AWAY_OFF,
    HOLD_FULL_OFF,
    RESTART_HIGH,
    RESTART_LOW,
    RestartRun,
    RestartState,
    SafetyHold,
    away_off_hold,
    away_off_source_modes,
    away_off_sources,
    full_off_sources,
    merge_holds,
    next_restart,
    restart_off,
    restart_run,
    restart_sources,
)
from .safety_hold import full_off_families as families_lost_to_full_off
from .schedule_times import CONF_SLEEP_TIME, CONF_WAKE_TIME, next_schedule_event, schedule_time, sleep_plan
from .setpoint_combinations import clamp_to_safety, safety_limits
from .setpoint_steering import _STEER_LEAD_ONLY, SetpointSteering
from .setpoint_verify_decision import (
    ModeAlignmentOutcome,
    SetpointVerifyOutcome,
    aligned_via_setpoint,
    decide_mode_alignment,
    decide_setpoint_verify,
)
from .source_router import (
    FANNED_SERVICES,
    MODE_OFF,
    SourceHold,
    SourcePlan,
    SourceRouter,
    SourceView,
    normalize_heat_source,
    plan_for,
    second_source_of,
    views_of,
)
from .temperature import (
    first_thermostat_room_f,
    format_temp,
    format_temp_delta,
    from_fahrenheit,
    next_fallback_episode,
    read_state_temp_f,
    to_fahrenheit,
)
from .thermostat_profile import FanProfile, live_fan_profile
from .thermostat_recal import ThermostatRecal
from .time_utils import instant_after, seconds_since
from .whf_safety_decision import (
    WHF_ACTIVE_HVAC_MODES,
)
from .whf_safety_enforcer import WhfSafetyEnforcer
from .window_cooling import WindowCooling
from .zone_part import PartSlot

_LOGGER = logging.getLogger(__name__)


# Issue #1066: allowed reason codes / keys for commanded-mode ring-buffer entries.
_MODE_CHANGE_REASONS = frozenset(
    {"selector", "pause", "restore", "tou", "ode_guard", "nat_vent", "user", "startup", "pre_cool", "other"}
)
# Issue #1073 (M1): the activity-record ``reason`` for ``thermostat_mode_set`` is ALWAYS one of these fixed
# labels, keyed by the ring-buffer reason code -- never free text. Callers' reason strings can carry an entity
# id (door/window pause) or a TOU schedule id, and activity records end up in public GitHub issues.
_MODE_SET_REASON_LABELS: dict[str, str] = {
    "selector": "comfort range decision",
    "pause": "door or window opened",
    "restore": "restoring after a pause",
    "tou": "time-of-use schedule",
    "ode_guard": "predicted ceiling breach",
    "pre_cool": "overnight pre-cool",  # Issue #1371
    "nat_vent": "natural ventilation",
    "user": "you changed it at the thermostat",
    "startup": "startup",
    "other": "other",
}
_MODE_CHANGE_STR_KEYS = ("ts", "from_mode", "to_mode", "reason")
_MODE_CHANGE_NUM_KEYS = ("indoor_f", "floor_f", "ceiling_f", "margin_f")


def _sanitize_mode_change(item: Any) -> dict[str, Any] | None:
    """Return a type-validated copy of one persisted mode-change entry, or None if unusable."""
    if not isinstance(item, dict):
        return None
    ts = item.get("ts")
    to_mode = item.get("to_mode")
    if not isinstance(ts, str) or not isinstance(to_mode, str):
        return None
    try:
        datetime.fromisoformat(ts)
    except ValueError:
        return None
    from_mode = item.get("from_mode")
    if from_mode is not None and not isinstance(from_mode, str):
        return None
    reason = item.get("reason")
    clean: dict[str, Any] = {
        "ts": ts,
        "from_mode": from_mode,
        "to_mode": to_mode,
        "reason": reason if reason in _MODE_CHANGE_REASONS else "other",
    }
    for key in _MODE_CHANGE_NUM_KEYS:
        val = item.get(key)
        if isinstance(val, bool) or not isinstance(val, int | float):
            clean[key] = None
        else:
            clean[key] = float(val)
    return clean


# Issue #1132: the FanCommandResult values meaning "the fan-ON command did NOT take effect, so the
# pre-await nat-vent activation decision is stale". ONE definition shared by
# _apply_nat_vent_fsm_state_after_activation() (decides whether a session is recorded) and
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
    ``AutomationEngine._nat_vent_start_decision()`` only builds the FSM inputs from a profile and asks; a site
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


# Issue #1659: the outcomes the pre-cool status line names, each a word in every language
# (``status.pre_cool.outcome.*``).
_PRE_COOL_OUTCOME_WORDS = {
    "blocked": "status.pre_cool.outcome.blocked",
    "dry_run": "status.pre_cool.outcome.dry_run",
    "failed": "status.pre_cool.outcome.failed",
    "superseded": "status.pre_cool.outcome.superseded",
    "not_sent": "status.pre_cool.outcome.not_sent",
}


def nat_vent_start_fields(before: str, hold: ComfortModeWrite) -> dict[str, Any]:
    """The ``sensor_opened`` (natural_ventilation) fields of every nat-vent start row (Issues #1597 / #1606).

    ``before`` is the thermostat mode read just before the fan start; ``hold`` is ``_apply_nat_vent_hvac_state()``'s
    record of what the thermostat holds afterwards.
    """
    return {"hvac_mode_before": before, "hvac_mode_set": mode_write_fields(hold, nested=True)}


@dataclass(frozen=True)
class PendingRestore:
    """A restore that has not landed yet (Issue #1308, owner decision 2026-11-03 "retry, no grace").

    Written when the restore after the last window closed, or a whole-house fan release's restore, comes back
    ``FAILED`` or ``UNCONFIRMED`` with the thermostat not reading the restored mode. ``target`` is the mode the restore
    asked for (``_restore_landed()`` prefers the newest commanded mode); ``trigger`` is the automation grace to start
    once it lands (None: the site starts none); ``reason`` labels the logs and the Activity row. In memory only: a
    restart re-applies the plan, which is the same restore.
    """

    target: str | None
    trigger: str | None
    reason: str
    # Issue #1312: whose restore this is. "automation" (window close / fan release: automation grace on landing) or
    # "dashboard_resume" (the occupant's Resume: the MANUAL dashboard_resume grace on landing).
    kind: str = "automation"


@dataclass(frozen=True)
class HvacWriteRecord:
    """New facts about the last climate write that no other field carries (Issue #1049).

    The commanded mode itself is NOT duplicated here: read ``_last_commanded_hvac_mode``.
    ``episode_reason`` / ``mismatch_since`` are the ``next_fallback_episode`` state for the
    "thermostat did not take the requested mode" episode.
    """

    result: HvacCommandResult | None = None
    apply_skip_reason: str | None = None  # why the last read-back check did not evaluate
    mismatch_since: datetime | None = None  # first read-back miss of the open mismatch
    episode_reason: str | None = None  # announced requested mode (None = no open episode)


class ClimateCallOutcome(Enum):
    """Classification of one awaited ``climate.*`` service call (``_call_climate``)."""

    OK = "ok"
    TIMEOUT = "timeout"  # no answer in time — state unknown, NOT a failure
    REJECTED = "rejected"  # HA validation (out of range / mode not offered) — skip quietly
    FAILED = "failed"  # real failure (entity missing, integration error, ...)
    # Issue #1108: observe-only (automation switched off) -- nothing was sent. Distinct from
    # REJECTED on purpose: callers stop WITHOUT any failure/rejection note (no
    # ``hvac_mode_not_applied`` line for a command that never went out).
    DRY_RUN = "dry_run"


@dataclass(frozen=True)
class ClimateCallResult:
    """Result of ``AutomationEngine._call_climate``."""

    outcome: ClimateCallOutcome
    error: BaseException | None = None

    @property
    def ok(self) -> bool:
        return self.outcome is ClimateCallOutcome.OK


# Issue #1109: command kind -> the engine attribute holding that kind's recent CA command
# contexts (see ``AutomationEngine._record_command_context``).
_COMMAND_CONTEXT_SETS = {
    "fan": "_recent_fan_command_context_ids",
    "climate": "_recent_climate_command_context_ids",
}

# Seconds to wait for a blocking climate service call before treating the answer as unknown.
CLIMATE_CALL_TIMEOUT_S = 10

# Seconds after a write before the second read-back mode check (cloud echo lag is 30-120 s).
MODE_ALIGNMENT_RECHECK_S = 130

# Issue #1302: re-send schedule for an open-window Off (door/window pause, nat-vent exit hold) that came back FAILED
# or UNCONFIRMED. Each delay is counted from the previous attempt; the first keeps rule 3 within ~30 s (G1). After the
# last one the 30-minute cycle's DEFER_PAUSED force-off keeps trying (bounded, G2).
OPEN_WINDOW_OFF_RETRY_DELAYS_S: tuple[float, ...] = (15.0, 60.0, 300.0)
# Issues #1307/#1308: the same schedule re-sends a blower-ventilation Off and a restore that did not land.


# Issue #664: moved to const.py (GRACE_TRIGGERS_PROTECTING_OVERRIDE) as the single source of
# truth — override_grace_start.py's decide_grace_protects_override() previously hand-duplicated
# this same frozenset as its own default, with no import connecting the two.
_GRACE_TRIGGERS_PROTECTING_OVERRIDE = GRACE_TRIGGERS_PROTECTING_OVERRIDE


@dataclass(frozen=True)
class ThermostatCapabilities:
    """What modes and setpoint shapes a thermostat advertises (Issue #249).

    Derived from the climate entity's ``hvac_modes`` list and ``supported_features`` bitmask so the
    program-selection logic can choose how to arm the comfort band — single-mode (``cool``/``heat``)
    vs a ``heat_cool`` dual-setpoint band — based on what the hardware actually supports. An unknown
    or unavailable thermostat yields all-False capabilities and callers fall back to current behavior.
    """

    modes: tuple[str, ...]
    supports_heat: bool
    supports_cool: bool
    supports_heat_cool: bool  # a band mode (heat_cool or auto) is offered
    supports_dual_setpoint: bool  # band mode AND target_temp_low/high accepted
    raw_supported_features: int

    @property
    def heat_only_schedule_auto(self) -> bool:
        """Heat, no cool, ``auto`` offered, no dual setpoint: ``auto`` is the thermostat's schedule mode (Issue #1756).

        The heat-only ``auto`` shape ``ZoneCapability.mode_allowed`` keeps allowed on equipment alone.
        """
        return (
            self.supports_heat and not self.supports_cool and "auto" in self.modes and not self.supports_dual_setpoint
        )


def parse_thermostat_capabilities(hvac_modes: Any, supported_features: Any) -> ThermostatCapabilities:
    """Compute :class:`ThermostatCapabilities` from advertised modes + feature bitmask.

    Pure function (no HA state access) so it is trivially unit-testable. Defensive against
    missing/None/malformed inputs: a non-list ``hvac_modes`` or non-int ``supported_features``
    degrades to empty/zero, yielding all-False capabilities rather than raising.

    ``supports_dual_setpoint`` requires BOTH a band mode (``heat_cool``/``auto``) in ``hvac_modes``
    AND the ``TARGET_TEMPERATURE_RANGE`` feature bit, because Home Assistant only accepts
    ``target_temp_low``/``target_temp_high`` when that feature is present.
    """
    modes: tuple[str, ...] = tuple(str(m) for m in hvac_modes) if isinstance(hvac_modes, (list, tuple)) else ()

    try:
        features = int(supported_features)
    except TypeError, ValueError:
        features = 0

    supports_heat_cool = "heat_cool" in modes or "auto" in modes
    supports_dual_setpoint = supports_heat_cool and bool(features & CLIMATE_FEATURE_TARGET_TEMP_RANGE)

    return ThermostatCapabilities(
        modes=modes,
        supports_heat="heat" in modes,
        supports_cool="cool" in modes,
        supports_heat_cool=supports_heat_cool,
        supports_dual_setpoint=supports_dual_setpoint,
        raw_supported_features=features,
    )


# Issue #1409: the engine whose occupancy CHANGE is running in THIS task (a context variable, so a concurrent coroutine
# -- a cycle's away/vacation reapply, a timer -- that calls the same handler while this one awaits never sees it).
_OCCUPANCY_CHANGE: contextvars.ContextVar[Any] = contextvars.ContextVar("ca_occupancy_change", default=None)

# Issue #1443: the coordinator-owned facts PASSED IN for the decision call running in THIS task, as (engine, facts).
# Set only for the duration of ``AutomationEngine.decision_facts()`` (``engine_inputs.decide``); never stored on
# the engine. A context variable, so a concurrent coroutine never reads another call's snapshot.
_DECISION_FACTS: contextvars.ContextVar[tuple[Any, EngineFacts] | None] = contextvars.ContextVar(
    "ca_decision_facts", default=None
)

# Issue #1546: the setpoint write the single path is sending now as (engine, (service_temp, target_f, mode, skip)), so
# each Both copy gets its own adjustments. A context variable, so a concurrent coroutine writing while this one awaits
# never sees it. (Its twin ``_STEER_LEAD_ONLY`` is in ``setpoint_steering``.)
_STEER_WRITE: contextvars.ContextVar[tuple[Any, tuple[float, float, str, bool]] | None] = contextvars.ContextVar(
    "ca_steer_write", default=None
)


@dataclass(frozen=True)
class OccupancyBankWrite:
    """The time-of-use bank write an occupancy change made instead of its band (Issue #1409)."""

    target_f: float
    mode: str
    result: Any = None  # HvacCommandResult of the write


# Issue #1050 (#1048 #18): the arrival-home restore-hold reason codes the welcome-home notice names. The wording is the
# ``select`` in the ``notify.welcome_home_hold`` catalog message (Issue #1341); an unlisted code reads "the hold".
_RESTORE_DEFERRED_REASONS: frozenset[str] = frozenset(
    {"manual_override", "override_confirm_pending", "paused_by_door", "open_sensor"}
)


def close_windows_advice_deferred(occupancy_mode: str | None) -> bool:
    """Whether a "close the windows" push waits because nobody is home (Issue #1225 item 2, shared by #1692).

    While away / on vacation the setpoint is the setback and closing the windows only re-arms it, so "close the
    windows and it will cool the house" is neither useful nor true. One rule for the blower close-windows advice
    (``_advise_close_windows_if_too_warm``) and the humid-air close notice (``WindowAdviceLive._tick_humid_notice``),
    and it is the occupancy-setback rule itself (``should_defer_to_occupancy_setback``).
    """
    return should_defer_to_occupancy_setback(str(occupancy_mode or ""))


def close_windows_notice_refusal(engine: Any, kind: str, now: datetime) -> str | None:
    """The ONE dedup gate of every close-the-windows push (Issue #1876 review B-F4): humid air (``humid``, #1692),
    blower too warm (``blower``, #1142 D7) and bedtime (``bedtime``, #1876). Pure read of the engine's record; why this
    push must not go out now, or None. Each kind keeps its own episode / session / night rule on top.

    ``"session_advised"``: a humid or blower close-the-windows push already went out during this ventilation session
    (one per session, re-armed when a session starts). Not for the bedtime push (review C5): a session can run from
    the afternoon, and a humid or blower push hours earlier must not cost tonight's "close before bed" push; the
    bedtime push has its own once-per-night rule. ``"interval"``: a push of ANOTHER kind went out less than
    ``HUMID_WINDOWS_NOTICE_MIN_INTERVAL_MINUTES`` ago, so the occupant never gets two different "close the windows"
    pushes minutes apart (this applies to the bedtime push too). Module level (and ``getattr``) so the coordinator's
    senders and the engine share it.
    """
    if (
        kind != "bedtime"
        and getattr(engine, "_natural_vent_active", False)
        and getattr(engine, "_close_windows_advised", False)
    ):
        return "session_advised"
    last = getattr(engine, "_close_windows_notice_last", None)
    if (
        isinstance(last, tuple)
        and last[0] != kind
        and seconds_since(last[1], now=now) < HUMID_WINDOWS_NOTICE_MIN_INTERVAL_MINUTES * 60
    ):
        return "interval"
    return None


def claim_close_windows_notice(engine: Any, kind: str, now: datetime) -> None:
    """Record a close-the-windows push in the one gate (Issue #1876 B-F4): its kind and time, and, during a ventilation
    session, ``_close_windows_advised`` so the session's other close-the-windows advice does not push again."""
    engine._close_windows_notice_last = (kind, now)
    if getattr(engine, "_natural_vent_active", False):
        engine._close_windows_advised = True


def _fan_transition_text(config: dict, *, activating: bool) -> str:
    """Return the correct Activity Report transition text for this install's fan mode.

    Issue #957: a whole-house fan has no "auto" state -- it's a binary on/off relay.
    "auto" is only ever correct for FAN_MODE_HVAC (the thermostat's own blower mode).
    Every event payload that describes a fan transition must go through this single
    choke point instead of hand-writing its own arrow string, matching the existing
    `_fan_device_label()` precedent -- hand-written literals had drifted to hardcode
    "on->auto"/"auto->on" even in FAN_MODE_WHOLE_HOUSE-only code paths (nat-vent),
    producing HVAC-thermostat-fan phrasing for a device that doesn't have that state.
    """
    mode = config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
    # Issue #1341: the same message keys as ``ai_skills_context._fan_transition_msg`` (the mirror), so the
    # Activity record renders this text and its payload-less fallback identically.
    whf_clause = i18n.Msg("activity.fan_whf_on" if activating else "activity.fan_whf_off")
    hvac_fan_clause = i18n.Msg("activity.fan_hvac_on" if activating else "activity.fan_hvac_off")
    if mode == FAN_MODE_WHOLE_HOUSE:
        return MsgText(whf_clause)
    if mode == FAN_MODE_HVAC:
        return MsgText(hvac_fan_clause)
    if mode == FAN_MODE_BOTH:
        return MsgText(i18n.Msg("activity.join_comma_2", a=whf_clause, b=hvac_fan_clause))
    return ""


def _parse_forecast_dt(dt_str: str | None) -> datetime | None:
    """Parse an ISO 8601 forecast datetime string; return None on failure."""
    if not dt_str:
        return None
    try:
        return dt_util.parse_datetime(dt_str)
    except Exception:  # noqa: BLE001
        return None


# Issue #1073: thermostat states that are NOT a real HVAC mode (availability / empty placeholders).
_NON_MODE_STATES = frozenset({"", "unavailable", "unknown"})


def _real_hvac_mode(value: Any) -> str | None:
    """``value`` when it is a real thermostat HVAC mode string, else None (unavailable / unknown / empty / non-str).

    The ONE filter shared by the live-mode read (``_live_hvac_state``) and the user-change recorder, so a
    thermostat that is merely unreachable never produces a fake mode change."""
    return value if isinstance(value, str) and value not in _NON_MODE_STATES else None


@dataclass
class AutomationEngineCallbacks:
    """Bundle of the 10 callbacks the coordinator wires onto an AutomationEngine.

    Issue #604 (Block 5, subtask N2): named-bundle form of the callback wiring the
    coordinator has always done post-construction, so a future second ("shadow")
    engine instance can be given its own dedicated set of callables instead of
    reusing the production coordinator's real bound methods. Passing this bundle
    doesn't change behavior for the existing single (production) engine — it is
    the same 9 attributes, assigned in one step instead of nine.
    """

    revisit: Callable[[], Any] | None = None
    sensor_check: Callable[[], bool] | None = None
    # Issue #1181: True when any sensor reads open, or is dark with its last real reading open (the
    # pause-ENDING read). None falls back to ``sensor_check``.
    sensor_hold_check: Callable[[], bool] | None = None
    sensor_debounce_pending: Callable[[], bool] | None = None
    # Issue #1227: per-sensor "holds open and past its own delay". None falls back to the house-wide form.
    sensor_settled_open: Callable[[], bool] | None = None
    # Issue #1289: per-sensor "reads open (not dark) and past its own delay". None falls back to house-wide.
    sensor_open_settled: Callable[[], bool] | None = None
    emit_event: Callable[..., None] | None = None
    request_refresh: Callable[[], None] | None = None
    # Issue #1264: display-only push of the override/grace cards (no automation cycle).
    push_card_status: Callable[[], None] | None = None
    post_grace_fan_check: Callable[[], None] | None = None
    # Issue #1390: re-run the fan reconcile (fresh inputs) once a reconcile turn-off the 5-minute floor deferred
    # can land. None (shadow engine, bare tests) -> the deferral is only retried by a later reconcile, as before.
    deferred_reconcile: Callable[[], None] | None = None
    get_fan_physical_state: Callable[[], Any] | None = None
    is_recent_fan_command: Callable[[], bool] | None = None
    reclassify: Callable[..., None] | None = None
    # Issue #1144: ground-truth snapshot (fan state + age, door/window sensors with unknown
    # durations) for the WHF safety enforcer. None (shadow engine, bare tests) -> the enforcer
    # falls back to the sensor_check/get_fan_physical_state callbacks and applies no settle.
    get_whf_safety_snapshot: Callable[[], Any] | None = None
    # Issue #1144: starts a coroutine as a config-entry task (coordinator._spawn) so unload waits for a
    # safety stop in flight. None -> a plain hass task (shadow engine, bare tests).
    spawn: Callable[[Any], Any] | None = None


class AutomationEngine:
    """Manages HVAC automations based on daily classification."""

    # Its parts: each owns one subject, with its state and timers (engine_part.py, docs/zone-parts-spec.md).
    fan_owner = PartSlot(FanOwner)
    heat_or_cool = PartSlot(HeatOrCool)  # Issues #1066 / #1073: which side of the comfort range is guarded
    radiator = PartSlot(RadiatorStop)  # Issues #1775 / #1872 / #1956: stopping radiators / underfloor heating in time
    steering = PartSlot(SetpointSteering)  # Issues #1194 / #1353 / #1694: what is added to the comfort target
    whf_safety = PartSlot(WhfSafetyEnforcer)
    window_cooling = PartSlot(WindowCooling)

    # Issue #1756: class-level default so an engine built via object.__new__ (tests) still resolves
    _auto_holds_setpoint: bool = False
    # Issue #1230 R1b: class-level default so an engine built via object.__new__ (tests) still resolves; the
    # coordinator assigns its shared holder in __init__.
    indoor_companion: CompanionSensors | None = None
    # Issue #1676: the coordinator's thermostat-recalibration state (same sharing as ``indoor_companion``).
    indoor_recal: ThermostatRecal | None = None
    # Issue #1826: the toggle whose confirmed change is being applied (set by the coordinator around the occupancy
    # handler, for the "Notification sent" log line) and the zone's name for the welcome-home text (a provider that
    # returns None with fewer than two zones). Class-level defaults for engines built via object.__new__ and tools.
    occupancy_trigger_entity: str | None = None
    welcome_zone_name: Callable[[], str | None] | None = None

    # Issue #1474: today's DailyRecord. The coordinator owns it and replaces it (new day, restore, end of day), so the
    # engine reads it live through its inputs (Issue #1443: the coordinator never writes an engine private); a held
    # copy was never assigned in production, so every bedtime setback (applied or skipped) was written to nothing
    # since #151. A bare engine (tests, tools: inputs without ``today_record``) keeps its own.
    _today_record_own: Any | None = None

    @property
    def _today_record(self) -> Any | None:
        live = getattr(self.inputs, "today_record", None)
        return live() if callable(live) else self._today_record_own

    @_today_record.setter
    def _today_record(self, value: Any | None) -> None:
        self._today_record_own = value

    # Issue #729: class-level default so a test fixture that partially constructs an
    # engine via object.__new__(AutomationEngine) (skipping __init__ — an established
    # pattern across many existing tests, see CLAUDE.md) still has a value for the
    # role= tag now interpolated into the real-command log lines, instead of an
    # AttributeError. Normal construction always overwrites this with an instance
    # attribute in __init__ below.
    role: str = "production"

    _door_pause_hold: int = 0  # see _holding_door_pause()

    # Issue #1102: shut-down latch (see _refuse_if_shut_down). Class-level default for
    # engines built via object.__new__ in tests; __init__ sets the instance attribute.
    _shut_down: bool = False
    # Issue #1183: set (never cleared) by the coordinator's EVENT_HOMEASSISTANT_STOP listener.
    # Honoured by the same refusal check; separate from _shut_down so a later unload still saves.
    _ha_stopping: bool = False

    _spawn_callback: Any | None = None
    # When the occupant last turned HVAC on (heat/cool/heat_cool) at the thermostat; None = CA's own
    # commands never count (rule 2 compares OCCUPANT actions only).
    _occupant_hvac_on_at: datetime | None = None
    _pending_restore: PendingRestore | None = None  # Issue #1308 (set in __init__; default for bare test engines)
    _restore_resend_cancel: Any | None = None
    _narrow_sleep_vent_logged_on: str | None = None  # Issue #1514: the night the narrow-band note was logged

    # Issue #1049: class-level defaults for attributes first read by the climate-command
    # helpers below, so engines built via object.__new__ (skipping __init__) still work.
    _write_seq: int = 0
    _hvac_cmd_fail_announced: str | None = None
    _hvac_cmd_fail_since: datetime | None = None
    _hvac_cmd_fail_mode: str | None = None  # last attempted mode of the open failure episode
    _request_refresh_callback: Any | None = None
    _push_card_status_callback: Any | None = None  # Issue #1264
    # Issue #1181: class-level default for engines built via object.__new__ in tests.
    _sensor_hold_callback: Any | None = None
    # Issue #1120: the pre-cool band the thermostat is holding, and when it was armed (see
    # _pre_cool_band_in_force_now()). Class-level defaults for engines built via object.__new__ in tests.
    _pre_cool_band_in_force: ComfortBand | None = None
    _pre_cool_band_since: datetime | None = None
    # Issue #1049 change 1: (mode, when) of the last mode command that went out successfully;
    # dedupes the explicit set_hvac_mode that would otherwise follow in the same cycle.
    _mode_switch_marker: tuple[str, datetime] | None = None
    _manual_override_active: bool = False
    _override_confirm_pending: bool = False
    # Issue #1050 (#1048 #18): True between an `occupancy_restore_deferred` and the restore
    # actually resuming (see occupancy_restore_hold_reason()). Class-level default for engines
    # built via object.__new__ in tests.
    _occupancy_restore_deferred_pending: bool = False
    # Issue #1425: True once the thermostat was actually sent a band (or a time-of-use bank) while away/vacation, in
    # this away period. Reset when the house goes away; a deferred arrival restore is a "still on the setback" hold
    # only when it is True (a setback a door/window pause skipped never reached the thermostat).
    _away_setback_sent: bool = False
    # Issues #1267 / #1596: what the last _apply_comfort_band() wrote (class-level default for engines built via
    # object.__new__ in tests; __init__ sets the instance value).
    _last_band_write: ComfortModeWrite = ComfortModeWrite()
    # Issue #1433: True while the coordinator's 15-minute away timer runs (set when the timer starts, cleared when it
    # expires or is cancelled). The engine already knows the house is away (Issue #85), but the setback waits for the
    # timer: until then no other path (the 30-minute cycle, bedtime, pre-cool, a time-of-use start) sends it.
    _away_setback_pending: bool = False
    _hvac_write_record: HvacWriteRecord = HvacWriteRecord()
    _mode_align_recheck_cancel: Any | None = None
    _last_mode_switch_result: HvacCommandResult | None = None

    @property
    def _temp_unit(self) -> str:
        """The user's display unit ("fahrenheit"/"celsius") — Issue #1048.

        Internal temperatures stay °F; this is only used to render user-visible reason
        strings (``_last_action_reason``, event ``reason`` payloads). Safe on engines built
        via ``object.__new__`` (no ``config``) — falls back to Fahrenheit.
        """
        cfg = getattr(self, "config", None) or {}
        _unit: str = cfg.get("temp_unit", "fahrenheit")
        return _unit

    def _t(self, value_f: float, decimals: int = 1) -> str:
        """Format an internal-°F absolute temperature in the user's unit (Issue #1048)."""
        return format_temp(value_f, self._temp_unit, decimals)

    def _band_num(self, value_f: float) -> str:
        """Whole-number band edge in the user's unit, no symbol (the ``[floor/ceiling]`` text)."""
        return _band_num(value_f, self._temp_unit)

    def _td(self, delta_f: float, decimals: int = 1) -> str:
        """Format an internal-°F delta in the user's unit (scale only, Issue #1048)."""
        return format_temp_delta(delta_f, self._temp_unit, decimals)

    def _tp(self, value_f: float | None, decimals: int = 1) -> i18n.Temp:
        """The message parameter for an internal-°F absolute temperature (Issue #1341; ``_t``'s typed twin).

        ``value_f`` is typed Optional because the callers hold sensor readings (``outdoor``, ``indoor``,
        ``vent_floor``) that are ``float | None`` in the type system. Every caller sits behind a decision that
        requires both readings, so None is not expected here. If one did arrive it would be passed through
        unchanged (as before typing): the parameter renders as BAD_PARAM text in production and raises
        ``I18nError`` in strict/test mode.
        """
        return i18n.Temp(cast(float, value_f), self._temp_unit, decimals)

    def _tdp(self, delta_f: float, decimals: int = 1) -> i18n.TempDelta:
        """The message parameter for an internal-°F delta (Issue #1341; ``_td``'s typed twin)."""
        return i18n.TempDelta(delta_f, self._temp_unit, decimals)

    # ---- Issue #1546: the source router (a zone's second thermostat) ----------------------------------------------

    @property
    def climate_entity(self) -> str:
        """The thermostat the engine drives: the main one, or with a second source the LEAD source of the current job.

        Every engine read ("what mode / setpoint / fan does the thermostat show") and write goes to this entity; the
        climate sender (``_call_service_with_context``) fans each write out to the other sources in use and turns the
        sources not in use off once (``source_router``). A one-thermostat zone always answers the main thermostat.
        """
        router = self.__dict__.get("_source_router")
        if router is None:
            return self.main_climate_entity
        return self._router_lead(router)

    @climate_entity.setter
    def climate_entity(self, value: str) -> None:
        self.__dict__["_main_climate_entity"] = value

    @property
    def main_climate_entity(self) -> str:
        """The zone's main thermostat (the configured ``climate_entity``), whichever source is in use."""
        d = self.__dict__
        if "_main_climate_entity" in d:
            return cast(str, d["_main_climate_entity"])
        if "climate_entity" in d:  # a partially built engine (tests) that filled its __dict__ directly
            return cast(str, d["climate_entity"])
        raise AttributeError("climate_entity")

    @property
    def source_router(self) -> SourceRouter | None:
        """The zone's source router; None for a one-thermostat zone."""
        return self.__dict__.get("_source_router")

    def heat_source_selection(self) -> str:
        """The heat source selector (Main / Second / Both) from the live config (Issue #1546)."""
        config = getattr(self, "config", None)
        return normalize_heat_source(config.get(CONF_HEAT_SOURCE) if isinstance(config, dict) else None)

    def _source_views(self, router: SourceRouter) -> dict[str, SourceView]:
        """Snapshot of both thermostats for the router."""
        return views_of(router.sources, self.hass.states.get)

    def _router_lead(self, router: SourceRouter, *, force: bool = False) -> str:
        """The router's lead, initialized from the live thermostats on first use (start, restart, reload).

        A plain read waits until both thermostats have reported a state (at startup one integration can load later
        than the other; deciding the job from one of them would misread it); a command (``force``) decides at once.
        """
        if router.lead is None:
            hass = getattr(self, "hass", None)
            if hass is None:
                return router.main
            if not force and any(hass.states.get(e) is None for e in router.sources):
                return router.main
            views = self._source_views(router)
            plan = router.initialize(self.heat_source_selection(), views)
            _LOGGER.info(
                "Heat sources: %s leads (job %s, selection %s, in use %s) zone=%s",
                plan.lead,
                plan.mode,
                self.heat_source_selection(),
                list(plan.active),
                router.main,
            )
        return cast(str, router.lead)

    def _route_job(self, mode: str) -> None:
        """A mode is about to be commanded: make it the router's job so the lead follows it (no-op: one thermostat)."""
        router = self.source_router
        if router is None:
            return
        self.sync_away_off_holds()  # Issue #1985: plan with the "When away" holds in force now
        self._router_lead(router, force=True)  # initialize first, so the job change starts a fresh epoch
        before = router.lead
        plan = router.note_job(self.heat_source_selection(), self._source_views(router), mode)
        if plan.lead != before:
            _LOGGER.info(
                "Heat sources: %s now carries %s (was %s, selection %s, in use %s)",
                plan.lead,
                mode,
                before,
                self.heat_source_selection(),
                list(plan.active),
            )

    def _source_capabilities(self) -> ThermostatCapabilities:
        """The zone's equipment for the capability resolver (Issue #1546): the lead's modes plus heat / cool from the
        other source, so a zone can heat (cool) when either source can. Band modes and features stay the lead's."""
        caps = self._get_thermostat_capabilities()
        router = self.source_router
        if router is None:
            return caps
        extra: set[str] = set()
        for entity in router.sources:
            if entity == self.climate_entity:
                continue
            state = self.hass.states.get(entity)
            modes = (getattr(state, "attributes", None) or {}).get("hvac_modes") if state is not None else None
            if isinstance(modes, (list, tuple)):
                extra.update(m for m in ("heat", "cool") if m in modes)
        if not extra - set(caps.modes):
            return caps
        if not (caps.supports_heat or caps.supports_cool) and not caps.modes:
            return caps  # the lead reports nothing (unknown): unknown already counts as able to do both
        modes = (*caps.modes, *sorted(extra - set(caps.modes)))
        return parse_thermostat_capabilities(list(modes), caps.raw_supported_features)

    def _source_command_plan(
        self, service: str, data: dict[str, Any]
    ) -> tuple[list[dict[str, Any]], list[tuple[str, dict[str, Any]]]]:
        """Route one climate command (Issue #1546): ``(offs, fanout)``.

        ``offs`` are the Off writes for sources not in use (sent before the command, once per job); ``fanout`` the same
        command for the other sources in use (Both), sent after it. ``data["entity_id"]`` is moved to the lead when it
        names a source that is not in use for this job. Nothing for a one-thermostat zone or another entity.
        """
        router = self.source_router
        if router is None or service not in FANNED_SERVICES:
            return [], []
        target = data.get("entity_id")
        if target not in router.sources:
            return [], []
        selection = self.heat_source_selection()
        self.sync_away_off_holds()  # Issue #1985
        self._router_lead(router, force=True)
        views = self._source_views(router)
        mode = data.get("hvac_mode")
        plan: SourcePlan = router.plan(selection, views, str(mode) if isinstance(mode, str) else None)
        now = dt_util.now()
        if plan.active and target not in plan.active and plan.mode != MODE_OFF:
            _LOGGER.debug("Heat sources: %s.%s moved from %s to the lead %s", "climate", service, target, plan.lead)
            data["entity_id"] = target = plan.lead
        offs: list[dict[str, Any]] = []
        if service != "set_fan_mode":
            offs = [{"entity_id": e, "hvac_mode": MODE_OFF} for e in router.off_targets(plan, views, now)]
        fanout: list[tuple[str, dict[str, Any]]] = []
        for entity in plan.active:
            if entity == target:
                continue
            if router.in_grace(entity, now):
                continue  # the user changed this source by hand: left alone until its grace ends (then revisited)
            if (
                service == "set_temperature"
                and _STEER_LEAD_ONLY.get() is self.steering
                and views[entity].mode == plan.mode
            ):
                continue  # a steering step for the lead: each other source is steered on its own offset
            if service == "set_fan_mode":
                state = self.hass.states.get(entity)
                fan_modes = (getattr(state, "attributes", None) or {}).get("fan_modes") if state is not None else None
                if isinstance(fan_modes, (list, tuple)) and data.get("fan_mode") in fan_modes:
                    fanout.append((service, {**data, "entity_id": entity}))
                continue
            if service == "set_temperature" and plan.mode != MODE_OFF and views[entity].mode != plan.mode:
                fanout.append(("set_hvac_mode", {"entity_id": entity, "hvac_mode": plan.mode}))
            fanout.append((service, self._fanout_setpoint(entity, {**data, "entity_id": entity}, service)))
        return offs, fanout

    def _fanout_setpoint(self, entity: str, data: dict[str, Any], service: str) -> dict[str, Any]:
        """The copy of the lead's setpoint write for another source in use (Both), with that source's own command
        adjustments: its remote-sensor offset (its own step state) instead of the lead's (Issue #1546 with #1838).
        Only for the write the single setpoint path is sending now (``_STEER_WRITE``); anything else is copied."""
        current = _STEER_WRITE.get()
        steer = current[1] if current is not None and current[0] is self else None
        if service != "set_temperature" or steer is None or data.get("temperature") != steer[0]:
            return data
        _sent, target_f, mode, skip = steer
        with self.steering.steering_slot(entity):
            data["temperature"] = self.steering.steer_source_value(entity, target_f, mode, skip)
        return data

    async def _send_source_extra(self, service: str, data: dict[str, Any], *, blocking: bool) -> bool:
        """One routed write to a source other than the lead, through the choke point; never raises. True if sent."""
        try:
            await self._call_service_with_context(
                "climate", service, data, kind="climate", blocking=blocking, routed=True
            )
            _LOGGER.info("Heat sources: climate.%s %s role=%s", service, data, self.role)
            return True
        except Exception as err:  # noqa: BLE001 - a second source must never fail the lead's command
            _LOGGER.warning("Heat sources: climate.%s to %s failed: %s", service, data.get("entity_id"), err)
            return False

    def zone_hvac_action(self) -> str | None:
        """What the zone's equipment is doing (Issue #1546): with two thermostats, cooling if any source in a
        heating/cooling mode cools, else heating if one heats, else the lead's own report. A source that is off never
        counts as running, whatever it reports (pump overrun): the ``zone_guard_state`` rule, so an off lead's lagging
        "heating" reads as "off". The guards that protect the house (the AC / whole-house-fan mutex, the fan restrict,
        the stall check) read this, so a source that is not the lead is never invisible.
        One thermostat: its own ``hvac_action`` (lower case), None when unreadable."""
        router = self.source_router
        entities = (self.climate_entity,) if router is None else (self.climate_entity, *router.sources)
        actions: list[str | None] = []
        modes: list[Any] = []
        for entity in entities:
            state = self.hass.states.get(entity)
            attrs = getattr(state, "attributes", None) if state is not None else None
            raw = attrs.get("hvac_action") if isinstance(attrs, Mapping) else None
            actions.append(raw.lower() if isinstance(raw, str) else None)
            modes.append(getattr(state, "state", None))
        if router is None:
            return actions[0]
        for wanted in ("cooling", "heating"):
            if any(a == wanted and m in WHF_ACTIVE_HVAC_MODES for a, m in zip(actions, modes, strict=True)):
                return wanted
        if modes[0] not in WHF_ACTIVE_HVAC_MODES and is_hvac_compressor_active(actions[0]):
            return "off"  # the lead is off: a lagging run report is its overrun, not a run
        return actions[0]

    def zone_guard_state(self) -> Any:
        """The thermostat state the house-protecting guards read (Issue #1546): with two thermostats the most active
        source (one in a heating/cooling mode running its compressor, else one in a heating/cooling mode, else the
        lead), so a source changed by hand while it is not in use still trips the whole-house fan / AC lock-out, the
        rule-2 backstop and the fan restriction, exactly as the zone's one thermostat does. A source that is off never
        outranks one that is on, whatever it reports. One thermostat: its own state."""
        lead = self.hass.states.get(self.climate_entity)
        router = self.source_router
        if router is None:
            return lead

        def rank(state: Any) -> int:
            if state is None:
                return 0
            if getattr(state, "state", None) not in WHF_ACTIVE_HVAC_MODES:
                return 1  # a source that is off counts last, even with a lagging "heating" report (pump overrun)
            attrs = getattr(state, "attributes", None)
            action = attrs.get("hvac_action") if isinstance(attrs, Mapping) else None
            return 3 if is_hvac_compressor_active(str(action).lower() if isinstance(action, str) else None) else 2

        states = [lead, *(self.hass.states.get(e) for e in router.sources if e != self.climate_entity)]
        return max(states, key=rank)  # a tie keeps the lead (first)

    def note_source_hand_mode(self, mode: str) -> None:
        """The occupant switched a thermostat that is not in use to ``mode`` by hand (Issue #1546): a heating/cooling
        mode is their newer action for the whole-house fan rule 2, as on the zone's thermostat."""
        if mode in WHF_ACTIVE_HVAC_MODES:
            self._occupant_hvac_on_at = dt_util.now()

    def _planned_sources(self, mode: str) -> tuple[str, ...]:
        """The thermostats a write of ``mode`` lands on: the planned sources in use (one thermostat: itself)."""
        router = self.source_router
        if router is None:
            return (self.climate_entity,)
        self.sync_away_off_holds()  # Issue #1985
        self._router_lead(router, force=True)
        plan = router.plan(self.heat_source_selection(), self._source_views(router), mode)
        return plan.active or (plan.lead,)

    def _carry_target_f(self, mode: str, state: Any) -> float | None:
        """The comfort target to carry to a source taking over ``mode`` (internal F): the last target Climate Advisor
        wrote for that mode (without any command adjustment), else, after a restart, the comfort band edge in force
        for that mode (the old source's displayed setpoint may hold its own offset, which would then count twice)."""
        if self._pending_setpoint_mode == mode and isinstance(self._pending_setpoint_target, (int, float)):
            return float(self._pending_setpoint_target)
        last = getattr(self, "_remote_target_f", None)
        if getattr(self, "_remote_target_mode", None) == mode and isinstance(last, (int, float)):
            return float(last)
        if mode not in ("heat", "cool") or getattr(state, "state", None) != mode:
            return None
        floor, ceiling = self._remote_band_edges()
        return float(floor if mode == "heat" else ceiling)

    def _takeover_target_f(self, mode: str, state: Any) -> float | None:
        """The comfort target a source taking over or rejoining ``mode`` is sent (internal F, before its own
        adjustments): the carried target (``_carry_target_f``), else during the fire hold the hold's heating target
        (never the source's own, higher setpoint), else None (nothing known: the mode alone)."""
        target_f = self._carry_target_f(mode, state) if mode in ("heat", "cool") else None
        if target_f is None and mode == "heat":
            target_f = self._fireplace_hold_target_f()
        return target_f

    async def reroute_heat_sources(self, *, why: str) -> bool:
        """Apply the selection to the current job (Issue #1546): a selector change, a source going unavailable or
        coming back, and the start of the zone (a restart or reload, also in the middle of a switch).

        Each source in use that does not show the job's mode takes it over (the mode, and the comfort target through
        the normal setpoint path: thermostat limits, verify, the remote-sensor offset applied once). Each source not
        in use that is still running is turned off once, unless the user changed it by hand and its grace is running.
        Returns True when the sources in use changed or one took the job over. Observe-only and a shut-down engine
        send nothing.
        """
        router = self.source_router
        if router is None:
            return False
        selection = self.heat_source_selection()
        self.sync_away_off_holds()  # Issue #1985: an occupancy or "When away" change re-plans here
        if router.lead is None:
            self._router_lead(router)
            if router.lead is None:
                return False  # a thermostat has not reported yet: the first read or command decides
        views = self._source_views(router)
        old_active = router.active
        # the source that was running the job: the one whose setpoint is carried over when no target is remembered
        donors = [e for e in (router.lead, *router.sources) if views[e].mode == router.job]
        donor_state = self.hass.states.get(donors[0]) if donors else None
        plan = router.refresh(selection, views)
        now = dt_util.now()
        takeover = plan.mode != MODE_OFF and any(
            views[e].available and views[e].mode != plan.mode and not router.in_grace(e, now) for e in plan.active
        )
        changed = plan.active != old_active or takeover
        if changed:
            _LOGGER.info(
                "Heat sources: re-routed (%s) — job %s now on %s (was %s), selection %s",
                why,
                plan.mode,
                list(plan.active),
                list(old_active),
                selection,
            )
        if _refuse_if_shut_down(self, "re-route heat sources") or self.dry_run:
            return changed
        if not takeover:
            for off in router.off_targets(plan, views, now):
                await self._send_source_extra("set_hvac_mode", {"entity_id": off, "hvac_mode": MODE_OFF}, blocking=True)
            return changed
        # The source(s) in use take the job over; the write turns the sources left off once and fans out (Both).
        reason = _R("reason_heat_source_route", source=self._source_name(plan.lead))
        target_f = self._takeover_target_f(plan.mode, donor_state)
        if target_f is not None:
            # a TOU bank's target, like the bank's own writes: no sanity check and no humid overcool (Issue #786)
            await self._set_temperature(
                target_f, reason=reason, mode=plan.mode, skip_setpoint_sanity_check=self._tou_precondition_active(now)
            )
        else:
            await self._set_hvac_mode(plan.mode, reason=reason)
        return True

    async def revisit_heat_sources(self, *, why: str) -> None:
        """A manual-change grace on a source ended (Issue #1546): Climate Advisor takes the source back, as it does
        with a one-thermostat zone. A source not in use that is on is turned off (this also covers a door/window
        pause, the whole-house fan owning the house and an Off day, whose job is Off); a source in use (Both) that
        does not show the job's mode gets the job's mode and the comfort target with its own adjustments again (the
        lead's setpoint when no target is known)."""
        router = self.source_router
        if router is None or router.lead is None:
            return
        self.sync_away_off_holds()  # Issue #1985
        plan = router.refresh(self.heat_source_selection(), self._source_views(router))
        offs, rejoin = router.revisit_targets(plan, self._source_views(router), dt_util.now())
        if not (offs or rejoin):
            return
        _LOGGER.info("Heat sources: grace over (%s) — off %s, back on the job %s", why, offs, rejoin)
        if _refuse_if_shut_down(self, "revisit heat sources") or self.dry_run:
            return
        for off in offs:
            await self._send_source_extra("set_hvac_mode", {"entity_id": off, "hvac_mode": MODE_OFF}, blocking=True)
        if not rejoin:
            return
        # Back on the job through the normal setpoint path: the comfort target (the remembered one, else the band edge
        # in force, else the fire hold's), fitted to each source's limits, each source with its own adjustments
        # (never the lead's offset or displayed setpoint); the copy sets the mode first.
        target = self._takeover_target_f(plan.mode, self.hass.states.get(plan.lead))
        if target is not None:
            reason = _R("reason_heat_source_route", source=self._source_name(plan.lead))
            await self._set_temperature(
                float(target),
                reason=reason,
                mode=plan.mode,
                skip_setpoint_sanity_check=self._tou_precondition_active(dt_util.now()),
            )
            return
        if plan.mode != MODE_OFF and self._refuse_capability_blocked(plan.mode, "heat source rejoin"):
            return  # a mode the zone may not use now (a lock-out, cooling while a fireplace burns), as on the lead
        for entity in rejoin:  # no comfort target known: the mode alone
            await self._send_source_extra("set_hvac_mode", {"entity_id": entity, "hvac_mode": plan.mode}, blocking=True)

    # ---- Issue #1985: a thermostat set to Off while nobody is home ("When away"), held at the safety limits -------

    def _away_off_in_force(self, occupancy_mode: str, *, planned: bool = False, at: datetime | None = None) -> bool:
        """Whether the "When away" choices apply for ``occupancy_mode``: Away once the away timer has expired, Vacation
        at once (``planned``: a future instant, the timer is not waited for); never at home or with guests, nor while
        the house gets ready for an arrival window (Issue #1981; ``at``: the instant asked about, default now)."""
        if arrival_span(getattr(self, "config", None) or {}, at) is not None:
            return False
        if occupancy_mode == OCCUPANCY_VACATION:
            return True
        if occupancy_mode != OCCUPANCY_AWAY:
            return False
        return planned or not getattr(self, "_away_setback_pending", False)

    def _away_off_set(self, occupancy_mode: str) -> frozenset[str]:
        """The thermostats set to Off for ``occupancy_mode`` (entity ids)."""
        config = getattr(self, "config", None)
        if not isinstance(config, dict):
            return frozenset()
        router = self.source_router
        try:
            main = self.main_climate_entity
        except AttributeError:
            return frozenset()
        return away_off_sources(config, occupancy_mode, main=main, second=router.second if router is not None else None)

    def _full_off_set(self, occupancy_mode: str) -> frozenset[str]:
        """The thermostats really off for ``occupancy_mode`` (entity ids; Issue #1985): set to completely off, or to
        restart past a safe temperature while the room is inside them (``_restart_state``)."""
        full, restart = self._choice_sets(occupancy_mode)
        return full if not restart or self._restart_state(occupancy_mode).families else full | restart

    def _choice_sets(self, occupancy_mode: str) -> tuple[frozenset[str], frozenset[str]]:
        """``(completely off, off with a restart)`` for ``occupancy_mode``, by the choices alone (entity ids)."""
        config = getattr(self, "config", None)
        if not isinstance(config, dict):
            return frozenset(), frozenset()
        router = self.source_router
        try:
            main = self.main_climate_entity
        except AttributeError:
            return frozenset(), frozenset()
        second = router.second if router is not None else None
        return (
            full_off_sources(config, occupancy_mode, main=main, second=second),
            restart_sources(config, occupancy_mode, main=main, second=second),
        )

    #: Issue #1985: what the choice "Off, restarts past a safe temperature" does now (``safety_hold.next_restart``).
    #: None: not decided yet, the live room temperature decides (just left, or a restart of Home Assistant: in memory
    #: only on purpose). Stepped by ``step_away_restart``.
    _away_restart: RestartState | None = None

    def _restart_state(self, occupancy_mode: str) -> RestartState:
        """The restart choice's state for ``occupancy_mode``; really off when that is not in force now (a plan)."""
        occ = getattr(self, "_occupancy_mode", OCCUPANCY_HOME)
        if occupancy_mode != occ or not self._away_off_in_force(occ):
            return RestartState()
        return self._away_restart if self._away_restart is not None else self._decide_restart(None)

    def _decide_restart(self, prev: RestartState | None) -> RestartState:
        """``next_restart`` with the zone's inputs now (read-only). Off sources that another thermostat of the zone can
        stand in for are not started: the other one heats (cools), as with Off."""
        occ = getattr(self, "_occupancy_mode", OCCUPANCY_HOME)
        full, restart = self._choice_sets(occ)
        router = self.source_router
        if router is not None:
            views, caps = self._source_views(router), self._capability_views(router)
        else:
            main = self.main_climate_entity
            views = caps = {main: SourceView.from_state(main, self.hass.states.get(main))}
        guards = [v for e, v in views.items() if e not in full | restart and v.available]
        guarded = frozenset(f for f in FAMILY_MODES if any(v.can_do(f) for v in guards))
        able = frozenset(
            f for f in FAMILY_MODES if any(caps[e].can_do(f) for e in restart if e in views and views[e].available)
        )
        limits = safety_limits(self.config)
        return next_restart(
            prev,
            room_f=self._restart_room_f(router, views),
            limits_f=(limits.low_f, limits.high_f),
            can_start=frozenset() if self._paused_by_door else able - guarded,
            guarded=guarded,
            stops_f=(self._restart_run("heat").stop_f, self._restart_run("cool").stop_f),
            action=self.zone_hvac_action(),
            now=dt_util.now(),
            min_on_s=float(
                self.config.get(CONF_COMFORT_MODE_SWITCH_MIN_INTERVAL_S, COMFORT_MODE_SWITCH_MIN_INTERVAL_S)
            ),
        )

    def _restart_run(self, side: str) -> RestartRun:
        """The run of the restart choice on ``side`` (``safety_hold.restart_run``), capped at the Away (Vacation)
        temperature in force: the band without any hold or high-cost widening."""
        limits = safety_limits(self.config)
        limit = limits.low_f if side == "heat" else limits.high_f
        c = getattr(self, "_current_classification", None)
        if c is None:
            return restart_run(side, limit, limit)
        occ = str(getattr(self, "_occupancy_mode", OCCUPANCY_HOME))
        band = resolve_active_band(c, self.config, occupancy_mode=occ, now=dt_util.now(), safety_hold=None)
        return restart_run(side, limit, band.floor if side == "heat" else band.ceiling)

    def restart_run_now(self) -> RestartRun | None:
        """The run in force of a thermostat that is off while nobody is home and restarted past a safe temperature;
        None while it is off, and while the room cannot be read (it then holds the safe temperatures)."""
        occ = getattr(self, "_occupancy_mode", OCCUPANCY_HOME)
        if not self._choice_sets(occ)[1]:
            return None
        side = {RESTART_LOW: "heat", RESTART_HIGH: "cool"}.get(str(self._restart_state(occ).why))
        return self._restart_run(side) if side is not None else None

    def _restart_room_f(self, router: SourceRouter | None, views: Mapping[str, SourceView]) -> float | None:
        """The room temperature the restart choice reads: the zone's, else what an answering thermostat reports."""
        room = self._get_indoor_temp_f()
        if room is not None or router is None:
            return room
        answering = [e for e in router.sources if views[e].available]
        return first_thermostat_room_f(self.hass, answering, self._temp_unit)

    def _restart_payload(self, occupancy_mode: str, roles: list[str]) -> dict[str, Any] | None:
        """The ``restart`` part of the ``occupancy_setback`` row (None without that choice): which thermostats have it
        (roles), why they run now (``why``: None while off), the reading that started them, the limits and, for a run,
        what the thermostat is set to and the room temperature that ends it, °F."""
        entities = self._choice_sets(occupancy_mode)[1]
        router = self.source_router
        second = router.second if router is not None else None
        mine = [r for r in roles if (self.main_climate_entity if r == "main" else second) in entities]
        if not mine:
            return None
        state = self._restart_state(occupancy_mode)
        run = self.restart_run_now()
        limits = safety_limits(self.config)
        return {
            "sources": mine,
            "why": state.why,
            "room_f": state.room_f,
            "low_f": limits.low_f,
            "high_f": limits.high_f,
            **({"target_f": run.target_f, "stop_f": run.stop_f} if run is not None else {}),
        }

    def step_away_restart(self) -> tuple[RestartState | None, bool]:
        """One step of the restart choice (each indoor reading and each update): ``(state, whether the thermostats must
        be planned again)``. State None: the choice is not in force. Nothing changes in observe-only, nor while a change
        made by hand is respected (its end is followed by a step)."""
        occ = getattr(self, "_occupancy_mode", OCCUPANCY_HOME)
        if not self._choice_sets(occ)[1] or not self._away_off_in_force(occ):
            self._away_restart = None
            return None, False
        prev = self._away_restart
        if self.dry_run or self._manual_override_active or self._override_confirm_pending:
            return prev, False
        state = self._away_restart = self._decide_restart(prev)
        changed = (state.families, state.why) != (
            (prev.families, prev.why) if prev is not None else (frozenset(), None)
        )
        if changed:
            _LOGGER.info(
                "Off with a restart: %s (why=%s, room=%s, zone=%s)",
                f"started for {sorted(state.families)}" if state.families else "really off again",
                state.why,
                state.room_f,
                self.climate_entity,
            )
        return state, changed

    def full_off_now(self) -> frozenset[str]:
        """The thermostats really off right now (entity ids), so Climate Advisor starts none of them: completely off, or
        off with a restart while the room is inside the safe temperatures. Empty at home, with guests, before the away
        timer ends and while the house gets ready for an arrival. Never raises."""
        try:
            occ = getattr(self, "_occupancy_mode", OCCUPANCY_HOME)
            full = self._full_off_set(occ)
            return full if full and self._away_off_in_force(occ) else frozenset()
        except Exception:  # noqa: BLE001 - a policy read must never break a command
            _LOGGER.warning("Completely off: read failed", exc_info=True)
            return frozenset()

    def nothing_runs_away(self, occupancy_mode: str, at: datetime | None = None) -> bool:
        """Whether every thermostat of the zone is completely off (Issue #1985), so no band is kept: now, or with ``at``
        at that future instant if nobody comes home before. Never raises."""
        try:
            router = self.source_router
            sources = set(router.sources) if router is not None else {self.main_climate_entity}
            return sources <= self._full_off_set(occupancy_mode) and self._away_off_in_force(
                occupancy_mode, planned=at is not None, at=at
            )
        except Exception:  # noqa: BLE001 - a display read must never break a surface
            _LOGGER.debug("Completely off: zone read failed", exc_info=True)
            return False

    def full_off_families(self) -> frozenset[str]:
        """The families (heat / cool) the zone loses while its completely-off thermostats are off (Issue #1985), and
        the side a restart choice does not run: past the lowest safe temperature it heats, it never cools."""
        try:
            occ = getattr(self, "_occupancy_mode", OCCUPANCY_HOME)
            full, restart = self._choice_sets(occ)
            if not full | restart or not self._away_off_in_force(occ):
                return frozenset()
            off = restart_off(full, restart, self._restart_state(occ) if restart else RestartState())
        except Exception:  # noqa: BLE001 - a policy read must never break a command
            _LOGGER.warning("Completely off: read failed", exc_info=True)
            return frozenset()
        router = self.source_router
        views = self._capability_views(router) if router is not None else {}
        return frozenset(f for f, entities in off.items() if f in families_lost_to_full_off(entities, views))

    def _capability_views(self, router: SourceRouter) -> dict[str, SourceView]:
        """Both thermostats with the modes they can do: an unavailable one keeps the modes it reported last."""
        views = self._source_views(router)
        known = router.known_modes()
        return {
            e: v if v.available or not known.get(e) else SourceView(e, False, None, known[e]) for e, v in views.items()
        }

    def _away_off_source_modes(self, occupancy_mode: str, *, planned: bool = False) -> dict[str, frozenset[str] | None]:
        """Each Off thermostat held out of a family -> the job modes it is held out of (None: every job); empty when
        nothing is held out (one thermostat, the choices not in force)."""
        router = self.source_router
        if router is None or getattr(self, "hass", None) is None:
            return {}
        if not self._away_off_in_force(occupancy_mode, planned=planned):
            return {}
        off = self._away_off_set(occupancy_mode)
        if not off:
            return {}
        return away_off_source_modes(off, self._capability_views(router), self._full_off_set(occupancy_mode))

    def sync_away_off_holds(self) -> bool:
        """Set or clear the router's ``HOLD_AWAY_OFF`` (Off) and ``HOLD_FULL_OFF`` (completely off) holds from the
        occupancy and the "When away" choices now
        (Issue #1985). True when a hold changed (the next plan turns the held source off once, ``off_targets``)."""
        router = self.source_router
        if router is None:
            return False
        try:
            want = self._away_off_source_modes(getattr(self, "_occupancy_mode", OCCUPANCY_HOME))
        except Exception:  # noqa: BLE001 - a hold read must never break a command
            _LOGGER.debug("Away off: hold sync failed", exc_info=True)
            return False
        changed = False
        now = dt_util.now()
        full = self.full_off_now()
        for entity in router.sources:
            for reason in (HOLD_AWAY_OFF, HOLD_FULL_OFF):
                if entity in want and (entity in full) is (reason == HOLD_FULL_OFF):
                    changed |= router.set_hold(SourceHold(entity, reason, since=now, modes=want[entity]))
                else:
                    changed |= router.clear_hold(entity, reason)
        if changed:
            _LOGGER.info(
                "Away off: thermostats held off while nobody is home %s (occupancy=%s, zone=%s)",
                {e: sorted(m) if m is not None else "all" for e, m in want.items()},
                getattr(self, "_occupancy_mode", None),
                router.main,
            )
        return changed

    def _away_off_hold_for(
        self, occupancy_mode: str, *, planned: bool, at: datetime | None = None
    ) -> SafetyHold | None:
        """The edges held at the safety limits for ``occupancy_mode`` (``safety_hold.away_off_hold``): a family whose
        every carrier is set to Off. One thermostat set to Off: both edges. None when nothing is held."""
        if not self._away_off_in_force(occupancy_mode, planned=planned, at=at):
            return None
        off = self._away_off_set(occupancy_mode)
        if not off:
            return None
        router = self.source_router
        full = self._full_off_set(occupancy_mode)
        if off <= full:
            return None  # completely off: nothing is held at a safe temperature
        if router is None:
            return SafetyHold(heat=True, cool=True, reasons=(HOLD_AWAY_OFF,))
        if getattr(self, "hass", None) is None:
            return None
        views = self._source_views(router)
        caps = self._capability_views(router)
        holds = [
            SourceHold(e, HOLD_FULL_OFF if e in full else HOLD_AWAY_OFF, modes=m)
            for e, m in away_off_source_modes(off, caps, full).items()
        ]
        if not planned:
            holds += [h for h in router.holds() if h.reason not in (HOLD_AWAY_OFF, HOLD_FULL_OFF)]
        lifted = router.lifted() if not planned else frozenset()
        selection = self.heat_source_selection()
        carriers = {
            family: plan_for(
                selection, views, router.main, router.second, family, holds, router.known_modes(), lifted
            ).active
            for family in FAMILY_MODES
        }
        return away_off_hold(off, carriers, full)

    def safety_hold_now(self, now: datetime | None = None, *, include_linked: bool = True) -> SafetyHold | None:
        """The edges held at the zone's safety limits right now (Issue #1985; section S of the #1985 plan): the
        "When away" hold merged with #1984's high-cost period set to Off (``_peak_off_hold``). None: no hold (every
        band byte-identical). Read-only; never raises.

        Issue #1986: and with what the zone does for the zones it is linked with (``set_linked_hold``);
        ``include_linked=False`` is the zone's own answer, which the linked zones' decision is made from."""
        occ = getattr(self, "_occupancy_mode", OCCUPANCY_HOME)
        try:
            away = self._away_off_hold_for(occ, planned=False)  # the away hold follows the live occupancy
            run = self.restart_run_now() if away is not None else None
            if away is not None and run is not None and (away.heat if run.side == "heat" else away.cool):
                away = replace(away, run=run)
        except Exception:  # noqa: BLE001 - a display / band read must never break
            _LOGGER.debug("Away off: hold read failed", exc_info=True)
            away = None
        linked = self._linked_hold if include_linked else None
        return merge_holds((away, self._peak_off_hold(now, occ), linked))

    #: Issue #1986: what this zone does for the zones it is linked with now, and for the hours ahead (only the
    #: house-wide heating choice lasts). Set by ``set_linked_hold``; None for an unlinked zone, always.
    _linked_hold: SafetyHold | None = None
    _linked_hold_ahead: SafetyHold | None = None

    def set_linked_hold(self, hold: SafetyHold | None, ahead: SafetyHold | None = None) -> bool:
        """Take over the linked zones' decision for this zone (``linked_group_live``); True when it changed."""
        if (hold, ahead) == (self._linked_hold, self._linked_hold_ahead):
            return False
        self._linked_hold, self._linked_hold_ahead = hold, ahead
        return True

    def _linked_hold_at(self, at: datetime | None) -> SafetyHold | None:
        """The linked zones' hold for the instant ``at``: the live one up to half an hour from now."""
        if self._linked_hold is self._linked_hold_ahead or at is None:
            return self._linked_hold
        return self._linked_hold if seconds_since(at, now=dt_util.now()) >= -1800 else self._linked_hold_ahead

    def planned_safety_hold(self, occupancy_mode: str, at: datetime | None = None) -> SafetyHold | None:
        """The same answer for a future instant ``at`` in ``occupancy_mode`` (the plan, the chart, the band after a
        time-of-use bank), from the settings and today's thermostats (the away timer is not waited for). Read-only;
        never raises."""
        try:
            away = self._away_off_hold_for(occupancy_mode, planned=True, at=at)
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Away off: planned hold read failed", exc_info=True)
            away = None
        return merge_holds((away, self._peak_off_hold(at, occupancy_mode), self._linked_hold_at(at)))

    def _peak_off_hold(self, at: datetime | None = None, occupancy_mode: str | None = None) -> SafetyHold | None:
        """The hold of a high-cost period set to Off in force at ``at`` (default now; Issue #1984, part C;
        ``safety_hold.HOLD_PEAK_OFF``): the day's edge at the safe temperature, when it moves the band that would be
        in force without it (``tou_peak_off_hold``; the band from ``resolve_active_band`` with no hold and no period).
        The period is the one passed in for this decision (``_active_tou_peak``), so a later period is read by the
        band resolvers from their own ``tou_peak``. None outside an Off period. Read-only; never raises."""
        try:
            peak = self._active_tou_peak(at)
            c = getattr(self, "_current_classification", None)
            if peak.during != DURING_OFF or c is None:
                return None
            when = at or dt_util.now()
            occ = str(occupancy_mode or getattr(self, "_occupancy_mode", OCCUPANCY_HOME))
            away = occ in (OCCUPANCY_AWAY, OCCUPANCY_VACATION)
            base = resolve_active_band(
                c,
                self.config,
                occupancy_mode=occ,
                now=when,
                tou_expansion_f=self._active_tou_av_window().expansion_f if away else 0.0,
                stopped_early=self.radiator.stop_early_active(when) is True,
                safety_hold=None,  # the band this hold is measured against: no hold of its own
            )
            return tou_peak_off_hold(base.floor, base.ceiling, peak, day_mode=c.hvac_mode, config=self.config)
        except Exception:  # noqa: BLE001 - a band read must never break
            _LOGGER.debug("TOU period Off: hold read failed", exc_info=True)
            return None

    def away_off_roles(self, occupancy_mode: str | None = None) -> list[str]:
        """The thermostats set to Off now, as roles (``main`` / ``second``, never entity ids), while in force."""
        occ = str(occupancy_mode or getattr(self, "_occupancy_mode", None) or OCCUPANCY_HOME)
        if not self._away_off_in_force(occ):
            return []
        off = self._away_off_set(occ)
        router = self.source_router
        roles = []
        try:
            if self.main_climate_entity in off:
                roles.append("main")
        except AttributeError:
            return []
        if router is not None and router.second in off:
            roles.append("second")
        return roles

    def away_off_view(self) -> dict[str, Any] | None:
        """The "When away" state for Status, describe_zone and diagnostics (None when nothing is Off now):
        ``sources_off`` (entity ids), ``roles``, ``held`` (``heat`` / ``cool`` / ``both`` / None), and, only while a
        thermostat is really off, ``full_off`` (entity ids) and ``unprotected`` (the families nothing can do), and, only
        with a thermostat that restarts past a safe temperature, ``restart`` (``sources``, ``why`` it runs now: ``low``
        / ``high`` / ``unread``, None while off, ``room_f``, the reading that started it, and for a
        run ``target_f``, what it is set to, and
        ``stop_f``, the room temperature that ends it)."""
        roles = self.away_off_roles()
        if not roles:
            return None
        router = self.source_router
        ents = [
            self.main_climate_entity if r == "main" else (router.second if router is not None else None) for r in roles
        ]
        hold = self.safety_hold_now()
        view: dict[str, Any] = {
            "sources_off": [e for e in ents if e],
            "roles": roles,
            "held": hold.edges if hold else None,
        }
        full = self.full_off_now()
        if full:
            zone = self._zone_capability()
            view["full_off"] = [e for e in view["sources_off"] if e in full]
            view["unprotected"] = [f for f in zc.FAMILIES if zone.family(f).reason == zc.REASON_AWAY_OFF]
        occ = getattr(self, "_occupancy_mode", OCCUPANCY_HOME)
        restart = self._choice_sets(occ)[1]
        if restart:
            state = self._restart_state(occ)
            run = self.restart_run_now()
            view["restart"] = {
                "sources": [e for e in view["sources_off"] if e in restart],
                "why": state.why,  # None while off
                "room_f": state.room_f,
                **({"target_f": run.target_f, "stop_f": run.stop_f} if run is not None else {}),
            }
        return view

    def _source_name(self, entity_id: str) -> str:
        """The thermostat's friendly name for a message (its entity id when it has none)."""
        state = self.hass.states.get(entity_id)
        name = (getattr(state, "attributes", None) or {}).get("friendly_name") if state is not None else None
        return str(name) if name else entity_id

    def __init__(
        self,
        hass: HomeAssistant,
        climate_entity: str,
        weather_entity: str,
        door_window_sensors: list[str],
        notify_service: str,
        config: dict[str, Any],
        sensor_polarity_inverted: bool = False,
        *,
        callbacks: AutomationEngineCallbacks | None = None,
        role: str = "production",
        inputs: EngineInputs | None = None,
    ) -> None:
        """Initialize the automation engine."""
        self.hass = hass
        self.climate_entity = climate_entity  # the MAIN thermostat; reads follow the lead source (Issue #1546)
        # Issue #1546: a zone with a second thermostat routes every climate command through this router; None (one
        # thermostat, the default) keeps every read and write on the main thermostat exactly as before.
        _second = (
            second_source_of(config, climate_entity, CONF_SECOND_CLIMATE_ENTITY) if isinstance(config, dict) else None
        )
        self._source_router: SourceRouter | None = SourceRouter(climate_entity, _second) if _second else None
        self.weather_entity = weather_entity
        self.door_window_sensors = door_window_sensors
        self.notify_service = notify_service
        self.config = config
        self.sensor_polarity_inverted = sensor_polarity_inverted
        # Issue #1230 R1b: the coordinator's thermostat-companion candidates + 'finer' latch, set by the coordinator
        # after construction. None (headless harness, no registry) = the resolver behaves exactly as before.
        self.indoor_companion: CompanionSensors | None = None
        # Issue #1676: the coordinator's thermostat-recalibration state, shared like ``indoor_companion``; None = never.
        self.indoor_recal: ThermostatRecal | None = None
        # Issue #604: label only, for logging/future observability — never branched on
        # inside this class or the 9 coordinator callback methods. Isolation between a
        # production and a future shadow engine is structural (which callables get wired
        # in, via AutomationEngineCallbacks), not a runtime role check.
        self.role = role
        self._active_listeners: list[Any] = []
        self._current_classification: DayClassification | None = None
        # Issue #817: ODE-adjusted nat-vent cutoff mirrored from the coordinator's
        # window_advice.plan by apply_classification() — see
        # _is_within_planned_window_period()'s docstring.
        self._nat_vent_cutoff: datetime | None = None
        # Issue #1231 (absorbs #1218): the plan's "crossing already behind us" flag, mirrored with the cutoff.
        # When True the cutoff is only the next grid point after "now", not a real close -- the period is over.
        self._nat_vent_cutoff_already_reached: bool = False
        self._paused_by_door = False
        # Issue #1211 (O4): was the planned window period active at the last exit check? See
        # ``consume_planned_window_exit_edge()``.
        self._planned_window_was_active = False
        self._pre_pause_mode: str | None = None
        # Issue #523: distinguishes "_paused_by_door=True with HVAC already off" (nothing
        # was interrupted, no grace/resume timer exists) from a genuine mode-change pause —
        # check_natural_vent_conditions()'s idle-open re-evaluation loop (Issue #244/#402/
        # #504) must keep running every cycle in the former case, since nothing else will
        # ever re-trigger it otherwise. Only _pause_for_door_window() sets this True.
        self._paused_with_hvac_already_off = False
        # Issue #1095: last (outcome, reasons) _log_nat_vent_eval() emitted — INFO only when it
        # changes so a steady "skipped" state logs once per change, not every 30-min cycle.
        self._last_nat_vent_eval_key: tuple[str, str] | None = None
        # Issue #592: which entity triggered the current door/window pause, and when it
        # started — threaded into classification_suppressed_paused so the Activity Record
        # can say *which* sensor and *how long*, not just that a pause is in effect.
        self._paused_entity: str | None = None
        self._paused_since: datetime | None = None

        # Issue #392 Fix 3: serialize the six automation decision-pass entry points
        # (apply_classification, handle_door_window_open, handle_all_doors_windows_closed,
        # check_natural_vent_conditions, _re_pause_for_open_sensor, nat_vent_temperature_check)
        # against each other. asyncio is single-threaded but not atomic across awaits — without
        # this lock, two triggers firing close together (e.g. a sensor-open debounce callback and
        # a thermostat temperature-tick callback) can interleave and race on shared engine state
        # (_natural_vent_active, fan_owner.active, fan_owner.pre_fan_hvac_mode, _paused_by_door). See
        # docs/08-COMPUTATION-REFERENCE.md §9g for the deadlock-avoidance analysis (none of the
        # six methods calls another of the six directly in the same stack, so a plain
        # `async with self._decision_lock:` wrap is safe — no `_impl` extraction needed).
        self._decision_lock = asyncio.Lock()
        # Issue #396: holder tracking so a stuck/slow lock is diagnosable from logs alone —
        # the #392 lock shipped with WARNING-level logging for the contended-and-blocked case
        # (hvac_write_blocked_whf_active) but nothing for "a method is waiting on this lock and
        # it isn't coming back," which is the failure mode that actually occurred. Set
        # immediately after acquiring, cleared in a finally immediately before release.
        self._decision_lock_holder: str | None = None
        self._decision_lock_held_since: datetime | None = None

        # Dry-run mode: when True, all service calls are logged but skipped
        self.dry_run: bool = False
        # Issue #1102: set by the coordinator first thing in async_shutdown() and by
        # cleanup(); once set, this engine refuses every command, notification and arm.
        self._shut_down: bool = False

        # Grace period state
        self._manual_grace_cancel: Any | None = None
        self._automation_grace_cancel: Any | None = None
        self._grace_active = False
        self._last_resume_source: str | None = None
        # Issue #625: the `trigger` string _start_grace_period() already computes was
        # previously used only for logging/event-payload correlation and thrown away
        # otherwise. Retaining it lets the Status card show a short cause label (e.g.
        # "WHF override", "thermostat override") without re-narrating a full sentence.
        self._last_grace_trigger: str | None = None
        self._grace_end_time: str | None = None
        self._grace_duration_seconds: int | None = 0  # None after a restart's clean slate (restore_state)
        # Issue #530: whether the CURRENTLY active grace exists to protect a real override
        # (see _GRACE_TRIGGERS_PROTECTING_OVERRIDE) — set fresh by _start_grace_period() on
        # every start, read by manual_changes.check_orphaned_grace().
        self._grace_protects_override: bool = False

        # Comfort-band event dedup (Issue #444): tracks the last-announced band so
        # overlapping triggers (startup coalesce + its own refresh, grace-expiry
        # re-application) don't each re-announce an identical band as a fresh event.
        self._last_comfort_band_signature: tuple[str, str, float] | None = None
        self._last_comfort_band_event_at: datetime | None = None
        # Issue #858: the most recently applied band's floor/ceiling, cached so
        # heat_or_cool.comfort_family_temperature_check() can cheaply tell whether a live
        # temperature tick is a plausible breach worth re-evaluating, without
        # re-deriving the band itself (which stays this call's job, via a full
        # apply_classification() re-entry — see that method's own docstring).
        self._last_comfort_band: ComfortBand | None = None
        # Issue #1120: the pre-cool band the thermostat is holding (None = none), and when it was armed.
        # In memory only on purpose: a restart forgets it, and rows then quote the clock-resolved band.
        self._pre_cool_band_in_force: ComfortBand | None = None
        self._pre_cool_band_since: datetime | None = None

        # Action tracking (Issue #37)
        self._last_action_time: str | None = None
        self._last_action_reason: str | None = None
        self._last_action_reason_msg: i18n.Msg | None = None  # Issue #1341: the Msg behind _last_action_reason

        # Revisit scheduling — 5-min follow-up after any HVAC action
        self._revisit_cancel: Any | None = None
        self._revisit_callback: Any | None = None  # Set by coordinator

        # Manual override protection — prevents classification from
        # overriding user's manual thermostat changes
        self._manual_override_active: bool = False
        self._manual_override_mode: str | None = None
        self._manual_override_time: str | None = None
        # Issue #483: carries the confirming _override_confirm_source ("normal"/"pause"/
        # "setpoint") forward onto the *active* override so the adopt-on-match check can
        # exclude setpoint-only overrides (mode matching classification is not sufficient
        # evidence of convergence when the user's real intent was a setpoint change).
        self._manual_override_source: str | None = None

        self._floor_skip_logged_for: str | None = None
        self._grace_churn_starts: dict[str, list[datetime]] = {}
        self._grace_churn_last_emit: dict[str, datetime] = {}
        # Issue #1872: the last heat-side start refusal reported (reason, when), so one reason is one Activity row.
        self._heat_veto_reported: tuple[str, datetime] | None = None
        # Issue #1872: an occupant's confirmed heat/cool change persisted across a restart, re-armed at startup
        # coalescing when a window is open (mode, source, override time ISO, grace end ISO).
        self._pending_manual_override_rearm: tuple[str, str | None, str | None, str] | None = None
        # Issue #1128 (Step 3): household-promise command journal hook. Set by the coordinator to a
        # sync callable(domain, service, data, kind); called ONLY for commands that really go out
        # (below the shut-down latch and the observe-only gate). Never allowed to affect a command.
        self._command_observer: Callable[[str, str, dict[str, Any], str], None] | None = None
        # Issue #1133 F-E: something (a scheduled routine, a window pause) waited on a PENDING change; when it
        # self-resolves the band is re-armed right away instead of at the next 30-minute cycle.
        self._deferred_while_pending: bool = False
        self._hvac_command_pending: bool = False  # transient: distinguishes integration vs manual HVAC changes
        self._temp_command_pending: bool = False  # transient: distinguishes integration vs manual temp changes
        self._temp_command_time: datetime | None = None  # last system-initiated temp setpoint command timestamp
        # single setpoint validation: commanded temp (internal Fahrenheit)
        self._pending_setpoint_single: float | None = None
        # Issue #1756: a read-back saw the thermostat hold the commanded heat setpoint while reporting "auto".
        # In memory only (one boost after a restart is fine); cleared by a later read in auto that does not hold.
        self._auto_holds_setpoint: bool = False
        self._pending_setpoint_mode: str | None = None  # single setpoint validation: commanded mode ("cool"|"heat")
        # Issue #1194 (a): the COMFORT target behind ``_pending_setpoint_single`` (which is the COMMANDED value,
        # i.e. target + remote-sensor offset). Re-asserting writers pass this back through the single setpoint
        # path so the offset is never applied twice.
        self._pending_setpoint_target: float | None = None
        # Issue #1272: the value SENT (thermostat unit) and what the thermostat reported BEFORE that write (internal F):
        # every read-back verify of the last write (10 s, post-fan) asks ``_setpoint_echo_wait_s`` whether it is still
        # unanswered from these two.
        self._pending_setpoint_sent: float | None = None
        self._pending_setpoint_before_f: float | None = None
        # Issue #1194 (a): what the remote-sensor loop (``setpoint_steering``) steers toward. In-memory only.
        self._remote_target_f: float | None = None  # comfort target of the last setpoint write (internal F)
        self._remote_target_mode: str | None = None  # "heat" | "cool" of that write
        self._comfort_target_in_flight_f: float | None = None  # target of an adjusted write being sent (Issue #2000)
        # Issue #411: consecutive setpoint_rejected count for the current commanded value.
        # Reset to 0 whenever a setpoint is confirmed/accepted; incremented on each rejection.
        # On the 2nd+ consecutive rejection, the retry nudges the setpoint by ±1°F first to
        # force the device to recognize a real change before sending the actual target.
        self._setpoint_reject_streak: int = 0
        # Issue #1862: the ``_write_seq`` of the write whose read-back logged ``setpoint_rejected`` (None: no rejection
        # open). The thermostat later showing that write (a late echo) ends the episode: no retry over it.
        self._setpoint_rejected_seq: int | None = None
        self._write_seq: int = 0  # monotonic counter: validation callbacks skip if a newer write has superseded them
        self._hvac_command_time: datetime | None = None  # last system-initiated HVAC command timestamp
        # Issue #482: id of the HA Context CA attached to its most recent outgoing WHF
        # fan-entity service call (see fan_owner._command_whf_control_entity). When the resulting
        # state-changed Event's own event.context.id (or parent_id) matches this value,
        # that is an authoritative "this transition was CA-issued" signal — used by
        # coordinator.fan.async_entity_changed() as an additional provenance check
        # alongside the existing fan_owner.command_pending/timing-heuristic guards. Real HA
        # context propagation through third-party fan/switch integrations (especially
        # one-way RF transmitter entities) is not guaranteed reliable, so this is treated
        # as a corroborating signal, not a replacement for the existing checks.
        # Issue #561: bounded recency list, not a single last-write-wins id — see
        # fan_owner._record_fan_command_context()'s docstring for why a scalar isn't safe.
        self._recent_fan_command_context_ids: list[tuple[str, datetime]] = []
        # Issue #1109: the same recency set for CA's thermostat (climate.*) commands. Kept apart
        # from the fan set on purpose: the fan set GATES a decision (fan override suppression in
        # coordinator.fan.async_entity_changed); the climate set is diagnostic only (D6).
        self._recent_climate_command_context_ids: list[tuple[str, datetime]] = []
        # Issue #1232: bounded memory of CA's own setpoint writes (entity, attribute, value, time, Context id), so a
        # cloud thermostat echoing a write 30-120 s late is recognised by value/Context and not read as the occupant.
        # Transient (a 180 s memory is meaningless across a restart); see own_write_echo.py.
        self._own_setpoint_writes: list[OwnSetpointWrite] = []
        # Issue #1397: per thermostat, the setpoint CA wrote once the thermostat has shown it (its echo recognised, or
        # the read-back confirmed it), thermostat unit. A thermostat then reporting 17.9 C for a written 18.0 C is
        # holding CA's setpoint, not the occupant. No window; dropped on CA's next write and when a setpoint change is
        # counted as the occupant's. Transient (CA rewrites after a restart).
        self._held_own_setpoints: dict[str, dict[str, float]] = {}
        # Issue #1862: per thermostat, the writes of CA's LATEST setpoint call whose echo has not arrived and that the
        # thermostat has not contradicted (no window). A throttled cloud thermostat (ecobee: one read per 180 s) first
        # shows a write ~4 min later, after the 180 s window above; that first change landing on this value is CA's own
        # late echo. Replaced on every send, ended by any other reported value. Transient: after a restart the
        # start-up window ignores thermostat changes and CA writes the plan again.
        self._unanswered_own_setpoints: dict[str, tuple[OwnSetpointWrite, ...]] = {}
        # Issue #1246: the same memory for CA's own HVAC MODE writes (a door-close restore then a family flip is two
        # writes inside the echo window; ``_last_commanded_hvac_mode`` keeps only the last). Transient too.
        self._own_mode_writes: list[OwnModeWrite] = []
        self._last_commanded_hvac_mode: str | None = None  # expected-state tracking: last mode automation commanded
        self._last_commanded_hvac_time: datetime | None = None  # expected-state tracking: when it was commanded

        # Natural ventilation mode (Issue #73)
        self._natural_vent_active: bool = False
        self._last_outdoor_temp: float | None = None
        # Issue #1541: when the last real outdoor reading arrived (the cached value is never cleared); None = unknown.
        self._last_outdoor_temp_at: datetime | None = None
        # Timestamp of last outdoor-warm exit (outdoor ≥ indoor → pause).
        # Used for hysteresis lockout. Not serialized — resets on HA restart (acceptable for 5-min window).
        self._nat_vent_outdoor_exit_time: datetime | None = None

        # Issue #821: sustain-confirmation state for decide_nat_vent_exit()'s 5
        # non-manual-override exit reasons — shared between both call sites
        # (check_natural_vent_conditions()'s slow loop and nat_vent_temperature_check()'s
        # fast loop), since both are deciding the same underlying "should this session
        # exit" question, just at different cadences. See confirmed_transition.py and
        # _confirm_nat_vent_exit() below. Not persisted across restarts (matches
        # _nat_vent_outdoor_exit_time's precedent) — reset whenever a fresh nat-vent
        # session activates (see the two _natural_vent_active = True sites) so stale
        # state from a prior session can never be mistaken for sustained confirmation
        # in a new one.
        self._nat_vent_exit_candidate_reason: NatVentExitReason | None = None
        self._nat_vent_exit_candidate_since: datetime | None = None

        # Issue #1037: blind-fan episode (indoor temperature unreadable while a CA-owned
        # fan session runs). Keyed on the OUTAGE, not the session: cleared only when indoor
        # reads again (note_indoor_available) or when the episode goes stale
        # (INDOOR_BLIND_EPISODE_GAP_S without an evaluation), so a second session inside one
        # outage neither re-alerts nor restarts the 30-minute clock. Not persisted across
        # restarts (matches _nat_vent_exit_candidate_since / _nat_vent_outdoor_exit_time):
        # fan_owner.reconcile already ends a blind WHF session within ~5 minutes of a
        # restart because the nat-vent gate fails closed on indoor None.
        self._indoor_blind_since: datetime | None = None
        self._indoor_blind_last_seen: datetime | None = None
        self._indoor_blind_session: str | None = None
        self._indoor_blind_alerted: bool = False
        self._indoor_blind_alert_pushed: bool = False  # the episode's alert push actually went out (not debounced)
        self._indoor_blind_last_alert_push: datetime | None = None  # push debounce clock; survives episodes
        self._indoor_blind_stopped: bool = False
        self._indoor_blind_stop_deferred_logged: bool = False

        self._last_mode_write = ComfortModeWrite()  # Issue #1245: outcome of the last _set_temperature_for_mode()
        # Issues #1267 / #1596: outcome of the last _apply_comfort_band() (a sibling record: _last_mode_write is
        # overwritten as "occupancy_redirect" when a comfort restore redirects into the away band).
        self._last_band_write = ComfortModeWrite()
        # Issue #1066: the mode-change ring buffer (capped, persisted; read by the control-quality report).
        self._comfort_mode_changes: deque[dict[str, Any]] = deque(maxlen=COMFORT_MODE_CHANGE_LOG_CAP)
        self._mode_change_reason: str = "other"
        self._mode_change_band: ComfortBand | None = None  # Issue #1120: band armed for the write in flight
        # Issue #1066 (F1): TOU banking window. Set by the coordinator each cycle
        # (set_tou_precondition_window) from the resolved scheduler phase: while now < until the
        # TOU precondition owns the thermostat and the comfort-edge selector defers. ``mode`` is
        # the direction being banked ("heat"/"cool"), so the plain band write never fights it.
        self._tou_precondition_until: datetime | None = None
        self._tou_precondition_mode: str | None = None
        # Issue #1699: zone capability policy state, in memory only (no stored-schema change). A restart starts
        # with no lockout until the first outdoor reading; the season comes from the options. ``_zone_policy_since``
        # is when each family's policy lock last engaged or released; ``_zone_policy_reported`` is the last policy
        # reason announced per family (engage/release rows fire on a change of it); ``_zone_safety_released`` the
        # last safety-release state announced per family.
        self._cool_lockout_engaged: bool = False
        self._heat_lockout_engaged: bool = False
        # Issue #1545: the zone's fireplace, mirrored from the coordinator's FireplaceSession (which owns and persists
        # it): ``_fireplace_lock`` while the fire burns (no cooling, no CA fan start, heating held at the Away range
        # while someone is home), ``_fireplace_circulating`` while Climate Advisor's blower circulation owns the
        # thermostat's fan.
        self._fireplace_lock: bool = False
        self._fireplace_circulating: bool = False
        self._zone_policy_since: dict[str, datetime | None] = {zc.FAMILY_HEAT: None, zc.FAMILY_COOL: None}
        self._zone_policy_reported: dict[str, str | None] = {zc.FAMILY_HEAT: None, zc.FAMILY_COOL: None}
        self._zone_safety_released: dict[str, bool] = {zc.FAMILY_HEAT: False, zc.FAMILY_COOL: False}
        self._last_gated_restore_mode: str | None = None  # what the last _restore_hvac_mode_gated() wrote
        # Issue #1409: the coordinator's occupancy-change bank writer (returns the write it made, or None). Asked only
        # inside ``occupancy_change()`` (this task's OCCUPANCY CHANGE); every other caller of the occupancy handlers
        # (cycle, timers, redirects) is unaffected.
        self._occupancy_bank_write: Callable[[], Awaitable[OccupancyBankWrite | None]] | None = None

        # Nat-vent soft-start sub-mode (Issue #540, scoped from #533): qualifies WHY an
        # active nat-vent session was entered — True when entered via the parity/
        # past-peak soft-start gate rather than the full bulk-cooling gate. Coexists with
        # _natural_vent_active the same way _grace_protects_override coexists with
        # _grace_active: same top-level state, a distinct qualifying sub-flag. Cleared
        # alongside every _natural_vent_active = False assignment (see _exit_nat_vent()
        # and its documented bypass sites).
        self._nat_vent_soft_start: bool = False
        # Issue #1142: one 'close the windows' push per blower ventilation session.
        self._close_windows_advised: bool = False
        # Issue #1691 (#1507 H1): a humid-air start refusal was reported (Activity row + INFO line) for the current
        # humid spell; cleared when a start decision finds the air no longer humid, so one spell = one row.
        self._humid_skip_reported: bool = False
        # Issue #1867: a fan start refused because the "Outdoor air not suitable" entity is on was reported (INFO
        # line) for the current spell; cleared by ``note_outdoor_air_clear`` when the entity turns off.
        self._outdoor_air_skip_reported: bool = False
        # Today's observed outdoor peak-so-far and sample count: read live from the coordinator's
        # _outdoor_temp_history through ``self._inputs`` (Issue #1443; no engine copy).
        # Issue #757 Phase 6 Step 5 correction: the nat-vent lifecycle FSM
        # (nat_vent_fsm.py, Issue #594 Phase R) is now unconditionally authoritative
        # for all 10 real nat-vent trigger sites — _natvent_fsm_authoritative has
        # been removed. It was permanently True in production for weeks and proven
        # behavior-equivalent via an offline differential comparator (zero divergence
        # across the golden+pending corpus) before the legacy inline branches were
        # deleted.
        # Issue #757 Phase 6 Step 4 correction: the door/window lifecycle FSM
        # (door_window_fsm.py, Issue #660) is now unconditionally authoritative for
        # all 8 real door/window trigger sites via the shared
        # AutomationEngine._resolve_door_window_pause_flags() dispatcher —
        # _doorwindow_fsm_authoritative (Issue #594 Phase R, Step 8) has been removed.
        # It was permanently True in production for weeks and proven behavior-equivalent
        # via an offline differential comparator (zero divergence across the
        # golden+pending corpus) before the legacy inline flag-write branch was deleted.

        # Issue #757 Phase 6 Step 3 correction: the override/grace lifecycle FSM
        # (override_grace_fsm.py, Issue #639) is now unconditionally authoritative for
        # _override_confirm_pending/_grace_active/_grace_protects_override —
        # _override_grace_fsm_authoritative (Issue #664) has been removed. It was
        # permanently True in production for weeks and proven behavior-equivalent via
        # an offline differential comparator (zero divergence across the golden+pending
        # corpus) before the legacy inline flag-write branch was deleted.

        # Issue #757 Phase 6 Step 7 (final subsystem — graduation complete): the
        # classification decision FSM (classification_fsm.py, Issue #742) is now
        # unconditionally authoritative for apply_classification()'s ODE ceiling
        # guard block — _classification_fsm_authoritative has been removed. It was
        # permanently True in production for weeks and proven behavior-equivalent via
        # an offline differential comparator (zero divergence across the golden+pending
        # corpus) before the legacy inline ~190-line eligibility/dormancy/breach-scan/
        # lead-time computation was deleted. Like occupancy_fsm.py, classification_fsm.py
        # is deliberately STATELESS (see its own module docstring's five-whys) — there
        # was never a persisted lifecycle this graduation touches, only which code path
        # computed the ceiling-guard decision each cycle. This is the last of the 5
        # ``_*_fsm_authoritative`` flags to graduate — as of this step, neither engine
        # instance carries any such flag anymore.

        # Issue #757 Phase 6 Step 6 correction: the occupancy dispatch FSM
        # (occupancy_fsm.py, Issue #744) is now unconditionally authoritative for
        # handle_occupancy_away()/handle_occupancy_home()/handle_occupancy_vacation()'s
        # branch structure — _occupancy_fsm_authoritative has been removed. It was
        # permanently True in production for weeks and proven behavior-equivalent via
        # an offline differential comparator (zero divergence across the golden+pending
        # corpus) before the legacy inline branches were deleted. Like
        # classification_fsm.py, occupancy_fsm.py is deliberately STATELESS (see its
        # own module docstring's five-whys) — self._occupancy_mode is data (set by
        # set_occupancy_mode()), not a persisted lifecycle this graduation touches.

        # Issue #746 (strangler-fig completion program, Phase 5 — the final
        # subsystem extraction): whether the economizer lifecycle FSM
        # Issue #717 (Block 5, epic #594): wire the previously-dormant
        # lifecycle_dispatcher.py pub/sub router (Issue #633) into production so the
        # three lifecycle FSMs stop cross-reading each other's raw booleans directly.
        # Each AutomationEngine instance owns its own dispatcher — never shared with
        # any diagnostic/shadow-only dispatcher — following the same structural
        # isolation precedent as AutomationEngineCallbacks (Issue #604): nothing
        # should be able to let a shadow-side consumer register on the registry
        # production writes into. This engine registers as the sole controller of
        # all six real event types today (it still owns all three lifecycles'
        # state), so this is currently a same-instance emit/consume round-trip —
        # the seam that lets a future genuinely separate controller take over one
        # lifecycle without every consumer changing, not a behavior change today.
        self._lifecycle_dispatcher = LifecycleDispatcher()
        # Dispatcher-synced mirrors — populated ONLY by _on_lifecycle_event(), never
        # written directly elsewhere. Observability/diagnostics only: an earlier
        # version of this change also routed _build_nat_vent_fsm_inputs()/
        # _build_door_window_fsm_inputs() through these instead of the canonical
        # _paused_by_door/_grace_active/_manual_override_active/_natural_vent_active
        # attributes, on the theory that the cross-read should "genuinely flow
        # through the dispatcher." That was the wrong design for a same-instance
        # emit/consume round-trip: this engine both emits and consumes every event
        # today, so the canonical attributes can never actually go stale relative to
        # a same-object mirror the way a genuine cross-instance mirror could (cf.
        # coordinator.py's _sync_shadow_inputs(), which exists because production and
        # shadow ARE separate instances). Routing the FSM builders through a
        # dispatcher-only mirror broke the established direct-attribute-assignment
        # test-fixture convention used across 40+ existing test files, for no real
        # safety benefit — reverted. The FSM builders read the canonical attributes;
        # these mirrors exist so a test (or a future diagnostic) can assert the
        # dispatcher's own round-trip actually works, independent of production's
        # real decision inputs.
        self._dispatched_paused_by_door: bool = False
        self._dispatched_grace_active: bool = False
        self._dispatched_manual_override_active: bool = False
        self._dispatched_natural_vent_active: bool = False
        # Issue #722: reintroduced now that the write-site gap is fixed. The prior
        # exclusion (see the removed comment this replaces) objected to deriving
        # this from the NAT_VENT_SESSION_* diff — the wrong signal. This mirror is
        # instead sourced from fan_owner.pre_fan_hvac_mode's own before/after diff, via the
        # new _resolve_whf_hvac_suppression() chokepoint covering all 4 real
        # writers of that field (fan_owner.suppress_hvac(), _release_whf_and_
        # reclassify(), and fan_owner.deactivate()'s two release branches — the latter
        # two were not named in #722's original text; found during investigation).
        self._dispatched_whf_owns_hvac: bool = False
        self._lifecycle_dispatcher.register(
            "automation_engine",
            emits=frozenset(
                {
                    LifecycleEventType.DOOR_PAUSE_STARTED,
                    LifecycleEventType.DOOR_PAUSE_ENDED,
                    LifecycleEventType.GRACE_STARTED,
                    LifecycleEventType.GRACE_ENDED,
                    LifecycleEventType.OVERRIDE_CONFIRMED,
                    LifecycleEventType.OVERRIDE_CLEARED,
                    LifecycleEventType.NAT_VENT_SESSION_STARTED,
                    LifecycleEventType.NAT_VENT_SESSION_ENDED,
                    LifecycleEventType.WHF_HVAC_SUPPRESSED,
                    LifecycleEventType.WHF_HVAC_RELEASED,
                }
            ),
            consumes=frozenset(
                {
                    LifecycleEventType.DOOR_PAUSE_STARTED,
                    LifecycleEventType.DOOR_PAUSE_ENDED,
                    LifecycleEventType.GRACE_STARTED,
                    LifecycleEventType.GRACE_ENDED,
                    LifecycleEventType.OVERRIDE_CONFIRMED,
                    LifecycleEventType.OVERRIDE_CLEARED,
                    LifecycleEventType.NAT_VENT_SESSION_STARTED,
                    LifecycleEventType.NAT_VENT_SESSION_ENDED,
                    LifecycleEventType.WHF_HVAC_SUPPRESSED,
                    LifecycleEventType.WHF_HVAC_RELEASED,
                }
            ),
            on_event=self._on_lifecycle_event,
        )

        # Override confirmation period (Issue #76) — pending window before override is formally accepted
        self._override_confirm_pending: bool = False
        self._override_confirm_cancel: Any | None = None
        self._override_confirm_time: str | None = None
        self._override_confirm_mode: str | None = None
        self._override_confirm_source: str | None = None  # "setpoint" or "normal"

        # Issue #729: cancel handles for the 3 timer chains inside _set_temperature()'s
        # rejection-handling path (_schedule_check -> _schedule_retry ->
        # _schedule_real_target) and the two post-fan setpoint-verify timers — found
        # during the reload-based-promotion redesign to be scheduled via
        # async_call_later() but never tracked anywhere, so cleanup() had no way to
        # reach them. One shared attribute for the 3-stage chain (only one stage is
        # ever outstanding at a time — each stage replaces the prior); two separate
        # attributes for the fan-on/fan-off verify timers since those run in
        # independent contexts and could in principle overlap.
        self._setpoint_retry_cancel: Any | None = None
        self._fan_on_verify_cancel: Any | None = None
        # Issue #1195: timer that finishes a closed-window nat-vent exit the 5-minute fan-toggle floor deferred.
        self._nat_vent_closed_exit_retry_cancel: Any | None = None
        # Issue #1302: re-sends an open-window Off (pause / nat-vent exit hold) that failed or went unconfirmed.
        self._open_window_off_retry_cancel: Any | None = None
        # Issue #1308: a restore (window closed / whole-house fan release) that did not land, and its re-send timer.
        self._pending_restore: PendingRestore | None = None
        self._restore_resend_cancel: Any | None = None
        # Issue #1195: bumped on every nat-vent session start/end (_decision_pass); the retry only acts on the
        # session that was live when it was scheduled.
        self._nat_vent_session_seq: int = 0
        # (event_type, event_payload) of the exit the pending retry will complete; kept across a re-schedule.
        self._nat_vent_closed_exit_pending: tuple[str | None, dict[str, Any] | None] | None = None
        self._fan_off_verify_cancel: Any | None = None

        # Event log callback — set by coordinator after construction
        self._emit_event_callback: Any | None = None

        # Coordinator refresh callback — called after grace expiry so HA sensor
        # state updates immediately rather than waiting for the next 30-min poll
        # (Issue #290 Fix 1).  Set by coordinator after construction.
        self._request_refresh_callback: Any | None = None

        # Post-grace fan-check callback — called at every exit path of _on_grace_expired()
        # after clear_manual_override() so coordinator can re-evaluate whether nat-vent
        # should be adopted from the current fan state (Issue #359).
        # Set by coordinator after construction.
        self._post_grace_fan_check_callback: Callable[[], None] | None = None

        # Reclassify callback — called by fan_owner.release_hvac_and_reclassify() when a manual/remote
        # WHF session ends, so the coordinator re-runs apply_classification() with its own
        # current classification/predicted-indoor state (Issue #495). AutomationEngine has no
        # direct handle on that coordinator-owned state, so this mirrors the existing
        # callback-injection pattern above rather than reaching into the coordinator directly.
        # Set by coordinator after construction.
        self._reclassify_callback: Callable[..., None] | None = None

        # Today's DailyRecord: read live from the coordinator through ``inputs.today_record()`` (Issue #1474)

        # Issue #96: classification event dedup — track last emitted (day_type, hvac_mode) pair
        self._last_classification_applied: tuple[str, str] | None = None
        # Issue #96: override event dedup — track last emission time
        self._last_override_detected_time: datetime | None = None
        # Issue #1325: the dedup suppresses only an IDENTICAL repeat -- this is the (source, detected_mode,
        # new_mode, new_setpoint_f) of the last emitted override_detected. Runtime-only, never persisted.
        self._last_override_detected_key: tuple[Any, ...] | None = None

        # Resume-from-pause tracking (Issue #47)
        self._resumed_from_pause: bool = False
        self._sensor_check_callback: Any | None = None  # Set by coordinator: returns True if any sensor open
        # Issue #1181: Set by coordinator: True when any sensor reads open or is dark with its last real
        # reading open (the pause-ENDING read). None/unset falls back to _sensor_check_callback.
        self._sensor_hold_callback: Any | None = None
        # Issue #504: Set by coordinator: returns True if any currently-open monitored sensor
        # is still within its CONF_SENSOR_DEBOUNCE settle window. None/unset (e.g. tests that
        # don't wire a coordinator) is treated as "not pending", matching pre-#504 behavior.
        self._sensor_debounce_pending_callback: Any | None = None
        # Issue #1227: set by coordinator -- any monitored sensor holds open AND is past its own delay.
        self._sensor_settled_open_callback: Any | None = None
        # Issue #1289: set by coordinator -- any monitored sensor reads open (not dark) AND is past its own delay.
        self._sensor_open_settled_callback: Any | None = None

        # Welcome home notification debounce (Issue #59)
        self._last_welcome_home_notified: datetime | None = None

        # Issue #1443: the coordinator-owned facts the decisions read (thermal model, forecast peak, today's outdoor
        # peak, the Away/Vacation TOU window) are PASSED IN by the coordinator for each decision call
        # (decision_facts / _facts); the engine holds no copy. ``_inputs`` is only the facts source for a decision
        # with no coordinator call frame (an engine timer, a read-only reader) and the thermal-model accessor. A bare
        # engine (headless engine-only harness, unit tests) gets a StaticEngineInputs its builder owns.
        self._inputs: EngineInputs = inputs if inputs is not None else StaticEngineInputs()
        # Issue #1230 R6b: the coordinator hands the engine a live provider of the thermal-model scalars the
        # prediction-dependent decisions read (the primary prediction engine's; see ``_control_model``). None on a bare
        # engine: the decisions then read the provider's ``thermal_model()`` itself.
        self._control_model_provider: Callable[[dict | None], dict | None] | None = None
        # Issue #1876: does the bedtime window advice hold at a moment? Installed by the coordinator (it owns the
        # forecast and the projection); None on a bare engine (never holds).
        self._bedtime_advice_provider: Callable[[datetime], bool] | None = None
        # Issue #1876 (B-F4): the last close-the-windows push of any kind, (kind, when): the shared dedup gate.
        self._close_windows_notice_last: tuple[str, datetime] | None = None
        # Issue #1517: likewise the primary engine's house model (an engine-neutral ``HouseStepper``) for the ceiling
        # guard's lead time; None on a bare engine or while the primary is still learning.
        self._control_stepper_provider: Callable[[], Any] | None = None
        # Issue #1556/#1566: the coordinator's learned thermostat fan profile (``live_fan_profile`` over its profile
        # store); None on a bare engine (headless tools) = a name-only profile of the live fan_modes list.
        self._fan_profile_provider: Callable[[], FanProfile] | None = None

        # Issue #899: away/vacation TOU pre-conditioning — the coordinator's live window
        # (``time_of_use_live``, each cycle), passed in with each decision's facts
        # (Issue #1443) and read by _apply_occupancy_away_vacation_decision() so ANY call to
        # handle_occupancy_away()/handle_occupancy_vacation() (the regular 30-min cycle,
        # the precise T_start guard timer, or any other trigger) picks up the currently
        # active TOU window's band expansion, not just the trigger that happened to fire.
        # Dedup for the completed-vs-stopped-early observability log — only logged once per
        # window (the first call that observes a nonzero TOU expansion for a given
        # schedule_id), not every cycle the window stays active.
        self._tou_av_window_logged_schedule_id: str | None = None

        # Occupancy mode — synced by coordinator (Issue #85)
        self._occupancy_mode: str = OCCUPANCY_HOME

        # Issue #604: seed the 10 callback attributes from the bundle, if one was given.
        # Omitted (None) → every _x_callback attribute stays None, exactly as before this
        # dataclass existed. Applied last so it can't be shadowed by any of the plain
        # `self._x_callback: Any | None = None` assignments above.
        if callbacks is not None:
            self.set_callbacks(callbacks)

    @property
    def inputs(self) -> EngineInputs:
        """The facts source (snapshot builder) and thermal-model accessor (Issue #1443)."""
        return getattr(self, "_inputs", None) or EMPTY_ENGINE_INPUTS  # getattr: tests build engines via __new__

    @contextlib.contextmanager
    def decision_facts(self, facts: EngineFacts) -> Iterator[None]:
        """Issue #1443: the coordinator passes its facts in for the decision call made inside this ``with`` body.

        Only for this task and this body (a context variable); nothing is kept on the engine afterwards.
        """
        token = _DECISION_FACTS.set((self, facts))
        try:
            yield
        finally:
            _DECISION_FACTS.reset(token)

    def _facts(self, now: datetime) -> EngineFacts:
        """The facts for a decision at ``now``: the snapshot passed in for this call, else a fresh one (Issue #1443).

        A fresh snapshot is built by the source only where no coordinator call passed one in (an engine-internal
        timer, a read-only reader) or the passed one is not for this moment (older than FACTS_MAX_AGE: a timer
        that fires later inside the context that captured it). Never cached.
        """
        passed = _DECISION_FACTS.get()
        if passed is not None and passed[0] is self and passed[1].fresh_for(now):
            return passed[1]
        return self.inputs.build_facts(now)

    def _active_tou_av_window(self) -> TouAvWindow:
        """The active Away/Vacation TOU window (Issue #899), as passed in for this decision (Issue #1443)."""
        return self._facts(dt_util.now()).tou_av

    def _active_tou_peak(self, at: datetime | None = None) -> TouPeak:
        """The high-cost period in force and its "during the period" choice (Issue #1984, part B), as passed in for
        this decision (Issue #1443); ``TOU_PEAK_NONE`` outside it, or when ``at`` (default now) is outside it."""
        now = dt_util.now()
        peak = getattr(self._facts(now), "tou_peak", TOU_PEAK_NONE)
        return peak if isinstance(peak, TouPeak) and peak.covers(at or now) else TOU_PEAK_NONE

    # ------------------------------------------------------------------
    # Issue #1443: engine-owned state the coordinator reports into. The coordinator decides WHEN (an observation or a
    # correction); the engine performs the write, so no module outside automation.py assigns an engine private.
    # ------------------------------------------------------------------

    def _occupant_heat_recent(self, now: datetime) -> bool:
        """The occupant's own heat change is in force, or was made within the recent-heating window (Issue #1872).

        The live override flag (cleared by a restart unless re-armed) or the mode-change ring buffer's user entries
        (which survive a restart)."""
        if self._manual_override_active and str(self._manual_override_mode or "").lower() == "heat":
            return True
        minutes = self.heat_or_cool.minutes_since_mode_set("heat", now, reasons=frozenset({"user"}))
        return minutes is not None and minutes <= NAT_VENT_RECENT_HEAT_WINDOW_H * 60.0

    def mark_ha_stopping(self) -> None:
        """EVENT_HOMEASSISTANT_STOP (#1183): every refusal site of the #1102 latch skips from now on."""
        self._ha_stopping = True

    def latch_shutdown(self) -> None:
        """The coordinator is shutting down (#1102): latch before its awaited saves (``cleanup()`` latches too)."""
        self._shut_down = True

    def set_callbacks(self, callbacks: AutomationEngineCallbacks) -> None:
        """(Re-)wire the 9 coordinator callback bundle onto this engine.

        Extracted from ``__init__``'s original inline unpacking (Issue #604) so
        it can also be called after construction — Issue #727's shadow-engine-
        primary promotion swaps a production and shadow engine's callback
        bundles (production's real callbacks must follow whichever physical
        engine is currently primary; the demoted engine gets the isolated
        shadow bundle instead), without duplicating this unpacking logic.
        """
        self._revisit_callback = callbacks.revisit
        self._sensor_check_callback = callbacks.sensor_check
        self._sensor_hold_callback = callbacks.sensor_hold_check
        self._sensor_debounce_pending_callback = callbacks.sensor_debounce_pending
        self._sensor_settled_open_callback = callbacks.sensor_settled_open
        self._sensor_open_settled_callback = callbacks.sensor_open_settled
        self._emit_event_callback = callbacks.emit_event
        self._request_refresh_callback = callbacks.request_refresh
        self._push_card_status_callback = callbacks.push_card_status
        self._post_grace_fan_check_callback = callbacks.post_grace_fan_check
        self.fan_owner.wire(
            deferred_reconcile=callbacks.deferred_reconcile,
            physical_state=callbacks.get_fan_physical_state,
            recent_command=callbacks.is_recent_fan_command,
        )
        self._reclassify_callback = callbacks.reclassify
        self.whf_safety.wire(snapshot_source=callbacks.get_whf_safety_snapshot)
        self._spawn_callback = callbacks.spawn

    async def _notify(
        self,
        message: str | i18n.Msg,
        title: str | i18n.Msg,
        notification_type: str,
        *,
        email: bool = True,
        observe_only_ok: bool = False,
        log_trigger: str | None = None,
    ) -> None:
        """Send a notification via configured channels, filtered by per-event preferences.

        ``log_trigger`` (Issue #1826) is the entity whose change caused the notification; it is added to the
        "Notification sent" log line only (never to the text), so a surprising notification can be traced.

        ``message`` and ``title`` are a plain ``str`` (sent as is) or an ``i18n.Msg`` rendered here, at send time, in
        ``hass.config.language`` (Issue #1341); logs always carry the English rendering.

        ``email=False`` suppresses the email channel for this call (push still follows its
        per-event preference); the default keeps today's push + email behavior.
        ``observe_only_ok=True`` sends even with automation switched off: a notification is not a
        command, and the one caller (the sealed-house whole-house-fan notice, Issue #1144) exists
        precisely to tell the occupant about a fan Climate Advisor will not touch while observing.
        """
        log_title = i18n.render_en(title)
        if _refuse_if_shut_down(self, f"send notification {log_title!r}"):
            return
        if self.dry_run and not observe_only_ok:
            _LOGGER.info(
                "[DRY RUN] Would send notification: %s — %s role=%s", log_title, i18n.render_en(message), self.role
            )
            return
        lang = i18n.hass_language(self.hass)
        title = i18n.render(title, lang)
        message = i18n.render(message, lang)
        # Issue #1881: the per-type switches (const.NOTIFICATION_SWITCHES), missing = on. Safety notices
        # (NOTIFICATION_ALWAYS_ON) have no switch and are always sent.
        always_on = notification_type in NOTIFICATION_ALWAYS_ON
        # Issue #1897: a type under a wider one is sent only while the wider switch is on too.
        types = (notification_type, NOTIFICATION_PARENTS.get(notification_type, notification_type))
        push_on = always_on or all(bool(self.config.get(f"push_{t}", True)) for t in types)
        email_on = always_on or all(bool(self.config.get(f"email_{t}", True)) for t in types)
        service_name = self.notify_service.split(".")[-1] if "." in self.notify_service else self.notify_service
        # Issue #1133 M3: a notification is never load-bearing. A failing notify service used to raise out of
        # _pause_for_door_window_action() AFTER set_hvac_mode(off) and BEFORE the pause was recorded, leaving
        # HVAC off with no pause (closing the window then restored nothing). Each channel is isolated and a
        # failure is a WARNING, never an exception (CancelledError is not an Exception and still propagates).
        if push_on:
            try:
                await self.hass.services.async_call("notify", service_name, {"message": message, "title": title})
                _LOGGER.info(
                    "Notification sent: %s — %s role=%s%s",
                    title,
                    message,
                    self.role,
                    f" type={notification_type} trigger={log_trigger}" if log_trigger else "",
                )
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Notification failed (push): type=%s title=%s error=%s role=%s",
                    notification_type,
                    title,
                    type(err).__name__,
                    self.role,
                )
        if email and email_on:
            try:
                await self.hass.services.async_call("notify", "send_email", {"message": message, "title": title})
                _LOGGER.info("Email notification sent: %s — %s role=%s", title, message, self.role)
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning(
                    "Notification failed (email): type=%s title=%s error=%s role=%s",
                    notification_type,
                    title,
                    type(err).__name__,
                    self.role,
                )

    @property
    def _paused_by_door(self) -> bool:
        """Whether a door/window pause is recorded (Issue #1205: a property so there is ONE choke point).

        ``_paused_by_door`` has many writers (the door/window FSM projection, the nat-vent FSM projection #717,
        the pause helper, direct sets). Anything bound to "this pause episode" -- the pending manual-origin
        fact -- must end with it however it ends, so the setter below owns that edge.
        """
        return getattr(self, "_paused_by_door_flag", False)

    @_paused_by_door.setter
    def _paused_by_door(self, value: bool) -> None:
        _was_paused = getattr(self, "_paused_by_door_flag", False)
        self._paused_by_door_flag = value
        if _was_paused and not value and getattr(self, "_door_pause_hold", 0) == 0:
            if getattr(self.fan_owner, "_fan_manual_origin_pending", None) is not None:
                self.fan_owner.discard_fan_manual_origin_pending("door_pause_ended")
            # Issue #1212: the pause is over, so a start deferred for it (no pending fact needed) is abandoned too.
            self.fan_owner.clear_fan_deferral_record("activate", "door_pause_ended")

    @contextlib.contextmanager
    def _holding_door_pause(self) -> Iterator[None]:
        """Keep ``_paused_by_door`` as it is on entry across a same-handler write-and-restore (Issue #1205).

        Two idle-open re-evaluation sites apply the nat-vent FSM state (whose projection clears the flag) and then
        put the saved value back. That is not "the pause ended": nothing for the occupant changed, so the
        setter must not discard the pending manual-origin fact on that transient edge. Inside the block the setter's
        discard is suspended; on exit the saved value is restored directly, with no edge.
        """
        _saved = self._paused_by_door
        self._door_pause_hold += 1
        try:
            yield
        finally:
            self._door_pause_hold -= 1
            self._paused_by_door_flag = _saved

    @property
    def is_paused_by_door(self) -> bool:
        """Whether HVAC is currently paused due to an open door/window."""
        return self._paused_by_door

    def _dashboard_resume_holds_open_window(self) -> bool:
        """Whether the occupant's dashboard Resume holds an open window un-paused (Issues #1312, #1314).

        A Resume is a recognised manual action: rule 3 lets it run HVAC with the window open, and grace-periods-spec's
        state table says a manual / dashboard-resume grace is not re-paused (a NEW window open is suppressed too, in
        ``handle_door_window_open()``). True while that ``dashboard_resume`` manual grace runs, or while the Resume's
        restore is still in flight / being re-sent before its grace starts (#1312). The grace expiry ends it and
        ``_re_pause_for_open_sensor()`` re-pauses a window still open.
        """
        if self.resume_restore_pending:
            return True
        return bool(
            self._grace_active is True
            and self._last_resume_source == "manual"
            and self._last_grace_trigger == "dashboard_resume"
        )

    @property
    def resume_restore_pending(self) -> bool:
        """Whether a dashboard Resume's restore is still being re-sent, its manual grace not started (Issue #1312)."""
        pending = self._pending_restore
        return pending is not None and pending.kind == "dashboard_resume"

    @property
    def natural_vent_active(self) -> bool:
        """Whether natural ventilation mode is currently active."""
        return self._natural_vent_active

    @property
    def _fan_running(self) -> bool:
        """Whether any CA-owned fan (HVAC blower or whole-house) is currently running.

        Collapses the recurring ``fan_owner.active or self._natural_vent_active`` OR
        pattern into a single derived property (Issue #392 Fix 1e) — the two flags are
        one concept ("is CA's fan on") fractured into two names. Stepping stone toward a
        future ``FanSession`` extraction (see Issue #392 shaping analysis).
        """
        return self.fan_owner.active or self._natural_vent_active

    _VALID_OCCUPANCY_MODES = {OCCUPANCY_HOME, OCCUPANCY_AWAY, OCCUPANCY_VACATION, OCCUPANCY_GUEST}

    def set_occupancy_mode(self, mode: str) -> None:
        """Update the engine's occupancy mode (synced by coordinator)."""
        if mode not in self._VALID_OCCUPANCY_MODES:
            _LOGGER.warning("Invalid occupancy mode %r — defaulting to home", mode)
            mode = OCCUPANCY_HOME
        if mode != self._occupancy_mode:
            _LOGGER.info("Occupancy mode changed: %s → %s", self._occupancy_mode, mode)
            _away = (OCCUPANCY_AWAY, OCCUPANCY_VACATION)
            if mode in _away and self._occupancy_mode not in _away:
                self._away_setback_sent = False  # Issue #1425: a new away period; nothing sent for it yet
        if mode != OCCUPANCY_AWAY:
            self._away_setback_pending = False  # Issue #1433: only an Away waits for the away timer
        if mode not in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
            self._away_restart = None  # Issue #1985: the next absence is decided from the room temperature then
        self._occupancy_mode = mode

    def set_away_setback_pending(self, pending: bool) -> None:
        """Issue #1433: the coordinator's 15-minute away timer is running (True) or has expired / been cancelled.

        Occupant view: you step out for a few minutes (or a phone drops off the network); the setback waits 15 minutes
        so a short absence never sets the heat or the AC back. While pending, ``handle_occupancy_away()`` and the
        Away time-of-use bank send nothing, so the thermostat stays on the home band the chart draws (Issue #1425);
        the timer itself clears this flag first and then applies the setback.
        """
        self._away_setback_pending = bool(pending) and self._occupancy_mode == OCCUPANCY_AWAY

    def _away_setback_waits_for_timer(self, caller: str) -> bool:
        """True (and logged) when the away setback must wait for the running away timer (Issue #1433)."""
        if not (self._away_setback_pending and self._occupancy_mode == OCCUPANCY_AWAY):
            return False
        _LOGGER.info(
            "%s: away setback pending -- the 15-minute away timer is still running, the thermostat keeps the home band "
            "until it expires",
            caller,
        )
        return True

    def update_outdoor_temp(self, temp: float | None) -> bool:
        """Update the cached outdoor temperature (natural vent decisions) and step the outdoor lockouts.

        Issue #1699: each reading steps the cool / heat lockout hysteresis (``zone_capability.step_*_lockout``; a
        missing reading keeps the previous state). Returns True when a family's policy lock engaged or released, so
        the caller (``coordinator._apply_outdoor_temp``) re-runs the classification at once, the way
        ``climate_advisor.force_reclassify`` does: a cool armed when the cool lockout engages switches to heat
        immediately instead of at the next 30-minute cycle.
        """
        self._last_outdoor_temp = temp
        if temp is not None:
            self._last_outdoor_temp_at = dt_util.now()
        cool_thr, heat_thr = self._zone_lockout_thresholds_f()
        self._cool_lockout_engaged = zc.step_cool_lockout(
            bool(getattr(self, "_cool_lockout_engaged", False)), temp, cool_thr
        )
        self._heat_lockout_engaged = zc.step_heat_lockout(
            bool(getattr(self, "_heat_lockout_engaged", False)), temp, heat_thr
        )
        return self._announce_zone_policy()

    def _is_within_planned_window_period(self) -> bool:
        """Check if windows are recommended AND we're within the window period.

        Returns True when ALL conditions hold:
        1. Classification exists with windows_recommended=True
        2. HVAC mode is "off" (no active heating/cooling to protect)
        3. Current time is between window_open_time and the window close (dated compare, see below)

        When True, the lazy ``_sync_paused_by_door_with_live_sensors()`` reconcile does not pause for an open
        sensor -- the user is following the plan. Issue #1211 (A3): the EVENT handlers no longer use it as an
        exemption (``handle_door_window_open()``, grace expiry and ``_re_pause_for_open_sensor()`` run the
        nat-vent gate and pause when it refuses); ``consume_planned_window_exit_edge()`` and
        ``async_sync_after_planned_window_exit()`` cover the period ending with a window still open.

        Issue #629 investigation note: condition #2 was considered for a live-thermostat-mode
        check instead of ``classification.hvac_mode``, but that would invert the deliberate
        Issue #51/#53 design — this exemption is intentionally keyed on the day's *recommended*
        mode so a thermostat left in an active mode (manual override, or any other reason)
        during a windows-recommended period doesn't get fought by the door-pause guard. Left
        as-is; Issue #629's actual fix is the independent choke-point guard in
        ``_apply_comfort_band()`` below, which stops CA's own comfort-band arm from writing an
        active mode through open windows in the first place — it does not rely on this
        function's behavior.

        Issue #1231 (absorbs #1218): the close is resolved by ``nat_vent_plan.effective_window_close()`` -- the
        same helper the briefing uses -- and compared as DATED datetimes, never as a bare time of day:

        - the plan's forward-only scan sets ``nat_vent_cutoff_already_reached`` once the outdoor/indoor
          crossing is behind us, and its cutoff is then just "the next grid point after now". Reading that as a
          close kept this period open for hours past the briefed 17:00 (Status "windows open (as planned)" until
          19:00-23:00, background open-window pause skipped). Already reached means the period has ended;
        - a cutoff dated another day says nothing about when TODAY's period ends (a cutoff tomorrow 11:00 used
          to end today's period early, tomorrow 16:00 used to keep it open) -> today's static close applies.

        The upper bound stays inclusive (``<=``) at exactly the close, as before.
        """
        c = self._current_classification
        if not c or not c.windows_recommended:
            return False
        if c.hvac_mode != "off":
            return False
        if not c.window_open_time:
            return False
        # Issue #817: prefer the ODE-adjusted cutoff (self._nat_vent_cutoff, set by
        # apply_classification() from the coordinator's window_advice.plan — the
        # same value the briefing/status cards show this cycle) over the static
        # classification.window_close_time. This is a real control-boundary change,
        # not just display text: the exemption window now ends at the moment the
        # occupant was actually told nat-vent stops helping, closing the gap where
        # this gate could stay exempt past the displayed close time (the exact #818
        # condition — ODE cutoff earlier than the static hour).
        _cutoff = getattr(self, "_nat_vent_cutoff", None)
        if _cutoff is not None and getattr(self, "_nat_vent_cutoff_already_reached", False) is True:
            return False  # Issue #1231: the crossing is behind us; the "cutoff" is only the next grid point
        now = dt_util.now()
        close_dt = effective_window_close(_cutoff, False, c.window_close_time, now)
        if close_dt is None:
            return False
        open_dt = now.replace(hour=c.window_open_time.hour, minute=c.window_open_time.minute, second=0, microsecond=0)
        try:
            return open_dt <= now <= close_dt
        except TypeError:  # naive vs aware: never let a mixed pair raise out of a control gate
            _LOGGER.warning(
                "Planned window period: naive/aware mix (open=%s now=%s close=%s) -- comparing wall-clock values",
                open_dt,
                now,
                close_dt,
            )
            return open_dt.replace(tzinfo=None) <= now.replace(tzinfo=None) <= close_dt.replace(tzinfo=None)

    def consume_planned_window_exit_edge(self) -> bool:
        """True once when the planned window period has just ENDED (Issue #1211, owner decision O4).

        Mirror of the open-side change (A3): the planned period used to end silently -- the clock passing
        ``window_close_time`` / the ODE cutoff, or the live outdoor gate / classifier turning
        ``windows_recommended`` off -- fires no event, so a window left open past the end of the period was
        only paused when some later coordinator cycle happened to run the lazy reconcile (up to 30 minutes
        with the HVAC running against the open window, household rule 3). Synchronous and cheap so the
        coordinator can call it from its 5-minute tick; it returns True only on the active -> inactive edge.
        """
        now_active = self._is_within_planned_window_period()
        was_active = self._planned_window_was_active
        self._planned_window_was_active = now_active
        return was_active and not now_active

    async def async_sync_after_planned_window_exit(self) -> None:
        """Run the existing pause-only reconcile after the planned window period ended (Issue #1211, O4).

        ``_sync_paused_by_door_with_live_sensors()`` is already debounce-aware and respects manual override,
        nat-vent and WHF ownership, so it pauses only for a sensor open past the debounce.
        """
        _LOGGER.info("Planned window period ended — reconciling door/window pause with live sensors")
        async with self._decision_pass("async_sync_after_planned_window_exit"):
            await self._sync_paused_by_door_with_live_sensors()

    async def async_reconcile_after_automation_enabled(self) -> None:
        """Leaving observe-only: pause for a door/window that opened while automation was off (Issue #1293).

        Observe-only records no pause it did not send (``_pause_for_door_window_action``), so a window that opened
        meanwhile with the heat or AC running is still unpaused here. Without this the heat ran into the open window
        until the next 30-minute cycle. The reconcile is the existing debounce-aware one: it respects the
        occupant's own change (manual override / pending confirmation), nat-vent and WHF ownership, and the planned
        window period. The whole-house-fan rules are re-checked separately (``whf_safety.request_check``).
        """
        if self.dry_run:
            return  # switched off again before this ran
        try:
            async with self._decision_pass("async_reconcile_after_automation_enabled"):
                await self._sync_paused_by_door_with_live_sensors()
        except Exception:
            _LOGGER.warning("Re-enable door/window reconcile failed; the next cycle retries", exc_info=True)

    def _record_action(self, action: str | i18n.Msg, reason: str | i18n.Msg) -> None:
        """Record an HVAC action with timestamp and reason, and schedule a revisit.

        Issue #1341 (D4): ``_last_action_reason`` stays the English record (log, Debug tab, AI context);
        ``_last_action_reason_msg`` holds the ``Msg`` (``status.action_reason``: the action and the reason, the
        reason itself a ``Msg`` when the caller passed one) so a surface can show it in the viewer's language.
        A reason still passed as plain text shows its English in every language until its caller passes a ``Msg``.
        The message is not persisted (after a restart only the English record is shown).
        """
        self._last_action_time = dt_util.now().isoformat()
        self._last_action_reason_msg = i18n.Msg(
            "status.action_reason", action=msg_of(action) or action, reason=msg_of(reason) or reason
        )
        self._last_action_reason = i18n.render_en(self._last_action_reason_msg)
        _LOGGER.info("Action recorded: %s", self._last_action_reason)
        self._schedule_revisit()

    def _schedule_revisit(self) -> None:
        """Schedule a follow-up re-evaluation after an HVAC action.

        Architecture-reset Step 2 (session state machine slice): the
        decision (should a revisit be scheduled, and when) now lives in
        ``desired_state.decide_revisit()``. This method still owns cancelling
        any prior timer and scheduling the real ``async_call_later``.
        """
        if self._revisit_cancel:
            self._revisit_cancel()
            self._revisit_cancel = None

        revisit = decide_revisit(
            has_revisit_callback=bool(self._revisit_callback),
            delay_seconds=REVISIT_DELAY_SECONDS,
            now=dt_util.now(),
        )
        revisit_cb = self._revisit_callback
        if revisit is None or revisit_cb is None:  # decide_revisit() is None exactly when there is no callback
            return

        @callback
        def _revisit_fired(_now: Any) -> None:
            self._revisit_cancel = None
            _LOGGER.info("Revisit check triggered (5-min follow-up after action)")
            self.hass.async_create_task(revisit_cb())

        self._revisit_cancel = _call_later(self, REVISIT_DELAY_SECONDS, _revisit_fired)

    def _legacy_clear_confirm_flag(self) -> None:
        """The 1-line flag-clear ``clear_manual_override()`` always used to perform
        inline (Issue #664). Issue #757 Phase 6 Step 3: no longer composed into a
        ``legacy`` closure for ``_resolve_override_grace_fsm_state()`` — that dispatcher
        is now unconditionally FSM-authoritative and never calls this method. Still used
        directly, unchanged, by ``clear_manual_override()`` for every caller whose event
        isn't override/grace FSM-modeled (``handle_occupancy_away/vacation``,
        ``handle_bedtime``, ``handle_morning_wakeup``, the stuck-grace-recovery
        watchdog) — kept as its own method (rather than inlined) for that reuse.
        """
        self._override_confirm_pending = False

    def _clear_override_confirm_action(self) -> None:
        """Real side effect only: cancel the confirm-expiry timer handle (if any) and
        clear the non-FSM-derived confirm bookkeeping (Issue #664). Deliberately does
        NOT write ``_override_confirm_pending`` — see ``_legacy_clear_confirm_flag()``.
        """
        if self._override_confirm_cancel:
            self._override_confirm_cancel()
            self._override_confirm_cancel = None
        self._override_confirm_time = None
        self._override_confirm_mode = None
        self._override_confirm_source = None

    def _manual_change_protected(self) -> bool:
        """Whether the occupant's own thermostat change currently owns the thermostat (Issue #1133).

        True while a manual override is confirmed (``_manual_override_active``) or a change is
        awaiting its confirmation window (``_override_confirm_pending``). This is the ONE
        definition of "the occupant's change is protected" that every automation-initiated
        HVAC write consults: the door/window pause (``handle_door_window_open()``), the live
        re-check (``_sync_paused_by_door_with_live_sensors()``), the nat-vent exit's HVAC
        restore (``_exit_nat_vent()``) and the door-close comfort restore
        (``_restore_comfort_after_door_window_close()``).

        Deliberately NOT derived from ``_grace_active`` / ``_grace_protects_override``: with
        ``manual_grace_seconds=0`` ("Manual Change Pause" = 0) a confirmed override has no
        grace timer at all, yet it is still the occupant's change. It ends only through the
        override-ending paths (next manual change, Cancel Override, away/vacation, adoption,
        grace expiry when there is one, HA restart) -- never because a window opened.

        The designed moments that DO switch an override off for an open window are not
        guarded by this predicate because they run AFTER the override is cleared:
        ``_on_grace_expired()`` clears it first and then schedules ``_re_pause_for_open_sensor()``.
        A fan-off / automation / dashboard-resume grace has no override behind it and does not
        make this True (owner decision D16).
        """
        return bool(self._manual_override_active or self._override_confirm_pending)

    def _occupant_override_active(self) -> bool:
        """Whether Cancel Override has an occupant override to end (Issues #1095, #1154).

        The protected thermostat change (``_manual_change_protected()``: confirmed OR still awaiting its
        confirmation window) or a fan override. ``cancel_override()`` and the dashboard Cancel Override
        response both read this, so what the button can end and what it reports cannot drift apart.
        """
        return bool(self._manual_change_protected() or self.fan_owner.override_active)

    def _note_deferred_to_protected_change(self) -> None:
        """Remember that automation held off because of a PENDING change (Issue #1133 F-E / L2).

        When the pending change self-resolves, ``_after_override_self_resolved()`` re-arms the band right away
        iff something waited. Every skip site that is guarded by ``_manual_change_protected()`` calls this.
        """
        if self._override_confirm_pending:
            self._deferred_while_pending = True

    def _protected_active_mode(self) -> str | None:
        """The ACTIVE HVAC mode the occupant's protected change asks for, else None.

        ``_manual_override_mode`` while confirmed, ``_override_confirm_mode`` while pending. Off / unknown /
        unavailable are not active modes (an occupant's Off is protected by NOT writing, not by restoring
        anything).
        """
        mode = self._protected_change_mode()
        return mode if mode not in (None, "off", "unavailable", "unknown") else None

    def _protected_change_mode(self) -> str | None:
        """The raw mode of the occupant's protected change (Off included), else None (Issue #1165).

        ``_manual_override_mode`` while confirmed, ``_override_confirm_mode`` while pending. The one reader of that
        pair: ``_protected_active_mode()`` filters it down to active modes, ``_protected_change_is_occupant_off()``
        asks whether it is the occupant's own Off.
        """
        mode = self._manual_override_mode if self._manual_override_active else None
        if mode is None and self._override_confirm_pending:
            mode = self._override_confirm_mode
        return mode

    def _protected_change_is_occupant_off(self) -> bool:
        """Whether the occupant's protected change is their own Off (Issue #1165).

        A mode change to Off is the occupant's choice, and the newest occupant action wins (an Off is protected by
        NOT writing). A setpoint-only change while the thermostat is Off is never recorded (Issue #1325: it is not
        an override), so a protected ``off`` is always the occupant's own mode change.
        """
        return self._protected_change_mode() == "off"

    def clear_manual_override(self, reason: str = "grace_expired") -> None:
        """Clear the manual override flag (called at transition points).

        Issue #664: the confirm-clear half is a thin wrapper over
        ``_clear_override_confirm_action()`` + ``_legacy_clear_confirm_flag()`` —
        real work / flag-write split, same shape as ``_start_grace_period()``'s split.
        Used unconditionally by every caller except the 3 real override/grace call
        sites named in ``_legacy_clear_confirm_flag()``'s docstring, which call the
        action directly and route the flag-write through the dispatcher instead,
        atomically alongside the grace flags for the SAME event (see
        ``cancel_override()``).
        """
        _pending = self._pending_only_change()
        if self._override_confirm_pending:
            self._clear_override_confirm_action()
            self._legacy_clear_confirm_flag()
        self._deferred_while_pending = False  # Issue #1133 L1: whatever waited on a pending change is moot now
        self._clear_manual_override_active(reason)
        self._announce_pending_change_ended(_pending, reason)

    def _pending_only_change(self) -> tuple[str | None, str | None] | None:
        """(mode, since) of an occupant change still inside its confirmation window with no confirmed override.

        Captured BEFORE a clear: ``_clear_override_confirm_action()`` nulls the bookkeeping.
        """
        if self._override_confirm_pending and not self._manual_override_active:
            return (self._override_confirm_mode, self._override_confirm_time)
        return None

    def _announce_pending_change_ended(self, pending: tuple[str | None, str | None] | None, reason: str) -> None:
        """Say that an UNCONFIRMED occupant change was dropped (whole-house-fan press, cancel, away ...).

        ``_clear_thermostat_override_flags()`` announces only a confirmed override, so a pending change that was
        dropped left no trace: the Activity Report showed nothing and the household-promise journal kept the
        change's episode open for ever (with Manual Change Pause = 0 nothing else ends it), reporting every later
        Climate Advisor write as overriding it (generated day 12010000245). Same payload as a confirmed clear,
        plus ``pending: True``.
        """
        if pending is None or not self._emit_event_callback:
            return
        mode, since = pending
        _cs = self.hass.states.get(self.climate_entity) if self.hass else None
        _old_setpoint_f = read_state_temp_f(_cs, "temperature", self._temp_unit)
        _LOGGER.info("Clearing unconfirmed manual change — reason=%s (was %s since %s)", reason, mode, since)
        self._emit_event_callback(
            "override_cleared",
            {
                "was_mode": mode or "unknown",
                "active_since": since,
                "old_setpoint_f": round(_old_setpoint_f, 2) if _old_setpoint_f is not None else None,
                "reason": reason,
                "continues": False,
                "pending": True,
            },
        )

    def _parse_grace_end(self) -> datetime | None:
        """The running grace's end as an aware datetime, or None when unknown."""
        try:
            end = dt_util.parse_datetime(self._grace_end_time) if self._grace_end_time else None
        except TypeError, ValueError:
            return None
        if isinstance(end, datetime) and end.tzinfo is None:
            end = end.replace(tzinfo=UTC)
        return end if isinstance(end, datetime) else None

    def _clear_manual_override_active(
        self, reason: str, *, announce_fan: bool = True, keep_fan_override: bool = False
    ) -> None:
        """The ``_manual_override_active``-and-below half of ``clear_manual_override()``
        (Issue #664, extracted for reuse). None of these fields are part of the
        override/grace FSM's ``(OverrideConfirmState, GraceState)`` 2-tuple derivation
        (same exclusion list ``_apply_override_grace_fsm_state()``'s docstring
        documents) — always runs directly, unconditionally, regardless of which
        computation determined the confirm/grace flags for this event.
        """
        _keeps_run = bool(
            keep_fan_override
            and self.fan_owner.fan_override_deadline_active()
            and self.fan_owner.override_until is not None
            and (self.fan_owner.override_until - dt_util.now()).total_seconds() >= 1
        )
        self._clear_thermostat_override_flags(reason, fan_continues=_keeps_run)
        self._resumed_from_pause = False
        if keep_fan_override and self.fan_owner.keep_fan_override_past_thermostat_grace(reason):
            return
        self.fan_owner.clear_fan_override(reason=reason, announce=announce_fan)

    def _replace_thermostat_override(
        self, *, reason: str, fsm_kind: OverrideGraceFsmEventKind | None = None, clear_fan: bool = False
    ) -> bool:
        """A NEW manual override replaces the old thermostat override -- the one place this happens.

        Owner principle (2026-10-31, Issue #1133): the latest manual change creates the latest override; there is
        no returning to an earlier one. Used by the coordinator's mode-to-mode supersession and by the engine's
        whole-house-fan press. Neither clears the occupant's fan run (``clear_fan=False``; since Issue #1205 a
        thermostat mode change is a separate request from the fan and no production caller passes True): the
        supersession dispatches ``fsm_kind=OVERRIDE_SUPERSEDED`` here, before the flags clear, and the WHF press leaves
        the FSM event to its caller, once it knows whether a grace starts.

        Cancels a pending confirmation (timer, bookkeeping), optionally dispatches ``fsm_kind``, clears the
        confirmed override flags and the deferral marker. Returns whether a confirmation was pending.
        """
        was_pending = self._override_confirm_pending
        if was_pending:
            self._clear_override_confirm_action()
        if fsm_kind is not None:
            self._resolve_override_grace_fsm_state(kind=fsm_kind)
        if clear_fan:
            self._clear_manual_override_active(reason)
        else:
            self._clear_thermostat_override_flags(reason)
        self._deferred_while_pending = False
        return was_pending

    def _clear_thermostat_override_flags(self, reason: str, *, fan_continues: bool = False) -> None:
        """The thermostat-override half of ``_clear_manual_override_active()`` -- never touches fan state.

        Also what an occupant fan press uses to REPLACE an earlier thermostat change (owner principle
        2026-10-31: the latest manual change replaces the old override; nothing is ever "returned to").
        """
        if self._manual_override_active:
            if self._emit_event_callback:
                _cs = self.hass.states.get(self.climate_entity) if self.hass else None
                # Issue #1048: stored as °F (the field name's unit), not the raw HA attribute.
                _old_setpoint_f = read_state_temp_f(_cs, "temperature", self._temp_unit)
                if _old_setpoint_f is not None:
                    _old_setpoint_f = round(_old_setpoint_f, 2)
                self._emit_event_callback(
                    "override_cleared",
                    {
                        "was_mode": self._manual_override_mode,
                        "active_since": self._manual_override_time,
                        "old_setpoint_f": _old_setpoint_f,
                        # Issue #1128: the household-promise journal needs WHY an override ended
                        # (bedtime/wake-up vs user cancel vs occupancy ...); additive key.
                        "reason": reason,
                        # Issue #1205: the occupant's fan run goes on past this thermostat override (journal).
                        "continues": fan_continues,
                    },
                )
            _LOGGER.info(
                "Clearing manual override — reason=%s (was %s since %s)",
                reason,
                self._manual_override_mode,
                self._manual_override_time,
            )
            self._manual_override_active = False
            self._manual_override_mode = None
            self._manual_override_source = None
            self._manual_override_time = None
            # Issue #717: single real site, reusing this method's own existing
            # idempotent "did it actually change" guard rather than duplicating it.
            try:
                self._lifecycle_dispatcher.emit(
                    LifecycleEvent(
                        event_type=LifecycleEventType.OVERRIDE_CLEARED,
                        source="automation_engine",
                        at=dt_util.now(),
                        detail=reason,
                    )
                )
            except Exception:  # noqa: BLE001 — a dispatcher bug must never affect the real clear
                _LOGGER.exception("_clear_manual_override_active: lifecycle event emit failed (isolated)")

    def cancel_override(self, reason: str = "user_cancel") -> bool:
        """User/system deliberately ends an override and its grace protection right now (Issue #508).

        Mirrors the post-processing ``_on_grace_expired()`` performs at natural expiry (fan
        reconcile, coordinator refresh) but on-demand instead of waiting for the grace timer.
        ``clear_manual_override()`` unconditionally clears the fan-override flag too, so this one
        method is the entry point for both dashboard "Cancel..." buttons — there is no separate
        "kind" of cancellation, just one operation with two entry points.

        Issue #664: the confirm/grace flag write is a SINGLE atomic dispatch call for the
        OVERRIDE_CANCELLED event (not two separate calls into ``clear_manual_override()``'s
        and ``_cancel_grace_timers()``'s own dispatch — the FSM's ``transition()`` computes
        both flags from one ``(confirm, grace)`` state pair per event, so this must be one
        dispatcher call, not two racing against each other's ``origin_state`` read).

        Returns:
            True if an override and/or grace period was actually cancelled; False if there was
            nothing active (safe no-op — callers can use this to choose their response message).
        """
        had_manual = self._manual_override_active
        had_fan = self.fan_owner.override_active
        # Issue #1205: a cancel targets the occupant's THERMOSTAT change when one is active or pending; only the fan
        # card's own cancel (user_cancel_fan_override) or a cancel with no thermostat change behind it targets the
        # fan side (the fan-off pause / the fan run).
        _thermostat_change = self._manual_change_protected()
        _fan_side_cancel = reason == "user_cancel_fan_override" or not _thermostat_change
        # Issue #1154: an unconfirmed change is protected (#1133), so it must be cancellable too.
        # Issue #1205: a fan-off hold with no grace running (a thermostat override's grace came and went) is still
        # something the occupant can end.
        if not (self._occupant_override_active() or self._grace_active or self.fan_owner.off_hold_active()):
            return False
        if reason == "user_cancel_fan_override" and _thermostat_change:
            return self.fan_owner.cancel_fan_side_only(reason)
        self._deferred_while_pending = False  # Issue #1133 F-E: cancelled -- nothing is waiting any more

        from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind

        _pending = self._pending_only_change()
        if self._override_confirm_pending:
            self._clear_override_confirm_action()
        if _fan_side_cancel:
            # Whatever grace is running, a cancel aimed at the fan side ends the occupant's fan-off request.
            self.fan_owner.end_off_hold(f"grace_cancelled:{reason}")
        self._cancel_grace_intentionally(reason, ends_fan_off_hold=_fan_side_cancel, keeps_fan_run=not _fan_side_cancel)

        self._resolve_override_grace_fsm_state(kind=_OGFEventKind.OVERRIDE_CANCELLED)
        # announce_fan=False: the supplemental fan-only "override_cleared" below already covers it.
        self._clear_manual_override_active(reason, announce_fan=False, keep_fan_override=not _fan_side_cancel)
        self._announce_pending_change_ended(_pending, reason)
        had_fan = had_fan and not self.fan_owner.override_active  # Issue #1205 F3: a kept fan run is not "cleared"

        # clear_manual_override() only emits "override_cleared" when a thermostat-mode override
        # was active (guarded on _manual_override_active); a fan-only override cleared here would
        # otherwise leave zero trace in the Activity Report.
        if had_fan and not had_manual and self._emit_event_callback:
            self._emit_event_callback("override_cleared", {"was_mode": None, "old_setpoint_f": None, "reason": reason})

        # Force the same reconciliation a natural grace expiry always performs, instead of
        # relying on the next incidental event or the next 30-min classification cycle.
        if self._post_grace_fan_check_callback:
            self._post_grace_fan_check_callback()
        if self._request_refresh_callback:
            self._request_refresh_callback()
        return True

    def handle_manual_override(
        self,
        *,
        source: str = "normal",
        old_mode: str | None = None,
        new_mode: str | None = None,
        classification_mode: str | None = None,
        old_setpoint_f: float | None = None,
        new_setpoint_f: float | None = None,
    ) -> None:
        """Handle a manual thermostat change (outside of door/window pause).

        Starts the confirmation period (Issue #76). If the thermostat state
        still differs from classification after the confirmation delay, the
        override is formally accepted and the grace period begins. Transient
        events (thermostat restart, fan cycles) that resolve within the window
        are silently ignored.

        Args:
            source: "normal" for mode-change overrides, "setpoint" for
                    temperature-only changes where mode still matches classification.
            old_mode: Previous hvac_mode (from coordinator for enriched event payload).
            new_mode: New hvac_mode detected.
            classification_mode: What classification expects (for event payload).
            old_setpoint_f: Previous thermostat setpoint in degrees F (setpoint overrides only).
            new_setpoint_f: New thermostat setpoint in degrees F (setpoint overrides only).
        """
        from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind

        self.start_override_confirmation(
            source=source,
            event_kind=_OGFEventKind.OVERRIDE_DETECTED,
            old_mode=old_mode,
            new_mode=new_mode,
            classification_mode=classification_mode,
            old_setpoint_f=old_setpoint_f,
            new_setpoint_f=new_setpoint_f,
        )

    async def _stand_down_whf_for_override_conflict(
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

        Deliberately does NOT call ``_exit_nat_vent()``: that function's sensors-closed branch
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
        result = await self.fan_owner.deactivate(
            reason=_R("reason_manual_override_ending_free_cooling", mode=mode_w(str(mode))),
            restore_hvac=False,
            release_suppression=True,
            emit_event=False,
            safety=True,
        )
        # Issue #931: flags clear only once this result is known (see
        # _end_nat_vent_session()) — previously cleared unconditionally before this
        # call, which is what the caller at start_override_confirmation() used to also
        # do synchronously for the fire-and-forget dispatch case (see that call site's
        # updated comment for why the "observe it ended within the same tick" property
        # is no longer guaranteed there).
        self._end_nat_vent_session(result)
        self.fan_owner.end_fan_override_for_rule2_stop(result)
        if result is FanCommandResult.DRY_RUN:
            # Issue #1304: observe-only sent no stop; the session continues and no exit row is written.
            _LOGGER.info(
                "[DRY RUN] Nat-vent would end for the manual override to %s — nothing sent, session kept role=%s",
                mode,
                self.role,
            )
            return
        if self._emit_event_callback:
            payload = {
                "indoor_temp": indoor_temp,
                "override_mode": mode,
                "fan_device": _fan_device_label(self.config),
                "fan_mode_change": _fan_transition_text(self.config, activating=False),
            }
            if event_source is not None:
                payload["source"] = event_source
            self._emit_event_callback("nat_vent_manual_override_exit", payload)

    def start_override_confirmation(
        self,
        source: str,
        *,
        event_kind: OverrideGraceFsmEventKind,
        old_mode: str | None = None,
        new_mode: str | None = None,
        classification_mode: str | None = None,
        old_setpoint_f: float | None = None,
        new_setpoint_f: float | None = None,
    ) -> None:
        """Begin the override confirmation window (Issue #76).

        Args:
            source: "normal" for regular operation overrides,
                    "pause" for overrides detected during a door/window pause.
            event_kind: Issue #664 — which ``OverrideGraceFsmEventKind`` this call
                corresponds to (``OVERRIDE_DETECTED`` for ``handle_manual_override()``,
                ``MANUAL_OVERRIDE_DURING_PAUSE`` for
                ``handle_manual_override_during_pause()``) — the two callers land on the
                same shape of transition but are distinct real production entry points.
            old_mode: Previous hvac_mode (for enriched event payload).
            new_mode: New hvac_mode detected.
            classification_mode: What classification expects (for event payload).
            old_setpoint_f: Previous thermostat setpoint in degrees F (setpoint overrides only).
            new_setpoint_f: New thermostat setpoint in degrees F (setpoint overrides only).
        """
        # Issue #1049: the occupant is taking control -- an open "thermostat did not take the mode CA
        # requested" episode no longer describes a fault (ownership passed), so end it now.
        self._close_mode_episode_quietly("manual override detected")
        state = self.hass.states.get(self.climate_entity)
        detected_mode = state.state if state else "unknown"
        # Issue #1073 (S3): a user-initiated MODE change is a mode change like any other -- it
        # must move the one mode-change clock (the ring buffer), so a selector switch moments
        # later is dwell-locked instead of undoing the occupant's action. Setpoint-only
        # overrides change no mode and are not recorded.
        if source != "setpoint":
            _user_mode = new_mode if isinstance(new_mode, str) and new_mode else detected_mode
            if _real_hvac_mode(_user_mode) is not None and _user_mode != old_mode:
                self._append_mode_change(old_mode, _user_mode, "user")
                if _user_mode in WHF_ACTIVE_HVAC_MODES:
                    # Issue #1144 rule 2: the occupant turned HVAC on -- the newer action beats a running fan.
                    self._occupant_hvac_on_at = dt_util.now()
                # NOT updating ``_last_commanded_hvac_mode`` here (asked for, then reverted): it means
                # "CA-issued only". The coordinator's override detector (state listener) fires only when
                # the live mode != (``_last_commanded_hvac_mode`` or classification mode); if this field
                # followed the user's flip, the user's return to the original mode would look like a fresh
                # override, and the locked golden ``override_self_resolve_transient`` (flip at 10:00, back
                # at 10:04:59, self-resolve at 10:10) would become a second ``override_detected``.
                # ``_confirm_override_expired`` reads it (Issue #1209) only to self-resolve a return to CA's own
                # RUNNING mode; an Off is never matched against it (#1159).
                # ``_record_commanded_mode`` instead judges a "real change" against the LIVE mode, so a CA
                # write that reverses this user change is recorded.
        confirm_seconds = int(self.config.get(CONF_OVERRIDE_CONFIRM_PERIOD, DEFAULT_OVERRIDE_CONFIRM_SECONDS))

        # Issue #714: a manual override to an active HVAC mode structurally conflicts
        # with WHF/nat-vent (Issue #392's whole premise) — stand the session down the
        # instant the mode change is observed, independent of whether the confirmation
        # window below later accepts it as a durable override or it self-resolves as a
        # transient glitch. The physical fact "the thermostat currently reads an active
        # mode" is real right now, the same way a sensor-close event is real right now —
        # mirrors handle_all_doors_windows_closed()'s immediate, event-driven reaction
        # rather than waiting for nat-vent's own next tick-based re-evaluation to notice.
        # Deliberately does NOT call _exit_nat_vent(): its sensors-closed branch restores
        # fan_owner.pre_fan_hvac_mode (captured before nat-vent started) via _set_hvac_mode(),
        # which has no override awareness of its own and would silently overwrite the
        # user's just-set mode right back — the same bug this fix closes elsewhere.
        if detected_mode not in ("off", "unavailable", "unknown") and self.fan_owner.owns_hvac():
            _LOGGER.info(
                "Manual override to %s detected while WHF owns HVAC — ending free cooling session immediately",
                detected_mode,
            )
            # Issue #931: previously cleared _natural_vent_active/_nat_vent_soft_start
            # synchronously here (before the scheduled task below even runs) so any code
            # reading these flags within the same tick would observe the session as
            # already standing down. That unconditionally cleared the flags before the
            # paired fan_owner.deactivate() call's result was known — if it came back
            # RATE_LIMITED_NEW/RATE_LIMITED_DUP, the fan could be left physically running
            # with the one retry mechanism (nat_vent_temperature_check()) silently
            # disarmed. The flags are now cleared only inside
            # _stand_down_whf_for_override_conflict() itself, once the real result is
            # known (_end_nat_vent_session()) — same-tick observers no longer see the
            # session as ended until the scheduled task actually runs on the next event
            # loop iteration.
            self.hass.async_create_task(
                self._stand_down_whf_for_override_conflict(
                    mode=detected_mode,
                    indoor_temp=self._get_indoor_temp_f(),
                    event_source="override_detected",
                )
            )

        # Architecture-reset Step 2 (session state machine slice): the disabled-vs-pending
        # branch now lives in desired_state.decide_override_confirm() — this method still
        # owns the immediate-accept side effect and the real async_call_later scheduling.
        # Issue #664: this decision itself is never dispatcher-branched — it's the exact
        # same decide_override_confirm() call override_grace_fsm.py's _land_after_detection()
        # makes, so legacy and FSM can never disagree on which branch to take.
        _override_pending = decide_override_confirm(
            confirm_seconds=confirm_seconds, detected_mode=detected_mode, now=dt_util.now()
        )
        if _override_pending is None:
            # Confirmation disabled — accept override immediately (legacy behaviour)
            self._confirm_override_action(detected_mode, source=source)
            self._resolve_override_grace_fsm_state(kind=event_kind)
            return

        # Cancel any existing pending confirmation (restart the window)
        if self._override_confirm_cancel:
            self._override_confirm_cancel()
            self._override_confirm_cancel = None

        self._override_confirm_time = dt_util.now().isoformat()
        self._override_confirm_mode = detected_mode
        self._override_confirm_source = source
        self._resolve_override_grace_fsm_state(kind=event_kind)
        _LOGGER.info(
            "Potential %s override detected (mode=%s) — confirming in %d minutes",
            source,
            detected_mode,
            confirm_seconds // 60,
        )

        # Issue #1325: only an IDENTICAL repeat (same source, detected mode, new mode and setpoint) within 5 minutes
        # is suppressed (cloud echoes, flapping). A genuinely different change always emits override_detected, so the
        # Activity record and the household-promise journal (which opens an episode per override_detected) see it.
        _dedup_window = timedelta(minutes=5)
        _now = dt_util.now()
        _dedup_key = (source, detected_mode, new_mode, new_setpoint_f)
        if (
            self._last_override_detected_time is None
            or self._last_override_detected_key != _dedup_key
            or seconds_since(self._last_override_detected_time, now=_now) >= _dedup_window.total_seconds()
        ):
            self._last_override_detected_time = _now
            self._last_override_detected_key = _dedup_key
            if self._emit_event_callback:
                self._emit_event_callback(
                    "override_detected",
                    {
                        "detected_mode": detected_mode,
                        "source": source,
                        "confirm_delay_seconds": confirm_seconds,
                        "old_mode": old_mode,
                        "new_mode": new_mode,
                        "classification_mode": classification_mode,
                        "old_setpoint_f": old_setpoint_f,
                        "new_setpoint_f": new_setpoint_f,
                        "indoor_f": self._get_indoor_temp_f(),
                    },
                )
        else:
            _LOGGER.debug(
                "override_detected suppressed — identical repeat within 5-minute dedup window (last=%s)",
                self._last_override_detected_time.isoformat(),
            )

        from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind

        @callback
        def _confirm_override_expired(_now: Any) -> None:
            self._override_confirm_cancel = None
            if not self._override_confirm_pending:
                return
            current_state = self.hass.states.get(self.climate_entity)
            current_mode = current_state.state if current_state else "unknown"
            cls_mode = self._current_classification.hvac_mode if self._current_classification else None
            # For setpoint overrides: mode may still match classification, but
            # the user deliberately moved the setpoint — always take PATH A.
            # One definition of the PATH A/B split (override_confirm_split), shared with the FSM.
            if (
                decide_override_confirm_path(
                    setpoint_override=is_always_confirm_origin(source),
                    current_mode=current_mode,
                    classification_mode=cls_mode,
                    # Issue #1209 (C2): read LIVE at expiry, never a snapshot taken at detection.
                    commanded_mode=self._ca_commanded_mode(),
                )
                is OverrideConfirmPathOutcome.CONFIRM
            ):
                # PATH A: Still divergent (or deliberate setpoint override) — formally confirm
                _LOGGER.info(
                    "Override confirmed after %d minutes (mode=%s, classification wants %s)",
                    confirm_seconds // 60,
                    current_mode,
                    cls_mode,
                )
                self._clear_override_confirm_action()
                self._confirm_override_action(current_mode, source=source)
                # Issue #1146: the confirm source was just cleared; hand it to the FSM explicitly.
                self._resolve_override_grace_fsm_state(
                    kind=_OGFEventKind.OVERRIDE_CONFIRM_EXPIRED, confirm_source=source
                )
                if self._emit_event_callback:
                    self._emit_event_callback(
                        "override_confirmed",
                        {
                            "mode": current_mode,
                            "confirm_delay_seconds": confirm_seconds,
                            "cls_mode": cls_mode,
                            "source": source,
                        },
                    )
            else:
                # PATH B: State resolved — transient event, no override
                _LOGGER.info(
                    "Potential override self-resolved (detected=%s, current=%s) — no action taken",
                    self._override_confirm_mode,
                    current_mode,
                )
                self._clear_override_confirm_action()
                self._resolve_override_grace_fsm_state(
                    kind=_OGFEventKind.OVERRIDE_CONFIRM_EXPIRED, confirm_source=source
                )
                if self._emit_event_callback:
                    self._emit_event_callback(
                        "override_self_resolved",
                        {"detected_mode": detected_mode, "current_mode": current_mode},
                    )
                self._end_grace_left_protecting_nothing("override_self_resolved")
                # Issue #1133 follow-up: while the change was pending, a window that opened was
                # skipped (the occupant's change was protected). Now that it has self-resolved
                # nothing protects it, so apply the window pause right away instead of waiting up
                # to one 30-minute scheduled re-check. One task (the bare-task ratchet allows one
                # here): the notification and the re-check share it.
                _recheck = self._any_monitored_sensor_holding_open()
                _notify_transient = bool(self.config.get(CONF_MANUAL_GRACE_NOTIFY, True))
                self.hass.async_create_task(
                    self._after_override_self_resolved(notify=_notify_transient, recheck_window=_recheck)
                )

        self._override_confirm_cancel = _call_later(self, confirm_seconds, _confirm_override_expired)

    async def _after_override_self_resolved(self, *, notify: bool, recheck_window: bool) -> None:
        """Follow-ups of a pending change that self-resolved (PATH B) as one task.

        Order matters (Issue #1133): first the window pause a pending change had shielded -- with a monitored
        sensor open and nothing protecting HVAC any more, apply it now (owner rule 1) -- then the reclassify,
        and only then the notification. A failing notify service must never skip the rule-1 re-check, so the
        notification is last and isolated.
        """
        if recheck_window:
            async with self._decision_pass("override_self_resolved_recheck"):
                await self._sync_paused_by_door_with_live_sensors()
        # Nothing protects the thermostat any more, so re-arm the band now rather than at the next 30-minute
        # cycle (the pause above, if any, gates it) -- but only when something actually waited on the pending
        # change (a routine, a TOU path, the arrival hold or a window), so an ordinary revert changes nothing.
        deferred, self._deferred_while_pending = self._deferred_while_pending, False
        if (deferred or recheck_window) and self._reclassify_callback:
            self._reclassify_callback(reason="override_self_resolved")
        if notify:
            # _notify() never raises (Issue #1133 M3), so this last step cannot undo the follow-ups above.
            await self._notify(
                i18n.Msg("notify.override_self_resolved"),
                "Climate Advisor",
                notification_type="override_self_resolved",
            )

    def _override_matches_current_decision(self, classification: DayClassification | None) -> bool:
        """Return True if the active manual override already matches what automation wants now.

        Issue #483 ("adopt matching decision instead of continuing a grace period"): if
        automation's current decision independently arrives at the same HVAC mode the
        user's override already produced, the override and its grace period no longer
        represent a real disagreement — the system should adopt the converged state
        rather than continue treating it as an active override.

        Scope (deliberately conservative — see docs/grace-periods-spec.md and Issue #483):
        - Only HVAC *mode* overrides are eligible (the ones that flow through
          ``_confirm_override()`` and set ``_manual_override_mode``). Fan-on overrides
          (``fan_owner.override_active``), fan-off grace (``fan_owner.on_fan_turned_off``), and
          door/window pause/resume grace do not set ``_manual_override_mode`` and are
          therefore never eligible here — there is no automation-decision comparison of
          the same shape for those triggers (fan eligibility requires re-evaluating live
          nat-vent conditions through an async, state-mutating path; door/window grace is
          about sensor state, not a "decision" at all).
        - Setpoint-only overrides (``_manual_override_source == "setpoint"``) are
          excluded outright. The HVAC mode may already match classification for these
          (the user only changed the target temperature, not the mode) — matching mode
          alone is not evidence the user's setpoint intent has converged with
          automation's, and falsely adopting would silently drop the user's chosen
          temperature.
        - Mode-changing overrides (``source`` "normal"/"pause") still require the
          thermostat's *current setpoint* to be within
          ``OVERRIDE_ADOPT_SETPOINT_TOLERANCE_F`` of the setpoint ``select_comfort_band()``
          would arm right now for that mode. A compound override — the user both changed
          the mode AND deliberately chose a different temperature (e.g. "heat" at 74°F
          when automation's comfort_heat is 70°F) — must not be adopted just because the
          *mode* happens to agree; the temperature disagreement is still a real, live
          override of the user's intent. This mirrors the exact single-setpoint math
          ``_apply_comfort_band()`` uses (``band.floor`` for heat, ``band.ceiling`` for
          cool) so the comparison never drifts from what would actually be commanded.
        """
        if not self._manual_override_active or self._manual_override_mode is None:
            return False
        # Setpoint-only overrides never adopt, whatever the mode: the mode may already agree while
        # the user's chosen TEMPERATURE is a real, live disagreement; matching alone is not evidence
        # the intent converged and adopting would silently drop their setpoint (Issue #483, kept by #1073).
        if self._manual_override_source == "setpoint":
            return False
        if classification is None:
            return False
        if self._manual_override_mode not in ("heat", "cool"):
            # "off" / heat_cool / auto: no setpoint to compare and no selector family -- the
            # override matches only when automation's day mode is the same non-setpoint mode.
            # Issue #1159: an occupant's "off" never matches (the pure leaf owns that rule): on a mild day
            # "off" is only a label, so the occupant's Off is a real manual change, as on a hot/cold day.
            return decide_override_matches_decision(
                manual_override_active=self._manual_override_active,
                manual_override_mode=self._manual_override_mode,
                manual_override_source=self._manual_override_source,
                classification_mode=classification.hvac_mode,
                current_setpoint_f=None,
                target_setpoint_f=None,
            )

        # Issue #1073 (S6 / #1070): compare against what the SELECTOR would arm now and the RESOLVED
        # band edge, not ``classification.hvac_mode`` / the flat band. On warm and mild days the
        # classification mode is "off" while the selector still arms a family on the band, so the old
        # comparison could never adopt a user's heat/cool there (and compared the wrong setpoint on
        # sleep / away / aggressive-savings bands).
        decision_mode, target_f = self._override_decision_mode_and_target(classification)
        if decision_mode != self._manual_override_mode:
            return False
        if target_f is None:
            return True

        state = self.hass.states.get(self.climate_entity) if self.hass else None
        raw_setpoint = state.attributes.get("temperature") if state else None
        if raw_setpoint is None:
            # No live setpoint to compare against -- mode match is the best evidence we have.
            return True
        unit = self._temp_unit
        try:
            current_f = to_fahrenheit(float(raw_setpoint), unit)
        except TypeError, ValueError:
            return True
        current_f = self.steering.overcool_adopt_setpoint(current_f, target_f, decision_mode)
        current_f = self.steering.remote_adopt_setpoint(current_f, target_f, decision_mode)
        return abs(current_f - target_f) <= OVERRIDE_ADOPT_SETPOINT_TOLERANCE_F

    def _override_decision_mode_and_target(self, classification: DayClassification) -> tuple[str | None, float | None]:
        """What automation would arm right now, for override adoption (Issue #1073, S6).

        Returns ``(mode, target_f)``: ``mode`` is the comfort-edge selector's family ("heat" /
        "cool") read WITHOUT mutating selector state (the same pure preview the reactive check
        uses), and ``target_f`` the resolved band's edge for it. The day's default family comes from
        the band's active edge, so a warm/mild day (classification mode "off") still resolves.
        ``(None, None)`` when the selector does not apply (nat-vent / WHF / TOU bank owns the
        thermostat, or a thermostat without the capability).

        Issue #1119 (regression from #1073): also ``(None, None)`` while the open-window hold is
        live (``_paused_by_door``, or ``decide_open_sensor_hold()`` -- the same predicate
        ``_apply_comfort_band()`` / ``_sync_paused_by_door_with_live_sensors()`` act on). There
        automation's real decision is OFF whatever the selector previews, so a heat/cool override
        can never "match" it: the pre-expiry revisit must not claim "automation agrees" and cancel
        the occupant's grace only to switch their heat/cool off in the same instant. Single source
        for production adoption, the override/grace FSM inputs and the coordinator shadow.
        """
        if self._paused_by_door or decide_open_sensor_hold(
            natural_vent_active=self._natural_vent_active,
            whf_owns_hvac=self.fan_owner.owns_hvac(),
            any_sensor_settled_open=self._any_monitored_sensor_settled_open(),
        ):
            return None, None
        mode, band = self.heat_or_cool.preview_comfort_family(classification)
        if mode is None or band is None:
            return None, None
        return mode, (band.floor if mode == "heat" else band.ceiling)

    def _override_match_inputs(self, classification: DayClassification | None) -> tuple[str | None, float | None]:
        """``(decision_mode, target_f)`` exactly as ``_override_matches_current_decision()`` compares them.

        Single source for production and the override/grace FSM's inputs (Issue #1073). Read-only.
        A non-heat/cool override compares against ``classification.hvac_mode`` (no setpoint).
        """
        if classification is None:
            return None, None
        if self._manual_override_mode not in ("heat", "cool"):
            return classification.hvac_mode, None
        return self._override_decision_mode_and_target(classification)

    def _confirm_override_action(self, mode: str, source: str | None = None) -> bool:
        """Real side effect only (Issue #664): the non-FSM-derived manual-override
        fields (always direct writes, outside the 2-tuple derivation) plus the
        grace-start action. Deliberately does NOT write
        ``_grace_active``/``_grace_protects_override`` — callers
        (``start_override_confirmation()``, the confirm-expiry timer closure) must
        follow with exactly one ``_resolve_override_grace_fsm_state()`` call. Its
        return value doesn't need to be threaded through to that call — the FSM
        independently re-derives whether grace would start via
        ``_build_override_grace_fsm_inputs()``'s ``grace_would_start`` field (same
        ``decide_grace_start()``-backed check), so it never wrongly claims
        ``ACTIVE_PROTECTING_OVERRIDE`` when manual grace is disabled by config
        (``manual_grace_seconds=0``) even though this method already ran.

        Args:
            mode: The confirmed HVAC mode string.
            source: The originating ``_override_confirm_source`` ("normal", "pause",
                or "setpoint"), carried forward so later adopt-on-match logic
                (Issue #483) can exclude setpoint-only overrides from adoption.

        Returns:
            True if grace actually started (a real timer now exists), False if manual
            grace is disabled by config.
        """
        self._manual_override_active = True
        self._deferred_while_pending = False  # Issue #1133 F-E: confirmed -- nothing is waiting any more
        self._manual_override_mode = mode
        self._manual_override_source = source
        self._manual_override_time = dt_util.now().isoformat()
        _LOGGER.info(
            "Manual override activated: mode=%s source=%s",
            self._manual_override_mode,
            self._manual_override_source or "unknown",
        )
        # Issue #717: single real, unconditional site — see _on_lifecycle_event()'s
        # docstring for why this must never be able to delay the grace-start action
        # that follows.
        try:
            self._lifecycle_dispatcher.emit(
                LifecycleEvent(
                    event_type=LifecycleEventType.OVERRIDE_CONFIRMED,
                    source="automation_engine",
                    at=dt_util.now(),
                    detail=mode,
                )
            )
        except Exception:  # noqa: BLE001 — a dispatcher bug must never affect the real override
            _LOGGER.exception("_confirm_override_action: lifecycle event emit failed (isolated)")
        return self._start_grace_period_action("manual", trigger="override_confirmed")

    def _confirm_override(self, mode: str, source: str | None = None) -> None:
        """Formally accept a manual override and start the grace period.

        Issue #664: thin wrapper — real work lives in ``_confirm_override_action()``.
        Not called from anywhere post-refactor (both former call sites now call the
        action directly and route the flag-write through the dispatcher instead — see
        ``start_override_confirmation()`` and its internal confirm-expiry closure), kept
        as the reference "legacy" flag computation and for any future direct caller.
        """
        if self._confirm_override_action(mode, source=source):
            self._legacy_set_grace_flags("override_confirmed")

    def _on_lifecycle_event(self, event: LifecycleEvent) -> None:
        """Update the dispatcher-synced mirror attributes (Issue #717).

        Trivial attribute assignment only — no I/O, no awaiting, no HA service
        calls (Decision Point 5 of the approved plan): a slow or buggy handler
        must never be able to delay a real HVAC command. Runs synchronously,
        inline, at ``emit()`` time, so the mirror is always correct by the time
        the same tick's ``_build_nat_vent_fsm_inputs()``/
        ``_build_door_window_fsm_inputs()`` call reads it — deferred emission
        would reopen exactly the "state not synced when read" gap Issue
        #615/#631 each hit independently, just relocated to this new seam.
        """
        if event.event_type is LifecycleEventType.DOOR_PAUSE_STARTED:
            self._dispatched_paused_by_door = True
        elif event.event_type is LifecycleEventType.DOOR_PAUSE_ENDED:
            self._dispatched_paused_by_door = False
        elif event.event_type is LifecycleEventType.GRACE_STARTED:
            self._dispatched_grace_active = True
        elif event.event_type is LifecycleEventType.GRACE_ENDED:
            self._dispatched_grace_active = False
        elif event.event_type is LifecycleEventType.OVERRIDE_CONFIRMED:
            self._dispatched_manual_override_active = True
        elif event.event_type is LifecycleEventType.OVERRIDE_CLEARED:
            self._dispatched_manual_override_active = False
        elif event.event_type is LifecycleEventType.NAT_VENT_SESSION_STARTED:
            self._dispatched_natural_vent_active = True
        elif event.event_type is LifecycleEventType.NAT_VENT_SESSION_ENDED:
            self._dispatched_natural_vent_active = False
        elif event.event_type is LifecycleEventType.WHF_HVAC_SUPPRESSED:
            self._dispatched_whf_owns_hvac = True
        elif event.event_type is LifecycleEventType.WHF_HVAC_RELEASED:
            self._dispatched_whf_owns_hvac = False

    @contextlib.asynccontextmanager
    async def _decision_pass(self, method_name: str) -> AsyncIterator[None]:
        """Acquire ``self._decision_lock`` with wait/hold instrumentation (Issue #396).

        Logs when a method starts waiting on the lock and how long it waited once
        acquired, and tracks who currently holds it (`_decision_lock_holder` /
        `_decision_lock_held_since`) so a stuck or slow lock is diagnosable from logs
        alone instead of requiring another multi-hour investigation.

        Issue #717: also the single before/after diff point for
        NAT_VENT_SESSION_STARTED/ENDED — nat-vent has no single real activation
        chokepoint the way door/window and override/grace do (``_natural_vent_active``
        is written at ~18 scattered call sites across the six methods that all funnel
        through this context manager under ``_decision_lock``), so a before/after diff
        wrapped around the SAME serialization point every one of those call sites
        already passes through catches every write site in one change, rather than
        eighteen.
        """
        _wait_start = dt_util.now()
        if self._decision_lock.locked():
            _LOGGER.debug(
                "[decision-lock] %s: waiting — currently held by %s since %s",
                method_name,
                self._decision_lock_holder,
                self._decision_lock_held_since,
            )
        async with self._decision_lock:
            _wait_seconds = (dt_util.now() - _wait_start).total_seconds()
            self._decision_lock_holder = method_name
            self._decision_lock_held_since = dt_util.now()
            _LOGGER.debug(
                "[decision-lock] %s: acquired (waited %.3fs)",
                method_name,
                _wait_seconds,
            )
            _nat_vent_before = bool(self._natural_vent_active)
            try:
                yield
            finally:
                try:
                    _nat_vent_after = bool(self._natural_vent_active)
                    if _nat_vent_after != _nat_vent_before:
                        # Issue #1195: a session boundary invalidates a pending closed-window exit retry --
                        # it belongs to the session that just ended and must never end a new one.
                        self._nat_vent_session_seq += 1
                        if self._nat_vent_closed_exit_retry_cancel:
                            self._nat_vent_closed_exit_retry_cancel()
                            self._nat_vent_closed_exit_retry_cancel = None
                        # Issue #1095: a session start/end ends the previous "not engaged" streak;
                        # the next block after it is a NEW event and must log at INFO again.
                        self._last_nat_vent_eval_key = None
                    if _nat_vent_after and not _nat_vent_before:
                        self._lifecycle_dispatcher.emit(
                            LifecycleEvent(
                                event_type=LifecycleEventType.NAT_VENT_SESSION_STARTED,
                                source="automation_engine",
                                at=dt_util.now(),
                                detail=method_name,
                            )
                        )
                    elif _nat_vent_before and not _nat_vent_after:
                        self._lifecycle_dispatcher.emit(
                            LifecycleEvent(
                                event_type=LifecycleEventType.NAT_VENT_SESSION_ENDED,
                                source="automation_engine",
                                at=dt_util.now(),
                                detail=method_name,
                            )
                        )
                except Exception:  # noqa: BLE001 — a dispatcher bug must never affect a real decision pass
                    _LOGGER.exception("[decision-lock] %s: nat-vent session event emit failed (isolated)", method_name)
                _held_seconds = (dt_util.now() - self._decision_lock_held_since).total_seconds()
                _LOGGER.debug(
                    "[decision-lock] %s: releasing (held %.3fs)",
                    method_name,
                    _held_seconds,
                )
                self._decision_lock_holder = None
                self._decision_lock_held_since = None

    async def apply_classification(
        self,
        classification: DayClassification,
        predicted_indoor: list[dict] | None = None,
        indoor_temp: float | None = None,
        nat_vent_cutoff: datetime | None = None,
        nat_vent_cutoff_already_reached: bool = False,
        tou_bank_owns_setpoint: bool = False,
    ) -> None:
        """Apply a new day classification — adjust HVAC behavior accordingly.

        This is called once in the morning and can be called again if
        conditions change significantly mid-day.

        Args:
            classification: The day classification to apply.
            predicted_indoor: Optional ODE-predicted indoor temperature curve
                (list of {"ts": ISO str, "temp": float} entries). When provided
                and the model is calibrated, the ceiling guard evaluates whether
                to pre-cool before comfort_cool is breached.
            indoor_temp: Current indoor temperature in °F. When provided, used
                to evaluate the pre-cool achievement gate (Issue #295). When
                None the achievement check is skipped for this cycle.
            nat_vent_cutoff: Issue #817 — the coordinator's cached
                ``window_advice.plan["nat_vent_cutoff"]`` (the same ODE-adjusted
                time the briefing, TLDR table, and status cards read this cycle),
                when available. ``_is_within_planned_window_period()`` prefers this
                over the static ``classification.window_close_time`` bound, so the
                door/window pause exemption ends at the same moment the occupant was
                actually told nat-vent stops helping — not a possibly-later static
                hour. None (the pre-#817 default) falls back to the static bound.
            nat_vent_cutoff_already_reached: Issue #1231 (absorbs #1218) -- the plan's
                ``nat_vent_cutoff_already_reached`` flag (the forward-only scan found the outdoor/indoor
                crossing already behind us, so ``nat_vent_cutoff`` is only the next grid point after "now").
                When True the planned window period is over. Callers that pass no cutoff reset both to
                None/False.
            tou_bank_owns_setpoint: Issue #1393 -- the coordinator's resolved time-of-use phase this cycle is
                ``PRECONDITIONING`` (Home/Guest) and ``tou.async_apply_bank()`` runs right after this call and writes
                the bank target. The comfort band edge is then NOT written here (it would be contradicted in the same
                second: cool 76 then 68, heat 68 then 76); every other path of this method is unchanged. Honoured only
                when the shared gate is ``PROCEED`` and no door/window or blower hold applies -- exactly the cases in
                which ``apply_tou_precondition()`` is guaranteed to write.
        """
        async with self._decision_pass("apply_classification"):
            self._current_classification = classification
            # Issue #1699: the season setting (and a lockout the last reading engaged) is announced on the first pass.
            self._announce_zone_policy()
            self._nat_vent_cutoff = nat_vent_cutoff
            self._nat_vent_cutoff_already_reached = bool(nat_vent_cutoff_already_reached)
            # Reset here only — see heat_or_cool._comfort_mode_family_changed_this_tick's own
            # __init__ comment for the precise (coarser-than-the-name-suggests) scope
            # this actually has: a family change from a call site outside
            # apply_classification() latches this flag until the NEXT call here, not
            # "this tick" literally.
            self.heat_or_cool.new_classification_pass()

            if self._manual_override_active:
                if self._override_matches_current_decision(classification):
                    # Issue #483: automation's current decision already matches the
                    # override the user set — adopt it now instead of waiting out the
                    # rest of the grace period. Cancel the pending timer (no double-fire
                    # later), clear override/grace flags, log+emit at INFO, then FALL
                    # THROUGH to apply the (now-agreeing) classification normally below.
                    _LOGGER.info(
                        "Manual override adopted — automation decision now matches "
                        "(pre-expiry): mode=%s source=%s override_since=%s",
                        self._manual_override_mode,
                        self._manual_override_source or "normal",
                        self._manual_override_time,
                    )
                    if self._emit_event_callback:
                        self._emit_event_callback(
                            "override_adopted",
                            {
                                "mode": self._manual_override_mode,
                                "source": self._manual_override_source or "normal",
                                "pre_expiry": True,
                            },
                        )
                    self.cancel_override(reason="adopted_matching_decision")
                    if self._post_grace_fan_check_callback:
                        self._post_grace_fan_check_callback()
                    # continue below — classification is applied normally this cycle
                else:
                    _LOGGER.info(
                        "Manual override active (mode=%s since %s) — skipping HVAC mode change",
                        self._manual_override_mode,
                        self._manual_override_time,
                    )
                    self.heat_or_cool.release_comfort_hold(dt_util.now())
                    return

            if self._override_confirm_pending:
                self._deferred_while_pending = True
                _LOGGER.info(
                    "Override confirmation pending (detected=%s at %s) — skipping HVAC mode change",
                    self._override_confirm_mode,
                    self._override_confirm_time,
                )
                self.heat_or_cool.release_comfort_hold(dt_util.now())
                return

            if self.resume_restore_pending:
                # Issue #1312: the occupant's dashboard Resume restore is in flight or being re-sent (bounded, at most
                # ~6 min). One writer: a cycle write racing it would supersede it (``SUPERSEDED``), and the Resume's
                # grace would start before anything landed. Not re-pausing is #1314's rule
                # (``_dashboard_resume_holds_open_window()``); the chain ending hands the cycle back.
                _LOGGER.info("apply_classification: dashboard Resume restore pending -- skipping this cycle")
                return

            # Issue #498: occupancy/paused/nat-vent checks below now route through the single
            # shared gate (desired_state.decide_scheduled_band_gate()) also used by
            # handle_bedtime()/handle_morning_wakeup()/handle_pre_cool() — pure extraction of
            # this exact check order, no behavior change for this call site.
            # Issue #620: reconcile _paused_by_door with live sensor state first — a sensor
            # open since before any event-driven pause path ran would otherwise never be seen.
            await self._sync_paused_by_door_with_live_sensors()
            _gate = decide_scheduled_band_gate(
                occupancy_mode=self._occupancy_mode,
                manual_override_active=self._manual_override_active,
                paused_by_door=self._paused_by_door,
                natural_vent_active=self._natural_vent_active,
                whf_owns_hvac=self.fan_owner.owns_hvac(),
            )

            # Issue #85: respect occupancy mode — don't overwrite setback with comfort
            # Issue #505: vacation must actively reapply the deep setback the same way away
            # does — "deep setback preserved" was never actually guaranteed once a manual
            # override (or anything else) has moved the thermostat off the setback value.
            # Issue #1363: the reapply writes the setpoint, and that write schedules a 5-minute revisit; cancel it
            # like the normal path does below, or Away/Vacation re-sends the same setpoint every 5 minutes.
            if _gate == ScheduledBandGate.DEFER_OCCUPANCY and self._tou_bank_skips_band_write(tou_bank_owns_setpoint):
                # Issue #1395 (the Away/Vacation mirror of #1393): the split-delta bank write follows this pass, so the
                # setback band (cool 82/85, heat mirror) is not written first.
                _LOGGER.info(
                    "apply_classification: time-of-use bank owns the setpoint this cycle (%s) -- setback band not "
                    "written (the bank target is written once by the TOU step)",
                    self._occupancy_mode,
                )
                self._cancel_classification_revisit()
                return
            if _gate == ScheduledBandGate.DEFER_OCCUPANCY:
                if self._occupancy_mode == OCCUPANCY_VACATION:
                    _LOGGER.info("Vacation mode — reapplying deep setback instead of comfort temps")
                    await self.handle_occupancy_vacation()
                elif self._away_setback_waits_for_timer("apply_classification"):
                    pass  # Issue #1433: the timer applies the setback; nothing is written this cycle
                else:
                    _LOGGER.info("Away mode — reapplying setback instead of comfort temps")
                    await self.handle_occupancy_away()
                self._cancel_classification_revisit()
                return

            # Issue #337: while paused by open door/window, suppress the band and hold HVAC off.
            if _gate == ScheduledBandGate.DEFER_PAUSED:
                self.heat_or_cool.release_comfort_hold(dt_util.now())
                _LOGGER.info(
                    "apply_classification: door/window open (_paused_by_door=True) — "
                    "suppressing band, ensuring HVAC off; day_type=%s",
                    classification.day_type,
                )
                _cs_paused = self.hass.states.get(self.climate_entity)
                if _cs_paused is not None and _cs_paused.state != "off":
                    _LOGGER.info(
                        "apply_classification: thermostat in state=%r — forcing off (windows open)",
                        _cs_paused.state,
                    )
                    with self._mode_change_context("pause"):
                        await self._set_hvac_mode(
                            "off",
                            reason=_R("reason_classification_door_window_open"),
                        )
                else:
                    _LOGGER.info("apply_classification: thermostat already off — no mode change needed (windows open)")
                _paused_key = (classification.day_type, classification.hvac_mode)
                if self._emit_event_callback and not self._recent_duplicate(
                    "classification_suppressed_paused", _paused_key
                ):
                    _pause_minutes = (
                        seconds_since(self._paused_since, now=dt_util.now()) / 60.0
                        if self._paused_since is not None
                        else None
                    )
                    self._emit_event_callback(
                        "classification_suppressed_paused",
                        {
                            "day_type": classification.day_type,
                            "hvac_mode": classification.hvac_mode,
                            "paused_entity": self._paused_entity,
                            "paused_minutes": round(_pause_minutes) if _pause_minutes is not None else None,
                        },
                    )
                return

            # Issue #338: while nat-vent is active with savings mode, enforce floor-only HVAC so the
            # 30-minute cycle cannot re-arm the ceiling (compressor) through open windows.
            # With savings off, call the helper to keep the full band current, then continue so the
            # ODE ceiling guard can still fire as a safety backstop if a breach is predicted.
            #
            # Issue #495: whf_owns_hvac is OR'd with natural_vent_active inside the shared gate
            # (decide_scheduled_band_gate) so a manually/remotely-detected WHF session (which sets
            # fan_owner.pre_fan_hvac_mode via fan_owner.suppress_hvac() but does NOT set _natural_vent_active
            # — a manual override isn't a nat-vent decision) is also gated here, not just left to
            # the low-level _set_hvac_mode()/_set_temperature() write-guard. The write-guard alone
            # would still block the write, but silently — this catches the same condition apply_
            # classification already checked for the CA-initiated case so a manual session doesn't
            # compute select_comfort_band()/run the ODE ceiling guard just to have the result
            # dropped (Issue #392 Fix 1b's own rationale).
            if _gate == ScheduledBandGate.DEFER_NAT_VENT:
                self.heat_or_cool.release_comfort_hold(dt_util.now())
                _aggressive = bool(self.config.get("aggressive_savings", False))
                # Issue #618: DEFER_NAT_VENT is natural_vent_active OR whf_owns_hvac() (see the
                # comment above this block) — printing both disjuncts separately makes it
                # possible to tell "genuine nat-vent session" apart from "stranded WHF
                # ownership" directly from logs, without reading code, next time this fires for
                # much longer than expected.
                _LOGGER.info(
                    "apply_classification: zone=%s nat-vent active — enforcing nat-vent state"
                    " day_type=%s natural_vent_active=%s whf_owns_hvac=%s",
                    self.climate_entity,
                    classification.day_type,
                    self._natural_vent_active,
                    self.fan_owner.owns_hvac(),
                )
                await self._apply_nat_vent_hvac_state()
                if _aggressive:
                    # Savings mode: no compressor through open windows — skip ceiling guard
                    return
                # Issue #392 Fix 1b: WHF/BOTH is mutually exclusive with the compressor by
                # design (fan_owner.activate suppresses HVAC) — skip select_comfort_band()/the ODE
                # ceiling guard entirely rather than letting the choke-point guard silently drop
                # the write.
                # Issue #1142 D7: the blower (FAN_MODE_HVAC) is no longer the exception that falls through to
                # select_comfort_band()/_apply_comfort_band()/the ODE ceiling guard: ventilating with a window open
                # holds the thermostat Off (see _apply_nat_vent_hvac_state()) and tells the occupant to close the
                # windows if the house gets too warm. The disabled-fan case alone still falls through.
                _fan_cfg_cls = self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
                if _fan_cfg_cls in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH, FAN_MODE_HVAC):
                    return

            _cs = self.hass.states.get(self.climate_entity)
            _LOGGER.debug(
                "apply_classification: wants=%r, thermostat=%r",
                classification.hvac_mode,
                _cs.state if _cs else "unavailable",
            )

            unit = self._temp_unit
            _LOGGER.info(
                "Applying classification: zone=%s %s (trend: %s %s)",
                self.climate_entity,
                classification.day_type,
                classification.trend_direction,
                format_temp_delta(classification.trend_magnitude, unit),
            )
            _old_mode_cls = _cs.state if _cs else None
            _cls_key = (classification.day_type, classification.hvac_mode)
            # _last_classification_applied is also read directly by coordinator.py/api.py as
            # a "has a classification ever been applied" marker (independent of event dedup) —
            # keep it updated to the latest key regardless of what _recent_duplicate() decides.
            self._last_classification_applied = _cls_key
            if not self._recent_duplicate("classification_applied", _cls_key):
                if self._emit_event_callback:
                    self._emit_event_callback(
                        "classification_applied",
                        {
                            "day_type": classification.day_type,
                            "hvac_mode": classification.hvac_mode,
                            "trend": classification.trend_direction,
                            "trend_magnitude": classification.trend_magnitude,
                            "old_hvac_mode": _old_mode_cls,
                            "indoor_f": indoor_temp,
                            "today_high": classification.today_high,
                            "applied_threshold_f": classification.applied_threshold_f,
                            "threshold_margin_f": classification.threshold_margin_f,
                        },
                    )
            else:
                _LOGGER.debug(
                    "classification_applied suppressed — same as last (%s/%s)",
                    classification.day_type,
                    classification.hvac_mode,
                )

            # Arm the comfort band — the thermostat holds the house; no mode-specific dispatch needed.
            cls_reason = _R(
                "reason_daily_classification",
                day_type=day_w(str(classification.day_type)),
                trend=trend_w(str(classification.trend_direction)),
                magnitude=self._tdp(classification.trend_magnitude, 0),
            )
            _band = select_comfort_band(
                classification,
                self.config,
                occupancy_mode=self._occupancy_mode,
                in_sleep_window=self.radiator.stop_early_active(dt_util.now())
                or _in_sleep_window(dt_util.now(), self.config),
                aggressive_savings=bool(self.config.get("aggressive_savings", False)),
                tou_peak=self._active_tou_peak(),  # Issue #1984: a "Lower" (or "Off") high-cost period in force
                safety_hold=self._linked_hold,  # Issue #1986: left to a linked zone
                at=dt_util.now(),
            )
            # Issue #1371: an overnight pre-cool in force is kept, not overwritten by the plain sleep band.
            _held = self._hold_pre_cool_band(_band)
            if _gate == ScheduledBandGate.PROCEED and self._tou_bank_skips_band_write(tou_bank_owns_setpoint):
                # Issue #1393: the time-of-use bank owns the setpoint this cycle -- tou.async_apply_bank() writes the
                # bank target once, right after this pass. Keep the cached intended band (the reactive comfort check
                # reads it) but do not write the edge the bank target would immediately contradict.
                self._note_applied_comfort_band(_held)
                _LOGGER.info(
                    "apply_classification: time-of-use bank owns the setpoint this cycle -- comfort band edge not "
                    "written (the bank target is written once by the TOU step); day_type=%s",
                    classification.day_type,
                )
            elif _held is not _band:
                await self._apply_comfort_band(
                    _held, reason=_R("reason_pre_cool_held", reason=_nest(cls_reason)), mode_reason="pre_cool"
                )
            else:
                await self._apply_comfort_band(_band, reason=cls_reason)

            # ODE ceiling guard (Issue #136): if thermal model predicts indoor will breach
            # comfort_cool within lead_time AND outdoor is already warmer than indoor
            # (nat-vent unavailable), set HVAC to cool proactively.
            # Re-evaluated on every 30-min cycle — no flag needed; adapts to forecast changes.
            #
            # Issue #742/#757 Phase 7: the eligibility/dormancy/breach-scan/lead-time
            # computation is delegated to the pure classification_fsm.py/ode_ceiling_guard.py
            # pair — same logging, same events, same HVAC writes, driven by the returned
            # decision instead of re-derived inline. The legacy inline implementation was
            # graduated (removed) in Phase 7 after weeks of zero-divergence shadow comparison —
            # see _apply_ode_ceiling_guard_decision()'s own docstring for the parity contract.
            _cls_decision = self._resolve_classification_fsm_state(
                classification=classification, predicted_indoor=predicted_indoor
            )
            await self._apply_ode_ceiling_guard_decision(classification, predicted_indoor, _cls_decision)

            self._cancel_classification_revisit()

    def _tou_gate_ignoring_occupancy(self) -> ScheduledBandGate:
        """The shared scheduled-band gate with the occupancy check taken out (Issue #1395).

        The occupancy answer (``DEFER_OCCUPANCY``) comes first in ``decide_scheduled_band_gate()`` and hides the holds
        below it. A time-of-use bank (Home/Guest or Away/Vacation) cares only about those: a manual override, a
        door/window pause, nat-vent or whole-house-fan ownership.
        """
        return decide_scheduled_band_gate(
            occupancy_mode=OCCUPANCY_HOME,
            manual_override_active=self._manual_override_active,
            paused_by_door=self._paused_by_door,
            natural_vent_active=self._natural_vent_active,
            whf_owns_hvac=self.fan_owner.owns_hvac(),
        )

    def tou_bank_gates_pass(self) -> bool:
        """CONTROL (Issues #1404/#1409): nothing defers a time-of-use bank right now, so its write would land.

        The bank writes skip on an unconfirmed manual change, then on the same holds ``_tou_bank_skips_band_write()``
        checks (a manual override, a door/window pause, nat-vent or whole-house-fan ownership, a settled-open sensor,
        a blower session). Reads state only. The control source the coordinator's ``tou.bank_in_force()`` uses; the
        display resolver reads it through there (display reads control, never the reverse).
        """
        return bool(not self._override_confirm_pending and self._tou_bank_skips_band_write(True))

    def tou_bank_holds_setpoint(self) -> bool:
        """DISPLAY alias of ``tou_bank_gates_pass()`` (Issue #1404), kept for display callers and tests."""
        return self.tou_bank_gates_pass()

    def _tou_bank_skips_band_write(self, tou_bank_owns_setpoint: bool) -> bool:
        """Issue #1393/#1395: True when this pass must not write a band because the time-of-use bank write follows it.

        Only when the coordinator says the bank owns the setpoint AND nothing that would make the band pass pause or
        hold the thermostat applies (a paused door/window, a settled-open sensor, a blower session): in those cases the
        band pass keeps its own behaviour, exactly as before the skip existed.
        """
        return bool(
            tou_bank_owns_setpoint
            and self._tou_gate_ignoring_occupancy() == ScheduledBandGate.PROCEED
            and not decide_open_sensor_hold(
                natural_vent_active=self._natural_vent_active,
                whf_owns_hvac=self.fan_owner.owns_hvac(),
                any_sensor_settled_open=self._any_monitored_sensor_settled_open(),
            )
            and not self._blower_session_holds_hvac_off()
        )

    def _cancel_classification_revisit(self) -> None:
        """Cancel the 5-minute follow-up that this classification pass's own writes scheduled.

        Issue #96 Root Cause E: apply_classification() runs on every coordinator refresh (30-min scheduled AND
        5-min revisits). Cancel any revisit _record_action() scheduled — the 30-min cycle provides sufficient
        re-evaluation frequency. Issue #1363: every path that writes and then ends the pass must call this, or the
        revisit re-runs the pass, which writes again and schedules the next revisit (a 5-minute write loop).
        """
        if self._revisit_cancel:
            self._revisit_cancel()
            self._revisit_cancel = None
        _LOGGER.debug("apply_classification: revisit canceled — 30-min cycle handles re-evaluation")

    def _blower_session_holds_hvac_off(self) -> bool:
        """A thermostat-blower ventilation session is running with a monitored window open (Issue #1142 D7).

        The condition under which no heat/cool band may be armed: the session is live, the fan is the thermostat
        blower, a monitored sensor is holding open, and the occupant's own thermostat change is not in force.
        """
        return bool(
            self._natural_vent_active
            and self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) == FAN_MODE_HVAC
            and self._any_monitored_sensor_holding_open()
            and not self._manual_change_protected()
        )

    def _note_applied_comfort_band(self, band: ComfortBand) -> None:
        """Issue #1541: remember the band a write just applied, for the reactive comfort check to judge against.

        The ONE place ``_last_comfort_band`` is set from a write: ``_apply_comfort_band()`` (bedtime, wake, the
        30-minute cycle, away / vacation, TOU, pre-cool) and every comfort RESTORE through
        ``_set_temperature_for_mode()`` (occupancy home, door / window close, nat-vent exit, economizer, grace
        expiry). Before, a restore left the previous band (e.g. away 62/80) in place until the next 30-minute cycle.
        """
        self._last_comfort_band = band

    async def _apply_comfort_band(
        self, band: ComfortBand, *, reason: str, mode_reason: str = "selector"
    ) -> HvacCommandResult | None:
        """Arm the thermostat with the comfort band (always single-setpoint).

        ``mode_reason`` labels the mode change for the settling guard and the Activity log (Issue #1371): the
        selector's own writes are ``"selector"``; pre-cool passes ``"pre_cool"`` so its cool command counts as
        deliberate. An outer ``_mode_change_context`` cannot do this -- the inner label here always wins.

        Issue #858: caches ``band`` on entry (before any early return below) so
        ``heat_or_cool.comfort_family_temperature_check()`` always has the most recently
        *intended* floor/ceiling to compare a live temperature tick against,
        even on a cycle where the band ultimately isn't armed (e.g. a
        door/window pause) — the reactive check only needs "is this tick a
        plausible breach worth re-evaluating", not proof the band was actually
        armed last cycle.

        Reads live thermostat capabilities and emits ONE ``set_temperature`` call with
        ``hvac_mode`` included so the thermostat is in the right mode and HA deduplication
        is bypassed:
        - ``active="ceiling"``, cool-capable → ``set_temperature`` with ``hvac_mode="cool"``
          and ``temperature=band.ceiling``.
        - ``active="floor"``, heat-capable → ``set_temperature`` with ``hvac_mode="heat"``
          and ``temperature=band.floor``.
        - device cannot serve the active edge or state unavailable → log and return (defensive
          no-op).

        Emits ``comfort_band_applied`` event so the harness/scenarios can assert on band decisions.

        Issue #629: structural choke-point guard, mirroring the WHF/AC mutex guard in
        ``_set_hvac_mode()`` (Issue #392 Fix 1b) — enforced here, at the single write point
        all comfort-band callers funnel through, rather than by convention at each of the
        7 call sites. Upstream flag bookkeeping (``_paused_by_door``, set by
        ``_sync_paused_by_door_with_live_sensors()``) is supposed to stop this call from ever
        being reached while a monitored window is open, but that bookkeeping can lag or be
        exempted (``_is_within_planned_window_period()``) in ways that leave this the last line
        of defense. Confirmed production incident: a routine band re-affirmation right after
        nat-vent released ownership silently commanded ``cool`` mode through windows that had
        been open for over an hour.

        Exempt while nat-vent/WHF genuinely owns HVAC (``_natural_vent_active``/
        ``fan_owner.owns_hvac()``) — ``decide_scheduled_band_gate()`` checks occupancy *before*
        nat-vent (Issue #498), so ``handle_occupancy_away()``/``handle_occupancy_vacation()``
        legitimately arm a (usually wide, inert) setback band while an active nat-vent session
        continues to own the real HVAC behavior; nat-vent's own exit logic decides when to stop,
        independent of this choke-point. This guard exists for the case nat-vent/WHF does
        *not* own HVAC yet the window is still open.
        """
        # Issue #1545: while a fireplace burns and someone is home, every band write holds heating at the Away range
        # (the one choke point all writers funnel through: the 30-minute cycle, bedtime, wake-up, restores). Issue
        # #1892: only with the zone's heat-hold option on; off, only the ceiling widens (cooling waits).
        if self.fireplace_burning_with_someone_home() is True:
            band = self._fireplace_band(band, getattr(self, "_current_classification", None))
        # Issue #1983: the single write point keeps every band (pre-cool and fireplace ones included) inside the
        # occupant's lowest / highest safe temperatures; a no-op when they are not set.
        _clamped = clamp_band_to_safety(band, self.config)
        if _clamped is not band:
            _LOGGER.debug(
                "_apply_comfort_band: band %.1f-%.1f F kept inside the safe temperatures -> %.1f-%.1f F",
                band.floor,
                band.ceiling,
                _clamped.floor,
                _clamped.ceiling,
            )
            band = _clamped
        self._note_applied_comfort_band(band)
        if (
            decide_open_sensor_hold(
                natural_vent_active=self._natural_vent_active,
                whf_owns_hvac=self.fan_owner.owns_hvac(),
                any_sensor_settled_open=self._any_monitored_sensor_settled_open(),
            )
            and self._dashboard_resume_holds_open_window()
        ):
            # Issue #1314: the occupant's dashboard Resume is a recognised manual action -- rule 3 lets it run HVAC
            # with the window open until its grace expires (then the grace-expiry re-pause applies).
            _LOGGER.info(
                "_apply_comfort_band: door/window open but the occupant's dashboard Resume holds it -- arming %s",
                band.active,
            )
        elif decide_open_sensor_hold(
            natural_vent_active=self._natural_vent_active,
            whf_owns_hvac=self.fan_owner.owns_hvac(),
            any_sensor_settled_open=self._any_monitored_sensor_settled_open(),
        ):
            _LOGGER.warning(
                "_apply_comfort_band: monitored door/window open — refusing to arm active mode "
                "(would have been %s), pausing instead",
                band.active,
            )
            await self._pause_for_door_window(
                entity_label="monitored door/window",
                reason=_R("reason_door_window_arm_time"),
                notify_message=i18n.Msg("notify.door_window_paused"),
                notify_type="door_window_pause",
                quiet=self._fan_session_about_to_take_over(caller="_apply_comfort_band"),
            )
            self._last_band_write = ComfortModeWrite(held_reason="window_open")
            return None  # paused instead of armed: no write attempted

        # Issue #1142 D7 (owner decision): while a blower session ventilates through an open window NEITHER heat nor
        # AC runs -- no exception for a setback band that merely sits above/below the comfort band (an AC armed at the
        # 80F away ceiling still runs on a hot afternoon). Every writer that reaches this choke point (the 30-minute
        # cycle's away/vacation redirect, bedtime, wake-up, TOU) therefore keeps the thermostat Off; the setback /
        # comfort band lands when the window closes or the session ends with the windows closed (the exit restore
        # goes through ``_set_temperature_for_mode`` -> here, with ``_natural_vent_active`` already cleared).
        if self._blower_session_holds_hvac_off():
            _LOGGER.info(
                "_apply_comfort_band: blower ventilation with a window open — %s band not armed, thermostat held Off "
                "(%s)",
                band.active,
                reason,
            )
            await self._apply_nat_vent_hvac_state()
            self._last_band_write = ComfortModeWrite(held_reason="blower_hold")
            return None

        # Issue #1699: the effective capabilities on THIS band (a locked side is masked, exactly as for a heat-only
        # or cool-only thermostat); the selector below reads the same answer.
        caps = self._effective_capabilities(floor=band.floor, ceiling=band.ceiling)

        # Issue #827: the comfort-family FSM may override the day's active edge —
        # e.g. a cool-classified day whose comfort floor now needs active defense
        # (or the reverse, a heat-classified day whose ceiling needs it). See
        # resolve_comfort_family_via_fsm()'s own docstring for the full contract.
        # floor/ceiling are the already-resolved, aggressive-savings-adjusted band
        # edges — the FSM's against-grain deadband is measured from these, not raw
        # comfort_heat/comfort_cool (Design §1).
        _day_mode = self._band_day_mode(band)
        _resolved_mode = self.heat_or_cool.resolve_comfort_family_via_fsm(
            _day_mode, floor=band.floor, ceiling=band.ceiling, now=dt_util.now()
        )
        _effective_active = {"cool": "ceiling", "heat": "floor"}.get(_resolved_mode, band.active)

        if _effective_active == "ceiling" and caps.supports_cool:
            with self._mode_change_context(mode_reason, band=band):
                _write_result = await self._set_temperature(band.ceiling, reason=reason, mode="cool")
            _cmd_shape = "cool"
            _target = band.ceiling
            # Issue #827: resolve_comfort_family_via_fsm() above already armed
            # the comfort family for this cycle (via arm_comfort_family()) —
            # no separate call needed here. (Pre-#827, this branch called
            # arm_comfort_family() directly; that responsibility now lives entirely
            # in the FSM wiring, since this call site has no target_override bypass
            # to preserve, unlike _set_temperature_for_mode()'s two equivalent
            # branches below.)
        elif _effective_active == "floor" and caps.supports_heat:
            with self._mode_change_context(mode_reason, band=band):
                _write_result = await self._set_temperature(band.floor, reason=reason, mode="heat")
            _cmd_shape = "heat"
            _target = band.floor
        else:
            # The thermostat advertises no mode that can defend the active edge (e.g. a heat-only
            # unit on a warm day, or an unavailable entity). Surface this at INFO in real operation
            # so a silently-unarmed home is observable; stay quiet in dry-run.
            _log = _LOGGER.debug if self.dry_run else _LOGGER.info
            _log(
                "_apply_comfort_band: no capable mode for active=%r (modes=%s) — band not armed this cycle",
                _effective_active,
                list(caps.modes),
            )
            _off = await self._off_when_zone_has_neither_family(reason=reason, mode_reason=mode_reason, band=band)
            self._last_band_write = ComfortModeWrite(
                result=_off, family="off" if _off is not None else None, held_reason="no_capable_mode"
            )
            return _off

        self._last_band_write = self._mode_write_record(_write_result, _cmd_shape, _target)
        # Issue #1417: a deliberate band write (the overnight pre-cool and its 30-minute re-assert) is a "ran" record
        # for its side even in the mode already armed; selector writes are not deliberate and record nothing.
        self.heat_or_cool.note_deliberate_command(_cmd_shape, mode_reason, result=_write_result)
        if self._occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION) and hvac_outcome_label(_write_result) == "sent":
            self._away_setback_sent = True  # Issue #1425: the thermostat now holds an away/vacation band

        # Issue #444, revised by Issue #591/#590 Finding D: _set_temperature() above is always
        # called (unconditional thermostat re-assertion) — only the human-facing ANNOUNCEMENT
        # is deduped here, via the shared _recent_duplicate() helper. Permanent
        # (content-keyed, no fixed window) rather than #444's original 10-minute window — a
        # real 11-minute production gap (an uncancelled revisit timer armed by a
        # non-apply_classification() _apply_comfort_band() caller) slipped past that window
        # and re-announced an identical band. Owner-confirmed decision (#590 Finding D): no
        # periodic re-announcement heartbeat — the visible confirmation is silent after the
        # first announcement until the band actually changes; the underlying thermostat
        # command is unaffected and still fires every cycle.
        # Issue #1049 (change 5): the announcement states what actually happened to the write
        # (sent / blocked / dry_run / failed / superseded) and is part of the dedupe signature, so
        # a failed arm followed by a successful one is announced separately. The log never says
        # "applied" for a write that was not sent.
        _outcome = hvac_outcome_label(_write_result)
        # Name the edge the thermostat was actually armed with when the comfort-family FSM
        # overrode the band's own active edge (band.reason describes the band, not the override).
        _band_reason = (
            band.reason
            if _effective_active == band.active
            else _R(
                "reason_band_edge_used",
                band=_nest(band.reason),
                edge=edge_w(str(_effective_active)),
                shape=str(_cmd_shape),
                target=self._tp(_target, 0),
            )
        )
        _signature = (band.active, _cmd_shape, round(_target, 2), _outcome)
        if self._recent_duplicate("comfort_band_applied", _signature):
            _LOGGER.debug(
                "comfort_band_applied event suppressed — identical band (%s %.1f°F, %s) already announced",
                _cmd_shape,
                _target,
                _outcome,
            )
            return _write_result

        if self._emit_event_callback:
            self._emit_event_callback(
                "comfort_band_applied",
                {
                    "floor": band.floor,
                    "ceiling": band.ceiling,
                    "active": _effective_active,
                    "mode": _cmd_shape,
                    "reason": _band_reason,
                    "outcome": _outcome,
                    "indoor_f": self._get_indoor_temp_f(),
                },
            )
        return _write_result

    async def _off_when_zone_has_neither_family(
        self, *, reason: str, mode_reason: str, band: ComfortBand
    ) -> HvacCommandResult | None:
        """Issue #1699: the zone can run neither heat nor cool now -- leave the thermostat Off, not in the locked mode.

        Occupant: cool-only equipment plus a cool lockout (or season Cool only plus a cool lockout) must not keep the
        AC running because the band could not be armed. Only when the live mode is one the zone cannot use now (a
        heat / cool / band mode); Off is never gated. Returns the Off write's result, or None when nothing was sent.
        """
        zone = self._zone_capability()
        if not zone.none_available:
            return None
        state = self.hass.states.get(self.climate_entity)
        live = getattr(state, "state", None)
        # Issue #1985: a thermostat set to completely off is turned off from every mode (also fan only or dry)
        from_any = self.climate_entity in self.full_off_now() and live not in (None, "off", "unavailable", "unknown")
        if not isinstance(live, str) or (
            not from_any and (live not in ("heat", "cool", *zc.BAND_MODES) or zone.mode_allowed(live))
        ):
            return None
        _LOGGER.info(
            "Zone can run neither heat nor cool now — thermostat %s -> off (heat=%s cool=%s) zone=%s",
            live,
            zone.heat.reason,
            zone.cool.reason,
            self.climate_entity,
        )
        with self._mode_change_context(mode_reason, band=band):
            return await self._set_hvac_mode("off", reason=_R("reason_zone_no_capable_mode", mode=mode_w(live)))

    def _log_whf_write_blocked(self, reason: str) -> None:
        """Log the routine WHF/AC mode-ownership handoff at INFO (Issue #874).

        This guard fires on every expected mode handoff to the whole-house fan — not
        an anomaly — so it no longer warrants WARNING (see docs/06-LOGGING-GUIDELINES.md's
        narrowed guard-block rule). Single helper consolidates the two identical inline
        call sites in ``_set_hvac_mode()`` and ``_set_temperature()``.
        """
        _LOGGER.info(
            "HVAC write blocked — whole-house fan owns thermostat (zone=%s, %s)",
            self.climate_entity,
            reason,
        )

    async def _call_climate(self, service: str, data: dict[str, Any], label: str) -> ClimateCallResult:
        """Await one ``climate.<service>`` call and classify the outcome (Issue #1049).

        Modelled on ``fan_owner._call_fan_service_with_context``. The call is ``blocking=True`` so a
        rejection actually reaches us (non-blocking calls swallow the integration's error --
        Sensi/ecobee behaviour behind #1048), but the wait is non-cancelling:
        ``wait_for(shield(task))`` times out *without* cancelling the in-flight service call,
        so a slow cloud thermostat is reported as ``TIMEOUT`` (state unknown) rather than being
        torn down mid-command or mislabelled a failure. HA parameter-validation errors
        (``REJECTED``: out-of-range setpoint, mode not offered) are classified apart from real
        failures so callers can skip them quietly. ``label`` is the caller's log prefix (it
        keeps the ``HVAC command failed`` / ``Temperature command failed`` ERROR wording and
        the entity id that existing tests and log searches rely on).
        """
        if _refuse_if_shut_down(self, f"call climate.{service}"):
            # REJECTED stops every caller (no verify, retry or nudge follow-up). Not every caller is
            # silent on it -- ``_set_hvac_mode``/``_ensure_hvac_mode_for_write`` note a rejection
            # (``hvac_mode_not_applied``); for a shut-down instance that is harmless because its
            # event callback is detached on unload. Observe-only uses the distinct DRY_RUN below.
            return ClimateCallResult(ClimateCallOutcome.REJECTED)
        if self.dry_run is True:
            # Issue #1108 choke-point backstop: the outer gates (_set_hvac_mode/_set_temperature,
            # _retry_callback) normally return first; this catches any path that bypasses them.
            _LOGGER.info("[DRY RUN] Would call climate.%s %s role=%s", service, data, self.role)
            return ClimateCallResult(ClimateCallOutcome.DRY_RUN)
        # Issue #1109: carries a recorded CA Context (diagnostic only), like fan commands.
        _ctx = Context()
        task = asyncio.ensure_future(
            self._call_service_with_context("climate", service, data, kind="climate", blocking=True, context=_ctx)
        )
        try:
            await asyncio.wait_for(asyncio.shield(task), CLIMATE_CALL_TIMEOUT_S)
        except TimeoutError:
            self._settle_own_setpoint_write(_ctx.id, sent=True)  # state unknown: keep remembering it
            # The shielded call keeps running; make sure a late exception is retrieved.
            task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            _LOGGER.warning(
                "%s: no answer from thermostat within %ds -- state unknown, not treating as failed (service=%s)",
                label,
                CLIMATE_CALL_TIMEOUT_S,
                service,
            )
            return ClimateCallResult(ClimateCallOutcome.TIMEOUT)
        except Exception as err:
            self._settle_own_setpoint_write(_ctx.id, sent=False)  # never reached the thermostat: nothing will echo
            if is_climate_validation_error(err):
                _LOGGER.warning(
                    "%s: rejected by Home Assistant validation, skipped (service=%s): %s", label, service, err
                )
                return ClimateCallResult(ClimateCallOutcome.REJECTED, err)
            _LOGGER.error("%s: %s", label, err)
            return ClimateCallResult(ClimateCallOutcome.FAILED, err)
        self._settle_own_setpoint_write(_ctx.id, sent=True)
        return ClimateCallResult(ClimateCallOutcome.OK)

    @contextlib.contextmanager
    def _mode_change_context(self, reason: str, *, band: ComfortBand | None = None) -> Iterator[None]:
        """Issue #1066: label the commanded-mode changes made inside the block (ring buffer).

        Issue #1120: ``band`` is the comfort band ``_apply_comfort_band()`` has just armed for the
        write inside the block (pre-cool's lowered ceiling, nat-vent AC assist's full band...); the
        ring-buffer row quotes it instead of the clock-resolved band. Every other writer (pause,
        restore, ODE guard, TOU, nat-vent...) passes none, and a nested block resets it, so a row is
        only ever stamped with a band armed for THAT write.
        """
        prior = getattr(self, "_mode_change_reason", "other")
        prior_band = getattr(self, "_mode_change_band", None)
        self._mode_change_reason = reason
        self._mode_change_band = band
        try:
            yield
        finally:
            self._mode_change_reason = prior
            self._mode_change_band = prior_band

    def _ca_commanded_mode(self) -> str | None:
        """The mode Climate Advisor itself last commanded (None: never). The one read of it (Issue #1209)."""
        return getattr(self, "_last_commanded_hvac_mode", None)

    def _remember_own_mode_write(self, mode: str) -> None:
        """Remember a mode write for the echo window (Issue #1246); pruned like the setpoint memory."""
        now = dt_util.now()
        try:
            kept = prune_own_writes(getattr(self, "_own_mode_writes", []), now)
            self._own_mode_writes = list(prune_own_writes([*kept, OwnModeWrite(mode, now)], now))
        except TypeError:  # naive/aware (or stubbed) clock mix: drop the old entries, never fail the command
            self._own_mode_writes = [OwnModeWrite(mode, now)]

    def _forget_own_mode_write(self, mode: str, *, count: int = 1) -> None:
        """Drop the newest ``count`` remembered writes of ``mode``: the call failed, so nothing will echo (Issue #1246).

        Mirrors ``_settle_own_setpoint_write(sent=False)``. ``_set_temperature`` records its mode a second time via
        ``_ensure_hvac_mode_for_write``, so a failed switch there forgets both entries of that call.
        """
        writes = list(getattr(self, "_own_mode_writes", None) or [])
        left = count
        for i in range(len(writes) - 1, -1, -1):
            if left and writes[i].mode == mode:
                del writes[i]
                left -= 1
        self._own_mode_writes = writes

    def recognise_own_mode_echo(self, observed_mode: str) -> bool:
        """True when this thermostat mode change is one of CA's own recent mode writes coming back (Issue #1246).

        Membership in the recent-write list, not equality with the last write. An echo is consumed from the memory
        (with the older writes it moved past); a mode CA did not write inside the window is left for the caller to
        judge as a possible occupant change. The one rule is ``own_write_echo.decide_mode_echo``.
        """
        writes = getattr(self, "_own_mode_writes", None)
        if not writes:
            return False
        now = dt_util.now()
        try:
            verdict = decide_mode_echo(writes=writes, observed_mode=observed_mode, now=now)
            live = prune_own_writes(writes, now)
        except TypeError:  # naive/aware (or stubbed) clock mix: no memory, so evaluate as before
            return False
        gone = set(verdict.consumed) | set(verdict.superseded)
        self._own_mode_writes = [w for w in live if w not in gone]
        if verdict.recognised:
            _LOGGER.info(
                "Mode change to %s recognised as Climate Advisor's own write echoing back: age_s=%s role=%s",
                observed_mode,
                [round(seconds_since(w.written_at, now=now)) for w in verdict.consumed],
                self.role,
            )
        return verdict.recognised

    def _record_commanded_mode(self, mode: str, reason_text: str | None = None) -> None:
        """Single writer of ``_last_commanded_hvac_mode`` (Issue #1066).

        Besides the expected-state bookkeeping, appends one capped ring-buffer entry each
        time the commanded mode CHANGES value, so the control-quality report can measure
        misarmed minutes and switch latency at minute resolution (the chart log is ~30 min).
        """
        self._route_job(mode)  # Issue #1546: the lead follows the job before anything reads "the thermostat"
        prev = getattr(self, "_last_commanded_hvac_mode", None)
        self._remember_own_mode_write(mode)
        # Issue #1073 (S3): a command that merely re-affirms the mode the thermostat is ALREADY in
        # is not a mode change and must not move the mode-change clock. A command issued moments
        # after the previous one (live state still lagging) is judged by ``prev`` alone.
        _cmd_time = getattr(self, "_last_commanded_hvac_time", None)
        try:
            _recent_cmd = (
                _cmd_time is not None
                and abs(seconds_since(_cmd_time, now=dt_util.now())) < COMFORT_RECENT_COMMAND_WINDOW_S
            )
        except TypeError:  # naive vs aware datetime mix: treat the earlier command as stale
            _recent_cmd = False
        self._last_commanded_hvac_mode = mode
        _live = self._live_hvac_state()
        # Issue #1073 (M2): "is this a real change?" is judged against the LIVE thermostat mode, not CA's own
        # last COMMAND -- an occupant who switched cool -> heat leaves ``prev`` at "cool", so a CA write of
        # "cool" after the grace ends would otherwise look like a re-affirm and never be recorded. Judge by
        # ``prev`` only when the live mode is unreadable or CA itself commanded moments ago (the entity lags).
        if _live is not None and not _recent_cmd:
            if _live == mode:
                _LOGGER.debug(
                    "Commanded HVAC mode re-affirms the live mode, not recorded as a change: zone=%s mode=%s",
                    self.climate_entity,
                    mode,
                )
                return
        elif prev == mode:
            return
        if getattr(self, "_mode_change_reason", "other") != "selector":
            # Issue #1066 (review fix 3): the mode changed WITHOUT the comfort-edge selector (TOU
            # bank, door-close restore, economizer, WHF restore, pause). ``last_resolved_family``
            # is the selector's remembered wish for the "unchanged wish" dedupe; if it were kept,
            # a genuine later selector switch back to that old family would look like an unrealised
            # repeat and emit no INFO/event/last_comfort_switch. Clear it on any non-selector
            # mode CHANGE (simpler than an age-based rule; same-mode re-assertions don't clear).
            self.heat_or_cool.forget_resolved_family()
        # The "from" side is CA's last command when it differs; when CA is reversing an occupant's change
        # (prev == mode) the thermostat was really in the live mode.
        _from = _live if (prev == mode and _live is not None) else prev
        self._append_mode_change(
            _from,
            mode,
            getattr(self, "_mode_change_reason", "other"),
            reason_text,
            armed_band=getattr(self, "_mode_change_band", None),
        )

    def _live_hvac_state(self) -> str | None:
        """The thermostat's reported HVAC mode, or None when unreadable or not a real mode (unavailable/unknown)."""
        try:
            state = self.hass.states.get(self.climate_entity)
        except Exception:  # noqa: BLE001 - bookkeeping must never break a mode write
            return None
        live = getattr(state, "state", None) if state is not None else None
        return _real_hvac_mode(live)

    def _pre_cool_band_in_force_now(self) -> ComfortBand | None:
        """The pre-cool band the thermostat is holding right now, or None (Issue #1120).

        Authoritative state for "pre-cool is in force": ``handle_pre_cool()`` records the band once its
        write is sent; every later setpoint write (``_set_temperature()``) clears it, and a restart never
        has it (in memory only). Backstop for the case no write follows: pre-cool is a night state, so it
        ends at the first wake time after it was armed -- a wake-up skipped by an override must not leave
        the night band quoted all day (the original #1120 bug).
        """
        band = self._pre_cool_band_in_force
        since = self._pre_cool_band_since
        if band is None or since is None:
            return None
        plan = sleep_plan(self.config)
        if plan is not None:  # Issue #2008
            wake_up = plan.next_wake(dt_util.as_local(since))
            return band if wake_up is None or dt_util.now() < wake_up else None
        try:
            _wp = str(schedule_time(self.config, CONF_WAKE_TIME)).split(":")
            wake = since.replace(hour=int(_wp[0]), minute=int(_wp[1]), second=0, microsecond=0)
            if wake <= since:
                wake += timedelta(days=1)
            if dt_util.now() >= wake:
                return None
        except ValueError, IndexError, TypeError:  # no usable wake time or mixed naive/aware: do not guess
            return None
        return band

    def _append_mode_change(
        self,
        prev: str | None,
        mode: str,
        reason: str,
        reason_text: str | None = None,
        *,
        armed_band: ComfortBand | None = None,
    ) -> None:
        """Append one entry to the capped mode-change ring buffer (the one mode-change clock).

        Issue #1073 (S3): shared by the commanded-mode choke point (``_record_commanded_mode``)
        and the user-initiated-change observer (``start_override_confirmation``), so every
        writer that really changes the thermostat mode lands in the same persisted list.
        """
        changes = getattr(self, "_comfort_mode_changes", None)
        if changes is None:
            changes = deque(maxlen=COMFORT_MODE_CHANGE_LOG_CAP)
            self._comfort_mode_changes = changes
        # Issue #1120: record the band in force NOW, not the last one ARMED -- a skipped wake-up or
        # bedtime (override, open window) leaves ``_last_comfort_band`` on the previous period's band.
        # ``_last_comfort_band`` is only the fallback before any classification exists.
        # The one exception: a write ``_apply_comfort_band()`` itself just armed (pre-cool's lowered
        # ceiling) quotes that band (``armed_band``) -- it is fresh by construction for this write.
        _cls = getattr(self, "_current_classification", None)
        _held_pre_cool = self._pre_cool_band_in_force_now()
        band: ComfortBand | None
        if armed_band is not None:
            band = armed_band
        elif _held_pre_cool is not None:
            # Issue #1120: the pre-cool band is what the thermostat is actually holding until something
            # supersedes it (next setpoint write, wake time) -- every row quotes it, not the clock band.
            band = _held_pre_cool
        else:
            band = self._resolved_comfort_band(_cls) if _cls is not None else getattr(self, "_last_comfort_band", None)
        try:
            indoor = self._get_indoor_temp_f()
        except Exception:  # noqa: BLE001 - bookkeeping must never break a mode write
            indoor = None
        entry = {
            "ts": dt_util.now().isoformat(),
            "from_mode": prev,
            "to_mode": mode,
            "indoor_f": indoor,
            "floor_f": band.floor if band is not None else None,
            "ceiling_f": band.ceiling if band is not None else None,
            "margin_f": self.heat_or_cool.last_selector_margin,
            "reason": reason if reason in _MODE_CHANGE_REASONS else "other",
        }
        changes.append(entry)
        _LOGGER.info(
            "%s: zone=%s from=%s to=%s indoor=%s floor=%s ceiling=%s margin=%s reason=%s",
            "User HVAC mode change recorded" if entry["reason"] == "user" else "Commanded HVAC mode changed",
            self.climate_entity,
            prev,
            mode,
            entry["indoor_f"],
            entry["floor_f"],
            entry["ceiling_f"],
            entry["margin_f"],
            entry["reason"],
        )
        self._emit_thermostat_mode_set(entry, reason_text)

    def _zone_label(self) -> str:
        """Redacted zone label for activity events: always the generic ``"thermostat"``.

        Activity records and log downloads end up in public GitHub issues and a friendly name can
        reveal personal information, so neither the entity id nor the friendly name is ever used
        (same convention as the generic "monitored door/window" labels). No hass lookup.
        """
        return "thermostat"

    def _emit_thermostat_mode_set(self, entry: dict[str, Any], reason_text: str | None = None) -> None:
        """Issue #1073 (S8b / D4): one ``thermostat_mode_set`` activity row per REAL mode change.

        Called only from ``_append_mode_change`` (a re-affirm never reaches it), so this is the
        single emission point for every writer: selector, restore, TOU, pause, nat-vent, ODE guard,
        startup and the occupant's own change. Identical repeats of (from, to, reason) inside 120 s
        are not re-announced. Never raises into the control path; no I/O (a plain callback).

        ``reason`` is a FIXED label from ``_MODE_SET_REASON_LABELS`` (``reason_text`` is accepted for call
        compatibility but never emitted: it may hold an entity id or a TOU schedule id -- Issue #1073 M1).

        ``outcome`` is always ``"requested"``: the change is recorded BEFORE the awaited climate call
        (so concurrent writes see it), so the row cannot claim the thermostat obeyed. Confirmation or
        failure is shown by ``hvac_mode_applied_recovered`` / ``hvac_command_recovered`` /
        ``hvac_mode_not_applied`` / ``hvac_write_blocked_whf_active`` (Issue #1049).
        """
        if not getattr(self, "_emit_event_callback", None):
            return
        try:
            if self._recent_duplicate(
                "thermostat_mode_set",
                (entry["from_mode"], entry["to_mode"], entry["reason"]),
                window_seconds=120,
            ):
                _LOGGER.debug(
                    "thermostat_mode_set event suppressed -- identical change inside 120 s: from=%s to=%s reason=%s",
                    entry["from_mode"],
                    entry["to_mode"],
                    entry["reason"],
                )
                return
            if self._emit_event_callback is None:  # narrows the type; the guard above already returned for None
                return
            _mode_set_code = entry["reason"] if entry["reason"] in _MODE_SET_REASON_LABELS else "other"
            self._emit_event_callback(
                "thermostat_mode_set",
                {
                    "zone": self._zone_label(),
                    "from_mode": entry["from_mode"],
                    "to_mode": entry["to_mode"],
                    "reason": _R(
                        f"mode_set_{entry['reason'] if entry['reason'] in _MODE_SET_REASON_LABELS else 'other'}"
                    ),
                    "source": entry["reason"],
                    "indoor_f": entry["indoor_f"],
                    "floor_f": entry["floor_f"],
                    "ceiling_f": entry["ceiling_f"],
                    "outcome": "requested",
                },
            )
        except Exception:  # noqa: BLE001 - observability must never break a mode write
            _LOGGER.debug("thermostat_mode_set emission failed", exc_info=True)

    @property
    def comfort_mode_changes(self) -> list[dict[str, Any]]:
        """Read-only copy of the commanded-mode change ring buffer (Issue #1066)."""
        return [dict(e) for e in getattr(self, "_comfort_mode_changes", ())]

    def _restore_comfort_mode_changes(self, raw: Any) -> None:
        """Validate and load a persisted ring buffer; garbage is dropped, never raised (Issue #1066)."""
        changes: deque[dict[str, Any]] = deque(maxlen=COMFORT_MODE_CHANGE_LOG_CAP)
        if isinstance(raw, list):
            for item in raw[-COMFORT_MODE_CHANGE_LOG_CAP:]:
                clean = _sanitize_mode_change(item)
                if clean is not None:
                    changes.append(clean)
        self._comfort_mode_changes = changes

    def _restamp_climate_command_times(self, *, temp: bool = True) -> None:
        """Refresh the CA-command timestamps after an awaited climate call (Issue #1049).

        The stamps taken *before* a call go stale while a blocking call waits for a slow cloud
        thermostat (echoes arrive ~25 s later), which would let the echo escape the 30 s
        own-command guards (coordinator echo/override checks, the bedtime recent-write skip).
        One helper keeps ``_temp_command_time``, ``_last_commanded_hvac_time`` and
        ``_hvac_command_time`` moving together. ``temp=False`` for a bare mode command, which
        has never stamped ``_temp_command_time``.
        """
        _now = dt_util.now()
        if temp:
            self._temp_command_time = _now
        self._last_commanded_hvac_time = _now
        self._hvac_command_time = _now
        if getattr(
            self, "_own_mode_writes", None
        ):  # the echo window runs from when the (slow) call returned (Issue #1246)
            self._own_mode_writes[-1] = replace(self._own_mode_writes[-1], written_at=_now)

    def _emit_engine_incident(self, incident_class: str, extra: dict[str, Any]) -> None:
        """Emit an engine-side ``incident_detected`` via the shared payload builder (Issue #1049)."""
        if not self._emit_event_callback:
            return
        # Issue #1054: report the band actually in force (sleep / setback / aggressive savings),
        # not always the flat daytime config numbers. Same resolver the restores use.
        _band_heat: float | None
        _band_cool: float | None
        if self._current_classification is not None:
            _band = self._resolved_comfort_band(self._current_classification)
            _band_heat, _band_cool = _band.floor, _band.ceiling
        else:
            _band_heat = comfort_setting(self.config, "comfort_heat", DEFAULT_COMFORT_HEAT)
            _band_cool = comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL)
        self._emit_event_callback(
            "incident_detected",
            build_incident_payload(
                incident_class,
                dt_util.now().isoformat(),
                comfort_heat=_band_heat,
                comfort_cool=_band_cool,
                occupancy_mode=getattr(self, "_occupancy_mode", None),
                extra=extra,
            ),
        )

    def _note_hvac_command_failed(
        self, mode: str, err: BaseException | None, *, setpoint_f: float | None = None
    ) -> None:
        """Announce ``hvac_command_failed`` once per failure episode (Issue #1049).

        Repeated failures (every 30-minute cycle against a dead thermostat) previously emitted
        one incident each. Episode state uses the shared ``next_fallback_episode`` transition;
        the ERROR log line is still written for every failure by ``_call_climate``.
        """
        step = next_fallback_episode("failed", self._hvac_cmd_fail_announced, self._hvac_cmd_fail_since, dt_util.now())
        self._hvac_cmd_fail_announced, self._hvac_cmd_fail_since = step.announced, step.since
        self._hvac_cmd_fail_mode = mode  # what Status/diagnostics show as "last attempted mode"
        if step.kind == "none":
            _LOGGER.debug("hvac_command_failed episode already announced -- suppressing repeat (mode=%s)", mode)
            return
        extra: dict[str, Any] = {
            "hvac_mode": mode,
            "climate_entity": self.climate_entity,
            "error": str(err),
        }
        if setpoint_f is not None:
            extra["setpoint_f"] = setpoint_f  # internal F (never the display unit)
        self._emit_engine_incident("hvac_command_failed", extra)
        self._request_status_refresh()  # episode opened: Status should not wait for the 30-min poll

    def _note_hvac_command_ok(self, mode: str) -> None:
        """Close an open ``hvac_command_failed`` episode with a recovery note (Issue #1049)."""
        if self._hvac_cmd_fail_announced is None:
            return
        step = next_fallback_episode(None, self._hvac_cmd_fail_announced, self._hvac_cmd_fail_since, dt_util.now())
        self._hvac_cmd_fail_announced, self._hvac_cmd_fail_since = step.announced, step.since
        if step.kind != "recovered":
            return
        self._hvac_cmd_fail_mode = None
        _LOGGER.info(
            "HVAC command recovered -- thermostat accepted a command again (mode=%s down=%s min)",
            mode,
            step.minutes_down,
        )
        if self._emit_event_callback:
            self._emit_event_callback(
                "hvac_command_recovered",
                {"hvac_mode": mode, "climate_entity": self.climate_entity, "minutes_down": step.minutes_down},
            )
        self._request_status_refresh()

    def _request_status_refresh(self) -> None:
        """Ask the coordinator for one refresh so Status reflects an episode open/close now (Issue #1049).

        Called exactly once per episode transition (never per check), following the
        Issue #510 precedent of pushing a state change to the card instead of waiting for
        the next 30-minute poll.
        """
        if self._request_refresh_callback:
            self._request_refresh_callback()

    def _update_write_record(self, **changes: Any) -> None:
        """Replace the frozen ``HvacWriteRecord`` with an updated copy (Issue #1049)."""
        self._hvac_write_record = replace(self._hvac_write_record, **changes)

    def _note_mode_rejected(self, mode: str, err: BaseException | None) -> None:
        """Surface an HA-validation-rejected mode command without opening a failure episode (Issue #1049).

        A mode the thermostat does not offer is a configuration fact, not an outage: it must be
        visible (one Activity Log row, windowed so a 30-minute cycle does not repeat it hourly)
        but must not start a ``hvac_command_failed`` episode or a recovery cycle.
        """
        self._update_write_record(result=HvacCommandResult.FAILED)
        if not self._emit_event_callback or self._recent_duplicate(
            "hvac_mode_not_applied", ("rejected", mode), window_seconds=3600
        ):
            return
        _state = self.hass.states.get(self.climate_entity)
        self._emit_event_callback(
            "hvac_mode_not_applied",
            {
                "kind": "rejected",
                "requested_mode": mode,
                "actual_mode": getattr(_state, "state", None),
                "climate_entity": self.climate_entity,
                "error": str(err),
            },
        )

    def _check_mode_alignment(
        self, my_seq: int, *, announce: bool, before_mode: str | None = None
    ) -> ModeAlignmentOutcome:
        """Read back whether the thermostat is in the mode last requested (Issue #1049, change 2).

        ``announce=False`` (the early 10 s check) only starts the mismatch clock -- cloud
        thermostats echo a mode change 30-120 s late, so a miss at 10 s proves nothing.
        ``announce=True`` (the >=130 s re-check) opens a once-per-episode ``hvac_mode_not_applied``
        via ``next_fallback_episode`` and closes it with ``hvac_mode_applied_recovered`` when the
        thermostat is finally in the requested mode.

        Issue #1595: ``before_mode`` is what the thermostat reported before the write. When the re-check finds it
        still there and the write is still outstanding in the #1246 mode echo memory, the write is not answered yet:
        the re-check waits for the end of the echo window instead of announcing (``_mode_echo_wait_s``).
        """
        state = self.hass.states.get(self.climate_entity)
        live = getattr(state, "state", None) if state is not None else None
        requested = self._last_commanded_hvac_mode
        outcome = decide_mode_alignment(
            current_write_seq=self._write_seq,
            check_write_seq=my_seq,
            requested_mode=requested,
            live_state=live,
            manual_override_active=bool(self._manual_override_active),
            override_confirm_pending=bool(self._override_confirm_pending),
            paused_by_door=bool(self._paused_by_door),
            whf_owns_hvac=bool(self.fan_owner.owns_hvac()),
            dry_run=bool(self.dry_run),
            command_in_progress=bool(self._hvac_command_pending or self._temp_command_pending),
            **self._setpoint_alignment_inputs(state, requested),
        )
        rec = self._hvac_write_record
        now = dt_util.now()
        if outcome in (ModeAlignmentOutcome.STALE, ModeAlignmentOutcome.NOT_APPLICABLE):
            return outcome
        if outcome is ModeAlignmentOutcome.UNREADABLE or outcome.value.startswith("excluded_"):
            self._update_write_record(apply_skip_reason=outcome.value)
            if outcome is ModeAlignmentOutcome.EXCLUDED_OVERRIDE:
                # The occupant took over: "CA requested X, thermostat is not in X" no longer
                # describes a fault, so the open episode must not linger on Status for hours.
                self._close_mode_episode_quietly("manual control began")
            return outcome
        if outcome in (ModeAlignmentOutcome.ALIGNED, ModeAlignmentOutcome.ALIGNED_VIA_SETPOINT):
            self._update_write_record(apply_skip_reason=None)
            self._auto_holds_setpoint = outcome is ModeAlignmentOutcome.ALIGNED_VIA_SETPOINT
            if self._auto_holds_setpoint:
                _LOGGER.debug(
                    "HVAC mode aligned via setpoint: requested %s, thermostat reports 'auto' and holds the setpoint "
                    "(entity=%s)",
                    requested,
                    self.climate_entity,
                )
            self._recover_mode_episode(requested)
            return outcome
        # MISALIGNED
        if announce and live == "auto":
            self._auto_holds_setpoint = False  # Issue #1756: a read in auto that does not hold -> boost allowed again
        since = rec.mismatch_since or now
        self._update_write_record(apply_skip_reason=None, mismatch_since=since)
        if not announce:
            return outcome
        wait_s = self._mode_echo_wait_s(requested, live, before_mode)
        if wait_s is not None:
            _LOGGER.info(
                "HVAC mode not answered yet: requested %s, thermostat still reports %r -- re-checking in %.0fs "
                "(echo window)",
                requested,
                live,
                wait_s,
            )
            self._schedule_mode_alignment_recheck(my_seq, delay_s=wait_s)  # judged at the window end, no second wait
            return outcome
        step = next_fallback_episode(requested, rec.episode_reason, since, now)
        self._update_write_record(episode_reason=step.announced, mismatch_since=step.since)
        if step.kind in ("fallback", "changed"):
            self._request_status_refresh()  # once per episode open
            _LOGGER.warning(
                "HVAC mode not applied — requested %s but thermostat reports %r (entity=%s). "
                "The thermostat may be ignoring mode commands.",
                requested,
                live,
                self.climate_entity,
            )
            if self._emit_event_callback:
                self._emit_event_callback(
                    "hvac_mode_not_applied",
                    {
                        "kind": "not_obeyed",
                        "requested_mode": requested,
                        "actual_mode": live,
                        "climate_entity": self.climate_entity,
                    },
                )
        return outcome

    def _setpoint_alignment_inputs(self, state: Any, requested: str | None) -> dict[str, Any]:
        """The Issue #1756 facts ``decide_mode_alignment`` needs to judge a heat-only ``auto`` by the setpoint.

        The commanded setpoint counts only when the last setpoint write was for the requested mode.
        """
        commanded = self._pending_setpoint_single if self._pending_setpoint_mode == requested else None
        return {
            "heat_only_schedule_auto": self._get_thermostat_capabilities().heat_only_schedule_auto,
            "reported_setpoint_f": read_state_temp_f(state, "temperature", self._temp_unit)
            if state is not None
            else None,
            "commanded_setpoint_f": commanded,
        }

    def live_mode_aligned_via_setpoint(self, requested: str | None = None, *, state: Any = None) -> bool:
        """True when the thermostat reports ``auto`` but holds the heat setpoint Climate Advisor sent (Issue #1756).

        The one answer for the read-back, ``reconcile_mode_episode``, the Status / diagnostics mirrors, the
        time-of-use bank (#2151) and the manual-change listener (#2155), which passes the ``state`` it is judging.
        """
        requested = requested or self._last_commanded_hvac_mode
        if state is None:
            state = self.hass.states.get(self.climate_entity)
        live = getattr(state, "state", None) if state is not None else None
        return aligned_via_setpoint(
            requested_mode=requested, live_state=live, **self._setpoint_alignment_inputs(state, requested)
        )

    def _recover_mode_episode(self, requested: str | None) -> None:
        """Close an open mode-not-applied episode because the thermostat IS in the requested mode.

        Honest wording: the recovery event only ever claims what is true -- the thermostat now
        reports the requested mode (whether CA's command finally took or the occupant set it).
        """
        rec = self._hvac_write_record
        step = next_fallback_episode(None, rec.episode_reason, rec.mismatch_since, dt_util.now())
        self._update_write_record(mismatch_since=None, episode_reason=step.announced)
        if step.kind != "recovered":
            return
        _LOGGER.info(
            "HVAC mode now applied — thermostat is in %s (was not following for %s min)",
            requested,
            step.minutes_down,
        )
        if self._emit_event_callback:
            self._emit_event_callback(
                "hvac_mode_applied_recovered",
                {
                    "requested_mode": requested,
                    "climate_entity": self.climate_entity,
                    "minutes_down": step.minutes_down,
                },
            )
        self._request_status_refresh()  # once per episode close

    def _close_mode_episode_quietly(self, why: str) -> None:
        """End an open episode WITHOUT claiming the thermostat obeyed (ownership passed to the occupant).

        No recovery event: "the thermostat is now in the requested mode" would be false. The
        Activity Log row stays as history; the Status warning clears and an INFO line records why.
        """
        rec = self._hvac_write_record
        if rec.episode_reason is None:
            return
        _LOGGER.info("HVAC mode-not-applied episode closed (%s) — requested=%s", why, rec.episode_reason)
        self._update_write_record(mismatch_since=None, episode_reason=None)
        self._request_status_refresh()

    def reconcile_mode_episode(self) -> None:
        """Close an open mode episode that no longer describes reality (Issue #1049).

        Called by the coordinator each update cycle. Two cases the scheduled read-back cannot
        see on its own: the occupant took manual control (quiet close), and the thermostat is
        already in the requested mode because the occupant (or the device, late) set it
        (recovery -- it is true).
        """
        rec = self._hvac_write_record
        if rec.episode_reason is None:
            return
        if self._manual_change_protected():
            self._close_mode_episode_quietly("manual control")
            return
        state = self.hass.states.get(self.climate_entity)
        live = getattr(state, "state", None) if state is not None else None
        requested = self._last_commanded_hvac_mode
        if isinstance(live, str) and requested and live == requested:
            self._recover_mode_episode(requested)
        elif self.live_mode_aligned_via_setpoint(requested):
            self._auto_holds_setpoint = True  # Issue #1756: the same "holds the setpoint in auto" as the read-back
            self._recover_mode_episode(requested)

    def _rearm_timer(self, slot: str, delay: float, fn: Any) -> None:
        """Arm ``async_call_later`` into cancel slot ``slot``, cancelling the handle already in it (Issue #1135).

        Overwriting a live handle orphans its timer: ``cleanup()`` cancels only the slot's latest handle,
        so a settings save or zone reload left a ghost timer that woke on a dead engine. The setpoint
        check/retry and the post-fan setpoint verifies re-arm through here.
        """
        previous = getattr(self, slot, None)
        if previous:
            previous()
        setattr(self, slot, _call_later(self, delay, fn))

    def _schedule_mode_alignment_recheck(
        self, my_seq: int, *, before_mode: str | None = None, delay_s: float = MODE_ALIGNMENT_RECHECK_S
    ) -> None:
        """Schedule the >=130 s read-back mode check in its own cancel slot (Issue #1049).

        ``before_mode``: the thermostat's mode before the write, so the re-check can tell an unanswered write from a
        refused one (Issue #1595); ``delay_s``: the re-check of an unanswered write lands at the echo window end.
        """
        if self._mode_align_recheck_cancel:
            self._mode_align_recheck_cancel()
            self._mode_align_recheck_cancel = None

        @callback
        def _recheck(_now: Any) -> None:
            self._mode_align_recheck_cancel = None
            self._check_mode_alignment(my_seq, announce=True, before_mode=before_mode)

        self._mode_align_recheck_cancel = _call_later(self, delay_s, _recheck)

    def _mode_echo_wait_s(self, requested: str | None, live: object, before_mode: str | None) -> float | None:
        """Seconds until the echo window of an UNANSWERED mode write ends, or None (the re-check may announce now).

        The mode twin of ``_setpoint_echo_wait_s`` (Issue #1595): unanswered = the thermostat still reports the mode it
        had before the write (``before_mode``) and a write of ``requested`` is still outstanding in the #1246 mode echo
        memory (``own_write_echo.outstanding_own_mode_write``; an arrived echo is consumed). A thermostat that reports
        any other mode answered, so it is never waited for. Never raises: a bookkeeping problem means "judge now".
        """
        if not requested or before_mode is None or live != before_mode or live == requested:
            return None
        writes = getattr(self, "_own_mode_writes", None)
        if not writes:
            return None
        now = dt_util.now()
        try:
            write = outstanding_own_mode_write(writes, mode=requested, now=now)
            return None if write is None else echo_window_wait_s(write, now)
        except TypeError:  # naive/aware (or stubbed) clock mix: judge now, as before
            return None

    async def _set_hvac_mode(self, mode: str, *, reason: str | i18n.Msg) -> HvacCommandResult:
        """Set the thermostat HVAC mode and report what happened (Issue #1049)."""
        reason = msg_text(reason)  # Issue #1341: a Msg reason becomes its English text plus the message
        # Issue #392 Fix 1b: structural choke-point guard — WHF/AC mutual exclusion is
        # enforced here rather than by convention at every one of the ~13 call sites.
        if mode != "off" and self.fan_owner.owns_hvac():
            self._log_whf_write_blocked(reason)
            # Issue #591: WINDOWED (not permanent) dedup. Permanent content-keyed dedup was
            # tried first and reverted — it silently swallowed the second, semantically
            # distinct guard firing at wake-up in golden/pending scenario
            # wakeup_preserves_whf_manual_override, since each occurrence (bedtime, then
            # wake-up, hours apart) is its own decision point, not noise. But leaving this
            # site completely unguarded reopens the literal #584 bug shape — an overlapping
            # trigger pair (e.g. startup coalesce + its own follow-on refresh) firing this
            # SAME guard seconds apart. A short window catches that accidental near-duplicate
            # with wide margin below the hours-apart gaps real decision points have.
            _whf_block_sig = (mode,)
            if self._emit_event_callback and not self._recent_duplicate(
                "hvac_write_blocked_whf_active", _whf_block_sig, window_seconds=600
            ):
                self._emit_event_callback(
                    "hvac_write_blocked_whf_active",
                    {"attempted_mode": mode, "reason": reason},
                )
            return HvacCommandResult.WHF_BLOCKED
        if self.dry_run is not True and self._refuse_capability_blocked(mode, reason):
            # Issue #1699: before any stamp, verify or retry. Observe-only answers DRY_RUN first (below), so the
            # "nothing was sent" checks that read DRY_RUN (#1300 / #1306) keep working there.
            return HvacCommandResult.CAPABILITY_BLOCKED
        if _refuse_if_shut_down(self, f"set HVAC mode {mode}"):
            return HvacCommandResult.FAILED  # before _write_seq / _note_* / verify / retry
        if self.dry_run:
            _LOGGER.info("[DRY RUN] Would set HVAC mode to %s — %s role=%s", mode, reason, self.role)
            return HvacCommandResult.DRY_RUN
        # Issue #1049: a real mode command supersedes any pending verify/retry/nudge closure
        # (bumping the shared write sequence makes them stale) -- otherwise a retry scheduled
        # before a door/window pause or an Off would turn heat back on through the open window.
        self._write_seq += 1
        _mode_seq = self._write_seq
        self._hvac_command_pending = True
        self._hvac_command_time = dt_util.now()
        self._record_commanded_mode(mode, reason)
        self._last_commanded_hvac_time = dt_util.now()
        _cs_reaffirm = self.hass.states.get(self.climate_entity)
        _mode_before = getattr(_cs_reaffirm, "state", None)  # Issue #1595: what the thermostat showed before this write
        if _cs_reaffirm and _cs_reaffirm.state == mode:
            _LOGGER.debug("_set_hvac_mode: thermostat already %r — re-affirming", mode)
        try:
            _call = await self._call_climate(
                "set_hvac_mode",
                {"entity_id": self.climate_entity, "hvac_mode": mode},
                f"HVAC command failed — mode={mode} entity={self.climate_entity}",
            )
            self._restamp_climate_command_times(temp=False)
            if _call.outcome is ClimateCallOutcome.DRY_RUN:
                return HvacCommandResult.DRY_RUN  # Issue #1108: nothing sent -- stop, no note
            if _call.outcome is ClimateCallOutcome.REJECTED:
                self._mode_switch_marker = None
                self._forget_own_mode_write(mode)  # never reached the thermostat: nothing will echo
                self._note_mode_rejected(mode, _call.error)
                return HvacCommandResult.FAILED
            if _call.outcome is ClimateCallOutcome.FAILED:
                self._mode_switch_marker = None
                self._forget_own_mode_write(mode)
                self._update_write_record(result=HvacCommandResult.FAILED)
                # Issue #805: this is the single write point for hvac_mode (Fix 1b) -- an
                # invalid/removed climate_entity must not raise uncaught here (it would abort
                # the whole coordinator update cycle). The entity-health sweep tells the user
                # the thermostat is gone; this path only makes sure the failure is contained
                # and announced once per episode (Issue #1049).
                self._note_hvac_command_failed(mode, _call.error)
                return HvacCommandResult.FAILED
            if _call.outcome is ClimateCallOutcome.OK:
                self._note_hvac_command_ok(mode)
            self._mode_switch_marker = (mode, dt_util.now())
            self._update_write_record(result=HvacCommandResult.EXECUTED if _call.ok else HvacCommandResult.UNCONFIRMED)
            # Read back later (Off direction included): did the thermostat actually take it?
            self._schedule_mode_alignment_recheck(_mode_seq, before_mode=_mode_before)
            _LOGGER.info("Set HVAC mode to %s — %s role=%s", mode, reason, self.role)
            self._record_action(_R("action_set_hvac", mode=mode_w(str(mode))), reason)
            # When taking HVAC offline, assert fan_mode=auto to clear any post-heat
            # blowdown state. Skip if nat-vent is active — clobbering fan_mode=on
            # while nat-vent is running silently stops cooling (Issue #134).
            # Issue #931 note: _natural_vent_active can now read True for slightly
            # longer than before (it only clears once a rate-limited exit's deactivate
            # command actually executes, not the instant the exit is decided) — this
            # guard is unaffected either way, since fan_owner.deactivate() unconditionally
            # re-commands fan_mode=auto itself once the real command does go through.
            # Issue #1180: not while the OCCUPANT has the thermostat blower on for circulation --
            # turning the heating/cooling off must not stop the fan they asked for.
            # Issue #1705 (mirror of #134): nor while an economizer session runs the blower -- a door/window pause
            # landing after window cooling started would stop its fan with nothing telling the economizer.
            if mode == "off" and not self._natural_vent_active and not self.window_cooling.session_active:
                _fan_cfg = self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
                if _fan_cfg in (FAN_MODE_HVAC, FAN_MODE_BOTH) and self.fan_owner.occupant_blower_override_active():
                    _LOGGER.info(
                        "Fan auto-assert skipped with hvac_mode=off: occupant thermostat-blower override active"
                        " since %s (fan_mode=%s) — leaving the blower running — %s",
                        self.fan_owner.override_time,
                        _fan_cfg,
                        reason,
                    )
                elif (
                    _fan_cfg in (FAN_MODE_HVAC, FAN_MODE_BOTH)
                    and self.fan_owner.ca_circulation_owns_blower()
                    and (
                        (self.fan_owner.hvac_fan_session_thermostat() if self.fan_owner.active else self.climate_entity)
                        == self._fireplace_blower_thermostat()
                    )
                ):
                    # Issue #1545: the blower spreads the fire's heat; turning the job off must not stop it (Issue
                    # #1587: nor a blower balancing test or run, on the same forced-air thermostat)
                    _LOGGER.info(
                        "Fan auto-assert skipped with hvac_mode=off: the blower circulates the fireplace's heat — %s",
                        reason,
                    )
                elif _fan_cfg in (FAN_MODE_HVAC, FAN_MODE_BOTH):
                    # Stamp fan_owner.command_time BEFORE the service call so the race guard
                    # suppresses the cloud-thermostat echo that arrives >30 s later
                    # (Issue #277 Fix A1).
                    self.fan_owner.note_blower_command()
                    # Issue #1546: a running session's blower (the thermostat that got the on); with no session, the
                    # thermostat being turned off, as before: a blower on another thermostat is not Climate Advisor's
                    _off_target = (
                        self.fan_owner.hvac_fan_session_thermostat() if self.fan_owner.active else self.climate_entity
                    )
                    _cs_off = self.hass.states.get(_off_target)
                    _fan_modes_off = list(_cs_off.attributes.get("fan_modes") or []) if _cs_off else []
                    _off_value = resolve_fan_mode_command(
                        _fan_modes_off, "off", profile=self._fan_profile_for(_off_target)
                    )
                    if _off_value is None:
                        _LOGGER.debug(
                            "No safe off/auto fan_mode found in entity's fan_modes=%s — skipping assert",
                            _fan_modes_off,
                        )
                    else:
                        try:
                            await self.fan_owner.send_hvac_fan_mode(_off_target, _off_value)
                            _LOGGER.debug("Asserted fan_mode=%s alongside hvac_mode=off", _off_value)
                        except Exception:
                            _LOGGER.debug("Could not assert fan_mode=%s — non-critical", _off_value, exc_info=True)
        finally:
            self._hvac_command_pending = False
        return HvacCommandResult.EXECUTED if _call.ok else HvacCommandResult.UNCONFIRMED

    def _mode_switch_marker_recent(self, mode: str) -> bool:
        """True when a successful mode command to ``mode`` went out within the dedupe window."""
        marker = self._mode_switch_marker
        if marker is None or marker[0] != mode:
            return False
        try:
            return seconds_since(marker[1], now=dt_util.now()) < MODE_SWITCH_DEDUPE_SECONDS
        except TypeError:
            return False

    async def _ensure_hvac_mode_for_write(self, mode: str, my_seq: int) -> bool:
        """Switch the thermostat to ``mode`` before a heat/cool setpoint write (Issue #1049).

        Sensi/ecobee ignore the ``hvac_mode`` kwarg of ``climate.set_temperature`` (#1048), so a
        write into the wrong mode leaves the thermostat Off/wrong while the log says "applied".
        Returns True when the caller should go on to write the setpoint, False when it must
        stop (mode command failed/rejected, or a newer write superseded this one while the mode
        command was in flight). Adds no pause/override/window guard: it only makes the mode that
        the write was already asking for actually take effect. Shared by ``_set_temperature``
        and the nudge/retry path (which deliberately does not go through ``_set_temperature``).
        """
        if self.dry_run is not True and self._refuse_capability_blocked(mode, "mode switch before setpoint write"):
            # Issue #1699: a setpoint write (or a nudge) for a family the zone cannot use now goes no further.
            self._last_mode_switch_result = HvacCommandResult.CAPABILITY_BLOCKED
            return False
        state = self.hass.states.get(self.climate_entity)
        live = getattr(state, "state", None) if state is not None else None
        if not decide_explicit_mode_switch(
            commanded_mode=mode,
            live_state=live,
            advertised_modes=self._get_thermostat_capabilities().modes,
            recent_switch_to_mode=self._mode_switch_marker_recent(mode),
            auto_holds_setpoint=self._auto_holds_setpoint,
        ):
            return True
        if self.dry_run is True:
            # Issue #1108 (J1): observe-only -- stop BEFORE the commanded-mode stamps below, so no
            # mode-change ring-buffer entry or ``hvac_mode_not_applied`` line is written for a
            # mode switch that is never sent.
            _LOGGER.info(
                "[DRY RUN] Would switch HVAC mode before setpoint write — %s -> %s role=%s", live, mode, self.role
            )
            return False
        _LOGGER.info("Switching HVAC mode before setpoint write — %s -> %s entity=%s", live, mode, self.climate_entity)
        # Stamp BEFORE the awaited call so the echo of our own mode change is never read as a
        # manual change (same contract as _set_hvac_mode).
        self._hvac_command_pending = True
        self._record_commanded_mode(mode)
        self._restamp_climate_command_times()
        try:
            _call = await self._call_climate(
                "set_hvac_mode",
                {"entity_id": self.climate_entity, "hvac_mode": mode},
                f"HVAC command failed — mode={mode} entity={self.climate_entity}",
            )
        finally:
            self._hvac_command_pending = False
        self._restamp_climate_command_times()
        if _call.outcome is ClimateCallOutcome.DRY_RUN:
            return False  # Issue #1108: nothing sent -- stop the write, no note
        if _call.outcome is ClimateCallOutcome.FAILED:
            self._mode_switch_marker = None
            self._forget_own_mode_write(mode)
            self._last_mode_switch_result = HvacCommandResult.FAILED
            self._update_write_record(result=HvacCommandResult.FAILED)
            self._note_hvac_command_failed(mode, _call.error)
            return False
        if _call.outcome is ClimateCallOutcome.REJECTED:
            self._mode_switch_marker = None
            self._forget_own_mode_write(mode)
            self._last_mode_switch_result = HvacCommandResult.FAILED
            self._note_mode_rejected(mode, _call.error)
            return False
        if _call.outcome is ClimateCallOutcome.TIMEOUT:
            # State unknown, not failed: re-read for the log and carry on; the read-back check
            # (change 2) is the safety net if the thermostat never obeys.
            _after = self.hass.states.get(self.climate_entity)
            _LOGGER.warning(
                "HVAC mode switch to %s unconfirmed — thermostat now reports %r; continuing with setpoint write",
                mode,
                getattr(_after, "state", None),
            )
            self._last_mode_switch_result = HvacCommandResult.UNCONFIRMED
        else:
            self._note_hvac_command_ok(mode)
            self._last_mode_switch_result = HvacCommandResult.EXECUTED
        self._update_write_record(result=self._last_mode_switch_result)
        self._mode_switch_marker = (mode, dt_util.now())
        self._record_action(_R("action_set_hvac", mode=mode_w(str(mode))), _R("reason_mode_switch_before_setpoint"))
        if self._write_seq != my_seq:
            _LOGGER.info("Setpoint write superseded by a newer command during the mode switch — aborting")
            return False
        return True

    async def _set_temperature(
        self,
        temperature: float,
        *,
        reason: str | i18n.Msg,
        mode: str = "cool",
        skip_setpoint_sanity_check: bool = False,
        keep_pre_cool_hold: bool = False,
    ) -> HvacCommandResult:
        """Set the thermostat target temperature; record the write's final outcome (Issue #1049).

        Thin wrapper over :meth:`_set_temperature_impl`: every return path of the write (sent,
        failed, rejected, WHF-blocked, dry-run, superseded) lands in ``_hvac_write_record.result``
        so incident context and diagnostics report what happened to the SETPOINT write, not just
        the last mode command.

        Issue #1120: every setpoint write supersedes a held pre-cool band (``_pre_cool_band_in_force``);
        ``handle_pre_cool()`` records it again after ITS write is sent, so the only writer that leaves it
        set is pre-cool itself.

        Issue #1194 (a): ``temperature`` is the COMFORT target; the remote-sensor outer loop's offset is applied
        inside ``_set_temperature_impl`` (the one setpoint path). ``keep_pre_cool_hold=True`` is for the loop's own
        offset-step rewrite only: it re-sends the SAME target with a different offset, so it must not release a
        held pre-cool band the way a new target does.

        Issue #1371: re-sending the held pre-cool ceiling itself (the 30-minute cycle keeping the pre-cool, see
        ``_hold_pre_cool_band()``) is not a new target either, so it keeps the hold. Any other write -- heat at the
        floor, wake-up, a restore to another band -- still ends it.
        """
        reason = msg_text(reason)  # Issue #1341: a Msg reason becomes its English text plus the message
        _held = self._pre_cool_band_in_force
        _rewrites_held = _held is not None and mode == "cool" and abs(float(temperature) - _held.ceiling) < 0.05
        if not keep_pre_cool_hold and not _rewrites_held:
            self._pre_cool_band_in_force = None
            self._pre_cool_band_since = None
        result = await self._set_temperature_impl(
            temperature,
            reason=reason,
            mode=mode,
            skip_setpoint_sanity_check=skip_setpoint_sanity_check,
        )
        self._update_write_record(result=result)
        return result

    def _fit_to_thermostat_limits(
        self, service_temp: float, temperature_f: float, *, mode: str | None = None
    ) -> tuple[float, float]:
        """Fit one setpoint to the thermostat's advertised ``min_temp``/``max_temp`` (Issue #1367).

        Home Assistant refuses a ``climate.set_temperature`` value outside those limits
        (``temp_out_of_range``), so an away heat of 42 F on a 45 F-minimum thermostat never landed: the
        thermostat kept its old (comfort) setpoint for the whole absence. The limits are read in Home
        Assistant's system unit, the unit ``service_temp`` is sent in; a fitted value is sent as the limit
        itself (no unit round trip), and its internal-F twin is returned for verify/echo/retry. Unreadable or
        inconsistent limits leave the value unchanged. Returns ``(service_temp, temperature_f)``.

        Issue #1546: with a second thermostat the limits are those of the source(s) the write of ``mode`` lands on
        (the tightest of them in Both), not of the source that led before the write.
        """

        def _limit(value: Any) -> float | None:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            value = float(value)
            return value if value - value == 0.0 else None  # finite only (nan/inf fail)

        hass = getattr(self, "hass", None)
        if hass is None:
            return service_temp, temperature_f
        entities = self._planned_sources(mode) if mode is not None else (self.climate_entity,)
        los: list[float] = []
        his: list[float] = []
        for entity in entities:
            attrs = getattr(hass.states.get(entity), "attributes", None)
            if not isinstance(attrs, dict):
                continue
            lo_e, hi_e = _limit(attrs.get("min_temp")), _limit(attrs.get("max_temp"))
            if lo_e is not None:
                los.append(lo_e)
            if hi_e is not None:
                his.append(hi_e)
        if not (los or his):
            return service_temp, temperature_f
        lo, hi = (max(los) if los else None), (min(his) if his else None)
        if lo is not None and hi is not None and lo > hi:
            return service_temp, temperature_f
        limit = lo if lo is not None and service_temp < lo else hi if hi is not None and service_temp > hi else None
        if limit is None:
            return service_temp, temperature_f
        unit = self._temp_unit
        _LOGGER.info(
            "Setpoint %s is outside the thermostat's limits (min_temp=%s, max_temp=%s) -- sending %s instead",
            format_temp(temperature_f, unit),
            lo,
            hi,
            format_temp(to_fahrenheit(limit, unit), unit),
        )
        return limit, to_fahrenheit(limit, unit)

    async def _set_temperature_impl(
        self,
        temperature: float,
        *,
        reason: str | i18n.Msg,
        mode: str = "cool",
        skip_setpoint_sanity_check: bool = False,
    ) -> HvacCommandResult:
        """Set the thermostat target temperature with hvac_mode in a single call.

        Args:
            temperature: Target temperature in internal Fahrenheit.
            reason: Human-readable reason for logging.
            mode: "cool" (ceiling setpoint) or "heat" (floor setpoint).  Sent as
                ``hvac_mode`` in the service call so the thermostat is always in the
                correct mode and HA deduplication is bypassed (the mode key makes
                every call distinct even when temperature hasn't changed).
            skip_setpoint_sanity_check: Issue #786 post-implementation audit, Fix 3.
                When True, skips the comfort_heat/comfort_cool sanity bounds check
                below. Only the TOU pre-conditioning call site
                (``apply_tou_precondition()``) passes True — by design it intentionally
                banks a cool-mode setpoint down toward (or below) ``comfort_heat`` (e.g.
                a sleep_heat-derived target), which is not a bug for that call path.
                Every other caller (``_apply_comfort_band()`` and all its other callers)
                keeps the default False and still gets the full sanity check.
        """
        reason = msg_text(reason)  # Issue #1341: a Msg reason becomes its English text plus the message
        # Issue #392 Fix 1b: structural choke-point guard — WHF/AC mutual exclusion is
        # enforced here rather than by convention at every call site.
        if mode != "off" and self.fan_owner.owns_hvac():
            self._log_whf_write_blocked(reason)
            # Issue #591: WINDOWED (not permanent) dedup. Permanent content-keyed dedup was
            # tried first and reverted — it silently swallowed the second, semantically
            # distinct guard firing at wake-up in golden/pending scenario
            # wakeup_preserves_whf_manual_override, since each occurrence (bedtime, then
            # wake-up, hours apart) is its own decision point, not noise. But leaving this
            # site completely unguarded reopens the literal #584 bug shape — an overlapping
            # trigger pair (e.g. startup coalesce + its own follow-on refresh) firing this
            # SAME guard seconds apart. A short window catches that accidental near-duplicate
            # with wide margin below the hours-apart gaps real decision points have.
            _whf_block_sig = (mode,)
            if self._emit_event_callback and not self._recent_duplicate(
                "hvac_write_blocked_whf_active", _whf_block_sig, window_seconds=600
            ):
                self._emit_event_callback(
                    "hvac_write_blocked_whf_active",
                    {"attempted_mode": mode, "reason": reason},
                )
            return HvacCommandResult.WHF_BLOCKED
        if self.dry_run is not True and self._refuse_capability_blocked(mode, reason):
            # Issue #1699: before the offset, stamps, verify or retry (observe-only answers DRY_RUN below).
            return HvacCommandResult.CAPABILITY_BLOCKED
        unit = self._temp_unit
        # Issue #1194 (a): THE one place the remote-sensor offset is applied -- every CA setpoint writer (wake,
        # bedtime, pre-cool, TOU, band apply, restores, retries, the outer loop itself) reaches the thermostat
        # through here, so none carries a copy. ``temperature`` stays the comfort TARGET for everything that
        # judges comfort (sanity check, retry, re-asserts); ``commanded`` is what the thermostat is told.
        # Issue #1545 x #1546: while the fire hold applies no heating target above the Away floor reaches any source
        # (the band already holds it; a carried or rejoin target is held here too, and each Both copy follows it).
        _target_f = temperature = self._fireplace_capped_heat_f(temperature, mode)
        # Issue #1546: the source(s) this write lands on, lead first; the lead's offset rides this write and a Both
        # copy gets its own (``_fanout_setpoint``). A moved lead starts from no offset (``sync_steering_handover``).
        _steer_targets = (
            self.steering.steering_thermostats(mode) if mode in ("heat", "cool") else (self.climate_entity,)
        )
        if mode in ("heat", "cool"):
            self.steering.sync_steering_handover(_steer_targets)
            # Captured BEFORE it is overwritten (Issue #1838 review); read with a default like the stub-safe reads on
            # this path (an engine built without ``__init__`` has no loop state yet).
            _previous_mode = getattr(self, "_remote_target_mode", None)
            self._remote_target_f = _target_f
            self._remote_target_mode = mode
            if _previous_mode in ("heat", "cool") and _previous_mode != mode:
                self.steering.start_over_in_mode(_previous_mode, mode)
        # Issue #1694: the signed adjustments (remote offset, humid overcool) summed through one clamp.
        _adjustments = self.steering.command_adjustments(
            _target_f,
            mode,
            skip_setpoint_sanity_check=skip_setpoint_sanity_check,
            thermostat=_steer_targets[0],
        )
        _offset_f = _adjustments[0][1]  # the remote-sensor offset (the outer loop diffs on it)
        _overcool_term_f = sum(v for k, v in _adjustments[1:] if k != "limiter")
        _limiter_term_f = sum(v for k, v in _adjustments[1:] if k == "limiter")  # Issue #1956 (heat, <= 0)
        temperature = _target_f + _offset_f + _overcool_term_f + _limiter_term_f
        # Convert internal °F to user's unit before sending to HA climate entity; fitted to the thermostat's own
        # min_temp/max_temp (Issue #1367), so verify, echo memory and retry all see the value actually sent.
        service_temp, temperature = self._fit_to_thermostat_limits(
            from_fahrenheit(temperature, unit), temperature, mode=mode
        )
        if _refuse_if_shut_down(self, f"set temperature {temperature}"):
            return HvacCommandResult.FAILED  # before _write_seq / _note_* / verify / retry
        if self.dry_run:
            _LOGGER.info(
                "[DRY RUN] Would set temperature to %s (%s mode) — %s role=%s%s",
                format_temp(temperature, unit),
                mode,
                reason,
                self.role,
                (f" overcool=-{self._td(abs(_overcool_term_f))}" if _overcool_term_f else "")
                + (f" limiter=-{self._td(abs(_limiter_term_f))}" if _limiter_term_f else ""),
            )
            return HvacCommandResult.DRY_RUN
        # Check setpoint is appropriate for commanded mode. Skipped for intentional
        # target-override writes (Issue #786 post-implementation audit, Fix 3) — TOU
        # pre-conditioning banks a cool-mode setpoint down toward comfort_heat (or below
        # it, to a sleep_heat-derived target) by design; that is not the bug this check
        # exists to catch in normal comfort-band writes.
        if skip_setpoint_sanity_check:
            pass
        elif mode == "cool" and _target_f < (comfort_setting(self.config, "comfort_heat", DEFAULT_COMFORT_HEAT) - 1.0):
            _LOGGER.error(
                "SETPOINT INCONSISTENCY: cool mode but target %.1fF is below comfort_heat threshold",
                _target_f,
            )
            self._emit_engine_incident("setpoint_mode_inconsistency", {"hvac_mode": mode, "setpoint_f": _target_f})
        elif mode == "heat" and _target_f > (comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL) + 1.0):
            _LOGGER.error(
                "SETPOINT INCONSISTENCY: heat mode but target %.1fF is above comfort_cool threshold",
                _target_f,
            )
            self._emit_engine_incident("setpoint_mode_inconsistency", {"hvac_mode": mode, "setpoint_f": _target_f})
        # Set state tracking BEFORE the write so the validation callback always
        # compares against the intended final setpoint.
        _now = dt_util.now()
        self._pending_setpoint_single = temperature  # COMMANDED value (target + offset): what verify compares
        self._pending_setpoint_target = _target_f  # comfort target: what re-asserting writers pass back in
        self._pending_setpoint_mode = mode
        # Issue #2000: the thermostat's state echo arrives while the call below is awaited, before the ``*_applied_f``
        # values are recorded, so the target behind an adjusted setpoint is readable from here on.
        self._comfort_target_in_flight_f = _target_f if abs(temperature - _target_f) > 1e-6 else None
        self.steering.note_overcool_before_write(
            _target_f, mode, _offset_f, abs(_overcool_term_f), temperature, _now, limiter_f=abs(_limiter_term_f)
        )
        self._write_seq += 1
        _my_seq = self._write_seq
        self._temp_command_time = _now
        self._temp_command_pending = True
        # hvac_mode is embedded in the set_temperature call, so register it as a
        # commanded mode change — coordinator uses these to suppress mode-change
        # echoes from CA's own writes (mirrors what _set_hvac_mode used to do).
        self._record_commanded_mode(mode, reason)
        self._last_commanded_hvac_time = _now
        self._hvac_command_time = _now
        # What the thermostat reported BEFORE this write: the read-back verify tells "not answered yet" (still this
        # value, the echo outstanding) from "answered with a different value" (Issue #1194 e F1).
        _before_write_f = read_state_temp_f(self.hass.states.get(self.climate_entity), "temperature", unit)
        self._pending_setpoint_sent = service_temp
        self._pending_setpoint_before_f = _before_write_f
        _mode_before = getattr(self.hass.states.get(self.climate_entity), "state", None)  # Issue #1595
        try:
            # Single call: hvac_mode + temperature together.  Including hvac_mode in every
            # call bypasses HA deduplication (the mode key makes each call distinct) and
            # ensures the thermostat is always in the correct mode.
            # Issue #1049 change 1: make the mode real first (Sensi/ecobee ignore the hvac_mode
            # kwarg below). _my_seq was captured above, before this await.
            if not await self._ensure_hvac_mode_for_write(mode, _my_seq):
                if self._write_seq != _my_seq:
                    return HvacCommandResult.SUPERSEDED
                self._forget_own_mode_write(mode)  # this call's own entry (the switch dropped its own)
                return HvacCommandResult.FAILED
            # Issue #1049: awaited via _call_climate (blocking, non-cancelling wait) so a
            # rejection is visible instead of swallowed by a non-blocking call.
            # Issue #1546: a Both copy of this write carries that source's own adjustments (``_fanout_setpoint``).
            _steer_token = _STEER_WRITE.set(
                (self, (service_temp, _target_f, mode, skip_setpoint_sanity_check))
                if mode in ("heat", "cool")
                else None
            )
            try:
                _call = await self._call_climate(
                    "set_temperature",
                    {
                        "entity_id": self.climate_entity,
                        "hvac_mode": mode,
                        "temperature": service_temp,
                    },
                    f"Temperature command failed — target={format_temp(temperature, unit)} "
                    f"mode={mode} entity={self.climate_entity}",
                )
            finally:
                _STEER_WRITE.reset(_steer_token)
            self._restamp_climate_command_times()
            if _call.outcome is ClimateCallOutcome.DRY_RUN:
                return HvacCommandResult.DRY_RUN  # Issue #1108: nothing sent -- no verify/retry
            if _call.outcome in (ClimateCallOutcome.REJECTED, ClimateCallOutcome.FAILED):
                # Issue #1246: this call's embedded mode never reached the thermostat (a real switch above kept
                # its own entry), so it will not echo -- the setpoint memory forgets a failed write the same way.
                self._forget_own_mode_write(mode)
            if _call.outcome is ClimateCallOutcome.REJECTED:
                # Out-of-range / mode-not-offered: skipped quietly (no incident, no verify).
                return HvacCommandResult.FAILED
            if _call.outcome is ClimateCallOutcome.FAILED:
                # Issue #805: this is the single write point for temperature+mode (Fix 1b) --
                # an invalid/removed climate_entity must not raise uncaught here, which would
                # abort the whole coordinator update cycle. Return immediately -- the
                # setpoint-verify/retry logic below assumes the write succeeded and must not
                # be scheduled against a value never actually sent. Announced once per
                # episode (Issue #1049); setpoint_f is internal F, never the display unit.
                self._note_hvac_command_failed(mode, _call.error, setpoint_f=temperature)
                return HvacCommandResult.FAILED
            if _call.outcome is ClimateCallOutcome.OK:
                self._note_hvac_command_ok(mode)
        finally:
            self._temp_command_pending = False
            if self._write_seq == _my_seq:  # a newer write owns it now (Issue #2000)
                self._comfort_target_in_flight_f = None

        async def _check_single_setpoint_accepted() -> None:
            # Architecture-reset Step 2: reuses the SAME pure decision already built for
            # the post-fan setpoint verify (setpoint_verify_decision.decide_setpoint_verify) —
            # this is structurally the identical stale/no-reading/tolerance check (0.6°F),
            # just without the no-setpoint/override-active branches, which never apply here
            # (pending_setpoint_single/_mode are always set by this point, and this check
            # doesn't consider manual override).
            # Issue #1049 change 2: read back the MODE before anything can exit on a missing
            # temperature -- Sensi reports ``temperature: null`` while Off, so NO_READING below
            # would otherwise hide a thermostat that never switched on. (The 10 s check only
            # starts the mismatch clock; the >=130 s re-check announces.)
            self._check_mode_alignment(_my_seq, announce=False)
            state = self.hass.states.get(self.climate_entity)
            reported = read_state_temp_f(state, "temperature", unit)
            outcome = decide_setpoint_verify(
                current_write_seq=self._write_seq,
                verify_write_seq=_my_seq,
                expected_temp=self._pending_setpoint_single,
                expected_mode=self._pending_setpoint_mode,
                manual_override_active=False,
                actual_temp=reported,
            )
            if outcome in (SetpointVerifyOutcome.STALE, SetpointVerifyOutcome.NO_READING):
                return
            if outcome is SetpointVerifyOutcome.REASSERT:
                _echo_wait_s = self._setpoint_echo_wait_s(reported)
                if _echo_wait_s is not None:
                    # A slow cloud thermostat: the write is still unanswered (it reports the value it had before, and
                    # #1232's echo memory still holds this write). Not a rejection yet -- re-check when the echo
                    # window ends; only then (no echo, or a different value) is it one (Issue #1194 e F1).
                    _LOGGER.info(
                        "Setpoint not answered yet: commanded=%.1f (%s mode), thermostat still reports=%.1f -- "
                        "re-checking in %.0fs (echo window)",
                        self._pending_setpoint_single,
                        self._pending_setpoint_mode,
                        reported,
                        _echo_wait_s,
                    )
                    self._rearm_timer("_setpoint_retry_cancel", _echo_wait_s, _schedule_check)
                    return
                self._setpoint_reject_streak += 1
                self._setpoint_rejected_seq = _my_seq  # Issue #1862: a late echo of this write ends the episode
                _LOGGER.error(
                    "Setpoint validation FAILED: commanded=%.1f (%s mode), "
                    "thermostat reports=%.1f — reject streak=%d — scheduling retry in 15 minutes",
                    self._pending_setpoint_single,
                    self._pending_setpoint_mode,
                    reported,
                    self._setpoint_reject_streak,
                )
                if self._emit_event_callback:
                    self._emit_event_callback(
                        "setpoint_rejected",
                        {
                            "commanded": self._pending_setpoint_single,
                            "reported": reported,
                            "reject_streak": self._setpoint_reject_streak,
                        },
                    )
                # Retry after 15 minutes if no newer command has superseded this one.
                # Architecture-reset Step 3 (last of the 9 DesiredState mechanisms): the
                # write_seq/nudge BRANCHING decision is now pure (decide_setpoint_retry_action
                # below). The delay itself stays a literal constant, not derived from
                # dt_util.now() arithmetic — this code path has never depended on the wall
                # clock (unlike grace/revisit), and introducing that dependency here would
                # repeat the exact decide_fan_cycle_on/off pitfall from earlier this session:
                # dt_util is a bare, unpatched MagicMock in these tests, so a mocked
                # `(at - now).total_seconds()` returns a MagicMock, not a real float.
                _retry_seq = _my_seq
                _retry_temp = _target_f  # re-sent through the single path, which re-applies the offset
                _retry_commanded = temperature  # what the thermostat rejected: the nudge works from this
                _retry_mode = mode

                async def _retry_callback(_now: Any) -> None:
                    if self.dry_run is True:
                        # Issue #1108 (J1): automation was switched off after the rejected write.
                        # Return BEFORE the nudge branch: it emits ``setpoint_nudge`` and switches
                        # the mode itself, so gating only the final call would still log a nudge
                        # that never happened.
                        _LOGGER.info("[DRY RUN] Would retry rejected setpoint write role=%s", self.role)
                        return
                    # Issue #411: on the 2nd+ consecutive rejection for this commanded value,
                    # nudge the setpoint by ±1°F first — some thermostat integrations dedup a
                    # repeated identical set_temperature payload, so retrying with the exact
                    # same value can never succeed. A brief nudge forces the device to
                    # recognize a real change before the actual target is sent 30s later.
                    _action = decide_setpoint_retry_action(
                        current_write_seq=self._write_seq,
                        retry_write_seq=_retry_seq,
                        reject_streak=self._setpoint_reject_streak,
                    )
                    if _action is SetpointRetryAction.SUPERSEDED:
                        return  # newer command superseded; skip retry
                    if self._manual_change_protected():
                        # Issue #1049 (in-phase investigation i): a user took manual control
                        # after the rejected write -- never re-assert CA's setpoint over it.
                        _LOGGER.info("Setpoint retry skipped -- manual override active/pending")
                        return
                    if _action is SetpointRetryAction.NUDGE_THEN_TARGET:
                        _nudge_temp_f = _retry_commanded + 1.0 if _retry_mode == "cool" else _retry_commanded - 1.0
                        _nudge_temp, _nudge_temp_f = self._fit_to_thermostat_limits(  # Issue #1367
                            from_fahrenheit(_nudge_temp_f, unit), _nudge_temp_f, mode=_retry_mode
                        )
                        _LOGGER.warning(
                            "Retrying setpoint write after repeated rejection (streak=%d):"
                            " nudging to %.1f %s before real target %.1f %s",
                            self._setpoint_reject_streak,
                            _nudge_temp,
                            _retry_mode,
                            _retry_temp,
                            _retry_mode,
                        )
                        if self._emit_event_callback:
                            self._emit_event_callback(
                                "setpoint_nudge",
                                {
                                    "nudge_value": _nudge_temp_f,  # internal F (renderer converts)
                                    "real_target": _retry_temp,
                                    "mode": _retry_mode,
                                    "reject_streak": self._setpoint_reject_streak,
                                },
                            )
                        if not await self._ensure_hvac_mode_for_write(_retry_mode, _retry_seq):
                            return
                        self._restamp_climate_command_times()
                        # Issue #1546: the nudge is for the lead's dedupe only; the real target repeats the rejected
                        # write to the same sources (a band write: every source in use; a lead steering step: the lead).
                        _lead_token = _STEER_LEAD_ONLY.set(self.steering)
                        try:
                            _nudge_call = await self._call_climate(
                                "set_temperature",
                                {
                                    "entity_id": self.climate_entity,
                                    "hvac_mode": _retry_mode,
                                    "temperature": _nudge_temp,
                                },
                                f"Temperature nudge failed — target={format_temp(_nudge_temp_f, unit)} "
                                f"mode={_retry_mode} entity={self.climate_entity}",
                            )
                        finally:
                            _STEER_LEAD_ONLY.reset(_lead_token)
                        self._restamp_climate_command_times()
                        if _nudge_call.outcome is ClimateCallOutcome.DRY_RUN:
                            return  # Issue #1108: nothing sent -- no note, no real-target follow-up
                        if _nudge_call.outcome in (ClimateCallOutcome.FAILED, ClimateCallOutcome.REJECTED):
                            if _nudge_call.outcome is ClimateCallOutcome.FAILED:
                                self._note_hvac_command_failed(_retry_mode, _nudge_call.error, setpoint_f=_nudge_temp_f)
                            return  # no nudge landed -- do not schedule the real-target follow-up
                        if _nudge_call.outcome is ClimateCallOutcome.OK:
                            # Issue #1121 mirror: a failed nudge opens the episode, so a
                            # successful one closes it like every other climate write.
                            self._note_hvac_command_ok(_retry_mode)

                        if not decide_scheduled_write_seq_current(
                            current_write_seq=self._write_seq, target_write_seq=_retry_seq
                        ):
                            # Issue #1135: a newer write re-armed the check slot during the awaits above;
                            # arming here would cancel ITS check, and _send_real_target would skip anyway.
                            return

                        async def _send_real_target(_later: Any) -> None:
                            if not decide_scheduled_write_seq_current(
                                current_write_seq=self._write_seq, target_write_seq=_retry_seq
                            ):
                                return  # newer command superseded; skip
                            if self._manual_change_protected():
                                _LOGGER.info("Real-target send after nudge skipped -- manual override active/pending")
                                return
                            _LOGGER.info(
                                "Sending real target after nudge: %.1f %s",
                                _retry_temp,
                                _retry_mode,
                            )
                            await self._set_temperature(_retry_temp, reason="retry/setpoint_nudge", mode=_retry_mode)

                        @callback
                        def _schedule_real_target(_later: Any) -> None:
                            self.hass.async_create_task(_send_real_target(_later))

                        self._rearm_timer("_setpoint_retry_cancel", 30, _schedule_real_target)
                    else:
                        _LOGGER.warning(
                            "Retrying setpoint write after rejection: %.0f°F %s",
                            _retry_temp,
                            _retry_mode,
                        )
                        await self._set_temperature(_retry_temp, reason="retry/setpoint_rejected", mode=_retry_mode)

                @callback
                def _schedule_retry(_now: Any) -> None:
                    self.hass.async_create_task(_retry_callback(_now))

                self._rearm_timer("_setpoint_retry_cancel", SETPOINT_RETRY_DELAY_S, _schedule_retry)
            else:
                self._setpoint_reject_streak = 0
                self._setpoint_rejected_seq = None
                with contextlib.suppress(TypeError, ValueError):
                    # Issue #1397: the thermostat shows CA's setpoint; hold the value CA sent (thermostat unit).
                    self._hold_own_setpoint(self.climate_entity, {"temperature": float(service_temp)})
                _LOGGER.info(
                    "Setpoint confirmed by thermostat: temperature=%.1f (%s mode)",
                    reported,
                    self._pending_setpoint_mode,
                )

        @callback
        def _schedule_check(_now: Any) -> None:
            self.hass.async_create_task(_check_single_setpoint_accepted())

        # Issue #1144 / #1135: a newer write supersedes the previous write's pending acceptance check; the
        # helper cancels the older 10 s timer (unload could not cancel an overwritten, untracked handle).
        self._rearm_timer("_setpoint_retry_cancel", 10, _schedule_check)
        self._schedule_mode_alignment_recheck(_my_seq, before_mode=_mode_before)
        _LOGGER.info(
            "Set temperature to %s (mode=%s) — zone=%s %s role=%s%s",
            format_temp(temperature, unit),
            mode,
            self.climate_entity,
            reason,
            self.role,
            (f" overcool=-{self._td(abs(_overcool_term_f))}" if _overcool_term_f else "")
            + (f" limiter=-{self._td(abs(_limiter_term_f))}" if _limiter_term_f else ""),
        )
        self.steering.note_sent(
            mode,
            temperature,
            offset_f=_offset_f,
            overcool_f=_overcool_term_f,
            limiter_f=_limiter_term_f,
            confirmed=_call.ok,
        )
        self._record_action(_R("action_set_temp", temp=i18n.Temp(temperature, unit), mode=mode_w(str(mode))), reason)
        return HvacCommandResult.EXECUTED if _call.ok else HvacCommandResult.UNCONFIRMED

    def _remote_band_edges(self) -> tuple[float, float]:
        """The comfort band's (floor, ceiling) in force now: the edges the offset may not cross."""
        classification = self._current_classification
        if classification is not None:
            band = self._resolved_comfort_band(classification)
            return band.floor, band.ceiling
        return (
            float(comfort_setting(self.config, "comfort_heat", DEFAULT_COMFORT_HEAT)),
            float(comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL)),
        )

    def wake_band_step(self, now: datetime | None = None) -> tuple[ComfortBand, ComfortBand, float] | None:
        """``(before, after, seconds_since_wake)`` within ``WAKE_STEP_GRACE_S`` after today's wake time (#1678).

        ``before`` is the band resolved one minute before wake (the sleep band), ``after`` the band in force now.
        None outside that window, with no classification, or when the wake time is unset. A pure read.
        """
        c = self._current_classification
        wake = schedule_time(self.config, CONF_WAKE_TIME)
        if c is None or not wake:
            return None
        now = now or dt_util.now()
        plan = sleep_plan(self.config)
        try:
            parts = str(wake).split(":")
            wake_dt = now.replace(hour=int(parts[0]), minute=int(parts[1]), second=0, microsecond=0)
            if plan is not None:  # Issue #2008: the wake-up that just happened, not the coming one
                wake_dt = plan.last_wake(now) or wake_dt
        except ValueError, IndexError, TypeError:
            return None
        since = seconds_since(wake_dt, now=now)
        if not 0.0 <= since < WAKE_STEP_GRACE_S:
            return None
        try:
            before = resolve_active_band(
                c,
                self.config,
                occupancy_mode=self._occupancy_mode,
                now=wake_dt - timedelta(minutes=1),
                tou_expansion_f=self._active_tou_av_window().expansion_f,
                safety_hold=_engine_safety_hold(self, wake_dt - timedelta(minutes=1)),
                tou_peak=self._active_tou_peak(wake_dt - timedelta(minutes=1)),
            )
        except Exception:  # noqa: BLE001 - a read for the comfort detectors must never break the update cycle
            _LOGGER.debug("Pre-wake band unavailable", exc_info=True)
            return None
        return before, self._resolved_comfort_band(c), since

    def _hold_pre_cool_band(self, band: ComfortBand) -> ComfortBand:
        """Issue #1371: the held overnight pre-cool band when it should stay armed, else ``band`` unchanged.

        Occupant: on a hot-trend night pre-cool lowers the cool ceiling to bank cold mass before tomorrow. The
        30-minute cycle used to re-arm the plain sleep band in the very same second (and every cycle after), so the
        pre-cool never held. While ``_pre_cool_band_in_force_now()`` holds a band (ends at wake time, or at any write
        of a different target) and the band that would apply is the SLEEP band, the pre-cool band is used instead.
        Away/vacation, comfort and every other band are never replaced.
        """
        held = self._pre_cool_band_in_force_now()
        if held is None or getattr(band, "context", "") != BAND_CONTEXT_SLEEP:
            return band
        if not self._zone_bank_allowed(zc.FAMILY_COOL):
            # Issue #1699: a cool lockout or the Heat-only season engaged after the pre-cool was armed. The bank ends
            # here: the plain sleep band applies (and the safety release is measured against it, never the lowered
            # pre-cool ceiling), so the house is not cooled toward the banking target through the lock.
            _LOGGER.info("Pre-cool hold ended: cooling unavailable in this zone now (lockout or season)")
            self._pre_cool_band_in_force = None
            self._pre_cool_band_since = None
            return band
        return held

    def _resolved_comfort_band(self, c: DayClassification, *, own: bool = False) -> ComfortBand:
        """The comfort band in force right now for ``c`` (Issue #1073, S6): the SAME
        ``select_comfort_band()`` inputs ``apply_classification()`` feeds ``_apply_comfort_band()``
        (occupancy, sleep window, aggressive savings) plus, since Issue #1080, the TOU away/vacation
        expansion ``handle_occupancy_away/vacation`` arm. Falls back to the flat
        ``comfort_heat``/``comfort_cool`` band if the resolver cannot run, so a restore is never
        skipped by a resolver fault (graceful degradation).

        Issue #1371: a held overnight pre-cool replaces the sleep band here too, so restores and every reader see
        the band ``apply_classification()`` keeps armed.

        ``own`` (Issue #1986): without what the zone does for the zones it is linked with."""
        try:
            band = resolve_active_band(
                c,
                self.config,
                occupancy_mode=self._occupancy_mode,
                now=dt_util.now(),
                # Issue #1080: handle_occupancy_away/vacation arm the TOU-expanded band, so the
                # read-only readers (status, incidents, override matching) must resolve it too.
                tou_expansion_f=self._active_tou_av_window().expansion_f,
                stopped_early=self.radiator.stop_early_active(dt_util.now()) is True,
                # Issue #1985: the edges held at the safety limits
                safety_hold=self.safety_hold_now(include_linked=False) if own else _engine_safety_hold(self),
                tou_peak=self._active_tou_peak(),  # Issue #1984: a restore goes to the period's band
            )
            held = self._hold_pre_cool_band(band)
            band = held if isinstance(held, ComfortBand) else band
            if self.fireplace_burning_with_someone_home() is True:  # Issue #1545: only while a fire burns, someone home
                band = self._fireplace_band(band, c)
            return clamp_band_to_safety(band, self.config)  # Issue #1983: as _apply_comfort_band() writes it
        except Exception:  # noqa: BLE001 - a resolver fault must not strand a restore
            _LOGGER.warning(
                "Resolved comfort band unavailable, restoring on the flat comfort band: zone=%s",
                self.climate_entity,
                exc_info=True,
            )
            heat = float(comfort_setting(self.config, "comfort_heat", DEFAULT_COMFORT_HEAT))
            cool = float(comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL))
            return ComfortBand(
                floor=heat,
                ceiling=cool,
                active="floor" if getattr(c, "hvac_mode", None) == "heat" else "ceiling",
                reason=_R("reason_flat_band"),
            )

    @staticmethod
    def _band_day_mode(band: ComfortBand) -> str:
        """The comfort family ("cool" / "heat") a band's active edge defends (Issue #1208).

        Occupant: on a warm or mild day the classifier's label is "off" yet Climate Advisor arms the comfort band
        (``_apply_comfort_band()`` keys on ``band.active``). Every restore path (arrival home, door close, nat-vent
        exit, economizer off, dashboard resume) must key on the SAME edge, not on the label, or it silently writes
        nothing on exactly those days. ``ceiling`` -> ``cool``, ``floor`` -> ``heat``; the single mapping both the
        band arm and the restores use.
        """
        return {"ceiling": "cool", "floor": "heat"}.get(band.active, band.active)

    def _comfort_restore_family(self, c: DayClassification) -> str:
        """The family ("heat"/"cool") a comfort restore for ``c`` writes right now (Issue #1208).

        Derived from the resolved band, never from ``c.hvac_mode`` (which is "off" on warm/mild days).
        """
        return self._band_day_mode(self._resolved_comfort_band(c))

    def _log_restore_via_selector(self, c: DayClassification, band: ComfortBand, mode: str, reason: str) -> None:
        """Issue #1073 (S6): INFO line for a restore resolved through the selector on the resolved band."""
        if mode not in ("heat", "cool"):
            return
        flat = float(self.config.get("comfort_heat" if mode == "heat" else "comfort_cool", 0.0))
        edge = band.floor if mode == "heat" else band.ceiling
        _LOGGER.info(
            "Restore applied via selector: zone=%s reason=%s day_mode=%s resolved_mode=%s"
            " band=[%s/%s] setpoint=%s flat_setpoint=%s band_changed_setpoint=%s",
            self.climate_entity,
            reason,
            c.hvac_mode,
            mode,
            self._t(band.floor, 0),
            self._t(band.ceiling, 0),
            self._t(edge, 0),
            self._t(flat, 0),
            abs(edge - flat) > 1e-6,
        )

    @staticmethod
    def _mode_write_record(result: HvacCommandResult, family: str, target_f: float) -> ComfortModeWrite:
        """Issue #1245: the record for a setpoint write attempt (``WHF_BLOCKED`` is the one 'wrote nothing' result)."""
        return ComfortModeWrite(
            result=result,
            family=family,
            target_f=target_f,
            held_reason=(
                "whf_session"
                if result is HvacCommandResult.WHF_BLOCKED
                else "no_capable_mode"
                if result is HvacCommandResult.CAPABILITY_BLOCKED
                else None
            ),
        )

    async def _set_temperature_for_mode(
        self,
        c: DayClassification,
        *,
        reason: str | i18n.Msg,
        target_override: float | None = None,
        skip_setpoint_sanity_check: bool = False,
    ) -> HvacCommandResult | None:
        """Set temperature based on the classification and current period.

        Safety net: redirects to setback handlers when occupancy is away/vacation
        so that any code path calling this function respects occupancy mode (Issue #85).

        ``target_override`` (Issue #786): use this value instead of
        ``self.config["comfort_heat"/"comfort_cool"]`` — the TOU scheduler's
        pre-conditioning banks toward a resolved target that may differ from the plain
        comfort value (e.g. the sleep-window edge, via ``scheduler.resolve_tou_phase()``).
        The occupancy safety net above still applies unconditionally regardless.

        ``skip_setpoint_sanity_check`` (Issue #786 post-implementation audit, Fix 3):
        forwarded to ``_set_temperature()`` unchanged. Only TOU pre-conditioning passes
        ``True`` — its whole design intentionally banks a cool-mode setpoint down toward
        (or below) ``comfort_heat`` (e.g. to a sleep_heat-derived target), which the
        sanity check would otherwise flag as a false ``SETPOINT INCONSISTENCY``. Every
        other caller keeps the default ``False`` and is unaffected.

        Issue #821 Verification fix (BLOCKING #3): when ``target_override`` is given,
        the family resolver is skipped entirely and ``c.hvac_mode`` is used as-is, same
        as before Issue #821. A caller passing ``target_override`` (today, only
        ``apply_tou_precondition()``) has its own explicit target and its own gate
        deciding whether to proceed at all (``decide_scheduled_band_gate()``) — letting
        the family resolver independently escalate on top of that would let it command
        ``heat`` mode at a setpoint that is deliberately AT OR BELOW ``comfort_heat``
        (TOU's own intentional below-floor cool-mode banking target), with
        ``skip_setpoint_sanity_check=True`` turning off the exact safety check that
        would normally catch a heat-mode command at a below-floor setpoint for this
        call site. TOU's own gate is already the authority here; the resolver must not
        second-guess it.
        """
        reason = msg_text(reason)  # Issue #1341: a Msg reason becomes its English text plus the message
        self._last_mode_write = ComfortModeWrite()  # Issue #1245: overwritten by whichever path returns below
        # Issue #85: redirect to setback when not home/guest. Gate unified via
        # should_defer_to_occupancy_setback() (Issue #460); which handler to redirect
        # to still depends on which of the two deferring modes this is.
        if should_defer_to_occupancy_setback(self._occupancy_mode):
            if self._occupancy_mode == OCCUPANCY_AWAY:
                _LOGGER.info("Away mode — redirecting to setback instead of comfort (%s)", reason)
                await self.handle_occupancy_away()
            else:
                _LOGGER.info("Vacation mode — redirecting to deep setback instead of comfort (%s)", reason)
                await self.handle_occupancy_vacation()
            self._last_mode_write = ComfortModeWrite(held_reason="occupancy_redirect")
            return None  # redirected to setback: this call wrote no comfort setpoint

        # Issue #827: route through the same comfort-family FSM _apply_comfort_band()
        # uses — one decision point, not a second parallel implementation. This call
        # site never computes a full ComfortBand, so floor/ceiling are the flat
        # comfort_heat/comfort_cool config values (matching this method's own
        # pre-existing target-value computation below), not a band's
        # aggressive-savings-adjusted edges.
        #
        # BLOCKING #3 fix (Design §2, preserved contract): a caller with its own
        # explicit target_override (TOU pre-conditioning) bypasses the FSM entirely
        # via this call-site-level ternary — never threaded into the FSM as an input
        # flag — see this method's own docstring for why.
        #
        # Issue #1073 (S6 / #1070): a comfort RESTORE (target_override is None: door/window close,
        # resume, nat-vent exit, economizer off, occupancy home, ...) is resolved against the SAME
        # band ``_apply_comfort_band()`` arms -- sleep, away/vacation, aggressive savings -- not the
        # flat comfort_heat/comfort_cool. The selector (and with it the settling guard, R6) therefore
        # sees the real edges, and the setpoint written is the resolved band's edge for the family.
        _band: ComfortBand | None = None
        _resolved_floor: float | None = None
        _resolved_ceiling: float | None = None
        if target_override is None:
            _band = self._resolved_comfort_band(c)
            _resolved_floor = _band.floor
            _resolved_ceiling = _band.ceiling
            self._note_applied_comfort_band(
                _band
            )  # Issue #1541: a restore refreshes the band the reactive check judges by
        # Issue #1208: the day mode comes from the resolved band's active edge, NOT from the label. On a warm or
        # mild day ``c.hvac_mode`` is "off" while the band is armed, and keying on the label made every restore
        # (arrival home, door close, nat-vent exit, economizer off, dashboard resume) a silent no-op on those days.
        if _band is not None and self._blower_session_holds_hvac_off():
            # A blower ventilation session with a window open keeps the thermostat Off (Rule 3; #1142 D7) -- the same
            # hold ``_apply_comfort_band()`` applies. The band lands when the window closes or the session ends.
            _LOGGER.info(
                "Comfort restore not written: blower ventilation with a window open holds the thermostat Off (%s)",
                reason,
            )
            await self._apply_nat_vent_hvac_state()
            self._last_mode_write = ComfortModeWrite(held_reason="blower_hold")
            return None
        _resolved_mode = (
            c.hvac_mode
            if _band is None  # exactly when target_override is not None (``_band`` is set above otherwise)
            else self.heat_or_cool.resolve_comfort_family_via_fsm(
                self._band_day_mode(_band),
                floor=_resolved_floor,
                ceiling=_resolved_ceiling,
                now=dt_util.now(),
                day_type=c.day_type,
            )
        )
        if _band is not None:
            self._log_restore_via_selector(c, _band, _resolved_mode, reason)

        if _resolved_mode == "heat":
            floor_target = (
                target_override
                if target_override is not None
                else (_band.floor if _band is not None else float(comfort_setting(self.config, "comfort_heat")))
            )
            _write_result = await self._set_temperature(
                floor_target, reason=reason, mode="heat", skip_setpoint_sanity_check=skip_setpoint_sanity_check
            )
            # Issue #827: kept here (unlike the now-redundant equivalent in
            # _apply_comfort_band()) because the target_override bypass above skips
            # resolve_comfort_family_via_fsm() entirely — this is the ONLY place
            # that arms the comfort family for that bypass path (e.g. TOU
            # pre-conditioning). only_if_changed=True so a shared choke point called
            # every cycle doesn't continuously push the (informational-only, post-
            # #827) dwell-clock timestamp forward on mere reassertion.
            self.heat_or_cool.arm_comfort_family("heating", dt_util.now(), only_if_changed=True)
            self._last_mode_write = self._mode_write_record(_write_result, "heat", floor_target)
            return _write_result
        elif _resolved_mode == "cool":
            ceiling_target = (
                target_override
                if target_override is not None
                else (_band.ceiling if _band is not None else float(comfort_setting(self.config, "comfort_cool")))
            )
            _write_result = await self._set_temperature(
                ceiling_target, reason=reason, mode="cool", skip_setpoint_sanity_check=skip_setpoint_sanity_check
            )
            self.heat_or_cool.arm_comfort_family("cooling", dt_util.now(), only_if_changed=True)
            self._last_mode_write = self._mode_write_record(_write_result, "cool", ceiling_target)
            return _write_result
        else:
            self._last_mode_write = ComfortModeWrite(held_reason="no_family")
            return None

    async def apply_tou_precondition(self, classification: DayClassification, target: float, schedule_id: str) -> None:
        """Drive the setpoint toward the resolved TOU banking target ahead of a scheduled
        high-cost window (Issue #786).

        Routes through ``_set_temperature_for_mode()`` for the Issue #85 occupancy safety
        net. ``mode`` is not passed explicitly — ``classification.hvac_mode`` already
        matches the day's anticipated HVAC need, which is also the direction
        ``scheduler.resolve_tou_phase()`` banks in (see its docstring): pre-*cool* on a
        cooling day, pre-*heat* on a heating day.

        Defers (no HVAC command) via the same shared gate ``handle_bedtime()``/
        ``handle_morning_wakeup()``/``handle_pre_cool()`` already use
        (``desired_state.decide_scheduled_band_gate()``) — a manual override, a paused
        door/window, or an active nat-vent/WHF session all take precedence over TOU
        banking, exactly as they do for every other scheduled-trigger action. This
        replaced a bespoke door/window-only check that mirrored only
        ``_apply_comfort_band()``'s own guard and never checked override/paused state at
        all (Issue #786 post-implementation audit, Fix 1) — silently overwriting a
        protected manual override was the confirmed bug. ``DEFER_OCCUPANCY`` and
        ``PROCEED`` both fall through unchanged to ``_set_temperature_for_mode()`` below,
        whose existing Issue #85 occupancy safety net already redirects
        ``DEFER_OCCUPANCY`` correctly — a second redirect here would duplicate that
        logic.
        """
        # Issue #786 post-implementation audit, Fix 2: `decide_scheduled_band_gate()`
        # only sees `_manual_override_active`, which is set only after the confirm
        # window (`DEFAULT_OVERRIDE_CONFIRM_SECONDS`) elapses via
        # `_confirm_override_action()`. During that window `_override_confirm_pending`
        # is True but `_manual_override_active` is still False, so the gate above would
        # pass through and let TOU banking overwrite a not-yet-confirmed manual change.
        # `apply_classification()` guards this exact window separately (see its own
        # `_override_confirm_pending` check above) — mirror that here.
        if self._override_confirm_pending:
            self._deferred_while_pending = True
            _LOGGER.info(
                "Override confirmation pending (detected=%s at %s) — skipping TOU pre-conditioning (schedule=%s)",
                self._override_confirm_mode,
                self._override_confirm_time,
                schedule_id,
            )
            return

        await self._sync_paused_by_door_with_live_sensors()
        _gate = decide_scheduled_band_gate(
            occupancy_mode=self._occupancy_mode,
            manual_override_active=self._manual_override_active,
            paused_by_door=self._paused_by_door,
            natural_vent_active=self._natural_vent_active,
            whf_owns_hvac=self.fan_owner.owns_hvac(),
        )
        if _gate in (
            ScheduledBandGate.DEFER_OVERRIDE,
            ScheduledBandGate.DEFER_PAUSED,
            ScheduledBandGate.DEFER_NAT_VENT,
        ):
            _LOGGER.info(
                "TOU pre-conditioning skipped this cycle — %s (schedule=%s)",
                _gate.value,
                schedule_id,
            )
            return

        if not self._zone_bank_allowed(classification.hvac_mode):
            # Issue #1699: a bank in a family the zone cannot use now (outdoor lockout, season, equipment) is not
            # written; the selector keeps the band with the side that is available. Logged once per schedule and day
            # (the 5-minute bank check asks again), DEBUG after that.
            _log = (
                _LOGGER.debug
                if self._recent_duplicate(
                    "tou_bank_suppressed", (schedule_id, classification.hvac_mode, dt_util.now().date())
                )
                else _LOGGER.info
            )
            _log(
                "TOU pre-conditioning suppressed: %s unavailable in this zone now (schedule=%s, target_f=%.1f)",
                classification.hvac_mode,
                schedule_id,
                target,
            )
            return

        _LOGGER.info(
            "TOU pre-conditioning: banking to %.1f°F ahead of schedule %s (mode=%s)",
            target,
            schedule_id,
            classification.hvac_mode,
        )
        with self._mode_change_context("tou"):
            _tou_result = await self._set_temperature_for_mode(
                classification,
                reason=f"tou_precondition schedule={schedule_id}",
                target_override=target,
                skip_setpoint_sanity_check=True,
            )
        # None = redirected to the Away/Vacation setback (no bank was written), which records nothing.
        self.heat_or_cool.note_deliberate_command(classification.hvac_mode, "tou", result=_tou_result)
        # Issue #1395: the bank write schedules a 5-minute follow-up, which re-runs the whole cycle and so re-writes the
        # same bank target (and schedules the next follow-up): a write every 5 minutes for the whole bank. The 30-minute
        # cycle re-asserts and the 5-minute bank check re-banks from the thermostat's state, so cancel it (same rule as
        # apply_classification(), #96 Root Cause E / #1363).
        self._cancel_classification_revisit()

        # Emit only when the write above actually banked toward `target` — not when
        # _set_temperature_for_mode() redirected to away/vacation setback (Issue #85),
        # which would make a "tou_precondition_applied" event misleading. Dedup the
        # ANNOUNCEMENT only (not the underlying write, which _set_temperature_for_mode()
        # always issues every cycle this phase is active) — same shape as
        # _apply_comfort_band()'s own comfort_band_applied dedup.
        if not should_defer_to_occupancy_setback(self._occupancy_mode):
            _tou_outcome = hvac_outcome_label(_tou_result)
            _signature = (schedule_id, classification.hvac_mode, round(target, 2), _tou_outcome)
            if self._emit_event_callback and not self._recent_duplicate("tou_precondition_applied", _signature):
                self._emit_event_callback(
                    "tou_precondition_applied",
                    {
                        "schedule_id": schedule_id,
                        "target": target,
                        "mode": classification.hvac_mode,
                        "outcome": _tou_outcome,
                    },
                )

    async def apply_tou_away_vacation_precondition(
        self, classification: DayClassification, target: float, schedule_id: str, mode: str
    ) -> None:
        """Away/Vacation counterpart to ``apply_tou_precondition()`` (Issue #899).

        Actively drives the setpoint toward the split-delta precool/preheat ``target``
        (``scheduler.resolve_tou_away_vacation_phase()``) during the lead-time window
        before a TOU high-cost period begins. Only ever called by the coordinator while
        occupancy is already AWAY/VACATION and this resolution's phase is
        ``PRECONDITIONING`` — so unlike ``apply_tou_precondition()``, this deliberately
        calls ``_set_temperature()`` directly rather than ``_set_temperature_for_mode()``,
        bypassing the Issue #85 occupancy safety net that would otherwise redirect the
        write to the plain (unconditioned) setback band — that redirect exists to catch
        code that ISN'T occupancy-aware writing a comfort setpoint over an away/vacation
        home; this call site already IS the occupancy-aware away/vacation path, so
        redirecting to itself would be circular and would silently defeat the whole
        feature. The window-active phase (once the TOU period actually starts) is handled
        separately, through the existing ``handle_occupancy_away()``/
        ``handle_occupancy_vacation()`` → ``_apply_occupancy_away_vacation_decision()``
        path via ``select_comfort_band()``'s ``tou_expansion_f`` — this method only ever
        drives the pre-window precool/preheat leg.

        Same defer set as ``apply_tou_precondition()`` (override/paused/nat-vent) —
        ``DEFER_OCCUPANCY``/``PROCEED`` both fall through unchanged, since this method is
        only ever invoked while occupancy already is away/vacation.
        """
        if self._away_setback_waits_for_timer(f"Away TOU pre-conditioning (schedule={schedule_id})"):
            return  # Issue #1433: the away bank waits for the away timer like the setback band
        if self._override_confirm_pending:
            self._deferred_while_pending = True
            _LOGGER.info(
                "Override confirmation pending (detected=%s at %s) — skipping away/vacation "
                "TOU pre-conditioning (schedule=%s)",
                self._override_confirm_mode,
                self._override_confirm_time,
                schedule_id,
            )
            return

        await self._sync_paused_by_door_with_live_sensors()
        # Issue #1395: the shared gate answers DEFER_OCCUPANCY first for Away/Vacation, which hid every hold below it
        # (override, door/window pause, nat-vent/WHF) from this bank. Ask it with the occupancy check taken out, so the
        # Away/Vacation bank respects exactly the holds the Home/Guest bank respects.
        _gate = self._tou_gate_ignoring_occupancy()
        if _gate in (
            ScheduledBandGate.DEFER_OVERRIDE,
            ScheduledBandGate.DEFER_PAUSED,
            ScheduledBandGate.DEFER_NAT_VENT,
        ):
            _LOGGER.info(
                "Away/vacation TOU pre-conditioning skipped this cycle — %s (schedule=%s)",
                _gate.value,
                schedule_id,
            )
            return
        if not self._zone_bank_allowed(mode):
            # Issue #1699: mirror of apply_tou_precondition() -- no bank in a family the zone cannot use now.
            _log = (
                _LOGGER.debug
                if self._recent_duplicate("tou_av_bank_suppressed", (schedule_id, mode, dt_util.now().date()))
                else _LOGGER.info
            )
            _log(
                "Away/vacation TOU pre-conditioning suppressed: %s unavailable in this zone now (schedule=%s,"
                " target_f=%.1f)",
                mode,
                schedule_id,
                target,
            )
            return

        _LOGGER.info(
            "Away/vacation TOU pre-conditioning: banking to %.1f°F ahead of schedule %s (mode=%s)",
            target,
            schedule_id,
            mode,
        )
        with self._mode_change_context("tou"):
            _tou_av_result = await self._set_temperature(
                target,
                reason=f"tou_av_precondition schedule={schedule_id}",
                mode=mode,
                skip_setpoint_sanity_check=True,
            )
        self.heat_or_cool.note_deliberate_command(mode, "tou", result=_tou_av_result)
        self._cancel_classification_revisit()  # Issue #1395: see apply_tou_precondition()

        _tou_av_outcome = hvac_outcome_label(_tou_av_result)
        _signature = (schedule_id, mode, round(target, 2), _tou_av_outcome)
        if self._emit_event_callback and not self._recent_duplicate("tou_av_precondition_applied", _signature):
            self._emit_event_callback(
                "tou_av_precondition_applied",
                {
                    "schedule_id": schedule_id,
                    "target": target,
                    "mode": mode,
                    "occupancy": self._occupancy_mode,
                    "outcome": _tou_av_outcome,
                },
            )

    @property
    def _sensor_debounce_pending(self) -> bool:
        """True if any monitored sensor is still inside its open/close debounce settle window.

        Single source of truth for "momentary/transient vs. genuinely settled" sensor state —
        reused by ``_idle_open`` (the reactivation-gate widening from Issue #244/#402/#504) and
        ``_sync_paused_by_door_with_live_sensors()`` (Issue #620) so the two callers can never
        define "settled" differently.
        """
        return bool(self._sensor_debounce_pending_callback and self._sensor_debounce_pending_callback())

    def _scheduled_routine_waits_for_pending_override(self, routine: str) -> bool:
        """True (and logs) when a scheduled routine must wait on an unconfirmed manual change.

        Issue #1119 follow-up (owner decision): wake-up, bedtime and pre-cool wait while
        ``_override_confirm_pending`` is set, exactly as ``apply_classification()`` and both TOU
        pre-conditioning paths already do (#786 Fix 2). Before, they replaced the occupant's
        just-made change (``clear_manual_override(reason="morning_wakeup")`` etc. + band arm) --
        and with a door open the band arm's #629 guard then switched HVAC off. The confirm timer
        decides what happens next: a still-divergent change becomes a protected override (the
        routine then skips on ``DEFER_OVERRIDE``); a reverted one self-resolves and the next
        ``apply_classification()`` cycle arms the time-resolved band. Kept out of
        ``decide_scheduled_band_gate()``: its other callers already return on a pending confirm
        before reaching it, and ``classification_fsm`` / the harness consume its 5-input shape.
        """
        if not self._override_confirm_pending:
            return False
        self._deferred_while_pending = True
        _LOGGER.info(
            "Override confirmation pending (detected=%s at %s) — skipping %s",
            self._override_confirm_mode,
            self._override_confirm_time,
            routine,
        )
        return True

    async def _sync_paused_by_door_with_live_sensors(self) -> None:
        """Reconcile ``_paused_by_door`` with live, debounce-settled sensor state (Issue #620).

        ``_paused_by_door`` is normally only set by event-driven paths
        (``handle_door_window_open()`` on a fresh open, ``_exit_nat_vent()``'s sensor-open
        branch). A sensor that was already open *before* either of those ever ran leaves it
        ``False`` forever — so ``decide_scheduled_band_gate()``'s four callers
        (``apply_classification``/``handle_bedtime``/``handle_morning_wakeup``/``handle_pre_cool``)
        could write an active HVAC mode into an open window with no live check at all. Confirmed
        live: 2026-08-11 incident, a sensor open since bedtime with no fresh open event ever
        firing. Call this at the top of each of those four, before they build the gate's inputs.

        Issue #1119 (design gap since #620): leaves the system alone while a manual override or
        its pending confirmation is active. The occupant's mode wins for the grace period
        (grace-periods-spec §Manual Grace: a door/window does not pause HVAC during manual grace)
        and the designed moment to switch off is grace expiry with a sensor still open
        (``_on_grace_expired()`` re-pauses). Before this, wake-up / bedtime / pre-cool / both TOU
        pre-conditioning paths ran this re-check ahead of their own ``DEFER_OVERRIDE`` gate and
        switched the occupant's heat/cool off inside a grace CA had just announced. A grace with
        no manual override (fan-off / automation grace) does NOT block the re-check (D16).

        Issue #1211: the planned window period is the one exemption left here -- this lazy reconcile (no event,
        no occupant action) does not pause for an open sensor inside the period. The EVENT handlers no longer
        honor that exemption (``handle_door_window_open()`` runs the nat-vent gate and pauses when it refuses),
        so it is NOT "the same exception" they make; when the period ends,
        ``async_sync_after_planned_window_exit()`` runs this reconcile once so a window left open is paused.
        """
        if self._manual_change_protected():
            return  # the occupant owns the thermostat; grace expiry / the gate decide, not this
        if self._paused_by_door:
            return  # already paused
        if self._dashboard_resume_holds_open_window():
            # Issues #1312/#1314: the occupant's dashboard Resume is in effect (its manual grace, or its restore still
            # being re-sent before that grace starts). grace-periods-spec: no re-pause during a dashboard-resume
            # grace; grace expiry re-pauses a window still open.
            return
        if self._is_within_planned_window_period():
            return  # this lazy reconcile only: the event handlers decide (gate / pause) inside the period
        if not decide_open_sensor_hold(
            natural_vent_active=self._natural_vent_active,
            whf_owns_hvac=self.fan_owner.owns_hvac(),
            any_sensor_settled_open=self._any_monitored_sensor_settled_open(),
        ):
            return  # nat-vent/WHF owns this, or not open / only transiently open — do not pause on a blip
        await self._pause_for_door_window(
            entity_label="monitored door/window",
            reason=_R("reason_door_window_restore_time"),
            notify_message=i18n.Msg("notify.door_window_paused"),
            notify_type="door_window_pause",
            quiet=self._fan_session_about_to_take_over(caller="_sync_paused_by_door_with_live_sensors"),
        )

    def _set_door_window_pause_fields(self, *, entity_label: str, hvac_already_off: bool) -> None:
        """Write the door/window pause-state fields shared across every pause entry point.

        One definition of "what fields a door/window pause writes" for
        ``_pause_for_door_window()`` and ``_exit_nat_vent()``'s sensor-still-open
        branch — the latter used to hand-roll only ``_paused_by_door`` (plus its own
        ``_pre_pause_mode``), silently omitting ``_paused_with_hvac_already_off``/
        ``_paused_entity``/``_paused_since``. ``_paused_with_hvac_already_off`` feeds
        real control flow (``derive_door_window_lifecycle_state()`` uses it to tell
        ``PAUSED_ACTIVE`` from ``PAUSED_IDLE``); the other two are diagnostic-only
        (Activity Report "Settings" text via ``ai_skills_context.py``'s
        ``_render_paused_entity_settings()``).

        ``_pre_pause_mode`` is intentionally NOT written here — each caller derives
        it with its own state-read logic and writes it separately before calling
        this helper.
        """
        self._paused_by_door = True
        self._paused_with_hvac_already_off = hvac_already_off
        self._paused_entity = entity_label
        self._paused_since = dt_util.now()

    async def _pause_for_door_window_action(
        self, *, entity_label: str, reason: str, notify_message: str | i18n.Msg, notify_type: str, quiet: bool = False
    ) -> bool | None:
        """The HVAC-affecting half of a door/window pause (Issue #660 Step 6):
        thermostat mode capture, turning HVAC off (or noting it's already off),
        notifying, and emitting the "sensor_opened" event. Split out of the former
        monolithic ``_pause_for_door_window()`` so Group B callers
        (``handle_door_window_open()``, ``_re_pause_for_open_sensor()``) can run this
        action half unconditionally while deriving their resulting pause *flags*
        through the shared FSM dispatcher under their own event kind.

        Returns ``hvac_already_off``: ``False`` if HVAC was actively turned off (a
        real mode transition happened), ``True`` if HVAC was already off (pause flag
        only). Returns ``None`` if the thermostat state was unavailable/unknown — no
        pause happens at all in that case (disambiguated from ``hvac_already_off``,
        which only makes sense once a pause is actually occurring; the original
        monolithic method's ``return False`` for this case conflated the two).
        Also ``None`` in observe-only when the HVAC is running (Issue #1293): the off came
        back ``DRY_RUN``, nothing was paused, so nothing is recorded.
        """
        state = self.hass.states.get(self.climate_entity)
        mode = state.state if state else None
        if mode and mode not in ("off", "unavailable", "unknown"):
            _prev_pre_pause_mode = self._pre_pause_mode
            self._pre_pause_mode = mode
            with self._mode_change_context("pause"):
                _off_result = await self._set_hvac_mode(
                    "off", reason=_R("reason_pause_was_mode", reason=_nest(reason), mode=mode_w(str(mode)))
                )
            if _off_result is HvacCommandResult.DRY_RUN:
                # Issue #1293: observe-only sent nothing, so the HVAC keeps running and there is no pause to record.
                # Recording one (``_paused_by_door`` + a "heat→off" ``sensor_opened``) left Climate Advisor believing
                # the HVAC was paused: after the re-enable the pause guards skipped every write and the reconcile
                # (``_sync_paused_by_door_with_live_sensors``) saw "already paused", so the heat ran into the open
                # window until it closed. No pause now; the re-enable reconcile pauses for real.
                self._pre_pause_mode = _prev_pre_pause_mode
                _LOGGER.info(
                    "[DRY RUN] Door/window pause (%s) not recorded: thermostat stays %s (observe-only) role=%s",
                    entity_label,
                    mode,
                    self.role,
                )
                return None
            # Issue #1302: a FAILED / UNCONFIRMED Off keeps the pause (the window IS open and ``_pre_pause_mode`` is
            # what closing it restores) and re-sends the Off soon while the thermostat still reads an active mode.
            self._arm_open_window_off_retry(
                _off_result, reason=_R("reason_door_window_pause_entity", entity=entity_label)
            )
            if not quiet:
                await self._notify(notify_message, "Climate Advisor", notification_type=notify_type)
            if self._emit_event_callback:
                self._emit_event_callback(
                    "sensor_opened",
                    {"entity": entity_label, "result": "paused", "hvac_mode_change": f"{mode}→off"},
                )
            return False
        if mode == "off":
            # Issue #1132: HVAC was already off when this window opened, so there is nothing to
            # restore at close. Without this a stale value from an earlier pause that never
            # recorded (or never restored) survives here and the close would switch on a mode
            # the occupant had off. Skipped when a pause is already recorded: HVAC is off
            # *because we paused it*, and _pre_pause_mode is that pause's restore target
            # (reached via _re_pause_for_open_sensor()'s idempotent re-pause).
            if not self._paused_by_door:
                self._pre_pause_mode = None
            _LOGGER.info(
                "Door/window pause (%s): HVAC already off — pause flag set, no mode change needed",
                entity_label,
            )
            if self._emit_event_callback:
                self._emit_event_callback(
                    "sensor_opened",
                    {"entity": entity_label, "result": "paused"},
                )
            return True
        return None

    async def _pause_for_door_window(
        self, *, entity_label: str, reason: str, notify_message: str | i18n.Msg, notify_type: str, quiet: bool = False
    ) -> bool:
        """Pause HVAC for an open door/window, or mark paused if HVAC was already off.

        Issue #523: handle_door_window_open() and _re_pause_for_open_sensor() each used to
        hand-roll this off-vs-not-off branch separately, and drifted out of sync — the older
        handle_door_window_open() never set _paused_by_door when HVAC was already off,
        silently leaving the next apply_classification() cycle unguarded. Single source of
        truth for both call sites now.

        Issue #660 Step 6: thin wrapper over the split action half
        (``_pause_for_door_window_action()``) and flags half (the shared
        ``_resolve_door_window_pause_flags()`` dispatcher, kind=SENSOR_OPENED — the
        same event kind ``handle_door_window_open()`` uses under Step 7, since this
        is semantically the same "a door/window is open, pause" outcome). Kept
        callable for its own generic callers (``_apply_comfort_band()``'s guard,
        ``_sync_paused_by_door_with_live_sensors()``'s SYNC_RECONCILE-adjacent
        direct-pause path) — both automatically become FSM-authoritative-capable
        through this one shared wrapper rather than needing individual treatment.

        Issue #1142: SENSOR_OPENED means "the caller chose to pause" -- both real callers already
        independently confirmed nat-vent/WHF does NOT currently own HVAC before ever calling this method
        (see each caller's own guard), and the door/window FSM no longer re-derives the nat-vent gate.

        Returns True if HVAC was actively turned off (a real mode transition happened),
        False if HVAC was already off and only the pause flag was set (or if the
        thermostat state was unavailable/unknown and no pause happened at all).
        """
        hvac_already_off = await self._pause_for_door_window_action(
            entity_label=entity_label,
            reason=reason,
            notify_message=notify_message,
            notify_type=notify_type,
            quiet=quiet,
        )
        if hvac_already_off is None:
            return False

        from .door_window_fsm import DoorWindowFsmEventKind

        self._resolve_door_window_pause_flags(
            kind=DoorWindowFsmEventKind.SENSOR_OPENED,
            hvac_already_off=hvac_already_off,
        )
        # _paused_entity/_paused_since aren't part of _apply_door_window_fsm_state()'s
        # 2-field derivation (see its own docstring) — direct writes here, matching
        # what _set_door_window_pause_fields() would have written on the removed
        # legacy path.
        self._paused_entity = entity_label
        self._paused_since = dt_util.now()
        return not hvac_already_off

    async def handle_door_window_open(self, entity_id: str) -> None:
        """Handle a door/window being opened for longer than the debounce period.

        Called by the coordinator after the debounce period.
        """
        from .door_window_fsm import DoorWindowFsmEventKind

        async with self._decision_pass("handle_door_window_open"):
            # Issue #1142: the ONE start question, asked ONCE of the nat-vent FSM with this site's profile
            # (``NAT_VENT_START_WINDOW_OPEN``): a fresh open, hysteresis never applied, grace forced off (the grace
            # question is answered by the chain below from this same answer), asked from INACTIVE (a second window
            # opening during a live session must not route through the exit chain), start guards on, soft start
            # accepted (owner decision 2026-11-01: after the debounce the handler may start a soft-start session
            # directly instead of pausing first, D1).
            outdoor = self._last_outdoor_temp
            indoor = self._get_indoor_temp_f()
            _fsm_result = self._nat_vent_start_decision(NAT_VENT_START_WINDOW_OPEN, indoor=indoor, outdoor=outdoor)
            _fan_off_hold = self.fan_owner.off_hold_active()  # the occupant's off still in force (Issue #1205)
            # Issue #1142 (owner decision, rule 3): the only exception to "no heat/cool with a window open after the
            # debounce" is the occupant's manual override (the protected-change branch below). A grace Climate Advisor
            # started by its own action (``automation`` source: window-close resume, nat-vent exit resume, ...) is NOT
            # one, so it never holds the pause -- a window open past the debounce gets the same answer inside such a
            # grace as outside it (start when the nat-vent FSM says so, otherwise pause). The fan-off / blower-press
            # graces (#1172, #1201) never held it either.
            _automation_grace = bool(self._grace_active and self._last_resume_source == "automation")
            _grace_ignored = bool(
                self._grace_active and (self._grace_protects_no_hvac_on_change() or _automation_grace)
            )
            _start_viable = _fsm_result.to_state in (
                NatVentLifecycleState.ACTIVE_FULL_GATE,
                NatVentLifecycleState.ACTIVE_SOFT_START,
            )
            _start_veto = _fsm_result.veto
            # Issue #699: the reactivation lockout applies here too (an exit moments ago must not be undone by a
            # window opening against the same unmoved reading -- the same check the idle-open path uses).
            _locked_out = is_reactivation_locked_out(
                outdoor_exit_time=self._nat_vent_outdoor_exit_time,
                now=dt_util.now(),
                lockout_seconds=float(
                    self.config.get(CONF_NAT_VENT_REACTIVATION_LOCKOUT_S, NAT_VENT_REACTIVATION_LOCKOUT_S)
                ),
            )
            # The handler's real decision chain (Issue #1142): ``door_window_open_response`` owns the order of the
            # guards; this method only resolves their inputs and acts on the answer.
            _response = decide_door_open_response(
                DoorOpenResponseInputs(
                    paused_by_door=bool(self._paused_by_door),
                    manual_change_protected=self._manual_change_protected(),
                    grace_active=bool(self._grace_active),
                    grace_ignored=_grace_ignored,
                    start_viable=_start_viable,
                    start_vetoed=_start_veto is not None,
                    fan_off_hold_active=_fan_off_hold,
                    reactivation_locked_out=_locked_out,
                )
            )
            if _response is DoorOpenResponse.ALREADY_PAUSED_NOOP:
                return  # Already paused

            # Issue #1133 (design gap since #3, extends #1119 from an already-open window to a window that opens
            # LATER) and Issue #1148: the occupant's own change wins over an open window (owner rule 1), ahead of
            # every grace branch (``_grace_active`` is the wrong test -- with ``manual_grace_seconds=0`` a confirmed
            # override has no grace flag at all). Nat-vent cannot start over an override, so there is nothing left
            # to decide: do not pause. Switching off for the still-open window happens at the designed moment
            # instead -- grace expiry (``_on_grace_expired()`` clears the override, then
            # ``_re_pause_for_open_sensor()`` pauses) -- and, for a grace-less override, when it ends by another
            # path and the next scheduled routine's live re-check runs.
            if _response is DoorOpenResponse.PROTECTED_CHANGE_NOOP:
                self._note_deferred_to_protected_change()
                _LOGGER.info(
                    "Pause skipped: occupant's manual change protected entity=%s "
                    "override_active=%s confirm_pending=%s grace_active=%s",
                    entity_id,
                    self._manual_override_active,
                    self._override_confirm_pending,
                    self._grace_active,
                )
                return

            if _grace_ignored:
                # Issue #1172: the occupant's blower press turns no HVAC on, so its grace is no reason to hold off
                # the pause (owner rule 3, after the sensor debounce). The blower keeps running (#1180).
                # Issue #1201: same for a fan_off grace -- stopping a fan turns no HVAC on; the nat-vent start is
                # refused for as long as the fan-off hold lasts (#1006/#1205).
                _LOGGER.info(
                    "Door/window open (%s): %s grace does not hold off the pause — "
                    "HVAC stays off while a window is open (trigger=%s)",
                    entity_id,
                    "fan-off"
                    if self.fan_owner.grace_is_fan_off_grace()
                    else ("automation" if _automation_grace else "blower override"),
                    self._last_grace_trigger,
                )

            if _response is DoorOpenResponse.GRACE_SUPPRESSED:
                # Issue #655 / #1142 D3: the grace holds the pause UNLESS a fan session would really start now. That
                # is the nat-vent FSM's answer (the same one the start below acts on: forecast-peak/thermal-floor
                # guards, lockout and soft start included), not a temperature-only copy of the gate that said
                # "viable" and was then vetoed -- which paused the window inside the grace.
                _LOGGER.info(
                    "Door/window open (%s) but %s grace period active — not pausing (no fan session would "
                    "start now: veto=%s)",
                    entity_id,
                    self._last_resume_source,
                    _start_veto.reason if _start_veto is not None else None,
                )
                return

            # Issue #1211 (A3, owner decision O8b): the planned window period is NOT an early return here
            # any more. The one nat-vent entry gate decides: start nat-vent when it passes, pause right here when
            # it refuses. The planned window only exempts the lazy ``_sync_paused_by_door_with_live_sensors()``
            # reconcile (no event, no occupant action).
            if self._is_within_planned_window_period():
                _LOGGER.info(
                    "Door/window open (%s) during planned window period — running the nat-vent gate (day_type=%s)",
                    entity_id,
                    self._current_classification.day_type if self._current_classification else "unknown",
                )

            comfort_cool = float(comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL))
            nat_vent_delta = float(self.config.get(CONF_NATURAL_VENT_DELTA, DEFAULT_NATURAL_VENT_DELTA))
            nat_vent_threshold = comfort_cool + nat_vent_delta
            # Issue #1872 (fix C): print the floors the decision actually used. The window-open profile's gate reads
            # the plain comfort floor (``NatVentBand.comfort_floor``); the start veto holds the band's cycle-off point
            # when there is no cooling need. This line used to print the cycle-off point as the gate's floor.
            _band_dbg = self._nat_vent_band_now()
            comfort_heat = _band_dbg.off  # the start floor (the soft-start event's comfort_heat, unchanged)
            _gate_floor = (
                _band_dbg.off if NAT_VENT_START_WINDOW_OPEN.apply_reactivation_floor else _band_dbg.comfort_floor
            )
            _LOGGER.debug(
                "Nat vent gate check (%s): outdoor=%s indoor=%s gate_floor=%.1f start_floor=%.1f threshold=%.1f | "
                "dir=%s above_gate_floor=%s ceiling=%s veto=%s response=%s",
                entity_id,
                f"{outdoor:.1f}" if outdoor is not None else "unavailable",
                f"{indoor:.1f}" if indoor is not None else "unavailable",
                _gate_floor,
                _band_dbg.off,
                nat_vent_threshold,
                outdoor is not None and indoor is not None and outdoor < indoor,
                indoor is not None and indoor > _gate_floor,
                outdoor is not None and outdoor < nat_vent_threshold,
                _start_veto.reason if _start_veto is not None else None,
                _response.value,
            )
            if _response is DoorOpenResponse.PAUSE_FAN_OFF_HOLD:
                # Issue #1201 / #1006 / #1205: the occupant just stopped the fan -- leave it stopped.
                _LOGGER.info(
                    "Nat vent not started (%s): fan-off hold active (until %s) — fan stays off (Issue #1006), "
                    "pausing HVAC for the open window instead",
                    entity_id,
                    dt_util.as_local(self.fan_owner.off_hold_until).strftime("%H:%M")
                    if self.fan_owner.off_hold_until
                    else "?",
                )
            elif _response is DoorOpenResponse.PAUSE_REACTIVATION_LOCKOUT:
                _LOGGER.info(
                    "Nat vent reactivation via door/window open (%s) locked out — recent exit still within lockout",
                    entity_id,
                )
            _nat_vent_gate_entered = _response is DoorOpenResponse.START_NAT_VENT
            _vetoed_start = _response is DoorOpenResponse.PAUSE_START_VETOED
            if _vetoed_start and _start_veto is not None:
                self._report_nat_vent_start_veto(_start_veto, entity_id=entity_id)
            if _nat_vent_gate_entered:
                # Capture mode before nat_vent changes
                _old_mode_nv = self._thermostat_mode_now()

                _is_soft_start = _fsm_result.to_state == NatVentLifecycleState.ACTIVE_SOFT_START
                nat_vent_reason = (
                    _R("reason_nv_soft_start", outdoor=self._tp(outdoor), indoor=self._tp(indoor))
                    if _is_soft_start
                    else _R(
                        "reason_nv_start",
                        outdoor=self._tp(outdoor),
                        indoor=self._tp(indoor),
                        threshold=self._tp(nat_vent_threshold),
                    )
                )
                # Issue #1140 follow-up: a window opening while a nat-vent session is ALREADY live is not a
                # start decision. The session (and the WHF suppression that goes with it) stays until its own
                # exit path ends it; a fan command that did not take effect (SUPPRESSED, DISABLED,
                # rate-limited, overridden) must not tear it down through the start path -- that cleared
                # ``_natural_vent_active`` with no exit, no lockout and no suppression release, leaving the
                # thermostat off after the windows closed (the #618 stuck-off shape; same defect already on
                # main for RATE_LIMITED/OVERRIDDEN). Captured BEFORE the await: an override arriving
                # mid-await is the start path's own business (#706).
                _session_was_live = self._natural_vent_active
                # Issue #1876: a night start below the cycling on-point starts the session idle (fan off).
                _activation_result = await self._start_nat_vent_fan(
                    reason=nat_vent_reason, start_idle=_fsm_result.fan_should_be_active is False
                )
                # Project onto the FSM state that matches legacy's writes at this
                # site exactly: legacy only ever set _natural_vent_active = True
                # here, leaving _nat_vent_soft_start unchanged and _paused_by_door
                # untouched (guaranteed False already — this method returns early
                # at the top if _paused_by_door is True). Hardcoding
                # ACTIVE_FULL_GATE regardless of _fsm_result.to_state would
                # silently demote an in-flight soft-start session to full-gate on
                # a second window opening, which legacy never did.
                #
                # Issue #706 (Bug F): routed through
                # _apply_nat_vent_fsm_state_after_activation() rather than applying
                # this pre-await decision directly — a manual override arriving
                # during the await above must not be silently overwritten.
                _keep_live_session = _session_was_live and _activation_result in _NAT_VENT_ACTIVATION_NOT_APPLIED
                if _activation_result is FanCommandResult.DRY_RUN and not _session_was_live:
                    # Issue #1304 ("no paper sessions"): observe-only sent no fan-on, so no session starts and no
                    # "natural_ventilation" row is written. No pause either: the pause path would come back DRY_RUN
                    # too (#1293), and Climate Advisor would have ventilated, not paused.
                    self._apply_nat_vent_fsm_state_after_activation(_fsm_result.to_state, _activation_result)
                    _LOGGER.info(
                        "[DRY RUN] Nat vent would start (%s): outdoor %.1f°F < indoor %.1f°F — no fan command sent,"
                        " no session recorded (observe-only) role=%s",
                        entity_id,
                        outdoor,
                        indoor,
                        self.role,
                    )
                    return
                if _keep_live_session:
                    _LOGGER.info(
                        "Nat vent session kept on second window open (%s): fan command %s did not apply — "
                        "session and HVAC suppression unchanged (per-tick fan retry and the session's own "
                        "exit path own it)",
                        entity_id,
                        _activation_result.name,
                    )
                else:
                    # A live session keeps its own kind (a second window must not demote a soft start); a fresh
                    # start takes the FSM's answer (Issue #1142 D1: a soft start may start here).
                    self._apply_nat_vent_fsm_state_after_activation(
                        (
                            NatVentLifecycleState.ACTIVE_SOFT_START
                            if self._nat_vent_soft_start
                            else NatVentLifecycleState.ACTIVE_FULL_GATE
                        )
                        if _session_was_live
                        else _fsm_result.to_state,
                        _activation_result,
                    )
                if _activation_result in _NAT_VENT_NO_WORKING_FAN_RESULTS and not _keep_live_session:
                    # Issue #1140 (#1142 D1): no working fan (not configured, or refused at run time) ->
                    # no session was recorded; fall through to the HVAC pause below like any other open
                    # window (household rule 3).
                    _LOGGER.info(
                        "Nat vent not started (%s): fan command %s — no working fan, pausing HVAC instead",
                        entity_id,
                        _activation_result.name,
                    )
                else:
                    _LOGGER.info(
                        "Natural ventilation mode: outdoor %.1f°F < indoor %.1f°F,"
                        " outdoor ≤ target %.1f°F — %s, applying nat-vent HVAC state",
                        outdoor,
                        indoor,
                        nat_vent_threshold,
                        "session idle (fan waits for the on-point)"
                        if _activation_result is FanCommandResult.SESSION_IDLE
                        else "fan on",
                    )
                    _nv_hold = await self._apply_nat_vent_hvac_state()
                    if _is_soft_start and not _session_was_live and self._emit_event_callback:
                        # Same event the reactivation sites emit; BEFORE "sensor_opened" so that stays the last
                        # event at this instant (the golden harness maps it to "natural_ventilation").
                        self._emit_event_callback(
                            "nat_vent_soft_start_entered",
                            {
                                "outdoor": outdoor,
                                "indoor": indoor,
                                "outdoor_today_peak": self._facts(dt_util.now()).outdoor_today_peak,
                                "comfort_heat": comfort_heat,
                                "decline_margin_f": PEAK_DECLINE_MARGIN_F,
                            },
                        )
                    # Issue #1597: what the thermostat holds now (Off by the fan's suppression or the blower hold, or
                    # left alone and why) -- not the pre-#1142 "band-armed", which was never true for a fan session.
                    _sensor_opened_payload = {
                        "entity": entity_id,
                        "result": "natural_ventilation",
                        **nat_vent_start_fields(_old_mode_nv, _nv_hold),
                        **self._nat_vent_idle_start_fields(_activation_result),  # Issue #1876
                    }
                    # Issue #1140: claim a fan transition only when the fan command really ran. A deferred
                    # (rate-limited) or overridden command still reports the window hand-off as before -- the
                    # golden issue-392-natvent-ceiling-oscillation asserts on that event; whether those two
                    # should stop reporting is a follow-up owner decision (plans/1142-door-window-decision.md).
                    if _activation_result is FanCommandResult.EXECUTED:
                        _sensor_opened_payload["fan_mode_change"] = _fan_transition_text(self.config, activating=True)
                    if self._emit_event_callback:
                        self._emit_event_callback("sensor_opened", _sensor_opened_payload)
                    return

            if _response is DoorOpenResponse.PAUSE:
                _LOGGER.info(
                    "Nat vent not started (%s): outdoor=%s indoor=%s — "
                    "primary gates failed (dir=%s floor=%s ceiling=%s) — proceeding to HVAC pause check",
                    entity_id,
                    f"{outdoor:.1f}" if outdoor is not None else "unavailable",
                    f"{indoor:.1f}" if indoor is not None else "unavailable",
                    outdoor is not None and indoor is not None and outdoor < indoor,
                    indoor is not None and indoor > _gate_floor,
                    outdoor is not None and outdoor < nat_vent_threshold,
                )

            debounce_minutes = self.config.get(CONF_SENSOR_DEBOUNCE, DEFAULT_SENSOR_DEBOUNCE_SECONDS) // 60
            friendly_name = entity_id.split(".")[-1].replace("_", " ").title()
            # Issue #660 Step 7: calls the action half directly (instead of going
            # through the _pause_for_door_window() wrapper) and derives its own flags
            # under its own event kind (SENSOR_OPENED — same kind the wrapper already
            # used for this outcome, no change in FSM behavior, just explicit routing
            # matching this method's Group B role). No change to any decision logic
            # above this point — both Phase 2 guards, the grace real-gate, and the
            # planned-window check stay byte-for-byte unchanged.
            hvac_already_off = await self._pause_for_door_window_action(
                entity_label=entity_id,
                reason=_R("reason_door_window_open_entity", entity=entity_id),
                notify_message=i18n.Msg(
                    "notify.door_window_paused_named", name=friendly_name, minutes=debounce_minutes
                ),
                notify_type="door_window_pause",
            )
            if hvac_already_off is not None:
                # Issue #1132: the legacy decision above already chose PAUSE (the nat-vent
                # gate was rejected, or a Phase 2 guard skipped it, or an override/grace
                # exemption fell through). The FSM's own simplified SENSOR_OPENED gate can
                # disagree (e.g. it cannot see the forecast-peak/thermal-floor guards or a
                # manual override) and would answer NAT_VENT_ELIGIBLE/GRACE_SUPPRESSED,
                # recording no pause while HVAC was just turned off. Same contract as
                # _pause_for_door_window(): tell the FSM the gate is ruled out.
                self._resolve_door_window_pause_flags(
                    kind=DoorWindowFsmEventKind.SENSOR_OPENED,
                    hvac_already_off=hvac_already_off,
                )
                self._paused_entity = entity_id
                self._paused_since = dt_util.now()

    async def handle_all_doors_windows_closed(self) -> None:
        """Resume HVAC after all monitored doors/windows are closed."""
        async with self._decision_pass("handle_all_doors_windows_closed"):
            was_nat_vent = self._natural_vent_active
            was_paused = self._paused_by_door
            # Issue #1212 (F3): a start deferred for the toggle floor because a window opened is abandoned now that
            # every sensor is closed (no pause ever recorded, so the pause-end clear never fires). Cleared first, so a
            # stop this pass defers for the exit below is not mistaken for it (activate only).
            # Reason label: with a pause recorded this close IS the pause ending (the #1205 log line keys on it).
            self.fan_owner.clear_fan_deferral_record(
                "activate", "door_pause_ended" if was_paused else "all_doors_windows_closed"
            )
            if self._emit_event_callback:
                self._emit_event_callback(
                    "sensor_all_closed",
                    {
                        "was_paused": was_paused,
                        "was_nat_vent": was_nat_vent,
                        # Issue #504 / Issue #957: lets the Activity Report show the correct
                        # fan-off transition on this row — _exit_nat_vent() suppresses
                        # fan_owner.deactivate()'s own event (Issue #411) since this event is its
                        # "caller emits its own specific event" contract. fan_mode_change is
                        # only meaningful when nat-vent was actually active (the fan actually
                        # changed state here).
                        "fan_device": _fan_device_label(self.config),
                        "fan_mode_change": (
                            _fan_transition_text(self.config, activating=False) if was_nat_vent else None
                        ),
                    },
                )

            # Handle natural ventilation mode cleanup (sensors closed while in nat vent).
            # Issue #418: routed through the canonical _exit_nat_vent() choke point (Issue
            # #411) instead of hand-rolling the pause/grace decision here — this was one of
            # 2 remaining sites bypassing it. _exit_nat_vent() restores the pre-fan HVAC mode
            # and starts a grace period; the classification-aware re-arm this branch used to
            # do inline now happens when that grace period expires, via
            # _apply_current_scheduled_state() -> apply_classification() (up to
            # DEFAULT_AUTOMATION_GRACE_SECONDS later, not instantly — an accepted tradeoff for
            # unification, see #418). The "sensor_all_closed" event emitted above already
            # satisfies _exit_nat_vent()'s "caller emits its own specific event" contract.
            if self._natural_vent_active:
                await self._exit_nat_vent(reason=_R("reason_door_closed_ending_nv"))
                # Issue #1144: this early return used to be the whole story. A fan that
                # _exit_nat_vent() could not stop (an RF-timer override blocks its deactivation, or the
                # toggle floor deferred it) kept running for up to 5 minutes against a sealed house.
                await self.whf_safety.enforce_locked("sensor_closed", sealed_confirmed=True)
                return

            # Fix D (Issue #277): whole-house fan running outside nat-vent must stop
            # when all sensors close — otherwise it draws outdoor air through a closed
            # envelope, counteracting HVAC and wasting energy for the occupant.
            # Issue #882: routed through the shared sealed-house guard so this also covers
            # a manually/RF-remote-overridden WHF session (fan_owner.override_active), not just
            # a CA-owned one (fan_owner.active) — the prior fan_owner.active-only check left an
            # override session invisible to this shutoff entirely.
            # Issue #1144: the sealed-house guard is now the shared WHF safety enforcer. The debounced
            # sensor-closed event already confirmed the close (sealed_confirmed). emit_event=False:
            # this transition is reported via sensor_all_closed above.
            await self.whf_safety.enforce_locked("sensor_closed", emit_event=False, sealed_confirmed=True)

            if not self._paused_by_door:
                # Issue #1132: no pause recorded -> nothing to restore; never let a stale value survive.
                self._pre_pause_mode = None
                return

            from .door_window_fsm import DoorWindowFsmEventKind

            # Issue #660 Step 4 / #757 Phase 6 Step 4: routed through the shared,
            # unconditionally FSM-authoritative dispatcher. The restore-or-clear action
            # below is driven by self._pre_pause_mode's own truthiness, the same input
            # the FSM's ALL_SENSORS_CLOSED transition consults (pre_pause_mode_active,
            # Step 2's fix), so they agree on when to act.
            _paused_entity_before = self._paused_entity
            self._resolve_door_window_pause_flags(kind=DoorWindowFsmEventKind.ALL_SENSORS_CLOSED)
            self._paused_entity = None
            self._paused_since = None
            if self._pre_pause_mode:
                await self._restore_comfort_after_door_window_close(
                    restore_mode=self._pre_pause_mode,
                    trigger="sensor_closed_resume",
                )
            elif _paused_entity_before == "nat-vent-exit" and self._current_classification:
                # Issue #1068: nat-vent ended with the window still open and the thermostat Off
                # (cooled to the floor / hot ceiling exit), so _exit_nat_vent() stored
                # _pre_pause_mode=None. Gated on the nat-vent-exit pause so this handler does
                # not arm a thermostat the occupant left Off by choice (the periodic cycle
                # still behaves as it always did).
                await self._restore_comfort_after_door_window_close(
                    restore_mode=None,
                    trigger="sensor_closed_resume",
                )
            self._pre_pause_mode = None

    async def _restore_comfort_after_door_window_close(self, *, restore_mode: str | None, trigger: str) -> None:
        """Shared door/window-closed restore: optional blind mode restore, comfort write, grace.

        ``restore_mode`` is the pre-pause HVAC mode (None for the Issue #1068 nat-vent-exit
        case where the thermostat was Off and the comfort resolver must re-arm it).
        """
        if self._manual_change_protected():
            self._note_deferred_to_protected_change()
            # The occupant's change is live (confirmed, or inside its confirmation window), so the door closing must
            # not replace it with Climate Advisor's own setpoint, and a 5-minute automation grace must not replace
            # their manual grace. Nothing is written (see below).
            #
            # Issue #1165: the occupant's OWN Off (a mode change to Off, pending or confirmed) is the newest word and
            # is kept: no mode comes back (the write used to turn heat/cool on over it, minutes before their manual
            # pause ended). (A setpoint change while the thermostat is Off is no override at all, Issue #1325, so it
            # never reaches here.)
            # Issue #1325: nothing is written here. The only protected change that can meet a recorded pause is the
            # occupant's own Off (a mode change to heat/cool during a pause discards the pause record in
            # ``handle_manual_override_during_pause()``; a setpoint-only change on the Off thermostat is ignored). The
            # old "restore the pre-pause mode at the occupant's setpoint" write (#1131) and its re-send chain (#1313)
            # served only that ignored setpoint change and are gone.
            _LOGGER.info(
                "Comfort restore skipped: occupant's manual change protected (nothing written, no automation grace) "
                "restore_mode=%s occupant_off=%s override_active=%s confirm_pending=%s grace_active=%s",
                restore_mode,
                self._protected_change_is_occupant_off(),
                self._manual_override_active,
                self._override_confirm_pending,
                self._grace_active,
            )
            return

        # Issue #1066 (item 5): deliberately a blind mode restore BEFORE the comfort write.
        # The restored mode is the selector's "gap memory": a paused thermostat reads
        # Off/unknown and the selector would fall back to the day-type default family in the
        # hysteresis gap. If indoor moved across a margin during the pause, the selector's
        # follow-up write in _set_temperature_for_mode() corrects the mode in the same call.
        if restore_mode and not self._zone_mode_allowed(restore_mode):
            # Issue #1699: the mode the house was in before the pause is one the zone cannot use now (an outdoor
            # lockout or the season engaged meanwhile). No blind restore of it: the selector write below arms the side
            # that is available.
            _LOGGER.info(
                "Door/window closed: blind restore of %s skipped — unavailable in this zone now; the comfort restore"
                " picks the mode",
                restore_mode,
            )
            restore_mode = None
        with self._mode_change_context("restore"):
            mode_result = None
            if restore_mode:
                mode_result = await self._set_hvac_mode(
                    restore_mode,
                    reason=_R("reason_door_closed_restoring_mode", mode=mode_w(restore_mode)),
                )
            write_result = None
            if self._current_classification:
                write_result = await self._set_temperature_for_mode(
                    self._current_classification,
                    reason=_R("reason_door_closed_restoring_comfort"),
                )
        self._start_automation_grace_unless_restore_unsent(trigger, mode_result, write_result)
        _LOGGER.info(
            "Door/window closed: comfort restore dispatched "
            "(restore_mode=%s, rearmed_from_off=%s, write_result=%s, indoor=%s)",
            restore_mode,
            restore_mode is None,
            write_result,
            self._get_indoor_temp_f(),
        )

    async def check_natural_vent_conditions(self) -> None:
        """Re-evaluate natural ventilation vs pause when temperatures change.

        Called by coordinator on each _async_update_data when sensors are open.
        Mirrors the monitoring logic in tools/simulate.py ClimateSimulator.
        """
        async with self._decision_pass("check_natural_vent_conditions"):
            # Issue #523: _paused_by_door alone is no longer a reliable "HVAC was actively
            # interrupted" signal — handle_door_window_open()/_pause_for_door_window() now
            # correctly set it even when HVAC was already off (nothing to interrupt, no
            # grace/resume timer ever starts). Without _actively_paused, that flag-only case
            # would permanently block this idle-open re-evaluation loop below (Issue #244/
            # #402/#504) since nothing else would ever re-trigger it.
            _actively_paused = self._paused_by_door and not self._paused_with_hvac_already_off
            if not (_actively_paused or self._natural_vent_active):
                # Comfort-ceiling override (Issue #134): if grace is active and indoor has
                # risen above comfort_cool, allow re-evaluation so nat-vent can engage.
                # Grace still blocks rapid door-open/close cycling below the comfort ceiling.
                # Issue #1205: that override is for CA's OWN graces only -- never the occupant's fan-off hold.
                _indoor = self._get_indoor_temp_f()
                _cool = float(comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL))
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
                _hvac_state_244 = self.hass.states.get(self.climate_entity)
                _hvac_action_244 = (
                    str(_hvac_state_244.attributes.get("hvac_action", "")).lower() if _hvac_state_244 else ""
                )
                if self.source_router is not None:  # Issue #1546: a compressor running on either source counts
                    _hvac_action_244 = self.zone_hvac_action() or ""
                _hvac_off_244 = (
                    _hvac_state_244 is None
                    or getattr(_hvac_state_244, "state", "off") == "off"
                    or not is_hvac_compressor_active(_hvac_action_244)
                )
                if self.source_router is not None:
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
                _sensor_open_244 = self._any_monitored_sensor_open()
                _locked_out_244 = is_reactivation_locked_out(
                    outdoor_exit_time=self._nat_vent_outdoor_exit_time,
                    now=dt_util.now(),
                    lockout_seconds=float(
                        self.config.get(CONF_NAT_VENT_REACTIVATION_LOCKOUT_S, NAT_VENT_REACTIVATION_LOCKOUT_S)
                    ),
                )
                # Issue #1289: "is the house open?" is asked PER SENSOR -- one sensor reading open (not dark,
                # #1181) past its OWN delay suffices. The old house-wide ``not _sensor_debounce_pending`` let a
                # second door inside its delay hide a window open for hours and postponed free cooling.
                _settled_open_1289 = self._any_monitored_sensor_open_and_settled()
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
                _idle_open = _sensor_open_244 and _settled_open_1289 and not self._grace_active and not _locked_out_244
                # Issue #1205: the #134 overheat bypass is for CA's own graces; the occupant's fan-off hold wins.
                # ONE predicate (nat_vent_fsm.overheat_bypasses_grace) shared with the FSM's grace short-circuit.
                _hot_bypass = _overheat_bypasses_grace(
                    grace_active=self._grace_active,
                    fan_off_hold_active=self.fan_owner.off_hold_active(),
                    indoor=_indoor,
                    comfort_cool=_cool,
                )
                if self.fan_owner.off_hold_active():
                    self.fan_owner.log_fan_off_hold_beats_ceiling_bypass(indoor=_indoor, comfort_cool=_cool)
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
                            ("grace_active", self._grace_active),
                            ("reactivation_lockout", _locked_out_244),
                        )
                        if active
                    ]
                    self._log_nat_vent_eval(
                        "skipped",
                        _blockers or ["precondition_not_met"],
                        **(
                            {
                                "grace": self._grace_log_fields(
                                    self._last_grace_trigger, self._last_resume_source, self._grace_end_time
                                )
                            }
                            if self._grace_active
                            else {}
                        ),
                        indoor=_indoor,
                        outdoor=self._last_outdoor_temp,
                        comfort_cool=_cool,
                        paused_by_door=self._paused_by_door,
                    )
                    return

            outdoor = self._last_outdoor_temp
            # Issue #608: computed unconditionally (not only inside the
            # `if self._natural_vent_active:` exit-chain block below) because the
            # later paused-reactivation-lockout check also reads it, matching the
            # original code's own unconditional read at its outdoor-rise-exit site.
            indoor = self._get_indoor_temp_f()
            comfort_cool = float(comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL))
            nat_vent_delta = float(self.config.get(CONF_NATURAL_VENT_DELTA, DEFAULT_NATURAL_VENT_DELTA))
            threshold = comfort_cool + nat_vent_delta

            # Issue #134: comfort-ceiling re-entry during grace — neither flag is True but
            # indoor has risen above comfort_cool. Check nat-vent conditions directly.
            # (_actively_paused computed above — same value, condition unchanged in between.)
            if not (_actively_paused or self._natural_vent_active):
                _indoor = self._get_indoor_temp_f()
                _comfort_heat = self._nat_vent_reactivation_floor()
                _hysteresis = float(self.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F))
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
                _fsm_result = self._nat_vent_start_decision(NAT_VENT_START_IDLE_OPEN, indoor=_indoor, outdoor=outdoor)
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
                    _reeval_mode_before = self._thermostat_mode_now()
                    _activation_result = await self._start_nat_vent_fan(
                        start_idle=_fsm_result.fan_should_be_active is False,  # Issue #1876
                        reason=_R(
                            "reason_nv_reengaged",
                            outdoor=self._tp(outdoor),
                            indoor=self._tp(_indoor),
                            hysteresis=self._tdp(_hysteresis),
                            heat=self._tp(_comfort_heat),
                            threshold=self._tp(threshold),
                        ),
                    )
                    # Preserve _paused_by_door across the apply: legacy's
                    # `self._natural_vent_active = True` write at this site never
                    # touched _paused_by_door, but _apply_nat_vent_fsm_state()'s
                    # projection unconditionally clears it (it only reads True from
                    # PAUSED_REACTIVATION_LOCKOUT). Without this, a caller that enters
                    # here with _paused_by_door=True (e.g. also
                    # _paused_with_hvac_already_off=True) would flip to
                    # _paused_by_door=False, an incoherent pair legacy never produced.
                    #
                    # Issue #706 (Bug F): routed through
                    # _apply_nat_vent_fsm_state_after_activation() — an override
                    # arriving during the await above must not be silently overwritten.
                    # Issue #1205: a same-handler restore is not the pause ending.
                    with self._holding_door_pause():
                        self._apply_nat_vent_fsm_state_after_activation(_to_state, _activation_result)
                    # Issue #1140: no working fan -> no session and nothing to report. (Deferred and
                    # overridden commands keep their pre-#1140 reporting; see handle_door_window_open().)
                    # Issue #1304: observe-only (DRY_RUN) sent nothing and recorded no session -> no row either.
                    if _activation_result not in _NAT_VENT_NO_WORKING_FAN_RESULTS | {FanCommandResult.DRY_RUN}:
                        _reeval_hold = await self._apply_nat_vent_hvac_state()
                        # Issue #244: emit so the re-evaluation activation is visible in the
                        # event log / timeline / AI report (previously this path was silent).
                        # Issue #1606: with what the thermostat holds now, like the window-open start row.
                        if self._emit_event_callback:
                            self._emit_event_callback(
                                "sensor_opened",
                                {
                                    "entity": "natural_vent_reeval",
                                    "result": "natural_ventilation",
                                    "trigger": "open_door_reeval",
                                    **nat_vent_start_fields(_reeval_mode_before, _reeval_hold),
                                    **self._nat_vent_idle_start_fields(_activation_result),  # Issue #1876
                                },
                            )
                elif _to_state == NatVentLifecycleState.ACTIVE_SOFT_START:
                    _LOGGER.info(
                        "Nat-vent soft-start entered: outdoor %.1f°F <= indoor %.1f°F,"
                        " past today's peak %.1f°F by >= %.1f°F, indoor > comfort_heat %.1f°F",
                        outdoor,
                        _indoor,
                        self._facts(dt_util.now()).outdoor_today_peak or 0.0,
                        PEAK_DECLINE_MARGIN_F,
                        _comfort_heat,
                    )
                    _activation_result = await self._start_nat_vent_fan(
                        reason=_R("reason_nv_soft_start", outdoor=self._tp(outdoor), indoor=self._tp(_indoor)),
                        start_idle=_fsm_result.fan_should_be_active is False,  # Issue #1876
                    )
                    # Preserve _paused_by_door across the apply — see the matching
                    # comment on the ACTIVE_FULL_GATE branch above for the rationale.
                    # Issue #706 (Bug F): same override-race guard as the
                    # ACTIVE_FULL_GATE branch above.
                    # Issue #1205: a same-handler restore is not the pause ending.
                    with self._holding_door_pause():
                        self._apply_nat_vent_fsm_state_after_activation(_to_state, _activation_result)
                    if _activation_result not in _NAT_VENT_NO_WORKING_FAN_RESULTS | {FanCommandResult.DRY_RUN}:
                        await self._apply_nat_vent_hvac_state()
                        if self._emit_event_callback:
                            self._emit_event_callback(
                                "nat_vent_soft_start_entered",
                                {
                                    "outdoor": outdoor,
                                    "indoor": _indoor,
                                    "outdoor_today_peak": self._facts(dt_util.now()).outdoor_today_peak,
                                    "comfort_heat": _comfort_heat,
                                    "decline_margin_f": PEAK_DECLINE_MARGIN_F,
                                },
                            )
                else:
                    # Issue #1095: the FSM said no — previously silent.
                    self._log_nat_vent_not_engaged(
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
            # ``self._nat_vent_soft_start:`` block below (formerly gated on
            # ``_natvent_fsm_authoritative`` too) for the surviving single path.

            # Issue #608 (Block 5 Phase 2): the 4-check priority-ordered exit chain
            # (comfort-floor, away-ceiling, outdoor-rise, ceiling-threshold)
            # previously inline here now lives in
            # nat_vent_exit.decide_nat_vent_exit() — same conditions, same
            # priority order, differentially validated (tests/test_nat_vent_exit.py
            # + unchanged golden/pending assertions on these exact exit events).
            # Side effects (fan/HVAC calls, event emission, logging) stay here;
            # only the branching condition moved.
            if self._natural_vent_active:
                comfort_heat = float(comfort_setting(self.config, "comfort_heat", DEFAULT_COMFORT_HEAT))
                indoor = self._get_indoor_temp_f()
                if indoor is not None and comfort_cool is not None and indoor > comfort_cool:
                    if self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) == FAN_MODE_HVAC:
                        # Issue #1142 D7: blower mode never cools into an open window (the AC-assist band and the
                        # ODE ceiling guard's escalation are both off while ventilating); the remedy is the
                        # occupant's: close the windows.
                        await self._advise_close_windows_if_too_warm()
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
                if self._nat_vent_soft_start:
                    from .nat_vent_fsm import NatVentFsmEvent, NatVentFsmEventKind
                    from .nat_vent_fsm import transition as _nat_vent_transition

                    _fsm_current_state = self.nat_vent_lifecycle_state
                    _fsm_inputs = self._build_nat_vent_fsm_inputs(now=dt_util.now(), indoor=indoor, outdoor=outdoor)
                    _fsm_result = _nat_vent_transition(
                        _fsm_current_state, NatVentFsmEvent(kind=NatVentFsmEventKind.TICK, inputs=_fsm_inputs)
                    )
                    if (
                        _fsm_current_state == NatVentLifecycleState.ACTIVE_SOFT_START
                        and _fsm_result.to_state == NatVentLifecycleState.ACTIVE_FULL_GATE
                    ):
                        self._nat_vent_soft_start = False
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
                        sleep_heat=float(self.config.get(CONF_SLEEP_HEAT, comfort_heat)),
                        in_sleep_window=_in_sleep_window(dt_util.now(), self.config),
                        hysteresis=float(self.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F)),
                        comfort_cool=comfort_cool,
                        nat_vent_delta=nat_vent_delta,
                        occupancy_mode=self._occupancy_mode,
                        manual_override_active=self._manual_override_active,
                        manual_override_mode=self._manual_override_mode,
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
                    # does NOT call _exit_nat_vent() here: that function's sensors-closed
                    # branch restores fan_owner.pre_fan_hvac_mode (the mode captured BEFORE nat-vent
                    # started) via _set_hvac_mode(), which has no override awareness of its
                    # own and would silently overwrite the user's just-set mode right back —
                    # the exact bug this fix closes. Release suppression without writing any
                    # mode; the thermostat already reads the user's chosen mode and that's
                    # exactly where it should stay.
                    _LOGGER.info(
                        "Nat-vent exit: manual override to %s conflicts with WHF — ending free"
                        " cooling session (indoor %.1f°F)",
                        self._manual_override_mode,
                        indoor if indoor is not None else 0.0,
                    )
                    await self._stand_down_whf_for_override_conflict(
                        mode=self._manual_override_mode,
                        indoor_temp=indoor,
                        event_source=None,
                    )
                    return

                if (
                    exit_decision.reason == NatVentExitReason.COMFORT_FLOOR
                    and self._any_monitored_sensor_settled_open()
                ):
                    # Issue #1142 D4 (mirror of the fast loop, which already routes this exit through
                    # _exit_nat_vent()): with a window still open the comfort restore below would write heat/cool
                    # into it (rule 3) and record no pause. The choke point ends the session, records the window
                    # pause and leaves the thermostat Off; closing the window re-arms comfort in one write.
                    _LOGGER.info(
                        "Natural vent exit (comfort floor, window still open): indoor %.1f°F ≤ floor %.1f°F --"
                        " pausing instead of restoring comfort",
                        indoor,
                        exit_decision.vent_floor,
                    )
                    await self._exit_nat_vent(
                        reason=_R(
                            "reason_nv_exit_why",
                            why=i18n.Msg(
                                "activity.reason_why_indoor_le_comfort_floor",
                                indoor=self._tp(indoor),
                                floor=self._tp(exit_decision.vent_floor),
                            ),
                        ),
                        set_outdoor_exit_time=True,
                        event_type="nat_vent_comfort_floor_exit",
                        event_payload={
                            "indoor_temp": indoor,
                            "comfort_heat": exit_decision.vent_floor,
                            "fan_device": _fan_device_label(self.config),
                            "fan_mode_change": _fan_transition_text(self.config, activating=False),
                        },
                    )
                    return

                if exit_decision.reason == NatVentExitReason.COMFORT_FLOOR:
                    # Issue #1605: routed through the shared _exit_nat_vent() choke point (windows closed here; the
                    # window-open case is the branch above). It used to hand-roll the exit and, on a fan-off deferred
                    # by the 5-minute floor (#641), still restored and started the "nat_vent_exit_resume" grace with
                    # the session live -- the #1141 defect _exit_nat_vent() already fixed. The choke point applies the
                    # #1141 rule (restore + grace only once the session ended; a deferral is recorded and retried),
                    # the occupant-change protection (#1147), the observe-only rule (#1304), the reactivation lockout
                    # (#739: set_outdoor_exit_time) and the #821 family dwell, and emits the row after the decision.
                    # Issue #1066 (F4) / #1208: with a classification the selector writes mode + setpoint in one
                    # switch, so the blind pre-fan mode replay is skipped (no cool-then-heat double write).
                    await self._exit_nat_vent(
                        reason=_R(
                            "reason_nv_exit_why",
                            why=i18n.Msg(
                                "activity.reason_why_indoor_le_comfort_floor",
                                indoor=self._tp(indoor),
                                floor=self._tp(exit_decision.vent_floor),
                            ),
                        ),
                        set_outdoor_exit_time=True,
                        event_type="nat_vent_comfort_floor_exit",
                        event_payload={
                            "indoor_temp": indoor,
                            "comfort_heat": exit_decision.vent_floor,
                            "fan_mode_change": _fan_transition_text(self.config, activating=False),
                            "fan_device": _fan_device_label(self.config),
                        },
                        replay_pre_fan_mode=not self._current_classification,
                    )
                    return

                if exit_decision.reason == NatVentExitReason.AWAY_CEILING:
                    _LOGGER.info(
                        "Nat-vent away-mode ceiling exit: indoor %.1fF >= comfort_cool %.1fF while away",
                        indoor,
                        comfort_cool,
                    )
                    if self._any_monitored_sensor_settled_open():
                        # Issue #1142 D8: with a window still open this exit used to stop the fan and let the
                        # restore send `cool` at the comfort setpoint into it (never the away setback, no pause
                        # recorded). Same as the outdoor-rise exit: end the session, record the window pause, leave
                        # the thermostat Off; the away setback lands when the window closes.
                        await self._exit_nat_vent(
                            reason=_R("reason_nv_away_ceiling_window_open"),
                            set_outdoor_exit_time=True,
                            event_type="nat_vent_away_ceiling_exit",
                            event_payload={
                                "indoor": indoor,
                                "comfort_cool": comfort_cool,
                                "fan_device": _fan_device_label(self.config),
                            },
                        )
                        return
                    # Issue #757 Phase 6 Step 5 fix: arms the same reactivation-lockout
                    # timer every other exit reason already arms (via _exit_nat_vent()'s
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
                    self._nat_vent_outdoor_exit_time = dt_util.now()
                    self.heat_or_cool.arm_comfort_family("cooling", dt_util.now())  # Issue #821 Design §4
                    _away_ceiling_result = await self.fan_owner.deactivate(reason=_R("reason_nv_away_ceiling"))
                    # Issue #931: flags clear only once the result above is known — see
                    # _end_nat_vent_session().
                    self._end_nat_vent_session(_away_ceiling_result)
                    if _away_ceiling_result is FanCommandResult.DRY_RUN:
                        return  # Issue #1304: observe-only sent no stop; the session continues, no exit row
                    # Do NOT pause -- just let away setback handle HVAC
                    # Issue #649: skip emitting a duplicate report for a repeat block within
                    # an already-reported deferral window (same reasoning as _exit_nat_vent()'s
                    # centralized handling — this branch doesn't route through that function,
                    # since away-mode ceiling exit intentionally has no pause/grace machinery).
                    if self._emit_event_callback and _away_ceiling_result is not FanCommandResult.RATE_LIMITED_DUP:
                        _away_ceiling_payload = {
                            "indoor": indoor,
                            "comfort_cool": comfort_cool,
                            "fan_device": _fan_device_label(self.config),
                        }
                        if _away_ceiling_result is FanCommandResult.RATE_LIMITED_NEW:
                            _away_ceiling_payload["fan_mode_change"] = self.fan_owner.deferred_fan_mode_change_marker()
                        self._emit_event_callback("nat_vent_away_ceiling_exit", _away_ceiling_payload)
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
                    await self._exit_nat_vent(
                        reason=_R(
                            "reason_nv_exit_airflow_reversed",
                            why=i18n.Msg(
                                "activity.reason_why_outdoor_ge_indoor",
                                outdoor=self._tp(outdoor),
                                indoor=self._tp(indoor),
                            ),
                        ),
                        set_outdoor_exit_time=True,
                        event_type="nat_vent_outdoor_rise_exit",
                        event_payload={
                            "outdoor": outdoor,
                            "indoor": indoor,
                            "fan_device": _fan_device_label(self.config),
                            "fan_mode_change": _fan_transition_text(self.config, activating=False),
                        },
                    )
                    return

                if exit_decision.reason == NatVentExitReason.CEILING_THRESHOLD:
                    # Issue #411: routing this through _exit_nat_vent() is an intentional behavior
                    # change, not a no-op refactor -- this path previously never captured
                    # _pre_pause_mode before pausing (unlike the door-open pause path). It now does,
                    # via _exit_nat_vent()'s sensor-open branch.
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
                    await self._exit_nat_vent(
                        reason=_R(
                            "reason_nv_exit_outdoor_above_threshold",
                            outdoor=self._tp(outdoor),
                            threshold=self._tp(threshold),
                        ),
                        set_outdoor_exit_time=True,
                        event_type="nat_vent_outdoor_rise_exit",
                        event_payload={
                            "outdoor": outdoor,
                            "indoor": indoor,
                            "fan_device": _fan_device_label(self.config),
                            "fan_mode_change": _fan_transition_text(self.config, activating=False),
                        },
                    )
                    return

            if self._paused_by_door and (outdoor is None or indoor is None):
                # Issue #1095: used to fall off the end of the method with no trace.
                self._log_nat_vent_eval(
                    "skipped",
                    ["temperature_unavailable"],
                    paused_by_door=True,
                    indoor=indoor,
                    outdoor=outdoor,
                )
            if self._paused_by_door and outdoor is not None and indoor is not None:
                hysteresis = float(self.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F))
                lockout_s = float(
                    self.config.get(CONF_NAT_VENT_REACTIVATION_LOCKOUT_S, NAT_VENT_REACTIVATION_LOCKOUT_S)
                )
                comfort_heat = self._nat_vent_reactivation_floor()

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
                _fsm_result = self._nat_vent_start_decision(
                    NAT_VENT_START_PAUSED_REACTIVATION, indoor=indoor, outdoor=outdoor
                )
                _to_state = _fsm_result.to_state

                _starts = _to_state in (NatVentLifecycleState.ACTIVE_FULL_GATE, NatVentLifecycleState.ACTIVE_SOFT_START)
                if _starts and self._no_live_open_sensor_for_start():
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
                    if self._nat_vent_outdoor_exit_time is not None:
                        elapsed = seconds_since(self._nat_vent_outdoor_exit_time, now=_lockout_check_now)
                        _LOGGER.debug(
                            "Nat vent paused-by-door: lockout active — %.0fs elapsed of %.0fs (%.0fs remaining)",
                            elapsed,
                            lockout_s,
                            lockout_s - elapsed,
                        )
                    # Issue #1095: the DEBUG line above is per-tick detail; this is the INFO-on-change record.
                    self._log_nat_vent_not_engaged(
                        _to_state,
                        indoor=indoor,
                        outdoor=outdoor,
                        comfort_heat=comfort_heat,
                        comfort_cool=float(comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL)),
                        nat_vent_delta=float(self.config.get(CONF_NATURAL_VENT_DELTA, DEFAULT_NATURAL_VENT_DELTA)),
                        hysteresis=hysteresis,
                        threshold=threshold,
                    )
                    return

                if _to_state == NatVentLifecycleState.ACTIVE_FULL_GATE:
                    # Issue #706 (Bug F): route through
                    # _apply_nat_vent_fsm_state_after_activation() — an override
                    # arriving during the await below must not be silently
                    # overwritten by this pre-await _to_state decision.
                    # Issue #1132 (mirror of #931): the pause is cleared below ONLY when the
                    # activation was applied (a nat-vent session is recorded).
                    _applied, _activation_result = await self._activate_fan_for_paused_reactivation(
                        _to_state,
                        reason=_R(
                            "reason_nv_activated_paused",
                            outdoor=self._tp(outdoor),
                            indoor=self._tp(indoor),
                            hysteresis=self._tdp(hysteresis),
                            threshold=self._tp(threshold),
                        ),
                        outdoor=outdoor,
                        indoor=indoor,
                        start_idle=_fsm_result.fan_should_be_active is False,  # Issue #1876
                    )
                    if not _applied:
                        return

                    from .door_window_fsm import DoorWindowFsmEventKind

                    self._resolve_door_window_pause_flags(kind=DoorWindowFsmEventKind.PAUSED_NAT_VENT_REACTIVATED)
                    if self._emit_event_callback:
                        self._emit_event_callback(
                            "nat_vent_reactivated_while_paused",
                            {
                                "outdoor": outdoor,
                                "indoor": indoor,
                                "threshold": threshold,
                                **self._nat_vent_idle_start_fields(_activation_result),  # Issue #1876
                            },
                        )
                    self._paused_entity = None
                    self._paused_since = None
                    _LOGGER.info(
                        "Natural vent activated: outdoor %.1f°F < indoor %.1f°F − %.1f°F hysteresis,"
                        " outdoor ≤ threshold %.1f°F while paused",
                        outdoor,
                        indoor,
                        hysteresis,
                        threshold,
                    )
                    await self._apply_nat_vent_hvac_state()
                elif _to_state == NatVentLifecycleState.ACTIVE_SOFT_START:
                    # Issue #706 (Bug F): same override-race guard as the
                    # ACTIVE_FULL_GATE branch above.
                    _applied, _activation_result = await self._activate_fan_for_paused_reactivation(
                        _to_state,
                        reason=_R("reason_nv_soft_start_paused", outdoor=self._tp(outdoor), indoor=self._tp(indoor)),
                        outdoor=outdoor,
                        indoor=indoor,
                        start_idle=_fsm_result.fan_should_be_active is False,  # Issue #1876
                    )
                    if not _applied:
                        return

                    from .door_window_fsm import DoorWindowFsmEventKind

                    self._resolve_door_window_pause_flags(kind=DoorWindowFsmEventKind.PAUSED_NAT_VENT_REACTIVATED)
                    if self._emit_event_callback:
                        self._emit_event_callback(
                            "nat_vent_reactivated_while_paused",
                            {
                                "outdoor": outdoor,
                                "indoor": indoor,
                                "threshold": threshold,
                                **self._nat_vent_idle_start_fields(_activation_result),  # Issue #1876
                            },
                        )
                    self._paused_entity = None
                    self._paused_since = None
                    _LOGGER.info(
                        "Nat-vent soft-start activated while paused: outdoor %.1f°F <= indoor %.1f°F,"
                        " past today's peak %.1f°F by >= %.1f°F",
                        outdoor,
                        indoor,
                        self._facts(dt_util.now()).outdoor_today_peak or 0.0,
                        PEAK_DECLINE_MARGIN_F,
                    )
                    if self._emit_event_callback:
                        self._emit_event_callback(
                            "nat_vent_soft_start_entered",
                            {
                                "outdoor": outdoor,
                                "indoor": indoor,
                                "outdoor_today_peak": self._facts(dt_util.now()).outdoor_today_peak,
                                "comfort_heat": comfort_heat,
                                "decline_margin_f": PEAK_DECLINE_MARGIN_F,
                            },
                        )
                    await self._apply_nat_vent_hvac_state()
                else:
                    # Issue #1095: was a DEBUG-only line with hand-computed floor/ceiling flags; now the same
                    # reasons + INFO-on-change as the idle-open path.
                    self._log_nat_vent_not_engaged(
                        _to_state,
                        indoor=indoor,
                        outdoor=outdoor,
                        comfort_heat=comfort_heat,
                        comfort_cool=float(comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL)),
                        nat_vent_delta=float(self.config.get(CONF_NATURAL_VENT_DELTA, DEFAULT_NATURAL_VENT_DELTA)),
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
        nat-vent SESSION stays active (_natural_vent_active=True) and HVAC suppression is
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
        async with self._decision_pass("nat_vent_temperature_check"):
            if not self._natural_vent_active:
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
            _fan_mode_nvtc = self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
            if _fan_archetype_requires_open_sensor(_fan_mode_nvtc) and not self._any_monitored_sensor_open():
                _LOGGER.warning(
                    "Nat-vent session force-closed: _natural_vent_active was True but no"
                    " monitored sensor is open — ending session instead of cycling fan",
                )
                await self._exit_nat_vent(reason=_R("reason_nv_force_closed"))
                return

            comfort_heat = float(comfort_setting(self.config, "comfort_heat", DEFAULT_COMFORT_HEAT))
            comfort_cool = float(comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL))
            hysteresis = float(self.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F))
            sleep_heat = float(self.config.get(CONF_SLEEP_HEAT, comfort_heat))
            in_sleep_window = _in_sleep_window(dt_util.now(), self.config)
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
            nat_vent_delta_nvtc = float(self.config.get(CONF_NATURAL_VENT_DELTA, DEFAULT_NATURAL_VENT_DELTA))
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
                    occupancy_mode=self._occupancy_mode,
                    manual_override_active=self._manual_override_active,
                    manual_override_mode=self._manual_override_mode,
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
                # Away-mode ceiling exit is intentionally NOT routed through _exit_nat_vent()
                # here either — same documented exclusion as check_natural_vent_conditions()'s
                # own AWAY_CEILING branch and _exit_nat_vent()'s own docstring ("a different
                # concept with no pause/grace state machine"). Mirrors that branch's exact
                # side effects at this new call site.
                if _exit_reason == NatVentExitReason.AWAY_CEILING:
                    _LOGGER.info(
                        "Nat-vent away-mode ceiling exit via temp-check: indoor %.1f°F >= comfort_cool %.1f°F"
                        " while away",
                        current_temp,
                        comfort_cool,
                    )
                    if self._any_monitored_sensor_settled_open():
                        # Issue #1142 D8: see check_natural_vent_conditions()'s matching AWAY_CEILING branch.
                        await self._exit_nat_vent(
                            reason=_R("reason_nv_away_ceiling_temp_check_window_open"),
                            set_outdoor_exit_time=True,
                            event_type="nat_vent_away_ceiling_exit",
                            event_payload={
                                "indoor": current_temp,
                                "comfort_cool": comfort_cool,
                                "fan_device": _fan_device_label(self.config),
                                "source": "temp_check",
                            },
                        )
                        return
                    # Issue #757 Phase 6 Step 5 fix: see check_natural_vent_conditions()'s
                    # matching AWAY_CEILING branch for the full incident this closes —
                    # arms the same reactivation lockout every other exit reason already
                    # arms, since this branch bypasses _exit_nat_vent()'s choke point too.
                    self._nat_vent_outdoor_exit_time = dt_util.now()
                    self.heat_or_cool.arm_comfort_family("cooling", dt_util.now())  # Issue #821 Design §4
                    _away_result = await self.fan_owner.deactivate(reason=_R("reason_nv_away_ceiling_temp_check"))
                    # Issue #931: flags clear only once the result above is known — see
                    # _end_nat_vent_session() (this site already captured the result for
                    # its event-emission check below, but previously never used it to gate
                    # the flag clear itself).
                    self._end_nat_vent_session(_away_result)
                    if _away_result is FanCommandResult.DRY_RUN:
                        return  # Issue #1304: observe-only sent no stop; the session continues, no exit row
                    if self._emit_event_callback and _away_result is not FanCommandResult.RATE_LIMITED_DUP:
                        _away_temp_check_payload = {
                            "indoor": current_temp,
                            "comfort_cool": comfort_cool,
                            "fan_device": _fan_device_label(self.config),
                            "source": "temp_check",
                        }
                        if _away_result is FanCommandResult.RATE_LIMITED_NEW:
                            _away_temp_check_payload["fan_mode_change"] = (
                                self.fan_owner.deferred_fan_mode_change_marker()
                            )
                        self._emit_event_callback("nat_vent_away_ceiling_exit", _away_temp_check_payload)
                    return

                if _exit_reason == NatVentExitReason.MANUAL_OVERRIDE_CONFLICT:
                    # Issue #714: same bypass as check_natural_vent_conditions()'s own branch —
                    # deliberately not routed through _exit_nat_vent(), whose sensors-closed
                    # path would restore fan_owner.pre_fan_hvac_mode (captured before nat-vent started)
                    # via _set_hvac_mode(), overwriting the user's just-set mode right back.
                    _LOGGER.info(
                        "Nat-vent exit: manual override to %s conflicts with WHF via temp-check —"
                        " ending free cooling session (indoor %.1f°F)",
                        self._manual_override_mode,
                        current_temp,
                    )
                    await self._stand_down_whf_for_override_conflict(
                        mode=self._manual_override_mode,
                        indoor_temp=current_temp,
                        event_source="temp_check",
                    )
                    return

                # Remaining 3 reasons all route through the canonical _exit_nat_vent() choke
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
                        indoor=self._tp(current_temp),
                        floor=self._tp(_floor_for_log),
                    )
                    _event_type = "nat_vent_comfort_floor_exit"
                    _payload: dict[str, Any] = {
                        "indoor_temp": current_temp,
                        "comfort_heat": _floor_for_log,
                        "source": "temp_check",
                        "fan_device": _fan_device_label(self.config),
                        "fan_mode_change": _fan_transition_text(self.config, activating=False),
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
                                outdoor=self._tp(_outdoor_log),
                                indoor=self._tp(current_temp),
                            ),
                        )
                        if _exit_reason == NatVentExitReason.OUTDOOR_RISE
                        else _R("reason_detail_ceiling_threshold", outdoor=self._tp(_outdoor_log))
                    )
                    _event_type = "nat_vent_outdoor_rise_exit"
                    _payload = {
                        "outdoor": outdoor,
                        "indoor": current_temp,
                        "source": "temp_check",
                        "fan_device": _fan_device_label(self.config),
                        "fan_mode_change": _fan_transition_text(self.config, activating=False),
                    }
                    _set_outdoor_exit_time = True

                _LOGGER.info(
                    "Nat-vent hard exit [%s] via temp-check (%s): %s — ending session",
                    _context,
                    _exit_reason.value,
                    _log_detail,
                )
                await self._exit_nat_vent(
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
                    fan_hardware_active=self.fan_owner.active,
                )
            )
            _should_be_active = cycling_decision.fan_should_be_active
            _outdoor_rise_blocked = cycling_decision.outdoor_rise_blocked

            if self.fan_owner.active and not _should_be_active:
                _LOGGER.info(
                    "Nat-vent cycling [%s]: target=%.1f°F, off=%.1f°F, on=%.1f°F (fan_device=%s)"
                    " — indoor %.1f°F ≤ off_threshold, cycling fan off, session remains active",
                    _context,
                    nat_vent_target,
                    off_threshold,
                    on_threshold,
                    _fan_device_label(self.config),
                    current_temp,
                )
                _cycling_off_result = await self.fan_owner.deactivate(
                    reason="nat_vent_cycling_off", restore_hvac=False, emit_event=False
                )
                if (
                    self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) != FAN_MODE_DISABLED
                    and self._emit_event_callback
                    and _cycling_off_result is not FanCommandResult.RATE_LIMITED_DUP
                    and _cycling_off_result is not FanCommandResult.DRY_RUN  # Issue #1304: nothing sent
                ):
                    _cycling_off_payload = {
                        "indoor_temp": current_temp,
                        "off_threshold": off_threshold,
                        "target": nat_vent_target,
                        "fan_device": _fan_device_label(self.config),
                    }
                    if _cycling_off_result is FanCommandResult.RATE_LIMITED_NEW:
                        _cycling_off_payload["fan_mode_change"] = self.fan_owner.deferred_fan_mode_change_marker()
                    self._emit_event_callback("nat_vent_fan_off", _cycling_off_payload)
                return

            if (
                not self.fan_owner.active
                and _should_be_active
                and (
                    self._outdoor_air_blocks_fan_start(starter="nat_vent_cycling")  # Issue #1867
                    or self._humid_air_blocks_fan_start(starter="nat_vent_cycling")
                )
            ):
                # Issue #1691 (#1507 H1, D4 start-only): the session stays active, but the fan is not switched back
                # on into humid outdoor air; the next cycling check retries (the guard is re-asked every time).
                return

            if not self.fan_owner.active and _should_be_active:
                _LOGGER.info(
                    "Nat-vent cycling [%s]: target=%.1f°F, off=%.1f°F, on=%.1f°F (fan_device=%s)"
                    " — indoor %.1f°F ≥ on_threshold, outdoor=%.1f°F, cycling fan on",
                    _context,
                    nat_vent_target,
                    off_threshold,
                    on_threshold,
                    _fan_device_label(self.config),
                    current_temp,
                    outdoor if outdoor is not None else 0.0,
                )
                _cycling_on_result = await self.fan_owner.activate(reason="nat_vent_cycling_on", emit_event=False)
                if (
                    self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) != FAN_MODE_DISABLED
                    and self._emit_event_callback
                    and _cycling_on_result is not FanCommandResult.RATE_LIMITED_DUP
                    and _cycling_on_result is not FanCommandResult.DRY_RUN  # Issue #1304: nothing sent
                ):
                    _cycling_on_payload = {
                        "indoor_temp": current_temp,
                        "outdoor_temp": outdoor,
                        "on_threshold": on_threshold,
                        "target": nat_vent_target,
                        "fan_device": _fan_device_label(self.config),
                    }
                    if _cycling_on_result is FanCommandResult.RATE_LIMITED_NEW:
                        _cycling_on_payload["fan_mode_change"] = self.fan_owner.deferred_fan_mode_change_marker()
                    self._emit_event_callback("nat_vent_fan_on", _cycling_on_payload)
                return

            if not self.fan_owner.active and not _should_be_active and _outdoor_rise_blocked:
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
        ca_fan_active = self._fan_running
        if not ca_fan_active:
            _LOGGER.debug(
                "Fan thermostat check: trigger=%s indoor=%s outdoor=%s active=%s decision=keep",
                trigger,
                f"{indoor:.1f}" if indoor is not None else "unavailable",
                f"{outdoor:.1f}" if outdoor is not None else "unavailable",
                False,
            )
            return

        if self.fan_owner.override_active:
            if self.fan_owner.remote_timer_hours is not None:
                # Issue #486: this is the second suppression choke point (fan_thermostat_check
                # never reaches fan_owner.deactivate() when overridden — it returns "keep" directly),
                # so it needs its own log line mirroring the one in fan_owner.deactivate() for the
                # absolute-timer behavior to be observable regardless of which guard fires.
                # Issue #585: INFO, not WARNING — the RF-timer mutex is working correctly here,
                # not malfunctioning; WARNING is reserved for actual anomalies/clamps/guard-fires.
                _LOGGER.info(
                    "Fan thermostat cycle-off suppressed by active RF remote timer (%sh):"
                    " trigger=%s indoor=%s outdoor=%s",
                    self.fan_owner.remote_timer_hours,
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

        comfort_heat = float(comfort_setting(self.config, "comfort_heat", DEFAULT_COMFORT_HEAT))
        hysteresis_ftc = float(self.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F))
        in_sleep_window = _in_sleep_window(dt_util.now(), self.config)
        sleep_heat_ftc = float(self.config.get(CONF_SLEEP_HEAT, comfort_heat))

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
            natural_vent_active=self._natural_vent_active,
            manual_override_active=self._manual_override_active,
            manual_override_mode=self._manual_override_mode,
            archetype_requires_open_sensor=_fan_archetype_requires_open_sensor(
                str(self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED))
            ),
        )

        # Issue #731 Phase 5: routed through fan_owner.resolve_fan_fsm_state(). Per
        # fan_fsm.py's own _transition_on_thermostat_check_tick() docstring, this kind
        # deliberately never projects onto to_state (the real routing below —
        # _exit_nat_vent()/fan_owner.deactivate() event-type selection, HVAC-restore-vs-pause
        # decisions — stays entirely in the shell); this reads thermostat_outcome off
        # the returned transition.
        from .fan_fsm import FanFsmEventKind

        _thermostat_check_origin_state = self.fan_owner.lifecycle_state

        _thermostat_transition = self.fan_owner.resolve_fan_fsm_state(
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
        # (`_exit_nat_vent()`'s `set_outdoor_exit_time=True`) every sustain-confirmed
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
            and not self._natural_vent_active
            and self._floor_skip_logged_for != self.fan_owner.on_since
            and decide_fan_thermostat_check(replace(inputs, archetype_requires_open_sensor=True))
            is not FanThermostatOutcome.KEEP
        ):
            self._floor_skip_logged_for = self.fan_owner.on_since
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
            # Issue #714: deliberately not routed through _exit_nat_vent() — its
            # sensors-closed branch restores fan_owner.pre_fan_hvac_mode (captured before nat-vent
            # started) via _set_hvac_mode(), which has no override awareness of its own
            # and would silently overwrite the user's just-set mode right back.
            _LOGGER.info(
                "Fan thermostat check: manual override to %s conflicts with WHF —"
                " ending free cooling session (indoor %.1f°F)",
                self._manual_override_mode,
                indoor if indoor is not None else 0.0,
            )
            await self._stand_down_whf_for_override_conflict(
                mode=self._manual_override_mode,
                indoor_temp=indoor,
                event_source="fan_thermostat_check",
            )
            return

        if outcome is FanThermostatOutcome.STOP_VIA_NAT_VENT_EXIT:
            # Issue #418: actually routed through the canonical nat-vent outdoor-rise
            # exit now (previously this comment claimed it did, but the code hand-rolled
            # _natural_vent_active/_paused_by_door/fan_owner.deactivate itself — which set
            # _paused_by_door=True while still restoring HVAC via fan_owner.deactivate()'s
            # default restore_hvac=True, contradicting the pause semantics, and never
            # captured _pre_pause_mode or checked whether a sensor was genuinely still
            # open). _exit_nat_vent() gets all three right, mirroring
            # check_natural_vent_conditions()'s equivalent outdoor-rise-exit call site.
            stop_reason = _R(
                "reason_stop_airflow_reversed",
                why=i18n.Msg(
                    "activity.reason_why_outdoor_ge_indoor", outdoor=self._tp(outdoor), indoor=self._tp(indoor)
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
            await self._exit_nat_vent(
                reason=_R("reason_nv_exit_fast_loop", why=_nest(stop_reason)),
                set_outdoor_exit_time=True,
                event_type="nat_vent_outdoor_rise_exit",
                event_payload={
                    "outdoor": outdoor,
                    "indoor": indoor,
                    "fan_device": _fan_device_label(self.config),
                    "fan_mode_change": _fan_transition_text(self.config, activating=False),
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
                    "activity.reason_why_outdoor_ge_indoor", outdoor=self._tp(outdoor), indoor=self._tp(indoor)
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
            _was_nat_vent = self._natural_vent_active
            if _was_nat_vent:
                _event_type = "nat_vent_outdoor_rise_exit"
                _event_payload: dict[str, Any] = {
                    "outdoor": outdoor,
                    "indoor": indoor,
                    "fan_device": _fan_device_label(self.config),
                    "fan_mode_change": _fan_transition_text(self.config, activating=False),
                }
            else:
                _event_type = "fan_deactivated"
                _event_payload = {
                    "reason": _R("reason_fan_thermostat_check", why=_nest(stop_reason)),
                    "fan_mode": self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
                    "fan_device": _fan_device_label(self.config),
                }
            # Issue #641: same treatment as STOP_VIA_NAT_VENT_EXIT above and
            # check_natural_vent_conditions()'s OUTDOOR_RISE exit — this branch's own
            # docstring already documents it as "the exact same boundary condition,"
            # just reached via the tick-level Check 1 path instead of the 30-min cycle.
            # Arm the same lockout so outdoor hovering near the indoor boundary can't
            # flip-flop this exit against reactivation any more than its sibling can.
            await self._exit_nat_vent(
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
                "activity.reason_why_indoor_le_comfort_floor", indoor=self._tp(indoor), floor=self._tp(vent_floor_ftc)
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
        # _natural_vent_active — restore_hvac defaulted to True with no check of live sensor
        # state (the exact incident this issue is about: WHF stops here, and the pre-suppression
        # HVAC mode gets restored into a window that's still open). _exit_nat_vent() already
        # clears _natural_vent_active/_nat_vent_soft_start itself and checks the sensor before
        # deciding whether to restore or pause — same single choke point as the two branches
        # above. This branch fires for ANY CA-owned fan (nat-vent or not, e.g. min-runtime
        # cycling) — only label the event nat-vent-specific when one genuinely was active,
        # mirroring the same distinction made for STOP_DEACTIVATE above.
        _was_nat_vent_floor = self._natural_vent_active
        if _was_nat_vent_floor:
            _event_type = "nat_vent_comfort_floor_exit"
            _event_payload = {
                "indoor_temp": indoor,
                "comfort_heat": vent_floor_ftc,
                "fan_mode_change": _fan_transition_text(self.config, activating=False),
                "fan_device": _fan_device_label(self.config),
            }
        else:
            _event_type = "fan_deactivated"
            _event_payload = {
                "reason": _R("reason_fan_thermostat_check", why=_nest(stop_reason)),
                "fan_mode": self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
                "fan_device": _fan_device_label(self.config),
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
        await self._exit_nat_vent(
            reason=_R("reason_fan_thermostat_check", why=_nest(stop_reason)),
            set_outdoor_exit_time=True,
            event_type=_event_type,
            event_payload=_event_payload,
        )

    def _nat_vent_lockout_status(self, now: datetime) -> tuple[float, float] | None:
        """Elapsed/remaining seconds of the reactivation lockout, or ``None`` if not armed.

        Shared by every call site that needs to log lockout timing (Issue #790) —
        one place to compute ``(elapsed, remaining)`` from ``_nat_vent_outdoor_exit_time``
        instead of each site re-deriving the same subtraction.
        """
        if self._nat_vent_outdoor_exit_time is None:
            return None
        lockout_s = float(self.config.get(CONF_NAT_VENT_REACTIVATION_LOCKOUT_S, NAT_VENT_REACTIVATION_LOCKOUT_S))
        elapsed = seconds_since(self._nat_vent_outdoor_exit_time, now=now)
        return elapsed, lockout_s

    def _note_automation_grace_start(self, trigger: str) -> None:
        """Self-report a repeating automation grace: >=3 starts of the same trigger within 60 min."""
        now = dt_util.now()
        starts = [t for t in self._grace_churn_starts.get(trigger, []) if seconds_since(t, now=now) < 3600]
        starts.append(now)
        self._grace_churn_starts[trigger] = starts
        last = self._grace_churn_last_emit.get(trigger)
        if len(starts) < 3 or (last is not None and seconds_since(last, now=now) < 6 * 3600):
            return
        self._grace_churn_last_emit[trigger] = now
        self._emit_engine_incident(
            "grace_churn",
            {
                "trigger": trigger,
                "count": len(starts),
                "window_minutes": 60,
                "first_time": starts[0].isoformat(),
                "last_time": starts[-1].isoformat(),
                "fan_mode_config": self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
            },
        )

    def _discard_pause_record_for_manual_change(self) -> None:
        """Drop the door/window pause record because the occupant's own thermostat change replaces it.

        MANUAL_OVERRIDE_DURING_PAUSE lands on NORMAL from PAUSED_ACTIVE/PAUSED_IDLE, or GRACE from
        PAUSED_DURING_GRACE (grace left running) (Issue #594 Phase R, Step 0 / #757 Phase 6 Step 4);
        the pause entity/time/pre-pause mode go with it. Shared by ``handle_manual_override_during_pause()``
        and the ``_re_pause_for_open_sensor()`` early return (Issue #1156).
        """
        from .door_window_fsm import DoorWindowFsmEventKind

        self._resolve_door_window_pause_flags(kind=DoorWindowFsmEventKind.MANUAL_OVERRIDE_DURING_PAUSE)
        self._paused_entity = None
        self._paused_since = None
        self._pre_pause_mode = None

    async def handle_manual_override_during_pause(
        self,
        *,
        old_mode: str | None = None,
        new_mode: str | None = None,
        classification_mode: str | None = None,
    ) -> None:
        """Handle when user manually turns HVAC on during a sensor pause.

        Called by the coordinator when it detects a thermostat mode change
        from 'off' to something else while paused_by_door is True.
        """
        # Issue #721: investigated re-sourcing this to _dispatched_paused_by_door.
        # Rejected — every real production writer keeps the mirror in lockstep
        # (Finding 1's write-site audit), but 14+ existing tests
        # (test_resume_from_pause.py, test_manual_override_respect.py, etc.) set
        # engine._paused_by_door = True directly, bypassing the dispatcher, then
        # call this method immediately — the same direct-attribute-assignment
        # fixture convention whose incompatibility with dispatcher-mirror reads
        # was already discovered and reverted once for the FSM input builders
        # (see _dispatched_paused_by_door's declaration comment in __init__).
        # Re-sourcing here would reproduce that exact regression. Stays canonical.
        if not self._paused_by_door:
            return
        _LOGGER.info("Manual HVAC override detected during door/window pause")

        self._discard_pause_record_for_manual_change()
        from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind

        # Start confirmation period — wait before formally accepting the override
        self.start_override_confirmation(
            source="pause",
            event_kind=_OGFEventKind.MANUAL_OVERRIDE_DURING_PAUSE,
            old_mode=old_mode,
            new_mode=new_mode,
            classification_mode=classification_mode,
        )

    async def resume_from_pause(self) -> str | None:
        """Resume HVAC from contact sensor pause (user-initiated via dashboard).

        Clears the pause, restores the current classification's HVAC mode
        (not pre_pause_mode, since classification may have changed), and
        starts a manual override grace period to prevent immediate re-pause.

        Issue #1306: in observe-only (the restore came back ``DRY_RUN``) the pause is still
        cleared but no grace starts -- see the comment at the grace start below.

        Returns the restored mode string, or None if not currently paused.
        """
        # Issue #721: see handle_manual_override_during_pause()'s matching comment —
        # same test-fixture-breaking reason to keep this canonical, not dispatched.
        if not self._paused_by_door:
            return None

        _LOGGER.info("User resumed HVAC from door/window pause via dashboard")

        from .door_window_fsm import DoorWindowFsmEventKind

        # Issue #594 Phase R, Step 0 / #757 Phase 6 Step 4: routed through the shared,
        # unconditionally FSM-authoritative dispatcher — same shape as
        # handle_manual_override_during_pause()'s call. DASHBOARD_RESUME lands
        # unconditionally on GRACE from either origin state, matching the unconditional
        # _start_grace_period() call below regardless of origin.
        self._resolve_door_window_pause_flags(kind=DoorWindowFsmEventKind.DASHBOARD_RESUME)
        self._paused_entity = None
        self._paused_since = None
        self._pre_pause_mode = None
        _resumed_from_pause_before = self._resumed_from_pause
        self._resumed_from_pause = True

        restore_mode = None
        _mode_result: HvacCommandResult | None = None
        _temp_result: HvacCommandResult | None = None
        if not self.dry_run:
            # Issue #1312: the Resume is in effect while its restore is in flight (no timer yet). A refresh that runs
            # during the await (a failed write requests one) must not re-pause the open window the occupant resumed.
            self._end_pending_restore()
            self._pending_restore = PendingRestore(
                target=None, trigger="dashboard_resume", reason="dashboard resume", kind="dashboard_resume"
            )
        if self._current_classification:
            restore_mode = self._current_classification.hvac_mode
            if restore_mode:
                # Issue #1066 (F4): for heat/cool no blind _set_hvac_mode(restore_mode) first -- on a
                # hot day it would write cool and the selector call below heat a few ms later; the
                # selector call writes mode + setpoint in one explicit switch. Other modes
                # (heat_cool/auto) have no selector write, so the restore stays (Issue #284).
                # Issue #1208: the old ``restore_mode != "off"`` guard (Issue #47) assumed an "off" label meant
                # "leave HVAC off". It does not: on a warm/mild day the comfort band is armed, so a dashboard resume
                # must restore it. What the guard rightly prevented -- a BLIND ``set_hvac_mode("off")`` -- stays
                # prevented: "off" is excluded from the blind write below, the selector write resolves the family.
                # Issue #1699: nor a band mode (heat_cool / auto) while one side is unavailable in this zone.
                if restore_mode not in ("heat", "cool", "off") and self._zone_mode_allowed(restore_mode):
                    _mode_result = await self._set_hvac_mode(
                        restore_mode,
                        reason=_R("reason_user_resumed_door_window"),
                    )
                with self._mode_change_context("restore"):
                    _temp_result = await self._set_temperature_for_mode(
                        self._current_classification,
                        reason=_R("reason_user_resumed_door_window"),
                    )

        # Issue #1306 (owner decision 2026-11-03, "clear pause, no grace"): in observe-only the restore above comes
        # back DRY_RUN -- nothing reached the thermostat. The occupant's Resume still ends the pause belief (they said
        # they no longer want it), but no manual grace starts for a restore that was never sent, and the "resumed --
        # door/window override" Status wording (``_resumed_from_pause``) is not claimed. Re-enabling automation
        # re-applies the plan (#1296) and re-pauses for a window still open (#1293 reconcile). With automation on this
        # is unchanged. Results other than DRY_RUN keep the existing semantics (#1302).
        if self.dry_run is True and all(
            r is None or r is HvacCommandResult.DRY_RUN for r in (_mode_result, _temp_result)
        ):
            self._resumed_from_pause = _resumed_from_pause_before
            _LOGGER.info(
                "[DRY RUN] Dashboard resume: door/window pause cleared, restore to %s not sent and no manual grace "
                "started (observe-only) role=%s",
                restore_mode,
                self.role,
            )
            return restore_mode

        from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind

        _trigger = "dashboard_resume"
        # Issue #1312 (owner decision 2026-11-03, "same as #1308"): the pause stays cleared (the occupant asked for
        # that), but a restore that came back FAILED, or UNCONFIRMED with the thermostat not reading it, is re-sent on
        # the bounded 15/60/300 s chain and the MANUAL grace starts only once it lands (an UNCONFIRMED that landed
        # starts it now). ``resume_restore_pending`` tells the API not to claim a grace while it waits.
        _decisive = next((r for r in (_temp_result, _mode_result) if r is not None), None)
        if self._hold_restore_until_landed(
            _trigger,
            _decisive,
            target=getattr(self, "_last_commanded_hvac_mode", None),
            reason="dashboard resume",
            kind="dashboard_resume",
        ):
            _LOGGER.info("Dashboard resume: the restore did not land -- re-sending it; manual grace waits for it")
            return restore_mode
        self._end_pending_restore()
        if self._start_grace_period_action("manual", trigger=_trigger):
            self._resolve_override_grace_fsm_state(kind=_OGFEventKind.DASHBOARD_RESUME)
        return restore_mode

    def _legacy_set_grace_flags(self, trigger: str) -> None:
        """The 2-line flag computation ``_start_grace_period()`` always used to perform
        inline (Issue #664). Issue #757 Phase 6 Step 3: no longer passed as a ``legacy``
        closure to ``_resolve_override_grace_fsm_state()`` — that dispatcher is now
        unconditionally FSM-authoritative and never calls this method. Its only
        remaining caller is the dead-but-kept-for-reference ``_confirm_override()``
        (see its own docstring) — not called from any real production call site.
        """
        self._grace_active = True
        self._grace_protects_override = trigger in _GRACE_TRIGGERS_PROTECTING_OVERRIDE

    def _start_grace_period_action(
        self, source: str, trigger: str = "", duration_override: float | None = None
    ) -> bool:
        """Real side effect only: cancel any prior timer, resolve duration/should_notify,
        schedule the real grace-expiry ``async_call_later``, and write every
        non-FSM-derived bookkeeping field (Issue #664). Deliberately does NOT write
        ``_grace_active``/``_grace_protects_override`` — the two flags
        ``override_grace_fsm.py`` models — so a caller can genuinely choose which
        computation determines those two, exclusively, via
        ``_resolve_override_grace_fsm_state()``, instead of this method silently
        overwriting whatever the dispatcher just decided.

        Returns True if grace actually started (a real timer now exists), False if grace
        is disabled (``decide_grace_start()`` returned None) — callers must only proceed
        to write the 2 derived flags (via legacy or the dispatcher) when this is True;
        a disabled grace period must never claim ``_grace_active=True``.

        Issue #1007: an ``source="automation"`` request never replaces an already-active
        ``source="manual"`` grace with real time remaining — a manual grace represents an
        explicit, just-made user decision (e.g. "leave the fan off for 3 hours"), while every
        automation-sourced call site is internal housekeeping (physical-drift-correction,
        sensor-closed-resume, nat-vent-exit-resume) that should never silently cut a user
        commitment short. Returns False (same contract as "grace disabled") without touching
        any grace state — the currently-running manual grace's timer, `_grace_end_time`, and
        `_last_resume_source` are left completely alone. A `source="manual"` request always
        proceeds (a fresh user action still wins, unchanged), and an automation request only
        defers to another already-active *manual* grace — automation-over-automation
        replacement (e.g. `nat_vent_exit_resume` replacing `sensor_closed_resume`) is
        unaffected.

        Issue #1102: a shut-down engine returns False (the "grace disabled" contract), so
        no grace timer is armed on a dead instance and callers write no grace flags.
        """
        if _refuse_if_shut_down(self, f"arm grace period ({source}/{trigger})"):
            return False
        if source == "automation" and self._grace_active and self._last_resume_source == "manual":
            _manual_end = dt_util.parse_datetime(self._grace_end_time) if self._grace_end_time else None
            if _manual_end is not None and dt_util.now() < _manual_end:
                _remaining_min = int((_manual_end - dt_util.now()).total_seconds() // 60)
                _LOGGER.warning(
                    "Grace period start suppressed: manual grace still active (%dm remaining) — trigger=%s not applied",
                    _remaining_min,
                    trigger,
                )
                return False

        # Issue #1029: a new grace replacing a user-relevant one (manual-sourced or
        # override-protecting) with real time left is an early ending — announce it.
        # Automation-over-automation housekeeping stays quiet.
        if self._grace_active and (self._last_resume_source == "manual" or self._grace_protects_override):
            _sup_end = dt_util.parse_datetime(self._grace_end_time) if self._grace_end_time else None
            if _sup_end is not None and (_sup_end - dt_util.now()).total_seconds() >= 60:
                self._cancel_grace_intentionally("superseded", cancel_timers=False, replaced_by=trigger)

        self._cancel_grace_timers()

        now = dt_util.now()
        manual_duration = (
            duration_override
            if (source == "manual" and duration_override is not None)
            else self.config.get(CONF_MANUAL_GRACE_PERIOD, DEFAULT_MANUAL_GRACE_SECONDS)
        )
        grace = decide_grace_start(
            source=source,
            manual_duration_seconds=manual_duration,
            manual_should_notify=self.config.get(CONF_MANUAL_GRACE_NOTIFY, True),
            automation_duration_seconds=self.config.get(CONF_AUTOMATION_GRACE_PERIOD, DEFAULT_AUTOMATION_GRACE_SECONDS),
            automation_should_notify=self.config.get(CONF_AUTOMATION_GRACE_NOTIFY, True),
            now=now,
        )
        if grace is None:
            return False  # Grace period disabled

        duration = int((grace.at - dt_util.as_utc(now)).total_seconds())
        should_notify = grace.should_notify

        self._last_nat_vent_eval_key = None  # Issue #1095: a new grace is a new blocker; log it at INFO
        self._last_resume_source = source
        self._last_grace_trigger = trigger
        self._grace_duration_seconds = duration
        self._grace_end_time = grace.at.isoformat()
        if trigger == "fan_off":
            # Issue #1205: the occupant's off starts the hold with its own deadline (also the restart re-arm, which
            # comes through here). A newer fan-off simply restarts it.
            self.fan_owner.begin_off_hold(grace.at)
        elif self.fan_owner.off_hold_active():
            # The grace timer that carried the hold has been replaced (e.g. by the thermostat override's own
            # grace); the hold is a separate request and runs to its own deadline.
            _LOGGER.info(
                "Fan-off hold continues past %s grace: hold_until=%s override_mode=%s override_active=%s",
                trigger or "unlabelled",
                dt_util.as_local(self.fan_owner.off_hold_until).isoformat() if self.fan_owner.off_hold_until else None,
                self._manual_override_mode or self._override_confirm_mode,
                self._manual_override_active,
            )

        @callback
        def _grace_expired(_now: Any) -> None:
            """Grace period has elapsed — re-check sensors before clearing."""
            self._on_grace_expired(source, duration, should_notify)

            # Converge to correct scheduled state (bedtime setback or current classification)
            self.hass.async_create_task(self._apply_current_scheduled_state())

        cancel = _call_later(self, duration, _grace_expired)
        if source == "manual":
            self._manual_grace_cancel = cancel
        else:
            self._automation_grace_cancel = cancel

        # Issue #1095: mirror "Grace cancelled — reason= trigger= source= remaining_min=" so a
        # grace's cause and end time are in the log at the moment it begins, not only when it
        # is cancelled. The "Started <source> grace period (N seconds)" prefix is kept so
        # existing grep habits still match.
        _LOGGER.info(
            "Started %s grace period (%d seconds) — %s",
            source,
            duration,
            self._grace_log_fields(trigger, source, self._grace_end_time),
        )
        if self._emit_event_callback:
            self._emit_event_callback(
                "grace_started",
                {"source": source, "duration_seconds": duration, "trigger": trigger},
            )
        return True

    def _start_automation_grace_unless_restore_unsent(self, trigger: str, *results: HvacCommandResult | None) -> None:
        """Start the post-restore automation grace, unless observe-only sent none of the restore (Issue #1300).

        ``results`` are the restore's own command results (None = that command was not attempted). The automation
        grace says "Climate Advisor just changed the thermostat"; in observe-only every restore write comes back
        ``DRY_RUN`` (nothing reached the thermostat), so there is no change of ours for a grace to cover and an
        occupant change in the next minutes must not be read against one (same family as #1293/#1295: record only
        what was sent). With automation on (``dry_run`` False) this is exactly ``_start_grace_period("automation")``.

        Issue #1308 (owner decision 2026-11-03, "retry, no grace"): the grace also waits for a restore that did not
        land. The decisive result is the restore's LAST command (the comfort write after a blind mode restore). When it
        is ``FAILED``, or ``UNCONFIRMED`` with the thermostat not reading the restored mode, the restore is kept pending
        and re-sent (``_hold_restore_until_landed``); the grace starts once it lands. With no command of its own here
        (``None``) an earlier step of the same restore still pending (a whole-house fan release's blind mode write)
        keeps holding the grace. A restore that landed ends any pending re-send.
        """
        if self.dry_run is True and all(r is None or r is HvacCommandResult.DRY_RUN for r in results):
            _LOGGER.info(
                "[DRY RUN] Automation grace (%s) not started: the restore was not sent (observe-only) role=%s",
                trigger,
                self.role,
            )
            return
        if HvacCommandResult.CAPABILITY_BLOCKED in results and all(
            r is None or r is HvacCommandResult.CAPABILITY_BLOCKED for r in results
        ):
            # Issue #1699: every restore write was refused (the zone cannot use that family now): nothing was sent,
            # so there is no change of ours for an automation grace to cover.
            _LOGGER.info("Automation grace (%s) not started: the restore was not sent (zone capability)", trigger)
            return
        decisive = next((r for r in reversed(results) if r is not None), None)
        pending = self._pending_restore
        if decisive is None and pending is not None and not self._restore_landed(pending.target):
            self._pending_restore = replace(pending, trigger=trigger)
            _LOGGER.info("Automation grace (%s) waits for the pending restore (%s)", trigger, pending.reason)
            return
        if self._hold_restore_until_landed(
            trigger, decisive, target=getattr(self, "_last_commanded_hvac_mode", None), reason=trigger
        ):
            _LOGGER.info("Automation grace (%s) not started: the restore did not land, re-sending it", trigger)
            return
        self._end_pending_restore()
        self._start_grace_period("automation", trigger=trigger)

    def _start_grace_period(self, source: str, trigger: str = "", duration_override: float | None = None) -> None:
        """Start a grace period after HVAC is resumed.

        Args:
            source: "manual" for user-initiated overrides,
                    "automation" for Climate Advisor resumptions.
            trigger: Distinct per-callsite label (e.g. "fan_manual_override", "fan_off",
                "dashboard_resume") — logged/emitted for observability, and, as of Issue
                #530, also determines whether this grace protects a real override:
                membership in ``_GRACE_TRIGGERS_PROTECTING_OVERRIDE`` sets
                ``self._grace_protects_override``, which ``manual_changes.check_orphaned_grace()``
                reads to decide whether an override-less grace is a bug (a real override
                grace whose flag vanished without going through ``cancel_override()``) or
                expected (fan-off cooldown, window-close resume, etc. never set an override
                flag in the first place). Every callsite must pass an explicit trigger.
            duration_override: When set (seconds), bypasses the configured manual
                grace duration and uses this value instead. Used by RF-remote timer
                selections (Issue #486) to make the grace period last exactly as
                long as the user asked at the physical remote. Only meaningful when
                source == "manual"; ignored otherwise.

        Issue #664: thin wrapper — real work lives in ``_start_grace_period_action()``.
        This wrapper is for every caller whose ``trigger`` was historically NOT a modeled
        ``OverrideGraceFsmEventKind`` (fan-off, window-close, nat-vent-exit,
        drift-correction, etc.). The ~3 callers whose trigger IS modeled
        (``fan_manual_override``, ``dashboard_resume``, ``override_confirmed``) call
        ``_start_grace_period_action()`` directly instead and route the flag-write
        through ``_resolve_override_grace_fsm_state()`` — see ``fan_owner.handle_fan_manual_override()``,
        ``resume_from_pause()``, ``_confirm_override()``.

        Issue #672: this wrapper's own "every other trigger" callers now ALSO route
        through the dispatcher, under ``UNPROTECTED_GRACE_STARTED`` — closing the gap
        where those triggers set real production state (``_grace_active=True``,
        never protecting) but the FSM had no way to ever find out. One shared edit here
        covers all of them (fan-off, window-close, nat-vent-exit, drift-correction),
        instead of touching each of their individual call sites.
        """
        if self._start_grace_period_action(source, trigger, duration_override):
            from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind

            self._resolve_override_grace_fsm_state(kind=_OGFEventKind.UNPROTECTED_GRACE_STARTED)
            if source == "automation":
                self._note_automation_grace_start(trigger)
            # Issue #672: a second, DISTINCT event from _start_grace_period_action()'s own
            # "grace_started" (which also fires for the 3 protecting triggers, via their
            # own direct dispatcher call sites — reusing it here would wrongly feed
            # UNPROTECTED_GRACE_STARTED for those too). This wrapper is, by construction
            # per its own docstring, called only for the non-protecting triggers, so this
            # event type is exactly and only ever "an unprotected grace genuinely started"
            # — a technical signal for the event log (the coordinator's diagnostic FSM tracker
            # it once fed was deleted in Issue #1152).
            if self._emit_event_callback:
                self._emit_event_callback(
                    "unprotected_grace_started",
                    {"source": source, "trigger": trigger},
                )

    def _on_grace_expired(self, source: str, duration: int, should_notify: bool) -> None:
        """Handle grace period expiry — re-check sensors then clear state.

        Extracted from the inner callback in ``_start_grace_period`` so it can
        also be invoked from ``_reschedule_grace_timer`` after an HA restart.
        """
        if self._last_grace_trigger == "fan_off":
            self.fan_owner.end_off_hold("expired")  # the fan-off grace ran its course: the hold ends with it
        _expiring_trigger = self._last_grace_trigger
        # Issue #530: snapshot whether this grace was tied to an RF-remote timer BEFORE
        # clear_manual_override() (called in every branch below) wipes
        # fan_owner.remote_timer_hours. If so, arm a short settle window: a fan-off report
        # arriving shortly after is the tail of this SAME timer boundary — the timer's
        # own hardware side completing a few seconds after CA's software clock — not a
        # fresh, independent event. See fan_owner.on_fan_turned_off().
        if (
            source == "manual"
            and getattr(self.fan_owner, "remote_timer_hours", None) is not None
            and _expiring_trigger == "fan_manual_override"  # Issue #1205 F3: a thermostat grace is not the timer's end
        ):
            self.fan_owner.begin_timer_boundary_settle()
            _LOGGER.debug(
                "RF-timer-linked grace expiring — arming %ss timer-boundary settle window",
                TIMER_BOUNDARY_SETTLE_SECONDS,
            )

        # Issue #660 Step 8: captured once, before any branch's _cancel_grace_timers()
        # runs (that call clears _grace_active, which door_window_lifecycle_state
        # reads) — nothing between here and each branch's own _cancel_grace_timers()
        # call touches door/window pause/grace state, so one capture at the top
        # covers all 3 branches. The shared dispatcher always reads
        # self.door_window_lifecycle_state *live* by default, which would be wrong
        # here specifically since grace will already be cleared by the time it runs
        # — this is the one call site that needs the origin_state override.
        from .door_window_fsm import DoorWindowFsmEventKind

        _origin_state = self.door_window_lifecycle_state

        from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind
        from .override_grace_fsm import unprotected_grace_expiry_keeps_pending

        # Issue #1156: an expiring grace that is NOT the occupant's own (window-close resume, fan-off
        # cooldown, dashboard resume, ...) must not drop a thermostat change that is still awaiting its
        # confirmation, nor re-pause over it. It just ends; the confirmation timer carries on.
        # Deliberately NOT keyed on a CONFIRMED override: its protection IS a grace, and fan-off /
        # dashboard-resume replace that protecting grace with an unprotected one while the override
        # stays live. That replacement grace expiring is the end of the override's grace (a window left
        # open is then honoured by the re-pause below, rule 3); keeping the override here would leave it
        # with no timer and no end. Issue #1216: the occupant's own grace kept running by coordinator Fix D
        # for a second, still-pending change (no confirmed override behind it any more) is kept the same way.
        if unprotected_grace_expiry_keeps_pending(
            confirm_pending=bool(self._override_confirm_pending),
            manual_override_active=bool(self._manual_override_active),
        ):
            _LOGGER.info(
                "%s grace expired while the occupant's thermostat change is awaiting confirmation"
                " -- ending the grace only; not re-pausing, not clearing the change",
                source,
            )
            # Resolve BEFORE cancelling, so the FSM sees the grace that is expiring (same order as the watchdog).
            self._resolve_override_grace_fsm_state(kind=_OGFEventKind.GRACE_TIMER_EXPIRED)
            self._cancel_grace_timers_action()
            # Issue #1216 review: the occupant's fan run is a separate request with its own deadline (#1205 F3), and
            # this grace may have been the only timer that would end it. A thermostat grace ending re-arms the run's
            # grace for its remaining time; the run's own grace ending (or no time left) ends the run -- exactly what
            # the clearing branches below do via _clear_manual_override_active(keep_fan_override=...). Without this a
            # fan run outlived its deadline whenever the pending change then self-resolved (PATH B).
            if self.fan_owner.override_active and not (
                _expiring_trigger != "fan_manual_override"
                and self.fan_owner.keep_fan_override_past_thermostat_grace("grace_expired")
            ):
                self.fan_owner.clear_fan_override(reason="grace_expired")
            if self._request_refresh_callback:
                self._request_refresh_callback()
            if self._post_grace_fan_check_callback:
                self._post_grace_fan_check_callback()
            if self._emit_event_callback:
                self._emit_event_callback("grace_expired", {"source": source, "re_paused": False})
            return

        def _dispatch_override_grace_expired() -> None:
            """Real action + single dispatcher call for GRACE_TIMER_EXPIRED (Issue #664),
            shared by all 3 branches below. Origin state doesn't need explicit capture
            (unlike the door/window dispatcher above) — the action calls never touch
            _override_confirm_pending/_grace_active/_grace_protects_override themselves,
            so a live read after them still reflects the correct pre-transition state.
            """
            if self._override_confirm_pending:
                self._clear_override_confirm_action()
            self._deferred_while_pending = False  # Issue #1133 L1
            self._cancel_grace_timers_action()
            self._resolve_override_grace_fsm_state(kind=_OGFEventKind.GRACE_TIMER_EXPIRED)

        # Issue #1211 (A3): no planned-window branch here -- a sensor still open at grace expiry is
        # re-paused (or handed to nat-vent by the nested gate) inside the planned window period too.

        # If any contact sensor is still open, re-pause instead of clearing.
        # Issue #1227: a sensor still inside its open delay is not yet open (a brief open must never pause or
        # start ventilation). The grace ends normally here and the post-delay handler decides when the delay ends.
        if self._any_monitored_sensor_settled_open():
            _LOGGER.info(
                "%s grace expired but sensor(s) still open — re-pausing HVAC",
                source,
            )
            _dispatch_override_grace_expired()
            # Issue #660 Step 8 / #757 Phase 6 Step 4: this applies the FSM's RE_PAUSE
            # outcome (including its own nested nat-vent reactivation gate check) to
            # _paused_by_door/_paused_with_hvac_already_off/_grace_active BEFORE
            # _re_pause_for_open_sensor() is scheduled below, so that task can select
            # its action by reading the already-applied flag instead of independently
            # recomputing the gate and re-writing them.
            # Issue #1142: the prediction is the nat-vent FSM's own answer for the re-check that follows (same
            # profile, with the override and grace the handler is about to clear already read as cleared), not a
            # simplified copy of the gate that could not see the start guards or a soft start.
            # Issue #1181/#1289: the re-pause above uses the holding read (a dark sensor last open keeps HVAC off),
            # but a START needs a sensor that READS open past its own delay -- a dark sensor never starts the fan.
            _will_start = not self._no_live_open_sensor_for_start() and self._nat_vent_start_decision(
                NAT_VENT_START_GRACE_RECHECK,
                indoor=self._get_indoor_temp_f(),
                outdoor=self._last_outdoor_temp,
                override_cleared=True,
            ).to_state in (NatVentLifecycleState.ACTIVE_FULL_GATE, NatVentLifecycleState.ACTIVE_SOFT_START)
            self._resolve_door_window_pause_flags(
                kind=DoorWindowFsmEventKind.GRACE_TIMER_EXPIRED,
                origin_state=_origin_state,
                nat_vent_will_start=_will_start,
            )
            self._clear_manual_override_active(
                "grace_expired", keep_fan_override=_expiring_trigger != "fan_manual_override"
            )
            if self._request_refresh_callback:
                self._request_refresh_callback()
            if self._post_grace_fan_check_callback:
                self._post_grace_fan_check_callback()
            if self._emit_event_callback:
                self._emit_event_callback("grace_expired", {"source": source, "re_paused": True})
            self.hass.async_create_task(self._re_pause_for_open_sensor())
            return

        # Issue #483: at natural expiry, check whether automation's current decision has
        # independently converged on the same HVAC mode the override already produced.
        # If so, adopt it — this is the safe, minimum-bar location for this feature (see
        # docs/grace-periods-spec.md and Issue #483's scope notes for why apply_classification()
        # additionally carries the pre-expiry version of this same check). Adoption skips the
        # "your override has expired" notification, which would otherwise misleadingly imply
        # the user's setting was reverted when it in fact matches what automation wants anyway.
        _adopted = source == "manual" and self._override_matches_current_decision(self._current_classification)
        _adopted_mode: str | None = None
        _adopted_source: str = "normal"
        if _adopted:
            # Capture before clear_manual_override() nulls these out below. getattr:
            # some tests construct AutomationEngine via object.__new__() and populate
            # only the attributes they need (mirrors the existing _apply_comfort_band
            # defensive-read pattern) — _manual_override_source may not exist on older
            # partial stubs that predate Issue #483.
            _adopted_mode = self._manual_override_mode
            _adopted_source = getattr(self, "_manual_override_source", None) or "normal"
            _LOGGER.info(
                "Manual override adopted — automation decision now matches (grace period ended "
                "cleanly): mode=%s source=%s duration_seconds=%d",
                _adopted_mode,
                _adopted_source,
                duration,
            )

        _dispatch_override_grace_expired()
        self._resolve_door_window_pause_flags(
            kind=DoorWindowFsmEventKind.GRACE_TIMER_EXPIRED,
            origin_state=_origin_state,
        )
        self._clear_manual_override_active(
            "adopted_matching_decision" if _adopted else "grace_expired",
            keep_fan_override=_expiring_trigger != "fan_manual_override",
        )
        if self._request_refresh_callback:
            self._request_refresh_callback()
        if self._post_grace_fan_check_callback:
            self._post_grace_fan_check_callback()

        if _adopted:
            if self._emit_event_callback:
                self._emit_event_callback(
                    "override_adopted",
                    {"mode": _adopted_mode, "source": _adopted_source, "duration_seconds": duration},
                )
            return

        _LOGGER.info("%s grace period expired (%d seconds)", source, duration)
        if self._emit_event_callback:
            self._emit_event_callback("grace_expired", {"source": source, "re_paused": False})

        if should_notify:
            if source == "manual":
                message = i18n.Msg("notify.grace_expired_manual")
            else:
                message = i18n.Msg("notify.grace_expired_automation", minutes=duration // 60)
            self.hass.async_create_task(
                self._notify(
                    message,
                    "Climate Advisor",
                    notification_type="grace_expired",
                )
            )

    def _reschedule_grace_timer(self, remaining_seconds: float) -> None:
        """Re-create the grace expiry callback after an HA restart.

        Called by the coordinator's ``async_restore_state`` when persisted state
        shows an active grace period that still has time remaining.
        """
        source = self._last_resume_source or "manual"
        duration = int(
            cast(int, self._grace_duration_seconds)
        )  # nothing in production calls this; after restore_state the value is None
        should_notify = False  # Don't notify on re-scheduled expiry after restart

        @callback
        def _grace_expired_restored(_now: Any) -> None:
            self._on_grace_expired(source, duration, should_notify)

        cancel = _call_later(self, remaining_seconds, _grace_expired_restored)
        if source == "manual":
            self._manual_grace_cancel = cancel
        else:
            self._automation_grace_cancel = cancel
        _LOGGER.info(
            "Grace timer re-created after restart: %s grace, %.0f seconds remaining",
            source,
            remaining_seconds,
        )

    def _legacy_clear_grace_flags(self) -> None:
        """The 2-line flag-clear ``_cancel_grace_timers()`` always used to perform inline
        (Issue #664). Issue #757 Phase 6 Step 3: no longer passed as a ``legacy`` closure
        to ``_resolve_override_grace_fsm_state()`` — that dispatcher is now unconditionally
        FSM-authoritative and never calls this method. Still used directly, unchanged, by
        ``_cancel_grace_timers()`` itself for every caller whose event isn't override/grace
        FSM-modeled (``cleanup()``, the internal cancel-prior-timer call inside
        ``_start_grace_period_action()``, and every door/window call site).

        **Issue #709: door/window's dispatcher no longer writes ``_grace_active`` at all.**
        Prior to #709 this method's docstring claimed the redundant door/window write was
        "proven safe" as a same-value coexistence — that claim turned out to be false: the
        two writers could disagree for real, transiently, whenever ``resume_from_pause()``/
        ``handle_all_doors_windows_closed()`` ran the door/window dispatch before the real
        grace-start action, with genuine ``await`` points in between. ``_apply_door_window_fsm_state()``
        was fixed to stop writing this flag; ``_resolve_override_grace_fsm_state()``'s FSM
        write (or this method, for the non-FSM-modeled callers above) is the flag's sole
        writer everywhere.
        """
        self._grace_active = False
        self._grace_protects_override = False

    def _cancel_grace_timers_action(self) -> None:
        """Real side effect only: cancel any pending timer handles and clear the
        non-FSM-derived bookkeeping fields (Issue #664). Deliberately does NOT write
        ``_grace_active``/``_grace_protects_override`` — see ``_legacy_clear_grace_flags()``.
        """
        if self._manual_grace_cancel:
            self._manual_grace_cancel()
            self._manual_grace_cancel = None
        if self._automation_grace_cancel:
            self._automation_grace_cancel()
            self._automation_grace_cancel = None
        self._grace_end_time = None  # Bug 2 fix (Issue #321): prevent stuck-at-0 display
        self._last_resume_source = None
        self._last_grace_trigger = None

    def _cancel_grace_intentionally(
        self,
        reason: str,
        *,
        cancel_timers: bool = True,
        remote_timer_hours: float | None = None,
        ends_fan_off_hold: bool = False,
        keeps_fan_run: bool = False,
        replaced_by: str | None = None,
    ) -> None:
        """Cancel (or announce the replacement of) an active grace and make it visible (Issue #1029).

        Snapshots the grace's identity and remaining time BEFORE the timers are cancelled
        (``_cancel_grace_timers_action()`` wipes ``_grace_end_time``/``_last_resume_source``/
        ``_last_grace_trigger``), logs, and emits ``grace_cancelled``. With
        ``cancel_timers=False`` only the log + emit happen (used when a new grace is about
        to replace this one and the caller cancels the timers itself). No-op beyond the
        timer cancel when no grace is active. Never calls the override/grace FSM
        dispatcher — callers keep their own ``_resolve_override_grace_fsm_state()``.

        ``replaced_by`` is the trigger of the grace about to replace this one (``superseded`` only).
        """
        if not self._grace_active:
            if cancel_timers:
                self._cancel_grace_timers_action()
            return

        trigger = self._last_grace_trigger
        grace_source = self._last_resume_source
        end_iso = self._grace_end_time
        protects_override = self._grace_protects_override
        if trigger == "fan_off" and cancel_timers and ends_fan_off_hold:
            # Issue #1205: only a cancel that targets the FAN-OFF request ends the hold (dashboard cancel of the
            # fan-off pause, a WHF safety stop). Ending a thermostat override -- adopted, cancelled, replaced -- or a
            # superseding grace never does.
            self.fan_owner.end_off_hold(f"grace_cancelled:{reason}")
        # Issue #1205: does the request behind this grace go on past it? (journal: the episode stays open)
        _continues = bool(
            (trigger == "fan_off" and self.fan_owner.off_hold_until is not None)
            or ((reason == "superseded" or keeps_fan_run) and self.fan_owner.fan_override_deadline_active())
            # Issue #1204 (decision A2): the occupant's blower press replaces the setpoint's grace with the fan
            # override's grace, and the thermostat change stays protected until that grace ends (a whole-house-fan
            # press clears the thermostat change first, rule 2, so it never reaches here protected).
            # Issue #1281 (the mirror): the occupant's blower OFF replaces that fan grace with the fan-off grace while
            # the thermostat override stays live (it ends when that grace expires), so the change is still protected.
            or (
                reason == "superseded"
                and replaced_by in ("fan_manual_override", "fan_off")
                and self._manual_change_protected()
            )
        )
        # Caller-supplied value wins: bedtime/wake-up clear the fan override (and its
        # RF-timer hours) before this runs, so they pass the pre-clear snapshot in.
        if remote_timer_hours is None:
            remote_timer_hours = getattr(self.fan_owner, "remote_timer_hours", None)
        if reason == "superseded":
            # fan_owner.handle_fan_manual_override() overwrites fan_owner.remote_timer_hours before the new
            # grace starts, so the live value describes the NEW grace, not the replaced one.
            remote_timer_hours = None
        remaining_minutes: int | None = None
        try:
            _end = dt_util.parse_datetime(end_iso) if end_iso else None
            if _end is not None:
                remaining_minutes = max(0, int((_end - dt_util.now()).total_seconds() // 60))
        except TypeError, ValueError:
            remaining_minutes = None

        if cancel_timers:
            self._cancel_grace_timers_action()

        _LOGGER.info(
            "Grace cancelled — reason=%s trigger=%s source=%s remaining_min=%s protects_override=%s"
            " remote_timer_hours=%s",
            reason,
            trigger,
            grace_source,
            remaining_minutes,
            protects_override,
            remote_timer_hours,
        )
        if self._emit_event_callback:
            self._emit_event_callback(
                "grace_cancelled",
                {
                    "reason": reason,
                    "source": _override_event_source(reason),
                    "trigger": trigger,
                    "grace_source": grace_source,
                    "remaining_minutes": remaining_minutes,
                    "protects_override": protects_override,
                    "continues": _continues,
                    "remote_timer_hours": remote_timer_hours,
                    "grace_end_time": end_iso,
                },
            )

    def _cancel_grace_timers(self) -> None:
        """Cancel any active grace period timers.

        Issue #664: thin wrapper — real work lives in ``_cancel_grace_timers_action()``.
        Used unconditionally by every caller EXCEPT the real override/grace
        GRACE_TIMER_EXPIRED/OVERRIDE_CANCELLED/OVERRIDE_SUPERSEDED call sites, which call
        ``_cancel_grace_timers_action()`` directly and route the flag-clear through
        ``_resolve_override_grace_fsm_state()`` instead — see ``_on_grace_expired()``,
        ``manual_changes.check_orphaned_grace()``.
        """
        self._cancel_grace_timers_action()
        self._legacy_clear_grace_flags()

    async def _re_pause_for_open_sensor(self) -> None:
        """Re-pause HVAC because a sensor is still open when grace expired."""
        async with self._decision_pass("_re_pause_for_open_sensor"):
            # Issue #1156: the designed re-pause runs after the occupant's own override has been
            # cleared (``_on_grace_expired()``). A protected change here is one made since -- the
            # occupant's latest choice wins, so do not pause over it.
            if self._manual_change_protected():
                _LOGGER.info("Skipping re-pause -- the occupant's thermostat change is protected")
                # _on_grace_expired() already recorded the re-pause flags; a change that landed before this
                # task ran replaces that pause (the HVAC is running at the occupant's choice).
                if self._paused_by_door:
                    self._discard_pause_record_for_manual_change()
                return
            outdoor = self._last_outdoor_temp
            comfort_cool = float(comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL))
            nat_vent_delta = float(self.config.get(CONF_NATURAL_VENT_DELTA, DEFAULT_NATURAL_VENT_DELTA))
            indoor = self._get_indoor_temp_f()
            nat_vent_threshold = comfort_cool + nat_vent_delta

            # Issue #708 / Issue #757 Phase 6 Step 5: this reactivation decision is
            # checked independent of door/window's authority, matching every other wired
            # nat-vent decision site (handle_door_window_open's idle-open re-entry,
            # check_natural_vent_conditions's comfort-ceiling re-entry and paused-by-door
            # reactivation, fan_owner.reconcile's adopt gate) — none of those gate
            # on door/window's authority either. This keeps the two concerns
            # independent: door/window's authority only governs how its own pause/grace
            # flags get derived (via _resolve_door_window_pause_flags() below, which
            # is correct either way — PAUSED_NAT_VENT_REACTIVATED always transitions
            # to NORMAL from any origin state, so it doesn't matter whether the flags
            # it's dispatched against already agree with this decision); nat-vent's
            # own FSM governs its own reactivation question.
            # Issue #1142: the ONE start question, asked with this site's profile
            # (``NAT_VENT_START_GRACE_RECHECK``): asked from INACTIVE, hysteresis 0, the lockout never consulted
            # (``paused_by_door=False``), the sleep-aware floor, start guards on, soft start accepted (Issue #1142 D1).
            _fsm_result = self._nat_vent_start_decision(NAT_VENT_START_GRACE_RECHECK, indoor=indoor, outdoor=outdoor)
            _reactivates = _fsm_result.to_state in (
                NatVentLifecycleState.ACTIVE_FULL_GATE,
                NatVentLifecycleState.ACTIVE_SOFT_START,
            )
            _reactivation_state = _fsm_result.to_state
            if not _reactivates and _fsm_result.veto is not None:
                # Issue #1138/#1140: the temperature gate passed but a start rule refused it (no working
                # fan, forecast peak, imminent floor) -- log it like every other start site instead of
                # dropping the veto silently.
                self._log_nat_vent_not_engaged(
                    _fsm_result.to_state,
                    indoor=indoor,
                    outdoor=outdoor,
                    comfort_heat=self._nat_vent_reactivation_floor(),
                    comfort_cool=comfort_cool,
                    nat_vent_delta=nat_vent_delta,
                    hysteresis=0.0,
                    threshold=nat_vent_threshold,
                    veto=_fsm_result.veto,
                )
            if _reactivates and self._no_live_open_sensor_for_start():
                # Issue #1181/#1289: only a dark sensor (last reading open) holds this pause. It keeps HVAC off
                # (re-pause below) but never STARTS the fan; agrees with _on_grace_expired()'s _will_start.
                _LOGGER.info(
                    "Grace-expiry nat-vent start skipped: no monitored door/window reads open past its delay"
                    " (a dark sensor holds the pause but never starts the fan)"
                )
                _reactivates = False

            if _reactivates:
                _soft = _reactivation_state == NatVentLifecycleState.ACTIVE_SOFT_START
                nat_vent_reason = (
                    _R("reason_grace_nv_soft_start", outdoor=self._tp(outdoor), indoor=self._tp(indoor))
                    if _soft
                    else _R(
                        "reason_grace_nv",
                        outdoor=self._tp(outdoor),
                        indoor=self._tp(indoor),
                        threshold=self._tp(nat_vent_threshold),
                    )
                )
                # Issue #935: routed through _apply_nat_vent_fsm_state_after_activation()
                # rather than hand-setting _natural_vent_active directly — a rate-limited
                # or overridden command must not be reported as an active session. This
                # site's own _fsm_result.to_state (full gate or, Issue #1142, soft start) is exactly
                # what _reactivates was computed from above, so it is the correct to_state to pass here.
                # Issue #1132 (mirror of #931): only clear the pause / report a nat-vent
                # session when the activation was applied. Otherwise fall through to the
                # re-pause below, which re-records the pause (idempotent when already paused).
                _repause_mode_before = self._thermostat_mode_now()  # Issue #1606: for the re-check row below
                _applied, _activation_result = await self._activate_fan_for_paused_reactivation(
                    _reactivation_state,
                    reason=nat_vent_reason,
                    outdoor=outdoor,
                    indoor=indoor,
                    start_idle=_fsm_result.fan_should_be_active is False,  # Issue #1876
                )
                if not _applied:
                    _reactivates = False
                    _activation_deferred = (
                        isinstance(self.fan_owner.rate_limited_until, datetime)
                        and self.fan_owner.rate_limited_direction == "activate"
                    )
                    _activation_rate_limited = _activation_result in (
                        FanCommandResult.RATE_LIMITED_NEW,
                        FanCommandResult.RATE_LIMITED_DUP,
                    )
                    if _activation_rate_limited and _activation_deferred:
                        # Issue #1196: raised only when a deferred activation is really recorded
                        # (fan_owner.rate_limited_until, direction "activate"); a refusal that is not a pending
                        # CA run must leave no pending fact, or the occupant's later blower-off is misread (#829).
                        # Issue #829 provenance: a rate-limited command is CA's own deferred grace-expiry
                        # reactivation, and its eventual run's real off must not be misread as a fresh manual
                        # override (the #829 loop). Issue #1205: but nothing runs yet, and nothing guarantees it
                        # will -- the next cycle retries only while the pause lasts, and the window may close
                        # first -- so no marker is armed here. The pending fact is promoted to the run-bound marker
                        # by fan_owner.activate() when the deferred start applies, and
                        # discarded when the pause ends or anything else starts the fan. OVERRIDDEN means the
                        # occupant owns the fan right now: nothing of CA's is pending, nothing to record.
                        self.fan_owner.raise_fan_manual_origin_pending(
                            "re_pause_for_open_sensor", "reactivation_rate_limited"
                        )
            if _reactivates:
                # Issue #829: this fan run is CA reactivating on its own initiative right
                # after a grace expiry, with the monitored sensor still open — not a fresh
                # user action. Mark provenance so that whenever this run eventually turns
                # off (confirmed live to be up to ~90 minutes later, not seconds),
                # fan_owner.on_fan_turned_off() LABELS it as closing an already-known session instead of
                # "another manual override" (the #829 label complaint). Issue #1205: label only -- that
                # off is a person and always starts the normal fan-off grace.
                # Issue #1205: bound to this run's fan_owner.on_since. If CA stops the run itself (window closes,
                # safety or mutex stop) the off never reaches fan_owner.on_fan_turned_off(), and the marker then
                # matches no later run.
                # Issue #1205: a re-arm for the same run now overwrites the kind. A fan that was already running
                # (ALREADY_IN_STATE) and is already marked (the post-grace reconcile adopted the person's run a moment
                # ago: "takeover") was not restarted by CA, so it must not be relabelled "restart". An unmarked run
                # (another CA path started it first) still gets the restart label.
                # A marker left by an EARLIER run does not count (it matches no live run): only one bound to this
                # run means the person's run was adopted, so a stale one must not suppress the "restart" label.
                _marker_is_this_run = (
                    self.fan_owner.fan_manual_origin_unclosed
                    and self.fan_owner.fan_manual_origin_run == self.fan_owner.on_since
                )
                # Issue #1876: a session started idle ran no fan, so there is no run to label.
                if _activation_result is FanCommandResult.SESSION_IDLE:
                    pass
                elif _activation_result is not FanCommandResult.ALREADY_IN_STATE or not _marker_is_this_run:
                    self.fan_owner.arm_fan_manual_origin(
                        "re_pause_for_open_sensor", "reactivation_applied", kind="restart"
                    )
                # Issue #821: same fresh-session reset as the other activation site.
                self._nat_vent_exit_candidate_reason = None
                self._nat_vent_exit_candidate_since = None
                self.heat_or_cool.arm_comfort_family("cooling", dt_util.now())

                from .door_window_fsm import DoorWindowFsmEventKind

                # Issue #676: this branch is structurally identical to
                # check_natural_vent_conditions()'s own paused-reactivation branch
                # (automation.py ~3860-3953), which already routes through
                # _resolve_door_window_pause_flags() and emits
                # "nat_vent_reactivated_while_paused" — the only event type wired to the
                # shadow door/window FSM's PAUSED_NAT_VENT_REACTIVATED transition
                # (coordinator.py's _DOOR_WINDOW_NAT_VENT_REACTIVATED_EVENT_TYPES). This
                # call site was never updated to match when that mechanism was built
                # (Issues #647/#660/#668), so the shadow FSM never left paused_idle when
                # grace expired into this specific reactivation path — production
                # correctly reactivated nat-vent and cleared its own pause flags below,
                # but the shadow FSM had no event telling it to do the same, sticking at
                # paused_idle indefinitely (confirmed live, 2026-08-18: 20+ minutes of
                # stuck "production=normal fsm=paused_idle" disagreement).
                self._resolve_door_window_pause_flags(
                    kind=DoorWindowFsmEventKind.PAUSED_NAT_VENT_REACTIVATED,
                )
                # Issue #637 (Phase R Step 1, violation #3) / #657 / #757 Phase 6 Step 4
                # correction: _paused_entity/_paused_since are NOT part of
                # _apply_door_window_fsm_state()'s 2-field derivation (see its own
                # docstring), so the dispatcher call above never clears them regardless
                # of origin state — direct writes here, matching the sibling
                # reactivation branches in check_natural_vent_conditions(). (A prior
                # version of this comment claimed the dispatcher call made this
                # redundant — restored after tests/test_resume_from_pause.py's
                # test_repause_clears_paused_by_door_on_nat_vent_reactivation caught the
                # gap live.)
                self._paused_entity = None
                self._paused_since = None
                _repause_hold = await self._apply_nat_vent_hvac_state()
                _LOGGER.info(
                    "Re-check after grace: nat-vent conditions met — outdoor %.1f°F < indoor %.1f°F,"
                    " outdoor ≤ %.1f°F, nat-vent HVAC state applied (Off while a window is open)",
                    outdoor,
                    indoor,
                    nat_vent_threshold,
                )
                if self._emit_event_callback:
                    # Issue #676: emitted BEFORE "sensor_opened" below, deliberately —
                    # feeds the shadow door/window FSM's PAUSED_NAT_VENT_REACTIVATED
                    # transition; unrelated to and consumed independently of
                    # "sensor_opened" (Activity Report rendering, etc.). Ordered first
                    # so "sensor_opened" — the event the golden-scenario harness's
                    # production_outcome_at() already maps to this branch's
                    # "natural_ventilation" outcome — remains the last-emitted event at
                    # this instant, unchanged from pre-fix behavior. Since Issue #1132 this
                    # event also maps to "natural_ventilation" (outcomes.py), so the order
                    # no longer changes the outcome; it is kept for readability.
                    if _soft:
                        self._emit_event_callback(
                            "nat_vent_soft_start_entered",
                            {
                                "outdoor": outdoor,
                                "indoor": indoor,
                                "outdoor_today_peak": self._facts(dt_util.now()).outdoor_today_peak,
                                "comfort_heat": self._nat_vent_reactivation_floor(),
                                "decline_margin_f": PEAK_DECLINE_MARGIN_F,
                            },
                        )
                    self._emit_event_callback(
                        "nat_vent_reactivated_while_paused",
                        {"outdoor": outdoor, "indoor": indoor, "threshold": nat_vent_threshold},
                    )
                    self._emit_event_callback(
                        "sensor_opened",
                        {
                            "entity": "re-check",
                            "result": "natural_ventilation",
                            **nat_vent_start_fields(_repause_mode_before, _repause_hold),  # Issue #1606
                            **self._nat_vent_idle_start_fields(_activation_result),  # Issue #1876
                            "outdoor_temp": outdoor,
                            "indoor_temp": indoor,
                            "threshold": nat_vent_threshold,
                        },
                    )
                return

            # Issue #757 Phase 6 Step 4 correction: this briefly called only the
            # action half (_pause_for_door_window_action()) here, on the theory that
            # _on_grace_expired()'s dispatcher call had already derived the pause
            # flags before scheduling this task, making a second SENSOR_OPENED
            # dispatch redundant. That theory holds for the real production call
            # chain (_on_grace_expired() -> this task), but this method is also
            # called directly in tests (and, in principle, could be reached without
            # that precondition) — calling the full _pause_for_door_window() wrapper
            # instead is safe either way: from an already-paused origin its own
            # SENSOR_OPENED dispatch just no-ops (see door_window_fsm.py's
            # _transition_from_paused: "guards on paused_by_door already being True
            # and no-ops"), and it independently derives the correct flags when they
            # weren't already set. Caught live by
            # tests/test_resume_from_pause.py's test_re_pause_when_hvac_already_off.
            await self._pause_for_door_window(
                entity_label="re-check",
                reason=_R("reason_grace_expired_repause"),
                notify_message=i18n.Msg("notify.grace_repause"),
                notify_type="grace_repause",
            )

    async def _apply_current_scheduled_state(self, reason: str = "grace_expired") -> None:
        """After override clears, converge to the scheduled automation state.

        Determines what state automation would be in right now if no manual override
        had occurred, and applies it. Ensures automation always converges back to the
        correct state after a grace period expires.
        """
        from homeassistant.util import dt as dt_util  # noqa: PLC0415

        now = dt_util.now()

        # Determine if we're in a bedtime window (after sleep_time OR before wake_time).
        # Issue #249: extracted to the shared module-level _in_sleep_window() helper.
        if _in_sleep_window(now, self.config):
            _LOGGER.info(
                "Grace expired: in bedtime window (%s–%s) — applying bedtime setback",
                schedule_time(self.config, CONF_SLEEP_TIME),
                schedule_time(self.config, CONF_WAKE_TIME),
            )
            await self.handle_bedtime()
            return

        # Otherwise apply current classification
        if self._current_classification:
            _LOGGER.info("Grace expired: applying current classification")
            # Issue #1231: carry the plan's close through, or the reset reopens the planned window period.
            await self.apply_classification(
                self._current_classification,
                nat_vent_cutoff=self._nat_vent_cutoff,
                nat_vent_cutoff_already_reached=self._nat_vent_cutoff_already_reached,
            )

    @contextlib.contextmanager
    def occupancy_change(self) -> Iterator[None]:
        """Mark this task as running an occupancy CHANGE for this engine (Issue #1409), for the ``with`` body only."""
        token = _OCCUPANCY_CHANGE.set(self)
        try:
            yield
        finally:
            _OCCUPANCY_CHANGE.reset(token)

    async def _bank_takes_occupancy_write(self, mode: str) -> OccupancyBankWrite | None:
        """Issue #1409: on an occupancy change inside an open time-of-use bank window, write the new occupancy's bank
        target instead of its band. Returns the write when the bank was written and accepted (the caller then writes
        no band and records the bank); None keeps the band write exactly as before (not inside this task's occupancy
        change, no bank window, a gate defers the bank, start-up coalescing, a failed or rejected write, a fault)."""
        if _OCCUPANCY_CHANGE.get() is not self or self._occupancy_bank_write is None:
            return None
        try:
            wrote = await self._occupancy_bank_write()
        except Exception:  # noqa: BLE001 - never lose the band write to a bank fault
            _LOGGER.warning("Occupancy %s: time-of-use bank write failed, writing the band", mode, exc_info=True)
            return None
        if not isinstance(wrote, OccupancyBankWrite):
            return None
        _LOGGER.info(
            "Occupancy %s inside a time-of-use bank window: the bank target %s %.1f F was written instead of the band "
            "(one write, no band-then-bank pair)",
            mode,
            wrote.mode,
            wrote.target_f,
        )
        return wrote

    async def handle_occupancy_away(self) -> None:
        """Handle everyone leaving — apply setback."""
        self._occupancy_mode = OCCUPANCY_AWAY
        # Issue #1433: every caller (the 30-minute cycle's reapply, bedtime, pre-cool, a time-of-use start) waits for
        # the away timer; the timer clears the flag before it calls this handler.
        if self._away_setback_waits_for_timer("Occupancy away"):
            return
        # Issue #744 / Phase 6 Step 6: routes through the pure occupancy_fsm.py pair —
        # same logging, same events, same HVAC writes, driven by the returned decision.
        # The legacy inline branch this replaced is gone (graduated) — see
        # _resolve_occupancy_away_vacation_fsm_state()/_apply_occupancy_away_vacation_decision().
        _av_decision = self._resolve_occupancy_away_vacation_fsm_state(mode="away")
        await self._apply_occupancy_away_vacation_decision("away", _av_decision)

    async def handle_occupancy_home(self) -> None:
        """Handle someone returning — restore comfort."""
        self._occupancy_mode = OCCUPANCY_HOME
        # Issue #744 / Phase 6 Step 6: see handle_occupancy_away()'s matching comment.
        _home_decision = self._resolve_occupancy_home_fsm_state()
        await self._apply_occupancy_home_decision(_home_decision)

    async def handle_occupancy_vacation(self) -> None:
        """Handle vacation mode — apply deeper setback for extended away."""
        self._occupancy_mode = OCCUPANCY_VACATION
        # Issue #744 / Phase 6 Step 6: see handle_occupancy_away()'s matching comment.
        _vac_decision = self._resolve_occupancy_away_vacation_fsm_state(mode="vacation")
        await self._apply_occupancy_away_vacation_decision("vacation", _vac_decision)

    async def _scheduled_fan_teardown(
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
        if self.window_cooling.session_active:
            await self.window_cooling.end(outdoor_temp=0)
        if self.fan_owner.active and not fan_was_overridden:
            result = await self.fan_owner.deactivate(reason=reason)
            if end_nat_vent_session:
                self._end_nat_vent_session(result)

    def _next_bedtime(self, now: datetime) -> datetime | None:
        """The next ``sleep_time`` after ``now`` (local), or None when it is unset or malformed."""
        if sleep_plan(self.config) is not None:  # Issue #2008
            return next_schedule_event(self.config, CONF_SLEEP_TIME, now)
        raw = schedule_time(self.config, CONF_SLEEP_TIME)
        if not raw:
            return None
        try:
            parts = str(raw).split(":")
            bed = now.replace(hour=int(parts[0]), minute=int(parts[1]), second=0, microsecond=0)
        except ValueError, IndexError, TypeError:
            return None
        return bed if bed > now else bed + timedelta(days=1)

    async def handle_bedtime(self) -> None:
        """Apply bedtime setback."""
        # Issue #299: guard against double-write when this task is fired via async_create_task
        # in _check_startup_override() while apply_classification() runs in the same coordinator
        # cycle.  apply_classification() runs first (it is awaited), sets _temp_command_time, and
        # clears _temp_command_pending in its finally block.  By the time handle_bedtime() runs,
        # the flag is already clear — a time-based cooldown is required.
        # Issue #1050 (#1048 change 20): the guard only protects a write made INSIDE the sleep period
        # (the startup apply_classification() that already applied the sleep band). A write made
        # seconds BEFORE bedtime (e.g. a 22:29:50 daytime setpoint) must not swallow the bedtime
        # step — that delayed the sleep band up to 30 minutes. When sleep_time/wake_time are unset
        # _in_sleep_window() cannot answer (returns False), so keep the prior behavior there.
        if self._temp_command_time is not None and seconds_since(self._temp_command_time, now=dt_util.now()) < 30:
            _sleep_cfg_known = bool(
                schedule_time(self.config, CONF_SLEEP_TIME) and schedule_time(self.config, CONF_WAKE_TIME)
            )
            if not _sleep_cfg_known or _in_sleep_window(self._temp_command_time, self.config):
                _LOGGER.info(
                    "handle_bedtime: skipping — setpoint write within last 30s "
                    "(startup dedup guard) write_at=%s sleep_window_known=%s",
                    self._temp_command_time.isoformat(),
                    _sleep_cfg_known,
                )
                return
            _LOGGER.info(
                "handle_bedtime: proceeding — recent setpoint write at %s was before the sleep period",
                self._temp_command_time.isoformat(),
            )

        # Issue #498: occupancy/override/paused/nat-vent checks below now route through the
        # single shared gate (desired_state.decide_scheduled_band_gate()) also used by
        # apply_classification()/handle_morning_wakeup()/handle_pre_cool() — see that
        # function's docstring for the full rationale. Two behavior corrections land with
        # this refactor: (1) bedtime no longer has its own outdoor-vs-sleep_cool comparison
        # to decide whether nat-vent should keep running — that comparison could hand off to
        # AC prematurely even while outdoor was still well below indoor and the fan was doing
        # useful, cheaper work (finding #7); the engine's own per-tick
        # check_natural_vent_conditions() already manages the session correctly (outdoor-
        # reversal exit, sleep-aware cycling target), so bedtime just defers entirely while
        # nat-vent/WHF is active. (2) bedtime now also defers when paused by an open door/
        # window, which it never checked before (finding #11).
        # Issue #1119 follow-up: wait on an unconfirmed manual change (same as apply_classification/TOU).
        if self._scheduled_routine_waits_for_pending_override("bedtime setback"):
            if self._emit_event_callback and not self._recent_duplicate(
                "bedtime_setback_skipped", ("override_confirm_pending",)
            ):
                self._emit_event_callback("bedtime_setback_skipped", {"reason": "override_confirm_pending"})
            if self._today_record is not None:
                self._today_record.setback_skipped_reason = "override_confirm_pending"
            return
        # Issue #620: reconcile _paused_by_door with live sensor state first — a sensor open
        # since before any event-driven pause path ran would otherwise never be seen.
        await self._sync_paused_by_door_with_live_sensors()
        _gate = decide_scheduled_band_gate(
            occupancy_mode=self._occupancy_mode,
            manual_override_active=self._manual_override_active,
            paused_by_door=self._paused_by_door,
            natural_vent_active=self._natural_vent_active,
            whf_owns_hvac=self.fan_owner.owns_hvac(),
        )

        # Issue #85: vacation/away already has a setback — don't override it with sleep temps.
        # Issue #505: bedtime-specific sleep temps are still skipped, but the setback itself
        # must be actively reapplied here too — grace expiry landing inside the sleep window
        # routes here instead of apply_classification(), and the same "already active"
        # assumption can be false (e.g. a manual override cleared moments earlier).
        if _gate == ScheduledBandGate.DEFER_OCCUPANCY:
            _LOGGER.info(
                "Bedtime skipped — %s mode (reapplying setback instead of sleep temps)",
                self._occupancy_mode,
            )
            if self._emit_event_callback and not self._recent_duplicate(
                "bedtime_setback_skipped", ("occupancy", self._occupancy_mode)
            ):
                self._emit_event_callback(
                    "bedtime_setback_skipped",
                    {"reason": "occupancy", "occupancy": self._occupancy_mode},
                )
            if self._today_record is not None:
                self._today_record.setback_skipped_reason = "occupancy"
            if self._occupancy_mode == OCCUPANCY_VACATION:
                await self.handle_occupancy_vacation()
            else:
                await self.handle_occupancy_away()
            return

        if _gate == ScheduledBandGate.DEFER_OVERRIDE:
            _LOGGER.info(
                "Bedtime setback skipped — manual override active (mode=%s since %s)",
                self._manual_override_mode,
                self._manual_override_time,
            )
            _skip_dup = self._recent_duplicate("bedtime_setback_skipped", ("manual_override",))
            if self._emit_event_callback and not _skip_dup:
                self._emit_event_callback("bedtime_setback_skipped", {"reason": "manual_override"})
            if self._today_record is not None:
                self._today_record.setback_skipped_reason = "manual_override"
            return

        if _gate == ScheduledBandGate.DEFER_PAUSED:
            _LOGGER.info("Bedtime setback skipped — paused by open door/window")
            if self._emit_event_callback and not self._recent_duplicate("bedtime_setback_skipped", ("paused_by_door",)):
                self._emit_event_callback("bedtime_setback_skipped", {"reason": "paused_by_door"})
            if self._today_record is not None:
                self._today_record.setback_skipped_reason = "paused_by_door"
            return

        # Issue #498: capture whether the fan is user-overridden BEFORE clear_manual_
        # override() runs. clear_manual_override() unconditionally calls
        # fan_owner.clear_fan_override(), which resets fan_owner.override_active to False as a side
        # effect — reading fan_owner.override_active AFTER that call always sees it
        # already cleared, silently defeating the "not fan_owner.override_active" guard
        # below (this was true of handle_bedtime()'s guard even before this fix; it was
        # never actually exercised because it read a flag clear_manual_override() had
        # just zeroed). Same capture-before-clear pattern already used at :3648 for
        # _manual_override_mode/_manual_override_source.
        _fan_was_overridden = self.fan_owner.override_active
        _rf_timer_hours_before_clear = self.fan_owner.remote_timer_hours

        _LOGGER.info("Bedtime setback: clearing any pending override state before applying sleep setback")
        self.clear_manual_override(reason="bedtime")

        # Issue #874 / #1222: clear_manual_override() clears the override flags but not the grace tied to that
        # override; ending it here (one shared helper, same predicate as the coordinator's orphaned-grace watchdog)
        # keeps the watchdog's ERROR for real inconsistencies. Non-override graces are left alone.
        self._end_grace_left_protecting_nothing("bedtime", remote_timer_hours=_rf_timer_hours_before_clear)

        c = self._current_classification
        if not c:
            if self._today_record is not None:
                self._today_record.setback_skipped_reason = "no_classification"
            # No sleep target available — deactivate fan/economizer unless nat-vent/WHF owns it.
            if _gate != ScheduledBandGate.DEFER_NAT_VENT:
                await self._scheduled_fan_teardown(
                    _R("reason_bedtime_no_classification"), fan_was_overridden=_fan_was_overridden
                )
            return

        _sleep_band = select_comfort_band(
            c,
            self.config,
            occupancy_mode=self._occupancy_mode,
            in_sleep_window=True,
            aggressive_savings=bool(self.config.get("aggressive_savings", False)),
            tou_peak=self._active_tou_peak(),  # Issue #1984: bedtime inside a "Lower" (or "Off") high-cost period
            safety_hold=self._linked_hold,  # Issue #1986: left to a linked zone
            at=dt_util.now(),
        )

        # Issue #498: bedtime no longer decides for itself whether nat-vent/WHF "can still
        # reach" the sleep target — it just leaves an active session alone (skips fan
        # deactivation) and always still computes/emits the sleep band exactly as before.
        # The low-level fan_owner.owns_hvac() choke-point guard inside _set_temperature() (used by
        # _apply_comfort_band() below) continues to silently no-op the actual write for
        # WHF/BOTH — same as it always has; FAN_MODE_HVAC coexists with the compressor so its
        # write goes through normally. This is deliberately NOT a second copy of that
        # archetype decision — bedtime only decides "touch the fan or not."
        if _gate == ScheduledBandGate.DEFER_NAT_VENT:
            _LOGGER.info("Bedtime: nat-vent/WHF session active — leaving fan alone")
        else:
            await self._scheduled_fan_teardown(
                _R("reason_bedtime_nv_not_active"), fan_was_overridden=_fan_was_overridden
            )

        if (
            _gate == ScheduledBandGate.DEFER_NAT_VENT
            and self._emit_event_callback
            and not self._recent_duplicate("nat_vent_bedtime_continue", (_fan_device_label(self.config),))
        ):
            self._emit_event_callback(
                "nat_vent_bedtime_continue",
                {
                    "fan_device": _fan_device_label(self.config),
                    "outdoor_temp": self._last_outdoor_temp,
                    "sleep_cool": _sleep_band.ceiling,
                },
            )
        if self._today_record is not None:
            # Issue #402: key off _sleep_band.active (the edge _apply_comfort_band() actually
            # arms below), not c.hvac_mode. On a warm/mild day c.hvac_mode is "off", but the
            # sleep band's ceiling is still armed as a single-setpoint cool backstop — the
            # setback WAS applied, but the original `if hvac_mode == "heat"/"cool"` check had
            # no branch for "off", so DailyRecord never recorded it (and neither Applied nor
            # Skipped ever got populated on the majority of nights in a mild climate).
            if _sleep_band.active == "floor":
                self._today_record.setback_heat_applied_f = _sleep_band.floor
                _comfort_heat_f = self.config.get("comfort_heat", DEFAULT_COMFORT_HEAT)
                self._today_record.setback_depth_f = abs(_comfort_heat_f - _sleep_band.floor)
            elif _sleep_band.active == "ceiling":
                self._today_record.setback_cool_applied_f = _sleep_band.ceiling
                _comfort_cool_f = self.config.get("comfort_cool", DEFAULT_COMFORT_COOL)
                self._today_record.setback_depth_f = abs(_comfort_cool_f - _sleep_band.ceiling)
        await self._apply_comfort_band(
            _sleep_band,
            reason=_R(
                "reason_bedtime_sleep_band",
                floor=self._band_num(_sleep_band.floor),
                ceiling=self._band_num(_sleep_band.ceiling),
            ),
        )
        # Issue #1596: emitted AFTER the write, with what the thermostat was actually sent.
        if self._emit_event_callback:
            self._emit_event_callback(
                "bedtime_setback",
                {
                    "mode": c.hvac_mode,
                    "floor": _sleep_band.floor,
                    "ceiling": _sleep_band.ceiling,
                    "active": _sleep_band.active,
                    "modifier": c.setback_modifier,
                    **mode_write_fields(self._last_band_write),
                },
            )

    async def handle_pre_cool(
        self,
        indoor_temp: float | None,
        nat_vent_just_closed: bool,
        *,
        modifier: float | None = None,
        classification: DayClassification | None = None,
    ) -> CodedText:
        """Apply overnight pre-cool setpoint to bank cold thermal mass before a hot day.

        Fires at the pre-cool trigger time (nat-vent close + delay, or wake_time - 4h), gated by
        ``resolve_pre_cool_modifier()`` — either a warming trend tonight, or tomorrow's forecast
        classifying hot on its own (Issue #558, closing the plateau gap where consecutive hot
        days with no further warming got no overnight banking at all).
        ``modifier``: the eligibility the caller already judged for this night (the coordinator, which knows
        when the trigger was decided and which day the night wakes into -- Issue #1378). ``None`` judges it
        from the current classification as before.
        ``classification``: the plan the caller holds when this engine has none yet. After a restart the coordinator
        restores its classification at once, but the engine only gets one from ``apply_classification()``, which is
        skipped for the 300 s start-up coalesce; a pre-cool trigger falling in that window used to crash on the
        missing plan and lose the night's pre-cool. The engine's own classification wins when it has one.
        Suppressed when nat-vent already brought indoor to or below the target.
        Returns a short status for logging: a ``CodedText`` (Issue #1341) whose text is the English line, whose ``code``
        is what the coordinator compares (``skipped_*``, ``suppressed_session``, ``suppressed_achieved``, ``applied``,
        ``not_applied``) and whose ``msg`` carries the same line, with typed params, for the viewer's language.
        """
        c = self._current_classification or classification
        _modifier = modifier if modifier is not None else (resolve_pre_cool_modifier(c, self.config) if c else None)
        if _modifier is None:
            _LOGGER.info(
                "Pre-cool trigger fired: skipped — no warming trend and tomorrow not hot (modifier=%s)",
                getattr(c, "setback_modifier", "n/a"),
            )
            return CodedText("skipped_not_eligible", i18n.Msg("status.pre_cool.skipped_not_eligible"))

        # Issue #1371 (defence in depth): pre-cool banks cold thermal mass overnight. A late timer, a restart
        # or an old schedule must never arm the sleep band's lowered ceiling while people are awake.
        if not _in_sleep_window(dt_util.now(), pre_cool_sleep_window_config(self.config)):
            _LOGGER.info("Pre-cool trigger fired: skipped — awake hours (pre-cool runs only in the sleep window)")
            return CodedText("skipped_awake", i18n.Msg("status.pre_cool.skipped_awake"))

        # Issue #1699: no overnight banking in a zone that cannot cool now (cool lockout, season Heat only, or no
        # cooling equipment). The comfort band keeps the floor with heat; nothing about the pre-cool is written.
        if not self._zone_bank_allowed(zc.FAMILY_COOL):
            _LOGGER.info("Pre-cool trigger fired: skipped — cooling unavailable in this zone now (lockout or season)")
            return CodedText("skipped_cool_unavailable", i18n.Msg("status.pre_cool.skipped_cool_unavailable"))

        # Issue #593: computed up front (pure config + modifier, no gate/indoor dependency)
        # so the DEFER_NAT_VENT "active_session" branch below can show the target it's
        # deferring to, not just a generic "already achieved" label that never applied here.
        pre_cool_target = compute_pre_cool_target(self.config, _modifier)

        # Issue #498: occupancy/override/paused/nat-vent checks below now route through the
        # single shared gate (desired_state.decide_scheduled_band_gate()) also used by
        # apply_classification()/handle_bedtime()/handle_morning_wakeup() — see that
        # function's docstring for the full rationale. Pre-cool previously had ZERO nat-vent/
        # WHF awareness of its own, relying entirely on the low-level fan_owner.owns_hvac() choke-
        # point guard inside _set_temperature() to silently no-op the write — this makes that
        # deferral explicit and observable, and also adds a paused-by-door check it never had
        # (finding #11). Deferring to an active nat-vent/WHF session loses nothing: pre-cool's
        # own compute_pre_cool_target() floors at sleep_heat + hysteresis, the exact anchor
        # nat_vent_temperature_check() already cycles the fan around during the sleep window —
        # free cooling is already doing at least as much work as pre-cool's own AC ceiling
        # would (Issue #498 finding #8a).
        # Issue #1119 follow-up: wait on an unconfirmed manual change (same as apply_classification/TOU).
        if self._scheduled_routine_waits_for_pending_override("pre-cool"):
            return CodedText("skipped_override_pending", i18n.Msg("status.pre_cool.skipped_override_pending"))
        # Issue #620: reconcile _paused_by_door with live sensor state first — a sensor open
        # since before any event-driven pause path ran would otherwise never be seen.
        await self._sync_paused_by_door_with_live_sensors()
        _gate = decide_scheduled_band_gate(
            occupancy_mode=self._occupancy_mode,
            manual_override_active=self._manual_override_active,
            paused_by_door=self._paused_by_door,
            natural_vent_active=self._natural_vent_active,
            whf_owns_hvac=self.fan_owner.owns_hvac(),
        )

        # Issue #505: reapply the setback here too, same rationale as apply_classification()/
        # handle_bedtime() — "already active" is not guaranteed once an override has cleared.
        if _gate == ScheduledBandGate.DEFER_OCCUPANCY:
            _LOGGER.info(
                "Pre-cool skipped — %s mode (reapplying setback instead of pre-cool)",
                self._occupancy_mode,
            )
            if self._occupancy_mode == OCCUPANCY_VACATION:
                await self.handle_occupancy_vacation()
            else:
                await self.handle_occupancy_away()
            return CodedText(
                "skipped_occupancy", i18n.Msg("status.pre_cool.skipped_occupancy", mode=self._occupancy_mode)
            )

        if _gate == ScheduledBandGate.DEFER_OVERRIDE:
            _LOGGER.info(
                "Pre-cool skipped — manual override active (mode=%s since %s)",
                self._manual_override_mode,
                self._manual_override_time,
            )
            return CodedText("skipped_manual_override", i18n.Msg("status.pre_cool.skipped_manual_override"))

        if _gate == ScheduledBandGate.DEFER_PAUSED:
            _LOGGER.info("Pre-cool skipped — paused by open door/window")
            return CodedText("skipped_paused", i18n.Msg("status.pre_cool.skipped_paused"))

        if _gate == ScheduledBandGate.DEFER_NAT_VENT:
            _fan_cfg_pc = self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
            _LOGGER.info(
                "Pre-cool deferred — nat-vent/WHF session active (fan_mode=%s); free cooling already"
                " chasing at least as cold a target",
                _fan_cfg_pc,
            )
            if self._emit_event_callback:
                self._emit_event_callback(
                    "pre_cool_suppressed_nat_vent",
                    {
                        "modifier": _modifier,
                        "reason": "active_session",
                        "target": pre_cool_target,
                        "indoor": indoor_temp,
                    },
                )
            if _fan_cfg_pc in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
                return CodedText("suppressed_session", i18n.Msg("status.pre_cool.suppressed_session"))
            # FAN_MODE_HVAC: fall through and arm the pre-cool ceiling, fan keeps running.

        sleep_cool = float(self.config.get(CONF_SLEEP_COOL, DEFAULT_SLEEP_COOL))
        sleep_heat_floor = float(self.config.get(CONF_SLEEP_HEAT, DEFAULT_SLEEP_HEAT))
        hysteresis = float(self.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F))
        raw_target = sleep_cool + _modifier  # negative modifier lowers the ceiling below sleep_cool
        floor = sleep_heat_floor + hysteresis

        _LOGGER.info(
            "Pre-cool trigger fired: indoor=%s°F, target=%.1f°F, modifier=%.1f (sleep_cool=%.1f, floor=%.1f)",
            f"{indoor_temp:.1f}" if indoor_temp is not None else "unknown",
            pre_cool_target,
            _modifier,
            sleep_cool,
            floor,
        )

        if raw_target < floor:
            _LOGGER.warning(
                "Pre-cool target %.1f°F below floor %.1f°F (sleep_heat=%.1f + hysteresis=%.1f); clamped to %.1f°F",
                raw_target,
                floor,
                sleep_heat_floor,
                hysteresis,
                pre_cool_target,
            )

        # If nat-vent just closed and already achieved target: suppress AC
        if nat_vent_just_closed and indoor_temp is not None and indoor_temp <= pre_cool_target:
            _LOGGER.info(
                "Pre-cool suppressed: nat-vent brought indoor to %.1f°F (target %.1f°F) — no AC needed",
                indoor_temp,
                pre_cool_target,
            )
            if self._emit_event_callback:
                self._emit_event_callback(
                    "pre_cool_suppressed_nat_vent",
                    {
                        "indoor": indoor_temp,
                        "target": pre_cool_target,
                        "modifier": _modifier,
                        "reason": "achieved",
                    },
                )
            return CodedText(
                "suppressed_achieved",
                i18n.Msg(
                    "status.pre_cool.suppressed_achieved",
                    indoor=i18n.Temp(indoor_temp, self._temp_unit, 1),
                    target=i18n.Temp(pre_cool_target, self._temp_unit, 1),
                ),
            )

        # Get sleep heat floor from current sleep band so we preserve it
        # narrowing: a caller-judged modifier exists only when the caller holds a classification, and the engine's
        # own judgment (modifier None) returned above without one. (The coordinator passes its restored plan, so a
        # restart inside the start-up coalesce, before apply_classification() ran, still gets its pre-cool.)
        assert c is not None  # narrowing: see above
        _sleep_band = select_comfort_band(
            c,
            self.config,
            occupancy_mode=self._occupancy_mode,
            in_sleep_window=True,
            aggressive_savings=bool(self.config.get("aggressive_savings", False)),
            safety_hold=self._linked_hold,  # Issue #1986: left to a linked zone
        )
        _pre_cool_band = ComfortBand(
            floor=_sleep_band.floor,
            ceiling=pre_cool_target,
            active="ceiling",
            reason=_R("reason_pre_cool_banking", target=self._tp(pre_cool_target, 0)),
            context=BAND_CONTEXT_SLEEP,  # Issue #1371: a night band; keeps #1345 readers on a known context
            night=True,
        )

        _pre_cool_result = await self._apply_comfort_band(
            _pre_cool_band,
            reason=_R(
                "reason_pre_cool_band",
                floor=self._band_num(_sleep_band.floor),
                ceiling=self._band_num(pre_cool_target),
            ),
            mode_reason="pre_cool",  # Issue #1371: deliberate for the settling guard (spec R3)
        )
        # Issue #1049 (change 5): announce AFTER the write, with its real outcome -- the
        # event/log used to claim "applied" before anything was sent.
        _pre_cool_outcome = hvac_outcome_label(_pre_cool_result)
        if self._emit_event_callback:
            self._emit_event_callback(
                "pre_cool_applied",
                {
                    "target": pre_cool_target,
                    "modifier": _modifier,
                    "sleep_cool": sleep_cool,
                    "floor": floor,
                    "indoor": indoor_temp,
                    "nat_vent_suppressed": False,
                    "outcome": _pre_cool_outcome,
                },
            )

        if _pre_cool_outcome == "sent":
            # Issue #1120: the thermostat now holds the pre-cool band (set AFTER the write, which cleared
            # any earlier one); rows written while it is held quote it.
            self._pre_cool_band_in_force = _pre_cool_band
            self._pre_cool_band_since = dt_util.now()
            _LOGGER.info(
                "Pre-cool setpoint applied: cool ceiling %.1f°F (heat floor unchanged at %.1f°F)",
                pre_cool_target,
                _sleep_band.floor,
            )
            return CodedText(
                "applied", i18n.Msg("status.pre_cool.applied", target=i18n.Temp(pre_cool_target, self._temp_unit, 1))
            )
        _LOGGER.info(
            "Pre-cool setpoint NOT applied (%s): cool ceiling %.1f°F was intended",
            _pre_cool_outcome,
            pre_cool_target,
        )
        return CodedText(
            "not_applied",
            i18n.Msg(
                "status.pre_cool.not_applied",
                outcome=(
                    i18n.Code(_PRE_COOL_OUTCOME_WORDS[_pre_cool_outcome])
                    if _pre_cool_outcome in _PRE_COOL_OUTCOME_WORDS
                    else _pre_cool_outcome
                ),
                target=i18n.Temp(pre_cool_target, self._temp_unit, 1),
            ),
        )

    async def handle_morning_wakeup(self, indoor_temp: float | None = None) -> None:
        """Restore comfort for morning wake-up."""
        # Issue #498: occupancy/override/paused/nat-vent checks below now route through the
        # single shared gate (desired_state.decide_scheduled_band_gate()) also used by
        # apply_classification()/handle_bedtime()/handle_pre_cool() — see that function's
        # docstring for the full rationale. This closes the 06:30 wake-up bug directly: the
        # fan-deactivation call below now skips whenever nat-vent/WHF owns HVAC (previously
        # unconditional — confirmed live: "Fan deactivated -- morning wakeup" -> "Comfort
        # band applied (cool)" -> nat-vent had to re-engage a minute later to correct it) and
        # skips whenever the user is overriding the fan (previously missing that check
        # entirely, unlike handle_bedtime()). It also now defers when paused by an open door/
        # window, which it never checked before (finding #11).
        # Issue #1119 follow-up: wait on an unconfirmed manual change (same as apply_classification/TOU).
        if self._scheduled_routine_waits_for_pending_override("morning wake-up"):
            if self._emit_event_callback:
                self._emit_event_callback("morning_wakeup_skipped", {"reason": "override_confirm_pending"})
            return
        # Issue #620: reconcile _paused_by_door with live sensor state first — a sensor open
        # since before any event-driven pause path ran would otherwise never be seen.
        await self._sync_paused_by_door_with_live_sensors()
        _gate = decide_scheduled_band_gate(
            occupancy_mode=self._occupancy_mode,
            manual_override_active=self._manual_override_active,
            paused_by_door=self._paused_by_door,
            natural_vent_active=self._natural_vent_active,
            whf_owns_hvac=self.fan_owner.owns_hvac(),
        )

        # Issue #85: skip comfort restore when nobody is home.
        if _gate == ScheduledBandGate.DEFER_OCCUPANCY:
            _LOGGER.info(
                "Morning wakeup skipped — occupancy mode is '%s'",
                self._occupancy_mode,
            )
            if self._emit_event_callback:
                self._emit_event_callback(
                    "morning_wakeup_skipped",
                    {"reason": "occupancy", "occupancy": self._occupancy_mode},
                )
            return

        if _gate == ScheduledBandGate.DEFER_OVERRIDE:
            _LOGGER.info(
                "Morning wakeup skipped — manual override active (mode=%s since %s)",
                self._manual_override_mode,
                self._manual_override_time,
            )
            if self._emit_event_callback:
                self._emit_event_callback("morning_wakeup_skipped", {"reason": "manual_override"})
            return

        if _gate == ScheduledBandGate.DEFER_PAUSED:
            _LOGGER.info("Morning wakeup skipped — paused by open door/window")
            if self._emit_event_callback:
                self._emit_event_callback("morning_wakeup_skipped", {"reason": "paused_by_door"})
            return

        # Issue #498: capture whether the fan is user-overridden BEFORE clear_manual_
        # override() runs — it unconditionally calls fan_owner.clear_fan_override(), which resets
        # fan_owner.override_active to False as a side effect. Reading fan_owner.override_active
        # after that call would always see it already cleared, silently defeating the "not
        # overridden" guard below (this is precisely how the reported 06:30 bug's fix could
        # have looked complete while still doing nothing — same capture-before-clear
        # pattern already used at :3648 and now in handle_bedtime()).
        _fan_was_overridden = self.fan_owner.override_active
        _rf_timer_hours_before_clear = self.fan_owner.remote_timer_hours

        _LOGGER.info("Morning wakeup: clearing any pending override state before restoring comfort")
        self.clear_manual_override(reason="morning_wakeup")

        # Issue #874 / #1222: clear_manual_override() clears the override flags but not the grace tied to that
        # override; ending it here (one shared helper, same predicate as the coordinator's orphaned-grace watchdog)
        # keeps the watchdog's ERROR for real inconsistencies. Non-override graces are left alone.
        self._end_grace_left_protecting_nothing("morning_wakeup", remote_timer_hours=_rf_timer_hours_before_clear)

        # Deactivate fan if still running from overnight — unless the user is overriding it
        # or nat-vent/WHF currently owns HVAC (Issue #498 fix — see docstring note above).
        if _gate != ScheduledBandGate.DEFER_NAT_VENT:
            await self._scheduled_fan_teardown(
                _R("reason_morning_wakeup_fan"), fan_was_overridden=_fan_was_overridden, end_nat_vent_session=False
            )

        c = self._current_classification
        if not c:
            return

        # Morning pre-cool overshoot guard: warn if indoor is below comfort_heat (heat may fire)
        _current_indoor = indoor_temp
        _comfort_heat = float(comfort_setting(self.config, "comfort_heat", DEFAULT_COMFORT_HEAT))
        if _current_indoor is not None:
            if _current_indoor < _comfort_heat:
                # Issue #874: a setpoint command issued moments ago (e.g. this same
                # morning-wakeup cycle applying the daytime band) can transiently read
                # indoor below comfort_heat before the thermostat catches up — that's
                # expected, not an anomaly. Only warn when there's no recent command to
                # explain the gap.
                if (
                    self._temp_command_time is not None
                    and seconds_since(self._temp_command_time, now=dt_util.now()) < 30
                ):
                    _LOGGER.info(
                        "Morning check: indoor %.1f°F below comfort_heat %.1f°F — "
                        "pre-cool overshoot; heat may fire (recent setpoint command)",
                        _current_indoor,
                        _comfort_heat,
                    )
                else:
                    _LOGGER.warning(
                        "Morning check: indoor %.1f°F below comfort_heat %.1f°F — pre-cool overshoot; heat may fire",
                        _current_indoor,
                        _comfort_heat,
                    )
                if self._emit_event_callback:
                    self._emit_event_callback(
                        "pre_cool_overshoot",
                        {"indoor": _current_indoor, "comfort_heat": _comfort_heat},
                    )
            else:
                _LOGGER.info(
                    "Morning check: indoor %.1f°F ≥ comfort_heat %.1f°F — within guard",
                    _current_indoor,
                    _comfort_heat,
                )

        # Issue #498: wakeup doesn't decide the WHF-vs-HVAC-fan archetype question itself —
        # it just leaves an active nat-vent/WHF session's fan alone (handled above) and
        # always still computes/emits the daytime band exactly as it did before this fix.
        # The low-level fan_owner.owns_hvac() choke-point guard inside _set_temperature() (used
        # by _apply_comfort_band() below) silently no-ops the actual write for WHF/BOTH;
        # FAN_MODE_HVAC coexists with the compressor so its write goes through normally.
        #
        # Issue #711: "leaving fan alone" used to mean literally nothing re-checked the
        # session until the next periodic/temp-change tick (up to 5 min later, via the
        # backstop timer) — by which point indoor could already have drifted past the new,
        # tighter daytime thresholds (this function has just armed a *new* comfort band
        # above). A session that was healthily cycling under the looser sleep-window band
        # could coast straight through the graceful daytime cycle-off point and hit the hard
        # exit floor before daytime rules ever got a look at it (confirmed live, 2026-08-21).
        # nat_vent_temperature_check() already contains the correct sleep-aware cycling/exit
        # logic for exactly this situation — call it now, at the moment the new band takes
        # effect, instead of waiting for an unrelated later tick. Guarded on indoor_temp not
        # being None: that function's signature requires a real reading, and this same "guard
        # not available" case already causes the morning pre-cool overshoot check above to
        # skip entirely.
        if _gate == ScheduledBandGate.DEFER_NAT_VENT:
            _LOGGER.info("Morning wakeup: nat-vent/WHF session active — re-checking against daytime band")
            if indoor_temp is not None:
                await self.nat_vent_temperature_check(indoor_temp, outdoor=self._last_outdoor_temp)

        # Arm the daytime comfort band — waking up exits the sleep window.
        _wakeup_band = select_comfort_band(
            c,
            self.config,
            occupancy_mode=self._occupancy_mode,
            in_sleep_window=False,
            aggressive_savings=bool(self.config.get("aggressive_savings", False)),
            tou_peak=self._active_tou_peak(),  # Issue #1984: wake-up inside a "Lower" (or "Off") high-cost period
            safety_hold=self._linked_hold,  # Issue #1986: left to a linked zone
            at=dt_util.now(),
        )
        # Issue #591 (found via further investigation of wakeup_preserves_whf_manual_override):
        # handle_morning_wakeup() itself is reachable from multiple overlapping trigger paths,
        # same as apply_classification()/handle_bedtime() — that scenario has it invoked twice
        # within the same wake-up. Without a dedup guard here, the second call's unconditional
        # morning_wakeup marker survived even after hvac_write_blocked_whf_active (below) was
        # deduped, becoming the new trailing "last observable decision" and masking the correct
        # outcome. Windowed (not permanent) — this event legitimately fires once per real
        # wake-up, hours apart.
        await self._apply_comfort_band(
            _wakeup_band,
            reason=_R(
                "reason_morning_wakeup_band",
                floor=self._band_num(_wakeup_band.floor),
                ceiling=self._band_num(_wakeup_band.ceiling),
            ),
        )
        # Issue #1596: emitted AFTER the write, with what the thermostat was actually sent; the outcome is part of the
        # dedup signature, so a held wake-up followed by a sent one inside the window is two rows.
        _write_fields = mode_write_fields(self._last_band_write)
        _wakeup_sig = (
            c.hvac_mode,
            round(_wakeup_band.floor, 2),
            round(_wakeup_band.ceiling, 2),
            _wakeup_band.active,
            _write_fields["outcome"],
            _write_fields.get("held_reason"),
        )
        if self._emit_event_callback and not self._recent_duplicate("morning_wakeup", _wakeup_sig, window_seconds=600):
            self._emit_event_callback(
                "morning_wakeup",
                {
                    "mode": c.hvac_mode,
                    "floor": _wakeup_band.floor,
                    "ceiling": _wakeup_band.ceiling,
                    "active": _wakeup_band.active,
                    **_write_fields,
                },
            )

    def _any_monitored_sensor_open(self) -> bool:
        """Return True if any monitored door/window sensor is currently open.

        Single choke point for this check (Issue #561) — previously re-derived inline at
        each call site (``_sensor_check_callback and _sensor_check_callback()``). Callers
        that need to know whether a nat-vent session is still legitimately justified by an
        open sensor, rather than only by the ``_natural_vent_active``/``fan_owner.active`` flags,
        should read this directly instead of trusting those flags as a proxy — flags can
        outlive the sensor state that justified them (see ``nat_vent_temperature_check()``'s
        reactivation branch and ``fan_owner._reconcile_physical_drift()``'s preserve-session branch).
        """
        return bool(self._sensor_check_callback and self._sensor_check_callback())

    def _any_monitored_sensor_settled_open(self) -> bool:
        """A monitored sensor holds open AND is past its own open delay (Issue #1227).

        Asked per sensor by the coordinator: a window open for hours stays open while a second door is
        still inside its delay (a house-wide "nothing pending" test would hide it and let HVAC run into it).
        Without a coordinator (bare engines, the simulator) it falls back to holding-open AND nothing pending.
        """
        settled_cb = getattr(self, "_sensor_settled_open_callback", None)  # partially built engines in tests
        if settled_cb is not None:
            return bool(settled_cb())
        return self._any_monitored_sensor_holding_open() and not self._sensor_debounce_pending

    def _any_monitored_sensor_open_and_settled(self) -> bool:
        """A monitored sensor READS open (not dark) AND is past its own open delay (Issue #1289).

        The nat-vent START read (the idle-open reactivation gate). "Is the house open?" needs only ONE
        sensor open past its own delay; a second door still inside its delay is irrelevant. A dark sensor
        never counts (Issue #1181: dark never starts the fan). Without a coordinator (bare engines, the
        simulator) it falls back to raw-open AND nothing pending house-wide.
        """
        cb = getattr(self, "_sensor_open_settled_callback", None)  # partially built engines in tests
        if cb is not None:
            return bool(cb())
        return self._any_monitored_sensor_open() and not self._sensor_debounce_pending

    def _no_live_open_sensor_for_start(self) -> bool:
        """True when a pause-held fan START must be refused: no sensor reads open past its own delay (Issue #1289).

        For the start sites that act on an existing door/window pause (paused-by-door reactivation, grace-expiry
        re-check): the pause may be held only by a dark sensor (last reading open,
        Issue #1181) or the check may run on a refresh caused by a door still inside its delay -- neither may start
        the fan. Without a coordinator (bare engines, the simulator) there is no per-sensor read: never refuses,
        which keeps those paths' previous behavior.
        """
        cb = getattr(self, "_sensor_open_settled_callback", None)
        return cb is not None and not cb()

    def _any_monitored_sensor_holding_open(self) -> bool:
        """Return True if any monitored sensor must keep a door/window pause alive (Issue #1181, owner decision D1).

        ``_any_monitored_sensor_open()`` plus the dark case: a sensor that went unavailable/unknown/missing
        after last reading OPEN still counts as open here. This is the read for every decision that ENDS a
        pause or restores HVAC after one; starting a pause keeps asking ``_any_monitored_sensor_open()`` so a
        dark sensor never starts one. Falls back to ``_any_monitored_sensor_open()`` when the coordinator wired
        no hold callback (bare engines in tests, the simulator).
        """
        if self._sensor_hold_callback is not None:
            return bool(self._sensor_hold_callback())
        return self._any_monitored_sensor_open()

    def forget_occupant_hvac_on(self) -> None:
        """The heating or cooling the occupant switched on has ended: nothing left to compare the fan with."""
        self._occupant_hvac_on_at = None

    def _spawn_whf_task(self, coro: Any) -> Any:
        """Start a WHF safety coroutine as a config-entry task when the coordinator supplied a spawner."""
        if self._spawn_callback is not None:
            return self._spawn_callback(coro)
        return self.hass.async_create_task(coro)  # fallback: no coordinator (tests, shadow engine)

    def _end_grace_left_protecting_nothing(self, reason: str, *, remote_timer_hours: float | None = None) -> None:
        """End, on purpose, an override grace that no longer protects anything (Issues #1204 edge, #874, #1222).

        ``fan_owner.end_fan_override_for_rule2_stop()`` keeps the fan override's grace for the occupant's pending HVAC
        change (it blocks a nat-vent restart over it). When that change then self-resolves, the grace protects nothing:
        the coordinator's orphaned-grace watchdog would reap it with an ERROR meant for a real inconsistency. End it
        here instead, through the same cancel + FSM pair ``fan_owner.end_fan_override_and_grace()`` uses. The predicate
        is the watchdog's own (``decide_orphaned_grace``), so the two can never disagree.

        Also the one place the three "a transition cleared the override" callers end its grace (Issue #1222):
        bedtime and wake-up (#874) and leaving home (away/vacation). Only an override-protecting grace is touched, so
        fan-off, window-close, dashboard-resume and nat-vent-exit graces (``grace_protects_override`` False) and
        their holds survive. ``clear_manual_override()`` has already run, so the predicate sees no override left.
        ``remote_timer_hours`` is the caller's ``fan_owner.remote_timer_hours`` read BEFORE that clear (the clear wipes
        it, and the ``grace_cancelled`` row reports the RF-timer length); None when no fan override was running.
        """
        from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind
        from .override_orphaned_grace import decide_orphaned_grace

        if not decide_orphaned_grace(
            grace_active=bool(self._grace_active),
            grace_protects_override=bool(self._grace_protects_override),
            manual_override_active=bool(self._manual_override_active),
            fan_override_active=bool(self.fan_owner.override_active),
            override_confirm_pending=bool(self._override_confirm_pending),
        ):
            return
        self._cancel_grace_intentionally(reason, remote_timer_hours=remote_timer_hours)
        self._resolve_override_grace_fsm_state(kind=_OGFEventKind.OVERRIDE_CANCELLED)
        self._refresh_cards_after_ending("grace")

    def _refresh_cards_after_ending(self, what: str) -> None:
        """Push the override/grace cards once an override/grace ending is complete (Issue #1264).

        The Status/Fan cards read ``coordinator.data``. An ending made off the listener path (a WHF safety stop from its
        settle/tick/verify timer, leaving home, bedtime) otherwise showed the ended grace until some unrelated refresh
        (15-26 s after a sealed stop on a dual-entity install). Called after every flag is cleared, so the cards never
        read a half-ended state. Display only, deliberately not a coordinator refresh: a refresh runs the automation
        cycle, and pulling it forward here would decide over an occupant change that is not protected yet (start-up
        coalescing). ``cancel_override()`` and the grace expiry run their full refresh on their own.
        """
        _LOGGER.debug("Pushing card status after %s ended role=%s", what, self.role)
        if self._push_card_status_callback:
            self._push_card_status_callback()

    def adopt_nat_vent_session(self) -> None:
        """The fan's reconcile took over a running fan as natural ventilation."""
        if not self._natural_vent_active:
            self._close_windows_advised = False  # Issue #1225 item 3: session-start edge
        self._natural_vent_active = True
        # Issue #821: a fresh session activating — reset the exit sustain-confirmation
        # state (stale candidate/timing from a prior session must never leak into a
        # new one) and arm the family-switch lockout's dwell clock.
        self._nat_vent_exit_candidate_reason = None
        self._nat_vent_exit_candidate_since = None
        self.heat_or_cool.arm_comfort_family("cooling", dt_util.now())

    def forget_nat_vent_session(self) -> None:
        """The fan is off, whoever stopped it: no natural ventilation session either."""
        self._natural_vent_active = False
        self._nat_vent_soft_start = False

    def end_cancelled_fan_grace(self, trigger: str | None) -> None:
        """The occupant's fan grace was cancelled while a thermostat change may be waiting for its confirmation.

        The FSM reads the cancelled grace's trigger to tell a fan grace from the occupant's own: restore it for that
        one read so a pending thermostat confirmation survives (the unprotected-grace-expiry path).
        """
        from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind

        self._last_grace_trigger = trigger
        self._resolve_override_grace_fsm_state(kind=_OGFEventKind.GRACE_TIMER_EXPIRED)
        self._last_grace_trigger = None

    def _end_nat_vent_session(self, result: FanCommandResult) -> bool:
        """Clear nat-vent session bookkeeping only once the paired fan command actually ran.

        Returns True when the session was ended, False when it was preserved because the fan
        command was deferred or, in observe-only, not sent (``DRY_RUN``, Issue #1304).
        (Issue #1141: ``_exit_nat_vent()`` records the window pause only on
        True -- a pause and a live session must never both be recorded).

        The sole place ``_natural_vent_active``/``_nat_vent_soft_start`` are cleared in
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
        opens with ``if not self._natural_vent_active: return``.
        """
        if result is FanCommandResult.DRY_RUN:
            # Issue #1304: observe-only sent no stop, so the fan is still running and the session is still real. The
            # caller emits no exit/escalation row; re-enabling automation lets the next check end it for real.
            _LOGGER.debug("Nat-vent session kept — fan stop not sent (observe-only) role=%s", self.role)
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
        self._natural_vent_active = False
        self._nat_vent_soft_start = False
        self._close_windows_advised = False  # Issue #1142: the next ventilation session may advise once again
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
        ``_exit_nat_vent()`` -- the same choke point, so restore, grace and events behave exactly as for an
        immediate exit. Re-arming replaces the previous timer (``_rearm_timer``); ``cleanup()`` cancels it.

        The original exit's ``reason`` / ``event_type`` / ``event_payload`` are carried through (this is reached
        from every ``_exit_nat_vent()`` caller, not only the door/window one), and the retry is bound to the
        session live now (``_nat_vent_session_seq``): a session boundary cancels it, and the retry re-checks.
        """
        if _refuse_if_shut_down(self, "schedule deferred nat-vent closed exit"):
            return
        applies_at = self.fan_owner.rate_limited_until
        if isinstance(applies_at, datetime):
            delay = max((applies_at - dt_util.now()).total_seconds(), 0.0) + 1.0
        else:
            delay = float(FAN_MIN_TOGGLE_INTERVAL_S)
        # Issue #1304: in observe-only this re-arms every 5 min while the session runs on; keep that quiet.
        (_LOGGER.debug if self.dry_run else _LOGGER.info)(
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
            self._spawn_whf_task(self._retry_deferred_closed_exit(reason, event_type, event_payload, session_seq))

        self._rearm_timer("_nat_vent_closed_exit_retry_cancel", delay, _retry_due)

    async def _retry_deferred_closed_exit(
        self,
        reason: str,
        event_type: str | None,
        event_payload: dict[str, Any] | None,
        session_seq: int,
    ) -> None:
        """Run the deferred closed-window nat-vent exit once the floor has ended (Issue #1195).

        Re-enters ``_exit_nat_vent()`` with the ORIGINAL exit's reason and completion event, so the log, the
        Activity Report and the restore/grace behave as that exit would have. Guarded like
        ``whf_safety._run_whf_safety_check``: a latched engine does nothing and a failure is logged, never raised.
        """
        if _latched(self):
            return
        try:
            async with self._decision_pass("retry_deferred_closed_exit"):
                if _latched(self):
                    return
                if not self._natural_vent_active or session_seq != self._nat_vent_session_seq:
                    _LOGGER.debug("Nat-vent closed-window exit retry skipped: its session already ended")
                    return
                if self._any_monitored_sensor_holding_open() or self._sensor_debounce_pending:
                    # A window reopened (or is settling): the session is legitimate again and the open-window
                    # exit chain owns it. The next close schedules a fresh retry if one is needed.
                    _LOGGER.info("Nat-vent closed-window exit retry skipped: a monitored door/window is open again")
                    return
                (_LOGGER.debug if self.dry_run else _LOGGER.info)(  # Issue #1304: observe-only re-asks quietly
                    "Nat-vent closed-window exit retry running: all monitored sensors still closed original_reason=%s",
                    reason,
                )
                await self._exit_nat_vent(
                    reason=reason if reason.endswith(" (deferred retry)") else f"{reason} (deferred retry)",
                    event_type=event_type,
                    event_payload=event_payload,
                )
        except Exception:
            _LOGGER.warning("Nat-vent closed-window exit retry failed: reason=%s", reason, exc_info=True)

    async def _exit_nat_vent(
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
            set_outdoor_exit_time: Records ``_nat_vent_outdoor_exit_time`` for the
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
        # deactivate command's result is known — see _end_nat_vent_session(), called
        # below in each branch once `result` is actually available.
        # Issue #821 (Design §4): the primary nat-vent-exit choke point — arms the
        # family-switch lockout's dwell clock for every call site that routes through
        # here (11 of the raw sites; the 3 bypass branches that call
        # fan_owner.deactivate()/_natural_vent_active=False directly arm it themselves).
        self.heat_or_cool.arm_comfort_family("cooling", dt_util.now())
        if set_outdoor_exit_time:
            self._nat_vent_outdoor_exit_time = dt_util.now()
        sensor_open = self._any_monitored_sensor_settled_open()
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
        if self._manual_change_protected():
            self._note_deferred_to_protected_change()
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
            result = await self.fan_owner.deactivate(
                reason=reason, restore_hvac=False, release_suppression=True, emit_event=False
            )
            self._end_nat_vent_session(result)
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
                self._manual_override_active,
                self._override_confirm_pending,
            )
        elif sensor_open:
            # Don't restore active HVAC into an open window — pause instead. The
            # existing pause/grace machinery (_re_pause_for_open_sensor) re-evaluates
            # nat-vent reactivation on the next grace-expiry cycle.
            #
            # Issue #618: release_suppression=True — this IS the session ending (though
            # _natural_vent_active itself isn't cleared until _end_nat_vent_session() runs a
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
            result = await self.fan_owner.deactivate(
                reason=reason, restore_hvac=False, release_suppression=True, emit_event=False
            )
            # Issue #1141: the pause is recorded only if the session actually ended. A fan-off deferred
            # by the 5-minute floor KEEPS the session (#931, the fan is still on), and recording the
            # window pause too would leave session and pause both set -- a combination the
            # door/window and nat-vent FSMs document as unreachable. The exit conditions still hold,
            # so the next tick's retry re-enters this branch and records the pause once the fan-off
            # ran; if the window closes first, the sensors-closed branch below completes the session.
            if self._end_nat_vent_session(result):
                _restore = ComfortModeWrite(held_reason="window_open")  # Rule 3: nothing restored into the window
                # Issue #1142 D4 (cool side) and its heat-side mirror: the window pause is recorded below, so the
                # thermostat must be Off NOW, not at the next 30-minute cycle. A blower session's former AC-assist
                # band (and any mode a comfort restore armed) would otherwise keep heating/cooling into the open
                # window. Written BEFORE the restore target is read: nothing is left to restore (None), so closing
                # the window re-arms through the selector in ONE write (the #1068 nat-vent-exit path) -- no flap.
                _held_off = await self._hold_thermostat_off_for_open_window(reason)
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
                        self.role,
                    )
                elif _held_off:
                    self._pre_pause_mode = None
                else:
                    state = self.hass.states.get(self.climate_entity)
                    self._pre_pause_mode = state.state if state and state.state != "off" else None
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

                    self._resolve_door_window_pause_flags(kind=DoorWindowFsmEventKind.NAT_VENT_EXITED_SENSOR_STILL_OPEN)
                    self._paused_entity = "nat-vent-exit"
                    self._paused_since = dt_util.now()
                    _LOGGER.info(
                        "Nat-vent exit (%s): monitored sensor still open — pausing HVAC (pre_pause_mode=%s)",
                        reason,
                        self._pre_pause_mode,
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
            result = await self.fan_owner.deactivate(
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
            if self._end_nat_vent_session(result):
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
                if self._current_classification:
                    with self._mode_change_context("nat_vent"):
                        _resume_write = await self._set_temperature_for_mode(
                            self._current_classification,
                            reason=_R("reason_nv_exit_resume", reason=_nest(reason)),
                        )
                    _restore = self._last_mode_write  # Issue #1268: what the selector actually wrote (or why not)
                self._start_automation_grace_unless_restore_unsent("nat_vent_exit_resume", _resume_write)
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
            and self._emit_event_callback
            and result is not FanCommandResult.RATE_LIMITED_DUP
            and result is not FanCommandResult.DRY_RUN  # Issue #1304: no exit row for a stop that was never sent
        ):
            payload = dict(event_payload or {})
            if result is FanCommandResult.RATE_LIMITED_NEW:
                payload["fan_mode_change"] = self.fan_owner.deferred_fan_mode_change_marker()
            if _restore is not None:
                payload["hvac_restore"] = mode_write_fields(_restore, nested=True)  # Issue #1268
            # EXECUTED / ALREADY_IN_STATE / OVERRIDDEN / DISABLED: payload's own
            # fan_mode_change (if any) is left exactly as the caller built it — matches
            # pre-#649 behavior for every outcome that isn't a fresh deferral.
            self._emit_event_callback(event_type, payload)

        return result

    async def _hold_thermostat_off_for_open_window(self, reason: str) -> bool | None:
        """Switch an armed thermostat Off because a nat-vent exit left a window open (Issue #1142 D4/D8).

        Returns True when the hold wrote Off (Issue #1225 item 5: the caller then records no restore mode), False when
        no write was needed (already Off / unavailable) or the occupant's change is protected, and None in observe-only
        when the thermostat is running: the Off came back ``DRY_RUN``, nothing was sent, so the caller records no pause
        (Issue #1295, mirror of #1293).

        Rule 3: no heat/cool with a window open after the debounce unless the occupant overrides it. Every exit that
        records the window pause goes through here so the thermostat is Off at that moment. A whole-house-fan
        session already left it Off (``fan_owner.suppress_hvac``), so this is a no-op there; for the blower it removes
        the armed band, and for an away-ceiling exit the ``cool`` the fan-off restore would have sent.
        """
        if self._manual_change_protected():
            return False
        state = self.hass.states.get(self.climate_entity)
        mode = state.state if state else None
        if mode in (None, "off", "unavailable", "unknown"):
            return False
        _LOGGER.info("Nat-vent exit (%s): window still open -- thermostat %s -> off", reason, mode)
        with self._mode_change_context("pause"):
            _off_result = await self._set_hvac_mode(
                "off", reason=_R("reason_nv_exit_window_open_was", reason=_nest(reason), mode=mode_w(str(mode)))
            )
        if _off_result is HvacCommandResult.DRY_RUN:
            return None  # Issue #1295: observe-only -- nothing sent, the thermostat keeps running
        # Issue #1302: FAILED / UNCONFIRMED still records the pause (the window is open; nothing to restore either way)
        # and re-sends the Off soon while the thermostat still reads an active mode.
        self._arm_open_window_off_retry(_off_result, reason=_R("reason_nv_exit_window_open", reason=_nest(reason)))
        return True

    def _schedule_hvac_resend(
        self,
        *,
        slot: str,
        what: str,
        result: HvacCommandResult | None,
        reason: str,
        attempt: int,
        run: Callable[[int], Any],
    ) -> bool:
        """Arm one bounded device-state re-check of a mode write that did not land (Issues #1302, #1307, #1308).

        The one schedule shared by the open-window Off (door/window pause, nat-vent exit hold, blower ventilation) and
        the restore once the last window closes or a whole-house fan releases the thermostat. ``attempt`` indexes
        ``OPEN_WINDOW_OFF_RETRY_DELAYS_S`` (15 s, then 60 s, then 300 s, each from the previous attempt), so the first
        re-check lands within ~30 s (G1) and a chain ends after three re-sends (G2); the 30-minute cycle is the long
        backstop. ``FAILED`` = the thermostat refused or errored; ``UNCONFIRMED`` = no answer in 10 s (probably
        applied: ``run`` acts only if the thermostat still reads the wrong mode). Any other result needs nothing.
        ``run(attempt)`` is spawned into cancel slot ``slot`` (re-arming replaces the previous timer; ``cleanup()``
        cancels it). Returns True when a re-check was armed, False when none is needed or the chain is exhausted.
        """
        if result not in (HvacCommandResult.FAILED, HvacCommandResult.UNCONFIRMED):
            return False
        if _refuse_if_shut_down(self, f"schedule {what} re-send"):
            return False
        if attempt >= len(OPEN_WINDOW_OFF_RETRY_DELAYS_S):
            _LOGGER.warning(
                "%s still not applied after %d re-sends (%s) -- the 30-minute cycle keeps trying (entity=%s)",
                what,
                attempt,
                reason,
                self.climate_entity,
            )
            return False
        delay = OPEN_WINDOW_OFF_RETRY_DELAYS_S[attempt]
        _LOGGER.warning(
            "%s came back %s (%s) -- re-checking the thermostat in %.0fs (attempt %d/%d)",
            what,
            result.value,
            reason,
            delay,
            attempt + 1,
            len(OPEN_WINDOW_OFF_RETRY_DELAYS_S),
        )

        @callback
        def _retry_due(_now: Any) -> None:
            setattr(self, slot, None)
            self._spawn_whf_task(run(attempt))

        self._rearm_timer(slot, delay, _retry_due)
        return True

    def _arm_open_window_off_retry(
        self, result: HvacCommandResult | None, *, reason: str, attempt: int = 0, session: str = "pause"
    ) -> None:
        """Re-send an open-window Off that did not land (Issue #1302; blower ventilation, Issue #1307).

        Keeps the recorded belief and re-asks the DEVICE on the shared bounded schedule (``_schedule_hvac_resend``).
        ``session`` names what holds the thermostat Off and so what the re-send checks before acting: ``"pause"`` (the
        door/window pause or the nat-vent exit hold) or ``"blower"`` (an ``hvac_fan`` ventilation session with a window
        open, ``_apply_nat_vent_hvac_state()``). ``WHF_BLOCKED`` is never returned for an Off.
        """
        self._schedule_hvac_resend(
            slot="_open_window_off_retry_cancel",
            what="Open-window Off",
            result=result,
            reason=reason,
            attempt=attempt,
            run=lambda a: self._retry_open_window_off(reason, a, session=session),
        )

    async def _retry_open_window_off(self, reason: str, attempt: int, *, session: str = "pause") -> None:
        """Run one open-window Off re-send if the device still needs it (Issues #1302, #1307).

        ``session="pause"``: acts only while the pause is still recorded and no fan session owns the HVAC (the #1288
        rule-2 backstop covers a whole-house fan). ``session="blower"`` (Issue #1307): acts only while the blower
        ventilation session is still active (``hvac_fan``), a window is still open past its delay and no whole-house
        fan owns the HVAC; the session ending (its own restore or the exit hold takes over) ends the chain. Both: the
        occupant must not own the thermostat and it must still read an active mode. The first re-send of a chain
        writes one ``hvac_mode_not_applied`` (kind ``open_window_retry``) Activity row (G5).
        """
        if _latched(self):
            return
        try:
            async with self._decision_pass("retry_open_window_off"):
                if _latched(self) or self.dry_run:
                    return
                if session == "blower":
                    if not self._natural_vent_active or self.config.get(CONF_FAN_MODE) != FAN_MODE_HVAC:
                        _LOGGER.debug("Open-window Off retry skipped (%s): the blower ventilation has ended", reason)
                        return
                    if not self._any_monitored_sensor_settled_open():
                        _LOGGER.debug("Open-window Off retry skipped (%s): no window open past its delay", reason)
                        return
                elif not self._paused_by_door:
                    _LOGGER.debug("Open-window Off retry skipped (%s): the pause has ended", reason)
                    return
                if self._manual_change_protected():
                    _LOGGER.info("Open-window Off retry skipped (%s): the occupant owns the thermostat", reason)
                    return
                if self.fan_owner.owns_hvac() or (session != "blower" and self._natural_vent_active):
                    _LOGGER.debug("Open-window Off retry skipped (%s): a fan session owns the HVAC", reason)
                    return
                state = self.hass.states.get(self.climate_entity)
                live = getattr(state, "state", None) if state is not None else None
                if live in (None, "off", "unavailable", "unknown"):
                    _LOGGER.info("Open-window Off retry not needed (%s): thermostat reads %r", reason, live)
                    return
                _LOGGER.warning(
                    "Thermostat still %s with a window open (%s) -- re-sending Off (attempt %d/%d)",
                    live,
                    reason,
                    attempt + 1,
                    len(OPEN_WINDOW_OFF_RETRY_DELAYS_S),
                )
                if attempt == 0 and self._emit_event_callback:
                    self._emit_event_callback(
                        "hvac_mode_not_applied",
                        {
                            "kind": "open_window_retry",
                            "requested_mode": "off",
                            "actual_mode": live,
                            "climate_entity": self.climate_entity,
                            "reason": reason,
                        },
                    )
                with self._mode_change_context("nat_vent" if session == "blower" else "pause"):
                    _result = await self._set_hvac_mode(
                        "off",
                        reason=_R("reason_resend", reason=_nest(reason), live=mode_w(str(live)), attempt=attempt + 1),
                    )
                self._arm_open_window_off_retry(_result, reason=reason, attempt=attempt + 1, session=session)
        except Exception:
            _LOGGER.warning("Open-window Off retry failed: reason=%s", reason, exc_info=True)

    async def _restore_hvac_mode_gated(self, mode: str | None, *, reason: str | i18n.Msg) -> HvacCommandResult | None:
        """A blind mode restore (pre-fan / pre-pause snapshot) that respects the zone's capability (Issue #1699).

        The snapshot was taken before an outdoor lockout or the season setting took that side away. A blind
        ``set_hvac_mode`` of it would leave the thermostat in a mode it may not use, holding the OTHER side's setpoint
        (#1489: the cooling setpoint on a heat-only zone). Instead the restore goes through the comfort selector,
        which writes the available family with its own band edge; with no classification yet nothing is written
        (the next cycle arms the band). A mode the zone can use is restored exactly as before.
        """
        self._last_gated_restore_mode = mode  # what this restore wrote (``mode``, the selector's family, or None)
        if mode is None or self._zone_mode_allowed(mode):
            return await self._set_hvac_mode(mode, reason=reason) if mode is not None else None
        _LOGGER.info(
            "Restore of %s not replayed — unavailable in this zone now; restoring through the comfort selector (%s)",
            mode,
            msg_text(reason),
        )
        c = getattr(self, "_current_classification", None)
        if c is None:
            self._last_gated_restore_mode = None
            return None
        result = await self._set_temperature_for_mode(c, reason=reason)
        written = self._last_mode_write
        self._last_gated_restore_mode = written.family if written.held_reason is None else None
        return result

    def _restore_landed(self, target: str | None) -> bool:
        """True when the thermostat reads the mode the restore asked for (Issue #1308).

        The newest mode Climate Advisor commanded (``_last_commanded_hvac_mode``: a selector write after the blind
        mode restore may have chosen the other family) is the target; ``target`` is the fallback.
        """
        state = self.hass.states.get(self.climate_entity)
        live = getattr(state, "state", None) if state is not None else None
        want = getattr(self, "_last_commanded_hvac_mode", None) or target
        return isinstance(live, str) and want is not None and live == want

    def _hold_restore_until_landed(
        self,
        trigger: str | None,
        result: HvacCommandResult | None,
        *,
        target: str | None,
        reason: str,
        kind: str = "automation",
    ) -> bool:
        """Keep a restore that did not land pending and re-send it from device state (Issue #1308).

        Owner decision 2026-11-03 ("retry, no grace"): when the restore after the last window closed (or a whole-house
        fan release's restore) comes back ``FAILED``, or ``UNCONFIRMED`` and the thermostat does not read the restored
        mode, the restore is kept in ``_pending_restore`` and re-sent on the shared bounded schedule
        (``_schedule_hvac_resend``); the automation grace ``trigger`` (None: the site starts none) starts only once
        it lands. ``UNCONFIRMED`` that already landed is a landed restore. Returns True when the restore is held (the
        caller starts no grace now), False when it landed or needs no re-send.

        ``kind`` (``PendingRestore.kind``): Issue #1312 holds the dashboard Resume's MANUAL grace the same way.
        """
        if result not in (HvacCommandResult.FAILED, HvacCommandResult.UNCONFIRMED) or self._restore_landed(target):
            return False
        self._pending_restore = PendingRestore(target=target, trigger=trigger, reason=reason, kind=kind)
        if self._schedule_hvac_resend(
            slot="_restore_resend_cancel",
            what="Restore",
            result=result,
            reason=reason,
            attempt=0,
            run=self._retry_restore,
        ):
            return True
        self._pending_restore = None
        return False

    def _end_pending_restore(self) -> PendingRestore | None:
        """Drop the pending restore and its re-send timer (Issue #1308). Returns what was pending."""
        pending = self._pending_restore
        self._pending_restore = None
        if self._restore_resend_cancel:
            self._restore_resend_cancel()
            self._restore_resend_cancel = None
        return pending

    def _restore_resend_stop_reason(self, pending: PendingRestore) -> str | None:
        """Why a pending restore must not be re-sent now (Issues #1308/#1312), or None.

        The occupant's recognised change wins (G3); a window open again belongs to the pause (rule 3); a fan session
        that took over owns the HVAC. Per kind:

        * ``automation``: any protected occupant change stops it; so does a window settled open.
        * ``dashboard_resume`` (#1312): the occupant resumed WITH the window open (their override of rule 3), so an open
          window does not stop it; a pause recorded again, or a protected (newer) occupant change, does.
        """
        if self._manual_change_protected():
            return "the occupant owns the thermostat"
        if self._paused_by_door:
            return "the door/window pause is recorded again"
        if pending.kind != "dashboard_resume" and self._any_monitored_sensor_settled_open():
            return "a window is open again"
        if self._natural_vent_active or self.fan_owner.owns_hvac():
            return "a fan session owns the HVAC"
        return None

    def _finish_pending_restore(self) -> None:
        """The pending restore landed: end the chain and start the grace it was holding (Issue #1308)."""
        pending = self._end_pending_restore()
        if pending is None:
            return
        _LOGGER.info(
            "Restore landed (%s): thermostat reads %s%s",
            pending.reason,
            getattr(self, "_last_commanded_hvac_mode", None) or pending.target,
            f" -- starting the {pending.trigger} grace" if pending.trigger else "",
        )
        if not pending.trigger:
            return
        if pending.kind == "dashboard_resume":
            # Issue #1312: the occupant's Resume grace, started the way resume_from_pause() starts it.
            from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind

            if self._start_grace_period_action("manual", trigger=pending.trigger):
                self._resolve_override_grace_fsm_state(kind=_OGFEventKind.DASHBOARD_RESUME)
        else:
            self._start_grace_period("automation", trigger=pending.trigger)

    async def _retry_restore(self, attempt: int) -> None:
        """Run one re-send of a pending restore if the device still needs it (Issue #1308).

        Stops (nothing sent, no grace) when the occupant owns the thermostat, a window is open again, or a fan session
        took over; finishes (grace starts) when the thermostat already reads the restored mode. Otherwise re-sends the
        restore -- the comfort write through the selector (mode + setpoint) when a classification is known, else the
        blind mode -- and the first re-send of a chain writes one ``hvac_mode_not_applied`` (kind ``restore_retry``)
        Activity row (G5). After the last re-send the restore is dropped (G2): the 30-minute cycle re-applies the plan.
        """
        if _latched(self):
            return
        try:
            async with self._decision_pass("retry_restore"):
                pending = self._pending_restore
                if _latched(self) or pending is None:
                    return
                if self.dry_run:
                    self._end_pending_restore()
                    _LOGGER.info("Restore re-send dropped (%s): automation is off (observe-only)", pending.reason)
                    return
                stop = self._restore_resend_stop_reason(pending)
                if stop:
                    self._end_pending_restore()
                    _LOGGER.info("Restore re-send stopped (%s): %s -- no grace started", pending.reason, stop)
                    return
                if self._restore_landed(pending.target):
                    self._finish_pending_restore()
                    return
                state = self.hass.states.get(self.climate_entity)
                live = getattr(state, "state", None) if state is not None else None
                want = getattr(self, "_last_commanded_hvac_mode", None) or pending.target
                _LOGGER.warning(
                    "Thermostat still %s after the restore to %s (%s) -- re-sending the restore (attempt %d/%d)",
                    live,
                    want,
                    pending.reason,
                    attempt + 1,
                    len(OPEN_WINDOW_OFF_RETRY_DELAYS_S),
                )
                if attempt == 0 and self._emit_event_callback:
                    self._emit_event_callback(
                        "hvac_mode_not_applied",
                        {
                            "kind": "restore_retry",
                            "requested_mode": want,
                            "actual_mode": live,
                            "climate_entity": self.climate_entity,
                            "reason": pending.reason,
                        },
                    )
                _why = _R(
                    "reason_resend_restore", reason=_nest(pending.reason), live=mode_w(str(live)), attempt=attempt + 1
                )
                _result: HvacCommandResult | None = None
                with self._mode_change_context("restore"):
                    if self._current_classification is not None:
                        _result = await self._set_temperature_for_mode(self._current_classification, reason=_why)
                    elif want:
                        _result = await self._restore_hvac_mode_gated(want, reason=_why)
                if self._pending_restore is not pending:
                    return  # a newer restore replaced this one while the write was in flight
                if _result is HvacCommandResult.EXECUTED or self._restore_landed(pending.target):
                    self._finish_pending_restore()
                    return
                if not self._schedule_hvac_resend(
                    slot="_restore_resend_cancel",
                    what="Restore",
                    result=_result,
                    reason=pending.reason,
                    attempt=attempt + 1,
                    run=self._retry_restore,
                ):
                    # Exhausted, or the plan took another path (away redirect, blower hold, superseded): settle (G2).
                    self._end_pending_restore()
        except Exception:
            _LOGGER.warning("Restore re-send failed", exc_info=True)

    def _nat_vent_reactivation_floor(self) -> float:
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
        return self._nat_vent_band_now().off

    def _nat_vent_band_now(self, at: datetime | None = None, *, in_sleep_window: bool | None = None) -> NatVentBand:
        """The nat-vent band points in force at ``at`` (default now; Issue #1872): the config edges and the sleep
        window, through the one pure ``nat_vent_band()`` every floor reads (start floor, cycling, hard exit,
        dashboard, timeline). The engine arms the flat sleep band at bedtime (#1610), so there is no ramp here.

        ``in_sleep_window`` (Issue #1876): ask for the night (True) or day (False) band instead of the one in force
        (the night on-point a predicted or idle night start waits for)."""
        comfort_heat = float(comfort_setting(self.config, "comfort_heat", DEFAULT_COMFORT_HEAT, at=at))
        return nat_vent_band(
            comfort_heat_raw=comfort_heat,
            comfort_cool=float(comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL, at=at)),
            sleep_heat=float(self.config.get(CONF_SLEEP_HEAT, comfort_heat)),
            in_sleep_window=_in_sleep_window(at if at is not None else dt_util.now(), self.config)
            if in_sleep_window is None
            else in_sleep_window,
            hysteresis=float(self.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F)),
            sleep_cool=float(self.config.get(CONF_SLEEP_COOL, DEFAULT_SLEEP_COOL)),
        )

    def _nat_vent_start_band(self, at: datetime) -> tuple[NatVentBand, float]:
        """The band the start veto reads at ``at`` (Issue #1872, review A7): the occupied band (``_nat_vent_band_now``)
        at home, the armed away / vacation setback band while nobody is home (REPLAY used the band in force: 63/79
        away, 60/82 vacation), so an empty house is not refused against the occupied floor. Returned with the cool
        edge the forecast thresholds compare against (review C N4): ``comfort_cool`` at home, the setback ceiling while
        away / on vacation."""
        occupancy = getattr(self, "_occupancy_mode", OCCUPANCY_HOME)
        classification = getattr(self, "_current_classification", None)
        if occupancy not in (OCCUPANCY_AWAY, OCCUPANCY_VACATION) or classification is None:
            return self._nat_vent_band_now(at), float(
                comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL, at=at)
            )
        armed = resolve_active_band(classification, self.config, occupancy_mode=occupancy, now=at)
        band = nat_vent_band(
            comfort_heat_raw=float(armed.floor),
            comfort_cool=float(armed.ceiling),
            sleep_heat=float(armed.floor),
            in_sleep_window=False,
            hysteresis=float(self.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F)),
        )
        return band, float(armed.ceiling)

    def _note_sleep_vent_target_above_band(self, target: float, sleep_heat: float) -> None:
        """Log once per night that the overnight nat-vent target sits above ``sleep_cool`` and why (Issue #1514).

        ``sleep_heat + hysteresis`` lands above ``sleep_cool`` only on a sleep band narrower than the hysteresis, which
        setup warns about (narrow or inverted gap). That is the expected result of the occupant's setting (owner ruling
        2026-11-10), not something to correct: the log names the narrow sleep band as the cause.
        """
        sleep_cool = float(self.config.get(CONF_SLEEP_COOL, DEFAULT_SLEEP_COOL))
        if target <= sleep_cool + 0.05:
            return
        night = dt_util.now().date().isoformat()
        if self._narrow_sleep_vent_logged_on == night:
            return
        self._narrow_sleep_vent_logged_on = night
        _LOGGER.info(
            "Nat-vent overnight target %s is above sleep cool %s because the sleep band (%s to %s) is narrower than"
            " the cycling step -- the narrow gap setup warns about; expected, nothing is changed role=%s",
            self._t(target),
            self._t(sleep_cool),
            self._t(sleep_heat),
            self._t(sleep_cool),
            self.role,
        )

    def _build_nat_vent_fsm_inputs(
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
                ``self._nat_vent_reactivation_floor()`` (the same daytime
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

        comfort_heat_raw = float(comfort_setting(self.config, "comfort_heat", DEFAULT_COMFORT_HEAT, at=now))
        _configured_hysteresis = float(self.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F))
        _hysteresis = hysteresis if hysteresis is not None else _configured_hysteresis
        _paused_by_door = paused_by_door if paused_by_door is not None else bool(self._paused_by_door)
        _fan_hardware_active = fan_hardware_active if fan_hardware_active is not None else bool(self.fan_owner.active)
        _override_active = bool(self.fan_owner.override_active or self._manual_override_active)
        _grace_active = grace_active if grace_active is not None else bool(self._grace_active)
        if override_cleared:
            _override_active = bool(self.fan_owner.override_active)
            _grace_active = False
        if not fan_ownership:
            _override_active = bool(self._manual_override_active)
        _sleep_heat = float(self.config.get(CONF_SLEEP_HEAT, comfort_heat_raw))
        _comfort_cool = float(comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL, at=now))
        _in_sleep_window_val = _in_sleep_window(now, self.config)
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
            # formula _nat_vent_reactivation_floor() already applies for every other
            # reactivation call site, then force in_sleep_window=False so the gate's
            # own sleep-window branch treats this as already-resolved (same
            # pass-through convention documented on the old reactivation gate (#1142)). Note
            # this reassigns comfort_heat_raw AFTER _sleep_heat's own raw-comfort_heat
            # fallback above is computed, so _sleep_heat is never accidentally
            # derived from the already-tightened value.
            # Issue #1872 (review B#10): the band at ``now`` -- the future time for the "Next Automation" scan --
            # not at the real clock, so a scan across bedtime reads one band for the gate and the veto.
            comfort_heat_raw = self._nat_vent_band_now(now).off
            _in_sleep_window_val = False
        return NatVentFsmInputs(
            indoor=indoor,
            outdoor=outdoor,
            comfort_heat_raw=comfort_heat_raw,
            sleep_heat=_sleep_heat,
            in_sleep_window=_in_sleep_window_val,
            comfort_cool=float(comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL, at=now)),
            nat_vent_delta=float(self.config.get(CONF_NATURAL_VENT_DELTA, DEFAULT_NATURAL_VENT_DELTA)),
            hysteresis=_hysteresis,
            # Issue #757 Phase 6 Step 4 fix: same "whole_house_fan" wrong-default bug
            # found and fixed in _build_door_window_fsm_inputs() (this method's own
            # sibling builder, and the original source of the copy-paste — see that
            # method's comment for the full incident). Fixed here too for consistency —
            # this was a live latent bug for any caller of this method with no
            # fan_mode configured, now unconditionally reachable since Step 5.
            fan_mode=str(self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)),
            aggressive_savings=bool(self.config.get("aggressive_savings", False)),
            occupancy_mode=self._occupancy_mode,
            outdoor_today_peak=self._facts(now).outdoor_today_peak,
            outdoor_sample_count=self._facts(now).outdoor_today_sample_count,
            peak_decline_margin=PEAK_DECLINE_MARGIN_F,
            paused_by_door=_paused_by_door,
            outdoor_exit_time=self._nat_vent_outdoor_exit_time,
            lockout_seconds=float(
                self.config.get(CONF_NAT_VENT_REACTIVATION_LOCKOUT_S, NAT_VENT_REACTIVATION_LOCKOUT_S)
            ),
            now=now,
            fan_hardware_active=_fan_hardware_active,
            override_active=_override_active,
            grace_active=_grace_active,
            # Issue #1205: the #134 overheat exception never overrides the occupant's fan-off hold. Read live from
            # the engine (not from the grace_active override above, which a caller may force False).
            fan_off_hold_active=self.fan_owner.off_hold_active() if fan_ownership else False,
            manual_override_active=bool(self._manual_override_active) and not override_cleared,
            manual_override_mode=None if override_cleared else self._manual_override_mode,
            start_veto=self._build_nat_vent_start_veto_inputs(
                now=now, indoor=indoor, outdoor=outdoor, humid_guard=humid_guard
            )
            if start_guards
            else None,
            soft_start_enabled=soft_start_enabled,
            start_idle_cycling=_start_idle_cycling,
            bedtime_advice_holds=self._bedtime_advice_holds(now) if start_guards else False,
        )

    def set_bedtime_advice_provider(self, provider: Callable[[datetime], bool] | None) -> None:
        """Install the coordinator's "does the bedtime window advice hold at this moment?" answer (Issue #1876): the
        coordinator owns the forecast and the projection; the engine only asks it at a start decision."""
        self._bedtime_advice_provider = provider

    def _bedtime_advice_holds(self, now: datetime) -> bool:
        """Whether the bedtime window advice holds at ``now`` (Issue #1876): the coordinator's projection says open
        windows would take the sleep-window sensor below the sleep floor before wake (and nothing still needs cooling).
        A start is then vetoed. False on a bare engine or when the provider fails."""
        provider = getattr(self, "_bedtime_advice_provider", None)  # getattr: tests build engines via __new__
        if provider is None:
            return False
        try:
            return bool(provider(now))
        except Exception:  # noqa: BLE001 - advice never breaks a start decision
            return False

    def _fan_session_about_to_take_over(self, *, caller: str) -> bool:
        """Whether the paused-by-door reactivation will start a fan session on its next check (Issue #1142).

        Asked by the two safety nets that pause an open window outside the window-open handler (the scheduled
        routines' re-check and the comfort-band guard) so they pause QUIETLY: rule 3 still holds, but "HVAC paused"
        is not announced when the fan starts and clears it seconds later. The answer is the nat-vent FSM's, not a
        copy: the routine-recheck profile asks it as if the pause were already recorded.
        """
        transition = self._nat_vent_start_decision(
            NAT_VENT_START_ROUTINE_RECHECK, indoor=self._get_indoor_temp_f(), outdoor=self._last_outdoor_temp
        )
        take_over = transition.to_state in (
            NatVentLifecycleState.ACTIVE_FULL_GATE,
            NatVentLifecycleState.ACTIVE_SOFT_START,
        )
        if take_over:
            # Issue #1225 item 1: the FSM's fan-available check is config-only. If ``fan_owner.activate()`` would refuse
            # the start at runtime the fan never takes over, and a pause kept quiet on that promise would never be
            # announced -- the house sits unconditioned in silence. Say so loudly instead.
            refusal = self.fan_owner.fan_start_runtime_refusal()
            if refusal is None and self._no_live_open_sensor_for_start():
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

    def _nat_vent_start_decision(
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
        """The state and FSM inputs ``_nat_vent_start_decision()`` asks with (Issue #1142; split out for #1940, whose
        signal also needs the inputs to say which part of the gate said no). ``fan_hardware_active``: the fan's real
        state for the idle-start cycling answer (None reads ``fan_owner.active``, as every decision does)."""
        _soft_start = profile.soft_start and bool(
            self.config.get(CONF_NAT_VENT_SOFT_START_ENABLED, DEFAULT_NAT_VENT_SOFT_START_ENABLED)
        )
        _inputs = self._build_nat_vent_fsm_inputs(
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

        if self.config.get(CONF_FAN_MODE) != FAN_MODE_WHOLE_HOUSE:
            return None
        indoor = self._get_indoor_temp_f()
        outdoor = self._last_outdoor_temp
        fan_running = bool(self.fan_owner.active or self.whf_safety.physically_running())

        session = bool(self._natural_vent_active)
        if session:
            nv_state = self.nat_vent_lifecycle_state
            nv_inputs = self._build_nat_vent_fsm_inputs(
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
            eco_inputs = self.window_cooling.build_fsm_inputs(
                outdoor_temp=outdoor,
                indoor_temp=indoor,
                windows_physically_open=economizer_windows_open,
                current_hour=current_hour,
            )
            economizer = _economizer_transition(
                self.window_cooling.lifecycle_state,
                EconomizerFsmEvent(kind=EconomizerFsmEventKind.TICK, inputs=eco_inputs),
            )

        # The tick-level fan stop check, asked the way ``fan_thermostat_check`` asks it (the fan FSM's own dispatch;
        # read here without applying the transition).
        stop_check = _fan_transition(
            self.fan_owner.lifecycle_state,
            FanFsmEvent(
                kind=FanFsmEventKind.THERMOSTAT_CHECK_TICK,
                inputs=self.fan_owner.build_fan_fsm_inputs(indoor=indoor, outdoor=outdoor),
            ),
        ).thermostat_outcome

        return WhfSignalFacts(
            fireplace=bool(getattr(self, "_fireplace_lock", False)),
            windows_closed=self.whf_safety.start_blocked_by_sealed_house() or not self._any_monitored_sensor_open(),
            window_settling=self._no_live_open_sensor_for_start(),
            indoor_known=not self._fan_start_blind(),
            occupant_thermostat=bool(self._manual_override_active),
            fan_running=fan_running,
            outdoor_air_blocked=self.outdoor_air_blocked(),
            humid_blocks=self.humid_air_verdict().blocks,
            nat_vent_session=session,
            nat_vent=nat_vent,
            gate_failures=gate_failures,
            economizer=economizer,
            economizer_session=self.window_cooling.session_active,
            thermostat_check=stop_check or FanThermostatOutcome.KEEP,
        )

    def _forecast_peak_next_2h(self, now: datetime) -> float | None:
        """Highest hourly-forecast temperature in the next 2 hours, or None (Issue #1138).

        Issue #1443: the engine never sees the forecast list. The coordinator computes the peak
        (``engine_inputs.forecast_peak_next_2h``) into the facts it passes in for this decision, and the engine hands
        the number to ``nat_vent_gate.decide_nat_vent_start_veto`` as ``forecast_peak_2h``.
        """
        return self._facts(now).forecast_peak_2h

    def _control_model(self) -> dict:
        """The thermal-model dict the prediction-dependent decisions read (ceiling guard, nat-vent start veto).

        Occupant view: these guards act on the rates and confidence of the prediction engine chosen in Settings, and on
        a fresh install's defaults while that engine has not finished learning. The engine never names an engine: it
        asks the provider the coordinator installed. Without one (a bare engine) it is the inputs' ``thermal_model()``
        unchanged (Issue #1443: the coordinator owns the model; the engine holds no copy).
        """
        base = self.inputs.thermal_model()
        provider = getattr(self, "_control_model_provider", None)  # getattr: tests build engines via __new__
        if provider is None:
            return base
        return provider(base) or {}

    def _control_stepper(self) -> Any:
        """The primary engine's house model for lead times (Issue #1517), or None (no provider / still learning)."""
        provider = getattr(self, "_control_stepper_provider", None)  # getattr: tests build engines via __new__
        if provider is None:
            return None
        try:
            return provider()
        except Exception:  # noqa: BLE001 - a lead time never crashes a decision: the formula applies
            return None

    def _build_nat_vent_start_veto_inputs(
        self, *, now: datetime, indoor: float | None, outdoor: float | None, humid_guard: bool = True
    ) -> NatVentStartVetoInputs:
        """Inputs for the forecast-peak / thermal-floor start guards (Issue #1138) and the humid-air guard (Issue
        #1691: the facts' dew points and latches with the configured ceiling; left at the defaults, i.e. not asked,
        when ``humid_guard`` is False)."""
        thermal = self._control_model()
        facts = self._facts(now)
        humid: dict[str, Any] = {}
        if humid_guard:
            humid = {
                "indoor_dew_point_f": facts.indoor_dew_point_f,
                "outdoor_dew_point_f": facts.outdoor_dew_point_f,
                "humid_latches": facts.humid_latches,
                "humid_ceiling_f": humid_air_ceiling_from_config(self.config),
            }
        if humid_guard:
            # Issue #1867: the user's "Outdoor air not suitable" entity, asked with the humid-air guard (the "Next
            # Automation" prediction leaves both out and skips its scan while either blocks live).
            humid["outdoor_air_blocked"] = self.outdoor_air_blocked()
        # Issue #1872: the heat-side guards, at every live start site (prediction included: one answer). The band in
        # force at ``now`` (the future time for the prediction scan; the armed setback band while away). Note for the
        # prediction: a heating run still open is counted up to the scanned time, so it blocks each predicted start
        # until the scan passes the 3 h window (conservative; the live answer is asked again at that time).
        band, cool_edge = self._nat_vent_start_band(now)
        rate = resolve_vent_rate(thermal)
        return NatVentStartVetoInputs(
            outdoor=outdoor,
            indoor=indoor,
            comfort_heat=band.off,
            comfort_cool=float(comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL, at=now)),
            heat_guard_cool=cool_edge,
            nat_vent_delta=float(self.config.get(CONF_NATURAL_VENT_DELTA, DEFAULT_NATURAL_VENT_DELTA)),
            forecast_peak_2h=self._forecast_peak_next_2h(now),
            heat_side_guards=True,
            band=band,
            forecast_high_24h=facts.forecast_high_24h,
            forecast_24h_full=facts.forecast_24h_full,
            day_high_max=facts.day_high_max,
            heating_minutes_recent=self.radiator.heating_minutes_in_window(now),
            occupant_heat_recent=self._occupant_heat_recent(now),
            vent_rate_per_h=rate.per_h,
            vent_rate_source=rate.source,
            **humid,
        )

    # ------------------------------------------------------------------
    # Issue #1691 (#1507 H1): the humid-air guard on every fan start
    # ------------------------------------------------------------------

    def humid_air_verdict(self, now: datetime | None = None) -> HumidAirVerdict:
        """The humid-air guard's answer right now (pure read): the facts' dew points and latches, the option."""
        return humid_air_verdict_from_facts(
            self._facts(now if now is not None else dt_util.now()), humid_air_ceiling_from_config(self.config)
        )

    def humid_air_status_verdict(self, now: datetime | None = None) -> HumidAirVerdict | None:
        """The verdict for the Status line (Issue #1691, review A4/B5, W2A-C N1): only while the guard would refuse a
        fan start that could happen, i.e. a fan exists for ventilation. The day type does not matter: natural
        ventilation is also asked on heating days (a house warmer than its floor may vent), so the line shows
        whenever the verdict blocks on an install with a fan. None otherwise, so the page never claims a fan was
        refused on a fan-less install."""
        if not fan_available_for_nat_vent(str(self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED))):
            return None
        verdict = self.humid_air_verdict(now)
        return verdict if verdict.blocks else None

    def note_humid_spell_over(self) -> None:
        """The coordinator's 5-minute dew-point tick found no H1 latch on: the humid spell is over, so the next
        refused fan start writes its Activity row again (one row per spell). The one reset site (review B1): it runs
        on the same tick as the latch, whether or not any start decision ran (windows shut all day)."""
        self._humid_skip_reported = False

    def _humid_air_blocks_fan_start(self, *, starter: str) -> bool:
        """The humid-air guard for the fan starts outside the nat-vent start chain (Issue #1691): the economizer,
        the mid-session cycling-on and the whole-house-fan min-runtime cycle. True = do not start the fan now
        (reported once per humid spell); unknown humidity or the guard Off = False (today's behaviour)."""
        verdict = self.humid_air_verdict()
        if not verdict.blocks:
            return False
        self._report_humid_air_skip(
            verdict.reason, verdict.indoor_dp_f, verdict.outdoor_dp_f, verdict.ceiling_f, starter
        )
        return True

    def _report_humid_air_skip(
        self,
        reason: str | None,
        indoor_dp_f: float | None,
        outdoor_dp_f: float | None,
        ceiling_f: float | None,
        starter: str,
    ) -> None:
        """INFO line and ``nat_vent_humid_skip`` Activity row once per humid spell; DEBUG on the repeats."""
        indoor_s, outdoor_s = fmt_dp_log(indoor_dp_f), fmt_dp_log(outdoor_dp_f)
        ceiling_s = f"{ceiling_f:.1f}" if ceiling_f is not None else "off"
        if getattr(self, "_humid_skip_reported", False):
            _LOGGER.debug(
                "Fan start skipped (still humid): starter=%s reason=%s outdoor_dew_point_f=%s indoor_dew_point_f=%s",
                starter,
                reason,
                outdoor_s,
                indoor_s,
            )
            return
        self._humid_skip_reported = True
        _LOGGER.info(
            "Fan start skipped: humid outdoor air (%s) starter=%s outdoor_dew_point_f=%s indoor_dew_point_f=%s"
            " ceiling_f=%s -- the fan is not started",
            "at or above the ceiling" if reason == HUMID_AIR_REASON_CEILING else "wetter than the house",
            starter,
            outdoor_s,
            indoor_s,
            ceiling_s,
        )
        if self._emit_event_callback:
            self._emit_event_callback(
                "nat_vent_humid_skip",
                {
                    "reason": reason,
                    "outdoor_dew_point": round(outdoor_dp_f, 1) if outdoor_dp_f is not None else None,
                    "indoor_dew_point": round(indoor_dp_f, 1) if indoor_dp_f is not None else None,
                    "ceiling": round(ceiling_f, 1) if ceiling_f is not None else None,
                    "starter": starter,
                    "fan_device": _fan_device_label(self.config),
                },
            )

    # ------------------------------------------------------------------
    # Issue #1867: the user's "Outdoor air not suitable" entity
    # ------------------------------------------------------------------

    def outdoor_air_entity(self) -> str | None:
        """The zone's "Outdoor air not suitable" entity (Issue #1867), or None when the setting is not used."""
        entity = self.config.get(CONF_OUTDOOR_AIR_BLOCK_ENTITY)
        return entity if isinstance(entity, str) and entity else None

    def outdoor_air_blocked(self) -> bool:
        """Whether the "Outdoor air not suitable" entity reads on right now (Issue #1867, pure read).

        Only the state ``on`` blocks. Unset, off, unavailable, unknown or a missing entity read as not blocking
        (owner decision: an unreadable entity never blocks; entity health reports it). Never raises."""
        entity = self.outdoor_air_entity()
        if entity is None:
            return False
        try:
            state = self.hass.states.get(entity)
        except Exception:  # noqa: BLE001 - a state read never breaks a decision; unreadable = not blocking
            return False
        return getattr(state, "state", None) == "on"

    def outdoor_air_status(self) -> dict[str, bool] | None:
        """The Status line's facts while the entity blocks (Issue #1867): ``{"fan": ...}`` (a fan exists for
        ventilation, so the line also says no fan was started), None while it does not block."""
        if not self.outdoor_air_blocked():
            return None
        return {"fan": fan_available_for_nat_vent(str(self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)))}

    def note_outdoor_air_clear(self) -> None:
        """The entity turned off (Issue #1867): the next refused fan start is logged at INFO again."""
        self._outdoor_air_skip_reported = False

    def _outdoor_air_blocks_fan_start(self, *, starter: str) -> bool:
        """Issue #1867: the "Outdoor air not suitable" guard for the fan starts outside the nat-vent start chain (the
        economizer, the mid-session cycling-on and the whole-house-fan min-runtime cycle), next to the humid-air
        guard. True = do not start now (INFO once per spell, DEBUG on repeats)."""
        if not self.outdoor_air_blocked():
            return False
        self._report_outdoor_air_skip(starter)
        return True

    def _report_outdoor_air_skip(self, starter: str) -> None:
        """INFO once per "outdoor air not suitable" spell, DEBUG on the repeats (Issue #1867)."""
        if self._outdoor_air_skip_reported:
            _LOGGER.debug("Fan start skipped (outdoor air still not suitable): starter=%s", starter)
            return
        self._outdoor_air_skip_reported = True
        _LOGGER.info(
            "Fan start skipped: outdoor air not suitable starter=%s fan_mode=%s -- the fan is not started",
            starter,
            self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
        )

    async def stop_fan_for_outdoor_air(self) -> bool:
        """The "Outdoor air not suitable" entity is on: end the fan or window-cooling session Climate Advisor started
        (Issue #1867). True when one was running.

        Owner decision: a nat-vent session (whole-house fan or blower), an economizer session (with or without a fan)
        and a whole-house-fan min-runtime cycle are Climate Advisor's own and are stopped through their own exits
        (``_exit_nat_vent``: an open window then pauses HVAC, rule 3). A fan the occupant started (an override) is
        never touched. A blower min-runtime cycle runs with the windows shut and only recirculates indoor air, so it
        is left alone (the same scope as the humid-air guard). Idempotent: nothing running, nothing done.
        """
        reason = _R("reason_outdoor_air_fan_stop")
        if self.fan_owner.override_active:
            _LOGGER.info("Outdoor air not suitable: the occupant's fan is left alone (override active)")
            return False
        if self._natural_vent_active:
            _LOGGER.info("Outdoor air not suitable: ending Climate Advisor's ventilation session")
            await self._exit_nat_vent(reason=reason)
            return True
        if self.window_cooling.session_active:
            _LOGGER.info("Outdoor air not suitable: ending Climate Advisor's window-cooling session")
            outdoor = getattr(self, "_last_outdoor_temp", None)  # for the exit's log line only
            await self.window_cooling.end(float(outdoor) if outdoor is not None else 0.0, reason=reason)
            return True
        if (
            self.fan_owner.active
            and self.fan_owner.min_runtime_active
            and self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) == FAN_MODE_WHOLE_HOUSE
        ):
            _LOGGER.info("Outdoor air not suitable: stopping Climate Advisor's whole-house fan cycle")
            await self.fan_owner.deactivate(reason=reason)
            return True
        return False

    def _report_nat_vent_start_veto(self, veto: NatVentStartVeto, *, entity_id: str) -> None:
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
            if self._emit_event_callback:
                self._emit_event_callback(
                    "nat_vent_forecast_skip",
                    {
                        "forecast_peak": veto.forecast_peak,
                        "threshold": veto.threshold,
                        "fan_device": _fan_device_label(self.config),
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
            self._report_outdoor_air_skip("nat_vent")  # Issue #1867
        elif veto.reason == HUMID_AIR:
            self._report_humid_air_skip(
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
                self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
            )

    def _report_heat_side_veto(self, veto: NatVentStartVeto) -> None:
        """Issue #1872: INFO line and Activity row for a heat-side start refusal, once per reason per
        ``NAT_VENT_HEAT_VETO_REPORT_INTERVAL_S`` (every start site asks again on each check while the window stays
        open; the repeats log at DEBUG). The line names the numbers and the floor actually used."""
        now = dt_util.now()
        last = getattr(self, "_heat_veto_reported", None)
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
            "fan_device": _fan_device_label(self.config),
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
        if not self._emit_event_callback:
            return
        # Literal event names on purpose (review B#12): tests/test_activity_renderers.py finds each renderer's emit
        # call by its string literal, so one ``self._emit_event_callback(event, payload)`` would read as dead code.
        if event == "nat_vent_no_cooling_day_skip":
            self._emit_event_callback("nat_vent_no_cooling_day_skip", payload)
        elif event == "nat_vent_recent_heat_skip":
            self._emit_event_callback("nat_vent_recent_heat_skip", payload)
        else:
            self._emit_event_callback("nat_vent_floor_imminent_skip", payload)

    @property
    def nat_vent_lifecycle_state(self) -> NatVentLifecycleState:
        """Current nat-vent session state, derived from existing flags (Issue #606).

        Purely a computed view of ``_natural_vent_active``/``_nat_vent_soft_start``/
        ``_paused_by_door``/``_nat_vent_outdoor_exit_time``, so it cannot desync from
        the flags it reads. See ``nat_vent_lifecycle.py`` for the pure derivation.

        As of Issue #757 Phase 6 Step 5, this is a production decision input, not
        read-only observability: it unconditionally supplies the FSM's starting state
        at 3 of the 4 wired call sites (the idle-open re-entry site and both
        paused-reactivation branches) — ``handle_door_window_open()``'s entry-gate site
        and ``fan_owner.reconcile()`` deliberately force ``INACTIVE`` instead,
        since those are pure entry-gate questions independent of live session state
        (see their own rationale comments).
        """
        lockout_s = float(self.config.get(CONF_NAT_VENT_REACTIVATION_LOCKOUT_S, NAT_VENT_REACTIVATION_LOCKOUT_S))
        return derive_nat_vent_lifecycle_state(
            NatVentLifecycleInputs(
                natural_vent_active=self._natural_vent_active,
                nat_vent_soft_start=self._nat_vent_soft_start,
                paused_by_door=self._paused_by_door,
                outdoor_exit_time=self._nat_vent_outdoor_exit_time,
                now=dt_util.now(),
                lockout_seconds=lockout_s,
            )
        )

    def _apply_nat_vent_fsm_state(self, state: NatVentLifecycleState, *, keep_door_pause: bool = False) -> None:
        """Write ``_natural_vent_active``/``_nat_vent_soft_start``/``_paused_by_door``
        from a ``nat_vent_fsm.transition()`` result (Issue #594 Phase R, Phase 2f).

        Inverse of ``nat_vent_lifecycle_state``'s derivation — see
        ``nat_vent_lifecycle.py``'s ``derive_nat_vent_lifecycle_state()``.
        Deliberately does NOT touch ``_nat_vent_outdoor_exit_time`` — the FSM's
        ``to_state`` alone cannot distinguish "just entered lockout" from
        "already mid-lockout," and only the outdoor-reversal exit path
        (``_exit_nat_vent(set_outdoor_exit_time=True)``) has the information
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
        _paused_before = bool(self._paused_by_door)
        _session_was_active = bool(self._natural_vent_active)
        self._natural_vent_active = state in (
            NatVentLifecycleState.ACTIVE_FULL_GATE,
            NatVentLifecycleState.ACTIVE_SOFT_START,
        )
        if self._natural_vent_active and not _session_was_active:
            # Issue #1225 item 3: reset on the session-START edge, not on each way a session can end (the occupant
            # fan-off path, the reconcile no-fan path and this writer's own stop never did): "once per session".
            self._close_windows_advised = False
        self._nat_vent_soft_start = state == NatVentLifecycleState.ACTIVE_SOFT_START
        self._paused_by_door = state == NatVentLifecycleState.PAUSED_REACTIVATION_LOCKOUT or (
            keep_door_pause and _paused_before
        )
        self._emit_boolean_transition(
            before=_paused_before,
            after=bool(self._paused_by_door),
            started=LifecycleEventType.DOOR_PAUSE_STARTED,
            ended=LifecycleEventType.DOOR_PAUSE_ENDED,
            detail="nat_vent_fsm_authoritative",
            caller="_apply_nat_vent_fsm_state",
        )

    async def _start_nat_vent_fan(self, *, reason: str | i18n.Msg, start_idle: bool) -> FanCommandResult:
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
            return await self.fan_owner.activate(reason=reason)
        reason = msg_text(reason)
        refusal = self.fan_owner.fan_start_refusal(str(self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)))
        if refusal is not None and refusal[0] is FanCommandResult.ALREADY_IN_STATE:
            # A fan already running is never reported as an idle start (#1876 review A-F5 / B-F6).
            return await self.fan_owner.activate(reason=reason)
        if refusal is not None:
            _LOGGER.info("Nat-vent idle start refused: %s (%s)", refusal[1], reason)
            return refusal[0]
        if _refuse_if_shut_down(self, f"start nat-vent session idle ({reason})"):
            return FanCommandResult.DISABLED
        if self.dry_run:
            _LOGGER.info("[DRY RUN] Would start a natural-ventilation session idle (%s) role=%s", reason, self.role)
            return FanCommandResult.DRY_RUN
        await self.fan_owner.suppress_hvac(reason=_R("reason_whf_active_suppress"))
        _LOGGER.info(
            "Nat-vent session started idle: fan off until indoor reaches the cycling on-point %.1f°F (%s) role=%s",
            self._nat_vent_band_now().on,
            reason,
            self.role,
        )
        return FanCommandResult.SESSION_IDLE

    def _nat_vent_idle_start_fields(self, result: FanCommandResult) -> dict[str, Any]:
        """The start-row field of a session that started idle (Issue #1876): ``fan_starts_at`` = the cycling on-point
        (internal degrees F) the fan waits for. Empty for a fan that started (the row then reads as before)."""
        if result is not FanCommandResult.SESSION_IDLE:
            return {}
        return {"fan_starts_at": round(self._nat_vent_band_now().on, 2)}

    async def _activate_fan_for_paused_reactivation(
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
        ``_apply_nat_vent_fsm_state_after_activation()``, and -- when the activation was not applied
        -- keeps the pause. Returns ``(applied, result)``; callers clear the pause only if ``applied``.
        """
        reason = msg_text(reason)  # Issue #1341: a Msg reason becomes its English text plus the message
        result = await self._start_nat_vent_fan(reason=reason, start_idle=start_idle)  # Issue #1876
        applied = self._nat_vent_activation_applied(result)
        self._apply_nat_vent_fsm_state_after_activation(to_state, result, keep_door_pause=True)
        if not applied:
            self._keep_pause_after_refused_reactivation(result, outdoor, indoor)
        return applied, result

    def _keep_pause_after_refused_reactivation(
        self,
        activation_result: FanCommandResult,
        outdoor: float | None,
        indoor: float | None,
    ) -> None:
        """Issue #1132: a nat-vent reactivation was refused, so the door/window pause stays.

        The pause itself is preserved at the write: ``_activate_fan_for_paused_reactivation()``
        applies INACTIVE with ``keep_door_pause=True``, so ``_apply_nat_vent_fsm_state()`` (the
        second ``_paused_by_door`` writer Issue #717 documents) never clears it and no spurious
        DOOR_PAUSE_ENDED/STARTED pair is emitted. ``_pre_pause_mode``/``_paused_entity``/
        ``_paused_since``/``_paused_with_hvac_already_off`` are untouched by that writer. This method
        only reports the refusal.
        """
        # RATE_LIMITED_DUP can repeat every tick for up to 5 minutes (same split as
        # _apply_nat_vent_fsm_state_after_activation()), so it logs at DEBUG.
        _LOGGER.log(
            # Issue #1304: DRY_RUN repeats every tick in observe-only; fan_owner.activate() already logged it.
            logging.DEBUG
            if activation_result in (FanCommandResult.RATE_LIMITED_DUP, FanCommandResult.DRY_RUN)
            else logging.INFO,
            "Nat-vent reactivation while paused not applied: fan command %s -- door/window pause kept "
            "(outdoor=%s indoor=%s paused_entity=%s)",
            activation_result.name,
            f"{outdoor:.1f}" if outdoor is not None else "unavailable",
            f"{indoor:.1f}" if indoor is not None else "unavailable",
            self._paused_entity,
        )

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
        ``_apply_nat_vent_fsm_state_after_activation()`` uses to decide whether a session is
        recorded, so "pause cleared" implies "session recorded".
        """
        return activation_result not in _NAT_VENT_ACTIVATION_NOT_APPLIED

    def _apply_nat_vent_fsm_state_after_activation(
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
        ``INACTIVE`` instead of the stale decision so ``_natural_vent_active`` never
        disagrees with the fact the real command was rejected.

        Issue #935: ``FanCommandResult.RATE_LIMITED_NEW``/``RATE_LIMITED_DUP`` mean
        the same thing for this purpose — the Issue #641 rate limiter deferred the
        real fan-ON command (by up to 5 minutes) instead of issuing it now. Applying
        the pre-await ``to_state`` (an ACTIVE_* state) in that case makes
        ``_natural_vent_active`` claim a session is running when the fan was never
        actually told to turn on, leaving the home unprotected while the system's own
        status says cooling is active. This is the mirror-image of Issue #931's
        ``_end_nat_vent_session()`` fix — but with OPPOSITE correct behavior: on exit
        (#931), preserving the active session lets the existing per-tick retry loop
        (``nat_vent_temperature_check()``) keep checking on its own next cycle. On
        entry (#935), applying INACTIVE here is what lets the existing idle-open
        re-evaluation loop (gated on ``not self._natural_vent_active``) naturally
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
            # (#649) and _end_nat_vent_session() (#931), for the same reason: a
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

    def _build_door_window_fsm_inputs(
        self,
        *,
        now: datetime,
        nat_vent_will_start: bool = False,
        hvac_already_off: bool | None = None,
    ) -> DoorWindowFsmInputs:
        """Build the door/window FSM's input snapshot from current engine state
        (Issue #594 Phase R, Step 2).

        Issue #594 Phase R, Step 0: this is now the SOLE builder for
        ``DoorWindowFsmInputs`` — ``coordinator._door_window_fsm_inputs()`` was
        deleted because both of its call sites always ran against
        ``self.automation_engine`` (production, never the shadow engine), so it
        was the same computation written twice, not two builders that happened
        to agree. Both coordinator call sites now call this method directly
        (``ae._build_door_window_fsm_inputs(now=now)``).

        Issue #717/#722: ``natural_vent_active``/``grace_active``/``whf_owns_hvac``
        all still read the canonical attributes/method directly here — see
        ``_dispatched_paused_by_door``'s declaration comment in ``__init__`` for why a
        same-instance dispatcher-only mirror was the wrong design for these reads.
        ``_dispatched_whf_owns_hvac`` (added for #722, sourced from
        ``_resolve_whf_hvac_suppression()``'s before/after diff) is deliberately NOT
        read here for the same reason: tests across `test_fan_control.py`,
        `test_whole_house_fan_hvac_suppression.py`, etc. set
        ``fan_owner.pre_fan_hvac_mode`` directly, bypassing the dispatcher — routing
        this input through the mirror would reproduce the exact regression #717's
        own FSM-builder wiring hit and reverted. The dispatcher's value here is the
        emit/audit-trail wiring at every genuine transition, proven by
        ``check_registry_completeness()`` and its own ``event_log`` — not gating
        these already-fresh same-object reads.
        """
        from .door_window_fsm import DoorWindowFsmInputs

        state = self.hass.states.get(self.climate_entity)
        hvac_mode = state.state if state else None
        return DoorWindowFsmInputs(
            hvac_mode=hvac_mode,
            outdoor=self._last_outdoor_temp,
            indoor=self._get_indoor_temp_f(),
            comfort_heat=self._nat_vent_reactivation_floor(),
            comfort_cool=float(comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL)),
            nat_vent_delta=float(self.config.get(CONF_NATURAL_VENT_DELTA, DEFAULT_NATURAL_VENT_DELTA)),
            # Issue #757 Phase 6 Step 4 fix: every other fan_mode config read in this
            # file (25+ call sites, e.g. the old reactivation gate at line ~8073)
            # defaults to FAN_MODE_DISABLED when unset — this builder used
            # "whole_house_fan" instead (introduced #637, copy-pasted from the
            # nat-vent FSM builder's own identical mistake, #633). Dormant while
            # door/window's dispatcher was flag-gated (this builder was never called
            # for a config with no fan_mode key in real production), surfaced as a
            # real production divergence once Step 4 made the dispatcher
            # unconditional: a home with no whole-house fan configured, HVAC-only
            # ceiling exceeded, would have its own real gate correctly block nat-vent
            # while this FSM builder's inputs silently claimed a whole-house-fan
            # archetype, entering DoorOpenResponse.NAT_VENT_ELIGIBLE and skipping the
            # pause entirely — see tests/test_nat_vent_activation.py's site3/site4
            # FAN_MODE_HVAC cases (both use a config with no fan_mode key), which
            # caught this live.
            fan_mode=str(self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)),
            aggressive_savings=bool(self.config.get("aggressive_savings", False)),
            within_planned_window=self._is_within_planned_window_period(),
            any_sensor_open=self._any_monitored_sensor_settled_open(),
            override_matches_current_decision=self._override_matches_current_decision(self._current_classification),
            grace_source=self._last_resume_source or "automation",
            natural_vent_active=bool(self._natural_vent_active),
            whf_owns_hvac=bool(self.fan_owner.owns_hvac()),
            grace_active=bool(self._grace_active),
            pre_pause_mode_active=bool(self._pre_pause_mode),
            manual_grace_would_start=self._grace_would_start("manual", now),
            automation_grace_would_start=self._grace_would_start("automation", now),
            manual_override_owns_hvac=self._manual_change_protected(),
            now=now,
            nat_vent_will_start=nat_vent_will_start,
            hvac_already_off=hvac_already_off,
        )

    @property
    def door_window_lifecycle_state(self) -> DoorWindowLifecycleState:
        """Current door/window pause/grace session state, derived from existing
        flags (Issue #637).

        Read-only observability by default — the value this property computes is
        also fed as the ``current_state`` argument to ``door_window_fsm.transition()``
        by ``AutomationEngine._resolve_door_window_pause_flags()``, the shared
        dispatcher every one of the 8 real door/window trigger methods calls,
        unconditionally authoritative as of Issue #757 Phase 6 Step 4 (formerly gated
        by ``_doorwindow_fsm_authoritative``, Issue #660 Phase R Step 8 — now removed).
        ``_on_grace_expired()`` is the one call site that passes an explicitly
        captured ``origin_state`` instead of relying on this property's live read,
        since grace is already cleared by the time it would otherwise read it. Purely
        a computed view of ``_paused_by_door``/``_paused_with_hvac_already_off``/
        ``_grace_active``, so it cannot desync from the flags it reads. See
        ``door_window_lifecycle.py`` for the pure derivation.
        """
        return derive_door_window_lifecycle_state(
            DoorWindowLifecycleInputs(
                paused_by_door=bool(self._paused_by_door),
                paused_with_hvac_already_off=bool(self._paused_with_hvac_already_off),
                grace_active=bool(self._grace_active),
            )
        )

    def _apply_door_window_fsm_state(self, state: DoorWindowLifecycleState) -> None:
        """Write ``_paused_by_door``/``_paused_with_hvac_already_off`` from a
        ``door_window_fsm.transition()`` result (Issue #594 Phase R, Step 2).

        The inverse of ``door_window_lifecycle_state``'s derivation — see
        ``door_window_lifecycle.py``'s state-to-flags table. Deliberately does NOT
        touch ``_paused_entity``/``_paused_since``/``_pre_pause_mode``/
        ``_last_resume_source``/``_last_grace_trigger``/``_grace_end_time``/
        ``_grace_protects_override`` — those aren't part of the 5-state derivation
        (the FSM's ``outcome``/``at`` fields don't carry entity labels or trigger
        names), so every caller keeps writing those itself, same as before this
        method existed.

        **Issue #709: does NOT write ``_grace_active``.** Prior to #709 this method
        also wrote ``_grace_active`` from the GRACE/PAUSED_DURING_GRACE members of
        ``state`` — a second, independent writer of a flag ``override_grace_fsm.py``'s
        own docstring already claims exclusive ownership of (see
        ``_resolve_override_grace_fsm_state()``'s docstring: "Genuinely mutually
        exclusive — exactly one of the FSM path or ``legacy()`` ever writes
        ``_grace_active``"— a claim this method's now-removed write silently
        falsified). The dual-write was reachable as a real race, not just a
        theoretical layering violation: ``resume_from_pause()`` and
        ``handle_all_doors_windows_closed()`` both call
        ``_resolve_door_window_pause_flags()`` (which used to land here) BEFORE the
        real grace-start action (``_start_grace_period_action()``), separated by
        genuine ``await`` points (``_set_hvac_mode()``/``_set_temperature_for_mode()``)
        that yield control back to the event loop. During that window, a concurrently
        scheduled task (e.g. ``manual_changes.check_orphaned_grace()``) could observe
        ``_grace_active=True`` with no real timer scheduled and no override
        protecting it — a phantom grace period this method's write created and only
        the subsequent real action call (which unconditionally cancels any prior
        timer via ``_cancel_grace_timers()``) happened to wash out. Now that this
        method leaves ``_grace_active`` untouched, the ONLY writer is
        ``_apply_override_grace_fsm_state()`` (FSM path) or the paired ``legacy()``
        closures passed to ``_resolve_override_grace_fsm_state()`` — both already
        correctly gated on ``_start_grace_period_action()``'s real return value, so
        a phantom "grace active, no timer" combination can no longer occur. Door/
        window's own FSM continues to READ ``_grace_active`` as a cross-lifecycle
        input (``DoorWindowFsmInputs.grace_active``) — every call site re-derives
        ``current_state`` from a live read of ``door_window_lifecycle_state`` (which
        itself reads the live flag) rather than carrying a stale copy, so this
        state machine self-heals against whatever the real flag is on every
        subsequent transition; see ``door_window_fsm.py``'s own docstring for the
        ``manual_grace_would_start``/``automation_grace_would_start`` inputs added in
        the same fix, which keep the FSM's *own* ``to_state``/``outcome`` audit
        trail accurate for the 3 transitions that used to unconditionally assume a
        new grace period would start.
        """
        self._paused_by_door = state in (
            DoorWindowLifecycleState.PAUSED_ACTIVE,
            DoorWindowLifecycleState.PAUSED_IDLE,
            DoorWindowLifecycleState.PAUSED_DURING_GRACE,
        )
        self._paused_with_hvac_already_off = state == DoorWindowLifecycleState.PAUSED_IDLE

    def _emit_boolean_transition(
        self,
        *,
        before: bool,
        after: bool,
        started: LifecycleEventType,
        ended: LifecycleEventType,
        detail: str | None,
        caller: str,
    ) -> None:
        """Shared before/after-diff-emit shape (Issue #721/#722 DRY finding).

        Extracted from 3 call sites that each hand-rolled this identical
        try/except + if/elif block (``_apply_nat_vent_fsm_state()``,
        ``_resolve_door_window_pause_flags()``, ``_resolve_override_grace_fsm_state()``)
        before a 4th copy was about to be added for WHF-suppression tracking
        (``_resolve_whf_hvac_suppression()``). Pure extraction — same emitted
        events, same exception isolation — so it must not change any of the 3
        existing sites' observable behavior.
        """
        try:
            if after and not before:
                self._lifecycle_dispatcher.emit(
                    LifecycleEvent(event_type=started, source="automation_engine", at=dt_util.now(), detail=detail)
                )
            elif before and not after:
                self._lifecycle_dispatcher.emit(
                    LifecycleEvent(event_type=ended, source="automation_engine", at=dt_util.now(), detail=detail)
                )
        except Exception:  # noqa: BLE001 — a dispatcher bug must never affect the real decision
            _LOGGER.exception("%s: lifecycle event emit failed (isolated)", caller)

    def _resolve_door_window_pause_flags(
        self,
        *,
        kind: DoorWindowFsmEventKind,
        origin_state: DoorWindowLifecycleState | None = None,
        nat_vent_will_start: bool = False,
        hvac_already_off: bool | None = None,
    ) -> None:
        """Single dispatch point for every door/window flag-derivation call site
        (Issue #594 Phase R / #660). Each of the 8 real trigger methods supplies its own
        event kind; this function owns the FSM transition exactly once, instead of once
        per call site. Issue #757 Phase 6 Step 4: the legacy inline flag-write branch
        (and the ``legacy`` closure parameter each call site used to build) has been
        removed — this dispatcher is now unconditionally FSM-authoritative.

        ``origin_state``: defaults to a live read of ``self.door_window_lifecycle_state``
        — correct for every site except ``_on_grace_expired()``, which must capture
        state *before* ``_cancel_grace_timers()`` clears ``_grace_active`` and pass it
        explicitly here (grace has already been cleared by the time this function
        would otherwise read it live).

        ``hvac_already_off`` (Issue #1143): the pause action's authoritative pre-command answer
        (``_pause_for_door_window_action()``'s return value), forwarded to
        ``_build_door_window_fsm_inputs()``. Pass it on every SENSOR_OPENED dispatch that follows a
        pause action: the live thermostat mode read inside the builder is taken after CA itself
        commanded it off, so it cannot tell an active pause from an idle one.

        ``nat_vent_will_start`` (Issue #1142): the nat-vent FSM's answer to "may a fan session start right now?",
        forwarded to ``_build_door_window_fsm_inputs()``. Only ``_on_grace_expired()`` passes it (GRACE_TIMER_EXPIRED
        predicts the outcome of the re-pause task that follows); every other dispatch leaves it False.

        Issue #717: also the single emit point for DOOR_PAUSE_STARTED/ENDED — every
        real door/window pause transition already funnels through here regardless of
        which branch below actually decides the flag, so a before/after diff of
        ``_paused_by_door`` around the branch catches every real occasion (the 8 kinds
        this method is called with) without needing per-``kind`` special-casing, which
        would have to guess at a static kind→direction mapping that doesn't hold for
        compound kinds like ``PAUSED_NAT_VENT_REACTIVATED``/``GRACE_TIMER_EXPIRED``
        (each can resolve to either direction depending on the real outcome).
        """
        _paused_before = bool(self._paused_by_door)
        from .door_window_fsm import DoorWindowFsmEvent, DoorWindowFsmEventKind
        from .door_window_fsm import transition as _door_window_transition

        state = origin_state if origin_state is not None else self.door_window_lifecycle_state
        result = _door_window_transition(
            state,
            DoorWindowFsmEvent(
                kind=kind,
                inputs=self._build_door_window_fsm_inputs(
                    now=dt_util.now(),
                    nat_vent_will_start=nat_vent_will_start,
                    hvac_already_off=hvac_already_off,
                ),
            ),
        )
        self._apply_door_window_fsm_state(result.to_state)
        # Issue #1132: ``_pre_pause_mode`` is the restore target of a RECORDED pause and must not
        # outlive one. Whenever a dispatch leaves no pause recorded -- the pause was never recorded
        # (the SENSOR_OPENED defect), or it ended without a restore (nat-vent reactivation, manual
        # override, grace hand-off) -- a surviving value would make a LATER pause that finds HVAC
        # already off close by restoring a mode the occupant had off. ALL_SENSORS_CLOSED is the one
        # kind that consumes the value after this call (handle_all_doors_windows_closed() restores
        # from it, then clears it itself), so it is exempt.
        if not self._paused_by_door and kind != DoorWindowFsmEventKind.ALL_SENSORS_CLOSED:
            if self._pre_pause_mode:
                _LOGGER.info(
                    "Door/window pause not recorded after %s -- discarding stale pre_pause_mode=%s",
                    kind.value,
                    self._pre_pause_mode,
                )
            self._pre_pause_mode = None
        self._emit_boolean_transition(
            before=_paused_before,
            after=bool(self._paused_by_door),
            started=LifecycleEventType.DOOR_PAUSE_STARTED,
            ended=LifecycleEventType.DOOR_PAUSE_ENDED,
            detail=kind.value,
            caller="_resolve_door_window_pause_flags",
        )

    def _grace_protects_no_hvac_on_change(self) -> bool:
        """Whether the running grace protects NO heating/cooling change of the occupant (Issues #1172, #1201).

        Two graces answer to the fan, not to the heating/cooling, so neither holds off the door/window pause
        (owner rule 3, after the sensor debounce): the occupant's THERMOSTAT-BLOWER override grace (a blower press
        turns no HVAC on; #1172) and the ``fan_off`` grace (stopping a fan turns no HVAC on; #1201). False whenever
        the occupant's thermostat change is protected (that change is the manual override owner rule 3 exempts)
        and for every other grace (manual, automation, whole-house-fan override).
        """
        if not self._grace_active or self._manual_change_protected():
            return False
        if self.fan_owner.grace_is_fan_off_grace():
            return True
        return bool(self._last_grace_trigger == "fan_manual_override" and self.fan_owner.override_is_hvac_fan)

    def _build_override_grace_fsm_inputs(self, *, confirm_source: str | None = None) -> OverrideGraceFsmInputs:
        """Build the override/grace FSM's input snapshot from current engine state
        (Issue #664).

        ``confirm_source`` (Issue #1146): the override's source ("normal" / "pause" /
        "setpoint") when the caller already cleared ``_override_confirm_source`` before
        dispatching. ``_confirm_override_expired()`` has to clear the confirm bookkeeping
        (``_clear_override_confirm_action()``) before it writes the grace flags, so reading
        ``self._override_confirm_source`` here saw ``None`` and the FSM took PATH B for a
        setpoint-only override whose mode already matched the classification -- landing on
        (IDLE, NONE) while the real manual timer was armed. ``None`` keeps the live read.

        Sole builder for ``OverrideGraceFsmInputs`` (Issue #1152 deleted the coordinator's
        third copy). ``current_setpoint_f``/``target_setpoint_f`` are resolved via
        ``_override_match_inputs()`` + ``to_fahrenheit()``, wrapped in a defensive try/except
        so a missing/unparseable live setpoint just means "no setpoint to compare".
        """
        from .override_grace_fsm import OverrideGraceFsmInputs

        now = dt_util.now()
        classification = self._current_classification
        classification_mode = classification.hvac_mode if classification else None

        current_setpoint_f: float | None = None
        target_setpoint_f: float | None = None
        decision_mode, decision_target_f = self._override_match_inputs(classification)
        try:
            if classification is not None and decision_mode in ("heat", "cool"):
                target_setpoint_f = decision_target_f
                state = self.hass.states.get(self.climate_entity)
                raw_setpoint = state.attributes.get("temperature") if state else None
                if raw_setpoint is not None:
                    unit = self._temp_unit
                    current_setpoint_f = self.steering.remote_adopt_setpoint(
                        self.steering.overcool_adopt_setpoint(
                            to_fahrenheit(float(raw_setpoint), unit), decision_target_f, decision_mode
                        ),
                        decision_target_f,
                        decision_mode,
                    )
        except TypeError, ValueError, AttributeError:
            current_setpoint_f = None
            target_setpoint_f = None

        current_mode_state = self.hass.states.get(self.climate_entity)
        return OverrideGraceFsmInputs(
            confirm_seconds=float(self.config.get(CONF_OVERRIDE_CONFIRM_PERIOD, DEFAULT_OVERRIDE_CONFIRM_SECONDS)),
            setpoint_override=is_always_confirm_origin(confirm_source or self._override_confirm_source),
            current_mode=current_mode_state.state if current_mode_state else None,
            classification_mode=classification_mode,
            manual_override_active=bool(self._manual_override_active),
            manual_override_mode=self._manual_override_mode,
            manual_override_source=self._manual_override_source,
            fan_override_active=bool(self.fan_owner.override_active),
            current_setpoint_f=current_setpoint_f,
            target_setpoint_f=target_setpoint_f,
            tolerance_f=OVERRIDE_ADOPT_SETPOINT_TOLERANCE_F,
            any_sensor_open=self._any_monitored_sensor_settled_open(),
            # Issue #757 Phase 6 Step 3 correction: for GRACE_TIMER_EXPIRED specifically,
            # _cancel_grace_timers_action() already set _last_resume_source=None before
            # this dispatch, so this read is always "automation" for that kind. Confirmed
            # INERT — it only feeds the FSM transition's audit-only outcome string, which
            # transition() never reads, and GRACE_TIMER_EXPIRED always lands on
            # (IDLE, NONE) regardless of it. Both production and the (now-deleted) shadow
            # comparator shared this exact staleness with zero divergence, so it's left
            # as-is rather than "fixed."
            grace_source=self._last_resume_source or "automation",
            now=now,
            grace_would_start=self._manual_grace_would_start(now),
            decision_mode=decision_mode,
            decision_mode_resolved=True,
            commanded_mode=self._ca_commanded_mode(),
        )

    def _grace_would_start(self, source: str, now: datetime) -> bool:
        """Whether a grace period for ``source`` ("manual" or "automation") is
        currently enabled by config — i.e. whether ``_start_grace_period_action()``
        would actually schedule a real timer for that source right now, without
        actually starting one (Issue #664, generalized in #709).

        Same ``decide_grace_start()`` call ``_start_grace_period_action()`` itself
        makes. Both FSMs that model grace (``override_grace_fsm.py``,
        ``door_window_fsm.py``) consult this — the SOLE computation of "would grace
        start", never duplicated — since ``decide_grace_start()`` resolves duration/
        should_notify for BOTH sources from a single call regardless of which one
        is asked about, this passes the other source's live config values through
        unconditionally; only the returned duration for ``source`` determines the
        boolean result.
        """
        manual_duration = self.config.get(CONF_MANUAL_GRACE_PERIOD, DEFAULT_MANUAL_GRACE_SECONDS)
        return (
            decide_grace_start(
                source=source,
                manual_duration_seconds=manual_duration,
                manual_should_notify=self.config.get(CONF_MANUAL_GRACE_NOTIFY, True),
                automation_duration_seconds=self.config.get(
                    CONF_AUTOMATION_GRACE_PERIOD, DEFAULT_AUTOMATION_GRACE_SECONDS
                ),
                automation_should_notify=self.config.get(CONF_AUTOMATION_GRACE_NOTIFY, True),
                now=now,
            )
            is not None
        )

    def _manual_grace_would_start(self, now: datetime) -> bool:
        """Whether manual grace is currently enabled (``CONF_MANUAL_GRACE_PERIOD`` > 0)
        (Issue #664). Thin ``source="manual"`` wrapper over ``_grace_would_start()``
        (Issue #709) — kept as a named method since ``override_grace_fsm.py``'s own
        docstring documents "every override/grace-modeled event that starts grace
        uses ``source='manual'``", so every real call site building
        ``OverrideGraceFsmInputs`` always wants this specific source.
        """
        return self._grace_would_start("manual", now)

    @property
    def override_grace_lifecycle_state(self) -> OverrideGraceLifecycleState:
        """Current override/grace session state, derived from existing flags
        (Issue #639, promoted from shadow-only to authoritative-capable in #664).

        Read-only observability by default — the value this property computes is
        also fed as the ``current_state`` argument to ``override_grace_fsm.transition()``
        by ``AutomationEngine._resolve_override_grace_fsm_state()``, the shared
        dispatcher every real override/grace trigger site calls (unconditionally
        authoritative as of Issue #757 Phase 6 Step 3). Purely a computed view of
        ``_override_confirm_pending``/``_grace_active``/``_grace_protects_override``,
        so it cannot desync from the flags it reads. See ``override_grace_lifecycle.py``
        for the pure derivation.
        """
        from .override_grace_lifecycle import (
            OverrideGraceLifecycleInputs,
            derive_override_grace_lifecycle_state,
        )

        return derive_override_grace_lifecycle_state(
            OverrideGraceLifecycleInputs(
                override_confirm_pending=bool(self._override_confirm_pending),
                grace_active=bool(self._grace_active),
                grace_protects_override=bool(self._grace_protects_override),
            )
        )

    def _apply_override_grace_fsm_state(self, state: OverrideGraceLifecycleState) -> None:
        """Write ``_override_confirm_pending``/``_grace_active``/``_grace_protects_override``
        from an ``override_grace_fsm.transition()`` result (Issue #664).

        The inverse of ``override_grace_lifecycle_state``'s derivation. Deliberately does
        NOT touch ``_override_confirm_time``/``_mode``/``_source``, ``_grace_end_time``,
        ``_last_resume_source``, ``_last_grace_trigger``, ``_grace_duration_seconds``, or
        any ``_manual_override_*``/``fan_owner.override_active`` field — none of those are part
        of the 2-tuple's derivation (same "outside the N-field derivation stays a direct
        per-caller write" rule ``_apply_door_window_fsm_state()``'s own docstring
        documents).

        Called only from ``_resolve_override_grace_fsm_state()`` — the real
        timer/confirm-window primitives (``_start_grace_period_action()``,
        ``_start_override_confirmation_action()``, ``_cancel_grace_timers_action()``) never
        write these 3 flags themselves; this method is their sole writer (Issue #757
        Phase 6 Step 3 — the prior non-authoritative ``legacy()`` closure branch was
        proven behaviorally equivalent by an offline differential comparator across the
        golden+pending corpus, then deleted).
        """
        confirm, grace = state
        self._override_confirm_pending = confirm == OverrideConfirmState.PENDING
        self._grace_active = grace != GraceState.NONE
        self._grace_protects_override = grace == GraceState.ACTIVE_PROTECTING_OVERRIDE

    def _resolve_override_grace_fsm_state(
        self,
        *,
        kind: OverrideGraceFsmEventKind,
        origin_state: OverrideGraceLifecycleState | None = None,
        confirm_source: str | None = None,
    ) -> None:
        """Single dispatch point for every override/grace flag-derivation call site
        (Issue #664). Unconditionally authoritative as of Issue #757 Phase 6 Step 3 —
        ``override_grace_fsm.transition()`` is the sole computation of
        ``_override_confirm_pending``/``_grace_active``/``_grace_protects_override``; the
        prior non-authoritative ``legacy()`` closure branch (behind the now-removed
        ``_override_grace_fsm_authoritative`` flag) was deleted after weeks of production
        parity confirmed zero divergence via an offline differential comparator across
        the golden+pending corpus.

        Real timer/confirm-window scheduling is NOT owned here — callers must already
        have run the real side-effecting "_action" half of whichever primitive
        (``_start_grace_period_action()``, ``_start_override_confirmation_action()``,
        ``_cancel_grace_timers_action()``) *before* calling this dispatcher; this method
        only ever decides the 3 flags, never timers.

        ``confirm_source`` (Issue #1146) is passed only by ``_confirm_override_expired()``, which
        clears ``_override_confirm_source`` before this dispatch; see
        ``_build_override_grace_fsm_inputs()``.

        ``origin_state`` defaults to a live read of ``self.override_grace_lifecycle_state``
        — correct for every site except ``_on_grace_expired()``'s branches and
        ``manual_changes.check_orphaned_grace()``, both of which must capture state *before* the real
        cancel action clears the flags being transitioned, and pass it explicitly here.

        Issue #717: also the single emit point for GRACE_STARTED/ENDED, via a
        before/after diff of ``_grace_active`` around the transition — same rationale as
        the equivalent diff in ``_resolve_door_window_pause_flags()``. Deliberately
        does NOT emit OVERRIDE_CONFIRMED/CLEARED here — those aren't part of this
        dispatcher's 3-flag derivation (see ``_apply_override_grace_fsm_state()``'s own
        docstring); they're emitted from ``_confirm_override_action()`` and
        ``_clear_manual_override_active()``, each a single real unconditional site.
        """
        _grace_before = bool(self._grace_active)
        from .override_grace_fsm import OverrideGraceFsmEvent
        from .override_grace_fsm import transition as _override_grace_transition

        state = origin_state if origin_state is not None else self.override_grace_lifecycle_state
        result = _override_grace_transition(
            state,
            OverrideGraceFsmEvent(
                kind=kind,
                inputs=self._build_override_grace_fsm_inputs(confirm_source=confirm_source),
            ),
        )
        self._apply_override_grace_fsm_state(result.to_state)
        self._emit_boolean_transition(
            before=_grace_before,
            after=bool(self._grace_active),
            started=LifecycleEventType.GRACE_STARTED,
            ended=LifecycleEventType.GRACE_ENDED,
            detail=kind.value,
            caller="_resolve_override_grace_fsm_state",
        )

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
            fan_mode=self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
            aggressive_savings=bool(self.config.get("aggressive_savings", False)),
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

    def _grace_log_fields(self, trigger: str | None, source: str | None, end_iso: str | None) -> str:
        """``trigger=… source=… ends=HH:MM`` fragment shared by every grace log line (Issue #1095).

        One definition so the grace-start line and the nat-vent skip line say the same thing
        in the same shape as ``_cancel_grace_intentionally()``'s ``trigger= source=`` fields.
        """
        ends = None
        try:
            _end = dt_util.parse_datetime(end_iso) if end_iso else None
            if _end is not None:
                ends = dt_util.as_local(_end).strftime("%H:%M")
        except TypeError, ValueError, AttributeError:
            ends = None
        return f"trigger={trigger or None} source={source or None} ends={ends}"

    def _log_nat_vent_not_engaged(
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
        if self.fan_owner.override_active or self._manual_override_active:
            reasons.append("override_active")
        _fan_off_hold = self.fan_owner.off_hold_active()
        if self._grace_active and not _overheat_bypasses_grace(
            grace_active=True, fan_off_hold_active=_fan_off_hold, indoor=indoor, comfort_cool=comfort_cool
        ):
            reasons.append("grace_active")
        if _fan_off_hold:
            self.fan_owner.log_fan_off_hold_beats_ceiling_bypass(indoor=indoor, comfort_cool=comfort_cool)
        if to_state == NatVentLifecycleState.PAUSED_REACTIVATION_LOCKOUT:
            reasons.append("reactivation_lockout")
        if veto is not None:
            reasons.append(veto.reason)
            if veto.reason in (HUMID_AIR, OUTDOOR_AIR) or veto.reason in HEAT_SIDE_VETO_REASONS:
                # Issue #1691: every start site reports a humid refusal (one Activity row per humid spell); Issue
                # #1867: and an "outdoor air not suitable" refusal (one INFO line per spell); Issue #1872: and a
                # heat-side refusal (one Activity row per reason per hour).
                self._report_nat_vent_start_veto(veto, entity_id="")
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
        if self._grace_active:
            values["grace"] = self._grace_log_fields(
                self._last_grace_trigger, self._last_resume_source, self._grace_end_time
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
            full_gate_active: The caller's own full-gate result (``_nat_vent_start_decision()``)
                for the same inputs — soft-start stands down once the full gate would
                already apply, so the two gates never compete for the same activation.
        """
        if not self.config.get(CONF_NAT_VENT_SOFT_START_ENABLED, DEFAULT_NAT_VENT_SOFT_START_ENABLED):
            return False
        inputs = NatVentSoftStartGateInputs(
            outdoor=outdoor,
            indoor=indoor,
            comfort_heat=comfort_heat,
            comfort_cool=comfort_cool,
            fan_mode=self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
            outdoor_today_peak=self._facts(dt_util.now()).outdoor_today_peak,
            outdoor_sample_count=self._facts(dt_util.now()).outdoor_today_sample_count,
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
            previous_candidate=getattr(self, "_nat_vent_exit_candidate_reason", None),
            previous_since=getattr(self, "_nat_vent_exit_candidate_since", None),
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
        question against the same self._natural_vent_active session). Thin wrapper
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

    def _live_hvac_action(self, entity_id: str | None = None) -> str | None:
        """A thermostat's reported ``hvac_action`` ("heating"/"cooling"/...) or None if unreadable.

        ``entity_id`` names one thermostat (the steering loop passes ``steering_thermostat()``). Without it: the
        zone's thermostat, or with a second thermostat what any source does (``zone_hvac_action``, Issue #1546).
        """
        if entity_id is None and self.source_router is not None:
            return self.zone_hvac_action()
        try:
            state = self.hass.states.get(self.climate_entity if entity_id is None else entity_id)
            attrs = getattr(state, "attributes", None) if state is not None else None
            action = attrs.get("hvac_action") if isinstance(attrs, dict) else None
        except Exception:  # noqa: BLE001 - a read helper must never break the selector
            return None
        return action.lower() if isinstance(action, str) else None

    def set_tou_precondition_window(self, until: datetime | None, mode: str | None = None) -> None:
        """Issue #1066 (F1): coordinator pushes the resolved TOU banking window each cycle.

        ``until`` is the cost window's start (``None`` = no precondition phase active);
        ``mode`` is the direction being banked ("heat"/"cool"). While ``now < until`` the
        comfort-edge selector defers (``_tou_precondition_active``) and the plain band write is
        pinned to ``mode`` so it can never flip the thermostat against the bank.
        """
        self._tou_precondition_until = until
        self._tou_precondition_mode = mode if until is not None else None

    def _tou_precondition_active(self, now: datetime) -> bool:
        """True while a TOU precondition (banking toward a high-cost window) owns the thermostat.

        Issue #1699: never while the bank's family is locked out (or missing): the bank is suppressed, so it owns
        nothing and the comfort-edge selector keeps guarding the band with what the zone can run.
        """
        until = getattr(self, "_tou_precondition_until", None)
        if until is None:
            return False
        try:
            active = now < until
        except TypeError:  # naive vs aware mix: treat the window as lapsed
            return False
        return active and self._zone_bank_allowed(getattr(self, "_tou_precondition_mode", None))

    def _ceiling_threshold(self, comfort_cool: float | None, *, house_sealed: bool = False) -> float | None:
        """Ceiling above which the compressor should take over from fan-assisted cooling.

        Issue #1093: this is the ONE ceiling the ODE ceiling guard defends -- its dormancy test,
        breach scan, lead-time delta and cool-setpoint write all read it. With Prefer savings on it
        is the savings-widened awake ceiling (``awake_comfort_edges()``) -- the number the thermostat's
        comfort band is armed with while awake. At night the band is armed with the sleep range, but this
        guard still defends the awake ceiling (it has never read the sleep band; unchanged).

        Returns None for whole-house-fan mode (FAN_MODE_WHOLE_HOUSE / FAN_MODE_BOTH): a WHF
        is guaranteed to keep converging toward outdoor temperature as long as outdoor stays
        below indoor, so there is no ceiling-based handoff point — only the outdoor/indoor
        direction matters (Issue #392 Fix 1). HVAC fan mode coexists with the compressor (band
        stays armed per Issue #249), so the ceiling is a valid handoff signal there.

        Issue #1093: that WHF reasoning only holds while a window is open. With ``house_sealed=True``
        (``whf_safety.house_sealed_with_known_sensors()``: the enforcer's own "the fan cannot run" predicate,
        Issue #1177) the WHF cannot run -- it never runs on a sealed house -- so the home behaves like a
        non-WHF home and gets the same ceiling. Only the ODE ceiling guard passes it; the nat-vent gate
        (``nat_vent_gate.py``, a window-open decision) and the forecast walk keep the archetype-only ``None``.
        """
        fan_mode = self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        if not house_sealed and fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
            return None
        if comfort_cool is None:
            return None
        # Issue #1093: the Prefer savings margin is added in exactly one place --
        # awake_comfort_edges() -- so this handoff point can never differ from the ceiling the
        # thermostat is armed with. The caller's comfort_cool overrides the config value (callers
        # pass the config value; tests pass literals).
        return awake_comfort_edges(
            saved_config({**self.config, "comfort_cool": comfort_cool}),  # Issue #2004: the caller's value is in force
            aggressive_savings=bool(self.config.get("aggressive_savings", False)),
        )[1]

    def _resolve_classification_fsm_state(
        self,
        *,
        classification: DayClassification,
        predicted_indoor: list[dict] | None,
    ) -> ClassificationDecision:
        """Single dispatch point for apply_classification()'s classification FSM
        (Issue #742). Builds one ``ClassificationFsmInputs`` snapshot from live
        engine/config state and returns the composed decision (gate +
        ceiling-guard outcome).

        Read-only — this resolver never mutates engine state. The caller
        (``apply_classification()``, unconditional as of Issue #757 Phase 7 —
        see this module's ``__init__`` for the graduation note) is responsible
        for acting on the returned ``ClassificationDecision`` — see
        ``_apply_ode_ceiling_guard_decision()`` for the side-effecting half.

        Recomputes the same ``decide_scheduled_band_gate()`` result
        ``apply_classification()`` already computed earlier in the same call
        (via its own unconditional, non-flag-gated ``_gate = decide_scheduled_band_gate(...)``
        line) — harmless redundancy, not a behavior risk: nothing between that
        earlier call and this one mutates any of the 5 flags the gate reads, so
        the result is guaranteed identical. Kept this way (rather than
        threading the earlier `_gate` value through as a parameter) so this
        resolver's calling convention matches every other ``_resolve_*_fsm_state()``
        dispatcher's shape: one snapshot in, one full decision out.
        """
        _thermal = self._control_model()
        comfort_cool = comfort_setting(self.config, "comfort_cool")
        inputs = ClassificationFsmInputs(
            occupancy_mode=self._occupancy_mode,
            manual_override_active=self._manual_override_active,
            paused_by_door=self._paused_by_door,
            natural_vent_active=self._natural_vent_active,
            whf_owns_hvac=self.fan_owner.owns_hvac(),
            aggressive_savings=bool(self.config.get("aggressive_savings", False)),
            fan_mode=self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
            predicted_indoor=predicted_indoor,
            hvac_mode=classification.hvac_mode,
            k_passive=_thermal.get("k_passive"),
            confidence_k_passive=_thermal.get("confidence_k_passive") or _thermal.get("confidence", "none"),
            k_active_cool=_thermal.get("k_active_cool"),
            comfort_cool=comfort_cool,
            outdoor=self._last_outdoor_temp,
            indoor=self._get_indoor_temp_f(),
            ceiling_threshold=self._ceiling_threshold(
                comfort_cool, house_sealed=self.whf_safety.house_sealed_with_known_sensors()
            ),
            now=dt_util.now(),
            house_stepper=self._control_stepper(),
        )
        event = ClassificationFsmEvent(kind=ClassificationFsmEventKind.CYCLE_EVALUATED, inputs=inputs)
        return _classification_fsm_transition(event)

    async def _apply_ode_ceiling_guard_decision(
        self,
        classification: DayClassification,
        predicted_indoor: list[dict] | None,
        decision: ClassificationDecision,
    ) -> None:
        """Side-effecting shell for the ODE ceiling guard's FSM-authoritative
        branch (Issue #742). Byte-identical logging/event/HVAC-write behavior
        to the legacy inline block that used to live in ``apply_classification()``
        (removed at graduation, Issue #757 Phase 7), driven by
        ``decision.ceiling_decision`` instead of re-deriving it inline. Called
        unconditionally from ``apply_classification()``'s own call site.

        ``decision.ceiling_eligibility`` is not consulted directly here (only
        ``decision.ceiling_decision``) — by construction, this method is only
        ever called from the same code path production's own
        ``if predicted_indoor and classification.hvac_mode == "off":`` line
        guards (the DEFER_OCCUPANCY/DEFER_PAUSED/DEFER_NAT_VENT-with-savings/
        DEFER_NAT_VENT-with-WHF-archetype short-circuits all return from
        ``apply_classification()`` before this line is ever reached — see
        ``classification_fsm.py``'s own module docstring), so
        ``ceiling_eligibility`` is always ``EVALUATED`` here in practice; the
        one remaining internal branch (``OdeCeilingGuardOutcome.NOT_APPLICABLE``,
        for predicted_indoor/hvac_mode edge cases the pure function itself
        checks) is handled by the early-return below, exactly mirroring
        production's own outer `if` guard.
        """
        outcome_obj = decision.ceiling_decision
        if outcome_obj is None or outcome_obj.outcome is OdeCeilingGuardOutcome.NOT_APPLICABLE:
            return

        _thermal = self._control_model()
        _k_passive = _thermal.get("k_passive")
        _conf = _thermal.get("confidence_k_passive") or _thermal.get("confidence", "none")
        _k_active_cool = _thermal.get("k_active_cool")
        _comfort_cool_cg = comfort_setting(self.config, "comfort_cool")
        # Issue #1093: the ceiling the decision was made against (savings-adjusted awake ceiling);
        # None only on outcomes that return before the shell reads it.
        _ceiling_cg = outcome_obj.ceiling
        # Issue #1036: use the readings the decision was made from — a second
        # read could be None by now and would crash the %.1f / :.1f formatting below.
        # (Either may be None on MODEL_INELIGIBLE/MISSING_TEMPS, and both on NOT_APPLICABLE; only %s-logged there.)
        _outdoor = outcome_obj.outdoor
        _indoor_cg = outcome_obj.indoor
        _unit = self._temp_unit

        _LOGGER.debug(
            "ODE ceiling guard eval: %d points, comfort_cool=%s, ceiling=%s, house_sealed=%s, outdoor=%s,"
            " indoor=%s, k_passive=%s, conf=%s",
            len(predicted_indoor) if predicted_indoor else 0,
            _comfort_cool_cg,
            _ceiling_cg,
            self.whf_safety.house_sealed_with_known_sensors(),
            _outdoor,
            _indoor_cg,
            _k_passive,
            _conf,
        )

        outcome = outcome_obj.outcome
        if outcome is OdeCeilingGuardOutcome.MODEL_INELIGIBLE:
            _LOGGER.debug("ODE ceiling guard: skipped — k_passive=%s, conf=%s", _k_passive, _conf)
            return
        if outcome is OdeCeilingGuardOutcome.MISSING_TEMPS:
            _LOGGER.debug("ODE ceiling guard: skipped — missing outdoor/indoor temps")
            return
        if outcome is OdeCeilingGuardOutcome.NO_CEILING_THRESHOLD:
            _LOGGER.debug(
                "ODE ceiling guard: dormant — no ceiling-based compressor handoff: whole-house-fan archetype"
                " (WHOLE_HOUSE/BOTH) and the house is not known sealed (%s); free cooling is direction-only",
                self.whf_safety.unsealed_reason(),
            )
            return
        if outcome is OdeCeilingGuardOutcome.DORMANT:
            _ceiling_threshold_val = _ceiling_cg
            _LOGGER.debug(
                "ODE ceiling guard: dormant — outdoor %.1f <= indoor %.1f, nat-vent running,"
                " indoor <= ceiling threshold %s (free cooling viable)",
                _outdoor,
                _indoor_cg,
                _ceiling_threshold_val,
            )
            return
        if outcome is OdeCeilingGuardOutcome.NO_BREACH_PREDICTED:
            _threshold = _ceiling_cg
            _LOGGER.debug("ODE ceiling guard: dormant — no breach above %.1f°F predicted", _threshold)
            return

        # Issue #1699: a predictive cool write in a zone that cannot cool now (cool lockout / season / equipment; a
        # house deeper past the ceiling than the tolerance releases the lock and the selector arms cool itself).
        # Issue #1544 (review): checked before the breach is logged. The predicted curve of a zone that cannot cool is
        # honest drift (``_build_predicted_indoor_future(zone_service=)``), so it predicts breaches nothing can act on;
        # without this ordering every cycle logged "breach predicted" at INFO for a guard that never writes.
        _band_zone = self._last_comfort_band
        if not self._zone_mode_allowed(
            "cool",
            floor=_band_zone.floor if _band_zone is not None else None,
            ceiling=_band_zone.ceiling if _band_zone is not None else None,
            indoor=_indoor_cg,
            day_type=classification.day_type,
        ):
            _LOGGER.debug(
                "ODE ceiling guard write skipped: cooling unavailable in this zone now (indoor=%s ceiling=%s)",
                _indoor_cg,
                _ceiling_cg,
            )
            return

        # STANDING_BY or ESCALATE — both logged a breach-predicted INFO line first. Every earlier outcome returned
        # above; these two always carry the readings and the breach numbers the others leave None.
        # Issue #1983: the setpoint this guard sends stays under the highest safe temperature, like every band's edge.
        _ceiling_cg = clamp_to_safety(cast(float, _ceiling_cg), cast(float, _ceiling_cg), self.config)[1]
        _indoor_cg = cast(float, _indoor_cg)
        _outdoor = cast(float, _outdoor)
        _breach_ts = cast(datetime, outcome_obj.breach_ts)
        _hours_to_breach = cast(float, outcome_obj.hours_to_breach)
        _lead_min = cast(float, outcome_obj.lead_min)
        _LOGGER.info(
            "ODE ceiling guard: breach predicted at %s (%.1fh away), outdoor=%.1f, indoor=%.1f, nat_vent=%s",
            _breach_ts.strftime("%H:%M"),
            _hours_to_breach,
            _outdoor,
            _indoor_cg,
            self._natural_vent_active,
        )

        if outcome is OdeCeilingGuardOutcome.STANDING_BY:
            _LOGGER.debug(
                "ODE ceiling guard: standing by — breach %.1fh away, need %.0fmin lead time",
                _hours_to_breach,
                _lead_min,
            )
            return

        # Issue #843: this guard is a predictive escalation to cool that does not go
        # through the comfort-edge selector. A predicted breach minutes after heating
        # just ran is the flip-flop pattern, so this guard keeps its own recency gate
        # (CONF_COMFORT_FAMILY_RECENCY_WINDOW_MIN, based on last_hvac_heating_active):
        # inside the window it defers to the live reactive checks instead of switching
        # preemptively. (The selector itself has no recency rule since Issue #1066; the
        # selector-preview skip below is the separate #1066 gate.)
        _minutes_since_heat = self.heat_or_cool.minutes_since_equipment_ran("heat", dt_util.now())
        _recency_window = float(
            self.config.get(CONF_COMFORT_FAMILY_RECENCY_WINDOW_MIN, DEFAULT_COMFORT_FAMILY_RECENCY_WINDOW_MIN)
        )
        if _minutes_since_heat is not None and _minutes_since_heat < _recency_window:
            _LOGGER.info(
                "ODE ceiling guard: deferred — heating activity %.0fmin ago is within the"
                " %.0fmin recency window; waiting for a live breach instead of preemptively"
                " switching to cool",
                _minutes_since_heat,
                _recency_window,
            )
            return

        # Issue #1066 (F3): this guard's WRITE must not fight the comfort-edge selector. When the
        # selector PREVIEW says the thermostat should guard the FLOOR (heat) right now -- indoor
        # below the floor, in the heat margin zone, or in the hysteresis gap with heat already
        # armed; NOT while the settling guard holds cooling after the AC ran, Issue #1149 -- a predicted
        # ceiling breach hours away does not justify flipping to cool: the
        # reactive check would flip straight back. The guard's decision logic is unchanged; only
        # the write is held. The preview ignores nat-vent/WHF/TOU ownership (this guard is the
        # nat-vent -> cool escalator, so those must not suppress the comparison).
        # Asymmetry (by design): there is no predictive HEAT writer, so no mirror gate exists.
        _band_cg = self._last_comfort_band
        if _band_cg is not None:
            _day_mode_cg = {"ceiling": "cool", "floor": "heat"}.get(_band_cg.active, _band_cg.active)
            _inputs_cg, _current_cg = self.heat_or_cool.comfort_family_inputs(
                _day_mode_cg,
                floor=_band_cg.floor,
                ceiling=_band_cg.ceiling,
                now=dt_util.now(),
                day_type=classification.day_type,
                indoor=_indoor_cg,
            )
            _inputs_cg = replace(
                _inputs_cg, natural_vent_active=False, whf_owns_hvac=False, tou_precondition_active=False
            )
            _decision_cg = _comfort_family_fsm_transition(
                _current_cg, ComfortFamilyEvent(kind=ComfortFamilyEventKind.TICK, inputs=_inputs_cg)
            ).decision
            if _decision_cg.target_family == "heating":
                _LOGGER.info(
                    "ODE ceiling guard write skipped: comfort edge selector is guarding the floor"
                    " (indoor=%s floor=%s margin=%s reason=%s)",
                    _inputs_cg.indoor,
                    _band_cg.floor,
                    _decision_cg.margin_applied_f,
                    _decision_cg.reason,
                )
                return

        # ESCALATE
        _LOGGER.info(
            "ODE ceiling guard: active — setting HVAC cool, target=%.1f (breach %.1fh, lead=%.0fmin, k_cool=%s)",
            _ceiling_cg,
            _hours_to_breach,
            _lead_min,
            _k_active_cool,
        )
        if self._natural_vent_active:
            _ceiling_escalation_result = await self.fan_owner.deactivate(
                reason=_R(
                    "reason_ceiling_guard_override",
                    indoor=self._tp(_indoor_cg),
                    ceiling=self._tp(_ceiling_cg),
                    hours=f"{_hours_to_breach:.1f}",
                )
            )
            # Issue #931: flags clear only once the result above is known — see
            # _end_nat_vent_session() (previously cleared unconditionally with the
            # result never even captured).
            self._end_nat_vent_session(_ceiling_escalation_result)
            # Issue #934: mirror the away-ceiling sibling gates (lines ~4839,
            # ~5231) — a RATE_LIMITED_DUP result means the fan-stop command
            # never actually executed (already reported once by the deferral
            # itself), so don't also emit a ceiling-escalation event claiming
            # it happened.
            # Issue #1304: observe-only writes no "Nat-vent escalated to AC -- nat-vent ended, AC armed" row. The AC is
            # never armed there (the cool write below comes back DRY_RUN on this same flag, #1301), and a DRY_RUN fan
            # stop also keeps the session (the fan runs on). A session with no fan to stop (DISABLED) still ends: that
            # is bookkeeping, not a command.
            if self.dry_run or _ceiling_escalation_result is FanCommandResult.DRY_RUN:
                _LOGGER.info(
                    "[DRY RUN] ODE ceiling guard would end nat-vent and escalate to AC — nothing sent"
                    " (fan stop result=%s, session_active=%s) role=%s",
                    _ceiling_escalation_result.name,
                    self._natural_vent_active,
                    self.role,
                )
            elif self._emit_event_callback and _ceiling_escalation_result is not FanCommandResult.RATE_LIMITED_DUP:
                _ceiling_escalation_payload = {
                    "indoor": _indoor_cg,
                    "outdoor": _outdoor,
                    # Issue #1093: the guard ceiling (comfort_cool, or comfort_cool + the Prefer savings
                    # margin). "comfort_cool" is kept, carrying the same value, only because persisted
                    # events and older readers use that name; new readers use "ceiling".
                    "ceiling": _ceiling_cg,
                    "comfort_cool": _ceiling_cg,
                    "hours_to_breach": round(_hours_to_breach, 2),
                    "lead_min": round(_lead_min),
                    "k_active_cool": _k_active_cool,
                }
                if _ceiling_escalation_result is FanCommandResult.RATE_LIMITED_NEW:
                    _ceiling_escalation_payload["fan_mode_change"] = self.fan_owner.deferred_fan_mode_change_marker()
                self._emit_event_callback("nat_vent_ceiling_escalation", _ceiling_escalation_payload)
        _cs_cg = self.hass.states.get(self.climate_entity)
        _old_mode_cg = _cs_cg.state if _cs_cg else None
        _old_setpoint_raw_cg = _cs_cg.attributes.get("temperature") if _cs_cg else None
        _old_setpoint_f_cg = to_fahrenheit(_old_setpoint_raw_cg, _unit) if _old_setpoint_raw_cg is not None else None
        # Issue #1049: the comfort-band write earlier in this cycle already switched the
        # thermostat to cool (explicit mode switch, change 1) -- do not send a second
        # identical set_hvac_mode moments later.
        _mode_result_cg: HvacCommandResult | None = None  # None: mode call skipped (already cool this cycle)
        # Issue #1230 R6 (X1): the guard never raises a cool setpoint and never re-sends what the thermostat already
        # does. When the thermostat is already cooling at or BELOW the guard ceiling -- whoever set it (the comfort
        # band, the sleep band at 72 against an awake ceiling of 74, an occupant) -- there is nothing to defend: no mode
        # write, no setpoint write, no ceiling_guard_fired row. Before this rule the primary engine's no-AC forecast
        # (v4) predicted the breach on every cycle, so every 2 hours the guard re-sent cool + the same setpoint and,
        # from bedtime, each half hour the sleep band wrote 72 and the guard wrote 74 in the same second (the bedroom
        # held at 74 instead of 72). An occupant's mode change or a setpoint ABOVE the ceiling fails this test, so the
        # guard still acts exactly as before (off / heat / cool above the ceiling). Observe-only keeps recording its
        # would-do.
        # Issue #1403: a thermostat that reports CA's own write a fraction ABOVE what was sent (a write of 23.3 C under
        # a 74 F ceiling reported as 23.5 C) is still holding CA's setpoint (#1397 tolerance), so the guard must not
        # read it as "cooling above the ceiling" and re-send every cycle. CA's own setpoint is the held one (shown by
        # the thermostat) or one still in the echo window (the band re-sends it earlier in this same cycle, which
        # clears the held record until the echo). Only CA's own write counts: an occupant's setpoint above the
        # ceiling still gets the guard.
        _own_temps_cg: list[float] = []
        _held_temp_cg = ((getattr(self, "_held_own_setpoints", None) or {}).get(self.climate_entity) or {}).get(
            "temperature"
        )
        if isinstance(_held_temp_cg, (int, float)):
            _own_temps_cg.append(float(_held_temp_cg))
        for _w_cg in getattr(self, "_own_setpoint_writes", None) or ():
            if (
                getattr(_w_cg, "entity_id", None) == self.climate_entity
                and getattr(_w_cg, "attribute", "") == "temperature"
            ):
                _own_temps_cg.append(float(_w_cg.value))
        _holds_own_at_ceiling_cg = False
        if _old_setpoint_raw_cg is not None:
            try:
                _holds_own_at_ceiling_cg = any(
                    to_fahrenheit(_own, _unit) <= _ceiling_cg + 0.05
                    and holds_own_setpoint(
                        held={"temperature": _own},
                        observed={"temperature": _old_setpoint_raw_cg},
                        tolerance=hold_tolerance(_unit),
                    )
                    for _own in _own_temps_cg
                )
            except TypeError, ValueError:
                _holds_own_at_ceiling_cg = False
        if (
            not self.dry_run
            and _old_mode_cg == "cool"
            and _old_setpoint_f_cg is not None
            and (_old_setpoint_f_cg <= _ceiling_cg + 0.05 or _holds_own_at_ceiling_cg)
        ):
            _LOGGER.debug(
                "ODE ceiling guard: thermostat already cooling at %.1f (<= ceiling %.1f) -- nothing to send",
                _old_setpoint_f_cg,
                _ceiling_cg,
            )
            self.heat_or_cool.arm_comfort_family("cooling", dt_util.now())
            return
        with self._mode_change_context("ode_guard"):
            if self._mode_switch_marker_recent("cool"):
                _LOGGER.debug(
                    "ODE ceiling guard: mode already switched to cool this cycle -- skipping duplicate mode call"
                )
            else:
                _mode_result_cg = await self._set_hvac_mode(
                    "cool",
                    reason=_R("reason_ode_breach_predicted", time=_breach_ts.strftime("%H:%M")),
                )
            _temp_result_cg = await self._set_temperature(
                _ceiling_cg,
                reason=_R("reason_ode_target_ceiling"),
                mode="cool",
            )
        # Issue #1417: the guard's cool write is a deliberate "cool ran" record even when cool was already armed.
        self.heat_or_cool.note_deliberate_command("cool", "ode_guard", result=_temp_result_cg)
        # Issue #843: this guard writes mode directly rather than going through
        # resolve_comfort_family_via_fsm(), so it must arm the family state
        # itself — otherwise the FSM's own dwell/recency bookkeeping goes stale
        # relative to what the thermostat is actually doing (the same gap the ODE
        # floor guard's equivalent call sites already avoid).
        self.heat_or_cool.arm_comfort_family("cooling", dt_util.now())
        # Issue #1301: observe-only records only what was sent. With automation off the mode and
        # setpoint writes come back DRY_RUN (nothing reached the thermostat), so no Activity row may
        # claim "mode: off->cool"; the decision is logged at INFO with the [DRY RUN] prefix instead.
        # The family arming above is unchanged: it is the compatibility attribute the selector also
        # writes in observe-only, read by no production decision (see 08 §6c "Observe-only").
        if HvacCommandResult.DRY_RUN in (_mode_result_cg, _temp_result_cg):
            _LOGGER.info(
                "[DRY RUN] ODE ceiling guard would switch to cool at %.1f (breach predicted at %s, %.1fh,"
                " lead=%.0fmin) — nothing sent, no ceiling_guard_fired recorded role=%s",
                _ceiling_cg,
                _breach_ts.strftime("%H:%M"),
                _hours_to_breach,
                _lead_min,
                self.role,
            )
            return
        if self._emit_event_callback:
            self._emit_event_callback(
                "ceiling_guard_fired",
                {
                    "breach_time": _breach_ts.isoformat(),
                    "hours_to_breach": round(_hours_to_breach, 1),
                    "lead_time_min": round(_lead_min),
                    "old_hvac_mode": _old_mode_cg,
                    "new_hvac_mode": "cool",
                    "new_setpoint_f": _ceiling_cg,
                    "old_setpoint_f": _old_setpoint_f_cg,
                },
            )

    def _resolve_occupancy_away_vacation_fsm_state(self, *, mode: str) -> AwayVacationDecision:
        """Single dispatch point for handle_occupancy_away()'s/
        handle_occupancy_vacation()'s occupancy FSM (Issue #744). Builds one
        ``AwayVacationInputs`` snapshot from live engine state and returns the
        composed decision.

        Read-only — this resolver never mutates engine state. The caller (either
        handler) is responsible for acting on the returned ``AwayVacationDecision``
        via ``_apply_occupancy_away_vacation_decision()``. ``mode`` ("away" or
        "vacation") does not affect the pure decision itself (see
        ``occupancy_fsm.py``'s module docstring) — it is threaded through only for
        the apply-shell's logging/event-payload text.
        """
        inputs = AwayVacationInputs(
            paused_by_door=self._paused_by_door,
            manual_override_active=self._manual_override_active,
            has_classification=self._current_classification is not None,
            override_confirm_pending=bool(self._override_confirm_pending),
        )
        return decide_away_vacation_dispatch(inputs)

    async def _apply_occupancy_away_vacation_decision(self, mode: str, decision: AwayVacationDecision) -> None:
        """Side-effecting shell for the occupancy FSM's away/vacation-authoritative
        branch (Issue #744). Byte-identical logging/event/HVAC-write behavior to the
        legacy inline blocks in ``handle_occupancy_away()``/``handle_occupancy_vacation()``,
        driven by ``decision`` instead of re-deriving the branch inline. Called
        unconditionally — see each handler's own call site. ``mode`` is
        ``"away"`` or ``"vacation"``.
        """
        if decision.outcome is AwayVacationOutcome.SUPPRESSED_PAUSED:
            _LOGGER.info(
                "Occupancy %s — door/window open (_paused_by_door=True), "
                "skipping setback band; occupancy recorded, HVAC remains off",
                mode,
            )
            if self._emit_event_callback and not self._recent_duplicate("occupancy_setback_suppressed_paused", (mode,)):
                _pause_minutes = (
                    seconds_since(self._paused_since, now=dt_util.now()) / 60.0
                    if self._paused_since is not None
                    else None
                )
                self._emit_event_callback(
                    "occupancy_setback_suppressed_paused",
                    {
                        "occupancy": mode,
                        "reason": "paused_by_door",
                        "paused_entity": self._paused_entity,
                        "paused_minutes": round(_pause_minutes) if _pause_minutes is not None else None,
                    },
                )
            return

        if decision.clear_override:
            _LOGGER.info(
                "Occupancy transition to %s — clearing manual override (mode=%s since %s)",
                mode,
                self._manual_override_mode,
                self._manual_override_time,
            )
            # Issue #1222: the clear wipes the fan override's RF-timer hours; the grace_cancelled row reports them.
            _rf_timer_hours_before_clear = self.fan_owner.remote_timer_hours
            self.clear_manual_override(reason=f"occupancy_{mode}")
            # Leaving home drops the override; the grace that protected it has nothing left to protect. End it now
            # instead of leaving it for manual_changes.check_orphaned_grace() to reap with an ERROR.
            self._end_grace_left_protecting_nothing(
                f"occupancy_{mode}", remote_timer_hours=_rf_timer_hours_before_clear
            )

        if decision.outcome is AwayVacationOutcome.NO_CLASSIFICATION:
            if mode == "away":
                _LOGGER.warning("Occupancy away handler skipped — no day classification available")
            return

        # The occupancy FSM answered NO_CLASSIFICATION (returned above) when none exists, so one is set here.
        c = cast(DayClassification, self._current_classification)
        _occ_mode_const = OCCUPANCY_AWAY if mode == "away" else OCCUPANCY_VACATION
        _tou_av = self._active_tou_av_window()
        _tou_expansion = _tou_av.expansion_f
        _band = select_comfort_band(
            c,
            self.config,
            occupancy_mode=_occ_mode_const,
            in_sleep_window=False,
            aggressive_savings=bool(self.config.get("aggressive_savings", False)),
            tou_expansion_f=_tou_expansion,
            safety_hold=_engine_safety_hold(self),  # Issue #1985: a thermostat set to Off while nobody is home
            tou_peak=self._active_tou_peak(),  # Issue #1981: counts only while getting ready for an arrival window
            at=dt_util.now(),
        )

        # Issue #899: completed-vs-stopped-early observability — one log site, reached
        # whether this call was triggered by the precise T_start guard timer or by a
        # regular 30-min cycle that first observes the TOU window as active. Logged once
        # per window (dedup via _tou_av_window_logged_schedule_id), not every cycle the
        # window stays active.
        if _tou_expansion and _tou_av.schedule_id != self._tou_av_window_logged_schedule_id:
            self._tou_av_window_logged_schedule_id = _tou_av.schedule_id
            _target = _tou_av.precondition_target
            _indoor = self._get_indoor_temp_f()
            if _target is not None and _indoor is not None:
                _reached = (c.hvac_mode == "cool" and _indoor <= _target) or (
                    c.hvac_mode == "heat" and _indoor >= _target
                )
                if _reached:
                    _LOGGER.info(
                        "TOU precondition complete — house at %.1f°F, target %.1f°F reached before window start",
                        _indoor,
                        _target,
                    )
                else:
                    _shortfall = abs(_indoor - _target)
                    _LOGGER.warning(
                        "TOU window started — stopping precondition early, house at %.1f°F "
                        "(%.1f°F short of %.1f°F target); switching to expanded band [%.1f/%.1f]",
                        _indoor,
                        _shortfall,
                        _target,
                        _band.floor,
                        _band.ceiling,
                    )

        # Issue #1409: inside an open time-of-use bank window the change writes the bank instead (decided first, so the
        # record below states what the thermostat was actually sent).
        _bank_write = await self._bank_takes_occupancy_write(mode)
        if _bank_write is None:
            await self._apply_comfort_band(
                _band,
                reason=_R("reason_arrival_band")
                if _band.context == BAND_CONTEXT_ARRIVAL
                else _R("reason_occupancy_setback_band", mode=occupancy_w(str(mode))),
            )
        # Issue #1267: the row is emitted AFTER the write and states what the thermostat was sent (``outcome``, plus
        # ``held_reason`` when nothing was written: WHF session, blower hold, open window, no capable mode). The event
        # type stays ``occupancy_setback`` either way -- the occupant did leave (P7 away timeline, promise journal).
        # Issue #591: WINDOWED dedup — see handle_occupancy_away()'s original comment for
        # the full rationale (repeated bands are often intentional re-confirmations, but
        # an unguarded site reopens the #584 double-emit shape within seconds). The outcome is part of the
        # signature, so a held setback followed by a sent one inside the window is two rows.
        if _bank_write is not None:
            _write_fields: dict[str, Any] = {"outcome": hvac_outcome_label(_bank_write.result)}
            _sig: tuple[Any, ...] = (mode, "tou_bank", _bank_write.mode, round(_bank_write.target_f, 2))
        else:
            _write_fields = mode_write_fields(self._last_band_write)
            _sig = (mode, round(_band.floor, 2), round(_band.ceiling, 2))
        # Issue #1985: which thermostats are Off while nobody is home (roles, never entity ids) and which edges are held
        _off_roles = self.away_off_roles(_occ_mode_const)
        _full = self.full_off_now()
        _router = self.source_router
        _full_roles = [
            r
            for r, e in (
                ("main", self.main_climate_entity),
                ("second", _router.second if _router is not None else None),
            )
            if e in _full
        ]
        _held = _engine_safety_hold(self)
        _held_edges = _held.edges if _held is not None else None
        _restart = self._restart_payload(_occ_mode_const, _off_roles)
        _sig = (
            *_sig,
            _write_fields["outcome"],
            _write_fields.get("held_reason"),
            tuple(_off_roles),
            tuple(_full_roles),
            _held_edges,
            *((_restart["why"],) if _restart else ()),
        )
        if self._emit_event_callback and not self._recent_duplicate("occupancy_setback", _sig, window_seconds=600):
            _payload: dict[str, Any] = {
                "mode": mode,
                "floor": _band.floor,
                "ceiling": _band.ceiling,
                "occupancy": mode,
                "indoor_f": self._get_indoor_temp_f(),
                **_write_fields,
            }
            if _band.context == BAND_CONTEXT_ARRIVAL:
                _payload["arrival"] = True  # Issue #1981: comfort for somebody on their way, not a setback
            if _off_roles or _held_edges:
                _payload["sources_off"] = list(_off_roles)
                _payload["safety_hold"] = _held_edges
            if _full_roles:
                _payload["sources_full_off"] = _full_roles
            if _restart:
                _payload["restart"] = _restart
            if _bank_write is not None:
                _payload.update(
                    {
                        "tou_bank": True,
                        "target_f": _bank_write.target_f,
                        "hvac_mode": _bank_write.mode,
                        "note": "a time-of-use bank owns the setpoint; the band applies after it",
                    }
                )
            self._emit_event_callback("occupancy_setback", _payload)
        if _bank_write is not None and hvac_outcome_label(_bank_write.result) == "sent":
            self._away_setback_sent = True  # Issue #1425: the thermostat holds the away/vacation bank

    def _resolve_occupancy_home_fsm_state(self) -> HomeDecision:
        """Single dispatch point for handle_occupancy_home()'s occupancy FSM
        (Issue #744). Builds one ``HomeInputs`` snapshot from live engine/config
        state and returns the composed decision. Read-only — see
        ``_resolve_occupancy_away_vacation_fsm_state()``'s matching docstring.
        """
        c = self._current_classification
        indoor_temp = self._get_indoor_temp_f()
        comfort_f: float | None = None
        setback_f: float | None = None
        # Issue #1208: the family the arrival restore will write, from the armed band (not the "off" label of a
        # warm/mild day). ``handle_occupancy_home()`` has already set the occupancy to home, so this is the home band.
        family = self._comfort_restore_family(c) if c is not None else None
        if family in ("heat", "cool"):  # family is None without a classification
            comfort_f = (
                comfort_setting(self.config, "comfort_heat")
                if family == "heat"
                else comfort_setting(self.config, "comfort_cool")
            )
            setback_f = self.config["setback_heat"] if family == "heat" else self.config["setback_cool"]
        debounce_seconds = self.config.get(CONF_WELCOME_HOME_DEBOUNCE, DEFAULT_WELCOME_HOME_DEBOUNCE_SECONDS)
        since_notified: float | None = None
        if self._last_welcome_home_notified is not None:
            since_notified = seconds_since(self._last_welcome_home_notified, now=dt_util.now())
        inputs = HomeInputs(
            has_classification=c is not None,
            hvac_mode=family,
            indoor_temp_f=indoor_temp,
            comfort_f=comfort_f,
            setback_f=setback_f,
            debounce_seconds=float(debounce_seconds),
            seconds_since_last_notified=since_notified,
            restore_hold=self._occupancy_restore_hold_reason(),
        )
        return decide_home_dispatch(inputs)

    def _occupancy_restore_hold_reason(self) -> str | None:
        """Why arriving home must NOT restore comfort right now, or None (Issue #1050 / #1048 #18).

        Occupant: coming home during a manual thermostat change (even an unconfirmed one), a
        door/window pause or an open window used to force comfort anyway (and a pause flipped it
        back off at the next cycle). The restore now waits for the reason to clear.

        Priority: manual_override, override_confirm_pending, paused_by_door, open_sensor.
        Nat-vent/WHF ownership is NOT a hold (``decide_open_sensor_hold`` is False then) --
        arrival behaviour during nat-vent is unchanged. Deliberately NOT routed through
        ``decide_scheduled_band_gate``'s nat-vent deferral, and NOT through
        ``_sync_paused_by_door_with_live_sensors()`` (that pauses HVAC and pushes).
        Read-only.
        """
        if self._manual_override_active:
            return "manual_override"
        if self._override_confirm_pending:
            return "override_confirm_pending"
        if self._paused_by_door:
            return "paused_by_door"
        if decide_open_sensor_hold(
            natural_vent_active=self._natural_vent_active,
            whf_owns_hvac=self.fan_owner.owns_hvac(),
            any_sensor_settled_open=self._any_monitored_sensor_settled_open(),
        ):
            return "open_sensor"
        return None

    def occupancy_restore_hold_reason(self) -> str | None:
        """Chart/Status accessor: the reason a deferred arrival-home restore is STILL held, or None.

        Non-None only between a deferral (``occupancy_restore_deferred``) and the moment the
        reason clears or occupancy leaves home. Coordinator's target-band schedule reads this to
        keep the chart band consistent with what the engine is actually (not) commanding.
        Self-clearing: once the live hold reason is gone the pending marker is dropped.

        EVENT LOOP ONLY: it WRITES the pending marker and reads ``hass.states``. Never call it
        from an executor thread (``get_chart_data()``); the coordinator caches the answer once per
        cycle in ``occupancy.restore_held`` for that path.
        """
        if not self._occupancy_restore_deferred_pending:
            return None
        if self._occupancy_mode != OCCUPANCY_HOME:
            self._occupancy_restore_deferred_pending = False
            return None
        reason = self._occupancy_restore_hold_reason()
        if reason is None:
            self._occupancy_restore_deferred_pending = False
        return reason

    async def _apply_occupancy_home_decision(self, decision: HomeDecision) -> None:
        """Side-effecting shell for the occupancy FSM's home-authoritative branch
        (Issue #744). Byte-identical logging/event/HVAC-write/notify behavior to the
        legacy inline block in ``handle_occupancy_home()``, driven by ``decision``
        instead of re-deriving the branch inline. Called unconditionally — see
        ``handle_occupancy_home()``'s own call site.
        """
        if not decision.restore and decision.notify is HomeNotifyOutcome.NONE:
            return  # mirrors legacy's `if not c: return`

        # decide_home_dispatch() returns restore=False / notify NONE (returned above) when there is no classification.
        c = cast(DayClassification, self._current_classification)
        # Issue #1208: the family the restore writes (band-derived), for every log/event/notification below.
        family = self._comfort_restore_family(c)
        if decision.restore_deferred_reason is not None:
            # Issue #1050 (#1048 #18): the restore waits for the reason to clear. Issue #1425: the chart and Status
            # read the pending marker as "the thermostat is still on the away setback", so it is set only when a
            # setback was actually sent this away period (a door/window pause that skipped it left nothing to hold).
            self._occupancy_restore_deferred_pending = self._away_setback_sent
            if decision.restore_deferred_reason == "override_confirm_pending":
                self._deferred_while_pending = True  # Issue #1133 F-E
            _LOGGER.info(
                "Occupancy home — restore deferred: reason=%s mode=%s (resumes once the reason clears)",
                decision.restore_deferred_reason,
                family,
            )
            if self._emit_event_callback and not self._recent_duplicate(
                "occupancy_restore_deferred", (decision.restore_deferred_reason,), window_seconds=600
            ):
                self._emit_event_callback(
                    "occupancy_restore_deferred",
                    {
                        "mode": family,
                        "reason": decision.restore_deferred_reason,
                        "indoor_f": decision.indoor_temp_f,
                    },
                )
        if decision.restore:
            self._occupancy_restore_deferred_pending = False
            self._away_setback_sent = False
            _bank_write = await self._bank_takes_occupancy_write("home")
            if _bank_write is None:
                with self._mode_change_context("restore"):
                    await self._set_temperature_for_mode(
                        c, reason=_R("reason_occupancy_home_restore", family=family_w(family))
                    )
            # The comfort-edge selector may have written the OTHER family than the band's active edge (a mild day
            # next to its floor arms heat); report the family it actually armed.
            # Issue #1245: report what ``_set_temperature_for_mode()`` actually did -- the resolved band edge for the
            # family it wrote (sleep band, aggressive savings, TOU-expanded band), not the flat comfort setting -- and
            # say so when it wrote nothing (WHF session / blower hold) instead of claiming a restore.
            # ``outcome`` (Issue #1049 change 5 pattern): a restore CA decided and attempted stays a restore (the
            # occupant is home, CA is back in control), but a write that failed / was dry-run / was superseded is
            # rendered "NOT sent" instead of reading as a setpoint the thermostat received.
            _w = self._last_mode_write
            if self._emit_event_callback and _bank_write is not None:
                # Issue #1409: the change wrote the home bank, not the comfort band: record what was sent.
                self._emit_event_callback(
                    "occupancy_comfort_restored",
                    {
                        "mode": _bank_write.mode,
                        "target_f": _bank_write.target_f,
                        "indoor_f": decision.indoor_temp_f,
                        "outcome": hvac_outcome_label(_bank_write.result),
                        "tou_bank": True,
                        "note": "a time-of-use bank owns the setpoint; the comfort band applies after it",
                    },
                )
            elif self._emit_event_callback:
                if _w.held_reason is None and _w.target_f is not None:
                    self._emit_event_callback(
                        "occupancy_comfort_restored",
                        {
                            "mode": _w.family,
                            "target_f": _w.target_f,
                            "indoor_f": decision.indoor_temp_f,
                            "outcome": hvac_outcome_label(_w.result),
                        },
                    )
                elif not self._recent_duplicate(
                    "occupancy_comfort_restore_held", (_w.held_reason,), window_seconds=600
                ):
                    self._emit_event_callback(
                        "occupancy_comfort_restore_held",
                        {"mode": family, "reason": _w.held_reason, "indoor_f": decision.indoor_temp_f},
                    )

        if decision.notify is HomeNotifyOutcome.SUPPRESSED_NEAR_COMFORT:
            # Issue #1036: the value the decision used (non-None by construction on this
            # outcome) — a fresh read after the restore await could be None.
            indoor_temp = decision.indoor_temp_f
            comfort = (
                comfort_setting(self.config, "comfort_heat")
                if family == "heat"
                else comfort_setting(self.config, "comfort_cool")
            )
            setback = self.config["setback_heat"] if family == "heat" else self.config["setback_cool"]
            _LOGGER.info(
                "Welcome home notification suppressed — indoor %.1f°F already near comfort %.1f°F"
                " (dist_comfort=%.1f < dist_setback=%.1f)",
                indoor_temp,
                comfort,
                abs(indoor_temp - comfort),
                abs(indoor_temp - setback),
            )
            self._last_welcome_home_notified = dt_util.now()
            return

        if decision.notify is HomeNotifyOutcome.SUPPRESSED_DEBOUNCE:
            debounce_seconds = self.config.get(CONF_WELCOME_HOME_DEBOUNCE, DEFAULT_WELCOME_HOME_DEBOUNCE_SECONDS)
            elapsed = (
                seconds_since(self._last_welcome_home_notified, now=dt_util.now())
                if self._last_welcome_home_notified is not None
                else 0.0
            )
            _LOGGER.info(
                "Welcome home notification suppressed — debounce active (%.0fs elapsed, window=%ds)",
                elapsed,
                debounce_seconds,
            )
            return

        if decision.notify is HomeNotifyOutcome.SEND:
            self._last_welcome_home_notified = dt_util.now()
            if decision.restore_deferred_reason is not None:
                _msg = i18n.Msg(
                    "notify.welcome_home_hold",
                    hold=decision.restore_deferred_reason
                    if decision.restore_deferred_reason in _RESTORE_DEFERRED_REASONS
                    else "other",
                )
            elif decision.restore and self._last_mode_write.held_reason is not None:
                # Issue #1245: the restore wrote nothing (WHF session / blower hold) -- don't promise a restore.
                _msg = i18n.Msg("notify.welcome_home_ventilation")
            else:
                _msg = i18n.Msg("notify.welcome_home_restoring")
            # Issue #1826: with two or more zones the text names the zone (one zone: the text is unchanged).
            _zone = self.welcome_zone_name() if self.welcome_zone_name is not None else None
            if _zone:
                _msg = i18n.Msg("notify.welcome_home_zone", welcome=_msg, zone=_zone)
            await self._notify(
                _msg,
                "Climate Advisor",
                notification_type="occupancy_home",
                log_trigger=self.occupancy_trigger_entity,
            )

        # deliberately NEVER sets fan_owner.pre_fan_hvac_mode to a string value here — that's a
        # payload write owned by the real fan_owner.suppress_hvac() caller, not this
        # derivation (see docstring above for the full exclusion list and why it's safe)

    def _thermostat_mode_now(self) -> str:
        """The climate entity's current mode, or ``"unknown"`` (the nat-vent start rows' ``hvac_mode_before``)."""
        state = self.hass.states.get(self.climate_entity)
        return state.state if state else "unknown"

    async def _apply_nat_vent_hvac_state(self) -> ComfortModeWrite:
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
        fan_mode = self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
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
                if self.fan_owner.owns_hvac()
                else ComfortModeWrite(held_reason="fan_not_started")
            )

        if self._manual_change_protected():
            self._note_deferred_to_protected_change()
            _LOGGER.info(
                "_apply_nat_vent_hvac_state: thermostat left alone -- the occupant's manual change is protected "
                "override_active=%s confirm_pending=%s",
                self._manual_override_active,
                self._override_confirm_pending,
            )
            return ComfortModeWrite(held_reason="occupant_change")

        if not self._any_monitored_sensor_settled_open():
            # Issue #1225 (minor): nothing is open past its delay (every window shut, or one still inside its delay),
            # so there is no window to hold Off for -- leave the band to the normal path.
            _LOGGER.info(
                "_apply_nat_vent_hvac_state: no window open past its delay -- thermostat left to the normal path"
            )
            return ComfortModeWrite(held_reason="no_window_settled")

        state = self.hass.states.get(self.climate_entity)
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
            with self._mode_change_context("nat_vent"):
                _off_result = await self._set_hvac_mode(
                    "off", reason=_R("reason_blower_window_open", mode=mode_w(str(mode)))
                )
            # Issue #1307 (mirror of #1302): a FAILED / UNCONFIRMED Off is re-sent while this blower session is still
            # ventilating with a window open and the thermostat still reads an active mode.
            self._arm_open_window_off_retry(
                _off_result, reason=_R("reason_blower_window_open", mode=mode_w(str(mode))), session="blower"
            )
            _hold = ComfortModeWrite(result=_off_result, family="off")
        await self._advise_close_windows_if_too_warm()
        return _hold

    async def _advise_close_windows_if_too_warm(self) -> None:
        """Tell the occupant to close the windows when blower ventilation is not enough (Issue #1142 D7).

        The blower-mode replacement for AC assist: Climate Advisor will not heat or cool into an open window, so
        once the house is above the comfort ceiling while the blower ventilates, the only remedy is the
        occupant's. One push per ventilation session (re-armed when the session ends); no email.
        """
        if not self._natural_vent_active or self.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) != FAN_MODE_HVAC:
            return
        if self._close_windows_advised:
            return
        if close_windows_advice_deferred(self._occupancy_mode):
            # Issue #1225 item 2: while away the setpoint is the setback, not the occupied comfort ceiling, and
            # closing the windows only re-arms that setback -- "close the windows and it will cool the house" is
            # neither useful nor true. Not marked advised: the occupant may come home during the same session.
            # Issue #1692: ``_close_windows_advised`` is also set by the humid-air close notice (one push per session).
            return
        indoor = self._get_indoor_temp_f()
        comfort_cool = float(comfort_setting(self.config, "comfort_cool", DEFAULT_COMFORT_COOL))
        if indoor is None or indoor <= comfort_cool:
            return
        _now = dt_util.now()
        if close_windows_notice_refusal(self, "blower", _now) is not None:
            return  # Issue #1876 B-F4: the one close-the-windows gate (another kind went out within the hour)
        claim_close_windows_notice(self, "blower", _now)
        _LOGGER.info(
            "Close-windows advice: blower ventilation active but indoor %.1f°F > comfort ceiling %.1f°F "
            "-- the AC stays off with the windows open",
            indoor,
            comfort_cool,
        )
        await self._notify(
            i18n.Msg(
                "notify.close_windows",
                indoor=i18n.Temp(indoor, self._temp_unit, 1),
                limit=i18n.Temp(comfort_cool, self._temp_unit, 1),
            ),
            i18n.Msg("notify.title.close_windows"),
            notification_type="door_window_pause",
            email=False,
        )
        if self._emit_event_callback:
            self._emit_event_callback(
                "close_windows_advised",
                {"indoor": indoor, "comfort_cool": comfort_cool, "fan_device": _fan_device_label(self.config)},
            )

    async def _call_service_with_context(
        self,
        domain: str,
        service: str,
        data: dict[str, Any],
        *,
        kind: str,
        blocking: bool = False,
        context: Context | None = None,
        routed: bool = False,
    ) -> None:
        """Issue one CA command carrying a fresh, recorded HA Context (Issues #482, #1109).

        The one command-kind-agnostic sender. ``kind`` picks the recency set the context id is
        recorded in (``_COMMAND_CONTEXT_SETS``): ``"fan"`` for WHF fan/switch commands (read by
        the fan-entity provenance check, which gates override suppression), ``"climate"`` for
        thermostat commands (diagnostic only, Issue #1109 / D6 -- no decision reads it). The
        shut-down latch and the observe-only gate stay here, ahead of the recording, so no
        context is recorded for a command that is never sent (T7b/T7c enforce both). Exceptions
        from the service call propagate unchanged to the caller. ``routed`` marks a write the source
        router already planned (Issue #1546: an Off to a source not in use, or a copy to another
        source in use), so it is not routed again.
        """
        entity_id = data.get("entity_id")
        if _refuse_if_shut_down(self, f"call {domain}.{service} {entity_id}"):
            return  # before _record_command_context (Issue #1102)
        if self.dry_run is True:
            # Issue #1108 choke-point backstop (e.g. the WHF drift off-command): nothing sent, so
            # no context is recorded either.
            _LOGGER.info("[DRY RUN] Would call %s.%s %s role=%s", domain, service, entity_id, self.role)
            return
        # Issue #1546: a zone with a second thermostat routes the command (no-op for one thermostat).
        _routable = domain == "climate" and not routed
        _offs, _fanout = self._source_command_plan(service, data) if _routable else ([], [])
        for _off in _offs:  # the sources not in use go off first, so two sources never fight
            await self._send_source_extra("set_hvac_mode", _off, blocking=blocking)
        entity_id = data.get("entity_id")
        if self._refuse_full_off_start(domain, service, data):
            return
        _router = self.source_router if domain == "climate" else None
        if _router is not None and entity_id in _router.sources:
            _router.note_write(str(entity_id), dt_util.now())
            if isinstance(data.get("hvac_mode"), str):
                _router.note_sent(str(entity_id), str(data["hvac_mode"]), dt_util.now())
        cmd_context = context if context is not None else Context()
        self._record_command_context(kind, cmd_context.id)
        if kind == "climate" and service == "set_temperature":
            # Issue #1232: remembered BEFORE the call, so a fast echo is covered.
            self._remember_own_setpoint_write(data, cmd_context.id)
        self._observe_command(domain, service, data, kind)
        _LOGGER.debug(
            "Sending %s.%s entity=%s context_id=%s kind=%s role=%s",
            domain,
            service,
            entity_id,
            cmd_context.id,
            kind,
            self.role,
        )
        if blocking:
            await self.hass.services.async_call(domain, service, data, blocking=True, context=cmd_context)
        else:
            await self.hass.services.async_call(domain, service, data, context=cmd_context)
        for _svc, _data in _fanout:  # Both: the other sources in use get the same command
            await self._send_source_extra(_svc, _data, blocking=blocking)

    def _full_off_refuses_blower(self, entity: str, what: str) -> bool:
        """True when ``entity`` is completely off now, so its blower is not started for ``what`` (Issue #1985)."""
        if entity not in self.full_off_now():
            return False
        _LOGGER.info("%s not started: %s is completely off while nobody is home", what, entity)
        return True

    def _refuse_full_off_start(self, domain: str, service: str, data: dict[str, Any]) -> bool:
        """The last line for a thermostat set to completely off (Issue #1985): True (nothing is sent) for a command
        that would start it, a mode other than Off or a temperature. The paths above refuse earlier
        (``_refuse_capability_blocked``, the router's hold); this one catches whatever they do not. An Off and a fan
        command pass (the fan's starts are refused where they are decided, its stop must get through)."""
        if domain != "climate" or service not in ("set_hvac_mode", "set_temperature", "turn_on", "toggle"):
            return False
        if data.get("hvac_mode") == "off" or data.get("entity_id") not in self.full_off_now():
            return False
        _LOGGER.info(
            "Not sent: %s is off while nobody is home (climate.%s %s)",
            data.get("entity_id"),
            service,
            {k: v for k, v in data.items() if k != "entity_id"},
        )
        return True

    def _observe_command(self, domain: str, service: str, data: dict[str, Any], kind: str) -> None:
        """Tell the household-promise journal about a command that is about to be sent (Issue #1128).

        Synchronous, no I/O, wrapped so a journal fault can never block or abort a thermostat or
        fan command (graceful degradation).
        """
        observer = getattr(self, "_command_observer", None)
        if observer is None:
            return
        try:
            observer(domain, service, data, kind)
        except Exception:
            _LOGGER.debug("Command observer failed; command proceeds role=%s", self.role, exc_info=True)

    def _remember_own_setpoint_write(self, data: dict[str, Any], context_id: str | None) -> None:
        """Remember each setpoint attribute of one CA ``climate.set_temperature`` call (Issue #1232).

        ``data`` values are in the thermostat's own unit, exactly as sent. Bounded: writes past the echo
        window are dropped and only the newest ``SETPOINT_ECHO_MEMORY_MAX`` are kept, so several writes in
        flight are each recognised. Never raises: a malformed value just is not remembered.
        """
        entity_id = data.get("entity_id")
        if not isinstance(entity_id, str):
            return
        now = dt_util.now()
        new: list[OwnSetpointWrite] = []
        for attribute in ("temperature", "target_temp_low", "target_temp_high"):
            raw = data.get(attribute)
            if raw is None or isinstance(raw, bool):
                continue
            try:
                value = float(raw)
            except TypeError, ValueError:
                continue
            new.append(OwnSetpointWrite(entity_id, attribute, value, now, context_id))
        if not new:
            return
        self.forget_held_own_setpoint(entity_id)  # Issue #1397: held again once the thermostat shows this write
        # Issue #1862: the newest write is the one a late echo may answer (an older value is then the occupant's).
        unanswered = getattr(self, "_unanswered_own_setpoints", None)
        if isinstance(unanswered, dict):
            unanswered[entity_id] = tuple(new)
        try:
            kept = prune_own_writes(getattr(self, "_own_setpoint_writes", []), now)
            self._own_setpoint_writes = list(prune_own_writes([*kept, *new], now))
        except TypeError:  # naive/aware (or stubbed) clock mix: drop the old entries, never fail the command
            self._own_setpoint_writes = new

    def _setpoint_echo_wait_s(self, reported_f: float | None) -> float | None:
        """Seconds until the echo window of the last setpoint write ends while it is UNANSWERED, else None (judge now).

        Unanswered = the thermostat still reports the value it had before the write (``_pending_setpoint_before_f``,
        internal F) and the write (``_pending_setpoint_sent``, the thermostat's unit, as sent) is still outstanding in
        #1232's echo memory (``outstanding_own_write``). A thermostat that answered with a different value (clamped,
        refused, a program revert) is never waited for. Shared by the 10 s read-back verify (#1194 e F1) and the
        post-fan verifies (#1272); each checks its write sequence first, so "the last write" is the one it judges.
        Never raises: any bookkeeping problem means "judge now", as before.
        """
        sent_value = getattr(self, "_pending_setpoint_sent", None)
        before_f = getattr(self, "_pending_setpoint_before_f", None)
        if sent_value is None or reported_f is None or before_f is None or abs(reported_f - before_f) >= 0.1:
            return None
        writes = getattr(self, "_own_setpoint_writes", None)
        if not writes:
            return None
        config = getattr(self, "config", None)
        unit = config.get("temp_unit") if isinstance(config, dict) else None
        now = dt_util.now()
        state = self.hass.states.get(self.climate_entity)
        attrs = getattr(state, "attributes", None)
        raw_step = attrs.get("target_temp_step") if isinstance(attrs, dict) else None
        try:
            write = outstanding_own_write(
                writes,
                entity_id=self.climate_entity,
                attribute="temperature",
                value=float(sent_value),
                now=now,
                step=resolve_step(raw_step, unit),
            )
            if write is None:
                return None
            return echo_window_wait_s(write, now)
        except TypeError, ValueError:
            return None

    def _arm_post_fan_setpoint_verify(self, slot: str) -> None:
        """Re-assert the last commanded setpoint 30 s after a fan command if the thermostat does not show it.

        Ecobee may revert to its comfort program after a fan command. Shared by ``fan_owner.activate()`` (slot
        ``_fan_on_verify_cancel``) and ``fan_owner.deactivate()`` (``_fan_off_verify_cancel``), which carried
        byte-for-byte identical copies; the decision is ``setpoint_verify_decision.decide_setpoint_verify()``.

        Issue #1272: a slow cloud thermostat that has not answered the write yet (still the value it had before, the
        write still outstanding in #1232's echo memory) is not a revert -- re-sending the same setpoint would be a
        duplicate write. The verify then re-checks in its own slot when the echo window ends, re-running the whole
        decision (write sequence, the occupant's protected change), the same wait as the 10 s read-back verify.
        """
        verify_seq = self._write_seq
        expected_temp = self._pending_setpoint_single
        expected_mode = self._last_commanded_hvac_mode

        async def _verify() -> None:
            actual_temp = read_state_temp_f(self.hass.states.get(self.climate_entity), "temperature", self._temp_unit)
            outcome = decide_setpoint_verify(
                current_write_seq=self._write_seq,
                verify_write_seq=verify_seq,
                expected_temp=expected_temp,
                expected_mode=expected_mode,
                # Issue #1133: a PENDING change is the occupant's too -- do not reassert over it at 30 s.
                manual_override_active=self._manual_change_protected(),
                actual_temp=actual_temp,
            )
            if outcome is not SetpointVerifyOutcome.REASSERT:
                return
            wait_s = self._setpoint_echo_wait_s(actual_temp)
            if wait_s is not None:
                _LOGGER.info(
                    "Post-fan setpoint verify: thermostat %.1f°F not answered yet (expected %.1f°F) -- "
                    "re-checking in %.0fs (echo window)",
                    actual_temp,
                    expected_temp,
                    wait_s,
                )
                self._rearm_timer(slot, wait_s, _post_fan_verify_due)
                return
            _LOGGER.info(
                "Post-fan setpoint verify: thermostat %.1f°F != expected %.1f°F — re-asserting %s mode",
                actual_temp,
                expected_temp,
                expected_mode,
            )
            # Issue #1194 (a): re-assert the comfort TARGET (the single path re-applies the offset);
            # ``expected_temp`` is the commanded value and would be offset twice.
            # decide_setpoint_verify() returns REASSERT only when both expected values are set.
            await self._set_temperature(
                self._pending_setpoint_target
                if self._pending_setpoint_target is not None
                else cast(float, expected_temp),
                reason="post-fan-verify/repair",
                mode=cast(str, expected_mode),
            )

        @callback
        def _post_fan_verify_due(_now: Any) -> None:
            self.hass.async_create_task(_verify())

        self._rearm_timer(slot, 30.0, _post_fan_verify_due)

    def _settle_own_setpoint_write(self, context_id: str, *, sent: bool) -> None:
        """After the awaited call returns: forget a write that never reached the thermostat, else restart its window.

        The window runs from when the (blocking) call RETURNED, like ``_restamp_climate_command_times``: a slow
        cloud thermostat holds the call ~25 s and its echo follows after that (Issue #1049).
        """
        writes = getattr(self, "_own_setpoint_writes", None)
        if not writes:
            return
        if not sent:
            self._own_setpoint_writes = [w for w in writes if w.context_id != context_id]
            unanswered = getattr(self, "_unanswered_own_setpoints", None)
            if isinstance(unanswered, dict):  # Issue #1862: a write that never reached the thermostat will not echo
                for entity_id, pending in list(unanswered.items()):
                    if any(w.context_id == context_id for w in pending):
                        unanswered.pop(entity_id, None)
            return
        now = dt_util.now()
        self._own_setpoint_writes = [replace(w, written_at=now) if w.context_id == context_id else w for w in writes]

    def _hold_own_setpoint(self, entity_id: str, held: dict[str, float]) -> None:
        """The thermostat has shown the setpoint CA wrote (Issue #1397): hold it as the reference (thermostat unit)."""
        if held and isinstance(getattr(self, "_held_own_setpoints", None), dict):
            # One write may be echoed edge by edge (a band): merge, the send cleared the old one.
            self._held_own_setpoints.setdefault(entity_id, {}).update(held)

    def forget_held_own_setpoint(self, entity_id: str | None = None) -> None:
        """CA no longer holds this thermostat's setpoint (#1397): it sent a new one, or the occupant changed it."""
        held = getattr(self, "_held_own_setpoints", None)
        if isinstance(held, dict):
            held.pop(entity_id or self.climate_entity, None)

    def holds_own_setpoint(self, observed: dict[str, Any], *, event_context_user_id: str | None = None) -> bool:
        """True when this thermostat setpoint change is within 0.5 F of CA's last write to it (Issue #1397).

        The thermostat is holding Climate Advisor's setpoint (it reports 17.9 C for a written 18.0 C), not the
        occupant turning the dial. The one rule is ``own_write_echo.holds_own_setpoint``.
        """
        held_all = getattr(self, "_held_own_setpoints", None)
        held = held_all.get(self.climate_entity) if isinstance(held_all, dict) else None
        if not held:
            return False
        config = getattr(self, "config", None)
        unit = config.get("temp_unit") if isinstance(config, dict) else None
        holding = holds_own_setpoint(
            held=held,
            observed=observed,
            tolerance=hold_tolerance(unit),
            event_context_user_id=event_context_user_id if isinstance(event_context_user_id, str) else None,
        )
        if holding:
            _LOGGER.info(
                "Setpoint change within %.1f°F of Climate Advisor's own setpoint, not a manual change: "
                "observed=%s written=%s role=%s",
                SETPOINT_HOLD_TOLERANCE_F,
                observed,
                held,
                self.role,
            )
        return holding

    def recognise_own_setpoint_echo(
        self,
        observed: dict[str, Any],
        *,
        step: Any = None,
        event_context_id: str | None = None,
        event_context_parent_id: str | None = None,
        event_context_user_id: str | None = None,
        entity_id: str | None = None,
    ) -> bool:
        """True when this thermostat setpoint change is CA's own write coming back (Issues #1232, #1862).

        ``observed`` maps each CHANGED setpoint attribute to its new reported value; ``step`` is the
        thermostat's advertised ``target_temp_step`` (None -> a unit default); ``entity_id`` is the thermostat
        that reported it (default: this engine's; a zone's second thermostat passes its own, Issue #1546). Inside
        the 180 s window the rule is ``own_write_echo.decide_setpoint_echo`` (consumed from the memory). After it,
        the FIRST change the thermostat reports since CA's latest write is still CA's echo when it lands on that
        write's value (``decide_late_setpoint_echo``, Issue #1862: a throttled cloud thermostat shows a write ~4 min
        late). Anything else is left for the caller to evaluate as a possible occupant change, and ends the wait for
        the late echo (``unanswered_after_change``).
        """
        entity = entity_id if isinstance(entity_id, str) else self.climate_entity
        writes = getattr(self, "_own_setpoint_writes", None) or []
        unanswered_all = getattr(self, "_unanswered_own_setpoints", None)
        unanswered = unanswered_all.get(entity, ()) if isinstance(unanswered_all, dict) else ()
        if not writes and not unanswered:
            return False
        config = getattr(self, "config", None)
        unit = config.get("temp_unit") if isinstance(config, dict) else None
        now = dt_util.now()
        user_id = event_context_user_id if isinstance(event_context_user_id, str) else None
        tolerance = hold_tolerance(unit)
        resolved_step = resolve_step(step, unit)
        verdict = EchoVerdict(False, "no_memory")
        if writes:
            try:
                verdict = decide_setpoint_echo(
                    writes=writes,
                    entity_id=entity,
                    observed=observed,
                    now=now,
                    step=resolved_step,
                    event_context_id=event_context_id if isinstance(event_context_id, str) else None,
                    event_context_parent_id=(
                        event_context_parent_id if isinstance(event_context_parent_id, str) else None
                    ),
                    event_context_user_id=user_id,
                    hold_tolerance=tolerance,
                )
                # Cleared on echo arrival or window end (spec step 4).
                live = prune_own_writes(writes, now)
            except TypeError:  # naive/aware (or stubbed) clock mix: no memory, so evaluate as before
                verdict, live = EchoVerdict(False, "no_memory"), ()
            # Consumed (the echo's own writes) and superseded (older writes of the same attribute it moved past, D3).
            consumed = set(verdict.consumed) | set(verdict.superseded)
            self._own_setpoint_writes = [w for w in live if w not in consumed]
        late = EchoVerdict(False, "no_memory")
        if not verdict.recognised and unanswered:
            late = decide_late_setpoint_echo(
                unanswered=unanswered,
                observed=observed,
                step=resolved_step,
                event_context_user_id=user_id,
                hold_tolerance=tolerance,
            )
        recognised = verdict.recognised or late.recognised
        if unanswered and isinstance(unanswered_all, dict):
            remaining = unanswered_after_change(
                unanswered,
                observed=observed,
                recognised=recognised,
                step=resolved_step,
                hold_tolerance=tolerance,
                answered=verdict.consumed,
            )
            if remaining:
                unanswered_all[entity] = remaining
            else:
                unanswered_all.pop(entity, None)
        if verdict.recognised:
            # Issue #1397: the thermostat has shown CA's newest answered write; hold it as the reference.
            self._hold_own_setpoint(entity, {w.attribute: w.value for w in verdict.consumed})
            _LOGGER.info(
                "Setpoint change recognised as Climate Advisor's own write echoing back (%s): observed=%s "
                "age_s=%s role=%s",
                verdict.reason,
                observed,
                [round(seconds_since(w.written_at, now=now)) for w in verdict.consumed],
                self.role,
            )
        elif late.recognised:
            self._hold_own_setpoint(entity, {w.attribute: w.value for w in late.consumed})
            try:
                ages: list[int] | str = [round(seconds_since(w.written_at, now=now)) for w in late.consumed]
            except TypeError:
                ages = "unknown"
            _LOGGER.info(
                "Late echo of own setpoint: thermostat now shows Climate Advisor's latest write, after the %.0fs "
                "echo window -- not a manual change: observed=%s age_s=%s entity=%s role=%s",
                OWN_WRITE_ECHO_WINDOW_S,
                observed,
                ages,
                entity,
                self.role,
            )
        if recognised and entity == self.climate_entity:
            self._end_setpoint_rejection_on_echo(verdict.consumed or late.consumed)
        return recognised

    def _end_setpoint_rejection_on_echo(self, consumed: tuple[OwnSetpointWrite, ...]) -> None:
        """The thermostat has shown the write whose read-back logged ``setpoint_rejected`` (Issue #1862).

        It was slow, not refusing: end the rejection episode -- cancel the pending retry (or nudge) so it does not
        re-send over the value now shown, and reset the reject streak so a later rejection does not nudge at once.
        Only for the latest write (a newer write already superseded the retry) and only when the echo carries the
        value that write sent (a nudge's own echo is not the rejected write's).
        """
        rejected_seq = getattr(self, "_setpoint_rejected_seq", None)
        if rejected_seq is None or rejected_seq != getattr(self, "_write_seq", None):
            return
        try:
            sent = float(getattr(self, "_pending_setpoint_sent", None))  # type: ignore[arg-type]
        except TypeError, ValueError:
            return  # nothing known about the rejected write: leave the episode alone
        if not any(w.attribute == "temperature" and abs(float(w.value) - sent) < 1e-6 for w in consumed):
            return
        cancel = getattr(self, "_setpoint_retry_cancel", None)
        if cancel:
            cancel()
        self._setpoint_retry_cancel = None
        streak = self._setpoint_reject_streak
        self._setpoint_reject_streak = 0
        self._setpoint_rejected_seq = None
        _LOGGER.info(
            "Setpoint rejection ended: the thermostat now shows the commanded %.1f (%s mode) -- it was slow, not "
            "refusing; retry cancelled, reject streak %d -> 0 role=%s",
            sent,
            getattr(self, "_pending_setpoint_mode", None),
            streak,
            self.role,
        )

    def _record_command_context(self, kind: str, context_id: str) -> None:
        """Record a just-issued CA command context id in the ``kind`` recency set (Issues #561, #1109).

        Replaces a single last-write-wins ``_fan_command_context_id`` attribute, which
        could be overwritten by a second overlapping fan command before the first
        command's resulting state-changed event was evaluated against it — causing CA's
        own action to be misattributed as a manual override (the "whole-house fan
        manually turned on" message this issue's report disputed). Keeping a short-lived
        set instead means either command's context can still be matched, regardless of
        which one the coordinator's state-change listener happens to see first.
        """
        attr = _COMMAND_CONTEXT_SETS[kind]
        now = dt_util.now()
        cutoff = now - timedelta(seconds=30)
        try:
            recent = [(cid, ts) for cid, ts in getattr(self, attr, []) if ts >= cutoff]
        except TypeError:  # naive/aware (or stubbed) clock mix: drop the old entries, never fail the command
            recent = []
        recent.append((context_id, now))
        setattr(self, attr, recent)

    def command_context_matches(
        self, kind: str, event_context_id: str | None, event_context_parent_id: str | None
    ) -> bool:
        """True if either id matches a CA ``kind`` command issued in the last 30 s (Issues #561, #1109)."""
        if event_context_id is None and event_context_parent_id is None:
            return False
        cutoff = dt_util.now() - timedelta(seconds=30)
        return any(
            ts >= cutoff and context_id_matches(cid, event_context_id, event_context_parent_id)
            for cid, ts in getattr(self, _COMMAND_CONTEXT_SETS[kind], [])
        )

    def _fan_start_blind(self) -> bool:
        """True when Climate Advisor cannot read the indoor temperature, so it must not START a fan (Issue #1370, P5).

        The one definition behind ``fan_owner.activate()``'s start refusal. The promise stamps each command with the
        coordinator's ``readings.indoor_temp()``; both resolve through ``resolve_indoor_temp_f()``, so they cannot
        disagree.
        """
        return self._get_indoor_temp_f() is None

    # ------------------------------------------------------------------
    # Blind-fan safety (Issue #1037)
    # ------------------------------------------------------------------
    # Occupant experience: if the indoor temperature becomes unreadable overnight while a
    # ventilation fan is running, every indoor-dependent exit (comfort floor, away ceiling,
    # outdoor-rise) goes blind and the fan keeps pulling cold air in until the sensor
    # returns. The owner is told once, and a CA-owned nat-vent session is ended after
    # INDOOR_BLIND_FAN_STOP_S. Manual / RF-remote overrides are alert-only (revealed
    # preference); economizer fans are alert-only (known limit, #1042).
    # Known limit: this runs from the thermostatic backstop, which is armed only for
    # CA-activated fans — a manual/RF-timer fan with no CA session behind it has no
    # backstop, so it is not covered.

    def _indoor_blind_session_kind(self) -> str | None:
        """Which fan session (if any) is exposed to an indoor outage right now.

        ``"nat_vent"`` (CA-owned; will be stopped), ``"override"`` (manual/RF — alert only),
        ``"economizer"`` (alert only) or None. A min-runtime-only cycle is deliberately None:
        it is indoor-independent by design (desired_state.py), so an outage changes nothing
        about it and stopping it would break the configured circulation.
        """
        if self._natural_vent_active:
            return "override" if self.fan_owner.override_active else "nat_vent"
        if self.fan_owner.active:
            if self.fan_owner.override_active:
                return "override"
            if self.window_cooling.session_active:
                return "economizer"
        return None

    def _reset_indoor_blind_episode(self) -> None:
        """Clear every blind-episode field (episode ended or went stale).

        ``_indoor_blind_last_alert_push`` is deliberately NOT cleared: it is the push debounce
        clock and must survive episodes, or a flapping sensor would re-alert every cycle.
        """
        self._indoor_blind_since = None
        self._indoor_blind_last_seen = None
        self._indoor_blind_session = None
        self._indoor_blind_alerted = False
        self._indoor_blind_alert_pushed = False
        self._indoor_blind_stopped = False
        self._indoor_blind_stop_deferred_logged = False

    @property
    def indoor_blind_info(self) -> dict[str, Any] | None:
        """The one authoritative read of an active blind episode for display (Issue #1037).

        None unless an alerted episode is live with a fan session still running. ``stop_at`` is
        None for alert-only sessions (override/economizer). The coordinator's Fan-card suffix
        reads this directly rather than recomputing a deadline (Issues #625/#860/#677: one
        number, one owner).
        """
        since = self._indoor_blind_since
        last_seen = self._indoor_blind_last_seen
        if since is None or last_seen is None or not self._indoor_blind_alerted or self._indoor_blind_stopped:
            return None
        if self._indoor_blind_session_kind() is None:
            return None
        if seconds_since(last_seen, now=dt_util.now()) > INDOOR_BLIND_EPISODE_GAP_S:
            return None  # stale episode — nothing is evaluating it any more
        will_stop = self._indoor_blind_session == "nat_vent"
        return {
            "since": since,
            "session": self._indoor_blind_session,
            # Issue #1244: a true (UTC) instant, the same one indoor_blind_check() stops at (#1199 rule).
            "stop_at": instant_after(INDOOR_BLIND_FAN_STOP_S, now=since) if will_stop else None,
        }

    def _request_indoor_blind_refresh(self) -> None:
        """Refresh coordinator data so the Fan-card suffix reflects a blind-fan transition now
        instead of at the next 30-minute poll (the same reason _request_refresh_callback
        exists, Issue #290 Fix 1). Event emission stays at each call site, as elsewhere."""
        if self._request_refresh_callback:
            self._request_refresh_callback()

    def _notify_indoor_blind(self, title: str | i18n.Msg, message: str | i18n.Msg) -> None:
        """Fire-and-forget owner push (task, so a notify failure can never kill the backstop chain)."""

        async def _send() -> None:
            try:
                await self._notify(message, title, "indoor_blind_fan")
            except Exception:
                _LOGGER.warning("Blind-fan notification failed: title=%s", i18n.render_en(title), exc_info=True)

        self.hass.async_create_task(_send())

    def _push_indoor_blind_alert(self, title: str | i18n.Msg, message: str | i18n.Msg, *, force: bool = False) -> bool:
        """Send the episode's alert push unless one went out within INDOOR_BLIND_PUSH_DEBOUNCE_S.

        A flapping sensor would otherwise produce an alert + recovery pair every 5-10 minutes
        all night. The log line and Activity Log event are never debounced — only the push.
        ``force`` bypasses the debounce for a message whose content changed materially (a fan
        restarted after a stop, or Climate Advisor taking over a fan it had said it would not
        stop). The stop push is safety-critical and never goes through here.
        """
        now = dt_util.now()
        last = self._indoor_blind_last_alert_push
        if not force and last is not None and seconds_since(last, now=now) < INDOOR_BLIND_PUSH_DEBOUNCE_S:
            _LOGGER.info(
                "Blind-fan alert push suppressed: reason=debounce since_last_s=%.0f window_s=%.0f",
                seconds_since(last, now=now),
                INDOOR_BLIND_PUSH_DEBOUNCE_S,
            )
            return False
        self._indoor_blind_last_alert_push = now
        self._notify_indoor_blind(title, message)
        return True

    async def indoor_blind_check(self, indoor: float | None) -> None:
        """Time an indoor-temperature outage against a running fan session (Issue #1037).

        Called from ``fan_owner._thermo_backstop_task`` with the engine's own freshly-resolved indoor
        reading. ``indoor`` is taken once as a parameter and never re-read after an ``await``
        (Issue #1036). A non-None reading ends any episode (``note_indoor_available``).
        """
        if indoor is not None:
            self.note_indoor_available(indoor)
            return
        session = self._indoor_blind_session_kind()
        if session is None:
            return
        now = dt_util.now()
        last_seen = self._indoor_blind_last_seen
        previous_session = self._indoor_blind_session
        force_push = False
        if self._indoor_blind_stopped:
            # The owner was told "ventilation fan turned off" and a fan is running blind again
            # inside the same outage (e.g. the economizer, which fails open on indoor None —
            # #1042). Start a fresh, fully-alerted episode instead of staying silent.
            _LOGGER.warning("Fan running blind again after a blind stop: session=%s", session)
            self._reset_indoor_blind_episode()
            force_push = True
        elif (
            self._indoor_blind_since is None
            or last_seen is None
            or seconds_since(last_seen, now=now) > INDOOR_BLIND_EPISODE_GAP_S
        ):
            # No live episode, or the previous one was last evaluated too long ago to trust
            # (e.g. a stale "since" from before the fan stopped being backstopped).
            self._reset_indoor_blind_episode()
        elif previous_session is not None and previous_session != session and session == "nat_vent":
            # Climate Advisor now owns a fan it had told the owner it would NOT stop (a manual /
            # economizer session ended while the nat-vent session stayed): restart the deadline
            # from now and send a fresh alert, so the owner is never told "won't turn it off"
            # and then surprised by a stop with no warning.
            _LOGGER.info(
                "Blind-fan session handed to Climate Advisor: previous=%s session=%s restarting_deadline=true",
                previous_session,
                session,
            )
            self._indoor_blind_since = None
            self._indoor_blind_alerted = False
            self._indoor_blind_alert_pushed = False
            force_push = True
        # Never None here: the candidate is "blind", and it only equals the previous candidate when a ``since`` exists.
        since = cast(
            datetime,
            _resolve_candidate_since(
                candidate="blind",
                previous_candidate="blind" if self._indoor_blind_since is not None else None,
                previous_since=self._indoor_blind_since,
                now=now,
            ),
        )
        self._indoor_blind_since = since
        self._indoor_blind_last_seen = now
        self._indoor_blind_session = session
        will_stop = session == "nat_vent"
        stop_at = instant_after(INDOOR_BLIND_FAN_STOP_S, now=since)  # Issue #1244: a true instant (UTC)
        blind_s = seconds_since(since, now=now)

        if not self._indoor_blind_alerted:
            self._indoor_blind_alerted = True
            _LOGGER.warning(
                "Fan running blind: indoor temperature unavailable session=%s will_stop=%s stop_at=%s",
                session,
                will_stop,
                dt_util.as_local(stop_at).strftime("%H:%M") if will_stop else "none",
            )
            if self._emit_event_callback:
                self._emit_event_callback(
                    "fan_blind_started",
                    {
                        "session": session,
                        "will_stop": will_stop,
                        "stop_at": stop_at.isoformat() if will_stop else None,
                        "fan_device": _fan_device_label(self.config),
                    },
                )
            self._request_indoor_blind_refresh()
            outcome = "will_stop" if will_stop else ("override" if session == "override" else "other")
            self._indoor_blind_alert_pushed = self._push_indoor_blind_alert(
                i18n.Msg("notify.title.blind_alert"),
                i18n.Msg("notify.blind_alert", outcome=outcome, time=i18n.Time(dt_util.as_local(stop_at))),
                force=force_push,
            )
        else:
            _LOGGER.debug(
                "Fan still blind: session=%s blind_s=%.0f remaining_s=%s",
                session,
                blind_s,
                f"{max(0.0, INDOOR_BLIND_FAN_STOP_S - blind_s):.0f}" if will_stop else "n/a",
            )

        if not will_stop:
            return
        if not _is_transition_confirmed(
            candidate="blind",
            candidate_since=since,
            now=now,
            sustain_seconds=INDOOR_BLIND_FAN_STOP_S,
        ):
            return
        await self._indoor_blind_stop(blind_s)

    async def _indoor_blind_stop(self, blind_s: float) -> None:
        """End the CA-owned nat-vent session once the outage has lasted INDOOR_BLIND_FAN_STOP_S."""
        minutes = int(blind_s // 60)
        # No set_outdoor_exit_time: this exit is not outdoor-driven, so there is no flip-flop
        # against the instant reactivation gate to lock out, and nat-vent should be free to
        # resume the moment indoor reads again and conditions allow (registered as exempt in
        # tests/test_nat_vent_exit_lockout_coverage.py). Re-entry while still blind is
        # impossible: decide_nat_vent_gate fails closed on indoor None.
        result = await self._exit_nat_vent(
            reason=_R("reason_indoor_blind_stop_fan", minutes=minutes),
            event_type="fan_blind_stopped",
            event_payload={
                "session": "nat_vent",
                "minutes_blind": minutes,
                "fan_device": _fan_device_label(self.config),
                "fan_mode_change": _fan_transition_text(self.config, activating=False),
            },
        )
        if result is FanCommandResult.DRY_RUN:
            # Issue #1304: observe-only sent no stop -- the fan runs on and the session is kept; not "stopped".
            _log = _LOGGER.debug if self._indoor_blind_stop_deferred_logged else _LOGGER.info
            _log("[DRY RUN] Fan stop for the indoor blind timeout not sent (observe-only) — session kept")
            self._indoor_blind_stop_deferred_logged = True
            return
        if result in (FanCommandResult.RATE_LIMITED_NEW, FanCommandResult.RATE_LIMITED_DUP):
            # Session preserved by _end_nat_vent_session(); retried on the next backstop tick.
            _log = _LOGGER.debug if self._indoor_blind_stop_deferred_logged else _LOGGER.warning
            _log("Fan stop deferred: indoor blind timeout result=%s retry=next_tick", result.name)
            self._indoor_blind_stop_deferred_logged = True
            return
        self._indoor_blind_stopped = True
        _LOGGER.warning("Fan stopped: indoor blind timeout minutes_blind=%d result=%s", minutes, result.name)
        self._request_indoor_blind_refresh()  # clear the Fan-card suffix now (_exit_nat_vent emitted the event)
        self._notify_indoor_blind(
            i18n.Msg("notify.title.blind_stopped"),
            i18n.Msg("notify.blind_stopped", minutes=minutes),
        )

    def note_indoor_available(self, indoor: float) -> None:
        """Indoor reads again: end any blind episode and report recovery (Issue #1037).

        Synchronous and cheap (an early return when no episode is live) so the coordinator
        can call it on every temperature tick. After a blind stop the backstop is cancelled,
        so a coordinator-driven call (its 5-minute tick and its healthy-reading path) is the
        only thing that can notice the sensor returning — the #1033 funnel must not call into
        the engine. Mirrors ``indoor_blind_check``'s stale-episode guard: an episode nobody has
        evaluated for INDOOR_BLIND_EPISODE_GAP_S, or one the timeout already stopped, reports
        its duration as a lower bound from the last blind sighting, never "now".
        """
        since = self._indoor_blind_since
        if since is None:
            return
        now = dt_util.now()
        alerted = self._indoor_blind_alerted
        alert_pushed = self._indoor_blind_alert_pushed
        stopped = self._indoor_blind_stopped
        session = self._indoor_blind_session
        last_seen = self._indoor_blind_last_seen
        stale = last_seen is None or seconds_since(last_seen, now=now) > INDOOR_BLIND_EPISODE_GAP_S
        lower_bound = stopped or stale
        end = last_seen if lower_bound and last_seen is not None else now
        minutes = int(seconds_since(since, now=end) // 60)
        fan_running = self._indoor_blind_session_kind() is not None
        self._reset_indoor_blind_episode()
        if not alerted:
            return
        _LOGGER.info(
            "Fan blind episode ended: recovered minutes_blind=%d lower_bound=%s stopped=%s fan_running=%s "
            "session=%s indoor=%.1f",
            minutes,
            lower_bound,
            stopped,
            fan_running,
            session,
            indoor,
        )
        if self._emit_event_callback:
            self._emit_event_callback(
                "fan_blind_recovered",
                {
                    "session": session,
                    "minutes_blind": minutes,
                    "lower_bound": lower_bound,
                    "stopped": stopped,
                    "fan_running": fan_running,
                    "indoor_f": indoor,
                },
            )
        self._request_indoor_blind_refresh()
        if not alert_pushed:
            return  # the alert push was debounced, so its recovery push is too (no orphan "it's back")
        tail = "stopped" if stopped else ("running" if fan_running else "off")
        if lower_bound and minutes < 5:
            when = "short"
        elif lower_bound:
            when = "at_least"
        else:
            when = "about"
        self._notify_indoor_blind(
            i18n.Msg("notify.title.blind_recovered"),
            i18n.Msg("notify.blind_recovered", when=when, tail=tail, minutes=minutes),
        )

    def _get_indoor_temp_f(self) -> float | None:
        """Read indoor temperature in °F from the configured source.

        Delegates to the shared ``indoor_temp.resolve_indoor_temp_f()`` helper
        (Issue #796, Step 10) so this cannot drift out of sync with the
        coordinator's identically-shaped ``readings.indoor_temp()`` again — that
        drift previously meant this method's readings were never checked
        against the plausible-indoor-range guard the coordinator already had,
        and a non-numeric ``current_temperature`` on the climate_fallback path
        could raise uncaught instead of being treated as unavailable. Reads
        ``self.config``/``self.hass`` fresh on every call — no caching.
        """
        return resolve_indoor_temp_f(**self._indoor_resolver_kwargs())

    def sleep_comfort_temp_f(self) -> float | None:
        """The sleep-window comfort reading now (internal F, Issue #1876): the bedroom sensor when one is configured and
        counts tonight, else the main reading -- the same resolver the night decisions read, asked as if asleep, so the
        bedtime window advice can project the bedroom before the sleep window starts."""
        kwargs = self._indoor_resolver_kwargs()
        kwargs["in_sleep_window"] = True
        return resolve_indoor_temp_f(**kwargs)

    def _indoor_resolver_kwargs(self) -> dict[str, Any]:
        """The one set of arguments the indoor-temperature resolver is called with (Issue #1194).

        Shared by ``_get_indoor_temp_f()`` (value only) and ``steering._get_indoor_reading()`` (value + provenance) so
        the remote-sensor outer loop can never be reading a different sensor than the decisions are.
        """
        return indoor_resolver_kwargs(
            hass=self.hass,
            config=self.config,
            climate_entity=self.climate_entity,
            unit=self._temp_unit,
            in_sleep_window=_in_sleep_window(dt_util.now(), self.config),
            occupancy_mode=getattr(self, "_occupancy_mode", None),
            companion=self.indoor_companion,
            recal=self.indoor_recal,
        )

    def _recent_duplicate(
        self,
        key: str,
        signature: tuple[Any, ...],
        *,
        window_seconds: float | None = None,
    ) -> bool:
        """Shared decision-record dedup check (Issue #591 — generalizes Issue #444's pattern).

        Content-keyed: returns True (and does NOT update the record) only when the exact
        same ``signature`` was already the last one recorded for ``key`` — and, if
        ``window_seconds`` is given, only within that many seconds of the prior record. A
        signature change always updates the record and returns False, regardless of timing.
        ``window_seconds=None`` (the default) means permanent-until-changed: a repeated
        identical signature is suppressed no matter how much time has passed, which is the
        only shape immune to the recurring bug class this helper closes (Issue #96, #444,
        #584) — a function reachable from multiple independent trigger paths, where a fixed
        time window can be slipped past by an untraced trigger delay (confirmed in
        production: an 11-minute gap slipped past #444's original 10-minute window).

        This gates ONLY the caller's event/log emission — callers MUST perform any real
        HVAC/fan action unconditionally, before consulting this helper. See Issue #591/#590
        Finding C for the per-call-site audit confirming this holds for every current caller.

        getattr/dict-create-on-first-use: mirrors the pre-existing ``_last_comfort_band_*``
        defensive-read pattern — some tests construct ``AutomationEngine`` via
        ``object.__new__()`` and bypass ``__init__``.
        """
        now = dt_util.now()
        sigs: dict[str, tuple[Any, ...]] = getattr(self, "_dedup_signatures", None) or {}
        ats: dict[str, datetime] = getattr(self, "_dedup_timestamps", None) or {}
        self._dedup_signatures = sigs
        self._dedup_timestamps = ats

        last_signature = sigs.get(key)
        last_at = ats.get(key)
        if window_seconds is None:
            _within_window = True
        else:
            _within_window = (
                isinstance(last_at, datetime)
                and isinstance(now, datetime)
                and seconds_since(last_at, now=now) < window_seconds
            )
        is_duplicate = last_signature == signature and _within_window
        sigs[key] = signature
        ats[key] = now
        return is_duplicate

    def _fan_profile(self) -> FanProfile:
        """Issue #1556/#1566: what each of the live thermostat's fan modes does (see ``thermostat_profile.py``).

        The coordinator's learned profile when it attached its provider; otherwise the name guess for the live
        ``fan_modes`` list. Every fan_mode read and write in this engine passes it to ``fan_mode_resolver``.
        """
        provider: Callable[[], FanProfile] | None = getattr(self, "_fan_profile_provider", None)
        if provider is not None:
            return provider()
        hass = getattr(self, "hass", None)
        state = hass.states.get(self.climate_entity) if hass is not None else None
        return live_fan_profile(None, state)

    def _get_thermostat_capabilities(self) -> ThermostatCapabilities:
        """Read the configured thermostat's advertised capabilities (Issue #249).

        Reads ``hvac_modes`` and ``supported_features`` from the climate entity's state and
        delegates to :func:`parse_thermostat_capabilities`. If the entity is missing or
        unavailable, returns all-False capabilities so callers degrade gracefully to their
        current behavior rather than assuming a band-capable thermostat.
        """
        state = self.hass.states.get(self.climate_entity)
        if state is None:
            return parse_thermostat_capabilities(None, None)
        attrs = getattr(state, "attributes", None) or {}
        return parse_thermostat_capabilities(attrs.get("hvac_modes"), attrs.get("supported_features"))

    # ---- Issue #1699: zone capability (what this zone can do right now) ----------------------------------------

    def _zone_threshold_f(self, key: str) -> float | None:
        """One lockout threshold in internal °F, or None when not set / unreadable."""
        config = getattr(self, "config", None)
        raw = config.get(key) if isinstance(config, dict) else None
        if raw is None or isinstance(raw, bool):
            return None
        try:
            value = float(raw)
        except TypeError, ValueError:
            return None
        return value if math.isfinite(value) else None

    def _zone_lockout_thresholds_f(self) -> tuple[float | None, float | None]:
        """``(cool lockout, heat lockout)`` outdoor thresholds in °F (None = that lockout is off)."""
        return self._zone_threshold_f(CONF_COOL_LOCKOUT_OUTDOOR_TEMP), self._zone_threshold_f(
            CONF_HEAT_LOCKOUT_OUTDOOR_TEMP
        )

    def _zone_season(self) -> str:
        """The ``hvac_season`` option (Auto / Heat only / Cool only)."""
        config = getattr(self, "config", None)
        return zc.normalize_season(
            config.get(CONF_HVAC_SEASON, DEFAULT_HVAC_SEASON) if isinstance(config, dict) else None
        )

    def _zone_policy_reason(self, family: str) -> str | None:
        """Which policy takes ``family`` away right now (``season`` before ``outdoor_lockout``), or None."""
        if zc.season_locks(self._zone_season(), family):
            return zc.REASON_SEASON
        engaged = getattr(self, "_cool_lockout_engaged" if family == zc.FAMILY_COOL else "_heat_lockout_engaged", False)
        return zc.REASON_OUTDOOR_LOCKOUT if engaged else None

    def _equipment_families(self) -> tuple[bool, bool, ThermostatCapabilities]:
        """``(heat, cool, caps)`` from the thermostat's advertised modes (the equipment input).

        A thermostat that advertises neither (missing / unavailable entity, no ``hvac_modes``) is UNKNOWN, not
        "can do nothing": both families count as possible, so the policies still narrow it and every caller keeps
        its pre-#1699 behaviour (the same rule as the coordinator's band check).
        """
        caps = self._source_capabilities()  # Issue #1546: either source's heat / cool counts
        unknown = not (caps.supports_heat or caps.supports_cool)
        return (unknown or caps.supports_heat), (unknown or caps.supports_cool), caps

    def _zone_capability(
        self,
        *,
        floor: float | None = None,
        ceiling: float | None = None,
        indoor: float | None = None,
        day_type: str | None = None,
        decide: bool = False,
    ) -> zc.ZoneCapability:
        """The resolver's answer now (Issue #1699).

        The safety release is a recorded state per family (``_zone_safety_released``), with hysteresis
        (``zone_capability.next_safety_release``). Only the comfort-edge selector moves it (``decide=True``, from
        ``comfort_family_inputs``, with the band the selector decides on -- never a TOU or pre-cool bank target):
        it measures the house's depth past the locked side's edge against the day's settling tolerance
        (``comfort_deadband_for_day_type()``) and announces a change. Every other reader (the write backstop, the
        band write, banks, diagnostics) uses the recorded decision, so a write the selector released is never
        refused against a different band. A zone with no policy lock resolves from its equipment alone.
        """
        heat_eq, cool_eq, _caps = self._equipment_families()
        since = getattr(self, "_zone_policy_since", None) or {}
        recorded = getattr(self, "_zone_safety_released", None)
        if not isinstance(recorded, dict):
            recorded = self._zone_safety_released = {zc.FAMILY_HEAT: False, zc.FAMILY_COOL: False}
        heat_reason = self._zone_policy_reason(zc.FAMILY_HEAT)
        cool_reason = self._zone_policy_reason(zc.FAMILY_COOL)
        policy = (heat_reason is not None and heat_eq) or (cool_reason is not None and cool_eq)
        tolerance: float | None = None
        relock_allowed = True
        if decide and policy:
            c = getattr(self, "_current_classification", None)
            if (floor is None or ceiling is None) and c is not None:
                try:
                    band = self._resolved_comfort_band(c)
                    floor = band.floor if floor is None else floor
                    ceiling = band.ceiling if ceiling is None else ceiling
                except Exception:  # noqa: BLE001 - unknown band: the policy lock stays locked
                    pass
            if indoor is None:
                try:
                    indoor = self._get_indoor_temp_f()
                except Exception:  # noqa: BLE001 - unknown indoor: the policy lock stays locked
                    indoor = None
            if day_type is None and c is not None:
                day_type = getattr(c, "day_type", None)
            try:
                tolerance = self.heat_or_cool.comfort_deadband_for_day_type(
                    day_type if isinstance(day_type, str) else None
                )
            except Exception:  # noqa: BLE001 - unreadable tolerance: the policy lock stays locked
                tolerance = None
            relock_allowed = self._zone_relock_allowed()
        zone = zc.resolve_zone_capability(
            equipment_heat=heat_eq,
            equipment_cool=cool_eq,
            season=self._zone_season(),
            cool_lockout_engaged=bool(getattr(self, "_cool_lockout_engaged", False)),
            heat_lockout_engaged=bool(getattr(self, "_heat_lockout_engaged", False)),
            indoor_f=indoor if isinstance(indoor, (int, float)) else None,
            floor_f=floor if isinstance(floor, (int, float)) else None,
            ceiling_f=ceiling if isinstance(ceiling, (int, float)) else None,
            tolerance_f=tolerance,
            heat_since=since.get(zc.FAMILY_HEAT),
            cool_since=since.get(zc.FAMILY_COOL),
            heat_released_before=bool(recorded.get(zc.FAMILY_HEAT)) and heat_reason is not None,
            cool_released_before=bool(recorded.get(zc.FAMILY_COOL)) and cool_reason is not None,
            relock_allowed=relock_allowed,
            use_recorded_release=not decide,
            fireplace_cool_locked=bool(getattr(self, "_fireplace_lock", False)),
            away_off_families=self.full_off_families(),
        )
        if decide:
            self._announce_zone_safety(zone)
        return zone

    def _zone_relock_allowed(self) -> bool:
        """A released policy lock may lock again only once the mode-switch dwell allows a routine switch."""
        last = self.heat_or_cool.last_mode_change_time()
        if last is None:
            return True
        try:
            elapsed = seconds_since(last, now=dt_util.now())
        except TypeError:
            return True
        dwell = float(self.config.get(CONF_COMFORT_MODE_SWITCH_MIN_INTERVAL_S, COMFORT_MODE_SWITCH_MIN_INTERVAL_S))
        return elapsed >= dwell

    def _effective_capabilities(
        self,
        *,
        floor: float | None = None,
        ceiling: float | None = None,
        indoor: float | None = None,
        day_type: str | None = None,
        decide: bool = False,
    ) -> ThermostatCapabilities:
        """The thermostat's capabilities with what the zone cannot use now removed (Issue #1699).

        Every command path reads this, so a locked side behaves exactly like a heat-only or cool-only thermostat
        (the band modes heat_cool / auto go too while a policy lock is engaged). ``_get_thermostat_capabilities()``
        stays the EQUIPMENT input (diagnostics and the thermostat profile show it). An unknown thermostat with no
        policy lock is returned unchanged.
        """
        _heat_eq, _cool_eq, caps = self._equipment_families()
        zone = self._zone_capability(floor=floor, ceiling=ceiling, indoor=indoor, day_type=day_type, decide=decide)
        if not zone.policy_engaged or (zone.heat.available and zone.cool.available):
            return caps  # equipment alone: the thermostat's own advertised modes, unchanged (a heat-only "auto")
        return replace(
            caps,
            modes=zc.masked_modes(caps.modes, zone),
            supports_heat=zone.heat.available,
            supports_cool=zone.cool.available,
            supports_heat_cool=False,  # a band mode would let the thermostat run the unavailable side itself
            supports_dual_setpoint=False,
        )

    def _zone_mode_allowed(self, mode: str | None, **context: Any) -> bool:
        """May Climate Advisor command ``mode`` right now (heat / cool / a band mode; other modes always may)?"""
        if mode not in ("heat", "cool", *zc.BAND_MODES):
            return True
        return self._zone_capability(**context).mode_allowed(mode)

    def _zone_bank_allowed(self, family: str | None) -> bool:
        """May an optional bank (TOU pre-conditioning, overnight pre-cool) run ``family`` now (Issue #1699)?

        Off while a policy lock is engaged even during a safety release (a bank is savings, the selector defends
        the edge), and off where the equipment lacks the family.
        """
        if family not in (zc.FAMILY_HEAT, zc.FAMILY_COOL):
            return True
        if getattr(self, "_fireplace_lock", False):
            # Issue #1545: no pre-heat or pre-cool bank while a fireplace burns (#1892: with either hold option).
            return False
        _held = _engine_safety_hold(self)
        if _held is not None and (_held.heat if family == zc.FAMILY_HEAT else _held.cool):
            # Issue #1985: the edge is held at the safety limit (the house is already kept at it): no bank
            return False
        return self._zone_capability().bank_allowed(family)

    # ---- Issue #1545: the fireplace -----------------------------------------------------------------------------

    def set_fireplace_state(self, *, lock: bool, circulating: bool) -> None:
        """The coordinator's fireplace session, mirrored here: the lockout and Climate Advisor's blower circulation."""
        self._fireplace_lock = bool(lock)
        self._fireplace_circulating = bool(circulating)

    def fireplace_burning_with_someone_home(self) -> bool:
        """True while a fireplace burns and someone is home (Issue #1545): the band's ceiling widens to the Away
        ceiling (cooling waits), and, with the heat-hold option on (Issue #1892), heating is held at the Away floor.

        Away / Vacation: False (owner ruling 2026-11-13: the fire's band ends when everyone leaves); the setback applies
        as usual, and the cooling and fan lockouts stay on while the fire burns.
        """
        return bool(getattr(self, "_fireplace_lock", False)) and self._occupancy_mode not in (
            OCCUPANCY_AWAY,
            OCCUPANCY_VACATION,
        )

    def fireplace_heat_hold_enabled(self) -> bool:
        """The zone's "hold heating at Away while the fire burns" option (Issue #1892; off by default, existing zones
        included, owner decision 2026-12-11). Only a stored True turns it on; read live from the zone's config."""
        config = getattr(self, "config", None)
        if not isinstance(config, dict):
            return DEFAULT_FIREPLACE_HEAT_HOLD
        return config.get(CONF_FIREPLACE_HEAT_HOLD, DEFAULT_FIREPLACE_HEAT_HOLD) is True

    def fireplace_hold_active(self) -> bool:
        """True while the fire hold is in force: a fireplace burns, someone is home and the zone's heat-hold option is
        on (Issues #1545, #1892): heating is held at the Away range.

        Every hold surface reads this (Status, Next Action, the briefing, the chart, ``current_hold_payload``, the AI
        context, the heat-notice wording), as do the heating cap and the remote-offset gate. Option off: False, so
        heating follows the normal comfort range and none of them show a hold (cooling still waits, see
        ``fireplace_burning_with_someone_home``).
        """
        return self.fireplace_burning_with_someone_home() and self.fireplace_heat_hold_enabled()

    def _fireplace_band(self, band: ComfortBand, c: DayClassification | None) -> ComfortBand:
        """The band in force while a fireplace burns and someone is home (Issue #1545).

        Heat-hold option on (Issue #1892): the Away range, heating its active edge; the floor is the Away floor, or the
        band's own floor when that is already lower (a fire never makes Climate Advisor heat more). Option off: the
        band's own floor, active edge, reason and context, with only the ceiling widened to the Away ceiling (cooling
        waits while the fire burns). ``band`` unchanged when the fire does not apply.
        """
        if not self.fireplace_burning_with_someone_home():
            return band
        edges = self._fireplace_away_edges(c)
        if edges is None:
            return band
        floor, ceiling = edges
        if not self.fireplace_heat_hold_enabled():
            return band if ceiling <= band.ceiling else replace(band, ceiling=ceiling)
        return ComfortBand(
            floor=min(floor, band.floor),
            ceiling=max(ceiling, band.ceiling),
            active="floor",
            reason=_R("reason_fireplace_hold"),
            context=BAND_CONTEXT_AWAY,
        )

    def _fireplace_away_edges(self, c: DayClassification | None) -> tuple[float, float] | None:
        """The Away range (floor, ceiling) the fire hold uses (internal F); None when it cannot be read."""
        try:
            if c is not None:
                away = resolve_active_band(c, self.config, occupancy_mode=OCCUPANCY_AWAY, now=dt_util.now())
                return float(away.floor), float(away.ceiling)
            return (
                float(self.config.get("setback_heat", DEFAULT_SETBACK_HEAT)),
                float(self.config.get("setback_cool", DEFAULT_SETBACK_COOL)),
            )
        except Exception:  # noqa: BLE001 - an unreadable Away band keeps the band as it was
            _LOGGER.debug("fireplace hold band unavailable", exc_info=True)
            return None

    def _fireplace_heat_cap_f(self) -> float | None:
        """The highest heating target Climate Advisor may send to ANY thermostat while the fire hold applies (internal
        F): the Away floor (Issue #1545 x #1546, owner ruling 2026-11-13: the hold caps heating at Away on every source
        in use, a Both copy, a rejoin and a failover carry-over included). None when no hold applies."""
        if not self.fireplace_hold_active():
            return None
        edges = self._fireplace_away_edges(getattr(self, "_current_classification", None))
        return None if edges is None else edges[0]

    def _fireplace_hold_target_f(self) -> float | None:
        """The heating target the fire hold itself asks for (internal F): the floor of the band in force during the fire
        (``_fireplace_band``: the Away floor, or the band's own floor when that is lower, e.g. a sleep floor below the
        Away floor). A cap is a ceiling, not a target: a fire never makes Climate Advisor heat more. None: no hold."""
        cap = self._fireplace_heat_cap_f()
        if cap is None:
            return None
        c = getattr(self, "_current_classification", None)
        floor = (
            float(self._resolved_comfort_band(c).floor)
            if c is not None
            else float(comfort_setting(self.config, "comfort_heat", DEFAULT_COMFORT_HEAT))
        )
        return min(cap, floor)

    def _fireplace_capped_heat_f(self, target_f: float, mode: str | None) -> float:
        """``target_f`` held at the fire hold's cap for a heating write (unchanged otherwise)."""
        if mode != "heat":
            return target_f
        cap = self._fireplace_heat_cap_f()
        if cap is None or target_f <= cap:
            return target_f
        _LOGGER.info("Fireplace hold: heating target %s held at the Away floor %s", self._td(target_f), self._td(cap))
        return cap

    def fireplace_forced_air_thermostat(self) -> str | None:
        """The forced-air thermostat the fireplace circulation uses (``fan_owner.forced_air_thermostat``)."""
        return self.fan_owner.forced_air_thermostat()

    def _fan_profile_for(self, entity: str) -> FanProfile:
        """The fan profile for ``entity``: the learned one for the source in use, else the name guess for its live
        ``fan_modes`` (Issue #1546: the other source's evidence is not loaded while it is not in use)."""
        if entity == self.climate_entity:
            return self._fan_profile()
        return live_fan_profile(None, self.hass.states.get(entity))

    def _fireplace_blower_thermostat(self) -> str:
        """The thermostat the fireplace circulation commands (the forced-air one; the main thermostat when none)."""
        return self.fireplace_forced_air_thermostat() or self.main_climate_entity

    def _fireplace_circulation_owns_blower(self) -> bool:
        """True while Climate Advisor's fireplace circulation runs the blower in a zone whose blower is its fan."""
        return bool(getattr(self, "_fireplace_circulating", False)) and self.config.get(
            CONF_FAN_MODE, FAN_MODE_DISABLED
        ) in (FAN_MODE_HVAC, FAN_MODE_BOTH)

    def fireplace_blower_reads_off(self) -> bool | None:
        """Whether the thermostat's ``fan_mode`` already reads the value that leaves the blower idle (Issue #1545).

        None while the thermostat is missing or unavailable, or offers no such value (nothing to judge by yet).
        Issue #1546: the forced-air thermostat's blower, whichever source is in use.
        """
        cs = self.hass.states.get(self._fireplace_blower_thermostat())
        if cs is None or cs.state in ("unavailable", "unknown"):
            return None
        modes = list(cs.attributes.get("fan_modes") or [])
        off = resolve_fan_mode_command(modes, "off", profile=self._fan_profile())
        if off is None:
            return None
        return str(cs.attributes.get("fan_mode") or "") == off

    async def command_fireplace_circulation(self, on: bool, *, retry: bool = False) -> bool:
        """Turn the thermostat's blower on (``fan_mode`` on) or back off for the fireplace circulation (Issue #1545).

        A fan-only command on the forced-air thermostat, whatever the zone's fan mode: it recirculates indoor air and
        never touches the whole-house fan. Refused (False) when the thermostat offers no on value, or no value that
        leaves the blower idle (Climate Advisor could not turn it back off), and in observe-only mode. The command's
        echo is Climate Advisor's own (the fan command stamp), never an occupant's blower press. ``retry``: a pending
        blower-off sent again on a later step; observe-only logs its "[DRY RUN]" line once, when the off first fails.

        Issue #1546: sent to the forced-air thermostat alone (``fireplace_forced_air_thermostat``), whichever source is
        selected: never moved to the lead nor copied to the other source.
        """
        target = self._fireplace_blower_thermostat()
        if on and self._full_off_refuses_blower(target, "Fireplace circulation"):
            return False
        cs = self.hass.states.get(target)
        modes = list(cs.attributes.get("fan_modes") or []) if cs is not None else []
        profile = self._fan_profile()
        value = resolve_fan_mode_command(modes, "on" if on else "off", profile=profile)
        if value is None or (on and resolve_fan_mode_command(modes, "off", profile=profile) is None):
            _LOGGER.info(
                "Fireplace circulation not commanded: the thermostat offers no usable fan mode (fan_modes=%s, want=%s)",
                modes,
                "on" if on else "off",
            )
            return False
        if self.dry_run:
            if not retry:
                _LOGGER.info(
                    "[DRY RUN] Would set the blower to %s for the fireplace circulation role=%s", value, self.role
                )
            return False
        self.fan_owner.note_blower_command()
        await self._call_service_with_context(
            "climate", "set_fan_mode", {"entity_id": target, "fan_mode": value}, kind="climate", routed=True
        )
        _LOGGER.info("Fireplace circulation %s (fan_mode=%s) role=%s", "started" if on else "stopped", value, self.role)
        return True

    def zone_service(self) -> zc.ZoneService:
        """What the plan, briefing, promises and judges may count on now (Issue #1544, phase 2).

        Served = available and not policy-locked (the safety release is a backstop, never planned or promised), from
        the recorded resolver state. Every display surface reads this, never ``_get_thermostat_capabilities()``.
        """
        return zc.service_from(self._zone_capability())

    def _zone_unavailable_reason(self, mode: str, zone: zc.ZoneCapability) -> str:
        """The reason code a refused ``mode`` is logged with (a band mode names the first unavailable side)."""
        band_side = zone.heat if not zone.heat.available else zone.cool
        fam = band_side if mode in zc.BAND_MODES else zone.family(mode)
        return f"{fam.family}:{fam.reason}"

    def _refuse_capability_blocked(self, mode: str, reason: str) -> bool:
        """The write backstop (Issue #1699): True when ``mode`` is a family the zone cannot use right now.

        Refused quietly: one INFO line per (mode, reason) per 10 minutes, no event, no incident, no re-send; the
        caller returns ``HvacCommandResult.CAPABILITY_BLOCKED``. The occupant's own thermostat changes are never
        touched: this only limits what Climate Advisor itself commands.
        """
        if mode not in ("heat", "cool", *zc.BAND_MODES):
            return False
        zone = self._zone_capability()
        if zone.mode_allowed(mode):
            return False
        why = self._zone_unavailable_reason(mode, zone)
        _log = (
            _LOGGER.debug
            if self._recent_duplicate("zone_capability_write_refused", (mode, why), window_seconds=600)
            else _LOGGER.info
        )
        _log(
            "HVAC write refused — zone cannot use this mode now: mode=%s unavailable=%s zone=%s (%s)",
            mode,
            why,
            self.climate_entity,
            reason,
        )
        return True

    def _announce_zone_policy(self) -> bool:
        """Record each family's policy lock engaging or releasing (Issue #1699). True when any changed.

        One ``hvac_lockout_engaged`` / ``hvac_lockout_released`` Activity row per genuine change (with the reason,
        the outdoor reading and the threshold), deduplicated per the Dedup Contract; INFO log either way. A family the
        equipment cannot run anyway is tracked but not announced (the lock changes nothing there).
        """
        reported = getattr(self, "_zone_policy_reported", None)
        if not isinstance(reported, dict):
            reported = self._zone_policy_reported = {zc.FAMILY_HEAT: None, zc.FAMILY_COOL: None}
        since = getattr(self, "_zone_policy_since", None)
        if not isinstance(since, dict):
            since = self._zone_policy_since = {zc.FAMILY_HEAT: None, zc.FAMILY_COOL: None}
        heat_eq, cool_eq, _caps = self._equipment_families()
        cool_thr, heat_thr = self._zone_lockout_thresholds_f()
        outdoor = getattr(self, "_last_outdoor_temp", None)
        outdoor = outdoor if isinstance(outdoor, (int, float)) else None
        changed = False
        for family in zc.FAMILIES:
            reason = self._zone_policy_reason(family)
            previous = reported.get(family)
            if reason == previous:
                continue
            reported[family] = reason
            since[family] = dt_util.now()
            changed = True
            released = getattr(self, "_zone_safety_released", None)
            if isinstance(released, dict):
                released[family] = False  # a new (or ended) policy lock starts locked
            if not (heat_eq if family == zc.FAMILY_HEAT else cool_eq):
                continue
            engaged = reason is not None
            shown_reason = reason if engaged else previous
            threshold = (
                (cool_thr if family == zc.FAMILY_COOL else heat_thr)
                if shown_reason == zc.REASON_OUTDOOR_LOCKOUT
                else None
            )
            _LOGGER.info(
                "Zone capability: %s %s — reason=%s outdoor=%s threshold=%s season=%s zone=%s",
                family,
                "locked" if engaged else "available again",
                shown_reason,
                self._t(outdoor) if outdoor is not None else None,
                self._t(threshold) if threshold is not None else None,
                self._zone_season(),
                self.climate_entity,
            )
            payload = {
                "family": family,
                "reason": shown_reason,
                "outdoor_f": outdoor,
                "threshold_f": threshold,
                "season": self._zone_season(),
            }
            if not self._emit_event_callback:
                continue
            if engaged:
                if not self._recent_duplicate("hvac_lockout_engaged", (family, shown_reason), window_seconds=600):
                    self._emit_event_callback("hvac_lockout_engaged", payload)
            elif not self._recent_duplicate("hvac_lockout_released", (family, shown_reason), window_seconds=600):
                self._emit_event_callback("hvac_lockout_released", payload)
        return changed

    def _announce_zone_safety(self, zone: zc.ZoneCapability) -> None:
        """Record a policy lock stepping aside for the safety release, and locking again (Issue #1699).

        Same two Activity rows as the policy itself, with ``reason`` = the lock's reason and ``safety`` = True: one
        ``hvac_lockout_released`` when the house goes deeper past the locked side's edge than the tolerance, one
        ``hvac_lockout_engaged`` when it is back at the edge and locks again (``next_safety_release``). Called only from
        the selector path (``_zone_capability(decide=True)``), which also records the new state.
        """
        reported = getattr(self, "_zone_safety_released", None)
        if not isinstance(reported, dict):
            reported = self._zone_safety_released = {zc.FAMILY_HEAT: False, zc.FAMILY_COOL: False}
        for family in zc.FAMILIES:
            fam = zone.family(family)
            released = fam.safety_released
            if released == bool(reported.get(family)):
                continue
            reported[family] = released
            if not released and not fam.policy_locked:
                continue  # the lock itself ended (announced by _announce_zone_policy), nothing re-locked
            _LOGGER.info(
                "Zone capability: %s %s — safety release: depth past the edge=%s reason=%s zone=%s",
                family,
                "runs past the tolerance" if released else "locked again",
                self._td(fam.depth_f) if fam.depth_f is not None else None,
                fam.reason,
                self.climate_entity,
            )
            payload = {
                "family": family,
                "reason": fam.reason,
                "safety": True,
                "depth_f": None if fam.depth_f is None else round(fam.depth_f, 2),
                "outdoor_f": getattr(self, "_last_outdoor_temp", None),
            }
            if not self._emit_event_callback:
                continue
            if released:
                if not self._recent_duplicate(
                    "hvac_lockout_released", (family, fam.reason, "safety"), window_seconds=600
                ):
                    self._emit_event_callback("hvac_lockout_released", payload)
            elif not self._recent_duplicate("hvac_lockout_engaged", (family, fam.reason, "safety"), window_seconds=600):
                self._emit_event_callback("hvac_lockout_engaged", payload)

    def zone_capability_snapshot(self) -> dict[str, Any]:
        """Diagnostics / Status shape of the zone capability (Issue #1699): effective availability and reasons."""
        zone = self._zone_capability()
        cool_thr, heat_thr = self._zone_lockout_thresholds_f()
        return {
            "heat": zone.heat.as_dict(),
            "cool": zone.cool.as_dict(),
            "season": self._zone_season(),
            "cool_lockout_outdoor_f": cool_thr,
            "heat_lockout_outdoor_f": heat_thr,
            "cool_lockout_engaged": bool(getattr(self, "_cool_lockout_engaged", False)),
            "heat_lockout_engaged": bool(getattr(self, "_heat_lockout_engaged", False)),
            "outdoor_f": getattr(self, "_last_outdoor_temp", None),
        }

    def zone_lockout_status(self) -> CodedText | None:
        """The Status line while a policy lock is active (Issue #1699), e.g. "Cooling off: outdoor 3 °C (below 16 °C)".

        One line, the first locked family (cool, then heat); None when no policy lock is engaged. Rendered in the
        viewer's language from the status catalog, temperatures in the user's unit.
        """
        heat_eq, cool_eq, _caps = self._equipment_families()
        cool_thr, heat_thr = self._zone_lockout_thresholds_f()
        outdoor = getattr(self, "_last_outdoor_temp", None)
        unit = self._temp_unit
        for family, equipped, threshold in ((zc.FAMILY_COOL, cool_eq, cool_thr), (zc.FAMILY_HEAT, heat_eq, heat_thr)):
            reason = self._zone_policy_reason(family)
            if reason is None or not equipped:
                continue
            if reason == zc.REASON_SEASON:
                season_key = (
                    "status.zone_lockout.cool_season" if family == zc.FAMILY_COOL else "status.zone_lockout.heat_season"
                )
                return CodedText(f"{family}_season", i18n.Msg(season_key))
            if threshold is None or not isinstance(outdoor, (int, float)):
                continue  # not reachable: an outdoor lock engages only on a reading against a set threshold
            key = "status.zone_lockout.cool_outdoor" if family == zc.FAMILY_COOL else "status.zone_lockout.heat_outdoor"
            return CodedText(
                f"{family}_outdoor",
                i18n.Msg(
                    key,
                    outdoor=i18n.Temp(float(outdoor), unit, 0),
                    threshold=i18n.Temp(float(threshold), unit, 0),
                ),
            )
        return None

    def restore_state(self, state: dict[str, Any]) -> None:
        """Restore automation state from persisted data.

        Design decision: HA restart = clean slate for override, grace, pause, AND fan
        override state (Issue #327), WITH ONE NARROW EXCEPTION (Issue #1006, below).
        - Manual overrides and grace periods are user-interactive; restoring them would
          silently suppress CA automation without the user knowing the system restarted.
        - Pause state (_paused_by_door / _pre_pause_mode) is also cleared: the
          door/window state-change listener re-detects any open sensors quickly after
          startup (None → "on" transition), re-pausing after the configured debounce
          (default 5 min). A brief HVAC re-arm is preferable to sitting paused
          indefinitely if cloud weather/thermostat services are slow to reconnect
          (Issue #263/#306).
        - Fan override state (fan_owner.override_active / fan_owner.override_time) is NOW cleared
          on restart (Issue #327): restoring it with no grace-timer reschedule left the
          fan in indefinite limbo — both fan_owner.activate and fan_owner.deactivate skipped forever.
          Restart reclaims fan control; fan_owner.reconcile() then decides whether to
          adopt (nat-vent) or turn the fan off.
        - fan_owner.active / fan_owner.on_since / fan_owner.pre_fan_hvac_mode are still restored as hints
          for fan_owner.reconcile(); the coordinator's startup coalesce makes the
          final decision.
        - _natural_vent_active is NOT persisted and resets to False on restart; the
          reconcile step re-evaluates whether nat-vent conditions still hold.
        - Humid overcool (Issue #1694) is NOT persisted: the in-memory state is reset here, so the first write after
          the restart (the startup-coalesce plan) is the plain comfort target.

        Issue #1006 — narrow exception: a ``fan_off`` manual grace (the user physically turned
        the fan off) with meaningful remaining duration is re-armed after the clean-slate reset
        below, via ``fan_owner._maybe_restore_fan_off_grace()``. Confirmed live 2026-09-28: a restart landing
        ~4 minutes into a 3-hour fan-off grace silently discarded it, and 5 minutes later (the
        standard startup-coalescing window) nat-vent reactivated the fan with zero memory of the
        user's action. This follows the same narrow-exception precedent Issue #835/#843 already
        established in this method for other fields — NOT a reversal of the clean-slate policy.
        Scoped to `fan_off` only: it is the only grace trigger that never sets
        `_manual_override_active`/`fan_owner.override_active` (confirmed via `_GRACE_TRIGGERS_
        PROTECTING_OVERRIDE`), so restoring it cannot collide with
        `manual_changes.check_orphaned_grace()`, which force-cancels any `_grace_protects_override`
        grace with no override flag behind it, every update cycle, un-gated by startup coalescing.
        `fan_manual_override` is covered separately (Issue #1045): `fan_owner._stash_fan_manual_override_rearm()`
        records its persisted end time and the startup reconcile re-arms override + grace together.
        `dashboard_resume`/`override_confirmed` are deliberately NOT covered (Issue #1046, not planned)
        — see `fan_owner._maybe_restore_fan_off_grace()` docstring.
        """
        self.steering.reset_overcool()  # Issue #1694: never persisted; a restart starts with no overcool
        # _paused_by_door and _pre_pause_mode are intentionally NOT restored here.
        # __init__ already sets both to their clean defaults (False / None).
        # The door/window listener re-detects open sensors on startup.
        self.window_cooling.restore(state)
        self._last_action_time = state.get("last_action_time")
        self._last_action_reason = state.get("last_action_reason")
        self.fan_owner.restore(state)
        self.heat_or_cool.restore(state)
        self.radiator.restore_heating_runs(state.get("heating_runs"))
        # Issue #1066: commanded-mode change ring buffer (control-quality report) -- validated, capped.
        self._restore_comfort_mode_changes(state.get("comfort_mode_changes"))
        last_notified = state.get("last_welcome_home_notified")
        if last_notified:
            try:
                self._last_welcome_home_notified = datetime.fromisoformat(last_notified)
            except ValueError, TypeError:
                self._last_welcome_home_notified = None
        else:
            self._last_welcome_home_notified = None
        # Clean slate on restart: override, grace, and fan-override state are all cleared.
        # The user is back in front of a fresh system — carry-over would mean CA silently
        # blocks automation without any visible sign of an override.
        self._manual_override_active = False
        self._manual_override_mode = None
        self._manual_override_source = None
        self._manual_override_time = None
        self._override_confirm_time = None
        self._override_confirm_mode = None
        self._override_confirm_source = None
        self._grace_end_time = None
        self._grace_duration_seconds = None
        self._last_resume_source = None
        self._last_grace_trigger = None

        # Issue #680: route the 3 FSM-modeled flags (_override_confirm_pending /
        # _grace_active / _grace_protects_override) through
        # _resolve_override_grace_fsm_state() instead of assigning them directly. That
        # dispatcher is now (Issue #757 Phase 6 Step 3) unconditionally the single writer
        # of these 3 flags across every real override/grace call site — a direct
        # assignment here would be a second, ungoverned writer, bypassing it. Closest
        # semantic match is GRACE_TIMER_EXPIRED (grace ending with nothing left to
        # protect) — same reasoning manual_changes.check_orphaned_grace() already uses for
        # this event kind.
        # origin_state is passed explicitly (unlike most real call sites, which default to
        # a live read) because there is no real prior FSM-tracked transition to read here —
        # nothing survives a restart — so the origin modeled is the synthetic "nothing was
        # running" state restart itself guarantees, not whichever residual value these
        # fields happened to carry from __init__.
        #
        # transition((IDLE, NONE), GRACE_TIMER_EXPIRED) hits
        # _transition_from_no_grace()'s fallthrough ("unreachable_no_grace" — grace can't
        # expire with none active) and returns the origin state unchanged, i.e. (IDLE,
        # NONE) — which _apply_override_grace_fsm_state() writes back as
        # confirm_pending=False, grace_active=False, grace_protects_override=False. This
        # is the same clean-slate restart POLICY the legacy direct-assignment used to
        # produce — only the writer changed.
        from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind

        self._resolve_override_grace_fsm_state(
            kind=_OGFEventKind.GRACE_TIMER_EXPIRED,
            origin_state=(OverrideConfirmState.IDLE, GraceState.NONE),
        )
        _LOGGER.info(
            "Restored automation state: last_action=%s, fan_active=%s, fan_override=%s "
            "(override/grace/pause/fan-override state cleared — clean slate on restart per Issue #263/#327)",
            self._last_action_reason,
            self.fan_owner.active,
            self.fan_owner.override_active,
        )
        self.fan_owner.rearm_after_restart(state)  # Issues #1006 / #1045: the fan-off hold and the occupant's fan run
        # Issue #1872: the occupant's heat/cool change -- stashed for startup coalescing, not applied here.
        self._stash_manual_override_rearm(state)

    def _stash_manual_override_rearm(self, state: dict[str, Any]) -> None:
        """Remember a still-running persisted heat/cool override for startup coalescing (Issue #1872).

        Occupant view: with a window open, the occupant switched the heat on by hand (a protected change: Climate
        Advisor does not pause it for the window). A restart used to forget that (clean slate, #263/#327), so the
        window was treated as just opened and the house could be paused or vented while they were heating it.
        Like ``fan_owner._stash_fan_manual_override_rearm`` (#1045) this is a stash: the override is protected by an
        ``override_confirmed`` grace, so re-arming the grace alone would be cancelled by
        ``manual_changes.check_orphaned_grace()``. ``rearm_manual_override_after_restart()`` re-arms override AND grace
        together at the start of ``_do_startup_coalesce`` when a window is open, the thermostat still shows the
        saved mode and the grace has time left. A cool change takes the same path (owner: symmetric).
        """
        self._pending_manual_override_rearm = None
        mode = state.get("manual_override_mode")
        if mode not in ("heat", "cool"):
            return
        persisted = self._persisted_manual_grace(state, "override_confirmed")
        if persisted is None:
            return
        remaining_seconds, grace_end_time = persisted
        source = state.get("manual_override_source")
        when = state.get("manual_override_time")
        self._pending_manual_override_rearm = (
            mode,
            source if isinstance(source, str) else None,
            when if isinstance(when, str) else None,
            grace_end_time,
        )
        _LOGGER.info(
            "Manual override restore pending: mode=%s remaining=%.0fs ends=%s -- startup coalescing re-arms it"
            " if a door/window is open and the thermostat still shows %s",
            mode,
            remaining_seconds,
            grace_end_time,
            mode,
        )

    def rearm_manual_override_after_restart(self, *, window_open: bool) -> bool:
        """Re-arm the occupant's persisted heat/cool override at startup coalescing (Issue #1872). True if re-armed.

        Only when (a) a monitored door/window reads open (``window_open``: the coordinator's own open-sensor read),
        (b) the thermostat still shows the saved mode (the occupant did not change it during the outage) and (c) the
        grace still has time left. Otherwise the stash is dropped and the clean slate stands. Runs before the
        coalescing door/window decision, so that decision sees the protected change as it was before the restart.
        """
        pending = getattr(self, "_pending_manual_override_rearm", None)  # getattr: tests build engines via __new__
        self._pending_manual_override_rearm = None
        if pending is None:
            return False
        mode, source, when, grace_end = pending
        end_dt = _parse_iso_utc(grace_end)
        remaining = (end_dt - dt_util.now()).total_seconds() if end_dt is not None else 0.0
        live_state = self.hass.states.get(self.climate_entity)
        live_mode = str(getattr(live_state, "state", "") or "").lower()
        if not window_open or live_mode != mode or remaining <= 0:
            _LOGGER.info(
                "Manual override not restored after restart: window_open=%s thermostat=%s saved_mode=%s"
                " remaining=%.0fs -- clean slate",
                window_open,
                live_mode or "unknown",
                mode,
                remaining,
            )
            return False
        from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind

        # Review A6: the grace first. An override with no grace behind it would never expire (and the orphaned-grace
        # watchdog cannot see it), so the flags are set only when a grace really started (it does not when manual
        # grace is off or the engine is shutting down).
        started = self._start_grace_period_action("manual", trigger="override_confirmed", duration_override=remaining)
        if not started:
            _LOGGER.info(
                "Manual override not restored after restart: no grace could start (manual grace off or shutting down)"
                " mode=%s -- clean slate",
                mode,
            )
            return False
        self._manual_override_active = True
        self._manual_override_mode = mode
        self._manual_override_source = source
        self._manual_override_time = when or dt_util.now().isoformat()
        self._resolve_override_grace_fsm_state(kind=_OGFEventKind.OVERRIDE_RESTORED)
        _LOGGER.info(
            "Manual override restored after restart: mode=%s source=%s remaining=%.0fs"
            " (a door/window is open and the thermostat still shows %s)",
            mode,
            source or "unknown",
            remaining,
            mode,
        )
        return True

    @staticmethod
    def _persisted_manual_grace(state: dict[str, Any], trigger: str) -> tuple[float, str] | None:
        """Return ``(remaining_seconds, grace_end_time)`` for a persisted manual grace, else None.

        Shared by every restart-survival path (Issue #1006 ``fan_off``, Issue #1045
        ``fan_manual_override``) so "is this persisted grace manual, of this trigger, and
        still in the future" is decided in exactly one place. None when the persisted grace
        is not manual-sourced, has a different trigger, has no/unparseable end time, or
        already elapsed while HA was down (normal clean slate applies).
        """
        if state.get("last_resume_source") != "manual" or state.get("last_grace_trigger") != trigger:
            return None
        grace_end_time = state.get("grace_end_time")
        if not grace_end_time:
            return None
        try:
            end_dt = datetime.fromisoformat(grace_end_time)
        except TypeError, ValueError:
            return None
        remaining_seconds = (end_dt - dt_util.now()).total_seconds()
        if remaining_seconds <= 0:
            return None
        return remaining_seconds, grace_end_time

    def get_serializable_state(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of the engine's internal state.

        Override state is cleared on restore (clean-slate policy, Issue #282/#263/#327), with one narrow exception
        (Issue #1872): the confirmed override's mode/source/time are saved while it is active, and read back only to
        re-arm an occupant's heat/cool change at startup coalescing while a window is open
        (``_stash_manual_override_rearm`` / ``rearm_manual_override_after_restart``).

        Issue #1006: grace timing fields (``grace_end_time``/``grace_duration_seconds``/
        ``last_grace_trigger``/``last_resume_source``) ARE now serialized — narrow exception to
        the clean-slate policy, following the exact precedent already set by Issue #835
        (``last_hvac_heating_active``/``last_hvac_cooling_active``) and Issue #843
        (``last_fan_active``/``last_natvent_active``) elsewhere in this class: fields restored
        because forgetting them caused a real production bug. ``restore_state()`` only ACTS on
        these fields for the narrow ``fan_off`` trigger (see its docstring) — persisting them
        unconditionally here is cheap and lets `restore_state()` own the gating logic.
        """
        return {
            "paused_by_door": self._paused_by_door,
            "pre_pause_mode": self._pre_pause_mode,
            "dry_run": self.dry_run,
            **self.window_cooling.to_state(),
            "last_action_time": self._last_action_time,
            "last_action_reason": self._last_action_reason,
            **self.fan_owner.to_state(),
            # Issue #1006: narrow cross-restart exception for fan_off grace — see docstring.
            "grace_end_time": self._grace_end_time,
            "grace_duration_seconds": self._grace_duration_seconds,
            "last_grace_trigger": self._last_grace_trigger,
            "last_resume_source": self._last_resume_source,
            # The comfort side's stamps and holds: NOT clean-slate, restored on restart (see restore_state()).
            **self.heat_or_cool.to_state(),
            # Issue #1872: NOT clean-slate -- the heating runs of the last hours (the nat-vent start guard reads them).
            "heating_runs": self.radiator.saved_heating_runs(),
            # Issue #1872: the occupant's confirmed heat/cool change, read back only to re-arm it at startup
            # coalescing while a window is open (restore_state() keeps the clean slate otherwise).
            "manual_override_mode": self._manual_override_mode if self._manual_override_active else None,
            "manual_override_source": self._manual_override_source if self._manual_override_active else None,
            "manual_override_time": self._manual_override_time if self._manual_override_active else None,
            # Issue #1066: capped ring buffer, restored (validated) on restart.
            "comfort_mode_changes": self.comfort_mode_changes,
            "last_welcome_home_notified": (
                self._last_welcome_home_notified.isoformat() if self._last_welcome_home_notified else None
            ),
            "current_classification": (
                {
                    "day_type": self._current_classification.day_type,
                    "hvac_mode": self._current_classification.hvac_mode,
                    "trend_direction": self._current_classification.trend_direction,
                }
                if self._current_classification
                else None
            ),
        }

    def cleanup(self) -> None:
        """Remove all active listeners and cancel pending timers.

        Issue #1102: also latches the engine (``_shut_down``). The coordinator sets the
        latch earlier, before its awaited saves; setting it here too makes cleanup() a
        terminal state for any caller, including tests that call it directly.
        """
        self._shut_down = True
        self._cancel_grace_timers()
        self.fan_owner.cleanup()
        self.whf_safety.cancel_timers()  # Issue #1144
        if self._revisit_cancel:
            self._revisit_cancel()
            self._revisit_cancel = None
        if self._override_confirm_cancel:
            self._override_confirm_cancel()
            self._override_confirm_cancel = None
        # Issue #729: found during the reload-based-promotion redesign — these 3 were
        # scheduled via async_call_later() but never tracked/cancelled anywhere, so a
        # config-entry reload (or any other cleanup()) left them running against a
        # stale engine instance. _setpoint_retry_cancel's chain notably includes a
        # real _set_temperature() call up to 15 minutes out.
        if self._setpoint_retry_cancel:
            self._setpoint_retry_cancel()
            self._setpoint_retry_cancel = None
        self.steering.stop()  # Issue #1694
        if self._mode_align_recheck_cancel:
            self._mode_align_recheck_cancel()
            self._mode_align_recheck_cancel = None
        if self._fan_on_verify_cancel:
            self._fan_on_verify_cancel()
            self._fan_on_verify_cancel = None
        if self._nat_vent_closed_exit_retry_cancel:  # Issue #1195
            self._nat_vent_closed_exit_retry_cancel()
            self._nat_vent_closed_exit_retry_cancel = None
        if self._open_window_off_retry_cancel:  # Issue #1302
            self._open_window_off_retry_cancel()
            self._open_window_off_retry_cancel = None
        self._end_pending_restore()  # Issue #1308
        if self._fan_off_verify_cancel:
            self._fan_off_verify_cancel()
            self._fan_off_verify_cancel = None
        for unsub in self._active_listeners:
            unsub()
        self._active_listeners.clear()
