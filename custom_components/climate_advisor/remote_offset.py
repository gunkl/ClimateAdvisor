"""Remote-sensor outer loop: the pure offset decision core (Issue #1194, increment a).

Occupant outcome: the thermostat only sees its own sensor, so when the bedroom (the room the person
sleeps in) is colder than the hallway thermostat the furnace never starts and the bedroom stays below
the sleep temperature. While Climate Advisor is using a REMOTE sensor reading for a context it therefore
acts as an outer loop on that sensor: it nudges the thermostat's setpoint in small steps so the
thermostat, running on its own sensor and its own hysteresis, produces the target at the remote sensor,
and steps the nudge back down as soon as the remote room is warm enough.

This module is pure and stateless (no hass, no clock): the engine
(``SetpointSteering.remote_offset_check`` / ``_remote_offset_for_write``) owns the state and the
writes; every number here is an internal-Fahrenheit DELTA unless it says otherwise.

The rule (heat; cool mirrors, with "beyond the target in the gap direction" meaning lower):

* ``gap`` = how far the remote room is from needing LESS conditioning than the target. For heat
  ``target - remote``; for cool ``remote - target``. Positive = too cold (heat) / too warm (cool).
* ``gap > swing``  -> RAISE one step (after the startup wait / actuation feedback, never while the
  equipment is already running).
* ``gap < -swing`` -> STEP DOWN one step (never below zero; not delayed by the wait).
* otherwise HOLD.  At most one step per call.

``swing`` is the learned thermostat swing (``swing_heat_f`` / ``swing_cool_f``), read-only here.
Caps -- the tighter wins: ``cap`` beyond the target, and never past the OPPOSITE comfort-band edge.
"""

from __future__ import annotations

import math
from datetime import datetime
from enum import StrEnum
from typing import Any, NamedTuple

from . import i18n
from .const import (
    COMFORT_SWING_TOLERANCE_MAX_F,
    REMOTE_CONTEXT_MAIN,
    REMOTE_CONTEXT_ROOMS,
    REMOTE_CONTEXT_SLEEP,
    REMOTE_CORRECTION_TOLERANCE_MAX_S,
    REMOTE_OFFSET_CAP_C,
    REMOTE_OFFSET_CAP_F,
    REMOTE_OFFSET_DEFAULT_WAIT_S,
    REMOTE_OFFSET_MIN_WAIT_S,
    REMOTE_OFFSET_STEP_C,
    REMOTE_OFFSET_STEP_F,
    REMOTE_OFFSET_WAIT_MARGIN_S,
    REMOTE_SENSOR_STEP_MAX_F,
    REMOTE_SENSOR_STEP_MIN_F,
)
from .temperature import convert_delta, display_delta, display_temp

_EPS = 1e-6
_F_PER_C = 9.0 / 5.0


class RemoteOffsetAction(StrEnum):
    RAISE = "raise"
    STEP_DOWN = "step_down"
    HOLD = "hold"


class RemoteOffsetDecision(NamedTuple):
    action: RemoteOffsetAction
    magnitude_f: float  # new offset magnitude beyond the target in the gap direction (>= 0, internal F delta)
    reason: str  # in_band | raised | stepped_down | nothing_to_lower | at_cap | awaiting_startup | equipment_running


class RemoteContext(NamedTuple):
    """The remote sensor currently supplying the comfort-facing indoor reading (from ``IndoorTempReading``)."""

    key: str  # "<remote_context>:<entity_id>" -- the offset belongs to exactly this context
    value_f: float  # the remote reading, internal F
    fresh: bool  # reported within REMOTE_OFFSET_FRESHNESS_MINUTES (last_reported)
    reported_at: datetime | None = None  # last_reported (else last_updated): "a new remote report" for the back-off


def step_f(unit: str) -> float:
    """One offset step as an internal-Fahrenheit delta: 2 F, or 1 C (= 1.8 F). Unknown unit -> Fahrenheit."""
    return REMOTE_OFFSET_STEP_C * _F_PER_C if unit == "celsius" else REMOTE_OFFSET_STEP_F


def cap_f(unit: str) -> float:
    """The +cap beyond the target as an internal-Fahrenheit delta: 4 F, or 2 C (= 3.6 F)."""
    return REMOTE_OFFSET_CAP_C * _F_PER_C if unit == "celsius" else REMOTE_OFFSET_CAP_F


def startup_wait_s(latency_s: float | None) -> float:
    """How long to wait after a raise for the thermostat to start (actuation feedback window).

    The thermostat's MEASURED startup latency plus a margin, never below the minimum and never above the
    bounded default; the default itself where nothing has been measured yet.
    """
    if latency_s is None:
        return REMOTE_OFFSET_DEFAULT_WAIT_S
    return min(REMOTE_OFFSET_DEFAULT_WAIT_S, max(REMOTE_OFFSET_MIN_WAIT_S, latency_s + REMOTE_OFFSET_WAIT_MARGIN_S))


def _room_f(mode: str, target_f: float, *, floor: float, ceiling: float) -> float:
    """How far the OPPOSITE comfort-band edge lies beyond ``target_f`` in the gap direction (may be negative)."""
    return (ceiling - target_f) if mode == "heat" else (target_f - floor)


def max_magnitude_f(mode: str, target_f: float, *, floor: float, ceiling: float, cap_f: float) -> float:
    """The largest offset allowed beyond ``target_f``: the tighter of ``cap_f`` and the OPPOSITE band edge.

    Heating never goes above the band's ceiling, cooling never below the band's floor. Never negative
    (a target already past the edge, e.g. TOU banking, gets no offset).
    """
    return max(0.0, min(cap_f, _room_f(mode, target_f, floor=floor, ceiling=ceiling)))


def combine_adjustments(
    mode: str,
    target_f: float,
    adjustments: tuple[tuple[str, float], ...],
    *,
    floor: float,
    ceiling: float,
    gap_f: float,
) -> tuple[tuple[str, float], ...]:
    """ONE clamp for every signed command adjustment of a write (Issue #1694, generalising #1194 a).

    ``adjustments`` are ``(source, signed F delta)`` in priority order; the first (the remote-sensor offset) is
    already within its own cap and band-edge rule and is kept as it is. Every later one may only add to the lowering
    (cool) or raising (heat) until the COMBINED commanded value is ``gap_f`` (``MIN_HEAT_COOL_GAP_F``) from the
    opposite edge of the band being written: cool never below ``floor + gap_f``, heat never above
    ``ceiling - gap_f``. One pointing the other way, or with no room left, becomes 0. Pure.
    """
    if not adjustments:
        return ()
    sign = 1.0 if mode == "heat" else -1.0
    room = (ceiling - gap_f - target_f) if mode == "heat" else (target_f - floor - gap_f)
    used = max(0.0, adjustments[0][1] * sign)
    out = [adjustments[0]]
    for source, value in adjustments[1:]:
        wanted = value * sign
        allowed = max(0.0, min(wanted, room - used)) if wanted > _EPS else 0.0
        used += allowed
        out.append((source, sign * allowed if allowed > _EPS else 0.0))
    return tuple(out)


class ClampLimit(StrEnum):
    """Which of the two limits ``max_magnitude_f`` is applying (Issue #1194 d, Status "clamped")."""

    CAP = "cap"  # the +4 F / +2 C cap beyond the target
    BAND_EDGE = "band_edge"  # the opposite comfort-band edge (heat: ceiling, cool: floor)


def binding_limit(mode: str, target_f: float, *, floor: float, ceiling: float, cap_f: float) -> ClampLimit:
    """The limit that is the tighter one in ``max_magnitude_f`` (the same comparison, never a second rule)."""
    return (
        ClampLimit.BAND_EDGE if _room_f(mode, target_f, floor=floor, ceiling=ceiling) < cap_f - _EPS else ClampLimit.CAP
    )


def decide_remote_offset(
    *,
    mode: str,
    target_f: float,
    remote_f: float,
    swing_f: float,
    magnitude_f: float,
    step_f: float,
    max_magnitude_f: float,
    seconds_since_raise: float | None,
    wait_s: float,
    equipment_active: bool,
) -> RemoteOffsetDecision:
    """One check of the two-sided hysteresis at the remote sensor. See the module docstring."""
    m = min(max(magnitude_f, 0.0), max_magnitude_f)
    gap = (target_f - remote_f) if mode == "heat" else (remote_f - target_f)
    if gap < -swing_f:
        if m <= _EPS:
            return RemoteOffsetDecision(RemoteOffsetAction.HOLD, 0.0, "nothing_to_lower")
        lowered = max(m - step_f, 0.0)
        return RemoteOffsetDecision(RemoteOffsetAction.STEP_DOWN, 0.0 if lowered <= _EPS else lowered, "stepped_down")
    if gap > swing_f:
        if m >= max_magnitude_f - _EPS:
            return RemoteOffsetDecision(RemoteOffsetAction.HOLD, m, "at_cap")
        if equipment_active:
            return RemoteOffsetDecision(RemoteOffsetAction.HOLD, m, "equipment_running")
        if seconds_since_raise is not None and seconds_since_raise < wait_s:
            return RemoteOffsetDecision(RemoteOffsetAction.HOLD, m, "awaiting_startup")
        return RemoteOffsetDecision(RemoteOffsetAction.RAISE, min(m + step_f, max_magnitude_f), "raised")
    return RemoteOffsetDecision(RemoteOffsetAction.HOLD, m, "in_band")


class RemoteLoopEmulator:
    """The live remote-sensor outer loop (#1194), emulated over forecast steps (Issue #1553).

    Used by the v4 display forecast (passed to ``predictor_v4.predict`` as its ``sleep_loop``, which calls
    :meth:`setpoints` once per step, in order) and by the bedroom night strategy (Issue #1554), so the chart, the night
    card and the house share one rule.

    One rule with the house: each side (heat at the band floor, cool at the band ceiling) is decided by
    ``remote_offset.decide_remote_offset`` with the live loop's measured swing, step, cap and startup wait. Raise
    only between runs, step down any time, the offset capped at the tighter of the cap and the opposite band edge.
    Outside the sleep window, or with a side not armed (``None``: windows open, an HVAC pause), that side's offset is
    cleared and the plain band edge is held, as the live loop's gate does.

    Issue #1593: a forecast made while the live loop already holds an offset starts from it (``offset_f``, signed as
    ``RemoteOffsetState.offset_f``: heat +, cool -; ``seconds_since_raise`` = how long ago the live loop raised, for
    its startup wait), and the startup wait is the live one (``startup_latency_s``: the thermostat's measured
    latency, ``AutomationEngine._remote_startup_latency_s``). The defaults are a loop that starts at offset 0, as the
    live loop does when the sleep window opens (``SetpointSteering._enter_remote_context``). ``gated_steps``: the
    first steps an occupant override holds the thermostat (Issue #1616): the loop's gate is closed there, as live
    (``decide_remote_offset_gate``: an owner -> offset 0), so the held setpoint is passed through unchanged.
    """

    def __init__(
        self,
        *,
        swing_heat_f: float,
        swing_cool_f: float,
        unit: str,
        step_minutes: int = 15,
        offset_f: float = 0.0,
        seconds_since_raise: float | None = None,
        startup_latency_s: float | None = None,
        gated_steps: int = 0,
    ) -> None:
        self._gated = max(0, int(gated_steps))  # Issue #1616: steps an occupant override holds (the loop's gate closed)
        self._swing = {"heat": float(swing_heat_f), "cool": float(swing_cool_f)}
        self._step = step_f(unit)
        self._cap = cap_f(unit)
        self._wait_s = startup_wait_s(startup_latency_s)
        self._step_s = float(step_minutes * 60)
        self._mag = {"heat": 0.0, "cool": 0.0}
        self._since_raise: dict[str, float | None] = {"heat": None, "cool": None}
        side = "heat" if offset_f > _EPS else ("cool" if offset_f < -_EPS else None)
        if side is not None:
            self._mag[side] = min(abs(float(offset_f)), self._cap)
            if seconds_since_raise is not None:
                # ``_side`` adds one step before its first decision (made at the forecast's start, ``now``)
                self._since_raise[side] = float(seconds_since_raise) - self._step_s

    def _side(self, mode: str, target: float, remote: float, floor: float, ceiling: float, running: bool) -> float:
        since = self._since_raise[mode]
        if since is not None:
            since += self._step_s  # a step has passed since the last decision (the raise was at its start)
        decision = decide_remote_offset(
            mode=mode,
            target_f=target,
            remote_f=remote,
            swing_f=self._swing[mode],
            magnitude_f=self._mag[mode],
            step_f=self._step,
            max_magnitude_f=max_magnitude_f(mode, target, floor=floor, ceiling=ceiling, cap_f=self._cap),
            seconds_since_raise=since,
            wait_s=self._wait_s,
            equipment_active=running,
        )
        self._since_raise[mode] = 0.0 if decision.magnitude_f > self._mag[mode] + 1e-9 else since
        self._mag[mode] = decision.magnitude_f
        return decision.magnitude_f

    def setpoints(
        self, *, in_window: bool, target_f: float, heat_sp: float | None, cool_sp: float | None, running: int
    ) -> tuple[float | None, float | None]:
        gated = self._gated > 0
        if gated:
            self._gated -= 1
        if gated or not in_window or not math.isfinite(target_f):
            self._mag = {"heat": 0.0, "cool": 0.0}
            self._since_raise = {"heat": None, "cool": None}
            return heat_sp, cool_sp
        hsp, csp = heat_sp, cool_sp
        if heat_sp is None:
            self._mag["heat"], self._since_raise["heat"] = 0.0, None
        else:
            ceiling = cool_sp if cool_sp is not None else heat_sp + self._cap
            hsp = heat_sp + self._side("heat", heat_sp, target_f, heat_sp, ceiling, running == 1)
        if cool_sp is None:
            self._mag["cool"], self._since_raise["cool"] = 0.0, None
        else:
            floor = heat_sp if heat_sp is not None else cool_sp - self._cap
            csp = cool_sp - self._side("cool", cool_sp, target_f, floor, cool_sp, running == -1)
        return hsp, csp


class RemoteOffsetGate(StrEnum):
    """What the outer loop may do right now (Issue #1194 b); asked by the write path AND the check."""

    PROCEED = "proceed"  # nobody owns the thermostat: the loop steps, every writer applies the offset
    FREEZE = "freeze"  # a monitored door/window is open but still inside its debounce: hold the offset as is
    CLOSED = "closed"  # an owner (occupant, pause, fan, away setback, a window open past its debounce): offset 0


def decide_remote_offset_gate(*, owner_holds: bool, sensor_open: bool, debounce_pending: bool) -> RemoteOffsetGate:
    """The ONE gate rule of the outer loop (Issue #1194 b, owner decision D1 = FREEZE).

    ``owner_holds``: the occupant's protected change, or the shared scheduled-band gate (away / vacation, override,
    door/window pause, nat-vent or WHF ownership) says defer. ``sensor_open``: a monitored door/window reads open now
    (or went dark after reading open). ``debounce_pending``: a monitored sensor is still inside its open debounce.

    * An owner -> CLOSED (forget the offset; the owner commands the thermostat).
    * Open inside the debounce -> FREEZE: no raise, no step down, no reset and no loop write; any other writer
      re-applies the HELD offset. A blip changes nothing; an open that outlasts the debounce becomes the pause (rule 3)
      and the pause is an owner.
    * Open past the debounce with no pause (e.g. the occupant resumed into an open window) -> CLOSED: no extra degrees
      into a settled-open window.
    """
    if owner_holds:
        return RemoteOffsetGate.CLOSED
    if sensor_open:
        return RemoteOffsetGate.FREEZE if debounce_pending else RemoteOffsetGate.CLOSED
    return RemoteOffsetGate.PROCEED


# ---------------------------------------------------------------------------
# Status / chart / diagnostics: ONE description of the loop (Issue #1194 d)
# ---------------------------------------------------------------------------
# The engine owns the loop state and stores the last decision reason; the functions below only DESCRIBE it
# (state classification, display-unit conversion, the occupant-facing sentence). Nothing here re-decides: the
# Status card, the chart log, the AI context and the diagnostic snapshot all read the same ``RemoteOffsetState``
# the engine builds (``SetpointSteering.remote_offset_state``).


class RemoteLoopState(StrEnum):
    INACTIVE = "inactive"  # the primary sensor supplies the indoor reading: there is no remote loop to describe
    ACTIVE = "active"  # an offset is in force and the loop is working (raising, waiting for the start, easing off)
    HOLDING = "holding"  # remote room inside its band: the offset (if any) is held as it is
    FROZEN = "frozen"  # a door/window is open inside its debounce: the offset is held, nothing is written
    GATED = "gated"  # an owner (occupant, pause, fan, away ...) holds the thermostat: no offset
    STALE = "stale"  # the remote reading is too old: the plain setpoint is in force
    CLAMPED = "clamped"  # the loop wants more offset but a limit (``ClampLimit``) stops it
    # Issue #1194 (c)+(d): the two edges of a context, so Status never contradicts what the thermostat holds.
    WAITING = "waiting"  # the context began; the loop waits for the context's own band before its first decision
    CLEARING = "clearing"  # the context ended but the thermostat still holds target + offset (exit grace / back-off)


_ACTIVE_REASONS = frozenset({"raised", "stepped_down", "awaiting_startup", "equipment_running"})

# The states in which the loop's context steers the thermostat: the steering entities' "Room steering active", and
# who steered for the chart log's ``steer_by`` and the Rooms payload's ``steering_now`` (Issue #1930).
STEERING_LOOP_STATES = frozenset(
    {
        RemoteLoopState.ACTIVE,
        RemoteLoopState.HOLDING,
        RemoteLoopState.CLAMPED,
        RemoteLoopState.FROZEN,
        RemoteLoopState.WAITING,
    }
)

# The states in which CA deliberately holds the offset on the thermostat (the commanded value is what it should read).
_OFFSET_INTENDED = frozenset(
    {RemoteLoopState.ACTIVE, RemoteLoopState.HOLDING, RemoteLoopState.CLAMPED, RemoteLoopState.FROZEN}
)


def classify_loop_state(
    *,
    in_context: bool,
    fresh: bool,
    gate: RemoteOffsetGate,
    last_reason: str | None,
    offset_f: float,
    awaiting_band: bool = False,
    outstanding: bool = False,
) -> RemoteLoopState:
    """Name the loop's state from facts the engine already holds (the gate, freshness, the last stored decision).

    ``awaiting_band``: the engine's ``_remote_awaiting_context_band`` (entry hold, #1194 c). ``outstanding``: out of
    any context, the thermostat still holds an offset CA wrote (the exit grace or a back-off has not cleared it yet).
    """
    if not in_context:
        if outstanding and gate is not RemoteOffsetGate.CLOSED:  # an owner's value is not "our offset clearing"
            return RemoteLoopState.CLEARING
        return RemoteLoopState.INACTIVE
    if not fresh:
        return RemoteLoopState.STALE
    if gate is RemoteOffsetGate.CLOSED:
        return RemoteLoopState.GATED
    if gate is RemoteOffsetGate.FREEZE:
        return RemoteLoopState.FROZEN
    if awaiting_band:
        return RemoteLoopState.WAITING
    if last_reason == "at_cap":
        return RemoteLoopState.CLAMPED
    if abs(offset_f) > _EPS and last_reason in _ACTIVE_REASONS:
        return RemoteLoopState.ACTIVE
    return RemoteLoopState.HOLDING


class RemoteOffsetState(NamedTuple):
    """The loop as the engine holds it right now (internal Fahrenheit; deltas are signed: heat +, cool -)."""

    state: RemoteLoopState
    context: str | None  # REMOTE_CONTEXT_* of the reading in use, None when the primary sensor is in use
    mode: str | None  # "heat" | "cool" of the last setpoint write
    comfort_target_f: float | None  # what the room is supposed to be (the comfort band's target)
    commanded_f: float | None  # what the thermostat was last told (target + offset)
    offset_f: float | None  # signed offset the thermostat holds; None = unknown (a gate cleared it, not re-sent yet)
    gate_reason: str | None  # why GATED/FROZEN (see ``GATE_REASON_TEXT``)
    clamp_limit: ClampLimit | None  # which limit, when CLAMPED
    last_reason: str | None  # the engine's last stored decision reason (``RemoteOffsetDecision.reason``)
    remote_value_f: float | None  # the remote sensor's reading
    remote_age_s: float | None  # seconds since that sensor last reported
    cap_limit_f: float  # the +cap beyond the target (so the text can name it)
    note: str | None = None  # WAITING: "context_band"; CLEARING: "exit_grace" | "backing_off" (Issue #1194 c)


# Why the loop is gated (keys ``SetpointSteering._remote_offset_gate_and_reason`` returns) -> catalog key (Issue #1341).
GATE_REASON_KEYS: dict[str, str] = {
    "occupant_change": "status.remote_offset.gate_occupant_change",
    "override": "status.remote_offset.gate_override",
    "away": "status.remote_offset.gate_away",
    "door_window_pause": "status.remote_offset.gate_door_window_pause",
    "fan": "status.remote_offset.gate_fan",
    "window_open": "status.remote_offset.gate_window_open",
    "debounce": "status.remote_offset.gate_debounce",
    "fireplace": "status.remote_offset.gate_fireplace",  # Issue #1545: the fire hold
}

_CONTEXT_LABEL_KEYS: dict[str, str] = {
    REMOTE_CONTEXT_SLEEP: "status.remote_offset.label_bedroom",
    REMOTE_CONTEXT_MAIN: "status.remote_offset.label_main",  # Issue #1838: a remote main sensor steers all day
    REMOTE_CONTEXT_ROOMS: "status.remote_offset.label_rooms",  # Issue #1353 step 4: the rooms' group steers
}
# The band the context starts on (the WAITING text): the sleep window's is written by the bedtime routine.
_CONTEXT_BAND_KEYS: dict[str, str] = {REMOTE_CONTEXT_SLEEP: "status.remote_offset.band_bedtime"}

_ACTIVE_NOTE_KEYS: dict[str, str] = {
    "raised": "status.remote_offset.note_raising",
    "awaiting_startup": "status.remote_offset.note_awaiting_startup",
    "equipment_running": "status.remote_offset.note_equipment_running",
    "stepped_down": "status.remote_offset.note_stepped_down",
}


def context_label_msg(context: str | None) -> i18n.Msg:
    """The sensor's label as a message: "Bedroom" for the sleep sensor, "Room" for a remote main sensor, else
    "Remote sensor"."""
    return i18n.Msg(_CONTEXT_LABEL_KEYS.get(context or "", "status.remote_offset.label_remote"))


def context_label(context: str | None) -> str:
    return i18n.render_en(context_label_msg(context))


def _gap_msg(delta_f: float, unit: str) -> i18n.Msg:
    """A temperature gap as plain degrees, unsigned and without the unit letter: "4°", "2.2°" (Issue #1399).

    A gap is never written like a reading ("+4°F", "-2°C"): scale-only conversion, no -32 offset, no sign.
    """
    shown = round(convert_delta(abs(delta_f), unit), 1)
    if shown == int(shown):
        return i18n.Msg("status.remote_offset.gap_whole", n=int(shown))
    return i18n.Msg("status.remote_offset.gap_frac", n=shown)


def _delta_msg(delta_f: float, unit: str) -> i18n.Msg:
    """The offset as a gap from the room's target: "4° above the target" / "1° below the target"."""
    key = "status.remote_offset.delta_above" if delta_f >= 0 else "status.remote_offset.delta_below"
    return i18n.Msg(key, gap=_gap_msg(delta_f, unit))


def remote_offset_msg(st: RemoteOffsetState, unit: str) -> i18n.Msg | None:
    """The one occupant-facing sentence for the loop as a message, or None when there is nothing worth saying.

    English example: "Bedroom 66°F target - thermostat set 70°F (4° above the target, clamped at the 4° cap)". The
    comfort target is the room's target; the thermostat's number is only what the loop commands to get there. It is
    never a comfort-band change and never the #402 disagreement wording.
    """
    label = context_label_msg(st.context)
    if st.state is RemoteLoopState.INACTIVE:
        return None
    if st.state is RemoteLoopState.STALE:
        # Not "thermostat at the plain target": an owner may hold it, or the plain write may not have gone through.
        return i18n.Msg("status.remote_offset.stale", label=label)
    if st.state is RemoteLoopState.WAITING:
        band = i18n.Msg(_CONTEXT_BAND_KEYS.get(st.context or "", "status.remote_offset.band_own"))
        return i18n.Msg("status.remote_offset.waiting", label=label, band=band)
    if st.state is RemoteLoopState.CLEARING:
        why = i18n.Msg(
            "status.remote_offset.why_retrying" if st.note == "backing_off" else "status.remote_offset.why_clearing"
        )
        if st.commanded_f is None or st.offset_f is None or abs(st.offset_f) <= _EPS:
            return i18n.Msg("status.remote_offset.clearing", label=label, why=why)
        return i18n.Msg(
            "status.remote_offset.clearing_set",
            label=label,
            commanded=i18n.Temp(st.commanded_f, unit),
            delta=_delta_msg(st.offset_f, unit),
            why=why,
        )
    gate = st.gate_reason or ""
    reason: i18n.Msg | None = None
    if gate:
        reason = (
            i18n.Msg(GATE_REASON_KEYS[gate])
            if gate in GATE_REASON_KEYS
            else i18n.Msg("status.remote_offset.gate_other", reason=gate)
        )
    if st.state is RemoteLoopState.GATED:
        if reason is not None:
            return i18n.Msg("status.remote_offset.gated", label=label, reason=reason)
        return i18n.Msg("status.remote_offset.gated_plain", label=label)
    if st.comfort_target_f is None or st.commanded_f is None or st.offset_f is None:
        if st.state is RemoteLoopState.FROZEN and reason is not None:
            return i18n.Msg("status.remote_offset.held", label=label, reason=reason)
        return None
    if abs(st.offset_f) <= _EPS and st.state is not RemoteLoopState.CLAMPED:
        return None  # no offset in force and nothing blocked: the thermostat simply sits at the target
    amount = _delta_msg(st.offset_f, unit) if abs(st.offset_f) > _EPS else i18n.Msg("status.remote_offset.amount_none")
    if st.state is RemoteLoopState.FROZEN:
        note = (
            i18n.Msg("status.remote_offset.note_held_reason", reason=reason)
            if reason is not None
            else i18n.Msg("status.remote_offset.note_held")
        )
    elif st.state is RemoteLoopState.CLAMPED:
        if st.clamp_limit is ClampLimit.BAND_EDGE:
            note = i18n.Msg("status.remote_offset.note_clamped_band", edge="ceiling" if st.mode == "heat" else "floor")
        else:
            note = i18n.Msg("status.remote_offset.note_clamped_cap", gap=_gap_msg(st.cap_limit_f, unit))
    elif st.state is RemoteLoopState.ACTIVE:
        note = i18n.Msg(_ACTIVE_NOTE_KEYS.get(st.last_reason or "", "status.remote_offset.note_adjusting"))
    else:
        note = i18n.Msg("status.remote_offset.note_holding")
    return i18n.Msg(
        "status.remote_offset.main",
        label=label,
        target=i18n.Temp(st.comfort_target_f, unit),
        commanded=i18n.Temp(st.commanded_f, unit),
        amount=amount,
        note=note,
    )


def remote_offset_text(st: RemoteOffsetState, unit: str, lang: str | None = None) -> str | None:
    """The sentence of ``remote_offset_msg`` in ``lang`` (English by default: the AI context and diagnostics)."""
    msg = remote_offset_msg(st, unit)
    if msg is None:
        return None
    return i18n.render(msg, lang) if lang else i18n.render_en(msg)


def remote_offset_view(st: RemoteOffsetState, unit: str, lang: str | None = None) -> dict[str, Any]:
    """``RemoteOffsetState`` in the user's display unit, plus the sentence: the payload Status/AI/diagnostics share.

    ``lang`` (Issue #1341): the language of ``text`` and ``context_label`` (the status API passes the backend
    language); the default is English, which the AI context and the diagnostic footer read. ``text_msg`` and
    ``context_label_msg`` are the same wording as ``{key, params}`` wire messages for a viewer's own language.
    """
    offset = st.offset_f
    _label_msg = context_label_msg(st.context)
    _text_msg = remote_offset_msg(st, unit)
    return {
        "state": st.state.value,
        "detail": (st.clamp_limit.value if st.clamp_limit is not None else st.gate_reason or st.note),
        "context": st.context,
        "context_label": i18n.render(_label_msg, lang) if lang else i18n.render_en(_label_msg),
        "context_label_msg": _label_msg.to_wire(),
        "mode": st.mode,
        "comfort_target": display_temp(st.comfort_target_f, unit),
        "commanded": display_temp(st.commanded_f, unit),
        "offset_applied_f": None if offset is None else round(offset, 2),  # signed, internal degF
        "offset_applied": None if offset is None else display_delta(offset, unit, 2),  # signed, display unit
        "offset_active": offset is not None and abs(offset) > _EPS,
        # What the thermostat SHOULD read while an offset is held (the commanded value). The Status card compares the
        # thermostat with this instead of the band edge (#402), so a deliberate offset is never shown as a disagreement
        # but a thermostat that reports something else still is. None when no offset is held, and when CA no longer
        # intends one (gated / stale / inactive) even if the thermostat may still hold it: the band edge applies, so a
        # stranded offset shows as "(CA: X)" instead of being hidden.
        "expected_setpoint": (
            display_temp(st.commanded_f, unit)
            if st.state in _OFFSET_INTENDED and offset is not None and abs(offset) > _EPS
            else None
        ),
        "clamp_limit": st.clamp_limit.value if st.clamp_limit is not None else None,
        "gate_reason": st.gate_reason,
        "last_decision_reason": st.last_reason,
        "remote_reading": display_temp(st.remote_value_f, unit),
        "remote_reading_age_s": None if st.remote_age_s is None else round(st.remote_age_s),
        "unit": unit,
        "text": (None if _text_msg is None else i18n.render(_text_msg, lang) if lang else i18n.render_en(_text_msg)),
        "text_msg": _text_msg.to_wire() if _text_msg is not None else None,
    }


def overcool_msg(oc: dict[str, Any], unit: str, *, no_hvac_action: bool = False) -> i18n.Msg | None:
    """The humid-overcool Status sentence (Issue #1694), or None when it lowers nothing and needs no warning.

    ``oc`` is ``SetpointSteering.overcool_view()``. ``no_hvac_action``: the thermostat has never reported cooling
    (the coordinator's thermostat notice), so the option is on but can never act: a visible warning.
    """
    if not oc.get("enabled") and not oc.get("active"):
        return None
    if oc.get("active") and oc.get("comfort_target_f") is not None and oc.get("commanded_f") is not None:
        dp = oc.get("indoor_dew_point_f")
        params: dict[str, Any] = {
            "lowering": i18n.TempDelta(float(oc.get("lowering_f") or 0.0), unit),
            "target": i18n.Temp(float(oc["comfort_target_f"]), unit),
            "commanded": i18n.Temp(float(oc["commanded_f"]), unit),
        }
        if oc.get("phase") == "coasting":
            return i18n.Msg("status.overcool.holding", **params)
        if isinstance(dp, int | float) and not isinstance(dp, bool):
            return i18n.Msg("status.overcool.active", dew_point=i18n.Temp(float(dp), unit, 1), **params)
        return i18n.Msg("status.overcool.active_plain", **params)
    if no_hvac_action and oc.get("enabled"):
        return i18n.Msg("status.overcool.no_hvac_action")
    return None


def remote_offset_view_for(
    engine: Any, unit: str, lang: str | None = None, *, no_hvac_action: bool = False
) -> dict[str, Any] | None:
    """The view for an engine, or None when it has no remote sensor / is not an engine (tolerant of stubs).

    Issue #1694: humid overcool is the second command adjustment on the same setpoint path, so it is described in
    the same view (``overcool``; its sentence is ``text`` when the remote loop has none, and the thermostat is
    expected at the commanded value). Without an overcool in force or a warning the view is exactly as before.
    """
    getter = getattr(getattr(engine, "steering", None), "remote_offset_state", None)
    if not callable(getter):
        return None
    try:
        st = getter()
    except Exception:  # noqa: BLE001 - a status read must never break the endpoint
        return None
    view = remote_offset_view(st, unit, lang) if isinstance(st, RemoteOffsetState) else None
    oc_getter = getattr(getattr(engine, "steering", None), "overcool_view", None)
    try:
        oc = oc_getter() if callable(oc_getter) else None
    except Exception:  # noqa: BLE001 - a status read must never break the endpoint
        oc = None
    msg = overcool_msg(oc, unit, no_hvac_action=no_hvac_action) if isinstance(oc, dict) else None
    if msg is None or not isinstance(oc, dict):
        return view
    text = i18n.render(msg, lang) if lang else i18n.render_en(msg)
    active = bool(oc.get("active"))
    if view is None:
        view = {
            "state": "overcool",
            "detail": oc.get("phase"),
            "context": None,
            "mode": "cool" if active else None,
            "comfort_target": display_temp(oc.get("comfort_target_f"), unit),
            "commanded": display_temp(oc.get("commanded_f"), unit),
            "expected_setpoint": None,
            "unit": unit,
            "text": None,
            "text_msg": None,
        }
    if active:
        view["expected_setpoint"] = display_temp(oc.get("commanded_f"), unit)
    if view.get("text") is None:
        view["text"] = text
        view["text_msg"] = msg.to_wire()
    view["overcool"] = {
        "phase": oc.get("phase"),
        "active": active,
        "lowering": display_delta(float(oc.get("lowering_f") or 0.0), unit, 2),
        "lowering_f": oc.get("lowering_f"),
        "comfort_target": display_temp(oc.get("comfort_target_f"), unit),
        "commanded": display_temp(oc.get("commanded_f"), unit),
        "indoor_dew_point": display_temp(oc.get("indoor_dew_point_f"), unit),
        "warning": "no_hvac_action" if (no_hvac_action and not active) else None,
        "text": text,
        "text_msg": msg.to_wire(),
    }
    return view


def remote_offset_lines(view: dict[str, Any]) -> list[str]:
    """The view as indented ``key: value`` lines (AI context and the diagnostic footer share this)."""
    keys = (
        "state",
        "detail",
        "context",
        "mode",
        "comfort_target",
        "commanded",
        "offset_applied",
        "offset_applied_f",
        "expected_setpoint",
        "clamp_limit",
        "gate_reason",
        "last_decision_reason",
        "remote_reading",
        "remote_reading_age_s",
        "unit",
        "text",
    )
    return [f"    {k}: {view.get(k)!r}" for k in keys]


# --------------------------------------------------------------------------------------------------------------------
# Issue #1678: the loop as the comfort detectors see it.
# --------------------------------------------------------------------------------------------------------------------


class RemoteLoopComfortView(NamedTuple):
    """What the outer loop is doing right now, for the comfort detectors (Issue #1678). Internal degF; magnitudes >= 0.

    Built by ``SetpointSteering.remote_loop_comfort_view()`` only while a FRESH remote reading supplies the indoor
    value and the loop's gate is ``PROCEED`` -- a gated, frozen or stale loop has no view, so the plain
    thermostat-swing rule judges the room.
    """

    mode: str  # "heat" | "cool": the mode of the loop's target
    remote_value_f: float  # the remote reading the loop acts on
    swing_f: float  # the measured swing at the remote sensor (the loop's own trigger, ``remote_swing_f``)
    sensor_step_f: float  # the remote sensor's reading step (0.0 until three distinct readings were seen)
    offset_f: float  # magnitude the thermostat holds beyond the target (0.0 = none or unknown)
    cap_f: float  # the largest magnitude allowed for this target (+cap or the opposite band edge)
    seconds_since_raise: float | None  # since the loop's last raise that was really sent; None = no raise
    wait_s: float  # the startup wait after a raise
    equipment_active: bool  # the thermostat reports heating (heat) / cooling (cool)


def sensor_step_from_values(values: Any) -> float:
    """The reading step of a sensor from its distinct recent readings (degF), 0.0 when not yet known (Issue #1678).

    The smallest gap between neighbouring distinct readings (rounded to 0.01 F), bounded to
    ``[REMOTE_SENSOR_STEP_MIN_F, REMOTE_SENSOR_STEP_MAX_F]``. Needs three distinct readings; fewer prove nothing.
    A 0.1 C sensor shown in F gives 0.18; a whole-degree sensor 1.0.
    """
    vals = sorted({round(float(v), 2) for v in values or () if isinstance(v, (int, float)) and math.isfinite(v)})
    if len(vals) < 3:
        return 0.0
    step = min(b - a for a, b in zip(vals, vals[1:], strict=False))
    return round(min(max(step, REMOTE_SENSOR_STEP_MIN_F), REMOTE_SENSOR_STEP_MAX_F), 2)


def loop_tolerates_deviation(
    indoor_f: float,
    floor_f: float | None,
    ceiling_f: float | None,
    thermostat_mode: Any,
    view: RemoteLoopComfortView | None,
) -> bool:
    """True when an out-of-band remote reading is the outer loop's own cycle, not a comfort failure (Issue #1678).

    Occupant outcome: the loop deliberately lets the bedroom drift one measured swing past the band edge before it
    raises the thermostat, and its trigger reading is up to one sensor step further out; the room then stays there
    for the minutes the equipment needs. Neither is the system failing to hold the band. Heat (below the floor)
    shown; cool (above the ceiling) mirrors. ALL of:

    * a view exists (fresh remote reading, loop gate PROCEED), the detector's reading IS the loop's reading, the
      thermostat mode is the loop's mode (Off, the opposite mode, heat_cool/auto: not this rule);
    * the room is no more than ``COMFORT_SWING_TOLERANCE_MAX_F`` past the edge (owner cap, #1258);
    * and EITHER (a) within ``swing + one sensor step`` of the edge, OR (b) the loop is correcting: offset raised and
      below its cap, at most ``REMOTE_CORRECTION_TOLERANCE_MAX_S`` since the raise, and the equipment is running in
      the loop's direction or the raise is still inside the startup wait.

    Real failures stay visible: a loop at its cap, a gated or stale loop (no view), the thermostat Off or in the
    other mode, a furnace that never starts after the wait, or one that runs past the bound without recovering.
    """
    if view is None or view.mode not in ("heat", "cool"):
        return False
    if not isinstance(thermostat_mode, str) or thermostat_mode.lower() != view.mode:
        return False
    if abs(float(indoor_f) - float(view.remote_value_f)) > 0.01:
        return False
    if view.mode == "heat":
        if floor_f is None or indoor_f >= floor_f:
            return False
        gap = floor_f - indoor_f
    else:
        if ceiling_f is None or indoor_f <= ceiling_f:
            return False
        gap = indoor_f - ceiling_f
    if gap > COMFORT_SWING_TOLERANCE_MAX_F + _EPS:
        return False
    if gap <= max(0.0, view.swing_f) + max(0.0, view.sensor_step_f) + _EPS:
        return True
    raised = view.offset_f > _EPS
    at_cap = view.offset_f >= view.cap_f - _EPS
    since = view.seconds_since_raise
    if not raised or at_cap or since is None or not 0.0 <= since <= REMOTE_CORRECTION_TOLERANCE_MAX_S:
        return False
    return view.equipment_active or since <= view.wait_s
