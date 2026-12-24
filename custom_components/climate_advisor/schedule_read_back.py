"""The week a wake-up schedule gives, in plain words, for the settings pages (Issue #2055).

Occupant view: before an Awake Schedule is saved, Configure > Schedule reads it back: "Mon–Thu: up 6:15 AM, bed
8:30 PM". The words come from the plan the zone will run on (``awake_schedule.build_plan``), so a day that the schedule
misses, a joined stretch over midnight and an ignored short gap read exactly as they will happen.

Pure and hass-free. Every line is one catalog message (``settings.week.*``); the caller renders them.
"""

from __future__ import annotations

from . import i18n
from .awake_schedule import SleepPlan
from .awake_schedule_text import days_msg

_DAY = 24 * 60

# One day's stretches as (wake-up minute of the day, days until the bedtime, bedtime minute of that day)
_Shape = tuple[tuple[int, int, int], ...]


def _days_label(first: int, last: int) -> i18n.Msg | i18n.ListOf:
    if first == last or (first, last) == (0, 6):
        return days_msg(range(first, last + 1))
    return i18n.Msg("settings.week.range", first=days_msg((first,)), last=days_msg((last,)))


def _line(first: int, last: int, stretch: tuple[int, int, int]) -> i18n.Msg:
    wake, later, bed = stretch
    params = {"days": _days_label(first, last), "wake": i18n.Clock(wake), "bed": i18n.Clock(bed)}
    if not later:
        return i18n.Msg("settings.week.same_day", **params)
    if first != last:
        return i18n.Msg("settings.week.next_day", **params)
    return i18n.Msg("settings.week.other_day", day=days_msg(((first + later) % 7,)), **params)


def week_lines(plan: SleepPlan) -> list[i18n.Msg]:
    """The plan's week, Monday first: one line per wake-up, with following days that are the same made one line.
    The last line says that every other hour is night."""
    if not plan.blocks:
        return [i18n.Msg("settings.week.always_awake")]
    shapes: list[_Shape] = []
    for day in range(7):
        base = day * _DAY
        own = (b for b in plan.blocks if base <= b[0] < base + _DAY)
        shapes.append(tuple((s - base, (e - base) // _DAY, (e - base) % _DAY) for s, e in own))
    groups: list[tuple[int, int]] = []
    for day, shape in enumerate(shapes):
        # "the next day" is only true for a bedtime one day later, so a longer stretch keeps a line of its own.
        if groups and shapes[groups[-1][0]] == shape and all(later < 2 for _wake, later, _bed in shape):
            groups[-1] = (groups[-1][0], day)
        else:
            groups.append((day, day))
    lines: list[i18n.Msg] = []
    for first, last in groups:
        if not shapes[first]:
            lines.append(i18n.Msg("settings.week.no_wake", days=_days_label(first, last)))
        lines += [_line(first, last, stretch) for stretch in shapes[first]]
    return [*lines, i18n.Msg("settings.week.night")]


def example_msg(wake_minute: int, bed_minute: int) -> i18n.Msg:
    """What to draw in Home Assistant to get the same wake-up time and bedtime every day."""
    if wake_minute < bed_minute:
        key = "settings.week.example"
    else:  # Home Assistant can't draw over midnight: the evening and the hours after it are two pieces
        key = "settings.week.example_after_midnight" if bed_minute else "settings.week.example_midnight"
    return i18n.Msg(key, wake=i18n.Clock(wake_minute), bed=i18n.Clock(bed_minute))
