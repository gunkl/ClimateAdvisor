"""The nights of a weekly "awake" schedule: every date's own wake-up and bedtime (Issue #2008).

Occupant view: pick a Home Assistant schedule that is on while the house is awake. The start of a block is that day's
wake-up time, its end is that day's bedtime, and the night is the gap between two blocks. A bedtime after midnight is
a block continued on the next day.

``SleepPlan`` answers every question the rest of Climate Advisor asks about a night, for any date: "asleep at T?",
"the next / last wake-up or bedtime around T", "which night is T in or before?". The rules, all applied once, here:

* a gap shorter than ``MIN_NIGHT_MINUTES`` is not a night (a small hole in the drawing never puts the house to sleep);
* a day with no block of its own uses the normal Wake-up time and Bedtime. The tail of the evening before is not a
  block of its own while it ends by the normal wake-up time;
* a plan with no gap left has no nights: the house is always awake.

Pure and hass-free (the prediction workers import it): no Home Assistant imports, no I/O. Times are the household's
wall clock in whole minutes, exactly like the fixed times (``schedule_times``); callers pass local datetimes, and the
returned ones carry the same timezone.

While a schedule is in use its week travels in the zone's running config as plain data (``AWAKE_WEEK_KEY``), so every
copy of that config answers alike. It is never saved in the config entry. No such key: the fixed times apply.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from functools import lru_cache
from typing import Any

CONF_AWAKE_SCHEDULE_ENTITY = "awake_schedule_entity"
AWAKE_WEEK_KEY = "_awake_week"  # running config only: per weekday (Monday first) the awake (start, end) seconds
MIN_NIGHT_MINUTES = 180
_DAY = 24 * 60
_WEEK = 7 * _DAY
_TOKEN = "week:"

Days = tuple[tuple[tuple[int, int], ...], ...]


@dataclass(frozen=True)
class SleepPlan:
    """The awake stretches of a repeating week, as ``(start, end)`` minutes since Monday 00:00.

    ``start`` is inside the week; ``end`` may run past it. Empty: always awake, no wake-ups and no bedtimes.
    """

    blocks: tuple[tuple[int, int], ...]

    def in_sleep(self, at: datetime) -> bool:
        """True when ``at`` (local) is in a night."""
        minute = at.weekday() * _DAY + at.hour * 60 + at.minute
        return bool(self.blocks) and not any(s <= m < e for s, e in self.blocks for m in (minute, minute + _WEEK))

    def _edges(self, at: datetime, edge: int) -> list[datetime]:
        """Every wake-up (``edge`` 0) or bedtime (1) from about two weeks before ``at`` to two weeks after, in order."""
        monday = datetime.combine(at.date() - timedelta(days=at.weekday()), time(), tzinfo=at.tzinfo)
        return sorted(monday + timedelta(minutes=b[edge] + week * _WEEK) for b in self.blocks for week in range(-2, 3))

    def next_wake(self, after: datetime) -> datetime | None:
        """The first wake-up later than ``after``."""
        return next((t for t in self._edges(after, 0) if t > after), None)

    def next_bed(self, after: datetime) -> datetime | None:
        """The first bedtime later than ``after``."""
        return next((t for t in self._edges(after, 1) if t > after), None)

    def last_wake(self, at: datetime) -> datetime | None:
        """The latest wake-up at or before ``at``."""
        return next((t for t in reversed(self._edges(at, 0)) if t <= at), None)

    def last_bed(self, at: datetime) -> datetime | None:
        """The latest bedtime at or before ``at``."""
        return next((t for t in reversed(self._edges(at, 1)) if t <= at), None)

    def next_event(self, after: datetime) -> datetime | None:
        """The first wake-up or bedtime later than ``after``."""
        return min((t for t in (self.next_wake(after), self.next_bed(after)) if t is not None), default=None)

    def night(self, at: datetime) -> tuple[datetime, datetime] | None:
        """``(bedtime, wake-up)`` of the night ``at`` is in, else of the coming one; None without nights."""
        bed = self.last_bed(at) if self.in_sleep(at) else self.next_bed(at)
        wake = self.next_wake(bed) if bed is not None else None
        return None if bed is None or wake is None else (bed, wake)

    def events(self, start: datetime, end: datetime) -> list[datetime]:
        """Every wake-up and bedtime in ``[start, end]``, in order."""
        out: list[datetime] = []
        coming = self.next_event(start - timedelta(microseconds=1))
        while coming is not None and coming <= end:
            out.append(coming)
            coming = self.next_event(coming)
        return out

    def awake_share(self, at: datetime, wake_ramp_h: float, bed_ramp_h: float) -> float:
        """How far the chart's band is from the sleep (0.0) to the awake (1.0) temperatures at ``at``: it opens over
        ``wake_ramp_h`` hours after a wake-up and closes over ``bed_ramp_h`` after a bedtime."""
        if self.in_sleep(at):
            bed = self.last_bed(at)
            return max(0.0, 1.0 - (at - bed).total_seconds() / 3600.0 / bed_ramp_h) if bed is not None else 0.0
        wake = self.last_wake(at)
        return min(1.0, (at - wake).total_seconds() / 3600.0 / wake_ramp_h) if wake is not None else 1.0

    def in_sleep_past(self, at: datetime, clock_h: float) -> bool:
        """``at`` is in a night and at or past that night's first ``clock_h`` o'clock (the pre-cool's start)."""
        bed = self.last_bed(at)
        if bed is None or not self.in_sleep(at):
            return False
        start = datetime.combine(bed.date(), time(), tzinfo=at.tzinfo) + timedelta(hours=clock_h % 24)
        return at >= (start if start >= bed else start + timedelta(days=1))

    def token(self) -> str:
        """The plan as one string, for places that carry a bedtime and a wake-up time as text (``plan_from_token``).

        A version without this feature reads it as a malformed time, which means "awake" there.
        """
        return _TOKEN + ",".join(f"{s}-{e}" for s, e in self.blocks)


def _joined(blocks: list[tuple[int, int]], gap: int) -> list[tuple[int, int]]:
    """``blocks`` in order, with those that touch or lie less than ``gap`` minutes apart made one."""
    out: list[tuple[int, int]] = []
    for start, end in sorted(blocks):
        if out and (start <= out[-1][1] or start - out[-1][1] < gap):
            out[-1] = (out[-1][0], max(out[-1][1], end))
        else:
            out.append((start, end))
    return out


@lru_cache(maxsize=64)
def build_plan(days: Days, wake_minute: int, bed_minute: int) -> SleepPlan:
    """The nights of ``days`` (per weekday the awake seconds), with the normal times for a day that has no block."""
    offsets = range(-7, 14)  # the week before and after too, so a stretch over Sunday night is whole
    drawn = _joined(
        [(d * _DAY + s // 60, d * _DAY + e // 60) for d in offsets for s, e in days[d % 7] if e // 60 > s // 60], 0
    )
    normal_end = bed_minute if bed_minute > wake_minute else bed_minute + _DAY
    normal: list[tuple[int, int]] = []
    for day in offsets:
        base = day * _DAY
        starts_here = any(base <= s < base + _DAY for s, _e in drawn)
        awake_past_wake = any(s < base and e > base + wake_minute for s, e in drawn)
        if not starts_here and not awake_past_wake:
            normal.append((base + wake_minute, base + normal_end))
    blocks = _joined(drawn + normal, MIN_NIGHT_MINUTES)
    if any(e - s >= _WEEK for s, e in blocks):
        return SleepPlan(())
    return SleepPlan(tuple(b for b in blocks if 0 <= b[0] < _WEEK))


@lru_cache(maxsize=64)
def _parse_token(text: str) -> SleepPlan | None:
    try:
        pairs = [part.split("-") for part in text[len(_TOKEN) :].split(",") if part]
        return SleepPlan(tuple((int(s), int(e)) for s, e in pairs))
    except ValueError:
        return None


def plan_from_token(raw: Any) -> SleepPlan | None:
    """The plan in a text made by ``SleepPlan.token``; None for anything else (a plain "HH:MM", None)."""
    return _parse_token(raw) if isinstance(raw, str) and raw.startswith(_TOKEN) else None


def days_from_stored(raw: Any) -> Days | None:
    """A stored week (lists after a trip through JSON) as the hashable form, or None when it is not one."""
    try:
        days = tuple(tuple((int(s), int(e)) for s, e in day) for day in raw)
    except TypeError, ValueError:
        return None
    return days if len(days) == 7 else None


def week_in_use(config: Mapping[str, Any]) -> Days | None:
    """The awake week the zone runs on now, or None when it runs on the fixed times."""
    days = config.get(AWAKE_WEEK_KEY)
    return days if isinstance(days, tuple) else None
