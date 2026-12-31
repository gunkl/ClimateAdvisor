"""When tonight's overnight pre-cool starts (Issues #258 / #1371 / #1378).

Occupant view: before a warmer day the air conditioner cools the home a little further while you sleep. This works
out when that starts: after the windows close when that is during the night, else four hours before you wake up, never
before bedtime. When natural ventilation stops early the start moves forward, never back.

Pure: no Home Assistant state is read here. ``pre_cool_live`` runs the timer and holds what was decided.
"""

from __future__ import annotations

import logging
from datetime import datetime, time, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.util import dt as dt_util

from .automation import (
    _in_sleep_window,
    compute_pre_cool_target,
    pre_cool_sleep_window_config,
    resolve_pre_cool_modifier,
    resolve_pre_cool_modifier_for_night,
)
from .const import (
    CONF_SLEEP_COOL,
    DEFAULT_SLEEP_COOL,
    PRE_COOL_POST_NAT_VENT_DELAY_MINUTES,
    PRE_COOL_WAKE_OFFSET_HOURS,
)
from .schedule_times import CONF_SLEEP_TIME, CONF_WAKE_TIME, schedule_time, sleep_plan
from .time_utils import instant_after

if TYPE_CHECKING:
    from .automation import PreCoolDecision
    from .classifier import DayClassification

_LOGGER = logging.getLogger(__name__)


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
