"""The words for an awake schedule (Issue #2055): what looks wrong in it, and where the wake-up and bedtime come from.

Occupant view: the dashboard, the Repairs notice and the settings page say the same sentence about the same mistake.
The sentences live once, in the dashboard catalog (the dashboard card loads only that one and ``common``). A page in
the browser gets ``Msg.to_wire()``; anything Home Assistant shows is rendered here in its own language.

Pure and hass-free. The rules are in ``awake_schedule.check_week``.
"""

from __future__ import annotations

from collections.abc import Iterable

from . import i18n
from .awake_schedule import WeekFinding

_DAY_KEYS = (
    "dashboard.week.day_mon",
    "dashboard.week.day_tue",
    "dashboard.week.day_wed",
    "dashboard.week.day_thu",
    "dashboard.week.day_fri",
    "dashboard.week.day_sat",
    "dashboard.week.day_sun",
)
_FINDING_KEYS = {
    "plain_day": "dashboard.week.check_plain_day",
    "extra_sleep": "dashboard.week.check_extra_sleep",
    "long_sleep": "dashboard.week.check_long_sleep",
    "midnight_end": "dashboard.week.check_midnight_end",
}


def days_msg(days: Iterable[int]) -> i18n.Msg | i18n.ListOf:
    """Weekdays (Monday 0) by name, or "Every day"."""
    on = tuple(days)
    if len(on) == 7:
        return i18n.Msg("dashboard.week.every_day")
    return i18n.ListOf([i18n.Msg(_DAY_KEYS[day]) for day in on])


def finding_msg(finding: WeekFinding) -> i18n.Msg:
    """One finding of ``check_week`` as a sentence that names the days and times and says what to draw instead."""
    if finding.kind == "no_sleep":
        return i18n.Msg("dashboard.week.check_no_sleep")
    params: dict[str, i18n.Msg | i18n.ListOf] = {"days": days_msg(finding.days)}
    if finding.sleeps:
        params["sleeps"] = i18n.ListOf(
            [i18n.Msg("dashboard.week.times", start=i18n.Clock(b), end=i18n.Clock(w)) for b, w in finding.sleeps]
        )
    return i18n.Msg(_FINDING_KEYS[finding.kind], **params)


def own_times_msg(wake_minute: int, bed_minute: int) -> i18n.Msg:
    """The zone's own two times while a schedule is chosen: turned off, and when they still count."""
    return i18n.Msg("dashboard.week.own_times_off", wake=i18n.Clock(wake_minute), bed=i18n.Clock(bed_minute))


def unreadable_msg(schedule: str) -> i18n.Msg:
    """The picked schedule cannot be read, so the zone's own times stand in."""
    return i18n.Msg("dashboard.week.check_unreadable", schedule=schedule)


def source_msg(schedule: str, *, unreadable: bool = False) -> i18n.Msg:
    """Where the wake-up time and bedtime come from; ``schedule`` is the picked schedule's name, "" for none."""
    if not schedule:
        return i18n.Msg("dashboard.week.source_plain")
    key = "dashboard.week.source_unreadable" if unreadable else "dashboard.week.source_schedule"
    return i18n.Msg(key, schedule=schedule)
