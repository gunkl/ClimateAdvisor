"""The arrival window in the running zone (Issue #1981): when to start for it, and when to give up on it.

Occupant view: "home between 17:00 and 19:00" is told once, by an automation, a button or the assistant. While nobody
is home the house warms up or cools down so it is comfortable at 17:00. Somebody arriving ends the window; if nobody
does, the Away or Vacation temperatures come back a short while after 19:00 and one notice says so.

``arrival_window`` holds the window's own rules, ``early_start`` decides how long ahead to start (at most four hours);
this module knows the household:

* A window set while somebody is home is kept and used once the house is empty.
* A window opening inside a high-cost period set to Lower or Off: the house is ready before the period starts, then
  follows that period's choice. A start that would fall inside an earlier such period moves to the period's end.
* The band itself moves in one place, ``automation.select_comfort_band``, so open doors, manual changes, the safe
  temperatures and the fans keep their precedence and every surface shows what the thermostat is told.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util import dt as dt_util

from . import i18n
from .arrival_window import (
    ARRIVAL_KEY,
    ArrivalSpan,
    ArrivalWindow,
    new_window,
    window_from_state,
)
from .automation import band_resolver_for
from .const import (
    CONF_ARRIVAL_GRACE_MINUTES,
    CONF_HEATING_SYSTEM,
    DEFAULT_ARRIVAL_GRACE_MINUTES,
    MAX_ARRIVAL_GRACE_MINUTES,
    OCCUPANCY_AWAY,
    OCCUPANCY_HOME,
    OCCUPANCY_VACATION,
)
from .early_start import (
    EARLY_MIN_MINUTES,
    EARLY_SAFETY_MULTIPLIER,
    MODE_COOL,
    MODE_HEAT,
    STATE_NONE,
    EarlyTarget,
    arrival_lead_minutes,
    fixed_lead_minutes,
    resolve_early_start,
)
from .thermal_lead_time import compute_lead_minutes_from_rate

if TYPE_CHECKING:
    from .classifier import DayClassification
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

EMPTY_MODES = (OCCUPANCY_AWAY, OCCUPANCY_VACATION)
HORIZON = timedelta(hours=24)  # a start is worked out once the window is this near; the forecast reaches no further
_BEFORE = timedelta(minutes=1)
_KEEP_RUNNING = timedelta(hours=1)  # a later estimate this close: stopping and starting again saves nothing
_LATE_SLACK = timedelta(minutes=15)  # the time to warm up has a margin in it: a little over is still on time
_MAX_REACH_MINUTES = 24 * 60.0


def _aware(at: datetime) -> datetime:
    """A time without a zone is the home's own."""
    return at if at.tzinfo is not None else at.replace(tzinfo=dt_util.get_default_time_zone())


@dataclass(frozen=True)
class ArrivalPlan:
    """How the house gets ready: when it starts, and in which direction (None: only the band changes)."""

    start_at: datetime
    ready_at: datetime
    mode: str | None = None
    goal: float | None = None
    learning: bool = False
    comfortable_at: datetime | None = None  # later than ``ready_at`` when four hours are not enough


class ArrivalWindowLive:
    """One zone's arrival window: resolved every cycle, started and ended on time by one timer."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        self._coord = coordinator
        self.window: ArrivalWindow | None = None
        self.plan: ArrivalPlan | None = None
        self._cancel: Callable[[], None] | None = None
        self._followers: list[ArrivalWindowLive] = []
        self._followed = False  # the window came from the main zone (``follow``)
        self._main: ArrivalWindowLive | None = None

    # ---- what the rest of Climate Advisor asks ----

    @property
    def grace(self) -> timedelta:
        raw = self._coord.config.get(CONF_ARRIVAL_GRACE_MINUTES, DEFAULT_ARRIVAL_GRACE_MINUTES)
        try:
            minutes = float(raw)
        except TypeError, ValueError:
            minutes = math.nan
        if not math.isfinite(minutes):
            minutes = DEFAULT_ARRIVAL_GRACE_MINUTES
        return timedelta(minutes=min(MAX_ARRIVAL_GRACE_MINUTES, max(0.0, minutes)))

    @property
    def until(self) -> datetime | None:
        """When the house goes back to Away or Vacation if nobody arrives."""
        return self.window.latest + self.grace if self.window is not None else None

    @property
    def preparing(self) -> bool:
        """Whether the empty house is being kept as if somebody were home."""
        span = self._coord.config.get(ARRIVAL_KEY)
        return isinstance(span, ArrivalSpan) and span.started

    def times(self) -> tuple[datetime, datetime, datetime] | None:
        """For the plan (local): the house starts getting ready, the window opens, back to Away if nobody arrives."""
        span = self._coord.config.get(ARRIVAL_KEY)
        if not isinstance(span, ArrivalSpan):
            return None
        first, opens, last = (dt_util.as_local(t) for t in (span.start, span.earliest, span.until))
        return first, opens, last

    def describe(self) -> dict[str, Any] | None:
        """The window for the services, the Occupancy sensor and the assistant (local times), or None."""
        window = self.window
        if window is None:
            return None
        plan = self.plan

        def _text(at: datetime | None) -> str | None:
            return dt_util.as_local(at).isoformat(timespec="minutes") if at is not None else None

        state = "preparing" if self.preparing else "set"
        return {
            "state": state,
            "earliest": _text(window.earliest),
            "latest": _text(window.latest),
            "start": _text(window.started_at or (plan.start_at if plan is not None else None)),
            "back_to_away": _text(self.until),
            "mode": plan.mode if plan is not None else None,
            "target_f": plan.goal if plan is not None else None,
            "comfortable_at": _text(plan.comfortable_at) if plan is not None else None,
            # False: every time here is an estimate. None while there is nothing to warm up or cool down.
            "home_learned_well_enough": not plan.learning if plan is not None and plan.mode is not None else None,
        }

    def status_params(self) -> dict[str, Any] | None:
        """The Status sentence's values while the house gets or stays ready, else None."""
        window, plan = self.window, self.plan
        if window is None or not self.preparing:
            return None
        c = self._coord
        if any(
            edge(mode) is not None
            for edge in (c._tou_peak_lowered_edge, c._tou_peak_off_edge)  # noqa: SLF001
            for mode in (MODE_HEAT, MODE_COOL)
        ):
            return None  # a high-cost period set to Lower or Off holds the house now: Status names that
        late = plan.comfortable_at if plan is not None else None
        return {
            "mode": (plan.mode if plan is not None else None) or "none",
            "from": i18n.Time(dt_util.as_local(window.earliest)),
            "until": i18n.Time(dt_util.as_local(window.latest)),
            "late": "yes" if late is not None else "no",
            "learning": "yes" if plan is not None and plan.mode is not None and plan.learning else "no",
            "comfortable": i18n.Time(dt_util.as_local(late if late is not None else window.earliest)),
        }

    def view(self, lang: str) -> dict[str, Any] | None:
        """The Occupancy card's line while a window is set, whoever is home (``{text, text_msg}``)."""
        window = self.window
        if window is None:
            return None
        opens, ends = dt_util.as_local(window.earliest), dt_util.as_local(window.latest)
        msg = i18n.Msg(
            "status.arrival_preparing" if self.preparing else "status.arrival_set",
            **({} if self.preparing else {"date": i18n.Date(opens)}),
            **{"from": i18n.Time(opens), "until": i18n.Time(ends)},
        )
        return {"text": i18n.render(msg, lang), "text_msg": msg.to_wire()}

    # ---- life cycle ----

    def restore(self, raw: Any) -> None:
        self.window = window_from_state(raw, dt_util.now())
        if raw and self.window is None:
            _LOGGER.warning("The saved arrival window cannot be used and is dropped: %s", raw)

    def to_state(self) -> dict[str, str] | None:
        """Saved with the zone; a followed window is the main zone's to save."""
        return self.window.to_state() if self.window is not None and not self._followed else None

    def apply_setting(self, data: Mapping[str, Any]) -> None:
        """The grace was saved: it applies at once, without a reload."""
        grace = data.get(CONF_ARRIVAL_GRACE_MINUTES, DEFAULT_ARRIVAL_GRACE_MINUTES)
        if grace == self._coord.config.get(CONF_ARRIVAL_GRACE_MINUTES, DEFAULT_ARRIVAL_GRACE_MINUTES):
            return
        self._coord.config[CONF_ARRIVAL_GRACE_MINUTES] = grace
        if self.window is not None:
            self._coord._spawn(self._coord.async_request_refresh())  # noqa: SLF001

    def unload(self) -> None:
        if self._cancel is not None:
            self._cancel()
            self._cancel = None

    async def async_set(self, earliest: datetime, latest: datetime) -> None:
        """Take a new window (it replaces the one there was); ``ArrivalWindowError`` when it makes no sense."""
        window = new_window(*(_aware(t) for t in (earliest, latest)), dt_util.now())
        self._followed = False
        await self._async_take(window)
        if self.window is None:
            raise RuntimeError("the arrival window could not be planned")
        for room in tuple(self._followers):
            await room._async_follow(window)

    async def _async_take(self, window: ArrivalWindow) -> None:
        running = self.window if self.preparing else None
        self.window = window
        self._emit_event("arrival_window_set")
        self.resolve(running)
        await self._async_changed(write=(running is not None) != self.preparing)

    async def async_clear(self) -> bool:
        """Forget the window; the house goes back to Away or Vacation. False when there was none."""
        if self.window is None:
            return False
        was_preparing = self.preparing
        self._emit_event("arrival_window_cleared", reason="service")
        self._forget()
        await self._async_changed(write=was_preparing)
        for room in tuple(self._followers):
            await room._async_follow(None)
        return True

    # ---- a room zone that is home and away with its main zone (Issue #1986) ----

    def follow(self, main: ArrivalWindowLive | None) -> None:
        """Use ``main``'s window here from now on (None: only this zone's own). A window set or cleared there is set or
        cleared here, and the one there already is taken over at the next cycle. Each zone keeps its own lead time,
        temperatures and grace; only the main zone sends the notice. An arrival ends each window through that zone's own
        occupancy. Called again when either zone is loaded again; a window that is still the same goes on."""
        self._leave_main()
        theirs = main.window if main is not None else None
        if main is not None:
            main._followers.append(self)
            self._main = main
        if theirs is None:
            if self._followed:
                self._forget()  # cleared, over, or no main zone any more
        elif self.window is None or (
            self._followed and (self.window.earliest, self.window.latest) != (theirs.earliest, theirs.latest)
        ):
            self.window, self._followed = replace(theirs, started_at=None), True

    def _leave_main(self) -> None:
        if self._main is not None and self in self._main._followers:
            self._main._followers.remove(self)
        self._main = None

    def shutdown(self) -> None:
        """The zone is unloaded: no timer and no main zone holds on to it."""
        self.unload()
        self._leave_main()

    async def _async_follow(self, window: ArrivalWindow | None) -> None:
        if window is not None:
            self._followed = True
            await self._async_take(replace(window, started_at=None))
        elif self._followed:
            await self.async_clear()

    def occupancy_changed(self, old: str, new: str) -> None:
        """Somebody arrived: the window has done its work. Away to Vacation (or back) keeps it."""
        if self.window is None:
            return
        if old in EMPTY_MODES and new not in EMPTY_MODES:
            self._emit_event("arrival_window_cleared", reason="arrived")
            self._forget()
            return
        if self._coord.early is not None:
            self._coord.early.resolve()  # Start early never runs for an empty house: its plan goes before ours is made
        self.resolve()

    # ---- the decision ----

    def resolve(self, running: ArrivalWindow | None = None) -> None:
        """``_resolve``, never raising: the zone's heating and cooling never wait for an arrival that cannot be planned.
        Such a window is logged and forgotten."""
        try:
            self._resolve(running)
        except Exception:
            _LOGGER.exception("The arrival window %s cannot be planned and is dropped", self.window)
            self._forget()

    def _resolve(self, running: ArrivalWindow | None) -> None:
        """Plan again from the room, the forecast and the prices now. Nothing is written to the thermostat here.

        ``running``: the window the house was already getting ready for when a new one came (a new estimate of the same
        trip). It goes on without a pause, unless the new window opens and has to start more than ``_KEEP_RUNNING``
        later."""
        c = self._coord
        c.config.pop(ARRIVAL_KEY, None)  # the bands read below are the ones without this window
        self.plan = None
        window, until = self.window, self.until
        if window is None or until is None:
            self.unload()
            return
        now = dt_util.utcnow()
        if now >= until:
            self._expire()
            return
        if c._occupancy_mode not in EMPTY_MODES or c.automation_engine is None:  # noqa: SLF001 - this zone's own state
            self._arm(until)
            return
        day = c._current_classification  # noqa: SLF001
        if day is None or (window.started_at is None and window.earliest > now + HORIZON):
            self._arm(min(until, max(window.earliest - HORIZON, now + timedelta(minutes=5))))
            return
        self.plan = plan = self._plan(window, now, day)
        if (
            window.started_at is None
            and running is not None
            and (window.earliest <= running.earliest + _KEEP_RUNNING or plan.start_at <= now + _KEEP_RUNNING)
        ):
            self.window = window = replace(window, started_at=running.started_at)
            self.plan = plan = self._plan(window, now, day)
        elif window.started_at is None and plan.start_at <= now:
            self.window = window = replace(window, started_at=now)
            self._emit_event("arrival_preheat_started")
            c._spawn(c._async_save_state())  # noqa: SLF001 - a restart goes on from here
        started = window.started_at is not None
        c.config[ARRIVAL_KEY] = ArrivalSpan(
            window.started_at or plan.start_at, window.earliest, until, started, dt_util.utcnow
        )
        self._arm(until if started else plan.start_at)

    def _plan(self, window: ArrivalWindow, now: datetime, day: DayClassification) -> ArrivalPlan:
        c = self._coord
        opening = dt_util.as_local(max(window.earliest, now))
        peaks = [
            (dt_util.as_utc(p.start), dt_util.as_utc(p.end))
            for p in c._tou_peak_windows(dt_util.as_local(now), HORIZON)  # noqa: SLF001 - in time order
            if p.start is not None and p.end is not None
        ]
        ahead = next((start for start, end in peaks if now < start <= window.earliest < end), None)
        ready_at = ahead if ahead is not None else window.earliest
        band = band_resolver_for(
            day,
            c.config,
            hold_at=c._hold_at(),  # noqa: SLF001
            peak_at=c._tou_peak_now if ahead is None else None,  # noqa: SLF001 - ready before it: the usual band
        )
        goal = band(opening, OCCUPANCY_HOME)
        held = band(dt_util.as_local(ready_at - _BEFORE), c._occupancy_mode)  # noqa: SLF001
        model, stepper = c.control_thermal_model(c._thermal_model), c.control_house_stepper()  # noqa: SLF001
        system = c.config.get(CONF_HEATING_SYSTEM)
        found = resolve_early_start(
            EarlyTarget("arrival", ready_at, goal.floor, goal.ceiling),
            now=now,
            indoor=c._get_indoor_temp(),  # noqa: SLF001
            held_floor=held.floor,
            held_ceiling=held.ceiling,
            thermal_model=model,
            outdoor_at=c._outdoor_forecast_at,  # noqa: SLF001
            house_stepper=stepper,
            heating_system=system,
            for_arrival=True,
        )
        if found.state == STATE_NONE or found.start_at is None or not self._can(found.mode, now):
            room = c._get_indoor_temp()  # noqa: SLF001
            if now < ready_at or room is None:
                return ArrivalPlan(ready_at, ready_at)
            # The window is open: say so while the room is still short of it, and when it gets there.
            short = MODE_HEAT if room < goal.floor - 1.0 else MODE_COOL if room > goal.ceiling + 1.0 else None
            if short is None or not self._can(short, now):
                return ArrivalPlan(ready_at, ready_at)
            edge = goal.floor if short == MODE_HEAT else goal.ceiling
            learning = fixed_lead_minutes(model, stepper, system, short) is not None
            late = self._late(short, edge, ready_at, window.started_at or now, now, learning)
            return ArrivalPlan(ready_at, ready_at, short, edge, learning, late)
        start = found.start_at
        for peak_start, peak_end in peaks:
            if peak_start <= start < peak_end:
                start = peak_end
        begun = window.started_at or min(start, ready_at)
        late = None
        if found.mode is not None and found.goal is not None and (found.capped or start > ready_at or start <= now):
            late = self._late(
                found.mode, found.goal, ready_at, max(begun, start) if start > now else begun, now, found.learning
            )
        return ArrivalPlan(begun, ready_at, found.mode, found.goal, found.learning, late)

    def _can(self, mode: str | None, now: datetime) -> bool:
        """Whether the zone can heat (cool) for the arrival. Asked as if getting ready had begun: a thermostat set to
        Off while nobody is home is on again then."""
        c = self._coord
        c.config[ARRIVAL_KEY] = ArrivalSpan(now, now, now + _BEFORE, True, lambda: now)
        try:
            return c._tou_bank_family_allowed(mode)  # noqa: SLF001
        finally:
            c.config.pop(ARRIVAL_KEY, None)

    def _late(
        self, mode: str, goal: float, ready_at: datetime, since: datetime, now: datetime, learning: bool
    ) -> datetime | None:
        """When the house is comfortable, if that is noticeably after the time it should be ready. It is worked
        out again from the room as it is now; ``learning``: from the fixed minutes per degree."""
        c = self._coord
        room = c._get_indoor_temp()  # noqa: SLF001
        if room is None:
            return None
        model, stepper = c.control_thermal_model(c._thermal_model) or {}, c.control_house_stepper()  # noqa: SLF001
        cooling = mode == MODE_COOL
        move = (room - goal) if cooling else (goal - room)
        fixed = arrival_lead_minutes(c.config.get(CONF_HEATING_SYSTEM), mode, move, running=since < now)
        minutes = compute_lead_minutes_from_rate(
            delta_t=move,
            rate=model.get("cooling_rate_f_per_hour" if cooling else "heating_rate_f_per_hour"),
            min_minutes=EARLY_MIN_MINUTES,
            max_minutes=_MAX_REACH_MINUTES,
            safety_multiplier=EARLY_SAFETY_MULTIPLIER,
            fallback_minutes=fixed,
            start_temp=room,
            target_temp=goal,
            outdoor_temp=c._outdoor_forecast_at(ready_at),  # noqa: SLF001
            k_passive=model.get("k_passive"),
            cooling=cooling,
            house_stepper=stepper,
            outdoor_at=c._outdoor_forecast_at,  # noqa: SLF001
            event_ts=ready_at,
            confidence=model.get("confidence_k_passive", model.get("confidence", "none")),
            warn_label=None,
        )
        if learning:
            minutes = max(minutes, fixed)  # a weakly known rate knows nothing of a radiator's or a floor's warm-up
        at = max(since, now) + timedelta(minutes=minutes)
        return at if at > max(now, ready_at + _LATE_SLACK) else None

    # ---- the end ----

    def _forget(self) -> None:
        self.window = self.plan = None
        self._followed = False
        self._coord.config.pop(ARRIVAL_KEY, None)
        self.unload()
        self._coord._spawn(self._coord._async_save_state())  # noqa: SLF001

    def _expire(self) -> None:
        """The grace is over and nobody arrived: Away or Vacation again, and one notice."""
        c, window, followed = self._coord, self.window, self._followed
        mode = c._occupancy_mode  # noqa: SLF001
        self._emit_event("arrival_window_expired", occupancy=mode)
        self._forget()
        if window is None or followed or mode not in EMPTY_MODES or c.automation_engine is None:
            return
        c._spawn(  # noqa: SLF001
            c.automation_engine._notify(  # noqa: SLF001
                i18n.Msg("notify.arrival_expired", time=i18n.Time(dt_util.as_local(window.latest)), occupancy=mode),
                i18n.Msg("notify.title.arrival_expired"),
                notification_type="occupancy_home",
            )
        )

    def _emit_event(self, event: str, **payload: Any) -> None:
        window = self.window
        if window is None:
            return
        data = {"earliest": window.earliest.isoformat(), "latest": window.latest.isoformat(), **payload}
        plan = self.plan
        if event == "arrival_preheat_started" and plan is not None:
            data |= {"mode": plan.mode, "target": plan.goal, "learning": plan.learning}
        _LOGGER.info("%s: %s", event, data)
        self._coord._emit_event(event, data)  # noqa: SLF001

    # ---- the timer and the thermostat ----

    def _arm(self, when: datetime) -> None:
        self.unload()
        c = self._coord
        self._cancel = async_track_point_in_time(c.hass, c._zone_scoped(self._async_due), when)  # noqa: SLF001

    async def _async_due(self, _now: datetime) -> None:
        self._cancel = None
        before = self.preparing
        self.resolve()
        await self._async_changed(write=before != self.preparing)

    async def _async_changed(self, *, write: bool) -> None:
        """Tell the thermostat when the house starts or stops getting ready; the plan and the cards follow."""
        c = self._coord
        mode = c._occupancy_mode  # noqa: SLF001
        if (
            write
            and mode in EMPTY_MODES
            and c.automation_engine is not None
            and c._occupancy_away_timer_cancel is None  # noqa: SLF001 - just left: the end of that delay writes it
            and not c._suppress_during_startup_coalescing("arrival window")  # noqa: SLF001
            and not c.automation_engine._manual_override_active  # noqa: SLF001 - a manual change keeps its time
        ):
            c._resolve_tou_schedule_state()  # noqa: SLF001 - a bank for the empty house starts or stops with it
            await c._run_occupancy_handler(mode)  # noqa: SLF001
        await c._async_save_state()  # noqa: SLF001
        if self.preparing and not write:
            # Only the times moved: Status follows now and the plan at its next 5-minute step (the event marked it), not
            # with a cycle, which would send the same temperature to the thermostat again.
            c._push_tou_bank_card_status()  # noqa: SLF001
            return
        c._spawn(c.async_request_refresh())  # noqa: SLF001
