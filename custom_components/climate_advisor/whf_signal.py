"""Whole-house fan recommended: Climate Advisor's own fan decision as a signal (Issue #1940).

Occupant view: ``binary_sensor.<zone>_whole_house_fan_recommended`` is on when Climate Advisor's own decision says the
whole-house fan should be running now to cool the house with outdoor air, whoever runs the fan: Climate Advisor, you,
or your own automation (for a fan Climate Advisor cannot switch, run it from this signal). It answers the same with the
Automation switch off. The ``reason`` attribute says why in a plain code; ``detail`` is the raw code of the rule that
decided; ``fan_running`` says whether the fan runs now.

What it leaves out, on purpose: who owns the fan (your fan override, the fan-off hold after you switch it off, the
settling time after a remote press), Climate Advisor's grace periods and the 5-minute fan command spacing. Those decide
who acts, not whether outdoor air would help. Fan Minimum Runtime runs are not part of it (they circulate air; they are
not cooling with outdoor air). It is re-read on every zone refresh and every 5 minutes, so it can lead or lag Climate
Advisor's own fan by up to one temperature tick, and it goes off up to 90 s before a session's confirmed exit stops
Climate Advisor's fan.

No rule is decided here. Every field of ``WhfSignalFacts`` is the answer of an existing function (the nat-vent FSM,
the economizer FSM, the fan stop check, the safety predicates; gathered by
``AutomationEngine.whole_house_fan_signal_facts``). ``decide_whf_signal`` only orders those answers and maps their
codes to a plain reason. Pure: no Home Assistant imports.
"""

from __future__ import annotations

from dataclasses import dataclass

from .bedtime_window_advice import VETO_BEDTIME_CLOSE_WINDOWS
from .economizer_fsm import EconomizerTransition
from .economizer_lifecycle import EconomizerLifecycleState
from .fan_thermostat_decision import FanThermostatOutcome
from .nat_vent_exit import NatVentExitReason
from .nat_vent_fsm import NatVentTransition
from .nat_vent_gate import (
    FLOOR_IMMINENT,
    FORECAST_PEAK_ABOVE_THRESHOLD,
    HUMID_AIR,
    NO_COOLING_DAY,
    OUTDOOR_AIR,
    RECENT_HEATING,
)
from .nat_vent_lifecycle import NatVentLifecycleState

WHF_RECOMMENDED_KEY = "whole_house_fan_recommended"

ATTR_REASON = "reason"
ATTR_DETAIL = "detail"
ATTR_FAN_RUNNING = "fan_running"

# Reasons (the ``reason`` attribute; translated in ``entity.binary_sensor.whole_house_fan_recommended``).
# On:
REASON_FREE_COOLING = "free_cooling"
REASON_SOFT_START = "soft_start"
REASON_WINDOW_COOLING = "window_cooling"
# Off:
REASON_FIREPLACE = "fireplace"
REASON_WINDOWS_CLOSED = "windows_closed"
REASON_WINDOW_SETTLING = "window_settling"
REASON_TEMPERATURE_UNKNOWN = "temperature_unknown"
REASON_OCCUPANT_THERMOSTAT = "occupant_thermostat"
REASON_OUTDOOR_AIR = "outdoor_air"
REASON_HUMID_AIR = "humid_air"
REASON_OUTDOOR_NOT_COOLER = "outdoor_not_cooler"
REASON_HOUSE_COOL_ENOUGH = "house_cool_enough"
REASON_TOO_WARM_FOR_FAN = "too_warm_for_fan"

REASONS: tuple[str, ...] = (
    REASON_FREE_COOLING,
    REASON_SOFT_START,
    REASON_WINDOW_COOLING,
    REASON_FIREPLACE,
    REASON_WINDOWS_CLOSED,
    REASON_WINDOW_SETTLING,
    REASON_TEMPERATURE_UNKNOWN,
    REASON_OCCUPANT_THERMOSTAT,
    REASON_OUTDOOR_AIR,
    REASON_HUMID_AIR,
    REASON_OUTDOOR_NOT_COOLER,
    REASON_HOUSE_COOL_ENOUGH,
    REASON_TOO_WARM_FOR_FAN,
)

# Detail codes this module adds (every other detail is the deciding function's own code).
DETAIL_REACTIVATION_LOCKOUT = "reactivation_lockout"
DETAIL_CYCLING_IDLE = "cycling_idle"

# The deciding functions' codes -> the plain reason. A test checks that every code those functions can emit is here.
# (``nat_vent_gate.NO_WORKING_FAN`` is not: it is given only for a disabled fan mode, and the signal exists only for
# the whole-house fan mode.)
DETAIL_TO_REASON: dict[str, str] = {
    # nat-vent start vetoes (nat_vent_gate, bedtime_window_advice)
    OUTDOOR_AIR: REASON_OUTDOOR_AIR,
    HUMID_AIR: REASON_HUMID_AIR,
    FORECAST_PEAK_ABOVE_THRESHOLD: REASON_OUTDOOR_NOT_COOLER,
    FLOOR_IMMINENT: REASON_HOUSE_COOL_ENOUGH,
    NO_COOLING_DAY: REASON_HOUSE_COOL_ENOUGH,
    RECENT_HEATING: REASON_HOUSE_COOL_ENOUGH,
    VETO_BEDTIME_CLOSE_WINDOWS: REASON_HOUSE_COOL_ENOUGH,
    # entry temperature gate (nat_vent_gate.explain_nat_vent_gate)
    "temperature_unavailable": REASON_TEMPERATURE_UNKNOWN,
    "outdoor_not_cooler_than_indoor": REASON_OUTDOOR_NOT_COOLER,
    "indoor_at_or_below_comfort_floor": REASON_HOUSE_COOL_ENOUGH,
    "outdoor_above_threshold": REASON_OUTDOOR_NOT_COOLER,
    "indoor_above_ceiling": REASON_TOO_WARM_FOR_FAN,
    # live session exit chain (nat_vent_exit.NatVentExitReason)
    NatVentExitReason.MANUAL_OVERRIDE_CONFLICT.value: REASON_OCCUPANT_THERMOSTAT,
    NatVentExitReason.COMFORT_FLOOR.value: REASON_HOUSE_COOL_ENOUGH,
    NatVentExitReason.AWAY_CEILING.value: REASON_TOO_WARM_FOR_FAN,
    NatVentExitReason.OUTDOOR_RISE.value: REASON_OUTDOOR_NOT_COOLER,
    NatVentExitReason.CEILING_THRESHOLD.value: REASON_TOO_WARM_FOR_FAN,
    # tick-level fan stop check (fan_thermostat_decision.FanThermostatOutcome)
    FanThermostatOutcome.STOP_MANUAL_OVERRIDE_CONFLICT.value: REASON_OCCUPANT_THERMOSTAT,
    FanThermostatOutcome.STOP_VIA_NAT_VENT_EXIT.value: REASON_OUTDOOR_NOT_COOLER,
    FanThermostatOutcome.STOP_DEACTIVATE.value: REASON_OUTDOOR_NOT_COOLER,
    FanThermostatOutcome.STOP_COOLED_TO_FLOOR.value: REASON_HOUSE_COOL_ENOUGH,
    # this module's own
    DETAIL_REACTIVATION_LOCKOUT: REASON_OUTDOOR_NOT_COOLER,
    DETAIL_CYCLING_IDLE: REASON_HOUSE_COOL_ENOUGH,
}

_NAT_VENT_ACTIVE = (NatVentLifecycleState.ACTIVE_FULL_GATE, NatVentLifecycleState.ACTIVE_SOFT_START)


@dataclass(frozen=True)
class WhfSignalFacts:
    """The answers the signal is made of, each from the existing function named.

    fireplace           -> ``_fireplace_lock`` (the fire refusal of ``fan_owner.fan_start_refusal``)
    windows_closed      -> ``whf_safety.start_blocked_by_sealed_house()`` or no monitored door/window open
    window_settling     -> ``natural_vent.no_live_open_sensor_for_start()`` (open only by a dark sensor or one inside
    its delay) indoor_known        -> not ``fan_limits.fan_start_blind()``
    occupant_thermostat -> the occupant's protected thermostat change (``_manual_override_active``)
    fan_running         -> Climate Advisor's fan or the fan read running (``whf_safety.physically_running()``)
    outdoor_air_blocked -> ``outdoor_air_blocked()`` (the user's "Outdoor air not suitable" entity, #1867)
    humid_blocks        -> ``humid_air_verdict().blocks`` (start-only, #1691)
    nat_vent_session    -> a nat-vent session is live (``nat_vent`` is then the session's own tick, else the start
                           question)
    nat_vent            -> ``nat_vent_fsm.transition`` result
    gate_failures       -> ``nat_vent_fsm.explain_entry_gate`` for the same inputs (start question only)
    economizer          -> ``economizer_fsm.transition`` result, None when it cannot be asked (no outdoor reading)
    economizer_session  -> an economizer session is live
    thermostat_check    -> ``decide_fan_thermostat_check`` (the tick-level fan stop check)
    """

    fireplace: bool
    windows_closed: bool
    window_settling: bool
    indoor_known: bool
    occupant_thermostat: bool
    fan_running: bool
    outdoor_air_blocked: bool
    humid_blocks: bool
    nat_vent_session: bool
    nat_vent: NatVentTransition
    gate_failures: tuple[str, ...]
    economizer: EconomizerTransition | None
    economizer_session: bool
    thermostat_check: FanThermostatOutcome


@dataclass(frozen=True)
class WhfSignal:
    """The signal: on/off, the plain reason, the deciding rule's raw code, and whether the fan runs now."""

    on: bool
    reason: str
    detail: str | None
    fan_running: bool

    def attributes(self) -> dict[str, object]:
        return {ATTR_REASON: self.reason, ATTR_DETAIL: self.detail, ATTR_FAN_RUNNING: self.fan_running}


def _off(facts: WhfSignalFacts, reason: str, detail: str | None = None) -> WhfSignal:
    return WhfSignal(on=False, reason=reason, detail=detail, fan_running=facts.fan_running)


def _off_by(facts: WhfSignalFacts, detail: str) -> WhfSignal:
    return _off(facts, DETAIL_TO_REASON.get(detail, REASON_HOUSE_COOL_ENOUGH), detail)


def _on(facts: WhfSignalFacts, reason: str) -> WhfSignal:
    return WhfSignal(on=True, reason=reason, detail=None, fan_running=facts.fan_running)


def _nat_vent_on_reason(state: NatVentLifecycleState) -> str:
    return REASON_SOFT_START if state is NatVentLifecycleState.ACTIVE_SOFT_START else REASON_FREE_COOLING


def _nat_vent_answer(facts: WhfSignalFacts) -> WhfSignal:
    """The nat-vent half: a live session's own tick, or the start question."""
    nv = facts.nat_vent
    if facts.nat_vent_session:
        if nv.to_state in _NAT_VENT_ACTIVE:
            if nv.fan_should_be_active is False:
                return _off(facts, REASON_HOUSE_COOL_ENOUGH, DETAIL_CYCLING_IDLE)
            # the cycling-on guard: humid air never stops a running fan (#1691, start-only)
            if facts.humid_blocks and not facts.fan_running:
                return _off(facts, REASON_HUMID_AIR, HUMID_AIR)
            return _on(facts, _nat_vent_on_reason(nv.to_state))
        if nv.to_state is NatVentLifecycleState.PAUSED_REACTIVATION_LOCKOUT:
            return _off(facts, REASON_OUTDOOR_NOT_COOLER, DETAIL_REACTIVATION_LOCKOUT)
        if nv.exit_reason is not None and nv.exit_reason is not NatVentExitReason.NONE:
            return _off_by(facts, nv.exit_reason.value)
        return _off(facts, REASON_HOUSE_COOL_ENOUGH)

    if facts.window_settling:
        return _off(facts, REASON_WINDOW_SETTLING)
    if nv.to_state is NatVentLifecycleState.PAUSED_REACTIVATION_LOCKOUT:
        return _off(facts, REASON_OUTDOOR_NOT_COOLER, DETAIL_REACTIVATION_LOCKOUT)
    if nv.veto is not None:
        return _off_by(facts, nv.veto.reason)
    if nv.to_state in _NAT_VENT_ACTIVE:
        if nv.fan_should_be_active is False:
            # the session would start idle (the same cycling answer the engine starts with)
            return _off(facts, REASON_HOUSE_COOL_ENOUGH, DETAIL_CYCLING_IDLE)
        return _on(facts, _nat_vent_on_reason(nv.to_state))
    if facts.gate_failures:
        return _off_by(facts, facts.gate_failures[0])
    # The full gate passed nothing and the soft start said no: outdoors is not yet cool enough.
    return _off(facts, REASON_OUTDOOR_NOT_COOLER)


def _economizer_on(facts: WhfSignalFacts) -> bool:
    """Window cooling (the economizer) would run the fan now."""
    eco = facts.economizer
    if eco is None or eco.deferred or eco.to_state is EconomizerLifecycleState.INACTIVE:
        return False
    # the economizer's start-only humid guard (#1691): a live session keeps its fan
    return not (facts.humid_blocks and not facts.economizer_session and not facts.fan_running)


def decide_whf_signal(facts: WhfSignalFacts) -> WhfSignal:
    """Order the existing answers into one signal (Issue #1940). Precedence:

    1. safety: a fire, every door/window closed, no indoor reading, the "Outdoor air not suitable" entity, the
       occupant's own thermostat change (heating or cooling never runs against the fan);
    2. the tick-level fan stop check (a running Climate Advisor fan would be stopped);
    3. nat-vent: a live session's own tick (exit chain, then cycling; humid air blocks only a fan not yet running),
       else the start question (window settling, lockout, start vetoes, idle start, the entry gate);
    4. window cooling (the economizer), when nat-vent gave no "on".
    """
    if facts.fireplace:
        return _off(facts, REASON_FIREPLACE)
    if facts.windows_closed:
        return _off(facts, REASON_WINDOWS_CLOSED)
    if not facts.indoor_known:
        return _off(facts, REASON_TEMPERATURE_UNKNOWN)
    if facts.outdoor_air_blocked:
        return _off(facts, REASON_OUTDOOR_AIR, OUTDOOR_AIR)
    if facts.occupant_thermostat:
        return _off(facts, REASON_OCCUPANT_THERMOSTAT)
    if facts.thermostat_check is not FanThermostatOutcome.KEEP:
        return _off_by(facts, facts.thermostat_check.value)

    answer = _nat_vent_answer(facts)
    if answer.on:
        return answer
    if _economizer_on(facts):
        return _on(facts, REASON_WINDOW_COOLING)
    return answer
