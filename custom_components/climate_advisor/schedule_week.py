"""The next seven days on the dashboard: each day's awake hours and comfort periods (Issues #2004 and #2008).

Occupant view: one read-only list, today first. Every day shows when the house is awake and which comfort periods
apply when, with two periods on at once already settled: the first in the list applies, and the hours another one (or
the night) takes over are listed under it. The times themselves are edited in Home Assistant.

It is the timetable, not a promise: it does not know who will be home. A period on a plain on/off entity has no times to
look ahead at, so it is named instead of drawn.

Pure module. Times are the household's wall clock as "HH:MM", so the page shows them as they are, in any browser.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from datetime import date, datetime, time, timedelta
from typing import Any

from .comfort_periods import LivePeriods
from .schedule_times import SCHEDULE_TIME_KEYS, parse_schedule_time, schedule_time
from .week_schedule import SCHEDULE_DOMAIN

DAYS_AHEAD = 7
_DAY = timedelta(days=1)
_TAIL_ENDS_BY = time(6, 0)  # a stretch that runs past midnight belongs to its evening when it ends by then

# Who has the hours: a period's place in the list, or one of these.
_ASLEEP = "sleep"
_Stretch = tuple[datetime, datetime]


def _midnight(day: date, now: datetime) -> datetime:
    return datetime.combine(day, time(), tzinfo=now.tzinfo)


def _night_edges(config: Mapping[str, Any], start: datetime, end: datetime) -> list[datetime]:
    """Every wake-up and bedtime from ``start`` (a midnight) to ``end``."""
    times = [t for t in (parse_schedule_time(schedule_time(config, key)) for key in SCHEDULE_TIME_KEYS) if t]
    days = range((end - start).days + 1)
    return [datetime.combine(start.date() + d * _DAY, t, tzinfo=start.tzinfo) for d in days for t in times]


def _joined(stretches: Iterable[_Stretch]) -> list[_Stretch]:
    out: list[_Stretch] = []
    for a, b in stretches:
        if out and out[-1][1] == a:
            out[-1] = (out[-1][0], b)
        else:
            out.append((a, b))
    return out


def _by_day(stretches: Iterable[_Stretch], first: datetime, last: datetime) -> list[tuple[date, dict[str, Any]]]:
    """Each stretch on the day it belongs to: cut at midnight, except a short end after midnight, which stays with the
    evening before."""
    out: list[tuple[date, dict[str, Any]]] = []
    for start, end in _joined(stretches):
        a = max(start, first)
        while a < min(end, last):
            midnight = _midnight(a.date() + _DAY, a)
            b = min(end, midnight)
            if b == midnight and end > midnight and end <= datetime.combine(midnight.date(), _TAIL_ENDS_BY, a.tzinfo):
                b = end
            item = {"start": f"{a:%H:%M}", "end": f"{b:%H:%M}"}
            if a.time() == time() and b == midnight:
                item["all_day"] = True
            out.append((a.date(), item))
            a = b
    return out


def _strip(segments: Iterable[tuple[datetime, datetime, Any]], midnight: datetime) -> list[dict[str, Any]]:
    """The day's bar: nights and periods as minutes after midnight."""
    out: list[dict[str, Any]] = []
    for a, b, owner in segments:
        a, b = max(a, midnight), min(b, midnight + _DAY)
        if owner is None or a >= b:
            continue
        lo = a.hour * 60 + a.minute
        hi = 1440 if b == midnight + _DAY else b.hour * 60 + b.minute
        if out and out[-1]["to"] == lo and out[-1]["what"] == owner:
            out[-1]["to"] = hi
        else:
            out.append({"from": lo, "to": hi, "what": owner})
    return out


def _untimed(live: LivePeriods) -> list[dict[str, Any]]:
    """The periods with nothing to draw, and why."""
    out: list[dict[str, Any]] = []
    for i, p in enumerate(live.periods):
        week = live.weeks.get(p.entity)
        if not p.entity.startswith(f"{SCHEDULE_DOMAIN}."):
            out.append({"period": i, "reason": "on_off"})
        elif week is None or live.on.get(p.entity) is None:
            out.append({"period": i, "reason": "unreadable"})
        elif week.is_empty:
            out.append({"period": i, "reason": "empty"})
    return out


def build_schedule_week(
    config: Mapping[str, Any], live: LivePeriods | None, now: datetime, asleep: Callable[[datetime], bool]
) -> dict[str, Any] | None:
    """The 7-day view, or None for a zone with no weekly schedule to show.

    ``asleep`` is the one sleep-window test (``automation._in_sleep_window``). Periods are named by their place in the
    list, which is the order ``settings_extra`` sends them in.
    """
    periods = live.periods if live is not None else ()
    if live is None or not any(p.entity.startswith(f"{SCHEDULE_DOMAIN}.") for p in periods):
        return None
    untimed = _untimed(live)
    skipped = {u["period"] for u in untimed}
    drawn = [(i, live.weeks[p.entity]) for i, p in enumerate(periods) if i not in skipped]

    first = _midnight(now.date(), now)
    last = _midnight(now.date() + DAYS_AHEAD * _DAY, now)
    lo, hi = first - _DAY, last + _DAY  # a day either side: a stretch over midnight is seen whole
    cuts = set(_night_edges(config, lo, hi))
    for _i, week in drawn:
        cuts.update(t for block in week.blocks(lo, hi) for t in (block.start, block.end))
    marks = [lo, *sorted(c for c in cuts if lo < c < hi), hi]

    owners: list[tuple[datetime, datetime, Any]] = []
    awake: list[_Stretch] = []
    applied: dict[int, list[_Stretch]] = {}
    taken: dict[tuple[int, Any], list[_Stretch]] = {}
    for a, b in zip(marks, marks[1:], strict=False):
        on = [i for i, week in drawn if week.is_on(a)]
        if asleep(a):
            owner: Any = _ASLEEP
        else:
            awake.append((a, b))
            owner = on[0] if on else None
        owners.append((a, b, owner))
        if owner is not None and owner != _ASLEEP:
            applied.setdefault(owner, []).append((a, b))
        for i in on:
            if i != owner:
                taken.setdefault((i, owner), []).append((a, b))

    days: list[dict[str, Any]] = []
    for n in range(DAYS_AHEAD):
        midnight = _midnight(now.date() + n * _DAY, now)
        bar = _strip(owners, midnight)
        days.append({"date": midnight.date().isoformat(), "awake": [], "periods": [], "taken": [], "strip": bar})
    rows = {day["date"]: day for day in days}
    for on_day, item in _by_day(awake, first, last):
        rows[on_day.isoformat()]["awake"].append(item)
    for period, stretches in applied.items():
        for on_day, item in _by_day(stretches, first, last):
            rows[on_day.isoformat()]["periods"].append({"period": period, **item})
    for (period, winner), stretches in taken.items():
        for on_day, item in _by_day(stretches, first, last):
            rows[on_day.isoformat()]["taken"].append({"period": period, "by": winner, **item})
    for day in days:
        for part in ("periods", "taken"):
            day[part].sort(key=lambda item: (item["start"], item["period"]))
    return {"minute": now.hour * 60 + now.minute, "days": days, "untimed": untimed}
