"""The next seven days as a calendar: sleep hours and comfort periods (Issues #2004 and #2008).

Occupant view: Status, "What's coming", and the dashboard card show today first, one column a day. Each block is what
applies then: the night, or the comfort period that is on. Two periods on at once are already settled (the first in the
list applies, the night before all of them), and the block's details say what it comes before. The times themselves are
edited in Home Assistant.

It is the timetable, not a promise: it does not know who will be home. A period on a plain on/off entity has no times to
look ahead at, so it is named instead of drawn.

Times are the household's wall clock in minutes after midnight, so the page shows them as they are, in any browser.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime, time, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

from .automation import _in_sleep_window
from .comfort_periods import LivePeriods, live_periods
from .const import (
    CONF_AWAKE_SCHEDULE_ENTITY,
    DEFAULT_COMFORT_COOL,
    DEFAULT_COMFORT_HEAT,
    DEFAULT_SLEEP_COOL,
    DEFAULT_SLEEP_HEAT,
)
from .schedule_times import SCHEDULE_TIME_KEYS, parse_schedule_time, schedule_time, sleep_plan
from .temperature import FAHRENHEIT, UNIT_SYMBOL, display_temp
from .week_schedule import SCHEDULE_DOMAIN

DAYS_AHEAD = 7
_DAY = timedelta(days=1)
_ASLEEP = "sleep"  # who has the hours: this, or a period's place in the list


def _midnight(day: date, now: datetime) -> datetime:
    return datetime.combine(day, time(), tzinfo=now.tzinfo)


def _minute(at: datetime) -> int:
    return at.hour * 60 + at.minute


def _night_edges(config: Mapping[str, Any], start: datetime, end: datetime) -> list[datetime]:
    """Every wake-up and bedtime from ``start`` (a midnight) to ``end``, an awake schedule's own if in use."""
    plan = sleep_plan(config)
    if plan is not None:
        return plan.events(start, end)
    times = [t for t in (parse_schedule_time(schedule_time(config, key)) for key in SCHEDULE_TIME_KEYS) if t]
    days = range((end - start).days + 1)
    return [datetime.combine(start.date() + d * _DAY, t, tzinfo=start.tzinfo) for d in days for t in times]


def _joined(stretches: Iterable[tuple[datetime, datetime, Any]]) -> list[tuple[datetime, datetime, Any]]:
    """Stretches that touch and belong to the same owner, as one."""
    out: list[tuple[datetime, datetime, Any]] = []
    for a, b, owner in stretches:
        if out and out[-1][1] == a and out[-1][2] == owner:
            out[-1] = (out[-1][0], b, owner)
        else:
            out.append((a, b, owner))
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


def build_schedule_week(config: Mapping[str, Any], live: LivePeriods | None, now: datetime) -> dict[str, Any] | None:
    """The calendar's data, or None for a zone with no weekly schedule to show."""
    periods = live.periods if live is not None else ()
    # (while a picked awake schedule cannot be read, the nights of the normal times that stand in are shown)
    picked = bool(config.get(CONF_AWAKE_SCHEDULE_ENTITY)) or sleep_plan(config) is not None
    if not picked and not any(p.entity.startswith(f"{SCHEDULE_DOMAIN}.") for p in periods):
        return None
    untimed = _untimed(live) if live is not None else []
    skipped = {u["period"] for u in untimed}
    weeks = live.weeks if live is not None else {}
    drawn = [(i, weeks[p.entity]) for i, p in enumerate(periods) if i not in skipped]

    first = _midnight(now.date(), now)
    lo, hi = first - _DAY, _midnight(now.date() + (DAYS_AHEAD + 1) * _DAY, now)  # a day either side: whole nights
    cuts = set(_night_edges(config, lo, hi))
    for _i, week in drawn:
        cuts.update(t for block in week.blocks(lo, hi) for t in (block.start, block.end))
    marks = [lo, *sorted(c for c in cuts if lo < c < hi), hi]

    held: list[tuple[datetime, datetime, Any]] = []
    lost: dict[tuple[int, Any], list[tuple[datetime, datetime, Any]]] = {}  # (period, who comes first) -> when
    for a, b in zip(marks, marks[1:], strict=False):
        on = [i for i, week in drawn if week.is_on(a)]
        owner: Any = _ASLEEP if _in_sleep_window(a, dict(config)) else on[0] if on else None
        held.append((a, b, owner))
        for i in on:
            if i != owner:
                lost.setdefault((i, owner), []).append((a, b, owner))
    notes = [(a, b, i, owner) for (i, owner), parts in lost.items() for a, b, _o in _joined(parts)]
    notes.sort(key=lambda note: (note[0], note[2]))
    blocks = [stretch for stretch in _joined(held) if stretch[2] is not None]

    days: list[dict[str, Any]] = []
    for n in range(DAYS_AHEAD):
        day = _midnight(now.date() + n * _DAY, now)
        end = _midnight(day.date() + _DAY, now)
        shown: list[dict[str, Any]] = []
        for a, b, owner in blocks:
            if a >= end or b <= day:
                continue
            item: dict[str, Any] = {
                "what": owner,
                "from": _minute(max(a, day)),
                "to": 1440 if b >= end else _minute(b),
                "start": _minute(a),
                "end": _minute(b),
            }
            if a <= day and b >= end:
                item["all_day"] = True
            about = [
                {"period": i, "by": by, "start": _minute(x), "end": _minute(y)}
                for x, y, i, by in notes
                if x < end and y > day and (i == owner or (by == owner and x < b and y > a))
            ]
            if about:
                item["notes"] = about
            shown.append(item)
        days.append({"date": day.date().isoformat(), "blocks": shown})

    unit = config.get("temp_unit", FAHRENHEIT)

    def pair(heat: float, cool: float) -> dict[str, Any]:
        return {"heat": display_temp(heat, unit), "cool": display_temp(cool, unit)}

    return {
        "unit": UNIT_SYMBOL.get(unit, UNIT_SYMBOL[FAHRENHEIT]),
        "minute": _minute(now),
        "periods": [{"name": p.name or p.entity, **pair(p.heat, p.cool)} for p in periods],
        "sleep": pair(
            float(config.get("sleep_heat", DEFAULT_SLEEP_HEAT)), float(config.get("sleep_cool", DEFAULT_SLEEP_COOL))
        ),
        "other": pair(
            float(config.get("comfort_heat", DEFAULT_COMFORT_HEAT)),
            float(config.get("comfort_cool", DEFAULT_COMFORT_COOL)),
        ),
        "days": days,
        "untimed": untimed,
    }


def zone_schedule_week(config: Mapping[str, Any]) -> dict[str, Any] | None:
    """The zone's calendar now: the dashboard and the ``get_schedule_week`` service both send exactly this."""
    live = live_periods(config)
    return build_schedule_week(config, live, live.clock() if live is not None else dt_util.now())
