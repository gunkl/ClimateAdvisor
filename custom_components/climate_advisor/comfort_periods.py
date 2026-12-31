"""Comfort periods: other comfort temperatures while a Home Assistant schedule (or any on/off entity) is on (#2004).

Occupant view: "Morning, 6:00 to 8:30 on weekdays, heat 70 / cool 76". While the period's entity is on and somebody is
home and awake, its two temperatures stand in for the comfort temperatures. It starts at its set time and ends at its
end. The first period in the list whose entity is on wins. Away, Vacation, the sleep hours and a manual thermostat
change come first.

Pure module (no Home Assistant imports, every stored temperature in °F). Two rules keep the settings honest:

* A period's temperatures are NEVER written over ``comfort_heat`` / ``comfort_cool`` in the config: those stay the saved
  settings, which the number entities, the options form and the settings page read and write.
* ``comfort_setting`` is the ONE runtime read of the comfort temperatures in force (now, or at a given instant). The
  readings it needs travel in the config under ``LIVE_KEY``, present only when the zone has periods, so a zone without
  any reads exactly what it read before.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Any

from .arrival_window import ARRIVAL_KEY

CONF_COMFORT_PERIODS = "comfort_periods"
LIVE_KEY = "_comfort_periods_live"  # runtime only, never stored
EARLY_KEY = "_early_start_live"  # runtime only: the zone's ``early_start.EarlyStarts`` while one is planned or running
_RUNTIME_KEYS = frozenset({LIVE_KEY, EARLY_KEY, ARRIVAL_KEY})
MAX_COMFORT_PERIODS = 5  # the same cap as the time-of-use schedules


@dataclass(frozen=True)
class ComfortPeriod:
    """One stored period: its on/off entity and the two temperatures in °F. Unknown stored fields are ignored.

    ``start_early``: heating or cooling starts ahead, so the zone is at these temperatures when the period starts
    (``early_start``). Off by default; it needs a schedule helper, whose times are known ahead."""

    id: str
    name: str
    entity: str
    heat: float
    cool: float
    start_early: bool = False

    def value(self, key: str) -> float:
        return self.heat if key == "comfort_heat" else self.cool


def period_from_dict(raw: Any) -> ComfortPeriod | None:
    """A stored period, or None when it cannot be used (no entity, or heat not below cool)."""
    if not isinstance(raw, Mapping):
        return None
    try:
        heat, cool = float(raw["heat"]), float(raw["cool"])
        pid, entity = str(raw["id"]), raw["entity"]
    except KeyError, TypeError, ValueError:
        return None
    if not pid or not isinstance(entity, str) or not entity or not heat < cool:
        return None
    return ComfortPeriod(pid, str(raw.get("name") or ""), entity, heat, cool, raw.get("start_early") is True)


def stored_periods(config: Mapping[str, Any]) -> tuple[ComfortPeriod, ...]:
    """The zone's usable periods, in priority order."""
    raw = config.get(CONF_COMFORT_PERIODS)
    if not isinstance(raw, (list, tuple)):
        return ()
    return tuple(p for p in map(period_from_dict, raw) if p is not None)[:MAX_COMFORT_PERIODS]


def period_entities(config: Mapping[str, Any]) -> list[str]:
    """Every entity the periods read, each once, in list order."""
    return list(dict.fromkeys(p.entity for p in stored_periods(config)))


def placed(items: Sequence[Mapping[str, Any]], record: Mapping[str, Any], position: int) -> list[dict[str, Any]]:
    """``items`` with ``record`` (new, or replacing the one with its id) at 1-based ``position``, clamped.

    A replaced record keeps the stored fields ``record`` does not name."""
    old = next((dict(i) for i in items if i.get("id") == record["id"]), {})
    rest = [dict(i) for i in items if i.get("id") != record["id"]]
    at = max(0, min(len(rest), position - 1))
    return [*rest[:at], {**old, **record}, *rest[at:]]


def _always(_at: datetime) -> bool:
    return True


@dataclass
class LivePeriods:
    """The periods with their current readings. The coordinator keeps it up to date; everything else only reads it.

    ``on``: entity -> True / False, or None when it cannot be read (then the period does not apply). ``since``: when
    that reading began. ``weeks``: entity -> the ``week_schedule.Week`` of a schedule helper; a plain on/off
    entity has none.
    ``applies``: whether the home is occupied and awake at an instant (Away, Vacation and the sleep hours come first).
    """

    periods: tuple[ComfortPeriod, ...]
    clock: Callable[[], datetime]
    applies: Callable[[datetime], bool] = _always
    on: dict[str, bool | None] = field(default_factory=dict)
    since: dict[str, datetime] = field(default_factory=dict)
    weeks: dict[str, Any] = field(default_factory=dict)

    def _is_on(self, entity: str, at: datetime, now: datetime) -> bool:
        reading = self.on.get(entity)
        if reading is None:
            return False  # unreadable: the normal comfort temperatures
        since = self.since.get(entity)
        if at <= now and (since is None or at >= since):
            return reading
        week = self.weeks.get(entity)
        if week is not None:
            return bool(week.is_on(at))
        if at < now:
            return not reading  # before its last change it was the other way round
        # No timetable to look ahead in: one that is on now is taken to stay on for the rest of today.
        return reading and at < _midnight_after(now)

    def scheduled(self, at: datetime | None = None) -> ComfortPeriod | None:
        """The first period whose entity is on now, or at ``at``, whoever is home."""
        now = self.clock()
        at = now if at is None else at
        return next((p for p in self.periods if self._is_on(p.entity, at, now)), None)

    def active(self, at: datetime | None = None) -> ComfortPeriod | None:
        """The period in force now, or at ``at``: ``scheduled``, while the home is occupied and awake."""
        at = self.clock() if at is None else at
        return self.scheduled(at) if self.applies(at) else None

    def windows(self, start: datetime, end: datetime) -> list[tuple[datetime, datetime, ComfortPeriod]]:
        """The stretches of ``[start, end)`` drawn in a schedule helper, overlaps resolved (the plan).

        A plain on/off entity has no times to show, but one that is on now still wins over the periods below it."""
        cuts: set[datetime] = set()
        for entity in dict.fromkeys(p.entity for p in self.periods):
            week = self.weeks.get(entity)
            if self.on.get(entity) is None:
                continue
            if week is not None:
                cuts.update(t for b in week.blocks(start, end) for t in (b.start, b.end))
            elif self.on[entity]:
                cuts.add(_midnight_after(self.clock()))
        marks = [start, *sorted(c for c in cuts if start < c < end), end]
        out: list[tuple[datetime, datetime, ComfortPeriod]] = []
        for a, b in zip(marks, marks[1:], strict=False):
            period = self.scheduled(a)
            if period is None or self.weeks.get(period.entity) is None:
                continue
            if out and out[-1][1] == a and out[-1][2] == period:
                out[-1] = (out[-1][0], b, period)
            else:
                out.append((a, b, period))
        return out


def _midnight_after(now: datetime) -> datetime:
    return datetime.combine(now.date() + timedelta(days=1), time(0, 0), tzinfo=now.tzinfo)


def live_periods(config: Mapping[str, Any] | None) -> LivePeriods | None:
    live = config.get(LIVE_KEY) if config else None
    return live if isinstance(live, LivePeriods) else None


def windows_ahead(
    config: Mapping[str, Any], now: datetime, ahead: timedelta
) -> tuple[tuple[datetime, datetime, str], ...]:
    """The comfort periods drawn in a schedule helper from ``now`` on, as (start, end, name) (Issue #2004)."""
    live = live_periods(config)
    if live is None:
        return ()
    return tuple((a, b, p.name or p.entity) for a, b, p in live.windows(now, now + ahead))


def active_period(config: Mapping[str, Any] | None, at: datetime | None = None) -> ComfortPeriod | None:
    """The comfort period in force now, or at ``at``; None without one."""
    live = live_periods(config)
    return live.active(at) if live is not None else None


def comfort_setting(config: Mapping[str, Any], key: str, default: Any = None, *, at: datetime | None = None) -> Any:
    """``comfort_heat`` / ``comfort_cool`` in force now, or at ``at``: the period's value, else the saved setting."""
    period = active_period(config, at)
    return period.value(key) if period is not None else config.get(key, default)


def saved_config(config: Mapping[str, Any]) -> dict[str, Any]:
    """A copy of the config without the runtime readings, for anything that stores or prints it."""
    return {k: v for k, v in config.items() if k not in _RUNTIME_KEYS}


def early_edges(
    config: Mapping[str, Any], at: datetime, floor: float, ceiling: float, *, ramp: timedelta = timedelta(0)
) -> tuple[float, float]:
    """The home band ``floor`` / ``ceiling`` at ``at``, with the edge an early start moves (``EarlyStarts.edges``)."""
    starts = config.get(EARLY_KEY)
    return (floor, ceiling) if starts is None else starts.edges(at, floor, ceiling, ramp=ramp)
