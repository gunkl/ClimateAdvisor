"""The occupant-facing surfaces that READ the operation timeline (Issue #1230 R3b).

Occupant view: the card that says "Open windows at 10:00 AM", the card that says what the thermostat does next, the
briefing's list of the day's steps, the Analysis tab's tomorrow column and the REST endpoint used to be five separate
computations of "the plan". They could disagree (Issue #1276: the card told a house at its heat floor to open up while
the plan said nothing of the kind). They now all read ONE timeline (``operation_timeline.Timeline``), so what the
occupant is told in one place is what every other place says.

Pure module: functions of a ``Timeline`` plus the live readings the caller passes in. No engine, classifier, briefing,
coordinator or Home Assistant import (``tests/test_operation_timeline_structural.py`` enforces it). Guards that
are about
the LIVE moment, not the plan (the direction rule against the reading, "the windows are open right now", the occupancy
and fan-mode scope) are applied here on top of the plan step, exactly as the old card applied them; a surface never
advises something the timeline does not hold.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from typing import Any

from . import i18n
from .operation_timeline import (
    Actor,
    MissingFact,
    StepKind,
    Timeline,
    TimelineStep,
    _en,
    render_msg,
    sentence_msg,
    short_msg,
    step_short_text,
    step_text,
)

# Kinds that are the user's window actions (the only "you" steps today).
_WINDOW_KINDS = (StepKind.WINDOWS_OPEN, StepKind.WINDOWS_CLOSE)

# Next Automation: the automation-executed steps it may list, with the catalog message each one gets
# (``timeline.next_automation.<id>``; Issue #1341). The English lives in the catalog; tests scan it for banned words
# ("waiting", "paused", "grace", "window") and clock times (Status Card Ontology: Next Automation never narrates
# mechanism state and never tells the occupant to do something CA cannot do). The time is the card's second value,
# never part of the label. ``{after}`` in ``tou_bank_end`` is what follows the bank, from the shared hold resolver.
NEXT_AUTOMATION_LABEL_KEYS: dict[str, str] = {
    label_id: f"timeline.next_automation.{label_id}"
    for label_id in (
        "briefing_send",
        "wake_band.heat",
        "wake_band.cool",
        "wake_band.check",
        "sleep_band.heat",
        "sleep_band.cool",
        "sleep_band.check",
        "precool_start.weather",
        "precool_start.tou",
        "preheat_start.tou",
        "precool_start.early",  # Issues #2004 / #2008: "Start early"
        "preheat_start.early",
        "natvent_start.predicted",
        "natvent_start.predicted_idle",
        "ceiling_guard",
        "arrival_start",  # Issue #1981
        "arrival_end",
        "comfort_period_start",  # Issue #2004
        "comfort_period_end",
        "tou_bank_end",  # Issue #1404: the end of a time-of-use bank (its high-cost period starts)
        "tou_expansion_start",  # Issue #1404 (mirror): the away/vacation widening for the high-cost period...
        "tou_expansion_end",  # ...and its end
        "tou_peak_start.heat",  # Issue #1984: a "Lower" (or "Off") high-cost period lowers heating...
        "tou_peak_start.cool",  # ...or raises cooling...
        "tou_peak_end.heat",  # ...and the normal range comes back at its end
        "tou_peak_end.cool",
        "tou_peak_off_start.heat",  # Issue #1984 (part C): a period set to Off turns heating off to a safe temperature
        "tou_peak_off_start.cool",
    )
}
NEXT_AUTOMATION_NONE_KEY = "timeline.next_automation.none"  # "No more actions today"

# Kinds a Next Automation candidate may come from that are listed even when they fall on another local day (the
# overnight pre-cool crosses midnight; a forecast-derived start is the next one whenever it is).
_ANYTIME_KINDS = frozenset(
    {StepKind.PRECOOL_START, StepKind.PREHEAT_START, StepKind.NAT_VENT_START, StepKind.CEILING_GUARD}
)


class CardText(str):
    """A card sentence rendered in one language that still carries its message (``.msg``).

    Behaves as the plain ``str`` everywhere (comparison, ``startswith``, JSON, f-strings); a surface that needs the
    message (the ``<field>_msg`` wire sibling, the harness's ``advises_opening``) reads ``.msg``. Joining it with
    another string yields a plain ``str``: a composite sentence must be one ``Msg``."""

    msg: i18n.Msg | None

    def __new__(cls, text: str, msg: i18n.Msg | None = None) -> CardText:
        obj = super().__new__(cls, text)
        obj.msg = msg
        return obj


def card_text(msg: i18n.Msg | str, lang: str = "en") -> CardText:
    """``msg`` rendered in ``lang`` as a ``CardText`` (a plain string stays its own text with no message)."""
    if isinstance(msg, i18n.Msg):
        return CardText(render_msg(msg, lang), msg)
    return CardText(str(msg), None)


def _clock_label(dt: datetime, lang: str = "en") -> str:
    """The clock time of an aware local datetime in ``lang`` (English ``3:05 PM``)."""
    return i18n.format_time(dt, lang)


# ---------------------------------------------------------------------------
# Window steps (Next Action card, briefing, Analysis)
# ---------------------------------------------------------------------------


def window_steps(tl: Timeline, day: Any | None = None) -> list[TimelineStep]:
    """The occupant's window steps, in order; ``day`` (a ``date``) limits them to one local day."""
    return [
        s for s in tl.steps if s.actor == Actor.YOU and s.kind in _WINDOW_KINDS and (day is None or s.ts.date() == day)
    ]


def window_periods(tl: Timeline, day: Any | None = None) -> list[tuple[TimelineStep | None, TimelineStep]]:
    """(open step or None, close step) pairs. An open step is None when the window was already open at generation."""
    periods: list[tuple[TimelineStep | None, TimelineStep]] = []
    pending: TimelineStep | None = None
    for s in window_steps(tl, day):
        if s.kind == StepKind.WINDOWS_OPEN:
            pending = s
        else:
            periods.append((pending, s))
            pending = None
    return periods


def card_user_step(tl: Timeline, now: datetime, *, windows_open: bool) -> TimelineStep | None:
    """The occupant step the Next Action card is about, today only.

    * inside a planned period (its open time reached, its close not): the open step while the windows are shut (the
      occupant should open them), the close step once they are open;
    * otherwise the next window step still ahead today.

    This is the #1276 invariant made concrete: the card never names a window action the timeline does not hold.
    """
    today = now.date()
    for opened, closed in window_periods(tl, today):
        start = opened.ts if opened is not None else None
        if closed.ts <= now:
            continue
        if start is not None and start > now:
            return opened
        # inside the period
        if opened is not None and not windows_open:
            return opened
        return closed
    return None


@dataclass(frozen=True)
class CardLive:
    """The live readings the Next Action card applies on top of the plan step (all internal degrees F)."""

    unit: str
    indoor: float | None
    outdoor: float | None
    windows_open: bool
    direction_ok: bool  # the one live direction rule (coordinator._outdoor_direction_ok) against the armed band
    heat_side_veto: bool  # outdoor cooler than indoor: air going the wrong way for a house the heat is holding
    armed_heat: float
    armed_cool: float
    # Issue #1692: the outdoor dew point (internal F) while the humid-air guard blocks; None = not blocking. Humid air
    # never helps the house: the open step is held and an open window is told to close, worded as "humid outside".
    humid_dp_f: float | None = None
    # Issue #1867: the zone's "Outdoor air not suitable" entity is on. Like humid air, the open step is held and an open
    # window is told to close, worded as "the outdoor air isn't suitable" (checked before the humid wording).
    outdoor_air_blocked: bool = False


DIRECTION_VETO = "direction_veto"  # ``meta["hold_kind"]`` of a window step the live direction rule vetoes


def is_direction_vetoed(step: TimelineStep) -> bool:
    """Whether a window step is marked held by the live direction rule (status ``held``)."""
    return step.status == "held" and step.meta.get("hold_kind") == DIRECTION_VETO


def _open_ok(reason: str, live: CardLive) -> bool:
    """Whether the live direction rule lets the occupant open the windows for an open step with this ``reason``."""
    if live.outdoor_air_blocked or live.humid_dp_f is not None:
        return False  # Issues #1867 / #1692: unsuitable or humid outdoor air never helps, whatever its temperature
    o, i = live.outdoor, live.indoor
    if o is None or i is None:
        return True  # unknown readings never veto
    if live.direction_ok:
        if reason == "windows_open.free_heating" and o > i:
            return True
        if o < i:
            return True
    return False


def _live_open_ok(step: TimelineStep, live: CardLive) -> bool:
    """Whether the live direction rule lets the occupant open the windows for this (already-started) open step."""
    return _open_ok(step.reason, live)


def apply_direction_veto(tl: Timeline, now: datetime, live: CardLive) -> Timeline:
    """Mark the window-open step the live direction rule vetoes right now (Issue #1276, every surface).

    A planned window period can be running while the live reading says opening would work against the house (outdoor
    cooler than a house the heat is holding at its floor, or outdoor not cooler than indoor). The Next Action card
    already said "keep windows closed"; the plan list and the briefing still carried the open step, so the occupant read
    "Open windows" beside "Keep windows closed". This returns a copy of the timeline whose current open step is
    ``held`` (``hold_kind`` ``direction_veto``) and worded with the same sentence as the card. Pure and idempotent; the
    latched plan is never written. Only the step the card is about is touched: a later period stays a plan.
    """
    step = card_user_step(tl, now, windows_open=live.windows_open)
    if (
        step is None
        or step.kind != StepKind.WINDOWS_OPEN
        or step.ts > now
        or is_direction_vetoed(step)
        or _live_open_ok(step, live)
    ):
        return tl
    o, i = live.outdoor, live.indoor
    try:
        if live.outdoor_air_blocked:
            key = "held.direction_veto.outdoor_air"  # Issue #1867
            msg = sentence_msg(key, live.unit)
        elif live.humid_dp_f is not None:
            key = "held.direction_veto.humid"
            msg = sentence_msg(key, live.unit, dew_point=live.humid_dp_f)
        elif live.heat_side_veto:
            assert o is not None
            key = "held.direction_veto.heat"
            msg = sentence_msg(key, live.unit, outdoor=o, floor=live.armed_heat)
        else:
            assert o is not None
            assert i is not None
            key = "held.direction_veto.warm"
            msg = sentence_msg(key, live.unit, outdoor=o, indoor=i)
    except MissingFact:  # unreachable (readings are known above); a surface never fails on a wording
        return tl
    held = replace(
        step,
        text=_en(msg),
        msg=msg,
        meta={**step.meta, "status": "held", "hold": key, "hold_kind": DIRECTION_VETO},
    )
    return replace(tl, steps=tuple(held if s is step else s for s in tl.steps))


def window_card_msg(tl: Timeline, now: datetime, live: CardLive) -> tuple[i18n.Msg | str, TimelineStep] | None:
    """The Next Action card's window sentence as a message, and the step it came from; None when the plan has no
    window step today.

    The timing comes from the timeline step; the direction rule is applied to the live reading (a plan hour that the
    reading now contradicts becomes "keep closed", never an invitation). The veto is a property of the step
    (``apply_direction_veto``), so the card, the plan list and the briefing say the same sentence. A step that
    carries no message (an older replay) answers with its stored English text.
    """
    tl = apply_direction_veto(tl, now, live)
    step = card_user_step(tl, now, windows_open=live.windows_open)
    if step is None:
        return None
    unit = live.unit
    o, i = live.outdoor, live.indoor
    known = o is not None and i is not None
    if step.kind == StepKind.WINDOWS_OPEN:
        if step.ts > now:
            return i18n.Msg("timeline.card.open_at", t=i18n.Time(step.ts)), step
        if is_direction_vetoed(step):
            return (step.msg if step.msg is not None else step.text), step
        if known:
            assert o is not None
            assert i is not None
            params = {"outdoor": i18n.Temp(o, unit), "indoor": i18n.Temp(i, unit)}
            if step.reason == "windows_open.free_heating" and o > i:
                return i18n.Msg("timeline.card.open_briefly", **params), step
            return i18n.Msg("timeline.card.open_cooler", **params), step
        return i18n.Msg("timeline.card.open_unknown"), step
    # a close step
    if live.windows_open and live.outdoor_air_blocked:  # Issue #1867: unsuitable outdoor air is coming in
        return i18n.Msg("timeline.card.close_outdoor_air"), step
    if live.windows_open and live.humid_dp_f is not None:  # Issue #1692: humid air is coming in
        return i18n.Msg("timeline.card.close_humid", dew_point=i18n.Temp(live.humid_dp_f, unit)), step
    if live.windows_open and known and not live.direction_ok:
        assert o is not None
        assert i is not None
        params = {"outdoor": i18n.Temp(o, unit), "indoor": i18n.Temp(i, unit)}
        if live.heat_side_veto:
            return i18n.Msg("timeline.card.close_hold_heat", **params), step
        return i18n.Msg("timeline.card.close_not_helping", **params), step
    return i18n.Msg("timeline.card.close_by", t=i18n.Time(step.ts)), step


def window_card_text(
    tl: Timeline, now: datetime, live: CardLive, lang: str = "en"
) -> tuple[CardText, TimelineStep] | None:
    """The Next Action card's window text (in ``lang``, carrying its message) and the step it came from, or None
    when the plan has no window step today. See ``window_card_msg`` for the rules."""
    got = window_card_msg(tl, now, live)
    return None if got is None else (card_text(got[0], lang), got[1])


# ---------------------------------------------------------------------------
# Windows recommended (Issue #1749): the plan's window answer as a state, for automations
# ---------------------------------------------------------------------------

# ``reason`` codes of the Windows recommended binary sensor (machine-stable; the texts are in strings.json,
# ``entity.binary_sensor.windows_recommended.state_attributes.reason.state``). The recommended-now codes say why opening
# helps, the others why the windows stay closed.
WINDOWS_REASON_COOLER = "cooler_outside"  # inside a planned period: cooler outside air helps the house
WINDOWS_REASON_FREE_HEATING = "free_heating"  # inside a planned period: the outside is warmer and the house needs it
WINDOWS_REASON_HUMID = "humid_outside"  # the humid-air guard (#1691/#1692) keeps the windows closed
WINDOWS_REASON_OUTDOOR_AIR = "outdoor_air"  # the "Outdoor air not suitable" entity (#1867) keeps the windows closed
WINDOWS_REASON_WARMING = "warming_outside"  # outside is not cooler than inside: opening would warm the house
WINDOWS_REASON_TOO_COOL = "too_cool"  # outside is cooler than a house the heat is holding at its floor
WINDOWS_REASON_NONE = "none"  # no window period right now (nothing holds the windows shut but the plan itself)
WINDOWS_REASONS = (
    WINDOWS_REASON_COOLER,
    WINDOWS_REASON_FREE_HEATING,
    WINDOWS_REASON_HUMID,
    WINDOWS_REASON_OUTDOOR_AIR,
    WINDOWS_REASON_WARMING,
    WINDOWS_REASON_TOO_COOL,
    WINDOWS_REASON_NONE,
)
_VETO_REASONS = {
    "held.direction_veto.outdoor_air": WINDOWS_REASON_OUTDOOR_AIR,
    "held.direction_veto.humid": WINDOWS_REASON_HUMID,
    "held.direction_veto.heat": WINDOWS_REASON_TOO_COOL,
    "held.direction_veto.warm": WINDOWS_REASON_WARMING,
}


@dataclass(frozen=True)
class WindowsRecommendation:
    """The plan's window answer right now: ``on`` (open them now), why, and the plan's next open / close times."""

    on: bool
    reason: str
    next_open: datetime | None
    next_close: datetime | None
    planned_today: bool  # ANOTHER window period still starts later today (its open step is ahead)
    refresh_at: datetime | None = None  # when the answer next changes by the plan's own times (the entity's timer)


def windows_recommendation(tl: Timeline, now: datetime, live: CardLive) -> WindowsRecommendation:
    """Whether the plan says the windows should be open now, read off the SAME plan the other surfaces read.

    The answer is the chart strip's "Win plan" row at ``now`` (``planned_windows_open``: a window period of the plan,
    the live-vetoed one left out) with the Next Action card's live rules on top: with the windows open while the card
    says "close the windows" (humid air coming in, or the direction rule failing), and with them shut inside a running
    period whose open step is not the card's step today (open already at plan time, or across midnight), the answer is
    off. Nothing is planned here; the open and close times are the plan's own steps (a period the live rule vetoes is
    not counted, as in the briefing and the strips). ``planned_today`` is True when ANOTHER window period still starts
    later today (its open step is ahead).
    """
    tl = apply_direction_veto(tl, now, live)
    periods = [(o, c) for o, c in window_periods(tl) if o is None or not is_direction_vetoed(o)]
    opens = [o.ts for o, _c in periods if o is not None and o.ts > now]
    closes = [c.ts for _o, c in periods if c.ts > now]
    next_open = min(opens, default=None)
    next_close = min(closes, default=None)
    planned_today = any(t.date() == now.date() for t in opens)

    current = next(
        ((o, c) for o, c in periods if (o.ts if o is not None else now) <= now < c.ts),
        None,
    )
    known = live.outdoor is not None and live.indoor is not None

    def answer(on: bool, reason: str, *, held_until: datetime | None = None) -> WindowsRecommendation:
        due = [t for t in (next_open, next_close, held_until) if t is not None]
        return WindowsRecommendation(on, reason, next_open, next_close, planned_today, min(due, default=None))

    def veto_reason() -> str:
        if live.outdoor_air_blocked:
            return WINDOWS_REASON_OUTDOOR_AIR
        if live.humid_dp_f is not None:
            return WINDOWS_REASON_HUMID
        return WINDOWS_REASON_TOO_COOL if live.heat_side_veto else WINDOWS_REASON_WARMING

    if current is not None:
        opened, closes_at = current
        if live.windows_open:
            if live.outdoor_air_blocked:
                return answer(False, WINDOWS_REASON_OUTDOOR_AIR)
            if live.humid_dp_f is not None:
                return answer(False, WINDOWS_REASON_HUMID)
            if known and not live.direction_ok:
                return answer(False, veto_reason())
        elif not _open_ok(opened.reason if opened is not None else "", live):
            # windows shut inside a running period the open step of which is not today's card step (open already at
            # plan time, or a period across midnight): the same live open rule the veto applies to the card's step
            return answer(False, veto_reason(), held_until=closes_at.ts)
        # the card's own wording for an open that warms the house (outdoor warmer, direction still fine)
        free_heat = known and live.outdoor is not None and live.indoor is not None and live.outdoor > live.indoor
        return answer(True, WINDOWS_REASON_FREE_HEATING if free_heat else WINDOWS_REASON_COOLER)
    step = card_user_step(tl, now, windows_open=live.windows_open)
    if live.outdoor_air_blocked:
        reason = WINDOWS_REASON_OUTDOOR_AIR
    elif live.humid_dp_f is not None:
        reason = WINDOWS_REASON_HUMID
    elif step is not None and is_direction_vetoed(step):
        reason = _VETO_REASONS.get(str(step.meta.get("hold")), WINDOWS_REASON_WARMING)
    else:
        reason = WINDOWS_REASON_NONE
    held_close = None
    if step is not None and is_direction_vetoed(step):
        held_close = min((c.ts for o, c in window_periods(tl) if o is step and c.ts > now), default=None)
    return answer(False, reason, held_until=held_close)


# Issue #1341 (Q6): the cards whose message tells the occupant to open windows. The harness and the invariant tests
# read the message KEY, never the English text. A card written elsewhere (the degraded next-action branches) adds its
# own key here. ``test_every_english_open_windows_advice_key_is_listed`` derives the candidates from the catalogs.
ADVISES_OPENING_KEYS = frozenset(
    {
        "timeline.card.open_at",
        "timeline.card.open_briefly",
        "timeline.card.open_cooler",
        "timeline.card.open_unknown",
        # the legacy Next Action branches (status area) that tell the occupant to open windows
        "status.next_action.open_windows_at",
        "status.next_action.open_windows_cooler",
        "status.next_action.open_windows_cooler_fan",
        "status.next_action.open_windows_maybe",
        "status.next_action.open_briefly_warmer",
        "status.next_action.hot_open_from",
        "status.next_action.hot_open_until",
    }
)


def advises_opening(card: Any) -> bool:
    """Whether a Next Action card tells the occupant to open windows (the invariant tests and the harness hook use
    it). Reads the card's message key; a bare string carries none and never advises."""
    msg = card if isinstance(card, i18n.Msg) else getattr(card, "msg", None)
    return isinstance(msg, i18n.Msg) and msg.key in ADVISES_OPENING_KEYS


# ---------------------------------------------------------------------------
# Next Automation
# ---------------------------------------------------------------------------


def _label_key(step: TimelineStep) -> str | None:
    k = step.kind
    if k == StepKind.BRIEFING_SEND:
        return "briefing_send"
    if k == StepKind.WAKE_BAND:
        return (
            "wake_band.heat" if step.mode == "heat" else "wake_band.cool" if step.mode == "cool" else "wake_band.check"
        )
    if k == StepKind.SLEEP_BAND:
        return (
            "sleep_band.heat"
            if step.mode == "heat"
            else "sleep_band.cool"
            if step.mode == "cool"
            else "sleep_band.check"
        )
    if step.reason in ("pre_cool_start.early", "pre_heat_start.early"):
        return "precool_start.early" if k == StepKind.PRECOOL_START else "preheat_start.early"
    if k == StepKind.PRECOOL_START:
        return "precool_start.tou" if step.reason == "pre_cool_start.tou" else "precool_start.weather"
    if k == StepKind.PREHEAT_START:
        return "preheat_start.tou"
    if k == StepKind.NAT_VENT_START:
        # the planned one follows the occupant's window; Issue #1876: a night start that begins idle says so
        return step.reason if step.reason in ("natvent_start.predicted", "natvent_start.predicted_idle") else None
    if k == StepKind.CEILING_GUARD:
        return "ceiling_guard"
    if k == StepKind.SETPOINT_CHANGE and step.reason.startswith("setpoint_change.arrival_"):
        return step.reason.removeprefix("setpoint_change.")  # Issue #1981
    if k == StepKind.SETPOINT_CHANGE and step.reason.startswith("setpoint_change.comfort_period_"):
        return step.reason.removeprefix("setpoint_change.")  # Issue #2004
    if k == StepKind.SETPOINT_CHANGE and step.reason == "setpoint_change.tou_expansion_start":
        return "tou_expansion_start"
    if k == StepKind.SETPOINT_CHANGE and step.reason == "setpoint_change.tou_expansion_end":
        return "tou_expansion_end"
    if k == StepKind.SETPOINT_CHANGE and step.reason.startswith("setpoint_change.tou_peak_off_"):
        fam = step.reason.removeprefix("setpoint_change.tou_peak_off_").removesuffix("_start")  # Issue #1984 part C
        return f"tou_peak_off_start.{fam}" if fam in ("heat", "cool") else None
    if k == StepKind.SETPOINT_CHANGE and step.reason.startswith("setpoint_change.tou_peak_"):
        fam, _, edge = step.reason.removeprefix("setpoint_change.tou_peak_").partition("_")  # heat_start -> start.heat
        return f"tou_peak_{edge}.{fam}" if fam in ("heat", "cool") and edge in ("start", "end") else None
    return None


_TEMP_LABELS = frozenset(
    {
        "sleep_band.heat",
        "sleep_band.cool",
        "precool_start.weather",
        "precool_start.tou",
        "preheat_start.tou",
        "tou_expansion_start",
        "tou_expansion_end",
        "tou_peak_start.heat",
        "tou_peak_start.cool",
        "tou_peak_end.heat",
        "tou_peak_end.cool",
        "tou_peak_off_start.heat",
        "tou_peak_off_start.cool",
        "precool_start.early",
        "preheat_start.early",
        "natvent_start.predicted_idle",  # Issue #1876: "fan starts at {temp}" = the cycling on-point (target_f)
    }
)


def next_automation_label_msg(step: TimelineStep, unit: str) -> i18n.Msg | None:
    """The Next Automation card label for one CA step as a message, or None when the step is not a card candidate."""
    key = _label_key(step)
    if key is None:
        return None
    catalog_key = NEXT_AUTOMATION_LABEL_KEYS[key]
    if key.startswith("comfort_period_"):
        floor, ceiling = (i18n.Temp(float(step.facts[k]), unit) for k in ("floor", "ceiling"))
        return i18n.Msg(catalog_key, name=str(step.facts["name"]), floor=floor, ceiling=ceiling)
    if key not in _TEMP_LABELS:
        return i18n.Msg(catalog_key)
    facts = step.facts
    if key == "sleep_band.heat":
        temp = facts.get("floor")
    elif key == "sleep_band.cool":
        temp = facts.get("ceiling")
    else:
        temp = step.target_f
    if temp is None:
        return None
    return i18n.Msg(catalog_key, temp=i18n.Temp(float(temp), unit))


def next_automation_label(step: TimelineStep, unit: str, lang: str = "en") -> CardText | None:
    """The Next Automation card label for one CA step in ``lang`` (carrying its message), or None."""
    msg = next_automation_label_msg(step, unit)
    return None if msg is None else card_text(msg, lang)


def tou_bank_end_label_msg(after: str | i18n.Msg) -> i18n.Msg:
    """The Next Automation label for the end of a time-of-use bank (Issue #1404); ``after`` is the band text that
    follows it (``automation.hold_after_text()``), so the card says the same as Status and the plan list."""
    return i18n.Msg(NEXT_AUTOMATION_LABEL_KEYS["tou_bank_end"], after=after)


def tou_bank_end_label(after: str | i18n.Msg, lang: str = "en") -> CardText:
    return card_text(tou_bank_end_label_msg(after), lang)


def next_automation_candidates(
    tl: Timeline, now: datetime, unit: str, lang: str = "en"
) -> list[tuple[datetime, CardText, TimelineStep]]:
    """Every automation-executed step that is still ahead, with its card label (earliest first)."""
    out: list[tuple[datetime, CardText, TimelineStep]] = []
    for s in tl.steps:
        if s.actor != Actor.CA or s.ts <= now:
            continue
        if s.ts.date() != now.date() and s.kind not in _ANYTIME_KINDS:
            continue
        label = next_automation_label(s, unit, lang)
        if label is not None:
            out.append((s.ts, label, s))
    out.sort(key=lambda e: e[0])
    return out


def next_automation(
    tl: Timeline, now: datetime, unit: str, lang: str = "en"
) -> tuple[CardText, str, TimelineStep | None]:
    """(action, time label, step) for the card; ("No more actions today", "", None) when nothing is left."""
    cands = next_automation_candidates(tl, now, unit, lang)
    if not cands:
        return card_text(i18n.Msg(NEXT_AUTOMATION_NONE_KEY), lang), "", None
    ts, label, step = cands[0]
    return label, _clock_label(ts, lang), step


# ---------------------------------------------------------------------------
# Briefing operations section
# ---------------------------------------------------------------------------

_OPERATIONS_MAX_STEPS = 12


def operations_msgs(tl: Timeline, now: datetime, *, until: datetime | None = None) -> list[i18n.Msg | str]:
    """The briefing's list of what happens next, as each step's message (its stored English when it carries none).

    Today's remaining steps up to ``until`` (default: the next local midnight), in time order. The daily briefing send
    itself is not listed (it is how the occupant is reading this).
    """
    end = (
        until if until is not None else datetime.combine(now.date() + timedelta(days=1), time(0, 0), tzinfo=now.tzinfo)
    )
    steps = [
        s
        for s in tl.steps
        if s.ts >= now - timedelta(minutes=1) and s.ts < end and s.kind != StepKind.BRIEFING_SEND and s.status != "done"
    ]
    return [s.msg if s.msg is not None else s.text for s in steps[:_OPERATIONS_MAX_STEPS]]


def operations_lines(tl: Timeline, now: datetime, *, until: datetime | None = None, lang: str = "en") -> list[str]:
    """``operations_msgs`` as bulleted text lines in ``lang`` (the coordinator's ``timeline_operations_lines``)."""
    return [f"  • {render_msg(m, lang)}" for m in operations_msgs(tl, now, until=until)]


# ---------------------------------------------------------------------------
# Window times for the briefing facts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TimelineWindows:
    """Today's window periods as the timeline holds them (the briefing's close/open facts read this)."""

    periods: tuple[tuple[datetime | None, datetime], ...]
    # The period the live direction rule vetoes right now (its open step is held): the briefing says "closed for now"
    # instead of "close by", and does not promise the open. None, "heat", "warm", "humid" (Issue #1692) or
    # "outdoor_air" (Issue #1867): which sentence the step carries.
    vetoed: str | None = None


def timeline_windows(tl: Timeline, day: Any) -> TimelineWindows:
    live: list[tuple[datetime | None, datetime]] = []
    vetoed: str | None = None
    for o, c in window_periods(tl, day):
        if o is not None and is_direction_vetoed(o):
            hold = o.meta.get("hold")
            vetoed = {
                "held.direction_veto.heat": "heat",
                "held.direction_veto.humid": "humid",
                "held.direction_veto.outdoor_air": "outdoor_air",  # Issue #1867
            }.get(str(hold), "warm")
            continue
        live.append((o.ts if o else None, c.ts))
    return TimelineWindows(tuple(live), vetoed)


# ---------------------------------------------------------------------------
# Chart activity strips right of NOW (Issue #1436)
# ---------------------------------------------------------------------------
#
# Occupant view: under the chart, each activity strip is solid where it shows what happened and faded where it shows
# what the plan expects. The faded part used to come from an older hour-by-hour predictor that knew nothing of the
# plan's close time, the comfort floor or the night strategy, so it drew "Nat-vent" and "Win plan" all night under a
# plan that said "7:14 PM: close the windows". Every faded strip is now a span of the plan itself: a window period
# (open step to close step), a nat-vent session (start step to stop step), a predicted heat/AC run, the setback the plan
# holds, an override CA resumes from. Nothing here plans; the spans are read off the timeline.

STRIP_ROWS = ("heating", "cooling", "fan", "natvent", "windows", "windowsplan", "away", "override")


def _window_spans(tl: Timeline, now: datetime) -> list[tuple[datetime, datetime, TimelineStep]]:
    """The plan's window periods as (start, end, the step the hover names), vetoed periods left out.

    A period already open when the plan was made has no open step: it runs from ``now``. A period the live direction
    rule vetoes (its open step is held, the card says "keep windows closed") is not a period the plan expects, exactly
    as the briefing's window times leave it out (``timeline_windows``). The hover names the step still ahead: the open
    step before the period starts, the close step once it has.
    """
    out: list[tuple[datetime, datetime, TimelineStep]] = []
    for o, c in window_periods(tl):
        if o is not None and is_direction_vetoed(o):
            continue
        start = o.ts if o is not None else min(now, c.ts)
        out.append((start, c.ts, o if o is not None and o.ts > now else c))
    return out


def planned_windows_open(tl: Timeline, at: datetime) -> bool:
    """Whether the plan expects the windows open at ``at`` (one of its window periods covers it).

    The chart log records this on every row (``windows_planned``) so the PAST "Win plan" strip shows what the plan said
    at the time, the same meaning as the faded part (Issue #1436).
    """
    return any(a <= at < b for a, b, _s in _window_spans(tl, at))


def _session_spans(
    steps: list[TimelineStep], start_kind: StepKind, stop_kind: StepKind, now: datetime
) -> list[tuple[datetime, datetime, TimelineStep | None, TimelineStep | None]]:
    """(start, end, start step, stop step) pairs of a start/stop step kind, in time order.

    A stop with no start before it is a session already running when the plan was made (``now`` on). A start with no
    stop is returned with ``end == start`` and no stop step (the caller decides what ends it).
    """
    out: list[tuple[datetime, datetime, TimelineStep | None, TimelineStep | None]] = []
    pending: TimelineStep | None = None
    for s in steps:
        if s.kind == start_kind:
            pending = pending or s
        elif s.kind == stop_kind:
            out.append((pending.ts if pending is not None else min(now, s.ts), s.ts, pending, s))
            pending = None
    if pending is not None:
        out.append((pending.ts, pending.ts, pending, None))
    return out


def _intersect(a: datetime, b: datetime, periods: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    return [(max(a, pa), min(b, pb)) for pa, pb in periods if min(b, pb) > max(a, pa)]


def _about_min(minutes: float) -> int:
    return max(5, int(round(minutes / 5.0)) * 5)


def _run_msg(mode: str, minutes: float, start: datetime, end: datetime, *, placed: bool = True) -> i18n.Msg:
    """A predicted run's hover sentence as a message (``timeline.strip.run_<heat|cool>_<placed|around>``)."""
    word = "heat" if mode == "heat" else "cool"
    return i18n.Msg(
        f"timeline.strip.run_{word}_{'placed' if placed else 'around'}",
        minutes=_about_min(minutes),
        start=i18n.Time(start),
        end=i18n.Time(end),
    )


def _run_bars(run: Any) -> tuple[list[tuple[datetime, datetime]], bool]:
    """Where a predicted run's expected minutes are drawn (owner decision, Issue #1436): ``(bars, placed)``.

    The bar is the run's MINUTES, never its whole window: a run of about 20 min of heat spread over a 3 h window is
    20 min of bar. ``placed``: the plan's own placement (``PredictedRun.bursts``: each 15-minute simulation step's
    minutes, drawn from that step's start; touching bars merge). Without it (a run from an older payload or a test),
    the minutes are drawn from the window's start (the run holds the edge from the moment the house reaches it) and the
    hover says "around".
    """
    bursts = list(getattr(run, "bursts", ()) or ())
    bars: list[tuple[datetime, datetime]] = []
    if bursts:
        for t, m in sorted(bursts):
            if m <= 0:
                continue
            a, b = max(t, run.start), min(t + timedelta(minutes=float(m)), run.end)
            if b <= a:
                continue
            if bars and a <= bars[-1][1] + timedelta(seconds=1):
                bars[-1] = (bars[-1][0], max(bars[-1][1], b))
            else:
                bars.append((a, b))
        return bars, True
    end = min(run.start + timedelta(minutes=float(run.minutes)), run.end)
    return ([(run.start, end)] if end > run.start else []), False


def _step_minutes(step: TimelineStep) -> float | None:
    """A duration the plan step itself states (``facts`` ``minutes`` / ``duration_min``), or None."""
    for key in ("minutes", "duration_min"):
        v = step.facts.get(key)
        if isinstance(v, (int, float)) and v > 0:
            return float(v)
    return None


def _duration_bar(
    a: datetime, b: datetime, step: TimelineStep | None
) -> tuple[datetime, datetime, dict[str, Any] | None]:
    """A fan / nat-vent bar whose plan step states a duration shows that duration, not the whole span (the owner's
    rule for runs, mirrored; Issue #1436). No step emitted today carries one (nat-vent sessions and the night strategy's
    fan advice are periods), so this keeps the span; it is the rule a future duration-bearing step gets."""
    minutes = _step_minutes(step) if step is not None else None
    if minutes is None or b - a <= timedelta(minutes=minutes):
        return a, b, None
    extra = {"window_start": a.isoformat(), "window_end": b.isoformat(), "minutes": round(minutes, 1), "placed": False}
    return a, a + timedelta(minutes=minutes), extra


def strip_spans(tl: Timeline, now: datetime, lang: str = "en") -> list[dict[str, Any]]:
    """The chart's activity strips from ``now`` to the end of the plan, read off the timeline (Issue #1436).

    One dict per span: ``row`` (a ``STRIP_ROWS`` id), ``start`` / ``end`` (ISO), ``kind`` (the step kind it came from,
    or ``run``), ``step_id``, ``step_ts`` and ``actor`` of that step, ``text`` (the plan step's own sentence),
    ``text_short`` (that sentence without its leading time, as the plan list shows it) and ``confidence``. A run has no
    step: its ``text`` is its own sentence and ``step_ts`` is None.
    Rules (docs/operation-timeline-spec.md, "Chart activity strips"):

    * ``windowsplan``: each window period, open step to close step (``window_periods``); a period open already runs
      from now; a period the live direction rule vetoes is left out.
    * ``natvent``: each nat-vent session, start step to stop step (a stop with no start: a session running now; a
      start with no stop ends at the next window close), clipped to the window periods: the session only runs while a
      window the plan opens is open.
    * ``fan``: the fan those sessions run, plus the night strategy's fan steps (fan on to fan off).
    * ``heating`` / ``cooling``: the plan's predicted heat and AC runs (``DetailedTimeline.runs``), drawn as the run's
      expected MINUTES where the plan places them (``_run_bars``, owner decision), never the whole run window; each bar
      carries ``run``, ``window_start``, ``window_end``, ``minutes`` and ``placed``.
    * ``away``: the setback the plan holds now (``setback_start``): to the next midnight for Away (the plan holds the
      home band from tomorrow, ``operation_timeline._occupancy_for``), to the end of the plan for Vacation.
    * ``override``: an occupant change CA holds, from now to the ``resume_schedule`` step.
    * ``windows`` (windows physically open) has no plan part: the plan's expectation is ``windowsplan``.

    ``text`` / ``text_short`` are in ``lang``; ``text_msg`` / ``text_short_msg`` are their ``Msg.to_wire()`` siblings
    (Issue #1341), present when the span's sentence is a message.
    """
    horizon = tl.horizon_end
    steps = sorted(tl.steps, key=lambda s: s.ts)
    out: list[dict[str, Any]] = []

    def add(
        row: str,
        a: datetime,
        b: datetime,
        step: TimelineStep | None,
        *,
        text: i18n.Msg | str = "",
        kind: str = "",
        extra: dict[str, Any] | None = None,
    ) -> None:
        a2, b2 = max(a, now), min(b, horizon)
        if b2 <= a2:
            return
        if step is not None:
            msg = step.msg
            full, short = step_text(step, lang), step_short_text(step, lang)
        else:
            msg = text if isinstance(text, i18n.Msg) else None
            full = short = render_msg(text, lang)
        out.append(
            {
                **(extra or {}),
                "row": row,
                "start": a2.isoformat(),
                "end": b2.isoformat(),
                "kind": step.kind.value if step is not None else kind,
                "step_id": step.id if step is not None else "",
                "step_ts": step.ts.isoformat() if step is not None else None,
                "actor": step.actor.value if step is not None else Actor.CA.value,
                "text": full,
                # the hover shows the step's time beside it, so the sentence without its leading time (#1399)
                "text_short": short,
                **({"text_msg": msg.to_wire(), "text_short_msg": short_msg(msg).to_wire()} if msg is not None else {}),
                "confidence": step.confidence if step is not None else "ok",
            }
        )

    windows = _window_spans(tl, now)
    periods = [(a, b) for a, b, _s in windows]
    for a, b, step in windows:
        add("windowsplan", a, b, step)

    vetoed_ids = {s.id for s in steps if is_direction_vetoed(s) and s.id}
    sessions: list[tuple[datetime, datetime, TimelineStep | None, dict[str, Any] | None]] = []
    for a, b, start, stop in _session_spans(steps, StepKind.NAT_VENT_START, StepKind.NAT_VENT_STOP, now):
        if start is not None and start.after in vetoed_ids:
            continue  # the fan session that follows an open the live rule vetoes is not expected either
        if stop is None:
            close = next((c for c in steps if c.kind == StepKind.WINDOWS_CLOSE and c.ts > a), None)
            if close is None:
                continue  # a predicted start with nothing in the plan to end it: its marker on the chart names it
            b = close.ts
        hover = start if start is not None and start.ts > now else (stop or start)
        for ia, ib in _intersect(a, b, periods):
            ia, ib, ex = _duration_bar(ia, ib, start)
            sessions.append((ia, ib, hover, ex))
            add("natvent", ia, ib, hover, extra=ex)
    for ia, ib, hover, ex in sessions:
        add("fan", ia, ib, hover, extra=ex)
    for a, b, on, off in _session_spans(steps, StepKind.FAN_ON, StepKind.FAN_OFF, now):
        if off is None:
            continue
        a, b, ex = _duration_bar(a, b, on)
        add("fan", a, b, on if on is not None and on.ts > now else off, extra=ex)

    for idx, r in enumerate(getattr(tl, "runs", ()) or ()):
        row = "heating" if r.mode == "heat" else "cooling" if r.mode == "cool" else None
        if row is None:
            continue
        bars, placed = _run_bars(r)
        text = _run_msg(r.mode, r.minutes, r.start, r.end, placed=placed)
        extra = {
            "run": idx,
            "window_start": r.start.isoformat(),
            "window_end": r.end.isoformat(),
            "minutes": round(float(r.minutes), 1),
            "placed": placed,
        }
        for a, b in bars:
            add(row, a, b, None, text=text, kind="run", extra=extra)

    for s in steps:
        if s.kind == StepKind.SETBACK_START:
            end = (
                horizon
                if s.reason.endswith(".vacation")
                else datetime.combine(s.ts.date() + timedelta(days=1), time(0, 0), tzinfo=s.ts.tzinfo)
            )
            add("away", s.ts, end, s)
        elif s.kind == StepKind.RESUME_SCHEDULE:
            add("override", now, s.ts, s)

    order = {r: i for i, r in enumerate(STRIP_ROWS)}
    out.sort(key=lambda d: (order.get(d["row"], 99), d["start"]))
    return out


def strip_covers(spans: list[dict[str, Any]], row: str, at: datetime) -> bool:
    """Whether a ``strip_spans`` row covers the instant ``at`` (start inclusive, end exclusive)."""
    for d in spans:
        if d.get("row") != row:
            continue
        try:
            if datetime.fromisoformat(d["start"]) <= at < datetime.fromisoformat(d["end"]):
                return True
        except KeyError, TypeError, ValueError:
            continue
    return False


# ---------------------------------------------------------------------------
# REST view
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Plan list row text (Issue #1399)
# ---------------------------------------------------------------------------

# The time a table sentence opens with ("8:30 PM: ", "Sun 6:15 AM: "): ``operation_timeline._fmt_time`` plus ": ".
# Kept loose on the weekday and AM/PM words (strftime is locale-dependent); a sentence that does not open with a time
# (a direction-veto rewrite, a summary) does not match and is left whole.
_TIME_LEAD = re.compile(r"^(?:[^\W\d]{2,4}\.? )?\d{1,2}:\d{2}(?: ?[^\W\d]{1,4}\.?)?: ")

# After the time is gone: leading phrases rewritten so the row reads as its own sentence. (old, new, actor or None for
# any actor); the first match wins, so the specific phrases come before the bare "CA ". "CA" is dropped only on a CA
# step, where the row's actor badge already says CA; an occupant step keeps its "you" wording.
_LEAD_REWRITES: tuple[tuple[str, str, str | None], ...] = (
    ("bedtime, CA ", "bedtime: ", Actor.CA.value),
    ("bedtime, ", "bedtime: ", None),
    ("nobody is home, CA ", "nobody is home: ", Actor.CA.value),
    ("vacation mode, CA ", "vacation mode: ", Actor.CA.value),
    ("high-cost period, CA ", "high-cost period: ", Actor.CA.value),
    ("the high-cost period ends, CA ", "the high-cost period ends: ", Actor.CA.value),
    ("once a window is open, CA ", "once a window is open: ", Actor.CA.value),
    ("your change ends and CA ", "your change ends: ", Actor.CA.value),
    ("CA ", "", Actor.CA.value),
)
# Issue #2004: "comfort period Morning starts, CA ...": the period's own name comes first, so no fixed lead matches.
_MID_REWRITES: tuple[tuple[str, str], ...] = ((" starts, CA ", " starts: "), (" ends, CA ", " ends: "))


def plan_list_text(text: str, actor: str) -> str:
    """A step's sentence as the "Next 24 hours" row shows it, beside its own time and actor badge.

    The row's left columns already show the time (with the weekday on another day) and who acts, so the sentence's own
    leading time is dropped, a leading "CA" is dropped on a CA step, and the first letter is capitalised:
    "8:30 PM: bedtime, CA switches to the sleep band, ..." -> "Bedtime: switches to the sleep band, ...".
    Derived from the final sentence (after any hold or veto rewrite), so it never says anything the full sentence does
    not; the full ``text`` stays the canonical wording for every surface that shows a step on its own.
    """
    m = _TIME_LEAD.match(text)
    if m is None:
        return text
    rest = text[m.end() :]
    if actor == Actor.CA.value:
        for old, new in _MID_REWRITES:
            rest = rest.replace(old, new, 1)
    for old, new, who in _LEAD_REWRITES:
        if (who is None or who == actor) and rest.startswith(old):
            rest = new + rest[len(old) :]
            break
    if not rest:
        return text
    return rest[0].upper() + rest[1:]


def timeline_api_payload(
    contract: dict[str, Any], detail: dict[str, Any] | None, unit: str, convert: Any, lang: str = "en"
) -> dict[str, Any]:
    """The REST body: the contract dict with temperatures in the display unit, ``unit`` added, and each step's
    ``text_short`` (its plan-list row wording, ``plan_list_text``; a view field, not part of the stored contract).

    ``convert`` is the caller's ``display_temp(value_f, unit)`` (kept out of this module so it stays unit-library
    free). Sentences are rendered here in ``lang`` from each step's message (``text_msg``, the wire sibling kept in
    the body; ``text_short_msg`` is the row wording's); a step without one keeps its stored English. Only the numeric
    fields convert.
    """
    out = dict(contract)
    out["unit"] = unit
    steps = []
    for s in contract.get("steps", []):
        s2 = dict(s)
        wire = s2.get("text_msg")
        if isinstance(wire, dict):
            msg = i18n.Msg.from_wire(wire)
            s2["text"] = render_msg(msg, lang)
            s2["text_short"] = render_msg(short_msg(msg), lang)
            s2["text_short_msg"] = short_msg(msg).to_wire()
        else:
            s2["text_short"] = plan_list_text(str(s2.get("text", "")), str(s2.get("actor", "")))
        if s2.get("target_f") is not None:
            s2["target_f"] = convert(s2["target_f"], unit)
        meta = dict(s2.get("meta") or {})
        facts = dict(meta.get("facts") or {})
        for key in ("floor", "ceiling", "setpoint", "target", "edge"):
            if isinstance(facts.get(key), (int, float)):
                facts[key] = convert(facts[key], unit)
        if "delta" in facts and isinstance(facts["delta"], (int, float)):
            facts["delta"] = round(float(facts["delta"]) * (5.0 / 9.0 if unit == "celsius" else 1.0), 1)
        meta["facts"] = facts
        s2["meta"] = meta
        steps.append(s2)
    out["steps"] = steps
    out["path"] = [{**p, "temp_f": convert(p["temp_f"], unit)} for p in contract.get("path", [])]
    if detail is not None:
        d = dict(detail)
        if d.get("summary_msg"):
            d["summary"] = [render_msg(i18n.Msg.from_wire(w), lang) for w in d["summary_msg"]]
        d["band"] = [
            {**b, "floor": convert(b["floor"], unit), "ceiling": convert(b["ceiling"], unit)} for b in d.get("band", [])
        ]
        d["days"] = [
            {
                **day,
                **{k: convert(day[k], unit) for k in ("expected_high", "expected_low") if day.get(k) is not None},
            }
            for day in d.get("days", [])
        ]
        out["detail"] = d
    return out
