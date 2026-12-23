"""The awake schedule in the running zone (Issue #2008): follows the picked helper and rings its wake-ups and bedtimes.

Occupant view: with "Awake schedule" set, each day's own wake-up and bedtime happen at the times drawn in Home
Assistant. Editing the schedule never repeats or skips one: when the new week and the one in use disagree on whether
the household is asleep right now, the new week waits for the next wake-up or bedtime (the rule the fixed times follow,
Issue #890, ``schedule_times.holds_until``). If the schedule cannot be read for ``UNREADABLE_GRACE_MINUTES``, the
normal Wake-up time and Bedtime take over until it can.

What the zone runs on is ``Times``: a week (None: the fixed times only) and the normal times. ``_in_use`` is what the
live config holds; ``_waiting`` is a newer one that is being held. ``_in_use`` is saved with the zone's state, so a
restart compares the schedule with what the zone really did before it.

While neither has a week this module does nothing: the daily timers of ``coordinator.async_setup`` run as always.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util import dt as dt_util

from .awake_schedule import (
    AWAKE_WEEK_KEY,
    Days,
    SleepPlan,
    build_plan,
    days_from_stored,
    week_in_use,
)
from .const import CONF_AWAKE_SCHEDULE_ENTITY
from .schedule_times import (
    CONF_SLEEP_TIME,
    CONF_WAKE_TIME,
    DEFAULT_SCHEDULE_TIMES,
    normalize_schedule_time,
    parse_schedule_time,
)
from .time_utils import seconds_since
from .week_schedule import WeekScheduleReader

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

STATE_KEY = "awake_schedule"  # additive in the zone's state file: older versions ignore it
UNREADABLE_GRACE_MINUTES = 5  # a helper that reloads, or Home Assistant still starting, is not a lost schedule
_NO_WEEK: Days = ((),) * 7


class Times(NamedTuple):
    """Everything that decides when the household sleeps."""

    week: Days | None
    wake: str
    bed: str

    def plan(self) -> SleepPlan:
        """The nights; without a week, the fixed times every day."""
        wake, bed = parse_schedule_time(self.wake), parse_schedule_time(self.bed)
        assert wake is not None and bed is not None  # narrowing: only normalized times are stored here
        return build_plan(self.week or _NO_WEEK, wake.hour * 60 + wake.minute, bed.hour * 60 + bed.minute)


def _normal(data: Mapping[str, Any], key: str) -> str:
    return normalize_schedule_time(data.get(key)) or DEFAULT_SCHEDULE_TIMES[key]


class AwakeScheduleLive:
    """One zone's awake schedule: reader, hold rule and timer."""

    def __init__(
        self, coordinator: ClimateAdvisorCoordinator, reader: Callable[..., WeekScheduleReader] = WeekScheduleReader
    ) -> None:
        """``reader`` builds the schedule reader (tests pass a double)."""
        self._coord = coordinator
        self._make_reader = reader
        self._reader: WeekScheduleReader | None = None
        self._waiting: Times | None = None
        self._cancel_timer: Callable[[], None] | None = None
        self._unreadable_since: datetime | None = None

    # ---- what the rest of Climate Advisor asks ----

    @property
    def _entity(self) -> str:
        return str(self._coord.config.get(CONF_AWAKE_SCHEDULE_ENTITY) or "")

    @property
    def _in_use(self) -> Times:
        config = self._coord.config
        return Times(week_in_use(config), _normal(config, CONF_WAKE_TIME), _normal(config, CONF_SLEEP_TIME))

    @property
    def managing(self) -> bool:
        """This module rings the wake-ups and bedtimes (a week is in use, or one is waiting)."""
        return week_in_use(self._coord.config) is not None or self._waiting is not None

    @property
    def sets_the_times(self) -> bool:
        """The picked schedule decides the times (now or from the next event), so they cannot be set by hand."""
        return bool(self._entity) and (self._waiting or self._in_use).week is not None

    def saved_normal_times(self) -> dict[str, str]:
        """The normal times the occupant has set, while a change of them is waiting here ({}: the config has them)."""
        waiting = self._waiting
        return {} if waiting is None else {CONF_WAKE_TIME: waiting.wake, CONF_SLEEP_TIME: waiting.bed}

    # ---- life cycle ----

    def restore(self, raw: Any) -> None:
        """Before setup: run on what the zone ran on before the restart; ``async_setup`` then reads the schedule."""
        if not isinstance(raw, Mapping):
            return
        week = days_from_stored(raw.get("week"))
        wake, bed = normalize_schedule_time(raw.get("wake")), normalize_schedule_time(raw.get("bed"))
        if week is None or wake is None or bed is None:
            return
        saved = self._in_use
        self._write(Times(week, wake, bed))
        if (wake, bed) != (saved.wake, saved.bed) or not self._entity:
            self._waiting = Times(week if self._entity else None, saved.wake, saved.bed)

    def to_state(self) -> dict[str, Any] | None:
        """The times in use for the state file, or None while no week is in use."""
        times = self._in_use
        return None if times.week is None else {"week": times.week, "wake": times.wake, "bed": times.bed}

    async def async_setup(self) -> None:
        """Read the picked schedule and arm its next wake-up or bedtime (called after the daily timers are armed)."""
        if self._entity:
            self._follow()
            assert self._reader is not None  # narrowing: _follow made it
            await self._reader.async_load()
        waiting = self._waiting
        if waiting is not None:
            self._waiting = None
            self.propose(waiting)
        self._arm()

    def unload(self) -> None:
        """Stop following and ringing."""
        self._cancel()
        if self._reader is not None:
            self._reader.unload()

    def _follow(self) -> None:
        if self._reader is None:
            self._reader = self._make_reader(self._coord.hass, self._on_read)
        self._reader.watch([self._entity] if self._entity else [])

    # ---- changes ----

    def apply_setting(self, data: Mapping[str, Any]) -> None:
        """The zone's settings were saved: follow another schedule, or none, without a reload."""
        new = str(data.get(CONF_AWAKE_SCHEDULE_ENTITY) or "")
        if new == self._entity:
            return
        _LOGGER.info("Awake schedule changed: %s -> %s", self._entity or "none", new or "none")
        if new:
            self._coord.config[CONF_AWAKE_SCHEDULE_ENTITY] = new
        else:
            self._coord.config.pop(CONF_AWAKE_SCHEDULE_ENTITY, None)
        self._unreadable_since = None
        self._follow()
        if not new:
            self.propose((self._waiting or self._in_use)._replace(week=None))

    def set_normal_time(self, key: str, value: str) -> bool:
        """The normal Wake-up time or Bedtime was saved while this module rings them; False when nothing changed."""
        target = self._waiting or self._in_use
        changed = target._replace(wake=value) if key == CONF_WAKE_TIME else target._replace(bed=value)
        if changed == target:
            return False
        self.propose(changed)
        return True

    @callback
    def _on_read(self, entity_id: str) -> None:
        """The reader has a new answer for the schedule."""
        if entity_id != self._entity or self._reader is None:
            return
        week = self._reader.week(entity_id)
        if week is None:
            self._unreadable_since = self._unreadable_since or dt_util.now()  # ``tick`` gives up after the grace
            return
        self._unreadable_since = None
        self.propose((self._waiting or self._pending_fixed())._replace(week=week.days))

    def _pending_fixed(self) -> Times:
        """The times in use, with a fixed time that is itself still waiting (Issue #890) counted as set."""
        held = self._coord._pending_schedule_times  # noqa: SLF001 - the zone's own Issue #890 record
        times = self._in_use
        return times._replace(wake=held.get(CONF_WAKE_TIME) or times.wake, bed=held.get(CONF_SLEEP_TIME) or times.bed)

    def tick(self, now: datetime) -> None:
        """Every few minutes: a schedule that stayed unreadable gives way to the normal times."""
        since = self._unreadable_since
        if since is None or (self._waiting or self._in_use).week is None or not self._coord.hass.is_running:
            return
        if seconds_since(since, now=now) >= UNREADABLE_GRACE_MINUTES * 60:
            _LOGGER.warning("The awake schedule %s cannot be read: using the normal times", self._entity)
            self.propose((self._waiting or self._in_use)._replace(week=None))

    def propose(self, new: Times) -> None:
        """Run on ``new``: now when it agrees with the times in use about being asleep, else from their next event."""
        now = dt_util.now()
        in_use = self._in_use
        self._waiting = None
        if new == in_use:
            self._arm()
        elif new.plan().in_sleep(now) == in_use.plan().in_sleep(now):
            self._apply(new, "applied now")
        else:
            self._waiting = new
            self._arm()
            until = in_use.plan().next_event(now)
            _LOGGER.info(
                "New wake-up and bedtime times wait until %s: applying them now would repeat or skip one",
                until.strftime("%a %H:%M") if until is not None else "they agree with the ones in use",
            )
        self._coord._spawn(self._coord._async_save_state())  # noqa: SLF001 - a restart must know what is in use
        self._coord.async_update_listeners()

    def _write(self, times: Times) -> None:
        config = self._coord.config
        if times.week is None:
            config.pop(AWAKE_WEEK_KEY, None)
        else:
            config[AWAKE_WEEK_KEY] = times.week
        for key, value in ((CONF_WAKE_TIME, times.wake), (CONF_SLEEP_TIME, times.bed)):
            if _normal(config, key) != value:
                config[key] = value

    def _apply(self, times: Times, how: str) -> None:
        self._write(times)
        self._arm()
        self._coord.replan_for_schedule_change(how)

    # ---- the timer ----

    def _cancel(self) -> None:
        if self._cancel_timer is not None:
            self._cancel_timer()
            self._cancel_timer = None

    def _arm(self, after: datetime | None = None) -> None:
        """Arm the next wake-up or bedtime of the times in use, or of the waiting ones (they may agree sooner)."""
        self._cancel()
        self._coord.arm_daily_schedule_timers(not self.managing)
        if not self.managing:
            return
        now = after or dt_util.now()
        plans = [t.plan() for t in (self._in_use, self._waiting) if t is not None]
        due = min((at for p in plans if (at := p.next_event(now)) is not None), default=None)
        if due is None:
            return  # around the clock awake: nothing to ring

        async def _ring(_now: datetime) -> None:
            self._cancel_timer = None
            await self.async_ring(due)

        self._cancel_timer = async_track_point_in_time(
            self._coord.hass,
            self._coord._zone_scoped(_ring),  # noqa: SLF001 - the zone's own log scope
            due,
        )

    async def async_ring(self, at: datetime) -> None:
        """``at`` is a wake-up or bedtime of the times in use or the waiting ones: take over, then do what changed."""
        before = self._in_use.plan()
        was_asleep = before.in_sleep(at - timedelta(minutes=1))
        waiting = self._waiting
        if waiting is not None and (
            waiting.plan().in_sleep(at) == before.in_sleep(at) or before.in_sleep(at) != was_asleep
        ):
            self._waiting = None
            self._write(waiting)
            self._coord.replan_for_schedule_change("the waiting times apply from here")
        asleep = self._in_use.plan().in_sleep(at)
        self._arm(at)
        if asleep != was_asleep:
            if asleep:
                await self._coord._async_bedtime(at)  # noqa: SLF001 - the same handlers the daily timers call
            else:
                await self._coord._async_morning_wakeup(at)  # noqa: SLF001
        self._coord._spawn(self._coord._async_save_state())  # noqa: SLF001
        self._coord.async_update_listeners()  # the time entities show the coming times
