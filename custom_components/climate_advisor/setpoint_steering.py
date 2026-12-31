"""What Climate Advisor adds to the comfort target before the thermostat is told: the engine part ``steering``.

* The remote-sensor loop (Issues #1194 / #1838): the bedroom sensor, a remote main sensor or the rooms steer the
  thermostat through an offset on its setpoint; with two sources in use each has its own.
* Humid overcool (Issue #1694): on a humid day the cool setpoint a little lower for a while.
* The sum of those and of the overshoot limiter (``command_adjustments``), and what the thermostat holds of it.

The comfort target itself, the mode and the sending belong to the engine (``AutomationEngine._set_temperature_impl``):
it asks for the adjustments of each write and says afterwards what was sent (``note_sent``). The pure rules are in
``remote_offset``, ``humid_overcool`` and ``room_steering``. In memory only: a restart starts with nothing added.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import math
from collections.abc import Awaitable, Callable, Iterator, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from . import emitter_limiter as el
from . import i18n, room_steering, room_targets
from .const import (
    OVERCOOL_IN_FLIGHT_RETRY_S,
    OVERCOOL_STEP_F,
    OVERCOOL_TRIGGER_DP_F,
    OWN_WRITE_ECHO_WINDOW_S,
    REMOTE_CONTEXT_MAIN,
    REMOTE_CONTEXT_ROOMS,
    REMOTE_CONTEXT_SLEEP,
    REMOTE_OFFSET_EXIT_GRACE_S,
    REMOTE_OFFSET_LATENCY_EWMA_ALPHA,
    REMOTE_SENSOR_STEP_SAMPLES,
    SETPOINT_RETRY_DELAY_S,
    THERMOSTAT_SOURCE_MAIN,
    THERMOSTAT_SOURCE_SECOND,
)
from .desired_state import ScheduledBandGate, decide_scheduled_band_gate
from .engine_part import EngineHost, EnginePart
from .humid_overcool import (
    ACTION_ENGAGE,
    ACTION_NONE,
    ACTION_WOULD_ENGAGE,
    ACTION_ZERO,
    PHASE_ACTIVE,
    PHASE_COASTING,
    OvercoolInputs,
    OvercoolState,
    decide_overcool,
    next_deadline_s,
    overcool_headroom_f,
)
from .humidity_facts import fmt_dp_log, humid_overcool_enabled, overcool_humid_from_facts
from .hvac_command_result import HvacCommandResult
from .indoor_temp import (
    IndoorTempReading,
    SteeringSensor,
    main_sensor_remote,
    plausible_indoor_f,
    remote_reading_fresh,
    resolve_indoor_temp_with_provenance,
    steering_sensor,
)
from .own_write_echo import hold_tolerance, resolve_step, values_match
from .record_text import _R
from .remote_offset import (
    STEERING_LOOP_STATES,
    ClampLimit,
    RemoteContext,
    RemoteLoopComfortView,
    RemoteLoopState,
    RemoteOffsetAction,
    RemoteOffsetGate,
    RemoteOffsetState,
    binding_limit,
    cap_f,
    classify_loop_state,
    combine_adjustments,
    decide_remote_offset,
    decide_remote_offset_gate,
    max_magnitude_f,
    sensor_step_from_values,
    startup_wait_s,
    step_f,
)
from .room_tracker import read_room_temp_f
from .rooms import BEDROOM_SENSOR_STEER_ID, bedroom_room_id, stored_rooms
from .schedule_times import _in_sleep_window
from .setpoint_combinations import MIN_HEAT_COOL_GAP_F
from .source_router import MODE_OFF
from .swing import measured_swing_f
from .temperature import from_fahrenheit, read_state_temp_f, state_last_seen
from .time_utils import seconds_since

if TYPE_CHECKING:
    from .automation import AutomationEngine
    from .comfort_band import ComfortBand
    from .engine_inputs import EngineFacts, EngineInputs
    from .source_router import SourceRouter

_LOGGER = logging.getLogger(__name__)

# Issue #1546 (with #1838): the remote-sensor loop state that belongs to ONE thermostat, with its fresh values. With
# Both selected each running source has its own copy (``SetpointSteering.steering_slot``); the comfort target, the
# sensor's learnt reading step and the re-entrancy guard stay shared. The held value of a fresh copy is unknown.
_REMOTE_SLOT_FIELDS: dict[str, Any] = {
    "_remote_offset_f": 0.0,
    "_remote_offset_applied_f": None,
    "_remote_offset_commanded": None,
    "_remote_context_key": None,
    "_remote_target_context": None,
    "_remote_entered_at": None,
    "_remote_exit_at": None,
    "_remote_raise_at": None,
    "_remote_raise_pending_feedback": False,
    "_remote_startup_latency_s": None,
    "_remote_last_reason": None,
    "_remote_closed_resync_done": False,
    "_remote_write_failed_at": None,
    # What a source other than the lead was last sent beyond the plain target (internal F; every command adjustment:
    # its remote offset, the humid-overcool lowering): the release on automation-off reads it.
    "_source_adjusted_f": 0.0,
}

# Issue #1546: the steering part whose setpoint write in THIS task goes to the lead alone (a steering step, the nudge).
# A context variable, so a concurrent coroutine writing while this one awaits never sees it.
_STEER_LEAD_ONLY: contextvars.ContextVar[Any] = contextvars.ContextVar("ca_steer_lead_only", default=None)


class SetpointSteeringHost(EngineHost):
    """What steering may ask of the engine."""

    @property
    def role(self) -> str:
        return self._engine.role

    @property
    def temp_unit(self) -> str:
        return self._engine._temp_unit

    def t(self, value_f: float, decimals: int = 1) -> str:
        return self._engine._t(value_f, decimals)

    def td(self, delta_f: float, decimals: int = 1) -> str:
        return self._engine._td(delta_f, decimals)

    def tdp(self, delta_f: float, decimals: int = 1) -> i18n.TempDelta:
        return self._engine._tdp(delta_f, decimals)

    @property
    def emit_event_callback(self) -> Callable[[str, dict[str, Any]], Any] | None:
        return self._engine._emit_event_callback

    def spawn(self, coro: Any) -> Any:
        """Start a task that ends with the zone."""
        return self._engine._spawn_whf_task(coro)

    @property
    def inputs(self) -> EngineInputs:
        return self._engine.inputs

    def facts(self, now: datetime) -> EngineFacts:
        return self._engine._facts(now)

    def indoor_resolver_kwargs(self) -> dict[str, Any]:
        """What the engine's decisions resolve the indoor temperature with."""
        return self._engine._indoor_resolver_kwargs()

    def decision_facts(self, facts: EngineFacts) -> contextlib.AbstractContextManager[None]:
        return self._engine.decision_facts(facts)

    # The thermostats
    @property
    def climate_entity(self) -> str:
        return self._engine.climate_entity

    @property
    def source_router(self) -> SourceRouter | None:
        return self._engine.source_router

    def planned_sources(self, mode: str) -> tuple[str, ...]:
        return self._engine._planned_sources(mode)

    def live_hvac_action(self, entity_id: str | None = None) -> str | None:
        return self._engine._live_hvac_action(entity_id)

    # Who holds the thermostat now
    @property
    def occupancy_mode(self) -> str:
        return self._engine._occupancy_mode

    @property
    def manual_override_active(self) -> bool:
        return self._engine._manual_override_active

    def manual_change_protected(self) -> bool:
        return self._engine._manual_change_protected()

    @property
    def grace_active(self) -> bool:
        return self._engine._grace_active

    @property
    def resume_restore_pending(self) -> bool:
        return self._engine.resume_restore_pending

    @property
    def paused_by_door(self) -> bool:
        return self._engine._paused_by_door

    def any_monitored_sensor_holding_open(self) -> bool:
        return self._engine._any_monitored_sensor_holding_open()

    @property
    def sensor_debounce_pending(self) -> bool:
        return self._engine._sensor_debounce_pending

    @property
    def natural_vent_active(self) -> bool:
        return self._engine._natural_vent_active

    def whf_owns_hvac(self) -> bool:
        return self._engine._whf_owns_hvac()

    def tou_precondition_active(self, now: datetime) -> bool:
        return self._engine._tou_precondition_active(now)

    def pre_cool_band_in_force_now(self) -> ComfortBand | None:
        return self._engine._pre_cool_band_in_force_now()

    def fireplace_hold_active(self) -> bool:
        return self._engine.fireplace_hold_active()

    def fireplace_capped_heat_f(self, target_f: float, mode: str | None) -> float:
        return self._engine._fireplace_capped_heat_f(target_f, mode)

    # The setpoint: its target and its sending
    def band_edges(self) -> tuple[float, float]:
        """The comfort band's (floor, ceiling) in force now."""
        return self._engine._remote_band_edges()

    @property
    def target_f(self) -> float | None:
        """The comfort target of the engine's last heat/cool write, before any adjustment."""
        return self._engine._remote_target_f

    @property
    def target_mode(self) -> str | None:
        """``"heat"`` or ``"cool"``: the mode of that write."""
        return self._engine._remote_target_mode

    @property
    def comfort_target_in_flight_f(self) -> float | None:
        return self._engine._comfort_target_in_flight_f

    @property
    def commanded_f(self) -> float | None:
        """What the thermostat was last told, adjustments included."""
        return self._engine._pending_setpoint_single

    @property
    def temp_command_pending(self) -> bool:
        return self._engine._temp_command_pending

    def fit_to_thermostat_limits(
        self, service_temp: float, temperature_f: float, *, mode: str | None = None
    ) -> tuple[float, float]:
        return self._engine._fit_to_thermostat_limits(service_temp, temperature_f, mode=mode)

    def set_temperature(self, target_f: float, **kwargs: Any) -> Awaitable[HvacCommandResult]:
        """The one setpoint path, with the comfort target: it asks for the adjustments itself."""
        return self._engine._set_temperature(target_f, **kwargs)

    def send_source_extra(self, service: str, data: dict[str, Any], *, blocking: bool) -> Awaitable[bool]:
        return self._engine._send_source_extra(service, data, blocking=blocking)

    # The overshoot limiter (radiators and underfloor heating)
    def limiter_for_write(
        self, target_f: float, mode: str, remote_f: float, *, skip_setpoint_sanity_check: bool
    ) -> float:
        return self._engine.radiator.limiter_for_write(
            target_f, mode, remote_f, skip_setpoint_sanity_check=skip_setpoint_sanity_check
        )

    def end_limiter(self, reason: str) -> None:
        self._engine.radiator.end_limiter(reason)


class SetpointSteering(EnginePart):
    """The remote-sensor offset, humid overcool, and what the thermostat holds beyond the comfort target."""

    def __init__(self, engine: AutomationEngine) -> None:
        super().__init__(engine)
        self.host: SetpointSteeringHost = SetpointSteeringHost(engine)
        # Issue #1194 (a): remote-sensor outer loop state (see ``remote_offset_check``). In-memory only: a restart
        # is a clean slate (offset 0, applied unknown) exactly like the manual-override state.
        self._remote_offset_f: float = 0.0  # offset magnitude beyond the target in the gap direction (>= 0)
        self._remote_offset_applied_f: float | None = None  # magnitude last commanded to the thermostat; None=unknown
        # Issue #1838 review: (mode, commanded F) of CA's last executed write carrying a remote-sensor offset, or None.
        self._remote_offset_commanded: tuple[str, float] | None = None
        self._remote_context_key: str | None = None  # "<context>:<entity>" the offset belongs to; None = no context
        # Issue #1194 (c): context entry/exit bookkeeping (see ``_enter_remote_context`` / ``_exit_remote_context``).
        self._remote_target_context: str | None = None  # context key in force when the comfort target was written
        self._remote_entered_at: datetime | None = None  # when the current context began (entry hold clock)
        self._remote_exit_at: datetime | None = None  # when the last context ENDED (exit grace clock); None = n/a
        self._remote_raise_at: datetime | None = None  # when the last raise was commanded (startup-wait clock)
        self._remote_raise_pending_feedback: bool = False  # raise sent, thermostat start not yet seen
        self._remote_startup_latency_s: float | None = None  # measured raise->equipment-start latency (EWMA)
        self._remote_offset_check_running: bool = False  # re-entrancy guard (sensor event + 1-minute floor)
        # Issue #1194 (d): the loop's last decision reason (``RemoteOffsetDecision.reason``, or "stale"), STORED so
        # Status, the chart, the AI context and the diagnostics describe the decision made, not a re-derived one.
        self._remote_last_reason: str | None = None
        # #1194 (b) gap: the CLOSED (window open, no owner) plain-target re-sync already ran this CLOSED episode.
        self._remote_closed_resync_done: bool = False
        self._remote_write_failed_at: datetime | None = None  # the loop's own last write was not executed (back-off)
        # Issue #1678: distinct recent remote readings (degF), to learn the remote sensor.s reading step.
        self._remote_seen_values: list[float] = []
        # Issue #1546: the source whose state is loaded in the attributes above (None: the lead's), the lead they were
        # last steered for, the other sources' state, and what a source other than the lead was last sent beyond the
        # plain target.
        self._steer_slot_owner: str | None = None
        self._steer_lead_seen: str | None = None
        self._steer_slots: dict[str, dict[str, Any]] = {}
        self._source_adjusted_f: float = 0.0
        self._fire_room_excluded: str | None = None  # Issue #1920: see ``set_fire_room_excluded``
        # Issue #1694 (#1507 H3): humid overcool. In memory only: a restart writes the normal setpoint.
        self._overcool: OvercoolState = OvercoolState()
        self._overcool_applied_f: float = 0.0  # the lowering the thermostat was last told (after the clamp), positive F
        self._overcool_timer_cancel: Callable[[], None] | None = None
        self._overcool_check_running: bool = False
        # (commanded F, sent at) of an adjustment-only write
        self._overcool_echo: tuple[float, datetime] | None = None
        # (target, mode, remote offset) of the last write
        self._overcool_write_sig: tuple[float, str, float] | None = None
        # commanded value when an occupant change closed the gate
        self._overcool_closed_commanded_f: float | None = None
        self._overcool_last_dp_f: float | None = None
        self._overcool_preview_f: float | None = None  # observe-only: the lowering a dry-run write previews (log only)
        self._limiter_applied_f: float = 0.0  # Issue #1956: what the thermostat holds from the overshoot limiter
        # the one release write when automation is switched off (no adjustment at all)
        self._force_plain_write: bool = False

    def decision_facts(self, facts: EngineFacts) -> contextlib.AbstractContextManager[None]:
        """The coordinator's facts for a call into this part (``engine_inputs.decide``, Issue #1443)."""
        return self.host.decision_facts(facts)

    def stop(self) -> None:
        """The engine is shut down: cancel the overcool's deadline (Issue #1694)."""
        if self._overcool_timer_cancel:
            self._overcool_timer_cancel()
            self._overcool_timer_cancel = None

    @property
    def raise_at(self) -> datetime | None:
        """When the last raise was commanded."""
        return self._remote_raise_at

    @property
    def startup_latency_s(self) -> float | None:
        """The measured time from a raise to the equipment starting."""
        return self._remote_startup_latency_s

    def start_over_in_mode(self, previous_mode: str, mode: str) -> None:
        """This write changes the thermostat between heating and cooling."""
        # A heating offset is a raise; carried into a cool write its sign would flip into a LOWERED cool
        # setpoint (and the reverse). The offset and its step clocks belong to the mode they were earned in:
        # a write in the other mode starts the loop again from the plain target.
        _held_f = getattr(self, "_remote_offset_f", 0.0)
        if _held_f or getattr(self, "_remote_raise_at", None) is not None:
            _LOGGER.info(
                "Remote-sensor offset reset: the write changes mode %s -> %s (offset %s dropped)",
                previous_mode,
                mode,
                self.host.td(_held_f),
            )
        self._reset_remote_offset()
        self.__dict__.get("_steer_slots", {}).clear()  # Both: every source's offset belongs to the old mode

    def note_sent(
        self, mode: str, commanded_f: float, *, offset_f: float, overcool_f: float, limiter_f: float, confirmed: bool
    ) -> None:
        """The single setpoint path sent ``commanded_f``, with these adjustments in it."""
        self._remote_offset_applied_f = abs(offset_f)  # the thermostat now holds target + this (the loop diffs on it)
        # What the thermostat was told with the offset in it: an Off -> Heat/Cool toggle brings it back at this value,
        # which is CA's command, not the occupant's choice (``remote_adopt_setpoint``). A plain write forgets it.
        self._remote_offset_commanded = (mode, float(commanded_f)) if abs(offset_f) > 1e-6 else None
        self._overcool_applied_f = abs(overcool_f)  # the thermostat now holds target - this (Issue #1694)
        self._limiter_applied_f = abs(limiter_f)  # Issue #1956: and the overshoot limiter's lowering
        self._remote_exit_at = None  # any writer's setpoint ends the exit's wait for "the next band" (Issue #1194 c)
        if confirmed:
            self._remote_write_failed_at = None  # a write went through: the outer loop's failed-write back-off is over

    def remote_adopt_setpoint(self, current_f: float, target_f: float | None, mode: str | None) -> float:
        """The live setpoint as override adoption should read it while a remote-sensor offset was last commanded.

        Issue #1838 review (the remote-loop twin of ``overcool_adopt_setpoint``): an occupant's Off -> Heat/Cool
        toggle while the loop held an offset brings the thermostat back at CA's own value (target + 4 F heating), more
        than the adoption tolerance from the band edge, so the toggle would be held by a grace as an override. That
        value is CA's command: read it as the target. Any other value is returned unchanged. Inert unless CA's last
        executed write carried an offset in this mode (``_remote_offset_commanded``)."""
        held = self._remote_offset_commanded
        if held is None or target_f is None or mode != held[0] or not self._own_value_matches(held[1], current_f):
            return current_f
        return float(target_f)

    def overcool_adopt_setpoint(self, current_f: float, target_f: float | None, mode: str | None) -> float:
        """The live setpoint as override adoption should read it (Issue #1694, CHECK-D #7).

        An occupant's Off -> Cool toggle during humid overcool brings the thermostat back at CA's own LOWERED value
        (target - 2 F), which is more than the adoption tolerance from the band edge, so the toggle would be held there
        by a grace for its whole length. That value is CA's command, not the occupant's choice: read it as the target.
        Any other value (a setpoint the occupant chose) is returned unchanged. Inert unless an occupant change closed
        an overcool (``_overcool_closed_commanded_f``)."""
        closed = self._overcool_closed_commanded_f
        if closed is None or target_f is None or mode != "cool" or not self._own_value_matches(closed, current_f):
            return current_f
        return float(target_f)

    def command_adjustments(
        self,
        target_f: float,
        mode: str,
        *,
        skip_setpoint_sanity_check: bool = False,
        thermostat: str | None = None,
    ) -> tuple[tuple[str, float], ...]:
        """The signed command adjustments for THIS write, through ONE clamp (Issue #1694 generalises #1194 a).

        ``("remote", offset)`` (the remote-sensor outer loop, unchanged: its own cap and band-edge rule) then
        ``("overcool", -lowering)`` (humid overcool, cool only). ``remote_offset.combine_adjustments`` clamps the sum
        once: overcool never brings the commanded cool setpoint within ``MIN_HEAT_COOL_GAP_F`` of the floor of the band
        being written, after the remote offset. With no overcool in force the result is the remote offset alone,
        exactly as before.

        ``thermostat`` is the device this write goes to (default: the zone's thermostat). The remote offset belongs to
        the steering thermostat only (Issue #1838 groundwork for #1546): a write to any other device carries none.
        """
        if self._force_plain_write:
            return (("remote", 0.0),)  # the release write before observe-only: the plain target, nothing added
        target_device = self.host.climate_entity if thermostat is None else thermostat
        remote = self._remote_offset_for_write(target_f, mode) if target_device == self.steering_thermostat() else 0.0
        overcool = self._overcool_for_write(mode, skip_setpoint_sanity_check=skip_setpoint_sanity_check)
        # Issue #1956: the overshoot limiter's own term (heat only, its own floor clamp; never through the shared one)
        limiter = (
            self.host.limiter_for_write(target_f, mode, remote, skip_setpoint_sanity_check=skip_setpoint_sanity_check)
            if target_device == self.steering_thermostat()
            else 0.0
        )
        if not overcool:
            return (("remote", remote), ("limiter", limiter)) if limiter else (("remote", remote),)
        floor, ceiling = self.host.band_edges()
        return combine_adjustments(
            mode,
            target_f,
            (("remote", remote), ("overcool", overcool)),
            floor=floor,
            ceiling=ceiling,
            gap_f=MIN_HEAT_COOL_GAP_F,
        )

    # ------------------------------------------------------------------
    # Issue #1194 (a): remote-sensor outer loop -- the offset core
    # ------------------------------------------------------------------
    # While the comfort-facing indoor reading comes from a REMOTE sensor (``IndoorTempReading.remote_context``;
    # today the bedroom sensor in the sleep window) the thermostat, which only sees its own sensor, may never
    # start. CA therefore adds a stepped OFFSET to the setpoint it writes. The offset is applied in exactly one
    # place (``_set_temperature_impl`` -> ``_remote_offset_for_write``); ``remote_offset_check`` only moves the
    # offset (one step per check) and re-sends the same target through that path. Gating is the ONE predicate
    # ``_remote_offset_gate`` (Issue #1194 b): CLOSED for an owner (override/pending, the door/window pause, nat-vent /
    # WHF ownership, away/vacation, a window open past its debounce), FREEZE while a door/window is open inside its
    # debounce (hold the offset as is). Context entry and exit (Issue #1194 c) is ONE function,
    # ``_sync_remote_context``:
    # entry starts from offset 0 and waits for the context's own band; exit clears the offset before any next band and
    # lets that band's writer land before the loop writes the plain target itself. Status "clamped" and the chart split
    # are later increments (#1194 d, e).

    def _remote_sensor_configured(self) -> bool:
        """Whether any remote-sensor context is configured at all: the sleep-window bedroom sensor, or a main indoor
        sensor that is not the thermostat's own (Issue #1838, the per-thermostat main-sensor location).

        The offset machinery is inert, and costs nothing per write, on installs without one. A future remote-sensor
        context adds its own configured-entity test here.
        """
        return (
            bool(self.host.config.get("sleep_indoor_temp_entity"))
            or main_sensor_remote(self.host.config, self._steering_source_key(self.steering_thermostat()))
            or bool(self._steering_room_list())  # Issue #1353 step 4: rooms that steer
        )

    def _remote_offset_gate(self) -> RemoteOffsetGate:
        """The ONE gate predicate of the outer loop (Issue #1194 b); the write path and the check both ask it.

        It composes existing predicates and owns no gate logic of its own (the rule is the pure
        ``remote_offset.decide_remote_offset_gate``):

        * owner: ``_manual_change_protected()`` (the occupant's confirmed override OR a change still inside its
          confirmation window, Issue #1133) or ``decide_scheduled_band_gate`` (away/vacation, manual override,
          door/window pause, nat-vent or WHF ownership -- the gate every scheduled band writer defers on; it covers
          both fan modes) -> CLOSED;
        * ``_any_monitored_sensor_holding_open()`` (open now, or dark after reading open, #1181) while
          ``_sensor_debounce_pending`` -> FREEZE (owner decision D1): the offset already on the thermostat is held, the
          loop neither steps nor writes, and every other writer re-applies the held value. A blip therefore changes
          nothing (no setpoint flapping on a busy door); an open that outlasts the debounce becomes the door/window
          pause, an owner (rule 3);
        * open past the debounce with no pause -> CLOSED.

        A bare grace (automation, fan-off, blower press, a protecting grace whose override already cleared) is NOT a
        gate: it is a timer for an owner, not an owner (no band writer defers on it), and holding the loop for it would
        leave the bedroom cold after every window close (CA's own 5-minute resume grace) for nothing.
        """
        return self._remote_offset_gate_and_reason()[0]

    def _remote_offset_gate_and_reason(self) -> tuple[RemoteOffsetGate, str | None]:
        """``_remote_offset_gate`` plus WHY (a ``GATE_REASON_TEXT`` key); the one place the gate is composed."""
        reason: str | None = None
        if self.host.manual_change_protected():
            reason = "occupant_change"
        elif self.host.fireplace_hold_active():
            # Issue #1545 x #1838: the fire hold is an occupant-driven stand-down. The fire is why the main sensor reads
            # as it does, and the hold (the Away temperature) is a ceiling no offset may lift.
            reason = "fireplace"
        else:
            scheduled = decide_scheduled_band_gate(
                occupancy_mode=self.host.occupancy_mode,
                manual_override_active=self.host.manual_override_active,
                paused_by_door=self.host.paused_by_door,
                natural_vent_active=self.host.natural_vent_active,
                whf_owns_hvac=self.host.whf_owns_hvac(),
            )
            if scheduled is not ScheduledBandGate.PROCEED:
                reason = {
                    ScheduledBandGate.DEFER_OCCUPANCY: "away",
                    ScheduledBandGate.DEFER_OVERRIDE: "override",
                    ScheduledBandGate.DEFER_PAUSED: "door_window_pause",
                    ScheduledBandGate.DEFER_NAT_VENT: "fan",
                }[scheduled]
        owner_holds = reason is not None
        sensor_open = not owner_holds and self.host.any_monitored_sensor_holding_open()
        gate = decide_remote_offset_gate(
            owner_holds=owner_holds,
            sensor_open=sensor_open,
            debounce_pending=sensor_open and self.host.sensor_debounce_pending,
        )
        if gate is RemoteOffsetGate.FREEZE:
            reason = "debounce"
        elif gate is RemoteOffsetGate.CLOSED and reason is None:
            reason = "window_open"
        return gate, reason

    def _remote_context(self) -> RemoteContext | None:
        """The sensor that STEERS the thermostat right now, or None when the thermostat's own sensor is the room's.

        Issue #1838 (#1353 step 1): the steering sensor (``indoor_temp.steering_sensor``) is kept separate from the
        reading comfort is judged by (``IndoorTempReading.value``). The sleep-window bedroom sensor steers while it
        supplies the reading (as before); otherwise a remote main sensor steers, all day (``REMOTE_CONTEXT_MAIN``).
        """
        main_remote = main_sensor_remote(self.host.config, self._steering_source_key(self.steering_thermostat()))
        steer = steering_sensor(self._get_indoor_reading(), main_remote=main_remote)
        if steer is None or steer.context != REMOTE_CONTEXT_SLEEP:
            # Issue #1353 step 4: the rooms' group for the loop's mode steers (combined with a remote main sensor);
            # in the sleep window a bedroom sensor that reads keeps steering exactly as before.
            rooms_ctx = self._room_steering_context(steer)
            if rooms_ctx is not None:
                return rooms_ctx
        if steer is None:
            return None
        state = self.host.hass.states.get(steer.entity_id)
        reported = state_last_seen(state)
        return RemoteContext(
            key=f"{steer.context}:{steer.entity_id}",
            value_f=steer.value_f,
            fresh=remote_reading_fresh(state, steer.entity_id, dt_util.utcnow()),
            reported_at=reported,
        )

    # ------------------------------------------------------------------
    # Issue #1353 step 4: room steering (``room_steering``) -- the rooms' group as a steering context
    # ------------------------------------------------------------------
    # The rooms never make a comfort decision: the main sensor arms heat or cool and picks the band as before. The rooms
    # only supply the value the step-1 loop steers on, through ``_remote_context``, so the loop's steps, caps, gate
    # (every stand-down, the fire hold included), the source router (#1546) and the Status line stay the step-1 ones.

    def _steering_room_list(self) -> list[Mapping[str, Any]]:
        """The zone's steering rooms (every room with a ``drives``, the bedroom room excepted)."""
        return room_steering.steering_rooms(stored_rooms(self.host.config))

    def _room_read_f(self, room: Mapping[str, Any], now_utc: datetime) -> float | None:
        """A steering room's reading in F, or None when it is unreadable, implausible or not fresh (the loop's own
        freshness rule, ``remote_reading_fresh``)."""
        sensor = str(room.get("sensor") or "")
        if not sensor:
            return None
        state = self.host.hass.states.get(sensor)
        value_f, _reason = read_room_temp_f(state, self.host.temp_unit)
        if value_f is None or not plausible_indoor_f(value_f):
            return None
        return value_f if remote_reading_fresh(state, sensor, now_utc) else None

    def _room_in_use_state(self, room: Mapping[str, Any]) -> str | None:
        """The state of the room's one in-use entity, or None (it has none, or the entity does not exist)."""
        # Issue #1587: a room saved before 1.0.40 holds it as ``occupancy_entity``; room_in_use_entity reads both.
        entity_id = room_targets.room_in_use_entity(room)
        if not entity_id:
            return None
        live = self.host.hass.states.get(entity_id)
        return getattr(live, "state", None) if live is not None else None

    def _room_is_active(self, room: Mapping[str, Any], now_local: datetime) -> bool:
        """Whether the room's ``when`` lets it steer now (its schedule, the sleep window or its in-use entity)."""
        return room_steering.room_when_active(
            room,
            now=now_local.time(),
            in_sleep_window=_in_sleep_window(now_local, self.host.config),
            occupancy_state=self._room_in_use_state(room),
        )

    def room_group_reading(self, mode: str) -> room_steering.GroupReading:
        """The ``mode`` steering group now: its active rooms and the average of those that count.

        Issue #1587 (steps 2 and 3): each room steers with its reading less its own target offset; a room not in use
        counts only once it drifted past the zone's Empty Room Margin on the side the mode defends; of the rooms that
        count, the highest priority present wins and equal ones are averaged.
        """
        now_local, now_utc = dt_util.now(), dt_util.utcnow()
        target = getattr(self.host, "target_f", None)
        target_f = (
            float(target)
            if getattr(self.host, "target_mode", None) == mode and isinstance(target, (int, float))
            else None
        )
        margin = room_targets.room_idle_margin_f(self.host.config)
        return room_steering.group_reading(
            self._steering_room_list(),
            mode,
            is_active=lambda room: self._room_is_active(room, now_local),
            read_f=lambda room: self._room_read_f(room, now_utc),
            value_of=room_targets.steering_value_f,
            counts=lambda room, value: room_targets.steering_counts(
                in_use=room_targets.room_in_use(room, self._room_in_use_state(room)),
                value_f=value,
                mode=mode,
                target_f=target_f,
                idle_margin_f=margin,
            ),
            pick=room_targets.pick_by_priority,
            excluded=self._room_left_out_for_fire,
        )

    def _room_left_out_for_fire(self, room: Mapping[str, Any]) -> bool:
        """Issue #1920: the fireplace room, while the coordinator says it is left out (the fire burns, or its heat is
        still fading); it then never steers, and the other rooms do."""
        fire_room = self.__dict__.get("_fire_room_excluded")
        return isinstance(fire_room, str) and str(room.get("id")) == fire_room

    def _room_steering_context(self, main: SteeringSensor | None) -> RemoteContext | None:
        """The rooms' steering context for the loop's mode, or None (no steering room active and reading now).

        The group of the loop's current heat/cool mode steers; with a remote main sensor (``main``, step 1) the coldest
        of the two steers heating and the warmest cooling. Fresh by construction (only fresh rooms are averaged).
        """
        mode = getattr(self.host, "target_mode", None)
        if mode not in ("heat", "cool") or not self._steering_room_list():
            return None
        group = self.room_group_reading(mode)
        if group.average_f is None:
            return None
        now_utc = dt_util.utcnow()
        main_f: float | None = None
        if main is not None and remote_reading_fresh(
            self.host.hass.states.get(main.entity_id), main.entity_id, now_utc
        ):
            main_f = main.value_f
        reported: datetime | None = None
        for room in self._steering_room_list():
            if str(room.get("id")) in group.used_ids:
                seen = state_last_seen(self.host.hass.states.get(str(room.get("sensor") or "")))
                if isinstance(seen, datetime) and (reported is None or seen > reported):
                    reported = seen
        return RemoteContext(
            key=f"{REMOTE_CONTEXT_ROOMS}:{mode}",
            value_f=room_steering.combine_with_main(mode, group.average_f, main_f),
            fresh=True,
            reported_at=reported,
        )

    def room_steering_view(self) -> room_steering.RoomSteeringView:
        """Room steering now, for the zone's steering entities: a pure read of the loop's stored state."""
        heating = self.room_group_reading("heat")
        cooling = self.room_group_reading("cool")
        st = self.remote_offset_state()
        in_rooms = st is not None and st.context == REMOTE_CONTEXT_ROOMS
        # The thermostat the loop commands must be heating or cooling now (off or fan only is not steering).
        live = self.host.hass.states.get(self.steering_thermostat())
        live_mode = getattr(live, "state", None) if live is not None else None
        active = (
            st is not None
            and in_rooms
            and self.host.dry_run is not True
            and live_mode in ("heat", "cool")
            and st.state in STEERING_LOOP_STATES
        )
        mode = getattr(self.host, "target_mode", None)
        mode = mode if mode in ("heat", "cool") else None
        target = getattr(self.host, "target_f", None)
        offset = float(st.offset_f or 0.0) if active and st is not None else 0.0
        return room_steering.RoomSteeringView(
            heating=heating,
            cooling=cooling,
            priority=room_steering.GROUP_OF_MODE[mode] if active and mode is not None else room_steering.GROUP_NONE,
            active=bool(active),
            mode=mode,
            loop_state=str(st.state) if in_rooms and st is not None else None,
            gate_reason=st.gate_reason if in_rooms and st is not None else None,
            comfort_target_f=float(target) if mode is not None and isinstance(target, (int, float)) else None,
            offset_f=offset,
            context=st.context if st is not None else None,
        )

    def steering_who_now(self) -> tuple[str, tuple[str, ...], float] | None:
        """Who steers the thermostat right now (Issue #1930): ``(who, ids, push_f)``, or None (the thermostat's own
        sensor, or nobody: a stand-down, observe only, a thermostat that is not heating or cooling).

        ``who`` is ``rooms`` while the rooms are the loop's context and steering (the same test as
        ``room_steering_view``'s ``active``; ``ids``: the rooms that count in the group for the loop's mode),
        ``bedroom`` while the sleep window's bedroom sensor steers (``ids``: the room holding that sensor,
        ``bedroom_sensor`` when no room holds it) and ``remote`` while a remote main sensor steers (no ids).
        ``push_f``: the offset the loop holds (heat +, cool -; 0.0 while it holds none). A pure read.
        """
        if self.host.dry_run is True:
            return None
        st = self.remote_offset_state()
        if st is None or st.state not in STEERING_LOOP_STATES:
            return None
        live = self.host.hass.states.get(self.steering_thermostat())
        if getattr(live, "state", None) not in ("heat", "cool"):
            return None
        push = round(float(st.offset_f or 0.0), 2)
        if st.context == REMOTE_CONTEXT_ROOMS:
            mode = getattr(self.host, "target_mode", None)
            if mode not in ("heat", "cool"):
                return None
            ids = tuple(str(room_id) for room_id in self.room_group_reading(mode).used_ids)
            return ("rooms", ids, push) if ids else None
        if st.context == REMOTE_CONTEXT_SLEEP:
            return "bedroom", (bedroom_room_id(self.host.config) or BEDROOM_SENSOR_STEER_ID,), push
        if st.context == REMOTE_CONTEXT_MAIN:
            return "remote", (), push
        return None

    def steer_by_now(self) -> dict[str, Any] | None:
        """Who steered at this moment for the chart log's ``steer_by`` (Issue #1930): ``{"ids": [...], "push_f": F}``
        for the rooms or the bedroom sensor (``steering_who_now``), None for anyone else (no room steered)."""
        who = self.steering_who_now()
        if who is None or not who[1]:
            return None
        return {"ids": list(who[1]), "push_f": who[2]}

    def room_steering_offset_in_force_f(self) -> float | None:
        """The rooms' steering offset on the thermostat now (F, signed: heat +, cool -), for the chart log's
        ``steer_f`` (Issue #1903 follow-up); 0.0 when the rooms hold none, None for a zone with no steering room.

        Only the offset the loop holds while the rooms' context is the one in force (so also while it is held for a
        window or door, or eased off after the rooms' context ended); never the bedroom sensor's, a remote main
        sensor's or the humid-day lowering. Observe only commands nothing, so 0.0. A pure read.
        """
        if not self._steering_room_list():
            return None
        if self.host.dry_run is True:
            return 0.0
        st = self.remote_offset_state()
        if st is None or st.context != REMOTE_CONTEXT_ROOMS or st.offset_f is None:
            return 0.0
        return round(float(st.offset_f), 2)

    def steering_thermostat(self) -> str:
        """The thermostat the steering loop commands right now (Issue #1838; #1546 makes it follow the source router).

        One thermostat: the zone's. With a second thermostat: the source in use for the job (the selected one, or the
        capable fallback), whose offset state is the one loaded; while the loop or a Both copy works on another source
        in use (``steering_slot``), that source. Every steering read (the mode guard, ``_remote_live_matches``,
        ``_live_hvac_action``, ``commanded_setpoint_for``) and ``_send_steering_setpoint`` follow it.
        """
        d = self.__dict__
        owner = d.get("_steer_slot_owner")
        if isinstance(owner, str):
            return owner
        return self._steering_home()

    def _steering_home(self) -> str:
        """The source whose offset state the loop attributes hold outside a slot: the steering lead."""
        if self.host.source_router is not None:
            seen = self.__dict__.get("_steer_lead_seen")
            if isinstance(seen, str):
                return seen
        return self.host.climate_entity

    def _steering_source_key(self, entity: str) -> str:
        """``THERMOSTAT_SOURCE_*`` of ``entity``: the per-thermostat main-sensor setting it reads (Issue #1546).
        A one-thermostat zone reads the main thermostat's setting, always."""
        router = self.host.source_router
        if router is None:
            return THERMOSTAT_SOURCE_MAIN
        return THERMOSTAT_SOURCE_SECOND if entity == router.second else THERMOSTAT_SOURCE_MAIN

    def steering_thermostats(self, mode: str | None = None) -> tuple[str, ...]:
        """The thermostats the steering loop commands for ``mode`` (default: the current job), lead first.

        One thermostat: the zone's. With a second thermostat (Issue #1546): every source in use for the job, so with
        Both selected each running source is steered on its own offset. Before the router has decided (a thermostat
        has not reported yet) the zone's thermostat alone."""
        router = self.host.source_router
        if router is None:
            return (self.host.climate_entity,)
        if mode is None:
            if router.lead is None:
                return (self.host.climate_entity,)
            mode = router.job or MODE_OFF
        return self.host.planned_sources(mode)

    def _steering_targets_now(self) -> tuple[str, ...]:
        """``steering_thermostats()`` for the current job, after settling a handover (``sync_steering_handover``)."""
        targets = self.steering_thermostats()
        self.sync_steering_handover(targets)
        return targets

    def _remote_slot_snapshot(self) -> dict[str, Any]:
        return {name: getattr(self, name, default) for name, default in _REMOTE_SLOT_FIELDS.items()}

    def _remote_slot_load(self, values: Mapping[str, Any]) -> None:
        for name, value in values.items():
            setattr(self, name, value)

    @contextlib.contextmanager
    def steering_slot(self, entity: str) -> Iterator[None]:
        """Load ``entity``'s remote-offset state into the loop attributes for the block, then put it back.

        Issue #1546: with Both selected each running source has its own offset and step clocks. The loop code reads
        and writes the plain attributes; this swaps them per source (no-op when ``entity``'s state is already loaded,
        always for a one-thermostat zone). A block never awaits while another source's state is loaded, except the loop
        check, whose only await (``_send_steering_setpoint``) swaps the lead's state back in for the write."""
        d = self.__dict__
        current = self.steering_thermostat()
        if entity == current:
            yield
            return
        owner = d.get("_steer_slot_owner")
        slots: dict[str, dict[str, Any]] = d.setdefault("_steer_slots", {})
        slots[current] = self._remote_slot_snapshot()
        self._remote_slot_load(slots.pop(entity, {}) or dict(_REMOTE_SLOT_FIELDS))
        d["_steer_slot_owner"] = None if entity == self._steering_home() else entity
        try:
            yield
        finally:
            slots[entity] = self._remote_slot_snapshot()
            self._remote_slot_load(slots.pop(current, {}) or dict(_REMOTE_SLOT_FIELDS))
            d["_steer_slot_owner"] = owner

    def sync_steering_handover(self, targets: tuple[str, ...]) -> None:
        """The steering lead moved to another source (Issue #1546): no offset is carried across.

        ``targets`` are the sources in use, lead first. A new lead starts from its own state (Both: the offset it was
        already steered on) or from nothing: offset 0, no step pending, the held value unknown (read live before the
        first step), just as a heat/cool change starts the loop again. A source that is no longer in use keeps no
        offset. No-op for a one-thermostat zone, and inside a slot."""
        d = self.__dict__
        if self.host.source_router is None or isinstance(d.get("_steer_slot_owner"), str) or not targets:
            return
        lead = targets[0]
        seen = d.get("_steer_lead_seen")
        d["_steer_lead_seen"] = lead
        slots: dict[str, dict[str, Any]] = d.setdefault("_steer_slots", {})
        if isinstance(seen, str) and seen != lead:
            held = float(getattr(self, "_remote_offset_f", 0.0) or 0.0)
            if seen in targets:
                slots[seen] = self._remote_slot_snapshot()  # Both: the old lead still runs, on its own offset
            elif held or getattr(self, "_remote_raise_at", None) is not None:
                _LOGGER.info(
                    "Remote-sensor offset reset: steering moved %s -> %s (offset %s dropped)",
                    seen,
                    lead,
                    self.host.td(held),
                )
            self._remote_slot_load(slots.pop(lead, {}) or dict(_REMOTE_SLOT_FIELDS))
        for entity in [e for e in slots if e not in targets]:
            del slots[entity]

    def steer_source_value(self, entity: str, target_f: float, mode: str, skip: bool) -> float:
        """The setpoint (thermostat unit) for ``entity`` with its own command adjustments; records what it holds.

        Called with ``entity``'s state loaded (``steering_slot``). The fire hold caps every copy here (Issue #1545), as
        the single setpoint path caps the lead's write, so no caller has to remember it."""
        target_f = self.host.fireplace_capped_heat_f(target_f, mode)
        adjustments = self.command_adjustments(target_f, mode, skip_setpoint_sanity_check=skip, thermostat=entity)
        offset_f = adjustments[0][1]
        value_f = target_f + offset_f + sum(v for _k, v in adjustments[1:])
        service_temp, value_f = self.host.fit_to_thermostat_limits(
            from_fahrenheit(value_f, self.host.temp_unit), value_f, mode=mode
        )
        self._remote_offset_applied_f = abs(offset_f)
        self._remote_offset_commanded = (mode, float(value_f)) if abs(offset_f) > 1e-6 else None
        self._source_adjusted_f = float(value_f) - float(target_f)
        return float(service_temp)

    async def _send_steering_setpoint(
        self,
        target: float,
        *,
        thermostat: str,
        mode: str,
        reason: str | i18n.Msg,
        skip_setpoint_sanity_check: bool = False,
    ) -> HvacCommandResult:
        """The ONE function every steering setpoint change goes through (Issue #1838 groundwork for #1546).

        ``thermostat`` names the target thermostat explicitly (``steering_thermostat()``); the write itself is the
        single setpoint path (``_set_temperature`` -> ``_set_temperature_impl``, which applies the offset), re-sending
        the SAME comfort target with the loop's new offset, so it keeps a held pre-cool band. A thermostat this zone
        does not command is refused (nothing is sent) rather than written to the wrong device.

        Its callers: the loop's step writes and the release write when automation is switched off. Band writers (wake,
        bedtime, TOU, restores) still use the single setpoint path directly; the offset they carry is applied there
        only for a write to ``steering_thermostat()`` (``command_adjustments``).

        Issue #1546: the lead source takes the single setpoint path; another source in use (Both) gets the same target
        with its own adjustments, as a routed write to that source alone.
        """
        targets = self.steering_thermostats(mode)
        if thermostat not in targets:
            _LOGGER.warning(
                "Steering setpoint refused: thermostat=%s is not this zone's thermostat (role=%s)",
                thermostat,
                self.host.role,
            )
            return HvacCommandResult.FAILED
        if thermostat != targets[0]:
            return await self._send_source_steering_setpoint(
                target, thermostat=thermostat, mode=mode, reason=reason, skip=skip_setpoint_sanity_check
            )
        _lead_token = _STEER_LEAD_ONLY.set(self if len(targets) > 1 else None)
        try:
            return await self.host.set_temperature(
                target,
                reason=reason,
                mode=mode,
                keep_pre_cool_hold=True,
                skip_setpoint_sanity_check=skip_setpoint_sanity_check,
            )
        finally:
            _STEER_LEAD_ONLY.reset(_lead_token)

    async def _send_source_steering_setpoint(
        self, target: float, *, thermostat: str, mode: str, reason: str | i18n.Msg, skip: bool
    ) -> HvacCommandResult:
        """A steering write to a source in use that is not the lead (Both, Issue #1546): ``target`` plus that
        source's own adjustments, sent to it alone. The lead's state is loaded while the write is awaited."""
        if self.host.refuse_if_shut_down(f"steering setpoint {thermostat}"):
            return HvacCommandResult.FAILED
        if self.host.dry_run:
            return HvacCommandResult.DRY_RUN
        with self.steering_slot(thermostat):
            service_temp = self.steer_source_value(thermostat, target, mode, skip)
        with self.steering_slot(self._steering_home()):
            sent = await self.host.send_source_extra(
                "set_temperature", {"entity_id": thermostat, "temperature": service_temp}, blocking=True
            )
        _LOGGER.info(
            "Steering setpoint %s: %s target=%s (mode=%s) %s role=%s",
            "sent" if sent else "failed",
            thermostat,
            self.host.t(target),
            mode,
            reason,
            self.host.role,
        )
        if not sent:
            return HvacCommandResult.FAILED
        with self.steering_slot(thermostat):
            self._remote_write_failed_at = None
            self._remote_exit_at = None
        return HvacCommandResult.EXECUTED

    def remote_swing_f(self, mode: str) -> float:
        """The hysteresis at the remote sensor: the MEASURED swing for the mode, else the default (read-only).

        Owner decision (Issue #1477, PR #1482): the bedroom loop acts on comfort, so it uses the unrounded measured
        swing (Zone 1: 1.44 F), not the half-degree-up value the detectors use (1.5 F). ``swing.measured_swing_f``.
        """
        return measured_swing_f(self.host.inputs.thermal_model(), mode)

    def _remote_offset_cap_for(self, target_f: float, mode: str) -> float:
        """Largest offset allowed for ``target_f``: the tighter of the +cap and the OPPOSITE comfort-band edge."""
        floor, ceiling = self.host.band_edges()
        return max_magnitude_f(mode, target_f, floor=floor, ceiling=ceiling, cap_f=cap_f(self.host.temp_unit))

    def remote_offset_state(self) -> RemoteOffsetState | None:
        """The outer loop now, for Status, chart, AI and diagnostics (Issue #1194 d); None = no remote sensor.

        A pure READ: the gate is asked (a predicate, as the write path asks it), freshness comes from the context, and
        the decision is the reason the loop STORED when it decided (``_remote_last_reason``) -- nothing is re-decided.
        """
        if not self._remote_offset_in_play():
            return None
        now = dt_util.now()
        ctx = self._remote_context()
        fresh = ctx is not None and ctx.fresh
        gate, gate_reason = self._remote_offset_gate_and_reason()
        mode, target = self.host.target_mode, self.host.target_f
        applied = self._remote_offset_applied_f
        offset: float | None = None
        if applied is not None:
            offset = applied if mode == "heat" else -applied
        commanded = self.host.commanded_f if applied is not None else None
        last_reason = self._remote_last_reason
        # Issue #1194 (c) edges, read from the same predicates the check acts on (nothing re-decided here):
        awaiting = (
            fresh
            and ctx is not None
            and gate is RemoteOffsetGate.PROCEED
            and self._remote_awaiting_context_band(ctx, now)
        )
        state = classify_loop_state(
            in_context=ctx is not None,
            fresh=fresh,
            gate=gate,
            last_reason=last_reason,
            offset_f=offset or 0.0,
            awaiting_band=awaiting,
            outstanding=ctx is None and bool(applied),
        )
        note: str | None = None
        if state is RemoteLoopState.WAITING:
            note = "context_band"
        elif state is RemoteLoopState.CLEARING:
            in_grace = self._remote_exit_at is not None and (
                seconds_since(self._remote_exit_at, now=now) < REMOTE_OFFSET_EXIT_GRACE_S
            )
            note = "exit_grace" if in_grace or not self._remote_offset_backing_off_now(now) else "backing_off"
        clamp: ClampLimit | None = None
        if state is RemoteLoopState.CLAMPED and mode in ("heat", "cool") and target is not None:
            floor, ceiling = self.host.band_edges()
            clamp = binding_limit(mode, target, floor=floor, ceiling=ceiling, cap_f=cap_f(self.host.temp_unit))
        age: float | None = None
        if ctx is not None and isinstance(ctx.reported_at, datetime):
            try:
                age = max(0.0, (dt_util.utcnow() - ctx.reported_at).total_seconds())
            except TypeError:  # naive/aware clock mix (stubs)
                age = None
        gated = state in (RemoteLoopState.GATED, RemoteLoopState.FROZEN)
        # While clearing, the context that wrote the offset still names it (the last write's stamp).
        key = (
            ctx.key if ctx is not None else (self._remote_target_context if state is RemoteLoopState.CLEARING else None)
        )
        return RemoteOffsetState(
            state=state,
            context=key.split(":", 1)[0] if key else None,
            mode=mode,
            comfort_target_f=target,
            commanded_f=commanded,
            offset_f=offset,
            gate_reason=gate_reason if gated else None,
            clamp_limit=clamp,
            last_reason=last_reason,
            remote_value_f=ctx.value_f if ctx is not None else None,
            remote_age_s=age,
            cap_limit_f=cap_f(self.host.temp_unit),
            note=note,
        )

    def _note_remote_reading(self, value_f: Any) -> None:
        """Remember a distinct remote reading (degF) so the sensor's reading step is known (Issue #1678)."""
        if not isinstance(value_f, (int, float)) or isinstance(value_f, bool) or not math.isfinite(value_f):
            return
        value = round(float(value_f), 2)
        seen = self._remote_seen_values
        if value in seen:
            seen.remove(value)
        seen.append(value)
        del seen[:-REMOTE_SENSOR_STEP_SAMPLES]

    def commanded_setpoint_for(self, target_f: float, mode: str) -> float:
        """What CA has the thermostat hold for comfort target ``target_f`` in ``mode`` (Issue #1838 review). Pure read.

        ``target_f`` itself, unless it is the target of CA's last heat/cool write in that mode and an adjustment is in
        force on the thermostat: then target + the remote offset applied (heat; minus for cool) minus the humid
        overcool lowering (cool). A reader that asks "does the thermostat hold this target?" (the time-of-use bank
        check) compares the live setpoint with this, so a held offset is not read as a lost target and rewritten every
        few minutes.
        """
        last = getattr(self.host, "target_f", None)
        if (
            mode not in ("heat", "cool")
            or getattr(self.host, "target_mode", None) != mode
            or not isinstance(last, (int, float))
            or isinstance(last, bool)
            or abs(float(last) - float(target_f)) > 0.05
        ):
            return float(target_f)
        offset = float(getattr(self, "_remote_offset_applied_f", None) or 0.0)
        lowering = float(getattr(self, "_overcool_applied_f", 0.0) or 0.0) if mode == "cool" else 0.0
        limited = float(getattr(self, "_limiter_applied_f", 0.0) or 0.0) if mode == "heat" else 0.0  # Issue #1956
        return float(target_f) + (offset if mode == "heat" else -offset) - lowering - limited

    def remote_comfort_target_f(self) -> float | None:
        """The comfort TARGET behind the thermostat's setpoint while the loop holds an offset, else None (#1678).

        While the outer loop holds a non-zero offset the thermostat is set to ``target + offset`` (heat) /
        ``target - offset`` (cool), so a reader that judges "the thermostat is set at the band edge" (the P7 deadband
        excuse, the incident row's "target vs commanded") must use the target, not the raised setpoint. A pure read.
        While such a write is on its way the thermostat can already show the new setpoint (Issue #2000), so the target
        of the write in flight counts too.
        """
        in_flight = getattr(self.host, "comfort_target_in_flight_f", None)
        if isinstance(in_flight, (int, float)) and not isinstance(in_flight, bool):
            return float(in_flight)
        applied = self._remote_offset_applied_f
        target = self.host.target_f
        if self._overcool_applied_f > 1e-6:  # Issue #1694: humid overcool lowers the setpoint the same way
            applied = (applied or 0.0) + self._overcool_applied_f
        if getattr(self, "_limiter_applied_f", 0.0) > 1e-6:  # Issue #1956: so does the overshoot limiter (heat)
            applied = (applied or 0.0) + self._limiter_applied_f
        if not applied or applied <= 1e-6 or not isinstance(target, (int, float)) or isinstance(target, bool):
            return None
        return float(target)

    # ------------------------------------------------------------------
    # Issue #1694 (#1507 H3): humid overcool -- a second signed command adjustment on the one setpoint path
    # ------------------------------------------------------------------
    # The decision is the pure ``humid_overcool.decide_overcool``; the gate is the remote offset's own gate
    # (``_remote_offset_gate_and_reason``) plus the overcool vetoes (``_overcool_gate_and_reason``); the lowering is
    # applied only inside ``_set_temperature_impl`` (``command_adjustments``), so every writer (the 30-minute cycle,
    # the fan-off re-assert, retries, the remote loop) keeps it and none can undo it. ``temperature`` stays the comfort
    # TARGET everywhere; the thermostat is told target - lowering. In memory only.

    def command_adjustments_applied(self) -> bool:
        """The thermostat holds a command adjustment CA put there (a humid-overcool lowering, a remote offset)."""
        return (
            self._overcool_applied_f > 1e-6
            or bool(self._remote_offset_applied_f)
            or getattr(self, "_limiter_applied_f", 0.0) > 1e-6
        )

    async def release_command_adjustments(self) -> None:
        """Automation is about to be switched off: the plain comfort target back on every steered source.

        The lead (and a one-thermostat zone) through ``_release_lead_adjustments``; with Both, each other running
        source that holds an offset of its own gets its plain target too (Issue #1546)."""
        if self.host.dry_run is True:
            return
        targets = self._steering_targets_now()
        await self._release_lead_adjustments()
        for entity in targets[1:]:
            await self._release_source_offset(entity)

    async def _release_source_offset(self, entity: str) -> None:
        """Release one non-lead source's own remote offset (Both, Issue #1546); see ``_release_lead_adjustments``."""
        target, mode = self.host.target_f, self.host.target_mode
        router = self.host.source_router
        with self.steering_slot(entity):
            offset = self._remote_offset_applied_f
            adjusted = float(getattr(self, "_source_adjusted_f", 0.0) or 0.0)
            if not offset and abs(adjusted) <= 1e-6:
                return  # this source holds the plain target: nothing to release
            live = self.host.hass.states.get(entity)
            writable = (
                target is not None
                and mode in ("heat", "cool")
                and getattr(live, "state", None) == mode
                and not (router is not None and router.in_grace(entity, dt_util.now()))
            )
            self._reset_remote_offset(applied_unknown=not writable)
        if not writable or target is None or mode is None:
            return
        _LOGGER.info(
            "Automation turned off: plain setpoint restored on %s target=%s (mode=%s) adjustment=%s role=%s",
            entity,
            self.host.t(target),
            mode,
            self.host.td(adjusted or offset or 0.0),
            self.host.role,
        )
        self._force_plain_write = True
        try:
            await self._send_steering_setpoint(
                float(target),
                thermostat=entity,
                mode=mode,
                reason=_R("reason_adjustments_released"),
                skip_setpoint_sanity_check=self.host.tou_precondition_active(dt_util.now()),
            )
        finally:
            self._force_plain_write = False

    async def _release_lead_adjustments(self) -> None:
        """Automation is about to be switched off (review W3A-A A1 and its mirror): put the plain comfort target back.

        Observe-only sends nothing, so a humid-overcool lowering (or the bedroom loop's offset) still on the thermostat
        would otherwise stay there for as long as automation is off: 1-2 F colder (or warmer at night) for hours or
        days. One write of the comfort target with no adjustment at all, in the thermostat's current mode, made while
        automation is still on (so observe-only stays silent); then both adjustments start from nothing. Skipped when
        the occupant's change is protected (their value is theirs) or the thermostat is not in the target's mode.
        """
        if self.host.dry_run is True or not self.command_adjustments_applied():
            return
        target, mode = self.host.target_f, self.host.target_mode
        live = self.host.hass.states.get(self.steering_thermostat())
        writable = (
            target is not None
            and mode in ("heat", "cool")
            and getattr(live, "state", None) == mode
            and not self.host.manual_change_protected()
        )
        lowering, offset = self._overcool_applied_f, self._remote_offset_applied_f
        if lowering > 1e-6 and self.host.emit_event_callback:
            self.host.emit_event_callback(
                "overcool_ended",
                {"reason": "gate:automation_off", "lowering_f": lowering, "minutes": None, "target": target},
            )
        self.reset_overcool()
        self.host.end_limiter(el.END_AUTOMATION_OFF)  # Issue #1956: the plain target below carries no limiter term
        # Not writable: an owner holds it, so the thermostat's value is not CA's to clear (its held value is unknown).
        self._reset_remote_offset(applied_unknown=not writable)
        if not writable or target is None or mode is None:
            return
        _LOGGER.info(
            "Automation turned off: plain setpoint restored target=%s (mode=%s) overcool=-%s remote_offset=%s role=%s",
            self.host.t(target),
            mode,
            self.host.td(lowering),
            self.host.td(offset or 0.0),
            self.host.role,
        )
        self._force_plain_write = True
        try:
            # Review FINAL-B F3: while a TOU bank owns the setpoint the plain target IS the bank target (the bedroom
            # offset also rides bank writes), so this write takes the bank write's own sanity-check skip: a cool bank
            # below comfort_heat - 1 is by design, not a SETPOINT INCONSISTENCY.
            await self._send_steering_setpoint(
                float(target),
                thermostat=self.steering_thermostat(),
                mode=mode,
                reason=_R("reason_adjustments_released"),
                skip_setpoint_sanity_check=self.host.tou_precondition_active(dt_util.now()),
            )
        finally:
            self._force_plain_write = False

    def reset_overcool(self) -> None:
        """No overcool: state, applied lowering, echo memory and deadline timer (a restart's clean slate)."""
        self._overcool = OvercoolState()
        self._overcool_applied_f = 0.0
        self._overcool_echo = None
        self._overcool_write_sig = None
        self._overcool_closed_commanded_f = None
        if self._overcool_timer_cancel:
            self._overcool_timer_cancel()
            self._overcool_timer_cancel = None

    def _overcool_enabled(self) -> bool:
        return humid_overcool_enabled(self.host.config)

    def _overcool_for_write(self, mode: str, *, skip_setpoint_sanity_check: bool = False) -> float:
        """Signed overcool term (internal F, <= 0) for THIS write; 0 unless a cool write while overcool is lowering.

        A TOU bank write (``skip_setpoint_sanity_check``) never carries it. A gate that closed since the last check
        zeroes it here, before the write (the closing owner's own write then lands plain).
        """
        if self._force_plain_write:
            return 0.0
        if self._overcool_preview_f is not None and self.host.dry_run is True and mode == "cool":
            return -float(self._overcool_preview_f)  # observe-only preview: only the dry-run log line sees it
        st = self._overcool
        if st.phase not in (PHASE_ACTIVE, PHASE_COASTING) or st.magnitude_f <= 1e-6:
            return 0.0
        if mode != "cool" or skip_setpoint_sanity_check:
            return 0.0
        gate, reason = self._overcool_gate_and_reason(dt_util.now())
        if gate == "closed":
            self._apply_overcool_decision_sync(gate, reason)
            return 0.0
        return -float(st.magnitude_f)

    def _overcool_gate_and_reason(self, now: datetime) -> tuple[str, str | None]:
        """``"open" | "frozen" | "closed"`` and why, for humid overcool: the shared write-adjustment gate in cool."""
        return self.write_adjustment_gate(now, "cool")

    def write_adjustment_gate(self, now: datetime, mode: str) -> tuple[str, str | None]:
        """``"open" | "frozen" | "closed"`` and why: the remote offset's ONE gate plus the vetoes every setpoint
        adjustment that is not the occupant's needs (humid overcool in cool, the overshoot limiter in heat).

        Reuses ``_remote_offset_gate_and_reason`` (occupant change, fireplace, away/vacation, override, door/window
        pause, nat vent / WHF, a window open past its debounce; FREEZE inside the debounce) and adds: a manual override
        or any grace (so it can never reverse an occupant change: P4), a write and a thermostat in ``mode``, no TOU
        bank, no pre-cool hold (cool), no dashboard Resume restore in flight (heat, Issue #1956), not the sleep window
        (D5).
        """
        gate, reason = self._remote_offset_gate_and_reason()
        if gate is RemoteOffsetGate.CLOSED:
            return "closed", reason
        veto: str | None = None
        live = (
            self.host.hass.states.get(self.host.climate_entity)
            if getattr(self.host, "hass", None) is not None
            else None
        )
        if self.host.manual_override_active or self.host.grace_active:
            veto = "grace"
        elif self.host.target_mode != mode or getattr(live, "state", None) != mode:
            veto = "mode"
        elif self.host.tou_precondition_active(now):
            veto = "tou_bank"
        elif mode == "cool" and self.host.pre_cool_band_in_force_now() is not None:
            veto = "pre_cool"
        elif mode == "heat" and self.host.resume_restore_pending:
            veto = "resume_restore"
        elif _in_sleep_window(now, self.host.config):
            veto = "sleep_window"
        if veto is not None:
            return "closed", veto
        if gate is RemoteOffsetGate.FREEZE:
            return "frozen", reason
        return "open", None

    def _overcool_headroom(self) -> float:
        """How far the gap rule lets overcool lower the current cool target (after the remote offset)."""
        target = self.host.target_f
        if not isinstance(target, (int, float)) or isinstance(target, bool):
            return 0.0
        floor, _ceiling = self.host.band_edges()
        return overcool_headroom_f(float(target), floor, MIN_HEAT_COOL_GAP_F, self._remote_offset_applied_f or 0.0)

    def _overcool_inputs(self, now: datetime, gate: str, reason: str | None) -> OvercoolInputs:
        humid, at_trigger, dp = overcool_humid_from_facts(self.host.facts(now))
        self._overcool_last_dp_f = dp
        return OvercoolInputs(
            now=now,
            enabled=self._overcool_enabled(),
            observe_only=self.host.dry_run is True,
            gate=gate,
            gate_reason=reason,
            cooling=self.host.live_hvac_action() == "cooling",
            humid=humid,
            at_trigger=at_trigger,
            headroom_f=self._overcool_headroom(),
            dew_point_f=dp,
        )

    def _apply_overcool_decision_sync(self, gate: str, reason: str | None) -> Any:
        """Take one decision step and record it (state, log, Activity event); returns the decision. No write."""
        now = dt_util.now()
        before = self._overcool
        decision = decide_overcool(before, self._overcool_inputs(now, gate, reason))
        self._overcool = decision.state
        if decision.action == ACTION_NONE:
            return decision
        if decision.action == ACTION_ZERO:
            # An owner holds the thermostat now: what it shows is the owner's (the lowered value is no longer CA's).
            if reason == "occupant_change" and self._overcool_applied_f > 1e-6:
                # The occupant's Off -> Cool toggle brings back CA's lowered value: adoption reads it as CA's (#1694).
                self._overcool_closed_commanded_f = self.host.commanded_f
            self._overcool_applied_f = 0.0
        dp = self._overcool_last_dp_f
        target = self.host.target_f
        if decision.action == ACTION_WOULD_ENGAGE:
            return decision  # observe-only: overcool_check sends it through the write path's own dry-run line
        _LOGGER.info(
            "Humid overcool %s: reason=%s lowering=%s target=%s indoor_dew_point_f=%s gate=%s role=%s",
            decision.action,
            decision.reason,
            self.host.td(decision.state.magnitude_f),
            self.host.t(target) if target is not None else None,
            fmt_dp_log(dp),
            reason,
            self.host.role,
        )
        if decision.event and self.host.emit_event_callback:
            if decision.action == ACTION_ENGAGE:
                payload: dict[str, Any] = {
                    "lowering_f": decision.state.magnitude_f,
                    "target": target,
                    "indoor_dew_point": dp,
                    "trigger": OVERCOOL_TRIGGER_DP_F,
                }
            else:
                engaged = before.engaged_at
                minutes = round(seconds_since(engaged, now=now) / 60.0, 1) if engaged is not None else None
                payload = {
                    "reason": decision.reason,
                    "lowering_f": before.magnitude_f,
                    "minutes": minutes,
                    "indoor_dew_point": dp,
                    "target": target,
                }
            if decision.event == "overcool_started":
                self.host.emit_event_callback("overcool_started", payload)
            else:
                self.host.emit_event_callback("overcool_ended", payload)
        return decision

    async def overcool_check(self) -> None:
        """One humid-overcool decision (Issue #1694): from the 5-minute dew-point tick, every hvac_action change and
        the overcool's own deadline timer (step, cap, run end, coast end). Writes only the comfort target again
        (the one setpoint path applies the new term), only to a thermostat already in cool."""
        if self._overcool_check_running or self.host.refuse_if_shut_down("humid overcool check"):
            return
        if not self._overcool_enabled() and self._overcool.phase not in (PHASE_ACTIVE, PHASE_COASTING):
            return
        if self.host.temp_command_pending:
            # Another writer's setpoint is in flight: decide on what it landed, shortly (review W3A-A A5: a step, cap
            # or coast deadline that fired now must not wait for the next 5-minute tick).
            self._arm_overcool_timer(retry_s=OVERCOOL_IN_FLIGHT_RETRY_S)
            return
        self._overcool_check_running = True
        try:
            stranded: float | None = None
            if not self.host.manual_change_protected():
                # The occupant's change is over: nothing left to adopt. If it ended with the thermostat still at CA's
                # lowered value (an Off -> Cool toggle that self-resolved), nobody else writes it back: one plain write.
                stranded = self._overcool_closed_commanded_f
                self._overcool_closed_commanded_f = None
            gate, reason = self._overcool_gate_and_reason(dt_util.now())
            decision = self._apply_overcool_decision_sync(gate, reason)
            target = self.host.target_f
            live = self.host.hass.states.get(self.host.climate_entity)
            live_sp = read_state_temp_f(live, "temperature", self.host.temp_unit)
            restore_stranded = (
                stranded is not None
                and self._overcool_applied_f <= 1e-6
                and live_sp is not None
                and self._own_value_matches(stranded, live_sp)
                and target is not None
                and not self._own_value_matches(float(target), live_sp)
            )
            if decision.action == ACTION_WOULD_ENGAGE and target is not None and self.host.dry_run is True:
                # Observe-only (review W3A-B B6): the write path logs "[DRY RUN] Would set temperature to <target -
                # 1> ... overcool=-1" exactly as it logs every other would-be write; nothing is sent or recorded.
                self._overcool_preview_f = OVERCOOL_STEP_F
                try:
                    await self.host.set_temperature(
                        float(target),
                        reason=_R("reason_humid_overcool_start", lowering=self.host.tdp(OVERCOOL_STEP_F)),
                        mode="cool",
                        keep_pre_cool_hold=True,
                    )
                finally:
                    self._overcool_preview_f = None
            if (
                (decision.write or restore_stranded)
                and target is not None
                and self.host.target_mode == "cool"
                and getattr(live, "state", None) == "cool"
                and not self.host.manual_change_protected()
                and self.host.dry_run is not True
            ):
                await self.host.set_temperature(
                    float(target),
                    reason=_R(
                        {ACTION_ENGAGE: "reason_humid_overcool_start", "step": "reason_humid_overcool_step"}.get(
                            decision.action, "reason_humid_overcool_end"
                        ),
                        lowering=self.host.tdp(decision.state.magnitude_f),
                    ),
                    mode="cool",
                    keep_pre_cool_hold=True,
                )
        finally:
            self._overcool_check_running = False
        self._arm_overcool_timer()

    def _arm_overcool_timer(self, *, retry_s: float | None = None) -> None:
        """One timer at the overcool's next deadline (none due: the slot is cleared); ``retry_s`` re-checks sooner."""
        due = next_deadline_s(self._overcool, dt_util.now())
        if retry_s is not None:
            due = retry_s if due is None else min(due, retry_s)
        if due is None:
            if self._overcool_timer_cancel:
                self._overcool_timer_cancel()
                self._overcool_timer_cancel = None
            return

        @callback
        def _fire(_now: Any) -> None:
            self._overcool_timer_cancel = None
            self.host.spawn(self.overcool_check())  # the engine's config-entry spawner (bare only without one)

        if self._overcool_timer_cancel:
            self._overcool_timer_cancel()  # Issue #1135: re-arming cancels the timer already there
        self._overcool_timer_cancel = self.host.call_later(due, _fire)

    def note_overcool_before_write(
        self,
        target_f: float,
        mode: str,
        offset_f: float,
        overcool_f: float,
        commanded_f: float,
        now: datetime,
        *,
        limiter_f: float = 0.0,
    ) -> None:
        """BEFORE the service call (next to ``_pending_setpoint_single``, review W3A-B B2): whether this write changes
        ONLY a command adjustment, the humid-overcool term or the overshoot limiter's term (same comfort target, mode
        and remote offset as the last write). A thermostat that reports while the call is still awaited then already
        finds the echo memory (the cycle recorder keeps such a run whole, and the ``setpoint_change`` chart row is
        written, Issue #1694). Issue #1956: the limiter's lowering and its release are such writes too; the comfort
        target did not move, the heating stopped (or resumes) as it would at that target, so the #1512 cycle sample
        keeps its run and its coast (the emitter run records tag the stop ``ca_limiter`` from the stop mark)."""
        sig = (round(float(target_f), 3), str(mode), round(float(offset_f), 3))
        limiter_moved = abs(limiter_f - float(getattr(self, "_limiter_applied_f", 0.0) or 0.0)) > 1e-6
        if (abs(overcool_f - self._overcool_applied_f) > 1e-6 or limiter_moved) and self._overcool_write_sig == sig:
            self._overcool_echo = (float(commanded_f), now)
        self._overcool_write_sig = sig

    def _own_value_matches(self, commanded_f: float, observed_f: float) -> bool:
        """Is ``observed_f`` the thermostat's echo of ``commanded_f`` (both internal F)? The shared own-write rule
        (``own_write_echo.values_match`` in the thermostat's unit and step, with the #1397 hold tolerance), so a
        0.5 °C-step thermostat's rounding is never mistaken for a different value (review W3A-B B3)."""
        unit = self.host.temp_unit
        state = (
            self.host.hass.states.get(self.host.climate_entity)
            if getattr(self.host, "hass", None) is not None
            else None
        )
        attrs = getattr(state, "attributes", None) or {}
        step = resolve_step(attrs.get("target_temp_step") if isinstance(attrs, dict) else None, unit)
        return values_match(
            from_fahrenheit(float(commanded_f), unit),
            from_fahrenheit(float(observed_f), unit),
            step,
            hold_tolerance=hold_tolerance(unit),
        )

    def overcool_adjustment_echo(self, setpoint_f: float | None, now: datetime | None = None) -> bool:
        """True when ``setpoint_f`` is the thermostat echoing CA's own write that changed ONLY the overcool term or the
        overshoot limiter's term (Issue #1956; comfort target and remote offset unchanged), inside the own-write echo
        window (``OWN_WRITE_ECHO_WINDOW_S``).
        The cycle recorder then does not treat it as a setpoint change (each engage, step and restore would otherwise
        cut a #1512 cycle sample), and the coordinator writes its ``setpoint_change`` chart row. Never with the option
        off: the memory is only set by an overcool or limiter write (the limiter acts only with the alpha on)."""
        echo = self._overcool_echo
        if echo is None or setpoint_f is None:
            return False
        commanded, at = echo
        try:
            fresh = seconds_since(at, now=now or dt_util.now()) <= OWN_WRITE_ECHO_WINDOW_S
        except TypeError:
            return False
        return fresh and self._own_value_matches(commanded, float(setpoint_f))

    def overcool_view(self) -> dict[str, Any] | None:
        """The overcool for Status, chart, AI and diagnostics (Issue #1694); None when it lowers nothing and the
        option is off. A pure read."""
        st = self._overcool
        lowering = self._overcool_applied_f
        if lowering <= 1e-6 and not self._overcool_enabled():
            return None
        target = self.host.target_f
        return {
            "enabled": self._overcool_enabled(),
            "phase": st.phase,
            "lowering_f": round(lowering, 2),
            "active": lowering > 1e-6,
            "comfort_target_f": target if lowering > 1e-6 else None,
            "commanded_f": self.host.commanded_f if lowering > 1e-6 else None,
            "engaged_at": st.engaged_at.isoformat() if st.engaged_at is not None else None,
            "indoor_dew_point_f": self._overcool_last_dp_f,
        }

    def overcool_commanded_window(self, now: datetime | None = None) -> tuple[datetime, float] | None:
        """``(until, commanded_f)`` while overcool lowers the setpoint: the latest moment it can still be in force
        (the 60-minute cap, or the coast window after the run) and the commanded cool setpoint, for the chart's
        predicted indoor curve (Chart Coverage rule). None otherwise."""
        from .const import CYCLE_POST_OFF_WINDOW_S, OVERCOOL_RUN_CAP_S  # noqa: PLC0415

        st = self._overcool
        commanded = self.host.commanded_f
        if self._overcool_applied_f <= 1e-6 or commanded is None:
            return None
        if st.phase == PHASE_ACTIVE and st.engaged_at is not None:
            return st.engaged_at + timedelta(seconds=OVERCOOL_RUN_CAP_S + CYCLE_POST_OFF_WINDOW_S), float(commanded)
        if st.phase == PHASE_COASTING and st.stopped_at is not None:
            return st.stopped_at + timedelta(seconds=CYCLE_POST_OFF_WINDOW_S), float(commanded)
        return None

    def remote_loop_comfort_view(self) -> RemoteLoopComfortView | None:
        """The loop for the comfort detectors (Issue #1678), or None when it is not acting on the room now.

        None unless a FRESH remote reading supplies the indoor value, the gate is ``PROCEED`` (an owner, a pause, a
        fan or an open window gates the loop: then the plain thermostat-swing rule judges the room) and the loop has
        a heat/cool target. A pure read: nothing is decided or written here.
        """
        try:
            if not self._remote_offset_in_play():
                return None
            ctx = self._remote_context()
            mode, target = self.host.target_mode, self.host.target_f
            if ctx is None or not ctx.fresh or mode not in ("heat", "cool") or target is None:
                return None
            if self._remote_offset_gate() is not RemoteOffsetGate.PROCEED:
                return None
            now = dt_util.now()
            return RemoteLoopComfortView(
                mode=mode,
                remote_value_f=float(ctx.value_f),
                swing_f=self.remote_swing_f(mode),
                sensor_step_f=sensor_step_from_values(self._remote_seen_values),
                offset_f=float(self._remote_offset_applied_f or 0.0),
                cap_f=self._remote_offset_cap_for(target, mode),
                seconds_since_raise=seconds_since(self._remote_raise_at, now=now) if self._remote_raise_at else None,
                wait_s=startup_wait_s(self._remote_startup_latency_s),
                equipment_active=self.host.live_hvac_action(self.steering_thermostat())
                == ("heating" if mode == "heat" else "cooling"),
            )
        except Exception:  # noqa: BLE001 - a read for the comfort detectors must never break the update cycle
            _LOGGER.debug("Remote loop comfort view unavailable", exc_info=True)
            return None

    def _remote_offset_in_play(self) -> bool:
        """A remote sensor is configured, or a context / an offset is still outstanding (an exit left to clear).

        The one test both the check prelude and the Status read use, so Status never goes blank while the check is
        still clearing an offset after the sensor was removed from the configuration (Issue #1194 c+d).
        """
        return (
            self._remote_sensor_configured()
            or self._remote_context_key is not None
            or bool(self._remote_offset_applied_f)
        )

    def _remote_offset_backing_off_now(self, now: datetime) -> bool:
        """The back-off interval alone (read-only): ``SETPOINT_RETRY_DELAY_S`` since the loop's own failed write."""
        failed = self._remote_write_failed_at
        if failed is None:
            return False
        try:
            return seconds_since(failed, now=now) < SETPOINT_RETRY_DELAY_S
        except TypeError:
            return False

    def _reset_remote_offset(self, *, applied_unknown: bool = False) -> None:
        """Back to no offset, no pending step; ``applied_unknown`` if the thermostat's held value is no longer known."""
        self._remote_offset_f = 0.0
        self._remote_raise_at = None
        self._remote_raise_pending_feedback = False
        self._remote_last_reason = None
        if applied_unknown:
            self._remote_offset_applied_f = None

    def _sync_remote_context(self, ctx: RemoteContext | None) -> None:
        """The ONE place a remote context begins or ends (Issue #1194 c); every reader of the context calls it first.

        The context is keyed on ``IndoorTempReading.remote_context`` (``RemoteContext.key``) and nothing else, so any
        future remote-sensor context gets the same entry and exit handling. ``ctx`` is what the shared resolver says
        supplies the indoor reading right now (None = the primary sensor does). The offset belongs to a FRESH context:
        a stale remote reading is a suspension (the offset is dropped, the plain target written, #1194 a), not an end.

        * None -> K: ``_enter_remote_context``.   * K -> None (``ctx`` None, or stale): ``_exit_remote_context``.
        * K1 -> K2 (one context handing straight to another): exit K1, then enter K2.
        """
        key = ctx.key if ctx is not None and ctx.fresh else None
        previous = self._remote_context_key
        if key == previous:
            return
        now = dt_util.now()
        self._remote_context_key = key
        if previous is not None:
            self._exit_remote_context(previous, ended=ctx is None, now=now)
        if key is not None:
            self._enter_remote_context(key, now)

    def _enter_remote_context(self, key: str, now: datetime) -> None:
        """A remote context begins (Issue #1194 c): the loop starts from a known state and decides on its own band.

        * offset 0, no pending step, no startup-wait clock and no actuation feedback carried over from an earlier
          context (a stale raise clock would skip or lengthen the wait; the measured thermostat latency is a property
          of the thermostat, not of the context, and is kept);
        * the thermostat's applied value is whatever CA last wrote (0 for a plain write) or unknown (None after a
          restart or a gate) -- the unknown case is resolved by reading the LIVE setpoint on the first decision
          (``_remote_live_matches``, the same helper that clears a stranded offset);
        * no loop decision until the context's own band has been written (``_remote_awaiting_context_band``).
        """
        _LOGGER.info("Remote-sensor context entered: %s -- offset 0, first decision after its own band", key)
        self._reset_remote_offset()
        self._remote_entered_at = now
        self._remote_exit_at = None

    def _exit_remote_context(self, previous: str, *, ended: bool, now: datetime) -> None:
        """A remote context ends or is suspended (Issue #1194 c): the offset is cleared BEFORE any next band is applied.

        The clear happens here, at the first reader of the new situation, so the next band's writer (it asks
        ``_remote_offset_for_write``, which syncs first) always computes target + 0. ``ended`` (the resolver no longer
        names a remote context at all: the window closed, the sensor was unconfigured or went unavailable) also starts
        the exit grace: the loop's own plain-target write (needed only when nothing else writes) waits
        ``REMOTE_OFFSET_EXIT_GRACE_S`` so a same-minute wake routine lands first and the two never compete.
        """
        _LOGGER.info(
            "Remote-sensor context %s -- %s: offset cleared",
            "ended" if ended else "suspended (stale reading)",
            previous,
        )
        self._reset_remote_offset()
        self._remote_entered_at = None
        self._remote_exit_at = now if ended else None

    def _forget_remote_offset(self) -> None:
        """The context ended while another owner holds the thermostat: nothing of the offset is left to act on.

        The owner (the occupant, the door/window pause, the fan, an away setback) commands the thermostat and writes its
        own band when it lets go; the loop must neither remember an offset nor re-send a stale target later. Within a
        context the thermostat's value is merely UNKNOWN after a gate (``_reset_remote_offset(applied_unknown=True)``);
        here it is forgotten.
        """
        self._reset_remote_offset()
        self._remote_offset_applied_f = 0.0
        self._remote_exit_at = None

    def _remote_awaiting_context_band(self, ctx: RemoteContext, now: datetime) -> bool:
        """True while the loop must not decide yet: the target it would act on predates this context.

        The bedtime routine writes the sleep band at the moment the sleep window opens, and the loop's first check can
        land a few seconds before it. Deciding on the EVENING target would put an offset on a number the sleep zone
        never meant to command, and the sleep band would then stack its own write on top. So the loop waits for a
        setpoint written INSIDE this context (``_remote_target_context``), or for the startup wait to pass (nothing
        wrote: decide on the target in force rather than stay silent all night).
        """
        if self._remote_target_context == ctx.key:
            return False
        entered = self._remote_entered_at
        if entered is None:
            return False
        return seconds_since(entered, now=now) < startup_wait_s(self._remote_startup_latency_s)

    def _remote_offset_for_write(self, target_f: float, mode: str) -> float:
        """Signed offset (internal F delta) to add to ``target_f`` for THIS write, via the single setpoint path.

        0 unless the indoor reading is coming from a fresh remote sensor AND no gate is active. Heating raises
        the setpoint (+), cooling lowers it (-); clamped to the caps for this target, so a writer with a
        different target (pre-cool, TOU, a different band) can never push past the opposite band edge.

        Every write first syncs the context (so a band written at a context's start or end sees offset 0) and stamps
        which context the target belongs to (Issue #1194 c).
        """
        if mode not in ("heat", "cool") or not self._remote_sensor_configured():
            return 0.0  # (a sensor removed from the configuration is an exit the 1-minute check handles)
        ctx = self._remote_context()
        self._sync_remote_context(ctx)
        self._remote_target_context = ctx.key if ctx is not None else None
        if ctx is None or not ctx.fresh:
            return 0.0
        if self._remote_offset_gate() is RemoteOffsetGate.CLOSED:
            self._reset_remote_offset(applied_unknown=True)
            return 0.0
        # PROCEED, or FREEZE (a door/window open inside its debounce): the HELD offset, never dropped, never stepped.
        magnitude = min(self._remote_offset_f, self._remote_offset_cap_for(target_f, mode))
        return magnitude if mode == "heat" else -magnitude

    async def remote_offset_check(self) -> None:
        """One check of the outer loop at the remote sensor (Issue #1194 a).

        Called on every remote-sensor update and by a 1-minute floor timer. Two-sided hysteresis at the REMOTE
        sensor with the learned swing: raise one step when it is more than ``swing`` below the target (heat;
        above for cool) -- after the startup wait / actuation feedback and never while the equipment runs --
        step down one step when it is more than ``swing`` past the target on the other side, hold in between.
        Writes only when the commanded value changes, and only to a thermostat that is in the target's mode.
        """
        if self._remote_offset_check_running or self.host.dry_run is True:
            return
        targets = self._steering_targets_now()
        if len(targets) == 1:
            await self._remote_offset_check_target()
            return
        # Issue #1546, Both: each running source is steered on its own offset; one the occupant changed by hand is
        # left alone while its grace runs (the router's revisit takes it back).
        router = self.host.source_router
        now = dt_util.now()
        for entity in targets:
            if entity != targets[0] and router is not None and router.in_grace(entity, now):
                continue
            with self.steering_slot(entity):
                await self._remote_offset_check_target()

    async def _remote_offset_check_target(self) -> None:
        """One check of the outer loop for the steering thermostat whose state is loaded."""
        if self._remote_offset_check_running:
            return
        if not self._remote_offset_in_play():
            return  # no remote sensor configured and no offset outstanding. (One still in force is an EXIT to clear.)
        if self.host.refuse_if_shut_down("remote offset check"):
            return
        if self.host.temp_command_pending:
            # Another writer's setpoint (the bedtime / wake band) is still in flight: its target is already stamped,
            # but the thermostat has not got it yet. Deciding now would send a second, competing value in the same
            # second; the next check decides on what that write landed (Issue #1194 c).
            return
        target, mode = self.host.target_f, self.host.target_mode
        if target is None or mode not in ("heat", "cool"):
            return
        self._remote_offset_check_running = True
        try:
            await self._remote_offset_check_locked(target, mode)
        finally:
            self._remote_offset_check_running = False

    async def _remote_offset_check_locked(self, target: float, mode: str) -> None:
        now = dt_util.now()
        ctx = self._remote_context()
        fresh = ctx is not None and ctx.fresh
        if fresh and ctx is not None:
            self._note_remote_reading(ctx.value_f)
        self._sync_remote_context(ctx)
        gate, gate_reason = self._remote_offset_gate_and_reason()
        closed_resync = False
        if gate is not RemoteOffsetGate.CLOSED:
            self._remote_closed_resync_done = False  # a new CLOSED episode may clear a held offset once again
        elif gate_reason != "window_open" or self._remote_closed_resync_done:
            # An owner (occupant, pause, fan, away) holds the thermostat, or this episode's one re-sync is done.
            if ctx is None:
                self._forget_remote_offset()  # the context is over too: the owner's band is the successor (#1194 c)
            else:
                self._reset_remote_offset(applied_unknown=True)  # inside the context: re-check the live setpoint later
            return
        else:
            # A window open past its debounce with NO owner writing (no pause started: e.g. the sensor went dark after
            # reading open). Nobody else will take the offset off, so the loop re-sends the PLAIN target once per
            # CLOSED episode, through the single setpoint path (the gate makes it target + 0), only if the live
            # setpoint differs (``_remote_live_matches``). It lowers the heat / raises the cool setpoint in the
            # thermostat's current mode -- never a mode change, so rule 3 (no heat/cool into an open window) holds.
            self._reset_remote_offset(applied_unknown=True)
            closed_resync = True
        if gate is RemoteOffsetGate.FREEZE:
            # A door/window is open inside its debounce (owner decision D1): hold the offset exactly as it is -- no
            # step, no reset, no write. If it closes in time nothing happened; if not, the pause (CLOSED) takes over.
            return
        live = self.host.hass.states.get(self.steering_thermostat())
        if live is None or getattr(live, "state", None) != mode:
            return  # never switch the thermostat's mode from the outer loop
        if (
            ctx is None
            and self._remote_exit_at is not None
            and seconds_since(self._remote_exit_at, now=now) < REMOTE_OFFSET_EXIT_GRACE_S
        ):
            return  # the context just ended: let the next band's own writer land first (Issue #1194 c)
        if self._remote_offset_backing_off(now, ctx if fresh else None):
            return  # the loop's last write failed: no retry storm (see ``_remote_offset_backing_off``)
        if not closed_resync and fresh and ctx is not None and self._remote_awaiting_context_band(ctx, now):
            return  # the context's own band has not been written yet: never decide on the previous context's target
        raised = False
        desired = 0.0
        note = "window open, no owner: plain target" if closed_resync else "remote sensor not in use"
        self._remote_last_reason = "stale" if ctx is not None and not closed_resync else None
        if closed_resync:
            self._remote_closed_resync_done = True  # at most one write per CLOSED episode, whatever it returns
        if fresh and ctx is not None and not closed_resync:
            swing = self.remote_swing_f(mode)
            decision = decide_remote_offset(
                mode=mode,
                target_f=target,
                remote_f=ctx.value_f,
                swing_f=swing,
                magnitude_f=self._remote_offset_f,
                step_f=step_f(self.host.temp_unit),
                max_magnitude_f=self._remote_offset_cap_for(target, mode),
                seconds_since_raise=seconds_since(self._remote_raise_at, now=now) if self._remote_raise_at else None,
                wait_s=startup_wait_s(self._remote_startup_latency_s),
                equipment_active=self.host.live_hvac_action(self.steering_thermostat())
                == ("heating" if mode == "heat" else "cooling"),
            )
            desired = decision.magnitude_f
            self._remote_offset_f = desired  # read by the single setpoint path for the write below
            self._remote_last_reason = decision.reason
            raised = decision.action is RemoteOffsetAction.RAISE
            note = (
                f"{decision.reason}: remote {self.host.t(ctx.value_f)} vs target {self.host.t(target)}"
                f" swing {self.host.td(swing, 2 if self.host.temp_unit == 'celsius' else 1)}"  # #1477: 1.5 F = 0.83 C
            )
        applied = self._remote_offset_applied_f
        if applied is None:
            # Unknown (a gate closed, or the context changed, while an offset was in force): the thermostat may still
            # hold an offset CA no longer tracks. Compare the LIVE setpoint with what CA would command now and re-write
            # once unless it already matches (within half a step), so a stranded offset never outlives the gate.
            matches = self._remote_live_matches(live, target, mode, desired)
            if matches is None:
                if desired <= 1e-6:
                    return
            elif matches:
                self._remote_offset_applied_f = desired
                return
        elif abs(desired - applied) <= 1e-6:
            return  # nothing to change on the thermostat: write only when the step changes
        result = await self._send_steering_setpoint(
            target,
            thermostat=self.steering_thermostat(),
            mode=mode,
            reason=_R("reason_remote_offset", delta=self.host.tdp(desired), note=str(note)),
        )
        if result is HvacCommandResult.CAPABILITY_BLOCKED:
            return  # Issue #1699: the zone cannot use this family now; the selector re-arms the other side
        if result is HvacCommandResult.EXECUTED:
            if raised:
                self._remote_raise_at = now  # the startup-wait clock starts only for a step that was really sent
                self._remote_raise_pending_feedback = True
            return
        # Not executed (failed / rejected / blocked / superseded / unconfirmed): the thermostat holds what it held, so
        # the offset goes back to the applied value (no silent climb to the cap) and the loop backs off instead of
        # retrying every minute. The first write after recovery is therefore a single step from what the thermostat
        # really has.
        self._remote_offset_f = self._remote_offset_applied_f or 0.0
        self._remote_write_failed_at = now
        _LOGGER.warning(
            "Remote-sensor offset write not executed (%s) -- holding at %s, retry after %ds and a new remote report",
            result.value,
            self.host.td(self._remote_offset_f),
            SETPOINT_RETRY_DELAY_S,
        )

    def _remote_live_matches(self, live: Any, target: float, mode: str, desired: float) -> bool | None:
        """Does the thermostat's LIVE setpoint already hold what the loop would command (within half a step)?

        None when the setpoint is unreadable. The one helper that turns an unknown applied value (after a restart, a
        gate or a context change) into a known one -- used to clear a stranded offset (#1194 a) and at a context's first
        decision (#1194 c).
        """
        live_sp = read_state_temp_f(live, "temperature", self.host.temp_unit)
        if live_sp is None:
            return None
        return abs(live_sp - (target + (desired if mode == "heat" else -desired))) < step_f(self.host.temp_unit) / 2

    def _remote_offset_backing_off(self, now: datetime, ctx: RemoteContext | None) -> bool:
        """True while the loop waits after one of its own writes was not executed (Issue #1194 a).

        Back-off ends at the LATER of: ``SETPOINT_RETRY_DELAY_S`` (the existing 15-minute setpoint-retry interval) after
        the failure, and the next remote-sensor report after it. When the remote sensor is no longer in use (stale /
        context left) there is no report to wait for, so only the interval applies. Any executed setpoint write, from
        any writer, clears it (``_set_temperature_impl``).
        """
        failed = self._remote_write_failed_at
        if failed is None:
            return False
        if self._remote_offset_backing_off_now(now):
            return True
        try:
            reported = ctx.reported_at if ctx is not None else None
            if isinstance(reported, datetime) and reported <= failed:
                return True
        except TypeError:  # naive/aware clock mix (stubs): never block the loop on bookkeeping
            pass
        self._remote_write_failed_at = None
        return False

    def note_remote_offset_actuation(self, direction: str, when: datetime) -> None:
        """The thermostat was seen heating/cooling (``direction`` "heat"/"cool") at ``when`` -- actuation feedback.

        Feeds the startup wait only: if a raise is awaiting feedback and the equipment started within its wait
        window, the raise-to-start latency refines the wait for the next raise. The hold itself is the live
        ``hvac_action`` check in the loop (no raise while running); once the cycle ends a further raise is allowed.
        """
        if not self._remote_raise_pending_feedback or self._remote_raise_at is None:
            return
        if direction != self.host.target_mode:
            return
        elapsed = seconds_since(self._remote_raise_at, now=when)
        if elapsed < 0:
            return
        self._remote_raise_pending_feedback = False
        if elapsed > startup_wait_s(self._remote_startup_latency_s):
            return  # a start this long after the step is not a response to it
        previous = self._remote_startup_latency_s
        alpha = REMOTE_OFFSET_LATENCY_EWMA_ALPHA
        self._remote_startup_latency_s = elapsed if previous is None else (1 - alpha) * previous + alpha * elapsed
        _LOGGER.info(
            "Remote-sensor offset: thermostat started %.0fs after the step (latency estimate %.0fs)",
            elapsed,
            self._remote_startup_latency_s,
        )

    def _get_indoor_reading(self) -> IndoorTempReading:
        """The remote-sensor loop's reading WITH provenance (remote value vs ``primary_value``), Issue #1194.

        Only ``_remote_context`` reads it. Issue #1826: it decides on the sleep window by the clock alone, as before.
        The loop's gate already owns the away/vacation answer (``DEFER_OCCUPANCY``: closed, the offset kept as unknown
        so a stranded one is cleared on return), so its context must not flicker with the occupancy: on an away night
        the bedroom sensor stops being the room's READING (``_indoor_resolver_kwargs``), not the loop's remote sensor.
        """
        kwargs = self.host.indoor_resolver_kwargs()
        kwargs["in_sleep_window"] = _in_sleep_window(dt_util.now(), self.host.config)
        return resolve_indoor_temp_with_provenance(**kwargs)

    def set_fire_room_excluded(self, room_id: str | None) -> None:
        """Issue #1920: the coordinator's fireplace room while it is left out of room steering (the fire burns, or the
        room is not yet back within ``fireplace.TAIL_CONVERGED_F`` of the main sensor, at most ``TAIL_MAX_S``), else
        None. Mirrored like the lockout; read by ``room_group_reading``."""
        self._fire_room_excluded = room_id if isinstance(room_id, str) and room_id else None
