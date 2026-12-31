"""When tonight's overnight pre-cool starts (Issues #258 / #1371 / #1378).

Occupant view: before a warmer day the air conditioner cools the home a little further while you sleep. This works
out when that starts: after the windows close when that is during the night, else four hours before you wake up, never
before bedtime. When natural ventilation stops early the start moves forward, never back.

Pure: no Home Assistant state is read here. ``pre_cool_live`` runs the timer and holds what was decided.
"""

from __future__ import annotations

import logging
from datetime import date, datetime, time, timedelta
from datetime import time as dt_time
from typing import TYPE_CHECKING, Any, NamedTuple

from homeassistant.util import dt as dt_util

from .const import (
    CONF_NAT_VENT_HYSTERESIS_F,
    CONF_SLEEP_COOL,
    CONF_SLEEP_HEAT,
    CONF_THRESHOLD_HOT,
    DEFAULT_SLEEP_COOL,
    DEFAULT_SLEEP_HEAT,
    DEFAULT_THRESHOLD_HOT,
    HOT_DAY_PRE_COOL_MODIFIER,
    NAT_VENT_HYSTERESIS_F,
    PRE_COOL_POST_NAT_VENT_DELAY_MINUTES,
    PRE_COOL_WAKE_OFFSET_HOURS,
    TREND_THRESHOLD_MODERATE,
    TREND_THRESHOLD_SIGNIFICANT,
)
from .schedule_times import (
    CONF_SLEEP_TIME,
    CONF_WAKE_TIME,
    _in_sleep_window,
    next_schedule_event,
    schedule_time,
    sleep_plan,
)
from .time_utils import instant_after

if TYPE_CHECKING:
    from .classifier import DayClassification

_LOGGER = logging.getLogger(__name__)


def pre_cool_sleep_window_config(config: dict) -> dict:
    """``config`` with the pre-cool code's own sleep/wake defaults (22:30 / 06:30) filled in (Issue #1371).

    ``_in_sleep_window()`` treats a missing time as "awake"; pre-cool (trigger and handler) has always used
    these defaults, so gating it on the sleep window must not silently disable it for a config without them.
    With an awake schedule in use (Issue #2008) the plan already carries them for a day without a block.
    """
    if sleep_plan(config) is not None:
        return dict(config)
    return {
        **config,
        "sleep_time": schedule_time(config, CONF_SLEEP_TIME) or "22:30",
        "wake_time": schedule_time(config, CONF_WAKE_TIME) or "06:30",
    }


def compute_pre_cool_target(config: dict, setback_modifier: float) -> float:
    """Compute the overnight pre-cool AC ceiling that banks cold thermal mass on a warming-trend
    night (Issue #258, floor formula revised — architecture-reset session).

    ``raw_target = sleep_cool + setback_modifier`` (modifier is negative on a warming trend, so
    this lowers the ceiling below the normal sleep target). The result is floored at
    ``sleep_heat + hysteresis`` — the same "+1 above the floor" convention
    ``natural_vent.nat_vent_temperature_check()`` already uses for sleep-window fan cycling — so pre-cool can
    travel the full ``[sleep_heat, sleep_cool]`` range instead of being clamped near daytime
    ``comfort_heat`` (the original formula's floor, which left little to no headroom once
    ``sleep_cool`` was reformatted to a flat, cooler-than-daytime default).

    This is the single source of truth for the pre-cool target — every one of its 5 call sites
    (the real AC trigger in ``handle_pre_cool()``, trigger-time scheduling, the chart's target-band
    dip, and the ODE predicted-indoor curve) must call this, not re-derive the formula, so the
    chart and the control path can never diverge (Issue #436).
    """
    sleep_cool = float(config.get(CONF_SLEEP_COOL, DEFAULT_SLEEP_COOL))
    sleep_heat = float(config.get(CONF_SLEEP_HEAT, DEFAULT_SLEEP_HEAT))
    hysteresis = float(config.get(CONF_NAT_VENT_HYSTERESIS_F, NAT_VENT_HYSTERESIS_F))
    raw_target = sleep_cool + setback_modifier
    floor = sleep_heat + hysteresis
    return max(raw_target, floor)


def resolve_pre_cool_modifier(classification: DayClassification, config: dict) -> float | None:
    """Decide whether overnight pre-cool should run tonight, and with what modifier (Issue #558).

    Returns ``None`` when neither gate is satisfied (no pre-cool tonight). Otherwise returns the
    modifier to pass to ``compute_pre_cool_target()``:

    - If tonight qualifies via a warming trend (``setback_modifier < 0``, set by the classifier
      on a significant/moderate warming trend), that modifier is used as-is — unchanged from the
      original Issue #258 behavior.
    - Else, if tomorrow is independently forecast to be a hot day (``tomorrow_high >=
      threshold_hot``), a flat fallback of ``HOT_DAY_PRE_COOL_MODIFIER`` is used instead. Without
      this fallback, a plateaued stretch of hot days (each day's forecast high roughly matching
      the last, so ``setback_modifier`` stays 0) would get zero overnight banking beyond the flat
      ``sleep_cool`` floor, indefinitely — this closes that gap using the same nightly, patient
      mechanism rather than reintroducing a daytime catch-up.

    This is the single source of truth for "should/how should tonight pre-cool" — call sites in
    ``handle_pre_cool()``, the trigger-time scheduler, and the briefing narrative must all use
    this rather than re-deriving the gate condition. Defensive against loosely-typed test doubles
    (e.g. a ``MagicMock`` classification with no explicit ``setback_modifier``/``tomorrow_high``
    set) — treated as "not eligible" rather than raising.
    """
    _setback_mod = getattr(classification, "setback_modifier", None)
    if isinstance(_setback_mod, (int, float)) and _setback_mod < 0:
        return _setback_mod
    _tomorrow_high = getattr(classification, "tomorrow_high", None)
    if isinstance(_tomorrow_high, (int, float)):
        threshold_hot = float(config.get(CONF_THRESHOLD_HOT, DEFAULT_THRESHOLD_HOT))
        if _tomorrow_high >= threshold_hot:
            return HOT_DAY_PRE_COOL_MODIFIER
    return None


def pre_cool_waking_date(at: datetime, config: dict) -> date:
    """The local date of the wake-up that ends the night ``at`` belongs to (Issue #1378).

    Before wake time that is the same date (a 02:30 trigger banks for the day you wake into this morning);
    from wake time on it is the next date (tonight banks for tomorrow). Uses the pre-cool wake default
    (06:30) for a missing or malformed wake time, like the rest of the pre-cool code.
    """
    local = dt_util.as_local(at)
    if sleep_plan(config) is not None:  # Issue #2008: each date has its own wake-up
        coming = next_schedule_event(config, CONF_WAKE_TIME, local)
        return coming.date() if coming is not None else local.date() + timedelta(days=1)
    try:
        _h, _m = (
            int(x) for x in str(schedule_time(pre_cool_sleep_window_config(config), CONF_WAKE_TIME)).split(":")[:2]
        )
        wake = dt_time(_h, _m)
    except ValueError, TypeError:
        wake = dt_time(6, 30)
    return local.date() if local.time() < wake else local.date() + timedelta(days=1)


class PreCoolDecision(NamedTuple):
    """A pre-cool decided for one night (Issue #1378).

    ``waking_date``: the day the night wakes into. ``modifier``: as decided. ``prev_high`` / ``prev_low``: the
    forecast high/low of the day BEFORE ``waking_date``, as the deciding classification saw them -- the base the
    fire-time re-check measures the warming trend into ``waking_date`` against.
    """

    waking_date: date
    modifier: float
    prev_high: float | None = None
    prev_low: float | None = None


def _warming_trend_modifier(avg_delta: float) -> float | None:
    """The classifier's warming-trend setback modifier for a day-over-day ``avg_delta`` (classifier.py)."""
    if avg_delta >= TREND_THRESHOLD_SIGNIFICANT:
        return -3.0
    if avg_delta >= TREND_THRESHOLD_MODERATE:
        return -2.0
    return None


def resolve_pre_cool_modifier_for_night(
    classification: DayClassification | None,
    config: dict,
    *,
    at: datetime,
    now: datetime,
    decided: PreCoolDecision | None = None,
) -> float | None:
    """Pre-cool eligibility for the night containing ``at``, judged on the day that night wakes into (Issue #1378).

    ``resolve_pre_cool_modifier()`` asks "is TOMORROW hot, or warming into?" -- right while today's
    classification is current and the night ahead wakes into tomorrow. From midnight until wake the
    classification is already the new day's, so the night in progress wakes into its TODAY and "tomorrow" is a
    day too far: a pre-cool decided in the evening for a hot day was dropped after midnight when the day after
    was mild, and a night before a mild day was pre-cooled because the day after was hot. For that night the
    same two gates are asked of TODAY, on the fresh forecast (re-checked at fire time, owner decision):

    - warming trend into today: today's high/low against the previous day's, recorded in ``decided`` when the
      trigger was scheduled (same ``avg_delta`` and thresholds as the classifier);
    - else today forecast hot (``today_high >= threshold_hot``).

    Without a decision for that night (e.g. a restart after midnight) only the hot-today gate can be asked. A
    forecast revised overnight so that neither gate holds any more drops the night's pre-cool.
    """
    if classification is None:
        return None
    _tomorrow_frame = resolve_pre_cool_modifier(classification, config)
    _today_high = getattr(classification, "today_high", None)
    _today_hot = (
        HOT_DAY_PRE_COOL_MODIFIER
        if isinstance(_today_high, (int, float))
        and _today_high >= float(config.get(CONF_THRESHOLD_HOT, DEFAULT_THRESHOLD_HOT))
        else None
    )
    if _tomorrow_frame is None and _today_hot is None and decided is None:
        return None  # no night is eligible -- no need to work out which one ``at`` is in
    waking = pre_cool_waking_date(at, config)
    if waking != dt_util.as_local(now).date():
        return _tomorrow_frame
    if decided is not None and decided.waking_date == waking:
        _today_low = getattr(classification, "today_low", None)
        _prev_high = decided.prev_high
        _prev_low = decided.prev_low
        if (
            isinstance(_today_high, (int, float))
            and isinstance(_today_low, (int, float))
            and isinstance(_prev_high, (int, float))
            and isinstance(_prev_low, (int, float))
        ):
            _trend = _warming_trend_modifier(((_today_high - _prev_high) + (_today_low - _prev_low)) / 2.0)
            if _trend is not None:
                return _trend
    return _today_hot


def _compute_pre_cool_trigger_time_pure(
    classification: DayClassification | None,
    config: dict[str, Any],
    now: datetime,
    *,
    decided: PreCoolDecision | None = None,
) -> datetime | None:
    """Pure computation behind ``PreCoolLive.trigger_time()``
    (Issue #514) — takes ``classification``/``config``/``now`` explicitly instead of reading
    ``self.*`` or calling ``dt_util.now()`` internally, mirroring ``_compute_target_band_schedule()``'s
    own already-pure shape. This is the root fix for the call-site-divergence bug class: because
    the canonical trigger-time logic previously lived only as a bound method,
    ``_build_predicted_indoor_future()`` (a module-level function with no ``self``) couldn't call
    it directly and reimplemented it inline instead — see that function's ``band_schedule`` fallback
    branch. Any future caller can now import and call this function directly instead of writing a
    third divergent copy.

    Primary: nat-vent window close time + PRE_COOL_POST_NAT_VENT_DELAY_MINUTES.
    Fallback: wake_time - PRE_COOL_WAKE_OFFSET_HOURS.
    Returns None if the trigger's night isn't eligible for pre-cool — see
    ``resolve_pre_cool_modifier_for_night()`` (Issue #1378: judged on the day that night wakes into; ``decided`` is
    the zone's record of a night already decided).
    """
    c = classification
    if c is None:
        return None
    # Neither night this could land on (one waking into today, one into tomorrow) is eligible: nothing to schedule.
    _local_midnight = dt_util.as_local(now).replace(hour=0, minute=0, second=0, microsecond=0)
    if (
        resolve_pre_cool_modifier(c, config) is None
        and resolve_pre_cool_modifier_for_night(c, config, at=_local_midnight, now=now, decided=decided) is None
    ):
        return None
    sleep_cool = float(config.get(CONF_SLEEP_COOL, DEFAULT_SLEEP_COOL))

    def _eligible_target(trigger_at: datetime) -> float | None:
        # Issue #1378: eligibility belongs to the trigger's own night -- the day it wakes into -- not always to the
        # classification's "tomorrow" (a day too far once the classification is the new day's, after midnight).
        _modifier = resolve_pre_cool_modifier_for_night(c, config, at=trigger_at, now=now, decided=decided)
        if _modifier is None:
            return None
        # Verify the pre-cool target would actually differ from sleep_cool
        _target = compute_pre_cool_target(config, _modifier)
        if _target >= sleep_cool:
            _LOGGER.info(
                "Pre-cool scheduling: clamped target (%.1f°F) == sleep_cool (%.1f°F); skipping",
                _target,
                sleep_cool,
            )
            return None
        return _target

    today = now.date()

    # Primary: nat-vent window close time + delay
    if c.window_close_time is not None:
        wct_dt = dt_util.as_local(datetime.combine(today, c.window_close_time).replace(tzinfo=None))
        # If window close is before midnight (typical), use today; else tomorrow
        if wct_dt < now:
            wct_dt = wct_dt + timedelta(days=1)
        trigger = instant_after(PRE_COOL_POST_NAT_VENT_DELAY_MINUTES * 60.0, now=wct_dt)  # Issue #1199: UTC
        # Issue #1371: pre-cool is an OVERNIGHT banking phase. The classifier's window close is 10:00 on a warm
        # day and 17:00 on a mild one, so "close + 30 min" used to fire at 10:30 AM / 5:30 PM while people were
        # awake: it armed the sleep band's lowered ceiling for one cycle and the thermostat flipped
        # cool -> heat -> cool. The window-close trigger now counts only when it lands in the sleep window.
        if _in_sleep_window(dt_util.as_local(trigger), pre_cool_sleep_window_config(config)):
            pre_cool_target = _eligible_target(trigger)
            if pre_cool_target is None:
                return None
            _LOGGER.info(
                "Pre-cool scheduled for %s (nat-vent close %s + %dmin); target %.1f°F",
                dt_util.as_local(trigger).strftime("%H:%M"),
                c.window_close_time.strftime("%H:%M"),
                PRE_COOL_POST_NAT_VENT_DELAY_MINUTES,
                pre_cool_target,
            )
            return trigger
        _LOGGER.info(
            "Pre-cool: nat-vent close %s + %dmin is during awake hours; using the overnight trigger instead",
            c.window_close_time.strftime("%H:%M"),
            PRE_COOL_POST_NAT_VENT_DELAY_MINUTES,
        )

    # Fallback: wake_time - offset
    wake_str = schedule_time(config, CONF_WAKE_TIME, "06:30")
    wake_h, wake_m = int(wake_str.split(":")[0]), int(wake_str.split(":")[1])
    wake_dt = dt_util.as_local(datetime.combine(today, time(wake_h, wake_m)).replace(tzinfo=None))
    # If wake_time already passed, schedule for tomorrow night
    if wake_dt < now:
        wake_dt = wake_dt + timedelta(days=1)

    def _night_trigger(wake_at: datetime) -> datetime:
        trig = instant_after(-PRE_COOL_WAKE_OFFSET_HOURS * 3600.0, now=wake_at)  # Issue #1199: UTC
        # Issue #1371: never earlier than bedtime (a short night, e.g. 02:00 -> 05:00, would put wake - 4 h
        # before the occupant is asleep). Bedtime is the last sleep_time before this wake time.
        try:
            _sp = str(schedule_time(config, CONF_SLEEP_TIME, "22:30")).split(":")
            sleep_dt = dt_util.as_local(
                datetime.combine(wake_at.date(), time(int(_sp[0]), int(_sp[1]))).replace(tzinfo=None)
            )
            if sleep_dt >= wake_at:
                sleep_dt = sleep_dt - timedelta(days=1)
            if trig < sleep_dt:
                trig = dt_util.as_utc(sleep_dt)
        except ValueError, IndexError:
            pass  # malformed sleep_time: keep wake - offset
        return trig

    plan = sleep_plan(config)
    if plan is not None:  # Issue #2008: the coming night's own bedtime and wake-up; the night after when it is late
        night = plan.night(dt_util.as_local(now))
        while night is not None:
            trigger = max(instant_after(-PRE_COOL_WAKE_OFFSET_HOURS * 3600.0, now=night[1]), dt_util.as_utc(night[0]))
            if trigger > now:
                break
            night = plan.night(night[1])
        if night is None:
            return None
        wake_str = night[1].isoformat(timespec="minutes")
    else:
        trigger = _night_trigger(wake_dt)
    # Issue #1371: scheduled before wake (e.g. the 05:00 classification), "wake - 4 h" today is already in the
    # past, and the caller then skipped pre-cool altogether. The night that banks for the coming day is the
    # NEXT one, so move one day ahead.
    if plan is None and trigger <= now:
        trigger = _night_trigger(wake_dt + timedelta(days=1))
    pre_cool_target = _eligible_target(trigger)
    if pre_cool_target is None:
        return None
    _LOGGER.info(
        "Pre-cool scheduled for %s (wake_time %s - %.0fh fallback); target %.1f°F",
        dt_util.as_local(trigger).strftime("%H:%M"),
        wake_str,
        PRE_COOL_WAKE_OFFSET_HOURS,
        pre_cool_target,
    )
    return trigger


def _decide_pre_cool_reschedule(
    *,
    current_trigger_at: datetime | None,
    pre_cool_eligible: bool,
    nat_vent_close_delay_minutes: float,
    now: datetime,
) -> datetime | None:
    """Pure decision for PreCoolLive.after_natural_vent() (#437 follow-up):
    should a pending pre-cool trigger be pulled earlier because nat-vent just exited
    for real, ahead of its originally-scheduled window_close_time?

    Returns the new (earlier) trigger time, or None when no reschedule should happen:
      - no trigger is currently pending (already fired today, or none was ever needed —
        `current_trigger_at is None`)
      - tonight isn't pre-cool eligible per ``resolve_pre_cool_modifier()`` (neither a
        warming trend nor tomorrow's forecast classifying hot — pre-cool wouldn't have
        been scheduled in the first place; Issue #558)
      - the candidate time (now + the same nat-vent-close delay the original schedule
        uses) is NOT earlier than what's already scheduled — this only ever pulls the
        trigger EARLIER, never later, so a nat-vent exit that happens to occur close to
        (or after) the already-scheduled time can't accidentally push pre-cool back.
    """
    if current_trigger_at is None:
        return None
    if not pre_cool_eligible:
        return None
    candidate = instant_after(nat_vent_close_delay_minutes * 60.0, now=now)
    if candidate >= current_trigger_at:
        return None
    return candidate
