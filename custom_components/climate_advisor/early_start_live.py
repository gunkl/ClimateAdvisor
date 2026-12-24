"""Start early in the running zone (Issues #2004, #2008, #2054): what asks for it, and when it may run.

Occupant view: with "Start early" on for a comfort period or for the wake-up (the plain Wake-up Time or an awake
schedule's), heating or cooling starts ahead, so the zone is already comfortable at the set time. Off, nothing here does
anything and the set time is when it starts.

``early_start`` decides how long ahead; this module knows the household. An early start never runs

* away or on vacation (nothing is planned either), with a manual change in force, with a door or window open or a fan
  bringing in outdoor air, or while the fireplace holds heating;
* inside a high-cost period set to Lower or Off: it waits for the period's end (the time-of-use bank before that period
  does its own warming up);
* during a night with an overnight pre-cool, up to the wake-up: the pre-cool keeps the night;
* on a side the zone cannot use now (a lockout, the season, no equipment).

Until then the sleep temperatures (or the comfort temperatures between two periods) hold. The band itself is moved in
one place, ``automation.select_comfort_band`` through ``comfort_periods.early_edges``, so doors, manual changes and the
fans keep their precedence and every surface shows what the thermostat is told.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from dataclasses import replace
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util import dt as dt_util

from . import i18n
from .automation import _in_sleep_window, band_resolver_for
from .comfort_periods import EARLY_KEY, live_periods
from .const import (
    CONF_AWAKE_START_EARLY,
    CONF_HEATING_SYSTEM,
    OCCUPANCY_AWAY,
    OCCUPANCY_HOME,
    OCCUPANCY_VACATION,
)
from .early_start import (
    HANDOVER,
    MODE_HEAT,
    SOURCE_WAKE,
    STATE_BLOCKED,
    STATE_NONE,
    STATE_PLANNED,
    STATE_RUNNING,
    EarlyStart,
    EarlyStarts,
    EarlyTarget,
    fixed_lead_minutes,
    resolve_early_start,
)
from .schedule_times import coming_wake_up
from .time_utils import instant_after

if TYPE_CHECKING:
    from .coordinator import ClimateAdvisorCoordinator

_LOGGER = logging.getLogger(__name__)

STATE_KEY = "early_start"  # additive in the zone's state file: older versions ignore it
HORIZON = timedelta(hours=24)
RECHECK = timedelta(minutes=5)  # while something forbids a start that is due
MORNING_RAMP = timedelta(hours=2)  # how long the chart draws the band opening after a wake-up
_BEFORE = timedelta(minutes=1)

Key = tuple[str, str, str]


class EarlyStartLive:
    """One zone's early starts: resolved every cycle, started on time by one timer."""

    def __init__(self, coordinator: ClimateAdvisorCoordinator) -> None:
        self._coord = coordinator
        self._since: dict[Key, datetime] = {}  # the starts that ran, and when they began
        self._cancel: Callable[[], None] | None = None

    # ---- what the rest of Climate Advisor asks ----

    @property
    def starts(self) -> EarlyStarts | None:
        found = self._coord.config.get(EARLY_KEY)
        return found if isinstance(found, EarlyStarts) else None

    @property
    def running(self) -> EarlyStart | None:
        starts = self.starts
        return starts.running if starts is not None else None

    @property
    def asked_for(self) -> bool:
        """Whether the wake-up or a comfort period of this zone has "Start early" on."""
        config = self._coord.config
        live = live_periods(config)
        return config.get(CONF_AWAKE_START_EARLY) is True or (
            live is not None and any(p.start_early for p in live.periods)
        )

    def learning_lead(self, mode: str = MODE_HEAT) -> int | None:
        """The fixed lead in minutes while this home is not learned well enough yet, else None."""
        c = self._coord
        minutes = fixed_lead_minutes(
            c.control_thermal_model(c._thermal_model),  # noqa: SLF001 - this zone's own model
            c.control_house_stepper(),
            c.config.get(CONF_HEATING_SYSTEM),
            mode,
        )
        return None if minutes is None else round(minutes)

    def planned_steps(self) -> tuple[tuple[datetime, datetime, str, float], ...]:
        """The starts still ahead, for the plan: (starts, ready by, mode, temperature)."""
        starts = self.starts
        return tuple(
            (s.start_at, s.target.ready_at, s.mode or MODE_HEAT, s.goal)
            for s in (starts.planned if starts is not None else ())
            if s.start_at is not None
        )

    def status_params(self) -> dict[str, Any] | None:
        """The Status sentence's values while one is running, else None."""
        start = self.running
        if start is None:
            return None
        return {
            "mode": start.mode,
            "temp": i18n.Temp(start.goal, self._coord.config.get("temp_unit", "fahrenheit")),
            "time": i18n.Time(dt_util.as_local(start.target.ready_at)),
            "learning": "yes" if start.learning else "no",
        }

    # ---- life cycle ----

    def restore(self, raw: Any) -> None:
        """A restart in the middle of an early start goes on with it."""
        if not isinstance(raw, list):
            return
        for item in raw:
            try:
                source, ready_at, mode, since = (str(part) for part in item)
                self._since[(source, ready_at, mode)] = datetime.fromisoformat(since)
            except TypeError, ValueError:
                continue

    def to_state(self) -> list[list[str]]:
        return [[*key, since.isoformat()] for key, since in self._since.items()]

    def apply_setting(self, data: Mapping[str, Any]) -> None:
        """ "Start Early for Wake-up" was saved: it applies at once, without a reload."""
        on = data.get(CONF_AWAKE_START_EARLY) is True
        if on == (self._coord.config.get(CONF_AWAKE_START_EARLY) is True):
            return
        self._coord.config[CONF_AWAKE_START_EARLY] = on
        self._coord._spawn(self._coord.async_request_refresh())  # noqa: SLF001

    def unload(self) -> None:
        if self._cancel is not None:
            self._cancel()
            self._cancel = None

    # ---- the decision ----

    def _band(self, config: Mapping[str, Any]) -> Callable[[datetime, str], Any]:
        """The band at any instant with ``config``'s times, without any early start."""
        c = self._coord
        day = c._current_classification  # noqa: SLF001
        assert day is not None  # narrowing: ``_resolve`` has checked
        return band_resolver_for(
            day,
            {k: v for k, v in config.items() if k != EARLY_KEY},
            hold_at=c._hold_at(),  # noqa: SLF001
            peak_at=c._tou_peak_now,  # noqa: SLF001
        )

    def _targets(self, now: datetime) -> list[tuple[EarlyTarget, Mapping[str, Any], Any]]:
        """What to be ready for: ``(target, the settings in force by then, the band held until then)``."""
        config = self._coord.config
        at: dict[datetime, tuple[str, Mapping[str, Any]]] = {}
        live = live_periods(config)
        if live is not None and any(p.start_early for p in live.periods):
            for start, _end, period in live.windows(now, now + HORIZON):
                if period.start_early and start > now:
                    at.setdefault(start, (period.id, config))
        if config.get(CONF_AWAKE_START_EARLY) is True:
            wake, then = coming_wake_up(config, self._coord._pending_schedule_times, now)  # noqa: SLF001
            if wake is not None and wake <= now + HORIZON:
                at[wake] = (SOURCE_WAKE, then)
        normal = self._band(config) if at else None
        out = []
        for ready_at in sorted(at):
            source, then = at[ready_at]
            band = normal if normal is not None and then is config else self._band(then)
            goal = band(ready_at, OCCUPANCY_HOME)
            held = band(ready_at - _BEFORE, OCCUPANCY_HOME)
            out.append((EarlyTarget(source, ready_at, goal.floor, goal.ceiling), then, held))
        return out

    def _blocked(self, now: datetime) -> str | None:
        """Why nothing may start early right now, or None."""
        c = self._coord
        engine = c.automation_engine
        if engine._manual_override_active:  # noqa: SLF001
            return "manual"
        if (
            engine.is_paused_by_door
            or engine.natural_vent_active
            or engine._whf_owns_hvac()  # noqa: SLF001
            or c._any_sensor_open()  # noqa: SLF001
        ):
            return "window"
        if engine.fireplace_hold_active():
            return "fireplace"
        if c._tou_peak_now(now).adjusts:  # noqa: SLF001
            return "high_cost"
        return None

    def _pre_cool_keeps(self, start: EarlyStart, now: datetime, then: Mapping[str, Any]) -> bool:
        """Whether the start would fall in a night that an overnight pre-cool keeps."""
        c = self._coord
        at = start.start_at or now
        if not _in_sleep_window(at, dict(then)):
            return False
        trigger = c._pre_cool_trigger_dt  # noqa: SLF001
        planned = trigger is not None and now <= trigger < start.target.ready_at
        return planned or (
            _in_sleep_window(now, c.config) and c.automation_engine._pre_cool_band_in_force_now() is not None  # noqa: SLF001
        )

    def _allowed(self, start: EarlyStart, now: datetime, then: Mapping[str, Any]) -> EarlyStart | None:
        """``start`` as the household's other rules leave it: dropped, moved past a high-cost period, or unchanged."""
        c = self._coord
        if start.state == STATE_NONE or not c._tou_bank_family_allowed(start.mode):  # noqa: SLF001
            return None
        if self._pre_cool_keeps(start, now, then):
            return None
        if start.state != STATE_PLANNED or start.start_at is None:
            return start
        at = start.start_at
        for peak in c._tou_peak_windows(now, HORIZON):  # noqa: SLF001 - in time order
            if peak.start is not None and peak.end is not None and peak.start <= at < peak.end:
                at = peak.end
        return replace(start, start_at=at) if at < start.target.ready_at else None

    def resolve(self) -> None:
        """``_resolve``, never raising: a start that cannot be planned is logged and the zone keeps its normal band."""
        try:
            self._resolve()
        except Exception:
            _LOGGER.exception("The early start cannot be planned; the zone keeps its normal temperatures")
            self._store((), None)

    def _resolve(self) -> None:
        """Plan again from the room, the forecast and the schedules now. Nothing is written to the thermostat here."""
        c = self._coord
        before = self.starts
        if (
            not self.asked_for
            or c.automation_engine is None
            or c._current_classification is None  # noqa: SLF001
            or c._occupancy_mode in (OCCUPANCY_AWAY, OCCUPANCY_VACATION)  # noqa: SLF001
        ):
            self._store((), None)
            return
        now = dt_util.now()
        blocked = self._blocked(now)
        model, stepper = c.control_thermal_model(c._thermal_model), c.control_house_stepper()  # noqa: SLF001
        kept: list[EarlyStart] = []
        since: dict[Key, datetime] = {}
        for target, then, held in self._targets(now):
            ran = next((k for k in self._since if k[:2] == (target.source, target.ready_at.isoformat())), None)
            found = resolve_early_start(
                target,
                now=now,
                indoor=c._get_indoor_temp(),  # noqa: SLF001
                held_floor=held.floor,
                held_ceiling=held.ceiling,
                thermal_model=model,
                outdoor_at=c._outdoor_forecast_at,  # noqa: SLF001
                house_stepper=stepper,
                latch=ran,
                blocked=blocked,
                heating_system=c.config.get(CONF_HEATING_SYSTEM),
            )
            start = self._allowed(found, now, then)
            if start is None:
                continue
            key = start.key
            if key is not None and (ran is not None or start.state == STATE_RUNNING):
                since[key] = self._since.get(key, now)
                start = replace(start, start_at=since[key])
                if ran is None:
                    self._note(start)
            kept.append(start)
        changed = since.keys() != self._since.keys()
        self._since = since
        done = before.done if before is not None else None
        for start in before.starts if before is not None else ():
            if start.state == STATE_RUNNING and start.target.ready_at <= now:
                done = start
        after = MORNING_RAMP if done is not None and done.target.source == SOURCE_WAKE else HANDOVER
        self._store(tuple(kept), done if done is not None and now < done.target.ready_at + after else None)
        self._arm(now)
        if changed:
            c._spawn(c._async_save_state())  # noqa: SLF001 - a restart goes on from here

    def _store(self, starts: tuple[EarlyStart, ...], done: EarlyStart | None) -> None:
        if starts or done is not None:
            self._coord.config[EARLY_KEY] = EarlyStarts(starts, dt_util.now, done)
            return
        self._coord.config.pop(EARLY_KEY, None)
        self._since = {}
        self.unload()

    def _note(self, start: EarlyStart) -> None:
        _LOGGER.info(
            "Start early: %s toward %.1f F for %s (%s)%s",
            start.mode,
            start.goal,
            start.target.ready_at.isoformat(timespec="minutes"),
            start.target.source,
            ", fixed lead: this home is not learned well enough yet" if start.learning else "",
        )
        payload = {
            "mode": start.mode,
            "target": start.goal,
            "ready_at": start.target.ready_at.isoformat(),
            "learning": start.learning,
        }
        self._coord._emit_event("early_start", payload)  # noqa: SLF001

    # ---- the timer ----

    def _arm(self, now: datetime) -> None:
        self.unload()
        starts = self.starts
        # In UTC: in the hour that comes twice when the clocks go back, local "now + 5 minutes" can be an hour ago.
        due = [
            instant_after(RECHECK.total_seconds(), now=now)
            if s.state == STATE_BLOCKED
            else dt_util.as_utc(s.start_at)
            if s.start_at is not None
            else None
            for s in (starts.starts if starts is not None else ())
            if s.state in (STATE_PLANNED, STATE_BLOCKED)
        ]
        when = min((at for at in due if at is not None), default=None)
        if when is not None:
            c = self._coord
            self._cancel = async_track_point_in_time(c.hass, c._zone_scoped(self._async_due), when)  # noqa: SLF001

    async def _async_due(self, _now: datetime) -> None:
        """A start is due, or something that forbade one may be over: decide again, and tell the thermostat."""
        self._cancel = None
        c = self._coord
        before = self.running
        self.resolve()
        if self.running is None or before is not None:
            return
        if c._suppress_during_startup_coalescing("early start"):  # noqa: SLF001
            return  # the first write after startup reads the band itself
        await c._reapply_classification_after_tou_change()  # noqa: SLF001
        c._spawn(c.async_request_refresh())  # noqa: SLF001 - the plan, the chart and the cards follow
