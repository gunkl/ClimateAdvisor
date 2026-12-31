"""Operation timeline (Issue #1230 R3a): one ordered plan of what CA will do and what the occupant should do.

Occupant view: today the plan is worked out separately by Next Action, Next Automation, the briefing, Status and the
chart, and they can disagree (#1276: heat on at the floor while the card said "open windows"). This module builds ONE
list of the next 24-48 h from one snapshot: what Climate Advisor will do and when (wake/sleep band, setback, pre-cool,
fan session), what the occupant should do and when (open or close the windows, shown 30 min ahead), and the predicted
temperature path under that plan. R3a only builds it, in shadow: nothing reads it for a decision or a display.

Pure and headless (no Home Assistant, no clock, no I/O): every input is in ``TimelineSnapshot``, so the coordinator, the
replay tool and the tests all run the same code. The only collaborators are the existing pure rules it must agree with:
``temperature.outdoor_direction_ok_for_thermostat`` (the live Next Action direction rule) and the band function the
caller injects (``select_comfort_band`` in production), so band maths exists once.

Parts:

* ``StepKind`` - the closed set of things CA does or asks the occupant to do (each documents the code path CA uses).
* ``SENTENCES`` - the one sentence table (plan section 9): every reason text is built from structured facts through it;
  a sentence whose facts are missing is dropped, never guessed.
* ``build_timeline`` - snapshot -> ``DetailedTimeline`` (steps, predicted path, predicted runs, window candidates).
* ``TimelineLatch`` - the per-day latch and the regeneration rules (``material_changes``).

Spec: docs/operation-timeline-spec.md.
"""

from __future__ import annotations

import bisect
import logging
import math
import string
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from enum import StrEnum
from typing import Any, Protocol, cast

from . import i18n, real_sun
from .awake_schedule import SleepPlan
from .const import (
    DEFAULT_NATURAL_VENT_DELTA,
    FAN_MODE_DISABLED,
    FORECAST_BLOCK_MIN_COVERAGE_H,
    NAT_VENT_HYSTERESIS_F,
    OCCUPANCY_AWAY,
    OCCUPANCY_VACATION,
    THERMAL_SOLAR_DAYTIME_END_H,
    THERMAL_SOLAR_DAYTIME_START_H,
    THERMAL_SWING_DEFAULT_F,
)
from .nat_vent_cycling import NatVentBand, nat_vent_band
from .nat_vent_gate import (
    NatVentGateInputs,
    NatVentStartVetoInputs,
    decide_nat_vent_gate,
    decide_nat_vent_start_veto,
    learned_vent_rate,
    resolve_vent_rate,
)
from .remote_offset import cap_f, max_magnitude_f
from .temperature import outdoor_direction_ok_for_thermostat
from .thermal_confidence import grade_hvac_confidence, grade_solar_confidence
from .thermal_lead_time import emitter_hold_state
from .zone_capability import ZoneService

_LOGGER = logging.getLogger(__name__)

TIMELINE_SCHEMA_VERSION = 1

# --- Tunables (documented in docs/operation-timeline-spec.md; every number here is a decision, not a fit) ----------
# Issue #1483: the plan PROMISES its first 48 h (the latch keeps those steps as first said, a material change
# regenerates) and looks further ahead as an outlook, as far as the forecast goes and at most a week; outlook steps
# are rebuilt every cycle from the newest forecast and never latched (``timeline_end``, ``_merge_latched``).
TIMELINE_HORIZON_HOURS = 48
TIMELINE_OUTLOOK_MAX_HOURS = 168
SIM_STEP_MINUTES = 15
# Bisection steps for the duty of a held step on a radiator / underfloor primary (Issue #1775, phase 4b).
EMITTER_DUTY_BISECT_ITERATIONS = 10
YOU_STEP_LEAD_MIN = 30  # DP-4: a "you" step is shown this long before it is due (push is optional and off by default)
DISCOMFORT_FH_PER_HVAC_H = 1.0  # DP-2: 1 F-hour outside the band (beyond the swing) weighs the same as 1 h of HVAC
WINDOW_MIN_HVAC_SAVED_MIN = 10.0  # plan section 6: a window period must save this much HVAC...
WINDOW_MIN_DISCOMFORT_SAVED_FH = 0.5  # ...or this much discomfort beyond the swing (and never cost net score)
FREE_COOL_MIN_DELTA_F = 2.0  # candidate: outdoor at least this much cooler than the (clamped) house
FREE_HEAT_MIN_DELTA_F = 1.5  # candidate: outdoor at least this much warmer than the house
FREE_HEAT_START_H, FREE_HEAT_END_H = 9, 17  # candidate: daytime only
WINDOW_MIN_OBSERVATIONS = 50  # window effect validated = k_vent_window learned from >= 50 ventilated observations
WINDOW_MIN_RATIO = 1.5  # ...and at least this many times the envelope rate (|k_vent_window| / |k_passive|)
WINDOW_MIN_SPAN_MIN = 30
# Issue #1734: a window period is judged (saved HVAC minutes, saved discomfort, net score; ``evaluate_windows``) over
# the steps up to ``window_judge_end``, not to the end of the forecast: ``max(now + WINDOW_JUDGE_MIN_HOURS, the period's
# close + WINDOW_JUDGE_AFTER_CLOSE_HOURS)``, never past the plan's end. Why: (1) the v4 model's hidden mass carries an
# opened window's effect for about 80-90 h, so judging to a week out scores the house's slow recovery from the window,
# not the window; (2) days 4-7 of a forecast are daily highs and lows that no model scores, so a decision resting on
# them flips with every forecast revision; (3) v4 is trained on rollouts of 12 h or less, so its far rollout is an
# extrapolation. 72 h keeps the whole 48 h promise plus a day of margin even for a window today; 24 h after the close
# gives a late (tomorrow evening) period a full day of consequence. The plan itself still runs to ``timeline_end``.
WINDOW_JUDGE_MIN_HOURS = 72
WINDOW_JUDGE_AFTER_CLOSE_HOURS = 24
WINDOW_END_MARGIN_F = 0.5  # close before the house gets within this of the edge it is drifting toward
RUN_CLUSTER_GAP_MIN = 45  # plan section 9: heat/AC runs less than this far apart are one sentence
RUN_MIN_MINUTES = 5
SUMMARY_MAX_RUNS = 6  # run sentences in the summary (all runs stay in ``runs``)
MATERIAL_BAND_SHIFT_F = 0.5  # a band edge moving this much is a setpoint/band change
MATERIAL_FORECAST_MEAN_F = 2.0  # N: mean |change| of the next 12 forecast hours since the plan was made...
MATERIAL_FORECAST_PEAK_F = 3.0  # ...or the next-24-h high or low moved by this much
FORECAST_MAX_AGE_H = 6.0  # plan section 9: hide forecast-derived sentences when the forecast is older than this

# Engine events that can change the plan: they mark the shadow stale so the next 5-minute tick re-evaluates it.
TIMELINE_TRIGGER_EVENTS = frozenset(
    {
        "override_confirmed",
        "override_adopted",
        "override_cleared",
        "grace_started",
        "grace_expired",
        "sensor_closed_resume",
        "dashboard_resume",
        "re_paused",
        "arrival_window_set",  # Issue #1981: a new estimate moves the planned times without a cycle
    }
)

CONFIDENCE_ORDER = {"low": 0, "medium": 1, "high": 2}


class Actor(StrEnum):
    CA = "ca"  # Climate Advisor performs it (a service call it actually makes)
    YOU = "you"  # the occupant must do it physically (windows only, today)


class StepKind(StrEnum):
    """Everything the timeline can say CA does or the occupant should do (contract: append-only, never renamed).

    Members R3a emits name the production path that performs them (``STEP_SOURCE``), so the enum cannot drift into
    planning an action CA never takes. Members in the frozen contract that R3a does NOT emit, and why:
    ``SETPOINT_CHANGE`` (every setpoint CA writes belongs to a named cause below: a causeless one would be invented),
    ``FAN_ON``/``FAN_OFF`` (the only planned fan runs are nat-vent sessions: ``NAT_VENT_*``), ``SETBACK_END`` and
    ``OCCUPANCY`` (arrivals and departures are unscheduled events: they regenerate the plan instead), and
    ``NIGHT_STRATEGY`` (R4). Appended by R3a: ``RESUME_SCHEDULE``. A predicted heat/AC run is not a step either: the
    thermostat starts it, CA only arms the band (see ``runs``).
    """

    MODE_CHANGE = "mode_change"  # thermostat hvac_mode change
    SETPOINT_CHANGE = "setpoint_change"
    FAN_ON = "fan_on"
    FAN_OFF = "fan_off"
    NAT_VENT_START = "nat_vent_start"
    NAT_VENT_STOP = "nat_vent_stop"
    PRECOOL_START = "precool_start"
    PREHEAT_START = "preheat_start"
    SETBACK_START = "setback_start"
    SETBACK_END = "setback_end"
    SLEEP_BAND = "sleep_band"
    WAKE_BAND = "wake_band"
    OCCUPANCY = "occupancy"
    WINDOWS_OPEN = "windows_open"
    WINDOWS_CLOSE = "windows_close"
    NIGHT_STRATEGY = "night_strategy"
    # --- appended by R3a ---
    RESUME_SCHEDULE = "resume_schedule"  # grace expiry: CA resumes the schedule after the occupant's change
    # --- appended by R3b (contract additive change): the two automation-executed actions Next Automation lists that
    # no earlier kind covers ---
    BRIEFING_SEND = "briefing_send"  # the scheduled daily briefing (a notify service call)
    CEILING_GUARD = "ceiling_guard"  # the ODE ceiling guard switches the AC on ahead of a predicted ceiling breach


STEP_SOURCE: dict[StepKind, str] = {
    StepKind.WAKE_BAND: "automation.handle_morning_wakeup",
    StepKind.SLEEP_BAND: "automation.handle_bedtime",
    StepKind.MODE_CHANGE: "automation.apply_classification",
    StepKind.SETBACK_START: "automation.handle_occupancy_away/vacation",
    StepKind.PRECOOL_START: "automation.handle_pre_cool/apply_tou_precondition",
    StepKind.PREHEAT_START: "automation.apply_tou_precondition",
    StepKind.NAT_VENT_START: "automation.check_natural_vent_conditions",
    StepKind.NAT_VENT_STOP: "automation.check_natural_vent_conditions",
    StepKind.RESUME_SCHEDULE: "automation._apply_current_scheduled_state",
    StepKind.SETPOINT_CHANGE: "automation.handle_occupancy_away/vacation (tou_expansion_f, Issue #899)",
    StepKind.BRIEFING_SEND: "coordinator._send_briefing",
    StepKind.CEILING_GUARD: "automation._apply_ode_ceiling_guard_decision",
    StepKind.WINDOWS_OPEN: "operation_timeline.evaluate_windows",
    StepKind.WINDOWS_CLOSE: "operation_timeline.evaluate_windows",
}
NOT_EMITTED_BY_R3A = frozenset(
    {
        StepKind.FAN_ON,
        StepKind.FAN_OFF,
        StepKind.SETBACK_END,
        StepKind.OCCUPANCY,
        StepKind.NIGHT_STRATEGY,
    }
)

_CA_KINDS = frozenset(k for k in StepKind if k not in (StepKind.WINDOWS_OPEN, StepKind.WINDOWS_CLOSE))


# ---------------------------------------------------------------------------
# Sentence table (plan section 9)
# ---------------------------------------------------------------------------


class MissingFact(KeyError):
    """A sentence was asked for without one of its facts: the caller drops the sentence instead of guessing."""


@dataclass(frozen=True)
class Sentence:
    """One generated sentence: its template, the facts it needs (name -> kind), and where it comes from."""

    key: str
    template: str
    facts: Mapping[str, str]  # name -> "time" | "temp" | "delta" | "text" | "int" | "minutes" | "hours"
    source: str  # which structured fact set feeds it
    rule: str  # the rule that decides it is said
    guard: str  # what stops it being wrong


def _s(key: str, template: str, facts: Mapping[str, str], source: str, rule: str, guard: str) -> tuple[str, Sentence]:
    return key, Sentence(key, template, facts, source, rule, guard)


SENTENCES: dict[str, Sentence] = dict(
    [
        _s(
            "wake_band.default",
            "{t}: CA switches to the daytime comfort band, {floor} to {ceiling}.",
            {"t": "time", "floor": "temp", "ceiling": "temp"},
            "band segment starting at wake_time (select_comfort_band, awake)",
            "one per wake_time in the horizon, occupancy home/guest",
            "band comes from the engine's own resolver, never recomputed here",
        ),
        _s(
            "wake_band.sensor_swap",
            "{t}: CA switches to the daytime comfort band, {floor} to {ceiling}, and reads the {sensor} again.",
            {"t": "time", "floor": "temp", "ceiling": "temp", "sensor": "text"},
            "band segment + sleep sensor configuration",
            "only when a sleep sensor is configured (the room being read changes)",
            "the sensor label comes from the same swap function as the Status card",
        ),
        _s(
            "sleep_band.default",
            "{t}: bedtime, CA switches to the sleep band, {floor} to {ceiling}.",
            {"t": "time", "floor": "temp", "ceiling": "temp"},
            "band segment starting at sleep_time (select_comfort_band, in_sleep_window)",
            "one per sleep_time in the horizon, occupancy home/guest",
            "raw configured sleep edges, exactly what handle_bedtime arms",
        ),
        _s(
            "sleep_band.sensor_swap",
            "{t}: bedtime, CA switches to the sleep band, {floor} to {ceiling}, and reads the {sensor} until {wake}.",
            {"t": "time", "floor": "temp", "ceiling": "temp", "sensor": "text", "wake": "time"},
            "band segment + sleep sensor configuration + next wake_time",
            "only when a sleep sensor is configured",
            "the sensor label comes from the same swap function as the Status card",
        ),
        _s(
            "mode_change",
            "{t}: the day plan changes from {old} to {new}.",
            {"t": "time", "old": "text", "new": "text"},
            "day modes (classification hvac_mode today, forecast high for later days)",
            "emitted where consecutive day modes differ",
            "today's mode is the live classification, later days are forecast-derived",
        ),
        _s(
            "occupancy_setback.away",
            "{t}: nobody is home, CA holds the away band, {floor} to {ceiling}, until someone is back.",
            {"t": "time", "floor": "temp", "ceiling": "temp"},
            "occupancy mode away + away band",
            "away applies to today only (as the chart's target band does)",
            "no return time is invented: arrival is an event, not a schedule",
        ),
        _s(
            "occupancy_setback.vacation",
            "{t}: vacation mode, CA holds the vacation band, {floor} to {ceiling}, until you return.",
            {"t": "time", "floor": "temp", "ceiling": "temp"},
            "occupancy mode vacation + vacation band",
            "vacation applies to every day of the horizon",
            "no return time is invented",
        ),
        _s(
            "pre_cool_start.weather",
            "{t}: CA pre-cools the house to {target} so tomorrow's heat starts from a cooler house.",
            {"t": "time", "target": "temp"},
            "coordinator pre-cool trigger and target (compute_pre_cool_target)",
            "only when the pre-cool trigger and target exist",
            "trigger sits inside the sleep window (Issue #1371)",
        ),
        _s(
            "pre_cool_start.tou",
            "{t}: CA pre-cools to {target} ahead of the high-cost period at {start}.",
            {"t": "time", "target": "temp", "start": "time"},
            "TOU phase resolution (precondition_start, target, schedule_start)",
            "only for a cool-mode TOU precondition in the future",
            "lead time is the scheduler's own, not recomputed",
        ),
        *(
            _s(
                f"pre_{mode}_start.early",
                f"{{t}}: CA starts {mode}ing early, to reach {{target}} by {{ready}}.",
                {"t": "time", "target": "temp", "ready": "time"},
                "early_start_live.EarlyStartLive.planned_steps",
                "only for a schedule with Start early on, while the start is ahead",
                "lead time is early_start's own, not recomputed",
            )
            for mode in ("cool", "heat")
        ),
        _s(
            "pre_heat_start.tou",
            "{t}: CA pre-heats to {target} ahead of the high-cost period at {start}.",
            {"t": "time", "target": "temp", "start": "time"},
            "TOU phase resolution (precondition_start, target, schedule_start)",
            "only for a heat-mode TOU precondition in the future",
            "lead time is the scheduler's own, not recomputed",
        ),
        _s(
            "natvent_start",
            "{t}: once a window is open, CA runs the {fan} to bring the cooler air in.",
            {"t": "time", "fan": "text"},
            "accepted window period + fan mode",
            "only with a fan configured; follows the occupant's windows_open step",
            "the fan only starts with a window open (check_natural_vent_conditions precondition)",
        ),
        _s(
            "natvent_stop",
            "{t}: CA stops the {fan} as the window period ends.",
            {"t": "time", "fan": "text"},
            "accepted window period + fan mode",
            "only with a fan configured; at the window period's end",
            "the exit is the engine's, this only names the time it is expected",
        ),
        _s(
            "resume_schedule",
            "{t}: your change ends and CA resumes the schedule ({floor} to {ceiling}).",
            {"t": "time", "floor": "temp", "ceiling": "temp"},
            "manual override / grace end time + band then in force",
            "only while an override or grace is active with a known end",
            "the end time is the engine's own grace_end_time",
        ),
        _s(
            "setpoint_change.tou_expansion_start",
            "{t}: high-cost period, CA widens the {occupancy} band to {edge} until {end}.",
            {"t": "time", "occupancy": "text", "edge": "temp", "end": "time"},
            "away/vacation TOU window (scheduler resolution) + the day's direction",
            "only while away or on vacation, with a future window and a non-zero expansion",
            "the widening is select_comfort_band(tou_expansion_f), the same call the engine makes at the window start",
        ),
        _s(
            "setpoint_change.arrival_start",
            "{t}: CA gets the house ready for an arrival from {ready} on, {floor} to {ceiling}.",
            {"t": "time", "ready": "time", "floor": "temp", "ceiling": "temp"},
            "arrival_window_live.ArrivalWindowLive.times + the band then",
            "only while nobody is home and an arrival window is set, while the start is ahead",
            "the start is early_start's own, not recomputed",
        ),
        _s(
            "setpoint_change.arrival_end",
            "{t}: if nobody has arrived, CA goes back to {floor} to {ceiling}.",
            {"t": "time", "floor": "temp", "ceiling": "temp"},
            "the arrival window's end plus the grace + the band then",
            "only while nobody is home and an arrival window is set",
            "the end is the window's own",
        ),
        _s(
            "setpoint_change.tou_expansion_end",
            "{t}: the high-cost period ends, CA returns to the {occupancy} band, {floor} to {ceiling}.",
            {"t": "time", "occupancy": "text", "floor": "temp", "ceiling": "temp"},
            "away/vacation TOU window end + the held band",
            "paired with the widening step",
            "the end is the schedule's own window end",
        ),
        _s(
            "setpoint_change.comfort_period_start",
            "{t}: comfort period {name} starts, CA keeps the house between {floor} and {ceiling}.",
            {"t": "time", "name": "text", "floor": "temp", "ceiling": "temp"},
            "the comfort periods drawn in a schedule helper (LivePeriods.windows) + the band then in force",
            "only at home or as a guest, awake",
            "the band is select_comfort_band(at), the same call the engine makes in the period (#2004)",
        ),
        _s(
            "setpoint_change.comfort_period_end",
            "{t}: comfort period {name} ends, CA goes back to {floor} to {ceiling}.",
            {"t": "time", "name": "text", "floor": "temp", "ceiling": "temp"},
            "the period's end + the band in force after it",
            "only at home or as a guest, awake, when no other period starts then",
            "the end is the schedule helper's own (#2004)",
        ),
        _s(
            "setpoint_change.tou_peak_heat_start",
            "{t}: high-cost period, CA lowers heating to {edge} until {end}.",
            {"t": "time", "edge": "temp", "end": "time"},
            "the schedule's 'during the period' choice (scheduler.peak_windows) + the band then in force",
            "only at home or as a guest, on a heating day, for a schedule set to Lower",
            "the lowered band is select_comfort_band(tou_peak), the same call the engine makes in the period (#1984)",
        ),
        _s(
            "setpoint_change.tou_peak_heat_end",
            "{t}: the high-cost period ends, CA sets heating back to {edge}.",
            {"t": "time", "edge": "temp"},
            "the period's end + the band in force after it",
            "paired with the period's start step",
            "the end is the schedule's own window end; the edge timer writes it on time (#1984)",
        ),
        _s(
            "setpoint_change.tou_peak_cool_start",
            "{t}: high-cost period, CA raises cooling to {edge} until {end}.",
            {"t": "time", "edge": "temp", "end": "time"},
            "the schedule's 'during the period' choice (scheduler.peak_windows) + the band then in force",
            "only at home or as a guest, on a cooling day, for a schedule set to Lower",
            "the lowered band is select_comfort_band(tou_peak), the same call the engine makes in the period (#1984)",
        ),
        _s(
            "setpoint_change.tou_peak_off_heat_start",
            "{t}: high-cost period, CA turns heating off down to {edge} until {end}.",
            {"t": "time", "edge": "temp", "end": "time"},
            "the schedule's 'during the period' choice (scheduler.peak_windows) + the band then in force",
            "at home or as a guest, on a heating day, for a schedule set to Off; {edge} = the lowest safe temperature",
            "the held band is select_comfort_band(tou_peak), the safety hold the engine arms in the period (#1984)",
        ),
        _s(
            "setpoint_change.tou_peak_off_cool_start",
            "{t}: high-cost period, CA turns cooling off up to {edge} until {end}.",
            {"t": "time", "edge": "temp", "end": "time"},
            "the schedule's 'during the period' choice (scheduler.peak_windows) + the band then in force",
            "at home or as a guest, on a cooling day, for a schedule set to Off; {edge} = the highest safe temperature",
            "the held band is select_comfort_band(tou_peak), the safety hold the engine arms in the period (#1984)",
        ),
        _s(
            "setpoint_change.tou_peak_cool_end",
            "{t}: the high-cost period ends, CA sets cooling back to {edge}.",
            {"t": "time", "edge": "temp"},
            "the period's end + the band in force after it",
            "paired with the period's start step",
            "the end is the schedule's own window end; the edge timer writes it on time (#1984)",
        ),
        _s(
            "briefing_send.default",
            "{t}: CA sends the daily briefing.",
            {"t": "time"},
            "configured briefing time",
            "one per briefing_time in the horizon",
            "the time is the scheduler's own (config briefing_time)",
        ),
        _s(
            "ceiling_guard.default",
            "{t}: CA switches the AC on to hold the {ceiling} ceiling.",
            {"t": "time", "ceiling": "temp"},
            "nat_vent_plan ceiling_breach_time + armed ceiling",
            "only on a windows day whose plan predicts a ceiling breach in the future",
            "the breach time is the plan's own; the switch is the ODE ceiling guard's mode write",
        ),
        _s(
            "natvent_start.predicted",
            "{t}: CA starts the {fan} (a window is open and outdoor air is cooler).",
            {"t": "time", "fan": "text"},
            "the engine's nat-vent start prediction (decide_nat_vent_gate on the forecast) + fan mode",
            "only with a fan configured and a window already open",
            "the start is the engine's own gate answer as of that hour, never promised without an open window",
        ),
        _s(
            "natvent_start.predicted_idle",
            "{t}: CA keeps window cooling ready and starts the {fan} when {room} reaches {on}.",
            {"t": "time", "fan": "text", "on": "temp", "room": "text"},
            "the engine's nat-vent start prediction in the sleep window, below the cycling on-point (Issue #1876)",
            "only with a fan configured, a window already open and a predicted start the engine would make idle",
            "the session starts with the fan off; the in-session cycling rule starts the fan at the on-point",
        ),
        _s(
            "windows_open.free_cooling",
            "{t}: open the windows. Outdoor is {delta} cooler than the house until about {end}.",
            {"t": "time", "delta": "delta", "end": "time"},
            "window candidate (free cooling) with simulated benefit",
            "house predicted above the ceiling, outdoor at least FREE_COOL_MIN_DELTA_F cooler, saves >= 10 min "
            "HVAC or >= 0.5 F-h",
            "direction rule is the live Next Action rule; window effect must be validated",
        ),
        _s(
            "windows_open.free_heating",
            "{t}: open the windows. Outdoor is {delta} warmer than the house until about {end}.",
            {"t": "time", "delta": "delta", "end": "time"},
            "window candidate (free heating) with simulated benefit",
            "daytime, outdoor at least FREE_HEAT_MIN_DELTA_F warmer, house in the lower half of the band, same "
            "benefit gate",
            "direction rule is the live Next Action rule; window effect must be validated",
        ),
        _s(
            "windows_open.planned",
            "{t}: open the windows. Outdoor air helps the house until about {end}.",
            {"t": "time", "end": "time"},
            "classification window span, re-checked by simulation",
            "the planned window period survives the direction rule, the benefit gate and the validation gate",
            "a period that fails any gate is not offered (the rejected candidate keeps the reason)",
        ),
        _s(
            "windows_close.outdoor_rise",
            "{t}: close the windows. Outdoor stops helping (it is warming past the house).",
            {"t": "time"},
            "window candidate end (direction flips)",
            "direction rule fails at this hour",
            "same direction rule as the open step",
        ),
        _s(
            "windows_close.comfort_edge",
            "{t}: close the windows before the house drifts below {edge}.",
            {"t": "time", "edge": "temp"},
            "window candidate end (simulated drift to the band edge)",
            "simulated house within 0.5 F of the edge it is drifting toward",
            "simulated with the learned window rate",
        ),
        _s(
            "windows_close.planned_end",
            "{t}: close the windows, the planned window period ends.",
            {"t": "time"},
            "classification window span end",
            "end of the accepted period",
            "the close time can only move earlier within a day (latch)",
        ),
        _s(
            "windows_close.bedtime",
            "{t}: bedtime, close the windows before you turn in.",
            {"t": "time"},
            "window candidate reaching the sleep window",
            "a window period is never carried into the sleep window (nobody is awake to close it)",
            "sleep window comes from the configured wake/sleep times",
        ),
        _s(
            "windows_close.horizon",
            "{t}: close the windows when you go to bed or leave.",
            {"t": "time"},
            "window candidate reaching the end of the horizon",
            "period still open at the horizon's end",
            "never promises a time beyond the forecast",
        ),
        _s(
            "summary.windows_closed",
            "Keep windows closed for the next {hours} h: no opening helps ({checked} checked).",
            {"hours": "int", "checked": "int"},
            "window candidates (all rejected or none found)",
            "no window period accepted",
            "numbers are the candidate count, not a prediction",
        ),
        _s(
            "summary.windows_open",
            "Windows help for {count} period(s) in the next {hours} h.",
            {"count": "int", "hours": "int"},
            "accepted window periods",
            "at least one window period accepted",
            "only accepted periods are counted",
        ),
        _s(
            "run.heat",
            "Heat runs about {minutes} min between {start} and {end} to hold {edge}.",
            {"minutes": "minutes", "start": "time", "end": "time", "edge": "temp"},
            "predicted runs (simulated under the plan)",
            "runs < 45 min apart are one run; rounded to 5 min; model confidence >= medium",
            "dropped when the HVAC rate is not graded medium or better",
        ),
        _s(
            "run.cool",
            "AC runs about {minutes} min between {start} and {end} to hold {edge}.",
            {"minutes": "minutes", "start": "time", "end": "time", "edge": "temp"},
            "predicted runs (simulated under the plan)",
            "runs < 45 min apart are one run; rounded to 5 min; model confidence >= medium",
            "dropped when the HVAC rate is not graded medium or better",
        ),
        _s(
            "peak.warmest",
            "Warmest point: about {temp} at {t}.",
            {"temp": "temp", "t": "time"},
            "predicted path (v3; v4 stays in shadow until its backtest passes)",
            "daytime maximum of the predicted path, rounded to 0.5",
            "hidden when the forecast is older than 6 h",
        ),
        _s(
            "held.suffix",
            "{base} It applies when CA resumes the schedule at {until}.",
            {"base": "text", "until": "time"},
            "manual override / grace end time",
            "step falls inside an active override or grace",
            "the end time is the engine's own",
        ),
        _s(
            "held.direction_veto.heat",
            "Keep windows closed to hold heat — outdoor ({outdoor}) would cool the house below its {floor} floor.",
            {"outdoor": "temp", "floor": "temp"},
            "live outdoor/indoor readings + the band the thermostat is armed with (R3b surface layer)",
            "a window period is running, the windows are shut, and the live direction rule vetoes opening them "
            "with outdoor cooler than indoor",
            "applied by timeline_surfaces.apply_direction_veto on every read; never stored in the latched plan",
        ),
        _s(
            "held.direction_veto.warm",
            "Keep windows closed for now — outdoor ({outdoor}) isn't cooler than indoor ({indoor}) yet.",
            {"outdoor": "temp", "indoor": "temp"},
            "live outdoor/indoor readings (R3b surface layer)",
            "a window period is running, the windows are shut, and the live direction rule vetoes opening them "
            "with outdoor not cooler than indoor",
            "applied by timeline_surfaces.apply_direction_veto on every read; never stored in the latched plan",
        ),
        _s(
            "held.direction_veto.humid",
            "Keep windows closed for now — it's humid outside (dew point {dew_point}).",
            {"dew_point": "temp"},
            "the humid-air guard's verdict on the live dew points (Issue #1692, R3b surface layer)",
            "a window period is running, the windows are shut, and the outdoor air is too humid to bring in "
            "(dew point at or above the ceiling, or wetter than the house)",
            "applied by timeline_surfaces.apply_direction_veto on every read; never stored in the latched plan",
        ),
        _s(
            "held.direction_veto.outdoor_air",
            "Keep windows closed for now — the outdoor air isn't suitable right now.",
            {},
            'the zone\'s "Outdoor air not suitable" entity (Issue #1867, R3b surface layer)',
            "a window period is running, the windows are shut, and the user's entity says the outdoor air is not "
            "suitable (poor air quality, pollen, smoke)",
            "applied by timeline_surfaces.apply_direction_veto on every read; never stored in the latched plan",
        ),
        _s(
            "held.pause",
            "{base} It applies when the door or window closes.",
            {"base": "text"},
            "door/window pause state",
            "step falls while the engine is paused by a door or window",
            "pause clears when the sensor closes",
        ),
    ]
)

# Kinds -> sentence key prefixes that must exist (the coverage test walks this).
STEP_SENTENCE_PREFIX: dict[StepKind, str] = {
    **{k: k.value for k in StepKind if k not in NOT_EMITTED_BY_R3A},
    StepKind.SETBACK_START: "occupancy_setback",
    StepKind.PRECOOL_START: "pre_cool_start",
    StepKind.PREHEAT_START: "pre_heat_start",
    StepKind.NAT_VENT_START: "natvent_start",
    StepKind.NAT_VENT_STOP: "natvent_stop",
    StepKind.BRIEFING_SEND: "briefing_send",
    StepKind.CEILING_GUARD: "ceiling_guard",
    StepKind.SETPOINT_CHANGE: "setpoint_change",
}


# Issue #1341: every table sentence is a catalog message (``timeline.step.<sentence key>``); the sentence's English
# text is derived from that message, never written twice. ``SENTENCES`` keeps each template as the documented English
# source (and for the night strategy's registered sentences, which L6 renders itself); a test pins the catalog to it.
STEP_MSG_PREFIX = "timeline.step."
STEP_SHORT_PREFIX = "timeline.step_short."
HELD_SUFFIX_KEY = "timeline.step.held.suffix"
HELD_PAUSE_KEY = "timeline.step.held.pause"
# The table sentences that open with their own time ("{t}: ..."): each has a plan-list row wording (``step_short``).
STEP_SHORT_KEYS = frozenset(k for k, sent in SENTENCES.items() if sent.template.startswith("{t}"))

_WEEKDAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
# Snapshot words (the coordinator hands English labels) and the catalog word each one is shown as.
_TEXT_CODES: dict[str, dict[str, str]] = {
    "fan": {"whole-house fan": "timeline.fan.whole_house_fan", "HVAC fan": "timeline.fan.hvac_fan"},
    "sensor": {"bedroom sensor": "timeline.sensor.bedroom", "thermostat": "timeline.sensor.thermostat"},
    "old": {m: f"timeline.mode.{m}" for m in ("heat", "cool", "off")},
    "new": {m: f"timeline.mode.{m}" for m in ("heat", "cool", "off")},
    "occupancy": {"away": "timeline.occupancy.away", "vacation": "timeline.occupancy.vacation"},
    # Issue #1876 A-F6: the room a night start reads (the bedroom with a sleep sensor configured, else the house)
    "room": {"the bedroom": "timeline.room.bedroom", "the house": "timeline.room.house"},
}


def render_msg(msg: i18n.Msg | str, lang: str = "en") -> str:
    """``msg`` in ``lang``. The catalogs are loaded once at the entry point (setup, or ``i18n.ensure_catalogs()``
    for a headless caller); with them missing the render falls back and never raises."""
    return i18n.render(msg, lang)


def _en(msg: i18n.Msg) -> str:
    """The English text of a message (the stored step text, logs)."""
    return render_msg(msg, i18n.DEFAULT_LANGUAGE)


def when(dt: datetime, ref: datetime | None = None) -> i18n.Time | i18n.Msg:
    """A step's time as a message parameter: the clock time, with the weekday when it is not the reference day.

    With ``ref`` (the plan's local now) ``dt`` is shown on ref's clock, whatever zone it is stored in (Issue #1970: the
    weather pre-cool trigger is UTC); without it ``dt`` must already be local. English: ``7:30 PM`` / ``Thu 6:30 AM``.
    """
    if ref is not None and ref.tzinfo is not None and dt.tzinfo is not None:
        dt = dt.astimezone(ref.tzinfo)
    if ref is not None and dt.date() != ref.date():
        return i18n.Msg(
            "timeline.when.other_day",
            weekday=i18n.Code(f"timeline.weekday.{_WEEKDAYS[dt.weekday()]}"),
            t=i18n.Time(dt),
        )
    return i18n.Time(dt)


def _fmt_time(dt: datetime, ref: datetime | None = None) -> str:
    """English "7:30 PM", with the weekday when it is not the reference day ("Thu 6:30 AM")."""
    return _en(i18n.Msg("timeline.when.at", t=when(dt, ref)))


def _fmt_minutes_value(m: float) -> int:
    return max(RUN_MIN_MINUTES, int(round(m / 5.0) * 5))


def _as_int(value: Any) -> int:
    if isinstance(value, str):
        digits = "".join(ch for ch in value if ch.isdigit())
        return int(digits) if digits else 0
    return int(value)


def _fact_param(name: str, kind: str, value: Any, unit: str, ref: datetime | None) -> Any:
    """One sentence fact as a typed message parameter (never a pre-formatted string)."""
    if kind == "time":
        return when(value, ref)
    if kind == "temp":
        return i18n.Temp(round(float(value) * 2) / 2 if name == "temp" else float(value), unit)
    if kind == "delta":
        return i18n.TempDelta(float(value), unit)
    if kind == "minutes":
        return _fmt_minutes_value(float(value))
    if kind == "int":
        return _as_int(value)
    if isinstance(value, i18n.Msg):
        return value
    codes = _TEXT_CODES.get(name)
    if codes is not None and str(value) in codes:
        return i18n.Code(codes[str(value)])
    return str(value)


def sentence_msg(key: str, unit: str = "fahrenheit", *, ref: datetime | None = None, **facts: Any) -> i18n.Msg:
    """One table sentence as a catalog message. Raises ``MissingFact`` when a declared fact is absent or None."""
    sentence = SENTENCES[key]
    params: dict[str, Any] = {}
    for name, kind in sentence.facts.items():
        value = facts.get(name)
        if value is None:
            raise MissingFact(f"{key}: {name}")
        params[name] = _fact_param(name, kind, value, unit, ref)
    return i18n.Msg(STEP_MSG_PREFIX + key, **params)


# Sentences another module registered here (the night strategy renders them itself, area ``night``): they are table
# entries, not ``timeline`` catalog messages.
_REGISTERED_KEYS: set[str] = set()


def _say_registered(key: str, unit: str, ref: datetime | None, facts: Mapping[str, Any]) -> str:
    """A registered (night) sentence in English from its template, exactly as the table always rendered it."""
    from .temperature import format_temp, format_temp_delta  # noqa: PLC0415

    sentence = SENTENCES[key]
    rendered: dict[str, str] = {}
    for name, kind in sentence.facts.items():
        value = facts.get(name)
        if value is None:
            raise MissingFact(f"{key}: {name}")
        if kind == "time":
            rendered[name] = _fmt_time(value, ref)
        elif kind == "temp":
            rendered[name] = format_temp(round(float(value) * 2) / 2 if name == "temp" else float(value), unit)
        elif kind == "delta":
            rendered[name] = format_temp_delta(float(value), unit)
        elif kind == "minutes":
            rendered[name] = str(_fmt_minutes_value(float(value)))
        else:
            rendered[name] = str(value)
    return sentence.template.format(**rendered)


def say(key: str, unit: str = "fahrenheit", *, ref: datetime | None = None, **facts: Any) -> str:
    """Render one table sentence in English (the stored text). Raises ``MissingFact`` when a fact is absent."""
    if key in _REGISTERED_KEYS:
        return _say_registered(key, unit, ref, facts)
    return _en(sentence_msg(key, unit, ref=ref, **facts))


def short_msg(msg: i18n.Msg) -> i18n.Msg:
    """The plan-list row wording of a step message: no leading time, no "CA" beside the CA badge, capitalised.

    A held wrapper keeps its own sentence and shortens the step it wraps. A message without a row wording (a summary,
    a veto, a night sentence that has none) is its own row wording."""
    if msg.key in (HELD_SUFFIX_KEY, HELD_PAUSE_KEY):
        base = msg.params.get("base")
        return i18n.Msg(msg.key, **{**msg.params, "base": short_msg(base)}) if isinstance(base, i18n.Msg) else msg
    if msg.key.startswith(STEP_MSG_PREFIX):
        if msg.key[len(STEP_MSG_PREFIX) :] in STEP_SHORT_KEYS:
            return i18n.Msg(STEP_SHORT_PREFIX + msg.key[len(STEP_MSG_PREFIX) :], **msg.params)
        return msg
    short_key = msg.key + "_short"  # another area's sentence (the night strategy) may ship a row wording beside it
    return i18n.Msg(short_key, **msg.params) if i18n.get_message(short_key, i18n.DEFAULT_LANGUAGE) else msg


def step_text(step: TimelineStep, lang: str = "en") -> str:
    """A step's sentence in ``lang`` (its stored English when the step carries no message, e.g. an older replay)."""
    return render_msg(step.msg, lang) if step.msg is not None else step.text


def step_short_text(step: TimelineStep, lang: str = "en") -> str:
    """The step's plan-list row wording in ``lang``."""
    if step.msg is not None:
        return render_msg(short_msg(step.msg), lang)
    from .timeline_surfaces import plan_list_text  # noqa: PLC0415 - surfaces import this module

    return plan_list_text(step.text, step.actor.value)


def format_temp_delta_text(delta_f: float, unit: str) -> str:
    """A temperature difference as text in the user's unit (scale only, no offset). Folded into
    ``temperature.format_temp_delta`` (Issue #1341, D5); kept as the one-line English wrapper."""
    from .temperature import format_temp_delta  # noqa: PLC0415

    return format_temp_delta(float(delta_f), unit)


def template_fields(template: str) -> set[str]:
    return {f for _, f, _, _ in string.Formatter().parse(template) if f}


# ---------------------------------------------------------------------------
# Input: the snapshot
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BandSpec:
    """The band the thermostat is armed with at an instant (a ``select_comfort_band`` result, flattened)."""

    floor: float
    ceiling: float
    active: str = "floor"  # "floor" | "ceiling": the day's dominant edge
    context: str = "comfort"  # comfort | prefer_savings | sleep | away | vacation | tou_expansion


class BandLike(Protocol):
    """What the timeline reads of a band: ``BandSpec`` or the engine's ``ComfortBand`` (same four fields)."""

    @property
    def floor(self) -> float: ...

    @property
    def ceiling(self) -> float: ...

    @property
    def active(self) -> str: ...

    @property
    def context(self) -> str: ...


BandFn = Callable[[datetime, str], BandLike]  # (instant, occupancy_mode) -> band; the engine's own resolver


@dataclass
class TimelineSnapshot:
    """Everything the timeline needs, as plain data. Temperatures are internal degrees F."""

    now: datetime
    unit: str = "fahrenheit"
    zone: str = ""  # config entry id
    # configuration
    wake_time: time | None = None
    sleep_time: time | None = None
    sleep_plan: SleepPlan | None = None  # Issue #2008: with an awake schedule, each date's own times (else None)
    fan_mode: str = "disabled"  # whole_house_fan | hvac_fan | disabled (never "both": Issue #1175)
    # Issue #1505: the nat-vent gate's settings, so the plan simulation runs the fan in a window hour exactly when the
    # live gate would (``decide_nat_vent_gate``); None = the segment's ceiling stands in for the comfort ceiling.
    comfort_cool: float | None = None
    # Issue #2004: the comfort ceiling in force at an instant (a comfort period's while it applies), which the live fan
    # reads; None = ``comfort_cool`` at every hour.
    comfort_cool_at: Callable[[datetime], float] | None = None
    nat_vent_delta: float = DEFAULT_NATURAL_VENT_DELTA
    nat_vent_hysteresis_f: float = NAT_VENT_HYSTERESIS_F
    aggressive_savings: bool = False
    # Issue #1505: the primary engine's own house model (``prediction_engines.HouseStepper``) when it has one and a
    # usable fit; the plan simulation then steps it (mass, windows, fan) instead of the single-node rate ODE.
    house_stepper: Any = None
    sleep_sensor_label: str | None = None  # e.g. "bedroom sensor"; None = no sleep sensor configured
    # Issue #1553: the thermostat's room minus the sleep sensor, now (internal F; None = no sleep sensor or a reading
    # missing). In the sleep window the house holds the BEDROOM at the band through the remote-sensor outer loop
    # (#1194), which moves the thermostat's setpoint by about this much; the plan simulates the thermostat's room.
    sleep_gap_f: float | None = None
    primary_sensor_label: str = "thermostat"
    can_heat: bool = True
    can_cool: bool = True
    # Issue #1544: families the zone does not serve (can_* False) but runs RIGHT NOW because a policy lock stepped
    # aside for the safety release. Only the plan's current hour simulates them; later hours stay unserved.
    released_now: tuple[str, ...] = ()
    # plan
    band_at: BandFn | None = None
    occupancy_mode: str = "home"
    day_modes: Mapping[date, str] = field(default_factory=dict)  # date -> heat | cool | off
    day_type: str = ""
    windows_recommended: bool = False
    window_open_time: time | None = None
    window_close_time: time | None = None  # classifier's static close (the plan's cutoff, if any, overrides it)
    nat_vent_cutoff: datetime | None = None  # nat_vent_plan: ODE-adjusted close for today
    evening_open_time: datetime | None = None  # R3b: nat_vent_plan's forecast-derived reopening (warm/mild/hot evening)
    opportunity_spans: Sequence[tuple[time, time]] = ()  # hot-day morning/evening window opportunities
    pre_cool_trigger: datetime | None = None
    pre_cool_target: float | None = None
    tou_precondition_start: datetime | None = None
    tou_schedule_start: datetime | None = None
    tou_target: float | None = None
    tou_mode: str | None = None
    briefing_time: time | None = None  # R3b: the scheduled daily briefing
    # R3b: the away/vacation TOU window (Issue #899): CA widens the held band by ``expansion`` on the day's side for the
    # window and returns to it after. The only setpoint change that has no step of its own kind: a named cause.
    tou_av_start: datetime | None = None
    tou_av_end: datetime | None = None
    tou_av_expansion_f: float | None = None
    # The engine's own (floor, ceiling) at the window's start: widened, then held (Off) and bounded by the safe
    # temperatures. None: the setback plus the expansion.
    tou_av_band: tuple[float, float] | None = None
    # Issue #1984 (part B): the "Lower" high-cost periods ahead, as (start, end). The band during them comes from
    # ``band_at`` (the engine's resolver reads the period); these only cut the segments and name the steps.
    tou_peaks: Sequence[tuple[datetime, datetime]] = ()
    # Issue #2004: the comfort periods ahead, as (start, end, name). Their band comes from ``band_at`` too.
    comfort_periods: Sequence[tuple[datetime, datetime, str]] = ()
    # Issues #2004 / #2008: the planned early starts, as (start, ready by, mode, temperature); their band: ``band_at``.
    early_starts: Sequence[tuple[datetime, datetime, str, float]] = ()
    # Issue #1981: (starts getting ready, window opens, back to Away) of an arrival window; its band: ``band_at``.
    arrival: tuple[datetime, datetime, datetime] | None = None
    ceiling_breach: datetime | None = (
        None  # R3b: nat_vent_plan ceiling_breach_time (AC switches on to hold the ceiling)
    )
    nat_vent_predicted_start: datetime | None = None  # R3b: the engine's own nat-vent start prediction (Issue #528)
    # Issue #1876: the cycling on-point (internal F) when that predicted start would begin idle (a night start below the
    # on-point: the session starts with the fan off); None when the fan would start with it.
    nat_vent_predicted_fan_starts_at: float | None = None
    # Issue #1876 A-F6: the room the night start reads ("bedroom" with a sleep sensor configured, else "house").
    sleep_room: str = "bedroom"
    # R3b: the classification facts per local day (today, tomorrow), the one place the Analysis "Tomorrow (plan)" column
    # and the window plan for tomorrow come from. Each: date, day_type, hvac_mode, trend_direction, windows_recommended,
    # window_open_time, window_close_time, pre_condition, expected_high, expected_low (internal degrees F).
    plan_days: Sequence[Mapping[str, Any]] = ()
    # Issue #1483: the last REAL hourly forecast hour; ``hourly`` may run on past it with the hours built from the daily
    # highs and lows (the outlook). None: every hour of ``hourly`` is real.
    hourly_until: datetime | None = None
    # readings
    indoor: float | None = None  # what CA reads now (sleep sensor while asleep)
    indoor_primary: float | None = None  # the thermostat's own room; the simulation seed
    outdoor: float | None = None
    thermostat_mode: str | None = None
    windows_physically_open: bool = False
    # forecast and predictions
    hourly: Sequence[tuple[datetime, float]] = ()  # raw service forecast, local-aware
    forecast_age_h: float | None = None
    thermal_model: Mapping[str, Any] | None = None  # v3 thermal_model_cache
    v3_path: Sequence[tuple[datetime, float]] = ()  # the authoritative predicted path until R6
    selected_path: Sequence[
        tuple[datetime, float]
    ] = ()  # the user-selected display model's path (not v3); DISPLAY only
    selected_path_model: str = "v3"
    sensor_paths: Mapping[str, Sequence[tuple[datetime, float]]] = field(default_factory=dict)
    sensor_path_model: str = "v3"  # label the caller gives the engine behind ``sensor_paths``
    path_fn: Callable[[Sequence[tuple[datetime, datetime]]], Sequence[tuple[datetime, float]] | None] | None = None
    # engine armed state
    automation_enabled: bool = True
    manual_override_active: bool = False
    grace_active: bool = False
    grace_end: datetime | None = None
    paused_by_door: bool = False
    nat_vent_active: bool = False
    # Issue #1692 (REVIEW-W2A-C N2): the live humid-air verdict blocks fan starts and window advice. No new nat-vent
    # session is promised (no CA fan-start step for a window period); a running session's stop step is kept (D4).
    humid_air_blocks: bool = False


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def _jsonable(value: Any) -> Any:
    """Facts hold datetimes and numbers; the debug payload wants plain JSON."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, time):
        return value.isoformat()
    if isinstance(value, float):
        return round(value, 2)
    return value


@dataclass(frozen=True)
class TimelineStep:
    """One step, exactly the frozen contract (docs/operation-timeline-spec.md); extras live in ``meta``."""

    ts: datetime  # aware, local tz of the zone
    actor: Actor
    kind: StepKind
    text: str  # one sentence from the table
    reason: str  # the sentence-table rule id, e.g. "sleep_band.default"
    target_f: float | None = None  # setpoint or temperature the step aims for (internal F)
    mode: str | None = None  # hvac mode after the step, when relevant
    confidence: str = "ok"  # "ok" | "low"
    lead_minutes: int = 0  # YOU steps: how far ahead to show them (DP-4: 30)
    source: str = ""
    meta: Mapping[str, Any] = field(default_factory=dict)  # id, grade (low|medium|high), status, after, facts
    # Issue #1341: the sentence as a catalog message (``text`` is its English); None for a step built before it existed
    msg: i18n.Msg | None = None

    @property
    def id(self) -> str:
        return str(self.meta.get("id", ""))

    @property
    def status(self) -> str:
        return str(self.meta.get("status", "planned"))

    @property
    def after(self) -> str | None:
        return self.meta.get("after")

    @property
    def facts(self) -> Mapping[str, Any]:
        return cast("Mapping[str, Any]", self.meta.get("facts", {}))

    @property
    def grade(self) -> str:
        return str(self.meta.get("grade", "medium"))

    @property
    def show_from(self) -> datetime:
        """When the step becomes visible: YOU steps ``lead_minutes`` ahead, CA steps immediately (their own time)."""
        return self.ts - timedelta(minutes=self.lead_minutes)


@dataclass(frozen=True)
class PathPoint:
    ts: datetime
    temp_f: float  # predicted indoor under the plan
    sensor: str = "_ca"  # "_ca" or an entity id
    model: str = "v3"  # the engine that produced it


@dataclass(frozen=True)
class Timeline:
    """The frozen contract (``to_dict``/``from_dict`` below). ``DetailedTimeline`` adds the builder's working data."""

    schema_version: int
    zone: str
    generated_at: datetime
    day: date
    horizon_end: datetime
    steps: tuple[TimelineStep, ...]  # sorted by ts
    path: tuple[PathPoint, ...]  # sorted by (sensor, ts)
    latched: bool
    regen_reason: str | None

    def first_user_step(self, after: datetime | None = None) -> TimelineStep | None:
        """The earliest occupant step not yet past (#1276 invariant: Next Action equals this)."""
        for step in self.steps:
            if step.actor == Actor.YOU and (after is None or step.ts >= after):
                return step
        return None


@dataclass(frozen=True)
class WindowCandidate:
    kind: str  # planned | free_cooling | free_heating
    start: datetime
    end: datetime
    accepted: bool
    reason: str  # accepted | no_benefit | direction | unvalidated | no_model | overlaps | too_short
    hvac_saved_min: float | None
    discomfort_saved_fh: float | None
    outdoor_delta_f: float | None  # largest |outdoor - house| in the period
    end_reason: str  # outdoor_rise | comfort_edge | planned_end | bedtime | horizon
    confidence: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "accepted": self.accepted,
            "reason": self.reason,
            "hvac_saved_min": None if self.hvac_saved_min is None else round(self.hvac_saved_min, 1),
            "discomfort_saved_fh": None if self.discomfort_saved_fh is None else round(self.discomfort_saved_fh, 2),
            "outdoor_delta_f": None if self.outdoor_delta_f is None else round(self.outdoor_delta_f, 1),
            "end_reason": self.end_reason,
            "confidence": self.confidence,
        }


@dataclass(frozen=True)
class PredictedRun:
    mode: str  # heat | cool
    start: datetime
    end: datetime
    minutes: float
    reason: str
    # Issue #1436: where in [start, end) the plan's simulation runs the equipment: (step start, minutes in that
    # 15-minute step), so the chart draws the expected minutes where they fall instead of the whole window
    bursts: tuple[tuple[datetime, float], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "start": self.start.isoformat(),
            "end": self.end.isoformat(),
            "minutes": round(self.minutes, 1),
            "reason": self.reason,
            "bursts": [[t.isoformat(), round(m, 1)] for t, m in self.bursts],
        }


@dataclass(frozen=True)
class DetailedTimeline(Timeline):
    """A ``Timeline`` plus the builder's working data (debug, replay, tests). Surfaces read ``Timeline`` only."""

    path_source: str = "none"  # v3 | v3_replanned | <selected model id, e.g. v4> | sim | none
    band: tuple[tuple[datetime, float, float, str], ...] = ()  # (segment start, floor, ceiling, context)
    runs: tuple[PredictedRun, ...] = ()
    candidates: tuple[WindowCandidate, ...] = ()
    summary: tuple[str, ...] = ()
    summary_msgs: tuple[i18n.Msg, ...] = ()  # Issue #1341: ``summary`` as catalog messages (same order)
    grade: str = "low"  # overall confidence: low | medium | high
    hvac_minutes: float | None = None  # predicted equipment minutes over the horizon under the plan
    dropped: tuple[str, ...] = ()  # sentence keys dropped for missing facts
    hvac_hourly: tuple[tuple[datetime, float], ...] = ()  # (hour start, predicted equipment minutes that hour)
    generation: int = 1
    regenerated_for: tuple[str, ...] = ()
    days: tuple[Mapping[str, Any], ...] = ()  # R3b: per-day classification facts the plan was built from (plan_days)


def _step_to_dict(s: TimelineStep) -> dict[str, Any]:
    return {
        "ts": s.ts.isoformat(),
        "actor": s.actor.value,
        "kind": s.kind.value,
        "text": s.text,
        "reason": s.reason,
        "target_f": None if s.target_f is None else round(s.target_f, 1),
        "mode": s.mode,
        "confidence": s.confidence,
        "lead_minutes": s.lead_minutes,
        "source": s.source,
        "meta": {k: _jsonable(v) for k, v in s.meta.items()},
        **({"text_msg": s.msg.to_wire()} if s.msg is not None else {}),
    }


def to_dict(t: Timeline) -> dict[str, Any]:
    """JSON-safe contract dict: ISO timestamps, enums as values, temperatures in internal degrees F."""
    return {
        "schema_version": t.schema_version,
        "zone": t.zone,
        "generated_at": t.generated_at.isoformat(),
        "day": t.day.isoformat(),
        "horizon_end": t.horizon_end.isoformat(),
        "steps": [_step_to_dict(s) for s in t.steps],
        "path": [
            {"ts": p.ts.isoformat(), "temp_f": round(p.temp_f, 1), "sensor": p.sensor, "model": p.model} for p in t.path
        ],
        "latched": t.latched,
        "regen_reason": t.regen_reason,
    }


def detail_dict(t: DetailedTimeline) -> dict[str, Any]:
    """The builder's working data as JSON (additive to ``to_dict``; not part of the frozen contract)."""
    return {
        "path_source": t.path_source,
        "grade": t.grade,
        "generation": t.generation,
        "regenerated_for": list(t.regenerated_for),
        "band": [{"ts": ts.isoformat(), "floor": lo, "ceiling": hi, "context": ctx} for ts, lo, hi, ctx in t.band],
        "runs": [r.to_dict() for r in t.runs],
        "candidates": [c.to_dict() for c in t.candidates],
        "summary": list(t.summary),
        "summary_msg": [m.to_wire() for m in t.summary_msgs],
        "hvac_minutes": None if t.hvac_minutes is None else round(t.hvac_minutes, 1),
        "dropped": list(t.dropped),
        "days": [{k: (v.isoformat() if isinstance(v, (date, time)) else v) for k, v in day.items()} for day in t.days],
    }


def from_dict(d: Mapping[str, Any]) -> Timeline | None:
    """Rebuild a ``Timeline`` from ``to_dict`` output; None for an unknown schema or a malformed dict."""
    try:
        if int(d["schema_version"]) != TIMELINE_SCHEMA_VERSION:
            return None
        steps = tuple(
            TimelineStep(
                ts=datetime.fromisoformat(s["ts"]),
                actor=Actor(s["actor"]),
                kind=StepKind(s["kind"]),
                text=str(s["text"]),
                reason=str(s["reason"]),
                target_f=s.get("target_f"),
                mode=s.get("mode"),
                confidence=str(s.get("confidence", "ok")),
                lead_minutes=int(s.get("lead_minutes", 0)),
                source=str(s.get("source", "")),
                meta=dict(s.get("meta") or {}),
                msg=i18n.Msg.from_wire(s["text_msg"]) if isinstance(s.get("text_msg"), Mapping) else None,
            )
            for s in d["steps"]
        )
        path = tuple(
            PathPoint(
                ts=datetime.fromisoformat(p["ts"]),
                temp_f=float(p["temp_f"]),
                sensor=str(p.get("sensor", "_ca")),
                model=str(p.get("model", "v3")),
            )
            for p in d["path"]
        )
        return Timeline(
            schema_version=TIMELINE_SCHEMA_VERSION,
            zone=str(d["zone"]),
            generated_at=datetime.fromisoformat(d["generated_at"]),
            day=date.fromisoformat(d["day"]),
            horizon_end=datetime.fromisoformat(d["horizon_end"]),
            steps=steps,
            path=path,
            latched=bool(d["latched"]),
            regen_reason=d.get("regen_reason"),
        )
    except KeyError, TypeError, ValueError:
        return None


# ---------------------------------------------------------------------------
# Helpers: time grid, interpolation, band segments
# ---------------------------------------------------------------------------


def _nearest_step_temp(steps: Sequence[SimStep], times: Sequence[datetime], ts: datetime) -> float | None:
    """The temperature of the step nearest ``ts`` (``times`` = the steps' times, strictly increasing); on a tie the
    earlier step. By bisection: the same answer as ``min(steps, key=|step.ts - ts|)`` (Issue #1727)."""
    if not steps:
        return None
    i = bisect.bisect_left(times, ts)
    if i == 0:
        return steps[0].temp
    if i == len(steps):
        return steps[-1].temp
    before, after = steps[i - 1], steps[i]
    if abs((before.ts - ts).total_seconds()) <= abs((after.ts - ts).total_seconds()):
        return before.temp
    return after.temp


def _interp(points: Sequence[tuple[float, float]], t: float, keys: Sequence[float] | None = None) -> float | None:
    """Linear interpolation; ``keys`` (the points' x values) may be passed to skip rebuilding them per call."""
    if not points:
        return None
    if t <= points[0][0]:
        return points[0][1]
    if t >= points[-1][0]:
        return points[-1][1]
    if keys is None:
        keys = [p[0] for p in points]
    i = bisect.bisect_right(keys, t)
    (t0, v0), (t1, v1) = points[i - 1], points[i]
    return v0 if t1 <= t0 else v0 + (v1 - v0) * (t - t0) / (t1 - t0)


def asleep_at(at: datetime, wake: time | None, sleep: time | None, plan: SleepPlan | None = None) -> bool:
    """In the sleep window (schedule_times._in_sleep_window, Issue #1376): wraps midnight unless sleep < wake."""
    if plan is not None:
        return plan.in_sleep(at)
    if wake is None or sleep is None:
        return False
    t = at.time().replace(second=0, microsecond=0)
    if sleep > wake:
        return t >= sleep or t < wake
    if sleep < wake:
        return sleep <= t < wake
    return False


@dataclass(frozen=True)
class Segment:
    start: datetime
    end: datetime
    floor: float
    ceiling: float
    active: str
    context: str
    mode: str  # day-plan mode: heat | cool | off
    asleep: bool
    occupancy: str
    overlay: str | None = None  # pre_cool | tou_cool | tou_heat
    base_floor: float = 0.0  # the band before an overlay (what a wake/sleep step quotes)
    base_ceiling: float = 0.0

    def thermostat_mode(self, can_heat: bool, can_cool: bool) -> str:
        """The mode the thermostat is expected to hold in this segment (for the direction rule's swing margin)."""
        if self.mode == "heat" and can_heat:
            return "heat"
        if self.mode == "cool" and can_cool:
            return "cool"
        return "heat_cool" if (can_heat and can_cool) else ("heat" if can_heat else "cool" if can_cool else "off")


def _occupancy_for(snap: TimelineSnapshot, at: datetime) -> str:
    occ = snap.occupancy_mode
    if occ == OCCUPANCY_AWAY and at.date() != snap.now.date():
        return "home"  # the chart's target band applies away to today only
    return occ


def build_segments(snap: TimelineSnapshot, end: datetime) -> list[Segment]:
    """Band segments over [now, end): one per wake/sleep boundary (and per overlay edge), band from ``band_at``."""
    if snap.band_at is None:
        return []
    start = snap.now
    cuts: set[datetime] = {start}
    day = start.date() - timedelta(days=1)
    while day <= end.date():
        for t in (snap.wake_time, snap.sleep_time):
            if t is not None and snap.sleep_plan is None:
                cut = datetime.combine(day, t, tzinfo=start.tzinfo)
                if start < cut < end:
                    cuts.add(cut)
        mid = datetime.combine(day, time(0, 0), tzinfo=start.tzinfo)
        if start < mid < end:
            cuts.add(mid)  # day-mode boundary
        day += timedelta(days=1)
    if snap.sleep_plan is not None:
        cuts.update(at for at in snap.sleep_plan.events(start, end) if start < at < end)
    if snap.pre_cool_trigger is not None and start < snap.pre_cool_trigger < end:
        cuts.add(snap.pre_cool_trigger)
    if snap.tou_precondition_start is not None and start < snap.tou_precondition_start < end:
        cuts.add(snap.tou_precondition_start)
    if snap.tou_schedule_start is not None and start < snap.tou_schedule_start < end:
        cuts.add(snap.tou_schedule_start)
    for (
        peak_start,
        peak_end,
    ) in snap.tou_peaks:  # Issue #1984: a "Lower" (or "Off") period's band starts and ends on time
        for cut in (peak_start, peak_end):
            if start < cut < end:
                cuts.add(cut)
    for period_start, period_end, _name in snap.comfort_periods:  # Issue #2004: on time too
        cuts.update(cut for cut in (period_start, period_end) if start < cut < end)
    cuts.update(early[0] for early in snap.early_starts if start < early[0] < end)
    cuts.update(cut for cut in snap.arrival or () if start < cut < end)  # Issue #1981
    ordered = sorted(cuts)
    segments: list[Segment] = []
    for i, cut in enumerate(ordered):
        seg_end = ordered[i + 1] if i + 1 < len(ordered) else end
        occ = _occupancy_for(snap, cut)
        band = snap.band_at(cut, occ)
        asleep = asleep_at(cut, snap.wake_time, snap.sleep_time, snap.sleep_plan)
        floor, ceiling = band.floor, band.ceiling
        overlay = None
        if (
            snap.pre_cool_trigger is not None
            and snap.pre_cool_target is not None
            and cut >= snap.pre_cool_trigger
            and asleep
            and occ in ("home", "guest")
        ):
            ceiling = min(ceiling, snap.pre_cool_target)
            overlay = "pre_cool"
        if (
            snap.tou_precondition_start is not None
            and snap.tou_schedule_start is not None
            and snap.tou_target is not None
            and snap.tou_precondition_start <= cut < snap.tou_schedule_start
        ):
            if snap.tou_mode == "cool":
                ceiling, overlay = min(ceiling, snap.tou_target), "tou_cool"
            elif snap.tou_mode == "heat":
                floor, overlay = max(floor, snap.tou_target), "tou_heat"
        mode = snap.day_modes.get(cut.date(), "off")
        segments.append(
            Segment(
                cut,
                seg_end,
                floor,
                ceiling,
                band.active,
                band.context,
                mode,
                asleep,
                occ,
                overlay,
                band.floor,
                band.ceiling,
            ),
        )
    return segments


class _SegmentIndex:
    def __init__(self, segments: Sequence[Segment]) -> None:
        self.segments = list(segments)
        self._starts = [s.start.timestamp() for s in self.segments]

    def at(self, ts: datetime) -> Segment | None:
        if not self.segments:
            return None
        i = bisect.bisect_right(self._starts, ts.timestamp()) - 1
        return self.segments[max(i, 0)]


# ---------------------------------------------------------------------------
# The plan simulator (the v3 ODE step, with thermostat edge-holding and a window period set)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ModelRates:
    k_passive: float
    k_vent_window: float | None
    k_active_heat: float | None
    k_active_cool: float | None
    k_solar: float | None
    phase_h: float
    swing_heat: float | None
    swing_cool: float | None
    window_obs: int
    hvac_grade: str
    k_vent_fan: float | None = None  # Issue #1505: windows open AND the fan running
    vent_grade: str | None = (
        None  # Issue #1505: the primary engine's own grade for the two rates (v4); None = v3 counts
    )


def model_rates(model: Mapping[str, Any] | None) -> ModelRates | None:
    """Rates from the decisions' thermal model, or None when the envelope rate is not learned (no simulation).

    On a v4 zone ``control_thermal_model`` lays v4's own window and fan rates (``k_vent_window`` / ``k_vent_fan``,
    ``confidence_k_vent``) over the v3 cache, the way it already does the envelope rate (Issue #1505)."""
    if not model:
        return None
    k_passive = model.get("k_passive")
    vent_grade = model.get("confidence_k_vent")
    if not isinstance(k_passive, (int, float)) or k_passive >= 0:
        # No k_vent_window -> k_passive substitution (Issue #1512): without a closed-house rate there is no simulation.
        return None

    def num(key: str) -> float | None:
        v = model.get(key)
        return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None

    return ModelRates(
        k_passive=float(k_passive),
        # Issue #1872 (review B#4): the one validity rule for a learned venting rate.
        k_vent_window=learned_vent_rate(model, "k_vent_window"),
        k_active_heat=num("k_active_heat"),
        k_active_cool=num("k_active_cool"),
        k_solar=num("k_solar"),
        phase_h=num("solar_phase_offset_h") or 0.0,
        swing_heat=num("swing_heat_f"),
        swing_cool=num("swing_cool_f"),
        window_obs=int(model.get("observation_count_vent_window", 0) or 0),
        hvac_grade=grade_hvac_confidence(dict(model)),
        k_vent_fan=learned_vent_rate(model, "k_vent_fan"),
        vent_grade=vent_grade if isinstance(vent_grade, str) else None,
    )


def fan_configured(fan_mode: str) -> bool:
    """A fan CA can run for ventilation (whole-house fan or HVAC blower)."""
    return fan_mode not in ("", FAN_MODE_DISABLED)


# Issue #1872: the forecast facts the start veto reads, per scanned hour, from one snapshot's hourly list.
# Issue #1872 (review C N2): the forecast facts per scanned hour for ONE hourly list. The list itself is kept here
# and compared by identity, so a new snapshot's list (even one that reuses a freed list's id) starts a fresh cache.
_FORECAST_AT_STATE: dict[str, Any] = {"hourly": None, "by_hour": {}}


def _forecast_at(snap: TimelineSnapshot, at_epoch: float) -> tuple[float | None, float | None, bool]:
    """``(peak over the next 2 h, high over the next 24 h, covers >= FORECAST_BLOCK_MIN_COVERAGE_H)`` for the hour
    that contains ``at_epoch`` (computed from that hour's start, so the answer does not depend on the first caller)."""
    if _FORECAST_AT_STATE["hourly"] is not snap.hourly:
        _FORECAST_AT_STATE["hourly"], _FORECAST_AT_STATE["by_hour"] = snap.hourly, {}
    by_hour: dict[int, tuple[float | None, float | None, bool]] = _FORECAST_AT_STATE["by_hour"]
    hour = int(at_epoch // 3600)
    cached = by_hour.get(hour)
    if cached is not None:
        return cached
    at_hour = hour * 3600.0
    peak_2h: float | None = None
    high_24h: float | None = None
    last = 0.0
    for when, temp in snap.hourly:
        dt_s = when.timestamp() - at_hour
        if not 0 < dt_s <= 24 * 3600:
            continue
        high_24h = temp if high_24h is None else max(high_24h, temp)
        last = max(last, dt_s)
        if dt_s <= 2 * 3600:
            peak_2h = temp if peak_2h is None else max(peak_2h, temp)
    result = (peak_2h, high_24h, high_24h is not None and last >= FORECAST_BLOCK_MIN_COVERAGE_H * 3600)
    by_hour[hour] = result
    return result


def _segment_band(snap: TimelineSnapshot, seg: Segment) -> tuple[NatVentBand, float]:
    """The segment's band in force through the one ``nat_vent_band`` (its floor, ramps included, its sleep state)."""
    if snap.comfort_cool_at is not None:
        comfort_cool = snap.comfort_cool_at(seg.start)
    else:
        comfort_cool = snap.comfort_cool if snap.comfort_cool is not None else seg.ceiling
    band = nat_vent_band(
        comfort_heat_raw=seg.floor,
        comfort_cool=comfort_cool,
        sleep_heat=seg.floor,
        in_sleep_window=seg.asleep,
        hysteresis=snap.nat_vent_hysteresis_f,
        sleep_cool=seg.ceiling if seg.asleep else None,
    )
    return band, comfort_cool


def fan_would_run(
    snap: TimelineSnapshot,
    seg: Segment,
    outdoor: float,
    indoor: float,
    *,
    at_epoch: float | None = None,
) -> bool:
    """Whether a fan session would START at these temperatures (Issues #1505, #1872): the question the window-open
    handler asks. The gate at the plain comfort floor of the segment's band, then the start veto with what the snapshot
    knows at the step's time (the hourly forecast's 2 h peak and 24 h high, the learned venting rate; no live heating
    facts, so the recent-heating guard abstains)."""
    if not fan_configured(snap.fan_mode):
        return False
    band, comfort_cool = _segment_band(snap, seg)
    if not decide_nat_vent_gate(
        NatVentGateInputs(
            outdoor=outdoor,
            indoor=indoor,
            comfort_heat_raw=band.comfort_floor,
            sleep_heat=band.comfort_floor,
            in_sleep_window=False,
            comfort_cool=comfort_cool,
            nat_vent_delta=snap.nat_vent_delta,
            hysteresis=snap.nat_vent_hysteresis_f,
            fan_mode=snap.fan_mode,
            aggressive_savings=snap.aggressive_savings,
        )
    ):
        return False
    peak_2h, high_24h, full = _forecast_at(snap, at_epoch) if at_epoch is not None else (None, None, False)
    rate = resolve_vent_rate(snap.thermal_model)
    veto = decide_nat_vent_start_veto(
        NatVentStartVetoInputs(
            outdoor=outdoor,
            indoor=indoor,
            comfort_heat=band.off,
            comfort_cool=comfort_cool,
            nat_vent_delta=snap.nat_vent_delta,
            forecast_peak_2h=peak_2h,
            heat_side_guards=True,
            band=band,
            forecast_high_24h=high_24h,
            forecast_24h_full=full,
            vent_rate_per_h=rate.per_h,
            vent_rate_source=rate.source,
        )
    )
    return veto is None


def fan_session_step(
    snap: TimelineSnapshot,
    seg: Segment,
    outdoor: float,
    indoor: float,
    *,
    session_active: bool,
    fan_was_on: bool,
    at_epoch: float | None = None,
) -> tuple[bool, bool]:
    """One window-open step of a simulated fan session: ``(session active, fan on)`` (Issue #1872, review C N1).

    No session yet: the start question (``fan_would_run``); a start opens a session with the fan on, except in the
    sleep window below the cycle-on point and by day at or below the cycle-off point, where it opens idle (Issues
    #1876 / #1879, the live start). A live session
    cycles as ``decide_nat_vent_cycling`` does: a running fan stops at the cycle-off point (``band.off``) and an idle
    one starts again only at the cycle-on point (``band.on``); the session ends at its hard exit or when outdoor is no
    longer cooler than indoor. So the plan never runs the fan below the cycle-off point, like the live fan."""
    band, _cool = _segment_band(snap, seg)
    if not session_active:
        started = fan_would_run(snap, seg, outdoor, indoor, at_epoch=at_epoch)
        # Issue #1876 / #1879: the live engine's start rule: at night below the cycle-on point, by day at or below the
        # cycle-off point, the session opens idle and the fan comes on only at ``band.on``.
        return started, started and (indoor >= band.on if seg.asleep else indoor > band.off)
    if indoor <= band.hard_exit or outdoor >= indoor:
        return False, False
    if fan_was_on:
        return True, indoor > band.off
    return True, indoor >= band.on


def open_hour_rate(
    snap: TimelineSnapshot,
    rates: ModelRates,
    seg: Segment,
    outdoor: float,
    indoor: float,
    *,
    at_epoch: float | None = None,
) -> float:
    """The rate toward outdoor for one simulated window-open step of the single-node simulation (Issue #1505).

    The fan rate when Climate Advisor would run the fan, else the windows-only rate, else the envelope rate."""
    if rates.k_vent_fan is not None and fan_would_run(snap, seg, outdoor, indoor, at_epoch=at_epoch):
        return rates.k_vent_fan
    return rates.k_vent_window if rates.k_vent_window is not None else rates.k_passive


def solar_factor(local_hour: int, phase_offset_h: float) -> float:
    """The v3 sun shape (indoor_prediction._solar_factor): a half sine over the day, shifted by the learned phase."""
    eff = local_hour - int(round(phase_offset_h))
    if eff < THERMAL_SOLAR_DAYTIME_START_H or eff >= THERMAL_SOLAR_DAYTIME_END_H:
        return 0.0
    span = (THERMAL_SOLAR_DAYTIME_END_H - THERMAL_SOLAR_DAYTIME_START_H) / 2.0
    return math.sin(math.pi * (eff - THERMAL_SOLAR_DAYTIME_START_H) / (span * 2))


def ode_step(t: float, out: float, k: float, q: float, dt_h: float) -> float:
    """Exact solution of dT/dt = k (T - T_out) + q over dt (the v3 step, ``_simulate_indoor_physics_v3``)."""
    e = math.exp(k * dt_h)
    return out + (t - out) * e + (q / k) * (e - 1.0) if k != 0 else t + q * dt_h


@dataclass
class SimStep:
    ts: datetime
    temp: float  # house under the plan (equipment holding the band)
    free: float  # where the house would be this step with the equipment idle
    out: float
    seg: Segment
    window_open: bool
    hvac_min: float
    hvac_mode: str | None
    discomfort_fh: float


@dataclass
class Sim:
    steps: list[SimStep]
    hvac_minutes: float
    discomfort_fh: float

    def score(self) -> float:
        return self.hvac_minutes / 60.0 + DISCOMFORT_FH_PER_HVAC_H * self.discomfort_fh


Span = tuple[datetime, datetime]


def _sleep_loop_edges(snap: TimelineSnapshot, seg: Segment) -> tuple[float, float]:
    """The thermostat-room edges that hold the SLEEP sensor at the band in this segment (Issue #1553).

    In the sleep window the band is the bedroom's, and the remote-sensor outer loop (#1194) moves the thermostat's
    setpoint until the bedroom is inside it. The plan simulates the thermostat's room, so it holds that room the
    bedroom gap away from the band: a colder bedroom raises the heat edge, a warmer one lowers the cool edge, never
    beyond the live loop's limit (the cap, or the opposite band edge: ``remote_offset.max_magnitude_f``). Outside the
    sleep window, without a sleep sensor or without both readings, the band itself. Also the band itself on an away or
    vacation night: the bedroom sensor is not the room's reading then (Issue #1826,
    ``indoor_temp.sleep_sensor_counts``).
    """
    gap = snap.sleep_gap_f
    if seg.occupancy in (OCCUPANCY_AWAY, OCCUPANCY_VACATION):
        return seg.floor, seg.ceiling
    if not seg.asleep or snap.sleep_sensor_label is None or gap is None or not math.isfinite(gap):
        return seg.floor, seg.ceiling
    cap = cap_f(snap.unit)
    up = min(max(gap, 0.0), max_magnitude_f("heat", seg.floor, floor=seg.floor, ceiling=seg.ceiling, cap_f=cap))
    down = min(max(-gap, 0.0), max_magnitude_f("cool", seg.ceiling, floor=seg.floor, ceiling=seg.ceiling, cap_f=cap))
    return seg.floor + up, seg.ceiling - down


class _Simulator:
    """One horizon, many window plans. ``run(spans)`` is cheap (about 200 steps)."""

    def __init__(
        self,
        snap: TimelineSnapshot,
        rates: ModelRates,
        index: _SegmentIndex,
        end: datetime,
        *,
        hold_while_open: bool = False,
    ) -> None:
        self.snap = snap
        self.rates = rates
        # Issue #1914: whether the thermostat keeps holding the band while a span is open. Windows: no (the door/window
        # pause turns the HVAC off). Mechanical outdoor-air ventilation: yes (the house stays closed).
        self.hold_while_open = hold_while_open
        self.index = index
        self.end = end
        self.pts = sorted((d.timestamp(), float(v)) for d, v in snap.hourly if d.tzinfo is not None)
        self.start_t = snap.indoor_primary if snap.indoor_primary is not None else snap.indoor
        self._grid_cache: list[tuple] | None = None
        self._grid_ends: list[datetime] = []  # the grid's step end times, for ``run(until=...)``
        self._mids_sorted = True  # False on a DST night: the wall-clock grid repeats epochs (Issue #1734)
        # The first no-window run: (mid-step epochs, its steps, per-step (t, mass, hvac, disc, e) after each step);
        # ``e`` is the emitter state (Issue #1775 phase 4b), 0.0 and unused without the stepper's emitter fields.
        self._base: tuple[list[float], list[SimStep], list[tuple[float, float, float, float, float]]] | None = None
        self.steps_simulated = 0  # work counter (tests): grid steps actually computed, prefix reuse excluded

    def _grid(self) -> list[tuple]:
        """The run-invariant part of every step, built once per build and shared by every run.

        Per step: (end time, outdoor temp, segment, mid-step epoch, local hour, solar gain, hold floor, hold ceiling,
        can_heat, can_cool). None of it depends on the simulated state or on the window spans."""
        if self._grid_cache is not None:
            return self._grid_cache
        snap, r = self.snap, self.rates
        keys = [p[0] for p in self.pts]
        last_fc = self.pts[-1][0] + 1800
        one_h = snap.now + timedelta(hours=1)
        ts = snap.now
        grid: list[tuple] = []
        while True:
            ts_next = ts + timedelta(minutes=SIM_STEP_MINUTES)
            tn = ts_next.timestamp()
            if ts_next > self.end or tn > last_fc:
                break
            out = _interp(self.pts, tn, keys)
            assert out is not None
            seg = self.index.at(ts)
            assert seg is not None
            local = ts_next.astimezone(snap.now.tzinfo) if snap.now.tzinfo is not None else ts_next
            hold_floor, hold_ceiling = _sleep_loop_edges(snap, seg)
            current = ts < one_h
            grid.append(
                (
                    ts_next,
                    out,
                    seg,
                    ts.timestamp() + SIM_STEP_MINUTES * 30,
                    real_sun.with_sun(local.hour + local.minute / 60.0, local),
                    (r.k_solar or 0.0) * solar_factor(ts.hour, r.phase_h),
                    hold_floor,
                    hold_ceiling,
                    snap.can_heat or (current and "heat" in snap.released_now),
                    snap.can_cool or (current and "cool" in snap.released_now),
                )
            )
            ts = ts_next
        self._grid_cache = grid
        self._grid_ends = [g[0] for g in grid]
        # The grid steps by wall-clock arithmetic, so on a spring-forward night it walks the nonexistent hour whose
        # epochs repeat the hour after it: the mid-step epochs are then not sorted and a bisect over them is wrong.
        self._mids_sorted = all(grid[k][3] <= grid[k + 1][3] for k in range(len(grid) - 1))
        return grid

    def run(self, spans: Sequence[Span], until: datetime | None = None) -> Sim | None:
        """The plan simulated with ``spans`` open, to the end of the grid or, with ``until``, to the last step that ends
        at or before it (Issue #1734: a window period is judged over a shorter horizon than the plan runs)."""
        if self.start_t is None or not self.pts or not self.index.segments:
            return None
        r, snap = self.rates, self.snap
        dt_h = SIM_STEP_MINUTES / 60.0
        grid = self._grid()
        i1 = len(grid) if until is None else bisect.bisect_right(self._grid_ends, until)
        span_pts = [(a.timestamp(), b.timestamp()) for a, b in spans]
        t = float(self.start_t)
        mass = t  # the model's hidden mass starts settled at the room
        emitter_e = 0.0  # the emitter's heat (F/h), carried step to step when the stepper has one (phase 4b)
        if getattr(snap.house_stepper, "step_heat", None) is not None and grid:
            # Warm start (4a's emitter_hold_state): a room the thermostat is HOLDING at its heating floor (within one
            # swing of it, either side) has warm radiators, not cold ones. A room well above the floor is not being
            # heated and a room well under it is catching up from cold: both start cold, as before.
            _g0 = grid[0]
            _sw = r.swing_heat if r.swing_heat is not None else THERMAL_SWING_DEFAULT_F
            if _g0[8] and _g0[6] is not None and _g0[6] - _sw <= t <= _g0[6] + _sw:
                _out0 = _g0[1]
                _hold = emitter_hold_state(
                    snap.house_stepper, t, lambda _ts: _out0, _g0[0] - timedelta(minutes=SIM_STEP_MINUTES)
                )
                if _hold is not None:
                    emitter_e = _hold
        mass_prev = emitter_prev = 0.0  # set per step on the emitter path
        steps: list[SimStep] = []
        hvac_total = 0.0
        disc_total = 0.0
        i0 = 0
        base = self._base
        if base is not None:
            # Prefix reuse. Step i depends only on steps before it (the state t, mass and the running totals) and on
            # whether its own mid-step lies in a span. A step whose mid-step is before every span's start is closed in
            # this run exactly as in the no-window base run, so the two runs agree on every step before the first
            # span (every step, with no span); resume from the base run's state there. A run that stops at ``until``
            # reads only steps before ``i1``, so a first span after it leaves the whole run equal to the base's
            # prefix. Keep this invariant when adding any lookahead to a step.
            if not span_pts:
                i0 = len(grid)
            elif self._mids_sorted:
                i0 = bisect.bisect_left(base[0], min(a for a, _b in span_pts))
            else:  # the first step the step loop below would open: the same membership test, in grid order
                i0 = next((k for k, m in enumerate(base[0]) if any(a <= m < b for a, b in span_pts)), len(grid))
            i0 = min(i0, i1)
            if i0 > 0:
                _mids, base_steps, traj = base
                steps = base_steps[:i0]
                t, mass, hvac_total, disc_total, emitter_e = traj[i0 - 1]
        record = base is None and not span_pts and until is None  # the base run is always whole
        traj_out: list[tuple[float, float, float, float, float]] = []
        stepper = snap.house_stepper
        step_heat = getattr(stepper, "step_heat", None)  # a radiator / underfloor primary (Issue #1775, phase 4b)
        sw_h = r.swing_heat if r.swing_heat is not None else THERMAL_SWING_DEFAULT_F
        sw_c = r.swing_cool if r.swing_cool is not None else THERMAL_SWING_DEFAULT_F
        # Issue #1872: the fan's state in the previous step (a window closes it; a resumed prefix starts closed, since
        # it resumes at the first step a span opens), so a running fan cycles at the cycle-off point.
        fan_prev = False
        session = False  # review C N1: a simulated fan session (opened by a start, ended by a window closing)
        for ts_next, out, seg, mid, hour, q_sun, hold_floor, hold_ceiling, can_heat, can_cool in grid[i0:i1]:
            open_ = any(a <= mid < b for a, b in span_pts)
            if open_ and fan_configured(snap.fan_mode):
                session, fan_step_on = fan_session_step(
                    snap, seg, out, t, session_active=session, fan_was_on=fan_prev, at_epoch=mid
                )
            else:
                session, fan_step_on = False, False
            if step_heat is not None:
                # Issue #1775 (phase 4b): the emitter's heat is a state, not instant. ``free`` is the room with the
                # heating off from the carried emitter heat (what the radiators still give), the hold below runs the
                # heating for the fraction of the step that brings the room to the floor, and the emitter keeps it.
                fan_on = fan_step_on
                fan_prev = fan_on
                win_in, fan_in = (1.0 if open_ else 0.0), (1.0 if fan_on else 0.0)
                mass_prev, emitter_prev = mass, emitter_e  # the state this step starts from (the hold re-steps it)
                free, mass, emitter_e = step_heat(t, mass, emitter_e, 0.0, out, win_in, fan_in, hour)
                heat_rate: float | None = stepper.heat_gain or None
                cool_rate: float | None = stepper.cool_gain or None
            elif stepper is not None:
                # the primary's own model: windows and the fan are inputs to its leak, the mass carries step to step
                fan_on = fan_step_on
                fan_prev = fan_on
                free, mass = stepper.step(t, mass, out, 1.0 if open_ else 0.0, 1.0 if fan_on else 0.0, hour)
                heat_rate = stepper.heat_gain or None
                cool_rate = stepper.cool_gain or None
            else:
                fan_on = fan_step_on and r.k_vent_fan is not None
                fan_prev = fan_step_on
                vent_k = r.k_vent_window if r.k_vent_window is not None else r.k_passive
                k = (r.k_vent_fan if fan_on and r.k_vent_fan is not None else vent_k) if open_ else r.k_passive
                free = ode_step(t, out, k, q_sun, dt_h)
                heat_rate = abs(r.k_active_heat) if r.k_active_heat else None
                cool_rate = abs(r.k_active_cool) if r.k_active_cool else None
            nxt = free
            hvac_min = 0.0
            hvac_mode: str | None = None
            if not open_ or self.hold_while_open:
                # The thermostat holds whichever edge the house would otherwise cross (both armed; an away or
                # vacation band is just a wider band). The equipment rate is the learned one; the run is the
                # fraction of the step needed to get back to the edge.
                if free < hold_floor and can_heat and heat_rate:
                    if step_heat is not None:
                        # the duty (0..1) of this step that lands the room on the floor; full duty when it cannot
                        run_args = (out, win_in, fan_in, hour)
                        full = step_heat(t, mass_prev, emitter_prev, 1.0, *run_args)
                        if full[0] <= hold_floor:
                            duty, (nxt, mass, emitter_e) = 1.0, full
                        else:
                            lo, hi = 0.0, 1.0
                            for _ in range(EMITTER_DUTY_BISECT_ITERATIONS):
                                duty_try = 0.5 * (lo + hi)
                                if step_heat(t, mass_prev, emitter_prev, duty_try, *run_args)[0] < hold_floor:
                                    lo = duty_try
                                else:
                                    hi = duty_try
                            duty = hi
                            nxt, mass, emitter_e = step_heat(t, mass_prev, emitter_prev, duty, *run_args)
                        hvac_min, hvac_mode = duty * SIM_STEP_MINUTES, "heat"
                    else:
                        rate = heat_rate
                        gain = min(hold_floor - free, rate * dt_h)
                        nxt, hvac_min, hvac_mode = free + gain, gain / rate * 60.0, "heat"
                elif free > hold_ceiling and can_cool and cool_rate:
                    rate = cool_rate
                    gain = min(free - hold_ceiling, rate * dt_h)
                    nxt, hvac_min, hvac_mode = free - gain, gain / rate * 60.0, "cool"
            # Issue #1477: an unlearned swing is THERMAL_SWING_DEFAULT_F (1.5 F), as everywhere else (was 1.0 here)
            disc = max(0.0, hold_floor - sw_h - nxt) + max(0.0, nxt - hold_ceiling - sw_c)
            disc_fh = disc * dt_h
            steps.append(SimStep(ts_next, nxt, free, out, seg, open_, hvac_min, hvac_mode, disc_fh))
            hvac_total += hvac_min
            disc_total += disc_fh
            t = nxt
            if record:
                traj_out.append((t, mass, hvac_total, disc_total, emitter_e))
        self.steps_simulated += i1 - i0
        if record:
            self._base = ([g[3] for g in grid], list(steps), traj_out)
        return Sim(steps, hvac_total, disc_total)


# ---------------------------------------------------------------------------
# Window candidates
# ---------------------------------------------------------------------------


def _outdoor_air_effect_grade(
    rates_k: Sequence[float | None], k_passive: float, engine_grade: str | None, observations: int
) -> str:
    """The one grade of a learned outdoor-air effect (windows, or mechanical outdoor-air ventilation, Issue #1914).

    ``none`` unless a rate is measured and distinguishable from the closed house (the largest at least
    ``WINDOW_MIN_RATIO`` times ``|k_passive|``); then the primary engine's own grade when it has one, else the
    observation-count tiers (20 / 50 / 100, as the other learned effects)."""
    measured = [abs(k) for k in rates_k if k is not None]
    if not measured:
        return "none"
    if max(measured) < WINDOW_MIN_RATIO * abs(k_passive):
        return "none"
    if engine_grade is not None:
        return engine_grade if engine_grade in ("none", "low", "medium", "high") else "low"
    grade = grade_solar_confidence(observations)  # same 20 / 50 / 100 tiers as the other learned effects
    return grade if grade in ("none", "low") else ("medium" if grade == "medium" else "high")


def window_effect_grade(rates: ModelRates | None, fan_mode: str = FAN_MODE_DISABLED) -> str:
    """Confidence in the learned window effect: ``none`` unless it is both measured and distinguishable (gate).

    Issue #1505: in a home with a fan the effect is the larger of the windows-only and the fan rate (window periods
    there run the fan whenever the nat-vent gate allows; each hour is still simulated with its own rate). On a v4 zone
    the grade is v4's own (``confidence_k_vent``); a v3 zone keeps the ventilated-observation count tiers."""
    if rates is None:
        return "none"
    candidates = [rates.k_vent_window]
    if fan_configured(fan_mode):
        candidates.append(rates.k_vent_fan)
    return _outdoor_air_effect_grade(candidates, rates.k_passive, rates.vent_grade, rates.window_obs)


def ventilation_effect_grade(k_vent_bypass: float | None, observations: int, k_passive: float) -> str:
    """Confidence in the learned outdoor-air ventilation effect (ERV bypass / fresh-air mode, Issue #1914).

    The window rule with the bypass rate and its own observation count: ``none`` until the rate is learned and at
    least ``WINDOW_MIN_RATIO`` times the closed-house rate, then the 20 / 50 / 100 observation tiers. Outdoor-air
    ventilation is recommended only at ``medium`` or better (``VENTILATION_READY_GRADES``)."""
    return _outdoor_air_effect_grade([k_vent_bypass], k_passive, None, observations)


VENTILATION_READY_GRADES = ("medium", "high")


@dataclass(frozen=True)
class OutdoorAirPath:
    """How outdoor air reaches the house in a simulated period (Issue #1914).

    ``occupant_operated``: a person opens and closes it (windows), so a period needs someone home and awake (no
    period through the sleep window, none while away) and free heating is a daytime idea. Mechanical outdoor-air
    ventilation is run by the home's own automation at any hour, so it has none of those gates.
    ``engine_periods``: the engine's own recommended periods are candidates (windows only)."""

    name: str
    occupant_operated: bool
    engine_periods: bool


WINDOWS_PATH = OutdoorAirPath("windows", occupant_operated=True, engine_periods=True)
VENTILATION_PATH = OutdoorAirPath("ventilation", occupant_operated=False, engine_periods=False)


def _direction_ok(snap: TimelineSnapshot, seg: Segment, outdoor: float, indoor: float, rates: ModelRates) -> bool:
    return outdoor_direction_ok_for_thermostat(
        outdoor,
        indoor,
        seg.floor,
        seg.ceiling,
        thermostat_mode=seg.thermostat_mode(snap.can_heat, snap.can_cool),
        swing_heat_f=rates.swing_heat,
        swing_cool_f=rates.swing_cool,
    )


def zone_masked(snap: TimelineSnapshot) -> TimelineSnapshot:
    """The snapshot as this zone can run it (Issue #1542 / #1544): no plan step about a family it does not serve.

    Occupant view: a heat-only home (electric baseboards) on a hot day sees the heat held at the floor and window and
    blind advice, never an AC run, a pre-cool, a cooling bank or "the AC switches on to hold the ceiling"; a cool-only
    home gets the mirror. ``can_heat`` / ``can_cool`` come from the zone's served families
    (``AutomationEngine.zone_service()``). The day modes (and each plan day's ``hvac_mode``) become the mode the zone
    actually runs (``ZoneService.shown_mode``), the overnight pre-cool and the ceiling guard need cooling, a time-of-use
    bank its own family, and the away/vacation high-cost widening the family of the edge it widens. Idempotent; a zone
    that serves both families is returned unchanged.
    """
    if snap.can_heat and snap.can_cool:
        return snap
    service = ZoneService(heat=snap.can_heat, cool=snap.can_cool)
    changes: dict[str, Any] = {
        "day_modes": {d: service.shown_mode(m) or "off" for d, m in snap.day_modes.items()},
        "plan_days": tuple(
            {**day, "hvac_mode": service.shown_mode(day.get("hvac_mode"))} if "hvac_mode" in day else day
            for day in snap.plan_days
        ),
    }
    if not snap.can_cool:
        changes.update(pre_cool_trigger=None, pre_cool_target=None, ceiling_breach=None)
    if snap.tou_mode in ("heat", "cool") and not service.serves(snap.tou_mode):
        changes.update(tou_precondition_start=None, tou_schedule_start=None, tou_target=None, tou_mode=None)
    if snap.tou_av_start is not None:
        raw = snap.day_modes.get(snap.tou_av_start.date())
        widened = "heat" if raw == "heat" else "cool"  # the edge build_timeline widens: the floor only on a heat day
        if not service.serves(widened):
            changes.update(tou_av_start=None, tou_av_end=None, tou_av_expansion_f=None, tou_av_band=None)
    return replace(snap, **changes)


def promise_end(now: datetime) -> datetime:
    """Where the plan's promise ends, ``TIMELINE_HORIZON_HOURS`` after ``now`` (latched steps, signature bands)."""
    return now + timedelta(hours=TIMELINE_HORIZON_HOURS)


def timeline_end(snap: TimelineSnapshot) -> datetime:
    """The plan's end (Issue #1483): 48 h always; further, as far as the forecast goes, at most a week."""
    end = promise_end(snap.now)
    last = max((t for t, _v in snap.hourly), default=None)
    if last is not None and last > end:
        end = min(last, snap.now + timedelta(hours=TIMELINE_OUTLOOK_MAX_HOURS))
    return end


def _planned_spans(snap: TimelineSnapshot, end: datetime) -> list[tuple[str, datetime, datetime]]:
    """The classification's window periods as datetimes (today; the ODE-adjusted close when the plan has one)."""
    spans: list[tuple[str, datetime, datetime]] = []
    tz = snap.now.tzinfo
    today = snap.now.date()
    if snap.windows_recommended and snap.window_open_time is not None:
        open_dt = datetime.combine(today, snap.window_open_time, tzinfo=tz)
        close_dt: datetime | None = None
        if snap.nat_vent_cutoff is not None and snap.nat_vent_cutoff.date() == today:
            close_dt = snap.nat_vent_cutoff
        elif snap.window_close_time is not None:
            close_dt = datetime.combine(today, snap.window_close_time, tzinfo=tz)
        if close_dt is not None and close_dt > open_dt:
            spans.append(("planned", open_dt, close_dt))
    cutoff = snap.nat_vent_cutoff if snap.nat_vent_cutoff is not None and snap.nat_vent_cutoff.date() == today else None
    evening_open = (
        snap.evening_open_time
        if snap.evening_open_time is not None and snap.evening_open_time.date() == today
        else None
    )
    for a, b in snap.opportunity_spans:
        s, e = datetime.combine(today, a, tzinfo=tz), datetime.combine(today, b, tzinfo=tz)
        # the same dynamic values the briefing and the card used (nat_vent_plan): the ODE-adjusted morning close and
        # the forecast-derived evening reopening replace the static opportunity hours when they fall inside the span
        if a < time(12, 0) and cutoff is not None and s < cutoff < e:
            e = cutoff
        elif a >= time(15, 0) and evening_open is not None and s <= evening_open < e:
            s = evening_open
        if e > s:
            spans.append(("planned", s, e))
    if (
        snap.windows_recommended
        and snap.window_open_time is not None
        and evening_open is not None
        and not any(k == "planned" and a <= evening_open < b for k, a, b in spans)
    ):
        # warm / mild windows day: the plan's forecast-derived reopening tonight (the briefing's "reopen windows
        # around")
        spans.append(("planned", evening_open, datetime.combine(today + timedelta(days=1), time(0, 0), tzinfo=tz)))
    # tomorrow's engine plan (the Analysis "Tomorrow (plan)" column reads these steps) and, since Issue #1483, each
    # later day's own plan in the outlook
    for day in snap.plan_days:
        o, c, d = day.get("window_open_time"), day.get("window_close_time"), day.get("date")
        if (
            isinstance(d, date)
            and d > today
            and day.get("windows_recommended")
            and isinstance(o, time)
            and isinstance(c, time)
        ):
            s, e = datetime.combine(d, o, tzinfo=tz), datetime.combine(d, c, tzinfo=tz)
            if e > s:
                spans.append(("planned", s, e))
    # nobody is home to open a window (away today, vacation every day)
    spans = [(k, a, b) for k, a, b in spans if _occupancy_for(snap, a) in ("home", "guest")]
    return [(k, max(a, snap.now), min(b, end)) for k, a, b in spans if min(b, end) > max(a, snap.now)]


def _scan_candidates(
    snap: TimelineSnapshot, base: Sim, rates: ModelRates, end: datetime, path: OutdoorAirPath = WINDOWS_PATH
) -> list[tuple[str, datetime, datetime]]:
    """Free-cooling / free-heating periods found from the forecast against the baseline plan (plan section 6).

    ``path`` (Issue #1914): windows need someone home and awake and heat only by day; mechanical ventilation not."""
    found: list[tuple[str, datetime, datetime]] = []
    cur_kind: str | None = None
    cur_start: datetime | None = None
    prev_end: datetime | None = None

    def flush() -> None:
        nonlocal cur_kind, cur_start
        if cur_kind and cur_start and prev_end and prev_end - cur_start >= timedelta(minutes=WINDOW_MIN_SPAN_MIN):
            found.append((cur_kind, cur_start, prev_end))
        cur_kind = cur_start = None

    for st in base.steps:
        kind: str | None = None
        seg = st.seg
        if path.occupant_operated and (seg.occupancy not in ("home", "guest") or seg.asleep):
            kind = None  # nobody to open a window: away, or asleep
        # Issue #1544 (review): no can_cool / can_heat gate here. Window advice is exactly what the side the zone cannot
        # serve gets (a heat-only home on a hot evening is told to open up); the benefit gate counts the discomfort
        # saved when there are no AC minutes to save.
        elif st.free > seg.ceiling and st.out <= st.temp - FREE_COOL_MIN_DELTA_F:
            kind = "free_cooling"
        elif (
            (not path.occupant_operated or FREE_HEAT_START_H <= st.ts.hour < FREE_HEAT_END_H)
            and st.out >= st.temp + FREE_HEAT_MIN_DELTA_F
            and st.temp < (seg.floor + seg.ceiling) / 2.0
        ):
            kind = "free_heating"
        if kind is not None and not _direction_ok(snap, seg, st.out, st.temp, rates):
            kind = None
        if kind != cur_kind:
            flush()
            cur_kind, cur_start = kind, (st.ts - timedelta(minutes=SIM_STEP_MINUTES)) if kind else None
        prev_end = st.ts
    flush()
    return found


def _refine_span(
    snap: TimelineSnapshot,
    sim_fn: Callable[[Sequence[Span]], Sim | None],
    base: Sim,
    rates: ModelRates,
    kind: str,
    start: datetime,
    end: datetime,
    path: OutdoorAirPath = WINDOWS_PATH,
) -> tuple[datetime, datetime, str] | None:
    """Trim a span to the hours where the direction rule holds, and close it before the house drifts to an edge.

    The first hour is judged on the house as the thermostat has it under the plan (the baseline); after that on the
    house the open window is actually producing, so "outdoor stops helping" and "house reached the edge" are found
    where they happen.
    """
    win = sim_fn([(start, end)])
    if win is None:
        return None
    first: datetime | None = None
    last: datetime | None = None
    end_reason = "planned_end" if kind == "planned" else "horizon"
    seed = float(snap.indoor_primary if snap.indoor_primary is not None else snap.indoor or 0.0)
    for i, st in enumerate(win.steps):
        t0 = st.ts - timedelta(minutes=SIM_STEP_MINUTES)
        if t0 < start or st.ts > end:
            continue
        if first is None:
            house = base.steps[i - 1].temp if i > 0 else seed
        else:
            house = win.steps[i - 1].temp if i > 0 else seed
        if st.seg.asleep and path.occupant_operated:  # Issue #1914: a ventilator runs through the night
            if first is not None:
                end_reason = "bedtime"
                break
            continue
        ok = _direction_ok(snap, st.seg, st.out, house, rates)
        if first is None:
            if ok:
                first, last = t0, st.ts
            continue
        if not ok:
            end_reason = "outdoor_rise" if st.out >= house else "comfort_edge"
            break
        last = st.ts
    if first is None or last is None or last - first < timedelta(minutes=WINDOW_MIN_SPAN_MIN):
        return None
    if last >= end and kind != "planned":
        end_reason = "horizon" if end >= promise_end(snap.now) else end_reason
    return first, last, end_reason


def _clip_to_awake(snap: TimelineSnapshot, a: datetime, b: datetime) -> tuple[datetime, datetime, str] | None:
    """A window period never runs into the sleep window (nobody is awake to close it): end it at bedtime."""
    if snap.sleep_time is None:
        return a, b, "planned_end"
    if asleep_at(a, snap.wake_time, snap.sleep_time, snap.sleep_plan):
        wake = _next_wake(snap, a)  # a span that starts before the occupant is up starts when they are
        if wake is None or wake >= b:
            return None
        a = wake
    bed = datetime.combine(a.date(), snap.sleep_time, tzinfo=a.tzinfo)
    if bed <= a:
        bed += timedelta(days=1)
    if snap.sleep_plan is not None:
        bed = snap.sleep_plan.next_bed(a) or b
    if b > bed:
        return (a, bed, "bedtime") if bed - a >= timedelta(minutes=WINDOW_MIN_SPAN_MIN) else None
    return a, b, "planned_end"


def _trim_engine_span(
    snap: TimelineSnapshot, base: Sim | None, rates: ModelRates | None, a: datetime, b: datetime
) -> tuple[datetime, datetime, str] | None:
    """D1: the engine's recommended span for an unvalidated window effect.

    Clipped at bedtime; where a baseline path and the learned swings exist, trimmed to the contiguous hours where the
    live direction rule (the one the Next Action card applies) holds on the house as the thermostat has it. Nothing
    else removes it: the engine recommended it and the occupant acts on it today.
    """
    clipped = _clip_to_awake(snap, a, b)
    if clipped is None:
        return None
    a, b, why = clipped
    if base is None or rates is None:
        return a, b, why
    first: datetime | None = None
    last: datetime | None = None
    for st in base.steps:
        t0 = st.ts - timedelta(minutes=SIM_STEP_MINUTES)
        if t0 < a or st.ts > b:
            continue
        ok = not st.seg.asleep and _direction_ok(snap, st.seg, st.out, st.temp, rates)
        if ok:
            if first is None:
                first = t0
            last = st.ts
        elif first is not None:
            why = "outdoor_rise" if st.out >= st.temp else "comfort_edge"
            break
    if first is None or last is None or last - first < timedelta(minutes=WINDOW_MIN_SPAN_MIN):
        return None
    return first, last, why


def engine_only_windows(snap: TimelineSnapshot, end: datetime) -> tuple[list[WindowCandidate], list[Span]]:
    """No usable simulation (no learned envelope rate, no seed temperature, no forecast): the engine's recommended
    periods stand, unvalidated (confidence low), clipped at bedtime. The live card applies the direction rule on the
    reading when it shows them."""
    results: list[WindowCandidate] = []
    accepted: list[Span] = []
    for kind, a, b in _planned_spans(snap, end):
        clipped = _clip_to_awake(snap, a, b)
        if clipped is None or any(clipped[0] < y and x < clipped[1] for x, y in accepted):
            results.append(WindowCandidate(kind, a, b, False, "too_short", None, None, None, "planned_end", "low"))
            continue
        ca, cb, why = clipped
        accepted.append((ca, cb))
        results.append(WindowCandidate(kind, ca, cb, True, "engine_unvalidated", None, None, None, why, "low"))
    return results, sorted(accepted)


def _judge_window(
    sim: _Simulator, snap: TimelineSnapshot, ra: datetime, rb: datetime, end: datetime
) -> tuple[Sim, Sim, float, float, float]:
    """The window period (ra, rb) against the plan without it, both over one judged horizon (Issue #1734): returns
    (trial, base, HVAC minutes saved, discomfort F-h saved, largest outdoor-vs-free gap while open)."""
    judge_end = window_judge_end(snap, rb, end)
    trial = sim.run([(ra, rb)], until=judge_end)
    base_j = sim.run([], until=judge_end)
    assert trial is not None and base_j is not None
    saved_min = base_j.hvac_minutes - trial.hvac_minutes
    saved_fh = base_j.discomfort_fh - trial.discomfort_fh
    delta = max((abs(s.out - s.free) for s in trial.steps if s.window_open), default=0.0)
    return trial, base_j, saved_min, saved_fh, delta


def _until_runner(sim: _Simulator, until: datetime) -> Callable[[Sequence[Span]], Sim | None]:
    """``sim.run`` stopped at ``until``: ``_refine_span`` reads no step past its span's end, so this is exact."""
    return lambda spans: sim.run(spans, until=until)


def window_judge_end(snap: TimelineSnapshot, close: datetime, end: datetime) -> datetime:
    """Where a window period closing at ``close`` is judged to (Issue #1734; see ``WINDOW_JUDGE_MIN_HOURS``)."""
    return min(
        end,
        max(
            snap.now + timedelta(hours=WINDOW_JUDGE_MIN_HOURS),
            close + timedelta(hours=WINDOW_JUDGE_AFTER_CLOSE_HOURS),
        ),
    )


def evaluate_windows(
    snap: TimelineSnapshot,
    sim: _Simulator,
    base: Sim,
    rates: ModelRates,
    end: datetime,
    *,
    path: OutdoorAirPath = WINDOWS_PATH,
    physically_open: bool | None = None,
    grade: str | None = None,
) -> tuple[list[WindowCandidate], list[Span]]:
    """Candidates (planned + scanned), each judged by simulating the plan with and without it; greedy by benefit.

    Every comparison for one candidate (with against without, the accepted periods with and without it) is made over
    the same steps, up to ``window_judge_end`` of its close, so the saved minutes, the saved discomfort and the net
    score compare like with like. Each run stops there, so it also costs less.

    Issue #1914: the same judgement for mechanical outdoor-air ventilation (``evaluate_ventilation``): ``path`` drops
    the occupant gates and the engine's window periods, ``physically_open`` is whether it runs now (default: the
    windows' contact sensors) and ``grade`` its own effect grade (default: the window effect's)."""
    if grade is None:
        grade = window_effect_grade(rates, snap.fan_mode)
    is_open = snap.windows_physically_open if physically_open is None else physically_open
    planned = _planned_spans(snap, end) if path.engine_periods else []
    raw: list[tuple[str, datetime, datetime]] = [*planned, *_scan_candidates(snap, base, rates, end, path)]
    raw.sort(key=lambda c: c[1])
    # drop exact duplicates of a scanned span inside a planned one: planned wins
    merged: list[tuple[str, datetime, datetime]] = []
    for k, a, b in raw:
        if merged and a < merged[-1][2] and k != "planned" and merged[-1][0] == "planned":
            continue
        merged.append((k, a, b))
    results: list[WindowCandidate] = []
    pending = []
    open_now: tuple[datetime, datetime, str] | None = None
    if is_open and grade not in ("none", "low"):
        # A window is open right now: no gate on starting it (the occupant already did); the question is only when
        # it should close, judged by the same direction rule and edge-drift simulation.
        open_now = _refine_span(snap, _until_runner(sim, end), base, rates, "open_now", snap.now, end, path)
    planned_adopted: list[tuple[datetime, datetime, WindowCandidate]] = []
    for kind, a, b in merged:
        if kind == "planned":
            # D1 (R3b): the engine's current recommendation is the source. Unvalidated window effect: keep the
            # engine's times (trimmed only by the direction rule on the baseline house, clipped at bedtime),
            # confidence low. Validated: the simulation may ADJUST the timing; it never removes the advice.
            if grade in ("none", "low"):
                trimmed = _trim_engine_span(snap, base, rates, a, b)
                if trimmed is None:
                    results.append(
                        WindowCandidate(kind, a, b, False, "direction", None, None, None, "planned_end", "low")
                    )
                else:
                    ta, tb, why = trimmed
                    planned_adopted.append(
                        (
                            ta,
                            tb,
                            WindowCandidate(kind, ta, tb, True, "engine_unvalidated", None, None, None, why, "low"),
                        )
                    )
                continue
            refined = _refine_span(snap, _until_runner(sim, b), base, rates, kind, a, b)
            if refined is None:
                results.append(WindowCandidate(kind, a, b, False, "direction", None, None, None, "planned_end", grade))
                continue
            ra, rb, why = refined
            trial, base_j, saved_min, saved_fh, delta = _judge_window(sim, snap, ra, rb, end)
            beneficial = (saved_min >= WINDOW_MIN_HVAC_SAVED_MIN or saved_fh >= WINDOW_MIN_DISCOMFORT_SAVED_FH) and (
                base_j.score() - trial.score() > 0
            )
            planned_adopted.append(
                (
                    ra,
                    rb,
                    WindowCandidate(
                        kind,
                        ra,
                        rb,
                        True,
                        "accepted" if beneficial else "engine_no_benefit",
                        saved_min,
                        saved_fh,
                        delta,
                        why,
                        grade,
                    ),
                )
            )
            continue
        if grade in ("none", "low"):
            results.append(
                WindowCandidate(kind, a, b, False, "unvalidated", None, None, None, "planned_end", "low"),
            )
            continue
        refined = _refine_span(snap, _until_runner(sim, b), base, rates, kind, a, b, path)
        if refined is None:
            results.append(WindowCandidate(kind, a, b, False, "direction", None, None, None, "planned_end", grade))
            continue
        ra, rb, why = refined
        trial, base_j, saved_min, saved_fh, delta = _judge_window(sim, snap, ra, rb, end)
        pending.append((base_j.score() - trial.score(), kind, ra, rb, why, saved_min, saved_fh, delta))
    # accept greedily by net score, re-simulating with already-accepted periods
    accepted: list[Span] = []
    if open_now is not None:
        ra, rb, why = open_now
        accepted.append((snap.now, rb))
        results.append(WindowCandidate("open_now", snap.now, rb, True, "accepted", None, None, None, why, grade))
    for pa, pb, cand in planned_adopted:  # the engine's own periods are in before any scanned one competes
        if any(pa < b and a < pb for a, b in accepted):
            results.append(replace(cand, accepted=False, reason="overlaps"))
            continue
        accepted.append((pa, pb))
        results.append(cand)
    for _gain, kind, ra, rb, why, _m, _f, delta in sorted(pending, key=lambda p: -p[0]):
        if any(ra < b and a < rb for a, b in accepted):
            results.append(WindowCandidate(kind, ra, rb, False, "overlaps", None, None, delta, why, grade))
            continue
        judge_end = window_judge_end(snap, rb, end)  # one horizon for both runs: net and saved compare like with like
        cur = sim.run(accepted, until=judge_end)
        with_c = sim.run([*accepted, (ra, rb)], until=judge_end)
        assert cur is not None and with_c is not None
        saved_min = cur.hvac_minutes - with_c.hvac_minutes
        saved_fh = cur.discomfort_fh - with_c.discomfort_fh
        net = cur.score() - with_c.score()
        ok = (saved_min >= WINDOW_MIN_HVAC_SAVED_MIN or saved_fh >= WINDOW_MIN_DISCOMFORT_SAVED_FH) and net > 0
        if ok:
            accepted.append((ra, rb))
        results.append(
            WindowCandidate(
                kind, ra, rb, ok, "accepted" if ok else "no_benefit", saved_min, saved_fh, delta, why, grade
            )
        )
    results.sort(key=lambda c: c.start)
    return results, sorted(accepted)


# ---------------------------------------------------------------------------
# Outdoor-air ventilation (Issue #1914): when bringing outdoor air in through an ERV bypass or fresh-air damper helps
# ---------------------------------------------------------------------------

# The learned rate and its observation count, as the v3 learning stores them next to ``k_vent_window`` (read with
# ``.get``: a model learned before the bypass rate existed simply has none).
VENTILATION_RATE_KEY = "k_vent_bypass"
VENTILATION_OBS_KEY = "observation_count_vent_bypass"


@dataclass(frozen=True)
class VentilationPeriod:
    """One recommended outdoor-air ventilation period and what the plan expects it to save."""

    start: datetime
    end: datetime
    kind: str  # free_cooling | free_heating | open_now (already running)
    end_reason: str  # outdoor_rise | comfort_edge | horizon
    heat_saved_min: float  # heating minutes the plan saves with it (can be negative: it costs heating)
    cool_saved_min: float
    discomfort_saved_fh: float


@dataclass(frozen=True)
class VentilationPlan:
    """The outdoor-air ventilation answer for the plan horizon (``evaluate_ventilation``).

    ``grade``: confidence in the learned bypass effect (``ventilation_effect_grade``); ``ready`` is False ("learning")
    until it is ``medium`` or better, and then ``periods`` is always empty. ``periods`` are the accepted ones, sorted.
    """

    generated_at: datetime
    grade: str
    ready: bool
    periods: tuple[VentilationPeriod, ...] = ()
    candidates: tuple[WindowCandidate, ...] = ()
    running: bool = False  # the outdoor-air entity read on when the plan was made

    def period_at(self, at: datetime) -> VentilationPeriod | None:
        return next((p for p in self.periods if p.start <= at < p.end), None)

    def spans(self) -> list[Span]:
        return [(p.start, p.end) for p in self.periods]


def ventilation_rate(model: Mapping[str, Any] | None, rates: ModelRates | None = None) -> tuple[float | None, int]:
    """The learned outdoor-air ventilation rate (negative, 1/h; None = not learned) and its observation count.

    ``rates.k_vent_bypass`` when the rates carry one (the v3 learning, Issue #1914 part A), else the model's own
    ``k_vent_bypass`` under the one validity rule for a learned venting rate (``learned_vent_rate``)."""
    k = getattr(rates, "k_vent_bypass", None) if rates is not None else None
    if not (isinstance(k, (int, float)) and not isinstance(k, bool) and k < 0):
        k = learned_vent_rate(model, VENTILATION_RATE_KEY)
    raw = model.get(VENTILATION_OBS_KEY) if model else None
    obs = int(raw) if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0 else 0
    return (float(k) if k is not None else None), obs


def _minutes_by_mode(sim: Sim) -> tuple[float, float]:
    heat = sum(s.hvac_min for s in sim.steps if s.hvac_mode == "heat")
    cool = sum(s.hvac_min for s in sim.steps if s.hvac_mode == "cool")
    return heat, cool


def evaluate_ventilation(snap: TimelineSnapshot, *, running: bool) -> VentilationPlan:
    """When outdoor-air ventilation (ERV bypass, fresh-air damper) would help over the next 48 h (Issue #1914).

    The window judgement (``evaluate_windows``) run for a closed house with the bypass's own learned rate in place of
    the window rate: free-cooling and free-heating periods found from the forecast, trimmed by the same direction rule
    (``outdoor_direction_ok_for_thermostat``), and kept only when the plan with them saves real HVAC time (or
    discomfort) against the plan without them. No occupant gates (the home's automation runs it at any hour, away or
    asleep) and no fan: the single-node rate model with the bypass rate, the house closed. ``running``: the
    outdoor-air entity reads on now, so the question is only when it stops helping (as for windows already open).

    The live vetoes (humid outdoor air, the "Outdoor air not suitable" entity, the direction rule on the readings) are
    applied when the answer is read (``ventilation_signal.ventilation_recommendation``), like the windows'."""
    snap = zone_masked(snap)
    rates = model_rates(snap.thermal_model)
    if rates is None:
        return VentilationPlan(snap.now, "none", False, running=running)
    k_bypass, obs = ventilation_rate(snap.thermal_model, rates)
    grade = ventilation_effect_grade(k_bypass, obs, rates.k_passive)
    if grade not in VENTILATION_READY_GRADES or k_bypass is None:
        return VentilationPlan(snap.now, grade, False, running=running)
    vsnap = replace(snap, fan_mode=FAN_MODE_DISABLED, house_stepper=None, windows_physically_open=running)
    vrates = replace(rates, k_vent_window=k_bypass, k_vent_fan=None, window_obs=obs, vent_grade=None)
    end = promise_end(snap.now)
    index = _SegmentIndex(build_segments(vsnap, end))
    sim = _Simulator(vsnap, vrates, index, end, hold_while_open=True)
    base = sim.run([])
    if base is None:
        return VentilationPlan(snap.now, grade, True, running=running)
    candidates, accepted = evaluate_windows(
        vsnap, sim, base, vrates, end, path=VENTILATION_PATH, physically_open=running, grade=grade
    )
    periods: list[VentilationPeriod] = []
    for span in accepted:
        cand = next((c for c in candidates if c.accepted and (c.start, c.end) == span), None)
        judge_end = window_judge_end(vsnap, span[1], end)
        without = sim.run([s for s in accepted if s != span], until=judge_end)
        with_it = sim.run(accepted, until=judge_end)
        assert without is not None and with_it is not None
        (h0, c0), (h1, c1) = _minutes_by_mode(without), _minutes_by_mode(with_it)
        periods.append(
            VentilationPeriod(
                start=span[0],
                end=span[1],
                kind=cand.kind if cand is not None else "free_cooling",
                end_reason=cand.end_reason if cand is not None else "horizon",
                heat_saved_min=h0 - h1,
                cool_saved_min=c0 - c1,
                discomfort_saved_fh=without.discomfort_fh - with_it.discomfort_fh,
            )
        )
    return VentilationPlan(snap.now, grade, True, tuple(periods), tuple(candidates), running)


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------


RUN_MAX_SPAN_H = 3.0  # a run sentence never spans more than this (a cold day would otherwise be one run)


def predicted_runs(sim: Sim, rates: ModelRates) -> list[PredictedRun]:
    """Cluster simulated equipment minutes into runs (plan section 9: < 45 min apart is one run, rounded to 5 min).

    A cluster also ends when the mode flips, the band segment changes (a new setpoint is a new run) or it would span
    more than ``RUN_MAX_SPAN_H``. Only at model confidence >= medium; otherwise no runs are claimed.
    """
    if rates.hvac_grade not in ("medium", "high"):
        return []
    runs: list[PredictedRun] = []
    cur: list[SimStep] = []
    for st in sim.steps:
        if st.hvac_min <= 0:
            continue
        if cur:
            gap = (st.ts - timedelta(minutes=SIM_STEP_MINUTES)) - cur[-1].ts
            span = st.ts - (cur[0].ts - timedelta(minutes=SIM_STEP_MINUTES))
            if (
                st.hvac_mode != cur[-1].hvac_mode
                or gap > timedelta(minutes=RUN_CLUSTER_GAP_MIN)
                or span > timedelta(hours=RUN_MAX_SPAN_H)
                or st.seg is not cur[-1].seg
            ):
                runs.append(_run(cur))
                cur = []
        cur.append(st)
    if cur:
        runs.append(_run(cur))
    return [r for r in runs if r.minutes >= RUN_MIN_MINUTES]


def _run(steps: list[SimStep]) -> PredictedRun:
    first, last = steps[0], steps[-1]
    mode = first.hvac_mode or "heat"
    edge = "floor" if mode == "heat" else "ceiling"
    return PredictedRun(
        mode,
        first.ts - timedelta(minutes=SIM_STEP_MINUTES),
        last.ts,
        sum(s.hvac_min for s in steps),
        f"hold_{edge}",
        tuple((s.ts - timedelta(minutes=SIM_STEP_MINUTES), s.hvac_min) for s in steps if s.hvac_min > 0),
    )


# ---------------------------------------------------------------------------
# Building the timeline
# ---------------------------------------------------------------------------


def _sid(ts: datetime, kind: str, extra: str = "") -> str:
    return f"{ts.strftime('%Y%m%dT%H%M')}:{kind}{extra}"


def _armed_edge(seg: Segment, pred_temp: float | None) -> str:
    """Which edge the single setpoint sits on: the day mode's, else the nearer one to the predicted room."""
    if seg.mode == "heat":
        return "floor"
    if seg.mode == "cool":
        return "ceiling"
    if pred_temp is not None:
        return "floor" if abs(pred_temp - seg.floor) <= abs(seg.ceiling - pred_temp) else "ceiling"
    return seg.active


def _confidence_from(*grades: str) -> str:
    return min(grades, key=lambda g: CONFIDENCE_ORDER.get(g, 0))


def build_timeline(
    snap: TimelineSnapshot, *, generation: int = 1, regenerated_for: Sequence[str] = ()
) -> DetailedTimeline:
    """The whole plan from one snapshot. Never raises on missing optional inputs: steps whose facts are missing drop."""
    snap = zone_masked(snap)  # Issue #1542: never plan a family the zone does not serve
    now = snap.now
    end = timeline_end(snap)
    unit = snap.unit
    segments = build_segments(snap, end)
    index = _SegmentIndex(segments)
    rates = model_rates(snap.thermal_model)
    sim_obj = _Simulator(snap, rates, index, end) if rates is not None else None
    base = sim_obj.run([]) if sim_obj is not None else None

    candidates: list[WindowCandidate] = []
    accepted: list[Span] = []
    if sim_obj is not None and base is not None and rates is not None:
        candidates, accepted = evaluate_windows(snap, sim_obj, base, rates, end)
    else:
        # D1 (R3b): without a usable simulation the engine's own recommendation still stands, unvalidated (low).
        candidates, accepted = engine_only_windows(snap, end)
    final = sim_obj.run(accepted) if sim_obj is not None else None

    dropped: list[str] = []
    steps: list[TimelineStep] = []

    def add(
        ts: datetime,
        kind: StepKind,
        key: str,
        grade: str,
        facts: dict[str, Any],
        *,
        sentence_facts: dict[str, Any] | None = None,
        after: str | None = None,
        target_f: float | None = None,
        mode: str | None = None,
    ) -> str | None:
        # Issue #1970: a step's time is local, like ``now`` (a UTC input such as the pre-cool trigger read as the
        # UTC clock on the Next Automation card, and its id and date filter differed from the local day's)
        if ts.tzinfo is not None and now.tzinfo is not None:
            ts = ts.astimezone(now.tzinfo)
        try:
            msg = sentence_msg(key, unit, ref=now, **(sentence_facts if sentence_facts is not None else facts))
        except MissingFact:
            dropped.append(key)
            return None
        actor = Actor.CA if kind in _CA_KINDS else Actor.YOU
        sid = _sid(ts, kind.value)
        meta = {
            "id": sid,
            "grade": grade,
            "status": "planned",
            "after": after,
            "facts": {k: _jsonable(v) for k, v in facts.items()},
        }
        steps.append(
            TimelineStep(
                ts=ts,
                actor=actor,
                kind=kind,
                text=_en(msg),
                reason=key,
                target_f=target_f,
                mode=mode,
                confidence="low" if grade == "low" else "ok",
                lead_minutes=YOU_STEP_LEAD_MIN if actor == Actor.YOU else 0,
                source=STEP_SOURCE[kind],
                meta=meta,
                msg=msg,
            )
        )
        return sid

    final_ts = [s.ts for s in final.steps] if final else []

    def predicted_at(ts: datetime) -> float | None:
        return _nearest_step_temp(final.steps, final_ts, ts) if final else None

    # --- band-driven steps (every boundary after the first segment, which starts now) ---
    for prev, seg in zip(segments, segments[1:], strict=False):
        minute = seg.start.time().replace(second=0, microsecond=0)
        if seg.occupancy in ("home", "guest"):
            edge = _armed_edge(seg, predicted_at(seg.start))
            facts: dict[str, Any] = {
                "t": seg.start,
                "floor": seg.base_floor,
                "ceiling": seg.base_ceiling,
                "setpoint_edge": edge,
                "setpoint": seg.base_floor if edge == "floor" else seg.base_ceiling,
                "context": seg.context,
                "mode": seg.mode,
            }
            if _starts_at(snap, seg.start, snap.wake_time, wake=True) and not seg.asleep:
                if snap.sleep_sensor_label:
                    facts["sensor"] = snap.primary_sensor_label
                    add(
                        seg.start,
                        StepKind.WAKE_BAND,
                        "wake_band.sensor_swap",
                        "high",
                        facts,
                        target_f=facts["setpoint"],
                        mode=seg.mode,
                    )
                else:
                    add(
                        seg.start,
                        StepKind.WAKE_BAND,
                        "wake_band.default",
                        "high",
                        facts,
                        target_f=facts["setpoint"],
                        mode=seg.mode,
                    )
            elif _starts_at(snap, seg.start, snap.sleep_time, wake=False) and seg.asleep:
                if snap.sleep_sensor_label:
                    facts.update({"sensor": snap.sleep_sensor_label, "wake": _next_wake(snap, seg.start)})
                    add(
                        seg.start,
                        StepKind.SLEEP_BAND,
                        "sleep_band.sensor_swap",
                        "high",
                        facts,
                        target_f=facts["setpoint"],
                        mode=seg.mode,
                    )
                else:
                    add(
                        seg.start,
                        StepKind.SLEEP_BAND,
                        "sleep_band.default",
                        "high",
                        facts,
                        target_f=facts["setpoint"],
                        mode=seg.mode,
                    )
        if prev.mode != seg.mode and seg.occupancy in ("home", "guest"):
            # The day plan changes with the new calendar day; CA applies it when that day's schedule starts.
            at = seg.start
            if minute == time(0, 0) and snap.wake_time is not None:
                at = datetime.combine(seg.start.date(), snap.wake_time, tzinfo=seg.start.tzinfo)
                if snap.sleep_plan is not None:
                    at = _next_wake(snap, seg.start) or seg.start
            if at > now:
                add(
                    at,
                    StepKind.MODE_CHANGE,
                    "mode_change",
                    "medium",
                    {"t": at, "old": prev.mode, "new": seg.mode},
                    mode=seg.mode,
                )

    # occupancy hold (now)
    if segments and segments[0].occupancy in ("away", "vacation"):
        seg = segments[0]
        key = "occupancy_setback.vacation" if seg.occupancy == OCCUPANCY_VACATION else "occupancy_setback.away"
        # Issue #1404: the step names the away/vacation band itself. A time-of-use bank laid over this segment
        # (overlay tou_cool / tou_heat) is what the house is held to until the high-cost period starts, and the plan
        # list's "Now" row says so; calling the bank edge (e.g. 60-77 F) "the away band" contradicted it.
        _tou = seg.overlay in ("tou_cool", "tou_heat")
        add(
            now,
            StepKind.SETBACK_START,
            key,
            "high",
            {
                "t": now,
                "floor": seg.base_floor if _tou else seg.floor,
                "ceiling": seg.base_ceiling if _tou else seg.ceiling,
            },
        )

    # pre-cool / TOU
    # The weather pre-cool is a home-band action: an empty house (away today, vacation always) is held at its setback by
    # the engine's occupancy gate, so promising "CA pre-cools" there would be a step CA never performs. (TOU banking has
    # its own away/vacation path, apply_tou_away_vacation_precondition, so it stays.)
    if (
        snap.pre_cool_trigger is not None
        and snap.pre_cool_target is not None
        and snap.pre_cool_trigger > now
        and _occupancy_for(snap, snap.pre_cool_trigger) in ("home", "guest")
    ):
        add(
            snap.pre_cool_trigger,
            StepKind.PRECOOL_START,
            "pre_cool_start.weather",
            _confidence_from("medium", rates.hvac_grade if rates else "low"),
            {"t": snap.pre_cool_trigger, "target": snap.pre_cool_target, "cause": "weather_trend"},
            target_f=snap.pre_cool_target,
            mode="cool",
        )
    if (
        snap.tou_precondition_start is not None
        and snap.tou_precondition_start > now
        and snap.tou_target is not None
        and snap.tou_mode in ("cool", "heat")
    ):
        kind = StepKind.PRECOOL_START if snap.tou_mode == "cool" else StepKind.PREHEAT_START
        key = "pre_cool_start.tou" if snap.tou_mode == "cool" else "pre_heat_start.tou"
        add(
            snap.tou_precondition_start,
            kind,
            key,
            "high",
            {
                "t": snap.tou_precondition_start,
                "target": snap.tou_target,
                "start": snap.tou_schedule_start,
                "cause": "tou",
            },
            target_f=snap.tou_target,
            mode=snap.tou_mode,
        )

    for early_at, ready_at, early_mode, early_target in snap.early_starts:
        if early_at > now:
            add(
                early_at,
                StepKind.PRECOOL_START if early_mode == "cool" else StepKind.PREHEAT_START,
                f"pre_{early_mode}_start.early",
                "medium",
                {"t": early_at, "target": early_target, "ready": ready_at},
                target_f=early_target,
                mode=early_mode,
            )

    if snap.arrival is not None:  # Issue #1981: nobody is home, but somebody is expected
        for at, edge in ((snap.arrival[0], "start"), (snap.arrival[2], "end")):
            aseg = index.at(at) if now < at < end else None
            if aseg is not None:
                add(
                    at,
                    StepKind.SETPOINT_CHANGE,
                    f"setpoint_change.arrival_{edge}",
                    "medium",
                    {"t": at, "ready": snap.arrival[1], "floor": aseg.floor, "ceiling": aseg.ceiling},
                    mode=aseg.mode,
                )

    # R3b: the three automation-executed actions Next Automation lists that earlier kinds do not cover.
    fan = {"whole_house_fan": "whole-house fan", "hvac_fan": "HVAC fan"}.get(snap.fan_mode)
    if (
        snap.occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION)
        and snap.tou_av_start is not None
        and snap.tou_av_end is not None
        and snap.tou_av_expansion_f
        and snap.tou_av_end > snap.tou_av_start
        and snap.tou_av_end > now
    ):
        # Issue #1404 (mirror): inside the widened period the start is behind but the return at its end is still ahead,
        # so the plan keeps that step (it used to drop both once the period began).
        # Issue #1984: the band after the period is read at its end: a period set to Off holds the band during it.
        aseg = index.at(snap.tou_av_end) or index.at(max(snap.tou_av_start, now))
        day_mode, widen_ceiling, tou_edge = "", True, None
        if aseg is not None:
            day_mode = snap.day_modes.get(snap.tou_av_start.date(), aseg.mode)
            widen_ceiling = day_mode != "heat"
            setback_edge = aseg.ceiling if widen_ceiling else aseg.floor
            if snap.tou_av_band is not None:
                tou_edge = snap.tou_av_band[1 if widen_ceiling else 0]
            else:
                tou_edge = setback_edge + (snap.tou_av_expansion_f if widen_ceiling else -snap.tou_av_expansion_f)
            if abs(tou_edge - setback_edge) < 0.05:
                tou_edge = None  # held at a safe temperature before, during and after: nothing changes, no step
        if aseg is not None and tou_edge is not None:
            label = "vacation" if snap.occupancy_mode == OCCUPANCY_VACATION else "away"
            if snap.tou_av_start > now:
                add(
                    snap.tou_av_start,
                    StepKind.SETPOINT_CHANGE,
                    "setpoint_change.tou_expansion_start",
                    "medium",
                    {
                        "t": snap.tou_av_start,
                        "occupancy": label,
                        "edge": tou_edge,
                        "end": snap.tou_av_end,
                        "side": "ceiling" if widen_ceiling else "floor",
                    },
                    target_f=tou_edge,
                    mode=day_mode,
                )
            add(
                snap.tou_av_end,
                StepKind.SETPOINT_CHANGE,
                "setpoint_change.tou_expansion_end",
                "medium",
                {"t": snap.tou_av_end, "occupancy": label, "floor": aseg.floor, "ceiling": aseg.ceiling},
                target_f=aseg.ceiling if widen_ceiling else aseg.floor,
                mode=day_mode,
            )
    # Issue #1984 (part B): a "Lower" high-cost period at home lowers heating (raises cooling) for its hours.
    # Data-driven: a step only where the engine's own band (``band_at``) carries the lowered context, so a period
    # that changes nothing (Away, an off day, a band already at the safety limit) has none. The start drops once
    # behind; the end stays while ahead. Part C: a period set to Off (context ``tou_peak_off``, the edge held at the
    # safe temperature) gets its own start step; the end step is shared.
    for peak_start, peak_end in snap.tou_peaks:
        if peak_end <= now or peak_end <= peak_start:
            continue
        pseg = index.at(max(peak_start, now))
        if (
            pseg is None
            or pseg.context not in ("tou_peak_lower", "tou_peak_off")
            or (pseg.occupancy not in ("home", "guest") and not _arriving(snap, max(peak_start, now)))
        ):
            continue
        side = "ceiling" if pseg.mode == "cool" else "floor"
        fam = "cool" if side == "ceiling" else "heat"
        lowered = pseg.ceiling if side == "ceiling" else pseg.floor
        off_part = "off_" if pseg.context == "tou_peak_off" else ""
        if peak_start > now:
            add(
                peak_start,
                StepKind.SETPOINT_CHANGE,
                f"setpoint_change.tou_peak_{off_part}{fam}_start",
                "medium",
                {"t": peak_start, "edge": lowered, "end": peak_end},
                target_f=lowered,
                mode=pseg.mode,
            )
        after = index.at(peak_end) if peak_end < end else None
        if after is not None and after.start >= peak_end:
            back = after.ceiling if side == "ceiling" else after.floor
            add(
                peak_end,
                StepKind.SETPOINT_CHANGE,
                f"setpoint_change.tou_peak_{fam}_end",
                "medium",
                {"t": peak_end, "edge": back},
                target_f=back,
                mode=pseg.mode,
            )
    # Issue #2004: a comfort period's start and end, where the home is occupied and awake then (otherwise the wake-up,
    # bedtime or Away step already says what happens). A period that starts as another ends has only its start.
    period_starts = {start for start, _end, _name in snap.comfort_periods}
    for period_start, period_end, period_name in snap.comfort_periods:
        for at, edge in ((period_start, "start"), (period_end, "end")):
            period_seg = index.at(at) if now < at < end else None
            if period_seg is None or period_seg.asleep or period_seg.occupancy not in ("home", "guest"):
                continue
            if edge == "end" and at in period_starts:
                continue
            add(
                at,
                StepKind.SETPOINT_CHANGE,
                f"setpoint_change.comfort_period_{edge}",
                "medium",
                {"t": at, "name": period_name, "floor": period_seg.floor, "ceiling": period_seg.ceiling},
                mode=period_seg.mode,
            )
    if snap.briefing_time is not None:
        for offset in (0, 1):
            at = datetime.combine(now.date() + timedelta(days=offset), snap.briefing_time, tzinfo=now.tzinfo)
            if now < at < end:
                add(at, StepKind.BRIEFING_SEND, "briefing_send.default", "high", {"t": at})
    if snap.ceiling_breach is not None and snap.ceiling_breach > now:
        cseg = index.at(snap.ceiling_breach)
        if cseg is not None:
            add(
                snap.ceiling_breach,
                StepKind.CEILING_GUARD,
                "ceiling_guard.default",
                "medium",
                {"t": snap.ceiling_breach, "ceiling": cseg.ceiling},
                target_f=cseg.ceiling,
                mode="cool",
            )
    if (
        fan
        and not snap.humid_air_blocks
        and snap.nat_vent_predicted_start is not None
        and snap.nat_vent_predicted_start > now
    ):
        _idle_on = snap.nat_vent_predicted_fan_starts_at  # Issue #1876: the night start that begins idle
        if _idle_on is None:
            add(
                snap.nat_vent_predicted_start,
                StepKind.NAT_VENT_START,
                "natvent_start.predicted",
                "medium",
                {"t": snap.nat_vent_predicted_start, "fan": fan, "cause": "engine_prediction"},
            )
        else:
            add(
                snap.nat_vent_predicted_start,
                StepKind.NAT_VENT_START,
                "natvent_start.predicted_idle",
                "medium",
                {
                    "t": snap.nat_vent_predicted_start,
                    "fan": fan,
                    "on": _idle_on,
                    "room": "the house" if snap.sleep_room == "house" else "the bedroom",
                    "cause": "engine_prediction",
                },
                target_f=_idle_on,
            )

    # window periods (you) and the fan session they allow (ca)
    for cand in candidates:
        if not cand.accepted:
            continue
        key = {"planned": "windows_open.planned", "free_cooling": "windows_open.free_cooling"}.get(
            cand.kind, "windows_open.free_heating"
        )
        conf = cand.confidence
        open_facts = {
            "t": cand.start,
            "end": cand.end,
            "delta": cand.outdoor_delta_f,
            "kind": cand.kind,
            "hvac_saved_min": None if cand.hvac_saved_min is None else round(cand.hvac_saved_min, 1),
        }
        oid = None if cand.kind == "open_now" else add(cand.start, StepKind.WINDOWS_OPEN, key, conf, open_facts)
        close_key = {
            "outdoor_rise": "windows_close.outdoor_rise",
            "comfort_edge": "windows_close.comfort_edge",
            "planned_end": "windows_close.planned_end",
            "horizon": "windows_close.horizon",
            "bedtime": "windows_close.bedtime",
        }[cand.end_reason]
        edge_val = _edge_toward(final, cand)
        add(
            cand.end,
            StepKind.WINDOWS_CLOSE,
            close_key,
            conf,
            {"t": cand.end, "edge": edge_val, "reason": cand.end_reason},
        )
        running = cand.kind == "open_now" and snap.nat_vent_active
        promise_start = bool(oid) and not snap.humid_air_blocks  # Issue #1692: no fan start promised into humid air
        if fan and (promise_start or running):
            if promise_start:
                add(
                    cand.start,
                    StepKind.NAT_VENT_START,
                    "natvent_start",
                    _confidence_from(conf, "medium"),
                    {"t": cand.start, "fan": fan},
                    after=oid,
                )
            add(
                cand.end,
                StepKind.NAT_VENT_STOP,
                "natvent_stop",
                _confidence_from(conf, "medium"),
                {"t": cand.end, "fan": fan},
            )

    # override / grace: steps inside the hold wait; the engine resumes the schedule at the end
    hold_until: datetime | None = None
    if (snap.manual_override_active or snap.grace_active) and snap.grace_end is not None and snap.grace_end > now:
        hold_until = snap.grace_end
        hold_seg = index.at(hold_until)
        if hold_seg is not None:
            add(
                hold_until,
                StepKind.RESUME_SCHEDULE,
                "resume_schedule",
                "high",
                {"t": hold_until, "floor": hold_seg.floor, "ceiling": hold_seg.ceiling},
            )
    steps = _apply_holds(steps, snap, hold_until, unit, dropped)
    steps.sort(key=lambda s: (s.ts, 0 if s.actor == Actor.CA else 1, s.kind.value))

    # predicted path
    path, source = _choose_path(snap, accepted, final)
    runs = tuple(predicted_runs(final, rates)) if final is not None and rates is not None else ()
    summary_msgs = _summary(snap, index, candidates, accepted, runs, path, unit, end, dropped)

    conf = "low"
    if rates is not None:
        conf = _confidence_from(rates.hvac_grade if rates.hvac_grade != "none" else "low", "high")
    band = tuple((s.start, round(s.floor, 1), round(s.ceiling, 1), s.context) for s in segments)
    hourly_min: dict[datetime, float] = {}
    for st in final.steps if final is not None else ():
        if st.hvac_min > 0:
            h0 = (st.ts - timedelta(minutes=SIM_STEP_MINUTES)).replace(minute=0, second=0, microsecond=0)
            hourly_min[h0] = hourly_min.get(h0, 0.0) + st.hvac_min
    points = [PathPoint(t, v) for t, v in path]
    for sensor, pts in snap.sensor_paths.items():
        points.extend(PathPoint(t, v, sensor, snap.sensor_path_model) for t, v in pts)
    points.sort(key=lambda p: (p.sensor, p.ts))
    return DetailedTimeline(
        schema_version=TIMELINE_SCHEMA_VERSION,
        zone=snap.zone,
        generated_at=now,
        day=now.date(),
        horizon_end=end,
        steps=tuple(steps),
        path=tuple(points),
        latched=False,
        regen_reason=_regen_text(regenerated_for),
        path_source=source,
        band=band,
        runs=runs,
        candidates=tuple(candidates),
        summary=tuple(_en(m) for m in summary_msgs),
        summary_msgs=tuple(summary_msgs),
        grade=conf,
        hvac_minutes=final.hvac_minutes if final is not None else None,
        dropped=tuple(dropped),
        hvac_hourly=tuple(sorted(hourly_min.items())),
        generation=generation,
        regenerated_for=tuple(regenerated_for),
        days=tuple(dict(d) for d in snap.plan_days),
    )


def _regen_text(reasons: Sequence[str]) -> str | None:
    """None for the first timeline of a day (``first`` / ``new_day``); else the comma-joined reasons."""
    shown = [r for r in reasons if r not in ("first", "new_day")]
    return ",".join(shown) if shown else None


def _starts_at(snap: TimelineSnapshot, at: datetime, fixed: time | None, *, wake: bool) -> bool:
    """``at`` is a wake-up (``wake``) or bedtime: the fixed time, or with an awake schedule that date's own."""
    if snap.sleep_plan is not None:
        return at == (snap.sleep_plan.last_wake(at) if wake else snap.sleep_plan.last_bed(at))
    return fixed is not None and at.time().replace(second=0, microsecond=0) == fixed


def _next_wake(snap: TimelineSnapshot, after: datetime) -> datetime | None:
    if snap.sleep_plan is not None:
        return snap.sleep_plan.next_wake(after)
    if snap.wake_time is None:
        return None
    cand = datetime.combine(after.date(), snap.wake_time, tzinfo=after.tzinfo)
    return cand if cand > after else cand + timedelta(days=1)


def _edge_toward(final: Sim | None, cand: WindowCandidate) -> float | None:
    if final is None:
        return None
    for st in final.steps:
        if abs((st.ts - cand.end).total_seconds()) <= SIM_STEP_MINUTES * 60:
            return st.seg.floor if cand.end_reason == "comfort_edge" else st.seg.ceiling
    return None


def _apply_holds(
    steps: list[TimelineStep],
    snap: TimelineSnapshot,
    hold_until: datetime | None,
    unit: str,
    dropped: list[str],
) -> list[TimelineStep]:
    """Steps inside an override/grace (or while a door pauses CA) are marked held, with the sentence to say so."""
    out: list[TimelineStep] = []
    for s in steps:
        ca_band = s.kind in (StepKind.WAKE_BAND, StepKind.SLEEP_BAND, StepKind.PRECOOL_START, StepKind.PREHEAT_START)
        text, hold, msg = s.text, None, s.msg
        base = s.msg if s.msg is not None else s.text
        if (
            hold_until is not None
            and s.ts < hold_until
            and s.kind != StepKind.RESUME_SCHEDULE
            and (s.actor == Actor.CA and ca_band)
        ):
            try:
                msg = sentence_msg("held.suffix", unit, ref=snap.now, base=base, until=hold_until)
                text, hold = _en(msg), "held.suffix"
            except MissingFact:
                dropped.append("held.suffix")
        elif snap.paused_by_door and s.actor == Actor.CA and ca_band and s.ts - snap.now < timedelta(hours=1):
            msg = sentence_msg("held.pause", unit, base=base)
            text, hold = _en(msg), "held.pause"
        if hold:
            s = replace(s, text=text, msg=msg, meta={**s.meta, "status": "held", "hold": hold})
        out.append(s)
    return out


def _choose_path(
    snap: TimelineSnapshot, accepted: Sequence[Span], final: Sim | None
) -> tuple[list[tuple[datetime, float]], str]:
    planned = [(a, b) for _k, a, b in _planned_spans(snap, timeline_end(snap))]
    # the v3 path models today's window plan only: tomorrow's period (R3b) does not make it a different plan
    today = snap.now.date()
    same_as_v3 = sorted(sp for sp in accepted if sp[0].date() == today) == sorted(
        sp for sp in planned if sp[0].date() == today
    )
    if snap.selected_path and same_as_v3:  # the occupant chose another model for the display (Settings)
        return list(snap.selected_path), snap.selected_path_model
    if snap.path_fn is not None:
        try:
            pts = snap.path_fn(list(accepted))
        except Exception:  # noqa: BLE001 - a broken path callback degrades to the next source, never the timeline
            _LOGGER.debug("timeline path_fn failed", exc_info=True)
            pts = None
        if pts:
            return list(pts), "v3" if same_as_v3 else "v3_replanned"
    if snap.v3_path and same_as_v3:
        return list(snap.v3_path), "v3"
    if final is not None:
        return [(s.ts, round(s.temp, 1)) for s in final.steps], "sim"
    return [], "none"


def _summary(
    snap: TimelineSnapshot,
    index: _SegmentIndex,
    candidates: Sequence[WindowCandidate],
    accepted: Sequence[Span],
    runs: Sequence[PredictedRun],
    path: Sequence[tuple[datetime, float]],
    unit: str,
    end: datetime,
    dropped: list[str],
) -> list[i18n.Msg]:
    lines: list[i18n.Msg] = []
    hours = TIMELINE_HORIZON_HOURS
    try:
        if accepted:
            lines.append(sentence_msg("summary.windows_open", unit, ref=snap.now, count=len(accepted), hours=hours))
        elif candidates or snap.thermal_model is not None:
            lines.append(sentence_msg("summary.windows_closed", unit, hours=hours, checked=len(candidates)))
    except MissingFact:
        dropped.append("summary")
    shown = [r for r in runs if r.start < snap.now + timedelta(hours=24)][:SUMMARY_MAX_RUNS]
    for r in shown:
        key = "run.heat" if r.mode == "heat" else "run.cool"
        seg = index.at(r.start)
        edge = None if seg is None else (seg.floor if r.mode == "heat" else seg.ceiling)
        try:
            lines.append(sentence_msg(key, unit, ref=snap.now, minutes=r.minutes, start=r.start, end=r.end, edge=edge))
        except MissingFact:
            dropped.append(key)
    if path and (snap.forecast_age_h is None or snap.forecast_age_h <= FORECAST_MAX_AGE_H):
        day_pts = [(t, v) for t, v in path if 9 <= t.hour < 20 and t.date() == snap.now.date()]
        if day_pts:
            t, v = max(day_pts, key=lambda p: p[1])
            lines.append(sentence_msg("peak.warmest", unit, ref=snap.now, temp=v, t=t))
    return lines


# ---------------------------------------------------------------------------
# Latch and regeneration
# ---------------------------------------------------------------------------


def _forecast_signature(snap: TimelineSnapshot) -> list[tuple[float, float]]:
    return sorted((d.timestamp(), float(v)) for d, v in snap.hourly if d.tzinfo is not None)


def forecast_shift(
    old: Sequence[tuple[float, float]], new: Sequence[tuple[float, float]], now: datetime
) -> tuple[float, float]:
    """``(mean |change| over the next 12 h, largest change of the next-24-h high or low)`` between two forecasts."""
    if not old or not new:
        return 0.0, 0.0
    t0 = now.timestamp()
    diffs = []
    for h in range(1, 13):
        t = t0 + 3600 * h
        a, b = _interp(old, t), _interp(new, t)
        if a is not None and b is not None:
            diffs.append(abs(b - a))
    mean = sum(diffs) / len(diffs) if diffs else 0.0

    def hi_lo(pts: Sequence[tuple[float, float]]) -> tuple[float, float] | None:
        win = [v for t, v in pts if t0 <= t <= t0 + 86400]
        return (max(win), min(win)) if win else None

    a24, b24 = hi_lo(old), hi_lo(new)
    peak = max(abs(a24[0] - b24[0]), abs(a24[1] - b24[1])) if a24 and b24 else 0.0
    return mean, peak


@dataclass(frozen=True)
class PlanSignature:
    """What a latched timeline was built from; a material change to any of it regenerates."""

    day_type: str
    hvac_mode: str
    windows_recommended: bool
    occupancy: str
    fan_mode: str
    bands: tuple[tuple[float, float, float], ...]  # (segment start epoch, floor, ceiling)
    horizon_end: float  # epoch: bands are only comparable inside both horizons
    paused_by_door: bool
    override: bool
    grace: bool
    automation_enabled: bool
    windows_span: tuple[str, str] | None
    forecast: tuple[tuple[float, float], ...]
    # Issue #1544: the families the zone serves; a lockout or season change regenerates (reason "zone") even when the
    # day mode stays the same (a heat day whose cooling locks out drops tonight's pre-cool / ceiling-guard steps).
    can_heat: bool = True
    can_cool: bool = True

    @classmethod
    def of(cls, snap: TimelineSnapshot, segments: Sequence[Segment]) -> PlanSignature:
        # Issue #1483: only the promised 48 h count; a band change in the outlook (day 5's mode after a new daily
        # forecast) never regenerates the promised plan: outlook steps are rebuilt every cycle anyway
        cut = promise_end(snap.now)
        segments = [sg for sg in segments if sg.start < cut]
        today_mode = snap.day_modes.get(snap.now.date(), "")
        span = None
        if snap.windows_recommended and snap.window_open_time and snap.window_close_time:
            span = (snap.window_open_time.isoformat(), snap.window_close_time.isoformat())
        return cls(
            snap.day_type,
            today_mode,
            bool(snap.windows_recommended),
            snap.occupancy_mode,
            snap.fan_mode,
            tuple((s.start.timestamp(), round(s.base_floor, 1), round(s.base_ceiling, 1)) for s in segments),
            min(segments[-1].end, cut).timestamp() if segments else snap.now.timestamp(),
            bool(snap.paused_by_door),
            bool(snap.manual_override_active),
            bool(snap.grace_active),
            bool(snap.automation_enabled),
            span,
            tuple(_forecast_signature(snap)),
            bool(snap.can_heat),
            bool(snap.can_cool),
        )


def material_changes(old: PlanSignature, new: PlanSignature, now: datetime) -> list[str]:
    """Why a latched plan must be regenerated, as stable reason codes (empty = keep the latched steps).

    "Material" (documented in docs/operation-timeline-spec.md): a classification change (day type, mode, windows
    recommendation or span), a setpoint or band change (any segment edge moves >= 0.5 F, a segment appears or goes),
    an occupancy change, a fan-mode change, a sensor-driven pause starting or ending, an override or grace starting or
    ending, automation switched on or off, the zone's served families changing (Issue #1544, "zone"), or the forecast
    moving by more than N (mean change of the next 12 h >= 2 F, or the next-24-h high or low moved >= 3 F).
    """
    reasons: list[str] = []
    if (old.day_type, old.hvac_mode) != (new.day_type, new.hvac_mode):
        reasons.append("classification")
    elif old.windows_recommended != new.windows_recommended or old.windows_span != new.windows_span:
        reasons.append("window_plan")
    if old.occupancy != new.occupancy:
        reasons.append("occupancy")
    if old.fan_mode != new.fan_mode:
        reasons.append("fan_mode")
    if _bands_differ(old.bands, new.bands, now.timestamp(), min(old.horizon_end, new.horizon_end)):
        reasons.append("band")
    if old.paused_by_door != new.paused_by_door:
        reasons.append("pause")
    if (old.override, old.grace) != (new.override, new.grace):
        reasons.append("override")
    if old.automation_enabled != new.automation_enabled:
        reasons.append("automation")
    if (old.can_heat, old.can_cool) != (new.can_heat, new.can_cool):
        reasons.append("zone")
    mean, peak = forecast_shift(old.forecast, new.forecast, now)
    if mean >= MATERIAL_FORECAST_MEAN_F or peak >= MATERIAL_FORECAST_PEAK_F:
        reasons.append("forecast")
    return reasons


def _band_in_force(bands: Sequence[tuple[float, float, float]], t: float) -> tuple[float, float] | None:
    best = None
    for start, lo, hi in bands:
        if start <= t:
            best = (lo, hi)
        else:
            break
    return best


def _bands_differ(
    old: Sequence[tuple[float, float, float]],
    new: Sequence[tuple[float, float, float]],
    now_ts: float,
    horizon_ts: float,
) -> bool:
    """True when the band in force differs by >= 0.5 F at any boundary of either list that is still ahead.

    Each list is anchored at its own generation time, so they are compared as functions of time: at every segment
    start of the NEW list (including its first, which is "now") against the OLD list's value at the same instant, and
    at every segment start of the OLD list that is still in the future against the NEW list. A boundary that merely
    slid into the past is therefore not a change.
    """
    probes = {t for t, _l, _h in new if t < horizon_ts} | {t for t, _l, _h in old if now_ts <= t < horizon_ts}
    for t in sorted(probes):
        a, b = _band_in_force(old, t), _band_in_force(new, t)
        if a is None or b is None:
            if (a is None) != (b is None) and t >= now_ts:
                return True
            continue
        if abs(a[0] - b[0]) >= MATERIAL_BAND_SHIFT_F or abs(a[1] - b[1]) >= MATERIAL_BAND_SHIFT_F:
            return True
    return False


@dataclass(frozen=True)
class LatchOutcome:
    timeline: DetailedTimeline
    regenerated: bool
    reasons: tuple[str, ...]


class TimelineLatch:
    """The per-day latch: the day's steps are generated once and kept; only a material change regenerates them.

    Each cycle ``update`` rebuilds a candidate from the fresh snapshot (cheap). If nothing material changed, the latched
    steps stay exactly as promised, except that a window period's close can move EARLIER (the occupant is never told
    to leave windows open longer than first said); the predicted path, runs, band and summary are always the fresh
    ones. A new local day, or a material change, replaces the latched timeline and bumps ``generation``.
    """

    def __init__(self) -> None:
        self._day: date | None = None
        self._timeline: DetailedTimeline | None = None
        self._signature: PlanSignature | None = None
        self._generation = 0

    @property
    def timeline(self) -> DetailedTimeline | None:
        return self._timeline

    def amend(self, fn: Callable[[DetailedTimeline], DetailedTimeline]) -> DetailedTimeline | None:
        """Replace the held timeline with ``fn(timeline)``: a pure advisory transformer (R6: ``apply_night_strategy``).

        The signature and generation are untouched, so an amendment never counts as a plan change; the next
        ``update`` keeps the amended steps (they are latched like any other) and the caller re-applies its transformer
        after every update to refresh what the fresh build replaces (the predicted path)."""
        if self._timeline is None:
            return None
        self._timeline = fn(self._timeline)
        return self._timeline

    def update(self, snap: TimelineSnapshot, *, force: str | None = None) -> LatchOutcome:
        snap = zone_masked(snap)  # Issue #1542: the signature sees the modes the zone actually runs
        end = timeline_end(snap)
        segments = build_segments(snap, end)
        sig = PlanSignature.of(snap, segments)
        reasons: list[str] = []
        if self._timeline is None or self._day != snap.now.date():
            reasons = ["new_day" if self._timeline is not None else "first"]
        elif force:
            reasons = [force]
        elif self._signature is not None:
            reasons = material_changes(self._signature, sig, snap.now)
        if reasons:
            self._generation += 1
            tl = replace(build_timeline(snap, generation=self._generation, regenerated_for=reasons), latched=True)
            self._day, self._timeline, self._signature = snap.now.date(), tl, sig
            return LatchOutcome(tl, True, tuple(reasons))
        assert self._timeline is not None
        fresh = build_timeline(snap, generation=self._generation, regenerated_for=self._timeline.regenerated_for)
        kept = _merge_latched(self._timeline, fresh, snap.now, snap.unit)
        self._timeline = kept
        return LatchOutcome(kept, False, ())


# Steps whose time is the engine's live answer each cycle (a rescheduled pre-cool, the plan's ceiling breach, the
# nat-vent start prediction, the grace end): the latch takes the fresh ones, as every surface did before R3b.
LIVE_KINDS = frozenset(
    {StepKind.PRECOOL_START, StepKind.PREHEAT_START, StepKind.CEILING_GUARD, StepKind.RESUME_SCHEDULE}
)


# Issue #1404 (mirror): the away/vacation high-cost widening follows the live TOU resolution, which can appear after the
# plan was latched (an occupancy change regenerates the plan before the next resolution names the window).
_LIVE_REASONS = frozenset(
    {
        "natvent_start.predicted",
        "natvent_start.predicted_idle",
        "setpoint_change.tou_expansion_start",
        "setpoint_change.tou_expansion_end",
        "setpoint_change.arrival_start",  # Issue #1981: follows the live window
        "setpoint_change.arrival_end",
        "setpoint_change.comfort_period_start",  # Issue #2004: follows the live schedule
        "setpoint_change.comfort_period_end",
        "setpoint_change.tou_peak_heat_start",  # Issue #1984: the period follows the live schedule reader
        "setpoint_change.tou_peak_heat_end",
        "setpoint_change.tou_peak_cool_start",
        "setpoint_change.tou_peak_cool_end",
        "setpoint_change.tou_peak_off_heat_start",  # Issue #1984 (part C): a period set to Off
        "setpoint_change.tou_peak_off_cool_start",
    }
)


def _arriving(snap: TimelineSnapshot, at: datetime) -> bool:
    """Whether an arrival window (Issue #1981) keeps the empty house as if somebody were home at ``at``."""
    return snap.arrival is not None and snap.arrival[0] <= at < snap.arrival[2]


def _is_live(step: TimelineStep) -> bool:
    return step.kind in LIVE_KINDS or step.reason in _LIVE_REASONS


def _refresh_open_until(steps: list[TimelineStep], now: datetime, unit: str) -> list[TimelineStep]:
    """A window-open step's "until about X" always names the CURRENT close of its period (Issue #1230 X6).

    The latch keeps an open step as first promised (and marks it done once it is past), but a close may move earlier
    afterwards (the plan's ODE cutoff arrives at a later cycle). Without this the done step still read "until about
    4:46 PM" while the close step and the briefing said 11:00 AM: one list, two stories. Only the sentence and its
    ``end`` fact change; the step's time, id and status are untouched."""
    out: list[TimelineStep] = []
    for i, s in enumerate(steps):
        if s.kind == StepKind.WINDOWS_OPEN and "end" in s.facts and s.reason in SENTENCES:
            close = next((c for c in steps[i + 1 :] if c.kind == StepKind.WINDOWS_CLOSE and c.ts > s.ts), None)
            if close is not None and s.facts.get("end") != _jsonable(close.ts):
                facts = {**s.facts, "t": s.ts, "end": close.ts}
                msg: i18n.Msg | None
                try:
                    msg = sentence_msg(s.reason, unit, ref=now, **facts)
                    text = _en(msg)
                except MissingFact:
                    msg, text = s.msg, s.text
                s = replace(s, text=text, msg=msg, meta={**s.meta, "facts": {**s.facts, "end": _jsonable(close.ts)}})
        out.append(s)
    return out


def _move_natvent_stops(
    steps: list[TimelineStep], fresh: DetailedTimeline, moved: Mapping[datetime, datetime]
) -> list[TimelineStep]:
    """A nat-vent stop follows its window close when the latch moves that close earlier (Issue #1439, the #1436 mirror).

    ``build_timeline`` emits the fan session's stop at the same instant as its period's close. The latch let the close
    move earlier but kept the stop as first promised, so the list read "9:50 AM: close the windows" then "10:00 AM: CA
    stops the whole-house fan as the window period ends", and the chart's nat-vent strip ran past the close. The stop
    takes the fresh plan's stop at the new close time (same sentence table); without one it is left as it was.
    """
    if not moved:
        return steps
    fresh_stops = {f.ts: f for f in fresh.steps if f.kind == StepKind.NAT_VENT_STOP}
    present = {s.id for s in steps}
    out: list[TimelineStep] = []
    for s in steps:
        new_ts = moved.get(s.ts) if s.kind == StepKind.NAT_VENT_STOP else None
        if new_ts is not None and new_ts in fresh_stops and s.status != "done":
            repl = fresh_stops[new_ts]
            if repl.id in present and repl.id != s.id:
                continue  # the plan already holds the stop at the new close: drop the stale one
            s = repl
        out.append(s)
    return out


def _merge_latched(
    latched: DetailedTimeline, fresh: DetailedTimeline, now: datetime, unit: str = "fahrenheit"
) -> DetailedTimeline:
    """Latched steps kept as promised (past ones marked done); a window close may only move EARLIER.

    Path, runs, band, candidates and summary are always the fresh ones: only the step list is latched.
    Issue #1483: only the PROMISED steps are latched, those before ``promise_end(latched.generated_at)``; every step
    after that point is the fresh plan's (the outlook, rebuilt from the newest forecast each cycle).
    """
    cut = promise_end(latched.generated_at)
    fresh_closes = [f for f in fresh.steps if f.kind == StepKind.WINDOWS_CLOSE and f.ts >= now]
    window_kinds = (StepKind.WINDOWS_OPEN, StepKind.WINDOWS_CLOSE)
    latched_window_ts = sorted(w.ts for w in latched.steps if w.kind in window_kinds)
    used: set[int] = set()
    moved: dict[datetime, datetime] = {}  # latched close time -> the earlier close that replaced it
    steps: list[TimelineStep] = []
    for s in latched.steps:
        if s.meta.get("source_module") == "night_strategy":
            continue  # R6: night strategy steps are re-applied by the caller after every update, never latched
        if s.ts >= cut:
            continue  # Issue #1483: the outlook is never latched (added from the fresh plan below)
        if _is_live(s) and s.ts >= now:
            continue  # replaced below by the fresh answer
        if s.kind == StepKind.WINDOWS_CLOSE and s.ts >= now:
            # The replacement must close THIS period: strictly after the latched window step before it (its own open,
            # or the previous period's close for a period already open). Without that bound, tomorrow morning's close
            # was swapped for tonight's bedtime close (11.5 h earlier): the plan said "close the windows before you
            # turn in" twice and tomorrow's window period lost its close. A fresh close is used at most once.
            prev = max((t for t in latched_window_ts if t < s.ts), default=None)
            earlier = [
                f
                for f in fresh_closes
                if f.ts < s.ts
                and s.ts - f.ts <= timedelta(hours=12)
                and (prev is None or f.ts > prev)
                and id(f) not in used
            ]
            repl = min(earlier, key=lambda f: s.ts - f.ts, default=None)  # the nearest earlier close
            if repl is not None:
                used.add(id(repl))
                moved[s.ts] = repl.ts
                s = repl
        if s.ts < now and s.status == "planned":
            s = replace(s, meta={**s.meta, "status": "done"})
        steps.append(s)
    steps.extend(f for f in fresh.steps if _is_live(f) and now <= f.ts < cut)
    steps.extend(f for f in fresh.steps if f.ts >= cut and f.meta.get("source_module") != "night_strategy")
    steps = _move_natvent_stops(steps, fresh, moved)
    steps.sort(key=lambda s: (s.ts, 0 if s.actor == Actor.CA else 1, s.kind.value))
    steps = _refresh_open_until(steps, now, unit)
    return replace(
        fresh,
        generated_at=latched.generated_at,
        day=latched.day,
        steps=tuple(steps),
        latched=True,
        regen_reason=latched.regen_reason,
        generation=latched.generation,
        regenerated_for=latched.regenerated_for,
    )


def _register_night_sentences() -> None:
    """Plan section 9: the night strategy's sentences live in the one sentence table (R6 registration).

    ``night_strategy`` renders them itself (its temperatures are rounded to the half degree before conversion) and
    imports this module lazily, so the table is filled here once, at import, without a circular import."""
    from .night_strategy import NIGHT_SENTENCES  # noqa: PLC0415

    for key, ns_ in NIGHT_SENTENCES.items():
        if key not in SENTENCES:
            _REGISTERED_KEYS.add(key)
        SENTENCES.setdefault(
            key,
            Sentence(
                key,
                ns_.template,
                ns_.facts,
                ns_.source,
                ns_.guard,
                "advice only (DP-7): CA never starts a fan for a strategy; occupant steps only for an offered grade",
            ),
        )


try:
    _register_night_sentences()
except Exception:  # noqa: BLE001 - a broken prediction engine must cost the night plan, never the whole timeline
    _LOGGER.warning("night strategy sentences could not be registered; the night plan is off", exc_info=True)
