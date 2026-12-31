"""The overnight pre-cool of one zone: when it starts, its timer, and what Status says about it.

Occupant view: on a night before a warmer or hot day the air conditioner cools the home a little further while you
sleep, so the next day starts cooler. Status says when that is planned, and afterwards whether it ran and why not. When
natural ventilation stops early, the pre-cool starts earlier; a new wake-up time or bedtime moves it too.

``pre_cool`` works out the time, ``AutomationEngine.handle_pre_cool`` decides and sends the temperature.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING

from homeassistant.util import dt as dt_util

from . import i18n
from .comfort_band import ComfortBand
from .const import PRE_COOL_POST_NAT_VENT_DELAY_MINUTES
from .pre_cool import (
    PreCoolDecision,
    _compute_pre_cool_trigger_time_pure,
    _decide_pre_cool_reschedule,
    compute_pre_cool_target,
    pre_cool_waking_date,
    resolve_pre_cool_modifier_for_night,
)
from .schedule_times import CONF_WAKE_TIME, next_schedule_event
from .status_live import clock_time
from .status_text import CodedText, code_of, msg_of
from .zone_part import ZoneHost, ZonePart

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)


class PreCoolHost(ZoneHost):
    """What only this part asks of its zone."""

    async def refresh_now(self) -> None:
        """Plan the zone again now, not at the next chance."""
        await self._c.async_refresh()


class PreCoolLive(ZonePart):
    """One zone's overnight pre-cool. Event loop only."""

    host: PreCoolHost

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        super().__init__(coordinator)
        self.host = PreCoolHost(coordinator)
        self.scheduled = False  # this night was dealt with: a timer runs, or it has fired
        self.starts_at: datetime | None = None  # None once it has fired
        self.target: float | None = None  # how far it cools
        self.status: CodedText | None = None  # what Status says about it
        # Issue #1378: the night the pending/last trigger was decided for, and how. Survives the 23:59 day reset while
        # that night is still ahead; after midnight the night is re-checked on the fresh forecast for its waking day,
        # not on D+1's "tomorrow" (D+2).
        self.decided: PreCoolDecision | None = None
        self._cancel: Callable[[], None] | None = None
        self._nat_vent_was_active = False

    def stop(self) -> None:
        self._cancel_timer()

    def trigger_time(self) -> datetime | None:
        """Compute the pre-cool trigger time for tonight.

        Thin ``self``-bound wrapper around the pure ``_compute_pre_cool_trigger_time_pure()``
        (Issue #514) — see that module-level function's docstring for the algorithm
        (nat-vent window close + delay, or wake_time - offset fallback). Kept as a method
        for existing callers that expect bound access to live classification/config/clock.
        """
        return _compute_pre_cool_trigger_time_pure(
            self.host.classification,
            self.host.config,
            dt_util.now(),
            decided=self.decided,
        )

    def modifier_for_night(self, at: datetime) -> float | None:
        """Pre-cool eligibility for the night containing ``at``, on the day it wakes into (Issue #1378)."""
        return resolve_pre_cool_modifier_for_night(
            self.host.classification,
            self.host.config,
            at=at,
            now=dt_util.now(),
            decided=self.decided,
        )

    def held_span(self, now: datetime) -> tuple[datetime, datetime, float] | None:
        """``(since, coming wake-up, ceiling)`` of the pre-cool the thermostat is holding now, or None.

        Once tonight's trigger has fired, ``trigger_time()`` answers for the NEXT night. The rest of
        tonight is therefore drawn from what the engine holds, never from that next night's forecast.
        """
        engine = getattr(self.host, "engine", None)
        in_force = getattr(engine, "_pre_cool_band_in_force_now", None)  # a pure read: the chart builds off the loop
        band = in_force() if in_force is not None else None
        since = getattr(engine, "_pre_cool_band_since", None)
        if not isinstance(band, ComfortBand) or not isinstance(since, datetime):
            return None
        wake = next_schedule_event(self.host.config, CONF_WAKE_TIME, dt_util.as_local(now))
        return (since, wake, band.ceiling) if wake is not None else None

    def schedule(self) -> None:
        """Schedule the overnight pre-cool trigger if tonight is eligible and not yet scheduled."""
        now = dt_util.now()
        if self.scheduled:
            decided = self.decided
            if decided is None or decided[0] >= pre_cool_waking_date(now, self.host.config):
                return
            # Issue #1378: the night it was decided for is over (it fired before this morning's wake); decide the
            # next one now, while today's classification still sees that night's day as "tomorrow".
            self.scheduled = False
        if not self.host.zone_service().cool:
            # Issue #1544: no overnight pre-cool is planned, shown or promised in a zone that cannot cool now (no
            # cooling equipment, a cool lockout or the Heat-only season). Not marked scheduled: the next cycle asks
            # again, so a lockout that releases this evening still gets tonight's pre-cool.
            return
        trigger_time = self.trigger_time()
        if trigger_time is None:
            return
        if trigger_time <= now:
            _LOGGER.info(
                "Pre-cool trigger time %s already passed; skipping scheduling",
                dt_util.as_local(trigger_time).strftime("%H:%M"),
            )
            return

        # Build the pre-cool target for status display
        _modifier = self.modifier_for_night(trigger_time)
        pre_cool_target = compute_pre_cool_target(self.host.config, _modifier if _modifier is not None else 0.0)
        if _modifier is not None:
            # Issue #1378: remember which night this was decided for, and how, so it survives the 23:59 reset.
            # The deciding day's own forecast high/low is the base for the fire-time trend re-check -- only when
            # that day is the one before the night's waking day (decided before midnight / after wake).
            _waking = pre_cool_waking_date(trigger_time, self.host.config)
            _c = self.host.classification
            _prev_is_today = _waking != dt_util.as_local(now).date()
            self.decided = PreCoolDecision(
                _waking,
                _modifier,
                getattr(_c, "today_high", None) if _prev_is_today else None,
                getattr(_c, "today_low", None) if _prev_is_today else None,
            )

        self._cancel = self.host.call_at(trigger_time, self.host.scoped(self._async_pre_cool_trigger))
        self.scheduled = True
        self.starts_at = trigger_time
        self.target = pre_cool_target
        self.status = CodedText(
            "scheduled",
            i18n.Msg(
                "status.pre_cool_status.scheduled",
                target=i18n.Temp(pre_cool_target, self.host.config.get("temp_unit", "fahrenheit")),
                t=clock_time(trigger_time),
            ),
        )

    async def _async_pre_cool_trigger(self, now: datetime) -> None:
        """Handle the overnight pre-cool trigger point."""
        self.starts_at = None  # trigger has fired; no longer a future candidate
        # Issue #1378: judge the night on the day it wakes into. After midnight the classification is already that
        # day's, so its "tomorrow" is a day too far; it is re-checked on the fresh forecast for today
        # (warming trend from the recorded decision, or hot).
        _modifier = self.modifier_for_night(now)
        if _modifier is None:
            _LOGGER.info("Pre-cool trigger fired: skipped — the day this night wakes into is not pre-cool eligible")
            self.status = None
            await self.host.refresh_now()
            return
        nat_vent_just_closed = not self.host.engine.natural_vent_active
        indoor_temp = self.host.indoor_temp()
        result = await self.host.decide(
            self.host.engine.handle_pre_cool,
            indoor_temp=indoor_temp,
            nat_vent_just_closed=nat_vent_just_closed,
            modifier=_modifier,
            # Issue #1645: the engine has no plan of its own until apply_classification() runs (not for 300 s after
            # a restart); the coordinator's restored one is what judged this night eligible, so it is used too.
            classification=self.host.classification,
        )
        _LOGGER.info("Pre-cool trigger handler completed: %s", result)
        # Issue #1341: compare the result's code, never its English text.
        _result_code = code_of(result, "")
        _result_params = result.msg.params if msg_of(result) is not None else {}
        if _result_code == "suppressed_session":
            self.status = CodedText("suppressed", i18n.Msg("status.pre_cool_status.suppressed_session"))
        elif _result_code == "suppressed_achieved":
            self.status = CodedText(
                "suppressed", i18n.Msg("status.pre_cool_status.suppressed_achieved", **_result_params)
            )
        elif _result_code == "not_applied":
            # Issue #1049: the write was blocked/failed/not sent -- never present it as active.
            self.status = CodedText("not_applied", i18n.Msg("status.pre_cool_status.not_applied", **_result_params))
        elif _result_code == "applied":
            self.status = CodedText("active", i18n.Msg("status.pre_cool_status.active", **_result_params))
        elif _result_code == "skipped_cool_unavailable":
            # Issue #1544: the zone could not cool when the trigger fired (a lockout or the season engaged after it
            # was scheduled): the "Pre-cool scheduled" line must not stay on Status for a pre-cool that never runs.
            self.status = None
        await self.host.refresh_now()

    def after_natural_vent(self) -> None:
        """Pull a pending pre-cool trigger earlier when nat-vent exits for real, ahead
        of its originally-scheduled window_close_time (#437 follow-up).

        Occupant impact without this: a nat-vent session that ends early — the
        reactivation gate exiting, a sensor closing, outdoor rising, an away/vacation
        ceiling exit, or a startup reconcile — leaves pre-cool waiting on the STATIC
        classification-time schedule (window_close_time + 30 min, computed once at
        classification time), wasting the AC-vs-free-cooling decision gap between the
        real exit and the stale trigger time. Called from _emit_event() on every
        natural_vent_active True->False transition.
        """
        if not self.host.classification:
            return
        # Issue #1378: judged for the pending trigger's own night (see modifier_for_night()).
        _modifier = self.modifier_for_night(self.starts_at or dt_util.now())
        new_trigger = _decide_pre_cool_reschedule(
            current_trigger_at=self.starts_at,
            pre_cool_eligible=_modifier is not None,
            nat_vent_close_delay_minutes=PRE_COOL_POST_NAT_VENT_DELAY_MINUTES,
            now=dt_util.now(),
        )
        if new_trigger is None:
            return
        self._cancel_timer()
        self._cancel = self.host.call_at(new_trigger, self.host.scoped(self._async_pre_cool_trigger))
        self.starts_at = new_trigger
        _local_trigger = dt_util.as_local(new_trigger)
        self.status = CodedText(
            "rescheduled", i18n.Msg("status.pre_cool_status.rescheduled", t=clock_time(_local_trigger))
        )
        _LOGGER.info(
            "Pre-cool trigger pulled earlier to %s — nat-vent exited ahead of its scheduled window close",
            _local_trigger.strftime("%H:%M"),
        )

    def replan(self) -> list[str]:
        """Re-plan a pending overnight pre-cool after a wake-up time or bedtime change; what was already decided."""
        if not self.scheduled:
            return []
        trigger = self.starts_at
        if trigger is None or trigger <= dt_util.now():
            return ["tonight's pre-cool has already started and is kept"]
        self._cancel_timer()
        self.scheduled = False
        self.starts_at = None
        self.target = None
        self.status = None
        self.schedule()
        if self.scheduled:
            return ["the overnight pre-cool was re-planned"]
        return [
            "no overnight pre-cool is planned for the new time (it has passed or is not needed); the old one is dropped"
        ]

    def follow_natural_vent(self) -> None:
        """#437 follow-up: natural ventilation really ended (any of the 5 real exit paths -- comfort-floor,
        away-ceiling, outdoor-rise, reconcile, or all-sensors-closed): a start still on the
        classification-time schedule moves forward.

        Asked at every Activity event. This deliberately does NOT enumerate event-type strings, which would silently
        miss a future exit path.
        """
        engine = getattr(self.host, "engine", None)
        active = bool(engine._natural_vent_active) if engine else False
        if self._nat_vent_was_active and not active:
            self.after_natural_vent()
        self._nat_vent_was_active = active

    def new_day(self) -> None:
        """Reset for the new day -- except a pre-cool decided for the night now starting (Issue #1378).

        Its trigger is usually after midnight (wake - 4 h); cancelling it here and re-deciding on the new day's
        classification judged the night on the day AFTER the one it banks for, so a warm day before a hot one
        lost its overnight pre-cool. Kept, the 00:00 cycle does not schedule a second one for the same night.
        """
        if self.decided is not None and self.decided[0] > dt_util.as_local(dt_util.now()).date():
            _LOGGER.info(
                "Day reset: keeping the pre-cool decided for the night ending %s (Issue #1378)",
                self.decided[0].isoformat(),
            )
            return
        self._cancel_timer()
        self.scheduled = False
        self.status = None
        self.starts_at = None
        self.target = None
        self.decided = None

    def _cancel_timer(self) -> None:
        """Cancel any pending pre-cool trigger timer (Issue #1102, F5).

        Shared by the nat-vent-exit reschedule, the midnight reset and ``stop``.
        """
        cancel = self._cancel
        if cancel is not None:
            cancel()
            _LOGGER.debug("Pre-cool trigger timer cancelled")
        self._cancel = None
