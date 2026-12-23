"""Arrival window: "I will be home between 17:00 and 19:00" while nobody is home (Issue #1981).

Occupant view: the house is at the comfort temperature by the start of the window, stays there until somebody arrives,
and goes back to the Away or Vacation temperatures a short while (the grace) after the window ends with nobody home.

Pure: no Home Assistant state, no timers. Every instant is kept in UTC, so a clock change inside a window neither
stretches nor shortens it. Rules that live here:

* One window per zone: the end is after the start, still ahead and at most 360 days ahead (``MAX_AHEAD``, by the
  household's calendar), and the window is at most 12 hours wide (``MAX_WIDTH``). A start already past means "from now
  on".
* The band is the occupied one from the start of the warm-up until the end of the grace (``ArrivalSpan``). Before the
  window opens it is the band of the opening, not of the hour the warm-up happens to fall in: a window opening at the
  wake-up time warms to the morning's temperature, not to the night's.
* A start still ahead counts only for instants ahead, so the thermostat follows the decision to start, not the clock.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

ARRIVAL_KEY = "_arrival_live"  # running config only: the zone's ``ArrivalSpan`` while nobody is home
STATE_KEY = "arrival_window"  # additive in the zone's state file: older versions ignore it
MAX_WIDTH = timedelta(hours=12)
MAX_AHEAD = timedelta(days=360)

ERROR_ORDER = "arrival_window_order"
ERROR_PAST = "arrival_window_past"
ERROR_FAR = "arrival_window_far"
ERROR_WIDE = "arrival_window_wide"


class ArrivalWindowError(ValueError):
    """A window that cannot be used; ``code`` is the message's key."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class ArrivalWindow:
    """The window as set. ``started_at``: when warming up or cooling down for it began, None until then."""

    earliest: datetime
    latest: datetime
    started_at: datetime | None = None

    def to_state(self) -> dict[str, str]:
        out = {"earliest": self.earliest.isoformat(), "latest": self.latest.isoformat()}
        if self.started_at is not None:
            out["started_at"] = self.started_at.isoformat()
        return out


def _utc(at: datetime) -> datetime:
    """``at`` in UTC; at the very ends of the calendar there is no such instant, and the window is refused."""
    try:
        return at.astimezone(UTC)
    except OverflowError:
        raise ArrivalWindowError(ERROR_PAST if at.year == 1 else ERROR_FAR) from None


def _limit(now: datetime) -> datetime:
    """The latest instant a window may end: the same time of day 360 days on, in ``now``'s own timezone."""
    return (now + MAX_AHEAD).astimezone(UTC)


def new_window(earliest: datetime, latest: datetime, now: datetime) -> ArrivalWindow:
    """A checked window from aware instants, or ``ArrivalWindowError``. ``now`` in the household's timezone."""
    first, last, current = (_utc(t) for t in (earliest, latest, now))
    if last <= first:
        raise ArrivalWindowError(ERROR_ORDER)
    if last <= current:
        raise ArrivalWindowError(ERROR_PAST)
    if last > _limit(now):
        raise ArrivalWindowError(ERROR_FAR)
    if last - first > MAX_WIDTH:
        raise ArrivalWindowError(ERROR_WIDE)
    return ArrivalWindow(max(first, current), last)


def window_from_state(raw: Any, now: datetime) -> ArrivalWindow | None:
    """A saved window, or None when there is none, it cannot be read or it is further ahead than a new one may be. One
    already over is kept: the zone ends it the usual way."""
    if not isinstance(raw, Mapping):
        return None
    try:
        first, last = (datetime.fromisoformat(raw[key]).astimezone(UTC) for key in ("earliest", "latest"))
        began = raw.get("started_at")
        started = datetime.fromisoformat(began).astimezone(UTC) if began is not None else None
    except KeyError, TypeError, ValueError, OverflowError:
        return None
    return ArrivalWindow(first, last, started) if first < last <= _limit(now) else None


@dataclass(frozen=True)
class ArrivalSpan:
    """The stretch in which an empty house is kept as if somebody were home."""

    start: datetime
    earliest: datetime
    until: datetime  # the window's end plus the grace
    started: bool
    clock: Callable[[], datetime]

    def covers(self, at: datetime) -> bool:
        return self.start <= at < self.until and (self.started or at > self.clock())

    def band_time(self, at: datetime) -> datetime:
        """The instant whose occupied band holds at ``at``: the opening's while still getting ready for it."""
        return max(at, self.earliest)


def arrival_span(config: Mapping[str, Any], at: datetime | None = None) -> ArrivalSpan | None:
    """The zone's span when it covers ``at`` (default now), else None."""
    span = config.get(ARRIVAL_KEY)
    if not isinstance(span, ArrivalSpan):
        return None
    return span if span.covers(at if at is not None else span.clock()) else None
