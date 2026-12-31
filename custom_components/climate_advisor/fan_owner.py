"""The fan of one zone: who runs it, the one place that starts and stops it, and what the device really does.

The only module that writes whether Climate Advisor or the occupant has the fan. It reaches the zone only through its
host. Blower test minutes count here too, because the hourly minimum is the fan's.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, cast

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from . import i18n
from .code_words import mode_w
from .comfort_periods import comfort_setting
from .const import (
    CONF_FAN_ENTITY,
    CONF_FAN_MIN_RUNTIME_PER_HOUR,
    CONF_FAN_MODE,
    CONF_HEATING_SYSTEM,
    CONF_HVAC_FAN_RESTRICT_MODE,
    CONF_NAT_VENT_HYSTERESIS_F,
    CONF_SECOND_HEATING_SYSTEM,
    CONF_SLEEP_HEAT,
    DEFAULT_COMFORT_HEAT,
    DEFAULT_FAN_MIN_RUNTIME_PER_HOUR,
    DEFAULT_HEATING_SYSTEM,
    DEFAULT_HVAC_FAN_RESTRICT_MODE,
    FAN_MIN_TOGGLE_INTERVAL_S,
    FAN_MODE_BOTH,
    FAN_MODE_DISABLED,
    FAN_MODE_HVAC,
    FAN_MODE_WHOLE_HOUSE,
    HEATING_SYSTEM_FORCED_AIR,
    HVAC_FAN_RESTRICT_BOTH,
    HVAC_FAN_RESTRICT_COOL,
    HVAC_FAN_RESTRICT_HEAT,
    NAT_VENT_HYSTERESIS_F,
    TIMER_BOUNDARY_SETTLE_SECONDS,
)
from .desired_state import (
    FanCycleOutcome,
)
from .hvac_command_result import HvacCommandResult
from .record_text import _R, _nest
from .schedule_times import _in_sleep_window

if TYPE_CHECKING:
    from .automation import AutomationEngine
    from .fan_fsm import FanFsmEventKind, FanFsmInputs, FanTransition
    from .nat_vent_fsm import NatVentFsmInputs
    from .override_grace_fsm import OverrideGraceFsmEventKind
    from .whf_safety_enforcer import WhfSafetyEnforcer
    from .window_cooling import WindowCooling

from .engine_inputs import (
    EngineFacts,
)
from .engine_part import EngineHost, EnginePart
from .fan_drift_reconciliation import FanDriftInputs, FanDriftOutcome, decide_fan_drift_reconciliation
from .fan_lifecycle import (
    FanCyclingState,
    FanLifecycleInputs,
    FanLifecycleState,
    FanOverrideState,
    FanPhysicalState,
    WhfHvacOwnership,
    derive_fan_lifecycle_state,
)
from .fan_mode_resolver import (
    fan_control_enabled,
    is_thermostat_fan_physically_active,
    is_thermostat_schedule_signal,
    resolve_fan_mode_command,
)
from .fan_status import fan_entity_on
from .fan_toggle_rate_limit import (
    FanToggleRateLimitOutcome,
    deferral_record_is_stale,
)
from .humidity_facts import (
    HVAC_FAN_RESTRICT_DP_RELEASE_F,
    fmt_dp_log,
    hvac_fan_restrict_humid_from_facts,
)
from .lifecycle_events import LifecycleEventType
from .nat_vent_lifecycle import (
    NatVentLifecycleState,
)
from .record_text import MsgText, msg_text
from .source_router import (
    MODE_OFF,
    SourceRouter,
)
from .temperature import (
    next_fallback_episode,
)
from .thermostat_profile import FanProfile
from .time_utils import instant_after, seconds_since
from .whf_safety_decision import (
    WHF_ACTIVE_HVAC_MODES,
    WHF_OCCUPANT_PRESS_PENDING_S,
    WHF_START_CONVERGE_WINDOW_S,
    WHF_STOP_CONVERGE_WINDOW_S,
)

_LOGGER = logging.getLogger(__name__)

# Issue #1144: seconds between min-runtime cycle retries while the house is sealed (WHF-only installs).
WHF_SEALED_CYCLE_RETRY_S = 300


@dataclass(frozen=True)
class HvacFanRestriction:
    """One ``hvac_fan_restrict_mode`` verdict (Issue #835; humid clause Issue #1693).

    ``reason`` set = the blower start is refused (the log text). ``dry_lifted`` = the 'heat' restriction's "cooled
    within the last 2h" clause would have refused it, but the house is dry (indoor dew point below the restrict
    latch), so it may run; ``indoor_dew_point_f`` is the dew point judged (None = unknown or not asked).
    """

    reason: str | None
    dry_lifted: bool = False
    indoor_dew_point_f: float | None = None


class FanCommandResult(Enum):
    """Outcome of an `fan_owner.activate()`/`fan_owner.deactivate()` call (Issue #649).

    Every early-return guard inside those two functions previously returned bare
    `None`, giving callers no way to tell "a real command was issued" apart from any
    of the several no-op reasons. That distinction matters once a command can be
    silently deferred by the Issue #641 rate limiter for up to 5 minutes: callers that
    build their own Activity Report event (the nat-vent exit branches) need it to avoid
    reporting a state transition that hasn't happened yet.
    """

    EXECUTED = "executed"
    ALREADY_IN_STATE = "already_in_state"
    RATE_LIMITED_NEW = "rate_limited_new"
    RATE_LIMITED_DUP = "rate_limited_dup"
    OVERRIDDEN = "overridden"
    DISABLED = "disabled"
    SUPPRESSED = "suppressed"  # Issue #835: hvac_fan_restrict_mode blocked activation
    # Issue #1304 (owner decision 2026-11-03, "no paper sessions"): automation is switched off (observe-only), so
    # nothing was sent and the fan is exactly where it was. Callers treat it as "nothing happened": no nat-vent /
    # economizer / min-runtime session starts or ends, no session or escalation Activity row (mirror of
    # ``HvacCommandResult.DRY_RUN``, #1293/#1295/#1301). Before, dry-run reported EXECUTED.
    DRY_RUN = "dry_run"
    # Issue #1876: a night nat-vent session started IDLE -- no fan command was sent on purpose (the bedroom is below
    # the cycling on-point); the session is recorded and the in-session cycling rule switches the fan on at the
    # on-point. Never returned by ``fan_owner.activate()`` itself, only by ``natural_vent.start_nat_vent_fan()``.
    SESSION_IDLE = "session_idle"


# Issue #1205 (C-b): the fan_owner.activate() results meaning "the fan-ON command was refused, no start happened". The
# min-runtime cycle sets its "running" flag only when the start applied (EXECUTED, ALREADY_IN_STATE and the
# rate-limiter's deferred results all count as applied).
_FAN_START_NOT_APPLIED_RESULTS = frozenset(
    {FanCommandResult.DISABLED, FanCommandResult.OVERRIDDEN, FanCommandResult.SUPPRESSED, FanCommandResult.DRY_RUN}
)

_MIN_RUNTIME_REFUSED_RETRY_S = 3600.0

# Issue #1587 step 4: a min-runtime run shortened by blower test minutes still runs at least the fan toggle floor
# (desired_state._FAN_MIN_TOGGLE_INTERVAL_S), so its own off-command is never rate-limited away.
_MIN_RUNTIME_MIN_ON_S = 300.0

# Natural-expiry clears already have their own Activity Log row (grace_expired / override_adopted),
# so fan_owner.clear_fan_override() stays silent for them (Issue #1029).
_FAN_CLEAR_SILENT_REASONS: frozenset[str] = frozenset({"grace_expired", "adopted_matching_decision"})


def _override_event_source(reason: str) -> str:
    """Actor label for an intentional override/grace ending (Issue #1029).

    ``"manual"`` when the occupant asked for it (``user_cancel*`` reasons), else
    ``"automation"`` (bedtime, morning wake-up, superseded, ...). Used as the explicit
    ``source`` payload key so the Activity Report does not attribute an automation-initiated
    clear to the occupant.
    """
    return "manual" if reason.startswith("user_cancel") else "automation"


def _fan_device_label(config: dict) -> str:
    """Return a human-readable device label for the active fan type."""
    mode = config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
    if mode == FAN_MODE_WHOLE_HOUSE:
        return "whf"
    if mode == FAN_MODE_HVAC:
        return "hvac_fan"
    if mode == FAN_MODE_BOTH:
        return "both"
    return "none"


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


def _fan_archetype_requires_open_sensor(fan_mode: str) -> bool:
    """Return whether this fan archetype's only legitimate reason to run is nat-vent.

    True for FAN_MODE_WHOLE_HOUSE/FAN_MODE_BOTH: a whole-house exhaust fan pulls
    outside air in, so it needs an open monitored sensor to make physical sense —
    running it against a sealed building has no cooling benefit and can
    depressurize the home (Issue #561/#134).

    False for FAN_MODE_HVAC: the thermostat's own blower circulates indoor air only,
    has no separate physical-exterior-airflow requirement, and can legitimately run
    for reasons unrelated to nat-vent eligibility (e.g. fan_min_runtime_per_hour's
    circulation scheduler, or the thermostat's own blower during an active
    heat/cool cycle) — Issue #984.

    Shared by natural_vent.nat_vent_temperature_check() (automation.py, Issue #561/#134's
    original site) and fan_owner._reconcile_locked()'s unwarranted-fan branch
    (Issue #984) so the archetype grouping is defined once, not reimplemented per
    call site.
    """
    return fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH)


class FanOwnerHost(EngineHost):
    """What the fan may ask of the engine besides."""

    def adopt_nat_vent_session(self) -> None:
        self._engine.natural_vent.adopt_nat_vent_session()

    def announce_pending_change_ended(self, pending: tuple[str | None, str | None] | None, reason: str) -> None:
        self._engine._announce_pending_change_ended(pending, reason)

    def any_monitored_sensor_open(self) -> bool:
        return self._engine._any_monitored_sensor_open()

    def any_monitored_sensor_settled_open(self) -> bool:
        return self._engine._any_monitored_sensor_settled_open()

    def arm_post_fan_setpoint_verify(self, slot: str) -> None:
        self._engine._arm_post_fan_setpoint_verify(slot)

    def build_nat_vent_fsm_inputs(
        self, *, now: datetime, indoor: float | None, outdoor: float | None, paused_by_door: bool | None
    ) -> NatVentFsmInputs:
        return self._engine.natural_vent.build_nat_vent_fsm_inputs(
            now=now, indoor=indoor, outdoor=outdoor, paused_by_door=paused_by_door
        )

    async def call_service_with_context(
        self,
        domain: str,
        service: str,
        data: dict[str, Any],
        *,
        kind: str,
        blocking: bool = False,
        routed: bool = False,
    ) -> None:
        await self._engine._call_service_with_context(
            domain, service, data, kind=kind, blocking=blocking, routed=routed
        )

    def cancel_grace_intentionally(self, reason: str, *, ends_fan_off_hold: bool) -> None:
        self._engine._cancel_grace_intentionally(reason, ends_fan_off_hold=ends_fan_off_hold)

    def command_context_matches(
        self, kind: str, event_context_id: str | None, event_context_parent_id: str | None
    ) -> bool:
        return self._engine.command_context_matches(kind, event_context_id, event_context_parent_id)

    def decision_pass(self, method_name: str) -> contextlib.AbstractAsyncContextManager[None]:
        return self._engine._decision_pass(method_name)

    @property
    def emit_event(self) -> Any | None:
        return self._engine._emit_event_callback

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

    def end_cancelled_fan_grace(self, trigger: str | None) -> None:
        self._engine.end_cancelled_fan_grace(trigger)

    async def exit_nat_vent(self, *, reason: str | i18n.Msg, set_outdoor_exit_time: bool = False) -> FanCommandResult:
        return await self._engine.natural_vent.exit_nat_vent(reason=reason, set_outdoor_exit_time=set_outdoor_exit_time)

    def facts(self, now: datetime) -> EngineFacts:
        return self._engine._facts(now)

    def fan_profile(self) -> FanProfile:
        return self._engine._fan_profile()

    def fan_profile_for(self, entity: str) -> FanProfile:
        return self._engine._fan_profile_for(entity)

    @property
    def fan_running(self) -> bool:
        return self._engine._fan_running

    def fan_start_blind(self) -> bool:
        return self._engine.fan_limits.fan_start_blind()

    async def fan_thermostat_check(self, *, indoor: float | None, outdoor: float | None, trigger: str) -> None:
        await self._engine.natural_vent.fan_thermostat_check(indoor=indoor, outdoor=outdoor, trigger=trigger)

    def fireplace_circulation_owns_blower(self) -> bool:
        return self._engine._fireplace_circulation_owns_blower()

    @property
    def fireplace_lock(self) -> bool:
        return bool(getattr(self._engine, "_fireplace_lock", False))

    def forget_nat_vent_session(self) -> None:
        self._engine.natural_vent.forget_nat_vent_session()

    def full_off_now(self) -> frozenset[str]:
        return self._engine.full_off_now()

    def full_off_refuses_blower(self, entity: str, what: str) -> bool:
        return self._engine._full_off_refuses_blower(entity, what)

    @property
    def grace_active(self) -> bool:
        return self._engine._grace_active

    @property
    def grace_protects_override(self) -> bool:
        return self._engine._grace_protects_override

    def hold_restore_until_landed(
        self, trigger: str | None, result: HvacCommandResult | None, *, target: str | None, reason: str
    ) -> bool:
        return self._engine._hold_restore_until_landed(trigger, result, target=target, reason=reason)

    def humid_air_blocks_fan_start(self, *, starter: str) -> bool:
        return self._engine.fan_limits.humid_air_blocks_fan_start(starter=starter)

    async def indoor_blind_check(self, indoor: float | None) -> None:
        await self._engine.fan_limits.indoor_blind_check(indoor)

    def indoor_temp_f(self) -> float | None:
        return self._engine._get_indoor_temp_f()

    def last_gated_restore_mode(self, default: str | None) -> str | None:
        return getattr(self._engine, "_last_gated_restore_mode", default)

    @property
    def last_grace_trigger(self) -> str | None:
        return self._engine._last_grace_trigger

    @property
    def last_hvac_cooling_active(self) -> str | None:
        return self._engine.heat_or_cool.last_hvac_cooling_active

    @property
    def last_hvac_heating_active(self) -> str | None:
        return self._engine.heat_or_cool.last_hvac_heating_active

    @property
    def last_outdoor_temp(self) -> float | None:
        return self._engine._last_outdoor_temp

    @property
    def main_climate_entity(self) -> str:
        return self._engine.main_climate_entity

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

    def nat_vent_lockout_status(self, now: datetime) -> tuple[float, float] | None:
        return self._engine.natural_vent.nat_vent_lockout_status(now)

    async def nat_vent_temperature_check(self, current_temp: float, *, outdoor: float | None) -> None:
        await self._engine.natural_vent.nat_vent_temperature_check(current_temp, outdoor=outdoor)

    def outdoor_air_blocked(self) -> bool:
        return self._engine.fan_limits.outdoor_air_blocked()

    def outdoor_air_blocks_fan_start(self, *, starter: str) -> bool:
        return self._engine.fan_limits.outdoor_air_blocks_fan_start(starter=starter)

    @property
    def override_confirm_mode(self) -> str | None:
        return self._engine._override_confirm_mode

    @property
    def override_confirm_pending(self) -> bool:
        return self._engine._override_confirm_pending

    def parse_grace_end(self) -> datetime | None:
        return self._engine._parse_grace_end()

    def pending_only_change(self) -> tuple[str | None, str | None] | None:
        return self._engine._pending_only_change()

    def persisted_manual_grace(self, state: dict[str, Any], trigger: str) -> tuple[float, str] | None:
        return self._engine._persisted_manual_grace(state, trigger)

    @property
    def post_grace_fan_check(self) -> Callable[[], None] | None:
        return self._engine._post_grace_fan_check_callback

    def protected_active_mode(self) -> str | None:
        return self._engine._protected_active_mode()

    def recent_duplicate(self, key: str, signature: tuple[Any, ...], *, window_seconds: float | None) -> bool:
        return self._engine._recent_duplicate(key, signature, window_seconds=window_seconds)

    @property
    def reclassify(self) -> Callable[..., None] | None:
        return self._engine._reclassify_callback

    def record_action(self, action: str | i18n.Msg, reason: str | i18n.Msg) -> None:
        self._engine._record_action(action, reason)

    def record_command_context(self, kind: str, context_id: str) -> None:
        self._engine._record_command_context(kind, context_id)

    def refresh_cards_after_ending(self, what: str) -> None:
        self._engine._refresh_cards_after_ending(what)

    def replace_thermostat_override(self, *, reason: str) -> bool:
        return self._engine._replace_thermostat_override(reason=reason)

    @property
    def request_refresh(self) -> Any | None:
        return self._engine._request_refresh_callback

    def resolve_override_grace_fsm_state(self, *, kind: OverrideGraceFsmEventKind) -> None:
        self._engine._resolve_override_grace_fsm_state(kind=kind)

    async def restore_hvac_mode_gated(self, mode: str | None, *, reason: str | i18n.Msg) -> HvacCommandResult | None:
        return await self._engine._restore_hvac_mode_gated(mode, reason=reason)

    @property
    def role(self) -> str:
        return self._engine.role

    async def send_source_extra(self, service: str, data: dict[str, Any], *, blocking: bool) -> bool:
        return await self._engine._send_source_extra(service, data, blocking=blocking)

    async def set_hvac_mode(self, mode: str, *, reason: str | i18n.Msg) -> HvacCommandResult:
        return await self._engine._set_hvac_mode(mode, reason=reason)

    @property
    def shut_down(self) -> bool:
        return self._engine._shut_down

    @property
    def source_router(self) -> SourceRouter | None:
        return self._engine.source_router

    def spawn_whf_task(self, coro: Any) -> Any:
        return self._engine._spawn_whf_task(coro)

    def start_grace_period(self, source: str, *, trigger: str, duration_override: float | None = None) -> None:
        self._engine._start_grace_period(source, trigger=trigger, duration_override=duration_override)

    def start_grace_period_action(self, source: str, *, trigger: str, duration_override: float | None) -> bool:
        return self._engine._start_grace_period_action(source, trigger=trigger, duration_override=duration_override)

    def t(self, value_f: float) -> str:
        return self._engine._t(value_f)

    def tp(self, value_f: float | None) -> i18n.Temp:
        return self._engine._tp(value_f)

    def zone_guard_state(self) -> Any:
        return self._engine.zone_guard_state()

    @property
    def whf_safety(self) -> WhfSafetyEnforcer:
        return self._engine.whf_safety

    @property
    def window_cooling(self) -> WindowCooling:
        return self._engine.window_cooling


class FanOwner(EnginePart):
    """The fan: its flags, its sender, the occupant's presses, the hourly minimum and the reconcile with the device."""

    host: FanOwnerHost

    def __init__(self, engine: AutomationEngine) -> None:
        super().__init__(engine)
        self.host = FanOwnerHost(engine)
        # Issue #829 / #1205: the manual-origin marker. LABEL-ONLY (owner decision 2026-11-01): it never decides
        # whether the fan-off grace (hold) starts. CA always knows how a run should end: a selected RF timer is
        # tracked by time (the settle window above recognizes its off); with no timer selected the QuietCool runs
        # indefinitely, so CA applies a default timer (manual_grace_seconds) and at its expiry the reconcile either
        # turns the fan off itself ("turn-off", CA's own command) or keeps it as CA's own run ("adopt-on"). Any
        # other fan-off CA did not command is therefore a PERSON, and starts the normal fan-off grace. #829's
        # original removal of that grace (to fix a misleading "another manual override" label) was wrong; this
        # marker now only selects the Activity Record wording of that off ("you turned off the fan Climate Advisor
        # took over/restarted ..."). It is armed when CA hands a still-running fan to itself
        # (clear_fan_override() with no timer, reconcile adopt-on, grace-expiry reactivation) and bound to the run
        # it was armed for (fan_manual_origin_run), so CA stopping that run itself (its off never reaches
        # on_fan_turned_off()) cannot leave a marker that labels a later, unrelated run.
        self.fan_manual_origin_unclosed: bool = False
        # Issue #1205: the marker above is bound to the RUN it was armed for. This holds that run's
        # ``on_since`` (stamped fresh on every successful start); on_fan_turned_off() honours the marker only
        # when it equals the run turning off now. Always set/cleared together with the bool, through
        # arm_fan_manual_origin() / the consume in on_fan_turned_off(). Not persisted.
        self.fan_manual_origin_run: str | None = None
        # Issue #1205: label provenance carried with the marker ("takeover" = CA took over / adopted a running fan
        # after an earlier manual fan-on; "restart" = CA restarted the fan after its grace ended), the start time
        # shown in the label, and the arm site for the log. Set/cleared only together with the marker.
        self._fan_manual_origin_kind: str | None = None
        self._fan_manual_origin_started: str | None = None
        self._fan_manual_origin_site: str | None = None
        # Issue #1205: a grace-expiry reactivation that the toggle floor deferred (_re_pause_for_open_sensor()) is a
        # PENDING fact, not a marker: no run exists yet. Holds (deferral ``applies_at``, ``_fan_start_seq`` when it was
        # raised); promoted to the run-bound marker only when the deferred start actually applies
        # (activate() on success, whichever caller retried it), discarded when the door/window pause ends,
        # another start or the occupant gets in first. Not persisted.
        self._fan_manual_origin_pending: tuple[datetime, int] | None = None
        # Issue #1205: counts fans started (CA activation or reconcile adopt); lets a pending fact tell "my deferred
        # start" from "some other start happened in between".
        self._fan_start_seq: int = 0
        # Issue #1205/#134: once-per-hold log keys (class defaults for object.__new__ test engines).
        self._last_hold_beats_ceiling_grace_end: str | None = None  # keyed on the hold deadline (isoformat)
        self.last_fan_off_hold_refusal: tuple[str | None, frozenset[str]] | None = (
            None  # (hold deadline, callers logged)
        )
        # Issue #1205 (owner decision 2026-11-01): the occupant's fan-off hold has its OWN deadline -- the fan-off
        # grace's end time at the moment it started. ONE source of truth: every "is the occupant's off still in force?"
        # check reads off_hold_active(), never the running grace (a later thermostat override replaces the grace
        # timer, not the occupant's request).
        self.off_hold_until: datetime | None = None
        # Issue #1205 (F3): the occupant's fan override has its OWN deadline too (the fan_manual_override grace's end,
        # RF timer duration included). A thermostat override's grace replacing that grace, and its expiry or cancel,
        # must not end the fan run early. Same single-source-of-truth pattern as the fan-off hold.
        self.override_until: datetime | None = None
        # Issue #1205 (C-a): the cause of the last "Cannot activate HVAC fan" ERROR (logged once per cause).
        self._hvac_fan_no_on_logged_cause: tuple[Any, ...] | None = None
        # Issue #1546: the thermostat whose blower got Climate Advisor's HVAC-fan on (the off goes to it). Not stored: a
        # restart rebuilds it from the live thermostats (``hvac_fan_session_thermostat``).
        self._hvac_fan_session_entity: str | None = None
        # Issue #1215: the stop memory. Climate Advisor's last command to the whole-house fan control entity
        # (direction "on"/"off", when, and whether the entity read "on" just before), and whether the physical reading
        # has since confirmed it. The power reading lags a command by up to ~16 s, so this is what tells "the stop is
        # converging" from "the stop did not take" (``whf_command_in_flight``).
        self.whf_last_command: tuple[str, datetime, bool | None] | None = None
        self._whf_last_command_confirmed: bool = False
        self._whf_forced_start_cancel: Any | None = None
        self._occupant_fan_action_at: datetime | None = (
            None  # Issue #1215: last occupant press seen (RF event or power change)
        )
        self._whf_forced_start_at: datetime | None = None
        # When the occupant last pressed the WHOLE-HOUSE fan (not the thermostat blower); None = no WHF press.
        self.whf_press_time: str | None = None
        # Issue #1050 (#1048 change 21): fan command read-back. Attempts = how many times a CA fan-on
        # was found ignored by the command entity (0 -> next ignore retries once without a grace period;
        # >=1 -> gives up with the normal grace period + one warning episode). Episode fields use
        # next_fallback_episode(); class-level defaults for engines built via object.__new__ in tests.
        self._fan_readback_attempts: int = 0
        # True after the second ignored on-command: CA stops re-activating the fan (no hourly
        # activate -> ignored -> give-up loop) until the fan reads ON or the occupant turns it on.
        self._fan_readback_gave_up: bool = False
        self._fan_readback_announced: str | None = None
        self._fan_readback_since: datetime | None = None
        # Issue #1304: (direction, caller) -> when the "[DRY RUN] Would activate/deactivate fan" line last logged at
        # INFO. With no paper session recorded, observe-only re-asks every tick; repeats within 30 min log at DEBUG.
        self._fan_dry_run_logged: dict[tuple[str, str], datetime] = {}
        # Fan state tracking (Issue #37)
        self.active: bool = False
        self.on_since: str | None = None  # ISO timestamp
        # Issue #1103/#1104 observability: thermostat blower CA did not command (fan_observed_* events),
        # once-per-session Check 0b skip log, and automation-grace churn tracking (incident grace_churn).
        self._observed_fan_since: datetime | None = None
        self._observed_fan_origin_hint: str | None = None
        # Issue #1103: restore found a persisted CA-owned fan under a now-disabled fan config; the next
        # reconcile hands the blower back once.
        self.release_orphan_fan_pending: bool = False
        self.override_active: bool = False
        # Issue #1164: which fan the active override belongs to -- True = the thermostat's own fan (blower),
        # False = the whole-house fan, None = unknown/no override. Only meaningful while override_active.
        self.override_is_hvac_fan: bool | None = None
        self.override_time: str | None = None
        # RF remote timer selection in hours, for observability only (Issue #486).
        # None when the active override wasn't started by a remote timer, or the
        # remote selected "no timer" (falls back to configured manual_grace_seconds).
        self.remote_timer_hours: float | None = None
        # Issue #1045: end time (ISO) of a persisted ``fan_manual_override`` manual grace that
        # was still running when HA went down. Stashed — NOT applied as live override/grace
        # flags — by restore_state(), then consumed once by the first
        # _reconcile_locked() call (which re-arms through the same
        # handle_fan_manual_override() path the RF-timer restart re-arm uses, subject to
        # the same fan-still-running and sealed-house guards).
        self.pending_override_rearm_end: str | None = None
        # Issue #1045: True when the most recent reconcile() call actually
        # re-armed a manual override (RF-timer or persisted). The coordinator reads this
        # instead of re-deriving the re-arm condition, so a second provenance source can
        # never desync its shadow-FSM feed (#707).
        self._reconcile_rearmed_override: bool = False
        # RF remote speed selection, for observability only (Issue #519). Set by both
        # handle_fan_manual_override() (an override-classified speed press) and
        # handle_fan_speed_observed() (a comfort-only speed press) — either way, this is
        # "the last speed the remote reported," not an indicator of which path set it.
        self.remote_speed: str | None = None
        self.command_pending: bool = False  # transient: distinguishes integration vs manual changes
        # Issue #530: when a manual grace tied to an RF-remote timer expires, the timer's
        # physical hardware side typically finishes within seconds of CA's software clock —
        # not always before. This deadline marks a short coalescing window during which a
        # fan-off report is treated as the tail of that SAME timer boundary (not a fresh,
        # unexpected event) — see on_fan_turned_off() and _on_grace_expired().
        self.timer_boundary_settle_until: datetime | None = None
        # HVAC mode captured before whole-house fan activation (Issue #277 Fix C).
        # Restored when the whole-house fan deactivates so AC/heat resumes.
        self.pre_fan_hvac_mode: str | None = None
        self.command_time: datetime | None = None  # last system-initiated fan command timestamp (race guard)
        # Issue #641: last time activate()/deactivate() issued a REAL fan
        # state-changing command — deliberately separate from command_time above.
        # command_time is also stamped by bookkeeping-only echo-tracking commands
        # that don't represent a real physical toggle (e.g. _reconcile_physical_drift()'s
        # corrective "sync the stuck control entity" off-command, Issue #449/#482 — the
        # physical fan was already off, only the entity's stale belief changes), and that
        # method's docstring explicitly documents an immediately-following same-tick
        # recycle-on as correct, expected behavior. Rate-limiting against the shared field
        # would misfire on that documented sequence. Only activate/deactivate's
        # own command sites touch this field.
        self.fan_toggle_command_time: datetime | None = None
        # Issue #641: set whenever a fan toggle is suppressed by the rate-limit backstop
        # (the FSM path: resolve_fan_fsm_state + the DEFER_NEW write in activate/deactivate) — the
        # timestamp the suppression will lift. None when no toggle is currently suppressed. Cleared when the deferral
        # is abandoned (clear_fan_deferral_record, Issue #1212). Status-tab surfacing only, not read by any
        # decision path — mirrors the pattern of other diagnostic-only fields.
        self.rate_limited_until: datetime | None = None
        # Issue #649: the direction ("activate"/"deactivate") the pending deferral above
        # is for — lets the status card and dedup guard describe what's actually pending
        # instead of just "something is rate-limited". None whenever
        # rate_limited_until is None.
        self.rate_limited_direction: str | None = None
        # Reentrancy guard for reconcile() (Issue #561): that method is
        # called from 4 independent sites (startup coalesce, 30-min untracked-fan backstop,
        # thermostat state-change, post-grace-expiry) with no coordination between them.
        # Two overlapping calls previously each independently "adopted" the same physically-
        # running fan and each started their own self-rescheduling backstop timer
        # (start_fan_thermo_backstop() only tracks the single most-recent one via
        # _fan_thermo_cancel), leaving the earlier one permanently uncancellable and
        # ticking forever in parallel. A plain bool (not the shared self._decision_lock,
        # which is not reentrant and some call sites may already hold) is enough: a second
        # concurrent call simply skips this tick rather than blocking.
        self._reconcile_fan_in_progress: bool = False
        # Issue #1587 steps 4 and 5: a blower balancing test or balancing run runs the forced-air thermostat's blower
        # (the coordinator's BlowerBalanceLive owns it); its runs of the last hour count toward Fan Minimum Runtime.
        self._blower_trial_running: bool = False
        self._blower_trial_spans: list[tuple[datetime, datetime]] = []
        # Minimum fan runtime per hour — rolling cycle (Issue #77)
        self.min_runtime_active: bool = False  # True if THIS feature activated the fan
        self._fan_min_cycle_cancel: Any | None = None  # cancel token for pending on/off timer
        # Thermostatic fan backstop timer (Issue #327): self-rescheduling timer started in
        # activate, cancelled in deactivate + cleanup. Ensures natural_vent.fan_thermostat_check
        # fires even when temperature sensors update slowly.
        self._fan_thermo_cancel: Any | None = None
        # Generation counter (Issue #561, defense-in-depth): _fan_thermo_cancel can only
        # ever hold one live cancel handle, so if two chains are ever started concurrently
        # (e.g. a future reentrancy gap elsewhere), whichever started first becomes
        # permanently uncancellable the moment the second starts, and both tick forever in
        # parallel. Each start_fan_thermo_backstop() call bumps this counter and stamps its
        # own tick with the value at schedule time; a tick whose stamped generation no longer
        # matches the current counter belongs to a superseded chain and self-terminates
        # instead of rescheduling, so at most one chain survives past its next tick.
        self._fan_thermo_generation: int = 0
        # Issue #1390: re-runs the reconcile when its deferred turn-off can land; the one-shot timer's cancel.
        self._deferred_reconcile: Callable[[], None] | None = None
        self.deferred_reconcile_cancel: Callable[[], None] | None = None
        # Issue #446: unwarranted-fan reconcile-correction dedup — track last correction time
        self._last_unwarranted_fan_correction_at: datetime | None = None
        # Issue #423: physical fan ground-truth callbacks — set by coordinator after
        # construction, mirroring _sensor_check_callback/_emit_event_callback above.
        # Used by _reconcile_physical_drift() to self-correct a stale active.
        self.physical_state: Any | None = None
        self.recent_command: Any | None = None
        self.fan_drift_tick_count: int = 0

    def decision_facts(self, facts: EngineFacts) -> contextlib.AbstractContextManager[None]:
        """The zone's facts for one call into this part (``engine_inputs.decide`` asks the object it calls)."""
        return self.host.decision_facts(facts)

    def wire(
        self,
        *,
        deferred_reconcile: Callable[[], None] | None,
        physical_state: Callable[[], Any] | None,
        recent_command: Callable[..., bool] | None,
    ) -> None:
        """The coordinator's callbacks: re-run the reconcile, does the fan run, was it just commanded."""
        self._deferred_reconcile = deferred_reconcile
        self.physical_state = physical_state
        self.recent_command = recent_command

    def cleanup(self) -> None:
        """Cancel every timer of the fan."""
        self.stop_min_runtime_cycles()
        self.cancel_fan_thermo_backstop()  # Issue #327
        self.cancel_forced_start()
        if self.deferred_reconcile_cancel:  # Issue #1390
            self.deferred_reconcile_cancel()
            self.deferred_reconcile_cancel = None

    def cancel_forced_start(self) -> None:
        """The second step of a forced whole-house fan start is not sent."""
        if self._whf_forced_start_cancel:
            self._whf_forced_start_cancel()
            self._whf_forced_start_cancel = None

    def restore(self, state: dict[str, Any]) -> None:
        """The saved record, as hints for ``reconcile()``, which decides soon after between adopting and stopping.

        The occupant's override is a clean slate (Issue #327): with no grace timer to reschedule, it would block both
        start and stop for ever. The timers are not saved; the coordinator's startup and ``reconcile()`` start them.
        """
        self.active = state.get("fan_active", False)
        self.on_since = state.get("fan_on_since")
        if not fan_control_enabled(self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)) and (
            self.active or self.on_since is not None
        ):
            _LOGGER.warning("Ignoring persisted fan_active=%s — fan mode is disabled", self.active)
            self.release_orphan_fan_pending = bool(self.active)  # CA owned a blower under the old config
            self.active = False
            self.on_since = None
        self.min_runtime_active = state.get("fan_min_runtime_active", False)
        self.pre_fan_hvac_mode = state.get("pre_fan_hvac_mode")
        self.off_hold_until = None  # re-armed by rearm_after_restart() when still in force
        self.override_until = None
        self.override_active = False
        self.override_time = None
        self.whf_press_time = None
        # Issue #486: an RF remote timer selection is part of the override it started —
        # not persisted/restored, same as the rest of the override/grace clean slate above.
        self.remote_timer_hours = None
        # Issue #519: same clean-slate treatment — a comfort-only speed observation isn't
        # tied to an override at all, but it's still transient, ambient, restart-scoped
        # observability, not state worth preserving across a restart.
        self.remote_speed = None
        _LOGGER.info(
            "Fan override: restart clean-slate — _fan_override_active and _fan_override_time "
            "cleared (Issue #327); reconcile will decide fan disposition"
        )

    def rearm_after_restart(self, state: dict[str, Any]) -> None:
        """After the engine's clean slate: the fan-off hold (Issue #1006) at once, the occupant's fan run (Issue #1045)
        through ``reconcile()``."""
        self._maybe_restore_fan_off_grace(state)
        self._stash_fan_manual_override_rearm(state)

    def to_state(self) -> dict[str, Any]:
        """What is saved."""
        return {
            "fan_active": self.active,
            # Issue #1205: the fan-off hold's own deadline (it can outlive the grace a thermostat override replaced).
            "fan_off_hold_until": self.off_hold_until.isoformat() if self.off_hold_until else None,
            # Issue #1205 F3: the occupant's fan run keeps its own deadline across a thermostat override's grace.
            "fan_override_until": (
                self.override_until.isoformat() if self.override_active and self.override_until else None
            ),
            "fan_on_since": self.on_since,
            # Issues #486 / #519: for observability only, always cleared on restore (clean-slate policy).
            "fan_override_active": self.override_active,
            "fan_override_time": self.override_time,
            "fan_remote_timer_hours": self.remote_timer_hours,
            "fan_remote_speed": self.remote_speed,
            "fan_min_runtime_active": self.min_runtime_active,
            "pre_fan_hvac_mode": self.pre_fan_hvac_mode,
        }

    def note_blower_command(self) -> None:
        """Climate Advisor commands the thermostat's blower now: the echo is its own, never an occupant's press."""
        self.command_time = dt_util.now()

    def begin_off_hold(self, until: datetime) -> None:
        """The occupant's fan-off starts (or restarts) the hold, with its own deadline (Issue #1205)."""
        self.off_hold_until = until
        self.last_fan_off_hold_refusal = None

    def begin_timer_boundary_settle(self) -> None:
        """An RF timer's grace expired: an off report in the next seconds is that timer's end (Issue #530)."""
        self.timer_boundary_settle_until = instant_after(TIMER_BOUNDARY_SETTLE_SECONDS)

    def note_observed_fan_origin(self, hint: str) -> None:
        """Why an uncommanded thermostat blower just started (read by ``note_observed_fan_started``)."""
        self._observed_fan_origin_hint = hint

    def clear_stale_fan_ownership(self) -> None:
        """The coordinator's self-heal found the ownership flag with the blower physically off and nothing behind it."""
        self.active = False
        self.on_since = None
        self.host.window_cooling.end_for_stopped_fan("self_heal", "fan_ownership_self_healed")  # Issue #1705 mirror

    def clear_stale_hvac_fan_flag(self) -> None:
        """The thermostat went fully off while an HVAC-fan (not nat-vent) session was still marked active."""
        self.active = False
        self.host.window_cooling.end_for_stopped_fan("thermostat_off", "fan_flags_cleared")  # Issue #1705 (no-op today)

    def occupant_blower_override_active(self) -> bool:
        """True while the occupant's own press of the THERMOSTAT blower is the active fan override (Issue #1180).

        The one predicate for "leave the blower running": CA turning HVAC off for its own reasons must not
        reset the thermostat fan to auto over it. CA's own blower use is never this (``activate()`` refuses
        while any override is active), and a later whole-house-fan press replaces the record (Issue #1133).
        """
        return bool(self.override_active and self.override_is_hvac_fan)

    def _is_whf_press(self, hvac_fan: bool) -> bool:
        """Whether a manual fan press is a press of the WHOLE-HOUSE fan -- the one fan-identity predicate.

        True only for a non-thermostat press (``hvac_fan=False``: the WHF fan entity, the RF remote, the restart
        re-arm) under a configuration that has a WHF (``whole_house_fan`` or ``both``). Used by both consequences
        of a WHF press -- replacing the occupant's thermostat change (Issue #1133) and suppressing HVAC for the
        fan (Issue #495 / #1163) -- so they cannot drift. The WHF and the thermostat blower are different
        physics: circulating air with the blower is not a decision about heat/cool, and the blower does not
        fight the compressor. Under ``both`` only the WHF leg qualifies.
        """
        return not hvac_fan and self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) in (
            FAN_MODE_WHOLE_HOUSE,
            FAN_MODE_BOTH,
        )

    def fan_override_deadline_active(self) -> bool:
        """Whether the occupant's fan override still has time on its OWN deadline (Issue #1205 F3)."""
        until = self.override_until
        return bool(self.override_active and until is not None and dt_util.now() < until)

    def keep_fan_override_past_thermostat_grace(self, reason: str) -> bool:
        """Re-arm the fan override's grace for its remaining time when a THERMOSTAT override's grace ended (F3).

        The occupant's fan run and thermostat change are separate requests: the thermostat override's grace
        replaced the fan override's grace, and its expiry, adoption or cancel must not end the fan run early (a
        4 h remote-timer run was cut off 3.5 h early, and in ``hvac_fan`` mode CA then stopped the blower). The fan
        override ends on its own deadline through the ordinary fan_manual_override grace, which is restarted here
        for the remaining time. Returns whether the fan override was kept.
        """
        if not self.fan_override_deadline_active() or self.override_until is None:
            return False
        remaining = (self.override_until - dt_util.now()).total_seconds()
        if remaining < 1:
            return False
        _LOGGER.info(
            "Fan override continues past thermostat override grace: until=%s reason=%s hvac_fan=%s",
            self.override_until.isoformat(),
            reason,
            self.override_is_hvac_fan,
        )
        if not self.host.start_grace_period_action(
            "manual", trigger="fan_manual_override", duration_override=remaining
        ):
            return False
        from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind

        # Same predicate handle_fan_manual_override() uses (_is_whf_press), so the re-armed grace reaches the FSM as
        # the original press did.
        self.host.resolve_override_grace_fsm_state(
            kind=_OGFEventKind.FAN_OVERRIDE_DETECTED
            if self._is_whf_press(bool(self.override_is_hvac_fan))
            else _OGFEventKind.HVAC_FAN_OVERRIDE_DETECTED
        )
        return True

    def cancel_fan_side_only(self, reason: str) -> bool:
        """The fan card's cancel while a THERMOSTAT change is active or pending (Issue #1205).

        "Fan" and "thermostat" are separate requests: this ends the occupant's fan-off hold and fan run and the grace
        that carries them, and leaves the thermostat change (pending confirmation, confirmed override, and the grace
        that protects it) alone. Returns whether anything was ended.
        """
        trigger = self.host.last_grace_trigger if self.host.grace_active else None
        had_hold = self.off_hold_active()
        had_run = self.override_active
        fan_grace = trigger in ("fan_off", "fan_manual_override")
        if not (had_hold or had_run or fan_grace):
            return False
        self.end_off_hold(f"grace_cancelled:{reason}")
        if fan_grace:
            self.host.cancel_grace_intentionally(reason, ends_fan_off_hold=True)
            self.host.end_cancelled_fan_grace(trigger)
        self.clear_fan_override(reason=reason)
        if self.host.post_grace_fan_check:
            self.host.post_grace_fan_check()
        if self.host.request_refresh:
            self.host.request_refresh()
        return True

    def get_fan_runtime_minutes(self) -> float:
        """Return how many minutes the fan has been running, or 0.0 if inactive."""
        if not self.active or not self.on_since:
            return 0.0
        try:
            from datetime import datetime as _dt_cls

            on_since = _dt_cls.fromisoformat(self.on_since)
            if on_since.tzinfo is None:
                on_since = on_since.replace(tzinfo=UTC)
            now: object = dt_util.now()  # a stubbed clock may return a non-datetime (guarded below)
            if not isinstance(now, _dt_cls):
                return 0.0
            if now.tzinfo is None:
                now = now.replace(tzinfo=UTC)
            delta: float = (now - on_since).total_seconds() / 60.0
            return max(0.0, delta)
        except Exception:
            return 0.0

    def handle_fan_manual_override(
        self,
        fan_before: str = "",
        fan_after: str = "",
        event_context_id: str | None = None,
        duration_override: float | None = None,
        remote_timer_hours: float | None = None,
        remote_speed: str | None = None,
        is_remote_event: bool = False,
        restored_from: str | None = None,
        hvac_fan: bool = False,
    ) -> None:
        """Handle a manual fan state change — sets fan override flag + grace (Issue #327).

        Idempotent: safe to call even if an override is already active (re-stamps the
        time and restarts the grace period so the timer is always fresh).

        This is also the single entry point for QuietCool RF remote timer selections
        (Issue #486, coordinator.fan_remote.async_remote_changed) — a remote timer press is a
        manual fan override just like any other, it just supplies its own grace
        duration instead of using the configured default. Deliberately NOT a separate
        method: the two callers must share the same override/grace bookkeeping so a
        future change to one path can't silently stop covering the other (the
        "sibling threshold drift" failure mode from #400/#402/#417/#456/#458).

        Args:
            fan_before: Fan state before the manual change (e.g. "on", "auto").
            fan_after: Fan state after the manual change.
            event_context_id: The HA Context id of the triggering state-changed event, if
                any (Issue #482) — surfaced in the Activity Report payload as diagnostic
                provenance data so a future investigation of a genuinely-external fan
                event doesn't need cross-source timestamp archaeology.
            duration_override: When set (seconds), the grace period lasts exactly this
                long instead of the configured manual_grace_seconds. Supplied by an RF
                remote timer selection; None means "use the configured default"
                (also the case for a plain physical fan-on with no timer info).
            remote_timer_hours: The RF remote's selected timer duration in hours, for
                observability only (dashboard/status display + serialized state). None
                for a non-remote-triggered override, or when the remote picked "no timer".
            is_remote_event: True when this call originates from the RF remote (Issue #495)
                — disambiguates a genuine "no timer" remote selection (``remote_timer_hours=
                None`` from a real ``timer_none`` press, which SHOULD revert the stored value
                to None) from a plain non-remote fan-on re-detection also passing
                ``remote_timer_hours=None`` (which should NOT clobber an already-active
                remote timer — see the preserve-on-restamp comment below).
            remote_speed: The RF remote's selected speed (``"low"``/``"medium"``/``"high"``),
                for observability only (Issue #519) — same guarded-overwrite treatment as
                ``remote_timer_hours`` below. None for a non-remote-triggered override, or a
                remote press with no speed component (e.g. timer alone).
            hvac_fan: True when the press is the THERMOSTAT's own fan (its ``fan_mode`` attribute -- the HVAC
                fan leg), False for the whole-house fan (fan entity, RF remote, restart re-arm). Only a
                whole-house-fan press replaces a thermostat change (Issue #1133): the WHF and the HVAC fan are
                different physics, and circulating air with the thermostat fan is not a decision to override
                the heat/cool setting.
            restored_from: Set only by the startup reconcile re-arm (Issue #677 ``"rf_timer"``,
                Issue #1045 ``"persisted"``) — marks this override as restored across an HA
                restart rather than freshly detected, for the log line and Activity event.
        """
        if restored_from is None and not hvac_fan:
            # Issue #1215: an occupant WHF action (RF event or power change); a restart re-arm or the thermostat's
            # own blower is not one.
            self.note_occupant_fan_action()
        # Issue #731 Phase 5: origin_state captured before any of this method's writes —
        # routed through resolve_fan_fsm_state(). See the resolve call below (after all
        # the real direct writes) for the "group 1" wiring shape.
        from .fan_fsm import FanFsmEventKind

        _override_origin_state = self.lifecycle_state

        was_override_active = self.override_active
        # Owner principle (2026-10-31, Issue #1133): the latest manual change creates the latest override and any
        # new override REPLACES the old one -- there is no returning to an earlier one. A press of the WHOLE-HOUSE
        # fan therefore drops a thermostat change, pending or confirmed, at any grace setting (grace 0 included);
        # when the fan session ends, CA resumes its own plan. The rule is for the WHF only: a press of the
        # thermostat's own fan (``hvac_fan=True``) leaves the heat/cool change alone, pending included. The same
        # one predicate (``_is_whf_press()``) also gates the HVAC suppression for the WHF further down.
        _whf_press = self._is_whf_press(hvac_fan)
        _replaced_pending = False
        if _whf_press and self.host.manual_change_protected():
            _LOGGER.info(
                "Thermostat change replaced by a WHF override: override_active=%s confirm_pending=%s mode=%s",
                self.host.manual_override_active,
                self.host.override_confirm_pending,
                self.host.protected_active_mode() or self.host.manual_override_mode or self.host.override_confirm_mode,
            )
            _pending = self.host.pending_only_change()
            _replaced_pending = self.host.replace_thermostat_override(reason="new_override_during_grace")
            self.host.announce_pending_change_ended(_pending, "new_override_during_grace")
        # Issue #1050: the occupant (or an RF remote) turned the fan on -- it demonstrably reacts, so
        # a read-back give-up no longer blocks CA's own fan activation.
        self._note_fan_readback_recovered()
        # Issue #1205: the occupant turning a fan ON is the newest fan action and ends their earlier fan-off hold.
        self.end_off_hold("occupant_fan_on")
        # Issue #1205: the occupant's newest action owns the fan; a deferred CA start no longer carries provenance.
        self.discard_fan_manual_origin_pending("occupant_fan_override")
        # Issue #1212: the occupant owns the fan now, so any CA start OR stop deferred for the toggle floor is
        # abandoned, with or without a pending fact.
        self.clear_fan_deferral_record(None, "occupant_fan_override")
        self._clear_fan_manual_origin("occupant_fan_override")
        self.stop_min_runtime_cycles()
        self.override_active = True
        self.override_is_hvac_fan = bool(hvac_fan)
        self.override_time = dt_util.now().isoformat()
        if _whf_press:
            # Issue #1144: rule 2 compares the occupant's WHOLE-HOUSE-fan press with their HVAC change; a press of the
            # thermostat's own blower is not a WHF action (the one predicate, ``_is_whf_press()``, Issue #1133).
            self.whf_press_time = self.override_time
        # Issue #495: only overwrite the remote-timer value when the caller has a genuine
        # opinion about it. This method is the SHARED entry point for both remote-timer
        # presses and plain (non-remote) fan-on detections; a plain re-stamp of an
        # already-active override (e.g. the WHF fan entity re-reporting "on" after a brief
        # unavailable flap) must not clobber an active remote timer to None. Confirmed live:
        # the status API returned fan_remote_timer_hours=None seconds after an 8h remote
        # press while the persisted state still held 8.0 — the fan entity's own
        # re-detection had nulled it. `is_remote_event` covers the one case that would
        # otherwise be indistinguishable from that non-remote re-detection: a deliberate
        # `timer_none` remote press, which also passes remote_timer_hours=None but SHOULD
        # clear the stored value (revert to the configured default duration).
        if is_remote_event or remote_timer_hours is not None or not was_override_active:
            self.remote_timer_hours = remote_timer_hours
        # Issue #519: same guarded-overwrite treatment as remote_timer_hours above, so a
        # plain re-stamp doesn't clobber an already-known remote speed to None.
        if is_remote_event or remote_speed is not None or not was_override_active:
            self.remote_speed = remote_speed

        # Issue #731 Phase 5: real side effect (the writes above) already happened —
        # this dispatch call is purely the group-1 mirror-sync/audit-trail step.
        self.resolve_fan_fsm_state(
            kind=FanFsmEventKind.MANUAL_OVERRIDE_DETECTED,
            origin_state=_override_origin_state,
        )

        _LOGGER.info(
            "Fan override: set — manual fan change detected %s->%s, override active since %s,"
            " grace period starting%s%s%s",
            fan_before or "?",
            fan_after or "?",
            self.override_time,
            f" (RF remote timer: {self.remote_timer_hours}h)" if self.remote_timer_hours is not None else "",
            f" (RF remote speed: {self.remote_speed})" if self.remote_speed is not None else "",
            (
                f" (restored after restart: source={restored_from}, remaining={int(duration_override or 0)}s)"
                if restored_from
                else ""
            ),
        )
        if self.host.emit_event:
            _override_event: dict[str, Any] = {
                "fan_before": fan_before,
                "fan_after": fan_after,
                "override_active_since": self.override_time,
                "fan_device": _fan_device_label(self.host.config),
                "event_context_id": event_context_id,
                "remote_timer_hours": remote_timer_hours,
                "remote_speed": remote_speed,
            }
            if restored_from:
                _override_event["restored_from"] = restored_from
            self.host.emit_event("fan_manual_override", _override_event)
        from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind

        _trigger = "fan_manual_override"
        self.override_until = None
        if self.host.start_grace_period_action("manual", trigger=_trigger, duration_override=duration_override):
            self.override_until = self.host.parse_grace_end()
            self.host.resolve_override_grace_fsm_state(
                kind=_OGFEventKind.FAN_OVERRIDE_DETECTED if _whf_press else _OGFEventKind.HVAC_FAN_OVERRIDE_DETECTED
            )
        elif _replaced_pending:
            # grace 0: no grace starts, so FAN_OVERRIDE_DETECTED is not dispatched -- cancel the dropped pending
            # confirmation through the FSM (the confirm flag is FSM-owned) so it can never confirm later.
            self.host.resolve_override_grace_fsm_state(kind=_OGFEventKind.OVERRIDE_CANCELLED)

        # Issue #495: whole-house fan and HVAC are mutually exclusive — this was previously
        # only enforced for CA-initiated activation (activate()). A manually/remotely
        # detected WHF-on left the AC armed for the life of the override. Scoped to a WHOLE-HOUSE-fan press
        # (``_is_whf_press()``: WHOLE_HOUSE/BOTH and not the thermostat's own blower); the blower coexists with
        # the compressor by design, under every configuration (Issue #1163).
        if _whf_press:
            self.host.hass.async_create_task(self.suppress_hvac(reason=_R("reason_whf_manual_on_suppress")))

    def handle_fan_speed_observed(self, speed: str, is_remote_event: bool = True) -> None:
        """Record a remote-reported speed CHANGE that does not constitute a manual override
        (Issue #519).

        The coordinator's burst-classification logic (coordinator.fan_remote._async_flush_burst())
        routes a bare speed press here — instead of through handle_fan_manual_override() —
        specifically when the fan was ALREADY running before this interaction and no timer
        was also selected: the user adjusted speed only, which is a comfort preference, not
        "taking manual control" of an off fan. Deliberately a separate, small function rather
        than a branch/flag inside handle_fan_manual_override(): that function's entire
        contract is "arm an override" (sets override_active, starts grace, suppresses
        HVAC) — smearing a "don't actually override" path through it via a flag would mix two
        different outcomes into one already-complex function instead of keeping each
        single-purpose and independently testable.

        Does NOT touch override_active, grace, or HVAC suppression — display/
        observability only. This is the seam a future CA-initiated speed-comfort feature
        (adjusting WHF speed for comfort/energy reasons) would build on; no such feature
        exists yet.
        """
        self.remote_speed = speed
        _LOGGER.info("Fan remote speed observed (comfort-only, no override): %s", speed)
        if self.host.emit_event:
            self.host.emit_event(
                "fan_speed_observed",
                {
                    "speed": speed,
                    "fan_device": _fan_device_label(self.host.config),
                    "is_remote_event": is_remote_event,
                },
            )

    def on_fan_turned_off(
        self,
        fan_before: str = "",
        fan_after: str = "",
        event_context_id: str | None = None,
        hvac_fan: bool = False,
    ) -> None:
        """Handle the user turning the fan OFF — clears fan state and gates nat-vent re-activation (Issue #359).

        Unlike ``handle_fan_manual_override`` (which is for fan-ON and sets ``override_active``),
        this method DOES NOT set ``override_active``: that flag means "user turned fan on, CA backs
        off".  Fan-off instead starts a grace period so nat-vent is not immediately re-activated before
        conditions are verified.

        Args:
            fan_before: Fan state before the change (e.g. "on", "auto").
            fan_after: Fan state after the change (e.g. "off", "auto").
            event_context_id: The HA Context id of the triggering state-changed event, if
                any (Issue #482) — surfaced in the Activity Report payload as diagnostic
                provenance data.
        """
        # Issue #1164: which fan went off. The thermostat blower and the whole-house fan are different fans; an off
        # report from one must not end an override (or an RF timer) that belongs to the other.
        if (
            self.override_active
            and self.override_is_hvac_fan is not None
            and self.override_is_hvac_fan != bool(hvac_fan)
        ):
            _LOGGER.info(
                "Fan-off ignored: the active fan override belongs to the %s, not the %s that went off "
                "(fan=%s->%s remote_timer_hours=%s)",
                "thermostat fan" if self.override_is_hvac_fan else "whole-house fan",
                "thermostat fan" if hvac_fan else "whole-house fan",
                fan_before or "?",
                fan_after or "?",
                self.remote_timer_hours,
            )
            return
        # Issue #530: a fan-off arriving inside the settle window of a just-expired
        # RF-timer-linked grace is the tail of that SAME timer boundary, not a fresh
        # event — coalesce into whatever the post-grace reconcile already decided instead
        # of starting a brand-new fan-off grace (which the orphaned-grace watchdog cannot
        # distinguish from a genuinely stuck one) and re-litigating the whole decision
        # from scratch.
        # Issue #829 / #1205: CA always knows how a run should end. A selected RF timer is tracked by time and its
        # off is recognized by the settle window above. With no timer selected CA applies a default timer
        # (manual_grace_seconds) and at its expiry the reconcile either turns the fan off ITSELF (decision
        # "turn-off", CA's own command, never reaches this method) or keeps it as CA's own run (adopt-on). So any
        # fan-off CA did not command that falls outside the settle window came from a PERSON, and it starts the
        # normal fan-off grace below. #829 removed that grace to fix a misleading LABEL; the marker
        # (fan_manual_origin_unclosed, bound to a run, see arm_fan_manual_origin) now selects the label only.
        _settle_until = getattr(self, "timer_boundary_settle_until", None)
        _settle_active = _settle_until is not None and dt_util.now() <= _settle_until
        # Issue #1205: the occupant is acting on the fan, so a deferred-start fact is moot either way.
        self.discard_fan_manual_origin_pending("occupant_fan_off")
        # Issue #1212: the occupant owns the fan now, so any CA start OR stop deferred for the toggle floor is
        # abandoned, with or without a pending fact.
        self.clear_fan_deferral_record(None, "occupant_fan_off")
        # Issue #1205: label provenance only. The marker counts for the run it was armed for; a stale or unmatched
        # one is dropped and the plain fan-off wording is used. It NEVER suppresses or shortens the grace.
        _manual_origin = self._consume_fan_manual_origin()
        if _settle_active:
            self.timer_boundary_settle_until = None  # one-shot — consumed
            _LOGGER.info(
                "Fan turned off within the RF-timer boundary settle window (fan=%s->%s) —"
                " treating as the same timer session ending, not a new event",
                fan_before or "?",
                fan_after or "?",
            )
            if self.host.emit_event:
                self.host.emit_event(
                    "fan_cancel",
                    {
                        "fan_before": fan_before,
                        "fan_after": fan_after,
                        "trigger": "timer_boundary_settle",
                        "fan_device": _fan_device_label(self.host.config),
                        "event_context_id": event_context_id,
                    },
                )
            # Issue #731 Phase 5: origin_state captured before this block's writes, routed through
            # resolve_fan_fsm_state(). Kept distinct from USER_FAN_OFF: the settle branch deliberately does NOT
            # start a fresh fan-off grace and may route through natural_vent.exit_nat_vent() instead of
            # _clear_fan_flags_and_start_grace(). The nat-vent-active branch's real flag change happens
            # asynchronously inside the scheduled natural_vent.exit_nat_vent() task; the else branch's
            # active/on_since clear IS synchronous and is reflected in the post-state re-derivation.
            from .fan_fsm import FanFsmEventKind

            _settle_origin_state = self.lifecycle_state

            if self.host.natural_vent_active:
                # The post-grace reconcile adopted this fan as a nat-vent session moments ago (it was still
                # physically on when the grace's software clock expired) — let the single choke point for ending
                # a session decide pause-vs-restore against live sensor state, instead of starting a fresh
                # fan-off grace that only gets fought by the orphaned-grace watchdog.
                self.host.hass.async_create_task(
                    self.host.exit_nat_vent(
                        reason=_R("reason_fan_rf_timer_boundary", before=fan_before or "?", after=fan_after or "?")
                    )
                )
            else:
                # Reconcile didn't adopt the fan (or it was already off) — nothing further to reconcile; just make
                # sure the flags reflect reality.
                self.active = False
                self.on_since = None
                self.host.window_cooling.end_for_stopped_fan("timer_boundary_settle", "fan_flags_cleared")  # #1705

            self.resolve_fan_fsm_state(
                kind=FanFsmEventKind.TIMER_BOUNDARY_SETTLE,
                origin_state=_settle_origin_state,
            )
            return

        # Issue #1215: an occupant fan action -- past the wrong-fan and RF-timer settle returns, which are not.
        self.note_occupant_fan_action()

        if _manual_origin is not None:
            _LOGGER.info(
                "Fan turned off by occupant — holding fan off (fan_off grace); closes session from earlier manual"
                " fan-on: fan=%s->%s kind=%s run=%s started=%s armed_site=%s (Issue #829/#1205)",
                fan_before or "?",
                fan_after or "?",
                _manual_origin["kind"],
                _manual_origin["run"],
                _manual_origin["started"],
                _manual_origin["site"],
            )
        else:
            _LOGGER.info(
                "Fan turned off by occupant — holding fan off (fan_off grace): fan=%s->%s trigger=fan_off",
                fan_before or "?",
                fan_after or "?",
            )

        # override_active must NOT be set here (it is the "user turned fan ON" flag).
        # If it is somehow already True at this point that indicates a missed transition
        # elsewhere — clear it and warn so the inconsistency is visible in logs.
        if self.override_active:
            # Issue #731 Phase 5: origin_state captured before this block's writes —
            # routed through resolve_fan_fsm_state(). Mirrors
            # handle_fan_manual_override()/clear_fan_override()'s group-1 wiring shape.
            # Only this stale-override-clear branch of on_fan_turned_off() is wired
            # here — the settle/grace logic elsewhere in this method
            # (USER_FAN_OFF/TIMER_BOUNDARY_SETTLE kinds) is left for a later sub-phase.
            from .fan_fsm import FanFsmEventKind

            _override_origin_state = self.lifecycle_state

            _LOGGER.warning(
                "Fan turned off but _fan_override_active was True (stale override) — clearing. "
                "fan_before=%s fan_after=%s",
                fan_before or "?",
                fan_after or "?",
            )
            self.override_active = False
            self.override_until = None
            self.override_time = None
            self.whf_press_time = None
            self.remote_timer_hours = None
            self.remote_speed = None

            self.resolve_fan_fsm_state(
                kind=FanFsmEventKind.OVERRIDE_CLEARED,
                origin_state=_override_origin_state,
            )

        if self.host.emit_event:
            _cancel_payload: dict[str, Any] = {
                "fan_before": fan_before,
                "fan_after": fan_after,
                # Issue #1205: the trigger/label is the ONLY thing the manual-origin marker changes.
                "trigger": "manual_origin_carryforward" if _manual_origin is not None else "fan_off",
                "fan_device": _fan_device_label(self.host.config),
                "event_context_id": event_context_id,
            }
            if _manual_origin is not None:
                _cancel_payload["manual_origin_kind"] = _manual_origin["kind"]
                _cancel_payload["manual_origin_started"] = _manual_origin["started"]
            self.host.emit_event("fan_cancel", _cancel_payload)

        # Issue #1205: the SAME path for the plain and the marker-matched occupant off -- the fan-off grace (hold)
        # always starts, ends the nat-vent session (preserve_nat_vent_session=False), clears active/on_since.
        self._clear_fan_flags_and_start_grace(
            reason=_R("reason_fan_change", before=fan_before or "?", after=fan_after or "?"),
            trigger_label="fan_off",
            preserve_nat_vent_session=False,
        )
        # Issue #495: release any WHF HVAC suppression this session was holding (manual
        # override OR a nat-vent session the user stopped physically) and reclassify —
        # the fan is confirmed off by the very event that triggered this method.
        self.release_hvac_and_reclassify(
            reason=_R("reason_fan_off_by_user", before=fan_before or "?", after=fan_after or "?")
        )

    def _clear_fan_flags_and_start_grace(
        self,
        *,
        reason: str,
        trigger_label: str = "fan_off",
        preserve_nat_vent_session: bool = False,
        source: str = "manual",
        start_grace: bool = True,
    ) -> None:
        """Shared "fan confirmed off" flag-clearing + grace-period logic.

        Extracted so both a genuine user fan-off (``on_fan_turned_off()``, always ends the
        nat-vent session — the user made a real decision) and a physical-drift
        self-correction (``_reconcile_physical_drift()``, Issue #423 — CA's own belief was
        wrong, the session should survive so cycling-on logic can immediately re-evaluate) can
        share the mechanics without the drift-correction path silently killing a nat-vent
        session it never should have.

        Callers emit their own specific event (with a literal event-type string) before
        calling this — mirroring the established `natural_vent.exit_nat_vent()` pattern — so the static
        event-coverage check (`tests/test_activity_renderers.py`) can still find the literal,
        and so each caller's payload shape stays under its own control.

        Args:
            reason: Human-readable reason logged alongside the correction.
            trigger_label: `trigger` field on the grace period, for log/event correlation.
            preserve_nat_vent_session: When True, `natural_vent.active` is left untouched so
                the session survives the correction (Issue #423 drift-correction case). When
                False (the default, matching the original `on_fan_turned_off()` behavior), the
                session ends — a genuine fan-off is a real end-of-session signal.
            source: `source` field on the grace period — "manual" for a genuine user action,
                "automation" for a CA-internal correction (Issue #446: the drift-correction
                caller was previously hardcoded to "manual" here, making the Activity Report
                claim the user turned the fan off when CA corrected itself).

        ``start_grace=False`` (Issue #1050 / #1048 change 21): the fan command read-back retry
        clears the same flags but must NOT start a grace period -- the grace gates nat-vent
        re-activation, which would block the one retry the read-back exists to attempt.

        Issue #731 Phase 5: the SINGLE dispatch site for ``FanFsmEventKind.FLAGS_CLEARED_FOR_GRACE``
        — both real callers (``on_fan_turned_off()``'s genuine fan-off and
        ``_reconcile_physical_drift()``'s CORRECT branch) share this one dispatch rather
        than each dispatching their own. ``on_fan_turned_off()``'s normal fan-off path is
        deliberately left without its own ``USER_FAN_OFF`` dispatch for the same reason — its
        entire flag-clearing effect IS this method, so a second dispatch there would just
        report the same net state change twice for one logical event (see fan_fsm.py's own
        USER_FAN_OFF/FLAGS_CLEARED_FOR_GRACE docstring split for why they're distinct kinds
        in the first place).
        """
        # routed through resolve_fan_fsm_state(). Group-1 wiring: the real work below
        # (flag clear + grace-period start) is unchanged; the dispatch call is purely
        # the mirror-sync/audit-trail step.
        from .fan_fsm import FanFsmEventKind

        _clear_origin_state = self.lifecycle_state

        self.active = False
        self.on_since = None
        if not preserve_nat_vent_session:
            self.host.forget_nat_vent_session()
        # Issue #1705 (mirror): an economizer session cannot outlive its fan; ended here its next tick re-decides
        # (a start is still refused for the occupant's whole fan-off hold, #1205).
        self.host.window_cooling.end_for_stopped_fan(trigger_label, "fan_flags_cleared")

        _LOGGER.info(
            "Fan flags cleared (%s): _fan_active/_fan_on_since cleared, _natural_vent_active %s; %s",
            reason,
            "preserved" if preserve_nat_vent_session else "cleared",
            f"starting {trigger_label} grace period" if start_grace else "no grace period (read-back retry)",
        )

        # Restart min-runtime cycle scheduling (same as clear_fan_override does)
        self.host.hass.async_create_task(self.start_min_runtime_cycles())

        # Start grace period to gate nat-vent re-activation — same duration as manual grace
        # but with a distinct trigger string so logs/events are distinguishable.
        if start_grace:
            self.host.start_grace_period(source, trigger=trigger_label)

        self.resolve_fan_fsm_state(
            kind=FanFsmEventKind.FLAGS_CLEARED_FOR_GRACE,
            origin_state=_clear_origin_state,
        )

    def arm_fan_manual_origin(
        self, site: str, reason: str, *, kind: str = "takeover", started: str | None = None
    ) -> bool:
        """Arm the manual-origin marker (Issue #829) for the run that is live right now (Issue #1205).

        Issue #1205 (owner decision 2026-11-01): the marker is LABEL-ONLY. It selects the Activity Record wording
        of the occupant's later off and never decides whether the fan-off grace starts. ``kind`` is "takeover"
        (CA took over a running fan after an earlier manual fan-on) or "restart" (CA restarted the fan after its
        grace ended); ``started`` is the start time shown in the label (defaults to the run's stamp).

        The single writer of ``fan_manual_origin_unclosed``/``fan_manual_origin_run``: the marker is bound to
        ``on_since``, the stamp of the run being handed to CA, so it cannot outlive that run. Without a run
        identity nothing is armed (the occupant's later off then gets the normal fan-off grace). Idempotent for the
        same run.
        """
        run = self.on_since
        if run is None:
            if self.fan_manual_origin_unclosed:
                self.fan_manual_origin_unclosed = False
                self.fan_manual_origin_run = None
                self._fan_manual_origin_kind = None
                self._fan_manual_origin_started = None
                self._fan_manual_origin_site = None
            _LOGGER.info(
                "Fan manual-origin marker not armed, no live run to bind it to: site=%s reason=%s fan_active=%s",
                site,
                reason,
                self.active,
            )
            return False
        if self.fan_manual_origin_unclosed and self.fan_manual_origin_run == run:
            # Issue #1205: the newest arm for this run owns the label. Keeping the first kind/site made a later
            # clear_fan_override() re-arm (a "restart") read as the earlier "takeover".
            if (self._fan_manual_origin_kind, self._fan_manual_origin_site) == (kind, site):
                _LOGGER.debug("Fan manual-origin marker already armed: site=%s reason=%s run=%s", site, reason, run)
            else:
                _LOGGER.info(
                    "Fan manual-origin marker re-armed for the same run (label only): site=%s->%s kind=%s->%s "
                    "reason=%s run=%s (Issue #1205)",
                    self._fan_manual_origin_site,
                    site,
                    self._fan_manual_origin_kind,
                    kind,
                    reason,
                    run,
                )
                self._fan_manual_origin_kind = kind
                self._fan_manual_origin_site = site
                if started is not None:
                    self._fan_manual_origin_started = started
            return True
        self.fan_manual_origin_unclosed = True
        self.fan_manual_origin_run = run
        self._fan_manual_origin_kind = kind
        self._fan_manual_origin_started = started or run
        self._fan_manual_origin_site = site
        _LOGGER.info(
            "Fan manual-origin marker armed (label only): site=%s reason=%s kind=%s run=%s (Issue #829/#1205)",
            site,
            reason,
            kind,
            run,
        )
        return True

    def _clear_fan_manual_origin(self, reason: str) -> None:
        """Drop an armed marker because the occupant now owns the fan (Issue #1205, label only).

        Mirror of ``discard_fan_manual_origin_pending()``: that drops the not-yet-armed fact, this drops the
        armed, run-bound marker. Without it, a person who turns the fan on again (or selects a remote timer) on a
        run CA restarted, and later switches it off, was told "restarted after your grace ended" about a run that
        is theirs now. The off still starts the normal fan-off grace either way; only the wording is at stake.
        """
        if not self.fan_manual_origin_unclosed:
            return
        _LOGGER.info(
            "Fan manual-origin marker cleared: reason=%s kind=%s site=%s run=%s (Issue #1205)",
            reason,
            self._fan_manual_origin_kind,
            self._fan_manual_origin_site,
            self.fan_manual_origin_run,
        )
        self.fan_manual_origin_unclosed = False
        self.fan_manual_origin_run = None
        self._fan_manual_origin_kind = None
        self._fan_manual_origin_started = None
        self._fan_manual_origin_site = None

    def _consume_fan_manual_origin(self) -> dict[str, str | None] | None:
        """One-shot consume at the fan-off (Issue #829); the label provenance when the marker belongs to the run
        going off now, else None.

        Issue #1205: LABEL-ONLY. The marker is dropped either way and the caller starts the fan-off grace either
        way. A marker armed for another run, or with no identity, is stale: the caller uses the plain wording.
        """
        if not self.fan_manual_origin_unclosed:
            return None
        armed_run = self.fan_manual_origin_run
        current_run = self.on_since
        kind = self._fan_manual_origin_kind or "takeover"
        started = self._fan_manual_origin_started or armed_run
        site = self._fan_manual_origin_site
        self.fan_manual_origin_unclosed = False  # one-shot — consumed
        self.fan_manual_origin_run = None
        self._fan_manual_origin_kind = None
        self._fan_manual_origin_started = None
        self._fan_manual_origin_site = None
        if armed_run is not None and armed_run == current_run:
            _LOGGER.info(
                "Fan manual-origin marker consumed, run matched (label only): armed_run=%s current_run=%s",
                armed_run,
                current_run,
            )
            return {"kind": kind, "run": armed_run, "started": started, "site": site}
        _LOGGER.info(
            "Fan manual-origin marker discarded as stale (plain label): reason=%s armed_run=%s current_run=%s"
            " (Issue #1205)",
            "no_run_identity" if armed_run is None else "different_run",
            armed_run,
            current_run,
        )
        return None

    def raise_fan_manual_origin_pending(self, site: str, reason: str) -> None:
        """Record that a grace-expiry reactivation was deferred by the toggle floor (Issue #1205).

        Not a marker: no run exists yet, and the deferral may be abandoned. Bound to the recorded deferral and
        to the start count; ``_resolve_fan_manual_origin_pending_on_start()`` promotes it when the start applies.
        """
        applies_at = self.rate_limited_until
        if not isinstance(applies_at, datetime):
            return
        if self._fan_manual_origin_pending is not None and self._fan_manual_origin_pending[0] == applies_at:
            _LOGGER.debug(
                "Fan manual-origin pending already raised: site=%s reason=%s applies_at=%s", site, reason, applies_at
            )
            return
        self._fan_manual_origin_pending = (applies_at, self._fan_start_seq)
        _LOGGER.info(
            "Fan manual-origin pending raised, not armed until the deferred start applies: site=%s reason=%s "
            "applies_at=%s start_seq=%s (Issue #1205)",
            site,
            reason,
            dt_util.as_local(applies_at).strftime("%H:%M:%S"),
            self._fan_start_seq,
        )

    def clear_fan_deferral_record(
        self, direction: str | None, reason: str, *, applies_at: datetime | None = None
    ) -> bool:
        """Drop the toggle-floor deferral record when it is abandoned; the ONE choke point (Issue #1212).

        Occupant view: CA deferred a fan start/stop for the 5-minute toggle floor and then abandoned it (the window
        closed, the occupant used the fan, CA's own next request went the other way). Left behind, the whole-house-fan
        card kept "(on/off pending ...)" and a later unrelated start/stop logged "applying deferred ..." hours later.

        ``direction`` is "activate", "deactivate" or None (either). The record is cleared only when it matches; the
        optional ``applies_at`` additionally requires the recorded moment to be that one. Returns whether it cleared;
        a no-op (nothing recorded, other direction) is silent.

        Coupling: the #1205 pending manual-origin fact is bound to the "activate" record's ``applies_at``. Clearing
        that record drops the pending fact in the same step, so the two can never disagree (an orphaned pending could
        never be matched by a later start and would mislabel the occupant's fan-off).
        """
        recorded_dir = self.rate_limited_direction
        recorded_at = self.rate_limited_until
        if recorded_dir is None and recorded_at is None:
            return False
        if direction is not None and recorded_dir != direction:
            return False
        if applies_at is not None and recorded_at != applies_at:
            return False
        self.rate_limited_until = None
        self.rate_limited_direction = None
        _pending = self._fan_manual_origin_pending
        _pending_dropped = False
        if _pending is not None and recorded_dir == "activate" and _pending[0] == recorded_at:
            self._fan_manual_origin_pending = None
            _pending_dropped = True
        _LOGGER.info(
            "Fan toggle deferral record cleared: reason=%s direction=%s applies_at=%s pending_fact_dropped=%s"
            " (Issue #1212)",
            reason,
            recorded_dir,
            dt_util.as_local(recorded_at).strftime("%H:%M:%S") if isinstance(recorded_at, datetime) else recorded_at,
            _pending_dropped,
        )
        if _pending is not None and _pending_dropped:
            self._log_fan_manual_origin_pending_discarded(reason, _pending[0], True)
        return True

    def _expire_stale_fan_deferral_record(self, site: str) -> bool:
        """Drop a toggle-floor deferral record that is well past its ``applies_at`` (Issue #1247).

        Occupant view: the min-runtime cycle's refused-start retry (3600 s) or any unrelated start used to find an
        hour-old "activate" record and log "5-minute floor expired -- applying deferred activation" long after the
        fact. A record older than ``FAN_DEFERRAL_STALE_AFTER_S`` past its ``applies_at`` is not pending and not
        applied: it goes through ``clear_fan_deferral_record()`` (the ONE choke point), which drops the #1205
        pending manual-origin fact bound to it in the same step and logs. No fan or HVAC decision changes; the
        start/stop that follows runs as an ordinary one. Returns whether it cleared.
        """
        if not deferral_record_is_stale(self.rate_limited_until, dt_util.now()):
            return False
        return self.clear_fan_deferral_record(None, f"stale_past_applies_at:{site}")

    @staticmethod
    def _log_fan_manual_origin_pending_discarded(reason: str, applies_at: datetime, record_cleared: bool) -> None:
        """The single wording of the #1205 pending-discard line (tests and the debugging guide key on it)."""
        _LOGGER.info(
            "Fan manual-origin pending discarded: reason=%s applies_at=%s deferral_record_cleared=%s (Issue #1205)",
            reason,
            dt_util.as_local(applies_at).strftime("%H:%M:%S"),
            record_cleared,
        )

    def discard_fan_manual_origin_pending(self, reason: str) -> None:
        """Drop the pending fact and the abandoned deferral record it was raised for (Issue #1205)."""
        pending = self._fan_manual_origin_pending
        if pending is None:
            return
        self._fan_manual_origin_pending = None
        # The deferral record this pending was raised for is abandoned with it: left behind, a later unrelated
        # start would log "applying deferred activation" and the status card could show an activation pending.
        # Issue #1212: the record clear is the shared helper's (pending is already None here, so no recursion).
        _record_cleared = self.clear_fan_deferral_record("activate", reason, applies_at=pending[0])
        self._log_fan_manual_origin_pending_discarded(reason, pending[0], _record_cleared)

    def _resolve_fan_manual_origin_pending_on_start(
        self, *, deferral_applied_at: datetime | None, seq_before: int
    ) -> None:
        """Resolve the pending fact when a fan start has just landed (Issue #1205).

        Called by ``activate()`` on a successful start, right after the run is stamped and before any caller
        can change ``_paused_by_door`` -- so promotion does not depend on which caller's retry it was (the
        paused-reactivation helper, the idle-open re-evaluation, ...). The pending fact is promoted to the
        run-bound marker only when this start applied the very deferral it was raised for (``deferral_applied_at``
        equals the pending's ``applies_at``) and no other start happened since (``seq_before`` equals the count
        recorded with it). Any other start makes it stale. A refused or still-rate-limited attempt never gets
        here and leaves the pending untouched: it ends with the pause, the occupant's fan action, or the next
        start, and cannot be promoted by anything but its own deferral.
        """
        pending = self._fan_manual_origin_pending
        if pending is None:
            return
        if deferral_applied_at is None or deferral_applied_at != pending[0]:
            self.discard_fan_manual_origin_pending("start_not_the_deferred_one")
            return
        if pending[1] != seq_before:
            self.discard_fan_manual_origin_pending("other_start_since_raised")
            return
        self._fan_manual_origin_pending = None
        _LOGGER.info(
            "Fan manual-origin pending promoted, deferred start applied: applies_at=%s run=%s (Issue #1205)",
            dt_util.as_local(pending[0]).strftime("%H:%M:%S"),
            self.on_since,
        )
        self.arm_fan_manual_origin("deferred_reactivation_applied", "grace_expiry_reactivation_retry", kind="restart")

    def clear_fan_override(self, reason: str = "unspecified", *, announce: bool = True) -> None:
        """Clear the fan override flag (called at transition points, Issue #327).

        Idempotent: no-op if no override is currently active.
        After clearing, restarts the min-runtime cycle that was suspended when the
        override was set.

        Issue #1029: emits ``fan_override_cleared`` (reason, source, remote_timer_hours,
        active_since) when it actually clears, except for natural ``grace_expired`` (the
        ``grace_expired`` row already covers it) or when ``announce`` is False (the caller
        emits its own row).
        """
        if self.override_active:
            # Issue #1029: capture before the resets below wipe them.
            _cleared_remote_timer_hours = self.remote_timer_hours
            _cleared_active_since = self.override_time
            # Issue #731 Phase 5: origin_state captured before this block's writes —
            # routed through resolve_fan_fsm_state(). Mirrors
            # handle_fan_manual_override()'s group-1 wiring shape.
            from .fan_fsm import FanFsmEventKind

            _override_origin_state = self.lifecycle_state

            _LOGGER.info(
                "Fan override: cleared — reason=%s override active since %s, resuming CA fan control",
                reason,
                self.override_time,
            )
            # Issue #829: this override's grace expired while the fan is still physically running (fan_active True --
            # otherwise on_fan_turned_off() already handled the off and cleared this override itself) and it was never
            # tied to a real RF remote timer (remote_timer_hours is None): a default-duration manual override
            # falls back to the configured manual_grace_seconds. Mark that this still-running session traces back to
            # a manual fan-on so the occupant's later off is LABELED as closing that session. Issue #1205: label
            # only -- that later off always starts the normal fan-off grace.
            # Issue #1205: bound to the running run's on_since (stamped when CA started or adopted it, so
            # present whenever active is True here; an occupant-started run never sets active and never
            # reaches this arm). CA's own stop of this run never reaches the consume, so only that run's off counts.
            if self.active and self.remote_timer_hours is None:
                self.arm_fan_manual_origin(
                    "clear_fan_override",
                    f"override_expired_while_running reason={reason}",
                    kind="takeover",
                    started=self.override_time,
                )
            self.override_active = False
            self.override_until = None
            self.override_time = None
            self.whf_press_time = None
            self.remote_timer_hours = None
            self.remote_speed = None

            self.resolve_fan_fsm_state(
                kind=FanFsmEventKind.OVERRIDE_CLEARED,
                origin_state=_override_origin_state,
            )

            if announce and reason not in _FAN_CLEAR_SILENT_REASONS and self.host.emit_event:
                self.host.emit_event(
                    "fan_override_cleared",
                    {
                        "reason": reason,
                        "source": _override_event_source(reason),
                        "remote_timer_hours": _cleared_remote_timer_hours,
                        "active_since": _cleared_active_since,
                    },
                )

            # Restart the min-runtime cycle that was suspended when override was set
            self.host.hass.async_create_task(self.start_min_runtime_cycles())
            # Issue #495: release any WHF HVAC suppression this override was holding.
            # release_hvac_and_reclassify() itself checks physical fan state and no-ops
            # if the WHF is still running (e.g. grace expired but the timer hasn't) —
            # the post-grace fan reconcile owns that case instead.
            self.release_hvac_and_reclassify(reason=_R("reason_fan_override_cleared"))

    async def start_min_runtime_cycles(self) -> None:
        """Start rolling minimum fan runtime cycles (not clock-aligned).

        Called once at coordinator startup and when fan override is cleared.
        Cancels any existing cycle before starting a new one. The cycle
        start time is offset from the clock hour by however many seconds
        into the hour HA happened to start, so no two installs fire together.
        """
        self.stop_min_runtime_cycles()
        min_runtime = self.host.config.get(CONF_FAN_MIN_RUNTIME_PER_HOUR, DEFAULT_FAN_MIN_RUNTIME_PER_HOUR)
        if min_runtime <= 0 or self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) == FAN_MODE_DISABLED:
            return
        await self._cycle_on()

    def _defer_min_runtime_cycle(self, why: str) -> None:
        """Defer the min-runtime cycle start and retry it in ``WHF_SEALED_CYCLE_RETRY_S`` (Issues #1144, #1691):
        nothing is started and no "cycle running" flag is set, so the hour's minimum runtime is not lost."""
        _LOGGER.info(
            "Min-runtime cycle deferred: %s (retry in %ds) role=%s", why, WHF_SEALED_CYCLE_RETRY_S, self.host.role
        )

        @callback
        def _deferred_retry(_now: Any) -> None:
            self._fan_min_cycle_cancel = None
            self.host.spawn_whf_task(self._cycle_on())

        self._fan_min_cycle_cancel = self.host.call_later(WHF_SEALED_CYCLE_RETRY_S, _deferred_retry)

    def stop_min_runtime_cycles(self) -> None:
        """Cancel any pending min-runtime cycle timer and clear active flag."""
        if self._fan_min_cycle_cancel:
            self._fan_min_cycle_cancel()
            self._fan_min_cycle_cancel = None

        # Issue #731 Phase 5: origin_state captured before this method's write —
        # routed through resolve_fan_fsm_state(). Group-1 wiring (caller-already-
        # decided): the real write (below) is unchanged; the dispatch call is purely
        # the mirror-sync/audit-trail step.
        from .fan_fsm import FanFsmEventKind

        _stop_origin_state = self.lifecycle_state
        self.min_runtime_active = False

        self.resolve_fan_fsm_state(
            kind=FanFsmEventKind.MIN_RUNTIME_CYCLE_STOPPED,
            origin_state=_stop_origin_state,
        )

    async def _cycle_on(self) -> None:
        """Fan 'on' phase: activate fan, schedule off after min_runtime minutes.

        Architecture-reset Step 2: the decision now lives in
        desired_state.decide_fan_cycle_on() — this method owns actually calling
        activate() and scheduling the real async_call_later.
        """
        # Issue #731 Phase 5: routed through resolve_fan_fsm_state(). The FSM's
        # MIN_RUNTIME_CYCLE_ON transition computes the same outcome/delay
        # decide_fan_cycle_on() used to (fan_fsm.py wraps that same pure decision);
        # the actual activate() await and the fan_min_runtime_active/timer writes
        # stay in the shell below since transitions are synchronous.
        #
        # Issue #757 Step 2 fix: fan_fsm.py's _transition_on_min_runtime_cycle_on()
        # projects fan_active/fan_min_runtime_active=True onto to_state for the two
        # ACTIVATE outcomes (modeling what activate() below is ABOUT to do) —
        # _apply_fan_fsm_state() then writes that projection into active
        # immediately, before activate() itself runs. That pre-empts
        # activate()'s own idempotency guard (`if active: return
        # ALREADY_IN_STATE`), so the real command below silently no-ops (confirmed
        # via tests/test_fan_control.py::TestMinFanRuntime once this dispatch became
        # unconditional). This dispatch is kept only for its outcome/delay return
        # value and mirror-sync bookkeeping — the two fields it might have written
        # are restored to their pre-dispatch values so the real writes below (via
        # activate() and the explicit min_runtime_active= True lines) are
        # the sole source of truth for this call, matching every other "Group 1"
        # call site's real-write-owns-state discipline.
        from .fan_fsm import FanFsmEventKind

        _cycle_on_origin_state = self.lifecycle_state
        _fan_active_before = self.active
        _fan_min_runtime_active_before = self.min_runtime_active

        _cycle_on_transition = self.resolve_fan_fsm_state(
            kind=FanFsmEventKind.MIN_RUNTIME_CYCLE_ON,
            origin_state=_cycle_on_origin_state,
        )
        self.active = _fan_active_before
        self.min_runtime_active = _fan_min_runtime_active_before
        outcome = _cycle_on_transition.cycle_outcome
        delay = _cycle_on_transition.cycle_delay_seconds

        if outcome in (FanCycleOutcome.DISABLED, FanCycleOutcome.OVERRIDE_SUSPENDED):
            return

        # Issue #1144 (owner decision 10): the min-runtime cycle runs for whole-house-fan-only installs
        # only while a window is open. A FAN_MODE_BOTH install still cycles its HVAC blower (the WHF leg
        # is skipped inside activate()); FAN_MODE_HVAC is unaffected. Retry later, never give up.
        if (
            outcome in (FanCycleOutcome.ACTIVATE_ALWAYS_ON, FanCycleOutcome.ACTIVATE_WITH_OFF_TIMER)
            and self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) == FAN_MODE_WHOLE_HOUSE
            and self.host.whf_safety.start_blocked_by_sealed_house()
        ):
            self._defer_min_runtime_cycle("house sealed, whole-house fan runs only with a door/window open")
            return

        # Issue #1691 (#1507 H1): a whole-house-fan install's min-runtime cycle pulls outdoor air through the open
        # window; on a humid spell it waits like the sealed-house deferral above. Scope differs from the economizer
        # and cycling-on guards on purpose: those run only as part of a window-ventilation session (air in through
        # the window, whatever moves it), while a blower install's min-runtime cycle runs with the windows shut and
        # only recirculates indoor air, so it is left to the H2 HVAC-fan restrict.
        if (
            outcome in (FanCycleOutcome.ACTIVATE_ALWAYS_ON, FanCycleOutcome.ACTIVATE_WITH_OFF_TIMER)
            and self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) == FAN_MODE_WHOLE_HOUSE
            and self.host.humid_air_blocks_fan_start(starter="min_runtime")
        ):
            self._defer_min_runtime_cycle("humid outdoor air")
            return

        # Issue #1867: the same whole-house-fan scope for the user's "Outdoor air not suitable" entity.
        if (
            outcome in (FanCycleOutcome.ACTIVATE_ALWAYS_ON, FanCycleOutcome.ACTIVATE_WITH_OFF_TIMER)
            and self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) == FAN_MODE_WHOLE_HOUSE
            and self.host.outdoor_air_blocks_fan_start(starter="min_runtime")
        ):
            self._defer_min_runtime_cycle("outdoor air not suitable")
            return

        # Issue #1205: the occupant's fan-off hold also holds off the min-runtime cycle (it restarts when the person
        # switches the fan off, and used to switch the fan back on inside the hold). Same shape as the sealed-house
        # deferral above: nothing is started and no "cycle running" flag is set; the cycle retries when the hold ends,
        # so the hour's minimum runtime is not lost.
        if outcome in (FanCycleOutcome.ACTIVATE_ALWAYS_ON, FanCycleOutcome.ACTIVATE_WITH_OFF_TIMER) and (
            self.off_hold_active()
        ):
            # The retry is keyed on the hold's OWN deadline (it outlives the fan-off grace when a thermostat override
            # replaced it), not on whichever grace is running.
            _retry_s: float = WHF_SEALED_CYCLE_RETRY_S
            try:
                _hold_end = self.off_hold_until
                if _hold_end is not None:
                    _retry_s = max(30.0, (_hold_end - dt_util.now()).total_seconds() + 5.0)
            except TypeError, ValueError, AttributeError:
                _retry_s = WHF_SEALED_CYCLE_RETRY_S
            _LOGGER.info(
                "Min-runtime cycle deferred: occupant's fan-off hold active (retry in %ds) role=%s",
                round(_retry_s),
                self.host.role,
            )

            @callback
            def _hold_retry(_now: Any) -> None:
                self._fan_min_cycle_cancel = None
                self.host.spawn_whf_task(self._cycle_on())

            self._fan_min_cycle_cancel = self.host.call_later(_retry_s, _hold_retry)
            return

        # Issue #1587: a blower balancing test or balancing run runs the blower: the cycle waits for it (its minutes
        # count, below)
        if outcome in (FanCycleOutcome.ACTIVATE_ALWAYS_ON, FanCycleOutcome.ACTIVATE_WITH_OFF_TIMER) and getattr(
            self, "_blower_trial_running", False
        ):
            self._defer_min_runtime_cycle("a blower balancing test or run is running")
            return
        if outcome is FanCycleOutcome.ACTIVATE_WITH_OFF_TIMER and delay is not None:
            # Issue #1587: blower test and balancing minutes of the last hour count toward the minimum runtime
            _credit_s = self.blower_trial_credit_s(dt_util.now()) if getattr(self, "_blower_trial_spans", None) else 0.0
            if _credit_s >= delay:
                _LOGGER.info(
                    "Min-runtime cycle satisfied by blower tests: credit=%ds needed=%ds (next check in %ds) role=%s",
                    round(_credit_s),
                    round(delay),
                    _MIN_RUNTIME_REFUSED_RETRY_S,
                    self.host.role,
                )

                @callback
                def _credited_retry(_now: Any) -> None:
                    self._fan_min_cycle_cancel = None
                    self.host.spawn_whf_task(self._cycle_on())

                self._fan_min_cycle_cancel = self.host.call_later(_MIN_RUNTIME_REFUSED_RETRY_S, _credited_retry)
                return
            if _credit_s > 0:
                _LOGGER.info(
                    "Min-runtime cycle shortened by blower tests: credit=%ds on=%ds role=%s",
                    round(_credit_s),
                    round(max(_MIN_RUNTIME_MIN_ON_S, delay - _credit_s)),
                    self.host.role,
                )
                delay = max(_MIN_RUNTIME_MIN_ON_S, delay - _credit_s)

        if outcome in (FanCycleOutcome.ACTIVATE_ALWAYS_ON, FanCycleOutcome.ACTIVATE_WITH_OFF_TIMER):
            _start = await self.activate(reason="min_runtime_cycle")
            if _start in _FAN_START_NOT_APPLIED_RESULTS:
                # Issue #1205 (C-b): the start was refused (a hold, an override, no working fan), so the cycle is NOT
                # running: the "cycle running" flag stays False and no off phase is scheduled for a fan that never
                # started. Retry the start next hour, which is also the cycle's own cadence.
                _LOGGER.info(
                    "Min-runtime cycle start not applied: result=%s (retry in %ds) role=%s",
                    _start.value,
                    _MIN_RUNTIME_REFUSED_RETRY_S,
                    self.host.role,
                )

                @callback
                def _refused_retry(_now: Any) -> None:
                    self._fan_min_cycle_cancel = None
                    self.host.spawn_whf_task(self._cycle_on())

                self._fan_min_cycle_cancel = self.host.call_later(_MIN_RUNTIME_REFUSED_RETRY_S, _refused_retry)
                return
            self.min_runtime_active = True
            if outcome is FanCycleOutcome.ACTIVATE_ALWAYS_ON:
                return

            @callback
            def _turn_off(_now: Any) -> None:
                self._fan_min_cycle_cancel = None
                self.host.hass.async_create_task(self._cycle_off())

            self._fan_min_cycle_cancel = self.host.call_later(
                cast(float, delay), _turn_off
            )  # set for WITH_OFF_TIMER (decide_fan_cycle_on)
            return

        # outcome is RETRY_LATER — fan already running for another reason
        @callback
        def _retry(_now: Any) -> None:
            self._fan_min_cycle_cancel = None
            self.host.hass.async_create_task(self._cycle_on())

        self._fan_min_cycle_cancel = self.host.call_later(
            cast(float, delay), _retry
        )  # set for RETRY_LATER (decide_fan_cycle_on)

    async def _cycle_off(self) -> None:
        """Fan 'off' phase: deactivate fan, schedule next on after wait period.

        Architecture-reset Step 2: the decision now lives in
        desired_state.decide_fan_cycle_off().
        """
        # Issue #731 Phase 5: routed through resolve_fan_fsm_state(). Same shape as
        # _cycle_on() above — the FSM's MIN_RUNTIME_CYCLE_OFF transition computes
        # the same should_deactivate/wait_seconds decide_fan_cycle_off() used to; the
        # actual deactivate() await and timer scheduling stay in the shell.
        #
        # Issue #757 Step 2 fix: same premature-projection hazard as _cycle_on()
        # above — fan_fsm.py's _transition_on_min_runtime_cycle_off() projects
        # fan_active/fan_min_runtime_active=False onto to_state when
        # should_deactivate=True, before deactivate() below has actually run.
        # Restore both fields to their pre-dispatch values so the real writes
        # (deactivate()'s own ground-truth write and the explicit
        # min_runtime_active=False line) are the sole source of truth.
        from .fan_fsm import FanFsmEventKind

        _cycle_off_origin_state = self.lifecycle_state
        _fan_active_before = self.active
        _fan_min_runtime_active_before = self.min_runtime_active

        _cycle_off_transition = self.resolve_fan_fsm_state(
            kind=FanFsmEventKind.MIN_RUNTIME_CYCLE_OFF,
            origin_state=_cycle_off_origin_state,
        )
        self.active = _fan_active_before
        self.min_runtime_active = _fan_min_runtime_active_before
        should_deactivate = _cycle_off_transition.cycle_should_deactivate
        wait_sec = _cycle_off_transition.cycle_delay_seconds

        if should_deactivate and (self.host.window_cooling.session_active or self.host.natural_vent_active):
            # Issue #1705 (mirror): window cooling or natural ventilation has taken this blower over during the run.
            # The cycle ends, but the fan is theirs now: stopping it would cut their free cooling.
            self.min_runtime_active = False
            _LOGGER.info(
                "Min-runtime cycle ended: fan left running, taken over by %s role=%s",
                "economizer" if self.host.window_cooling.session_active else "nat-vent",
                self.host.role,
            )
        elif should_deactivate:
            self.min_runtime_active = False
            if await self.deactivate(reason="min_runtime_cycle_complete") is FanCommandResult.DRY_RUN:
                # Issue #1304: observe-only sent no stop, so the cycle's run is still going.
                self.min_runtime_active = True

        @callback
        def _turn_on(_now: Any) -> None:
            self._fan_min_cycle_cancel = None
            self.host.hass.async_create_task(self._cycle_on())

        self._fan_min_cycle_cancel = self.host.call_later(
            cast(float, wait_sec), _turn_on
        )  # decide_fan_cycle_off always returns it

    async def reconcile(
        self,
        *,
        indoor: float | None,
        outdoor: float | None,
        thermostat_fan_running: bool,
        any_sensor_open: bool,
        trigger: str = "startup",
        recent_hvac_session_ended: bool = False,
        remote_timer_provenance: tuple[float, float] | None = None,
        thermostat_blower_phase: bool = False,
    ) -> None:
        """Reconcile fan state on HA startup / coalesce window (Issue #327).

        Called by the coordinator's _do_startup_coalesce after classification runs.
        Ensures a running fan always has an explicit owner — never silent limbo.

        Decision logic:
        - thermostat_fan_running False → ``no-fan``: ensure all fan flags are clean.
        - nat-vent eligible (any_sensor_open AND outdoor < indoor AND nat-vent gate passes)
          → ``adopt-on``: set active=True, natural_vent.active=True, start backstop.
        - else fan is running but not warranted → ``turn-off``: deactivate per archetype.

        Args:
            indoor:               Current indoor temperature in °F (None = unavailable).
            outdoor:              Current outdoor temperature in °F (None = unavailable).
            thermostat_fan_running: The archetype-appropriate "is a fan physically running"
                                    ground-truth signal (Issue #423). Despite the name, this is
                                    NOT always the thermostat's own fan_mode/hvac_action —
                                    callers resolve it via
                                    coordinator.fan.running_for_reconcile(),
                                    which uses the thermostat's attributes for FAN_MODE_HVAC but
                                    the real configured WHF entity's physical state
                                    (fan.physical_state()) for FAN_MODE_WHOLE_HOUSE, since
                                    those are physically separate devices. A prior version of
                                    every caller here always used the thermostat's attributes
                                    regardless of archetype, which could "adopt" a whole-house
                                    fan session based on an unrelated thermostat-internal fan
                                    blip while the real WHF was off (Issue #423).
            any_sensor_open:      True when at least one door/window sensor is open.
            trigger:               Which of the 4 call sites invoked this reconcile — used only
                                    in log/reason strings (Issue #530). This method is called from
                                    a genuine HA restart (``"ha_restart"``), the periodic 30-min
                                    untracked-fan backstop (``"backstop_30min"``), a live
                                    thermostat hvac_action transition (``"thermostat_state_change"``),
                                    and every grace-period expiry (``"post_grace_expiry"``) — the
                                    reason string previously hardcoded "startup reconcile" for all
                                    four, which read as a phantom HA restart when none of the other
                                    three triggers fired. Defaults to ``"startup"`` for any caller
                                    that doesn't pass one explicitly.
            recent_hvac_session_ended: True when this reconcile was triggered by a thermostat
                                    ``hvac_action`` transition directly out of ``cooling``/
                                    ``heating`` into ``fan`` — the normal internal post-compressor
                                    blower phase, not an out-of-band fan appearance. When True,
                                    the "no-fan" branch below releases any stranded WHF
                                    suppression but never force-writes an HVAC mode change,
                                    since a legitimate active/just-finished cooling or heating
                                    session must never be interrupted by this reconcile
                                    (Issue #618).
            remote_timer_provenance: ``(remaining_seconds, token_hours)`` from the coordinator's
                                    live read of the RF remote entity's still-unexpired
                                    re-announced timer token (Issue #677), or None. Pre-filtered
                                    to "still valid" by the caller — this method does not
                                    re-check expiry. None (the default, and the case for every
                                    pre-#677 caller) leaves this method's behavior byte-for-byte
                                    identical to before Issue #677.
        """
        # Issue #561: reentrancy guard — this method is called from 4 independent sites
        # with no coordination between them. Two overlapping calls previously each
        # independently reached the "adopt-on" branch below and each started their own
        # self-rescheduling backstop timer, leaving one permanently uncancellable and
        # ticking forever in parallel with the other (root cause of the WHF activating
        # while all windows were closed, hours after the legitimate session had ended).
        # A concurrent call simply skips this tick — the caller that lost the race gets
        # another chance on its own next trigger.
        if self._reconcile_fan_in_progress:
            _LOGGER.debug("reconcile_fan_on_startup: skipping — already in progress (trigger=%s)", trigger)
            return
        if self.ca_circulation_owns_blower():
            # Issue #1545: the running blower is Climate Advisor's own fireplace circulation (or, Issue #1587, a blower
            # balancing test), not an untracked fan.
            _LOGGER.debug(
                "reconcile_fan_on_startup: skipping — the blower is Climate Advisor's circulation (trigger=%s)", trigger
            )
            return
        self._reconcile_fan_in_progress = True
        try:
            await self._reconcile_locked(
                indoor=indoor,
                outdoor=outdoor,
                thermostat_fan_running=thermostat_fan_running,
                any_sensor_open=any_sensor_open,
                trigger=trigger,
                recent_hvac_session_ended=recent_hvac_session_ended,
                remote_timer_provenance=remote_timer_provenance,
                thermostat_blower_phase=thermostat_blower_phase,
            )
        finally:
            self._reconcile_fan_in_progress = False

    def _blower_is_thermostat_initiated(
        self, thermostat_fan_running: bool, nat_vent_eligible: bool, any_sensor_open: bool
    ) -> bool:
        """Reconcile's view of the shared classifier (see ``is_thermostat_schedule_blower``)."""
        if not thermostat_fan_running or nat_vent_eligible or any_sensor_open:
            return False  # open sensor: door/window pause + lockout paths (#790/#984) keep ownership of the decision
        return self.is_thermostat_schedule_blower()

    def is_thermostat_schedule_blower(self) -> bool:
        """THE classifier: the running blower is the thermostat's own schedule, with no CA record behind it.

        Shared by reconcile (observe-only gate), the fan status computation and the untracked-fan
        event/backstop block, so the three can never disagree. Live thermostat attributes decide the
        origin (hvac_action "fan" with an inactive fan_mode attribute); a fan_mode attribute that reads
        active with no CA command is somebody's manual change -- NOT the thermostat's schedule.
        """
        if self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED) not in (FAN_MODE_HVAC, FAN_MODE_BOTH):
            return False  # WHF-only: the signal is the real fan entity, not a thermostat schedule
        cs = self.host.hass.states.get(self.host.climate_entity)
        if cs is None or not is_thermostat_schedule_signal(
            cs.attributes.get("fan_mode", ""),
            cs.attributes.get("hvac_action", ""),
            profile=self.host.fan_profile(),
        ):
            return False
        if self.active or self.host.natural_vent_active or self.override_active:
            return False
        if self.command_pending:
            return False
        if self.recent_command and self.recent_command(threshold_seconds=30.0):
            return False
        # BOTH: a physically-running whole-house fan is a CA-controllable device, not the thermostat's schedule.
        return not (self.physical_state is not None and self.physical_state() is True)

    def _observed_fan_payload(self) -> dict[str, Any]:
        cs = self.host.hass.states.get(self.host.climate_entity)
        return {
            "fan_mode_config": self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED),
            "thermostat_fan_mode": str(cs.attributes.get("fan_mode", "")) if cs is not None else "",
            "hvac_action": str(cs.attributes.get("hvac_action", "")) if cs is not None else "",
        }

    def note_observed_fan_started(self) -> None:
        """A thermostat blower CA did not command started (once per start edge)."""
        if self._observed_fan_since is not None:
            return
        self._observed_fan_since = dt_util.now()
        origin = self._observed_fan_origin_hint or "unknown"
        self._observed_fan_origin_hint = None
        if self.host.emit_event:
            self.host.emit_event("fan_observed_started", {"origin": origin, **self._observed_fan_payload()})

    def note_observed_fan_stopped(self) -> None:
        """The observed thermostat blower stopped (once per stop edge)."""
        since, self._observed_fan_since = self._observed_fan_since, None
        if since is None:
            return
        minutes = round(max(0.0, seconds_since(since, now=dt_util.now())) / 60.0, 1)
        if self.host.emit_event:
            self.host.emit_event("fan_observed_stopped", {"duration_minutes": minutes, **self._observed_fan_payload()})

    async def _release_orphaned_hvac_fan(self) -> None:
        """Issue #1103: fan control was disabled while CA owned the thermostat blower -- hand it back once."""
        if self.host.refuse_if_shut_down("release orphaned HVAC fan"):
            return
        entity = self.hvac_fan_session_thermostat()  # Issue #1546: the blower Climate Advisor left on
        cs = self.host.hass.states.get(entity)
        if cs is None:
            return
        profile = self.host.fan_profile_for(entity)
        attr = str(cs.attributes.get("fan_mode", ""))
        if not is_thermostat_fan_physically_active(attr, "", profile=profile):
            return
        target = resolve_fan_mode_command(cs.attributes.get("fan_modes"), "off", profile=profile)
        if target is None:
            return
        if self.host.dry_run is True:
            # Issue #1108 (D1 skip-and-clear): observe-only -- leave the blower as it is. The caller
            # already cleared the one-shot pending flag, so the release is dropped, not deferred:
            # after observe-only the running fan may well be the occupant's own choice.
            _LOGGER.info(
                "[DRY RUN] Would release CA-owned HVAC fan left on from previous configuration"
                " (fan_mode %s -> %s) role=%s",
                attr,
                target,
                self.host.role,
            )
            if self.host.emit_event:
                self.host.emit_event(
                    "fan_orphan_released", {"old_fan_mode": attr, "command_sent": None, "dry_run": True}
                )
            return
        _LOGGER.info(
            "Releasing CA-owned HVAC fan left on from previous configuration (fan_mode %s -> %s)", attr, target
        )
        if self.host.emit_event:
            self.host.emit_event("fan_orphan_released", {"old_fan_mode": attr, "command_sent": target})
        await self.send_hvac_fan_mode(entity, target, blocking=True)

    async def _reconcile_locked(
        self,
        *,
        indoor: float | None,
        outdoor: float | None,
        thermostat_fan_running: bool,
        any_sensor_open: bool,
        trigger: str,
        recent_hvac_session_ended: bool = False,
        remote_timer_provenance: tuple[float, float] | None = None,
        thermostat_blower_phase: bool = False,
    ) -> None:
        """Body of reconcile(), run under its reentrancy guard (Issue #561)."""
        fan_mode = self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        archetype = fan_mode

        # Issue #677: a live-re-announced, still-unexpired RF remote timer takes priority
        # over the adopt-on/turn-off nat-vent logic below. Without this, the natural
        # hardware shutoff hours later is read as a fresh, unexplained manual action by
        # on_fan_turned_off() (a brand-new 3-hour "manual" grace, blocking nat-vent
        # reactivation despite favorable outdoor air) — this restores the SAME grace CA
        # would have already been honoring had the restart not wiped its in-memory
        # bookkeeping, sized to the timer's remaining duration. Only acts when the fan is
        # still physically running; if it already read off, provenance is provided but
        # deliberately ignored here — falls through to the unchanged turn-off/no-op path.
        # When remote_timer_provenance is None (every pre-#677 caller, and every restart
        # with no live remote timer token), this branch is skipped entirely and the rest of
        # this method is byte-for-byte unchanged from before Issue #677.
        #
        # Issue #1045: a persisted ``fan_manual_override`` grace (no RF token — e.g. a
        # physical/remote turn-on with no timer) is the second provenance source for this
        # same branch. The stash is consumed on the first reconcile call regardless of
        # outcome, so it can never re-arm later against a different fan state.
        self._reconcile_rearmed_override = False
        _rearm: tuple[float, float | None] | None = None
        _rearm_source = ""
        _pending_end = self.pending_override_rearm_end
        self.pending_override_rearm_end = None
        if remote_timer_provenance is not None:
            _rearm = (remote_timer_provenance[0], remote_timer_provenance[1])
            _rearm_source = "rf_timer"
        elif _pending_end is not None:
            _pending_dt = dt_util.parse_datetime(_pending_end)
            _pending_remaining = (_pending_dt - dt_util.now()).total_seconds() if _pending_dt is not None else 0.0
            if _pending_remaining <= 0:
                _LOGGER.info(
                    "Fan override restore dropped: reason=expired_while_down ends=%s (archetype=%s)",
                    _pending_end,
                    archetype,
                )
            elif not thermostat_fan_running:
                _LOGGER.info(
                    "Fan override restore dropped: reason=fan_off_while_down remaining=%.0fs (archetype=%s)",
                    _pending_remaining,
                    archetype,
                )
            else:
                _rearm = (_pending_remaining, None)
                _rearm_source = "persisted"
        if _rearm is not None and thermostat_fan_running:
            # Issue #882: never re-arm a WHF override against a sealed house — the
            # RF-remote timer surviving a restart doesn't change the sealed-house
            # invariant. any_sensor_open is already supplied by the caller as a live
            # read; check it before re-arming instead of only after (which would leave
            # the fan running under a freshly re-armed override with nothing watching
            # for a sensor that's already closed).
            if not any_sensor_open:
                _LOGGER.warning(
                    "Fan reconcile: restored override (source=%s) still valid at restart but all"
                    " monitored sensors are closed — asking the WHF safety enforcer instead of"
                    " re-arming the sealed-house-unsafe override (archetype=%s)",
                    _rearm_source,
                    archetype,
                )
                # Issue #1144: the enforcer replaces the hand-written copy of the stop that used to
                # live here. The reconcile already knows the fan is running (assume_running covers an
                # install whose ground truth is unreadable); when the enforcer declines to stop
                # (zero configured sensors, an unknown sensor inside its 60 s benefit of the doubt),
                # fall through to the normal re-arm.
                if (
                    await self.host.whf_safety.enforce_locked(
                        "restart_reconcile", sealed_confirmed=True, assume_running=True
                    )
                    is not None
                ):
                    return
            _remaining_seconds, _token_hours = _rearm
            _LOGGER.info(
                "Fan reconcile: restored override still valid at restart (source=%s, token=%s,"
                " %.0fs remaining) and fan is still running — re-arming manual override"
                " instead of treating this as an unexplained fan state (archetype=%s)",
                _rearm_source,
                f"{_token_hours}h" if _token_hours is not None else "none",
                _remaining_seconds,
                archetype,
            )
            self.handle_fan_manual_override(
                fan_before="on",
                fan_after="on",
                duration_override=_remaining_seconds,
                remote_timer_hours=_token_hours,
                is_remote_event=_rearm_source == "rf_timer",
                restored_from=_rearm_source,
                # Issue #1170: the override's fan identity is not persisted -- derive it from the configured fan.
                # hvac_fan: only the thermostat blower can be overridden; whole_house_fan: only the WHF (the
                # thermostat blower is not CA's fan there, Issue #1197). `both` keeps the prior default.
                hvac_fan=fan_mode == FAN_MODE_HVAC,
            )
            self._reconcile_rearmed_override = True
            return

        if not fan_control_enabled(fan_mode):
            # No fan configured: thermostat blower is not ours. Clear fan-lifecycle flags only;
            # nat-vent session flags (natural_vent.active/natural_vent.soft_start) are untouched.
            self.active = False
            self.on_since = None
            _LOGGER.info(
                "Fan reconcile: thermostat_fan_running=%s decision=not-applicable archetype=%s trigger=%s",
                thermostat_fan_running,
                archetype,
                trigger,
            )
            if thermostat_fan_running:
                self.note_observed_fan_started()
            if self.release_orphan_fan_pending:
                self.release_orphan_fan_pending = False
                await self._release_orphaned_hvac_fan()
            return

        if not thermostat_fan_running:
            # Issue #733: thermostat_fan_running is a live hass.states.get() read taken
            # by the caller — if CA itself issued a fan command in the last 30s (e.g.
            # _do_startup_coalesce() activating nat-vent for an open window a moment
            # before calling reconcile in the same pass), the physical entity may not
            # have reported the new state back to HA yet. Without this guard, that stale
            # read looked identical to "the fan is genuinely off" and clobbered the
            # just-made decision — the WHF kept running the physical relay while CA's own
            # flags said inactive, so nothing thermostatically managed it afterward.
            # Reuses the exact guard _reconcile_physical_drift() already applies to
            # the same class of stale-read-vs-fresh-command race (automation.py ~9319).
            if self.recent_command and self.recent_command(threshold_seconds=30.0):
                _LOGGER.info(
                    "Fan reconcile: thermostat_fan_running=False but a fan command was issued"
                    " in the last 30s — deferring to that fresh command instead of this stale"
                    " physical read (archetype=%s, trigger=%s)",
                    archetype,
                    trigger,
                )
                return

            # Fan is off — ensure CA flags are clean (defence in depth), and release any
            # stranded WHF HVAC suppression left over from a session that ended without
            # a matching deactivate() call (Issue #405). Without this, a nat-vent
            # cycling-off (restore_hvac=False, by design) followed by a coalesce boundary
            # that observes the fan already off would clear natural_vent.active here but
            # leave pre_fan_hvac_mode stranded non-None forever, permanently blocking
            # every future HVAC write via owns_hvac() with no recovery path.
            #
            # Issue #731 Phase 5: deliberately NOT routed through resolve_fan_fsm_state()
            # (fan_fsm.py's STARTUP_RECONCILE event kind), even though this call site is
            # STARTUP_RECONCILE's real production origin per fan_fsm.py's own docstring.
            # This write group spans TWO independent lifecycles: active/on_since
            # are fan-lifecycle fields, but natural_vent.active/natural_vent.soft_start belong
            # to nat-vent's own lifecycle (fan_fsm.py's module docstring explicitly notes
            # natural_vent_active is read here only as a cross-lifecycle boolean, not a
            # field this FSM derives). _apply_fan_fsm_state() only ever writes
            # active/override_active/min_runtime_active/pre_fan_hvac_mode
            # (None-clear) — it does not and should not own natural_vent.active/
            # natural_vent.soft_start. Routing this write group through the dispatcher would
            # silently drop the nat-vent-side flag changes once _fan_fsm_authoritative
            # flips True (the FSM branch would apply only the fan-side quarter of this
            # reconcile decision), a correctness regression waiting for a future phase.
            # Stays a direct write.
            #
            # Issue #949: this used to unconditionally set active = False here,
            # which meant the deactivate() call immediately below always tripped its
            # own idempotency guard (active already reads False -> ALREADY_IN_STATE
            # early return), so the real fan_deactivated event emission further down that
            # function could never fire from this call site — every physical fan-off this
            # branch correctly detected went completely unrecorded in the Activity Report.
            # The fix is NOT to force this flag to True either (that produced a spurious
            # fan_deactivated event on every ordinary restart where the fan was never
            # running, breaking test_no_fan_and_nothing_stranded_is_a_true_noop's "must
            # not issue a spurious HVAC write or Activity Log event on every ordinary
            # restart" invariant). Instead, simply don't write this flag at all — let
            # deactivate() see whatever active already holds:
            #   - A real CA-tracked session was active and the physical fan has now gone
            #     off -> active is already True -> the guard doesn't trip -> normal
            #     path runs -> fan_deactivated fires correctly (fixes the reported gap).
            #   - Nothing was ever active (ordinary restart, the common case) ->
            #     active is already False -> the guard correctly no-ops, exactly as
            #     before -> no spurious event.
            # Verified deactivate()'s pre_fan_hvac_mode release/restore logic is
            # identical on both its early-return and normal paths regardless of which one
            # runs (both guard on `release_suppression and pre_fan_hvac_mode is not
            # None`, and only write a restored mode when `restore_hvac` is True) — so this
            # branch's stranded-HVAC-suppression release still works correctly either way.
            self.on_since = None
            self.host.forget_nat_vent_session()
            decision = "no-fan"
            _LOGGER.info(
                "Fan reconcile: thermostat_fan_running=%s nat_vent_eligible=%s decision=%s archetype=%s",
                thermostat_fan_running,
                False,
                decision,
                archetype,
            )
            # Issue #523: never restore a suppressed HVAC mode while paused for an open
            # door/window — matches the invariant #418 already established for the
            # nat-vent-exit path ("_paused_by_door=True while deactivate()'s default
            # restore_hvac=True restores HVAC anyway" contradicts pause semantics). Without
            # this guard, a WHF session left pre_fan_hvac_mode stranded from before a
            # restart could silently re-command HVAC on right after the classification block
            # above correctly paused it for an open window.
            #
            # Issue #618: this branch is exactly where #405's fix and #523's pause guard could
            # combine to re-strand the snapshot — when _paused_by_door is True at the moment
            # this fires, restore_hvac=False, and without release_suppression=True the old code
            # left pre_fan_hvac_mode stranded non-None again, indistinguishable from the #405
            # case this branch was written to fix. release_suppression=True always releases
            # ownership here (this IS a genuine session end — thermostat_fan_running is False),
            # while restore_hvac still correctly gates whether a mode gets written right now.
            #
            # Issue #618 (part 2): recent_hvac_session_ended additionally blocks the write when
            # this reconcile was triggered by a normal cooling/heating -> fan hvac_action
            # transition (the thermostat's own post-compressor blower phase) — never force HVAC
            # off because of that transition. The 2026-08-10 incident: this exact branch force-
            # set HVAC to "off" 5 minutes after the AC had legitimately started cooling, because
            # it misread the blower phase as "the WHF stopped."
            if self.host.dry_run and self.active:
                # Issue #1311: observe-only. The fan is OBSERVED off (it stopped by itself, its off event was missed),
                # so recording that is bookkeeping, not a command: without it deactivate() returns DRY_RUN before
                # clearing active (#1304), the fan stays "running" on paper and the next start after re-enable
                # reads ALREADY_IN_STATE with the fan off. Clearing it here sends the call below down the
                # already-inactive branch, which releases the fan's HVAC ownership as #1305 decided (released, the
                # restore comes back DRY_RUN: nothing sent, no Activity row). With automation on active is left
                # as it is, so the normal path still emits fan_deactivated (#949).
                _LOGGER.info(
                    "[DRY RUN] Fan reconcile: fan observed off while recorded running -- recording it off and"
                    " releasing its HVAC ownership, nothing sent (trigger=%s) role=%s",
                    trigger,
                    self.host.role,
                )
                self.active = False
            await self.deactivate(
                reason=_R("reason_reconcile_fan_off", trigger=str(trigger)),
                # Issue #1181: nor into a door/window that reads open or went dark after last reading open.
                restore_hvac=(
                    not self.host.paused_by_door
                    and not recent_hvac_session_ended
                    and not self.host.any_monitored_sensor_settled_open()
                ),
                release_suppression=True,
                # Issue #1212: bookkeeping, not a stop decision -- a start deferred by the toggle floor (e.g. a
                # grace-expiry reactivation while paused) is still retried by
                # natural_vent.check_natural_vent_conditions(), so its record and #1205 pending fact must survive this
                # call.
                abandons_deferral=False,
            )
            return

        # Issue #952: thermostat_fan_running=True here can be a stale read racing CA's own
        # deactivate() call from natural_vent.nat_vent_temperature_check() moments earlier in the
        # same tick — for dual-entity WHF setups the physical entity hasn't reported the
        # new off state back to HA yet by the time the resulting state-change listener
        # re-invokes this reconcile. Without this guard, the adopt-on branch below wrongly
        # re-arms active=True (undoing CA's own just-issued deactivation) and the
        # turn-off branch would redundantly re-issue the same command it already just
        # sent — either way this tick must defer to the fresher-than-this-read decision.
        # Same guard, same threshold, and same rationale as the sibling #733 guard above
        # (~line 6020) for the thermostat_fan_running=False case — that guard defers only
        # the no-fan branch; this one defers both branches gated on nat_vent_eligible,
        # since both read the same possibly-stale thermostat_fan_running=True value. The
        # next reconcile invocation (backstop_30min/thermostat_state_change/
        # post_grace_expiry all fire again on their own) re-evaluates with a presumably-
        # settled read.
        if self.recent_command and self.recent_command(threshold_seconds=30.0):
            _LOGGER.info(
                "Fan reconcile: thermostat_fan_running=True but a fan command was issued"
                " in the last 30s — deferring to that fresh command instead of this stale"
                " physical read (archetype=%s, trigger=%s)",
                archetype,
                trigger,
            )
            return

        # Evaluate nat-vent eligibility
        # Issue #417: folded into the shared reactivation gate (the old one, #1142) instead of a
        # 5th hand-rolled copy — this hand-rolled version was also missing the sleep-aware
        # floor and the ceiling dormancy check the shared gate already accounts for.
        #
        # Issue #757 Phase 6 Step 5: this eligibility question is decided by
        # nat_vent_fsm.transition() instead of a direct legacy call (removed), restricted
        # to its ACTIVE_FULL_GATE outcome only — this call site (like
        # handle_door_window_open()) has never modeled soft-start adoption, so an
        # FSM-produced ACTIVE_SOFT_START result is treated the same as "not eligible" here.
        # The FSM's current_state is deliberately forced to INACTIVE rather than read from
        # natural_vent.nat_vent_lifecycle_state: this call site is a pure entry-gate question
        # ("should today's already-physically-running fan be trusted as CA-owned nat-vent"),
        # independent of whatever natural_vent.active/_paused_by_door happen to read at
        # reconcile time (e.g. restored-but-stale post-restart state) — exactly the same
        # always-fresh-compute semantics the old reactivation gate (#1142) has. Forcing INACTIVE
        # routes transition() through _transition_from_inactive(), the FSM branch that calls
        # the same two pure functions (decide_nat_vent_gate(), decide_nat_vent_soft_start_gate())
        # in the same priority order the legacy call here always used.
        from .nat_vent_fsm import NatVentFsmEvent, NatVentFsmEventKind
        from .nat_vent_fsm import transition as _nat_vent_transition

        # Issue #790: previously hardcoded paused_by_door=False here, on the claim
        # (nat_vent_reactivation_lockout.py's docstring) that this method "runs at
        # most once per restart/30-min backstop, structurally incapable of sub-minute
        # repeats" — false for 2 of its 4 real triggers (thermostat_state_change,
        # post_grace_expiry are event-driven, not cadence-bound, and can fire
        # sub-minute). Passing the real value is safe uniformly across all 4 triggers:
        # natural_vent.outdoor_exit_time is never persisted across restarts (state.py),
        # so is_reactivation_locked_out() can only fire when a real exit was armed
        # earlier in this same running process — no restart-staleness hazard.
        _fsm_inputs = self.host.build_nat_vent_fsm_inputs(
            now=dt_util.now(), indoor=indoor, outdoor=outdoor, paused_by_door=self.host.paused_by_door
        )
        _fsm_result = _nat_vent_transition(
            NatVentLifecycleState.INACTIVE, NatVentFsmEvent(kind=NatVentFsmEventKind.TICK, inputs=_fsm_inputs)
        )
        if _fsm_result.to_state == NatVentLifecycleState.PAUSED_REACTIVATION_LOCKOUT:
            _lockout_status = self.host.nat_vent_lockout_status(dt_util.now())
            _elapsed, _lockout_s = _lockout_status if _lockout_status is not None else (0.0, 0.0)
            _LOGGER.warning(
                "Fan reconcile (%s): reactivation lockout suppressed adoption — %.0fs remaining of %.0fs",
                trigger,
                _lockout_s - _elapsed,
                _lockout_s,
            )
        nat_vent_eligible = (
            fan_mode != FAN_MODE_DISABLED
            and any_sensor_open
            and _fsm_result.to_state == NatVentLifecycleState.ACTIVE_FULL_GATE
        )

        # Issue #1103/#1104 "observe, don't own": a blower running with no CA command record behind it is the
        # thermostat's own schedule -- record it, never adopt it as CA-owned, no grace, no turn-off.
        # Issue #1535 (and the #1512 overrun): the thermostat's own blower phase around a heating/cooling run (a lead-in
        # before it, an overrun after it) is the equipment's, never a ventilation session to adopt: record it only.
        if thermostat_blower_phase and thermostat_fan_running and not (self.active or self.host.natural_vent_active):
            _LOGGER.info(
                "Fan reconcile: the thermostat's blower around a heating/cooling run trigger=%s archetype=%s"
                " — decision=observe-only (never adopted)",
                trigger,
                archetype,
            )
            self.note_observed_fan_started()
            return
        if self._blower_is_thermostat_initiated(thermostat_fan_running, nat_vent_eligible, any_sensor_open):
            _LOGGER.info(
                "Fan reconcile: HVAC fan running outside CA control (thermostat schedule) trigger=%s archetype=%s"
                " — decision=observe-only",
                trigger,
                archetype,
            )
            self.note_observed_fan_started()
            return

        if (
            thermostat_fan_running
            and not (self.active or self.host.natural_vent_active)
            and self.host.outdoor_air_blocked()
        ):
            # Issue #1867 (owner): a fan Climate Advisor did not start is never touched while the user's "Outdoor air
            # not suitable" entity is on: not adopted (the outdoor-air stop would then end it) and not turned off as
            # unwarranted. The next reconcile after the air clears decides as before.
            _LOGGER.info(
                "Fan reconcile: a fan Climate Advisor did not start is running while the outdoor air is marked not"
                " suitable trigger=%s archetype=%s — decision=leave-alone (observe-only)",
                trigger,
                archetype,
            )
            return

        if nat_vent_eligible:
            # Adopt the running fan as CA-owned nat-vent
            decision = "adopt-on"
            if self.host.dry_run and not self.host.natural_vent_active:
                # Issue #1501 (mirror of #1499): observe-only starts no session it did not send (#1304, "no paper
                # sessions"). Adopting here would record a nat-vent session, a "Fan activated" row and the backstop
                # for a fan CA is not managing. A session CA really started is re-confirmed below as before. After
                # re-enable the next reconcile adopts the fan for real.
                _LOGGER.info(
                    "[DRY RUN] Fan reconcile: would adopt the running fan as a nat-vent session -- nothing"
                    " recorded (trigger=%s archetype=%s) role=%s",
                    trigger,
                    archetype,
                    self.host.role,
                )
                return
            # Issue #600: this method has 4 independent callers (ha_restart,
            # backstop_30min, post_grace_expiry, thermostat_state_change) with no
            # coordination between sequential (non-overlapping) triggers — the Issue #561
            # mutex only blocks concurrent re-entry and explicitly lets a second sequential
            # trigger through ("the caller that lost the race gets another chance on its
            # own next trigger"). Without this guard, two triggers landing minutes apart
            # each redundantly re-adopt an already-owned session: duplicate "Fan activated"
            # Activity Record entries for one real event, and on_since silently
            # jumping forward each time, understating the displayed session duration.
            # Issue #731 Phase 5: deliberately NOT routed through resolve_fan_fsm_state() —
            # same cross-lifecycle reasoning as the no-fan branch above (this write group
            # also sets natural_vent.active, which _apply_fan_fsm_state() does not own).
            # Stays a direct write.
            _already_adopted = self.host.natural_vent_active
            if not self.active:
                self._fan_start_seq += 1  # Issue #1205: a fan start for the pending-fact bookkeeping
            self.active = True
            if self.on_since is None:
                self.on_since = dt_util.now().isoformat()
            # Issue #829: this is the same "CA reactivates on its own initiative right
            # after a grace expiry" pattern _re_pause_for_open_sensor() has, reached via
            # the live post_grace_expiry reconcile trigger instead. Mark provenance so a
            # later real off is LABELED as closing this session (Issue #1205: label only, that off always
            # starts the fan-off grace). Scoped to post_grace_expiry only — ha_restart already has its own
            # narrower RF-timer-provenance handling (Issue #677) above, and
            # backstop_30min/thermostat_state_change adopting an already-running fan is a
            # different situation (routine reconciliation, not a grace-expiry handoff) not
            # covered by this incident.
            # Issue #1205: bound to this run's on_since (kept if an earlier owner stamped it, else stamped just
            # above), so CA stopping the adopted session itself cannot leave a marker for the next run.
            if trigger == "post_grace_expiry":
                self.arm_fan_manual_origin("reconcile_adopt", "post_grace_expiry", kind="takeover")
            self.host.adopt_nat_vent_session()
            # Start the thermostatic backstop now that CA owns this fan session
            self.start_fan_thermo_backstop()
            _LOGGER.info(
                "Fan reconcile: thermostat_fan_running=%s nat_vent_eligible=%s decision=%s archetype=%s",
                thermostat_fan_running,
                nat_vent_eligible,
                decision,
                archetype,
            )
            if _already_adopted:
                _LOGGER.debug(
                    "%s reconcile re-confirmed an already-adopted nat-vent session —"
                    " skipping duplicate Activity Record entry",
                    trigger,
                )
                return
            # Issue #402 follow-up: this branch previously left zero activity-log trace of
            # the fan being adopted as CA-owned at startup — the fan silently starts being
            # managed with no record of why, unlike the turn-off branch below which does
            # emit a fan_deactivated event. Record the adoption the same way.
            _adopt_reason = _R(
                "reason_reconcile_adopt",
                trigger=str(trigger),
                indoor=self.host.tp(indoor),
                outdoor=self.host.tp(outdoor),
            )
            self.host.record_action(_R("action_fan_activated"), _adopt_reason)
            if self.host.emit_event:
                self.host.emit_event(
                    "fan_activated",
                    {
                        "reason": _adopt_reason,
                        "fan_mode": fan_mode,
                        "fan_device": _fan_device_label(self.host.config),
                    },
                )
        elif _fan_archetype_requires_open_sensor(fan_mode) or any_sensor_open:
            # Fan running but nat-vent not warranted — turn it off
            #
            # Scoped to FAN_MODE_WHOLE_HOUSE/FAN_MODE_BOTH always, AND FAN_MODE_HVAC
            # whenever a monitored sensor is genuinely open (Issue #984 regression fix,
            # caught by issue_790_reconcile_startup_bypasses_lockout): a WHF/BOTH fan
            # running without nat-vent warrant is a real problem — it fights the
            # compressor and has no other legitimate reason to run. FAN_MODE_HVAC
            # normally falls through to the silent-adopt branch below (see
            # _fan_archetype_requires_open_sensor()'s docstring), but when a real
            # door/window sensor is open, CA's door/window-pause mechanism must still
            # engage regardless of fan archetype — this is NOT the "ordinary
            # circulation, nothing to do with windows" case #984 targets (that case is
            # sensors-closed, ordinary blower cycling). The original #984 fix exempted
            # every "not eligible" case for FAN_MODE_HVAC, which incorrectly bypassed
            # the reactivation lockout for a genuinely-open-window state.
            decision = "turn-off"
            _LOGGER.info(
                "Fan reconcile: thermostat_fan_running=%s nat_vent_eligible=%s decision=%s archetype=%s"
                " override_on_record=%s",
                thermostat_fan_running,
                nat_vent_eligible,
                decision,
                archetype,
                self.override_active,
            )
            _turn_off_reason = _R("reason_reconcile_unwarranted", trigger=str(trigger))

            if self.host.dry_run and not self.active:
                # Issue #1499: observe-only, and CA does not own this fan. The stop below would come back DRY_RUN, and
                # since #1304 a DRY_RUN stop keeps the session flags, so the temporary active = True further down
                # would be left set: the fan "running" on paper (fan card "active", a false sealed-house alert, a
                # needless turn-off on re-enable), plus a nat_vent_reconcile_exit row, the #790 lockout and the #446
                # cooldown for a stop that was never sent. Nothing is sent, so nothing is recorded (#1304, same shape
                # as #1311's observed-off branch). A session CA really started is still handed to
                # natural_vent.exit_nat_vent() below, which keeps it while its fan runs. On re-enable the WHF safety
                # check decides afresh.
                _LOGGER.info(
                    "[DRY RUN] Fan reconcile: would stop a fan Climate Advisor does not own -- nothing sent,"
                    " nothing recorded (trigger=%s) role=%s",
                    trigger,
                    self.host.role,
                )
                return

            # Issue #446: reconcile() is called from 4 different sites
            # (startup coalesce, 30-min backstop, thermostat state-change, post-grace-expiry)
            # with no rate limit — a fan that keeps re-appearing as "unwarranted" (e.g. a
            # thermostat's own circulation schedule CA cannot durably override with one
            # command) previously triggered a full correction every single call, producing
            # repeated near-identical Activity Report spam every few minutes. Cooldown
            # mirrors the existing _last_override_detected_time dedup pattern above.
            _cooldown_window = timedelta(minutes=5)
            _now = dt_util.now()
            _last_correction = self._last_unwarranted_fan_correction_at
            _cooldown_s = _cooldown_window.total_seconds()
            if _last_correction is not None and seconds_since(_last_correction, now=_now) < _cooldown_s:
                _LOGGER.info(
                    "Unwarranted-fan correction suppressed — already corrected at %s,"
                    " within the 5-minute cooldown (likely a recurring condition CA cannot"
                    " durably override with one command, e.g. a thermostat circulation schedule)",
                    _last_correction.isoformat(),
                )
                return
            _prev_correction_at = _last_correction
            self._last_unwarranted_fan_correction_at = _now

            # Ensure flags are correct before deactivating — natural_vent.exit_nat_vent()'s internal
            # deactivate() call is a no-op unless active reads True.
            #
            # Issue #731 Phase 5: deliberately NOT routed through resolve_fan_fsm_state().
            # Unlike the two branches above, this IS a single raw fan-lifecycle flag (no
            # cross-lifecycle field alongside it) — but it exists purely to make the
            # immediately-following natural_vent.exit_nat_vent()/deactivate() call see an owned
            # fan; deactivate() itself already runs its own ACTIVATE/DEACTIVATE_REQUESTED
            # dispatch (Site A) and owns the real hardware-confirmed active write (Site
            # B). Wiring this transient pre-flag through the dispatcher too would just be a
            # second, throwaway derivation of the same axis moments before the real one.
            self.active = True  # let deactivate see an owned fan
            # Issue #417: route through the canonical natural_vent.exit_nat_vent() choke point (Issue
            # #411) instead of hand-rolling the pause/grace decision here — this makes a
            # genuine reconcile-driven turn-off behave identically to the other nat-vent
            # exit sites (sets _paused_by_door + _pre_pause_mode when the window is still
            # open, starts a grace period otherwise). Emit a specific event first since
            # natural_vent.exit_nat_vent() always passes emit_event=False to deactivate(),
            # assuming the caller already recorded one — this call site didn't before.
            if self.host.emit_event:
                self.host.emit_event(
                    "nat_vent_reconcile_exit",
                    {
                        "reason": _turn_off_reason,
                        "fan_device": _fan_device_label(self.host.config),
                    },
                )
            # Issue #790: arms the same reactivation lockout every other natural_vent.exit_nat_vent()
            # call site arms — previously exempted on the same debunked "runs at most
            # once per restart/30-min backstop" cadence claim as the check-side bypass
            # fixed above, but 2 of this method's 4 triggers are event-driven and can
            # fire sub-minute. Without this, a turn-off issued from THIS call site left
            # no lockout timer for a subsequent reconcile call to check.
            _exit_result = await self.host.exit_nat_vent(reason=_turn_off_reason, set_outdoor_exit_time=True)
            if _exit_result in (FanCommandResult.RATE_LIMITED_NEW, FanCommandResult.RATE_LIMITED_DUP):
                # Issue #1390: the 5-minute toggle floor deferred the turn-off, and nothing else asks again --
                # this reconcile runs once (no nat-vent session is left to retry its exit), so the fan was left
                # running, unmanaged, with the HVAC restore held behind it. Nothing went out, so this is not a
                # correction for the #446 cooldown (it would refuse the retry), and the reconcile re-runs when
                # the floor lets the command land, deciding again on fresh readings.
                self._last_unwarranted_fan_correction_at = _prev_correction_at
                self._arm_deferred_reconcile_retry(trigger)
        else:
            # Issue #984: FAN_MODE_HVAC, not nat_vent_eligible, AND no monitored sensor
            # open — this is ordinary HVAC-fan circulation (fan_min_runtime_per_hour's
            # own min_runtime_cycle scheduler, or the thermostat's own blower running
            # alongside an active heat/cool cycle), neither of which ever required
            # nat-vent eligibility to be legitimate, and neither of which has anything
            # to do with an open window. FAN_MODE_HVAC has no separate
            # physical-exterior-airflow requirement (it's the thermostat's own blower,
            # not an exhaust fan) — see _fan_archetype_requires_open_sensor()'s
            # docstring. If a sensor IS open, the elif branch above handles it instead
            # (door/window-pause mechanism must still engage).
            #
            # Silently adopt the running fan as CA-tracked (so a later real off is
            # still detected as fan_deactivated) without narrating it as a nat-vent
            # session ending: do NOT set natural_vent.active, do NOT call
            # natural_vent.exit_nat_vent(), do NOT emit nat_vent_reconcile_exit, do NOT start a
            # grace period. Before this fix, every ordinary blower cycle on a plain
            # HVAC-fan configuration was misread as an aborted natural-ventilation
            # session, spamming the Activity Report with a phantom "natural
            # ventilation ended" narration and a 5-minute grace period, forever, on a
            # system that never actually ran natural ventilation in that window
            # (Issue #893/#984).
            decision = "adopt-circulation"
            if not self.active:
                self._fan_start_seq += 1  # Issue #1205: a fan start for the pending-fact bookkeeping
            self.active = True
            if self.on_since is None:
                self.on_since = dt_util.now().isoformat()
            _LOGGER.info(
                "Fan reconcile: thermostat_fan_running=%s nat_vent_eligible=%s decision=%s archetype=%s"
                " — ordinary HVAC-fan circulation, adopting silently (no nat-vent narration)",
                thermostat_fan_running,
                nat_vent_eligible,
                decision,
                archetype,
            )

    def _arm_deferred_reconcile_retry(self, trigger: str) -> None:
        """Re-run the fan reconcile once its deferred turn-off can land (Issue #1390).

        One timer at the deferral's ``applies_at`` (+1 s), replacing any earlier one. The coordinator re-reads
        the fan, the sensors and the temperatures, so a fan that is warranted again by then is adopted, not
        stopped. No callback (shadow engine, bare tests): the deferral waits for a later reconcile, as before.
        """
        if self._deferred_reconcile is None:
            return
        if self.deferred_reconcile_cancel is not None:
            self.deferred_reconcile_cancel()
            self.deferred_reconcile_cancel = None
        applies_at = self.rate_limited_until
        delay_s = (
            max(0.0, (applies_at - dt_util.now()).total_seconds())
            if isinstance(applies_at, datetime) and self.rate_limited_direction == "deactivate"
            else float(FAN_MIN_TOGGLE_INTERVAL_S)
        ) + 1.0
        _LOGGER.info(
            "Fan reconcile (%s): turn-off deferred by the 5-minute floor — reconcile re-runs in %.0fs (Issue #1390)",
            trigger,
            delay_s,
        )

        @callback
        def _fire(_now: Any) -> None:
            self.deferred_reconcile_cancel = None
            if self.host.shut_down or self._deferred_reconcile is None:
                return
            self._deferred_reconcile()

        self.deferred_reconcile_cancel = self.host.call_later(delay_s, _fire)

    # ── Issue #1215: the WHF command memory ───────────────────────────────────────────────────
    # The dual-entity install reads the fan through a power-detect helper that lags every command (~5.5 s to show
    # on, ~15.5 s to show off on the production install). Without a memory of what Climate Advisor itself just
    # commanded, "control entity off, physical on" after a stop looks like drift and was "corrected" by an on-then-off
    # transition that restarted the fan, 29 times in two minutes. ONE predicate (``whf_command_in_flight``) answers
    # "is the physical reading still allowed to disagree with my last command" for the safety decision, the safety
    # idempotency checks, ``deactivate``, ``_command_whf_control_entity`` and drift reconciliation.

    def note_occupant_fan_action(self) -> None:
        """Remember that the OCCUPANT just acted on the whole-house fan (RF remote event or power change).

        Read by ``activate`` (do not start a fan the occupant is in the middle of starting: the power reading
        lags an RF press by 5-20 s, so the fan still reads off) and by the forced-start second step (an occupant
        action since step 1 aborts it). Issue #1215.
        """
        self._occupant_fan_action_at = dt_util.now()

    def _occupant_fan_action_pending(self) -> bool:
        at = self._occupant_fan_action_at
        if not isinstance(at, datetime):
            return False
        try:
            age = seconds_since(at, now=dt_util.now())
        except TypeError:
            return False
        return 0 <= age < WHF_OCCUPANT_PRESS_PENDING_S

    def _record_whf_command(self, direction: str, *, control_was_on: bool | None) -> None:
        """Remember Climate Advisor's own command to the WHF control entity (direction ``"on"``/``"off"``)."""
        self.whf_last_command = (direction, dt_util.now(), control_was_on)
        self._whf_last_command_confirmed = False

    def last_whf_command_direction(self, within_s: float = 30.0) -> str | None:
        """Direction (``"on"``/``"off"``) of Climate Advisor's last WHF control command if it is still recent.

        Used by the RF echo guard to match an incoming remote event to the command it could be an echo of.
        ``None`` when there is no recent WHF command, or a newer fan command of another kind (the thermostat
        blower) owns the echo window, so the caller falls back to treating every event as a possible echo.
        """
        mem = self.whf_last_command
        if mem is None:
            return None
        direction, at, _ = mem
        try:
            age = seconds_since(at, now=dt_util.now())
        except TypeError:
            return None
        if age < 0 or age >= within_s:
            return None
        cmd_time = self.command_time
        if isinstance(cmd_time, datetime):
            try:
                if (cmd_time - at).total_seconds() > 1.0:
                    return None
            except TypeError:
                return None
        return direction

    def whf_command_in_flight(self, direction: str) -> float | None:
        """Seconds since Climate Advisor's last WHF ``direction`` command while its effect is still converging.

        In flight = the last command went that way, is younger than its convergence window
        (``WHF_STOP_CONVERGE_WINDOW_S`` / ``WHF_START_CONVERGE_WINDOW_S``) and the physical reading has not yet
        shown the commanded state. The moment it does, the command is confirmed and stays confirmed (a later
        reading the other way is a real change, not lag). Unreadable physical state (command-only install) falls
        back to the window alone. ``None`` when nothing is converging.
        """
        mem = self.whf_last_command
        if mem is None or mem[0] != direction or self._whf_last_command_confirmed:
            return None
        window = WHF_STOP_CONVERGE_WINDOW_S if direction == "off" else WHF_START_CONVERGE_WINDOW_S
        try:
            age = seconds_since(mem[1], now=dt_util.now())
        except TypeError:
            return None
        if age < 0 or age >= window:
            return None
        cb = self.physical_state
        physical = cb() if cb is not None else None
        if isinstance(physical, bool) and physical is (direction == "on"):
            self._whf_last_command_confirmed = True
            return None
        return age

    def whf_control_state_is(self, state: str) -> bool:
        entity = self.host.config.get(CONF_FAN_ENTITY)
        current = self.host.hass.states.get(entity) if entity else None
        return current is not None and current.state == state

    def occupant_fan_on_at(self) -> datetime | None:
        """When the occupant turned the fan on (the active fan override's stamp), else None."""
        if not self.override_active or not self.whf_press_time:
            return None
        try:
            parsed = dt_util.parse_datetime(self.whf_press_time)
        except TypeError, ValueError:
            return None
        return parsed if isinstance(parsed, datetime) else None

    def whf_control_state_name(self) -> str:
        entity = self.host.config.get(CONF_FAN_ENTITY)
        current = self.host.hass.states.get(entity) if entity else None
        return str(current.state) if current is not None else "none"

    def fan_physically_on_for_release(self) -> bool:
        """True while the fan reads physically on -- the one check every WHF suppression release defers to.

        Shared by ``release_hvac_and_reclassify`` and the post-safety-stop release so they cannot disagree
        about "still running". Unreadable (command-only, unavailable entity) is not "on" here.
        """
        return bool(self.physical_state and self.physical_state())

    def end_fan_override_for_rule2_stop(self, result: FanCommandResult) -> None:
        """End the occupant's older fan override once rule 2's stop for their newer HVAC change has gone out.

        Issue #1204 (owner decision A3). The one place for all four
        ``natural_vent.stand_down_whf_for_override_conflict()`` callers, and for the WHF safety enforcer's rule-2 stop
        (``whf_safety._after_whf_safety_stop()``). The fan is off, so its override is over: left armed, the fan card
        read "off (manual override)" for 3 h or more (Manual Change Pause 0) or about 25 min past the run's own deadline
        (pause 900 s). Reason ``whf_safety_stop`` (a listed P4 fan ending), keep_grace semantics: the grace is never
        cancelled here, since the occupant's HVAC change is what it protects next. Unlike
        ``end_fan_override_and_grace()`` this does not wait for ``_manual_change_protected()``: the override-detected
        caller is a task scheduled from ``start_override_confirmation()``, and the clear runs only after its ``await
        deactivate()``, by which time the change is usually already pending (or confirmed, with no confirm window). The
        clear does not rely on that ordering, and that guard would leave the override armed for the whole grace on any
        path where neither is set. The kept grace is not orphaned: a pending change is exempt in
        ``decide_orphaned_grace()`` (Issue #1216); if that change self-resolves,
        ``_end_grace_left_protecting_nothing()`` ends the grace. A stop that did not go out (rate-limited, never
        for a safety stop today) keeps the override, mirroring ``natural_vent.end_nat_vent_session()`` (Issue #931).

        Two guards keep the clear to the case it is for. Observe-only (``dry_run``): ``deactivate()`` sends nothing
        (``DRY_RUN``, Issue #1304), so the occupant's fan is still running and its override stays (same as the WHF
        safety enforcer, which does nothing in observe-only). And only a WHOLE-HOUSE fan override is ended
        (``_is_whf_press()``, the one fan-identity predicate): the thermostat's blower never conflicts with
        heating/cooling, so a stand-down must never end an occupant's newer blower override.
        """
        if result in (FanCommandResult.RATE_LIMITED_NEW, FanCommandResult.RATE_LIMITED_DUP, FanCommandResult.DRY_RUN):
            return
        if self.host.dry_run:
            return
        if self.override_active and self._is_whf_press(bool(self.override_is_hvac_fan)):
            self.clear_fan_override(reason="whf_safety_stop")

    def end_fan_override_and_grace(self, *, reason: str, keep_grace: bool = False) -> None:
        """End the fan override and the grace period it started (Issue #1144, owner decision 4).

        A safety stop ends the occupant's override: leaving it armed would make the next re-press look
        like an override already in progress. The grace is cancelled only when it is fan-owned (no
        thermostat override or pending confirmation shares it -- cancelling that one would also drop the
        occupant's HVAC change). ``keep_grace`` leaves it alone (the mutex case: the occupant's HVAC
        action has its own grace running).
        """
        had_grace = bool(self.host.grace_active)
        if (
            not keep_grace
            and self.host.grace_active
            and not self.host.manual_change_protected()
            and (self.override_active or self.host.last_grace_trigger in ("fan_manual_override", "fan_off"))
        ):
            from .override_grace_fsm import OverrideGraceFsmEventKind as _OGFEventKind

            self.host.cancel_grace_intentionally(reason, ends_fan_off_hold=True)
            self.host.resolve_override_grace_fsm_state(kind=_OGFEventKind.OVERRIDE_CANCELLED)
        if (
            self.override_active
            and self.host.grace_active
            and self.host.grace_protects_override
            and not self.host.manual_change_protected()
        ):
            # Clearing the fan override now would leave its grace "orphaned": manual_changes.check_orphaned_grace()
            # would force-cancel it and, through the override/grace FSM, drop a pending thermostat confirmation too.
            # The grace expires on its own and ends the fan override with it. Issue #1204: the rule-2 (mutex) caller,
            # whf_safety._after_whf_safety_stop(), then ends the override itself and ends the grace on purpose.
            _LOGGER.debug(
                "WHF safety stop: fan override left to expire with its grace (shared grace) role=%s", self.host.role
            )
            # bool(): the guard above narrowed the flag to True for mypy, but the call can clear it.
            if had_grace and not bool(self.host.grace_active):
                self.host.refresh_cards_after_ending("grace")
            return
        had_fan_override = bool(self.override_active)
        self.clear_fan_override(reason=reason)
        if (had_grace and not self.host.grace_active) or had_fan_override:
            self.host.refresh_cards_after_ending("fan override")

    def _log_fan_dry_run(self, direction: str, reason: str) -> None:
        """INFO the observe-only "[DRY RUN] Would activate/deactivate fan" line, DEBUG on repeats (Issue #1304).

        With no paper session recorded, the nat-vent / economizer re-checks ask again on every tick while the
        conditions hold; the first ask per caller (and one every 30 min) stays visible at INFO.
        """
        _caller = reason.split(" — ")[0].split(":")[0].strip()
        _key = (direction, _caller)
        _now = dt_util.now()
        _last = self._fan_dry_run_logged.get(_key)
        _fresh = not isinstance(_last, datetime) or (_now - _last).total_seconds() >= 1800
        if _fresh:
            self._fan_dry_run_logged[_key] = _now
        (_LOGGER.info if _fresh else _LOGGER.debug)(
            "[DRY RUN] Would %s fan — %s; nothing sent, no session change recorded role=%s",
            direction,
            reason,
            self.host.role,
        )

    def deferred_fan_mode_change_marker(self) -> MsgText:
        """Issue #936: the "deferred (5-min floor...)" fan_mode_change payload string,
        shared by every rate-limited-fan-command emission site so the wording can't
        drift between them (previously duplicated verbatim at 6 call sites).
        """
        applies_at = self.rate_limited_until
        return (
            _R("fan_deferred_applies", time=dt_util.as_local(applies_at).strftime("%H:%M:%S"))
            if isinstance(applies_at, datetime)
            else _R("fan_deferred")
        )

    def _occupant_fan_press_blocks_start(self, fan_mode: str) -> bool:
        """The occupant just pressed the whole-house-fan remote and the fan is still on its way up (Issue #1215).

        One definition for ``activate()``'s refusal and ``fan_start_runtime_refusal()``.
        """
        return fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH) and self._occupant_fan_action_pending()

    def fan_start_runtime_refusal(self) -> str | None:
        """Why ``activate()`` would refuse a CA start right now, or None (Issue #1225 item 1).

        A pure read of the one refusal list (``fan_start_refusal``, Issue #1876 B-F2); a fan already running is no
        refusal here (the session takes it over).
        """
        refusal = self.fan_start_refusal(str(self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)))
        if refusal is None or refusal[0] is FanCommandResult.ALREADY_IN_STATE:
            return None
        return refusal[1]

    def grace_is_fan_off_grace(self) -> bool:
        """Whether the running grace TIMER is the occupant stopping a fan (``fan_off``, Issues #1006/#359).

        Answers "which grace is running" only (grace-protection and log-label questions). It is NOT the question
        "is the occupant's off still in force?": a thermostat override replaces the grace timer but not that
        request. Every hold check uses ``off_hold_active()`` (Issue #1205).
        """
        return bool(self.host.grace_active and self.host.last_grace_trigger == "fan_off")

    def off_hold_active(self) -> bool:
        """Whether the occupant's fan-off hold is still in force (Issue #1205, owner decision 2026-11-01).

        "Fan off" and "thermostat X" are separate occupant requests, so the hold has its OWN deadline
        (``off_hold_until``: the fan-off grace's end time when it started) and survives a later thermostat
        override replacing the grace. Ends at its deadline (checked here, so the lapse is logged by whichever check
        first sees it), when the occupant turns a fan on, or when the fan-off grace is cancelled (see
        ``end_off_hold()``). While it is in force Climate Advisor never starts a fan, by any path.
        """
        until = self.off_hold_until
        if until is None:
            return False
        if dt_util.now() < until:
            return True
        self.end_off_hold("expired")
        return False

    def end_off_hold(self, reason: str) -> None:
        """End the occupant's fan-off hold (no-op when none is running) and say why (Issue #1205)."""
        until = self.off_hold_until
        if until is None:
            return
        self.off_hold_until = None
        _LOGGER.info(
            "Fan-off hold ended: reason=%s hold_until=%s role=%s",
            reason,
            dt_util.as_local(until).isoformat(),
            self.host.role,
        )
        # Issue #1205: an occupant's cancel that ends the hold while NO fan-off grace is running (a thermostat
        # override's grace replaced it) has no grace_cancelled event to tell the journal, so say so here. When the
        # fan-off grace IS running, its own grace_cancelled follows and closes the episode (no double row).
        if (
            reason.startswith("grace_cancelled:")
            and not self.grace_is_fan_off_grace()
            and self.host.emit_event is not None
        ):
            self.host.emit_event(
                "fan_off_hold_ended",
                {"reason": reason.split(":", 1)[1], "source": "manual", "hold_until": until.isoformat()},
            )

    def log_fan_off_hold_beats_ceiling_bypass(self, *, indoor: float | None, comfort_cool: float) -> None:
        """INFO, once per fan-off hold: the occupant's off beat the Issue #134 comfort-ceiling bypass (Issue #1205).

        Only when the bypass WOULD have applied (indoor above ``comfort_cool``), so a cool house stays quiet. The
        hold is keyed by its end time: a new fan-off grace logs again, the periodic re-checks inside one hold do not.
        """
        if indoor is None or not indoor > comfort_cool or not self.off_hold_active():
            return
        _hold_key = self.off_hold_until.isoformat() if self.off_hold_until else None
        if self._last_hold_beats_ceiling_grace_end == _hold_key:
            return
        self._last_hold_beats_ceiling_grace_end = _hold_key
        remaining_min = None
        try:
            _end = self.off_hold_until
            if _end is not None:
                remaining_min = round(max(0.0, (_end - dt_util.now()).total_seconds()) / 60.0, 1)
        except TypeError, ValueError, AttributeError:
            remaining_min = None
        _LOGGER.info(
            "Nat-vent not re-entered: occupant's fan-off hold wins over comfort-ceiling bypass "
            "indoor=%s comfort_cool=%s grace_remaining_min=%s",
            self.host.t(indoor),
            self.host.t(comfort_cool),
            remaining_min,
        )

    def build_fan_fsm_inputs(
        self,
        *,
        indoor: float | None = None,
        outdoor: float | None = None,
        hysteresis: float | None = None,
        in_sleep_window: bool | None = None,
        fan_min_runtime_minutes: float | None = None,
        natural_vent_active: bool | None = None,
        fan_drift_tick_count: int | None = None,
        rate_limit_bypass: bool = False,
    ) -> FanFsmInputs:
        """Build the fan/WHF FSM's input snapshot from current engine state (Issue #731,
        Phase 4).

        Sole builder for ``FanFsmInputs`` — every field is read directly off ``self.*``,
        never via a ``_dispatched_*`` mirror, same #717 revert rationale the other three
        lifecycle builders (``natural_vent.build_nat_vent_fsm_inputs()``, ``_build_door_window_fsm_inputs()``,
        ``_build_override_grace_fsm_inputs()``) already follow.

        The fields that are NOT attributes on ``self`` (``indoor``/``outdoor``/``hysteresis``/
        ``in_sleep_window``/``fan_min_runtime_minutes``/``natural_vent_active``/
        ``fan_drift_tick_count``) are accepted as optional keyword overrides — same
        "``None`` means fall back to a live-resolved default" convention
        ``natural_vent.build_nat_vent_fsm_inputs()`` documents for its own per-call-site parameters
        (``hysteresis``, ``paused_by_door``, ``fan_hardware_active``).

        ``fan_drift_tick_count`` exists because ``_reconcile_physical_drift()``
        (Issue #757 Step 2 fix) mutates ``fan_drift_tick_count`` to the real
        pure function's ``next_tick_count`` BEFORE dispatching ``DRIFT_TICK`` for
        mirror-sync — reading ``fan_drift_tick_count`` live here would feed
        ``_transition_on_drift_tick()``'s own independent call to
        ``decide_fan_drift_reconciliation()`` the already-advanced count, causing it
        to silently re-progress a second time and confirm drift one real tick early
        (found via a 2-consecutive-tick test failing after only one tick). The
        ``DRIFT_TICK`` call site passes the pre-increment count explicitly so the
        FSM's re-derivation reaches the exact same outcome the real code just did,
        instead of advancing past it.

        ``physical_on`` is read LAZILY, replicating ``_reconcile_physical_drift()``'s own
        laziness guard exactly (fan active, WHF/BOTH archetype, no recent CA command echo,
        physical-state callback configured) — this avoids an unconditional live state read on
        every FSM build for the 14 of 16 event kinds that never consult it.
        """
        from .fan_fsm import FanFsmInputs

        fan_mode = str(self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED))
        now = dt_util.now()

        # Mirrors _reconcile_physical_drift()'s own laziness guard exactly — only
        # actually read live physical state once every cheaper guard has already passed.
        recent_fan_command = bool(self.recent_command and self.recent_command(threshold_seconds=30.0))
        _physical_cb = self.physical_state
        physical_state_available = bool(_physical_cb)
        physical_on: bool | None = None
        if (
            self.active
            and fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH)
            and not recent_fan_command
            and physical_state_available
            and _physical_cb is not None  # implied by physical_state_available; narrows the type
        ):
            physical_on = _physical_cb()
            if physical_on is None:
                # Issue #1050: lockstep with _reconcile_physical_drift()'s command read-back.
                physical_on = self._whf_command_readback_on(fan_mode)

        comfort_heat_raw = float(comfort_setting(self.host.config, "comfort_heat", DEFAULT_COMFORT_HEAT))

        return FanFsmInputs(
            fan_active=self.active,
            fan_drift_tick_count=(
                fan_drift_tick_count if fan_drift_tick_count is not None else self.fan_drift_tick_count
            ),
            fan_override_active=self.override_active,
            fan_remote_timer_hours=self.remote_timer_hours,
            fan_min_runtime_active=self.min_runtime_active,
            fan_mode=fan_mode,
            pre_fan_hvac_mode=self.pre_fan_hvac_mode,
            fan_rate_limited_until=self.rate_limited_until,
            fan_rate_limited_direction=self.rate_limited_direction,
            now=now,
            natural_vent_active=(
                natural_vent_active if natural_vent_active is not None else bool(self.host.natural_vent_active)
            ),
            last_toggle_command_time=self.fan_toggle_command_time,
            toggle_min_interval_s=float(FAN_MIN_TOGGLE_INTERVAL_S),
            rate_limit_bypass=rate_limit_bypass,
            recent_fan_command=recent_fan_command,
            physical_state_available=physical_state_available,
            physical_on=physical_on,
            fan_min_runtime_minutes=(
                fan_min_runtime_minutes
                if fan_min_runtime_minutes is not None
                else float(self.host.config.get(CONF_FAN_MIN_RUNTIME_PER_HOUR, 0.0))
            ),
            fan_running=bool(self.host.fan_running),
            indoor=indoor,
            outdoor=outdoor,
            comfort_heat_raw=comfort_heat_raw,
            sleep_heat=float(self.host.config.get(CONF_SLEEP_HEAT, comfort_heat_raw)),
            in_sleep_window=(
                in_sleep_window if in_sleep_window is not None else _in_sleep_window(now, self.host.config)
            ),
            hysteresis=(
                hysteresis
                if hysteresis is not None
                else float(self.host.config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F))
            ),
            manual_override_active=bool(self.host.manual_override_active),
            manual_override_mode=self.host.manual_override_mode,
            archetype_requires_open_sensor=_fan_archetype_requires_open_sensor(fan_mode),
        )

    @property
    def lifecycle_state(self) -> FanLifecycleState:
        """Current fan/WHF composed state, derived from existing flags (Issue #731,
        Phase 4).

        A lightweight, read-only counterpart to ``build_fan_fsm_inputs()`` — this
        property only needs the 5-axis-relevant subset of fields (no per-call-site
        overrides), so it is callable at any time, from any context, without needing
        a live ``indoor``/``outdoor``/``hysteresis`` reading the way the full FSM
        builder does. Purely a computed view of ``active``/``fan_drift_tick_count``/
        ``override_active``/``remote_timer_hours``/``min_runtime_active``/
        ``pre_fan_hvac_mode``/``rate_limited_until``/``rate_limited_direction``,
        so it cannot desync from the flags it reads. See ``fan_lifecycle.py`` for the pure
        derivation.
        """
        fan_mode = str(self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED))
        return derive_fan_lifecycle_state(
            FanLifecycleInputs(
                fan_active=self.active,
                fan_drift_tick_count=self.fan_drift_tick_count,
                fan_override_active=self.override_active,
                fan_remote_timer_hours=self.remote_timer_hours,
                fan_min_runtime_active=self.min_runtime_active,
                fan_mode=fan_mode,
                pre_fan_hvac_mode=self.pre_fan_hvac_mode,
                fan_rate_limited_until=self.rate_limited_until,
                fan_rate_limited_direction=self.rate_limited_direction,
                now=dt_util.now(),
            )
        )

    def owns_hvac(self) -> bool:
        """Whether a whole-house-fan session currently owns (suppresses) the thermostat.

        True when fan_mode is WHOLE_HOUSE/BOTH AND a suppression session is active
        (``pre_fan_hvac_mode is not None`` — the same flag ``activate``/
        ``deactivate`` use to track an active suppression, not ``natural_vent.active``,
        which also covers HVAC-fan-mode nat-vent where HVAC is NOT suppressed).

        Issue #392 Fix 1b: this is the seed of a future ``FanSession.may_run_hvac()`` object
        (see Issue #392 shaping analysis) — a single choke-point check standing in for the
        deferred `FanSession` extraction, not a permanent standalone guard.

        Issue #731 (Phase 4): re-expressed in terms of ``lifecycle_state`` — proven
        exactly equivalent to the prior direct-flag-read body (both check the same two
        conditions, ``fan_mode in (WHOLE_HOUSE, BOTH)`` and ``pre_fan_hvac_mode is not
        None``; see ``fan_lifecycle._derive_hvac_ownership()``), so this is a pure
        re-expression, not a behavior change.
        """
        return self.lifecycle_state.hvac_ownership is WhfHvacOwnership.SUPPRESSING

    def _apply_fan_fsm_state(self, state: FanLifecycleState) -> None:
        """Write ``active``/``override_active``/``min_runtime_active``/
        ``pre_fan_hvac_mode`` (None-clear only) from a ``fan_fsm.transition()`` result
        (Issue #731, Phase 4).

        The inverse of ``lifecycle_state``'s derivation, for the 4 fields that
        derivation composes. Deliberately does NOT touch — and Phase 5's real call
        sites remain the sole owners of — every other fan/WHF-adjacent field:
        ``on_since``, ``override_time``, ``remote_timer_hours``,
        ``remote_speed``, ``pre_fan_hvac_mode``'s string VALUE (only the
        None-clear below is owned here — the string it's set TO on suppression entry
        is a payload write owned by the real ``suppress_hvac()`` caller, not
        this derivation), ``fan_toggle_command_time``, ``rate_limited_until``,
        ``rate_limited_direction``, ``fan_drift_tick_count``, ``_fan_thermo_cancel``,
        ``_fan_thermo_generation``, ``_fan_min_cycle_cancel``, ``command_time``,
        ``command_pending``, ``_recent_fan_command_context_ids`` — none of those are
        part of the 4-field derivation ``fan_lifecycle.derive_fan_lifecycle_state()``
        composes (same "outside the N-field derivation stays a direct per-caller write"
        rule ``_apply_override_grace_fsm_state()``'s own docstring documents). This is
        safe because every excluded field is either a timestamp/payload/cancel-token
        the real side-effecting method already sets before or alongside calling the
        dispatcher, or (for ``rate_limited_until``/``rate_limited_direction``/
        ``fan_drift_tick_count``) a field this FSM's own ``rate_limit``/physical-drift
        axes read but do not themselves persist — the real ``resolve_fan_fsm_state()``
        dispatcher call sites for ``ACTIVATE_REQUESTED``/``DEACTIVATE_REQUESTED``/
        ``DRIFT_TICK`` are Phase 5's job to wire those specific writes alongside this
        method's 4-field write, not this method's own responsibility.

        Called only from the authoritative branch of ``resolve_fan_fsm_state()`` —
        the real command/override/cycling primitives never write these 4 flags
        themselves when the switch is on; only this method (FSM path) or the paired
        legacy closure (non-authoritative path) does, exclusively, so the switch
        genuinely governs which computation determines these flags rather than one
        silently overwriting the other.
        """
        self.active = state.physical in (FanPhysicalState.ON, FanPhysicalState.ON_DRIFT_SUSPECTED)
        self.override_active = state.override is not FanOverrideState.NONE
        self.min_runtime_active = state.cycling is FanCyclingState.ACTIVE
        if state.hvac_ownership is WhfHvacOwnership.NONE:
            self.pre_fan_hvac_mode = None

    def resolve_fan_fsm_state(
        self,
        *,
        kind: FanFsmEventKind,
        origin_state: FanLifecycleState | None = None,
        **input_overrides: Any,
    ) -> FanTransition:
        """Single dispatch point for every fan/WHF flag-derivation call site (Issue #731).

        Graduated to FSM-only in Issue #757 Step 2, once ``_fan_fsm_authoritative``
        had been permanently True in production since Phase 5 and was proven
        behavior-equivalent to the deleted legacy path via an offline differential
        comparator (zero divergence across the golden+pending corpus). There is no
        legacy branch left — this always writes ``active``/``override_active``/
        ``min_runtime_active``/``pre_fan_hvac_mode`` (None-clear) for a given call
        via the FSM transition. Real side effects — hardware commands, timer scheduling,
        grace periods, event emission the 6 imported pure decision functions'
        ``fan_fsm.py`` module docstring documents as still shell-owned — are NOT owned
        here; callers must already have run (or still must run, reading this
        transition's shell-directive fields) the real side-effecting half of whichever
        handler this call site belongs to.

        Unlike the other 3 dispatchers (which return ``None``), this one returns the
        full ``FanTransition`` — the fan/WHF FSM's decision-bearing event kinds
        (``ACTIVATE_REQUESTED``/``DEACTIVATE_REQUESTED``/``DRIFT_TICK``/
        ``MIN_RUNTIME_CYCLE_ON``/``MIN_RUNTIME_CYCLE_OFF``/``THERMO_BACKSTOP_TICK``/
        ``THERMOSTAT_CHECK_TICK``) carry shell-directive fields (e.g.
        ``rate_limit_outcome``, ``drift_outcome``, ``cycle_should_deactivate``,
        ``thermostat_outcome``) callers need to act on — a bare ``None`` return would
        discard exactly the information those callers exist to read.

        ``origin_state`` defaults to a live read of ``lifecycle_state`` —
        correct for every site except one whose real primitive already mutates a
        flag this FSM composes before the dispatcher would otherwise read it live
        (mirrors ``_resolve_override_grace_fsm_state()``'s own ``origin_state``
        carve-out); the caller passes it explicitly in that case.

        ``**input_overrides`` is forwarded verbatim to ``build_fan_fsm_inputs()`` —
        the per-call-site keyword overrides (``indoor``/``outdoor``/``hysteresis``/
        ``in_sleep_window``/``fan_min_runtime_minutes``/``natural_vent_active``) that
        builder documents.

        Also the single emit point for WHF_HVAC_SUPPRESSED/RELEASED — a before/after
        diff of ``owns_hvac()`` around the ``transition()`` call, absorbing the
        responsibility the now-deleted ``_resolve_whf_hvac_suppression()`` used to own
        ("this is purely the mirror-sync half of the pattern... `owns_hvac()` has
        no companion FSM to switch to" — this dispatcher IS that companion now). Phase 5
        re-pointed all 4 of ``_resolve_whf_hvac_suppression()``'s real call sites at
        this dispatcher and deleted it — it no longer exists in this module.
        """
        from .fan_fsm import FanFsmEvent
        from .fan_fsm import transition as _fan_transition

        state = origin_state if origin_state is not None else self.lifecycle_state
        _whf_before = self.owns_hvac()
        result = _fan_transition(
            state,
            FanFsmEvent(kind=kind, inputs=self.build_fan_fsm_inputs(**input_overrides)),
        )
        self._apply_fan_fsm_state(result.to_state)
        self.host.emit_boolean_transition(
            before=_whf_before,
            after=self.owns_hvac(),
            started=LifecycleEventType.WHF_HVAC_SUPPRESSED,
            ended=LifecycleEventType.WHF_HVAC_RELEASED,
            detail=kind.value,
            caller="_resolve_fan_fsm_state",
        )
        return result

    async def suppress_hvac(self, *, reason: str, resend: bool = False) -> None:
        """Capture current HVAC mode and turn it off for a whole-house-fan session (Issue #495).

        Scoped to WHOLE_HOUSE/BOTH only — FAN_MODE_HVAC coexists with the compressor by
        design (that fan IS the thermostat's own blower). Idempotent: a session that already
        owns HVAC (``pre_fan_hvac_mode is not None``) is not re-captured, so a repeated call
        (e.g. two manual-override re-stamps in quick succession — the live incident showed a
        physical fan-on at 20:45:32 followed by an RF remote press at 20:48:40) never clobbers
        the captured mode with "off".

        Shared by ``activate()`` (CA-initiated) and ``handle_fan_manual_override()``
        (manual/remote-detected) so the WHF/HVAC mutual-exclusion rule has exactly one
        suppression path — see the #400/#402/#417/#456/#458 "sibling threshold drift" history
        for why a second copy of this rule is the wrong move.

        ``resend`` (Issue #1288, the rule-2 state backstop): the thermostat is heating/cooling beside the running fan
        right now although a session may already own it (a press Climate Advisor never saw). Then the off is sent
        again; the captured pre-fan mode is kept as it is.
        """
        fan_mode = self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        if fan_mode not in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
            return
        if self.pre_fan_hvac_mode is not None:
            if resend:
                with self.host.mode_change_context("nat_vent"):
                    await self.host.set_hvac_mode("off", reason=reason)
                await self._whf_off_other_sources()
            return
        _cs = self.host.hass.states.get(self.host.climate_entity)
        prior_mode = _cs.state if _cs else None
        if self.host.dry_run:
            # Issue #1293: observe-only sends nothing (``_set_hvac_mode`` returns DRY_RUN on exactly this flag, read
            # before any await), so the thermostat keeps running. Taking ownership here recorded a suppression that
            # never happened: ``owns_hvac()`` stayed True with the heat on, and after the re-enable rule 2 read
            # "the fan session already owns the HVAC" and stayed silent. Ownership now means "Climate Advisor
            # actually turned the HVAC off". Heat running beside the fan is reported by the observe-only rule-2
            # notice (``whf_rule2_observe_notified``); on re-enable the safety check applies rule 2 from scratch.
            _LOGGER.info(
                "[DRY RUN] Would suppress HVAC for the whole-house fan (thermostat %s) -- %s; no ownership recorded"
                " role=%s",
                prior_mode,
                reason,
                self.host.role,
            )
            return

        # Issue #731 Phase 5: routed through resolve_fan_fsm_state().
        #
        # Issue #731 Phase 7 fix: WHF_SUPPRESSION_REQUESTED/WHF_RELEASE_REQUESTED are
        # Group-1 "caller-already-decided" kinds (fan_fsm.py's own module docstring:
        # "re-derive composed state against the already-post-change snapshot the
        # caller supplied"). That means the real ``pre_fan_hvac_mode`` write MUST
        # happen before the dispatch call — mirroring stop_min_runtime_cycles()'s
        # reference pattern (write the real flag directly, then dispatch is purely
        # mirror-sync). before/after diff capture is likewise hoisted so it observes
        # the real transition.
        from .fan_fsm import FanFsmEventKind

        _whf_origin_state = self.lifecycle_state
        _whf_before = self.owns_hvac()
        self.pre_fan_hvac_mode = prior_mode

        self.resolve_fan_fsm_state(
            kind=FanFsmEventKind.WHF_SUPPRESSION_REQUESTED,
            origin_state=_whf_origin_state,
        )
        self.host.emit_boolean_transition(
            before=_whf_before,
            after=self.owns_hvac(),
            started=LifecycleEventType.WHF_HVAC_SUPPRESSED,
            ended=LifecycleEventType.WHF_HVAC_RELEASED,
            detail=None,
            caller="_suppress_hvac_for_whf",
        )
        with self.host.mode_change_context("nat_vent"):
            await self.host.set_hvac_mode("off", reason=reason)
        await self._whf_off_other_sources()
        if self.host.emit_event:
            self.host.emit_event("whf_hvac_suppressed", {"prior_mode": prior_mode, "reason": reason})

    async def _whf_off_other_sources(self) -> None:
        """Rule 2 outranks a manual-change grace (Issue #1546): with the HVAC suppressed for the whole-house fan, every
        other source that is heating or cooling is turned off too, also one the occupant switched on by hand."""
        router = self.host.source_router
        if router is None or self.host.dry_run:
            return
        for entity in router.sources:
            if entity == self.host.climate_entity:
                continue
            if getattr(self.host.hass.states.get(entity), "state", None) in WHF_ACTIVE_HVAC_MODES:
                await self.host.send_source_extra(
                    "set_hvac_mode", {"entity_id": entity, "hvac_mode": MODE_OFF}, blocking=True
                )

    def release_hvac_and_reclassify(self, *, reason: str) -> None:
        """End a WHF HVAC-suppression session: release ownership, then reclassify (Issue #495).

        A manual/remote WHF session can run for hours (an 8h QuietCool RF remote timer
        selection), so the HVAC mode captured in ``pre_fan_hvac_mode`` at activation time is
        often stale by exit — the session can span a sleep-setback transition. Rather than
        blindly restoring that captured mode (what ``deactivate()`` does for the short
        CA-initiated nat-vent cycle), this releases ownership and lets classification compute
        the correct current mode AND setpoint in one shot, via the coordinator's existing
        fan-off reassert path (``_async_reassert_setpoint_after_fan_off``, Issue #359 Fix A).

        Guard: no-op if the WHF is still physically running, checked via the same ground-truth
        callback ``_reconcile_physical_drift()`` already uses
        (``physical_state`` — returns True/False when feedback is available,
        None in command-only mode). The post-grace fan reconcile
        (``fan.on_grace_ended`` -> ``reconcile``) owns the "still running"
        case; releasing here too would race it.

        Guard (Issue #530): also no-op if ``natural_vent.active`` is still True. Physical
        fan state alone is not sufficient — ``clear_fan_override()`` calls this method
        whenever an override is cleared, including cases where the fan happens to be
        physically off at that instant but CA still considers a nat-vent session live (e.g.
        wake-up clearing a leftover fan override while nat-vent is mid-session, confirmed
        live: ``handle_morning_wakeup()`` decided ``DEFER_NAT_VENT`` — "leaving fan alone" —
        moments before this exact call released suppression anyway, letting the very next
        comfort-band write arm active HVAC with windows still open). As long as
        ``natural_vent.active`` is True, the nat-vent session itself owns when suppression
        ends — via ``natural_vent.exit_nat_vent()`` — not this override-clear side effect.
        """
        if self.pre_fan_hvac_mode is None:
            return  # no suppression session to release
        if self.host.natural_vent_active:
            _LOGGER.debug(
                "WHF release-and-reclassify skipped (%s) — nat-vent session still active,"
                " _exit_nat_vent() owns suppression release",
                reason,
            )
            return
        if self.fan_physically_on_for_release():
            _LOGGER.debug("WHF release-and-reclassify skipped (%s) — fan still physically on", reason)
            return
        if self.host.whf_safety.restore_pending:
            # Issue #1176: a sealed-house safety stop owns this release (``whf_safety._complete_whf_safety_release``),
            # which waits for the fan to be confirmed off and then restores the pre-fan mode and reclassifies.
            _LOGGER.debug("WHF release-and-reclassify skipped (%s) — a safety-stop restore is pending", reason)
            return

        # Issue #731 Phase 5: routed through resolve_fan_fsm_state().
        #
        # Issue #731 Phase 7 fix: see suppress_hvac()'s matching comment —
        # WHF_RELEASE_REQUESTED is also a Group-1 "caller-already-decided" kind, so the
        # real pre_fan_hvac_mode write (and the before/after diff it feeds) is hoisted
        # above the dispatch call.
        from .fan_fsm import FanFsmEventKind

        _whf_origin_state = self.lifecycle_state
        _whf_before = self.owns_hvac()
        self.pre_fan_hvac_mode = None

        # release owns_hvac() BEFORE the reclassify write
        self.resolve_fan_fsm_state(
            kind=FanFsmEventKind.WHF_RELEASE_REQUESTED,
            origin_state=_whf_origin_state,
        )
        self.host.emit_boolean_transition(
            before=_whf_before,
            after=self.owns_hvac(),
            started=LifecycleEventType.WHF_HVAC_SUPPRESSED,
            ended=LifecycleEventType.WHF_HVAC_RELEASED,
            detail=None,
            caller="_release_whf_and_reclassify",
        )
        _LOGGER.info("WHF session ended (%s) — releasing HVAC suppression, reclassifying current state", reason)
        if self.host.emit_event:
            self.host.emit_event("whf_hvac_released", {"reason": reason})
        if self.host.reclassify:
            self.host.reclassify()

    async def _command_whf_control_entity(self, desired_on: bool, *, reason: str, safety: bool = False) -> bool:
        """Command the WHF control/transmitter entity (Issues #449, #1215).

        Scope: WHOLE_HOUSE_FAN/BOTH archetypes only. Single-entity/command-only WHF setups and FAN_MODE_HVAC
        are untouched (no ground truth to compare, a plain command), apart from the command memory below.

        **Stop (``desired_on=False``): always ONE plain ``turn_off``.** Never "on then off", never a ``turn_on``
        into a sealed house. The 2026-11-01 incident: this helper saw "control entity off, physical on" (the power
        reading lags a stop by ~15.5 s, so that is the normal look of a stop that is working) and "corrected" it
        with ``turn_on``, 5 s, ``turn_off`` -- the ``turn_on`` restarted the fan 29 times in two minutes. It relies
        on the controller firmware making its fan entity follow the remote's real power state (QuietCool firmware
        option 1), so a remote-started fan reads "on" and a plain off is a real, transmitted transition. If it
        does not, the off transmits nothing and the enforcer reports it (``whf_safety._alert_whf_stop_failed``); there
        is no fallback. A stop already converging (``whf_safety.stop_in_flight``) is not sent again.

        **Start (``desired_on=True``): the #449 drift correction stays, gated.** A one-way transmitter entity can
        read "on" while the fan is physically off after a wall switch or power loss (the firmware change only
        covers the remote), and a plain ``turn_on`` to an entity already reading "on" transmits nothing (confirmed
        in real history, #449: 14 repeated turn_on calls, zero transitions, fan off for hours). So when the
        entity reads "on", the fan is off and nothing was just commanded, it forces a real transition: ``turn_off``
        now, ``turn_on`` 5 s later in its own task (outside the decision lock) which re-checks the gates. It never
        runs inside a start's spin-up lag (``whf_command_in_flight("on")``: control on, physical not yet on is
        lag, not drift) and never into a sealed house.

        Returns:
            True if an HA service call was issued, False if nothing needed to change or the start was refused.
        """
        fan_mode = self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        if fan_mode not in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
            return False
        fan_entity = self.host.config.get(CONF_FAN_ENTITY)
        if not fan_entity:
            return False
        domain = fan_entity.split(".")[0]  # fan, switch or input_boolean
        direction = "on" if desired_on else "off"

        ground_truth = self.physical_state() if self.physical_state else None
        control_state = self.host.hass.states.get(fan_entity)
        control_is_on = (control_state.state == "on") if control_state is not None else None
        control_matches_desired = bool(control_state and (control_state.state == "on") == desired_on)

        if ground_truth is not None and control_matches_desired and ground_truth == desired_on:
            _LOGGER.debug(
                "WHF control entity and detected physical state already agree (%s) — no command needed (%s)",
                direction,
                reason,
            )
            return False

        if not desired_on:
            # Issue #1215: a non-safety stop (the untracked-fan reconcile, a nat-vent exit) sends no fan command while
            # a sealed-house stop episode or its give-up hold owns the fan: the enforcer paces its own retries, and a
            # second sender bypassed the hold (a plain off every reconcile cooldown).
            if (
                not safety
                and ground_truth is True
                and (self.host.whf_safety.restore_pending or self.host.whf_safety.stop_hold_active(dt_util.now()))
                and self.host.whf_safety.start_blocked_by_sealed_house()
            ):
                _LOGGER.info(
                    "WHF control stop skipped: sealed-house stop episode owns the fan hold_active=%s reason=%s",
                    self.host.whf_safety.stop_gave_up_at is not None,
                    reason,
                )
                return False
            in_flight = self.host.whf_safety.stop_in_flight()
            if in_flight is not None:
                _LOGGER.info(
                    "WHF control stop skipped: already stopping in_flight_s=%.1f window_s=%.0f control=%s reason=%s",
                    in_flight,
                    WHF_STOP_CONVERGE_WINDOW_S,
                    "on" if control_is_on else "off",
                    reason,
                )
                return False
            await self._send_whf_control_command(False, fan_entity, domain, control_was_on=control_is_on)
            return True

        # ---- start ----
        if self.host.whf_safety.start_blocked_by_sealed_house():
            _LOGGER.warning(
                "WHF control start refused: house sealed, never turn_on into a sealed house reason=%s role=%s",
                reason,
                self.host.role,
            )
            return False
        if ground_truth is not None and control_matches_desired and ground_truth is False:
            in_flight_start = self.whf_command_in_flight("on")
            if in_flight_start is not None:
                _LOGGER.info(
                    "WHF control start skipped: spin-up lag, not drift in_flight_s=%.1f window_s=%.0f reason=%s",
                    in_flight_start,
                    WHF_START_CONVERGE_WINDOW_S,
                    reason,
                )
                return False
            _LOGGER.warning(
                "WHF control forcing a real transition: control entity reads on but the fan is physically off"
                " (off now, on in 5 s) reason=%s role=%s",
                reason,
                self.host.role,
            )
            await self._send_whf_control_command(False, fan_entity, domain, control_was_on=True, memory="cycle")
            self._whf_forced_start_at = dt_util.now()

            @callback
            def _second_step_due(_now: Any) -> None:
                self._whf_forced_start_cancel = None
                self.host.spawn_whf_task(self._finish_forced_whf_start(fan_entity, domain, reason))

            self.cancel_forced_start()
            self._whf_forced_start_cancel = self.host.call_later(5.0, _second_step_due)
            return True

        # Not dual-entity mode, ground truth unavailable this tick, or the control entity does not yet read
        # "on" -- a plain command is a genuine transition.
        await self._send_whf_control_command(True, fan_entity, domain, control_was_on=control_is_on)
        return True

    async def _send_whf_control_command(
        self,
        turn_on: bool,
        fan_entity: str,
        domain: str,
        *,
        control_was_on: bool | None,
        memory: str | None = None,
    ) -> None:
        """The one place a WHF control-entity service call is made: remember it, then send it (Issue #1215).

        ``memory`` overrides the remembered direction: the off step of a forced START is remembered as ``"cycle"``,
        so it is neither a stop in flight nor an echo of a stop, and both transitions stay possible echoes.
        """
        if not (self.host.latched() or self.host.dry_run is True):
            self._record_whf_command(memory or ("on" if turn_on else "off"), control_was_on=control_was_on)
        await self._call_fan_service_with_context(domain, "turn_on" if turn_on else "turn_off", fan_entity)

    async def _finish_forced_whf_start(self, fan_entity: str, domain: str, reason: str) -> None:
        """Second step of a forced start, 5 s after its ``turn_off``, outside the decision lock that started it.

        Re-checks every gate at send time, because up to 5 s have passed: Climate Advisor must still want the fan
        on, the occupant must not have taken over, the house must not have sealed. A refusal is logged with its
        outcome; a sealed house also closes the session it was starting (the fan is off and stays off).
        """
        if self.host.latched():
            return
        try:
            async with self.host.decision_pass("forced_whf_start"):
                _started = self._whf_forced_start_at
                _occupant_since = bool(
                    isinstance(self._occupant_fan_action_at, datetime)
                    and isinstance(_started, datetime)
                    and seconds_since(_started, now=self._occupant_fan_action_at) >= 0  # Issue #1244: as instants
                )
                # Issue #1205: an occupant fan-off pause that began inside the 5 s gap forbids this start too.
                _hold = self.off_hold_active() is True
                if not self.active or self.override_active or _occupant_since or _hold:
                    _LOGGER.info(
                        "WHF forced start second step skipped: fan_active=%s fan_override=%s occupant_acted=%s"
                        " fan_off_hold=%s reason=%s",
                        self.active,
                        self.override_active,
                        _occupant_since,
                        _hold,
                        reason,
                    )
                    if _occupant_since and self.active and not self.override_active and not _hold:
                        # The occupant's action in the gap was an OFF (an on or timer press would have started a fan
                        # override): the fan is already off from step 1, so no power transition will report it.
                        # Treat it as the occupant's fan-off it is -- Issue #1205's fan-off pause starts.
                        self.on_fan_turned_off(fan_before="on", fan_after="off")
                    return
                if self.host.whf_safety.start_blocked_by_sealed_house():
                    _LOGGER.warning(
                        "WHF forced start abandoned: house sealed, no turn_on into a sealed house reason=%s role=%s",
                        reason,
                        self.host.role,
                    )
                    await self.deactivate(
                        reason=_R("reason_whf_forced_start_abandoned"),
                        restore_hvac=True,
                        release_suppression=True,
                        emit_event=False,
                        safety=True,
                    )
                    return
                self.command_time = dt_util.now()
                self.command_pending = True
                try:
                    await self._send_whf_control_command(True, fan_entity, domain, control_was_on=False)
                finally:
                    self.command_pending = False
                _LOGGER.info("WHF forced start second step sent: turn_on reason=%s role=%s", reason, self.host.role)
        except Exception:
            _LOGGER.warning(
                "WHF forced start second step failed: reason=%s role=%s", reason, self.host.role, exc_info=True
            )

    async def _call_fan_service_with_context(self, domain: str, service: str, entity_id: str) -> None:
        """Issue a fan/switch service call carrying a fresh HA Context (Issue #482).

        HA attaches the originating service call's ``Context`` to the resulting
        state-changed ``Event``. Recording our own context here lets
        ``coordinator.fan.async_entity_changed()`` check ``event.context`` against
        recently-issued CA command contexts as an additional CA-attribution signal,
        alongside the existing ``command_pending``/timing-heuristic guards.

        Scope note: context propagation through third-party fan/switch integrations
        (particularly a one-way RF transmitter entity with no feedback of its own) is
        not guaranteed by HA core — some integrations do not carry the calling
        context through to their own state write. This is why the context check is
        additive/corroborating rather than a replacement for the existing checks.

        Issue #1109: a thin wrapper over ``_call_service_with_context`` (``kind="fan"``), which
        holds the shut-down latch and the observe-only gate.
        """
        await self.host.call_service_with_context(domain, service, {"entity_id": entity_id}, kind="fan")

    def _record_fan_command_context(self, context_id: str) -> None:
        """Record a just-issued CA fan-command context id (Issue #561); see ``_record_command_context``."""
        self.host.record_command_context("fan", context_id)

    def fan_command_context_matches(self, event_context_id: str | None, event_context_parent_id: str | None) -> bool:
        """Return True if either id matches a CA fan command issued in the last 30s (Issue #561).

        Checked by ``coordinator.fan.async_entity_changed()`` in place of the old
        single-id equality check. Fan kind only: a thermostat command's context never counts.
        """
        return self.host.command_context_matches("fan", event_context_id, event_context_parent_id)

    def hvac_fan_restriction_block_reason(self) -> str | None:
        """Return a short reason if hvac_fan_restrict_mode blocks HVAC-fan activation now (pure read, no log)."""
        return self._hvac_fan_restriction_verdict().reason

    def _hvac_fan_restriction_verdict(self) -> HvacFanRestriction:
        """Whether hvac_fan_restrict_mode blocks HVAC-fan activation now, and whether a dry house lifted it.

        Issue #835: 'heat' means never run the HVAC fan while the thermostat is
        currently in cool mode, or off with a cooling cycle within the last 2 hours
        (avoids re-evaporating condensate off wet coils and raising indoor humidity).
        'cool' is the symmetric restriction for heat. 'both' (default) applies no
        restriction. No recorded history for the restricted mode is treated as
        "not recently active" — absence of evidence isn't itself a block.

        Issue #1693 (plan #1507 H2): the "cooled within the last 2h" clause applies only while the house is humid
        (indoor dew point >= ``HVAC_FAN_RESTRICT_DP_F``, released at ``HVAC_FAN_RESTRICT_DP_RELEASE_F``; one verdict
        from the decision's facts, ``humidity_facts.hvac_fan_restrict_humid``). Unknown indoor dew point = the 2 h
        rule as before. The "currently in cool mode" clause and the 'cool' restriction ("heated within 2h") are
        unchanged: heating leaves no condensate on the coil.
        """
        full = self.host.full_off_now()
        if full and self.hvac_fan_thermostat() in full:
            return HvacFanRestriction("the thermostat is completely off while nobody is home")  # Issue #1985
        restrict = self.host.config.get(CONF_HVAC_FAN_RESTRICT_MODE, DEFAULT_HVAC_FAN_RESTRICT_MODE)
        if restrict == HVAC_FAN_RESTRICT_BOTH:
            return HvacFanRestriction(None)

        hvac_state = self.host.zone_guard_state()  # Issue #1546: a cooling source counts wherever it is in the routing
        hvac_mode = hvac_state.state if hvac_state else "unknown"
        window = timedelta(hours=2)

        def _recent(ts_iso: str | None) -> bool:
            if not ts_iso:
                return False
            try:
                ts = datetime.fromisoformat(ts_iso)
            except ValueError, TypeError:
                return False
            now: object = dt_util.now()  # a stubbed clock may return a non-datetime (guarded below)
            if not isinstance(now, datetime):
                return False
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            if now.tzinfo is None:
                now = now.replace(tzinfo=UTC)
            return bool((now - ts) < window)

        if restrict == HVAC_FAN_RESTRICT_HEAT:
            if hvac_mode == "cool":
                return HvacFanRestriction("restricted to heat — HVAC currently in cool mode")
            if hvac_mode == "off" and _recent(self.host.last_hvac_cooling_active):
                humid, indoor_dp = hvac_fan_restrict_humid_from_facts(self.host.facts(dt_util.now()))
                if humid is None:  # indoor dew point unknown: the 2 h rule as before
                    return HvacFanRestriction("restricted to heat — HVAC cooled within the last 2h")
                if humid:
                    return HvacFanRestriction(
                        "restricted to heat — HVAC cooled within the last 2h, humid indoors"
                        f" (indoor_dew_point_f={fmt_dp_log(indoor_dp)})",
                        indoor_dew_point_f=indoor_dp,
                    )
                return HvacFanRestriction(None, dry_lifted=True, indoor_dew_point_f=indoor_dp)
        elif restrict == HVAC_FAN_RESTRICT_COOL:
            if hvac_mode == "heat":
                return HvacFanRestriction("restricted to cool — HVAC currently in heat mode")
            if hvac_mode == "off" and _recent(self.host.last_hvac_heating_active):
                return HvacFanRestriction("restricted to cool — HVAC heated within the last 2h")
        return HvacFanRestriction(None)

    def fan_start_refusal(
        self,
        fan_mode: str,
        *,
        reason: str | None = None,
        restriction: HvacFanRestriction | None = None,
    ) -> tuple[FanCommandResult, str] | None:
        """Why a Climate Advisor fan START would be refused right now, as ``(result, why)``, or None (Issue #1876 B-F2).

        The ONE list, in ``activate()``'s order, read by ``activate()`` itself, the idle night start
        (``natural_vent.start_nat_vent_fan``) and the pause's take-over check (``fan_start_runtime_refusal``), so they
        cannot disagree. ``ALREADY_IN_STATE`` ("already running") is the #392 no-op, not a refusal: each caller decides
        what a running fan means. ``reason`` (only ``activate()``): log each refusal as before and clear a moot
        deferral; without it this is a pure read. ``restriction``: the blower restriction verdict the caller already
        read.

        Order: no fan, fireplace (#1545), the occupant's fan override, the fan-off hold (#1205), an occupant fan press
        settling (#1215), the occupant's protected thermostat change (#714/#1133), already running (#392), indoor
        unreadable (#1370), fan switch gave up (#1050), a sealed house for a whole-house-fan-only install (#1144; with
        BOTH only the whole-house leg is skipped), the blower restriction (#835/#1196/#1693).
        """
        acting = reason is not None
        if fan_mode == FAN_MODE_DISABLED:
            return FanCommandResult.DISABLED, "fan disabled"
        if self.host.fireplace_lock:
            if acting:
                _log = (
                    _LOGGER.debug
                    if self.host.recent_duplicate("fireplace_fan_start_refused", (fan_mode,), window_seconds=600)
                    else _LOGGER.info
                )
                _log("Fan activation refused: a fireplace is on reason=%s role=%s", reason, self.host.role)
            return FanCommandResult.SUPPRESSED, "fireplace on"
        if self.override_active:
            if acting:
                _LOGGER.info("Fan override active — skipping fan activation")
            return FanCommandResult.OVERRIDDEN, "fan override active"
        # Issue #1205 (defense in depth): the occupant's fan-off hold (#1006) forbids EVERY CA-initiated start. Starts
        # only: a stop is never refused, and the occupant's own fan-on never comes through here.
        if self.off_hold_active():
            if acting:
                assert reason is not None  # narrowing for mypy: acting means a reason was given
                # One INFO per hold per caller: key on the reason up to its first " — " or ":".
                _caller = reason.split(" — ")[0].split(":")[0].strip()
                _hold_key = self.off_hold_until.isoformat() if self.off_hold_until else None
                _logged_end, _logged_callers = self.last_fan_off_hold_refusal or (None, frozenset())
                if _logged_end != _hold_key:
                    _logged_callers = frozenset()
                _log = _LOGGER.debug if _caller in _logged_callers else _LOGGER.info
                self.last_fan_off_hold_refusal = (_hold_key, _logged_callers | {_caller})
                _log(
                    "Fan activation refused: occupant's fan-off hold active reason=%s hold_until=%s",
                    reason,
                    dt_util.as_local(self.off_hold_until).isoformat() if self.off_hold_until else None,
                )
            return FanCommandResult.SUPPRESSED, "occupant fan-off hold"
        # Issue #1215: the occupant just pressed the remote; the fan is on its way up. SUPPRESSED, not OVERRIDDEN: no
        # override keeps heat/cool off here, so an open window must still pause it.
        if self._occupant_fan_press_blocks_start(fan_mode):
            if acting:
                _LOGGER.info(
                    "Fan activation skipped: occupant fan press still settling pending_s=%.0f reason=%s role=%s",
                    WHF_OCCUPANT_PRESS_PENDING_S,
                    reason,
                    self.host.role,
                )
            return FanCommandResult.SUPPRESSED, "occupant fan press settling"
        # Issue #714 / #1133 F-D: the occupant's protected thermostat change (override or pending confirmation).
        if self.host.protected_active_mode() is not None:
            if acting:
                _LOGGER.info(
                    "Fan activation skipped: occupant's manual change protected mode=%s override_active=%s "
                    "confirm_pending=%s reason=%s",
                    self.host.protected_active_mode(),
                    self.host.manual_override_active,
                    self.host.override_confirm_pending,
                    reason,
                )
            return FanCommandResult.OVERRIDDEN, "occupant's thermostat change protected"
        # Issue #392 Fix 1c: idempotency -- collapse redundant re-decisions into one real transition.
        if self.active:
            if acting:
                _LOGGER.debug("_activate_fan: already active — no-op (%s)", reason)
            return FanCommandResult.ALREADY_IN_STATE, "already running"
        # Issue #1370 (P5): never START a fan while the indoor temperature is unreadable (after the running no-op: a
        # running fan is left to the blind-fan stop, #1037).
        if self.host.fan_start_blind():
            if acting:
                _LOGGER.info(
                    "Fan activation refused: indoor temperature unreadable reason=%s role=%s", reason, self.host.role
                )
            return FanCommandResult.SUPPRESSED, "indoor temperature unreadable"
        # Issue #1050: the fan switch ignored CA's on-command twice; stay off it until it reads ON.
        if self._fan_readback_gave_up:
            if acting:
                _LOGGER.debug("_activate_fan: skipped -- fan switch ignored CA's on-command twice (%s)", reason)
            return FanCommandResult.SUPPRESSED, "fan switch ignored the on-command"
        # Issue #1144 rule 1 (entry gate): never START the whole-house fan on a sealed house. Zero configured sensors ->
        # the rule does not apply. With BOTH the blower leg still runs (``activate`` skips the WHF leg only).
        if fan_mode == FAN_MODE_WHOLE_HOUSE and self.host.whf_safety.start_blocked_by_sealed_house():
            if acting:
                _LOGGER.info(
                    "Fan activation refused: house sealed, whole-house fan never starts with every door/window "
                    "closed (%s) role=%s",
                    reason,
                    self.host.role,
                )
            return FanCommandResult.SUPPRESSED, "house sealed"
        # Issue #1196/#1693: a start the blower restriction refuses sends nothing (hvac_fan; with BOTH the restriction
        # is applied to the blower leg at its write).
        if fan_mode == FAN_MODE_HVAC:
            _block = restriction.reason if restriction is not None else self.hvac_fan_restriction_block_reason()
            if _block:
                if acting:
                    _LOGGER.info("Feature suppressed: HVAC fan not activated — %s (%s)", _block, reason)
                    # A deferral recorded by an earlier attempt is moot (the start is refused, nothing is pending).
                    self.clear_fan_deferral_record("activate", "hvac_fan_restriction")
                return FanCommandResult.SUPPRESSED, str(_block)
        return None

    async def activate(self, *, reason: str | i18n.Msg, emit_event: bool = True) -> FanCommandResult:
        """Activate fan based on configured fan_mode.

        Args:
            reason: Human-readable trigger source (logged + surfaced in the Activity Report).
            emit_event: When True (default), emit a ``fan_activated`` event to the event log
                so the Activity Report shows every CA fan command with its source. Callers
                that already emit a more specific event for the same transition (the nat-vent
                cycler / exit paths) pass False to avoid a duplicate row (Issue #331 follow-up).

        Returns:
            A ``FanCommandResult`` describing what actually happened (Issue #649) — callers
            that build their own Activity Report event for this same transition use this to
            avoid reporting a state change that didn't happen (rate-limited) or reporting the
            same deferral twice (a duplicate block within the same window).
        """
        reason = msg_text(reason)  # Issue #1341: a Msg reason becomes its English text plus the message
        fan_mode = self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        if fan_mode == FAN_MODE_DISABLED:
            return FanCommandResult.DISABLED

        # Issue #1212: CA now wants the fan ON, so a stop it deferred for the toggle floor is abandoned. Runs before
        # every other early return (override, hold, occupant-press guard, ALREADY_IN_STATE): the intent changed
        # whether or not this start goes out. After DISABLED only: with no fan configured no record can exist.
        self.clear_fan_deferral_record("deactivate", "activation_requested")

        # Issue #1876 (review B-F2): the ONE refusal list, in one order, shared with the idle night start and the
        # pause's "a fan session is about to take over" check. Here it also logs (``reason``) and clears a moot
        # deferral, exactly as the inline checks did.
        _restriction = self._hvac_fan_restriction_verdict() if fan_mode == FAN_MODE_HVAC else HvacFanRestriction(None)
        _refusal = self.fan_start_refusal(fan_mode, reason=reason, restriction=_restriction)
        if _refusal is not None:
            return _refusal[0]
        # Issue #1144 rule 1 with BOTH: the sealed house refuses only the whole-house leg; the blower leg runs.
        _skip_whf_leg = fan_mode == FAN_MODE_BOTH and self.host.whf_safety.start_blocked_by_sealed_house()
        if _skip_whf_leg:
            _LOGGER.info(
                "WHF leg skipped: house sealed, whole-house fan never starts with every door/window closed "
                "(%s) role=%s -- HVAC blower leg unaffected",
                reason,
                self.host.role,
            )

        # Issue #1247: a record long past its applies_at is neither pending nor applied (before the FSM reads it).
        self._expire_stale_fan_deferral_record("activate")

        # Issue #731 Phase 5: routed through resolve_fan_fsm_state().
        from .fan_fsm import FanFsmEventKind

        _rl_from_state = self.lifecycle_state

        _rl_transition = self.resolve_fan_fsm_state(
            kind=FanFsmEventKind.ACTIVATE_REQUESTED,
            origin_state=_rl_from_state,
        )
        # Issue #731 Phase 7 fix: the FSM's own computed rate_limit_applies_at
        # (fan_fsm.py's _transition_on_activate_requested() derives it) must be
        # written back here — a DEFER_NEW-only write (ALLOW/DEFER_DUPLICATE leave these fields untouched; the
        # deleted legacy _fan_toggle_rate_limited() did the same).
        if _rl_transition.rate_limit_outcome is FanToggleRateLimitOutcome.DEFER_NEW:
            self.rate_limited_until = _rl_transition.rate_limit_applies_at
            self.rate_limited_direction = "activate"
        # Issue #757 Step 2 correction: the (since deleted, #1212) legacy _fan_toggle_rate_limited()
        # carried the ONLY logging for this guard — the
        # FSM-authoritative branch never had its own, so this INFO/DEBUG pair (an
        # Observability Requirements-mandated decision-outcome log, per CLAUDE.md)
        # had been silently missing from real production since Phase Fan/WHF (#731)
        # went authoritative, not something this step introduced. Restored here,
        # same text/level split as the deleted method.
        if _rl_transition.rate_limit_outcome is FanToggleRateLimitOutcome.DEFER_DUPLICATE:
            _LOGGER.debug(
                "Fan toggle already deferred until %s — skipping duplicate report (%s)",
                dt_util.as_local(cast(datetime, _rl_transition.rate_limit_applies_at)).strftime("%H:%M:%S"),
                reason,
            )
        elif _rl_transition.rate_limit_outcome is FanToggleRateLimitOutcome.DEFER_NEW:
            # DEFER_NEW needs a real last-toggle timestamp (decide_fan_toggle_rate_limit() returns ALLOW otherwise).
            _elapsed = seconds_since(cast(datetime, self.fan_toggle_command_time), now=dt_util.now())
            _LOGGER.info(
                "Fan toggle deferred: rate limit (%.0fs since last change, min %ds) — %s (%s) — applies at %s",
                _elapsed,
                FAN_MIN_TOGGLE_INTERVAL_S,
                "activate",
                reason,
                dt_util.as_local(cast(datetime, _rl_transition.rate_limit_applies_at)).strftime("%H:%M:%S"),
            )
        if _rl_transition.rate_limit_outcome is not FanToggleRateLimitOutcome.ALLOW:
            return (
                FanCommandResult.RATE_LIMITED_NEW
                if _rl_transition.rate_limit_outcome is FanToggleRateLimitOutcome.DEFER_NEW
                else FanCommandResult.RATE_LIMITED_DUP
            )

        if self.host.refuse_if_shut_down(f"activate fan ({reason})"):
            return FanCommandResult.DISABLED  # existing no-op result; before verify timers
        if self.host.dry_run:
            self._log_fan_dry_run("activate", reason)
            return FanCommandResult.DRY_RUN  # Issue #1304: nothing sent, so nothing may be recorded as started

        _was_deferred = isinstance(self.rate_limited_until, datetime) and self.rate_limited_direction == "activate"
        # Issue #1205: which deferral this start applies (None when it applies none) and the start count before it,
        # for the pending manual-origin fact -- resolved below, once the run is stamped.
        _deferral_applied_at = self.rate_limited_until if _was_deferred else None
        _start_seq_before = self._fan_start_seq
        if _was_deferred:
            _LOGGER.info(
                "5-minute floor expired — applying deferred activation (original reason: %s)",
                reason,
            )
            self.rate_limited_until = None
            self.rate_limited_direction = None

        # Issue #1196 (mirror of the #1144 deactivate-side rule): the 300 s toggle floor counts only a command
        # that actually went out. The stamps are provisional here and rolled back below if nothing was sent
        # (restriction, no usable "on" fan mode), so a refused start is not a toggle.
        _prev_fan_command_time = self.command_time
        _prev_fan_toggle_time = self.fan_toggle_command_time
        self.command_time = dt_util.now()
        self.fan_toggle_command_time = self.command_time
        self.command_pending = True
        _activated_whf = False
        _activated_hvac = False
        _command_issued = False
        try:
            if fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH) and not _skip_whf_leg:
                # Whole-house fan exchanges outdoor air directly — running AC/heat
                # simultaneously fights the fan and wastes energy (Issue #277 Fix C).
                await self.suppress_hvac(reason=_R("reason_whf_active_suppress"))

                # Issue #835: bookkeeping below tracks "this fan_mode has a WHF leg",
                # matching the pre-existing contract — bookkeeping ran unconditionally
                # for FAN_MODE_WHOLE_HOUSE/BOTH even when fan_entity isn't configured
                # (session-intent tracking, not hardware-confirmed). Only the new
                # restriction (HVAC leg below) introduces a real suppression case.
                _activated_whf = True

                fan_entity = self.host.config.get(CONF_FAN_ENTITY)
                if fan_entity:
                    domain = fan_entity.split(".")[0]  # fan, switch or input_boolean
                    _commanded = await self._command_whf_control_entity(True, reason=reason)
                    if _commanded:
                        _command_issued = True
                        _LOGGER.info("Activated %s fan (%s) — %s role=%s", domain, fan_entity, reason, self.host.role)

            if fan_mode in (FAN_MODE_HVAC, FAN_MODE_BOTH):
                # Issue #835: heat/cool/both restriction — never affects the WHF leg
                # above. Blocks only the HVAC-blower write when the configured
                # restriction and recent heat/cool history say so.
                if fan_mode == FAN_MODE_BOTH:
                    _restriction = self._hvac_fan_restriction_verdict()  # after suppress_hvac (cool -> off)
                _restrict_reason = _restriction.reason
                if _restrict_reason:
                    _LOGGER.info("Feature suppressed: HVAC fan not activated — %s (%s)", _restrict_reason, reason)
                else:
                    if _restriction.dry_lifted:
                        _LOGGER.info(
                            "HVAC fan restriction lifted: cooled within the last 2h but dry indoors"
                            " indoor_dew_point_f=%s release_f=%.1f -- the blower may run (%s)",
                            fmt_dp_log(_restriction.indoor_dew_point_f),
                            HVAC_FAN_RESTRICT_DP_RELEASE_F,
                            reason,
                        )
                    # Issue #1546: the blower uses the forced-air thermostat (owner rule), whichever source leads.
                    _fan_target = self.hvac_fan_thermostat()
                    hvac_state = self.host.hass.states.get(_fan_target)
                    hvac_mode = hvac_state.state if hvac_state else "unknown"
                    if hvac_mode == "off":
                        _LOGGER.debug(
                            "Activating HVAC fan-only mode while HVAC is 'off' — "
                            "this is intentional (economizer maintain phase); "
                            "most thermostats support fan circulation independent of heating/cooling"
                        )
                    _fan_modes_on = list(hvac_state.attributes.get("fan_modes") or []) if hvac_state else []
                    _fan_profile_on = self.host.fan_profile_for(_fan_target)
                    _on_value = resolve_fan_mode_command(_fan_modes_on, "on", profile=_fan_profile_on)
                    # Issue #1566 (activate/deactivate mirror): never start a blower this thermostat gives CA no safe
                    # way to stop -- the deactivate below would send nothing and the blower would run on unseen.
                    _off_value_on = resolve_fan_mode_command(_fan_modes_on, "off", profile=_fan_profile_on)
                    if _on_value is not None and _off_value_on is None:
                        _cause: tuple[Any, ...] = (_fan_target, tuple(_fan_modes_on), fan_mode, "no_off")
                        _log_no_off = _LOGGER.debug if self._hvac_fan_no_on_logged_cause == _cause else _LOGGER.warning
                        self._hvac_fan_no_on_logged_cause = _cause
                        _log_no_off(
                            "Feature suppressed: HVAC fan not activated -- no fan mode on this thermostat is known to "
                            "leave the blower idle, so Climate Advisor could not turn it back off (fan_modes=%s, "
                            "Issue #1566) -- %s",
                            _fan_modes_on,
                            reason,
                        )
                    elif _on_value is None:
                        # Issue #1205 (C-a): the economizer retries about twice an hour, so the same unchanged cause
                        # is an ERROR once and a DEBUG line after that. The cause is the thermostat, its offered
                        # fan_modes and the configured fan mode, so a different thermostat/config logs ERROR again;
                        # a successful command re-arms it.
                        _cause = (_fan_target, tuple(_fan_modes_on), fan_mode)
                        _log_no_on = _LOGGER.debug if self._hvac_fan_no_on_logged_cause == _cause else _LOGGER.error
                        self._hvac_fan_no_on_logged_cause = _cause
                        _log_no_on(
                            "Cannot activate HVAC fan — entity's fan_modes=%s has no 'on' value or "
                            "named speed tier (Issue #893) — skipping command",
                            _fan_modes_on,
                        )
                    else:
                        self._hvac_fan_no_on_logged_cause = None
                        await self.send_hvac_fan_mode(_fan_target, _on_value)
                        self._hvac_fan_session_entity = _fan_target  # the off goes to the blower that got the on
                        _activated_hvac = True
                        _command_issued = True
                        _LOGGER.info("Activated HVAC fan (fan_mode=%s) — %s role=%s", _on_value, reason, self.host.role)

            if not _activated_whf and not _activated_hvac:
                # Nothing was actually turned on this call — the only way to reach
                # this with fan_mode != DISABLED is fan_mode=hvac_fan (no WHF leg)
                # and the restriction blocked the HVAC leg. Do not mark the fan
                # active or emit a fan_activated event for a command that never
                # happened. Issue #1196: and no toggle was made, so roll the stamps back.
                self.command_time = _prev_fan_command_time
                self.fan_toggle_command_time = _prev_fan_toggle_time
                return FanCommandResult.SUPPRESSED

            if not _command_issued:
                # Issue #1196 (mirror of the #1144 deactivate side): the session bookkeeping below stands, but no
                # command went out (no control entity configured, or it already agreed), so no toggle happened.
                self.fan_toggle_command_time = _prev_fan_toggle_time
                self.command_time = _prev_fan_command_time  # also: an echo-window must not open (#1144)

            # Issue #731 Phase 5: deliberately NOT routed through resolve_fan_fsm_state().
            # This is the raw hardware-activation write itself — the FSM's physical axis
            # (fan_lifecycle.py's _derive_physical()) is DERIVED FROM active, so
            # deciding what to write here based on a state that itself reads what's about
            # to be written would be circular. The rate-limit decision immediately above
            # (which genuinely IS FSM-dispatched) already gated whether we reach this line
            # at all; by the time we're here the real command has already been issued and
            # this write simply records ground truth. Stays a direct write in both
            # activate() and deactivate(), same reasoning both places.
            self.active = True
            self.on_since = dt_util.now().isoformat()
            self._fan_start_seq += 1  # Issue #1205: a fan start for the pending-fact bookkeeping
            # Issue #1205: the ONE place every deferred activation lands, whichever caller retried it. Resolved here,
            # synchronously after the run is stamped, so no caller's later _paused_by_door write can pre-empt it.
            self._resolve_fan_manual_origin_pending_on_start(
                deferral_applied_at=_deferral_applied_at, seq_before=_start_seq_before
            )
            self.host.record_action(_R("action_fan_activated"), reason)
            if emit_event and self.host.emit_event:
                self.host.emit_event(
                    "fan_activated",
                    {"reason": reason, "fan_mode": fan_mode, "fan_device": _fan_device_label(self.host.config)},
                )

            # Post-fan setpoint verify: Ecobee may revert to comfort program after a fan command.
            self.host.arm_post_fan_setpoint_verify("_fan_on_verify_cancel")

            # Issue #327: thermostatic backstop timer — fires every 5 min while the fan
            # is CA-owned; calls natural_vent.fan_thermostat_check so a slow-updating outdoor sensor
            # cannot leave the fan running indefinitely between state-listener events.
            self.start_fan_thermo_backstop()
        except Exception:
            if not _command_issued:
                # Nothing went out before the failure: no toggle, no echo window (mirror of deactivate()).
                self.command_time = _prev_fan_command_time
                self.fan_toggle_command_time = _prev_fan_toggle_time
            raise
        finally:
            self.command_pending = False
        return FanCommandResult.EXECUTED

    def start_fan_thermo_backstop(self) -> None:
        """Start (or restart) the 5-minute thermostatic backstop timer (Issue #327).

        The timer is self-rescheduling: each fire re-schedules the next tick before
        calling natural_vent.fan_thermostat_check, so it runs continuously while the fan is active.
        Cancelled by deactivate and cleanup. Issue #1102: a shut-down engine refuses
        to arm, so a tick already in flight during cleanup() cannot re-arm the chain.
        """
        if self.host.refuse_if_shut_down("arm fan thermostatic backstop"):
            return
        if self._fan_thermo_cancel:
            self._fan_thermo_cancel()
            self._fan_thermo_cancel = None

        # Issue #561: stamp this chain with the current generation before scheduling —
        # see _fan_thermo_generation's declaration for why.
        self._fan_thermo_generation += 1
        _my_generation = self._fan_thermo_generation

        @callback
        def _thermo_tick(_now: Any) -> None:
            self._fan_thermo_cancel = None
            if _my_generation != self._fan_thermo_generation:
                _LOGGER.debug(
                    "Fan thermo backstop tick (generation %d) superseded by generation %d —"
                    " a newer chain already started; this stale chain self-terminates",
                    _my_generation,
                    self._fan_thermo_generation,
                )
                return
            self.host.hass.async_create_task(self._thermo_backstop_task())

        self._fan_thermo_cancel = self.host.call_later(5 * 60, _thermo_tick)

    async def _thermo_backstop_task(self) -> None:
        """Execute a thermostatic check and reschedule the backstop (Issue #327)."""
        indoor = self.host.indoor_temp_f()
        outdoor = self.host.last_outdoor_temp
        # Issue #882: sealed-house backstop runs first — catches a WHF (including a
        # manually/RF-remote-overridden one) still running against a closed house, in
        # case the event-driven handle_all_doors_windows_closed() path was ever missed
        # (a race, a dropped/coalesced sensor event). Worst-case latency is this timer's
        # own 5-minute cadence; a no-op whenever any monitored sensor is open.
        await self.host.whf_safety.enforce("backstop")
        # Issue #423: self-healing physical-state check — if active is stale (e.g.
        # from a reconcile that "adopted" a fan that was never actually turned on),
        # correct it here so natural_vent.fan_thermostat_check()/natural_vent.nat_vent_temperature_check() below see
        # the corrected state instead of stale-True on this same tick.
        self._reconcile_physical_drift()
        await self.host.fan_thermostat_check(indoor=indoor, outdoor=outdoor, trigger="timer")
        # Issue #402 follow-up: natural_vent.nat_vent_temperature_check() (the function that owns the
        # cycling on/off-threshold decision) is otherwise invoked ONLY when the coordinator
        # detects the thermostat's current_temperature attribute change — it has no timer
        # of its own. natural_vent.fan_thermostat_check()'s backstop above only protects the coarser
        # hard floor (comfort_heat), not the cycling off-threshold, so indoor could sit
        # below the cycling off-threshold for minutes with nothing re-checking until a
        # genuine new temperature-changed event arrived. Piggyback the existing 5-minute
        # timer to also re-evaluate cycling while nat-vent is active.
        if self.host.natural_vent_active and indoor is not None:
            await self.host.nat_vent_temperature_check(indoor, outdoor=outdoor)
        # Issue #1037: with indoor unreadable every indoor-dependent exit above is blind
        # (comfort floor, away ceiling, outdoor-rise, cycling) — time the outage, alert the
        # owner, and end a CA-owned nat-vent session if it does not self-resolve. Runs after
        # the checks above and before the re-arm decision; wrapped so a failure here can
        # never stop the backstop chain from re-arming (the only thing still watching the fan).
        try:
            await self.host.indoor_blind_check(indoor)
        except Exception:
            _LOGGER.warning("Blind-fan check failed on backstop tick; backstop continues", exc_info=True)
        # Re-arm only if the fan is still active after the check. Architecture-reset
        # Step 2: the decision now lives in desired_state.decide_fan_thermo_backstop() —
        # this method still owns actually calling start_fan_thermo_backstop() to
        # schedule the real timer.
        #
        # Issue #731 Phase 5: routed through resolve_fan_fsm_state(). Per fan_fsm.py's
        # own _transition_on_thermo_backstop_tick() docstring, this kind never changes
        # to_state (the timer-arm decision is not one of the 5 composed axes); the
        # real start_fan_thermo_backstop() call stays in the shell below, reading
        # thermo_backstop_should_be_armed off the returned transition.
        from .fan_fsm import FanFsmEventKind

        _backstop_origin_state = self.lifecycle_state

        _backstop_transition = self.resolve_fan_fsm_state(
            kind=FanFsmEventKind.THERMO_BACKSTOP_TICK,
            origin_state=_backstop_origin_state,
        )
        if _backstop_transition.thermo_backstop_should_be_armed:
            self.start_fan_thermo_backstop()

    def cancel_fan_thermo_backstop(self) -> None:
        """Cancel the thermostatic backstop timer (Issue #327)."""
        if self._fan_thermo_cancel:
            self._fan_thermo_cancel()
            self._fan_thermo_cancel = None

    def _whf_command_readback_on(self, fan_mode: str) -> bool | None:
        """Read back CA's own whole-house-fan on-command from the command entity (Issue #1050).

        Occupant: a fan switch that silently ignores "on" no longer leaves the AC suppressed forever.

        Only meaningful where there is no feedback ground truth (fan_state_feedback off -- the
        default). Returns:
          * False -- the command entity reads off AND its ``last_changed`` is older than CA's last
            fan toggle command: the switch never reacted (the ignored-command case);
          * True  -- the command entity reads on;
          * None  -- unknowable or not CA's to judge: WHF/BOTH only (the HVAC fan is a different
            mechanism), a CA-owned session only (a manual/RF-remote session has no CA command to read
            back), no command recorded yet, entity missing/unavailable, or ``assumed_state`` (remote /
            IR / momentary transmitters that cannot report state are left alone), or the entity
            changed AFTER the command (someone turned it off -- the manual-change listener owns that).
        """
        if fan_mode not in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
            return None
        if self.override_active or self.fan_toggle_command_time is None:
            return None
        fan_entity = self.host.config.get(CONF_FAN_ENTITY)
        if not fan_entity:
            return None
        state = self.host.hass.states.get(fan_entity)
        on = fan_entity_on(state)
        if on is None or on:
            return on
        changed = getattr(state, "last_changed", None)
        try:
            if isinstance(changed, datetime) and changed < self.fan_toggle_command_time:
                return False
        except TypeError:  # naive vs aware -- cannot compare, so do not judge
            return None
        return None

    def _announce_fan_readback_failure(self) -> None:
        """One warning per episode when a retried fan command is ignored again (Issue #1050)."""
        step = next_fallback_episode(
            "fan_command_ignored", self._fan_readback_announced, self._fan_readback_since, dt_util.now()
        )
        self._fan_readback_announced, self._fan_readback_since = step.announced, step.since
        if step.kind == "fallback":
            _LOGGER.warning(
                "Fan command ignored twice: the whole-house fan switch does not react to turn_on, so "
                "Climate Advisor has released the AC and will not rely on the fan. Check the fan switch "
                "or enable fan-state feedback"
            )

    def _note_fan_readback_recovered(self) -> None:
        """The fan entity reads on again: close any read-back episode and reset the retry budget."""
        if self._fan_readback_attempts == 0 and self._fan_readback_announced is None and not self._fan_readback_gave_up:
            return
        step = next_fallback_episode(None, self._fan_readback_announced, self._fan_readback_since, dt_util.now())
        self._fan_readback_attempts = 0
        self._fan_readback_gave_up = False
        self._fan_readback_announced, self._fan_readback_since = None, None
        if step.kind == "recovered":
            _LOGGER.info("Fan command read-back recovered: the fan switch reacts to commands again")

    def _reconcile_physical_drift(self) -> None:
        """Detect and self-correct a stale active=True with no matching physical fan (Issue #423).

        Closes the gap that let the reported incident persist for 3.5+ hours: nothing
        previously compared `active`'s belief against the real configured fan entity's
        physical state and corrected it — `fan.status()`/`fan.whf_status()`
        already do this comparison, but only to render "active (unconfirmed)" in the UI.

        Applies to FAN_MODE_WHOLE_HOUSE/FAN_MODE_BOTH with fan_state_feedback enabled (ground
        truth from `physical_state`) and, as of Issue #988, FAN_MODE_HVAC
        (ground truth from the thermostat's own `fan_mode`/`hvac_action` attributes — the same
        live read `fan.hvac_status()`'s stale-flag warning already uses, just now also
        driving a real correction instead of only a log line). `FAN_MODE_BOTH` deliberately
        keeps its existing WHF-only ground truth unchanged here — it has two independent
        physical fan mechanisms sharing one `active` flag, a pre-existing, separately
        tracked limitation (see `fan.running_for_reconcile()`'s docstring);
        resolving that is out of scope for this fix. Command-only mode for WHF
        (`physical_state()` returns None) still has no ground truth to
        compare against and remains a no-op.

        Guards against two false-positive sources:
        - Recent CA command echo/lag: skip if a fan command was issued in the last 30s
          (`recent_command`, the same guard `fan.async_entity_changed()`
          already uses for this exact purpose).
        - Single-tick transient: requires the drift to persist across 2 consecutive backstop
          ticks (5 min apart) before correcting, so a momentary sensor flap doesn't trigger a
          correct-then-immediately-re-adopt cycle every 5 minutes.

        On confirmed drift, clears the stale flags via `_clear_fan_flags_and_start_grace()`
        with `preserve_nat_vent_session=True` — the nat-vent session survives so the
        immediately-following `natural_vent.nat_vent_temperature_check()` call in `_thermo_backstop_task()`
        can re-fire `activate()` on the same tick if conditions still warrant it.

        Architecture-reset Step 2 (session state machine slice): the decision itself now
        lives in `fan_drift_reconciliation.decide_fan_drift_reconciliation()` — this method
        only reconstructs the pure inputs and applies the returned outcome's side effects.
        """
        fan_mode = self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        recent_fan_command = bool(self.recent_command and self.recent_command(threshold_seconds=30.0))
        # Issue #1215: the same command-memory predicate as the safety stop -- a start still spinning up (control
        # entity on, power reading not yet on) is lag, not drift.
        if not recent_fan_command and self.whf_command_in_flight("on") is not None:
            recent_fan_command = True
        # Issue #988: FAN_MODE_HVAC has no separate physical-state callback (there's no
        # second entity to poll) — its "ground truth is available" condition is simply
        # "the climate entity resolves", checked inline below rather than via this callback.
        _physical_cb = self.physical_state
        physical_state_available = bool(_physical_cb) or fan_mode == FAN_MODE_HVAC
        # Mirrors the original code's laziness: only actually read live physical state
        # once every cheaper guard (fan active, applicable archetype, no recent CA
        # command echo) has already passed — avoids an unnecessary state read otherwise.
        physical_on = None
        _readback_drift = False
        _applicable_archetype = fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_HVAC, FAN_MODE_BOTH)
        if self.active and _applicable_archetype and not recent_fan_command:
            if fan_mode == FAN_MODE_HVAC:
                # Same live read fan.hvac_status()'s _thermostat_fan_on() closure and
                # fan.running_for_reconcile() already use — reuse, not a
                # fourth copy of this attribute read.
                _drift_entity = self.hvac_fan_session_thermostat()  # Issue #1546: the blower the session runs
                _cs_drift = self.host.hass.states.get(_drift_entity)
                physical_on = (
                    is_thermostat_fan_physically_active(
                        _cs_drift.attributes.get("fan_mode", ""),
                        str(_cs_drift.attributes.get("hvac_action", "")).lower(),
                        profile=self.host.fan_profile_for(_drift_entity),
                    )
                    if _cs_drift is not None
                    else None
                )
            elif physical_state_available and _physical_cb is not None:  # (not HVAC here: the callback is set)
                physical_on = _physical_cb()
                if physical_on is None:
                    # Issue #1050 (#1048 change 21): no feedback ground truth (the default) -- read
                    # back CA's own on-command from the command entity. False only when that entity
                    # never reacted to the command (last_changed older than the command).
                    physical_on = self._whf_command_readback_on(fan_mode)
                    _readback_drift = physical_on is False

        # Issue #446 instrumentation: log the raw inputs on EVERY tick, not just on confirmed
        # drift, so a future recurrence has real evidence instead of inference. `physical_on`
        # already reflects whatever entity the coordinator treats as ground truth (fan_state_entity
        # when configured, else the command entity) — logged alongside the command entity's own
        # reported state for direct comparison.
        _command_state = self.host.hass.states.get(self.host.config.get(CONF_FAN_ENTITY) or "")
        _LOGGER.debug(
            "Fan drift tick: fan_active=%s fan_mode=%s recent_command=%s physical_available=%s"
            " physical_on=%s readback=%s command_entity_state=%s tick_count=%d",
            self.active,
            fan_mode,
            recent_fan_command,
            physical_state_available,
            physical_on,
            _readback_drift,
            _command_state.state if _command_state else "unavailable",
            self.fan_drift_tick_count,
        )

        # Issue #757 Step 2 correction: the deleted legacy closure that used to gate
        # this block contained real, non-mirror-sync side effects beyond the FSM's
        # own flag-composition — decide_fan_drift_reconciliation() itself,
        # fan_drift_tick_count bookkeeping, _emit_event_callback("fan_cancel", ...),
        # _clear_fan_flags_and_start_grace() (grace-period start),
        # release_hvac_and_reclassify() (WHF suppression release + reclassify), and
        # scheduling the real hardware off-command (_command_whf_control_entity via
        # _do_drift_reconciliation_off_command()) on FanDriftOutcome.CORRECT.
        # fan_fsm.py's _transition_on_drift_tick() only composes the fan_active flag
        # for this outcome — none of those other side effects have an FSM-branch
        # equivalent. tests/test_fan_control.py's TestReconcileFanPhysicalDrift/
        # TestReconcileFanDriftIntegrationLoadBearing/TestCommandWhfControlEntityWiring/
        # TestReconcileFanDriftBookkeeping suites confirmed this is live, expected
        # behavior (not dead code) — deleting it broke 10 tests. Restored here as an
        # unconditional shell, matching the Group-1 "real write first, dispatch
        # purely for mirror-sync" pattern already used by the WHF_SUPPRESSION_
        # REQUESTED/WHF_RELEASE_REQUESTED call sites.
        from .fan_fsm import FanFsmEventKind

        _drift_origin_state = self.lifecycle_state

        inputs = FanDriftInputs(
            fan_active=self.active,
            fan_mode=fan_mode,
            recent_fan_command=recent_fan_command,
            physical_state_available=physical_state_available,
            physical_on=physical_on,
            tick_count=self.fan_drift_tick_count,
        )
        outcome, next_tick_count = decide_fan_drift_reconciliation(inputs)
        self.fan_drift_tick_count = next_tick_count

        if outcome is FanDriftOutcome.RESET and physical_on is True and inputs.fan_active:
            self._note_fan_readback_recovered()

        if outcome is FanDriftOutcome.AWAITING:
            _LOGGER.info(
                "Fan physical-state drift detected (tick %d/2): _fan_active=True but physical"
                " state=off — awaiting confirmation tick before correcting",
                next_tick_count,
            )
        elif outcome is FanDriftOutcome.CORRECT:
            # Issue #1050 (#1048 change 21): a read-back drift means the fan's command entity never
            # reacted to CA's on-command. First time: release and let the nat-vent re-fire retry
            # (NO grace period -- it would block that retry). Second time: give up through the normal
            # correction (grace gates re-activation) and raise ONE warning episode.
            _readback_retry = _readback_drift and self._fan_readback_attempts == 0
            if _readback_drift:
                self._fan_readback_attempts += 1
                _LOGGER.info(
                    "Fan command ignored: command entity never reacted to CA's on-command (attempt %d) -- %s",
                    self._fan_readback_attempts,
                    "releasing and retrying once" if _readback_retry else "giving up",
                )
                if not _readback_retry:
                    self._announce_fan_readback_failure()
            else:
                _LOGGER.warning(
                    "Fan physical-state drift confirmed over 2 backstop ticks: _fan_active=True but"
                    " physical state=off — self-correcting stale flag (Issue #423)"
                )
            # Issue #561: preserving the nat-vent session across this correction (so
            # natural_vent.nat_vent_temperature_check() can immediately re-fire) is only correct if the
            # session is still justified by an open sensor. Computed before the event so the
            # read-back row can say what actually happened (session kept vs. AC released).
            _was_nat_vent_active = self.host.natural_vent_active
            _preserve_session = _was_nat_vent_active and self.host.any_monitored_sensor_open()
            if _readback_drift and not _readback_retry:
                self._fan_readback_gave_up = True
            if self.host.emit_event:
                _cancel_payload: dict[str, Any] = {
                    "trigger": "physical_drift_correction",
                    "reason": _R("reason_drift_confirmed"),
                    "fan_device": _fan_device_label(self.host.config),
                }
                if _readback_drift:
                    _cancel_payload["reason"] = _R("reason_fan_command_ignored")
                    _cancel_payload["readback"] = True
                    _cancel_payload["retry"] = _readback_retry
                    _cancel_payload["session_kept"] = bool(_preserve_session)
                self.host.emit_event("fan_cancel", _cancel_payload)
            # Issue #561: preserving the nat-vent session across this correction (so
            # natural_vent.nat_vent_temperature_check() can immediately re-fire below) is only correct if
            # the session is still legitimately justified by an open sensor. Without this
            # check, a session whose windows already closed while the physical-drift-confirm
            # was pending (2 backstop ticks = ~10 min) would be preserved indefinitely — with
            # no further log line — until temperature happened to cross a cycling threshold
            # again, at which point the fan would reactivate against a sealed house. If the
            # session is no longer justified, end it for real (preserve=False) and release any
            # WHF HVAC suppression it was holding, mirroring on_fan_turned_off()'s genuine
            # fan-off sequence.
            if _was_nat_vent_active and not _preserve_session:
                _LOGGER.warning(
                    "Nat-vent session force-closed during physical-drift correction — no"
                    " monitored sensor is open, so the session cannot legitimately still be"
                    " open (Issue #561)"
                )
            self._clear_fan_flags_and_start_grace(
                reason=_R("reason_drift_confirmed"),
                trigger_label="physical_drift_correction",
                preserve_nat_vent_session=_preserve_session,
                source="automation",
                **({"start_grace": False} if _readback_retry else {}),
            )
            if _was_nat_vent_active and not _preserve_session:
                self.release_hvac_and_reclassify(reason=_R("reason_drift_sensors_closed"))
            _stale_on_belief = not _readback_drift
            # (Skipped for a read-back drift: the command entity already reads off and never reacted
            # to CA, so there is no stale "on" belief to sync -- Issue #1050.)
            if fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH) and _stale_on_belief:
                # Issue #449: the control entity's own HA-reported state can silently stay
                # stuck "on" (a one-way transmitter has no feedback of its own) even though
                # ground truth has just confirmed the fan is physically off — reconcile it now
                # so the very next reactivation attempt (natural_vent.nat_vent_temperature_check()'s
                # immediate same-tick re-fire, when the session was preserved above)
                # starts from a control entity that genuinely reads "off".
                #
                # Issue #482: this off-command must set the same command_pending/
                # command_time bookkeeping every other command site sets, so
                # fan.async_entity_changed() (coordinator.py) can suppress the resulting
                # state-change event as CA-initiated instead of misclassifying it as manual
                # (which would start a spurious grace period). The bookkeeping is stamped
                # HERE, synchronously, before the task is scheduled — not inside the task body
                # — so there is no window where the entity-changed listener could observe a
                # stale/unset command_pending before the task actually runs.
                self.command_time = dt_util.now()
                self.command_pending = True

                async def _do_drift_reconciliation_off_command() -> None:
                    try:
                        await self._command_whf_control_entity(False, reason=_R("reason_drift_confirmed"))
                    finally:
                        self.command_pending = False

                self.host.hass.async_create_task(_do_drift_reconciliation_off_command())
            # Issue #988: FAN_MODE_HVAC deliberately sends no hardware command here, unlike
            # WHF above. The ground truth this branch just confirmed drift against IS the
            # climate entity's own fan_mode/hvac_action attributes — the same entity a
            # set_fan_mode write would target — so there is no separate control entity whose
            # state could be lingering stale (Issue #449's rationale for WHF does not apply).
            # The flag-clear above (_clear_fan_flags_and_start_grace()) is the entire
            # correction needed; a redundant "turn off" write to an entity already confirmed
            # off adds a real hardware call with no correctness benefit.

        # Real writes above already own active for the CORRECT outcome (via
        # _clear_fan_flags_and_start_grace()) and leave it untouched otherwise; this
        # dispatch is purely the mirror-sync/audit-trail step, matching every other
        # Group-1 call site — fan_fsm.py's own to_state projection for DRIFT_TICK
        # (fan_fsm.py's _transition_on_drift_tick()) reads active fresh via
        # build_fan_fsm_inputs() at dispatch time and round-trips it unchanged for
        # every outcome except CORRECT, where it independently derives the same
        # False the real write above already applied — so no restore is needed.
        self.resolve_fan_fsm_state(
            kind=FanFsmEventKind.DRIFT_TICK,
            origin_state=_drift_origin_state,
            fan_drift_tick_count=inputs.tick_count,
        )

    async def deactivate(
        self,
        *,
        reason: str | i18n.Msg,
        restore_hvac: bool = True,
        release_suppression: bool | None = None,
        emit_event: bool = True,
        safety: bool = False,
        abandons_deferral: bool = True,
        ends_economizer: bool = True,
    ) -> FanCommandResult:
        """Deactivate fan based on configured fan_mode.

        ``ends_economizer`` (Issue #1705): a stop that went out, or found the fan already off, ends a running
        economizer session (``window_cooling.end_for_stopped_fan()``), whoever asked: the economizer acts
        only on a phase change, so a session left with no fan never restarts it. ``window_cooling.end()``
        passes False (it ends its own session). DISABLED / OVERRIDDEN / RATE_LIMITED / DRY_RUN leave it.

        Args:
            reason: Human-readable reason for deactivation (logged + surfaced in the report).
            restore_hvac: When True (default), restores the HVAC mode that was suppressed
                when the whole-house fan activated. Pass False during nat-vent cycling
                (Bug 3 / Issue #321) so the session can continue without re-engaging HVAC
                between cycles — the fan turns off temporarily, but HVAC stays suppressed.
            release_suppression: Whether this call ends WHF ownership of the thermostat
                (clears ``pre_fan_hvac_mode``) independent of whether it also *writes* a
                restored mode right now. Defaults to ``restore_hvac`` when not given, matching
                historical behavior for existing callers. Genuine session-end callers
                (``natural_vent.exit_nat_vent()``'s sensor-open branch, the reconcile "no-fan" branch) pass
                ``True`` explicitly even when ``restore_hvac=False`` (don't write into an open
                window, but don't strand the snapshot either) — see Issue #618. Mid-session
                cycling-off (``natural_vent.nat_vent_temperature_check()``) leaves this at its
                ``restore_hvac``-tracking default (``False``) since that stranding is
                intentional — the session is still ongoing and expected to resume.
            emit_event: When True (default), emit a ``fan_deactivated`` event so the Activity
                Report shows every CA fan-off with its source. Callers that already emit a
                more specific event for the same transition (nat-vent cycler / exit paths)
                pass False to avoid a duplicate row (Issue #331 follow-up).
            safety: Issue #1144 (supersedes Issue #748's ``bypass_absolute_override``) — a
                WHF safety stop: the sealed-house rule or the hard AC/WHF mutex. Such a stop is a
                physical invariant, not routine automation second-guessing, so it (a) skips the
                Issue #486 RF-remote-timer-absolute guard, (b) keys idempotency on the fan's
                PHYSICAL state instead of ``active`` (an override-only fan has
                ``active=False`` yet is running — the old guard reported ALREADY_IN_STATE
                and left it running, Issue #1144 H2), (c) bypasses the 300 s toggle rate limit
                via the fan FSM's ``rate_limit_bypass`` input, and (d) never touches the HVAC
                blower in ``FAN_MODE_BOTH`` (rule 1 covers the whole-house fan only). Every other
                caller must leave this False.
            abandons_deferral: Issue #1212 — True (default) when this call is CA deciding the fan should be
                OFF, which abandons a start deferred by the toggle floor (and a #1205 pending fact bound to it).
                Only the reconcile "no-fan" branch passes False: it is bookkeeping ("fan confirmed off, release
                any stranded suppression"), not a stop decision, and the deferred start it would otherwise drop
                is still retried by the paused-reactivation / nat-vent paths, which never read the record.

        Returns:
            A ``FanCommandResult`` describing what actually happened (Issue #649) — see
            ``activate()``'s matching docstring note.
        """
        reason = msg_text(reason)  # Issue #1341: a Msg reason becomes its English text plus the message
        if release_suppression is None:
            release_suppression = restore_hvac
        _arm_release_after_stop = False
        if (restore_hvac or release_suppression) and self.host.whf_safety.restore_deferred():
            # Issue #1215 (Rule 2): the one gated release owns this restore; it waits for the fan to read off.
            _LOGGER.info(
                "HVAC restore deferred to the sealed-house release: reason=%s restore_pending=%s fan_on=%s",
                reason,
                self.host.whf_safety.restore_pending,
                self.fan_physically_on_for_release(),
            )
            # Issue #1271: that release only runs while ``whf_safety.restore_pending`` is set, and a stop that does not
            # come from the sealed-house enforcer (a nat-vent exit on a window close, the reconcile, a comfort-floor
            # exit...) never set it: the fan stopped and the thermostat stayed suppressed for hours. When THIS call
            # goes on to stop the fan, it arms the release itself (below, once the stop is out).
            _arm_release_after_stop = not self.host.whf_safety.restore_pending and self.pre_fan_hvac_mode is not None
            restore_hvac = False
            release_suppression = False
        if restore_hvac and self.host.manual_change_protected():
            # Issue #1147 mirror (#1133 family): the ONE place a fan stop writes a pre-suppression HVAC
            # mode back. Every nat-vent / WHF exit that bypasses natural_vent.exit_nat_vent() reaches that write
            # here, so the occupant's change is protected once, not per call site. (An occupant FAN press
            # REPLACES any earlier thermostat change -- handle_fan_manual_override() -- so a snapshot taken
            # under a fan session is never a protected change's mode; the normal pre-fan restore below runs
            # whenever nothing newer is protected.) The suppression is still released.
            _LOGGER.info(
                "HVAC restore skipped: occupant's manual change protected reason=%s override_active=%s "
                "confirm_pending=%s",
                reason,
                self.host.manual_override_active,
                self.host.override_confirm_pending,
            )
            restore_hvac = False
        fan_mode = self.host.config.get(CONF_FAN_MODE, FAN_MODE_DISABLED)
        if not fan_control_enabled(fan_mode):
            if self.active or self.on_since is not None:
                _LOGGER.warning("Fan mode disabled — clearing stale fan_active (%s)", reason)
                self.active = False
                self.on_since = None
            return FanCommandResult.DISABLED

        # Issue #1212 (mirror of the activate() clear): CA now wants the fan OFF, so a start it deferred for the
        # toggle floor is abandoned. Before every other early return (override, ALREADY_IN_STATE, ...), after
        # DISABLED only (no fan configured -> no record can exist). Also drops a pending #1205 fact bound to it.
        # Not for the reconcile "no-fan" bookkeeping call (abandons_deferral=False): no stop was decided there.
        if abandons_deferral:
            self.clear_fan_deferral_record("activate", "deactivation_requested")

        if self.override_active and not safety:
            if self.remote_timer_hours is not None:
                # Issue #486: the override is absolute while an RF remote timer is active —
                # this shutoff (nat-vent exit, comfort-floor breach, cycle-off, etc.) is
                # suppressed and logged (not silently dropped) so the "log-only" absolute-timer
                # behavior is observable. Issue #585: INFO, not WARNING — the mutex/timer logic
                # is working correctly here, not malfunctioning.
                _LOGGER.info(
                    "Fan deactivation suppressed by active RF remote timer (%sh) — reason: %s",
                    self.remote_timer_hours,
                    reason,
                )
            else:
                _LOGGER.info("Fan override active — skipping fan deactivation")
            return FanCommandResult.OVERRIDDEN

        if self.override_active and safety and self.remote_timer_hours is not None:
            # Issue #748/#1144: a WHF safety stop (sealed house, hard AC/WHF mutex) overrides even
            # an active RF remote timer. Logged (not silently proceeding) so the
            # remote-timer-overridden outcome stays observable, matching Issue #486's own
            # observability bar for the opposite (suppressed) outcome above. Issue #585:
            # INFO, not WARNING — the safety stop is working correctly, not malfunctioning.
            _LOGGER.info(
                "Fan deactivation forced despite active RF remote timer (%sh) — WHF safety stop"
                " overrides remote-timer protection — reason: %s",
                self.remote_timer_hours,
                reason,
            )

        # Issue #392 Fix 1c: idempotency guard — collapse redundant re-decisions from
        # multiple gate sites into a single real state transition.
        #
        # Issue #402 follow-up: the fan can already be physically off from a nat-vent
        # cycling-off (natural_vent.nat_vent_temperature_check calls deactivate(restore_hvac=False),
        # which intentionally leaves pre_fan_hvac_mode set so the session survives the
        # cycle). If a later caller asks to restore_hvac=True while the fan is already
        # inactive, a bare early-return here would skip the HVAC-suppression release too —
        # permanently stranding pre_fan_hvac_mode set and blocking all future HVAC writes
        # via owns_hvac(). Only skip the physical "turn fan off" step; still honor a
        # pending HVAC restore.
        #
        # Issue #618: a genuine session-end (release_suppression=True) must clear
        # pre_fan_hvac_mode even when restore_hvac=False (don't write HVAC into an open
        # window, but don't strand the snapshot either — a stranded snapshot kept
        # owns_hvac() reporting True for hours after the session actually ended,
        # blocking apply_classification()'s DEFER_NAT_VENT gate from ever clearing).
        #
        # Issue #1144: a safety stop keys this guard on the fan's PHYSICAL state. An override-only
        # fan (manual/RF press) has ``active=False`` while it physically runs; reading only
        # the flag made every stand-down against it a silent no-op.
        _safety_fan_physically_on = safety and self.host.whf_safety.physically_running()
        if not self.active and not _safety_fan_physically_on:
            if release_suppression and self.pre_fan_hvac_mode is not None:
                _restore_mode = self.pre_fan_hvac_mode

                # Issue #731 Phase 5: routed through resolve_fan_fsm_state().
                #
                # Issue #731 Phase 7 fix: see suppress_hvac()'s matching
                # comment — WHF_RELEASE_REQUESTED is a Group-1 "caller-already-decided"
                # kind, so the real pre_fan_hvac_mode write (and the before/after diff
                # it feeds) is hoisted above the dispatch call.
                from .fan_fsm import FanFsmEventKind

                _whf_origin_state = self.lifecycle_state
                _whf_before = self.owns_hvac()
                self.pre_fan_hvac_mode = None

                self.resolve_fan_fsm_state(
                    kind=FanFsmEventKind.WHF_RELEASE_REQUESTED,
                    origin_state=_whf_origin_state,
                )
                self.host.emit_boolean_transition(
                    before=_whf_before,
                    after=self.owns_hvac(),
                    started=LifecycleEventType.WHF_HVAC_SUPPRESSED,
                    ended=LifecycleEventType.WHF_HVAC_RELEASED,
                    detail=None,
                    caller="_deactivate_fan",
                )
                if restore_hvac:
                    _LOGGER.debug(
                        "_deactivate_fan: fan already inactive but restoring stranded HVAC suppression (%s)", reason
                    )
                    with self.host.mode_change_context("nat_vent"):
                        _stranded_restore_result = await self.host.restore_hvac_mode_gated(
                            _restore_mode,
                            reason=_R("reason_whf_already_stopped_restoring", mode=mode_w(str(_restore_mode))),
                        )
                    if _stranded_restore_result is HvacCommandResult.DRY_RUN:
                        # Issue #1305: observe-only records only what was sent. Nothing reached the thermostat
                        # (it stays where the fan session left it), so no "restored" action/Activity row. The
                        # fan's ownership is still released above: the session is over, and keeping
                        # pre_fan_hvac_mode would make owns_hvac() block the plan after re-enable with
                        # nothing left to release it (the #618 stranding). The re-enable refresh (#1296)
                        # re-applies the plan, which restores heating/cooling for real.
                        _LOGGER.info(
                            "[DRY RUN] Would restore HVAC mode %s after the whole-house fan stopped — %s;"
                            " fan ownership released, nothing sent role=%s",
                            _restore_mode,
                            reason,
                            self.host.role,
                        )
                    # Issue #618: this is the "physical fan was already off, but a snapshot
                    # from an earlier session was still stranded" path — the exact case that
                    # was completely invisible in the dashboard Activity Record in the
                    # 2026-08-10 incident (only a DEBUG log line, no event, no record). The
                    # normal "fan was actively running and gets deactivated now" path a few
                    # lines below already emits fan_deactivated when emit_event=True; this is
                    # the one sibling branch that historically emitted nothing at all, so it's
                    # the only new event added anywhere in this function.
                    # Issue #1308: a release restore that did not land stays pending and is re-sent (the fan's
                    # ownership is released above either way; it starts no grace of its own).
                    self.host.hold_restore_until_landed(
                        None,
                        _stranded_restore_result,
                        target=_restore_mode,
                        reason=_R("reason_whf_release", reason=_nest(reason)),
                    )
                    # Issue #1699 (review): record the mode actually written -- the gated restore may have armed the
                    # other family through the selector, or written nothing at all.
                    _written_mode = self.host.last_gated_restore_mode(_restore_mode)
                    if _stranded_restore_result is not HvacCommandResult.DRY_RUN and _written_mode is not None:
                        self.host.record_action(
                            _R("action_stranded_hvac_restored"),
                            _R("reason_stranded_hvac_restored", reason=_nest(reason), mode=mode_w(str(_written_mode))),
                        )
                        if self.host.emit_event:
                            self.host.emit_event(
                                "stranded_hvac_suppression_restored",
                                {"reason": reason, "restore_mode": _written_mode},
                            )
                else:
                    _LOGGER.debug(
                        "_deactivate_fan: fan already inactive — releasing stranded HVAC suppression"
                        " without restoring mode (%s, prior_mode=%s)",
                        reason,
                        _restore_mode,
                    )
            else:
                _LOGGER.debug("_deactivate_fan: already inactive — no-op (%s)", reason)
            # Issue #733 / Issue #996: a backstop timer should never outlive active
            # reading False IF the session is truly over — if something cleared active
            # without going through the full deactivation path below (e.g. a reconcile
            # branch's direct write), the self-rescheduling thermostatic backstop armed by
            # the earlier activate() call is left running but orphaned. But this branch
            # is also reachable mid-nat-vent-session (a duplicate/redundant deactivate()
            # call landing here while active is already False from a cycling-off toggle
            # but the session is still open) — Issue #733's original "never outlive
            # active reading False" premise doesn't hold there: natural_vent.nat_vent_temperature_check()
            # still needs the backstop alive to notice the fan should cycle back on. Gate on
            # release_suppression (True only when this deactivation genuinely ends WHF's
            # ownership/session — see this method's own docstring) instead of unconditionally
            # cancelling. Do NOT change this to read natural_vent.active directly —
            # natural_vent.exit_nat_vent() calls deactivate() BEFORE natural_vent.end_nat_vent_session() clears
            # that flag, so it is still True at the exact moment a genuine session-end
            # deactivation reaches this line.
            if release_suppression:
                self.cancel_fan_thermo_backstop()
            elif _arm_release_after_stop:
                # Issue #1271 mirror: no command is needed because the flag already reads off, yet the fan still reads
                # physically on (a stop already in flight, or an off whose power reading lags). The restore deferred
                # above would be stranded the same way once that reading flips: hand it to the gated release.
                self.host.whf_safety.arm_restore_pending(fan_already_off=False, verify_timer=True)
            if ends_economizer:
                self.host.window_cooling.end_for_stopped_fan("deactivate_fan", "fan_already_off")  # Issue #1705
            return FanCommandResult.ALREADY_IN_STATE

        # Issue #1247: a record long past its applies_at is neither pending nor applied (before the FSM reads it).
        self._expire_stale_fan_deferral_record("deactivate")

        # Issue #731 Phase 5: routed through resolve_fan_fsm_state().
        from .fan_fsm import FanFsmEventKind

        _rl_from_state = self.lifecycle_state

        _rl_transition = self.resolve_fan_fsm_state(
            kind=FanFsmEventKind.DEACTIVATE_REQUESTED,
            origin_state=_rl_from_state,
            rate_limit_bypass=safety,
        )
        # Issue #731 Phase 7 fix: see activate()'s matching comment — the FSM's
        # own computed rate_limit_applies_at must be written back here, mirroring the
        # DEFER_NEW-only write to rate_limited_until/_direction (the deleted legacy method's side effect).
        if _rl_transition.rate_limit_outcome is FanToggleRateLimitOutcome.DEFER_NEW:
            self.rate_limited_until = _rl_transition.rate_limit_applies_at
            self.rate_limited_direction = "deactivate"
        # Issue #757 Step 2 correction: see activate()'s matching comment — this
        # log had been silently missing from real production since Phase Fan/WHF
        # (#731) went authoritative, not something this step introduced.
        if _rl_transition.rate_limit_outcome is FanToggleRateLimitOutcome.DEFER_DUPLICATE:
            _LOGGER.debug(
                "Fan toggle already deferred until %s — skipping duplicate report (%s)",
                dt_util.as_local(cast(datetime, _rl_transition.rate_limit_applies_at)).strftime("%H:%M:%S"),
                reason,
            )
        elif _rl_transition.rate_limit_outcome is FanToggleRateLimitOutcome.DEFER_NEW:
            # DEFER_NEW needs a real last-toggle timestamp (decide_fan_toggle_rate_limit() returns ALLOW otherwise).
            _elapsed = seconds_since(cast(datetime, self.fan_toggle_command_time), now=dt_util.now())
            _LOGGER.info(
                "Fan toggle deferred: rate limit (%.0fs since last change, min %ds) — %s (%s) — applies at %s",
                _elapsed,
                FAN_MIN_TOGGLE_INTERVAL_S,
                "deactivate",
                reason,
                dt_util.as_local(cast(datetime, _rl_transition.rate_limit_applies_at)).strftime("%H:%M:%S"),
            )
        if _rl_transition.rate_limit_outcome is not FanToggleRateLimitOutcome.ALLOW:
            return (
                FanCommandResult.RATE_LIMITED_NEW
                if _rl_transition.rate_limit_outcome is FanToggleRateLimitOutcome.DEFER_NEW
                else FanCommandResult.RATE_LIMITED_DUP
            )

        if self.host.refuse_if_shut_down(f"deactivate fan ({reason})"):
            return FanCommandResult.DISABLED  # existing no-op result; before verify timers
        if self.host.dry_run:
            self._log_fan_dry_run("deactivate", reason)
            return FanCommandResult.DRY_RUN  # Issue #1304: nothing sent, the fan keeps running, the session stays

        _was_deferred = isinstance(self.rate_limited_until, datetime) and self.rate_limited_direction == "deactivate"
        if _was_deferred:
            _LOGGER.info(
                "5-minute floor expired — applying deferred exit (original reason: %s)",
                reason,
            )
            self.rate_limited_until = None
            self.rate_limited_direction = None

        # Issue #1144: the 300 s toggle floor is stamped only once a command actually went out. A
        # no-op deactivation (the control entity already agreed with the target) used to stamp it
        # anyway, which both opened a bogus rate-limit window and made the occupant's next real
        # fan press look like an echo of a command that was never sent.
        _prev_fan_command_time = self.command_time
        self.command_time = dt_util.now()
        _toggle_stamp = self.command_time
        _command_issued = False
        self.command_pending = True
        try:
            if fan_mode in (FAN_MODE_WHOLE_HOUSE, FAN_MODE_BOTH):
                fan_entity = self.host.config.get(CONF_FAN_ENTITY)
                if fan_entity:
                    domain = fan_entity.split(".")[0]
                    _commanded = await self._command_whf_control_entity(False, reason=reason, safety=safety)
                    if _commanded:
                        _command_issued = True
                        self.fan_toggle_command_time = _toggle_stamp
                        _LOGGER.info("Deactivated %s fan (%s) — %s role=%s", domain, fan_entity, reason, self.host.role)

                # Restore prior HVAC mode that was suppressed when the fan activated
                # (Issue #277 Fix C). Only restore if we have a stored mode to go back to.
                # Skipped during nat-vent cycling (restore_hvac=False) so HVAC stays
                # suppressed between fan-on and fan-off cycles within the same session.
                #
                # Issue #618: release_suppression (independent of restore_hvac) still clears
                # pre_fan_hvac_mode at a genuine session end even when the caller doesn't want
                # a mode written right now (e.g. a window is still open) — otherwise the stale
                # snapshot strands owns_hvac()==True indefinitely, the same bug fixed in
                # the already-inactive branch above.
                if release_suppression and self.pre_fan_hvac_mode is not None:
                    _restore_mode = self.pre_fan_hvac_mode

                    # Issue #392: clear pre_fan_hvac_mode BEFORE issuing the restore write, not
                    # after. owns_hvac() (the Fix 1b choke-point guard in _set_hvac_mode())
                    # treats "_pre_fan_hvac_mode is not None" as "WHF still owns the thermostat" —
                    # the restore write itself ends the suppression session, so ownership must be
                    # released before the write, or the guard self-blocks the very call that is
                    # supposed to un-suppress HVAC.
                    # Issue #731 Phase 5: routed through resolve_fan_fsm_state().
                    #
                    # Issue #731 Phase 7 fix: see suppress_hvac()'s matching
                    # comment — WHF_RELEASE_REQUESTED is a Group-1 "caller-already-
                    # decided" kind, so the real pre_fan_hvac_mode write (and the
                    # before/after diff it feeds) is hoisted above the dispatch call.
                    # FanFsmEventKind already imported earlier in this method (see the
                    # rate-limit section above).
                    _whf_origin_state_release = self.lifecycle_state
                    _whf_before_release = self.owns_hvac()
                    self.pre_fan_hvac_mode = None

                    self.resolve_fan_fsm_state(
                        kind=FanFsmEventKind.WHF_RELEASE_REQUESTED,
                        origin_state=_whf_origin_state_release,
                    )
                    self.host.emit_boolean_transition(
                        before=_whf_before_release,
                        after=self.owns_hvac(),
                        started=LifecycleEventType.WHF_HVAC_SUPPRESSED,
                        ended=LifecycleEventType.WHF_HVAC_RELEASED,
                        detail=None,
                        caller="_deactivate_fan",
                    )
                    if restore_hvac:
                        # Issue #1066 (F4): deliberately a blind restore of the pre-WHF snapshot --
                        # no selector call follows inside deactivate(). Callers that DO
                        # follow with _set_temperature_for_mode() (nat-vent comfort-floor exit)
                        # pass restore_hvac=False so the selector picks the mode.
                        with self.host.mode_change_context("nat_vent"):
                            _whf_restore_result = await self.host.restore_hvac_mode_gated(
                                _restore_mode,
                                reason=_R("reason_whf_stopped_restoring", mode=mode_w(str(_restore_mode))),
                            )
                        # Issue #1308: a release restore that did not land stays pending and is re-sent once the fan
                        # session is over (a caller's follow-up comfort write that lands ends it).
                        self.host.hold_restore_until_landed(
                            None,
                            _whf_restore_result,
                            target=_restore_mode,
                            reason=_R("reason_whf_release", reason=_nest(reason)),
                        )
                    else:
                        _LOGGER.debug(
                            "_deactivate_fan: releasing stranded HVAC suppression without"
                            " restoring mode (%s, prior_mode=%s)",
                            reason,
                            _restore_mode,
                        )

            # Issue #1144: a safety stop in FAN_MODE_BOTH is about the whole-house fan only; the HVAC
            # blower is not part of the sealed-house / mutex rules and is left alone.
            if fan_mode in (FAN_MODE_HVAC, FAN_MODE_BOTH) and not (safety and fan_mode == FAN_MODE_BOTH):
                _deact_target = self.hvac_fan_session_thermostat()  # Issue #1546: the blower that got the on
                _cs_deact = self.host.hass.states.get(_deact_target)
                _fan_modes_deact = list(_cs_deact.attributes.get("fan_modes") or []) if _cs_deact else []
                _deact_value = resolve_fan_mode_command(
                    _fan_modes_deact, "off", profile=self.host.fan_profile_for(_deact_target)
                )
                if _deact_value is None:
                    # Issue #1566: activation is refused when no off value exists, so this is reached only if the
                    # profile changed during the session -- loud, because the blower may still be running.
                    _LOGGER.warning(
                        "HVAC fan deactivate sent nothing: no fan mode on this thermostat is known to leave the blower "
                        "idle (fan_modes=%s, Issue #1566) -- the blower may still be running — %s",
                        _fan_modes_deact,
                        reason,
                    )
                else:
                    await self.send_hvac_fan_mode(_deact_target, _deact_value)
                    self._hvac_fan_session_entity = None
                    _command_issued = True
                    self.fan_toggle_command_time = _toggle_stamp
                    _LOGGER.info(
                        "Deactivated HVAC fan (fan_mode=%s) — %s role=%s", _deact_value, reason, self.host.role
                    )

            # Issue #731 Phase 5: deliberately NOT routed through resolve_fan_fsm_state() —
            # see activate()'s matching comment (raw hardware-deactivation write; the
            # FSM's physical axis is derived FROM this flag, so wiring it here would be
            # circular).
            self.active = False
            self.on_since = None
            if ends_economizer:
                self.host.window_cooling.end_for_stopped_fan("deactivate_fan", "fan_stopped")  # Issue #1705
            if _arm_release_after_stop:
                # Issue #1271: the restore deferred above now belongs to the gated release. Its verify timer (the
                # sealed-house stop's own) re-asks it if the power reading never changes after this stop.
                self.host.whf_safety.arm_restore_pending(fan_already_off=False, verify_timer=True)
            # Issue #327 / Issue #996: only cancel the thermostatic backstop when this
            # deactivation actually ends WHF's ownership/session (release_suppression=True).
            # Mid-session nat-vent cycling-off (natural_vent.nat_vent_temperature_check(), restore_hvac=False,
            # release_suppression left at its restore_hvac-tracking default of False) must leave
            # the backstop armed — it is the only thing (besides a fragile thermostat
            # current_temperature state-change listener) that ever re-invokes
            # natural_vent.nat_vent_temperature_check() to notice the fan should cycle back on. Do NOT
            # change this to read natural_vent.active directly — see the matching
            # comment on the already-inactive branch above for why that's wrong.
            if release_suppression:
                self.cancel_fan_thermo_backstop()
            self.host.record_action(_R("action_fan_deactivated"), reason)
            if emit_event and self.host.emit_event:
                self.host.emit_event(
                    "fan_deactivated",
                    {"reason": reason, "fan_mode": fan_mode, "fan_device": _fan_device_label(self.host.config)},
                )

            # Post-fan setpoint verify: Ecobee may revert to comfort program after a fan command.
            self.host.arm_post_fan_setpoint_verify("_fan_off_verify_cancel")
        finally:
            self.command_pending = False
            if not _command_issued:
                self.command_time = _prev_fan_command_time  # Issue #1144: nothing was sent
        return FanCommandResult.EXECUTED

    def forced_air_thermostat(self, prefer: str | None = None) -> str | None:
        """The thermostat whose blower is the forced-air system (Issue #1545 x #1546): the main one when the zone's
        heating system is forced air, else the second thermostat when its heating system is, else None. Owner ruling
        2026-11-13: the blower always uses the forced-air thermostat, whichever source is selected.

        ``prefer``: a thermostat to answer when it is itself a forced-air one (two forced-air thermostats: the HVAC fan
        stays on the source in use, as before); otherwise the rule above.
        """
        main = self.host.main_climate_entity
        router = self.host.source_router
        main_fa = self.host.config.get(CONF_HEATING_SYSTEM, DEFAULT_HEATING_SYSTEM) == HEATING_SYSTEM_FORCED_AIR
        second = router.second if router is not None else None
        second_fa = second is not None and self.host.config.get(CONF_SECOND_HEATING_SYSTEM) == HEATING_SYSTEM_FORCED_AIR
        if prefer is not None and ((prefer == main and main_fa) or (prefer == second and second_fa)):
            return prefer
        if main_fa:
            return main
        return second if second_fa else None

    def hvac_fan_thermostat(self) -> str:
        """The thermostat an HVAC-fan start commands (Issue #1546 x #1545, owner rule: the blower always uses the
        forced-air thermostat): the source in use when it is forced air, else the zone's forced-air thermostat, else
        the source in use. A one-thermostat zone always answers its thermostat."""
        lead = self.host.climate_entity
        if self.host.source_router is None:
            return lead
        return self.forced_air_thermostat(prefer=lead) or lead

    def hvac_fan_session_thermostat(self) -> str:
        """The thermostat Climate Advisor's HVAC-fan session runs on: the one that received the on-command, so the
        off, the read-back and the orphan release reach the same blower after the source in use changes.

        After a restart (the session is restored, its thermostat is not stored) it is rebuilt from the live
        thermostats: the start resolver's pick when its blower reads on, else the other source whose blower reads on,
        else the pick. A one-thermostat zone always answers its thermostat.
        """
        pick = self.hvac_fan_thermostat()
        router = self.host.source_router
        if router is None:
            return pick
        pinned = getattr(self, "_hvac_fan_session_entity", None)
        if pinned in router.sources:
            return cast(str, pinned)
        for entity in (pick, *(e for e in router.sources if e != pick)):
            cs = self.host.hass.states.get(entity)
            if cs is not None and is_thermostat_fan_physically_active(
                str(cs.attributes.get("fan_mode", "")), "", profile=self.host.fan_profile_for(entity)
            ):
                return entity
        return pick

    async def send_hvac_fan_mode(self, entity: str, value: str, *, blocking: bool = False) -> None:
        """One HVAC-fan ``set_fan_mode`` write to ``entity``: through the router as before when it is the source in
        use, else sent to that thermostat as planned (never moved to the lead)."""
        await self.host.call_service_with_context(
            "climate",
            "set_fan_mode",
            {"entity_id": entity, "fan_mode": value},
            kind="climate",
            blocking=blocking,
            routed=entity != self.host.climate_entity,
        )

    async def stop_for_fireplace(self) -> bool:
        """A fireplace was lit: end Climate Advisor's own fan session (nat-vent, economizer, a fan cycle) and stop the
        whole-house fan whoever started it. True when a fan was running.

        Owner ruling 2026-11-13: the whole-house fan is always off while a fire burns, an occupant-started one
        included, every time and with a notice; the WHF safety enforcer does that stop (``STOP_FIREPLACE``). The
        occupant's own thermostat blower (an HVAC-fan override) is left alone.
        """
        # The enforcer reads the fan physically, so it also catches a WHF running without an override flag.
        self.host.whf_safety.request_check("fireplace_on")
        if self.override_active:
            return not self.override_is_hvac_fan
        if self.host.natural_vent_active:
            await self.host.exit_nat_vent(reason=_R("reason_fireplace_fan_stop"))
            return True
        if self.active:
            await self.deactivate(reason=_R("reason_fireplace_fan_stop"))
            return True
        return False

    # ---- Issue #1587 steps 4 and 5: blower balancing tests and balancing runs -------------------------------------

    def set_blower_trial_state(self, *, running: bool) -> None:
        """The coordinator's blower test or balancing run, mirrored here: while it runs, the blower is Climate
        Advisor's own."""
        self._blower_trial_running = bool(running)

    def note_blower_trial_run(self, start: datetime, end: datetime) -> None:
        """A blower test or balancing run ran from ``start`` to ``end``: its minutes count toward Fan Minimum Runtime
        (the last hour)."""
        if end <= start:
            return
        self._blower_trial_spans = [*self._blower_trial_spans, (start, end)][-12:]

    def blower_trial_credit_s(self, now: datetime) -> float:
        """Seconds of blower tests and balancing runs in the hour before ``now`` (Fan Minimum Runtime counts them as run
        time)."""
        hour_ago = now - timedelta(hours=1)
        total = 0.0
        for start, end in self._blower_trial_spans:
            overlap = (min(end, now) - max(start, hour_ago)).total_seconds()
            if overlap > 0:
                total += overlap
        return total

    def ca_circulation_owns_blower(self) -> bool:
        """True while one of Climate Advisor's own circulations (the fireplace's, or a blower balancing test or run)
        runs the blower in a zone whose blower is its fan: the running blower is not an untracked fan or an
        occupant's."""
        if self.host.fireplace_circulation_owns_blower():
            return True
        return bool(getattr(self, "_blower_trial_running", False)) and self.host.config.get(
            CONF_FAN_MODE, FAN_MODE_DISABLED
        ) in (FAN_MODE_HVAC, FAN_MODE_BOTH)

    async def command_blower_trial(self, entity: str, on: bool) -> bool:
        """Turn the forced-air thermostat's blower on (``fan_mode`` on) or back to its idle value for a blower
        balancing test or balancing run (Issue #1587 steps 4 and 5). A fan-only command on ``entity`` alone, whatever
        the zone's fan mode, like the fireplace circulation: it recirculates indoor air and never touches the
        whole-house fan. Refused (False) when the thermostat offers no usable on value or no value that leaves the
        blower idle, and in observe-only. The command's echo is Climate Advisor's own (the fan command stamp), never an
        occupant's blower press."""
        if on and self.host.full_off_refuses_blower(entity, "Blower balancing"):
            return False
        cs = self.host.hass.states.get(entity)
        modes = list(cs.attributes.get("fan_modes") or []) if cs is not None else []
        profile = self.host.fan_profile_for(entity)
        value = resolve_fan_mode_command(modes, "on" if on else "off", profile=profile)
        if value is None or (on and resolve_fan_mode_command(modes, "off", profile=profile) is None):
            _LOGGER.info(
                "Blower balancing not commanded: the thermostat offers no usable fan mode (fan_modes=%s, want=%s)",
                modes,
                "on" if on else "off",
            )
            return False
        if self.host.dry_run:
            _LOGGER.info(
                "[DRY RUN] Would set the blower to %s for blower balancing (test or run) role=%s", value, self.host.role
            )
            return False
        self.command_time = dt_util.now()
        await self.host.call_service_with_context(
            "climate", "set_fan_mode", {"entity_id": entity, "fan_mode": value}, kind="climate", routed=True
        )
        _LOGGER.info(
            "Blower balancing blower %s (fan_mode=%s) role=%s", "started" if on else "stopped", value, self.host.role
        )
        return True

    def _maybe_restore_fan_off_grace(self, state: dict[str, Any]) -> None:
        """Re-arm a `fan_off` manual grace with meaningful remaining duration (Issue #1006).

        Called at the end of `restore_state()`, after the clean-slate reset above has already
        run. Deliberately narrow: re-arms ONLY when the persisted grace was BOTH manual-sourced
        AND triggered by `fan_off` specifically.

        Why `fan_off` only: it is the one grace trigger confirmed to never set
        `_manual_override_active`/`override_active` (see `on_fan_turned_off()` →
        `_clear_fan_flags_and_start_grace()`), so re-arming just the grace timer here — with no
        companion override-flag restoration — cannot leave `_grace_active=True` with
        `_grace_protects_override=True` and no override flag behind it, which
        `manual_changes.check_orphaned_grace()` would force-cancel within one update cycle (it runs
        every regular cycle with no startup-coalescing gate). The other manual-sourced grace
        triggers are deliberately NOT restored here:
        - `fan_manual_override`/`override_confirmed` are override-protecting
          (`_GRACE_TRIGGERS_PROTECTING_OVERRIDE`) — restoring their grace without also restoring
          the override flag would hit exactly the orphaned-grace collision described above.
        - `dashboard_resume` dispatches its own FSM event kind directly via
          `_start_grace_period_action()` at its real call site (`resume_from_pause()`), bypassing
          the `_start_grace_period()` wrapper this method reuses — restoring it via the wrapper is
          not confirmed correct and needs its own verification pass first.
        `fan_manual_override` is handled by `_stash_fan_manual_override_rearm()` (Issue #1045);
        `dashboard_resume`/`override_confirmed` are recorded in Issue #1046 (closed, not planned).

        Uses the `duration_override` mechanism already built for Issue #677's RF-remote-timer
        restart re-arm — same pattern, sourced from persisted JSON instead of a live RF-remote
        re-announcement.
        """
        persisted = self.host.persisted_manual_grace(state, "fan_off")
        if persisted is None:
            self._restore_fan_off_hold(state)
            return
        remaining_seconds, grace_end_time = persisted
        _LOGGER.info(
            "Fan-off manual grace restored across restart: %.0fs remaining (originally ends %s)",
            remaining_seconds,
            grace_end_time,
        )
        self.host.start_grace_period("manual", trigger="fan_off", duration_override=remaining_seconds)

    def _restore_fan_off_hold(self, state: dict[str, Any]) -> None:
        """Re-arm the fan-off hold on its own when its grace is not the one persisted (Issue #1205).

        The hold survives a thermostat override replacing its grace, so a restart can land with the override's
        grace persisted and the hold still running; the grace is not restored (override-protecting), the hold is.
        A restart in the ordinary case (the fan-off grace itself persisted) re-arms the hold through the grace.
        """
        raw = state.get("fan_off_hold_until")
        if not raw:
            return
        try:
            until = datetime.fromisoformat(raw)
        except TypeError, ValueError:
            return
        if until.tzinfo is None:
            until = until.replace(tzinfo=UTC)
        if until <= dt_util.now():
            return
        self.off_hold_until = until
        _LOGGER.info(
            "Fan-off hold restored across restart: hold_until=%s remaining=%.0fs (no fan-off grace running)",
            until.isoformat(),
            (until - dt_util.now()).total_seconds(),
        )

    def _stash_fan_manual_override_rearm(self, state: dict[str, Any]) -> None:
        """Remember a still-running persisted ``fan_manual_override`` grace for reconcile (Issue #1045).

        Confirmed live 2026-10-09: the occupant turned the whole-house fan on with no RF timer
        token; an HA restart minutes later cleared the override (clean slate), and the startup
        reconcile then read the still-running fan as unwarranted and turned it off.

        Deliberately a stash, not a restore: ``fan_manual_override`` is override-protecting
        (``_GRACE_TRIGGERS_PROTECTING_OVERRIDE``), so applying only its grace here would be
        force-cancelled by ``manual_changes.check_orphaned_grace()`` (no override flag behind
        it). ``_reconcile_locked()`` consumes the stash and re-arms override
        AND grace together via ``handle_fan_manual_override()`` once it has confirmed the fan
        is still physically running and the sealed-house guard (#882) passes.
        """
        self.pending_override_rearm_end = None
        persisted = self.host.persisted_manual_grace(state, "fan_manual_override")
        if persisted is None:
            # Issue #1205 F3: a thermostat override's grace may have replaced the fan grace before the restart; the
            # fan run's own persisted deadline still re-arms it (same reconcile, same checks).
            _own = state.get("fan_override_until")
            try:
                _own_dt = datetime.fromisoformat(_own) if _own else None
            except TypeError, ValueError:
                _own_dt = None
            if _own_dt is not None and _own_dt.tzinfo is None:
                _own_dt = _own_dt.replace(tzinfo=UTC)
            if _own_dt is None or _own_dt <= dt_util.now():
                return
            persisted = ((_own_dt - dt_util.now()).total_seconds(), _own_dt.isoformat())
        remaining_seconds, grace_end_time = persisted
        self.pending_override_rearm_end = grace_end_time
        _LOGGER.info(
            "Fan override restore pending: trigger=fan_manual_override remaining=%.0fs ends=%s"
            " — startup reconcile will re-arm if the fan is still running",
            remaining_seconds,
            grace_end_time,
        )
