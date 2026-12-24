"""The awake schedule in the running zone (Issue #2008): follows the picked helper and rings its wake-ups and bedtimes.

Occupant view: with "Awake schedule" set, each day's own wake-up and bedtime happen at the times drawn in Home
Assistant. Editing the schedule never repeats or skips one: when the new week and the one in use disagree on whether
the household is asleep right now, the new week waits for the next wake-up or bedtime (the rule the fixed times follow,
Issue #890, ``schedule_times.holds_until``). If the schedule cannot be read for ``UNREADABLE_GRACE_MINUTES``, the
normal Wake-up time and Bedtime take over until it can.

Issue #2055: what looks wrong in the schedule (``check_week``), and a schedule that cannot be read, are never silent:
``view`` gives them to the dashboard and ``sync_notice`` keeps one Repairs notice per zone. Both are worked out from the
times in use now, so they are still there after a restart and while the normal times stand in.

What the zone runs on is ``Times``: a week (None: the fixed times only) and the normal times. ``_in_use`` is what the
live config holds; ``_waiting`` is a newer one that is being held. ``_in_use`` is saved with the zone's state, so a
restart compares the schedule with what the zone really did before it.

While neither has a week this module does nothing: the daily timers of ``coordinator.async_setup`` run as always.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple

from homeassistant.core import CoreState, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util import dt as dt_util

from . import i18n
from .awake_schedule import (
    AWAKE_WEEK_KEY,
    Days,
    SleepPlan,
    WeekFinding,
    build_plan,
    check_week,
    days_from_stored,
    week_in_use,
)
from .awake_schedule_text import finding_msg, own_times_msg, source_msg, unreadable_msg
from .const import AWAKE_SCHEDULE_DOCS_URL, CONF_AWAKE_SCHEDULE_ENTITY, DOMAIN, ISSUE_AWAKE_SCHEDULE_CHECK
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

    def minutes(self) -> tuple[int, int]:
        """The normal wake-up time and bedtime in minutes after midnight."""
        wake, bed = parse_schedule_time(self.wake), parse_schedule_time(self.bed)
        assert wake is not None and bed is not None  # narrowing: only normalized times are stored here
        return wake.hour * 60 + wake.minute, bed.hour * 60 + bed.minute

    def plan(self) -> SleepPlan:
        """The nights; without a week, the fixed times every day."""
        return build_plan(self.week or _NO_WEEK, *self.minutes())


def _normal(data: Mapping[str, Any], key: str) -> str:
    return normalize_schedule_time(data.get(key)) or DEFAULT_SCHEDULE_TIMES[key]


def _notice_prefix(entry_id: str) -> str:
    return f"{ISSUE_AWAKE_SCHEDULE_CHECK}_{entry_id}_"


def _notices(hass: HomeAssistant, entry_id: str) -> list[ir.IssueEntry]:
    prefix = _notice_prefix(entry_id)
    issues = ir.async_get(hass).issues.items()
    return [issue for (domain, issue_id), issue in issues if domain == DOMAIN and issue_id.startswith(prefix)]


def delete_notices(hass: HomeAssistant, entry_id: str) -> None:
    """The zone was deleted: its notices go with it, the ignored ones too."""
    for issue in _notices(hass, entry_id):
        ir.async_delete_issue(hass, DOMAIN, issue.issue_id)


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

    # ---- what looks wrong, and where the times come from (Issue #2055) ----

    @property
    def schedule_name(self) -> str:
        """The picked schedule as the household named it ("" when none is picked)."""
        state = self._coord.hass.states.get(self._entity) if self._entity else None
        return str(state.attributes.get("friendly_name") or self._entity) if state is not None else self._entity

    @property
    def standing_in(self) -> bool:
        """A schedule is picked but could not be read, so the normal times run (now or from the next event)."""
        stopped = self._unreadable_since is not None and bool(self._entity)
        return stopped and (self._waiting or self._in_use).week is None

    def findings(self) -> tuple[WeekFinding, ...]:
        """What looks wrong in the week the zone runs on, or will from the next event."""
        times = self._waiting or self._in_use
        return check_week(times.week, *times.minutes()) if self._entity and times.week is not None else ()

    def problems(self) -> list[tuple[tuple[int, ...], i18n.Msg]]:
        """Every problem as (the weekdays it is about, its sentence)."""
        if self.standing_in:
            return [((), unreadable_msg(self.schedule_name))]
        return [(finding.days, finding_msg(finding)) for finding in self.findings()]

    def source(self) -> i18n.Msg:
        """Where the wake-up time and bedtime come from, as a sentence."""
        return source_msg(self.schedule_name, unreadable=self.standing_in)

    def view(self) -> dict[str, Any]:
        """For the dashboard: the source, the zone's own times while a schedule is picked, and the problems. A notice
        the household ignored in Home Assistant is ignored here too."""
        picked = bool(self._entity)
        # (not while they stand in: "Turned off" would be untrue then, and the calendar shows them)
        own = own_times_msg(*(self._waiting or self._in_use).minutes()) if picked and not self.standing_in else None
        problems = self.problems()
        return {
            "from_schedule": picked,
            "source_msg": self.source().to_wire(),
            "own_times_msg": own.to_wire() if own is not None else None,
            "problems": [{"days": list(days), "msg": msg.to_wire()} for days, msg in problems]
            if problems and not self._ignored()
            else [],
        }

    def _notice_id(self) -> str:
        """The id carries the schedule, its week and the normal times, so "Ignore" holds until one of them changes."""
        times = self._waiting or self._in_use
        mark = hashlib.sha256(repr((self._entity, times.week, times.wake, times.bed)).encode()).hexdigest()[:12]
        return _notice_prefix(self._coord._entry_id) + mark  # noqa: SLF001

    def _ignored(self) -> bool:
        try:
            issue = ir.async_get(self._coord.hass).async_get_issue(DOMAIN, self._notice_id())
            return issue is not None and issue.dismissed_version is not None
        except Exception:  # noqa: BLE001 - without an answer the warning is shown
            _LOGGER.debug("Could not read whether the awake schedule notice is ignored", exc_info=True)
            return False

    def sync_notice(self) -> None:
        """Raise, reword or remove the zone's Repairs notice to match what looks wrong now. Never raises.

        Not before Home Assistant has started: schedules may still be loading, and removing a notice forgets that the
        household ignored it.
        """
        hass = self._coord.hass
        if getattr(hass, "state", None) is not CoreState.running:
            return
        try:
            self._sync_notice(hass)
        except Exception:  # noqa: BLE001 - a notice must never break the schedule
            _LOGGER.warning("The awake schedule notice could not be updated", exc_info=True)

    def _sync_notice(self, hass: HomeAssistant) -> None:
        problems = self.problems()
        wanted = self._notice_id() if problems else None
        shown = False
        for issue in _notices(hass, self._coord._entry_id):  # noqa: SLF001
            if issue.issue_id == wanted:
                shown = issue.active
            elif not (self.standing_in and issue.dismissed_version is not None):
                # (an ignored one is kept while the schedule cannot be read: the same week may come back)
                ir.async_delete_issue(hass, DOMAIN, issue.issue_id)
                if not problems and issue.active:
                    _LOGGER.info("Awake schedule notice removed: nothing looks wrong any more")
        if wanted is None:
            return
        lang = i18n.hass_language(hass)
        wake, bed = (self._waiting or self._in_use).minutes()
        lines = [f"**{self.schedule_name}**", *(f"- {i18n.render(msg, lang)}" for _days, msg in problems)]
        if not self.standing_in:
            lines += ["", i18n.render(own_times_msg(wake, bed), lang)]
        ir.async_create_issue(
            hass,
            DOMAIN,
            wanted,
            data={"entry_id": self._coord._entry_id},  # noqa: SLF001
            is_fixable=False,
            is_persistent=False,  # worked out again after a restart; Home Assistant remembers "Ignore" by its id
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_AWAKE_SCHEDULE_CHECK,
            translation_placeholders={
                "zone": self._coord._indoor_zone_title(),  # noqa: SLF001
                "findings": "\n".join(lines),
                "docs_url": AWAKE_SCHEDULE_DOCS_URL,
            },
        )
        if not shown:
            kinds = "unreadable" if self.standing_in else ", ".join(finding.kind for finding in self.findings())
            _LOGGER.info("Awake schedule notice raised: %s", kinds)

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
            self.sync_notice()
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
        self._give_up_after_grace(now)
        self.sync_notice()

    def _give_up_after_grace(self, now: datetime) -> None:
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
        self.sync_notice()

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
