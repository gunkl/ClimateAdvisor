"""Single source of truth for hot/warm/mild-day natural-ventilation timing
(Issue #817, extended to Hot's displayed briefing/status text by Issue #876).

Before this module existed, "when should windows close" was computed independently
in briefing.py (called from generate_briefing() for the TLDR table and conversational
body) and in coordinator.py (_compute_next_automation_action(), for the "Next
Automation" status card). Nothing stopped a third caller from doing the same thing a
fourth way — which is exactly how #528 silently reintroduced a duplicate 2 days after
#518 promised there'd never be one. compute_nat_vent_plan() is now the only place this
math happens; callers read the result, they never re-derive it.

Dependency-free by design (same shape as storage_paths.py / fan_status.py /
thermal_lead_time.py): takes pre-built prediction curves and a plain callable, never
imports from briefing.py, coordinator.py, or automation.py.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from typing import Any

from . import i18n
from .const import CEILING_PRECOOL_FALLBACK_MIN
from .nat_vent_gate import resolve_comfort_heat
from .temperature import find_temperature_crossing
from .thermal_lead_time import compute_lead_minutes_from_rate

_LOGGER = logging.getLogger(__name__)


def ensure_catalogs() -> None:
    """The shared one-shot loader (``i18n.ensure_catalogs``: tries once, never raises, never retries after a failed
    setup load, so no blocking file read happens in the event loop). Kept as a name for the briefing's imports."""
    i18n.ensure_catalogs()


_NAT_VENT_CUTOFF_MARGIN_F = 1.0  # forecast-hour margin — distinct from the live-control gates'
# own boundary choices (nat_vent_gate.py's strict <, fan_thermostat_decision.py's non-strict >=);
# this is a PREDICTIVE identification of "the hour nat-vent stops being viable", not a live
# control decision, so a small conservative buffer is appropriate here specifically.


def _nat_vent_cutoff_reached(outdoor_temp: float, indoor_temp: float) -> bool:
    """Architecture-reset (Issue #429 consolidation): the shared outdoor-vs-indoor
    predicate compute_nat_vent_plan() hand-rolled as `outdoor >= indoor - 1.0` —
    now a single shared definition. This is only half of the real activation gate's
    predicate — see the comfort-floor scan in compute_nat_vent_plan() (Issue #535)."""
    return outdoor_temp >= indoor_temp - _NAT_VENT_CUTOFF_MARGIN_F


def _nat_vent_reopen_reached(outdoor_temp: float, indoor_temp: float) -> bool:
    """Symmetric opposite of ``_nat_vent_cutoff_reached()`` (Issue #876): outdoor has
    cooled back down far enough below indoor that reopening windows helps again.
    Reuses the same ``_NAT_VENT_CUTOFF_MARGIN_F`` so the morning-close and
    evening-open crossings are symmetric by construction, rather than the evening
    side being defined against an unrelated absolute threshold."""
    return outdoor_temp <= indoor_temp - _NAT_VENT_CUTOFF_MARGIN_F


def nat_vent_ceiling_breach_reached(outdoor_temp: float, comfort_cool: float) -> bool:
    """Has outdoor genuinely gotten hot enough that a later cooldown is a real
    "reopen" event, not an ordinary pre-peak wobble? (Issue #948.)

    Deliberately reuses ``_nat_vent_cutoff_reached()``'s exact margin-based
    comparator (``outdoor >= comfort_cool - _NAT_VENT_CUTOFF_MARGIN_F``) rather than
    a bare ``outdoor > comfort_cool``. A strict-ceiling requirement was tried first
    and rejected: it correctly excluded the reported Mild-day bug (outdoor peaking
    at 72°F against comfort_cool values of 74-78°F — nowhere close to any of them),
    but it also nulled out Issue #788's own regression-guard scenario, whose
    "reopen still populates for an outdoor_rise cutoff" test peaks outdoor at 74°F
    against a 75°F comfort_cool — a genuine, legitimate close/reopen pair that never
    literally touches the ceiling. Both cases are within the same 1°F margin that
    already governs the morning close decision (``_nat_vent_cutoff_reached()``), so
    reusing that exact predicate against ``comfort_cool`` instead of ``indoor``
    separates them correctly: #788's peak (74) clears ``comfort_cool - margin``
    (74), the Mild-day bug's peak (72) does not clear any of its three day types'
    equivalent thresholds (73/74/77). This function is public (not this module's
    usual leading-underscore convention) because ``coordinator.py``'s
    ``_walk_forward_regime()`` must apply the identical definition for its own
    ``ceiling_breached_today`` reactivation guard — the same paired-fix requirement
    Issue #948's Root Cause 2 established for the reopen-time computation itself.
    """
    return _nat_vent_cutoff_reached(outdoor_temp, comfort_cool)


def resolve_with_fallback(dynamic: datetime | None, static: time | None) -> time | None:
    """Single source of truth for "use the ODE-dynamic time if available, else fall
    back to the static configured hour" (Issue #876).

    Before this existed, this exact ``x.time() if x is not None else y`` check was
    hand-rolled independently in ``briefing.py`` (twice), ``coordinator.py``'s Next
    Automation card, and ``automation.py``'s planned-window-period gate — the same
    class of duplication this module's own docstring already identifies as the root
    cause of Issue #528 (a duplicate silently reintroduced after #518 supposedly
    fixed it). Every caller that needs "dynamic value, else static fallback" should
    call this rather than writing its own inline conditional.
    """
    return dynamic.time() if dynamic is not None else static


def effective_window_close(
    cutoff: datetime | None,
    already_reached: bool,
    static_close: time | None,
    now: datetime,
) -> datetime | None:
    """The dated moment today's planned window period ends (Issue #1231, absorbs #1218).

    The one place the engine's window period and the briefing's close time are resolved, so the two can
    never disagree:

    - ``already_reached`` (the forward-only scan found the crossing already behind us; the cutoff is just the
      next grid point after "now") -> the period has ended: ``now``.
    - a cutoff dated another day than ``now`` -> today's static close (a cutoff tomorrow says nothing about
      when today's period ends).
    - a cutoff today -> the cutoff.
    - no cutoff -> today's static close, or None when there is none.

    Comparisons use dated values, never the bare time of day.
    """
    if cutoff is not None and already_reached:
        return now
    if cutoff is not None:
        _local = cutoff.astimezone(now.tzinfo) if cutoff.tzinfo is not None and now.tzinfo is not None else cutoff
        if _local.date() == now.date():
            return _local
    if static_close is None:
        return None
    return now.replace(hour=static_close.hour, minute=static_close.minute, second=0, microsecond=0)


def resolve_window_pair(
    dynamic_close: datetime | None,
    static_close: time | None,
    dynamic_open: datetime | None,
    static_open: time | None,
) -> tuple[time | None, time | None]:
    """Single source of truth for resolving a close/open pair *together* (Issue #878).

    Before this existed, every caller resolved its close time and its open time as
    two independent ``resolve_with_fallback()`` calls, with nothing checking the pair
    against each other. That let Hot's briefing render "Close by 6:00 PM / Open
    5:00 PM+" the day after Issue #876 shipped: the ODE outdoor-crossing scan
    genuinely resolved ``nat_vent_cutoff`` to 6:00 PM (no upper bound — a legitimate
    forecast outcome), while ``evening_open_time`` had no crossing past that hour and
    silently fell back to the static ``ECONOMIZER_EVENING_START_HOUR`` (5:00 PM) —
    an open time before the close time it's paired with. Warm/Mild had a *partial*
    guard (close vs. the static open hour, in ``briefing.py``) that was never
    generalized to check a resolved pair against each other, and was never extended
    to Hot at all.

    This function is the one place that invariant is enforced, for every day type
    and every current/future caller: if the resolved open time is not strictly after
    the resolved close time, the open time is dropped (not the close time — the close
    time is the more load-bearing half of the pair) and a WARNING is logged, per
    CLAUDE.md's Observability Requirements ("WARNING when a target value is clamped
    or overridden by a guard").

    Issue #878-followup: when BOTH ``dynamic_close`` and ``dynamic_open`` are real
    (dated) datetimes, the ordering check compares them directly rather than via
    their date-stripped ``.time()`` values. A legitimate overnight reopen (close
    7 PM today, reopen 2 AM tomorrow) is 7 hours *after* close on the real
    timeline, but ``time(2, 0) <= time(19, 0)`` reads as "before" on a bare clock
    face — the deployed v0.7.31 build compared exactly that and silently dropped
    every dynamic-pair reopen that fell after midnight, which is the ordinary
    shape of a hot day's evening reopen, not a rare edge case. When either side is
    a static (dateless) fallback hour, "same evening" is the only meaning
    available, so the original same-day clock-time comparison is kept — that
    comparison is what correctly caught the *original* #878 incident (dynamic
    close 6 PM vs. static-fallback open 5 PM, same evening) and must not change.

    Returns:
        (close_time, open_time_or_None)
    """
    close = resolve_with_fallback(dynamic_close, static_close)
    open_ = resolve_with_fallback(dynamic_open, static_open)
    if open_ is not None and close is not None:
        if dynamic_close is not None and dynamic_open is not None:
            ordered = dynamic_open > dynamic_close
        else:
            ordered = open_ > close
        if not ordered:
            _LOGGER.warning(
                "resolve_window_pair: dropping open time %s (%s) — not strictly after"
                " resolved close time %s (%s); a close/open pair must never render with"
                " open at or before close",
                open_,
                "dynamic" if dynamic_open is not None else "static fallback",
                close,
                "dynamic" if dynamic_close is not None else "static fallback",
            )
            open_ = None
    return close, open_


def describe_close_timing(close_time_str: str, already_reached: bool) -> str:
    """Shared fragment for the close-time half of a window-timing sentence
    (Issue #878-followup) — the same treatment ``describe_nat_vent_cutoff_reason()``
    already gives the *reason* half, applied here to the *time* half.

    ``already_reached`` mirrors ``compute_nat_vent_plan()``'s
    ``nat_vent_cutoff_already_reached``: the ODE crossing scan is forward-only from
    "now", so when the close condition is already true at the moment the curve is
    built, the scan can only return the first available future timestamp — not a
    genuine future prediction, just "now" rounded to the next grid point. Rendering
    that as "Close by 7:00 PM" hours after the real (morning) crossing already
    passed asserts a false future-scheduled event. Every caller (Hot/Warm/Mild TLDR
    rows and conversational sentences, ``coordinator.py``'s Next User Action card)
    must call this rather than re-deriving the same branch six times over.

    Args:
        close_time_str: the already-formatted clock time (e.g. "7:00 PM") to use
            when the close is a genuine future prediction.
        already_reached: whether the close condition was already true when the
            curve started.

    Returns:
        A short phrase fragment: either the passed-through formatted time, or an
        "already true" phrase naming the present moment instead of a false future
        clock time.
    """
    ensure_catalogs()
    return i18n.render_en(close_timing_msg(close_time_str, already_reached))


def close_timing_msg(at: Any, already_reached: bool) -> i18n.Msg:
    """``describe_close_timing()`` as a message (Issue #1341): 'now' when the close condition was already reached,
    else the close time. ``at`` is an ``i18n.Time`` (or, for the English string API, an already-formatted time)."""
    return i18n.Msg("briefing.close_when", already="yes" if already_reached else "no", at=at)


def describe_reopen_clause(e_start: str, reopening_from_closed_all_day: bool) -> str:
    """Shared Hot-day reopen sentence (Issue #878-followup).

    ``_hot_day_plan()``'s two reopen-rendering branches (has_morning &&
    has_evening, and has_evening-only) were independently hand-writing the same
    sentence, differing only in whether "again" applies (windows were already
    open earlier that day vs. closed all day) — the exact duplication class
    this module exists to prevent, just for the reopen sentence instead of the
    close-time/reason fragments ``describe_close_timing()``/
    ``describe_nat_vent_cutoff_reason()`` already cover.

    Deliberately mechanism-accurate, not numeric: earlier Hot-day text claimed
    a specific outdoor threshold ("once outdoor temps drop back below 77°F")
    that was never the value actually gating reopening (see
    ``evening_open_time``'s docstring above — the real comparison is against
    ``comfort_cool``, and even that isn't meant to be recited as if it were a
    live control threshold in prose). Matches Warm's/Mild's already-correct
    "when the evening air cools back down" convention.

    Args:
        e_start: the already-formatted clock time (e.g. "11:00 PM") for the
            reopen event.
        reopening_from_closed_all_day: True when windows were sealed all day
            (no earlier morning opportunity) — renders "open up" instead of
            "open up again".

    Returns:
        The complete reopen sentence for a Hot-day briefing.
    """
    ensure_catalogs()
    return i18n.render_en(reopen_clause_msg(e_start, reopening_from_closed_all_day))


def reopen_clause_msg(at: Any, reopening_from_closed_all_day: bool) -> i18n.Msg:
    """``describe_reopen_clause()`` as a message (Issue #1341); ``at`` is an ``i18n.Time`` (or an already-formatted
    English time for the string API)."""
    return i18n.Msg("briefing.hot.reopen", time=at, closed="yes" if reopening_from_closed_all_day else "no")


def describe_nat_vent_cutoff_reason(reason: str | None) -> str:
    """Single source of truth for how ``nat_vent_cutoff_reason`` reads as text (Issue #847).

    Before this existed, ``briefing.py``'s ``_warm_day_plan()`` and ``coordinator.py``'s
    ``_compute_next_automation_action()`` each independently decided how to phrase the
    same ``nat_vent_cutoff_reason`` value from the shared ``nat_vent_plan`` dict —
    ``_warm_day_plan()`` said "hold the heat in" for ``comfort_floor`` (reworded in
    Issue #869 — see below), while the Next
    Automation card said "outdoor will stop helping" unconditionally, regardless of
    which reason actually won. ``_mild_day_plan()`` had no branch at all. That let the
    two dashboard surfaces show contradictory framing for one underlying fact even
    after #814/#817/#818 already unified the *time* onto one cached
    ``self._nat_vent_plan``. This mirrors that fix for the *wording*: exactly one
    function decides what each reason means in words; every consumer calls it and
    builds its own sentence/phrase shape around the returned fragment.

    Any new field added to ``nat_vent_plan`` that gets rendered as user-facing text in
    more than one place should get the same treatment — route through a shared
    function here, never a second inline ``if reason == ...`` branch in a consumer.

    Args:
        reason: "comfort_floor", "outdoor_rise", or None (mirrors
            ``compute_nat_vent_plan()``'s ``nat_vent_cutoff_reason`` return value).

    Returns:
        A short, lower-case comfort-impact phrase fragment describing *why* windows
        should close — no automation-mechanism words (Status Card Ontology,
        CLAUDE.md §Status Card Ontology), so it's safe to embed in both a full
        conversational sentence (briefing.py) and a compact status-card phrase
        (coordinator.py):
          "comfort_floor"      -> "since indoor's already down to your comfort floor"
          "outdoor_rise"/None  -> "before outdoor air warms past indoor"

        Issue #869: "comfort_floor" previously read "to hold the heat in", which reads
        backwards on the WARM/MILD day types where this function is actually used —
        both day types' overall framing is banking coolness for later, and "hold the
        heat in" sounds like a winter/heating framing that contradicts that narrative.
        A "comfort_floor" cutoff is a distinct, legitimate reason (indoor has already
        fallen to the overnight comfort floor, protecting against an overnight low —
        not part of the day's cool-banking strategy), so the new phrasing names that
        directly instead of borrowing heating-season language. Still a single shared
        fragment — no new parameter, no second inline branch in a consumer.
    """
    ensure_catalogs()
    return i18n.render_en(cutoff_reason_msg(reason))


def cutoff_reason_msg(reason: str | None) -> i18n.Msg:
    """``describe_nat_vent_cutoff_reason()`` as a message (Issue #1341): the same single decision of what each
    reason means, for every consumer that renders in the occupant's language."""
    if reason == "comfort_floor":
        return i18n.Msg("briefing.reason.comfort_floor")
    return i18n.Msg("briefing.reason.outdoor_rise")


def _outdoor_at(predicted_outdoor: list[dict] | None, when: datetime) -> float | None:
    """The forecast outdoor temperature nearest ``when`` (Issue #1517); None when the curve has no usable entry."""
    best: tuple[float, float] | None = None
    for entry in predicted_outdoor or []:
        temp = entry.get("temp")
        try:
            ts = datetime.fromisoformat(entry["ts"])
            gap = abs((ts - when).total_seconds())
        except KeyError, ValueError, TypeError:
            continue
        if temp is not None and (best is None or gap < best[0]):
            best = (gap, float(temp))
    return best[1] if best else None


@dataclass(frozen=True)
class ComfortEdges:
    """The comfort temperatures in force at one hour: heat, cool, and the ceiling the thermostat is armed with."""

    heat: float
    cool: float
    ceiling: float


def compute_nat_vent_plan(
    predicted_indoor: list[dict] | None,
    predicted_outdoor: list[dict] | None,
    comfort_cool: float,
    k_active_cool: float | None = None,
    comfort_heat_raw: float | None = None,
    sleep_heat: float | None = None,
    in_sleep_window_fn: Callable[[datetime], bool] | None = None,
    window_open_time: time | None = None,
    ceiling: float | None = None,
    k_passive: float | None = None,
    house_stepper: Any = None,
    confidence_k_passive: str | None = None,
    comfort_at: Callable[[datetime], ComfortEdges] | None = None,
) -> dict:
    """Derive warm/mild-day timing events from ODE predicted curves.

    Args:
        k_passive: optional (Issue #1517) -- the closed-house rate per hour (negative). With ``k_active_cool`` it
            makes the pre-cool lead leak-aware, using the outdoor curve entry NEAREST the breach in time (the
            first or last entry when the breach lies beyond the curve). ``None`` keeps the plain ``delta / rate``
            lead. Issue #1519: the coordinator passes the decisions' ``k_active_cool`` / ``k_passive`` /
            ``confidence_k_passive``; ``briefing.py``'s standalone fallback calls (production hands it the cached
            plan) pass none of them and so keep the plain lead.
        confidence_k_passive: optional (Issue #1517) -- the decisions' grade for ``k_passive``. The leak term and the
            house model are used only when it is ``"medium"`` / ``"high"``; ``None`` = the plain formula.
        house_stepper: optional (Issue #1517) -- the primary engine's own house model (engine-neutral
            ``HouseStepper``). With it the pre-cool lead is stepped through that model (thermal mass, sun) against
            the forecast outdoor curve, ending at the ceiling breach, instead of either formula.
        ceiling: optional (Issue #1093) -- the ceiling the thermostat/ODE ceiling guard actually
            holds, i.e. ``awake_comfort_edges()``' ceiling (``comfort_cool`` plus the Prefer savings
            margin). ``ceiling_breach_time`` and ``precool_start_time`` -- the plan's twin of the
            guard's breach scan and lead time -- measure against it, so the briefing and the Next
            Automation card name the same handoff the guard uses. ``None`` (default) means
            ``comfort_cool``. Outdoor-vs-``comfort_cool`` comparisons (``evening_open_time``'s
            reopen gate) are NOT the guard's handoff and keep ``comfort_cool``.
        comfort_at: optional (Issue #2004) -- the comfort temperatures in force at an hour (a comfort period's while
            it applies). With it every scan judges each hour by that hour's own temperatures, as the live fan and the
            ceiling guard do; ``None`` = ``comfort_heat_raw`` / ``comfort_cool`` / ``ceiling`` at every hour.
        comfort_heat_raw, sleep_heat, in_sleep_window_fn: optional (Issue #535) — when
            all three are provided, nat_vent_cutoff also scans for the comfort-floor
            crossing the real activation gate (decide_nat_vent_gate() in
            nat_vent_gate.py) requires (`indoor > comfort_heat`) but this predictive
            scan previously never modeled. When omitted, behavior is unchanged from
            before #535 (outdoor-crossing only).
        window_open_time: optional (Issue #814 follow-up) — neither the outdoor-crossing
            nor comfort-floor scan was bounded to start no earlier than when nat-vent
            could actually begin, so an overnight passive-decay floor-crossing (windows
            still closed, HVAC off) could be found and reported as the nat_vent_cutoff
            even though it occurs at or before the window even opens — producing a
            displayed "Open 6:00 AM – 6:00 AM" (or an even earlier, pre-open close time).
            When given, both scans only consider timestamps whose time-of-day is >= this
            value. Omitted (None), behavior is unchanged (existing callers/tests that
            don't pass it keep today's unbounded scan).

    Returns a dict with keys:
      nat_vent_cutoff: datetime | None — earlier of the outdoor-crossing and (if the
          three optional params are given) comfort-floor crossing
      nat_vent_cutoff_reason: str | None — "outdoor_rise" or "comfort_floor", whichever
          produced nat_vent_cutoff; None if nat_vent_cutoff is None
      comfort_floor_crossing_time: datetime | None — Issue #821: the comfort-floor
          crossing, populated whenever the scan finds one, REGARDLESS of whether it
          also won nat_vent_cutoff (unlike nat_vent_cutoff/nat_vent_cutoff_reason above,
          which only surface it when it's the earlier of the two crossings). Used for
          display and nat-vent planning, independent of which crossing wins the
          nat-vent-specific cutoff race (the ODE floor guard that once consumed it was
          removed by Issue #1066). Still computed exactly once, here, per Issue
          #817's single-source-of-truth architecture.
      ceiling_breach_time: datetime | None — first hour indoor > ceiling (comfort_cool unless
          the Issue #1093 ``ceiling`` arg is given)
      precool_start_time: datetime | None — ceiling_breach_time minus computed lead
      any_nat_vent_window: bool — True if outdoor < indoor at any point
      evening_open_time: datetime | None — renamed from ``recovery_time`` (Issue #876;
          ``nat_vent_recovers`` is retired in favor of a plain
          ``evening_open_time is not None`` check at call sites) but the underlying
          Issue #788 semantics are UNCHANGED, not generalized: this field is still
          only computed for an "outdoor_rise" cutoff — first timestamp after
          ``nat_vent_cutoff`` where outdoor has cooled back below ``comfort_cool``
          again (the symmetric opposite of the morning-close crossing, via
          ``_nat_vent_reopen_reached()``). Issue #878-followup: compared against
          ``comfort_cool`` (the stable comfort ceiling), NOT the per-timestamp
          ``predicted_indoor`` value — the ODE-predicted indoor curve can be pulled
          well below ``comfort_cool`` overnight by unrelated features (e.g. pre-cool
          banking ahead of a hotter following day), and comparing reactivation
          eligibility against that banked value let the banking feature silently
          delay or suppress a genuine nat-vent opportunity. For a "comfort_floor" cutoff this stays
          ``None`` by design: that cutoff fires because indoor fell too low, and
          outdoor cooling further from there is the same bad direction that caused
          the close, not a signal that reopening helps — using the same predicate
          there would reproduce the exact "Close at 8am, reopen at 9am" contradiction
          Issue #788 was filed to fix (verified against that issue's reported
          scenario during Issue #876's implementation: the generalized version
          fabricates an evening_open_time one hour after a comfort_floor cutoff in
          that exact case). A future comfort_floor-specific "safe to reopen" event
          would need its own predicate (outdoor warming back toward indoor, the
          opposite direction) — out of scope here.

          Issue #948: the "outdoor_rise" scan above had no requirement that outdoor
          actually got genuinely hot at any point before reopening — on a Mild/Warm
          day, ``nat_vent_cutoff`` fires against the much lower overnight-indoor-
          derived margin (``_nat_vent_cutoff_reached()``, not ``comfort_cool``), so
          outdoor can dip back down (a normal pre-peak wobble, hours before the
          day's real peak) and trivially satisfy ``_nat_vent_reopen_reached()``
          against ``comfort_cool`` — reopening on a dip that was never actually hot.
          There is no genuine "got too hot, will cool down later" event to narrate
          unless outdoor genuinely approached the ceiling first. The scan is now
          bounded to start no earlier than the later of ``nat_vent_cutoff`` and the
          outdoor-side ceiling-breach timestamp, found via
          ``nat_vent_ceiling_breach_reached()`` (the same margin-based comparator as
          ``_nat_vent_cutoff_reached()``, applied against ``comfort_cool`` instead of
          ``indoor`` — see that function's docstring for why a bare
          ``outdoor > comfort_cool`` is wrong here: it also rejects Issue #788's own
          legitimate sub-ceiling close/reopen), found via the same
          ``find_temperature_crossing()`` idiom as ``outdoor_crossing``/
          ``ceiling_breach_time``/``any_nat_vent_window`` above — no fourth hand-rolled
          loop. If outdoor never comes within that margin of ``comfort_cool``
          anywhere in the forecast window, ``evening_open_time`` stays ``None`` —
          reporting a reopen time with no real peak behind it is exactly the "reopen
          windows at noon" bug this fixed (the reported Mild-day briefing's outdoor
          curve peaked at 72°F, never within 1°F of any of the three day types'
          comfort_cool values).
      nat_vent_cutoff_already_reached: bool — Issue #878-followup: True when
          ``nat_vent_cutoff`` equals the *first* timestamp the scan could possibly
          have examined (the first entry in ``predicted_indoor`` with a matching
          ``predicted_outdoor`` entry, at-or-after ``window_open_time``). Both
          ``predicted_indoor``/``predicted_outdoor`` are forward-only from "now"
          (built fresh each cycle), so this means the close condition was already
          true at the moment the curve was built — not a genuine future
          prediction, just the nearest available future grid point. Callers must
          not render this as a scheduled future clock time (see
          ``describe_close_timing()``); doing so produced a live "Close by 7:00 PM"
          hours after the real morning crossing had already passed.
    """
    result: dict = {
        "nat_vent_cutoff": None,
        "nat_vent_cutoff_reason": None,
        "comfort_floor_crossing_time": None,
        "ceiling_breach_time": None,
        "precool_start_time": None,
        "any_nat_vent_window": False,
        "evening_open_time": None,
        "nat_vent_cutoff_already_reached": False,
    }

    if not predicted_indoor or not predicted_outdoor:
        return result

    _breach_ceiling = comfort_cool if ceiling is None else ceiling

    def _edges(ts: datetime) -> ComfortEdges:
        if comfort_at is not None:
            return comfort_at(ts)
        return ComfortEdges(heat=comfort_heat_raw or 0.0, cool=comfort_cool, ceiling=_breach_ceiling)

    # Issue #528: each crossing is found via find_temperature_crossing(), which aligns
    # the two curves by matching ISO timestamp — not list position — so a mismatch in
    # how/when the two curves were built (different "now" filter boundaries, one cached
    # from an earlier cycle vs. the other rebuilt fresh) can no longer silently shift
    # the pairing the way the previous zip()-by-index implementation did. See
    # docs/08-COMPUTATION-REFERENCE.md's warm-day-events note for the production
    # incident this replaced.
    result["any_nat_vent_window"] = (
        find_temperature_crossing(predicted_indoor, predicted_outdoor, lambda _ts, o, i: o < i) is not None
    )

    def _after_open(ts: datetime) -> bool:
        # Strict > , not >= : a crossing found in the exact same hour windows open
        # would still render as a zero-width "Open 6:00 AM – 6:00 AM" — require the
        # close time to be strictly later than the open time for it to be worth showing.
        return window_open_time is None or ts.time() > window_open_time

    outdoor_crossing = find_temperature_crossing(
        predicted_indoor, predicted_outdoor, lambda ts, o, i: _after_open(ts) and _nat_vent_cutoff_reached(o, i)
    )

    # Issue #535: comfort-floor crossing — the real activation gate (decide_nat_vent_gate())
    # requires indoor > comfort_heat as one of its four conditions; this predictive scan
    # previously never modeled that term. Only reads the indoor curve (no outdoor pairing
    # needed — same shape as ceiling_breach_time below), but still requires a matching
    # entry in predicted_outdoor via find_temperature_crossing() so it can only fire at a
    # timestamp both curves actually cover.
    #
    # Issue #814 follow-up: neither this nor outdoor_crossing above was bounded to start
    # no earlier than window_open_time — an overnight passive-decay floor-crossing (windows
    # still closed, HVAC off, well before the window ever opens) could be found and reported
    # as the nat_vent_cutoff, producing a displayed "Open 6:00 AM – 6:00 AM" (or worse, a
    # close time before the open time) whenever the floor was reached before/at open. The
    # _after_open() guard above/below restores the invariant that a reported cutoff can never
    # be earlier than when nat-vent could actually have started.
    floor_crossing = None
    if comfort_heat_raw is not None and sleep_heat is not None and in_sleep_window_fn is not None:
        floor_crossing = find_temperature_crossing(
            predicted_indoor,
            predicted_outdoor,
            lambda ts, _o, i: (
                _after_open(ts) and i <= resolve_comfort_heat(_edges(ts).heat, sleep_heat, in_sleep_window_fn(ts))
            ),
        )

    # Issue #821: unconditionally surfaced, unlike nat_vent_cutoff below (which only
    # carries whichever crossing wins the race against outdoor_crossing).
    result["comfort_floor_crossing_time"] = floor_crossing

    if outdoor_crossing is not None and (floor_crossing is None or outdoor_crossing <= floor_crossing):
        result["nat_vent_cutoff"] = outdoor_crossing
        result["nat_vent_cutoff_reason"] = "outdoor_rise"
    elif floor_crossing is not None:
        result["nat_vent_cutoff"] = floor_crossing
        result["nat_vent_cutoff_reason"] = "comfort_floor"

    # Issue #878-followup: was the winning cutoff the very first timestamp the scan
    # could possibly have examined? If so, the close condition was already true when
    # the (forward-only) curve was built — the scan found "now", not a real future
    # prediction. Reuses find_temperature_crossing() with an always-true comparator
    # to get "the first candidate timestamp," rather than re-deriving the _after_open()
    # + curve-alignment logic a second time (DRY).
    if result["nat_vent_cutoff"] is not None:
        first_candidate_ts = find_temperature_crossing(
            predicted_indoor, predicted_outdoor, lambda ts, _o, _i: _after_open(ts)
        )
        result["nat_vent_cutoff_already_reached"] = result["nat_vent_cutoff"] == first_candidate_ts

    # ceiling_breach_time only reads the indoor curve — no pairing needed.
    for entry in predicted_indoor:
        ts_str = entry.get("ts")
        i_temp = entry.get("temp")
        if ts_str is None or i_temp is None:
            continue
        try:
            ts = datetime.fromisoformat(ts_str)
        except ValueError, TypeError:
            continue
        ceiling_then = _edges(ts).ceiling
        if float(i_temp) > ceiling_then:
            _breach_ceiling = ceiling_then
            result["ceiling_breach_time"] = ts
            break

    # precool_start_time = ceiling_breach_time - lead_time
    if result["ceiling_breach_time"] is not None:
        t_in_now = predicted_indoor[0].get("temp", _breach_ceiling - 2.0)
        lead_min = compute_lead_minutes_from_rate(
            delta_t=_breach_ceiling - t_in_now,
            rate=k_active_cool,
            min_minutes=30.0,
            max_minutes=240.0,
            safety_multiplier=1.3,
            fallback_minutes=float(CEILING_PRECOOL_FALLBACK_MIN),
            start_temp=_breach_ceiling,
            target_temp=t_in_now,
            outdoor_temp=_outdoor_at(predicted_outdoor, result["ceiling_breach_time"]),
            k_passive=k_passive,
            cooling=True,
            house_stepper=house_stepper,
            outdoor_at=lambda when: _outdoor_at(predicted_outdoor, when),
            event_ts=result["ceiling_breach_time"],
            confidence=confidence_k_passive,
        )
        result["precool_start_time"] = result["ceiling_breach_time"] - timedelta(minutes=lead_min)

    # evening_open_time (Issue #876 rename of recovery_time/nat_vent_recovers): first
    # timestamp after cutoff where outdoor has cooled back down far enough below indoor
    # to make reopening worthwhile again — the symmetric opposite of the morning-close
    # crossing above. Issue #788's outdoor_rise-only restriction is preserved unchanged
    # (see the field's docstring above for why generalizing this to comfort_floor
    # cutoffs would reproduce the exact bug #788 fixed).
    if result["nat_vent_cutoff"] is not None and result["nat_vent_cutoff_reason"] == "outdoor_rise":
        # Issue #948: an "outdoor_rise" cutoff alone doesn't mean outdoor ever got
        # genuinely hot — it fires against the low overnight-indoor margin, not
        # comfort_cool. Find the first genuine ceiling breach (same
        # find_temperature_crossing() idiom as outdoor_crossing/ceiling_breach_time/
        # any_nat_vent_window above — no fourth hand-rolled loop) so the reopen scan
        # can be bounded to start no earlier than it.
        outdoor_ceiling_breach_time = find_temperature_crossing(
            predicted_indoor, predicted_outdoor, lambda ts, o, _i: nat_vent_ceiling_breach_reached(o, _edges(ts).cool)
        )
        if outdoor_ceiling_breach_time is not None:
            reopen_scan_after = max(result["nat_vent_cutoff"], outdoor_ceiling_breach_time)
            # Issue #878-followup: compare outdoor against comfort_cool (the stable
            # comfort ceiling), NOT the per-timestamp predicted_indoor value. Overnight,
            # predicted_indoor tracks whatever the pre-cool banking feature currently
            # wants the thermostat to target (e.g. ramping toward 70°F ahead of a hotter
            # following day) — comparing reactivation eligibility against that banked
            # value let an unrelated feature silently delay/suppress a genuine nat-vent
            # opportunity (live incident: reopen computed as 2 AM against a banked ~69°F
            # curve, when outdoor had already dropped below the real 74°F comfort ceiling
            # by 23:00). predicted_indoor is still passed to find_temperature_crossing()
            # to determine which timestamps have a matching pair in both curves — only
            # the compared *value* changes.
            result["evening_open_time"] = find_temperature_crossing(
                predicted_indoor,
                predicted_outdoor,
                lambda ts, o, _i: _nat_vent_reopen_reached(o, _edges(ts).cool),
                after=reopen_scan_after,
            )
        # else: outdoor never genuinely breached comfort_cool anywhere in the
        # forecast window — there is no "got too hot, will cool down later" event
        # to narrate, so evening_open_time stays None (Issue #948).

    _LOGGER.debug(
        "NatVentPlan: nat_vent_cutoff=%s (%s, already_reached=%s), ceiling_breach=%s, precool_start=%s,"
        " evening_open_time=%s",
        result["nat_vent_cutoff"],
        result["nat_vent_cutoff_reason"],
        result["nat_vent_cutoff_already_reached"],
        result["ceiling_breach_time"],
        result["precool_start_time"],
        result["evening_open_time"],
    )

    return result
