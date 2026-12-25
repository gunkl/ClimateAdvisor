"""High-cost hours that come from a Home Assistant entity (Issue #891).

Occupant view: a time-of-use schedule can follow a Schedule helper, or a sensor that lists the expensive periods ahead
(from a price integration, a calendar, a tariff). The house is prepared before each one exactly as for typed hours.
While the entity can't be read, the hours typed in the schedule apply and the occupant is told.

A sensor lists its periods in one attribute, ``periods``: ``[{"start": <ISO time>, "end": <ISO time>}, ...]``. An empty
list means no expensive hours are coming. No prices: what counts as expensive is decided in the home.

Both sources answer ``blocks(start, end)`` (``week_schedule.Week`` and ``PeriodList``), which is all
``scheduler.py`` asks of ``Schedule.hours``.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, tzinfo
from typing import Any

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .week_schedule import SCHEDULE_DOMAIN, Block, Week, WeekScheduleReader, async_read_week

_LOGGER = logging.getLogger(__name__)

SENSOR_DOMAIN = "sensor"
HOURS_ENTITY_DOMAINS: tuple[str, ...] = (SCHEDULE_DOMAIN, SENSOR_DOMAIN)
PERIODS_ATTRIBUTE = "periods"
# A jumpy price must not keep starting and stopping the heating: periods this close are one, and one still shorter
# than this is skipped. Only for a sensor's list; the blocks of a Schedule helper are used as drawn.
JOIN_GAP = timedelta(minutes=30)
MIN_PERIOD = timedelta(minutes=30)


@dataclass(frozen=True)
class PeriodList:
    """The expensive periods a sensor lists, as UTC moments in time order."""

    periods: tuple[tuple[datetime, datetime], ...]

    def blocks(self, start: datetime, end: datetime) -> list[Block]:
        """The periods that touch ``[start, end)``, whole and in order, in ``start``'s timezone."""
        tz, lo, hi = start.tzinfo, start.astimezone(UTC), end.astimezone(UTC)
        return [Block(a.astimezone(tz), b.astimezone(tz)) for a, b in self.periods if a < hi and b > lo]


def keep_start(new: PeriodList | None, old: PeriodList | None, now: datetime) -> PeriodList | None:
    """``new`` with the period under way keeping the start it had in ``old``.

    Some sources (EMHASS) drop hours as they pass, so the running period would seem to begin again at every update.
    """
    if new is None or old is None:
        return new
    at = now.astimezone(UTC)
    began = next((a for a, b in old.periods if a <= at < b), None)
    if began is None:
        return new
    return PeriodList(tuple((min(a, began), b) if a <= at < b else (a, b) for a, b in new.periods))


type Hours = Week | PeriodList


def _moment(raw: Any, tz: tzinfo) -> datetime | None:
    """A listed time as UTC; one without a timezone is on the household's clock. None when it is not a time."""
    if isinstance(raw, str):
        try:
            raw = datetime.fromisoformat(raw.strip())
        except ValueError:
            return None
    if not isinstance(raw, datetime):
        return None
    try:
        return (raw if raw.tzinfo is not None else raw.replace(tzinfo=tz)).astimezone(UTC)
    except OverflowError:
        return None


def periods_from_attribute(raw: Any, tz: tzinfo) -> PeriodList | None:
    """The ``periods`` attribute as a ``PeriodList``; None when it is not a readable list.

    One bad entry makes the whole list unreadable: half a day of expensive hours would look right and be wrong.
    """
    if not isinstance(raw, (list, tuple)):
        return None
    found: list[tuple[datetime, datetime]] = []
    for item in raw:
        if not isinstance(item, Mapping):
            return None
        start, end = _moment(item.get("start"), tz), _moment(item.get("end"), tz)
        if start is None or end is None or start >= end:
            return None
        found.append((start, end))
    joined: list[tuple[datetime, datetime]] = []
    for start, end in sorted(found):
        if joined and start - joined[-1][1] <= JOIN_GAP:
            joined[-1] = (joined[-1][0], max(end, joined[-1][1]))
        else:
            joined.append((start, end))
    return PeriodList(tuple(p for p in joined if p[1] - p[0] >= MIN_PERIOD))


def read_periods(hass: HomeAssistant, entity_id: str) -> PeriodList | None:
    """The periods the sensor lists now; None when it is missing, unavailable or lists nothing readable."""
    state = hass.states.get(entity_id)
    if state is None or state.state == "unavailable":
        return None
    return periods_from_attribute(state.attributes.get(PERIODS_ATTRIBUTE), dt_util.now().tzinfo or UTC)


async def async_read_hours(hass: HomeAssistant, entity_id: str) -> Hours | None:
    """The hours the entity gives now (the schedule form's check of a newly picked one); None when unreadable."""
    if entity_id.startswith(f"{SCHEDULE_DOMAIN}."):
        return await async_read_week(hass, entity_id)
    return read_periods(hass, entity_id)


class TouHoursWatch:
    """The hours of every entity a zone's time-of-use schedules follow, kept current while the zone runs."""

    def __init__(self, hass: HomeAssistant, on_change: Callable[[str], None]) -> None:
        """``on_change(entity_id)`` is called on the event loop whenever ``hours(entity_id)`` gives a new answer."""
        self._hass = hass
        self._on_change = on_change
        self._weeks = WeekScheduleReader(hass, self._changed)
        self._lists: dict[str, PeriodList | None] = {}
        self._unsub: Callable[[], None] | None = None
        self._loaded = False

    def hours(self, entity_id: str) -> Hours | None:
        """What the entity gives now; None when it can't be read (the typed hours apply)."""
        return self._lists.get(entity_id) or self._weeks.week(entity_id)

    async def async_start(self, entity_ids: Iterable[str]) -> None:
        """Follow exactly these entities, and read each one before returning."""
        wanted = tuple(dict.fromkeys(entity_ids))
        self._stop_listening()
        sensors = [e for e in wanted if e.startswith(f"{SENSOR_DOMAIN}.")]
        self._lists = {e: read_periods(self._hass, e) for e in sensors}
        if sensors:
            # attributes included: a new list usually leaves the state as it was
            self._unsub = async_track_state_change_event(self._hass, sensors, self._on_sensor)
        self._loaded = False
        self._weeks.watch(wanted)
        await self._weeks.async_load()
        self._loaded = True
        for entity_id in wanted:
            if self.hours(entity_id) is None:
                self._warn(entity_id)

    def unload(self) -> None:
        """Stop following."""
        self._stop_listening()
        self._weeks.unload()

    def _stop_listening(self) -> None:
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    @callback
    def _on_sensor(self, event: Event[Any]) -> None:
        entity_id = event.data["entity_id"]
        periods = keep_start(read_periods(self._hass, entity_id), self._lists.get(entity_id), dt_util.utcnow())
        if periods == self._lists.get(entity_id):
            return
        self._lists[entity_id] = periods
        self._changed(entity_id)

    def _changed(self, entity_id: str) -> None:
        if not self._loaded:
            return  # still reading at start-up: async_start's caller resolves once
        if self.hours(entity_id) is None:
            self._warn(entity_id)
        else:
            _LOGGER.info("High-cost hours from %s changed", entity_id)
        self._on_change(entity_id)

    @staticmethod
    def _warn(entity_id: str) -> None:
        _LOGGER.warning(
            "High-cost hours can't be read from %s: the hours typed in the time-of-use schedule apply", entity_id
        )
