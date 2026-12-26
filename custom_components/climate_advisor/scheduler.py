"""Time-of-Use (TOU) scheduler — schedule storage/resolution + pre-conditioning phase
decision (Issue #786).

A stateless-helper module (the ``fan_lifecycle.py`` precedent: a dedicated module the
automation engine and coordinator *consult*, never merged into either). Owns:

- The ``Schedule`` record shape (up to 5 stored in ``config_entry.data["schedules"]`` —
  the cap is enforced by the config-flow layer, not here; see ``MAX_SCHEDULES``).
- ``resolve_active_schedules()`` — is a ``cost_period`` schedule covering *this instant*,
  and if so which cost tag? Absence of any covering schedule is implicit "normal" cost —
  there is no explicit "normal" tag (confirmed design decision).
- ``resolve_tou_phase()`` — the pre-conditioning decision: is an upcoming high-cost
  schedule close enough that the home should start banking toward the opposite comfort-
  band edge right now, using the learned thermal rate to size the lead time?

Root request (Issue #11 comment, DeppressedCabbage): pre-cool/pre-heat a few degrees
before a scheduled high electricity-rate window. This module generalizes that to
arbitrary day-of-week/time windows. The banking target is the home's own existing comfort-band edge (or the
sleep-window edge, if the pre-conditioning lead time overlaps the sleep schedule), and the lead time is
computed from the home's own learned thermal response rate. See ``docs/scheduler-spec.md``.

**Schedules may carry temperature fields (Issue #1984, owner decision 2026-12-22 — reverses the Issue #786
rule "schedules carry no temperature fields").** #786 kept every temperature off the schedule so the bank always
went to the comfort-band edge. Occupants with a high-cost period asked to pre-heat less than the whole comfort range
(Sergio, #1984: comfort 21-24 °C, pre-heat only to 22 °C), and the owner chose to put the numbers on each schedule so
a morning and an evening period can differ. A schedule may now carry ``preheat_max`` ("Pre-heat no higher than") and
``precool_min`` ("Pre-cool no lower than"): absolute temperatures in °F, blank = no limit (the #786 behaviour, byte
for byte). They only ever LIMIT the bank (``cap_bank_target()``); the bank never goes past the comfort-band edge. The
same record carries what happens DURING the period (#1984 part B): ``during_period`` Normal (default), Lower or
(part C) Off, and its ``lower_by_f`` amount (a °F difference, default 4 °F, used only by Lower). ``peak_at()`` reads
them for the instant asked; the band itself is lowered by ``automation.apply_tou_peak()`` (Lower), never past the
lowest safe temperature, or held at the safety limit by ``safety_hold`` (Off).

**Coast phase needs no code here (or anywhere) — confirmed, not assumed** (Issue #786
plan prerequisite check, ``tests/test_tou_precondition.py``): ``automation.py``'s
``_apply_comfort_band()`` issues a single-setpoint *threshold* command (a real thermostat
only acts once indoor crosses that edge), so once pre-conditioning stops being called,
the normal 30-minute cycle already re-arms exactly the right "coast until this edge"
command for free. This module therefore only ever needs to decide when to *start*
pre-conditioning — there is no ``COASTING`` state to model.

**Midnight/day-of-week resolution.** ``_compute_target_band_schedule()``
(``coordinator.py``) already solves midnight wraparound for a single wake/sleep pair via
an ``h_n = h + 24 if (night_owl and h < wake_h) else h`` numeric shift — but that idiom
alone is insufficient once day-of-week is added: shifting the hour by +24 silently
attributes the post-midnight portion to *whatever calendar day "now" is*, which is wrong
for a schedule like "Friday 11pm-1am" evaluated at 12:30am Saturday — the post-midnight
portion is still Friday's schedule. This module instead tests day-of-week membership
against two explicit calendar days (today and yesterday) rather than reusing the pure
numeric shift.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Iterable
from dataclasses import dataclass, fields, replace
from datetime import datetime, timedelta
from datetime import time as dt_time
from enum import Enum
from typing import Any

from . import i18n
from .automation import _in_sleep_window
from .comfort_periods import comfort_setting
from .const import (
    DEFAULT_COMFORT_COOL,
    DEFAULT_COMFORT_HEAT,
    DEFAULT_SETBACK_COOL,
    DEFAULT_SETBACK_HEAT,
    OCCUPANCY_VACATION,
    TOU_LOWER_BY_DEFAULT_F,
    TOU_LOWER_BY_MAX_F,
    TOU_LOWER_BY_MIN_F,
    TOU_SETBACK_PRECOND_MAX_DELTA_F,
    is_unavailable_state,
)
from .engine_inputs import DURING_LOWER, DURING_NORMAL, DURING_OFF, TOU_PEAK_NONE, TouPeak
from .nat_vent_gate import resolve_comfort_cool, resolve_comfort_heat
from .own_write_echo import resolve_step
from .setpoint_combinations import clamp_to_safety, safety_limits, vacation_edges
from .temperature import from_fahrenheit, to_fahrenheit
from .thermal_lead_time import compute_lead_minutes_from_rate

MAX_SCHEDULES = 5  # enforced by config_flow.py, not this module — see module docstring

ALL_DAYS = "all"
WEEKDAY_ABBREVS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")

COST_TAG_HIGH = "high"
COST_TAG_LOW = "low"

_LOGGER = logging.getLogger(__name__)

# Issue #1558: which days a schedule pre-conditions on. "both" (the default) is the behaviour before #1558.
APPLIES_TO_BOTH = "both"
APPLIES_TO_COOL = "cool"
APPLIES_TO_HEAT = "heat"
APPLIES_TO_VALUES = (APPLIES_TO_BOTH, APPLIES_TO_COOL, APPLIES_TO_HEAT)
# Issue #1565: the domains a schedule's enable entity may come from (on = the schedule applies).
CONDITION_ENTITY_DOMAINS = ("binary_sensor", "input_boolean", "switch")

# Issue #1984 (part B): what a schedule does during its high-cost period (``Schedule.during_period``). The form offers
# these; a stored value this build does not know (a later build's choice, after a downgrade) reads as Normal.
DURING_PERIOD_VALUES: tuple[str, ...] = (DURING_NORMAL, DURING_LOWER, DURING_OFF)  # Off: Issue #1984 part C
# Issue #1984: "If someone comes home during this period" (``Schedule.on_arrival``), used by Lower and Off.
ON_ARRIVAL_STAY = "stay"  # stay with the plan: Lower / Off until the period ends (the default)
ON_ARRIVAL_COMFORT = "comfort"  # the usual temperatures from the arrival to the period's end (peak_arrival.py)
ON_ARRIVAL_VALUES: tuple[str, ...] = (ON_ARRIVAL_STAY, ON_ARRIVAL_COMFORT)
# "Lower by" (a °F difference): how far a Lower period lowers heating (raises cooling). Default 4 °F (2.2 °C).
LOWER_BY_DEFAULT_F = TOU_LOWER_BY_DEFAULT_F
LOWER_BY_MIN_F = TOU_LOWER_BY_MIN_F
LOWER_BY_MAX_F = TOU_LOWER_BY_MAX_F

# Issue #1984: the schedule editor's limit warnings (strings.json options.error.<key>).
WARN_PREHEAT_LIMIT_LOW = "tou_preheat_limit_low"
WARN_PRECOOL_LIMIT_HIGH = "tou_precool_limit_high"

# Issues #1558/#1565: why a schedule was skipped this cycle -- one code each, worded once by schedule_skip_sentence().
SKIP_CONDITION_OFF = "condition_off"
SKIP_NOT_APPLIED_HEAT = "not_applied_heat"
SKIP_NOT_APPLIED_COOL = "not_applied_cool"

# Pre-conditioning lead-time bounds (Issue #786) — a distinct trigger from the ODE
# ceiling guard's own bounds (ode_ceiling_guard.py's _LEAD_MIN_FLOOR/_LEAD_MIN_CEIL),
# scoped independently since TOU banking and weather-driven proactive cooling are two
# separate reasons to pre-condition (see automation.py's resolve_pre_cool_modifier()
# docstring on why these stay architecturally separate).
_TOU_LEAD_MIN_FLOOR = 30.0
_TOU_LEAD_MIN_CEIL = 240.0
_TOU_LEAD_MIN_SAFETY_MULTIPLIER = 1.3
# Default when the "default_tou_lead_minutes" config key is absent (e.g. an entry
# created before Issue #797 added it) — kept in sync with const.py's
# DEFAULT_TOU_LEAD_MINUTES, which config_flow.py uses as the form's default.
_TOU_LEAD_MIN_FALLBACK = 45.0
# The same four numbers for the "Start early" lead (early_start.py): shortest, longest, no rate learned yet, margin.
TOU_LEAD_BOUNDS = (_TOU_LEAD_MIN_FLOOR, _TOU_LEAD_MIN_CEIL, _TOU_LEAD_MIN_FALLBACK, _TOU_LEAD_MIN_SAFETY_MULTIPLIER)

# How far ahead resolve_tou_phase() looks for an upcoming schedule start. Must be >=
# _TOU_LEAD_MIN_CEIL so the longest possible computed lead time is never missed.
_LOOKAHEAD = timedelta(minutes=_TOU_LEAD_MIN_CEIL)


@dataclass(frozen=True)
class Schedule:
    """One user-authored cost_period schedule: day-of-week/time/cost-tag, which days it pre-conditions on (#1558),
    an optional entity that enables it (#1565) and, since #1984, optional limits on its pre-heat / pre-cool.

    Issue #786 kept temperature fields off schedules; the owner reversed that on 2026-12-22 (#1984, see the module
    docstring). Every optional field defaults to the behaviour before it existed and is stored only when set."""

    id: str
    name: str
    days: tuple[str, ...]  # 3-letter weekday abbrevs (see WEEKDAY_ABBREVS), or (ALL_DAYS,)
    start: str  # "HH:MM" or "HH:MM:SS" (HA's TimeSelector's native format) — local wall-clock,
    end: str  # civil time, not an elapsed duration. _parse_hhmm() ignores any seconds component.
    cost_tag: str  # COST_TAG_HIGH | COST_TAG_LOW
    # Issue #1558: APPLIES_TO_BOTH | APPLIES_TO_COOL | APPLIES_TO_HEAT -- the days this schedule pre-conditions on.
    applies_to: str = APPLIES_TO_BOTH
    # Issue #1565: the schedule applies only while this entity is on (None = always). Missing/unavailable = applies.
    condition_entity: str | None = None
    # Issue #1984: "Pre-heat no higher than" / "Pre-cool no lower than" -- absolute temperatures in °F (stored in °F
    # whatever the zone's unit, like every setpoint). None = no limit: the bank goes to the comfort-band edge.
    preheat_max: float | None = None
    precool_min: float | None = None
    # Issue #1984 (parts B and C): what happens DURING the high-cost period -- DURING_NORMAL (the band as usual),
    # DURING_LOWER (heating lowered / cooling raised by ``lower_by_f``, never past the lowest / highest safe
    # temperature) or DURING_OFF (heating off down to the lowest safe temperature on a heating day, cooling off up
    # to the highest on a cooling day). ``lower_by_f`` is a °F difference, used only by Lower.
    during_period: str = DURING_NORMAL
    lower_by_f: float = LOWER_BY_DEFAULT_F
    # Issue #1984: what an arrival (Away / Vacation ending) during a Lower or Off period does; unused by Normal.
    on_arrival: str = ON_ARRIVAL_STAY
    # Issue #891: "High-cost hours from" -- a Schedule helper or a sensor with a list of periods. While it can be read,
    # its hours replace ``days`` / ``start`` / ``end``, which stay as the backup.
    hours_entity: str | None = None
    # What ``hours_entity`` gives now (``tou_hours``), put here by the coordinator and never stored. None = the typed
    # hours apply.
    hours: Any = None


# Issue #1984: the schedule fields that are absolute temperatures (°F stored, shown in the zone's unit).
SCHEDULE_TEMP_FIELDS: tuple[str, ...] = ("preheat_max", "precool_min")

# Issues #1558/#1565: the single list of schedule fields. Required fields are always stored; optional ones only when
# they differ from their default, so a schedule the occupant never changed is stored exactly as before.
SCHEDULE_FIELDS: tuple[str, ...] = tuple(f.name for f in fields(Schedule) if f.name != "hours")
SCHEDULE_OPTIONAL_DEFAULTS: dict[str, Any] = {
    "applies_to": APPLIES_TO_BOTH,
    "condition_entity": None,
    "preheat_max": None,
    "precool_min": None,
    "during_period": DURING_NORMAL,
    "lower_by_f": LOWER_BY_DEFAULT_F,
    "on_arrival": ON_ARRIVAL_STAY,
    "hours_entity": None,
}
SCHEDULE_REQUIRED_FIELDS: tuple[str, ...] = tuple(f for f in SCHEDULE_FIELDS if f not in SCHEDULE_OPTIONAL_DEFAULTS)


def schedule_from_dict(raw: Any) -> Schedule | None:
    """A stored schedule dict as a :class:`Schedule` -- tolerant of fields this build does not know.

    Before Issues #1558/#1565 the coordinator built ``Schedule(**stored)``: any key it did not know raised and the
    whole update cycle failed (no TOU bank, no comfort band). Unknown keys are now ignored (DEBUG); a record missing a
    required field returns ``None`` (the caller skips it and warns); ``days`` stored as a list becomes a tuple; an
    unrecognised ``applies_to`` value means ``both`` (the schedule applies, as before the field existed).
    """
    if not isinstance(raw, dict):
        return None
    missing = [k for k in SCHEDULE_REQUIRED_FIELDS if k not in raw]
    if missing:
        return None
    unknown = sorted(k for k in raw if k not in SCHEDULE_FIELDS)
    if unknown:
        _LOGGER.debug("TOU schedule %s: ignoring fields this version does not know: %s", raw.get("id"), unknown)
    values = {k: raw[k] for k in SCHEDULE_FIELDS if k in raw}
    days = values.get("days")
    values["days"] = tuple(days) if isinstance(days, (list, tuple)) else (str(days),)
    if values.get("applies_to") not in APPLIES_TO_VALUES:
        values["applies_to"] = APPLIES_TO_BOTH
    for key in ("condition_entity", "hours_entity"):
        entity = values.get(key)
        values[key] = entity if isinstance(entity, str) and entity else None
    for key in SCHEDULE_TEMP_FIELDS:
        values[key] = _limit_value(values.get(key))  # Issue #1984: anything but a finite number = no limit
    # Issue #1984 (part B): an unknown choice is Normal (nothing changes); "Lower by" outside its range is clamped
    # into it, and an unreadable one is the default.
    if values.get("during_period") not in DURING_PERIOD_VALUES:
        values["during_period"] = DURING_NORMAL
    if values.get("on_arrival") not in ON_ARRIVAL_VALUES:
        values["on_arrival"] = ON_ARRIVAL_STAY
    lower_by = _limit_value(values.get("lower_by_f"))
    values["lower_by_f"] = (
        LOWER_BY_DEFAULT_F if lower_by is None else min(LOWER_BY_MAX_F, max(LOWER_BY_MIN_F, float(lower_by)))
    )
    return Schedule(**values)


def _limit_value(raw: Any) -> float | None:
    """A stored pre-heat / pre-cool limit as a °F float; None (no limit) for a blank or unreadable value."""
    if raw is None or isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except TypeError, ValueError:
        return None
    return value if math.isfinite(value) else None


def schedule_to_dict(schedule: Schedule) -> dict[str, Any]:
    """The stored form of a :class:`Schedule`: required fields always, optional ones only when not their default."""
    out: dict[str, Any] = {}
    for name in SCHEDULE_FIELDS:
        value = getattr(schedule, name)
        if name in SCHEDULE_OPTIONAL_DEFAULTS and value == SCHEDULE_OPTIONAL_DEFAULTS[name]:
            continue
        out[name] = list(value) if name == "days" else value
    return out


@dataclass(frozen=True)
class ScheduleFilter:
    """Issues #1558/#1565: the schedules that apply this cycle, and the ones skipped (with why)."""

    kept: tuple[Schedule, ...]
    skipped: tuple[tuple[Schedule, str], ...]  # (schedule, SKIP_* reason)
    failed_open: tuple[str, ...]  # ids of schedules kept because their enable entity could not be read


def filter_schedules(
    schedules: list[Schedule] | tuple[Schedule, ...],
    state_of: Callable[[str], str | None],
    hvac_mode: str | None,
) -> ScheduleFilter:
    """Which schedules apply this cycle -- the one filter every TOU resolver, display and record reads (#1558/#1565).

    1. ``applies_to`` (no state read): on a heat or cool day, a schedule limited to the other direction is skipped
       (``not_applied_heat`` / ``not_applied_cool``). On any other day (off, fan, unset) it is kept, so the existing
       "no pre-conditioning needed today" display is unchanged.
    2. ``condition_entity``: ``on`` keeps the schedule; a missing or unavailable entity also keeps it (fails open, so
       a broken rate-calendar helper never silently stops pre-conditioning; listed in ``failed_open``); any other
       state (``off``) skips it (``condition_off``).

    Order is preserved, so "the earliest schedule wins" still picks among the schedules that apply.
    """
    kept: list[Schedule] = []
    skipped: list[tuple[Schedule, str]] = []
    failed_open: list[str] = []
    for schedule in schedules:
        if hvac_mode in (APPLIES_TO_HEAT, APPLIES_TO_COOL) and schedule.applies_to not in (APPLIES_TO_BOTH, hvac_mode):
            skipped.append((schedule, SKIP_NOT_APPLIED_HEAT if hvac_mode == APPLIES_TO_HEAT else SKIP_NOT_APPLIED_COOL))
            continue
        if schedule.condition_entity:
            state = state_of(schedule.condition_entity)
            if state is None or is_unavailable_state(state):
                failed_open.append(schedule.id)
            elif str(state).lower() != "on":
                skipped.append((schedule, SKIP_CONDITION_OFF))
                continue
        kept.append(schedule)
    return ScheduleFilter(tuple(kept), tuple(skipped), tuple(failed_open))


# One catalog key per skip reason (Issue #1341: the common area), so Status, the Activity record and logs agree.
_SKIP_KEYS = {
    SKIP_CONDITION_OFF: "common.tou_skip.condition_off",
    SKIP_NOT_APPLIED_HEAT: "common.tou_skip.not_applied_heat",
    SKIP_NOT_APPLIED_COOL: "common.tou_skip.not_applied_cool",
}


def schedule_skip_msg(reason: str, entity: str | None = None) -> i18n.Msg:
    """The one wording of a skip reason, as a translatable message (Issues #1558/#1565).

    With ``entity`` given for ``condition_off`` the entity is named ("its condition is off (input_boolean.peak)").
    """
    if reason == SKIP_CONDITION_OFF and entity:
        return i18n.Msg("common.tou_skip.condition_off_entity", entity=entity)
    return i18n.Msg(_SKIP_KEYS.get(reason, "common.tou_skip.condition_off"))


def schedule_skip_list(items: Iterable[tuple[str, str | None]]) -> i18n.ListOf:
    """Several ``(reason, entity)`` skip reasons as one translatable list, each wording once, in order."""
    seen: dict[tuple[str, str | None], i18n.Msg] = {}
    for reason, entity in items:
        key = (reason, entity if reason == SKIP_CONDITION_OFF else None)
        seen.setdefault(key, schedule_skip_msg(reason, key[1]))
    return i18n.ListOf(list(seen.values()))


def schedule_skip_sentence(reason: str) -> str:
    """The English wording of a skip reason (logs and records), rendered from the same catalog key."""
    return i18n.render_en(schedule_skip_msg(reason))


@dataclass(frozen=True)
class ScheduleResolution:
    """What's true about scheduled cost right now."""

    cost_tag: str | None  # None = implicit normal (no covering schedule)
    active_schedule_ids: tuple[str, ...]
    schedule_end: datetime | None  # for Status-card "ends HH:MM" display


class TOUPhase(Enum):
    NONE = "none"
    PRECONDITIONING = "preconditioning"


@dataclass(frozen=True)
class TOUPhaseResolution:
    """``phase`` answers "should automation act right now" (PRECONDITIONING only while
    ``now`` sits inside ``[precondition_start, schedule_start)``). The other fields are
    populated whenever a qualifying upcoming ``high`` schedule was found within the
    lookahead window, REGARDLESS of ``phase`` — a caller rendering a chart's future band
    (coordinator.py's ``_compute_target_band_schedule()``) needs the full window shape for
    timestamps that aren't "now", not just the current instant's act-or-not answer."""

    phase: TOUPhase
    target: float | None  # the banking setpoint
    mode: str | None  # "heat" | "cool"
    schedule_id: str | None
    schedule_start: datetime | None
    precondition_start: datetime | None  # window's start instant — schedule_start - lead_minutes
    # Issue #899, away/vacation only (always None for the Home/Guest resolution built by
    # resolve_tou_phase()): half the capped split-delta — how many degrees the away/
    # vacation band edge should temporarily widen by while the TOU window is active.
    # `target` above doubles as the precool/preheat depth for this resolution (the other
    # half of the same capped delta), so nothing new is needed there.
    expansion_f: float | None = None
    # Issue #899, away/vacation only: the instant the TOU window ITSELF ends (schedule_start
    # + the schedule's own duration) — needed to know when the temporary band expansion
    # should revert, since (unlike Home/Guest's open-ended "coast" phase) away/vacation's
    # widened edge is only correct for the duration of the window, not indefinitely after.
    window_end: datetime | None = None
    # Issue #1410 (C23), away/vacation only: what identifies this bank window's split (schedule, window, mode,
    # occupancy, setback edge, thermostat step and unit). The coordinator keeps the resolution that opened the window
    # and hands it back as ``frozen`` while the key still matches, so the target and the widening stay put for the
    # whole window instead of following the live indoor reading.
    split_key: tuple | None = None
    frozen: bool = False  # True when target/expansion_f/precondition_start come from the frozen resolution
    # Issue #1984: the schedule's "Pre-heat no higher than" / "Pre-cool no lower than" limit shaped this bank --
    # the target was lowered (raised) to the limit, or, when the limit is at or past the edge in force at the period
    # start, there is no bank at all (``phase`` NONE, ``target`` and ``precondition_start`` None, the schedule's
    # identity kept so the skip can be reported). ``limit_f`` is that limit (°F, on the thermostat's step for
    # Away/Vacation); both stay at their defaults when no limit applies, so a schedule without one resolves exactly as
    # before.
    limited: bool = False
    limit_f: float | None = None


def snap_to_step(value_f: float, step: float, unit: str | None, *, down: bool | None = None) -> float:
    """``value_f`` (°F) on the thermostat's step grid IN THE THERMOSTAT'S UNIT, back in °F (Issue #1410).

    ``down=None`` rounds to the nearest step (half-up, not Python's round-half-to-even); ``down=True`` rounds down and
    ``down=False`` up (Issue #1984: a limit is never overshot by its rounding). A value already on the grid is kept.
    """
    native = from_fahrenheit(value_f, unit or "fahrenheit")
    if down is None:
        snapped = math.floor(native / step + 0.5) * step
    else:
        ratio = round(native / step, 9)  # fp noise must not push an on-grid value to the next step
        snapped = (math.floor(ratio) if down else math.ceil(ratio)) * step
    return round(to_fahrenheit(snapped, unit or "fahrenheit"), 6)


def quantize_split_delta(edge_f: float, half_f: float, mode: str, step: float, unit: str | None) -> tuple[float, float]:
    """Snap the Away/Vacation split to the thermostat's step (Issue #1410, decision C23).

    Occupant view: the empty house is told a number a person could set (cool 77 or 77.5, not 77.3875), and the
    widened edge during the period is on the same grid (83, not 82.6125). ``edge_f`` is the setback edge
    (internal F), ``half_f`` half the capped drift. The bank target (edge -/+ half) and the widened edge
    (edge +/- half) are each rounded to the nearest ``step`` IN THE THERMOSTAT'S UNIT (``unit``: F or C), and the
    expansion is returned as the distance from the edge to the snapped widened edge, so ``edge + expansion`` is on a
    step. Returns ``(target_f, expansion_f)``; a widening that would snap inside the edge is 0 (no widening).
    """

    def _snap(value_f: float) -> float:
        return snap_to_step(value_f, step, unit)

    if mode == "cool":
        target = _snap(edge_f - half_f)
        expansion = _snap(edge_f + half_f) - edge_f
    else:
        target = _snap(edge_f + half_f)
        expansion = edge_f - _snap(edge_f - half_f)
    return target, max(0.0, round(expansion, 6))


def schedule_limit(schedule: Schedule, mode: str) -> float | None:
    """The schedule's limit for a ``mode`` bank (Issue #1984): "Pre-heat no higher than" on a heat day, "Pre-cool
    no lower than" on a cool day; None when that limit is blank."""
    if mode == "heat":
        return schedule.preheat_max
    if mode == "cool":
        return schedule.precool_min
    return None


def cap_bank_target(target_f: float, mode: str, limit_f: float | None) -> float:
    """The bank target after the schedule's limit (Issue #1984): a heat bank goes no higher than ``limit_f``, a cool
    bank no lower. A blank limit (None) leaves ``target_f`` unchanged. Never moves the target past the comfort-band
    edge it was resolved to: the limit only ever makes the bank smaller."""
    if limit_f is None:
        return target_f
    if mode == "heat":
        return min(target_f, limit_f)
    if mode == "cool":
        return max(target_f, limit_f)
    return target_f


def bank_skipped_by_limit(target_f: float, mode: str, edge_f: float) -> bool:
    """A capped bank is no bank (Issue #1984): a heat target at or below the heating edge that will be in force at the
    period start (a cool target at or above the cooling edge) would pre-heat (pre-cool) nothing."""
    return target_f <= edge_f if mode == "heat" else target_f >= edge_f


def _bank_limit(
    schedule_limit_f: float | None, mode: str, safe_low: float | None, safe_high: float | None
) -> float | None:
    """The tighter of the schedule's limit and the safe temperature a ``mode`` bank moves toward (the highest for a
    pre-heat, the lowest for a pre-cool); None when neither is set."""
    safe = safe_high if mode == "heat" else safe_low
    if safe is None:
        return schedule_limit_f
    return cap_bank_target(safe, mode, schedule_limit_f)


def _safe_range(config: dict) -> tuple[float | None, float | None]:
    """The lowest / highest safe temperatures the occupant set (Issue #1983), None for a side left blank."""
    limits = safety_limits(config)
    return limits.low_f if limits.low_set else None, limits.high_f if limits.high_set else None


def schedule_limit_warnings(schedule: Schedule, config: dict) -> dict[str, str]:
    """The schedule editor's limit warnings, keyed by form field (Issue #1984; re-run by the assistant's check_setup).

    A "Pre-heat no higher than" at or below the Comfort heating temperature (a "Pre-cool no lower than" at or above the
    Comfort cooling temperature) means no pre-heat (pre-cool) at all while someone is home and awake. Allowed (the
    occupant may want exactly that), so it is a warning, not an error."""
    out: dict[str, str] = {}
    comfort_heat = float(config.get("comfort_heat", DEFAULT_COMFORT_HEAT))
    comfort_cool = float(config.get("comfort_cool", DEFAULT_COMFORT_COOL))
    if schedule.preheat_max is not None and schedule.preheat_max <= comfort_heat:
        out["preheat_max"] = WARN_PREHEAT_LIMIT_LOW
    if schedule.precool_min is not None and schedule.precool_min >= comfort_cool:
        out["precool_min"] = WARN_PRECOOL_LIMIT_HIGH
    return out


def _parse_hhmm(value: str) -> float:
    """Parse "HH:MM" or "HH:MM:SS" (HA's TimeSelector returns the latter) into hours.

    Only the hour/minute components matter for schedule-boundary resolution — any
    seconds component is ignored.
    """
    parts = value.split(":")
    return int(parts[0]) + int(parts[1]) / 60.0


def _weekday_abbrev(moment: datetime) -> str:
    return WEEKDAY_ABBREVS[moment.weekday()]


def _days_match(days: tuple[str, ...], weekday: str) -> bool:
    return ALL_DAYS in days or weekday in days


def _listed_window_at(schedule: Schedule, at: datetime) -> tuple[datetime, datetime] | None:
    """The window covering ``at`` of a schedule whose hours come from an entity (Issue #891), or None."""
    block = next(iter(schedule.hours.blocks(at, at + timedelta(microseconds=1))), None)
    return (block.start, block.end) if block is not None else None


def _window_at(schedule: Schedule, at: datetime) -> tuple[datetime, datetime]:
    """``(start, end)`` of the window covering ``at``. Caller must have confirmed the schedule is active then."""
    if schedule.hours is not None and (window := _listed_window_at(schedule, at)) is not None:
        return window
    end = _schedule_end_datetime(schedule, at)
    return end - timedelta(hours=_schedule_duration_hours(schedule)), end


def has_window_from(schedule: Schedule, start: datetime) -> bool:
    """True when one of the schedule's windows begins at ``start`` (Issue #891: listed hours can move)."""
    return any(begins == start for begins, _end in _occurrences(schedule, start, timedelta(minutes=1)))


def is_schedule_active_at(schedule: Schedule, now: datetime) -> bool:
    """Is ``schedule`` active at ``now`` — civil-time, day-of-week aware, midnight-safe.

    All hour comparisons use local wall-clock ``now.hour + now.minute/60.0`` on an
    already-``dt_util``-local-aware timestamp, matching ``_compute_target_band_schedule``'s
    civil-time convention (schedule boundaries are civil-time definitions, not elapsed
    durations).
    """
    if schedule.hours is not None:
        return _listed_window_at(schedule, now) is not None
    if not schedule.days:
        return False
    start_h = _parse_hhmm(schedule.start)
    end_h = _parse_hhmm(schedule.end)
    h = now.hour + now.minute / 60.0
    today = _weekday_abbrev(now)

    if end_h <= start_h:
        # Crosses midnight: two explicit day-windows, not a single h_n += 24 shift —
        # see module docstring.
        yesterday = _weekday_abbrev(now - timedelta(days=1))
        if _days_match(schedule.days, today) and start_h <= h < 24:
            return True
        return _days_match(schedule.days, yesterday) and 0 <= h < end_h

    return _days_match(schedule.days, today) and start_h <= h < end_h


def _schedule_duration_hours(schedule: Schedule) -> float:
    """Civil-time duration of ``schedule``'s typed window, midnight-safe (Issue #899).

    Unlike ``_schedule_end_datetime()``, this needs no ``now`` and doesn't require the
    schedule to already be active — it's a pure property of the schedule's own start/end,
    used to size how far the house is predicted to drift over the *upcoming* window, before
    it has begun.
    """
    start_h = _parse_hhmm(schedule.start)
    end_h = _parse_hhmm(schedule.end)
    if end_h <= start_h:
        return (24.0 - start_h) + end_h
    return end_h - start_h


def _schedule_end_datetime(schedule: Schedule, now: datetime) -> datetime:
    """The datetime this *currently active* schedule's window ends (today, or tomorrow
    for a midnight-spanning schedule whose end falls after midnight). Caller must have
    already confirmed the schedule is active at ``now``."""
    end_h = _parse_hhmm(schedule.end)
    start_h = _parse_hhmm(schedule.start)
    end_hour, end_minute = int(end_h), round((end_h - int(end_h)) * 60)
    end_today = datetime.combine(now.date(), dt_time(end_hour, end_minute), tzinfo=now.tzinfo)
    if end_h <= start_h and now.hour + now.minute / 60.0 >= start_h:
        # We're in the pre-midnight portion of a midnight-spanning window — the end
        # instant is tomorrow.
        return end_today + timedelta(days=1)
    return end_today


def resolve_active_schedules(schedules: list[Schedule], now: datetime) -> ScheduleResolution:
    """What's true about scheduled cost right now — the "is any cost_period active"
    check used for Status-card display and (independently) as an input to
    ``resolve_tou_phase()``'s own currently-active check.

    Multiple simultaneously-active schedules are resolved independently (no ``elif``
    short-circuit) — if two schedules of conflicting cost_tag ever overlap, both ids are
    reported and the first-listed tag wins (a config-flow-layer concern to warn about,
    not something this resolver hides).
    """
    active = [s for s in schedules if is_schedule_active_at(s, now)]
    if not active:
        return ScheduleResolution(cost_tag=None, active_schedule_ids=(), schedule_end=None)

    winner = active[0]
    return ScheduleResolution(
        cost_tag=winner.cost_tag,
        active_schedule_ids=tuple(s.id for s in active),
        schedule_end=_window_at(winner, now)[1],
    )


def _occurrences(schedule: Schedule, now: datetime, horizon: timedelta) -> list[tuple[datetime, datetime]]:
    """``(start, end)`` of each window of ``schedule`` that is under way at ``now`` or starts before ``now + horizon``
    (Issue #1984). Civil time, midnight-safe: a window belongs to the weekday it starts on, as in
    ``is_schedule_active_at``."""
    if schedule.hours is not None:
        return [(b.start, b.end) for b in schedule.hours.blocks(now, now + horizon)]
    if not schedule.days:
        return []
    start_h = _parse_hhmm(schedule.start)
    hour, minute = int(start_h), round((start_h - int(start_h)) * 60)
    duration = timedelta(hours=_schedule_duration_hours(schedule))
    out: list[tuple[datetime, datetime]] = []
    days = 2 + int(horizon.total_seconds() // 86400)
    for offset in range(-1, days + 1):
        start = datetime.combine((now + timedelta(days=offset)).date(), dt_time(hour, minute), tzinfo=now.tzinfo)
        if not _days_match(schedule.days, _weekday_abbrev(start)):
            continue
        end = start + duration
        if end > now and start < now + horizon:
            out.append((start, end))
    return out


def peak_at(schedules: Iterable[Schedule], at: datetime) -> TouPeak:
    """The high-cost period in force at ``at`` and what its schedule does during it (Issue #1984, part B).

    The winner is the first ``high`` schedule covering ``at`` (the list order, as ``resolve_active_schedules``), among
    the schedules that apply (the caller passes ``filter_schedules().kept``, so a skipped schedule never adjusts
    anything). ``TOU_PEAK_NONE`` when none covers ``at`` or the winner says Normal.
    """
    for schedule in schedules:
        if schedule.cost_tag != COST_TAG_HIGH or not is_schedule_active_at(schedule, at):
            continue
        if schedule.during_period == DURING_NORMAL:
            return TOU_PEAK_NONE
        start, end = _window_at(schedule, at)
        return TouPeak(
            during=schedule.during_period,
            schedule_id=schedule.id,
            start=start,
            end=end,
            lower_by_f=float(schedule.lower_by_f),
        )
    return TOU_PEAK_NONE


def peak_windows(
    schedules: Iterable[Schedule],
    now: datetime,
    horizon: timedelta,
    *,
    reader: Callable[[datetime], TouPeak] | None = None,
) -> tuple[TouPeak, ...]:
    """The non-Normal high-cost periods under way at ``now`` or starting within ``horizon``, in time order (Issue
    #1984): what the plan and the chart draw. A window whose start is won by another schedule is left out.
    ``reader``: the period in force at an instant, when it is not plain ``peak_at`` (``PeakArrival.peak_at``)."""
    kept = list(schedules)
    found: list[TouPeak] = []
    for schedule in kept:
        if schedule.cost_tag != COST_TAG_HIGH or schedule.during_period == DURING_NORMAL:
            continue
        for start, _end in _occurrences(schedule, now, horizon):
            peak = reader(max(start, now)) if reader is not None else peak_at(kept, max(start, now))
            if peak.schedule_id == schedule.id and peak not in found:
                found.append(peak)
    return tuple(sorted(found, key=lambda p: p.start or now))


def coming_high_periods(
    schedules: Iterable[Schedule], now: datetime, horizon: timedelta
) -> list[tuple[datetime, datetime]]:
    """``(start, end)`` of every high-cost period under way at ``now`` or starting within ``horizon``, in time order,
    whatever its schedule does during it (Issue #2098). The same period of two schedules is listed once."""
    found = {
        occ
        for schedule in schedules
        if schedule.cost_tag == COST_TAG_HIGH
        for occ in _occurrences(schedule, now, horizon)
        if occ[1] > now
    }
    return sorted(found)


def peak_edges(schedules: Iterable[Schedule], now: datetime, horizon: timedelta) -> tuple[datetime, ...]:
    """Every future start and end of a ``high`` window within ``horizon`` -- the instants at which the period's band
    can change (Issue #1984: the precise edge timer). Empty when no schedule has a non-Normal choice."""
    kept = [s for s in schedules if s.cost_tag == COST_TAG_HIGH]
    if not any(s.during_period != DURING_NORMAL for s in kept):
        return ()
    edges = {t for s in kept for occ in _occurrences(s, now, horizon) for t in occ if now < t <= now + horizon}
    return tuple(sorted(edges))


def _next_window_within(schedule: Schedule, now: datetime, lookahead: timedelta) -> tuple[datetime, datetime] | None:
    """``(start, end)`` of ``schedule``'s next window that *begins* within ``[now, now + lookahead]``; else ``None``."""
    if schedule.hours is not None:
        ahead = schedule.hours.blocks(now, now + lookahead + timedelta(microseconds=1))
        return next(((b.start, b.end) for b in ahead if b.start >= now), None)
    start = _next_start_within(schedule, now, lookahead)
    return (start, start + timedelta(hours=_schedule_duration_hours(schedule))) if start is not None else None


def _next_start_within(schedule: Schedule, now: datetime, lookahead: timedelta) -> datetime | None:
    """The next datetime (today or tomorrow) ``schedule``'s typed window *begins*, if it falls
    within ``[now, now + lookahead]``; else ``None``. Only considers future starts —
    pre-conditioning only matters before a window begins, not while already active."""
    if not schedule.days:
        return None
    start_h = _parse_hhmm(schedule.start)
    start_hour, start_minute = int(start_h), round((start_h - int(start_h)) * 60)
    for day_offset in (0, 1):
        candidate_date = (now + timedelta(days=day_offset)).date()
        candidate = datetime.combine(candidate_date, dt_time(start_hour, start_minute), tzinfo=now.tzinfo)
        if not _days_match(schedule.days, _weekday_abbrev(candidate)):
            continue
        if now <= candidate <= now + lookahead:
            return candidate
    return None


def resolve_tou_phase(
    schedules: list[Schedule],
    now: datetime,
    current_indoor_temp: float | None,
    hvac_mode: str,
    thermal_model: dict | None,
    config: dict,
    outdoor_at: Callable[[datetime], float | None] | None = None,
    house_stepper: Any = None,
) -> TOUPhaseResolution:
    """Should the home start pre-conditioning right now for an upcoming ``high``-tagged
    schedule?

    Direction follows the day's own anticipated HVAC need (mirrors the original request:
    pre-*cool* before a high-cost window on a cooling day, pre-*heat* before one on a
    heating day) — a warm/off day with no clear direction is skipped (``TOUPhase.NONE``):

    - ``hvac_mode == "cool"``: bank toward the comfort-band FLOOR (``comfort_heat``, or
      ``sleep_heat`` if the lead-time window overlaps the sleep schedule — via
      ``resolve_comfort_heat()``), driven by cooling now (``k_active_cool``).
    - ``hvac_mode == "heat"``: bank toward the comfort-band CEILING (``comfort_cool``,
      sleep-aware via ``resolve_comfort_cool()``), driven by heating now
      (``k_active_heat``).

    Returns the EARLIEST qualifying upcoming ``high`` schedule's decision (schedules are
    evaluated in list order; ties resolve to whichever starts soonest).

    ``outdoor_at`` (Issue #1517): maps the schedule start to the outdoor temperature expected then (the caller's
    forecast, else the current reading). With it and a negative ``k_passive`` in ``thermal_model`` the lead time is
    leak-aware (``thermal_lead_time``); without either it is the plain ``delta / rate`` formula.

    ``house_stepper`` (Issue #1517): the primary prediction engine's own house model (engine-neutral
    ``HouseStepper``; ``None`` while it is still learning or for a first-order primary). With ``outdoor_at`` the lead
    time is then stepped through that model (thermal mass and sun) instead of either formula.

    Issue #1984: the chosen schedule's "Pre-heat no higher than" / "Pre-cool no lower than" caps the target
    (``cap_bank_target``), and the lead time is sized for the capped target. A limit at or past the edge in force at
    the period start (the comfort or sleep floor on a heat day, the ceiling on a cool day) means no bank: phase NONE
    with ``limited=True``.

    Issue #1983: both edges stay inside the lowest / highest safe temperatures the occupant set, as every band does
    (``clamp_to_safety``); when that leaves nothing to bank there is no bank. Unset limits change nothing.
    """
    if current_indoor_temp is None or hvac_mode not in ("heat", "cool"):
        return TOUPhaseResolution(TOUPhase.NONE, None, None, None, None, None)

    thermal_model = thermal_model or {}
    candidates: list[tuple[datetime, Schedule]] = []
    for schedule in schedules:
        if schedule.cost_tag != COST_TAG_HIGH:
            continue
        window = _next_window_within(schedule, now, _LOOKAHEAD)
        if window is not None:
            candidates.append((window[0], schedule))

    if not candidates:
        return TOUPhaseResolution(TOUPhase.NONE, None, None, None, None, None)

    candidates.sort(key=lambda pair: pair[0])
    schedule_start, schedule = candidates[0]

    in_sleep_window_at_start = _in_sleep_window(schedule_start, config)
    floor_at_start = resolve_comfort_heat(
        comfort_heat_raw=float(comfort_setting(config, "comfort_heat", 68.0, at=schedule_start)),
        sleep_heat=float(config.get("sleep_heat", 64.0)),
        in_sleep_window=in_sleep_window_at_start,
    )
    ceiling_at_start = resolve_comfort_cool(
        comfort_cool_raw=float(comfort_setting(config, "comfort_cool", 74.0, at=schedule_start)),
        sleep_cool=float(config.get("sleep_cool", 72.0)),
        in_sleep_window=in_sleep_window_at_start,
    )
    # Issue #1983: the band the bank runs between is the one the thermostat gets, inside the safe temperatures set.
    floor_at_start, ceiling_at_start = clamp_to_safety(floor_at_start, ceiling_at_start, config)
    if hvac_mode == "cool":
        target = floor_at_start
        edge_in_force = ceiling_at_start  # the edge the house coasts from once the period starts
        rate = thermal_model.get("k_active_cool")
        mode = "cool"
    else:
        target = ceiling_at_start
        edge_in_force = floor_at_start
        rate = thermal_model.get("k_active_heat")
        mode = "heat"

    # Issue #1984: the schedule's own "Pre-heat no higher than" / "Pre-cool no lower than" limit.
    limit = schedule_limit(schedule, mode)
    limited = limit is not None and cap_bank_target(target, mode, limit) != target
    target = cap_bank_target(target, mode, limit)
    if limit is not None and bank_skipped_by_limit(target, mode, edge_in_force):
        # The limit is at or past the edge in force at the period start: nothing to bank. The schedule's identity
        # stays so the skip can be reported; no lead window, so nothing acts on it.
        return TOUPhaseResolution(
            TOUPhase.NONE, None, mode, schedule.id, schedule_start, None, limited=True, limit_f=limit
        )
    if _safe_range(config) != (None, None) and bank_skipped_by_limit(target, mode, edge_in_force):
        return TOUPhaseResolution(TOUPhase.NONE, None, mode, schedule.id, schedule_start, None)

    delta_t = abs(current_indoor_temp - target)
    fallback_minutes = float(config.get("default_tou_lead_minutes", _TOU_LEAD_MIN_FALLBACK))
    lead_minutes = compute_lead_minutes_from_rate(
        delta_t=delta_t,
        rate=rate,
        min_minutes=_TOU_LEAD_MIN_FLOOR,
        max_minutes=_TOU_LEAD_MIN_CEIL,
        safety_multiplier=_TOU_LEAD_MIN_SAFETY_MULTIPLIER,
        fallback_minutes=fallback_minutes,
        start_temp=current_indoor_temp,
        target_temp=target,
        outdoor_temp=outdoor_at(schedule_start) if outdoor_at is not None else None,
        k_passive=thermal_model.get("k_passive"),
        cooling=mode == "cool",
        house_stepper=house_stepper,
        outdoor_at=outdoor_at,
        event_ts=schedule_start,
        confidence=thermal_model.get("confidence_k_passive", thermal_model.get("confidence", "none")),
        warn_label="Time-of-use bank",
    )

    precondition_start = schedule_start - timedelta(minutes=lead_minutes)
    phase = TOUPhase.PRECONDITIONING if precondition_start <= now < schedule_start else TOUPhase.NONE
    return TOUPhaseResolution(
        phase,
        target,
        mode,
        schedule.id,
        schedule_start,
        precondition_start,
        limited=limited,
        limit_f=limit if limited else None,
    )


def resolve_tou_away_vacation_phase(
    schedules: list[Schedule],
    now: datetime,
    current_indoor_temp: float | None,
    current_outdoor_temp: float | None,
    hvac_mode: str,
    thermal_model: dict | None,
    config: dict,
    occupancy_mode: str,
    *,
    target_temp_step: object = None,
    frozen: TOUPhaseResolution | None = None,
    outdoor_at: Callable[[datetime], float | None] | None = None,
    house_stepper: Any = None,
) -> TOUPhaseResolution:
    """Away/Vacation TOU pre-conditioning (Issue #899, grounded in Issue #892).

    Unlike ``resolve_tou_phase()`` (Home/Guest), this does NOT bank toward the comfort-band
    edge — that would waste energy conditioning a home nobody occupies. Instead it predicts
    how many degrees the house would passively drift during the upcoming high-cost window
    (from the home's own envelope decay rate, NOT the HVAC's active rate — see below), caps
    that at ``TOU_SETBACK_PRECOND_MAX_DELTA_F``, and splits the capped amount in half:
    half becomes precool/preheat DEPTH below/above the away/vacation setback edge (the
    ``target`` this resolution returns), half becomes a temporary EXPANSION of that same
    edge for the duration of the window (``expansion_f``) — applied by
    ``select_comfort_band()``'s ``tou_expansion_f`` parameter, not by this module. Worked
    example (Issue #892, the reporting user's own numbers): setpoint 76°F, ~6°F predicted
    drift over a 4.4hr window → precool to 73°F before the window, ceiling widens to 79°F
    for the window's duration; the house drifts 73→79°F without the AC ever running during
    the expensive period.

    **The rate used for `required_delta` is deliberately NOT `k_active_cool`/`k_active_heat`
    (the HVAC's own active-conditioning rate) — it's `k_passive * (indoor - outdoor)`**, the
    passive-envelope-decay formula (the nat-vent floor-imminence guard used it too until Issue
    #1872 moved that guard to the venting rate, ``nat_vent_gate.resolve_vent_rate``). "How far will the house
    drift on its own while the HVAC sits idle during the TOU window" is a passive-envelope
    question, not a question about how fast the HVAC can move the temperature while running
    — `k_active_*` remains correct for the lead-time calculation below (that phase genuinely
    is HVAC-driven), but using it for `required_delta` would answer the wrong question.

    When `k_passive` isn't confidently known yet (no observations, or `confidence_k_passive`/
    `confidence` is "none"), `required_delta` falls back to the cap itself
    (`TOU_SETBACK_PRECOND_MAX_DELTA_F`) rather than skipping the feature — the same "degrade
    gracefully, don't go inert" precedent `compute_lead_minutes_from_rate()`'s own
    `fallback_minutes` already establishes for the adjacent lead-time half of this same
    calculation. This is a real, intentional tradeoff: a home with no thermal-model
    confidence yet gets the maximum allowed precondition/expansion rather than none, until
    its model gains confidence.

    Returns the EARLIEST qualifying upcoming ``high`` schedule's decision, same convention
    as ``resolve_tou_phase()``. ``expansion_f``/``window_end`` are populated whenever a
    qualifying schedule was found, REGARDLESS of ``phase`` — same rationale as
    ``resolve_tou_phase()``'s own docstring (a caller needs the full window shape for
    timestamps that aren't "now", not just the current instant's answer).

    **A currently-ACTIVE high-cost window takes priority over an upcoming one** (checked
    first, via ``is_schedule_active_at()``) — this matters specifically for away/vacation
    (unlike ``resolve_tou_phase()``, which never needs this): once a window's own start
    time has passed, ``_next_start_within()`` can no longer find it (it only searches
    FUTURE starts), so without this check the coordinator's "is the window active right
    now, should the band be expanded" logic would never see the very window it started
    pre-conditioning for. When a schedule is active, ``schedule_start``/``window_end`` are
    derived from it directly (``_schedule_end_datetime()`` minus the schedule's own
    duration) and ``phase`` is correctly ``NONE`` (``PRECONDITIONING`` only ever means
    "before the window, actively driving toward the precool/preheat target" — once inside
    the window the coordinator reads ``window_end`` directly rather than ``phase``).

    **Whole steps, frozen per window (Issue #1410, decision C23).** ``target`` and ``expansion_f`` are snapped to the
    thermostat's step (``target_temp_step`` via ``own_write_echo.resolve_step``: 1 F / 0.5 C when unknown) in the
    thermostat's unit (``config["temp_unit"]``) by ``quantize_split_delta()``; the lead time is computed from the
    snapped depth. ``frozen`` is the resolution that opened this window (kept by the coordinator): when its
    ``split_key`` matches this window's key and the window has not ended, its ``target``, ``expansion_f`` and
    ``precondition_start`` are reused instead of being re-derived from the live indoor reading, so the value does
    not creep from cycle to cycle. Home/Guest (``resolve_tou_phase()``) is unchanged.

    Issue #1984: the schedule's "Pre-heat no higher than" / "Pre-cool no lower than" caps the snapped target (the
    limit itself snapped to the step, never past it: down for heat, up for cool), and the lead time is sized for the
    capped depth. A limit at or past the setback edge means no bank (phase NONE, ``limited=True``); the widening
    during the period (``expansion_f``) is unchanged either way. Issue #1983: the lowest / highest safe temperatures the
    occupant set bound the edge and the target the same way (without ``limited``: that names the schedule's limit).
    """
    if hvac_mode not in ("heat", "cool"):
        return TOUPhaseResolution(TOUPhase.NONE, None, None, None, None, None)

    thermal_model = thermal_model or {}

    active_schedule = next(
        (s for s in schedules if s.cost_tag == COST_TAG_HIGH and is_schedule_active_at(s, now)), None
    )
    if active_schedule is not None:
        schedule = active_schedule
        schedule_start, window_end = _window_at(schedule, now)
    else:
        candidates: list[tuple[datetime, datetime, Schedule]] = []
        for schedule in schedules:
            if schedule.cost_tag != COST_TAG_HIGH:
                continue
            window = _next_window_within(schedule, now, _LOOKAHEAD)
            if window is not None:
                candidates.append((*window, schedule))

        if not candidates:
            return TOUPhaseResolution(TOUPhase.NONE, None, None, None, None, None)

        candidates.sort(key=lambda found: found[0])
        schedule_start, window_end, schedule = candidates[0]

    setback_heat = float(config.get("setback_heat", DEFAULT_SETBACK_HEAT))
    setback_cool = float(config.get("setback_cool", DEFAULT_SETBACK_COOL))
    if occupancy_mode == OCCUPANCY_VACATION:
        setback_heat, setback_cool = vacation_edges(config)  # Issue #1347
    # Issue #1983: from the edge the thermostat is held at, inside the safe temperatures set.
    setback_heat, setback_cool = clamp_to_safety(setback_heat, setback_cool, config)

    k_passive = thermal_model.get("k_passive")
    confidence = thermal_model.get("confidence_k_passive", thermal_model.get("confidence", "none"))
    if (
        k_passive is not None
        and k_passive < 0
        and confidence in ("medium", "high")
        and current_indoor_temp is not None
        and current_outdoor_temp is not None
    ):
        passive_rate = k_passive * (current_indoor_temp - current_outdoor_temp)  # °F/hr
        required_delta = abs(passive_rate) * (window_end - schedule_start).total_seconds() / 3600.0
    else:
        # No confident passive rate — reuse the cap itself as the fallback degree value
        # (see docstring above) rather than doing nothing.
        required_delta = TOU_SETBACK_PRECOND_MAX_DELTA_F

    capped_delta = min(required_delta, TOU_SETBACK_PRECOND_MAX_DELTA_F)
    half = capped_delta / 2.0

    if hvac_mode == "cool":
        edge = setback_cool  # precool depth below the away/vacation ceiling
        rate = thermal_model.get("k_active_cool")
        mode = "cool"
    else:
        edge = setback_heat  # preheat depth above the away/vacation floor
        rate = thermal_model.get("k_active_heat")
        mode = "heat"

    # Issue #1410 (C23): the thermostat's own step, in its unit.
    unit = config.get("temp_unit", "fahrenheit")
    step = resolve_step(target_temp_step, unit)
    # Issue #1984: the schedule's limit, on the thermostat's step and never past it (a heat limit rounds down, a cool
    # limit up). Part of the split key, so a changed limit re-derives a frozen window.
    raw_limit = schedule_limit(schedule, mode)
    own_limit = snap_to_step(raw_limit, step, unit, down=mode == "heat") if raw_limit is not None else None
    # Issue #1983: nor past the safe temperature on that side, the same way.
    safe_low, safe_high = (
        snap_to_step(safe, step, unit, down=mode == "heat") if safe is not None else None
        for safe in _safe_range(config)
    )
    limit = _bank_limit(own_limit, mode, safe_low, safe_high)
    split_key = (schedule.id, schedule_start, window_end, mode, occupancy_mode, edge, step, unit, limit)
    if frozen is not None and frozen.split_key == split_key and now < window_end:
        precondition_start = frozen.precondition_start
        phase = (
            TOUPhase.PRECONDITIONING
            if precondition_start is not None and precondition_start <= now < schedule_start
            else TOUPhase.NONE
        )
        return replace(frozen, phase=phase, frozen=True)

    target, expansion = quantize_split_delta(edge, half, mode, step, unit)
    # ``limited`` names the schedule's own limit, so only when that is the one in force
    limited = own_limit is not None and limit == own_limit and cap_bank_target(target, mode, limit) != target
    target = cap_bank_target(target, mode, limit)
    if limit is not None and bank_skipped_by_limit(target, mode, edge):
        # No pre-heat / pre-cool past the setback edge; the widening during the period (the other half) stays.
        return TOUPhaseResolution(
            TOUPhase.NONE,
            None,
            mode,
            schedule.id,
            schedule_start,
            None,
            expansion_f=expansion,
            window_end=window_end,
            split_key=split_key,
            limited=limit == own_limit,
            limit_f=own_limit if limit == own_limit else None,
        )

    fallback_minutes = float(config.get("default_tou_lead_minutes", _TOU_LEAD_MIN_FALLBACK))
    _outdoor_start = outdoor_at(schedule_start) if outdoor_at is not None else None

    def _outdoor_for_stepper(when: datetime) -> float | None:
        # the forecast at the step; the current reading when the caller has no forecast there
        got = outdoor_at(when) if outdoor_at is not None else None
        return got if got is not None else current_outdoor_temp

    lead_minutes = compute_lead_minutes_from_rate(
        delta_t=abs(target - edge),
        rate=rate,
        min_minutes=_TOU_LEAD_MIN_FLOOR,
        max_minutes=_TOU_LEAD_MIN_CEIL,
        safety_multiplier=_TOU_LEAD_MIN_SAFETY_MULTIPLIER,
        fallback_minutes=fallback_minutes,
        # Issue #1517: the bank runs from the setback edge to the split target while the house leaks toward the
        # outdoor temperature at the window start (forecast when the caller has one, else the current reading).
        start_temp=edge,
        target_temp=target,
        outdoor_temp=_outdoor_start if _outdoor_start is not None else current_outdoor_temp,
        k_passive=k_passive,
        cooling=mode == "cool",
        house_stepper=house_stepper,
        outdoor_at=_outdoor_for_stepper,
        event_ts=schedule_start,
        confidence=confidence,  # the same gate as the depth above
        warn_label="Time-of-use bank (away/vacation)",
    )

    precondition_start = schedule_start - timedelta(minutes=lead_minutes)
    phase = TOUPhase.PRECONDITIONING if precondition_start <= now < schedule_start else TOUPhase.NONE
    return TOUPhaseResolution(
        phase,
        target,
        mode,
        schedule.id,
        schedule_start,
        precondition_start,
        expansion_f=expansion,
        window_end=window_end,
        split_key=split_key,
        limited=limited,
        limit_f=limit if limited else None,
    )
