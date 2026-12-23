"""Coming home during a high-cost period (Issue #1984): the per-schedule "If someone comes home during this period".

Occupant view: a schedule set to Lower or Off during its period says what happens when someone comes home to an empty
house part-way through it. "Stay with the plan" (the default) keeps Lower / Off until the period ends. "Go to comfort"
brings the usual temperatures back from the arrival to the end of that period (the sleep temperatures at night). Leaving
again gives the schedule's choice back, and the next period starts afresh.

An arrival is Away or Vacation ending (Home or Guest starting), however short the absence was. ``PeakArrival`` only
remembers the last one; whether it relaxes a period is worked out from the schedules at the instant asked, so an edited
schedule, an overlapping one or its enable entity is always read live. Every reader (the thermostat, plan, chart,
briefing, Status, forecast) asks the coordinator's ``_tou_peak_now`` / ``_tou_peak_windows``, which ask here.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from .engine_inputs import TouPeak
from .scheduler import ON_ARRIVAL_COMFORT, Schedule, peak_at, peak_windows

# The key in the zone's saved state (additive; an older version ignores it).
STATE_KEY = "peak_arrival"


@dataclass
class PeakArrival:
    """Whether the house is empty, and when someone last came home to it."""

    empty: bool = False
    arrived_at: datetime | None = None
    until: datetime | None = None  # everyone left again: the Away temperatures start then

    def left(self, setback_at: datetime | None = None) -> None:
        """Everyone left. The house keeps its temperatures until ``setback_at`` (the away timer); None: from now."""
        self.empty = True
        self.until = setback_at
        if setback_at is None:
            self.arrived_at = None

    def arrived(self, now: datetime) -> None:
        """Someone is home. Only coming home to an empty house counts (Home to Guest is no arrival)."""
        if self.empty:
            self.arrived_at = now
        self.empty = False
        self.until = None

    def relaxes(self, schedule: Schedule, at: datetime) -> bool:
        """True when ``schedule`` says "Go to comfort" and someone came home during its period in force at ``at``."""
        arrived = self.arrived_at
        if schedule.on_arrival != ON_ARRIVAL_COMFORT or arrived is None:
            return False
        if at < arrived or (self.until is not None and at >= self.until):
            return False
        peak = peak_at((schedule,), at)
        return peak.adjusts and peak.start is not None and peak.start <= arrived

    def peak_at(self, schedules: Iterable[Schedule], at: datetime) -> TouPeak:
        """``scheduler.peak_at`` without the periods an arrival relaxed."""
        return peak_at([s for s in schedules if not self.relaxes(s, at)], at)

    def windows(self, schedules: Iterable[Schedule], now: datetime, horizon: timedelta) -> tuple[TouPeak, ...]:
        """``scheduler.peak_windows`` without the periods an arrival relaxed; a period that comes back because everyone
        left again starts when the Away temperatures do."""
        kept = list(schedules)
        found = list(peak_windows(kept, now, horizon, reader=lambda at: self.peak_at(kept, at)))
        if self.until is not None and self.until > now and self.relaxed_peak(kept, now) is not None:
            back = self.peak_at(kept, self.until)
            if back.adjusts and back.start is not None and back.start <= now:
                found.append(replace(back, start=self.until))
        return tuple(sorted(found, key=lambda p: p.start or now))

    def relaxed_peak(self, schedules: Iterable[Schedule], at: datetime) -> TouPeak | None:
        """The period in force at ``at`` that is back to the usual temperatures because someone came home, or None."""
        kept = list(schedules)
        plain = peak_at(kept, at)
        return plain if plain.adjusts and not self.peak_at(kept, at).adjusts else None

    def to_state(self) -> dict[str, Any] | None:
        """The saved form, or None when there is nothing to remember."""
        if not self.empty and self.arrived_at is None:
            return None
        return {"empty": self.empty, "arrived_at": self.arrived_at.isoformat() if self.arrived_at else None}

    def restore(self, raw: Any, parse: Callable[[str], datetime | None]) -> None:
        """Read the saved form back; anything unreadable is "no arrival"."""
        if not isinstance(raw, dict):
            return
        self.empty = raw.get("empty") is True
        value = raw.get("arrived_at")
        try:
            at = parse(value) if isinstance(value, str) else None
        except ValueError:  # written like a date, but no such day
            at = None
        self.arrived_at = at if at is not None and at.tzinfo is not None else None
