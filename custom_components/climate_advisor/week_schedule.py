"""A Home Assistant schedule helper read a week ahead (Issues #2004 and #2008).

Occupant view: the times live in Home Assistant's own Schedule helper; Climate Advisor only reads them, so it knows
next Saturday's times today. Home Assistant can't draw a block across midnight, so a block ending at 24:00 and one
starting at 00:00 the next day are joined here and read as one.

The first half is pure (no Home Assistant calls): ``week_from_response`` turns the helper's weekly plan into a
``Week``, which answers "which blocks", "on now?" and "when does it change next?" on the household's clock. Times are
wall-clock: on the night the clocks go forward a time that does not exist becomes the moment they jump, and on the
night they go back a repeated time means its first occurrence.

The second half, ``WeekScheduleReader``, keeps the plans of the watched helpers current through the public
``schedule.get_schedule`` action. An edit of any day, even one far ahead, makes the helper write its state again: Home
Assistant fires ``state_changed`` when something visible changed and ``state_reported`` when nothing did, so both are
followed and no polling is needed. While Home Assistant starts, a helper appears a moment before the action that reads
it; the reader then waits for the action to be registered.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any

from homeassistant.const import EVENT_SERVICE_REGISTERED
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event, async_track_state_report_event

_LOGGER = logging.getLogger(__name__)

SCHEDULE_DOMAIN = "schedule"
SERVICE_GET_SCHEDULE = "get_schedule"
WEEKDAYS: tuple[str, ...] = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_DAY_S = 24 * 3600
_WEEK_DAYS = 7


@dataclass(frozen=True)
class Block:
    """One unbroken "on" stretch, local and timezone-aware; ``end`` is the first moment it is off again."""

    start: datetime
    end: datetime


def _seconds(raw: Any, *, end: bool) -> int | None:
    """``raw`` (a ``time`` or "HH:MM[:SS]") as seconds after midnight; an end at 24:00 is a whole day. None when bad."""
    if isinstance(raw, time):
        text = raw.isoformat()
    elif isinstance(raw, str):
        text = raw.strip()
    else:
        return None
    if end and (text in ("24:00", "24:00:00") or text.startswith("23:59:59.999")):
        return _DAY_S  # Home Assistant holds an end at 24:00 as time.max
    try:
        parsed = time.fromisoformat(text)
    except ValueError:
        return None
    return parsed.hour * 3600 + parsed.minute * 60 + parsed.second


def _instant(day: date, seconds: int, tz: tzinfo) -> datetime:
    """The UTC moment the household's clock shows ``seconds`` after midnight of ``day``."""
    naive = datetime.combine(day, time()) + timedelta(seconds=seconds)
    utc = naive.replace(tzinfo=tz).astimezone(UTC)
    if utc.astimezone(tz).replace(tzinfo=None) == naive:
        return utc
    # The clocks jump over this time: use the jump itself, found between the two readings of the missing time.
    low, high = naive.replace(tzinfo=tz, fold=1).astimezone(UTC), utc
    before = low.astimezone(tz).utcoffset()
    while high - low > timedelta(seconds=1):
        mid = low + (high - low) / 2
        if mid.astimezone(tz).utcoffset() == before:
            low = mid
        else:
            high = mid
    return high.replace(microsecond=0)


@dataclass(frozen=True)
class Week:
    """A weekly plan: per weekday (Monday first) the "on" ranges, in seconds after midnight."""

    days: tuple[tuple[tuple[int, int], ...], ...]

    @property
    def is_empty(self) -> bool:
        """True when no block is drawn on any day."""
        return not any(self.days)

    def has_block_on(self, day: date) -> bool:
        """True when a block is drawn on ``day``'s own weekday."""
        return bool(self.days[day.weekday()])

    def blocks(self, start: datetime, end: datetime) -> list[Block]:
        """The blocks that touch ``[start, end)``, whole and in order, in ``start``'s timezone.

        A block is never cut at the window's edges; a plan that is on around the clock is one block reaching a week
        past the window on both sides.
        """
        tz = start.tzinfo
        if tz is None or end.tzinfo is None:
            raise ValueError("blocks() needs timezone-aware datetimes")
        lo, hi = start.astimezone(UTC), end.astimezone(UTC)
        merged: list[tuple[datetime, datetime]] = []
        day = start.date() - timedelta(days=_WEEK_DAYS + 1)
        last = end.astimezone(tz).date() + timedelta(days=_WEEK_DAYS + 1)
        while day <= last:
            for from_s, to_s in self.days[day.weekday()]:
                a, b = _instant(day, from_s, tz), _instant(day, to_s, tz)
                if b <= a:
                    continue  # the clocks jumped over the whole block
                if merged and a <= merged[-1][1]:
                    merged[-1] = (merged[-1][0], max(b, merged[-1][1]))
                else:
                    merged.append((a, b))
            day += timedelta(days=1)
        return [Block(a.astimezone(tz), b.astimezone(tz)) for a, b in merged if a < hi and b > lo]

    def block_at(self, now: datetime) -> Block | None:
        """The block ``now`` is in, or None."""
        return next(iter(self.blocks(now, now + timedelta(microseconds=1))), None)

    def is_on(self, now: datetime) -> bool:
        """True when ``now`` is inside a block."""
        return self.block_at(now) is not None

    def next_change(self, now: datetime) -> datetime | None:
        """When it next turns on or off; None when it never does (empty, or on around the clock)."""
        if self.is_empty or all(day == ((0, _DAY_S),) for day in self._joined_days()):
            return None
        at = now.astimezone(UTC)
        for block in self.blocks(now, now + timedelta(days=_WEEK_DAYS + 1)):
            for edge in (block.start, block.end):
                if edge.astimezone(UTC) > at:
                    return edge
        return None

    def _joined_days(self) -> list[tuple[tuple[int, int], ...]]:
        """Each day's ranges with touching ones joined (two halves of a full day read as one)."""
        out: list[tuple[tuple[int, int], ...]] = []
        for ranges in self.days:
            joined: list[tuple[int, int]] = []
            for a, b in ranges:
                if joined and a <= joined[-1][1]:
                    joined[-1] = (joined[-1][0], max(b, joined[-1][1]))
                else:
                    joined.append((a, b))
            out.append(tuple(joined))
        return out


def week_from_response(raw: Any) -> Week | None:
    """One helper's part of a ``schedule.get_schedule`` response as a ``Week``; None when it is not a weekly plan.

    ``raw`` maps weekday names to lists of ``{"from", "to"[, "data"]}``. A weekday that is missing has no blocks.
    """
    if not isinstance(raw, Mapping) or not any(name in raw for name in WEEKDAYS):
        return None
    days: list[tuple[tuple[int, int], ...]] = []
    for name in WEEKDAYS:
        ranges: list[tuple[int, int]] = []
        listed = raw.get(name) or []
        if not isinstance(listed, (list, tuple)):
            return None
        for item in listed:
            if not isinstance(item, Mapping):
                return None
            start, end = _seconds(item.get("from"), end=False), _seconds(item.get("to"), end=True)
            if start is None or end is None or start >= end:
                return None
            ranges.append((start, end))
        days.append(tuple(sorted(ranges)))
    return Week(tuple(days))


class WeekScheduleReader:
    """The weekly plans of the watched schedule helpers, kept current for as long as the zone runs."""

    def __init__(self, hass: HomeAssistant, on_change: Callable[[str], None]) -> None:
        """``on_change(entity_id)`` is called on the event loop whenever ``week(entity_id)`` gives a new answer."""
        self._hass = hass
        self._on_change = on_change
        self._watched: tuple[str, ...] = ()
        self._weeks: dict[str, Week | None] = {}
        self._reading: set[str] = set()
        self._again: set[str] = set()
        self._unsubs: list[Callable[[], None]] = []
        self._closed = False

    def week(self, entity_id: str) -> Week | None:
        """The last good read; None when never read, or when the helper is missing or unavailable."""
        return self._weeks.get(entity_id)

    def watch(self, entity_ids: Iterable[str]) -> None:
        """Follow exactly these helpers (others are forgotten); each is read in the background."""
        wanted = tuple(dict.fromkeys(e for e in entity_ids if e.startswith(f"{SCHEDULE_DOMAIN}.")))
        self._stop_listening()
        self._watched = wanted
        self._weeks = {e: w for e, w in self._weeks.items() if e in wanted}
        if not wanted:
            return
        self._unsubs = [
            async_track_state_change_event(self._hass, wanted, self._on_event),
            async_track_state_report_event(self._hass, wanted, self._on_event),
            self._hass.bus.async_listen(EVENT_SERVICE_REGISTERED, self._on_service),
        ]
        for entity_id in wanted:
            self._read_soon(entity_id)

    async def async_load(self) -> None:
        """Read every watched helper now and wait for it (setup: so the first plan already knows the week)."""
        for entity_id in self._watched:
            await self._async_read(entity_id)

    def unload(self) -> None:
        """Stop following; a read still running changes nothing any more."""
        self._closed = True
        self._stop_listening()

    def _stop_listening(self) -> None:
        for unsub in self._unsubs:
            unsub()
        self._unsubs = []

    @callback
    def _on_event(self, event: Event[Any]) -> None:
        self._read_soon(event.data["entity_id"])

    @callback
    def _on_service(self, event: Event[Any]) -> None:
        if event.data.get("domain") == SCHEDULE_DOMAIN and event.data.get("service") == SERVICE_GET_SCHEDULE:
            for entity_id in self._watched:
                self._read_soon(entity_id)

    def _read_soon(self, entity_id: str) -> None:
        self._hass.async_create_task(self._async_read(entity_id), f"climate_advisor read {entity_id}")

    async def _async_read(self, entity_id: str) -> None:
        """Read one helper; a change that arrives while reading is read once more afterwards."""
        if entity_id in self._reading:
            self._again.add(entity_id)
            return
        self._reading.add(entity_id)
        try:
            while True:
                self._again.discard(entity_id)
                week = await self._async_fetch(entity_id)
                if self._closed or entity_id not in self._watched:
                    return
                if entity_id not in self._again:
                    break
        finally:
            self._reading.discard(entity_id)
        if entity_id in self._weeks and self._weeks[entity_id] == week:
            return
        self._weeks[entity_id] = week
        self._on_change(entity_id)

    async def _async_fetch(self, entity_id: str) -> Week | None:
        state = self._hass.states.get(entity_id)
        if state is None or state.state == "unavailable":
            return None
        if not self._hass.services.has_service(SCHEDULE_DOMAIN, SERVICE_GET_SCHEDULE):
            return None  # still starting: _on_service reads it
        try:
            # The only service this module sends, read-only (docs/HA-BOUNDARY-EXCEPTIONS.md §7): literal on purpose, so
            # tests/test_service_call_choke_points.py can prove it.
            response = await self._hass.services.async_call(
                "schedule",
                "get_schedule",
                {"entity_id": entity_id},
                blocking=True,
                return_response=True,
            )
        except Exception:  # noqa: BLE001 - an unreadable helper must never break the zone: the caller falls back
            _LOGGER.warning("The schedule %s could not be read", entity_id, exc_info=True)
            return None
        week = week_from_response(response.get(entity_id) if isinstance(response, Mapping) else None)
        if week is None:
            _LOGGER.warning("The schedule %s gave no usable weekly plan", entity_id)
        return week
